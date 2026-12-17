# SPDX-License-Identifier: Apache-2.0
"""Scan-driven LOFT reconstruction: stations, sections, and the plan that grows through them.

A lofted transition (square-to-round duct, a tapered free junction) is a body whose
CROSS-SECTION VARIES ALONG AN AXIS — the one shape family neither the prismatic route
(constant sections between parallel planes) nor the rotational route (a profile revolved
about an axis) can express, and the survey therefore classifies ``hybrid_mechanical`` or
``organic_or_hybrid``. This module is the finder for that family, called by
``reconstruct._plan_from_survey`` exactly like ``inclined`` is for edge bevels: only when
the measured class would otherwise be refused, never as a rival to a class the survey
already explained.

Detection is slicing, not hoping: planes perpendicular to each candidate axis are cut
through the working mesh (``section.slice_loops`` — exact chord chaining), every station
must close into loops, and the LOFT evidence is measured from the station series:

- area VARIES along the axis (a constant series is an extrusion; a step between two
  constants is a prismatic level stack — both belong to routes that already ran);
- the variation is SMOOTH (adjacent stations differ by less than the step gate — a smooth
  loft, not a level stack the classifier happened to miss);
- exactly ONE closed outer loop per station (an interior loop is a hole through a varying
  section; v1 reports it rather than model it — never a silently dropped feature);
- each outer loop fits a native profile (circle / rectangle / slot / polyline+arcs).

``plan_loft`` emits the FeaturePlan the native builder already knows: one constrained
sketch per selected station (same u axis at every station — a shared frame is what keeps
the loft from twisting), then one ``loft`` op whose sections are the station sketches in
axis order. Dimensions are named parameters (diameters, widths, heights) with the station
slice as their measured source; polyline stations carry their measured segments (the
engine's noise-fitted arcs stay under-constrained by design, reported by the builder).
"""

from __future__ import annotations

import math

import numpy as np

from . import section

# station sampling along a candidate axis (before section selection)
_STATION_SLICES = 24
# a smooth loft: adjacent stations may differ by at most this fraction of area
_SMOOTH_MAX_STEP = 0.30
# ...and the series must actually vary: total swing between the smallest and largest
_VARY_MIN = 0.15
# the mid-axis refinement station is only included when its section fit IS the section
# (max point-to-fit residual, mm): a loose fit injected as a section mis-shapes the blend
_MID_REFINE_RMS = 0.05
# how far the end stations sit inside the end planes: the exact boundary slice chains
# on end-plane facets, but a large inset mis-places the design sections themselves
_END_INSET = 0.1
_TOL = 0.08                  # section fit tolerance (mm) at scan density


def _loop_area(loop) -> float:
    return float(section._polygon_area(np.asarray(loop, dtype=float))) if len(loop) > 2 else 0.0


def _loop_centroid(loop):
    """The (u, v) centroid of one closed station loop (vertex mean: tessellation
    density is near-uniform along a fitted run, and only the PATH matters here)."""
    pts = np.asarray(loop, dtype=float)
    return pts.mean(axis=0) if len(pts) else np.zeros(2)


def _axis_station(mesh, axis, origin, t):
    """The closed loops of the mesh cut at ``origin + t * axis``, in that plane's (u, v)."""
    point = np.asarray(origin, dtype=float) + t * np.asarray(axis, dtype=float)
    return section.slice_loops(mesh, point, axis)


def _section_tol(survey):
    """The station section-fit tolerance, scaled to the scan's sampling density (see
    sweeping._section_tol — the same rule for the loft stations)."""
    mean_edge = float(((survey or {}).get("quality") or {}).get("mean_edge_mm") or 0.0)
    return max(_TOL, 0.15 * mean_edge)


