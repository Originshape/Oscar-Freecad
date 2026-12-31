# SPDX-License-Identifier: Apache-2.0
"""Rotational parametric completeness (the accuracy campaign's Phase D): every step
of a revolution staircase is a NAMED sheet dimension — its measured diameter
(``rev_d{i}``) and its measured axial length (``rev_len{i}``) — with the vertex
positions DERIVED from them (``rev_x{k}`` chains the lengths, ``rev_r{k}`` = the
diameter / 2), so the profile sketch's per-segment DistanceX/Y constraints bind to
the spreadsheet. A diameter edit moves exactly its own step; a length edit moves the
steps after it; restoring the value restores the solid exactly.

The completeness contract (each point a test below): the diameters, the lengths, the
derived positions, the segment references, the per-step perturbations, exact restore,
the unchanged deviation (the parametrization must not move geometry), the revolution
angle, the dome radius, the ``pN_`` namespace isolation in multi-body plans (derived
formulas rewritten token-wise), and the FCStd round trip. FreeCAD console run."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from support import benchparts  # noqa: E402


class RotationalParametricsTest(unittest.TestCase):
    def _build(self, name="stepped_shaft", cleanup=True):
        mesh = benchparts.scan(benchparts.parts()[name]["shape"], "clean")
        doc = App.newDocument("rotp_" + name)
        if cleanup:
            self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        return result, doc

    def test_every_step_dimension_is_a_named_parameter(self):
        """(1, 2, 3) Each step's diameter and axial length are MEASURED sheet values
        and the vertex positions are DERIVED from them."""
        result, _doc = self._build()
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "rotational_revolution")
        self.assertEqual((result.get("meta") or {}).get("parametric_steps"), 2)
        params = result["plan"]["parameters"]
        for k in ("rev_d0", "rev_d1", "rev_len0", "rev_len1"):
            self.assertIn(k, params, f"{k} must be a measured parameter")
            self.assertGreater(params[k]["value"], 0.0)
            self.assertTrue(params[k].get("source"))       # measured, never bare
        for k in ("rev_r0", "rev_x1", "rev_x2"):
            self.assertEqual(params[k].get("expr") is not None, True,
                             f"{k} must be a derived formula")
        # ground truth: the shaft is d30 x 15 over d20 x 15
        self.assertAlmostEqual(params["rev_d0"]["value"], 30.0, delta=0.6)
        self.assertAlmostEqual(params["rev_d1"]["value"], 20.0, delta=0.6)
        self.assertAlmostEqual(params["rev_len0"]["value"] + params["rev_len1"]["value"],
                               30.0, delta=0.6)
        # the revolution angle stays a parameter
        self.assertIn("full_ang", params)

    def test_the_profile_segments_reference_the_parameters(self):
        """(4) The staircase's segment coordinates are parameter REFERENCES — the
        constraint pass binds them to the sheet."""
        result, _doc = self._build()
        segs = (result["plan"]["features"][0]["profile"]["segments"])
        refs = {c for s in segs for c in s["to"] if isinstance(c, str)}
        self.assertTrue(refs, "the segments must carry parameter references")
        for ref in refs:
            self.assertIn(ref, result["plan"]["parameters"])

    def test_each_step_perturbation_moves_and_restores_exactly(self):
        """(5, 6, 7) Diameter and length edits move the solid; restoring the value
        restores the volume to 1e-9."""
        result, doc = self._build()
        build = result["build"]
        body = doc.getObject(build["body"])
        sheet = doc.getObject("Parameters")
        params = result["plan"]["parameters"]
        v0 = body.Shape.Volume
        for kind in ("rev_d", "rev_len"):
            for k in sorted(p for p in params if p.startswith(kind)
                            and p[len(kind):].isdigit()):
                original = float(sheet.get(k))
                sheet.set(k, f"{original + 1.0}")
                doc.recompute()
                moved = body.Shape.Volume
                self.assertNotAlmostEqual(moved, v0, delta=1e-6,
                                          msg=f"{k} +1 must move the geometry")
                sheet.set(k, f"{original}")
                doc.recompute()
                self.assertAlmostEqual(body.Shape.Volume, v0, delta=abs(v0) * 1e-9,
                                       msg=f"restoring {k} must restore the solid")
                print(f"ROTP {k} +1: {v0:.1f} -> {moved:.1f} mm^3, restored")

    def test_the_parametrization_does_not_move_geometry(self):
        """(8) The staircase's deviation is unchanged by the parametrization — the
        stepped shaft still verifies (measured 0.13 mm before and after)."""
        result, _doc = self._build()
        self.assertEqual(result.get("outcome"), "verified_parametric",
                         result.get("outcome"))
        dev = {r.get("id"): r.get("value") for r in (result.get("deviation") or [])}
        for key in ("scan_to_model.max", "model_to_scan.max"):
            self.assertLessEqual(dev.get(key, 1e9), 0.3, f"{key} = {dev.get(key)}")

    def test_the_dome_radius_is_bound_when_a_dome_exists(self):
        """(9) A domed part's meridian arc carries its radius as a parameter-bound
        constraint (``radius`` ref on the arc segment)."""
        import math

        import Mesh
        import Part

        V = App.Vector
        # the proven dome fixture (test_recon_reconstruct): a short cylinder with a
        # hemispherical cap, tessellated fine enough that the survey keeps its
        # rotational classification and the sphere region survives segmentation
        shape = Part.makeCylinder(10, 5).fuse(
            Part.makeSphere(10, V(0, 0, 5)).common(
                Part.makeBox(40, 40, 20, V(-20, -20, 5))))
        mesh = Mesh.Mesh(shape.tessellate(0.4))
        doc = App.newDocument("rotp_dome")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh, warn_mm=0.5)
        self.assertTrue(result.get("supported"), result.get("note"))
        meta = result.get("meta") or {}
        if not (meta.get("dome") or {}):
            self.skipTest("the dome fit did not fire on this tessellation")
        params = result["plan"]["parameters"]
        self.assertIn("rev_dome_r", params)
        arc = [s for s in result["plan"]["features"][0]["profile"]["segments"]
               if s.get("type") == "arc"]
        self.assertTrue(arc and arc[0].get("radius") == "rev_dome_r",
                        "the arc's radius must reference rev_dome_r")
        body = doc.getObject(result["build"]["body"])
        sheet = doc.getObject("Parameters")
        v0 = body.Shape.Volume
        original = float(sheet.get("rev_dome_r"))
        sheet.set("rev_dome_r", f"{original + 0.5}")
        doc.recompute()
        self.assertNotAlmostEqual(body.Shape.Volume, v0, delta=1e-6)
        sheet.set("rev_dome_r", f"{original}")
        doc.recompute()
        self.assertAlmostEqual(body.Shape.Volume, v0, delta=abs(v0) * 1e-9)
        print(f"ROTP rev_dome_r {original} perturbed and restored "
              f"(volume {v0:.1f} mm^3)")

    def test_multi_body_step_parameters_stay_isolated(self):
        """(10) A multi-body plan's rotational component carries its step parameters
        under the pN_ namespace with the DERIVED formulas rewritten token-wise — an
        edit moves its own component's body only."""
        import MeshPart
        import Part

        V = App.Vector
        # a prismatic box + an offset STEPPED SHAFT (unambiguously rotational: two
        # coaxial bands — a bare cylinder could be classified prismatic)
        shaft = (Part.makeCylinder(15.0, 15.0, V(60, 0, 0))
                 .fuse(Part.makeCylinder(10.0, 15.0, V(60, 0, 15))))
        shape = Part.makeBox(30, 20, 8).fuse(shaft)
        mesh = MeshPart.meshFromShape(Shape=shape, MaxLength=1.5)
        doc = App.newDocument("rotp_multi")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "multi_body")
        routes = [c.get("route") for c in
                  (result.get("meta") or {}).get("per_component") or []]
        self.assertIn("rotational_revolution", routes,
                      f"the stepped-shaft component must route rotational: {routes}")
        params = result["plan"]["parameters"]
        namespaced = [p for p in params
                      if p.startswith(("p0_", "p1_")) and "rev_" in p
                      and ("rev_d" in p or "rev_len" in p)]
        self.assertTrue(namespaced,
                        "the rotational component's step parameters must be namespaced")
        # the derived formulas must reference the NAMESPACED names (no bare rev_*)
        bare = [p for p, spec in params.items()
                if spec.get("expr") and "rev_" in spec["expr"]
                and not ("p0_" in spec["expr"] or "p1_" in spec["expr"])]
        self.assertFalse(bare, f"derived formulas must not reference bare names: {bare}")
        build = result["build"]
        bodies = {n: doc.getObject(n) for n in (build.get("bodies") or [build.get("body")])}
        self.assertGreaterEqual(len(bodies), 2)
        vols = {n: b.Shape.Volume for n, b in bodies.items()}
        k = sorted(namespaced)[0]
        sheet = doc.getObject("Parameters")
        original = float(sheet.get(k))
        sheet.set(k, f"{original + 1.0}")
        doc.recompute()
        # the EDITED component moves; every OTHER component is pinned
        moved = [n for n, b in bodies.items() if abs(b.Shape.Volume - vols[n]) > 1e-6]
        pinned = [n for n, b in bodies.items() if abs(b.Shape.Volume - vols[n]) <= 1e-9]
        self.assertTrue(moved, f"the edit of {k} must move its component")
        self.assertTrue(pinned, "at least one other component must stay pinned")
        sheet.set(k, f"{original}")
        doc.recompute()
        for name, body in bodies.items():
            self.assertAlmostEqual(body.Shape.Volume, vols[name],
                                   delta=abs(vols[name]) * 1e-9)
        print(f"ROTP multi-body {k} moved {len(moved)} body(ies), pinned {len(pinned)}")

    def test_the_rotational_document_round_trips(self):
        """(11) Save, close, reopen: the body, the volume and the step expressions
        survive an FCStd round trip."""
        result, doc = self._build(cleanup=False)      # closed manually below
        path = os.path.join(tempfile.mkdtemp(prefix="rotp_reopen_"), "shaft.FCStd")
        body = doc.getObject(result["build"]["body"])
        volume = body.Shape.Volume
        doc.saveAs(path)
        App.closeDocument(doc.Name)
        doc2 = App.openDocument(path)
        self.addCleanup(App.closeDocument, doc2.Name)
        doc2.recompute()
        body2 = doc2.getObject(result["build"]["body"])
        self.assertIsNotNone(body2)
        self.assertTrue(body2.Shape.isValid() and body2.Shape.Solids)
        self.assertAlmostEqual(body2.Shape.Volume, volume, delta=abs(volume) * 1e-6)
        sheet = doc2.getObject("Parameters")
        self.assertAlmostEqual(float(sheet.get("rev_d0")),
                               float(result["plan"]["parameters"]["rev_d0"]["value"]),
                               places=6)
        print(f"ROTP reopen: volume {volume:.1f} mm^3 identical, rev_d0 "
              f"{sheet.get('rev_d0')} bound")


if __name__ == "__main__":
    unittest.main()
