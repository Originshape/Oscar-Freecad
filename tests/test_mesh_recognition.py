# SPDX-License-Identifier: Apache-2.0
"""Mesh-side recognition of slots, pockets, ribs and symmetry (issue #56), with
structured per-feature confidence — measured on SYNTHETIC ground truth through the
real ``recognize.survey``.

Every detector is evidence-gated: a slot needs its two tangent flanks, a pocket
needs its inset floor + wall band, a rib needs cap AND base, a symmetry needs >= 80%
of the bores to map onto same-radius bores. The false-positive fixtures (a plain
slab, two bare bores, an asymmetric bore set) prove the gates: nothing is
recognized without the evidence. FreeCAD console run; read-only on the meshes."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import recognize  # noqa: E402

V = App.Vector


def _mesh(shape, max_edge=1.0):
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge)


def _survey(mesh, size):
    return recognize.survey(mesh, diag={"size_mm": list(size)})


class MeshRecognitionTest(unittest.TestCase):
    def _plate(self, dx=60.0, dy=30.0, dz=8.0):
        return Part.makeBox(dx, dy, dz, V(0, 0, 0))

    def test_a_slotted_plate_yields_one_slot_with_measured_dimensions(self):
        """A through slot = two tangent bores + two flanks: exactly one slot record
        with the measured radius, width (2r), length (centre distance + 2r) and
        through=True."""
        plate = self._plate()
        ends = Part.makeCylinder(4.0, 20.0, V(22.0, 15.0, -6.0), V(0, 0, 1))
        ends = ends.fuse(Part.makeCylinder(4.0, 20.0, V(38.0, 15.0, -6.0), V(0, 0, 1)))
        ends = ends.fuse(Part.makeBox(16.0, 8.0, 20.0, V(22.0, 11.0, -6.0)))
        slotted = plate.cut(ends)
        got = _survey(_mesh(slotted), (60.0, 30.0, 8.0))
        self.assertEqual(len(got["slots"]), 1, got["slots"])
        slot = got["slots"][0]
        self.assertAlmostEqual(slot["radius_mm"], 4.0, delta=0.4)
        self.assertAlmostEqual(slot["width_mm"], 8.0, delta=0.8)
        self.assertAlmostEqual(slot["length_mm"], 24.0, delta=1.0)   # 16 + 2r
        self.assertTrue(slot["through"])
        self.assertIn("confidence_detail", slot)
        self.assertGreaterEqual(slot["confidence_detail"]["facets"], 8)

    def test_two_bare_bores_are_not_a_slot(self):
        """Two bores without flank evidence are two bores: no slot record (the
        plate's own faces are never tangent to the bores)."""
        plate = self._plate()
        bores = Part.makeCylinder(4.0, 20.0, V(12.0, 8.0, -6.0), V(0, 0, 1))
        bores = bores.fuse(Part.makeCylinder(4.0, 20.0, V(48.0, 22.0, -6.0), V(0, 0, 1)))
        holed = plate.cut(bores)
        got = _survey(_mesh(holed), (60.0, 30.0, 8.0))
        self.assertGreaterEqual(len(got["holes"]), 2)
        self.assertEqual(got["slots"], [], got["slots"])
        self.assertEqual(got["pockets"], [])
        self.assertEqual(got["ribs"], [])

    def test_a_plain_slab_has_no_slots_pockets_ribs_or_symmetry(self):
        """The false-positive gate: a plain box recognizes nothing new — its
        equal-area face pairs are neither pocket nor rib, and with no bores there
        is no symmetry to report."""
        got = _survey(_mesh(self._plate(60.0, 40.0, 6.0)), (60.0, 40.0, 6.0))
        self.assertEqual(got["slots"], [])
        self.assertEqual(got["pockets"], [])
        self.assertEqual(got["ribs"], [])
        self.assertEqual(got["symmetry"], [])

    def test_a_pocket_is_recognized_with_depth_walls_and_inset(self):
        """A rectangular pocket: the inset floor parallel to (and smaller than) its
        surround at a measurable depth, with wall planes in the band — one record."""
        base = Part.makeBox(60.0, 40.0, 15.0, V(0, 0, 0))
        cutbox = Part.makeBox(30.0, 20.0, 10.0, V(15.0, 10.0, 7.0))
        pocketed = base.cut(cutbox)
        got = _survey(_mesh(pocketed, 1.2), (60.0, 40.0, 15.0))
        self.assertEqual(len(got["pockets"]), 1, got["pockets"])
        pocket = got["pockets"][0]
        self.assertAlmostEqual(pocket["depth_mm"], 8.0, delta=0.6)   # 15 - 7
        self.assertAlmostEqual(pocket["floor_area_mm2"], 600.0, delta=60.0)
        self.assertGreaterEqual(pocket["walls"], 2)
        self.assertIn("confidence_detail", pocket)

    def test_a_rib_is_recognized_with_thickness_rise_and_base(self):
        """A thin wall standing on a base: thickness (the parallel side pair),
        rise (the sides' extent along the cap normal), cap and base areas — one
        record; a plain slab never qualifies (no cap with a larger parallel base)."""
        base = Part.makeBox(60.0, 20.0, 5.0, V(0, 0, 0))
        rib = Part.makeBox(40.0, 6.0, 18.0, V(10.0, 7.0, 5.0))
        ribbed = base.fuse(rib)
        got = _survey(_mesh(ribbed, 1.2), (60.0, 20.0, 23.0))
        self.assertEqual(len(got["ribs"]), 1, got["ribs"])
        rec = got["ribs"][0]
        self.assertAlmostEqual(rec["thickness_mm"], 6.0, delta=0.5)
        self.assertAlmostEqual(rec["rise_mm"], 18.0, delta=0.8)
        self.assertGreaterEqual(rec["base_area_mm2"], 2.0 * rec["cap_area_mm2"])
        self.assertIn("confidence_detail", rec)

    def test_mirror_and_rotational_symmetry_of_a_bore_pattern(self):
        """Four bores on a rectangle: mirror symmetry about both mid-planes and
        2-fold rotational symmetry about the shared axis — all radius-checked."""
        plate = Part.makeBox(60.0, 40.0, 6.0, V(0, 0, 0))
        bores = None
        for (x, y) in ((15.0, 10.0), (45.0, 10.0), (15.0, 30.0), (45.0, 30.0)):
            c = Part.makeCylinder(3.0, 20.0, V(x, y, -7.0), V(0, 0, 1))
            bores = c if bores is None else bores.fuse(c)
        symmetric = plate.cut(bores)
        got = _survey(_mesh(symmetric, 1.2), (60.0, 40.0, 6.0))
        self.assertGreaterEqual(len(got["holes"]), 4)
        mirrors = [s for s in got["symmetry"] if s["kind"] == "mirror"]
        rotations = [s for s in got["symmetry"] if s["kind"] == "rotational"]
        self.assertGreaterEqual(len(mirrors), 1, got["symmetry"])
        self.assertGreaterEqual(len(rotations), 1)
        self.assertGreaterEqual(rotations[0]["order"], 2)
        for s in got["symmetry"]:
            self.assertGreaterEqual(s["score"], 0.8)
            self.assertIn("confidence_detail", s)

    def test_an_asymmetric_bore_pattern_reports_no_symmetry(self):
        """Three bores off-pattern: no mirror, no rotational record — symmetry is
        never invented."""
        plate = self._plate(60.0, 40.0, 6.0)
        bores = None
        for (x, y) in ((10.0, 10.0), (35.0, 15.0), (45.0, 32.0)):
            c = Part.makeCylinder(3.0, 20.0, V(x, y, -7.0), V(0, 0, 1))
            bores = c if bores is None else bores.fuse(c)
        asymmetric = plate.cut(bores)
        got = _survey(_mesh(asymmetric, 1.2), (60.0, 40.0, 6.0))
        self.assertEqual(got["symmetry"], [], got["symmetry"])

    def test_every_recognized_feature_carries_structured_confidence(self):
        """Holes, cylinders and planes each carry a ``confidence_detail`` with the
        fit verdict, the support class and the facet count — issue #56's
        per-feature confidence semantics."""
        plate = Part.makeBox(60.0, 40.0, 6.0, V(0, 0, 0))
        bore = Part.makeCylinder(3.0, 20.0, V(30.0, 20.0, -7.0), V(0, 0, 1))
        got = _survey(_mesh(plate.cut(bore), 1.2), (60.0, 40.0, 6.0))
        for h in got["holes"]:
            self.assertIn("confidence_detail", h)
            self.assertIn(h["confidence_detail"]["fit"], ("high", "medium"))
        for r in got["regions"]:
            if r["type"] in ("plane", "cylinder"):
                self.assertIn("confidence_detail", r)
                self.assertIn(r["confidence_detail"]["support"],
                              ("adequate", "thin", "minimal"))
                self.assertIsInstance(r["confidence_detail"]["facets"], int)


class ConfidenceDimensionsTest(unittest.TestCase):
    """Workstream B (reconstruction-intelligence campaign): the separated
    confidence dimensions — geometric fit, feature recognition, design intent,
    construction, validation — each with its own evidence, never a blended
    number, and never borrowing credibility across dimensions."""

    DIMENSIONS = {"geometric_fit", "recognition", "design_intent",
                  "construction", "validation"}

    def _slotted(self):
        plate = Part.makeBox(60.0, 30.0, 8.0, V(0, 0, 0))
        ends = Part.makeCylinder(4.0, 20.0, V(22.0, 15.0, -6.0), V(0, 0, 1))
        ends = ends.fuse(Part.makeCylinder(4.0, 20.0, V(38.0, 15.0, -6.0), V(0, 0, 1)))
        ends = ends.fuse(Part.makeBox(16.0, 8.0, 20.0, V(22.0, 11.0, -6.0)))
        return _survey(_mesh(plate.cut(ends)), (60.0, 30.0, 8.0))

    def _symmetric(self):
        plate = Part.makeBox(60.0, 40.0, 6.0, V(0, 0, 0))
        bores = None
        for (x, y) in ((15.0, 10.0), (45.0, 10.0), (15.0, 30.0), (45.0, 30.0)):
            c = Part.makeCylinder(3.0, 20.0, V(x, y, -7.0), V(0, 0, 1))
            bores = c if bores is None else bores.fuse(c)
        return _survey(_mesh(plate.cut(bores), 1.2), (60.0, 40.0, 6.0))

    def test_every_recognized_feature_carries_separated_dimensions(self):
        got = self._slotted()
        slot = got["slots"][0]
        self.assertEqual(set(slot["confidence_dimensions"]), self.DIMENSIONS)
        dims = slot["confidence_dimensions"]
        self.assertEqual(dims["geometric_fit"]["status"], "within_gate")
        self.assertGreaterEqual(dims["geometric_fit"]["rms_mm"], 0.0)
        self.assertEqual(dims["recognition"]["status"], "supported")
        self.assertTrue(dims["recognition"]["evidence"])
        self.assertEqual(dims["recognition"]["facets"],
                         slot["confidence_detail"]["facets"])

    def test_design_intent_is_independent_of_geometric_fit(self):
        slot = self._slotted()["slots"][0]["confidence_dimensions"]
        mirror = next(s for s in self._symmetric()["symmetry"]
                      if s["kind"] == "mirror")["confidence_dimensions"]
        # the slot's geometry is a within-gate fit, yet it claims NO design intent;
        # the mirror relationship IS design intent on the same kind of evidence
        self.assertEqual(slot["geometric_fit"]["status"], "within_gate")
        self.assertEqual(slot["design_intent"]["status"], "not_assessed_by_recognition")
        self.assertEqual(mirror["design_intent"]["status"], "supported")
        self.assertIn("mirror", mirror["design_intent"]["evidence"])

    def test_recognition_confidence_does_not_imply_construction(self):
        for got in (self._slotted(), self._symmetric()):
            records = got["slots"] + got["pockets"] + got["ribs"] + got["symmetry"]
            for record in records:
                dims = record["confidence_dimensions"]
                self.assertEqual(dims["construction"]["status"],
                                 "not_assessed_by_recognition", record["kind"])
                self.assertIn("capability check",
                              dims["construction"]["note"])
                self.assertEqual(dims["validation"]["status"],
                                 "not_assessed_by_recognition", record["kind"])
                self.assertIn("never a confidence", dims["validation"]["note"])

    def test_confidence_detail_is_preserved_unchanged(self):
        slot = self._slotted()["slots"][0]
        detail = slot["confidence_detail"]
        self.assertIn(detail["fit"], {"within_gate", "above_gate"})
        self.assertIn(detail["support"], {"adequate", "thin", "minimal"})
        self.assertIn("facets", detail)          # the issue #56 contract stands


if __name__ == "__main__":
    unittest.main()
