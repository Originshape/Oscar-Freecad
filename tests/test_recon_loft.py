# SPDX-License-Identifier: Apache-2.0
"""The scan-driven LOFT route: stations measured from the mesh, station sketches, the
native AdditiveLoft through them — end to end through the REAL ``recon.reconstruct``.

Fixtures are SYNTHETIC ground truth (a smooth square-to-circle loft, a scaled square
taper), tessellated at scan density. The survey refuses their class (hybrid/organic),
the loft finder measures the station series, the strategy layer selects
``loft_transition``, and the native builder grows the solid. A prismatic plate and a
curved tube both PROVE the finder's discrimination: neither may take the loft route.

Phase B (the accuracy campaign) extends the coverage with the measured family: a
circle-to-circle transition, an offset rect-to-rect transition (a jogged duct), a
rounded-rect base (arc+line PROFILE sections — the micro-segment sanitation path), a
REVERSED orientation, the at-most-one-intermediate invariant, the kernel's honest
failure on multiple polyline intermediates, and the save/reopen round trip.
FreeCAD console run; real documents."""

import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Mesh  # noqa: E402
import MeshPart  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar.recon import reconstruct  # noqa: E402
from freecad.Oscar.recon import lofting  # noqa: E402
from freecad.Oscar.recon import section as section_mod  # noqa: E402

V = App.Vector

_VERIFY_MM = 0.3          # the engine's own deviation gate


def _loft_sq_circle(square=24.0, radius=9.0, height=26.0):
    base = Part.Face(Part.makePolygon([V(-square / 2, -square / 2, 0), V(square / 2, -square / 2, 0),
                                       V(square / 2, square / 2, 0), V(-square / 2, square / 2, 0),
                                       V(-square / 2, -square / 2, 0)]))
    wire = Part.Wire([Part.makeCircle(radius, V(0, 0, height), V(0, 0, 1))])
    return Part.makeLoft([base, Part.Face(wire)], True)


def _loft_circles(d0=18.0, d1=10.0, height=22.0):
    """A circle-to-circle transition (a tapered duct): both end stations are NATIVE
    circle fits — no polyline section anywhere in the plan."""
    return Part.makeCone(d0 / 2, d1 / 2, height)


def _loft_offset_rects(w=24.0, h=16.0, offset=6.0, height=18.0):
    """A rect-to-rect JOGGED transition: the top rectangle is offset. Measured family
    boundary: two parallel edges are always coplanar, so every ruled side of an
    offset rect-to-rect loft is PLANAR — the survey's plane share owns it as
    prismatic; the loft probe never hijacks a class the survey explained."""
    def rect(cx, z):
        return Part.Face(Part.makePolygon([V(cx - w / 2, -h / 2, z), V(cx + w / 2, -h / 2, z),
                                           V(cx + w / 2, h / 2, z), V(cx - w / 2, h / 2, z),
                                           V(cx - w / 2, -h / 2, z)]))
    return Part.makeLoft([rect(-offset / 2, 0), rect(offset / 2, height)], True)


def _rounded_rect_face(w=26.0, h=20.0, r=6.0, z=0.0):
    """A rounded rectangle built from 4 lines + 4 arcs (exact, no fillet kernel
    round-trip): the section the fitter reads as an ARC+LINE profile."""
    x, y = w / 2 - r, h / 2 - r
    k = r * math.cos(math.pi / 4)
    edges = [
        Part.LineSegment(V(-x, -h / 2, z), V(x, -h / 2, z)).toShape(),
        Part.Arc(V(x, -h / 2, z), V(x + k, -y - k, z), V(w / 2, -y, z)).toShape(),
        Part.LineSegment(V(w / 2, -y, z), V(w / 2, y, z)).toShape(),
        Part.Arc(V(w / 2, y, z), V(x + k, y + k, z), V(x, h / 2, z)).toShape(),
        Part.LineSegment(V(x, h / 2, z), V(-x, h / 2, z)).toShape(),
        Part.Arc(V(-x, h / 2, z), V(-x - k, y + k, z), V(-w / 2, y, z)).toShape(),
        Part.LineSegment(V(-w / 2, y, z), V(-w / 2, -y, z)).toShape(),
        Part.Arc(V(-w / 2, -y, z), V(-x - k, -y - k, z), V(-x, -h / 2, z)).toShape()]
    return Part.Face(Part.Wire(edges))


