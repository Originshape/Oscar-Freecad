# SPDX-License-Identifier: Apache-2.0
"""Benchmark component builders and scan-defect injection for the reconstruction benchmark.

Every part built here is SYNTHETIC ground truth (FreeCAD primitives), clearly labelled as
such: it exists to measure the reconstruction engine against known geometry, never to
impersonate a real scan. The one real scan in the benchmark (the owner's Base.STL) is
referenced by absolute path in tests/test_recon_real_scan.py and never copied or modified.

Defect styles mirror what a real scan carries (measured on Base.STL: 8 boundary loops, 7
self-intersecting facet pairs, open mesh):
- "clean"    — the tessellated ground truth as exported;
- "noisy"    — Gaussian vertex noise (sigma mm, seeded), shared vertices move together;
- "dropout"  — a region of facets removed (an open mesh: unscanned surface);
- "holes_unscanned" — the walls of cylinder features removed (unscanned hole walls).

The outcome classification (SUCCESS / PARTIAL / REFUSED / FAILED) lives here so the
benchmark rows and the real-scan run classify identically.
"""

import math

import numpy as np

import FreeCAD as App
import Mesh
import MeshPart
import Part

V = App.Vector


def _box(w, d, h, at=(0, 0, 0)):
    return Part.makeBox(w, d, h, V(*at))


def _cyl(r, h, at=(0, 0, 0), direction=(0, 0, 1)):
    return Part.makeCylinder(r, h, V(*at), V(*direction))


def _loft_sq_circle(square=24.0, radius=9.0, height=26.0):
    """A square-to-circle transition: the canonical simple lofted component."""
    import Part as P

    base = P.Face(P.makePolygon([V(-square / 2, -square / 2, 0), V(square / 2, -square / 2, 0),
                                 V(square / 2, square / 2, 0), V(-square / 2, square / 2, 0),
                                 V(-square / 2, -square / 2, 0)]))
    wire = P.Wire([P.makeCircle(radius, V(0, 0, height), V(0, 0, 1))])
    return P.makeLoft([base, P.Face(wire)], True)


def _swept_bend(tube_r=3.0, bend_r=60.0, half_deg=20.0):
    """A round tube swept along a gentle planar bend, as an exact TORUS SEGMENT (a tube
    along a circular arc IS a partial torus — the mathematically exact ground truth, no
    pipe-shell placement quirks). The v1-detectable swept family: the path stays within
    ~20 deg of its mean axis so fixed-axis station slicing keeps near-perpendicular
    sections; a 90 deg elbow leaves that frame and is honestly refused."""
    import math

    import Part as P

    torus = P.makeTorus(bend_r, tube_r, V(0, 0, 0), V(0, 1, 0))
    a = math.radians(half_deg)
    tube = torus
    # keep the segment phi in [-half, +half] measured around +X: the phi=+half bound is
    # the rotated +Z half-space; the phi=-half bound is the same rotation mirrored 180 deg
    for rot_deg in (180.0 - math.degrees(a), math.degrees(a)):
        box = P.makeBox(6 * bend_r, 6 * bend_r, 6 * bend_r,
                        V(-3 * bend_r, -3 * bend_r, 0.0))   # the +Z half-space through origin
        box.rotate(V(0, 0, 0), V(0, 1, 0), rot_deg)
        tube = tube.common(box)
    return tube


