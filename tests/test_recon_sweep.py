# SPDX-License-Identifier: Apache-2.0
"""The scan-driven SWEEP route: a constant profile measured along a curved planar
centreline, reconstructed as a native PartDesign AdditivePipe — end to end through the
REAL ``recon.reconstruct``.

Fixtures are SYNTHETIC ground truth: a gentle planar tube bend (the v1-detectable
family: the path stays within ~20 deg of its mean axis so fixed-axis station slicing
keeps near-perpendicular sections) and a straight tube (the discriminator: a straight
centreline is NOT a sweep — the survey's own classes own it or it refuses).

Phase C (the accuracy campaign) extends the coverage with measured behaviours:
curvature levels (bend radius 120/60/30/20), a REVERSED path (the arc spine's sweep
direction), rectangular profiles (an axis-aligned duct bend is honestly an EXTRUSION;
a TILTED profile is a real sweep whose rotation v1 cannot bind — never faked), a
CHANGING radius (refused: no parametric dimension to bind), a NON-PLANAR helix path
(refused without crashing the survey), and the save/reopen round trip. FreeCAD
console run; real documents."""

import math
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from freecad.Oscar.recon import sweeping  # noqa: E402
from support import benchparts  # noqa: E402

V = App.Vector

_VERIFY_MM = 0.3          # the engine's own deviation gate


def _straight_tube(r=3.0, length=40.0):
    return Part.makeCylinder(r, length, V(0, 0, 0), V(0, 0, 1))


def _rect_bend(w=6.0, h=4.0, bend_r=60.0, half_deg=20.0, tilt_deg=0.0):
    """A RECTANGULAR-section bend: a rectangle (optionally tilted in the radial x
    bend-axis plane) revolved around the bend axis — mathematically exact. Axis-
    aligned, the swept solid IS an extrusion along the bend axis (the honest
    degenerate case); tilted, it is a sweep no straight extrusion can express."""
    a = math.radians(half_deg)
    t = math.radians(tilt_deg)

    def loc(a_, b_):
        return V(bend_r + a_ * math.cos(t) - b_ * math.sin(t),
                 a_ * math.sin(t) + b_ * math.cos(t), 0)

    rect = Part.makePolygon([loc(-w / 2, -h / 2), loc(w / 2, -h / 2), loc(w / 2, h / 2),
                             loc(-w / 2, h / 2), loc(-w / 2, -h / 2)])
    tube = Part.Face(rect).revolve(V(0, 0, 0), V(0, 1, 0), 360.0)
    for rot_deg in (180.0 - math.degrees(a), math.degrees(a)):
        box = Part.makeBox(6 * bend_r, 6 * bend_r, 6 * bend_r,
                           V(-3 * bend_r, -3 * bend_r, 0.0))
        box.rotate(V(0, 0, 0), V(0, 1, 0), rot_deg)
        tube = tube.common(box)
    return tube


def _tapered_bend(r0=2.5, r1=4.0, bend_r=60.0, half_deg=20.0, steps=5):
    """A CHANGING-RADIUS bend: circles of growing radius placed ON the arc, each
    perpendicular to its own tangent, lofted — not a constant sweep."""
    a = math.radians(half_deg)
    circles = []
    for i in range(steps):
        phi = -a + 2 * a * i / (steps - 1)
        r = r0 + (r1 - r0) * i / (steps - 1)
        p = V(bend_r * math.cos(phi), 0, bend_r * math.sin(phi))
        n = V(-math.sin(phi), 0, math.cos(phi))
        circles.append(Part.Wire(Part.makeCircle(r, p, n)))
    return Part.makeLoft(circles, True)


def _helix_tube(r_helix=20.0, pitch=12.0, height=30.0, r_tube=2.0):
    """A NON-PLANAR centreline: a tube along a helix."""
    helix = Part.Wire(Part.makeHelix(pitch, height, r_helix))
    t = V(0, 1, pitch / (2 * math.pi * r_helix))
    t.normalize()
    c0 = Part.Wire(Part.makeCircle(r_tube, V(r_helix, 0, 0), t))
    return helix.makePipeShell([c0], True, True)


def _scan(shape, max_edge=1.2):
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge)


def _dev(result):
    return {row.get("id"): row.get("value") for row in (result.get("deviation") or [])}


def _assert_verified(self, result, label):
    """The engine's own gates must call the bend verified — never asserted by the test
    without the measured deviation underneath."""
    self.assertEqual(result.get("outcome"), "verified_parametric",
                     f"{label}: outcome {result.get('outcome')}")
    dev = _dev(result)
    for key in ("scan_to_model.max", "model_to_scan.max", "hausdorff"):
        self.assertIsNotNone(dev.get(key), f"{label}: missing deviation row {key}")
        self.assertLessEqual(dev[key], _VERIFY_MM,
                             f"{label}: {key} = {dev[key]} mm exceeds the gate")
    print(f"SWEEP {label}: outcome verified_parametric; s2m {dev.get('scan_to_model.max')} "
          f"m2s {dev.get('model_to_scan.max')} hausdorff {dev.get('hausdorff')} "
          f"p95 {dev.get('scan_to_model.p95')} p99 {dev.get('scan_to_model.p99')}")


