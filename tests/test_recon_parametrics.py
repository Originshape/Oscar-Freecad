# SPDX-License-Identifier: Apache-2.0
"""P9 parametric-completeness evidence for the scan-driven routes: the reconstruction
is not a static solid — its measured dimensions are sheet parameters the features are
expression-bound to, so a parameter edit moves the geometry and restoring the value
restores it exactly.

Per route:
- prismatic: the real-scan benchmark already proves it (hole Diameter ±1 mm on the
  owner's Base.STL, tests/test_recon_real_scan.py test_c);
- loft: a station's measured diameter/width is a station parameter; the AdditiveLoft
  follows it;
- sweep: the measured profile diameter is ``sweep_d``; the AdditivePipe follows it;
- multi-body: a ``p0_``-namespaced parameter moves ONLY its own component's Body —
  the other component's Body is byte-identical geometry (the namespace IS the
  isolation contract of the merged plan).

Known limitation, honestly stated and NOT worked around here: the rotational route's
staircase radii are measured literals in the profile segments (only the revolution
angle is sheet-bound) — the parametric surface of a revolution reconstruction is the
angle and placement, not the radii. FreeCAD console run.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache BEFORE importing oscar

import FreeCAD as App  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from support import benchparts  # noqa: E402


class RouteParametricsTest(unittest.TestCase):
    """Every scan-driven route proves its dimensions are live parameters."""

    def _build(self, mesh, name):
        doc = App.newDocument("param_" + name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        return result, doc

    def _body(self, doc, result):
        build = result["build"]
        for name in (build.get("bodies") or [build.get("body")]):
            body = doc.getObject(name)
            self.assertIsNotNone(body)
            self.assertTrue(body.Shape.isValid() and body.Shape.Solids)
            yield name, body

    def _perturb_and_restore(self, doc, sheet, alias, body, label):
        original = float(sheet.get(alias))
        before = body.Shape.Volume
        sheet.set(alias, f"{original + 1.0}")
        doc.recompute()
        self.assertNotAlmostEqual(body.Shape.Volume, before, delta=1e-6,
                                  msg=f"{label}: a +1 mm change of {alias} must move the geometry")
        moved = body.Shape.Volume
        sheet.set(alias, f"{original}")
        doc.recompute()
        self.assertAlmostEqual(body.Shape.Volume, before, delta=abs(before) * 1e-9,
                               msg=f"{label}: restoring {alias} must restore the geometry")
        print(f"PARAM {label}: {alias} {original} +1 -> {moved:.1f} mm^3 "
              f"(was {before:.1f}), restored")

    def test_loft_station_dimensions_are_live_parameters(self):
        """The lofted transition's station sketches bind their measured dimensions to
        station parameters — perturbing the top circle's diameter re-blends the loft,
        restoring the value restores the solid."""
        mesh = benchparts.scan(benchparts.parts()["lofted_transition"]["shape"], "clean")
        result, doc = self._build(mesh, "loft")
        self.addCleanup(App.closeDocument, doc.Name)
        self.assertTrue(result.get("supported") and result["build"].get("success"))
        sheet = doc.getObject("Parameters")
        self.assertIsNotNone(sheet)
        params = result["plan"]["parameters"]
        # the top station of the square->circle transition is the circle: stationN_d
        circle_keys = sorted(k for k in params if k.startswith("station") and k.endswith("_d"))
        self.assertTrue(circle_keys, f"circle stations must be parameterized: {sorted(params)}")
        alias = circle_keys[-1]
        _name, body = next(iter(self._body(doc, result)))
        self._perturb_and_restore(doc, sheet, alias, body, "loft")

    def test_sweep_profile_dimensions_are_live_parameters(self):
        """The swept component's profile diameter is ``sweep_d`` — perturbing it
        re-pipes the tube, restoring the value restores the solid."""
        mesh = benchparts.scan(benchparts.parts()["swept_component"]["shape"], "clean")
        result, doc = self._build(mesh, "sweep")
        self.addCleanup(App.closeDocument, doc.Name)
        self.assertTrue(result.get("supported") and result["build"].get("success"))
        sheet = doc.getObject("Parameters")
        self.assertIsNotNone(sheet)
        self.assertIn("sweep_d", result["plan"]["parameters"])
        _name, body = next(iter(self._body(doc, result)))
        self._perturb_and_restore(doc, sheet, "sweep_d", body, "sweep")

    def test_multi_body_parameters_are_isolated_per_component(self):
        """A p0_-namespaced parameter moves ONLY component 0's Body: component 1's Body
        is untouched (identical volume) — the merged plan's namespace is the isolation
        contract. Both bodies restore exactly."""
        mesh = benchparts.scan(benchparts.parts()["multi_body_component"]["shape"], "clean")
        result, doc = self._build(mesh, "multi")
        self.addCleanup(App.closeDocument, doc.Name)
        self.assertTrue(result.get("supported") and result["build"].get("success"))
        sheet = doc.getObject("Parameters")
        self.assertIsNotNone(sheet)
        p0_keys = sorted(k for k in result["plan"]["parameters"] if k.startswith("p0_"))
        self.assertTrue(p0_keys, "component 0's parameters must carry the p0_ namespace")
        bodies = dict(self._body(doc, result))
        self.assertEqual(len(bodies), 2)
        body0 = next(b for n, b in bodies.items() if "component0" in n)
        body1 = next(b for n, b in bodies.items() if "component1" in n)
        original = float(sheet.get(p0_keys[0]))
        v0, v1 = body0.Shape.Volume, body1.Shape.Volume
        sheet.set(p0_keys[0], f"{original + 1.0}")
        doc.recompute()
        self.assertNotAlmostEqual(body0.Shape.Volume, v0, delta=1e-6,
                                  msg="component 0's edit must move component 0")
        self.assertAlmostEqual(body1.Shape.Volume, v1, delta=abs(v1) * 1e-12,
                               msg="component 1 must be isolated from component 0's edit")
        sheet.set(p0_keys[0], f"{original}")
        doc.recompute()
        self.assertAlmostEqual(body0.Shape.Volume, v0, delta=abs(v0) * 1e-9)
        print(f"PARAM multi-body: {p0_keys[0]} moved body0 only "
              f"({v0:.1f} mm^3), body1 pinned ({v1:.1f} mm^3)")


if __name__ == "__main__":
    unittest.main()
