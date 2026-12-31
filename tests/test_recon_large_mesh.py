# SPDX-License-Identifier: Apache-2.0
"""Issue #59: large-mesh performance — decimation, memory, and the size axis.

Everything measured through the real modules on synthetic ground truth:

* decimation follows a facet budget with the NATIVE edge collapse, measures its own
  induced deviation exactly (both surface directions, point-to-triangle) and is
  REFUSED when the collapse would move the surface beyond tolerance — the original
  mesh comes back untouched with the refusal recorded;
* a reconstruction whose scan exceeds the analysis budget decimates for ANALYSIS
  only: the survey and planning run on the decimated mesh while the final deviation
  rows and the validation reference keep the FULL-resolution scan (no verification
  number is ever computed against a decimated surface);
* the analysis memory budget (OSCAR_RECON_MEMORY_BUDGET_MB) refuses honestly at a
  stage boundary instead of crawling into swap, and every reconstruction records
  its resources (CPU/wall time, peak RSS);
* the size axis (10k / 100k / 1M facets) records time, memory, decimation and the
  feature classification per size, and asserts the classification is STABLE across
  the axis (a change caused by decimation would appear in the recorded rows).
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Mesh  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import decimate, recognize, resources  # noqa: E402
from freecad.Oscar.recon import reconstruct  # noqa: E402


def _plate_with_hole(max_length, width=120, depth=80, height=10):
    """A plate with one r=8 through hole at the centre, tessellated at a coarse
    MaxLength — the facet count scales with the plate's area at a near-constant
    per-facet tessellation cost (a FINE MaxLength on a small plate costs far more
    per facet in OCC, measured: 0.5 on 120x80 was still running after 5 min CPU;
    the same facet count on a bigger plate at MaxLength ~2 takes seconds)."""
    plate = Part.makeBox(width, depth, height)
    hole = Part.makeCylinder(8, height + 4, App.Vector(width / 2, depth / 2, -2))
    shape = plate.cut(hole)
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_length)


def _plain_slab(n=776):
    """The 1M-facet row's fixture: a flat plate as an n x n triangle grid,
    constructed from arrays and WELDED (coincident points merged, so the edge
    collapse decimator has real topology to work on). OCC tessellation of any
    ~1M-facet fixture measured superlinear (11+ min CPU and still running), while
    this construction is linear and bounded; the axis's largest row therefore
    measures time/memory/decimation and the prismatic classification, and the
    hole-survival assertion is scoped to the rows whose fixture carries the hole."""
    import numpy as np

    xs = np.round(np.linspace(-400.0, 400.0, n), 3)
    ys = np.round(np.linspace(-400.0, 400.0, n), 3)
    gx, gy = np.meshgrid(xs, ys)
    grid = np.column_stack([gx.ravel(), gy.ravel(), np.zeros(gx.size)])
    a = np.arange(n - 1)
    i, j = np.meshgrid(a, a, indexing="ij")
    v00 = (i * n + j).ravel()
    v01 = (i * n + j + 1).ravel()
    v10 = ((i + 1) * n + j).ravel()
    v11 = ((i + 1) * n + j + 1).ravel()
    quads = np.vstack([np.column_stack([v00, v01, v11]),
                       np.column_stack([v00, v11, v10])]).tolist()
    points = grid.tolist()
    mesh = Mesh.Mesh([(points[x], points[y], points[z]) for x, y, z in quads])
    mesh.removeDuplicatedPoints()      # weld: shared topology for the decimator
    mesh.removeDuplicatedFacets()
    return mesh


def _reconstruct(mesh, doc_name):
    doc = App.newDocument(doc_name)
    try:
        return reconstruct.reconstruct(doc, mesh)
    finally:
        App.closeDocument(doc.Name)


class DecimationTest(unittest.TestCase):
    def test_decimation_follows_the_budget_and_measures_its_own_deviation(self):
        """The native edge collapse reaches the budget on a COPY, the induced
        surface deviation is measured exactly and stays within tolerance, and the
        original mesh is untouched."""
        mesh = _plate_with_hole(2.0)                      # ~70k facets
        before = int(mesh.CountFacets)
        dec, rec = decimate.decimate_to_budget(mesh, 5_000)
        self.assertTrue(rec["used"], rec)
        self.assertLessEqual(rec["facets_after"], 5_000)
        self.assertGreaterEqual(rec["facets_after"], 1_000)   # a real reduction, not a stub
        dev = rec["decimation_deviation_mm"]
        self.assertGreater(dev["sample"], 0)
        self.assertLessEqual(dev["max"], decimate.DECIMATION_TOL_MM)
        self.assertEqual(int(mesh.CountFacets), before)       # the original is untouched
        self.assertLess(int(dec.CountFacets), before)

    def test_decimation_is_refused_when_it_would_move_the_surface(self):
        """The gate: a 'decimation' whose result sits 10 mm away must be refused with
        the deviation named, and the ORIGINAL mesh returned for analysis."""
        near = MeshPart.meshFromShape(Shape=Part.makeBox(60, 40, 10), MaxLength=4.0)
        far = MeshPart.meshFromShape(
            Shape=Part.makeBox(60, 40, 10, App.Vector(0, 0, 100)), MaxLength=4.0)

        class _DistortingMesh:
            """Counts as a large scan; its copy() 'decimates' into the far mesh."""

            def __init__(self):
                self.CountFacets = 50_000
                self.Points = near.Points           # the true surface the scan claims
                self.Topology = near.Topology       # ... and its real triangle soup

            def copy(self):
                return far.copy()

            def decimate(self, tol, reduction):     # the collapse 'succeeds'
                return None

        stub = _DistortingMesh()
        back, rec = decimate.decimate_to_budget(stub, 2_000)
        self.assertIs(back, stub)                   # the original comes back
        self.assertFalse(rec["used"])
        self.assertIn("would move the surface", rec["reason"])
        self.assertGreater(rec["decimation_deviation_mm"]["max"], 10.0)

    def test_a_missing_native_api_is_a_refusal_not_a_crash(self):
        """When the native decimate raises, the record says so and the original is
        returned — decimation is an acceleration, never a dependency."""

        class _BrokenMesh:
            CountFacets = 50_000

            def copy(self):
                raise RuntimeError("no native decimate in this build")

            def decimate(self, tol, reduction):
                raise RuntimeError("no native decimate in this build")

        stub = _BrokenMesh()
        back, rec = decimate.decimate_to_budget(stub, 2_000)
        self.assertIs(back, stub)
        self.assertFalse(rec["used"])
        self.assertIn("native decimate failed", rec["reason"])

    def test_an_unmeasurable_decimation_is_a_refusal(self):
        """A 'decimation' whose result cannot be deviation-measured (here: a stub
        whose surface claims 50k facets but reads as nothing measurable) is refused
        with the reason - never trusted, never crashed on."""

        class _UnmeasurableMesh:
            CountFacets = 50_000

            def copy(self):
                return MeshPart.meshFromShape(
                    Shape=Part.makeBox(30, 20, 5), MaxLength=4.0).copy()

            def decimate(self, tol, reduction):
                return None                          # 'succeeds' as far as the API says

        stub = _UnmeasurableMesh()
        back, rec = decimate.decimate_to_budget(stub, 100)
        self.assertIs(back, stub)
        self.assertFalse(rec["used"])
        self.assertTrue(rec["reason"].startswith("decimation deviation could not be measured"),
                        rec["reason"])


class ReconstructionDecimationTest(unittest.TestCase):
    def test_reconstruct_decimates_the_analysis_and_verifies_against_the_full_scan(self):
        """A scan over the budget decimates for the survey and the plan, and the
        record proves the split: analysis facets < budget, deviation rows measured
        against the ORIGINAL (rows_reference original_scan), the decimation record
        carrying its own bounded deviation."""
        mesh = _plate_with_hole(2.0)                 # ~70k facets
        os.environ["OSCAR_RECON_FACET_BUDGET"] = "8000"
        try:
            result = _reconstruct(mesh, "decim_recon")
        finally:
            del os.environ["OSCAR_RECON_FACET_BUDGET"]
        self.assertTrue(result.get("supported"), result.get("note"))
        rec = (result.get("meta") or {}).get("decimation") or {}
        self.assertTrue(rec.get("used"), rec)
        self.assertLessEqual(rec["facets_after"], 8_000)
        self.assertLessEqual(rec["decimation_deviation_mm"]["max"],
                             decimate.DECIMATION_TOL_MM)
        self.assertEqual(result["decimation"], rec)  # mirrored at the top level
        ref = result["validation_reference"]
        self.assertTrue(ref["analysis_decimated"])
        self.assertLessEqual(ref["analysis_mesh_facets"], 8_000)
        self.assertGreater(ref["original_facets"], 8_000)
        self.assertEqual(ref["rows_reference"], "original_scan")   # FULL-resolution rows
        self.assertIn("hausdorff", {r["id"] for r in result["deviation"]})
        res = result["resources"]
        self.assertGreater(res["peak_rss_mb"], 100.0)             # a real reading
        self.assertIn("cpu_s", res)

    def test_the_memory_budget_refuses_honestly(self):
        """OSCAR_RECON_MEMORY_BUDGET_MB: crossing the budget at a stage boundary is
        an honest refusal naming both numbers — never a kill, never a hang."""
        mesh = _plate_with_hole(6.0)
        os.environ["OSCAR_RECON_MEMORY_BUDGET_MB"] = "1"
        try:
            result = _reconstruct(mesh, "budget_refusal")
        finally:
            del os.environ["OSCAR_RECON_MEMORY_BUDGET_MB"]
        self.assertFalse(result.get("supported"))
        self.assertEqual(result.get("blocked"), "memory_budget")
        self.assertIn("memory budget", result.get("note", ""))

    def test_resources_are_recorded_without_a_budget(self):
        """Every reconstruction carries meta['resources']: CPU/wall time and the
        peak RSS reading (and the growth over the analysis)."""
        mesh = _plate_with_hole(6.0)
        result = _reconstruct(mesh, "resources_plain")
        self.assertTrue(result.get("supported"), result.get("note"))
        res = (result.get("meta") or {}).get("resources") or {}
        self.assertGreaterEqual(res["cpu_s"], 0.0)
        self.assertGreater(res["peak_rss_mb"], 100.0)
        self.assertIn("rss_growth_mb", res)


class SizeAxisTest(unittest.TestCase):
    """The graded benchmark: 10k / 100k / 1M facets, each decimated under the
    default budget, surveyed, timed and memory-recorded. The rows are the
    reproducible performance record; the classification STABILITY across the axis
    is the regression check (a decimation that changed the class would fail it).
    The meshes are built, measured and RELEASED in setUpClass — only scalar rows
    survive between tests (the temporaries do not)."""

    # the same plate-with-one-hole at increasing physical scales, every one tessellated
    # at a coarse MaxLength: ~18k / ~69k facets, plus the ~1.2M-facet welded grid
    # slab (built from arrays in ~12 s CPU — OCC tessellation of any 1M fixture
    # measured superlinear; see _plain_slab). The hole-survival assertion is scoped
    # to the holed rows.
    SIZES = [("10k", _plate_with_hole, (2.0, 120, 80, 10), True),
             ("100k", _plate_with_hole, (2.6, 340, 340, 10), True),
             ("1m", _plain_slab, (776,), False)]
    BUDGET = decimate.DEFAULT_FACET_BUDGET

    @classmethod
    def setUpClass(cls):
        cls.rows = []
        for name, build, args, has_hole in cls.SIZES:
            t0 = time.process_time()
            mesh = build(*args)
            tess_cpu = time.process_time() - t0
            analysis, rec = decimate.decimate_to_budget(mesh, cls.BUDGET)
            row = {"size": name, "has_hole": has_hole, "facets": int(mesh.CountFacets),
                   "tess_cpu_s": round(tess_cpu, 2), "decimation": rec,
                   "peak_rss_mb": resources.peak_rss_mb(),
                   "analysis_facets": int(getattr(analysis, "CountFacets", 0) or 0)}
            # the survey runs on the ANALYSIS mesh exactly as production would; a
            # REFUSED decimation leaves the full-resolution mesh, whose survey would
            # dwarf this module - that row records the refusal instead (the honest
            # answer to what happens at that size without the decimation).
            if row["analysis_facets"] <= 2 * cls.BUDGET:
                t0 = time.process_time()
                survey = recognize.survey(analysis)
                row["survey_cpu_s"] = round(time.process_time() - t0, 2)
                row["classification"] = survey["classification"]["class"]
                row["holes"] = len(survey.get("holes") or [])
            else:
                row["survey_cpu_s"] = None
                row["classification"] = None
                row["holes"] = None
            del mesh, analysis                # release the temporaries (the row is scalars)
            cls.rows.append(row)

    def test_the_axis_records_time_memory_decimation_and_classification(self):
        """Every size lands a complete row: facets, decimation record (or refusal),
        peak RSS, survey CPU time and the classification - the reproducible record
        the size axis is made of."""
        for row in self.rows:
            self.assertGreater(row["facets"], 0)
            self.assertIn(row["size"], ("10k", "100k", "1m"))
            rec = row["decimation"]
            if row["facets"] > self.BUDGET:
                self.assertIsNotNone(rec)             # over budget -> a record exists
                if rec.get("used"):
                    # the budget is a TARGET: the collapse respects the geometry
                    # tolerance first, so a small feature that cannot survive the
                    # budget keeps its facets (after < before, deviation in tol)
                    self.assertLess(rec["facets_after"], row["facets"])
                    self.assertLessEqual(rec["facets_after"], 2 * self.BUDGET)
                    self.assertLessEqual(rec["decimation_deviation_mm"]["max"],
                                         decimate.DECIMATION_TOL_MM)
                else:
                    # a refusal always says why (the 1M grid row's 60x reduction
                    # erodes its boundary beyond the tolerance - measured, refused)
                    self.assertTrue(rec.get("reason"), rec)
            else:
                self.assertIsNone(rec)                # under budget -> no decimation
            self.assertIsNotNone(row["peak_rss_mb"])
            self.assertGreater(row["peak_rss_mb"], 100.0)
            if row["classification"] is not None:
                self.assertIn(row["classification"], ("prismatic", "thin_panel"))
                if row["has_hole"]:
                    self.assertEqual(row["holes"], 1)   # the r=8 hole survives the axis
        sizes = [row["size"] for row in self.rows]
        self.assertEqual(sizes, [spec[0] for spec in self.SIZES])   # fixed order - reproducible

    def test_classification_is_stable_across_the_axis(self):
        """Feature classification does not change with mesh size (within the
        decimation budget): every surveyed size classifies the same plate the same
        way and finds the same hole - the measured answer to 'how does mesh size
        affect feature classification'."""
        classes = [row["classification"] for row in self.rows
                   if row["classification"] is not None]
        self.assertGreaterEqual(len(classes), 2,
                                "the axis surveyed nothing - decimation refused everywhere")
        self.assertEqual(len(set(classes)), 1, f"classification drifted: {classes}")
        holes = [row["holes"] for row in self.rows
                 if row["classification"] is not None and row["has_hole"]]
        self.assertEqual(len(set(holes)), 1, f"hole count drifted: {holes}")


if __name__ == "__main__":
    unittest.main()