def find_loft(mesh, survey, diag=None):
    """Measured loft evidence on ``mesh``, or ``None`` with the reasons in the survey note.

    Candidate axes are the bounding box's three world axes (a loft's blend axis is a
    design axis; the world-aligned scan frame is the honest first hypothesis, and a
    reoriented part still carries one axis-aligned dominant direction after the repair
    copy is re-meshed). Each axis is sliced at ``_STATION_SLICES`` stations between the
    insetting planes; the first axis whose station series satisfies every loft gate wins.
    """
    box = (diag or {}).get("size_mm") or None
    if box is None:
        bb = mesh.BoundBox
        box = [bb.XLength, bb.YLength, bb.ZLength]
        centre = [(bb.XMin + bb.XMax) / 2.0, (bb.YMin + bb.YMax) / 2.0, (bb.ZMin + bb.ZMax) / 2.0]
    else:
        bb = mesh.BoundBox
        centre = [(bb.XMin + bb.XMax) / 2.0, (bb.YMin + bb.YMax) / 2.0, (bb.ZMin + bb.ZMax) / 2.0]
    origin = np.asarray(centre, dtype=float)
    tol = _section_tol(survey)
    rejects = []
    for k, axis in enumerate((np.array([1.0, 0, 0]), np.array([0, 1.0, 0]), np.array([0, 0, 1.0]))):
        extent = float(box[k])
        if extent <= 1e-6:
            rejects.append(f"axis {k}: degenerate extent")
            continue
        # inset from the end planes: the exact boundary slice chains on end-plane
        # facets, but a LARGE inset mis-places the design sections themselves (the
        # blend's shrink over the first 0.5 mm WAS the whole benchmark deviation:
        # 0.508 mm -> 0.102 mm at 0.1). 0.1 mm is interior enough to chain the side
        # facets and close enough that the section is the end face's own outline.
        inset = _END_INSET
        ts = np.linspace(-extent / 2.0 + inset, extent / 2.0 - inset, _STATION_SLICES)
        stations = []
        bad = None
        for t in ts:
            loops, opens = _axis_station(mesh, axis, origin, t)
            if not loops:
                bad = f"axis {k}: no closed section at t={t:.2f}"
                break
            if len(loops) != 1:
                bad = (f"axis {k}: {len(loops)} closed loops at t={t:.2f} — an interior "
                       "loop through a varying section is not modelled in v1")
                break
            shape = section.detect_shape(loops[0], tol=tol)
            if shape is None:
                bad = f"axis {k}: the section at t={t:.2f} fits no native profile"
                break
            stations.append({"t": float(t), "loop": loops[0], "area": _loop_area(loops[0]),
                             "shape": shape, "centroid": _loop_centroid(loops[0])})
        if bad is not None:
            rejects.append(bad)
            continue
        areas = np.array([s["area"] for s in stations])
        positive = areas[areas > 1e-9]
        if not len(positive):
            rejects.append(f"axis {k}: every station is degenerate")
            continue
        vary = float(positive.max() - positive.min()) / float(positive.mean())
        if vary < _VARY_MIN:
            rejects.append(f"axis {k}: near-constant sections (swing {vary:.3f}) — an extrusion, "
                           "not a loft")
            continue
        steps = np.abs(np.diff(areas)) / np.maximum(np.abs((areas[:-1] + areas[1:]) / 2.0), 1e-9)
        if steps.max() > _SMOOTH_MAX_STEP:
            # two constant shelves with one jump between them is a prismatic level stack
            rejects.append(f"axis {k}: an abrupt section step ({steps.max():.2f}) — a level "
                           "stack, not a smooth transition")
            continue
        # a LOFT stacks its design sections ALONG the axis: the station centroids stay on
        # the axis line. A centroid path that curves away from it is a constant section
        # bent along a path — a SWEPT component (sweeping.find_sweep's case), never a loft.
        centroids = np.array([s["centroid"] for s in stations])
        spread = float(np.linalg.norm(centroids - centroids.mean(axis=0), axis=1).max())
        if spread > 0.6 * float(np.abs(areas).max() ** 0.5) or spread > 0.1 * extent:
            rejects.append(f"axis {k}: the section centroid path curves away from the axis "
                           f"({spread:.2f} mm) — a swept component, not a stacked loft")
            continue
        return _select_stations(stations, axis, origin, vary, rejects)
    return None


