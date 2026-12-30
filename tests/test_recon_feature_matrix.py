"""The feature / fixture acceptance matrix: what the engine actually does with each simple feature
class, measured on synthetic scans (FreeCAD primitives, tessellated like an imported mesh) through the
REAL ``recon.reconstruct`` — recognised plan ops, native build, Body validity and the earned outcome.

A row asserts what is SUPPORTED and verified today, and — for a class the engine does not model —
that the outcome stays honest (never ``verified``) and the report names it. Nothing here claims a
class the matrix does not show. FreeCAD console run; it builds real documents, so it is slow."""

import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache BEFORE importing oscar

import FreeCAD as App  # noqa: E402
import Mesh  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402

V = App.Vector
VERIFIED = "verified_parametric"
DENSE = ("tray_open_top_thin_walls", "channel_open_ends", "slot_open_to_edge", "three_slots_in_a_row",
         "hole_grid_3x2", "countersunk_hole_90deg", "conical_boss", "spherical_dome_boss", "tapered_hole_cone",
         "ramp_with_filleted_vertical_edges", "freeform_ellipsoid_bump")
NOT_VERIFIED = ("reconstruction_unverified", "partially_verified_parametric")


def _box(w, d, h):
    return Part.makeBox(w, d, h)


def _obround(x0, x1, y, r, z, h):
    """A slot tool: straight sides from x0 to x1 closed by half circles of radius r, from z up h."""
    return (Part.makeBox(x1 - x0, 2 * r, h, V(x0, y - r, z))
            .fuse(Part.makeCylinder(r, h, V(x0, y, z)))
            .fuse(Part.makeCylinder(r, h, V(x1, y, z))))


def _hex_prism(x, y, z, across_flats=6.0, height=5.5):
    r = across_flats / math.sqrt(3.0)
    pts = [V(x + r * math.cos(math.radians(30 + 60 * k)), y + r * math.sin(math.radians(30 + 60 * k)), z)
           for k in range(6)]
    return Part.Face(Part.makePolygon(pts + [pts[0]])).extrude(V(0, 0, height))