def _loft_rounded_rect_to_circle(radius=9.0, height=24.0):
    """A rounded-rectangle base to a circle: the base station measures as an ARC+LINE
    profile (the sanitation path), the top as a native circle."""
    base = _rounded_rect_face()
    wire = Part.Wire([Part.makeCircle(radius, V(0, 0, height), V(0, 0, 1))])
    return Part.makeLoft([base, Part.Face(wire)], True)


def _tapered_square(base=24.0, top=10.0, height=20.0):
    b = Part.Face(Part.makePolygon([V(-base / 2, -base / 2, 0), V(base / 2, -base / 2, 0),
                                    V(base / 2, base / 2, 0), V(-base / 2, base / 2, 0),
                                    V(-base / 2, -base / 2, 0)]))
    t = Part.Face(Part.makePolygon([V(-top / 2, -top / 2, height), V(top / 2, -top / 2, height),
                                    V(top / 2, top / 2, height), V(-top / 2, top / 2, height),
                                    V(-top / 2, -top / 2, height)]))
    return Part.makeLoft([b, t], True)


def _scan(shape, max_edge=1.5):
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge)


def _dev(result):
    return {row.get("id"): row.get("value") for row in (result.get("deviation") or [])}


def _assert_verified(self, result, label):
    self.assertEqual(result.get("outcome"), "verified_parametric",
                     f"{label}: outcome {result.get('outcome')}")
    dev = _dev(result)
    for key in ("scan_to_model.max", "model_to_scan.max", "hausdorff"):
        self.assertIsNotNone(dev.get(key), f"{label}: missing deviation row {key}")
        self.assertLessEqual(dev[key], _VERIFY_MM,
                             f"{label}: {key} = {dev[key]} mm exceeds the gate")
    print(f"LOFT {label}: verified_parametric; s2m {dev.get('scan_to_model.max')} "
          f"m2s {dev.get('model_to_scan.max')} hausdorff {dev.get('hausdorff')} "
          f"p95 {dev.get('scan_to_model.p95')} p99 {dev.get('scan_to_model.p99')}")


