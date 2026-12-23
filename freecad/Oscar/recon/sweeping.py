# SPDX-License-Identifier: Apache-2.0
"""Scan-driven SWEEP reconstruction: a constant section measured along a curved path.

A swept component (an elbow tube, a wire form, a curved duct) is ONE constant profile
moved along a path — the shape family the loft route cannot express (its sections vary)
and the rotational route cannot either (no axis). The survey calls such scans
``hybrid_mechanical`` or ``organic_or_hybrid``; this finder runs only on those, exactly
like ``lofting`` does, never as a rival to a class the survey already explained.

The measured signature (both parts come from the same station slicing the loft finder
uses — ``section.slice_loops`` along each world axis):

- every station cuts ONE closed loop, and the loops' SHAPE CLASS is constant (a circle
  stays a circle: the profile never changes, only its tilt in the slicing plane does);
- the station CENTROID PATH curves away from the slicing axis (a straight centroid path
  with varying sections is a loft; a curved one with a constant profile is a sweep) —
  the loft finder refuses exactly this case and hands it over;
- the centroid path is PLANAR (a plane fit through the 3D centroids holds to tolerance);
  non-planar paths (helices) are refused honestly in v1;
- the path is long relative to the profile (a bend, not a wobble) and turns gently
  enough to sweep (adjacent direction changes bounded).

``plan_sweep`` emits what the native builder already knows: the PROFILE sketch at the
least-tilted station (the minimal-area station is the truest cross-section — its plane
is nearest perpendicular to the path), plane normal = the local path tangent; and the
SPINE sketch in the path's own plane (the one wire ``PartDesign::AdditivePipe``
requires) — ONE native Sketcher ARC when the measured centroid path is a circular bend
(residual-gated circle fit; the pipe then follows the bend itself instead of a
polyline's chords and mitered corners), else the open polyline through the measured
centroids. A tube's diameter is a named parameter with the station slice as its
measured source.
"""

from __future__ import annotations

import math

import numpy as np

from . import section

_STATION_SLICES = 28
_SHAPE_CONST_MAX = 0.35        # adjacent-station area swing allowed under tilt alone
_PLANAR_TOL_FRAC = 0.02        # centroid path plane-fit residual vs the path extent
_PATH_MIN_OVER_PROFILE = 3.0   # the bend must be several profiles long
_MAX_SPINE_POINTS = 16
_MAX_TURN_DEG = 30.0           # adjacent path segments may not kink harder than this
_ARC_FIT_RMS = 0.2             # a centroid path this close to a circle IS a circular
                               # bend: one native arc spine replaces the polyline
_MESH_UV_MAX = 2048            # decimated mesh sample carried for the arc's endpoints
_TOL = 0.08


def _plane_basis(normal):
    """The right-handed in-plane basis (e1, e2) of ``normal`` — deterministic, so the
    caller that projects the mesh into this basis and the arc fit that measures angles
    in it agree without passing the basis itself."""
    n = np.asarray(normal, dtype=float)
    n = n / (np.linalg.norm(n) + 1e-12)
    ref = np.array([1.0, 0, 0]) if abs(float(n[0])) < 0.9 else np.array([0.0, 1.0, 0])
    e1 = np.cross(n, ref)
    e1 /= np.linalg.norm(e1) + 1e-12
    e2 = np.cross(n, e1)
    return n, e1, e2


def _loop_area(loop) -> float:
    return float(section._polygon_area(np.asarray(loop, dtype=float))) if len(loop) > 2 else 0.0