def parts() -> dict:
    """name -> benchmark row: the synthetic ground-truth shape and the honest expectation.

    ``expect`` is what the CURRENT engine owes on this row (measured, not aspirational):
    ``outcome_allow`` — outcome values that count as acceptable; ``route`` — the route the
    survey should select (None: no automatic route exists yet); ``must_ops`` — plan
    operations the row's acceptance requires; ``never_ops`` — ops that would be dishonest
    on this geometry; ``class`` — the SUCCESS/PARTIAL/REFUSED expectation.
    """
    plate = _box(60, 40, 10)
    plate_holes = _box(60, 40, 10)
    for x, y in ((15, 10), (45, 10), (15, 30), (45, 30)):
        plate_holes = plate_holes.cut(_cyl(4, 30, (x, y, -10)))

    # a four-hole flange: a revolved ring (bore R10, rim R25) with four bolt holes on a R17.5 circle
    flange = Part.makeCylinder(25, 8).cut(Part.makeCylinder(10, 30, V(0, 0, -10)))
    for k in range(4):
        a = math.radians(45 + 90 * k)
        flange = flange.cut(_cyl(2.5, 30, (17.5 * math.cos(a), 17.5 * math.sin(a), -10)))

    stepped_shaft = _cyl(10, 30).fuse(_cyl(15, 15))

    slotted = _box(60, 40, 10)
    for cx in (20, 40):
        slotted = slotted.cut(_box(12, 8, 30, (cx - 6, 16, -10)))

    # an arched bracket: two side walls under a half-round arch (the arch is the unmodelled part)
    arch = Part.makeBox(50, 12, 30, V(0, 0, 10)).cut(
        Part.makeCylinder(15, 40, V(25, -14, 20), V(0, 1, 0)))
    arch = arch.fuse(Part.makeBox(50, 12, 10))              # the base plate under the walls

    housing = _box(70, 45, 22).cut(_box(50, 30, 14, (10, 7.5, 8)))   # open-top pocket
    for x in (20, 50):
        housing = housing.cut(_cyl(3, 40, (x, 7, -6)))               # mounting holes
    housing = housing.fuse(_cyl(8, 10, (35, 22.5, 22)))              # a boss (reported, not built)

    symmetric = _box(60, 40, 10)
    for x in (45, 15):
        symmetric = symmetric.cut(_cyl(4, 30, (x, 20, -10)))         # mirror-symmetric pair

    two_bodies = Part.makeCompound([_box(40, 30, 10), _box(20, 20, 8, (70, 20, 0))])

    rows = {
        "plate": {"shape": plate,
                  "expect": {"route": "prismatic_extrusion", "outcome_allow": ["verified_parametric"],
                             "must_ops": {"sketch", "pad"}, "never_ops": {"loft", "sweep"},
                             "class": "SUCCESS"}},
        "four_hole_flange": {"shape": flange,
                             "expect": {"route": "prismatic_extrusion",
                                        "outcome_allow": ["verified_parametric"],
                                        "must_ops": {"sketch", "pad", "hole"},
                                        "never_ops": {"loft", "sweep"},
                                        "class": "SUCCESS",
                                        "notes": "the flat flange's bolt holes break pure "
                                                 "revolution evidence; the prismatic route "
                                                 "builds pad + holes + polar pattern and "
                                                 "VERIFIES (measured s2m max 0.12 mm)"}},
        "stepped_shaft": {"shape": stepped_shaft,
                          "expect": {"route": "rotational_revolution",
                                     "outcome_allow": ["verified_parametric"],
                                     "must_ops": {"sketch", "revolution"},
                                     "never_ops": {"loft", "sweep"},
                                     "class": "SUCCESS",
                                     "notes": "the step annulus anchors the staircase break "
                                              "(measured plane position, not the bled band "
                                              "edge): s2m max 0.13 mm, verified"}},
        "arched_bracket": {"shape": arch,
                           "expect": {"route": "prismatic_extrusion",
                                      "outcome_allow": ["verified_parametric"],
                                      "must_ops": {"sketch", "pad", "pocket"},
                                      "never_ops": {"loft", "sweep"},
                                      "class": "SUCCESS",
                                      "notes": "the arch is a real pocket through its measured "
                                               "cross-section (s2m max 0.014 mm) — not a "
                                               "reported approximation"}},
        "slotted_plate": {"shape": slotted,
                          "expect": {"route": "prismatic_extrusion",
                                     "outcome_allow": ["verified_parametric"],
                                     "must_ops": {"sketch", "pad", "pocket"},
                                     "never_ops": {"loft", "sweep"},
                                     "class": "SUCCESS"}},
        "housing": {"shape": housing,
                    "expect": {"route": "multi_body",
                               "outcome_allow": ["verified_parametric"],
                               "must_ops": {"sketch", "pad"},
                               "never_ops": {"loft", "sweep"},
                               "class": "SUCCESS",
                               "notes": "the boss's tangent fuse disconnects in the tessellation: "
                                        "the scan genuinely shows two bodies and the multi-body "
                                        "route builds each (prismatic box, rotational boss) — "
                                        "measured s2m max 0.069 mm, verified"}},
        "lofted_transition": {"shape": _loft_sq_circle(),
                              "expect": {"route": "loft_transition",
                                         "outcome_allow": ["verified_parametric"],
                                         "must_ops": {"sketch", "loft"},
                                         "never_ops": {"pad", "revolution"},
                                         "class": "SUCCESS",
                                         "notes": "stations measured along the blend axis; end "
                                                  "sections inset 0.1 mm and ONE tight mid "
                                                  "profile (fit residual <= 0.05 mm, micro "
                                                  "segments collapsed) — measured s2m 0.102 / "
                                                  "m2s 0.10 mm; the outcome tier is earned by "
                                                  "the deviation gates, never asserted"}},
        "swept_component": {"shape": _swept_bend(),
                            "expect": {"route": "swept_component",
                                       "outcome_allow": ["verified_parametric"],
                                       "must_ops": {"sketch", "sweep"},
                                       "never_ops": {"pad", "revolution"},
                                       "class": "SUCCESS",
                                       "notes": "a gentle planar bend (path within ~20 deg of "
                                                "its mean axis): ONE native Sketcher ARC spine "
                                                "fit to the measured centroid path (interior "
                                                "stations only, circumcircle seed), its "
                                                "endpoints from the MESH's own angular extent "
                                                "— measured s2m 0.068 / m2s 0.080 mm; a 90 "
                                                "deg elbow leaves the station frame and is "
                                                "refused honestly"}},
        "symmetric_component": {"shape": symmetric,
                                "expect": {"route": "prismatic_extrusion",
                                           "outcome_allow": ["verified_parametric"],
                                           "must_ops": {"sketch", "pad", "hole"},
                                           "never_ops": {"loft", "sweep"},
                                           "class": "SUCCESS"}},
        "multi_body_component": {"shape": two_bodies,
                                 "expect": {"route": "multi_body",
                                            "outcome_allow": ["verified_parametric"],
                                            "must_ops": {"sketch", "pad"},
                                            "never_ops": set(),
                                            "class": "SUCCESS",
                                            "notes": "each contiguous solid its own PartDesign "
                                                     "Body; every component's own gates must "
                                                     "verify (measured 0.069 mm)"}},
    }
    return rows


