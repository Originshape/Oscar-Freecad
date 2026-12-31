# SPDX-License-Identifier: Apache-2.0
"""The MULTI-BODY route: a multi-component scan reconstructed as one Body per contiguous
solid, through the REAL ``recon.reconstruct``.

Fixtures are SYNTHETIC ground truth: two disconnected plates (each with its own holes —
the ids and parameters of the two components must not collide after the per-component
``pN_`` namespacing), and a plate + tube pair (two different routes in one scan). A
single solid and a many-tiny-fragment scan both stay honest: the single body never takes
the multi route, and a component the routes cannot build refuses the WHOLE reconstruction
with per-component reasons (never a silently dropped component). FreeCAD console run."""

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

from freecad.Oscar.recon import reconstruct  # noqa: E402

V = App.Vector


def _plate_with_holes(at, w=50.0, d=30.0, holes=(10.0, 40.0)):
    body = Part.makeBox(w, d, 8.0, V(*at))
    for dx in holes:
        body = body.cut(Part.makeCylinder(3.0, 30.0, V(at[0] + dx, at[1] + 10.0, at[2] - 10.0)))
    return body


def _two_plates():
    """Two disconnected plates, each with two through holes (overlapping parameter and
    feature names across components — the namespacing test)."""
    return Part.makeCompound([_plate_with_holes((0.0, 0.0, 0.0)),
                              _plate_with_holes((80.0, 0.0, 0.0))])


def _plate_and_tube():
    """A plate and a bent tube: two different routes in one scan (prismatic + swept)."""
    tube = Part.makeTorus(60.0, 3.0, V(0, 0, 0), V(0, 1, 0))
    for rot_deg in (160.0, 20.0):
        box = Part.makeBox(400, 400, 400, V(-200, -200, 0))
        box.rotate(V(0, 0, 0), V(0, 1, 0), rot_deg)
        tube = tube.common(box)
    tube.translate(V(0.0, 0.0, 40.0))            # clear of the plate
    plate = Part.makeBox(60, 40, 8, V(-30, -20, 0))
    return Part.makeCompound([plate, tube])


def _scan(shape, max_edge=1.5):
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge)


class MultiBodyRouteTest(unittest.TestCase):
    def _run(self, shape):
        mesh = _scan(shape)
        doc = App.newDocument("multi")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        return result, doc, mesh

    def test_two_plates_build_one_body_per_component(self):
        result, doc, mesh = self._run(_two_plates())
        self.assertTrue(result.get("supported"), result.get("note"))
        selected = (result.get("meta") or {}).get("strategy_selection") or {}
        self.assertEqual(selected.get("selected"), "multi_body")
        self.assertEqual((result.get("meta") or {}).get("route"), "multi_body")
        report = result["build"]
        self.assertTrue(report.get("success"), report.get("error"))
        bodies = [doc.getObject(n) for n in report.get("bodies") or []]
        self.assertEqual(len(bodies), 2, "one Body per contiguous solid")
        for body in bodies:
            self.assertTrue(body.Shape.isValid() and body.Shape.Solids)
        # every hole of BOTH components is native (namespaced parameters resolve)
        holes = [o for o in doc.Objects if o.TypeId == "PartDesign::Hole"]
        self.assertEqual(len(holes), 4)
        sheet = doc.getObject("Parameters")
        self.assertIsNotNone(sheet)
        bound = [o for o in doc.Objects if getattr(o, "ExpressionEngine", None)]
        self.assertTrue(bound, "features must be expression-bound to the sheet")
        rows = {row.get("id") for row in result.get("deviation") or []}
        self.assertTrue(any(str(r).startswith("scan_to_model") for r in rows),
                        "the union of the Bodies is measured against the scan")
        print(f"BENCH multi-body 2 plates: outcome {result['outcome']}; "
              f"bodies {report.get('bodies')}; holes {len(holes)}; "
              f"deviation {[(r['id'], r['value']) for r in result['deviation'][:4]]}")

    def test_plate_and_tube_use_two_routes_in_one_plan(self):
        result, doc, mesh = self._run(_plate_and_tube())
        self.assertTrue(result.get("supported"), result.get("note"))
        meta = result.get("meta") or {}
        self.assertEqual(meta.get("route"), "multi_body")
        routes = meta.get("component_routes")
        self.assertIn("prismatic_extrusion", routes)
        self.assertIn("swept_component", routes)
        report = result["build"]
        self.assertTrue(report.get("success"), report.get("error"))
        self.assertEqual(len(report.get("bodies") or []), 2)
        ops = [f.get("op") for p in result["plan"]["parts"] for f in p["features"]]
        self.assertIn("sweep", ops)
        self.assertIn("pad", ops)
        print(f"BENCH multi-body plate+tube: outcome {result['outcome']}; routes {routes}")

    def test_a_single_solid_never_takes_the_multi_route(self):
        """One connected plate classifies prismatic and builds ONE Body — the multi route
        never splits a connected component (no arbitrary Bodies to claim support)."""
        result, doc, mesh = self._run(Part.makeBox(50, 30, 8))
        self.assertTrue(result.get("supported"))
        self.assertEqual((result.get("meta") or {}).get("route"), "prismatic_extrusion")
        self.assertIsNone((result["build"].get("bodies")))

    def test_an_unbuildable_component_refuses_the_whole_scan(self):
        """A plate plus a freeform ellipsoid: the ellipsoid component has no route, and the
        reconstruction REFUSES with the per-component reason — the plate is never built
        alone while the other component silently disappears."""
        ellipsoid = Part.makeSphere(12.0).transformGeometry(App.Matrix(2.2, 0, 0, 0,
                                                                       0, 0.7, 0, 0,
                                                                       0, 0, 0.8, 0,
                                                                       90, 0, 20, 1))
        shape = Part.makeCompound([Part.makeBox(50, 30, 8), ellipsoid])
        mesh = _scan(shape, max_edge=2.5)
        doc = App.newDocument("refuse")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        self.assertFalse(result.get("supported"))
        per = result.get("per_component") or []
        self.assertTrue(per, "the refusal must name the refusing component")
        self.assertTrue(any(e.get("refused") for e in per))
        note = str(result.get("note") or "")
        self.assertIn("component", note)
        # and nothing was built for the buildable component either
        self.assertFalse([o for o in doc.Objects if o.TypeId == "PartDesign::Body"])


if __name__ == "__main__":
    unittest.main()