def _fit_residual(st):
    """How far the station's fitted shape is from the MEASURED section (mm): 0 means
    the fit is the section itself; a loose fit is an approximation of it."""
    loop = np.asarray(st.get("loop") or [], dtype=float)
    if len(loop) < 3:
        return float("inf")
    sh = st["shape"]
    kind = sh.get("shape")
    if kind == "profile":
        return float(sh.get("rms_max") or 0.0)      # the fitter's own arc-run residual
    if kind == "circle":
        c = np.asarray(sh.get("center") or [0.0, 0.0], dtype=float)
        r = float(sh.get("radius") or 0.0)
        return float(np.abs(np.linalg.norm(loop - c, axis=1) - r).max())
    if kind == "rectangle":
        c = np.asarray(sh.get("center") or [0.0, 0.0], dtype=float)
        w, h = float(sh.get("width") or 0.0) / 2.0, float(sh.get("height") or 0.0) / 2.0
        d = np.abs(loop - c)
        inside = (d[:, 0] <= w) & (d[:, 1] <= h)
        dist = np.where(inside,
                        np.minimum(np.maximum(w - d[:, 0], 0.0), np.maximum(h - d[:, 1], 0.0)),
                        np.hypot(np.maximum(d[:, 0] - w, 0.0), np.maximum(d[:, 1] - h, 0.0)))
        return float(dist.max())
    return float("inf")      # slot: no residual computed in v1, never a refinement


def _select_stations(stations, axis, origin, vary, rejects):
    """Both end sections plus AT MOST ONE mid-axis refinement station.

    Measured on the square-to-circle benchmark through the real builder (the accuracy
    campaign's Phase B experiments): the kernel's own smooth blend between the two
    MEASURED end sections already reproduces the source blend (0.10 mm max deviation);
    ONE tight mid-section refines it further (model-to-scan 0.18 -> 0.10 mm); a LOOSE
    native fit injected as an intermediate section mis-shapes the blend (a rectangle
    fit of the blend's rounded interior: 0.47 mm), and MULTIPLE intermediate sections
    ripple the surface or fail recompute outright (two profile intermediates:
    BRep_API command not done). So the plan is the two ends, plus the mid station
    exactly when its fit residual says the fit IS the measured section; every other
    measured station is recorded as approximated evidence, never silently dropped."""
    picked = [0, len(stations) - 1]
    mid = len(stations) // 2
    mid_residual = _fit_residual(stations[mid])
    refined = 0 < mid < len(stations) - 1 and mid_residual <= _MID_REFINE_RMS
    if refined:
        picked.append(mid)
    picked = sorted(set(picked))
    chosen = [stations[i] for i in picked]
    # one shared in-plane u axis for every station (a per-station frame could twist the loft)
    _n, u, _v = section._plane_frame(axis)
    points = []
    for s in chosen:
        centre = np.asarray(origin, dtype=float) + s["t"] * np.asarray(axis, dtype=float)
        shape = s["shape"]
        offset = np.asarray(shape.get("center") or [0.0, 0.0], dtype=float)
        points.append({"axis_t": s["t"], "origin": centre + float(offset[0]) * u + float(offset[1]) * _v,
                       "plane_origin": centre.tolist(), "shape": shape, "area": s["area"]})
    return {"axis": [float(c) for c in axis], "stations": points,
            "u_dir": [float(c) for c in u], "area_swing": round(vary, 4),
            "station_count": len(points), "rejects": rejects,
            "measured_stations": len(stations), "mid_refined": bool(refined),
            "mid_residual_mm": round(float(mid_residual), 4),
            "confidence": round(min(vary / 0.6, 1.0), 3)}


def _sanitize_profile(shape):
    """One measured section profile with SUB-NOISE segments collapsed: the fitter's
    run-splitting can emit a micro-edge (a 0.02 mm line at a corner run boundary --
    measured), and a wire carrying it breaks the kernel's ThruSections correspondence
    (BRep_API command not done) while the SAME section one slice over, without the
    micro-edge, builds and verifies. Collapsing a segment shorter than
    ``_MID_REFINE_RMS`` moves the contour by at most that length -- under every
    deviation gate and under the fitter's own refinement residual.

    Returns ``(profile_dict, collapsed_count)`` -- the count is reported, never silent."""
    segs = [dict(s) for s in shape["segments"]]
    start = list(shape["start"])
    collapsed = 0
    out = []
    cur = start
    for seg in segs:
        to = seg["to"]
        if math.dist(cur, to) < _MID_REFINE_RMS:
            # sub-noise edge: absorb it into the wire (the contour moves < the gate)
            collapsed += 1
            if out:
                out[-1]["to"] = list(to)      # the predecessor runs to this endpoint
            else:
                start = list(to)              # the wire simply starts further along
            cur = list(to)
            continue
        out.append(dict(seg))
        cur = list(to)
    return {"shape": "profile", "start": [round(float(c), 4) for c in start],
            "segments": out}, collapsed