def _loop_centroid(loop):
    """The station section's AREA centroid (shoelace), not the vertex mean: a tilted cut
    of a tube tessellates with non-uniform vertex density (dense where the tube runs
    parallel to the cut), and the vertex mean drifts toward the dense side — measured:
    a constant +0.12 mm radial bias on the benchmark's bend, which the short-arc circle
    fit then amplifies into a ~1 mm mid-arc curve error. The area centroid is the
    section's own centre, measured, not sampled."""
    pts = np.asarray(loop, dtype=float)
    if len(pts) < 3:
        return pts.mean(axis=0) if len(pts) else np.zeros(2)
    x, y = pts[:, 0], pts[:, 1]
    x1, y1 = np.roll(x, -1), np.roll(y, -1)
    cross = x * y1 - x1 * y
    area = float(cross.sum()) / 2.0
    if abs(area) < 1e-9:
        return pts.mean(axis=0)
    cx = float(((x + x1) * cross).sum()) / (6.0 * area)
    cy = float(((y + y1) * cross).sum()) / (6.0 * area)
    return np.array([cx, cy])


def _plane_fit(points):
    """Best-fit plane through 3D points: (normal, max residual as a fraction of extent)."""
    centre = points.mean(axis=0)
    _, _, vh = np.linalg.svd(points - centre)
    normal = vh[-1]
    d = np.abs((points - centre) @ normal)
    extent = float(np.ptp(points, axis=0).max())
    return normal, float(d.max() / max(extent, 1e-9))


def _path_bow(points):
    """The centreline's measured bend: the max distance of the path from the line
    through its own ENDPOINTS (the chord sagitta) — 0 for any straight path (tilted
    or not), the full bow for a bend. The best-fit-line residual under-reads a
    shallow arc by about 2x (the line tilts into the bow — measured: a 40-deg bend
    at R=30 read 0.88 mm against a 1.76 mm true sagitta) and would misplace the
    sweep/loft boundary."""
    d = points[-1] - points[0]
    n = float(np.linalg.norm(d))
    if n < 1e-9:
        return float(np.linalg.norm(points - points[0], axis=1).max())
    d = d / n
    rel = points - points[0]
    return float(np.linalg.norm(rel - (rel @ d)[:, None] * d, axis=1).max())


def _tangent_at(points, index):
    """The path direction at station ``index`` (the mean of its neighbouring segments)."""
    lo = max(index - 1, 0)
    hi = min(index + 1, len(points) - 1)
    d = points[hi] - points[lo]
    n = float(np.linalg.norm(d))
    return d / n if n > 1e-9 else None


def _section_tol(survey):
    """The station section-fit tolerance, scaled to the scan's own sampling density: a
    tessellated circle's chord sagitta is r(1-cos(pi/n)) — at 1.5 mm edges on a 3 mm
    tube that is already 0.1 mm, so a fixed 0.08 mm tolerance would read every real
    section as an unfittable blob. 0.15 x the mean edge keeps the fit honest at any
    scan density (the loft finder applies the same rule)."""
    mean_edge = float(((survey or {}).get("quality") or {}).get("mean_edge_mm") or 0.0)
    return max(_TOL, 0.15 * mean_edge)