# --------------------------------------------------------------------------- scan defect styles

def _points_facets(mesh):
    pts = np.array([[p.x, p.y, p.z] for p in mesh.Topology[0]], dtype=float)
    return pts, [tuple(int(c) for c in f) for f in mesh.Topology[1]]


def _remesh(pts, facets):
    """A mesh from vertex coordinates and facet triples (FreeCAD 1.1.4: facets are added)."""
    mesh = Mesh.Mesh()
    mesh.addFacets([tuple(tuple(float(c) for c in pts[i]) for i in f) for f in facets])
    return mesh


def noisy(mesh, sigma_mm=0.06, seed=11):
    """The same scan with Gaussian vertex noise; shared vertices move together."""
    pts, facets = _points_facets(mesh)
    return _remesh(pts + np.random.default_rng(seed).normal(0.0, sigma_mm, pts.shape), facets)


def dropout(mesh, box, seed=11, fraction=1.0):
    """The same scan with the facets whose centroid lies in ``box`` ((x0,y0,z0),(x1,y1,z1)) removed
    (an open mesh, like an unscanned region). ``fraction`` < 1 removes a seeded random subset."""
    pts, facets = _points_facets(mesh)
    lo, hi = np.asarray(box[0], dtype=float), np.asarray(box[1], dtype=float)
    centroids = np.array([pts[list(f)].mean(axis=0) for f in facets]) if facets else np.zeros((0, 3))
    inside = np.all((centroids >= lo) & (centroids <= hi), axis=1) if len(centroids) else np.zeros(0, bool)
    if fraction < 1.0 and inside.any():
        rng = np.random.default_rng(seed)
        keep = rng.random(len(inside)) >= fraction
        inside = inside & ~keep
    return _remesh(pts, [f for f, drop in zip(facets, inside) if not drop])


def unscanned_hole_walls(mesh, centers, axis=(0, 0, 1), band_mm=1.5):
    """Remove the cylindrical wall facets of the holes at ``centers`` (points on the axis) — the
    classic scanner shadow: the entry circle is measured, the wall is missing. A facet drops when
    its centroid is within ``band_mm`` of a hole axis AND its normal is not roughly parallel to
    ``axis`` (the flat top/bottom facets stay: they carry the entry-circle evidence)."""
    pts, facets = _points_facets(mesh)
    axis = np.asarray(axis, dtype=float)
    axis = axis / np.linalg.norm(axis)
    centers = np.asarray(centers, dtype=float).reshape(-1, 3)
    keep = []
    for f in facets:
        tri = pts[list(f)]
        n = np.cross(tri[1] - tri[0], tri[2] - tri[0])
        norm = np.linalg.norm(n)
        parallel = norm > 1e-12 and abs(float(np.dot(n / norm, axis))) > 0.35
        if parallel:
            keep.append(f)
            continue
        centroid = tri.mean(axis=0)
        for c in centers:
            d = centroid - c
            along = float(np.dot(d, axis))
            radial = d - along * axis
            if np.linalg.norm(radial) <= band_mm:
                break
        else:
            keep.append(f)
    return _remesh(pts, keep)


def tessellate(shape, max_edge_mm=1.5):
    """The ground truth as a scan-density mesh (edges at most ``max_edge_mm``)."""
    return MeshPart.meshFromShape(Shape=shape, MaxLength=max_edge_mm)


def scan(shape, style="clean"):
    """The part as a benchmark scan. ``style``: clean | noisy | dropout."""
    mesh = tessellate(shape)
    if style == "noisy":
        return noisy(mesh)
    if style == "dropout":
        bb = shape.BoundBox
        return dropout(mesh, ((bb.XMin + 0.4 * bb.XLength, bb.YMin, bb.ZMin),
                              (bb.XMin + 0.55 * bb.XLength, bb.YMax, bb.ZMax)))
    return mesh


def classify(result) -> str:
    """The benchmark outcome class of one ``recon.reconstruct`` result.

    SUCCESS  — supported, built, and the engine called it verified;
    PARTIAL  — supported and built, but the engine itself capped the outcome below verified
               (the honest PARTIAL of the brief: some geometry reconstructed, limitations
               documented in the result's own meta);
    REFUSED  — the engine refused before building (``supported`` false);
    FAILED   — a build was attempted and did not satisfy its own acceptance (build failure,
               or an outcome below the row's allowance when the row demanded better).
    """
    if not result.get("supported"):
        return "REFUSED"
    build = result.get("build") or {}
    if not build.get("success"):
        return "FAILED"
    if result.get("outcome") == "verified_parametric":
        return "SUCCESS"
    return "PARTIAL"