class SweepRouteTest(unittest.TestCase):
    def _run(self, shape, max_edge=1.2, prefer_class=None):
        mesh = _scan(shape, max_edge=max_edge)
        doc = App.newDocument("sweep")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        t0 = time.time()
        result = reconstruct.reconstruct(doc, obj.Mesh, prefer_class=prefer_class)
        return result, doc, mesh, time.time() - t0

    def test_finder_measures_the_bend(self):
        """The finder alone: a constant circle class along the slicing axis, a centroid
        path that curves away from it, planar, several profiles long."""
        mesh = _scan(benchparts._swept_bend())
        found = sweeping.find_sweep(mesh, {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNotNone(found)
        self.assertEqual(found["profile_class"], "circle")
        self.assertGreater(len(found["path"]), 8)
        self.assertGreater(found["arc_length_mm"], 15.0)
        # the path really curves: its points are not collinear
        import numpy as np

        path = np.asarray(found["path"], dtype=float)
        spread = float(np.linalg.norm(path - path.mean(axis=0), axis=1).max())
        self.assertGreater(spread, 1.5, "the centreline must actually bend")

    def test_gentle_bend_reconstructs_through_native_pipe(self):
        result, doc, mesh, _dt = self._run(benchparts._swept_bend())
        self.assertTrue(result.get("supported"), result.get("note"))
        selected = (result.get("meta") or {}).get("strategy_selection") or {}
        self.assertEqual(selected.get("selected"), "swept_component")
        self.assertEqual((result.get("meta") or {}).get("route"), "swept_component")
        self.assertEqual((result.get("meta") or {}).get("spine"), "arc")
        ops = [f.get("op") for f in result["plan"]["features"]]
        self.assertIn("sweep", ops)
        self.assertGreaterEqual(ops.count("sketch"), 2)          # profile + spine
        build = result["build"]
        self.assertTrue(build.get("success"), build.get("error"))
        body = doc.getObject(build["body"])
        self.assertTrue(body.Shape.isValid() and body.Shape.Solids)
        # the tube's diameter is a named, expression-bound parameter
        params = result["plan"]["parameters"]
        self.assertIn("sweep_d", params)
        diameter = params["sweep_d"]["value"]
        self.assertAlmostEqual(diameter, 6.0, delta=0.35)        # ground truth: 2 x 3.0 mm
        self.assertTrue(result.get("deviation"))
        _assert_verified(self, result, "bend-R60")
        print(f"BENCH sweep bend: arc "
              f"{(result.get('meta') or {}).get('arc_length_mm')} mm; diameter {diameter}")

    def test_a_straight_tube_is_not_a_sweep(self):
        """A straight cylinder has a straight centroid path: the sweep finder refuses,
        and the survey's own rotational evidence owns the part (a revolution)."""
        result, doc, mesh, _dt = self._run(_straight_tube())
        if result.get("supported"):
            self.assertEqual((result.get("meta") or {}).get("route"), "rotational_revolution")
        else:
            self.assertIsNotNone(result.get("survey"))
        found = sweeping.find_sweep(_scan(_straight_tube()),
                                    {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNone(found, "a straight centreline must not be detected as a bend")

    def test_the_loft_finder_hands_a_bend_to_sweep_not_loft(self):
        """The loft finder's centroid gate: a bent constant section is refused BY THE
        LOFT FINDER (its stations curve away from the axis) — the discrimination that
        keeps the two routes apart at the measurement level."""
        mesh = _scan(benchparts._swept_bend())
        found = loft_result = None
        from freecad.Oscar.recon import lofting  # noqa: E402

        loft_result = lofting.find_loft(mesh, {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNone(loft_result, "a constant section on a curved path is not a loft")

    # ------------------------------------------------------------- Phase C: accuracy

    def test_a_reversed_path_sweeps_the_same_arc(self):
        """The same bend rotated 180 deg about Z: the centreline is traversed the other
        way — the arc spine's ccw flag flips and the deviation still verifies."""
        rev = benchparts._swept_bend().rotate(V(0, 0, 0), V(0, 0, 1), 180.0)
        result, doc, mesh, dt = self._run(rev, max_edge=1.5)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "swept_component")
        self.assertEqual((result.get("meta") or {}).get("spine"), "arc")
        _assert_verified(self, result, "reversed")
        print(f"SWEEP reversed: {dt:.1f} s")

    def test_curvature_levels_from_gentle_to_tight(self):
        """The arc spine verifies across bend radii: 120 (auto-routed at 1.2 mm scan
        density — at 1.5 mm the gentle bend's wide facets read prismatic to the survey,
        a documented classification sensitivity), 30 (probe-accepted; the coarse
        tessellation auto-classifies prismatic, so the sweep is requested explicitly),
        and 20 is honestly refused (the path is under three profiles)."""
        result, _doc, _mesh, _dt = self._run(benchparts._swept_bend(bend_r=120.0),
                                             max_edge=1.2)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("spine"), "arc")
        _assert_verified(self, result, "bend-R120")

        mesh30 = _scan(benchparts._swept_bend(bend_r=30.0), max_edge=1.5)
        found = sweeping.find_sweep(mesh30, {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNotNone(found, "the R=30 bend must be probe-detectable")
        result30, _doc, _mesh, _dt = self._run(benchparts._swept_bend(bend_r=30.0),
                                               max_edge=1.5, prefer_class="sweep")
        self.assertTrue(result30.get("supported"), result30.get("note"))
        _assert_verified(self, result30, "bend-R30")

        found20 = sweeping.find_sweep(_scan(benchparts._swept_bend(bend_r=20.0), max_edge=1.5),
                                      {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNone(found20, "a path under three profiles long is not a sweepable bend")

    def test_an_axis_aligned_rectangular_duct_bend_is_honestly_an_extrusion(self):
        """A rectangular duct bend whose section is aligned with the bend axis is
        mathematically an extrusion of the pie wedge (the height never rotates): the
        survey classifies it prismatic and the extrusion verifies — a degenerate sweep
        CORRECTLY not routed through the pipe."""
        result, _doc, _mesh, _dt = self._run(_rect_bend(), max_edge=1.5)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "prismatic_extrusion")
        self.assertEqual(result.get("outcome"), "verified_parametric")

    def test_a_tilted_rectangular_profile_never_fakes_verification(self):
        """A 45-deg-tilted rectangular profile is a genuine sweep, but v1 binds only the
        rectangle's WIDTH and HEIGHT (no orientation) — the result is honestly
        unverified, never a false verified outcome."""
        result, _doc, _mesh, _dt = self._run(_rect_bend(tilt_deg=45.0), max_edge=1.5)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "swept_component")
        self.assertEqual((result.get("meta") or {}).get("spine"), "arc")
        self.assertNotEqual(result.get("outcome"), "verified_parametric",
                            "a rotated profile v1 cannot bind must not verify")
        dev = _dev(result)
        print(f"SWEEP rect-tilted-45: outcome {result.get('outcome')}; "
              f"s2m {dev.get('scan_to_model.max')} (honest, documented limitation)")

    def test_a_changing_radius_is_refused_not_faked(self):
        """A tapered bend (radius 2.5 -> 4.0 along the arc): at coarser scan density the
        truest station measures as a polyline with no named dimension and the route
        refuses with the real reason; at benchmark density it measures a circle, the
        constant pipe is built and the DEVIATION GATES catch the taper. Either way a
        changing radius never verifies as a constant sweep."""
        result, _doc, _mesh, _dt = self._run(_tapered_bend(), max_edge=1.5)
        self.assertNotEqual(result.get("outcome"), "verified_parametric",
                             "a changing radius must never verify as a constant sweep")
        if result.get("supported"):
            dev = _dev(result)
            print(f"SWEEP taper: outcome {result.get('outcome')}; "
                  f"s2m {dev.get('scan_to_model.max')} (the deviation gates catch it)")
        else:
            print(f"SWEEP taper: refused — {str(result.get('note'))[:120]}")

    def test_a_nonplanar_helix_path_is_refused_without_crashing(self):
        """A tube along a helix: the planarity gate refuses it. This fixture also holds
        the regression for the survey crash (an ambiguous cylinder read c["center"] off
        a cylinder entry that carries its axis point under "point" — a helical tube was
        the first fixture to produce an ambiguous wall)."""
        mesh = _scan(_helix_tube(), max_edge=1.5)
        found = sweeping.find_sweep(mesh, {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNone(found, "a helix centreline must be refused")
        doc = App.newDocument("sweep_helix")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)     # must NOT raise
        self.assertFalse(result.get("supported"))
        self.assertTrue(result.get("note") or result.get("survey"))

    def test_the_sweep_document_round_trips(self):
        """Save, close, reopen: the bodies, the volume and the parameter expression all
        survive an FCStd round trip."""
        mesh = _scan(benchparts._swept_bend(), max_edge=1.5)
        path = os.path.join(tempfile.mkdtemp(prefix="sweep_reopen_"), "bend.FCStd")
        doc = App.newDocument("sweep_save")
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        self.assertTrue(result.get("supported") and result["build"].get("success"))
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
        self.assertIsNotNone(sheet)
        self.assertAlmostEqual(float(sheet.get("sweep_d")),
                               float(result["plan"]["parameters"]["sweep_d"]["value"]),
                               places=6)
        print(f"SWEEP reopen: volume {volume:.1f} mm^3 identical, sweep_d "
              f"{sheet.get('sweep_d')} bound")


if __name__ == "__main__":
    unittest.main()