def find_sweep(mesh, survey, diag=None):
    """Measured sweep evidence on ``mesh``, or ``None`` (the caller's refusal stands).

    World-axis station slicing; the first axis whose series matches the sweep signature
    (constant shape class, curving planar centroid path) wins. Returns the centreline,
    the profile station, the path plane and the measured profile.
    """
    tol = _section_tol(survey)
    bb = mesh.BoundBox
    centre = np.array([(bb.XMin + bb.XMax) / 2.0, (bb.YMin + bb.YMax) / 2.0,
                       (bb.ZMin + bb.ZMax) / 2.0])
    extents = [bb.XLength, bb.YLength, bb.ZLength]
    refusals: list = []

    def _refuse(k, reason):
        refusals.append("axis %s: %s" % ("XYZ"[k], reason))

    for k, axis in enumerate((np.array([1.0, 0, 0]), np.array([0, 1.0, 0]),
                              np.array([0, 0, 1.0]))):
        extent = float(extents[k])
        if extent <= 1e-6:
            continue
        inset = 0.05 * extent
        ts = np.linspace(-extent / 2.0 + inset, extent / 2.0 - inset, _STATION_SLICES)
        stations = []
        for t in ts:
            loops, _opens = section.slice_loops(mesh, centre + t * axis, axis)
            shape = section.detect_shape(loops[0], tol=tol) if len(loops) == 1 else None
            if shape is not None:
                stations.append({"t": float(t), "area": _loop_area(loops[0]), "shape": shape,
                                 "centroid": _loop_centroid(loops[0])})
            else:
                # an undetectable section: allowed ONLY at the series' ends. A tight
                # bend (bend radius under ~20 tube radii) clips the cap into the end
                # stations' sections — a truncated ellipse the fitters honestly
                # refuse; the mid stations are full sections. Mark and keep slicing.
                stations.append({"t": float(t), "invalid": True})
        # the valid middle run: cap-clipped END stations drop; an INVALID INTERIOR
        # station is a hole in the body — not a constant-section sweep
        first, last = 0, len(stations) - 1
        while first <= last and stations[first].get("invalid"):
            first += 1
        while last >= first and stations[last].get("invalid"):
            last -= 1
        stations = stations[first:last + 1]
        if len(stations) < 8 or any(s.get("invalid") for s in stations):
            _refuse(k, "no contiguous valid station run (holes or clipped interior)")
            continue
        # trim END-CAP artifacts: the stations nearest the body's ends cut the flat caps
        # (a lens of partial area, a step no smooth tilt explains). Drop leading/trailing
        # stations while the adjacent step exceeds the smoothness gate — the trimmed
        # series is the swept body proper.
        def _trim(series):
            while len(series) >= 9:
                a = np.array([s["area"] for s in series])
                edge = [abs(a[1] - a[0]) / max(a[:2].mean(), 1e-9),
                        abs(a[-1] - a[-2]) / max(a[-2:].mean(), 1e-9)]
                if edge[0] > _SHAPE_CONST_MAX:
                    series = series[1:]
                elif edge[1] > _SHAPE_CONST_MAX:
                    series = series[:-1]
                else:
                    break
            return series
        stations = _trim(stations)
        if len(stations) < 8:
            _refuse(k, "under 8 stations survive the end-cap trim")
            continue
        # (1) the profile never changes class — allowing "unknown" stations: a slightly
        # tilted cut of a round section fits neither the circle gate nor a polyline run,
        # and rejecting on it would refuse every real bend. The MAJORITY native class
        # among the recognisable stations is the profile; unknowns only carry area.
        classes = [s["shape"].get("shape") for s in stations]
        native_classes = [c for c in classes if c in ("circle", "rectangle", "slot", "profile")]
        if not native_classes:
            _refuse(k, "no recognisable station sections")
            continue
        profile_class = max(set(native_classes), key=native_classes.count)
        if native_classes.count(profile_class) < max(2, len(native_classes) // 2):
            _refuse(k, "no stable majority profile class (mixed sections)")
            continue          # no stable native family: not a constant profile
        # (2) adjacent areas move smoothly under tilt (a jagged series is noise, not a path)
        areas = np.array([s["area"] for s in stations])
        steps = np.abs(np.diff(areas)) / np.maximum(np.abs((areas[:-1] + areas[1:]) / 2.0), 1e-9)
        if steps.max() > _SHAPE_CONST_MAX:
            _refuse(k, "area series steps %.2f (jagged, not smooth tilt)" % float(steps.max()))
            continue
        # (3) the centroid path BOWS: its chord sagitta (the max distance from the
        # line through its own endpoints) is the bend's measured bow — a loft stacks
        # its sections along a straight line (bow ~ 0, tilted or not). The threshold
        # is a tenth of the profile: the bow is a CURVATURE measure now (the old
        # deviation-from-the-mean-POINT gate needed a quarter-profile drift to say
        # "curved"), and the area centroid UNDER-reads a tight bend's bow (measured:
        # a 40-deg bend at R=30, true sagitta 1.78 mm, centroid bow 0.81 mm — the
        # oblique sections of a bent tube are banana-shaped, their centroids sit
        # concave-side), so a quarter-profile gate refused bends every station
        # measured as a constant circle.
        _n, u, _v = section._plane_frame(axis)
        typical = float(np.sqrt(max(areas.max(), 1e-9)))
        # the PATH is the TRIMMED series: the cap-clip stations left by the trim have
        # half-area sections whose centroids sit off the centreline (measured: a 57-deg
        # kink at the jump) — the body's ends are reached by the arc's mesh-extent
        # endpoints and the polyline's tangent extension, not by biased centroids
        points3d = np.array([centre + s["t"] * axis + float(s["centroid"][0]) * u
                             + float(s["centroid"][1]) * _v for s in stations])
        bow = _path_bow(points3d)
        if bow < max(0.10 * typical, 0.02 * extent):
            _refuse(k, "centreline bow %.2f mm under the gate (straight path)" % bow)
            continue
        # (4) the centroid path is planar, and long relative to the profile
        normal, residual = _plane_fit(points3d)
        if residual > _PLANAR_TOL_FRAC * max(float(np.ptp(points3d, axis=0).max()), 1e-9):
            _refuse(k, "centreline not planar (helix-class path)")
            continue          # a non-planar path (a helix) is refused honestly in v1
        arc = float(np.sum(np.linalg.norm(np.diff(points3d, axis=0), axis=1)))
        if arc < _PATH_MIN_OVER_PROFILE * typical:
            _refuse(k, "path %.1f mm too short for the profile" % arc)
            continue
        # (5) the path advances monotonically and turns gently (a sweepable centreline)
        deltas = np.diff(points3d, axis=0)
        lengths = np.linalg.norm(deltas, axis=1)
        if float(lengths.min()) <= 1e-9:
            _refuse(k, "degenerate zero-length path step")
            continue
        unit = deltas / lengths[:, None]
        turns = [math.degrees(math.acos(min(1.0, abs(float(unit[i] @ unit[i + 1])))))
                 for i in range(len(unit) - 1)]
        if max(turns) > _MAX_TURN_DEG:
            _refuse(k, "path kinks %.1f deg between stations" % max(turns))
            continue
        # the profile: the LEAST-TILTED NATIVE station — minimal apparent area = nearest
        # perpendicular cut = the truest section. Its own class is the profile's (a tube's
        # truest cut is a circle even when most tilted cuts read as generic profiles);
        # the end-cap rim stations are trimmed away and never candidates.
        native_idx = [i for i, s in enumerate(stations)
                      if s["shape"].get("shape") in ("circle", "rectangle", "slot", "profile")]
        if not native_idx:
            _refuse(k, "no native station for the profile")
            continue
        best = min(native_idx, key=lambda i: areas[i])
        tangent = _tangent_at(points3d, best)
        if tangent is None:
            _refuse(k, "no measurable tangent at the profile station")
            continue
        # the path must REACH the body's ends: the station series stops inside the
        # bounding box, but the swept body (its end caps) extends to the measured
        # extremes. Extend each end along its tangent until the path's axis coordinate
        # reaches the bounding box — data-driven, never a guessed overhang.
        path_points = points3d
        extensions = [0, 0]        # (front, end): the tangent-extension points, off the
        #                              measured centreline (the arc fit must ignore them)
        # the END first (its index is stable while the front grows), then the START
        for end, sign in ((len(path_points) - 1, +1.0), (0, -1.0)):
            edge_t = _tangent_at(path_points, end) * sign
            if edge_t is None:
                continue
            axis_step = float(edge_t @ axis)
            if abs(axis_step) < 0.3:
                continue
            gap = (extent / 2.0 - abs(float(path_points[end] @ axis) - float(centre @ axis)))
            if gap > 1e-6:
                extension = min(gap / abs(axis_step), 2.0 * typical)
                new_end = path_points[end] + edge_t * extension
                path_points = (np.vstack([new_end, path_points]) if sign < 0
                               else np.vstack([path_points, new_end]))
                extensions[0 if sign < 0 else 1] = 1
        # the mesh's OWN points in the path plane (decimated): the arc spine's
        # endpoints come from the body's measured angular extent, not from the
        # station series, which stops short of the caps
        mesh_uv = None
        try:
            mpts = np.array([[q.x, q.y, q.z] for q in mesh.Topology[0]], dtype=float)
        except Exception:  # noqa: BLE001 - a mesh without readable points keeps the
            mpts = None    # projected-endpoint fallback below
        if mpts is not None and len(mpts):
            step = max(len(mpts) // _MESH_UV_MAX, 1)
            samp = mpts[::step]
            _pn, _pe1, _pe2 = _plane_basis(normal)
            mesh_uv = np.column_stack([samp @ _pe1, samp @ _pe2]).tolist()
        if isinstance(diag, dict):
            diag["sweep_refusals"] = refusals
        return {"axis": [float(c) for c in axis],
                "path": path_points.tolist(),
                "path_extensions": extensions,
                "mesh_uv": mesh_uv,
                "path_plane_normal": [float(c) for c in normal],
                "tangent_at_profile": [float(c) for c in tangent],
                "profile_station": {"t": stations[best]["t"],
                                    "index": best,
                                    "area": stations[best]["area"],
                                    "shape": stations[best]["shape"],
                                    "centroid": stations[best]["centroid"].tolist(),
                                    "uv_frame": {"u": [float(c) for c in u]}},
                "arc_length_mm": round(arc, 3),
                "profile_class": stations[best]["shape"].get("shape"),
                "area_swing": round(float((areas.max() - areas.min())
                                          / max(areas.mean(), 1e-9)), 4),
                "station_count": len(stations)}
    if isinstance(diag, dict):
        diag["sweep_refusals"] = refusals
    return None


def _fit_path_arc(path, plane_normal, extensions=(0, 0), mesh_uv=None):
    """Geometric circle fit to the centroid path in its own plane: the centre, radius,
    the MEDIAN residual of the interior stations (mm), and the arc's ENDPOINTS — or
    ``None`` when the path is not a circular bend.

    Only the INTERIOR stations are fitted: the tangent-extension endpoints reach for
    the bounding box along the old path's tangent and sit off the true circle
    (measured: +0.41 mm on the benchmark) — with a short arc's near-degenerate
    circle fit they drag the centre by millimetres. The fit is seeded by the
    circumscribed circle of three interior points (an algebraic Kasa seed DRIFTS on a
    small arc — measured: a 40-degree bend at radius 60 fit as 59.9 with a 2.7 mm
    systematic residual) and refined by least squares. The median interior residual
    is the gate statistic — the interior stations must sit within ``_ARC_FIT_RMS`` of
    the fitted circle for the arc to be believed.

    The endpoints come from the MESH's own angular extent about the fitted centre
    (``mesh_uv``, the decimated point sample in the path plane): a swept body's caps
    bound its angular extent exactly — every cap point lies in its radial cut plane,
    so its in-plane angle IS the cap angle. Projecting the path's endpoints instead
    runs the arc PAST the caps (measured: the extension endpoints sit a degree beyond
    the body, 1.07 mm of overhang per end — the whole residual deviation)."""
    try:
        from scipy.optimize import least_squares
    except Exception:  # noqa: BLE001 - no scipy, no arc (the polyline spine stays)
        return None
    _n, e1, e2 = _plane_basis(plane_normal)
    pts = np.asarray(path, dtype=float)
    front, back = int(extensions[0]), int(extensions[1])
    inner = pts[front:len(pts) - back if back else None]
    if len(inner) < 5:
        return None
    u = inner @ e1
    v = inner @ e2
    # seed: the circumscribed circle of three interior points
    i0, im, i1 = 0, len(inner) // 2, len(inner) - 1
    ax, ay, bx, by, cx_, cy_ = u[i0], v[i0], u[im], v[im], u[i1], v[i1]
    d = 2.0 * (ax * (by - cy_) + bx * (cy_ - ay) + cx_ * (ay - by))
    if abs(d) < 1e-9:
        return None
    ux = ((ax * ax + ay * ay) * (by - cy_) + (bx * bx + by * by) * (cy_ - ay)
          + (cx_ * cx_ + cy_ * cy_) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx_ - bx) + (bx * bx + by * by) * (ax - cx_)
          + (cx_ * cx_ + cy_ * cy_) * (bx - ax)) / d
    r0 = math.hypot(ax - ux, ay - uy)

    def _resid(p):
        return np.hypot(u - p[0], v - p[1]) - p[2]

    try:
        out = least_squares(_resid, x0=[ux, uy, max(r0, 1e-3)])
    except Exception:  # noqa: BLE001 - a failed optimisation is a polyline spine
        return None
    cx, cy, radius = (float(out.x[0]), float(out.x[1]), float(out.x[2]))
    if radius <= 1e-6:
        return None
    centre = cx * e1 + cy * e2
    resid = np.abs(_resid(out.x))
    interior = float(np.median(resid)) if len(resid) else float("inf")

    def _at_angle(a):
        return centre + radius * (math.cos(a) * e1 + math.sin(a) * e2)

    if mesh_uv is not None and len(mesh_uv) >= 3:
        muv = np.asarray(mesh_uv, dtype=float)
        # anchor: the first INTERIOR station's angle — every mesh angle is measured
        # relative to it and wrapped, so a body spanning past 180 deg reads as the
        # full +-pi range and fails the span gate downstream (an honest polyline)
        a0 = math.atan2(float(v[0] - cy), float(u[0] - cx))
        a1 = math.atan2(float(v[-1] - cy), float(u[-1] - cx))
        forward = ((a1 - a0 + math.pi) % (2 * math.pi) - math.pi) > 0.0
        rel = (np.arctan2(muv[:, 1] - cy, muv[:, 0] - cx) - a0 + math.pi) % (2 * math.pi) - math.pi
        lo, hi = float(rel.min()), float(rel.max())
        start_rel, end_rel = (lo, hi) if forward else (hi, lo)
        return centre, radius, interior, (_at_angle(a0 + start_rel), _at_angle(a0 + end_rel))
    # no mesh sample: the fitted circle's projections of the path's endpoints
    def _project(p):
        rel = np.asarray(p, dtype=float) - centre
        return centre + radius * rel / (np.linalg.norm(rel) + 1e-12)

    return centre, radius, interior, (_project(pts[0]), _project(pts[-1]))


def plan_sweep(sweep) -> tuple[dict, dict]:
    """The FeaturePlan of a measured sweep: the profile sketch at the least-tilted
    station (normal = the local path tangent) + the open spine polyline in the path's
    plane, then the native ``sweep`` op (AdditivePipe, Frenet mode for curved paths)."""
    params: dict = {}
    features: list = []
    st = sweep["profile_station"]

    def _measured(ref_text):
        return {"kind": "scan_fit", "ref": str(ref_text)}
    shape = st["shape"]
    path = np.asarray(sweep["path"], dtype=float)
    # the profile sits AT THE SPINE START, perpendicular to the spine's first direction —
    # the pipe builder's own contract ("the kernel moves an offset profile onto the start
    # itself"); a profile placed mid-path yields a zero-volume pipe. The MEASURED section
    # (the least-tilted station, the truest cut) is the constant profile, placed at the
    # start — for a constant section these are the same shape by definition.
    tangent = _tangent_at(path, 0)
    if tangent is None:
        tangent = np.asarray(sweep["tangent_at_profile"], dtype=float)
    tangent = tangent / (np.linalg.norm(tangent) + 1e-12)
    pnormal = np.asarray(sweep["path_plane_normal"], dtype=float)
    pnormal = pnormal / (np.linalg.norm(pnormal) + 1e-12)
    # P-C (accuracy): a CIRCULAR bend becomes ONE native arc spine. A polyline spine
    # follows chords and mitered corners -- measured on the benchmark that IS the whole
    # 1.28 mm deviation; the same profile swept along the FITTED arc measures 0.063 mm.
    # The circle is robustly fit to the measured centroid path and accepted only when
    # the interior stations' median residual sits within _ARC_FIT_RMS and the bend spans
    # under 150 deg; anything else (an S-bend, a free-form centreline) keeps the polyline
    # spine and is judged by the same deviation gates as before.
    arc = _fit_path_arc(path, pnormal,
                        extensions=tuple(sweep.get("path_extensions") or (0, 0)),
                        mesh_uv=sweep.get("mesh_uv"))
    if arc is not None:
        centre, arc_r, arc_res, (arc_start, arc_end) = arc
        s_rel0 = arc_start - centre
        e_rel0 = arc_end - centre
        span = math.acos(min(1.0, max(-1.0, float(s_rel0 @ e_rel0)
                                      / (np.linalg.norm(s_rel0) * np.linalg.norm(e_rel0) + 1e-12))))
        if arc_res > _ARC_FIT_RMS or arc_r <= 1e-6 or span > math.radians(150.0):
            arc = None
        else:
            radial = s_rel0 / (np.linalg.norm(s_rel0) + 1e-12)
            arc_tangent = np.cross(pnormal, radial)
            if float(arc_tangent @ (path[min(1, len(path) - 1)] - path[0])) < 0:
                arc_tangent = -arc_tangent
            tangent = arc_tangent / (np.linalg.norm(arc_tangent) + 1e-12)
    # the profile plane's in-plane x axis: the path-plane normal (kept in-plane)
    x_dir = pnormal - float(pnormal @ tangent) * tangent
    if float(np.linalg.norm(x_dir)) < 1e-6:
        fallback = np.array([1.0, 0, 0])
        x_dir = fallback - float(fallback @ tangent) * tangent
    x_dir = x_dir / (np.linalg.norm(x_dir) + 1e-12)
    # the profile sits AT THE SPINE START — the arc's projected start when the arc spine
    # is used, the raw path start for the polyline spine
    profile_origin = arc[3][0] if arc is not None else path[0]
    if shape.get("shape") == "circle":
        params["sweep_d"] = {"value": round(2.0 * float(shape["radius"]), 3),
                             "source": _measured("the least-tilted cross-section station (the "
                                                 "nearest perpendicular cut through the swept "
                                                 "body)")}
        profile = {"shape": "circle", "diameter": "sweep_d"}
    elif shape.get("shape") == "rectangle":
        params["sweep_w"] = {"value": round(float(shape["width"]), 3),
                             "source": _measured("the least-tilted cross-section station of "
                                                 "the swept body")}
        params["sweep_h"] = {"value": round(float(shape["height"]), 3),
                             "source": _measured("the least-tilted cross-section station of "
                                                 "the swept body")}
        profile = {"shape": "rectangle", "width": "sweep_w", "height": "sweep_h"}
    else:
        # a polyline-measured section carries NO named dimension the sheet could bind,
        # and a plan with zero parameters fails the parametric contract (the operation
        # graph refuses it — measured on a tapered bend whose truest station fit as a
        # polyline: a misleading "invalid operation dependencies" refusal). Refuse the
        # route with the real reason instead.
        return None, {"route": "swept_component",
                      "reason": "the measured profile is not a named-dimension shape "
                                "(circle or rectangle): the sweep route has no parametric "
                                "dimension to bind in v1 (the profile is out of family, "
                                "not mis-measured)",
                      "profile_class": shape.get("shape")}
    features.append({"id": "sweep_profile", "op": "sketch",
                     "plane": {"normal": [float(c) for c in tangent],
                               "origin": [float(c) for c in profile_origin],
                               "x_dir": [float(c) for c in x_dir]},
                     "profile": profile})
    # the spine: the centroid path in its OWN plane (the path-plane normal is the spine
    # sketch's normal — the path must LIE in its sketch) — ONE native Sketcher ARC when
    # the measured path is a circular bend (the pipe then follows the bend itself), else
    # the open polyline through the measured centroids. In-plane axes: the path's first
    # direction and its in-plane companion.
    spine_origin = arc[3][0] if arc is not None else np.asarray(sweep["path"][0], dtype=float)
    s_u = tangent                    # the path's first direction, in the path plane
    s_v = np.cross(pnormal, s_u)
    s_v = s_v / (np.linalg.norm(s_v) + 1e-12)
    path = np.asarray(sweep["path"], dtype=float)
    basis = np.array([s_u, s_v])
    if arc is not None:
        centre, arc_r, arc_res, (arc_start, arc_end) = arc
        s_rel = basis @ (arc_start - centre)
        e_rel = basis @ (arc_end - centre)
        ccw = float(s_rel[0] * e_rel[1] - s_rel[1] * e_rel[0]) > 0.0
        centre_uv = basis @ (centre - spine_origin)
        end_uv = basis @ (arc_end - spine_origin)
        spine_profile = {"shape": "profile", "start": [0.0, 0.0],
                         "segments": [{"type": "arc",
                                       "to": [round(float(end_uv[0]), 4),
                                              round(float(end_uv[1]), 4)],
                                       "center": [round(float(centre_uv[0]), 4),
                                                  round(float(centre_uv[1]), 4)],
                                       "ccw": ccw}]}
        spine_form = {"spine": "arc", "arc_radius_mm": round(arc_r, 3),
                      "arc_fit_residual_mm": round(arc_res, 4)}
    else:
        step = max(len(path) // _MAX_SPINE_POINTS, 1)
        decimated = path[::step]
        if not np.allclose(decimated[-1], path[-1]):
            decimated = np.vstack([decimated, path[-1]])
        rel = decimated - spine_origin
        segments = [{"type": "line", "to": [round(float(p @ s_u), 4), round(float(p @ s_v), 4)]}
                    for p in rel[1:]]
        spine_profile = {"shape": "profile",
                         "start": [round(float(rel[0] @ s_u), 4), round(float(rel[0] @ s_v), 4)],
                         "segments": segments}
        spine_form = {"spine": "polyline"}
    features.append({"id": "sweep_spine", "op": "sketch",
                     "plane": {"normal": [float(c) for c in pnormal],
                               "origin": [float(c) for c in spine_origin],
                               "x_dir": [float(c) for c in s_u]},
                     "profile": spine_profile})
    features.append({"id": "sweep1", "op": "sweep", "sketch": "sweep_profile",
                     "spine": "sweep_spine", "mode": "frenet"})
    plan = {
        "schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
        "units": "mm", "target": "freecad", "parameters": params, "features": features,
        "notes": [f"route swept_component; constant {sweep['profile_class']} profile "
                  f"(area swing {sweep['area_swing']:.3f} under tilt) swept along a measured "
                  f"planar centreline ({sweep['arc_length_mm']:.1f} mm arc); native "
                  "PartDesign AdditivePipe in Frenet mode"],
    }
    meta = {"route": "swept_component", "profile_class": sweep["profile_class"],
            "arc_length_mm": sweep["arc_length_mm"], "area_swing": sweep["area_swing"],
            **spine_form}
    return plan, meta
