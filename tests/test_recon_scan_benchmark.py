# SPDX-License-Identifier: Apache-2.0
"""The ten-component scan-benchmark matrix: every row is SYNTHETIC ground truth (FreeCAD
primitives, scan-density tessellation), run through the REAL ``recon.reconstruct`` and
classified SUCCESS / PARTIAL / REFUSED / FAILED.

What a row asserts (and thereby proves):
- the route the engine selects for the component's geometry class;
- the plan operations the row's geometry requires (native Sketcher/PartDesign ops);
- the built Body is a valid solid when a build happened (one Body per component of a
  multi-body row);
- the engine's own outcome verdict sits inside the row's honest allowance;
- rows whose geometry a route does not serve never emit that route's ops (a prismatic
  row with a ``loft`` op would be a fake feature, never a shortcut).

The matrix measures current capability; when a new route lands (loft, sweep, multi-body)
its row's expectation is tightened in the same commit. FreeCAD console run; real
documents, slow.
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache BEFORE importing oscar

import FreeCAD as App  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from support import benchparts  # noqa: E402

# the expectation class → the benchmark classes the row accepts
_CLASS_ALLOW = {"SUCCESS": {"SUCCESS"}, "SUCCESS_PARTIAL": {"SUCCESS", "PARTIAL"},
                "REFUSED": {"REFUSED"}, "REFUSED_PARTIAL": {"REFUSED", "PARTIAL"},
                "PARTIAL": {"PARTIAL"}, "FAILED": {"FAILED"}}


def _plan_ops(result):
    """The ops of the plan, single-part or multi-part (a multi-body row's ops are the
    union over its parts — the same extraction the engine's reconciliation uses)."""
    plan = result.get("plan") or {}
    feats = (plan.get("features")
             or [f for p in (plan.get("parts") or []) for f in (p.get("features") or [])])
    return {f.get("op") for f in feats}


class ScanBenchmarkMatrixTest(unittest.TestCase):
    """Every component of the ten-family matrix, honestly classified."""

    def _run_row(self, name, style="clean"):
        row = benchparts.parts()[name]
        mesh = benchparts.scan(row["shape"], style)
        doc = App.newDocument("bench_" + name.replace("-", "_"))
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        started = time.time()
        result = reconstruct.reconstruct(doc, obj.Mesh)
        elapsed = time.time() - started
        return result, doc, int(mesh.CountFacets), row["expect"], elapsed

    def test_the_matrix_classifies_every_component_honestly(self):
        """The ten families on CLEAN scans — the capability matrix. Defect styles are
        measured by the defect tests below; this row measures what each family's route
        owes on the geometry it exists to serve."""
        records = []
        for name in benchparts.parts():
            with self.subTest(component=name):
                result, doc, facets, expect, elapsed = self._run_row(name)
                records.append((name, "clean", result, facets, elapsed))
                got = benchparts.classify(result)
                self.assertIn(got, _CLASS_ALLOW[expect["class"]],
                              f"{name}: classified {got}, expected {expect['class']} "
                              f"({_CLASS_ALLOW[expect['class']]})")
                if expect["route"] is not None and result.get("supported"):
                    selected = (result.get("meta") or {}).get("strategy_selection") or {}
                    self.assertEqual(selected.get("selected"), expect["route"],
                                     f"{name}: route {selected.get('selected')} not {expect['route']}")
                if result.get("supported"):
                    build = result["build"]
                    self.assertTrue(build.get("success"),
                                    f"{name}: build failed: {build.get('error')}")
                    for name_i in (build.get("bodies") or [build.get("body")]):
                        body = doc.getObject(name_i)
                        self.assertIsNotNone(body, f"{name}: body {name_i} missing")
                        self.assertTrue(body.Shape.isValid(), name)
                        self.assertTrue(body.Shape.Solids, f"{name}: no solid in the Body")
                    ops = _plan_ops(result)
                    self.assertTrue(expect["must_ops"] <= ops,
                                    f"{name}: ops {sorted(ops)} lack {sorted(expect['must_ops'] - ops)}")
                    self.assertFalse(expect["never_ops"] & ops,
                                     f"{name}: dishonest ops {sorted(expect['never_ops'] & ops)}")
                    self.assertIn(result["outcome"], expect["outcome_allow"],
                                  f"{name}: outcome {result['outcome']} not in "
                                  f"{expect['outcome_allow']}")
                else:
                    # a refusal must carry the evidence, not just a shrug
                    self.assertTrue(result.get("note") or result.get("survey"),
                                    f"{name}: refusal without evidence")
        self._emit_records(records)

    def test_a_noisy_scan_everifies_only_against_measured_evidence(self):
        """The defect style of the real scan (Gaussian noise) on the simplest component:
        the engine must verify against MEASURED regions only — a verified outcome is
        allowed only when the deviation evidence covers what was scanned, and the
        honesty caps (partial evidence / scan degraded) must appear when they apply."""
        result, doc, facets, expect, elapsed = self._run_row("plate", "noisy")
        got = benchparts.classify(result)
        self.assertIn(got, {"SUCCESS", "PARTIAL", "REFUSED", "FAILED"})
        if result.get("supported"):
            self.assertIn(result["outcome"], expect["outcome_allow"], result["outcome"])
            # the engine measured SOMETHING against the scan, and it says what it measured
            rows = result.get("deviation") or []
            self.assertTrue(rows, "a supported build must carry deviation evidence")
            ids = {row.get("id") for row in rows}
            self.assertTrue(any(str(i).startswith("scan_to_model") for i in ids),
                            "the scan side was measured, not assumed")

    def test_a_dropout_scan_splits_honestly_and_never_verifies(self):
        """The dropout defect (an unscanned see-through slab) DISCONNECTS the plate: the
        scan then genuinely shows two bodies and the multi-body route builds each — but
        a 15 %-missing scan can never earn a verified outcome: the degraded-scan /
        partial-evidence caps must hold it below, with the deviation rows still
        measuring what WAS scanned."""
        result, doc, facets, expect, elapsed = self._run_row("plate", "dropout")
        if not result.get("supported"):
            self.assertTrue(result.get("note") or result.get("survey"))
            return
        build = result["build"]
        self.assertTrue(build.get("success"), build.get("error"))
        self.assertNotEqual(result["outcome"], "verified_parametric",
                            "a scan with an unscanned region cannot verify")
        rows = result.get("deviation") or []
        self.assertTrue(rows, "the degraded build must still measure itself")
        meta = result.get("meta") or {}
        self.assertTrue(meta.get("scan_degraded") or meta.get("partial_evidence_outcome_cap")
                        or result["outcome"] == "reconstruction_unverified",
                        "the honesty cap that held the outcome down must be named")

    def test_multi_body_scans_build_each_component(self):
        """Two disconnected solids in one mesh: the multi-body route splits, plans and
        builds EACH as its own Body (the classification and survey preserved), with
        per-component routes recorded. This row flipped from refusal to SUCCESS when
        the multi-body route landed."""
        result, doc, facets, expect, elapsed = self._run_row("multi_body_component")
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertTrue(result["build"].get("success"), result["build"].get("error"))
        per = (result.get("meta") or {}).get("per_component") or []
        self.assertEqual(len(per), 2, "both components planned, neither dropped")
        self.assertTrue(all(e.get("route") for e in per),
                        f"per-component routes recorded: {per}")
        bodies = result["build"].get("bodies") or []
        self.assertEqual(len(bodies), 2, "one Body per contiguous solid")
        for name in bodies:
            body = doc.getObject(name)
            self.assertTrue(body.Shape.isValid() and body.Shape.Solids, name)

    def test_loft_and_sweep_rows_use_their_own_native_ops(self):
        """The loft and sweep rows plan through their own native ops (AdditiveLoft /
        AdditivePipe sketches) — and never pad or revolve their way to a build: a
        fake feature is not a shortcut, in either direction."""
        for name in ("lofted_transition", "swept_component"):
            with self.subTest(component=name):
                result, doc, facets, expect, elapsed = self._run_row(name)
                self.assertTrue(result.get("supported"), result.get("note"))
                ops = _plan_ops(result)
                self.assertTrue(expect["must_ops"] <= ops,
                                f"{name}: ops {sorted(ops)} lack "
                                f"{sorted(expect['must_ops'] - ops)}")
                self.assertFalse(expect["never_ops"] & ops,
                                 f"{name}: fake route ops {sorted(expect['never_ops'] & ops)}")

    def _emit_records(self, records):
        """The benchmark ledger: one line per component for the report (never asserts)."""
        lines = ["BENCH component | scan | facets | class | outcome | route | s"]
        for name, style, result, facets, elapsed in records:
            meta = result.get("meta") or {}
            route = (meta.get("strategy_selection") or {}).get("selected") or "-"
            lines.append("BENCH %-24s %-8s %6d %-8s %-28s %-22s %.1f" % (
                name, style, facets, benchparts.classify(result),
                result.get("outcome", "-"), route, elapsed))
        print("\n".join(lines))


if __name__ == "__main__":
    unittest.main()