def plan_loft(loft, source) -> tuple[dict, dict]:
    """The FeaturePlan of a measured loft: station sketches + the native loft op.

    The stations are the two measured end sections plus — when its fit residual says
    the fit IS the section — one mid-axis refinement. The kernel's own behaviour,
    measured through the real builder (Phase B): the smooth AdditiveLoft between the
    measured ends reproduces the source blend; ONE tight intermediate section (native
    OR the fitter's arc/line profile — both build and both stay editable) refines it;
    LOOSE fits injected as sections mis-shape the blend, and MULTIPLE intermediates
    ripple or fail recompute. Every measured station the blend only approximates is
    reported in the meta, never silently dropped. Dimensions become named parameters
    with the station slice as their measured source.
    """
    stations = loft["stations"]
    if len(stations) < 2:
        return None, {"reason": f"only {len(stations)} measured station(s) survived "
                                "selection (a loft needs its two end sections)"}
    params: dict = {}
    features: list = []
    collapsed_total = 0
    axis = np.asarray(loft["axis"], dtype=float)
    u = np.asarray(loft["u_dir"], dtype=float)
    sketch_ids = []

    def _measured(ref_text):
        return {"kind": "scan_fit", "ref": str(ref_text)}

    for i, st in enumerate(stations):
        sid = f"station{i}_sk"
        shape = st["shape"]
        if shape.get("shape") == "circle":
            key = f"station{i}_d"
            params[key] = {"value": round(2.0 * float(shape["radius"]), 3),
                           "source": _measured(source(i))}
            profile = {"shape": "circle", "diameter": key}
        elif shape.get("shape") == "rectangle":
            kw, kh = f"station{i}_w", f"station{i}_h"
            params[kw] = {"value": round(float(shape["width"]), 3),
                          "source": _measured(source(i))}
            params[kh] = {"value": round(float(shape["height"]), 3),
                          "source": _measured(source(i))}
            profile = {"shape": "rectangle", "width": kw, "height": kh}
        elif shape.get("shape") == "profile":
            # the section fitter's own arc/line runs: the measured section, with
            # sub-noise edges collapsed (a 0.02 mm fitter artifact breaks ThruSections)
            profile, n_collapsed = _sanitize_profile(shape)
            if n_collapsed:
                collapsed_total += n_collapsed
        else:   # "slot": its own measured fields, kept verbatim
            profile = {"shape": "slot", "length": round(float(shape.get("length") or 0.0), 3),
                       "width": round(float(shape.get("width") or 0.0), 3)}
        features.append({"id": sid, "op": "sketch",
                         "plane": {"normal": [float(c) for c in axis],
                                   "origin": np.asarray(st["origin"], dtype=float).tolist(),
                                   "x_dir": [float(c) for c in u]},
                         "profile": profile})
        sketch_ids.append(sid)
    features.append({"id": "loft1", "op": "loft", "sketch": sketch_ids[0],
                     "sections": sketch_ids[1:], "ruled": False})
    plan = {
        "schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
        "units": "mm", "target": "freecad", "parameters": params, "features": features,
        "notes": [f"route loft_transition; {len(sketch_ids)} station sketch(es) along the "
                  f"measured axis, area swing {loft['area_swing']:.3f}; native "
                  "PartDesign AdditiveLoft through the stations in axis order"],
    }
    meta = {"route": "loft_transition", "stations": len(sketch_ids),
            "area_swing": loft["area_swing"], "axis": loft["axis"],
            "measured_stations": loft.get("measured_stations"),
            "mid_refinement": (
                {"included": bool(loft.get("mid_refined")),
                 "fit_residual_mm": loft.get("mid_residual_mm")})}
    if collapsed_total:
        meta["collapsed_micro_segments"] = collapsed_total
    return plan, meta
