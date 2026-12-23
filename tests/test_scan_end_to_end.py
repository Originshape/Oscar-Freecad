# SPDX-License-Identifier: Apache-2.0
"""Issue #60: export verification and the real-scan end-to-end workflow.

* STL exports get GEOMETRY verification (V-3): the file is re-imported as a mesh and
  its surface deviation against the reference solid's own tessellation is measured
  exactly (both directions) — a tessellation legitimately changes volume by its chord
  error, so volume equality is the wrong test there; the gate is the export's
  tessellation tolerance plus a margin.
* DELIVERED files are re-verified from disk (V-4): re-read, re-hash against the
  recorded digest (a file changed after delivery is DETECTED), re-import, compare.
* The DELIVERY REPORT names created / verified / failed / skipped files with reasons
  and the final status, and rides the project manifest (the artifact-staleness
  connection: ``Project.verify_delivered_exports`` re-checks the files the user
  actually has).
* The complete workflow — scan → reconstruction → verification → save → reopen →
  export → re-import verification — runs for EVERY registered real scan, with the
  evidence recorded per stage, synthetic results kept separate, and the
  registry's missing families reported as missing (never as verified evidence).
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Mesh  # noqa: E402
import Part  # noqa: E402

from support import benchparts, scan_registry  # noqa: E402
from freecad.Oscar.project_export import (ExportResult, ExportedFile, _write_one,  # noqa: E402
                                  delivery_report, verify_delivered,
                                  verify_reimport, verify_stl_reimport)
from freecad.Oscar.recon import reconstruct  # noqa: E402


def _reference_solid():
    """A plate with one hole — the reference shape for the export-verification units."""
    plate = Part.makeBox(80, 60, 12)
    return plate.cut(Part.makeCylinder(8, 16, App.Vector(40, 30, -2)))


class StlGeometryVerificationTest(unittest.TestCase):
    def test_an_exported_stl_verifies_by_mesh_deviation(self):
        """The exported STL re-imports and its surface stays within the tessellation
        tolerance plus margin of the reference solid's own tessellation — EQUAL, with
        the measured numbers recorded (never volume equality: a tessellation
        legitimately changes volume)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "part.stl")
            shape = _reference_solid()
            _write_one(shape, "stl", path, 0.05)
            verdict = verify_stl_reimport(path, shape, 0.05)
            self.assertEqual(verdict["verdict"], "EQUAL", verdict)
            self.assertLessEqual(verdict["deviation_max_mm"], verdict["tolerance_mm"])
            self.assertGreater(verdict["sample"], 0)
            self.assertGreater(verdict["facets_reimported"], 0)

    def test_a_wrong_stl_is_a_mismatch_not_a_pass(self):
        """An STL of a DIFFERENT shape verified against the reference is a MISMATCH —
        a failed export is never reported as successful."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "other.stl")
            _write_one(Part.makeBox(30, 20, 10), "stl", path, 0.05)
            verdict = verify_stl_reimport(path, _reference_solid(), 0.05)
            self.assertEqual(verdict["verdict"], "MISMATCH", verdict)
            self.assertIn("deviates beyond", verdict.get("note", ""))

    def test_a_nonexistent_file_reports_skipped_not_equal(self):
        verdict = verify_stl_reimport(os.path.join(tempfile.gettempdir(), "no-such-58.stl"),
                                      _reference_solid(), 0.05)
        self.assertEqual(verdict["verdict"], "SKIPPED")
        self.assertTrue(verdict.get("note"))

    def test_step_and_brep_verification_still_work(self):
        """V-2 unchanged: STEP/BREP verify by exact volume + bbox equality."""
        shape = _reference_solid()
        with tempfile.TemporaryDirectory() as tmp:
            for fmt in ("step", "brep"):
                path = os.path.join(tmp, f"part.{fmt}")
                _write_one(shape, fmt, path, 0.05)
                verdict = verify_reimport(path, shape)
                self.assertEqual(verdict["verdict"], "EQUAL", (fmt, verdict))


class DeliveredFileVerificationTest(unittest.TestCase):
    def test_a_delivered_file_reverifies_equal(self):
        """The delivered file on disk: hash matches the recorded digest, geometry
        re-verifies — the file the user actually has, not the temp file written."""
        shape = _reference_solid()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "delivered.stl")
            _write_one(shape, "stl", path, 0.05)
            import hashlib

            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            verdict = verify_delivered(path, expected_sha256=digest, reference=shape,
                                       tolerance=0.05)
            self.assertEqual(verdict["verdict"], "EQUAL", verdict)
            self.assertEqual(verdict["sha256"], digest)

    def test_a_file_changed_after_delivery_is_detected(self):
        """The hash check: one appended byte flips the verdict to MISMATCH naming
        both digests — the file-level staleness signal."""
        shape = _reference_solid()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "delivered.stl")
            _write_one(shape, "stl", path, 0.05)
            import hashlib

            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            with open(path, "ab") as fh:
                fh.write(b"!")            # the file changes after delivery
            verdict = verify_delivered(path, expected_sha256=digest)
            self.assertEqual(verdict["verdict"], "MISMATCH")
            self.assertIn("changed after delivery", verdict["note"])

    def test_a_missing_delivered_file_is_a_mismatch(self):
        verdict = verify_delivered(os.path.join(tempfile.gettempdir(), "gone-58.stl"),
                                   expected_sha256="0" * 64)
        self.assertEqual(verdict["verdict"], "MISMATCH")
        self.assertIn("gone", verdict["note"])


class DeliveryReportTest(unittest.TestCase):
    @staticmethod
    def _result(verdicts):
        files = [ExportedFile(f"C:/exports/part.{fmt}", f"part.{fmt}", fmt, 1000, "0" * 64,
                              "part", 1, "as_modeled",
                              ({"verdict": v} if v is not None else None))
                 for fmt, v in verdicts]
        return ExportResult(doc="d", files=files, errors=[], notes=[])

    def test_all_verified_is_delivered(self):
        report = delivery_report(self._result([("step", "EQUAL"), ("stl", "EQUAL"),
                                               ("brep", "EQUAL")]))
        self.assertEqual(report["status"], "DELIVERED")
        self.assertEqual(report["verified"], 3)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["skipped"], 0)

    def test_a_mismatch_makes_it_partial_with_the_reason(self):
        report = delivery_report(self._result([("step", "EQUAL"),
                                               ("stl", "MISMATCH")]))
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(report["failed"], 1)
        failed = [r for r in report["files"] if r["status"] == "failed"]
        self.assertEqual(failed[0]["format"], "stl")
        self.assertTrue(failed[0]["reason"])

    def test_unverified_by_design_is_skipped_with_the_reason_never_a_pass(self):
        report = delivery_report(self._result([("3mf", None)]))
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(report["skipped"], 1)
        self.assertIn("no geometry verification by design", report["files"][0]["reason"])

    def test_nothing_created_is_failed(self):
        report = delivery_report(ExportResult(doc="d", errors=["writer failed"]))
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["files_created"], 0)
        self.assertIn("writer failed", report["write_errors"])

    def test_the_report_rides_the_manifest_and_reverifies_from_disk(self):
        """Project.record_delivery persists the report; verify_delivered_exports
        re-checks the delivered files' hashes from disk (the staleness connection)."""
        from freecad.Oscar import project as project_mod

        with tempfile.TemporaryDirectory() as root:
            proj = project_mod.Project(root)
            exports = os.path.join(root, "exports")
            os.makedirs(exports, exist_ok=True)
            good = os.path.join(exports, "model.stl")
            _write_one(_reference_solid(), "stl", good, 0.05)
            import hashlib

            with open(good, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            report = {"status": "DELIVERED", "files_created": 1, "verified": 1,
                      "failed": 0, "skipped": 0, "write_errors": [],
                      "files": [{"file": "exports/model.stl", "format": "stl",
                                 "status": "verified", "reason": "",
                                 "sha256": digest, "bytes": 10}]}
            proj.record_delivery(report)
            verdicts = proj.verify_delivered_exports()
            self.assertEqual(len(verdicts), 1)
            self.assertEqual(verdicts[0]["verdict"], "EQUAL", verdicts)
            with open(good, "ab") as fh:            # the delivered file changes
                fh.write(b"x")
            self.assertEqual(proj.verify_delivered_exports()[0]["verdict"], "MISMATCH")


class RealScanEndToEndTest(unittest.TestCase):
    """The complete workflow for every REGISTERED real scan, plus one synthetic row
    kept separate, plus the registry's missing families reported as missing."""

    ROWS: list[dict] = []

    @classmethod
    def _run_workflow(cls, kind: str, name: str, mesh) -> dict:
        """Scan → reconstruction → verification → save → reopen → export → re-import
        verification. Every stage's evidence lands in the row; a stage that fails
        fails the row honestly (never silently skipped)."""
        row = {"kind": kind, "scan": name,
               "stages": {"reconstruction": None, "save_reopen": None,
                          "export": None, "reimport": None}}
        doc = App.newDocument("e2e_" + name.replace("-", "_").replace(".", "_"))
        try:
            obj = doc.addObject("Mesh::Feature", "Scan")
            obj.Mesh = mesh
            result = reconstruct.reconstruct(doc, obj.Mesh)
            row["stages"]["reconstruction"] = {
                "supported": bool(result.get("supported")),
                "outcome": result.get("outcome"),
                "route": (result.get("meta") or {}).get("route"),
                "hausdorff_mm": next((r.get("value") for r in result.get("deviation") or []
                                     if r.get("id") == "hausdorff"), None)}
            if not result.get("supported"):
                row["status"] = "refused"
                return row
            model = next((o for o in doc.Objects if o.TypeId == "PartDesign::Body"), None)
            if model is None:
                row["status"] = "no_body"
                return row
            volume = float(model.Shape.Volume)
            doc.saveAs(os.path.join(cls._dir, f"{name}.FCStd"))
            path = doc.FileName
            App.closeDocument(doc.Name)
            doc = None
            reopened = App.openDocument(path)
            try:
                body = next((o for o in reopened.Objects if o.TypeId == "PartDesign::Body"), None)
                sheet = next((o for o in reopened.Objects
                              if o.TypeId.startswith("Spreadsheet")), None)
                reopened.recompute()
                volume2 = float(body.Shape.Volume) if body is not None else 0.0
                row["stages"]["save_reopen"] = {
                    "body": body is not None, "parameters_sheet": sheet is not None,
                    "volume_delta_pct": round(100.0 * (volume2 - volume) / max(volume, 1e-9), 6),
                    "features": len(body.Group) if body is not None else 0}
                # the production export frame: shapes are exported in the GLOBAL
                # frame (project_export's contract), never the container-local one
                from freecad.Oscar.project_gui import global_shape

                shape = global_shape(body)
                # verifications read the ISOLATED reference, exactly as the production
                # export loop does: the STL writer meshes `shape` itself, which
                # perturbs its own later bbox queries (the base plate's Y collapsed
                # 19.76 -> 12.0 mm — measured)
                from freecad.Oscar.project_export import _isolated_reference

                iso = _isolated_reference(shape)
                exports, verify = {}, {}
                for fmt in ("step", "stl", "brep"):
                    target = os.path.join(cls._dir, f"{name}.{fmt}")
                    _write_one(shape, fmt, target, 0.05)
                    exports[fmt] = target
                    verify[fmt] = (verify_stl_reimport(target, iso, 0.05)
                                   if fmt == "stl" else verify_reimport(target, iso))
                row["stages"]["export"] = {fmt: os.path.isfile(target)
                                           for fmt, target in exports.items()}
                row["stages"]["reimport"] = {fmt: v.get("verdict") for fmt, v in verify.items()}
                row["export_files"] = exports
                row["export_verify"] = verify
                row["status"] = ("delivered" if all(v == "EQUAL" for v in
                                                    row["stages"]["reimport"].values())
                                 else "export_mismatch")
                return row
            finally:
                App.closeDocument(reopened.Name)
        finally:
            if doc is not None and doc.Name in App.listDocuments():
                App.closeDocument(doc.Name)

    _dir: str = ""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.mkdtemp(prefix="oscar_e2e_")
        registry = scan_registry.load_registry()
        rows = []
        for name in sorted(registry):
            entry = registry[name]
            if entry.get("status") != "registered":
                continue
            try:
                path = scan_registry.load(name)      # re-verifies the digest
            except ValueError as exc:
                rows.append({"kind": "real", "scan": name, "status": "registry_refused",
                             "note": str(exc)[:160]})
                continue
            mesh = Mesh.Mesh(path)
            rows.append(cls._run_workflow("real", name, mesh))
        # the synthetic row, kept separate from the real-scan evidence
        plate = benchparts.parts()["plate"]
        rows.append(cls._run_workflow("synthetic", "synthetic_plate", benchparts.scan(plate["shape"])))
        # the registry's missing families: reported as missing, never as evidence
        for family, state in sorted(scan_registry.REQUIRED_FAMILIES.items()):
            if isinstance(state, dict) and state.get("status") == "missing":
                rows.append({"kind": "real", "scan": None, "family": family,
                             "status": "missing_family", "note": "no registered real scan yet"})
        cls.ROWS = rows

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._dir, ignore_errors=True)

    def test_every_registered_real_scan_completes_the_workflow(self):
        """Every REGISTERED real scan runs scan → reconstruction → verification →
        save → reopen → export → re-import verification and DELIVERS: every export
        re-imports EQUAL (STEP/BREP by equality, STL by mesh deviation)."""
        real = [r for r in self.ROWS if r.get("kind") == "real" and r.get("scan")]
        self.assertTrue(real, "no registered real scan ran at all")
        have_file = [r for r in real if r["status"] != "registry_refused"]
        # a runner without the owner's local scan files gets the honest refusal —
        # the registered scan's path is machine-specific; the delivered proof runs
        # wherever the files exist (the owner's machine)
        if not have_file:
            for row in real:
                self.assertEqual(row["status"], "registry_refused", row)
                self.assertIn("missing at", row["note"])
            raise unittest.SkipTest(
                "the registered real scans live on the owner's machine "
                f"({real[0]['note']})")
        for row in have_file:
            self.assertEqual(row["status"], "delivered", row)
            stages = row["stages"]
            self.assertTrue(stages["reconstruction"]["supported"])
            self.assertEqual(stages["reconstruction"]["outcome"], "verified_parametric")
            reopen = stages["save_reopen"]
            self.assertTrue(reopen["body"])
            self.assertTrue(reopen["parameters_sheet"])
            self.assertLess(abs(reopen["volume_delta_pct"]), 0.01)   # geometry survives
            self.assertGreater(reopen["features"], 0)                # the tree survives
            self.assertTrue(all(stages["export"].values()))
            self.assertEqual(set(stages["reimport"].values()), {"EQUAL"})

    def test_synthetic_rows_are_kept_separate_from_real_scan_rows(self):
        """The synthetic plate runs the same workflow but is labelled synthetic —
        synthetic results never masquerade as real-scan evidence."""
        synthetic = [r for r in self.ROWS if r.get("kind") == "synthetic"]
        self.assertEqual(len(synthetic), 1)
        self.assertEqual(synthetic[0]["scan"], "synthetic_plate")
        self.assertEqual(synthetic[0]["status"], "delivered", synthetic[0])
        kinds = {r["kind"] for r in self.ROWS}
        self.assertIn("real", kinds)
        self.assertIn("synthetic", kinds)

    def test_missing_families_are_reported_not_fabricated(self):
        """A family the registry documents as missing produces an explicit row — no
        unregistered scan is ever counted as verified real-scan evidence."""
        missing = [r for r in self.ROWS if r.get("status") == "missing_family"]
        self.assertGreaterEqual(len(missing), 1)
        for row in missing:
            self.assertIsNone(row.get("scan"))
            self.assertIn("no registered real scan", row["note"])

    def test_the_rows_record_evidence_for_every_stage(self):
        """Each completed row carries the per-stage evidence: the reconstruction's
        outcome and measured deviation, the reopen's volume delta and feature count,
        the export verdicts per format."""
        for row in self.ROWS:
            if row.get("status") == "delivered":
                self.assertIn("hausdorff_mm", row["stages"]["reconstruction"])
                self.assertIsNotNone(row["stages"]["reconstruction"]["hausdorff_mm"])
                self.assertIn("volume_delta_pct", row["stages"]["save_reopen"])
                self.assertIn("stl", row["stages"]["reimport"])
                self.assertIn("deviation_max_mm", row["export_verify"]["stl"])


if __name__ == "__main__":
    unittest.main()