class LoftRouteTest(unittest.TestCase):
    def _run(self, shape, max_edge=1.5):
        mesh = _scan(shape, max_edge=max_edge)
        doc = App.newDocument("loft")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        return result, doc, mesh

    def test_station_finder_measures_the_blend_axis(self):
        """The finder alone: stations along Z, area swinging from the square to the
        circle, centroids on the axis (no curve — a loft, not a sweep)."""
        mesh = _scan(_loft_sq_circle())
        found = lofting.find_loft(mesh, {"classification": {"class": "hybrid_mechanical"}})
        self.assertIsNotNone(found)
        self.assertEqual(found["axis"], [0.0, 0.0, 1.0])
        self.assertGreaterEqual(found["station_count"], 2)
        self.assertGreater(found["area_swing"], 0.15)
        stations = found["stations"]
        first, last = stations[0], stations[-1]
        self.assertGreater(first["area"], last["area"])      # square shrinks toward the circle

    def test_square_to_circle_reconstructs_through_native_loft(self):
        result, doc, mesh = self._run(_loft_sq_circle())
        self.assertTrue(result.get("supported"), result.get("note"))
        selected = (result.get("meta") or {}).get("strategy_selection") or {}
        self.assertEqual(selected.get("selected"), "loft_transition")
        self.assertEqual((result.get("meta") or {}).get("route"), "loft_transition")
        ops = [f.get("op") for f in result["plan"]["features"]]
        self.assertIn("loft", ops)
        self.assertGreaterEqual(ops.count("sketch"), 2)
        build = result["build"]
        self.assertTrue(build.get("success"), build.get("error"))
        body = doc.getObject(build["body"])
        self.assertTrue(body.Shape.isValid() and body.Shape.Solids)
        # measured end dimensions survive into the plan parameters
        params = result["plan"]["parameters"]
        self.assertIn("station0_w", params)                   # the square base, measured
        diameters = [k for k in params if k.endswith("_d")]
        self.assertTrue(diameters, "the circular station's diameter must be a parameter")
        # the deviation gates earned the outcome (whatever tier) — evidence, not assertion
        self.assertTrue(result.get("deviation"))
        _assert_verified(self, result, "sq->circle")
        meta = result.get("meta") or {}
        print(f"BENCH loft sq->circle: stations {meta.get('stations')}; "
              f"mid_refinement {meta.get('mid_refinement')}; "
              f"collapsed {meta.get('collapsed_micro_segments')}")

    def test_the_section_count_invariant_holds(self):
        """The kernel contract: the loft op carries the two end sections plus AT MOST
        ONE mid-axis refinement — multiple intermediates break ThruSections (measured:
        two profile intermediates, BRep_API command not done; three-plus, surface
        ripple). The plan may never emit more."""
        result, _doc, _mesh = self._run(_loft_sq_circle())
        self.assertTrue(result.get("supported"), result.get("note"))
        loft_ops = [f for f in result["plan"]["features"] if f.get("op") == "loft"]
        self.assertEqual(len(loft_ops), 1)
        self.assertLessEqual(len(loft_ops[0].get("sections") or []), 2,
                             "at most one mid refinement between the end sections")
        meta = result.get("meta") or {}
        self.assertIn("mid_refinement", meta)          # the refinement decision is recorded
        self.assertIn("measured_stations", meta)

    def test_circle_to_circle_transition_verifies(self):
        """Both end stations are native circle fits — the cleanest loft: no polyline
        section, the deviation gates verify."""
        result, _doc, _mesh = self._run(_loft_circles())
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "loft_transition")
        _assert_verified(self, result, "circle->circle")

    def test_rect_to_rect_transitions_are_survey_owned_not_lofted(self):
        """A jogged duct (the top rectangle offset): two parallel edges are always
        coplanar, so every ruled side is planar and the survey classifies it
        PRISMATIC — the loft route never hijacks a class the survey explained. The
        owning route may build (honestly judged) or refuse; the loft op is never
        claimed. The rect family the LOFT route owns and verifies is the
        rounded-rect transition (the test above)."""
        result, _doc, _mesh = self._run(_loft_offset_rects())
        if result.get("supported"):
            self.assertNotEqual((result.get("meta") or {}).get("route"), "loft_transition")
            self.assertNotIn("loft", [f.get("op") for f in result["plan"]["features"]])
        else:
            self.assertIsNotNone(result.get("survey"))
        dev = _dev(result)
        print(f"LOFT rect->rect-offset: route {(result.get('meta') or {}).get('route')}; "
              f"outcome {result.get('outcome')}; s2m {dev.get('scan_to_model.max')} "
              f"(survey-owned, honestly judged)")

    def test_rounded_rect_to_circle_verifies(self):
        """A rounded-rectangle base: the base station measures as an ARC+LINE profile
        section (with micro-segments collapsed) — the profile path at an END station."""
        result, _doc, _mesh = self._run(_loft_rounded_rect_to_circle())
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "loft_transition")
        _assert_verified(self, result, "rounded-rect->circle")

    def test_reversed_orientation_still_verifies(self):
        """The same blend flipped: the circle is now the FIRST station (the axis order
        reversed) — the plan grows the same solid and the gates verify."""
        flipped = _loft_sq_circle().rotate(V(0, 0, 0), V(1, 0, 0), 180.0)
        result, _doc, _mesh = self._run(flipped)
        self.assertTrue(result.get("supported"), result.get("note"))
        self.assertEqual((result.get("meta") or {}).get("route"), "loft_transition")
        _assert_verified(self, result, "sq->circle-reversed")

    def test_micro_segment_sanitation_collapses_subnoise_edges(self):
        """The fitter's sub-noise artifact (a 0.02 mm closing edge measured in the
        blend's mid profile) breaks ThruSections — the sanitation collapses it and
        REPORTS the count, never silently."""
        shape = {"shape": "profile", "start": [0.0, 0.0],
                 "segments": [{"type": "line", "to": [5.0, 0.0]},
                              {"type": "arc", "to": [0.0, 5.0], "center": [0.0, 0.0],
                               "ccw": True},
                              {"type": "line", "to": [0.02, 0.0]},      # sub-noise micro-edge
                              {"type": "line", "to": [0.0, 0.0]}]}
        profile, collapsed = lofting._sanitize_profile(shape)
        self.assertEqual(collapsed, 1, "the 0.02 mm edge must be collapsed and counted")
        self.assertTrue(all(
            math.hypot(seg["to"][0] - prev["to"][0], seg["to"][1] - prev["to"][1]) >=
            lofting._MID_REFINE_RMS
            for prev, seg in zip(profile["segments"], profile["segments"][1:])))

    def test_multiple_polyline_intermediates_are_judged_never_faked(self):
        """The measured kernel behaviour, end to end through the agent's amended-plan
        path: TWO SANITATED polyline intermediates BUILD (the historical BRep_API
        failure was the micro-edge, not the count — sanitation fixed it), and the
        multi-section ripple is then JUDGED by the deviation gates: never a false
        verified outcome. The planner itself still emits at most one intermediate."""
        mesh = _scan(_loft_sq_circle())
        doc = App.newDocument("loft_kernel")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        bb = mesh.BoundBox
        import numpy as np

        CX, CY = (bb.XMin + bb.XMax) / 2.0, (bb.YMin + bb.YMax) / 2.0
        profiles = []
        for z in (9.0, 17.0):
            loops, _o = section_mod.slice_loops(mesh, np.array([CX, CY, z]),
                                                np.array([0.0, 0.0, 1.0]))
            profiles.append(section_mod.detect_shape(loops[0], tol=0.24))
        self.assertTrue(all(p.get("shape") == "profile" for p in profiles),
                        "the mid stations must measure as polyline profiles")
        feats = []
        # the two measured ends (from the finder) + BOTH mid profiles — the sketch
        # frame matches the pipeline's (origin from the finder, x_dir = +Y)
        found = lofting.find_loft(mesh, {"classification": {"class": "hybrid_mechanical"}})
        stations = found["stations"]
        rows = [(stations[0]["origin"], stations[0]["shape"]),
                ([CX, CY, 9.0], profiles[0]),
                ([CX, CY, 17.0], profiles[1]),
                (stations[-1]["origin"], stations[-1]["shape"])]
        params = {}
        for i, (origin, sh) in enumerate(rows):
            sid = f"station{i}_sk"
            if sh.get("shape") == "circle":
                params[f"{sid}_d"] = {"value": round(2.0 * float(sh["radius"]), 3),
                                      "source": {"kind": "scan_fit",
                                                 "ref": "station slice measurement"}}
                profile = {"shape": "circle", "diameter": f"{sid}_d"}
            elif sh.get("shape") == "rectangle":
                params[f"{sid}_w"] = {"value": round(float(sh["width"]), 3),
                                      "source": {"kind": "scan_fit",
                                                 "ref": "station slice measurement"}}
                params[f"{sid}_h"] = {"value": round(float(sh["height"]), 3),
                                      "source": {"kind": "scan_fit",
                                                 "ref": "station slice measurement"}}
                profile = {"shape": "rectangle", "width": f"{sid}_w", "height": f"{sid}_h"}
            else:
                profile, _n = lofting._sanitize_profile(sh)
            feats.append({"id": sid, "op": "sketch",
                          "plane": {"normal": [0.0, 0.0, 1.0],
                                    "origin": [float(c) for c in origin],
                                    "x_dir": [0.0, 1.0, 0.0]},
                          "profile": profile})
        feats.append({"id": "loft1", "op": "loft", "sketch": "station0_sk",
                      "sections": ["station1_sk", "station2_sk", "station3_sk"],
                      "ruled": False})
        plan = {"schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
                "units": "mm", "target": "freecad", "parameters": params,
                "features": feats}
        result = reconstruct.reconstruct(doc, obj.Mesh, plan_override=plan)
        build = result.get("build") or {}
        self.assertNotEqual(result.get("outcome"), "verified_parametric",
                            "a multi-intermediate ripple must never verify")
        dev = _dev(result)
        print(f"LOFT multi-intermediate: build={bool(build.get('success'))}; "
              f"outcome {result.get('outcome')}; s2m {dev.get('scan_to_model.max')}; "
              f"m2s {dev.get('model_to_scan.max')}")

    def test_the_loft_document_round_trips(self):
        """Save, close, reopen: the body, the volume and a station parameter survive
        an FCStd round trip."""
        mesh = _scan(_loft_sq_circle())
        path = os.path.join(tempfile.mkdtemp(prefix="loft_reopen_"), "blend.FCStd")
        doc = App.newDocument("loft_save")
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
        diameters = sorted(k for k in result["plan"]["parameters"] if k.endswith("_d"))
        self.assertAlmostEqual(float(sheet.get(diameters[-1])),
                               float(result["plan"]["parameters"][diameters[-1]]["value"]),
                               places=6)
        print(f"LOFT reopen: volume {volume:.1f} mm^3 identical, "
              f"{diameters[-1]} {sheet.get(diameters[-1])} bound")

    def test_a_planar_taper_stays_prismatic(self):
        """A square-to-square taper has four PLANAR sides: the survey's plane share
        classifies it prismatic and the loft route must never hijack a class the
        survey already explained (discrimination runs only on refusal classes)."""
        result, doc, mesh = self._run(_tapered_square())
        if result.get("supported"):
            self.assertEqual((result.get("meta") or {}).get("route"), "prismatic_extrusion")
            self.assertNotIn("loft", [f.get("op") for f in result["plan"]["features"]])
        else:
            # refused is also honest — as long as the loft route is not claimed
            self.assertIsNotNone(result.get("survey"))

    def test_a_prismatic_plate_never_takes_the_loft_route(self):
        """A plate the survey understands classifies prismatic and never reaches the
        finder: the prismatic route owns it (discrimination, not opportunism)."""
        result, doc, mesh = self._run(Part.makeBox(60, 40, 10))
        self.assertTrue(result.get("supported"))
        self.assertEqual((result.get("meta") or {}).get("route"), "prismatic_extrusion")

    def test_a_sphere_is_refused_not_lofted(self):
        """A spherical scan has varying sections but no station series the gates accept
        (single closed loops vary non-monotonically / shape classes break): the honest
        refusal with the survey as evidence must stand."""
        mesh = _scan(Part.makeSphere(20), max_edge=2.0)
        doc = App.newDocument("sphere")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        result = reconstruct.reconstruct(doc, obj.Mesh)
        self.assertFalse(result.get("supported"))
        self.assertIsNotNone(result.get("survey") or result.get("classification"))
        note = str(result.get("note") or "")
        self.assertTrue(note and "not implemented" in note,
                        f"the refusal must say why: {note!r}")


if __name__ == "__main__":
    unittest.main()