def fixtures() -> dict:
    """name -> (shape, required ops, forbidden ops, outcomes the row accepts)."""
    b = _box(60, 40, 10)
    vertical = [e for e in b.Edges if abs(abs(e.Vertex1.Z - e.Vertex2.Z)) > 1e-6]
    holes = _box(60, 40, 10)
    for x, y in ((15, 10), (45, 10), (15, 30), (45, 30)):
        holes = holes.cut(Part.makeCylinder(4, 30, V(x, y, -10)))
    through_slot = _box(60, 40, 10).cut(_obround(15, 45, 20, 4, -10, 30))
    # the slot's opening edge on the top face: its edges lying in z = 10, inside the slot's footprint
    top_slot_edges = [e for e in through_slot.Edges
                      if abs(e.Vertex1.Z - 10) < 1e-6 and abs(e.Vertex2.Z - 10) < 1e-6
                      and 10 < e.CenterOfMass.x < 50 and 15 < e.CenterOfMass.y < 25]
    chamfered_slot = through_slot.makeChamfer(1.5, top_slot_edges)
    blind_slot = _box(60, 40, 10).cut(_obround(15, 45, 20, 4, 4, 6))
    hex_bore = (_box(60, 40, 10).cut(Part.makeCylinder(1.7, 30, V(30, 20, -10)))
                .cut(_hex_prism(30, 20, 4.5)))
    # an inclined wall along the bottom-front edge (its plane is 29 deg from the plate normal)
    wedge = Part.Face(Part.makePolygon([V(-5, -1, -1), V(-5, 8, -1), V(-5, -1, 4), V(-5, -1, -1)])) \
        .extrude(V(70, 0, 0))
    inclined = _box(60, 40, 10).cut(wedge)
    tray = _box(60, 40, 20).cut(Part.makeBox(56, 36, 18, V(2, 2, 2)))
    channel = _box(60, 40, 12).cut(Part.makeBox(60, 32, 10, V(0, 4, 2)))   # walls 4, floor 2, ends open
    open_slot = _box(60, 40, 6).cut(Part.makeBox(8, 30, 20, V(26, -5, -10)).fuse(
        Part.makeCylinder(4, 20, V(30, 25, -10))))
    slot_row = _box(60, 40, 10)
    for cx in (15, 30, 45):
        slot_row = slot_row.cut(_obround(cx - 4, cx + 4, 20, 3, -10, 30))
    grid = _box(60, 40, 10)
    for x in (15, 30, 45):
        for y in (13, 27):
            grid = grid.cut(Part.makeCylinder(3, 30, V(x, y, -10)))
    countersunk = _box(60, 40, 8).cut(Part.makeCylinder(4, 30, V(30, 20, -10))).cut(
        Part.makeCone(0, 7, 7, V(30, 20, 1)))
    # classes outside the matrix: recognised where the survey can, never modelled, never called verified
    outside = {
        "conical_boss": _box(60, 40, 10).fuse(Part.makeCone(8, 0, 8, V(30, 20, 10))),
        "spherical_dome_boss": _box(60, 40, 10).fuse(Part.makeSphere(8, V(30, 20, 10), V(0, 0, 1), 0, 90, 360)),
        "tapered_hole_cone": _box(60, 40, 10).cut(Part.makeCone(3, 6, 8, V(30, 20, 2))),
    }
    ramp = Part.Face(Part.makePolygon([V(0, 0, 0), V(40, 0, 0), V(40, 0, 12), V(0, 0, 4), V(0, 0, 0)])).extrude(V(0, 30, 0))
    outside["ramp_with_filleted_vertical_edges"] = ramp.makeFillet(
        2.0, [e for e in ramp.Edges if abs(abs(e.Vertex1.Z - e.Vertex2.Z)) > 1e-6])
    m = App.Matrix()
    m.scale(1.6, 1.0, 0.55)
    bump = Part.makeSphere(8, V(0, 0, 0), V(0, 0, 1), 0, 90, 360).transformGeometry(m)
    bump.translate(V(30, 20, 10))
    outside["freeform_ellipsoid_bump"] = _box(60, 40, 10).fuse(bump)
    rows = {
        "plate": (_box(60, 40, 10), {"sketch", "pad"}, {"hole", "pocket"}, [VERIFIED]),
        "plate_4_through_holes": (holes, {"sketch", "pad", "hole"}, {"pocket"}, [VERIFIED]),
        "plate_blind_hole": (_box(60, 40, 10).cut(Part.makeCylinder(6, 6, V(30, 20, 4))),
                             {"sketch", "pad", "hole"}, set(), [VERIFIED]),
        "plate_boss": (_box(60, 40, 10).fuse(Part.makeCylinder(10, 8, V(30, 20, 10))),
                       {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        "stepped_block": (_box(60, 40, 10).fuse(_box(40, 40, 10).translate(V(10, 0, 10))),
                          {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        "plate_pocket": (_box(60, 40, 10).cut(_box(30, 20, 5).translate(V(15, 10, 5))),
                         {"sketch", "pad", "pocket"}, {"hole"}, [VERIFIED]),
        # a through slot is a native Sketcher profile (2 lines + 2 arcs) and a through Pocket
        "plate_through_slot": (through_slot, {"sketch", "pad", "pocket"}, {"hole"}, [VERIFIED]),
        "plate_blind_slot": (blind_slot, {"sketch", "pad", "pocket"}, {"hole"}, [VERIFIED]),
        # the slot's opening edge on ONE face carries a 1.5 mm chamfer: a native Chamfer on exactly
        # those edges (rule edges_of_feature:<cut>@<plane>)
        "plate_slot_chamfered": (chamfered_slot, {"sketch", "pad", "pocket", "chamfer"}, {"hole"}, [VERIFIED]),
        # a small through bore under a hexagonal recess: the bore reopens by measured sections, the
        # recess is a native Pocket of the measured hexagon
        "plate_hex_recess_bore": (hex_bore, {"sketch", "pad", "hole", "pocket"}, set(), [VERIFIED]),
        # an inclined wall along the bottom-front edge is a native Pocket of its end triangle (measured
        # in the campaign of 2026-11-30: verified on this row's coarse mesh and on dense meshes alike;
        # the fixture families live in tests/test_recon_inclined.py)
        "plate_inclined_wall": (inclined, {"sketch", "pad", "pocket"}, {"hole"}, [VERIFIED]),
        # --- realistically meshed rows (edges at most 1.5 mm, like a scanned part): the feature audit
        "tray_open_top_thin_walls": (tray, {"sketch", "pad", "pocket"}, {"hole"}, [VERIFIED]),
        "channel_open_ends": (channel, {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        "slot_open_to_edge": (open_slot, {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        "three_slots_in_a_row": (slot_row, {"sketch", "pad", "pocket"}, set(), [VERIFIED]),
        "hole_grid_3x2": (grid, {"sketch", "pad", "hole", "linear_pattern"}, set(), [VERIFIED]),
        "countersunk_hole_90deg": (countersunk, {"sketch", "pad", "hole"}, {"pocket"}, [VERIFIED]),
        "plate_counterbore": (_box(60, 40, 10).cut(Part.makeCylinder(4, 30, V(30, 20, -10))).cut(
            Part.makeCylinder(8, 5, V(30, 20, 5))), {"sketch", "pad", "hole"}, set(), [VERIFIED]),
        "stepped_shaft": (Part.makeCylinder(10, 30, V(0, 0, 0)).fuse(Part.makeCylinder(15, 15, V(0, 0, 0))),
                          {"sketch", "revolution"}, {"hole"}, [VERIFIED]),
        "thin_panel": (_box(80, 50, 2), {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        # a fillet / chamfer on vertical edges is carried by the OUTLINE PROFILE (arcs / chamfer
        # lines in the base sketch), not by a native dressing op: right geometry, no Fillet op
        "filleted_bracket_profile": (b.makeFillet(2.5, vertical), {"sketch", "pad"}, {"hole"}, [VERIFIED]),
        "chamfered_plate_profile": (b.makeChamfer(2, vertical[:2]), {"sketch", "pad"}, {"hole"}, [VERIFIED]),
    }
    rows.update({name: (shape, set(), set(), list(NOT_VERIFIED)) for name, shape in outside.items()})
    return rows


class FeatureAcceptanceMatrixTest(unittest.TestCase):
    def _run(self, name):
        shape, _required, _forbidden, _outcomes = fixtures()[name]
        if name in DENSE:
            mesh = MeshPart.meshFromShape(Shape=shape, MaxLength=1.5)      # a scanned part's density
        else:
            mesh = Mesh.Mesh(shape.tessellate(0.3))
        doc = App.newDocument("matrix_" + name)
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        return result, doc, int(mesh.CountFacets)

    def test_supported_classes_build_natively_and_verify(self):
        for name, (shape, required, forbidden, outcomes) in fixtures().items():
            if name in DENSE and name not in ("tray_open_top_thin_walls", "channel_open_ends", "slot_open_to_edge",
                                             "three_slots_in_a_row", "hole_grid_3x2", "countersunk_hole_90deg"):
                continue
            with self.subTest(fixture=name):
                result, doc, facets = self._run(name)
                self.assertTrue(result.get("supported"), (name, result.get("note")))
                ops = {f.get("op") for f in result["plan"]["features"]}
                self.assertTrue(required <= ops, f"{name}: plan ops {sorted(ops)} lack {sorted(required - ops)}")
                self.assertFalse(forbidden & ops, f"{name}: unexpected {sorted(forbidden & ops)} in {sorted(ops)}")
                build = result["build"]
                self.assertTrue(build.get("success"), (name, build.get("error")))
                body = doc.getObject(build["body"])
                self.assertTrue(body.Shape.isValid(), name)
                self.assertTrue(body.Shape.Solids, f"{name}: the Body has no solid")
                self.assertIn(result["outcome"], outcomes,
                              f"{name}: outcome {result['outcome']}; deviation "
                              f"{[(r['id'], r['value']) for r in result['deviation'][:6]]}")

    def test_four_through_holes_become_four_native_holes(self):
        result, doc, _facets = self._run("plate_4_through_holes")
        hole_ops = [f for f in result["plan"]["features"] if f.get("op") == "hole"]
        self.assertEqual(len(hole_ops), 4)
        self.assertTrue(all(f.get("through") for f in hole_ops))
        self.assertEqual(result["meta"]["reconciliation"]["holes_native"], 4)
        self.assertEqual(result["meta"]["reconciliation"]["holes_recognized"], 4)

    def test_a_boss_is_material_not_a_hole(self):
        """A cylinder on top of the plate is a protrusion: its wall faces AWAY from its axis. Before
        this row it was also read as a bore and drilled away (8 mm deviation, unverified)."""
        result, doc, _facets = self._run("plate_boss")
        survey = result["survey"]
        self.assertTrue(survey["protruding_cylinders"], "the boss was not told from a bore")
        self.assertEqual([h for h in survey["holes"]], [])
        self.assertFalse([f for f in result["plan"]["features"] if f.get("op") == "hole"])
        body = doc.getObject(result["build"]["body"])
        self.assertAlmostEqual(body.Shape.BoundBox.ZLength, 18.0, delta=0.05)   # plate + boss

    def test_a_blind_hole_keeps_its_measured_depth(self):
        result, _doc, _facets = self._run("plate_blind_hole")
        hole = next(f for f in result["plan"]["features"] if f.get("op") == "hole")
        self.assertFalse(hole.get("through"))
        depth = result["plan"]["parameters"][hole["depth"]]["value"]
        self.assertAlmostEqual(depth, 6.0, delta=0.05)
        self.assertNotIn("reopened_bores", result["meta"], "a blind hole with a closed floor stays blind")

    def test_a_through_slot_is_a_native_profile_pocket(self):
        result, doc, _facets = self._run("plate_through_slot")
        pocket = next(f for f in result["plan"]["features"] if f.get("op") == "pocket")
        self.assertTrue(pocket.get("through"))
        sketch = next(f for f in result["plan"]["features"] if f.get("id") == pocket["sketch"])
        profile = sketch["profile"]
        self.assertEqual(profile["shape"], "profile")
        kinds = [s["type"] for s in profile["segments"]]
        self.assertEqual((kinds.count("line"), kinds.count("arc")), (2, 2), kinds)
        radii = [math.hypot(profile["segments"][i]["to"][0] - profile["segments"][i]["center"][0],
                            profile["segments"][i]["to"][1] - profile["segments"][i]["center"][1])
                 for i, s in enumerate(profile["segments"]) if s["type"] == "arc"]
        self.assertTrue(all(abs(r - 4.0) < 0.1 for r in radii), radii)
        obj = doc.getObject(pocket["id"])
        self.assertEqual(obj.TypeId, "PartDesign::Pocket")
        self.assertEqual(obj.Type, "ThroughAll")

    def test_a_blind_slot_keeps_its_depth(self):
        result, _doc, _facets = self._run("plate_blind_slot")
        pocket = next(f for f in result["plan"]["features"] if f.get("op") == "pocket")
        self.assertFalse(pocket.get("through"))
        self.assertAlmostEqual(result["plan"]["parameters"][pocket["depth"]]["value"], 6.0, delta=0.1)

    def test_a_chamfer_on_the_slot_edge_is_a_native_chamfer(self):
        result, doc, _facets = self._run("plate_slot_chamfered")
        self.assertNotIn("dressings_dropped", result["meta"], result["meta"].get("dressings_dropped"))
        chamfer = next(f for f in result["plan"]["features"] if f.get("op") == "chamfer")
        self.assertTrue(chamfer["edges"].startswith("edges_of_feature:"), chamfer["edges"])
        self.assertIn("@", chamfer["edges"])
        self.assertAlmostEqual(result["plan"]["parameters"][chamfer["size"]]["value"], 1.5, delta=0.2)
        obj = doc.getObject(chamfer["id"])
        self.assertEqual(obj.TypeId, "PartDesign::Chamfer")
        self.assertEqual(len(obj.Base[1]), 4, "the slot's 4 opening edges on the chamfered face")
        self.assertNotIn("Invalid", obj.State)

    def test_a_slot_without_a_chamfer_gets_none(self):
        result, _doc, _facets = self._run("plate_through_slot")
        self.assertFalse([f for f in result["plan"]["features"] if f.get("op") == "chamfer"])
        self.assertNotIn("feature_chamfers", result["meta"])

    def test_a_bore_under_a_hex_recess_reopens_and_the_recess_is_a_pocket(self):
        result, _doc, _facets = self._run("plate_hex_recess_bore")
        hole = next(f for f in result["plan"]["features"] if f.get("op") == "hole")
        self.assertTrue(hole.get("through"), "the bore runs through the hex recess to the far face")
        self.assertEqual(len(result["meta"]["reopened_bores"]), 1)
        self.assertEqual(result["meta"]["reopened_bores"][0]["far_opening"], "profile")
        recess = result["meta"]["recesses"][0]
        self.assertAlmostEqual(recess["across_flats_mm"], 6.0, delta=0.15)
        self.assertAlmostEqual(recess["depth_mm"], 5.5, delta=0.2)
        pocket = next(f for f in result["plan"]["features"] if f.get("id") == recess["pocket"])
        self.assertFalse(pocket.get("through"))
        sketch = next(f for f in result["plan"]["features"] if f.get("id") == pocket["sketch"])
        self.assertEqual(len(sketch["profile"]["segments"]), 6)
        self.assertTrue(recess["hole"], "the recess names the bore it sits on")

    def test_an_inclined_wall_is_modelled_as_a_native_pocket(self):
        """Measured 2026-11-30: the wall that this row once pinned as NOT modelled is a native Pocket of its
        end triangle - on this coarse mesh as on dense ones (the families: test_recon_inclined.py)."""
        result, doc, _facets = self._run("plate_inclined_wall")
        self.assertEqual(result["outcome"], VERIFIED, [r["id"] + " " + str(r["value"]) for r in result["deviation"][:6]])
        wall = next(f for f in result["plan"]["features"] if f.get("op") == "pocket" and str(f["id"]).startswith("bevel"))
        self.assertEqual(doc.getObject(wall["id"]).TypeId, "PartDesign::Pocket")
        self.assertEqual(len(result["meta"]["edge_bevels"]), 1)
        self.assertFalse(result["meta"].get("unmodelled_tilted_faces"), result["meta"].get("unmodelled_tilted_faces"))

    def test_classes_outside_the_matrix_are_never_called_verified(self):
        """Cones beyond a hole's countersink, spheres, freeform and a tilted body with dressings are
        recognised where the survey can and refused where it cannot - never approximated into a model that
        is then called verified (measured by the feature audit of 2026-11-30)."""
        for name in ("conical_boss", "spherical_dome_boss", "tapered_hole_cone",
                     "ramp_with_filleted_vertical_edges", "freeform_ellipsoid_bump"):
            with self.subTest(fixture=name):
                result, doc, _facets = self._run(name)
                self.assertNotIn(result["outcome"], (VERIFIED, "partially_verified_parametric"),
                                 (name, result["outcome"]))
                kinds = {r.get("type") for r in result["survey"]["regions"]}
                self.assertFalse(kinds - {"plane", "cylinder", "cone", "sphere", "unrecognized", "torus"}, kinds)

    def test_a_rotational_part_is_revolved(self):
        result, _doc, _facets = self._run("stepped_shaft")
        self.assertEqual(result["classification"]["class"], "rotational")
        self.assertTrue(str(result["meta"]["route"]).startswith("rotational"), result["meta"]["route"])

    def test_an_organic_surface_is_refused_not_approximated(self):
        mesh = Mesh.Mesh(Part.makeSphere(20).tessellate(0.3))
        doc = App.newDocument("matrix_sphere")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        self.assertFalse(result.get("supported"))
        self.assertNotIn("plan", result)
        self.assertFalse([o for o in doc.Objects if o.TypeId.startswith("PartDesign::")],
                         "an unsupported scan must not leave a stand-in model behind")


if __name__ == "__main__":
    unittest.main()
