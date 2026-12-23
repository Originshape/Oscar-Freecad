"""Parametric reconstruction orchestration (M4/M5): diagnose → (safe-)repair a copy →
recognize → choose a route from evidence → synthesize a FeaturePlan → build it with the
EXISTING builder → measure deviation against the source mesh → report an honest outcome.

v1 routes: ``prismatic`` (base plate + measured through-holes; the bracket family). Every
other class comes back with ``supported: False`` and the survey evidence — never a forced
approximation labelled as a reconstruction. FreeCAD module (builder access); call on the GUI
thread in GUI sessions (headless/console runs inline).
"""

import json
import math
import os

import numpy as np

from . import meshops, recognize, section as _section
from ..plan import builder
from ..plan import feature_state
from ..plan import recovery as _recovery

EXTRA_VOLUME_TOLERANCE = 0.10

# P3.2: bounded LRU of per-work-mesh stage results (see reconstruct()); the
# version guards against algorithm changes invalidating old entries
_SURVEY_CACHE_VERSION = 2
_SURVEY_CACHE: dict = {}


def _basis(normal):
    n = np.asarray(normal, dtype=float)
    ref = np.array([1.0, 0.0, 0.0])
    if abs(float(n @ ref)) > 0.9:
        ref = np.array([0.0, 1.0, 0.0])
    u = np.cross(n, ref)
    u /= np.linalg.norm(u)
    v = np.cross(n, u)
    return n, u, v


def _region_plane(survey, normal, point):
    """The plane REGION (with its centroid point) matching ``normal``/``point``."""
    n = np.asarray(normal, dtype=float)
    best, best_dot = None, -1.0
    for region in survey["regions"]:
        if region["type"] != "plane":
            continue
        rn = np.asarray(region["normal"], dtype=float)
        dot = abs(float(rn @ n))
        if dot > best_dot:
            best, best_dot = region, dot
    return best if best_dot > math.cos(math.radians(10.0)) else None


def _source(text):
    return {"kind": "scan_fit", "ref": text}


# P1.1: parameter / feature ids per perimeter edge rule. The ids follow the RULE
# (not the far/base faces) so a plate built upside down keeps meaningful names.
_RULE_IDS = {"top_outer": ("fillet_r", "fillet_top", "chamfer_w", "chamfer_top"),
             "bottom_outer": ("fillet_rb", "fillet_bot", "chamfer_wb", "chamfer_bot")}


def _plan_prismatic(survey, diag, mesh=None):
    """Synthesize the FeaturePlan for the prismatic (extrusion) route from the survey."""
    pair = survey["parallel_planes"][0]
    n, u, v = _basis(pair["normal"])
    perp = [r for r in survey["regions"] if r["type"] == "plane"
            and abs(float(np.asarray(r["normal"], dtype=float) @ n)) > math.cos(math.radians(10.0))]
    if not perp:
        return None, {"reason": "the parallel face pair could not be tied to plane regions"}
    base = None
    if mesh is not None:
        # P1.2: anchor the frame at the OUTERMOST perpendicular plane with the
        # normal oriented so the bulk of the mesh sits on the +n side — with
        # stacked levels, anchoring on a middle face (a normal-alignment tie
        # between parallel planes) grows the stack the wrong way and mirrors u
        P = np.array([[q.x, q.y, q.z] for q in mesh.Topology[0]], dtype=float)
        if float(np.dot(P.mean(axis=0)
                        - np.asarray(perp[0]["point"], dtype=float), n)) < 0:
            n = -n
        u, v = _basis(n)[1:]
        base = min(perp, key=lambda r: float(np.dot(
            np.asarray(r["point"], dtype=float), n)))
    else:
        base = _region_plane(survey, pair["normal"], None)
        other = next((r for r in perp if r is not base), None)
        if base is None or other is None:
            return None, {"reason": "the parallel face pair could not be tied to plane regions"}
        if float(np.dot(np.asarray(other["point"], dtype=float)
                        - np.asarray(base["point"], dtype=float), n)) < 0:
            n = -n
            u, v = _basis(n)[1:]
    base_origin = np.asarray(base["point"], dtype=float)
    thickness = pair["distance_mm"]

    box = diag.get("size_mm") or [0, 0, 0]

    def extent_along(direction) -> float:
        """The scan bbox's extent along ``direction`` (exact for box-like footprints)."""
        return sum(abs(float(direction[k])) * box[k] for k in range(3))

    extent_u, extent_v = extent_along(u), extent_along(v)

    # P1.2 LEVEL DECOMPOSITION: every significant plane ~perpendicular to n is
    # a candidate LEVEL; each band between consecutive levels gets its own
    # measured section, so stacked geometry (an L-bracket's wall, a boss, a
    # stepped plate) builds as stacked pads instead of being reported as
    # unexplained extra volume. Single-level parts (a plain plate) produce one
    # band and behave exactly as the old single-section route.
    levels = [0.0, float(thickness)]
    for r in survey["regions"]:
        if r["type"] != "plane":
            continue
        if abs(float(np.asarray(r["normal"], dtype=float) @ n)) < math.cos(math.radians(10.0)):
            continue
        h = float(np.dot(np.asarray(r["point"], dtype=float) - base_origin, n))
        if h <= 0.1 or r["area_mm2"] < max(0.02 * float(base["area_mm2"]), 25.0):
            continue                    # hole floors, slivers and rims are not levels
        if not any(abs(h - h0) <= 0.1 for h0 in levels):
            levels.append(h)
    levels.sort()
    total_h = levels[-1]

    def _loop_area(lp) -> float:
        p = np.asarray(lp, dtype=float)
        if len(p) < 3:
            return 0.0
        x, y = p[:, 0], p[:, 1]
        return 0.5 * abs(float(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1))))

    _STEP_OFF = (0.0, 0.0013, -0.0021, 0.0034, -0.0055, 0.0089)

    def _slice_band(height, span):
        """Section loops of the mesh at ``height`` above the base, as ``(loops, opens)``. A plane that
        passes exactly through a row of mesh vertices (measured: the mid-height 5.0 of a 10 mm plate meshed
        at most 1.5 mm per edge) cuts the section into open chains and degenerate loops - 26 open chains
        and a two-point loop on a watertight solid. The plane is then stepped off by a fixed sequence of
        tiny offsets and the cleanest result is kept (fewest open chains and degenerate loops, then the
        smallest offset). Deterministic; an exact height is kept whenever its section is clean."""
        best = None
        for f in _STEP_OFF:
            try:
                loops, opens = _section.slice_loops(mesh, base_origin + (height + f * max(span, 1e-6)) * n,
                                                    n, u_dir=u)
            except Exception:  # noqa: BLE001 - one section must never break the route
                loops, opens = [], 0
            degenerate = sum(1 for lp in loops
                             if len({(round(float(p[0]), 6), round(float(p[1]), 6)) for p in lp}) < 3)
            score = (len(opens) + degenerate, abs(f))
            if best is None or score < best[0]:
                best = (score, loops, opens)
            if score[0] == 0:
                break
        return best[1], best[2]

    def _inside_loop(point, loop):
        """Is ``point`` strictly inside the closed 2-D polygon ``loop`` (frame coordinates)? Winding
        number; a point on the boundary is outside."""
        P = np.asarray(loop, dtype=float)
        x, y = float(point[0]), float(point[1])
        B = np.roll(P, -1, axis=0)
        cross = (B[:, 0] - P[:, 0]) * (y - P[:, 1]) - (x - P[:, 0]) * (B[:, 1] - P[:, 1])
        up = (P[:, 1] <= y) & (B[:, 1] > y) & (cross > 0)
        down = (P[:, 1] > y) & (B[:, 1] <= y) & (cross < 0)
        return bool(int(up.sum()) - int(down.sum()) != 0)

    def _partition(loops):
        """``(main, interior, extra, nested)``: the band section's largest loop, the loops inside it, the
        OTHER outer loops - a section in several pieces, like the two walls of a channel open at its ends
        - in canonical order (largest first, then by centroid), and loops lying inside one of those. Until
        this every loop but the largest was taken for a cut-out, and the planner tried to POCKET the second
        wall of such a channel: "pocket cut nothing" (measured)."""
        if not loops:
            return None, [], [], []
        P = [np.asarray(lp, dtype=float) for lp in loops]
        order = sorted(range(len(loops)),               # largest first; equal areas (within 0.1 mm2) by
                       key=lambda k: (-round(_loop_area(loops[k]), 1),   # position, so the same piece is the
                                      tuple(np.round(P[k].mean(axis=0), 1).tolist())))   # main one in every band
        main = loops[order[0]]
        interior, extra, nested = [], [], []
        for k in order[1:]:
            if any(_inside_loop(p, main) for p in P[k]):
                interior.append(loops[k])
                continue
            holder = next((ex for ex in extra if any(_inside_loop(p, ex["loop"]) for p in P[k])), None)
            if holder is not None:
                nested.append(loops[k])       # inside a second piece: reported below, not guessed
                continue
            extra.append({"loop": loops[k]})
        return main, interior, extra, nested

    bands = []
    if mesh is not None:
        for lo, hi in zip(levels, levels[1:]):
            if hi - lo < 0.1:
                continue
            loops, opens = _slice_band(0.5 * (lo + hi), hi - lo)
            main, interior, extra, nested = _partition(loops)
            loops = ([main] if main is not None else []) + interior
            ol = _section.detect_shape(main, u_dir=u) if main is not None else None
            if ol is not None:
                ol["n_open"] = len(opens)
            for _ex in extra:
                _ex["outline"] = _section.detect_shape(_ex["loop"], u_dir=u)
            bands.append({"lo": lo, "hi": hi, "loops": loops, "outline": ol, "extra": extra, "nested": nested,
                          "area": _loop_area(main) if main is not None else None})

    def _on_bevel(rec):
        """A dressing record lies on a face the inclined-wall finder took: the measured wall is built as its
        own feature, so no chamfer or fillet op may claim the same face (measured: two partial walls on one
        edge made the perimeter stage cut one chamfer along the whole edge)."""
        try:
            p = np.asarray(rec["point"], dtype=float)
        except Exception:  # noqa: BLE001 - a record without a point claims nothing
            return False
        return any(abs(float((p - np.asarray(b["plane"]["point"], dtype=float))
                             @ np.asarray(b["plane"]["normal"], dtype=float))) <= 0.3
                   for b in edge_bevels_found)

    def _dressing_covers(point):
        """A chamfer or fillet op was built on the face a rejected inclined face lies on: that face is
        modelled then, and is not reported as unmodelled."""
        if point is None:
            return False
        q = np.asarray(point, dtype=float)
        return any(float(np.linalg.norm(q - np.asarray(x["point"], dtype=float)))
                   <= max(3.0, 0.5 * float(x.get("width_mm") or x.get("radius_mm") or 0.0))
                   for x in consumed_strips if x.get("point") is not None)

    # ---- INCLINED PLANAR WALLS (edge bevels) are recognised BEFORE the outline is used. A wedge cut
    # from a plate face changes the section inside its depth, so a band outline measured there reads
    # the wall's inclined face as the edge of the part (measured on a real scan: the bottom edge of the
    # outline came out 0.39 mm high over the 105 mm of a 15 deg wall, which then put the wall's own
    # pocket 0.39 mm off the scan). Every band whose section lies inside a wall's reach gets its outline
    # re-measured on a section clear of all of them. The features are emitted with the plan's last
    # features (below), after everything the wall may cut across.
    edge_bevels_found, edge_bevel_rejects, outline_remeasured = [], [], []

    if mesh is not None:
        try:
            from . import inclined as _inclined

            _P = np.array([[q.x, q.y, q.z] for q in mesh.Topology[0]], dtype=float)
            _F = np.array(mesh.Topology[1], dtype=int).reshape(-1, 3)
            # the scan's own test of whether a point is in the material: recon.inclined reads which side of
            # an inclined face is material, where the part ends and where nothing lies beyond a host face
            _mesh_inside = _inclined.inside_test(_P, _F)
            edge_bevels_found, edge_bevel_rejects = _inclined.find_edge_bevels(
                survey, _P, _F, {"origin": base_origin, "n": n, "thickness": total_h},
                sigma=float((survey.get("quality") or {}).get("sigma_mm") or 0.0),
                inside=_mesh_inside)
        except Exception as exc:  # noqa: BLE001 - reported, never a reason to lose the plan
            edge_bevel_rejects = [{"area_mm2": 0.0, "reason": f"bevel analysis failed: "
                                                            f"{type(exc).__name__}: {exc}"[:160]}]
        _skin = max(0.5, 0.05 * total_h)
        _from_base = [b["face_depth"] + _skin for b in edge_bevels_found if b["face"] == "base"]
        _from_far = [total_h - b["face_depth"] - _skin for b in edge_bevels_found if b["face"] == "far"]
        for _band in bands:
            _lo, _hi = float(_band["lo"]), float(_band["hi"])
            _clean_lo = max([_lo] + _from_base)
            _clean_hi = min([_hi] + _from_far)
            if (_clean_lo > _lo or _clean_hi < _hi) and _clean_lo + 0.5 < _clean_hi:
                _new_h = 0.5 * (_clean_lo + _clean_hi)
                try:
                    _loops2, _opens2 = _slice_band(_new_h, _clean_hi - _clean_lo)
                    _ol2 = _section.detect_shape(_loops2[0], u_dir=u) if _loops2 else None
                except Exception:  # noqa: BLE001 - keep the measured outline
                    _ol2 = None
                if _ol2 is not None:
                    _ol2["n_open"] = len(_opens2)
                    outline_remeasured.append({"band": [round(_lo, 3), round(_hi, 3)],
                                              "from_height_mm": round(0.5 * (_lo + _hi), 3),
                                              "to_height_mm": round(_new_h, 3)})
                    _band["outline"] = _ol2

    def _same_footprint(b1, b2) -> bool:
        """Adjacent bands with the SAME outer footprint AND the same interior
        loops are one through-region (an internal level split it): rectangles /
        circles compare by size, profiles conservatively never merge. Different
        interiors mean a recess starts — the bands must stay separate so the
        pocket gets its true floor level."""
        o1, o2 = b1["outline"], b2["outline"]
        if not o1 or not o2 or o1.get("shape") != o2.get("shape"):
            return False
        if o1["shape"] == "rectangle":
            same = (abs(o1["width"] - o2["width"])
                    <= max(0.02 * max(o1["width"], o2["width"]), 0.2)
                    and abs(o1["height"] - o2["height"])
                    <= max(0.02 * max(o1["height"], o2["height"]), 0.2))
        elif o1["shape"] == "circle":
            same = abs(o1["radius"] - o2["radius"]) <= max(
                0.02 * max(o1["radius"], o2["radius"]), 0.2)
        else:
            return False

        def _pieces_same(b1, b2):
            """The bands' other outer loops describe the same pieces: same count, same shapes, sizes within
            2 % (0.2 mm) and centres within 0.5 mm - the tolerance the main outline has always had (a 1.5 mm
            mesh moves a loop's centroid by 0.2 mm between two sections of the same wall)."""
            e1, e2 = list(b1.get("extra") or []), list(b2.get("extra") or [])
            if len(e1) != len(e2):
                return False

            def centre(ex):
                return np.asarray(ex["loop"], dtype=float).mean(axis=0)
            for x, y in zip(sorted(e1, key=lambda e: (round(float(centre(e)[0])), round(float(centre(e)[1])))),
                            sorted(e2, key=lambda e: (round(float(centre(e)[0])), round(float(centre(e)[1]))))):
                ox, oy = (x.get("outline") or {}), (y.get("outline") or {})
                if ox.get("shape") != oy.get("shape"):
                    return False
                Px, Py = np.asarray(x["loop"], dtype=float), np.asarray(y["loop"], dtype=float)
                bx = (float(np.ptp(Px[:, 0])), float(np.ptp(Px[:, 1])))
                by = (float(np.ptp(Py[:, 0])), float(np.ptp(Py[:, 1])))
                if any(abs(bx[k] - by[k]) > max(0.02 * max(bx[k], by[k]), 0.2) for k in (0, 1)) \
                        or float(np.linalg.norm(centre(x) - centre(y))) > 0.5:
                    return False
                if ox.get("shape") == "profile" \
                        and abs(_loop_area(x["loop"]) - _loop_area(y["loop"])) > 0.01 * max(_loop_area(x["loop"]), 1e-9):
                    return False
            return True

        def _interior_sig(band):
            out = []
            for lp in band["loops"][1:]:
                d = _section.detect_shape(lp)
                if d is None or d.get("shape") == "unknown":
                    out.append(("unknown", round(_loop_area(lp), 0)))
                elif d["shape"] == "circle":
                    out.append(("circle", round(d["radius"], 1),
                                round(d["center"][0], 1), round(d["center"][1], 1)))
                else:
                    out.append((d["shape"], round(_loop_area(lp), 0)))
            return sorted(out)

        return same and _pieces_same(b1, b2) and _interior_sig(b1) == _interior_sig(b2)

    merged = []
    for b in bands:
        if merged and _same_footprint(merged[-1], b):
            merged[-1]["hi"] = b["hi"]
        else:
            merged.append(dict(b))
    bands = merged or [{"lo": 0.0, "hi": float(thickness), "loops": [],
                        "outline": None, "area": None}]
    outline = bands[0]["outline"]

    # a hole must fit INSIDE the plate: its radius is bounded by the smaller IN-PLANE
    # extent (the old min(bbox) bound wrongly used the thickness for plates)
    in_plane = max(min(extent_u, extent_v), 1e-9)
    holes = [dict(h) for h in survey["holes"]          # copies: the survey is cached and shared
             if abs(float(np.dot(np.asarray(h["axis"]), n))) > math.cos(math.radians(10.0))
             and h["radius"] < 0.45 * in_plane
             and (h["through"] or h.get("depth"))]     # through OR measured blind depth
    holes.sort(key=lambda h: (round(h["center"][0], 3), round(h["center"][1], 3), h["center"][2]))

    # A bore the recogniser calls BLIND has a floor plane at a measured depth from its entry
    # face. That is the whole truth only while the material is closed at the OTHER face. Two
    # measured sections settle it: one just inside the far face (is the bore open there?) and
    # one halfway between the floor and that face (is there material in between?). A bore that
    # is open at both faces with a void between them is a THROUGH bore — modelling only the
    # blind half left half of it filled (measured on a real 5,458-facet plate: 7 bores). When
    # the far opening is WIDER than the bore it is a recess at that face (the same plate: a
    # 6 mm across-flats hexagon 5.5 mm deep above a 3.4 mm bore); its measured contour and
    # depth are kept with the hole and built as a native pocket below. A round opening of
    # the bore's own size alone leaves nothing to add; material between the two openings
    # (two blind bores that do not meet) leaves the bore blind.
    reopened: list = []
    if mesh is not None:
        thickness_f = float(thickness)
        skin = min(0.5, 0.05 * thickness_f)
        _sections: dict = {}

        def _section_at(height):
            """Section loops of the mesh at ``height`` above the base (sliced once per height)."""
            key = round(float(height), 4)
            if key not in _sections:
                try:
                    loops_at, _opens = _slice_band(key, thickness_f)
                    _sections[key] = loops_at
                except Exception:  # noqa: BLE001 - one section must never break the route
                    _sections[key] = None
            return _sections[key]

        def _opening_at(height, hole):
            """The measured interior loop around ``hole`` in the section at ``height`` above
            the base: ``(det, half_min, half_max, loop)`` for a circle or a fitted profile of
            the bore's order of size, None when the material is closed there."""
            loops_at = _section_at(height)
            if not loops_at:
                return None
            hx = float(np.dot(np.asarray(hole["center"], dtype=float) - base_origin, u))
            hy = float(np.dot(np.asarray(hole["center"], dtype=float) - base_origin, v))
            r = float(hole["radius"])
            for lp in loops_at[1:]:
                pts = np.asarray(lp, dtype=float)
                lo_, hi_ = pts.min(axis=0), pts.max(axis=0)      # cheap gate before the fit
                half_min = 0.5 * float(min(hi_ - lo_))
                half_max = 0.5 * float(max(hi_ - lo_))
                if not (0.8 * r <= half_min and half_max <= 6.0 * r):
                    continue
                mid = 0.5 * (lo_ + hi_)
                if math.hypot(float(mid[0]) - hx, float(mid[1]) - hy) > max(0.3, 0.2 * r):
                    continue
                det = _section.detect_shape(lp, u_dir=u)
                if det is None or det.get("shape") not in ("circle", "profile"):
                    continue
                if det["shape"] == "circle":
                    half_min = half_max = float(det["radius"])
                return det, half_min, half_max, lp
            return None

        for h in holes:
            entry = h.get("entry_point")
            if h.get("through") or not h.get("depth") or entry is None:
                continue
            entry_h = float(np.dot(np.asarray(entry, dtype=float) - base_origin, n))
            from_far = entry_h > 0.5 * thickness_f            # drilled from the +n face
            far_face = 0.0 if from_far else thickness_f       # the face the entry is NOT at
            inward = 1.0 if from_far else -1.0                # from that face toward the floor
            far_open = _opening_at(far_face + inward * skin, h)
            if far_open is None:
                continue                                    # closed at the other face: blind
            floor_h = entry_h - float(h["depth"]) if from_far else entry_h + float(h["depth"])
            if _opening_at(0.5 * (floor_h + far_face + inward * skin), h) is None:
                continue                                    # material between: two blind bores
            h["through"] = True
            h["kind"] = "through"
            h["reopened"] = {"blind_depth": h.get("depth"),
                             "far_opening": far_open[0]["shape"],
                             "far_half_extent_mm": [round(far_open[1], 3), round(far_open[2], 3)],
                             "recess": far_open[1] > 1.25 * float(h["radius"])}
            reopened.append((h, far_open, far_face, inward, floor_h))

    params: dict = {}
    features: list = []
    skipped_bands = []
    pad_entries, pad_order_note = [], None
    pad_count = 0
    for bi, band in enumerate(bands, start=1):
        lo, hi, ol = band["lo"], band["hi"], band["outline"]
        h_mm = round(hi - lo, 3)
        at = base_origin + lo * n
        t_src = (_source(f"distance between the two largest parallel planes "
                         f"({pair['area_mm2']} mm2 pair)") if bi == 1
                 else _source("distance between adjacent perpendicular face levels"))
        if ol is not None and ol.get("shape") == "rectangle":
            lp = "plate_len" if bi == 1 else f"pad{bi}_len"
            wp = "plate_wid" if bi == 1 else f"pad{bi}_wid"
            tp = "plate_t" if bi == 1 else f"pad{bi}_t"
            src = _source("section outline through the plate (true measured extent)"
                          if bi == 1 else
                          f"section outline through the level band {lo:.2g}..{hi:.2g} mm")
            params[lp] = {"value": round(float(ol["width"]), 3), "source": src}
            params[wp] = {"value": round(float(ol["height"]), 3), "source": src}
            params[tp] = {"value": h_mm, "source": t_src}
            c = ol["center"]                 # re-centre the sketch on the section
            sk = at + float(c[0]) * u + float(c[1]) * v
            profile = {"shape": "rectangle", "width": lp, "height": wp}
        elif ol is not None and ol.get("shape") == "profile":
            tp = "plate_t" if bi == 1 else f"pad{bi}_t"
            params[tp] = {"value": h_mm, "source": t_src}
            sk = at
            profile = {"shape": "profile", "start": _profile_start(ol),
                       "segments": list(ol["segments"])}
        elif ol is not None and ol.get("shape") == "circle":
            dp = "plate_d" if bi == 1 else f"pad{bi}_d"
            tp = "plate_t" if bi == 1 else f"pad{bi}_t"
            params[dp] = {"value": round(2.0 * float(ol["radius"]), 3),
                          "source": _source("circular section outline (measured)")}
            params[tp] = {"value": h_mm, "source": t_src}
            c = ol["center"]
            sk = at + float(c[0]) * u + float(c[1]) * v
            profile = {"shape": "circle", "diameter": dp}
        elif bi == 1:
            # the old flagged bbox approximation — kept for the FIRST band only
            params["plate_len"] = {"value": round(float(extent_u), 3),
                                   "source": _source("APPROXIMATION: plate length from the scan bounding box (no closed section outline)")}
            params["plate_wid"] = {"value": round(float(extent_v), 3),
                                   "source": _source("APPROXIMATION: plate width from the scan bounding box (no closed section outline)")}
            tp = "plate_t"                 # the pad below reads it (an open scan reached here unassigned)
            params[tp] = {"value": h_mm, "source": t_src}
            sk = at
            profile = {"shape": "rectangle", "width": "plate_len", "height": "plate_wid"}
        else:
            skipped_bands.append({"lo": round(lo, 2), "hi": round(hi, 2),
                                  "reason": "no closed section outline in the band"})
            continue
        sid = "base_sk" if bi == 1 else f"pad{bi}_sk"
        fid = "base_pad" if bi == 1 else f"pad{bi}"
        features.append({"id": sid, "op": "sketch",
                         "plane": {"normal": n.tolist(), "origin": np.asarray(sk).tolist(),
                                   "x_dir": u.tolist()},
                         "profile": profile})
        features.append({"id": fid, "op": "pad", "sketch": sid, "length": tp})
        pad_count += 1
        pad_entries.append({"sketch": sid, "pad": fid, "lo": lo, "hi": hi,
                          "loop": band["loops"][0] if band["loops"] else None})   # None: the bbox approximation
        # a section in several pieces: every other outer loop of the band is material of its own and gets
        # a pad of the same thickness (the two walls of a channel open at its ends)
        for k, ex in enumerate(band.get("extra") or [], 1):
            _ol = ex.get("outline")
            _sid, _fid = f"pad{bi}w{k}_sk", f"pad{bi}w{k}"
            _src = _source(f"section outline through the level band {lo:.2g}..{hi:.2g} mm "
                           f"(piece {k + 1} of the band's section)")
            if _ol is not None and _ol.get("shape") == "rectangle":
                params[f"{_fid}_len"] = {"value": round(float(_ol["width"]), 3), "source": _src}
                params[f"{_fid}_wid"] = {"value": round(float(_ol["height"]), 3), "source": _src}
                _c = _ol["center"]
                _sk = at + float(_c[0]) * u + float(_c[1]) * v
                _profile = {"shape": "rectangle", "width": f"{_fid}_len", "height": f"{_fid}_wid"}
            elif _ol is not None and _ol.get("shape") == "circle":
                params[f"{_fid}_d"] = {"value": round(2.0 * float(_ol["radius"]), 3), "source": _src}
                _c = _ol["center"]
                _sk = at + float(_c[0]) * u + float(_c[1]) * v
                _profile = {"shape": "circle", "diameter": f"{_fid}_d"}
            elif _ol is not None and _ol.get("shape") == "profile" and _ol.get("segments"):
                _sk = at
                _profile = {"shape": "profile", "start": _profile_start(_ol), "segments": list(_ol["segments"])}
            else:
                skipped_bands.append({"lo": round(lo, 2), "hi": round(hi, 2),
                                      "reason": f"piece {k + 1} of the band's section "
                                                f"({round(_loop_area(ex['loop']), 1)} mm2) is no rectangle, circle "
                                                "or fittable profile"})
                continue
            features.append({"id": _sid, "op": "sketch",
                             "plane": {"normal": n.tolist(), "origin": np.asarray(_sk).tolist(),
                                       "x_dir": u.tolist()},
                             "profile": _profile})
            features.append({"id": _fid, "op": "pad", "sketch": _sid, "length": tp})
            pad_count += 1
            pad_entries.append({"sketch": _sid, "pad": _fid, "lo": lo, "hi": hi, "loop": ex["loop"]})

    def _touching(first, second):
        """Two pads of adjacent bands whose footprints overlap with positive area touch each other."""
        if min(abs(first["hi"] - second["lo"]), abs(second["hi"] - first["lo"])) > 1e-6:
            return False
        if first["loop"] is None or second["loop"] is None:
            return False                     # a footprint that was never measured cannot touch

        def box(loop):
            P_ = np.asarray(loop, dtype=float)
            return P_[:, 0].min(), P_[:, 1].min(), P_[:, 0].max(), P_[:, 1].max()
        a, b = box(first["loop"]), box(second["loop"])
        return (min(a[2], b[2]) - max(a[0], b[0]) > 0.05) and (min(a[3], b[3]) - max(a[1], b[1]) > 0.05)

    if any(band.get("extra") for band in bands) and len(pad_entries) > 1:
        # A body must stay one solid: a pad that touches nothing placed before it leaves the body in two
        # pieces (measured: a channel open at its ends, built from the top face - "pad left 2 separate
        # solids"). Keep the base-to-far order and defer only the pads that touch none placed before them.
        placed, pending = [], list(pad_entries)
        while pending:
            nxt = next((k for k, e in enumerate(pending)
                        if not placed or any(_touching(e, q) for q in placed)), None)
            placed.append(pending.pop(0 if nxt is None else nxt))
        if [e["pad"] for e in placed] != [e["pad"] for e in pad_entries]:
            ids = {e["sketch"] for e in pad_entries} | {e["pad"] for e in pad_entries}
            others = [f for f in features if f.get("id") not in ids]
            by_id = {f["id"]: f for f in features if f.get("id") in ids}
            features[:] = others[:0]                      # the pads lead the plan, in the touching order
            for e in placed:
                features.append(by_id[e["sketch"]])
                features.append(by_id[e["pad"]])
            features.extend(others)
            pad_order_note = [e["pad"] for e in placed]
    # ---- P1.3: repeated-hole patterns ----
    # Equal-radius groups (same kind/depth) are tested for a COLLINEAR
    # equal-spacing row (>= 3) and for EQUAL ANGULAR STEPS on a circle (>= 4).
    # A patterned group emits ONE Hole plus a native LinearPattern / PolarPattern
    # (both bound to editable count/spacing parameters); irregular arrangements
    # keep their individual holes — nothing is forced onto weak evidence.
    hole_xy = [(float(np.dot(np.asarray(h["center"], dtype=float) - base_origin, u)),
                float(np.dot(np.asarray(h["center"], dtype=float) - base_origin, v)))
               for h in holes]

    def _kind(h):
        return (h.get("kind") or ("through" if h.get("through") else "blind"),
                round(float(h.get("depth") or 0.0), 1))

    def _axis_token(world_vec, signed=True):
        w = np.asarray(world_vec, dtype=float)
        norm = float(np.linalg.norm(w))
        if norm < 1e-9:
            return None
        w = w / norm
        for name, ax in (("x", np.array([1.0, 0, 0])), ("y", np.array([0, 1.0, 0])),
                         ("z", np.array([0, 0, 1.0]))):
            dot = float(w @ ax)
            if abs(dot) >= math.cos(math.radians(10.0)):
                if not signed or dot > 0:
                    return name
                return "-" + name
        return None

    groups: list = []
    for i, h in enumerate(holes):
        placed = False
        for g in groups:
            r_ref = holes[g[0]]["radius"]
            if (_kind(holes[g[0]]) == _kind(h)
                    and abs(h["radius"] - r_ref) <= 0.05 * max(r_ref, 1e-9)):
                g.append(i)
                placed = True
                break
        if not placed:
            groups.append([i])

    def _best_line(idxs):
        """The longest collinear equally-spaced chain (>= 3) in the group."""
        best = None
        pts = [(i, hole_xy[i]) for i in idxs]
        for a in range(len(pts)):
            for b in range(len(pts)):
                if a == b:
                    continue
                pa, pb = np.asarray(pts[a][1]), np.asarray(pts[b][1])
                d = pb - pa
                length = float(np.linalg.norm(d))
                if length < 1e-6:
                    continue
                dh = d / length
                tol = max(0.15, 0.01 * length)
                members = []
                for i, p in pts:
                    q = np.asarray(p) - pa
                    along = float(q @ dh)
                    if abs(float(q[0] * dh[1] - q[1] * dh[0])) <= tol                and -tol <= along <= length + tol:
                        members.append((along, i))
                if len(members) < 3:
                    continue
                members.sort()
                gaps = [members[k + 1][0] - members[k][0] for k in range(len(members) - 1)]
                if max(gaps) - min(gaps) > max(0.2, 0.03 * max(gaps)):
                    continue                        # spacing must be a real pitch
                if best is None or len(members) > len(best[0]):
                    best = (members, dh)
        return best

    def _circle(idxs):
        """Equal angular steps on a common circle (>= 4) — a bolt circle."""
        if len(idxs) < 4:
            return None
        P = np.asarray([hole_xy[i] for i in idxs], dtype=float)
        A = np.hstack([2 * P, np.ones((len(P), 1))])
        try:
            sol, *_ = np.linalg.lstsq(A, (P ** 2).sum(axis=1), rcond=None)
        except Exception:  # noqa: BLE001
            return None
        c = np.asarray(sol[:2], dtype=float)
        radii = np.linalg.norm(P - c, axis=1)
        r_mean = float(radii.mean())
        if r_mean <= 0 or float(radii.max() - radii.min()) > max(0.25, 0.03 * r_mean):
            return None
        ang = np.sort(np.degrees(np.arctan2(P[:, 1] - c[1], P[:, 0] - c[0])))
        steps = np.diff(np.concatenate([ang, [ang[0] + 360.0]]))
        if float(steps.max() - steps.min()) > max(3.0, 0.06 * float(steps.mean())):
            return None
        order = np.argsort(np.degrees(np.arctan2(P[:, 1] - c[1], P[:, 0] - c[0])))
        return idxs[order[0]], float(steps.mean()) * len(idxs), c, float(steps.max() - steps.min())

    patterns = []          # {"kind", "members", "orig", "direction"/"axis", ...}
    consumed: set = set()
    for g in groups:
        if len(g) < 3:
            continue
        # a full bolt circle explains the whole group; otherwise try a row
        circ = _circle(g) if len(g) >= 4 else None
        line = None if circ is not None else _best_line(g)
        if circ is not None:
            axis = _axis_token(n, signed=False)
            if axis:
                patterns.append({"kind": "polar", "members": list(g),
                                 "orig": circ[0], "axis": axis,
                                 "center": (float(circ[2][0]), float(circ[2][1])),
                                 "sweep": round(min(circ[1], 360.0), 2),
                                 "step_spread": round(circ[3], 2)})
                consumed.update(g)
        elif line is not None:
            members, dh = line
            world = dh[0] * u + dh[1] * v
            tok = _axis_token(world)
            if tok:
                gaps = [members[k + 1][0] - members[k][0] for k in range(len(members) - 1)]
                patterns.append({"kind": "linear", "members": [i for _, i in members],
                                 "orig": members[0][1], "direction": tok,
                                 "spacing": round(float(np.mean(gaps)), 3),
                                 "count": len(members)})
                consumed.update(i for _, i in members)
    # F1 (PART 7): a same-kind/size group of >= 3 holes that is collinear but whose pitch
    # spread fails the regularity gate is a PATTERN INTENT the scan cannot settle. The break
    # is recorded in the survey (the question's evidence); a user-confirmed pattern
    # (survey["pattern"], set by the clarification answer) rebuilds the row with the given
    # pitch — the measured spread is overridden, never silently.
    pattern_breaks: list = []
    confirmed_pattern = survey.get("pattern") if isinstance(survey.get("pattern"), dict) else None
    if confirmed_pattern and confirmed_pattern.get("members") and confirmed_pattern.get("spacing"):
        want = {int(i) for i in confirmed_pattern["members"]}
        for g in groups:
            members = sorted(i for i in g if i in want)
            if len(members) < 3 or set(members) != want:
                continue
            pts_ = [(i, hole_xy[i]) for i in members]
            a, b = np.asarray(pts_[0][1]), np.asarray(pts_[-1][1])
            d = b - a
            length = float(np.linalg.norm(d))
            if length < 1e-6:
                continue
            dh = d / length
            world = dh[0] * u + dh[1] * v
            tok = _axis_token(world)
            if not tok:
                continue
            pitch = float(confirmed_pattern["spacing"])
            count = max(int(round(length / pitch)) + 1, 3)
            patterns.append({"kind": "linear", "members": members,
                             "orig": members[0], "direction": tok,
                             "spacing": round(pitch, 3), "count": count})
            consumed.update(members)
    else:
        for g in groups:
            if len(g) < 3 or any(i in consumed for i in g):
                continue
            # collinear WITHOUT the spacing gate: the near-miss is the question's evidence
            pts_ = [(i, hole_xy[i]) for i in g]
            best = None
            for a in range(len(pts_)):
                for b in range(len(pts_)):
                    if a == b:
                        continue
                    pa, pb = np.asarray(pts_[a][1]), np.asarray(pts_[b][1])
                    d = pb - pa
                    length = float(np.linalg.norm(d))
                    if length < 1e-6:
                        continue
                    dh = d / length
                    tol = max(0.15, 0.01 * length)
                    members = []
                    for i, p in pts_:
                        q = np.asarray(p) - pa
                        along = float(q @ dh)
                        if abs(float(q[0] * dh[1] - q[1] * dh[0])) <= tol \
                                and -tol <= along <= length + tol:
                            members.append((along, i))
                    if len(members) < 3:
                        continue
                    if best is None or len(members) > len(best[0]):
                        best = (members, dh)
            if best is None:
                continue                # not even collinear: individual holes, no question
            members, _dh = best
            members.sort()
            gaps = [members[k + 1][0] - members[k][0] for k in range(len(members) - 1)]
            pattern_breaks.append({"holes": [i for _, i in members],
                                   "spacing": round(float(np.mean(gaps)), 3),
                                   "spread": round(float(max(gaps) - min(gaps)), 3)})
    if pattern_breaks:
        survey.setdefault("pattern_breaks", []).extend(pattern_breaks)
    polar_orig = {p["orig"]: (p, pi) for pi, p in enumerate(patterns, start=1)
                  if p["kind"] == "polar"}
    # F3 (PART 7): user-confirmed protrusions are reported, not drilled; patterns that would
    # build a removed boss hole are dropped (their feature would reference a hole not there)
    unmodelled_bosses: list = []
    drop_patterns: list = []
    # F2 (PART 7): recesses that open at the frame's origin face (the scan's boundary) are
    # flagged on the feature and collected for the question
    boundary_open_pockets: list = []
    same_d = len({round(h["radius"], 1) for h in holes}) <= 1
    if same_d and holes:
        params["hole_d"] = {"value": round(float(np.mean([h["radius"] for h in holes])) * 2, 3),
                            "source": _source("cylinder fit of the hole walls (least squares, full-turn wall)")}
    for i, hole in enumerate(holes, start=1):
        hole["feature_id"] = feat_id = f"hole_{i}"    # the recess pockets and meta refer to it
        if hole.get("role") == "boss":
            # F3 (PART 7): a user-confirmed protrusion is NOT drilled
            unmodelled_bosses.append({"id": feat_id, "radius": round(float(hole["radius"]), 3),
                                      "reason": "user-confirmed boss (protrusion), not modelled "
                                                 "as a hole"})
            if i - 1 in consumed:
                drop_patterns.extend(p for p in patterns
                                     if p["orig"] == i - 1 or i - 1 in p["members"])
            continue
        if i - 1 in consumed and all(p["orig"] != i - 1 for p in patterns):
            continue                       # a pattern member: the pattern builds it
        c = np.asarray(hole["center"], dtype=float)
        x, y = float(np.dot(c - base_origin, u)), float(np.dot(c - base_origin, v))
        dia = "hole_d" if same_d else f"hole_d{i}"

        tri = None   # lazy _mesh_tri bundle, shared by every rim probe (the source mesh is immutable)

        def _opening_radius(face_pt, r_bore):
            nonlocal tri   # the bundle is prepared once, on the first probe
            """Measured material boundary on ONE face plane at this hole: ring
            probes outward from the bore (exact point-to-mesh) until material
            appears. Returns (flare_mm, opening_diameter) — (0, 0) when the
            opening matches the bore (no rim blend). Case-07 evidence: the
            benchmark truth filleted the hole RIMS too, and the blend merged
            into the recognized wall region, so it must be measured here."""
            if mesh is None or r_bore <= 0:
                return 0.0, 0.0
            try:
                from .deviation import _mesh_tri, _points_to_mesh_exact
            except Exception:  # noqa: BLE001 - no probe without the engine
                return 0.0, 0.0
            if tri is None:
                tri = _mesh_tri(mesh)
            ref = np.array([1.0, 0.0, 0.0])
            if abs(float(n @ ref)) > 0.9:
                ref = np.array([0.0, 1.0, 0.0])
            pu = np.cross(n, ref)
            pu = pu / (np.linalg.norm(pu) + 1e-12)
            pv = np.cross(n, pu)
            for rr in np.arange(r_bore + 0.25, r_bore + 3.01, 0.25):
                pts = [tuple(face_pt + rr * (math.cos(a) * pu + math.sin(a) * pv))
                       for a in np.arange(0.0, 2.0 * math.pi, math.pi / 4.0)]
                d = _points_to_mesh_exact(pts, mesh, tri=tri)
                if d is None:
                    return 0.0, 0.0
                if sum(1 for q in d if float(q) <= 0.35) >= 5:
                    return float(rr - r_bore), float(2.0 * rr)
            return 0.0, 0.0

        rim = None
        if hole.get("through") and not (hole.get("counterbore")
                                        or hole.get("countersink")
                                        or (hole.get("reopened") or {}).get("recess")):
            # (a reopened bore with a recess at its far face: the ring probe would read that
            # recess's width as a rim blend and invent a countersink — the recess is built
            # as the measured pocket instead)
            f_base, d_base = _opening_radius(base_origin + x * u + y * v,
                                             hole["radius"])
            f_far, d_far = _opening_radius(base_origin + x * u + y * v
                                           + total_h * n, hole["radius"])
            for f, dd, far in ((f_base, d_base, False), (f_far, d_far, True)):
                if 0.4 <= f <= 0.8 * hole["radius"]:
                    rim = {"flare_mm": round(f, 3), "opening_d": round(dd, 3),
                           "far_face": far}
                    break
        if not same_d:
            params[dia] = {"value": round(hole["radius"] * 2, 3),
                           "source": _source("cylinder fit of the hole wall (least squares)")}
        polar = polar_orig.get(i - 1)
        if polar is not None:
            # the ORIGINAL of a bolt circle: its sketch sits at the circle's
            # CENTRE with the hole at radius R along the sketch x axis, so the
            # pattern can turn about the sketch normal (wherever the circle is)
            pat, pi = polar
            cu, cv = pat["center"]
            r_bc = math.hypot(x - cu, y - cv)
            x_dir = (x - cu) * u + (y - cv) * v
            xn = float(np.linalg.norm(x_dir))
            x_dir = x_dir / xn if xn > 1e-12 else u
            params[f"pat{pi}_r"] = {
                "value": round(r_bc, 3),
                "source": _source("bolt-circle radius (circle fit to the hole centres)")}
            params[f"hole_x{i}"] = {"value": round(cu, 3), "source": _source("bolt-circle centre (u) from the circle fit")}
            params[f"hole_y{i}"] = {"value": round(cv, 3), "source": _source("bolt-circle centre (v) from the circle fit")}
            px, py = cu, cv
            use_x_dir = x_dir
            pos_x = f"pat{pi}_r"
        else:
            params[f"hole_x{i}"] = {"value": round(x, 3), "source": _source("hole axis position from the cylinder fit")}
            params[f"hole_y{i}"] = {"value": round(y, 3), "source": _source("hole axis position from the cylinder fit")}
            px, py = x, y
            use_x_dir = u
            pos_x = 0.0
        top = base_origin + px * u + py * v + total_h * n
        # the drill enters from the face the scan's hole actually enters: with an
        # entry_point, compare it to the base plane (through holes are symmetric)
        sk_origin, sk_normal = top, n
        ep = hole.get("entry_point")
        if ep is not None and (not hole.get("through") or hole.get("counterbore")
                                or hole.get("countersink")):
            ep_v = np.asarray(ep, dtype=float)
            if float(np.dot(ep_v - base_origin, n)) < total_h / 2.0:
                # the drill enters through the BASE face: the sketch normal must point
                # OUT of the material (the Hole feature drills along -normal), and at
                # the base face the outward direction is -n
                sk_origin = base_origin + px * u + py * v
                sk_normal = -n
        elif hole.get("through") and not (hole.get("counterbore")
                                          or hole.get("countersink")):
            # a PLAIN through hole always drills from the frame's base face:
            # an exit-face sketch exposes an OCC ThroughAll quirk on downward
            # frames (a material plug below the exit plane)
            sk_origin = base_origin + px * u + py * v
            sk_normal = -n
        feat = {"id": feat_id, "op": "hole",
                "plane": {"normal": np.asarray(sk_normal).tolist(),
                          "origin": np.asarray(sk_origin).tolist(),
                          "x_dir": np.asarray(use_x_dir).tolist()},
                "position": {"x": pos_x, "y": 0.0}, "diameter": dia}
        if rim is not None:
            # a measured rim blend (the scan's opening exceeds the bore):
            # modelled as a countersink CONE of the measured opening — the
            # honest simplest native representation; the deviation rows judge it
            params[f"cs_d{i}"] = {"value": rim["opening_d"],
                                  "source": _source("hole-rim blend: measured "
                                                    "material opening on the "
                                                    "entry face (ring probes)")}
            params[f"cs_a{i}"] = {"value": 90.0,
                                  "source": _source("rim blend approximated by a "
                                                    "45 deg cone (fillet-torus "
                                                    "approximation)")}
            feat["countersink"] = {"cs_diameter": f"cs_d{i}",
                                   "cs_angle": f"cs_a{i}"}
            if rim["far_face"]:
                # the blend is on the FAR face: the drill must enter there
                feat["plane"] = {"normal": n.tolist(),
                                 "origin": np.asarray(top).tolist(),
                                 "x_dir": np.asarray(use_x_dir).tolist()}
        if hole.get("through"):
            feat["through"] = True
        elif hole.get("depth"):
            params[f"hole_dp{i}"] = {"value": round(float(hole["depth"]), 3),
                                     "source": _source(f"blind depth ({hole.get('depth_basis', 'measured')})")}
            feat["depth"] = f"hole_dp{i}"
        cut = hole.get("counterbore") or hole.get("countersink")
        if cut:
            if "counterbore" in hole:
                params[f"cb_d{i}"] = {"value": round(float(cut["diameter"]), 3),
                                      "source": _source("counterbore step cylinder fit (coaxial, both radii significant)")}
                params[f"cb_dp{i}"] = {"value": round(float(cut["depth"]), 3),
                                      "source": _source("counterbore step axial extent (measured)")}
                feat["counterbore"] = {"cb_diameter": f"cb_d{i}", "cb_depth": f"cb_dp{i}"}
            else:
                params[f"cs_d{i}"] = {"value": round(float(cut["diameter"]), 3),
                                      "source": _source("countersink cone fit at the entry (F-test gated vs sphere)")}
                if cut.get("angle"):
                    params[f"cs_a{i}"] = {"value": round(float(cut["angle"]), 1),
                                          "source": _source("countersink cone half-angle x2 (measured)")}
                    feat["countersink"] = {"cs_diameter": f"cs_d{i}",
                                           "cs_angle": f"cs_a{i}"}
                else:
                    feat["countersink"] = {"cs_diameter": f"cs_d{i}"}
        features.append(feat)
    for pat in drop_patterns:
        if pat in patterns:
            patterns.remove(pat)        # F3: a dropped boss hole leaves the pattern dangling
    # the pattern ops follow their original holes (a PartDesign Transformed
    # feature references an earlier feature)
    pattern_meta = []
    for pi, pat in enumerate(patterns, start=1):
        orig_id = f"hole_{pat['orig'] + 1}"
        if pat["kind"] == "linear":
            params[f"pat{pi}_n"] = {
                "value": pat["count"],
                "source": _source("collinear equal-spacing hole row (measured positions)")}
            params[f"pat{pi}_pitch"] = {
                "value": pat["spacing"],
                "source": _source("mean hole-to-hole pitch (measured)")}
            features.append({"id": f"pat{pi}", "op": "linear_pattern",
                             "of": orig_id, "count": f"pat{pi}_n",
                             "spacing": f"pat{pi}_pitch",
                             "direction": pat["direction"]})
            pattern_meta.append({"kind": "linear", "count": pat["count"],
                                 "direction": pat["direction"],
                                 "spacing_mm": pat["spacing"],
                                 "members": [f"hole_{k + 1}" for k in pat["members"]]})
        else:
            params[f"pat{pi}_n"] = {
                "value": len(pat["members"]),
                "source": _source("holes at equal angular steps on a fitted circle")}
            params[f"pat{pi}_sweep"] = {
                "value": pat["sweep"],
                "source": _source("total angular sweep of the bolt circle (measured)")}
            features.append({"id": f"pat{pi}", "op": "polar_pattern",
                             "of": orig_id, "count": f"pat{pi}_n",
                             "angle": f"pat{pi}_sweep", "axis": "sketch_normal"})
            pattern_meta.append({"kind": "polar", "count": len(pat["members"]),
                                 "axis": pat["axis"], "sweep_deg": pat["sweep"],
                                 "members": [f"hole_{k + 1}" for k in pat["members"]]})
    # P1.2 POCKETS: an interior section loop that matches no recognized hole
    # is a MEASURED recess or through-cut — emitted as a native Pocket from the
    # face where it opens. Circles and rectangles are emitted by their fitted
    # size; ANY other closed contour (an obround slot, a hexagonal recess, a
    # stepped cut-out) is emitted as the measured profile itself — its fitted
    # lines and arcs — because the section contour IS the measured geometry.
    # (Before: such loops were dropped without a trace, which is how a 50 x 75
    # mm through slot vanished from a reconstruction.) A loop the section module
    # cannot fit is recorded in ``meta['unmodelled_cutouts']``, never ignored.
    hole_fp = [(float(np.dot(np.asarray(h["center"], dtype=float) - base_origin, u)),
                float(np.dot(np.asarray(h["center"], dtype=float) - base_origin, v)),
                float(h["radius"]),
                float((h.get("counterbore") or {}).get("diameter", 0.0) / 2.0),
                # a reopened bore's far-face recess is built with the hole (below)
                float((h.get("reopened") or {}).get("far_half_extent_mm", [0.0, 0.0])[1]))
               for h in holes]

    def _matches_hole(cx, cy, r) -> bool:
        for hx, hy, hr, hcb, hrec in hole_fp:
            if math.hypot(cx - hx, cy - hy) <= max(1.0, 0.2 * r):
                for rr in (hr, hcb, hrec):
                    if rr > 0 and abs(r - rr) <= 0.2 * max(r, rr):
                        return True
        return False

    def _loop_sig(det, lp):
        """``(signature, centre, half_extent)`` of an interior loop — the signature identifies the
        same cut-out in the next band, the centre and half extent feed the hole match — or
        ``(None, None, None)`` when the section module could not fit a closed shape."""
        det = det or {}
        shape = det.get("shape")
        if shape == "circle":
            c = det["center"]
            return (("circle", float(det["radius"])), (float(c[0]), float(c[1])), float(det["radius"]))
        if shape == "rectangle":
            c = det["center"]
            w, h = float(det["width"]), float(det["height"])
            return (("rect", w, h), (float(c[0]), float(c[1])), 0.5 * math.hypot(w, h))
        if shape == "profile" and det.get("segments"):
            pts = np.asarray(lp, dtype=float)
            lo_, hi_ = pts.min(axis=0), pts.max(axis=0)
            size = hi_ - lo_
            return (("profile", _loop_area(lp), float(size[0]), float(size[1])),
                    (float((lo_[0] + hi_[0]) / 2.0), float((lo_[1] + hi_[1]) / 2.0)),
                    0.5 * float(max(size)))
        return None, None, None

    def _same_cut(a, ca, b, cb) -> bool:
        """Two loop records ``(signature, centre)`` describe the same cut-out: same kind, areas
        within 1 %, sizes within 2 %, and — for a free profile, where two slots of one size are
        two cut-outs, not one — the same centre (within 0.5 mm)."""
        if a is None or b is None or a[0] != b[0]:
            return False
        if a[0] == "profile":
            return (abs(a[1] - b[1]) <= 0.01 * max(a[1], b[1], 1e-9)
                    and abs(a[2] - b[2]) <= 0.02 * max(a[2], b[2], 1e-9)
                    and abs(a[3] - b[3]) <= 0.02 * max(a[3], b[3], 1e-9)
                    and math.hypot(ca[0] - cb[0], ca[1] - cb[1]) <= 0.5)
        if math.hypot(ca[0] - cb[0], ca[1] - cb[1]) > 0.5:
            return False
        return all(abs(x - y) <= 0.02 * max(abs(x), abs(y), 0.1) for x, y in zip(a[1:], b[1:]))

    def _band_loops(bd):
        """``[(signature, centre)]`` for every fittable interior loop of a band."""
        out = []
        for lp2 in bd["loops"][1:]:
            sig2, c2, _r2 = _loop_sig(_section.detect_shape(lp2, u_dir=u), lp2)
            if sig2 is not None:
                out.append((sig2, c2))
        return out

    pocket_count = 0
    seen_pockets: list = []
    unmodelled_cutouts: list = []
    cut_records: list = []          # the through-cuts / recesses, for the chamfer matching below

    def _fit_for(lp, sk_normal):
        """A section loop fitted for the sketch that will carry it. The loop is measured in
        the frame's (u, v) axes; a sketch maps its x axis to ``x_dir`` (= u) and its y axis to
        normal x x_dir, so a sketch facing -n (a recess opening at the frame's base face)
        sees v upside down. Fitting the loop mirrored in v keeps the measured contour where
        it was measured; a circle or rectangle is re-centred by its own mirrored centre."""
        if float(np.dot(np.asarray(sk_normal, dtype=float), n)) >= 0:
            return _section.detect_shape(lp, u_dir=u)
        pts = np.asarray(lp, dtype=float) * np.array([1.0, -1.0])
        return _section.detect_shape(pts, u_dir=u)

    for bi, band in enumerate(bands):
        for lp in band.get("nested") or []:
            unmodelled_cutouts.append({"band": bi, "area_mm2": round(_loop_area(lp), 1), "points": int(len(lp)),
                                      "reason": "inside a second piece of the band's section"})
        for lp in band["loops"][1:]:
            if _loop_area(lp) < 1e-6:
                continue                     # a degenerate loop (fewer than three distinct points)
            det = _section.detect_shape(lp, u_dir=u)
            sig, centre, r = _loop_sig(det, lp)
            if sig is None:
                pts = np.asarray(lp, dtype=float)
                _c = pts.mean(axis=0)
                _r = math.sqrt(max(_loop_area(lp), 0.0) / math.pi)     # the circle of the loop's area
                if _matches_hole(float(_c[0]), float(_c[1]), _r):
                    continue                 # a bore's section the fitter could not name: the hole is built
                unmodelled_cutouts.append({"band": bi, "area_mm2": round(_loop_area(lp), 1),
                                          "points": int(len(pts))})
                continue
            cx, cy = centre
            if any(_same_cut(sig, (cx, cy), s, c) for s, c in seen_pockets) or _matches_hole(cx, cy, r):
                continue
            seen_pockets.append((sig, (cx, cy)))
            pocket_count += 1
            _lp = np.asarray(lp, dtype=float)
            cut_records.append({"id": f"pocket{pocket_count}", "det": det, "center": (cx, cy),
                                "half": r, "size": (float(np.ptp(_lp[:, 0])), float(np.ptp(_lp[:, 1])))})
            # the pocket OPENS at the face adjacent to the band WITHOUT the
            # loop (an inverted frame anchors on the far face and the recess
            # sits at the frame's bottom): sketch normal points OUT of the
            # material there, the Pocket cuts along -normal, and the depth is
            # the run of bands the loop spans
            run_hi, k = band["hi"], bi + 1
            while k < len(bands) and any(_same_cut(sig, (cx, cy), s, c)
                                          for s, c in _band_loops(bands[k])):
                run_hi = bands[k]["hi"]
                k += 1
            solid_above = k < len(bands)   # a loop-free band remains above the run
            # the pocket opens AWAY from the loop-free solid: at the run's
            # upper face (+n) unless the solid is ABOVE the run and the pocket
            # starts at the frame's origin face — then it opens downward (-n)
            open_at_lo = bi == 0 and solid_above
            if open_at_lo:
                face_pt = base_origin + band["lo"] * n
                sk_normal = -n
            else:
                face_pt = base_origin + run_hi * n
                sk_normal = n
            through = bi == 0 and k == len(bands)       # spans every band: a through-cut
            if det["shape"] == "circle":
                params[f"pocket{pocket_count}_d"] = {
                    "value": round(2.0 * r, 3),
                    "source": _source("interior section loop (measured recess / cut-out)")}
                prof = {"shape": "circle", "diameter": f"pocket{pocket_count}_d"}
                sk = face_pt + cx * u + cy * v
            elif det["shape"] == "rectangle":
                w, h = float(det["width"]), float(det["height"])
                params[f"pocket{pocket_count}_l"] = {
                    "value": round(w, 3),
                    "source": _source("interior section loop (measured recess / cut-out)")}
                params[f"pocket{pocket_count}_w"] = {
                    "value": round(h, 3),
                    "source": _source("interior section loop (measured recess / cut-out)")}
                prof = {"shape": "rectangle", "width": f"pocket{pocket_count}_l",
                        "height": f"pocket{pocket_count}_w"}
                sk = face_pt + cx * u + cy * v
            else:
                # the measured contour itself: fitted lines and arcs in frame coordinates
                pdet = _fit_for(lp, sk_normal)
                prof = {"shape": "profile", "start": _profile_start(pdet),
                        "segments": list(pdet["segments"])}
                sk = face_pt
            pocket = {"id": f"pocket{pocket_count}", "op": "pocket",
                      "sketch": f"pocket{pocket_count}_sk"}
            if through:
                pocket["through"] = True          # cut-out through the whole stack
            else:
                if open_at_lo:
                    # F2 (PART 7): the recess opens at the frame's origin face — the exit,
                    # if there is one, was not captured (a one-sided scan). The flag asks;
                    # the answer either keeps the measured depth or makes it a through slot.
                    pocket["opens_at_boundary"] = True
                    boundary_open_pockets.append(
                        {"id": pocket["id"], "depth": round(run_hi - band["lo"], 3)})
                depth = round(run_hi - band["lo"], 3)
                params[f"pocket{pocket_count}_dp"] = {
                    "value": depth,
                    "source": _source("recess depth: the open face down to the level "
                                      "the section loop disappears at")}
                pocket["depth"] = f"pocket{pocket_count}_dp"
            features.append({"id": f"pocket{pocket_count}_sk", "op": "sketch",
                             "plane": {"normal": np.asarray(sk_normal).tolist(),
                                       "origin": np.asarray(sk).tolist(),
                                       "x_dir": u.tolist()},
                             "profile": prof})
            features.append(pocket)

    # P1.2c BORE RECESSES: a reopened bore (above) whose opening at its far face is wider
    # than the bore — a hex nut pocket over a through hole, a counterbore seen from the
    # other face — is built as a native Pocket of the MEASURED opening contour, from that
    # face to the depth where the measured section narrows to the bore (a bisection on
    # sections: the transition plane is located to about 0.05 mm). Nothing is invented:
    # the ring probe on such a bore is skipped above (it would read the recess as a rim
    # blend), and a contour that never narrows to the bore is reported, not guessed.
    recess_meta = []
    for h, far_open, far_face, inward, floor_h in reopened:
        if not h["reopened"]["recess"]:
            continue
        det, half_min, half_max, lp = far_open
        r = float(h["radius"])
        span = abs(floor_h - far_face)             # the recognised bore: entry face .. floor
        threshold = 0.5 * (r + half_min)

        def _is_recess(dist, _h=h, _t=threshold):
            o = _opening_at(far_face + inward * dist, _h)
            return o is not None and o[1] >= _t

        limit = min(span + max(0.5, skin), thickness_f - skin)
        if not _is_recess(skin) or _is_recess(limit):
            unmodelled_cutouts.append(
                {"kind": "bore_recess", "area_mm2": round(_loop_area(lp), 1),
                 "points": int(len(lp)),
                 "reason": "the far-face opening does not narrow to the bore inside the plate"})
            continue
        lo_t, hi_t = skin, limit                    # the recess at lo_t, the bore at hi_t
        for _ in range(7):
            mid_t = 0.5 * (lo_t + hi_t)
            if _is_recess(mid_t):
                lo_t = mid_t
            else:
                hi_t = mid_t
        depth = round(0.5 * (lo_t + hi_t), 2)
        pocket_count += 1
        pid = f"pocket{pocket_count}"
        sk_normal = -n if inward > 0 else n         # out of the material at the open face
        face_pt = base_origin + far_face * n
        pdet = _fit_for(lp, sk_normal)
        params[f"{pid}_dp"] = {
            "value": depth,
            "source": _source("recess depth: sections bisected from the open face to where "
                              "the contour narrows to the bore")}
        shape_note = (f"{2.0 * half_min:.2f} mm across flats / {2.0 * half_max:.2f} mm across "
                      f"corners, {depth} mm deep") if det["shape"] == "profile" else (
            f"{2.0 * half_min:.2f} mm diameter, {depth} mm deep")
        if pdet["shape"] == "circle":
            params[f"{pid}_d"] = {"value": round(2.0 * float(pdet["radius"]), 3),
                                  "source": _source("far-face opening of the bore (section "
                                                    "circle fit)")}
            prof = {"shape": "circle", "diameter": f"{pid}_d"}
            c = pdet["center"]
            sk = face_pt + float(c[0]) * u + float(c[1]) * v
        else:
            prof = {"shape": "profile", "start": _profile_start(pdet),
                    "segments": list(pdet["segments"])}
            sk = face_pt
        features.append({"id": f"{pid}_sk", "op": "sketch",
                         "note": f"recess over {h.get('feature_id', 'the bore')}: {shape_note} "
                                 "(measured section contour)",
                         "plane": {"normal": np.asarray(sk_normal).tolist(),
                                   "origin": np.asarray(sk).tolist(),
                                   "x_dir": u.tolist()},
                         "profile": prof})
        features.append({"id": pid, "op": "pocket", "sketch": f"{pid}_sk",
                         "depth": f"{pid}_dp"})
        recess_meta.append({"hole": h.get("feature_id"), "pocket": pid, "sketch": f"{pid}_sk",
                            "shape": det["shape"],
                            "across_flats_mm": round(2.0 * half_min, 3),
                            "across_corners_mm": round(2.0 * half_max, 3),
                            "depth_mm": depth,
                            "face": "base" if inward > 0 else "far"})
    # P1.2d CHAMFERED CUT EDGES. A chamfer strip in the survey that sits on the opening edge of
    # one cut — a slot's edge on one face — is a native PartDesign::Chamfer on exactly those
    # edges: ``edges_of_feature:<cut>@frame_far`` keeps the cut's edges lying in that face. The
    # strips LOCATE the chamfer and say it is near 45 deg; its leg is MEASURED from sections:
    # inside the chamfer zone the cut's outline is grown by (leg - depth) at ``depth`` below
    # the face. A strip group that names no cut stays with the perimeter dressings below; a
    # group that is not near 45 deg, or whose sections show no grown outline, is reported.
    feature_chamfers: list = []
    chamfer_notes: list = []
    consumed_strips: list = []
    if mesh is not None and cut_records:
        _tau = 2.0 * math.pi

        def _outline_gap(det, q):
            """Distance in the section frame from ``q`` to the fitted loop ``det``'s outline."""
            shape = det.get("shape")
            if shape == "circle":
                c = det["center"]
                return abs(math.hypot(q[0] - c[0], q[1] - c[1]) - float(det["radius"]))
            if shape == "rectangle":
                c, w, h = det["center"], float(det["width"]) / 2.0, float(det["height"]) / 2.0
                dx, dy = abs(q[0] - c[0]), abs(q[1] - c[1])
                ox, oy = max(dx - w, 0.0), max(dy - h, 0.0)
                if ox or oy:
                    return math.hypot(ox, oy)
                return min(w - dx, h - dy)
            if shape == "profile" and det.get("segments"):
                cur = np.asarray(det["start"], dtype=float)
                best = math.inf
                for seg in det["segments"]:
                    to = np.asarray(seg["to"], dtype=float)
                    if seg["type"] == "line":
                        d = to - cur
                        tt = float(np.clip(((q - cur) @ d) / max(float(d @ d), 1e-30), 0.0, 1.0))
                        best = min(best, math.hypot(*(q - (cur + tt * d))))
                    else:
                        c = np.asarray(seg["center"], dtype=float)
                        radius = float(np.linalg.norm(cur - c))
                        ccw = bool(seg.get("ccw", True))
                        a0 = math.atan2(cur[1] - c[1], cur[0] - c[0])
                        a1 = math.atan2(to[1] - c[1], to[0] - c[0])
                        aq = math.atan2(q[1] - c[1], q[0] - c[0])
                        span = ((a1 - a0) if ccw else (a0 - a1)) % _tau
                        rel = ((aq - a0) if ccw else (a0 - aq)) % _tau
                        if rel <= span + 1e-9:
                            best = min(best, abs(math.hypot(q[0] - c[0], q[1] - c[1]) - radius))
                        else:
                            best = min(best, math.hypot(*(q - cur)), math.hypot(*(q - to)))
                    cur = to
                return best
            return math.inf

        def _cut_offset(rec, height):
            """How far the cut's outline has grown per side in the section at ``height`` above
            the base, or None when no loop there is the cut's outline grown a little."""
            loops_at = _section_at(height)
            best = None
            for lp in (loops_at or [])[1:]:
                pts = np.asarray(lp, dtype=float)
                lo_, hi_ = pts.min(axis=0), pts.max(axis=0)
                mid = 0.5 * (lo_ + hi_)
                if math.hypot(float(mid[0]) - rec["center"][0], float(mid[1]) - rec["center"][1]) > max(
                        0.5, 0.1 * rec["half"]):
                    continue
                grown = [0.5 * float(hi_[k] - lo_[k] - rec["size"][k]) for k in (0, 1)]
                if max(grown) < 0.02 or min(grown) < -0.05 or max(grown) > 5.0:
                    continue
                off = 0.5 * (grown[0] + grown[1])
                best = off if best is None else min(best, off)
            return best

        planes = (("frame_base", base_origin, -n), ("frame_far", base_origin + total_h * n, n))
        groups: dict = {}
        for strip in [x for x in (survey.get("dressings") or [])
                      if x.get("kind") == "chamfer" and x.get("normal") is not None and x.get("width_mm")
                      and not _on_bevel(x)]:
            P = np.asarray(strip["point"], dtype=float)
            w = float(strip["width_mm"])
            best = None
            for rec in cut_records:
                rel = P - base_origin
                gap = _outline_gap(rec["det"], (float(rel @ u), float(rel @ v)))
                if gap > 1.2 * w + 0.4:
                    continue
                for plane_id, origin, outward in planes:
                    h = float((P - origin) @ outward)          # > 0: outside the material
                    if -(1.6 * w + 0.8) <= h <= 0.3 and (best is None or gap < best[0]):
                        best = (gap, rec, plane_id)
            if best is not None:
                groups.setdefault((best[1]["id"], best[2]), []).append(strip)
        for (pid, plane_id), members in groups.items():
            rec = next(r for r in cut_records if r["id"] == pid)
            area = sum(float(x.get("area_mm2") or 0.0) for x in members)
            angles = [float((x.get("angles_deg") or [45.0, 45.0])[0]) for x in members]
            if len(members) < 2 and area < 15.0:
                chamfer_notes.append(f"{pid}: one chamfer strip of {area:.1f} mm2 is not evidence "
                                     "of a chamfer — not modelled")
                continue
            consumed_strips.extend(members)
            if max(angles) - min(angles) > 12.0 or not 38.0 <= sum(angles) / len(angles) <= 52.0:
                chamfer_notes.append(f"{pid}: chamfer strips at {min(angles):.1f}..{max(angles):.1f} deg "
                                     "— not a 45 deg chamfer, not modelled")
                continue

            def _at(depth, _rec=rec, _plane=plane_id):
                return _cut_offset(_rec, depth if _plane == "frame_base" else float(total_h) - depth)

            depth, off = 0.4, _at(0.4)
            if off is None or off < 0.03:
                depth, off = 0.15, _at(0.15)
            if off is None or off < 0.02:
                chamfer_notes.append(f"{pid}: chamfer strips on the {plane_id} face, but the "
                                     "sections there show no grown outline — not modelled")
                continue
            leg = off + depth                           # 45 deg: the in-plane growth equals the depth
            params[f"ch_{pid}"] = {
                "value": round(leg, 3),
                "source": _source(f"chamfer leg: the cut's outline is {off:.2f} mm larger per side "
                                  f"{depth:.2f} mm inside the {plane_id} face (45 deg from the survey's "
                                  f"{len(members)} chamfer strip(s))")}
            features.append({"id": f"chamfer_{pid}", "op": "chamfer", "size": f"ch_{pid}",
                             "edges": f"edges_of_feature:{pid}@{plane_id}"})
            feature_chamfers.append({"cut": pid, "face": plane_id, "leg_mm": round(leg, 3),
                                     "strips": len(members), "strip_area_mm2": round(area, 1)})

    # ---- dressings (P1.1: multiple fillet / chamfer groups, each mapped to the
    # face its evidence describes) ----
    # Perimeter fillet radii from a VERTICAL section through the plate (G7): the
    # profile's corner ARCS at the far face and at the base face are the measured
    # radii of the two perimeter families (a tangent fillet merges into its planes
    # under any dihedral threshold, so the survey alone cannot isolate it).
    # Chamfers come from the survey's dressing records, classified by the strip's
    # own fitted normal and height into the far / base face group. Vertical-corner
    # dressings are deliberately NOT emitted as ops: a full-height corner round or
    # chamfer is already expressed by the base sketch's outline arcs / segments,
    # and a rule-based op on top of that would round the corners twice.
    # The edge rules are BODY-LOCAL, and the pad extrudes along the sketch
    # normal, so the local top face is ALWAYS the frame's FAR face — whatever
    # the world orientation. (Measured on the filleted bracket: a downward
    # frame anchored at the world-top plane made a world-Z-dependent mapping
    # send the top fillets to the world-BOTTOM edges — the built model came
    # out as the vertical mirror of the scan.)
    far_rule = "top_outer"
    base_rule = "bottom_outer"
    # the PartDesign edge rules are defined on the world Z axis: a frame that
    # extrudes sideways (the dominant pair was a wall's faces) must not emit
    # dressings against rules that describe different physical edges
    rules_valid = abs(float(n[2])) > math.cos(math.radians(30.0))
    sec_far, sec_base = [], []
    if mesh is not None and outline is not None:
        try:
            # the base centroid is already in-plane centred: nudge only along the
            # normal so the vertical plane cuts the middle of the plate (not an edge)
            v_origin = base_origin + 0.5 * total_h * n
            v_loops, _v_opens = _section.slice_loops(mesh, v_origin, u, u_dir=n)
            if v_loops:
                segs = _section.fit_loop(v_loops[0])
                top = max(p[0] for p in v_loops[0])
                bot = min(p[0] for p in v_loops[0])
                for seg in segs or []:
                    if seg.get("kind") != "arc":
                        continue
                    fit = seg.get("fit") if isinstance(seg.get("fit"), dict) else {}
                    center = fit.get("center")
                    if center is None:
                        continue
                    r = float(fit.get("radius") or 0.0)
                    if r <= 0.0 or r > 0.6 * total_h:
                        continue
                    cx = float(center[0])
                    if abs((cx + r) - top) <= max(0.3 * r, 0.05):
                        sec_far.append(r)
                    elif abs((cx - r) - bot) <= max(0.3 * r, 0.05):
                        sec_base.append(r)
        except Exception:  # noqa: BLE001 - dressings must never break the route
            sec_far, sec_base = [], []
    recs = survey.get("dressings") or []
    fillet_recs = [d for d in recs if d.get("kind") == "fillet" and d.get("axis") is not None
                   and not _on_bevel(d)]
    chamfer_recs = [d for d in recs if d.get("kind") == "chamfer" and d.get("normal") is not None
                    and not _on_bevel(d)]
    cos60 = math.cos(math.radians(60.0))

    def _height(d):
        return float(np.dot(np.asarray(d["point"], dtype=float) - base_origin, n))

    # a PERIMETER dressing strip faces the plate normal (fillet axis in-plane /
    # chamfer normal tilted out of it); vertical-corner records stay informational
    perim_f = [d for d in fillet_recs
               if abs(float(np.asarray(d["axis"], dtype=float) @ n)) <= cos60]
    perim_c = [d for d in chamfer_recs
               if abs(float(np.asarray(d["normal"], dtype=float) @ n)) > cos60
               and d not in consumed_strips]          # a cut's own chamfer is built above
    perim_f_far = [d for d in perim_f if _height(d) > 0.5 * total_h]
    perim_f_base = [d for d in perim_f if d not in perim_f_far]
    perim_c_far = [d for d in perim_c if _height(d) > 0.5 * total_h]
    perim_c_base = [d for d in perim_c if d not in perim_c_far]
    # the section's direct arc measurement supersedes survey strips on that face
    if sec_far:
        perim_f_far = []
    if sec_base:
        perim_f_base = []

    dress_ops = []

    def _group(values, spread):
        return (bool(values) and len(values) >= 2
                and max(values) - min(values) <= spread * max(values))

    for radii, rule, src in (
            (sec_far or [d["radius_mm"] for d in perim_f_far], far_rule,
             "vertical-section far-face corner arcs (G7, measured fillet radii)"
             if sec_far else "perimeter fillet cylinder fits (survey dressing records)"),
            (sec_base or [d["radius_mm"] for d in perim_f_base], base_rule,
             "vertical-section base-face corner arcs (G7, measured fillet radii)"
             if sec_base else "perimeter fillet cylinder fits (survey dressing records)")):
        if not rules_valid or not _group(radii, 0.10):
            continue
        pid, fid = _RULE_IDS[rule][0], _RULE_IDS[rule][1]
        params[pid] = {"value": round(float(np.mean(radii)), 3), "source": _source(src)}
        op = {"id": fid, "op": "fillet", "size": pid, "edges": rule}
        features.append(op)
        dress_ops.append(op)
    fillet_rules = {op["edges"] for op in dress_ops}
    for crecs, rule in ((perim_c_far, far_rule), (perim_c_base, base_rule)):
        widths = [d["width_mm"] for d in crecs]
        if not rules_valid or rule in fillet_rules or not _group(widths, 0.15):
            continue                                   # fillet evidence wins the face
        cpid, cfid = _RULE_IDS[rule][2], _RULE_IDS[rule][3]
        params[cpid] = {"value": round(float(np.mean(widths)), 3),
                        "source": _source("chamfer strip width (G7, sharp junctions "
                                          "to both neighbours)")}
        # P1.1b: the strip WIDTH is the measurement, but FreeCAD's chamfer cuts
        # a DISTANCE — for a 45 deg chamfer the strip is d*sqrt(2) wide, so
        # binding the width directly overcuts by ~41 %. Derive the cut
        # distances from the measured width and junction angles.
        d1s, d2s = [], []
        for d in crecs:
            a1 = math.radians(float((d.get("angles_deg") or [45.0, 45.0])[0]))
            d1s.append(d["width_mm"] * math.cos(a1))
            d2s.append(d["width_mm"] * math.sin(a1))
        d1, d2 = float(np.mean(d1s)), float(np.mean(d2s))
        dpid = cpid.replace("chamfer_w", "chamfer_d")
        if abs(d1 - d2) > 0.15 * max(d1, d2, 1e-9):
            params[dpid] = {"value": round(d1, 3),
                            "source": _source("chamfer cut distance (derived: strip "
                                              "width x junction angle)")}
            params[f"{dpid}2"] = {"value": round(d2, 3),
                                  "source": _source("chamfer second cut distance "
                                                    "(derived: strip width x "
                                                    "junction angle)")}
            op = {"id": cfid, "op": "chamfer", "size": dpid, "size2": f"{dpid}2",
                  "edges": rule}
        else:
            params[dpid] = {"value": round((d1 + d2) / 2.0, 3),
                            "source": _source("chamfer cut distance (derived: strip "
                                              "width / sqrt(2) at 45 deg junctions)")}
            op = {"id": cfid, "op": "chamfer", "size": dpid, "edges": rule}
        features.append(op)
        dress_ops.append(op)
        consumed_strips.extend(crecs)          # built: these faces are modelled, as chamfers
    fillet_evidence = sec_far + sec_base + [d["radius_mm"] for d in fillet_recs]
    chamfer_evidence = [d["width_mm"] for d in chamfer_recs]
    plan = {
        "schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
        "units": "mm", "target": "freecad", "parameters": params, "features": features,
        "notes": [f"route prismatic_extrusion; {pad_count} pad level(s) from section "
                  f"outlines; {len(holes)} holes from cylinder fits"
                  + (f"; {pocket_count} pocket(s) from interior section loops"
                     if pocket_count else "")
                  + (f"; {len(reopened)} blind-recognised bore(s) reopened as through by "
                     "measured sections at the far face" if reopened else "")
                  + f"; recognition coverage {survey['coverage']}"],
    }
    meta = {"route": "prismatic_extrusion", "holes": len(holes), "pads": pad_count}
    if reopened:
        # never silent about a correction of the recogniser's own classification
        meta["reopened_bores"] = [
            {"hole": h.get("feature_id"), "blind_depth_mm": h["reopened"]["blind_depth"],
             "far_opening": h["reopened"]["far_opening"],
             "far_half_extent_mm": h["reopened"]["far_half_extent_mm"]}
            for h, *_rest in reopened]
    if recess_meta:
        meta["recesses"] = recess_meta
    if feature_chamfers:
        meta["feature_chamfers"] = feature_chamfers
    if chamfer_notes:
        meta["chamfer_notes"] = chamfer_notes
    # ---- INCLINED PLANAR WALLS (edge bevels). A tilted face that runs between two perpendicular faces
    # of the part is one native feature, measured from its facets (recon.inclined): a drafted pocket, or
    # the end triangle pocketed / padded along the wall. Whatever does not fit that family is reported
    # with the reason. Nothing here trusts a nominal value: every length is the scan's.
    edge_bevels, bevel_points = [], []
    found, rejects = edge_bevels_found, edge_bevel_rejects
    for k, bev in enumerate(found, 1):
        new_params, new_feats = _inclined.bevel_features(bev, k, _source)
        params.update(new_params)
        features.extend(new_feats)
        bevel_points.extend(bev["regions"])
        edge_bevels.append({
            "angle_deg": round(bev["angle_deg"], 2),
            "base_mm": round(bev["base"], 3),           # hinge corner to the host edge, along the wall
            "rise_mm": round(bev["rise"], 3),            # host edge to the far corner, along the plate face
            "end_faces": "measured planes (the scan's facets across each end edge)",
            "hinge_length_mm": round(bev["hinge_len"], 3),
            "face_area_mm2": round(bev["face_area_mm2"], 1),
            "plane_normal": [round(float(x), 4) for x in bev["plane"]["normal"]],
            "plane_point": [round(float(x), 3) for x in bev["plane"]["point"]],
            "depth_mm": round(bev["depth"], 3),            # from the wall to the plate face
            "feature": f"bevel{k}",
            "corner_side": bev["side"],                # void: the wedge is cut away; material: it is added
            "op": {"draft": "pocket with a taper angle (the cut narrows with depth)",
                   "pocket": "pocket of the measured end triangle, along the wall"}[bev["kind"]],})
    bevel_notes = [{"area_mm2": r.get("area_mm2"), "reason": r.get("reason"), "point": r.get("point")}
                   for r in rejects if not _dressing_covers(r.get("point"))]
    if edge_bevels:
        meta["edge_bevels"] = edge_bevels
    if outline_remeasured:
        meta["outline_remeasured"] = outline_remeasured      # sections clear of the inclined walls
    if bevel_notes:
        meta["bevel_notes"] = bevel_notes
    # Never silent about a face the route cannot build: a planar region TILTED between the plate
    # faces (an inclined wall, a large bevel) is neither a prismatic outline, nor a hole, nor a
    # dressing the rules can place — it is reported with its measured plane. (Measured on a real
    # scan: a 15 deg inclined bottom wall of 756 mm2 — the last 1.5 mm of deviation there, until
    # edge bevels were modelled.)
    tilted = []
    for r in survey.get("regions") or []:
        if r.get("type") != "plane" or r.get("normal") is None or r.get("point") is None:
            continue
        area = float(r.get("area_mm2") or 0.0)
        if area < 25.0:
            continue
        rn = np.asarray(r["normal"], dtype=float)
        # how far the face is from a wall PERPENDICULAR to the plate faces (0 deg) or from a
        # plate face itself (90 deg): only what lies between is neither
        tilt = math.degrees(math.asin(min(1.0, abs(float(rn @ n)))))
        if not 10.0 < tilt < 80.0:
            continue
        if any(float(np.linalg.norm(np.asarray(r["point"], dtype=float) - np.asarray(x["point"], dtype=float))) <= 3.0
               for x in consumed_strips):
            continue                     # the 45 deg face of a cut's chamfer, built above
        entry = {"area_mm2": round(area, 1), "tilt_from_perpendicular_wall_deg": round(tilt, 1),
                 "normal": [round(float(c), 4) for c in rn],
                 "point": [round(float(c), 3) for c in r["point"]]}
        if any(float(np.linalg.norm(np.asarray(r["point"], dtype=float) - np.asarray(x, dtype=float))) <= 1.0
               for x in bevel_points):
            continue                     # an edge bevel, built above
        tilted.append(entry)
    if tilted:
        meta["unmodelled_tilted_faces"] = tilted
    if pattern_meta:
        meta["patterns"] = pattern_meta
    if boundary_open_pockets:
        meta["boundary_open_pockets"] = boundary_open_pockets
    if unmodelled_bosses:
        meta["unmodelled_bosses"] = unmodelled_bosses
    if pad_order_note is not None:
        meta["pad_order"] = pad_order_note          # a section in several pieces: pads in touching order
    if pocket_count:
        meta["pockets"] = pocket_count
    if unmodelled_cutouts:
        # never silent: an interior section loop the section module could not fit is a
        # measured cut-out the plan does not represent
        meta["unmodelled_cutouts"] = unmodelled_cutouts
    if skipped_bands:
        meta["skipped_bands"] = skipped_bands
    if fillet_evidence:
        meta["fillets"] = len(fillet_evidence)
    if chamfer_evidence:
        meta["chamfers"] = len(chamfer_evidence)
    if dress_ops:
        meta["dressings"] = [op["id"] for op in dress_ops]
    if outline is not None and outline.get("shape") == "rectangle":
        meta["outline"] = "section"
    elif outline is not None and outline.get("shape") == "profile":
        meta["outline"] = f"section profile ({len(outline['segments'])} segments)"
    elif outline is not None and outline.get("shape") == "circle":
        meta["outline"] = "section circle"
    else:
        meta["outline"] = "bbox (approximation)"
    # every piece of the section is material (the second wall of a channel open at its ends was left out
    # here: the scan then read as holding "extra geometry" that the plan had in fact built)
    band_volume = sum(((float(b["area"]) + sum(_loop_area(ex["loop"]) for ex in b.get("extra") or []))
                      * (b["hi"] - b["lo"])) for b in bands if b.get("area"))
    expected = (band_volume if band_volume > 0
                else extent_u * extent_v * total_h) * (1 + EXTRA_VOLUME_TOLERANCE)
    measured = diag.get("volume_mm3")
    if measured is not None and measured > expected:
        meta["extra_geometry"] = (
            f"the scan holds {measured:.1f} mm3 against {expected:.0f} mm3 for the recognized "
            "base plate: bosses or walls beyond the base plate are NOT reconstructed in v1")
    return plan, meta


def _plan_rotational(survey, diag, mesh, plane_tol_gate=0.05):
    """R-4: the rotational route — the revolution profile built from RECOGNIZED
    evidence (no slicing): coaxial full-turn cylinders give measured radii over axial
    intervals, planes perpendicular to the axis give the ends, and the outer-radius
    staircase r(x) becomes the sketch profile of a full-turn PartDesign Revolution.
    An axial-plane section is unusable here by construction: it passes through the end
    disc centres (the axis), whose degenerate vertex crossings mis-chain the loop."""
    dom = sorted((r for r in survey["regions"] if r["type"] == "cylinder"
                  and r.get("turn_deg", 0) >= 300),
                 key=lambda r: -r["area_mm2"])
    if dom:
        a = np.asarray(dom[0]["axis"], dtype=float)
        a = a / np.linalg.norm(a)
        origin = np.asarray(dom[0]["point"], dtype=float)
        end_planes = sorted(
            (r for r in survey["regions"] if r["type"] == "plane"
             and abs(float(np.asarray(r["normal"], dtype=float) @ a))
             > math.cos(math.radians(10.0))),
            key=lambda r: -r["area_mm2"])
    else:
        planes = sorted((r for r in survey["regions"] if r["type"] == "plane"),
                        key=lambda r: -r["area_mm2"])
        if not planes:
            return None, {"reason": "no full-turn cylinder and no plane to anchor "
                                    "the axis"}
        a = np.asarray(planes[0]["normal"], dtype=float)
        a = a / np.linalg.norm(a)
        origin = np.asarray(planes[0]["point"], dtype=float)
        end_planes = planes[:1]
    # H2: CANONICAL frame — the axis runs from the largest end plane (the base,
    # origin) INTO the material, so axial coordinates are unambiguous (0 at the base,
    # growing toward the far end). Without this the fit's axis sign/point placement
    # flips per mesh and "beyond the wall" picks the wrong side.
    if end_planes:
        base = end_planes[0]
        origin = np.asarray(base["point"], dtype=float)
        nrm = np.asarray(base["normal"], dtype=float)
        if float(nrm @ a) < 0:
            a = -a
        _pa = np.array([[q.x, q.y, q.z] for q in mesh.Topology[0]], dtype=float)
        if float(((_pa - origin) @ a).mean()) < 0:
            a = -a
    axial = lambda p: float((np.asarray(p, dtype=float) - origin) @ a)

    def in_own_frame(r):
        """(lo, hi, radius) of a region, expressed in the anchor axis frame. The survey's
        axial_mid is the region's axial extent MIDPOINT measured from the world origin's
        plane (recognize: the midpoint of P @ axis), so the world midpoint is the fit's
        point walked to that axial coordinate — and the anchor-frame midpoint follows
        from ``axial()`` itself. (Negating the raw value, as before, only worked for
        parts anchored at the world origin: an offset part's bands landed at -mid and
        the profile grew by the offset.)"""
        r_axis = np.asarray(r["axis"], dtype=float)
        r_pt = np.asarray(r["point"], dtype=float)
        raw = r.get("axial_mid")
        mid = (axial(r_pt + (float(raw) - float(r_pt @ r_axis)) * r_axis)
               if raw is not None else axial(r_pt))
        half = float(r.get("axial_span", 0.0)) / 2.0
        return mid - half, mid + half, float(r["radius"])

    bands = [in_own_frame(r) for r in survey["regions"]
             if r["type"] == "cylinder" and r.get("turn_deg", 0) >= 300
             and abs(float(np.asarray(r["axis"], dtype=float) @ a)) > math.cos(math.radians(10.0))]
    ends = [axial(r["point"]) for r in survey["regions"]
            if r["type"] == "plane"
            and abs(float(np.asarray(r["normal"], dtype=float) @ a)) > math.cos(math.radians(10.0))]
    if not bands:
        return None, {"reason": "no coaxial full-turn cylinders to build a profile"}
    lo_all = min([b[0] for b in bands] + ends) if (bands or ends) else 0.0
    hi_all = max([b[1] for b in bands] + ends)
    length = hi_all - lo_all
    if length <= 0:
        return None, {"reason": "degenerate axial extent"}
    bands = [(max(lo, lo_all), min(hi, hi_all), r) for lo, hi, r in bands
             if min(hi, hi_all) - max(lo, lo_all) > 0.01 * length]

    def radius_at(x):
        covering = [r for lo, hi, r in bands if lo - 1e-9 <= x <= hi + 1e-9]
        if covering:
            return max(covering)
        # a gap means no full-turn cylinder was recognized there (a dome's cap top):
        # borrow the NEAREST band's radius — the profile stays solid, the limitation
        # is recorded in the route notes
        dist, best = None, 0.0
        for lo, hi, r in bands:
            d = max(lo - x, 0.0, x - hi)
            if dist is None or d < dist:
                dist, best = d, r
        return best

    # H2 (dome caps): when a SPHERE region's fitted centre lies on the axis, its
    # circle IS the dome's meridian — emit a genuine Sketcher ARC instead of the
    # staircase (which overfills the cap and honestly fails verification). The arc
    # runs from the wall-radius intersection to the apex; everything below stays the
    # measured wall staircase. Residuals are recorded; a sphere that is off-axis or
    # unfitted keeps the honest staircase.
    dome = None
    spheres = sorted((r for r in survey["regions"] if r["type"] == "sphere"),
                     key=lambda r: -r["area_mm2"])
    for sph in spheres:
        R = float(sph["radius"])
        ctr = np.asarray(sph["center"], dtype=float)
        c_ax = float((ctr - origin) @ a)
        lateral = float(np.linalg.norm((ctr - origin) - c_ax * a))
        if lateral <= max(0.05 * R, 0.5):
            wall_r = max((r for _, _, r in bands), default=0.0)
            if wall_r <= R + 1e-9 and R > 0:
                inner = R * R - wall_r * wall_r
                off = math.sqrt(max(inner, 0.0))
                # the wall sits on the low-x side of the part (lo_all end) when the
                # bands' mean is below the sphere centre — the apex points away
                mean_x = sum((lo + hi) / 2.0 for lo, hi, _ in bands) / max(len(bands), 1)
                direction = 1.0 if mean_x <= c_ax else -1.0
                x_t = c_ax - direction * off
                apex = c_ax + direction * R
                if min(x_t, apex) >= lo_all - 1e-6 and max(x_t, apex) <= hi_all + 1e-6                         and abs(x_t - lo_all) < 0.999 * length:
                    dome = {"R": R, "c_ax": c_ax, "x_t": x_t, "apex": apex,
                            "wall_r": wall_r, "rms": sph.get("rms_mm"),
                            "direction": direction}
                    break
    if dome is None and bands:
        # H2: no sphere REGION survived segmentation (the cap fragments into small
        # cylinders at fine tessellation) — fit a sphere DIRECTLY to the measured
        # cap vertices (axially beyond the wall, radially inside the wall + margin),
        # accepted only through the rms gate; anything else keeps the honest staircase
        from . import fit as _fitmod

        # the WALL band is the LARGEST-AREA band (cap rings also reach full turn but
        # are thin — picking by extent would swallow the cap into the "wall")
        wall_band = max(bands, key=lambda b: b[1] - b[0])
        x_wall_hi = wall_band[1]
        P_all = np.array([[q.x, q.y, q.z] for q in mesh.Topology[0]], dtype=float)
        rel = P_all - origin
        axial = rel @ a
        radial = np.linalg.norm(rel - np.outer(axial, a), axis=1)
        wall_r0 = wall_band[2]
        cap = (axial > x_wall_hi - 0.05 * length) & (radial <= wall_r0 * 1.05)
        if int(cap.sum()) >= 12:
            sph = _fitmod.fit_sphere(P_all[cap])
            if sph is not None and sph["rms"] <= max(0.05, 4.0 * plane_tol_gate):
                R = float(sph["radius"])
                ctr = np.asarray(sph["center"], dtype=float)
                c_ax = float((ctr - origin) @ a)
                lateral = float(np.linalg.norm((ctr - origin) - c_ax * a))
                if lateral <= max(0.05 * R, 0.5) and wall_r0 <= R + 1e-9:
                    off = math.sqrt(max(R * R - wall_r0 * wall_r0, 0.0))
                    direction = 1.0                      # canonical frame: base at 0
                    x_t = c_ax - off
                    apex = c_ax + direction * R
                    if min(x_t, apex) >= lo_all - 1e-6 and                             max(x_t, apex) <= hi_all + max(1e-6, 0.2 * R) and                             abs(x_t - lo_all) < 0.999 * length:
                        dome = {"R": R, "c_ax": c_ax, "x_t": x_t, "apex": apex,
                                "wall_r": wall_r0, "rms": round(sph["rms"], 5),
                                "direction": direction,
                                "basis": "direct sphere fit on the measured cap "
                                         "vertices (rms-gated)"}

    if dome is not None:
        hi_all = max(hi_all, dome["apex"])            # the dome reaches the apex
        length = hi_all - lo_all

    # P8 (feature-level correction): a measured end-plane axial position is a HARD
    # break — the step annulus of a shaft sits exactly where its plane was measured,
    # not where a wall band's edge happens to bleed across it (up to a facet of
    # misplacement, uniformly off across the whole annulus). A plane that is not a
    # step changes nothing: the radius is continuous across it and the corner dedup
    # below drops the no-op point.
    breaks = sorted({lo_all, hi_all, *ends,
                     *[b[0] for b in bands], *[b[1] for b in bands]})
    pts = [[lo_all, 0.0]]
    for i, x in enumerate(breaks[:-1]):
        r = radius_at((x + breaks[i + 1]) / 2.0)
        if r <= 0:
            continue
        if abs(pts[-1][1] - r) > 1e-6:
            pts.append([x, pts[-1][1]])
        pts.append([x, r])
        pts.append([breaks[i + 1], r])
    pts.append([hi_all, 0.0])
    pts = [p for i, p in enumerate(pts) if i == 0 or
           abs(p[0] - pts[i - 1][0]) > 1e-6 or abs(p[1] - pts[i - 1][1]) > 1e-6]
    if len(pts) < 4:
        return None, {"reason": "the profile staircase degenerated"}

    # sketch plane: contains the axis (x_dir = a), origin on the axis at the start.
    # The plan's revolution axis is a WORLD line (frame axis or a direction through
    # the frame origin): when the fitted axis lies within 1 deg of a frame axis, snap
    # to it (the residual is recorded) so the axis and the sketch's H axis coincide
    # exactly — a free choice, the staircase profile comes from evidence, not from
    # the plane position.
    # the frame snap names a world axis ONLY when the measured axis already runs along
    # it — positive direction, on the line to within 0.05 mm (a standing shaft). Any
    # other part keeps its MEASURED axis: an axis parallel but OFFSET (a boss at
    # (35, 22.5)) would otherwise silently revolve about the world line instead of where
    # the scan shows it, and the old direction normalization flipped `a` AFTER the axial
    # measurements — inverting the profile for top-based parts (material below the base
    # plane). The explicit spec carries the measured axis POINT, so the builder revolves
    # the true line; the deviation rows remain the check that it did.
    _origin = np.asarray(origin, dtype=float)
    _perp = float(np.linalg.norm(_origin - float(_origin @ a) * a))
    frame = None
    for name, vec in (("z", np.array([0.0, 0.0, 1.0])),
                      ("x", np.array([1.0, 0.0, 0.0])),
                      ("y", np.array([0.0, 1.0, 0.0]))):
        if float(a @ vec) > math.cos(math.radians(1.0)):
            if _perp <= 0.05:
                frame, a = (name, vec)   # a already runs with the world line
            break
    axis_spec = ({"frame_axis": frame} if frame
                 else {"direction": a.tolist(), "point": _origin.tolist()})
    ref = np.array([1.0, 0.0, 0.0])
    if abs(float(a @ ref)) > 0.9:
        ref = np.array([0.0, 1.0, 0.0])
    m = np.cross(a, ref)
    m = m / np.linalg.norm(m)
    if frame:
        sketch_origin = float(origin @ a) * a          # on the world frame-axis line
    else:
        sketch_origin = origin + float(lo_all) * a
    # ---- Phase D: every staircase step is a named sheet dimension ----
    # Interval i runs from x_i to x_{i+1} (axial, relative to the profile origin
    # lo_all) at radius r_i. Each interval carries rev_d{i} (its measured
    # DIAMETER) and rev_len{i} (its measured axial LENGTH); the vertex positions
    # are DERIVED (rev_x{k} chains the lengths, rev_r{k} = the diameter / 2), so
    # a diameter edit moves exactly its own step and a length edit moves the
    # steps after it. The profile's segment coordinates REFERENCE the parameters
    # — the sketch's per-segment DistanceX/Y constraints bind to the sheet
    # through them (the constraint pass turns string coordinates into
    # Parameters.<alias> expressions). A level that never runs (a stepped wall
    # under a dome) contributes no geometry and no parameter.
    def _staircase(corners):
        """(step_params, segs, spans): the parametrized staircase. ``spans`` are
        the surviving intervals (x_start, x_end, radius) — the caller needs the
        last one for the dome transition."""
        rel = [(float(p[0]) - lo_all, float(p[1])) for p in corners]
        # the level changes: (x, r) where a radius level starts
        changes = []
        cur = None
        for x, r in rel:
            if cur is None or abs(r - cur) > 1e-9:
                changes.append((x, r))
                cur = r
        # interval i: the level changes[i + 1], running to changes[i + 2].x (the
        # next change — a step or the drop to the axis); changes[0] is the axis
        # pseudo-level at the profile origin
        spans = []
        for i in range(1, len(changes)):
            x, r = changes[i]
            x_end = changes[i + 1][0] if i + 1 < len(changes) else x
            if r > 1e-9 and x_end - x > 1e-6:
                spans.append((x, x_end, r))
        step_params, segs = {}, []
        for i, (x, x_end, r) in enumerate(spans):
            step_params[f"rev_d{i}"] = {
                "value": round(2.0 * r, 3),
                "source": _source(f"coaxial cylinder fit, step {i + 1} "
                                  f"(radius {r:.3f} mm)")}
            step_params[f"rev_len{i}"] = {
                "value": round(x_end - x, 3),
                "source": _source(f"step {i + 1} axial extent, the fitted band and "
                                  f"end planes")}
            step_params[f"rev_r{i}"] = {"expr": f"rev_d{i} / 2"}
            step_params[f"rev_x{i + 1}"] = (
                {"expr": "rev_len0"} if i == 0 else
                {"expr": f"rev_x{i} + rev_len{i}"})
            if i == 0:
                segs.insert(0, {"type": "line", "to": [0.0, "rev_r0"]})  # the rise
            else:
                segs.append({"type": "line", "to": [f"rev_x{i}", f"rev_r{i}"]})  # the step
            segs.append({"type": "line", "to": [f"rev_x{i + 1}", f"rev_r{i}"]})  # the run
        return step_params, segs, spans

    if dome is not None:
        x_t, apex = dome["x_t"], dome["apex"]
        # keep ONLY the wall-side staircase (axial <= x_t) — the old tail descending
        # to the axis at the pre-dome end must go; the arc replaces it
        wall_pts = [[float(p[0]), float(p[1])] for p in pts if p[0] <= x_t + 1e-9]
        if not wall_pts or wall_pts[-1][1] <= 0.0:
            return None, {"reason": "the dome profile's wall side degenerated"}
        if wall_pts[-1][0] < x_t - 1e-6:
            wall_pts.append([x_t, wall_pts[-1][1]])
        if abs(wall_pts[-1][1] - dome["wall_r"]) > 1e-6:
            wall_pts.append([x_t, dome["wall_r"]])
        # a sentinel drop to the axis closes the trailing wall step; no drop
        # segment is emitted (the arc takes over at the transition)
        wall_pts.append([x_t, 0.0])
        step_params, segs, spans = _staircase(wall_pts)
        # a stepped wall under the dome (rare): the jump to the dome's wall radius
        # is a measured literal — that level never ran, no step parameter exists
        if spans and abs(spans[-1][2] - dome["wall_r"]) > 1e-6:
            segs.append({"type": "line",
                         "to": [round(x_t - lo_all, 4), round(dome["wall_r"], 4)]})
        # the meridian arc: centre on the axis at c_ax, radius R, from the wall
        # point to the apex (ccw chosen so the arc bulges outward, +y); its
        # radius is expression-bound to rev_dome_r
        c2 = [round(dome["c_ax"] - lo_all, 4), 0.0]
        segs.append({"type": "arc",
                     "to": [round(apex - lo_all, 4), 0.0],
                     "center": c2, "ccw": dome["direction"] < 0,
                     "radius": "rev_dome_r"})
        segs.append({"type": "line", "to": [0.0, 0.0]})   # close along the axis
        step_params["rev_dome_r"] = {
            "value": round(dome["R"], 3),
            "source": _source("the dome's fitted sphere radius (on-axis centre, "
                              "rms-gated)")}
        meta_dome = {"dome": {"radius_mm": round(dome["R"], 4),
                              "sphere_rms_mm": dome["rms"],
                              "wall_radius_mm": round(dome["wall_r"], 4),
                              "note": "meridian arc from the fitted sphere (centre on "
                                      "the axis) — measured curved profile, not a "
                                      "staircase"}}
    else:
        meta_dome = None
        step_params, segs, _spans = _staircase(pts)
        segs.append({"type": "line", "to": [f"rev_x{len(_spans)}", 0.0]})  # the drop
        segs.append({"type": "line", "to": [0.0, 0.0]})   # close along the axis
    if not step_params:
        return None, {"reason": "the profile staircase degenerated (no measured steps)"}
    params = {"full_ang": {"value": 360.0,
                           "source": _source("full-turn revolution (measured wall "
                                             "turn coverage >= 300 deg)")},
              **step_params}
    plan = {
        "schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
        "units": "mm", "target": "freecad", "parameters": params,
        "frame": {"axes": {"z": {"direction": [0.0, 0.0, 1.0],
                                 "point": [0.0, 0.0, 0.0]}}},
        "features": [
            {"id": "rev_sk", "op": "sketch",
             "plane": {"normal": m.tolist(), "origin": sketch_origin.tolist(),
                       "x_dir": a.tolist()},
             "profile": {"shape": "profile", "start": [0.0, 0.0],
                         "segments": segs}},
            {"id": "rev", "op": "revolution", "sketch": "rev_sk",
             "angle": "full_ang", "axis": axis_spec},
        ],
        "notes": [f"route rotational_revolution; profile staircase from {len(bands)} "
                  f"coaxial cylinder fits + end planes; coverage {survey['coverage']}; "
                  f"every step's diameter and axial length are sheet parameters "
                  f"(rev_d*, rev_len*), the vertex positions derived from them"],
    }
    n_steps = sum(1 for k in params if k.startswith("rev_d") and k[5:].isdigit())
    meta = {"route": "rotational_revolution",
            "parametric_steps": n_steps,
            "outline": (f"wall staircase + dome arc (R={dome['R']:.3f})"
                        if dome else f"cylinder staircase ({len(bands)} bands)")}
    if meta_dome:
        meta.update(meta_dome)
    if frame:
        residual = math.degrees(math.acos(min(1.0, max(-1.0, float(
            np.asarray(dom[0]["axis"], dtype=float) @ a if dom else 1.0)))))
        meta["axis_snapped_to"] = f"frame {frame} (fitted axis within {residual:.4f} deg)"
    # H3 (cross-holes): transverse full-turn cylinder walls (axis ~perpendicular to
    # the rotation axis) drilled as native PartDesign Holes on the revolution — every
    # dimension from the cylinder fit; through/blind decided against the recognized
    # body radius; coaxial duplicates collapse; partial walls (< 300 deg turn) never
    # drill. Anything not evidenced is reported, never invented.
    cross_feats, seen_axes = [], []
    for r in survey["regions"]:
        if r["type"] != "cylinder" or r.get("turn_deg", 0) < 300:
            continue
        n_hat = np.asarray(r["axis"], dtype=float)
        n_hat = n_hat / np.linalg.norm(n_hat)
        if abs(float(n_hat @ a)) > math.cos(math.radians(30.0)):
            continue                              # axial (a step), not transverse
        if not (2.0 <= 2.0 * r["radius"] <= 20.0):
            continue
        # the wall must PENETRATE the body as a MINOR BORE: a dome-cap fragment
        # fitted as a wide near-tangent "cylinder" (radius ~ the body) lies against
        # the surface and cuts nothing — a real cross-hole is well inside both
        p_mid = np.asarray(r["point"], dtype=float)
        d_mid = p_mid - origin - float((p_mid - origin) @ a) * a
        body_here = max(radius_at(float((p_mid - origin) @ a)) if bands else 0.0, 1e-9)
        if float(np.linalg.norm(d_mid)) + 0.5 * r["radius"] >= body_here:
            continue
        if r["radius"] > 0.6 * body_here:
            continue
        p0 = np.asarray(r["point"], dtype=float)
        # distance of this hole's axis line from the rotation axis (through origin)
        d = p0 - origin - float((p0 - origin) @ a) * a
        lateral = float(np.linalg.norm(d))
        mid_a = float((p0 - origin) @ a)
        body_r = radius_at(mid_a) if bands else 0.0
        if body_r <= lateral + 1e-9 or body_r <= 0.0:
            continue                              # the wall does not reach the body
        surf_half = math.sqrt(max(body_r * body_r - lateral * lateral, 0.0))
        span = float(r.get("axial_span", 0.0))
        through = span >= 1.9 * surf_half
        # coaxial duplicates: same direction and line
        dup = False
        for prev_n, prev_p in seen_axes:
            if abs(float(prev_n @ n_hat)) > math.cos(math.radians(5.0)):
                delta = p0 - prev_p
                off = delta - float(delta @ n_hat) * n_hat
                if float(np.linalg.norm(off)) <= max(0.5, 0.2 * r["radius"]):
                    dup = True
                    break
        if dup:
            continue
        seen_axes.append((n_hat, p0))
        # entry: the +n end of the wall; the sketch normal points OUT of the material
        # (the Hole feature drills along -normal)
        entry = p0 + surf_half * n_hat
        i = len(cross_feats) + 1
        params[f"xhole_d{i}"] = {"value": round(2.0 * r["radius"], 3),
                                 "source": _source("cross-hole cylinder fit "
                                                   "(full-turn wall, least squares)")}
        feat = {"id": f"xhole_{i}", "op": "hole",
                "plane": {"normal": n_hat.tolist(),
                          "origin": [round(float(x), 4) for x in entry],
                          "x_dir": np.cross(n_hat, a).tolist()},
                "position": {"x": 0.0, "y": 0.0}, "diameter": f"xhole_d{i}"}
        if through:
            feat["through"] = True
        else:
            # blind depth is ENTRY-TO-FLOOR: the entry plane sits at p0 + surf_half * n (the
            # body surface on the drill axis), the recognized wall ends at p0 - span/2 * n, so
            # the drill must travel surf_half + span/2 to reach the floor. The old
            # span - surf_half drilled only a shallow scratch near the entry (H3c: 2 mm on a
            # 10 mm bore) — valid on lenient OCC builds, an invalid tangential boolean on
            # stricter ones (macOS CI).
            depth = max(surf_half + span / 2.0 + 0.01, 0.2 * r["radius"])   # +0.01 overshoot: macOS OCC isValid flags the exact-tangency boolean
            params[f"xhole_dp{i}"] = {"value": round(float(depth), 3),
                                      "source": _source("cross-hole wall extent "
                                                        "(blind, no far wall seen)")}
            feat["depth"] = f"xhole_dp{i}"
        cross_feats.append(feat)
    if cross_feats:
        plan["features"].extend(cross_feats)
        meta["cross_holes"] = len(cross_feats)
    return plan, meta


def _profile_start(outline):
    """The profile start point: the fitted loop's first point (the chain closes there)."""
    return outline.get("start") or [0.0, 0.0]


def _measured_mask(base, work, scan_report):
    """G6: build the measured-only deviation mask for the working mesh.

    Scan side: vertices of facets repair CREATED — from ``provenance.diff_mesh(base,
    work)``'s ``added_facets`` (complete and coordinate-keyed, so later renumbering cannot
    hide a fill; never the capped ledger key lists). Model side: the planar footprints of
    dropout-class loops from the G5 scan-quality report (surface the scan never measured —
    model samples there are excluded instead of warning as phantom "extra geometry").
    A mask that excludes nothing is still returned: the deviation row then reports zero
    exclusions honestly."""
    from . import provenance, quality as _quality

    scan_exclude = []
    regions = []
    try:
        if base is not work:
            added = set(provenance.diff_mesh(base, work).get("added_facets") or [])
            if added:
                keys = provenance.facet_keys(work)
                _, fac = _quality._pts_fac(work)
                exclude = set()
                for i, key in enumerate(keys):
                    if key in added:
                        exclude.update(int(v) for v in fac[i])
                scan_exclude = sorted(exclude)
        pts_w, _ = _quality._pts_fac(work)
        sigma = float((scan_report or {}).get("sigma_mm") or 0.0)
        for l in ((scan_report or {}).get("completeness") or {}).get("loops") or []:
            if l.get("kind") != "dropout":
                continue
            regions.append({"points": pts_w[np.asarray(l["ring"], dtype=int)],
                            "normal": np.asarray(l["normal"], dtype=float),
                            "tol_mm": float(l["planarity_rms_mm"]) + 2.0 * sigma})
    except Exception:  # noqa: BLE001 - the mask must never break the reconstruction
        return None
    return {"scan_exclude_indices": scan_exclude, "model_regions": regions,
            "note": "synthetic fill vertices and missing-region footprints excluded"
                    if (scan_exclude or regions) else ""}


_EXACT_MAX_IDS = ("exact_scan_to_model.max", "exact_model_to_scan.max")
_CORRECT_MIN_GAP = 0.10          # fit vs constructed must disagree beyond 10% (relative)
_CORRECT_ROUNDS = 1             # the replan gate (issue #57's loop runs when this is on)
_REPLAN_ROUNDS_MAX = 3          # issue #57: bounded multi-round replanning, keep-best
_REPLAN_BUDGET_S = 120.0        # the wall budget for the WHOLE replan loop


def corrections_from_regions(regions, survey, plan, *, warn_mm=0.3):
    """M1: parameter corrections from HIGH-confidence DIMENSION_ERROR attributions.

    Each correction sets the plan parameter to the FITTED value the attribution chain
    recorded (the ``r=<fit>`` of its recognized feature — the survey fit, never an invented
    number). Only complete evidence corrects: HIGH confidence, DIMENSION_ERROR (the chain
    proved the fitted and constructed values disagree), the fit present, and the gap beyond
    the nominal-snap tolerance (a G8-level snap is not a correction). One per parameter."""
    import re as _re

    ops = {f.get("id"): f for f in (plan or {}).get("features") or []}
    params = (plan or {}).get("parameters") or {}
    out, seen = [], set()
    for region in regions or []:
        if (region.get("attribution_confidence") != "HIGH"
                or region.get("deviation_type") != "DIMENSION_ERROR"):
            continue
        feature = ops.get(region.get("plan_operation_id")) or {}
        m = _re.search(r"r=([0-9.]+)", str(region.get("recognized_feature") or ""))
        if not m:
            continue
        fitted = float(m.group(1))
        if feature.get("op") == "hole":
            key, target = feature.get("diameter"), round(2.0 * fitted, 3)
            fits = [round(2.0 * float(h.get("radius") or -1.0), 3)
                    for h in (survey or {}).get("holes") or []]
        elif feature.get("op") in ("fillet", "chamfer"):
            key, target = feature.get("size"), round(fitted, 3)
            fits = [round(float(d.get("radius_mm") or -1.0), 3)
                    for d in ((survey or {}).get("dressings") or [])
                    if d.get("kind") in ("fillet", "chamfer")]
        else:
            continue
        # the fit must still exist in the survey (stale attributions never correct)
        if not any(abs(f - target) <= 1e-3 for f in fits):
            continue
        constructed = (params.get(key) or {}).get("value") if key else None
        if not isinstance(constructed, (int, float)):
            continue
        frm = float(constructed)
        if abs(frm - target) <= max(_CORRECT_MIN_GAP * max(frm, target), 2.0 * warn_mm):
            continue          # a snap-level difference: the nominal band already covers it
        if key in seen:
            continue
        seen.add(key)
        out.append({"parameter": key, "from": frm, "to": target,
                    "op": region.get("plan_operation_id"),
                    "evidence": (region.get("evidence") or [])[:1]})
    return out


def _build_model_shape(doc, report):
    """``(shape, label, body)`` of a build report: the single Body's shape, or the
    compound of every Body of a multi-part build (report['body'] is the comma-joined
    list there). ``body`` is None for multi-part builds (no single Body owns the model)."""
    bodies = [doc.getObject(name) for name in (report.get("bodies") or [])
              if isinstance(name, str) and doc.getObject(name) is not None]
    body = doc.getObject(report["body"]) if "," not in str(report.get("body") or "") else None
    if body is None and len(bodies) == 1:
        body = bodies[0]
    if body is not None:
        return body.Shape, body.Name, body
    if bodies:
        import Part as _Part

        return _Part.makeCompound([b.Shape for b in bodies]), "+".join(b.Name for b in bodies), None
    return None, None, None


def _plan_components(work, *, repair_info, scan_report, units_report, user_unit, base_digest):
    """P5: plan every contiguous solid of a multi-component mesh as its own Body.

    Splits ``work`` natively (``getSeparateComponents``), recognizes and plans each
    component through the SAME route machinery (recursion; a component is
    single-component by construction), then merges the per-component plans into one
    multi-part v2 plan with per-part prefixed ids and parameters (the schema resolves
    parameters plan-wide, so each component's names get a ``pN_`` namespace). Returns
    ``((plan, meta), None)`` or ``(None, {"note", "per_component"})`` when ANY component
    refuses — a component is never silently dropped to claim a multi-body build.
    """
    components = sorted((c for c in work.getSeparateComponents()),
                        key=lambda c: -int(c.CountFacets))
    if len(components) < 2:
        return None, {"note": "the split found fewer than two components",
                      "per_component": []}
    merged_params: dict = {}
    merged_frame: dict = {}
    parts: list = []
    per_component: list = []
    meta_notes: list = []
    component_metas: list = []
    for i, comp in enumerate(components):
        facets = int(comp.CountFacets)
        entry = {"component": i, "facets": facets}
        per_component.append(entry)
        if facets < 12:
            entry["refused"] = "too few facets to recognize"
            continue
        cdiag = meshops.diagnose(comp)
        csurvey = recognize.survey(comp, cdiag)
        fields, early = _plan_with_recovery(
            csurvey, cdiag, work=comp, repair_info=repair_info, scan_report=scan_report,
            units_report=units_report, user_unit=user_unit, prefer_class=None,
            plan_override=None, partial_meta=None, base_digest=base_digest)
        if early is not None:
            entry["refused"] = str(early.get("note") or "unsupported component geometry")
            entry["classification"] = ((early.get("classification")
                                        or (early.get("survey") or {}).get("classification")
                                        or {}).get("class"))
            continue
        sub_plan, sub_meta = fields["plan"], fields["meta"]
        feats = sub_plan.get("features") or []
        id_map = {f["id"]: f"p{i}_{f['id']}" for f in feats if isinstance(f.get("id"), str)}
        param_map = {p: f"p{i}_{p}" for p in (sub_plan.get("parameters") or {})}
        frame_map = _merge_frame(merged_frame, sub_plan.get("frame"), i)
        parts.append({"id": f"component{i}",
                      "features": [_prefixed_feature(f, id_map, param_map, frame_map)
                                   for f in feats]})
        merged_params.update(_prefixed_params(sub_plan.get("parameters") or {},
                                               param_map))
        entry["route"] = sub_meta.get("route")
        entry["features"] = len(feats)
        if sub_meta.get("recovery"):
            entry["recovered_by"] = sub_meta["recovery"].get("recovered_by")
        component_metas.append(sub_meta)
        meta_notes.append(f"component {i}: {sub_meta.get('route')} "
                          f"({len(feats)} features, {facets} facets)")
    refused = [e for e in per_component if e.get("refused")]
    if refused or not parts:
        note = "; ".join(f"component {e['component']} ({e.get('facets')} facets): "
                         f"{e.get('refused')}" for e in refused) or "no component produced a plan"
        return None, {"note": note, "per_component": per_component}
    plan = {
        "schema_version": 2, "id": "scan_recon", "part_class": "generic_part",
        "units": "mm", "target": "freecad", "parameters": merged_params, "parts": parts,
        "notes": [f"route multi_body; {len(parts)} contiguous solid(s), each its own "
                  f"PartDesign Body; " + "; ".join(meta_notes)],
    }
    if merged_frame:
        # the components' frame axes (a rotational component's revolution references
        # one) merged plan-wide under pN_ names — schema and builder resolve them here
        plan["frame"] = merged_frame
    meta = {"components": len(parts), "per_component": per_component,
            "component_routes": [e.get("route") for e in per_component],
            "holes": sum(int((m or {}).get("holes") or 0) for m in component_metas),
            "pads": sum(int((m or {}).get("pads") or 0) for m in component_metas)}
    return (plan, meta), None


def _prefix_expr(expr, param_map):
    """A derived parameter's formula with every parameter-name token remapped to
    the component's namespace (longest names first, whole-word: ``rev_len10`` is
    not eaten by ``rev_len1``). Plain specs pass through; only ``expr`` strings
    are rewritten — the exact-match walk below cannot see inside a formula."""
    import re

    if not isinstance(expr, str) or not param_map:
        return expr
    out = expr
    for old in sorted(param_map, key=len, reverse=True):
        out = re.sub(rf"\b{re.escape(old)}\b", param_map[old], out)
    return out


def _prefixed_params(params, param_map):
    """The component's parameter specs under their ``pN_`` names, derived
    formulas rewritten to reference the renamed parameters (see _prefix_expr)."""
    return {param_map[p]: (dict(spec, expr=_prefix_expr(spec.get("expr"), param_map))
                           if isinstance(spec, dict) and spec.get("expr") is not None
                           else spec)
            for p, spec in params.items()}


def _prefixed_feature(feature, id_map, param_map, frame_map):
    """One feature with its ids, references and parameter names remapped to the
    component's ``pN_`` namespace (every string that names a feature or a parameter;
    shape keywords like 'circle' are in neither map and pass through). A revolution's
    ``axis.frame_axis`` names a plan FRAME axis — the only place a frame name appears,
    remapped through ``frame_map`` (a bare 'z' elsewhere is not a frame reference and
    stays untouched)."""
    def walk(value):
        if isinstance(value, str):
            return id_map.get(value, param_map.get(value, value))
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value
    out = walk(feature)
    axis = out.get("axis") if isinstance(out, dict) else None
    if isinstance(axis, dict) and isinstance(axis.get("frame_axis"), str):
        axis["frame_axis"] = frame_map.get(axis["frame_axis"], axis["frame_axis"])
    return out


def _merge_frame(target, frame, index):
    """One component's plan frame folded into the multi-part top-level frame under
    ``pN_``-prefixed names (the schema and the builder resolve frame axes plan-wide,
    so every component's ``frame_axis`` reference must land in the SHARED frame).
    Returns the old-name -> prefixed-name map for feature remapping."""
    mapping: dict = {}
    if not isinstance(frame, dict):
        return mapping
    for key in ("axes", "planes"):
        entries = frame.get(key)
        if not isinstance(entries, dict):
            continue
        bucket = target.setdefault(key, {})
        for name, spec in entries.items():
            new_name = f"p{index}_{name}"
            bucket[new_name] = spec
            mapping[name] = new_name
    return mapping


def _geometric_ok(hausdorff, deviation_rows, warn_mm):
    """The verified-outcome geometric gate: the sampled two-sided Hausdorff estimate AND every
    COMPUTED exact residual maximum must sit within ``warn_mm``. The sampled estimate is a
    lower bound (two sampled maxima) and can miss a small region the exact pass catches; the
    exact rows are therefore evidence WITH teeth. A SKIPped or absent exact row (budget,
    engine fallback) never gates — an honest not-checked, not a pass."""
    if hausdorff is None or hausdorff > warn_mm:
        return False
    for row in deviation_rows or []:
        if row.get("id") in _EXACT_MAX_IDS:
            value = row.get("value")
            if value is not None and row.get("status") != "SKIP" and value > warn_mm:
                return False
    return True


# What the document-free analysis produces and the document pass consumes (``reconstruct``).
def _plan_from_survey(survey, diag, *, work, repair_info, scan_report, units_report, user_unit,
                      prefer_class, plan_override, partial_meta, base_digest=None):
    """The planning half of the analysis: the measured class → the route → the plan (the engine's,
    or ``plan_override`` as given) → datum / symmetry evidence → nominal snapping → the honesty caps.

    Returns ``(fields, None)`` with ``plan``, ``meta``, ``klass``, ``datum_summary`` and
    ``nominal_snaps``, or ``(None, result)`` for an honest refusal / unsupported report. It reads
    the survey and nothing else of the analysis, so a decision that changes how the evidence is
    read (a bore the user says is through, not blind) edits a copy of the survey and plans again
    from it — the same run, a revalidated plan, no second recognition."""
    from . import units

    klass = survey["classification"]["class"]
    if prefer_class in ("prismatic", "rotational") and prefer_class != klass:
        # a §16 user decision (askwire.resolve_interpretation) confirmed the ALTERNATIVE
        # interpretation: this run uses it; the measured classification stays in the survey
        klass = prefer_class
    # P3/P4 route discovery: a scan the class system would REFUSE (hybrid / organic) may
    # still hold measured route evidence — varying cross-section stations (a loft) or a
    # constant section along a curved centreline (a sweep). The finder runs ONLY on
    # refusal-class scans, never as a rival to a class the survey already explained, and a
    # positive finding reclassifies THIS RUN exactly like prefer_class does: the survey's
    # own classification stays untouched in the evidence. P7 recovery: prefer_class
    # "loft"/"sweep" is the recovery loop explicitly requesting ONE probe after the
    # selected route already refused this scan, so only that finder runs.
    loft_found = None
    sweep_found = None
    if plan_override is None and (prefer_class in ("loft", "sweep")
                                  or klass in ("hybrid_mechanical", "organic_or_hybrid")):
        from . import lofting, sweeping

        probe = ("loft", "sweep") if prefer_class not in ("loft", "sweep") else (prefer_class,)
        if "loft" in probe:
            loft_found = lofting.find_loft(work, survey, diag)
            if loft_found is not None:
                klass = "lofted"
        if loft_found is None and "sweep" in probe:
            sweep_found = sweeping.find_sweep(work, survey, diag)
            if sweep_found is not None:
                klass = "swept"
    strategy_selection = None
    if plan_override is not None:
        # P2.4: the agent's AMENDED plan (from a preview) builds AS GIVEN —
        # through the same builder, the same honesty caps and the same
        # deviation rows; the engine's synthesis is skipped and nominal
        # re-snapping is not applied twice
        plan = plan_override
        meta = {"route": "agent_amended_plan",
                "holes": sum(1 for f in plan.get("features") or []
                             if f.get("op") == "hole"),
                "pads": sum(1 for f in plan.get("features") or []
                            if f.get("op") == "pad")}
        plan.setdefault("parameters", {})
    else:
        from .strategy import select_strategy

        strategy_classification = dict(survey.get("classification") or {})
        strategy_classification["class"] = klass
        strategy_selection = select_strategy(strategy_classification)
        if strategy_selection["selected"] is None:
            return None, {"supported": False,
                    "note": strategy_selection["selection_reason"],
                    "classification": survey.get("classification"),
                    "strategy_selection": strategy_selection,
                    "survey": survey, "diagnostics": diag, "repair": repair_info,
                    "units": units_report, "base_digest": base_digest,
                    "scan_quality": scan_report}
    # P1.6: the datum / symmetry proposal is EVIDENCE the plan can lean on and
    # the agent (P2) reads: the 3-2-1 frame cross-checks the construction
    # frame, and detected symmetry is recorded (a conflicting datum frame is a
    # warning flag, never silently ignored)
    datum_summary = None
    try:
        from . import datums as _datums

        prop = _datums.propose_datums(work, survey)
        sym = prop.get("symmetry") or {}
        datum_summary = {
            "primary_plane_normal": (prop.get("primary_plane") or {}).get("normal"),
            "alignment": prop.get("alignment"),
            "rotational_symmetry": (
                {"order": sym["rotational"]["order"],
                 "reoccupancy_rms_mm": sym["rotational"]["reoccupancy_rms_mm"]}
                if sym.get("rotational") else None),
            "mirror_symmetry": (
                {"reflection_rms_mm": sym["mirror"]["reflection_rms_mm"],
                 "basis": sym["mirror"]["basis"]}
                if sym.get("mirror") else None),
            "ambiguities": prop.get("ambiguities") or None,
        }
    except Exception:  # noqa: BLE001 - datums are advisory, never a blocker
        datum_summary = None
    if plan_override is None and klass == "rotational":
        plan, meta = _plan_rotational(survey, diag, mesh=work, plane_tol_gate=float((survey.get("quality") or {}).get("plane_rms_mm") or 0.05))
        if plan is None:
            return None, {"supported": False, "note": meta["reason"], "survey": survey,
                    "diagnostics": diag, "scan_quality": scan_report,
                    "classification": survey["classification"],
                    "units": units_report, "base_digest": base_digest,
                    "datums": datum_summary}
    elif plan_override is None and klass == "thin_panel":
        # P1.5: a thin FLAT panel (a tray, a sheet with windows) has the plane
        # evidence the prismatic route needs — stacked pads plus measured
        # pockets build it natively. A CURVED sheet has no dominant parallel
        # pair; the prismatic route refuses below and this note says why.
        plan, meta = _plan_prismatic(survey, diag, mesh=work)
        if plan is None:
            return None, {"supported": False, "classification": survey["classification"],
                    "survey": survey, "diagnostics": diag, "repair": repair_info,
                    "units": units_report, "base_digest": base_digest,
                    "scan_quality": scan_report, "datums": datum_summary,
                    "note": "a curved thin panel (no dominant parallel face pair) needs "
                            "shell-from-surface modelling — not implemented in v1; the "
                            "survey above is the honest measured evidence"}
        meta["thin_panel"] = True
    elif plan_override is None and klass == "lofted":
        # P3: the measured station series (recon.lofting) becomes station sketches + the
        # native AdditiveLoft through them; every dimension is the slice's measured value
        from . import lofting as _lofting

        def _station_source(i):
            return (f"cross-section station {i + 1} of {loft_found['station_count']} along the "
                    f"measured axis (area swing {loft_found['area_swing']:.3f})")
        plan, meta = _lofting.plan_loft(loft_found, _station_source)
        if plan is None:
            return None, {"supported": False, "note": meta["reason"],
                          "classification": survey["classification"],
                          "survey": survey, "diagnostics": diag, "repair": repair_info,
                          "units": units_report, "base_digest": base_digest,
                          "scan_quality": scan_report, "datums": datum_summary}
        meta["loft_stations"] = loft_found["station_count"]
        meta["reclassified_from"] = survey["classification"]["class"]
    elif plan_override is None and klass == "swept":
        # P4: a measured constant profile swept along a measured centreline
        from . import sweeping as _sweeping

        plan, meta = _sweeping.plan_sweep(sweep_found)
        if plan is None:
            return None, {"supported": False, "note": meta["reason"],
                          "classification": survey["classification"],
                          "survey": survey, "diagnostics": diag, "repair": repair_info,
                          "units": units_report, "base_digest": base_digest,
                          "scan_quality": scan_report, "datums": datum_summary}
        meta["reclassified_from"] = survey["classification"]["class"]
    elif plan_override is None and klass == "multi_component":
        # P5: each CONTIGUOUS SOLID of the scan becomes its own PartDesign Body. The
        # working mesh is split natively (``getSeparateComponents``), every component is
        # recognized and planned with the SAME route machinery (recursion — a component
        # is single-component by construction, so this terminates), and the per-component
        # plans merge into one multi-part v2 plan. A component the routes cannot build,
        # or one too small to recognize, is NEVER silently dropped: the reconstruction
        # refuses with every per-component reason.
        merged, refuse = _plan_components(
            work, repair_info=repair_info, scan_report=scan_report, units_report=units_report,
            user_unit=user_unit, base_digest=base_digest)
        if merged is None:
            return None, {"supported": False,
                    "note": "multi-component reconstruction refused: " + refuse["note"],
                    "per_component": refuse["per_component"],
                    "classification": survey["classification"],
                    "survey": survey, "diagnostics": diag, "repair": repair_info,
                    "units": units_report, "base_digest": base_digest,
                    "scan_quality": scan_report, "datums": datum_summary}
        plan, meta = merged
        meta["route"] = "multi_body"
    elif plan_override is None and klass != "prismatic":
        return None, {"supported": False, "classification": survey["classification"],
                "survey": survey, "diagnostics": diag, "repair": repair_info,
                "units": units_report, "base_digest": base_digest,
                "scan_quality": scan_report, "datums": datum_summary,
                "note": f"the {klass} route is not implemented in v1; the survey above is the "
                        "honest measured evidence (no approximation is labelled a reconstruction)"}
    elif plan_override is None:
        plan, meta = _plan_prismatic(survey, diag, mesh=work)
    if strategy_selection is not None:
        meta["strategy_selection"] = strategy_selection
    if datum_summary is not None:
        meta["datums"] = datum_summary
    # (the dispatch above is skipped when the agent's amended plan builds)
    if partial_meta:
        meta = {**partial_meta, **meta}
    if plan is None:
        return None, {"supported": False, "note": meta["reason"], "survey": survey,
                "diagnostics": diag, "scan_quality": scan_report}
    # G8: nominal dimension snapping (design intent) — lengths/angles snap to the
    # coarsest in-band nominal, diameters only get a drill suggestion; the plan is then
    # built from these values and the deviation rows revalidate them against the scan
    from . import intent as _intent

    sigma_val = float((survey.get("quality") or {}).get("sigma_mm") or 0.0)
    nominal_snaps = []
    if plan_override is None:
        plan["parameters"], nominal_snaps = _intent.apply_nominals(plan["parameters"],
                                                                   sigma_val)
    if nominal_snaps:
        meta["nominal_snaps"] = nominal_snaps
        plan.setdefault("notes", []).append(
            f"nominal snapping (G8): {sum(1 for s in nominal_snaps if s['applied'])} "
            f"applied, {sum(1 for s in nominal_snaps if not s['applied'])} suggested "
            "(drill candidates, not forced)")
    flagged = [h for h in survey.get("holes", []) if h.get("dimension_basis")]
    if flagged:
        meta["synthetic_dimension_flags"] = len(flagged)   # NEVER a verified outcome with
        # synthetic-supported dimensions: demote below, and say why in the meta
    if ((repair_info or {}).get("provenance_verification") or {}).get("verdict") == "UNCERTAIN":
        meta["provenance_uncertain"] = True                # conservative: unverifiable
        # provenance can never support a VERIFIED outcome either
    if not user_unit and units_report.get("status") in units.GATE_STATUSES:
        meta["units_unconfirmed"] = units_report["status"]  # an unconfirmed mm/inch
        # interpretation can never silently support a VERIFIED outcome either
    if partial_meta:
        meta["partial_evidence_outcome_cap"] = True   # H4: missing scan surface can
        # never support a VERIFIED outcome
    if scan_report is not None and scan_report["readiness"]["verdict"] == "degraded":
        meta["scan_degraded"] = scan_report["readiness"]["reasons"]   # G5: a scan
        # defect (doubled surfaces / missing regions / unscanned hole walls) can never
        # silently support a VERIFIED outcome either
    # P0 tool intelligence: expose the concrete FeaturePlan dependency DAG and refuse a
    # route whose actual registered native builders are missing. The existing builder still
    # executes the validated plan in its established order and transaction boundaries.
    from ..plan.graph import operation_graph

    execution_graph = operation_graph(plan, require_builders=True)
    if not execution_graph["valid"]:
        return None, {"supported": False, "note": "the selected feature plan has unavailable "
                "or invalid operation dependencies", "plan_errors": execution_graph["errors"],
                "execution_graph": execution_graph, "survey": survey,
                "diagnostics": diag, "units": units_report,
                "classification": survey["classification"]}
    meta["execution_graph"] = execution_graph
    return {"plan": plan, "meta": meta, "klass": klass, "datum_summary": datum_summary,
            "nominal_snaps": nominal_snaps}, None


# P7 (result-based replanning): the ordered fallback chain per refused survey class —
# the alternatives whose measured evidence that class's scan might still satisfy. Each
# entry is requested through ``prefer_class`` semantics: "prismatic" re-reads the route
# as extrusions; "sweep"/"loft" open ONE finder probe on a scan the class system
# explained with a route that then refused (the tube case: no parallel planes, but a
# constant section curving). Classes not listed have no honest alternative in v1 —
# the refusal classes already probed both finders, and a multi-component split
# delegates recovery to each component's own run.
_RECOVERY_ROUTES = {
    "rotational": ("prismatic",),   # a flange whose coaxial evidence is too noisy to
                                    # revolve still builds as measured pads/holes
    "prismatic": ("sweep", "loft"), # no dominant parallel pair, but the section
                                    # evidence may curve (sweep) or vary (loft)
    "thin_panel": ("sweep", "loft"),  # a curved sheet: no parallel pair to stack —
                                      # the sheet route itself is not implemented in v1
}


def _plan_with_recovery(survey, diag, *, work, repair_info, scan_report, units_report,
                        user_unit, prefer_class, plan_override, partial_meta,
                        base_digest=None):
    """P7: the selected route's refusal is not the end of the analysis — it is evidence.

    The first attempt is the plain evidence-driven plan, untouched. A §16 user decision
    (``prefer_class`` set) or an agent's ``plan_override`` passes through AS GIVEN —
    recovery never overrides either. Only a refusal of the engine's OWN synthesis opens
    the bounded fallback chain: each alternative in ``_RECOVERY_ROUTES`` re-plans the
    SAME survey once, in order, through the same planner and honesty caps (no second
    recognition — the survey object is shared, the finders re-measure at most once
    per route). The first plan that validates wins, and ``meta['recovery']`` records
    the whole chain: the original refusal, each alternative's outcome and reason, and
    which one recovered the scan — so the agent reads why the first choice refused AND
    what recovered it. A chain that ends in refusal keeps the original note verbatim
    (existing assertions on it hold) and adds ``recovery_attempts`` with every reason."""
    fields, early = _plan_from_survey(
        survey, diag, work=work, repair_info=repair_info, scan_report=scan_report,
        units_report=units_report, user_unit=user_unit, prefer_class=prefer_class,
        plan_override=plan_override, partial_meta=partial_meta, base_digest=base_digest)
    if fields is not None or prefer_class is not None or plan_override is not None:
        return fields, early
    attempts: list = []
    original_early = early
    for alt in _RECOVERY_ROUTES.get(survey["classification"]["class"], ()):
        fields, early = _plan_from_survey(
            survey, diag, work=work, repair_info=repair_info, scan_report=scan_report,
            units_report=units_report, user_unit=user_unit, prefer_class=alt,
            plan_override=None, partial_meta=partial_meta, base_digest=base_digest)
        if fields is not None:
            recovery = {"refused_route": (original_early or {}).get("note"),
                        "attempts": attempts + [{"requested": alt, "outcome": "planned"}],
                        "recovered_by": alt}
            fields["meta"]["recovery"] = recovery
            return fields, None
        attempts.append({"requested": alt, "outcome": "refused",
                         "reason": (early or {}).get("note")})
    if attempts:
        early = dict(original_early or {})
        early["recovery_attempts"] = attempts
    return None, early


def _analyse_and_plan(mesh, *, warn_mm, user_unit, authorized, preview, plan_override,
                      prefer_class, source_path, stage, carry):
    """The document-free half of ``reconstruct``: units → diagnosis → safe repair of a copy →
    recognition → scan quality → datums → the plan (the engine's, or ``plan_override`` as given)
    → nominal snapping and the honesty caps. ``stage(name)`` is the caller's progress / Stop
    boundary. Returns ``(state, None)`` when a plan is ready for the document pass, or
    ``(None, result)`` for an honest refusal, an unsupported report, or — with ``preview=True`` —
    the plan without the build. With ``carry`` (a dict the caller owns) the complete state is also
    written there on the preview path. Nothing here touches ``doc``: it runs on any thread that
    owns ``mesh``."""
    from . import provenance, units
    from . import resources as _resources

    _stage_in = stage
    _res = _resources.tracker()

    def stage(name):     # #59: every analysis boundary also guards the memory budget
        _stage_in(name)
        _resources.check_budget("analysis:" + name)

    stage("mesh_diagnosis")

    source_digest = provenance.mesh_digest(mesh) if carry is not None else None
    units_report = units.analyse_units(mesh, source_path=source_path, user_unit=user_unit)
    effective_unit = (user_unit if user_unit in units.UNIT_TO_MM else
                      units_report.get("source_unit") if units_report.get("source_unit") in units.UNIT_TO_MM
                      else None)
    base = mesh
    converted_from = None
    base_digest = None
    conversion_factor = None
    if effective_unit in ("inch", "cm"):
        converted_from = mesh
        conversion_factor = units.UNIT_TO_MM[effective_unit]
        base = units.scaled_copy(mesh, conversion_factor)   # approved conversion, on a copy
        base_digest = provenance.mesh_digest(base)      # the mm working input repair uses
    diag = meshops.diagnose(base)
    stage("mesh_preparation")
    partial_meta = None
    work, repair_info = base, None
    # M5/M6: the recommendation decides whether there is anything to repair. Repair runs when the
    # mesh is open or inconsistently wound (as before), or when the recommendation names a defect
    # a kernel repair addresses; a healthy mesh is skipped — and the skip is recorded with its reason.
    _recommendation = meshops.recommend(diag)
    repair_status = {"executed": False,
                     "reason": (_recommendation["skip_reason"]
                                or "no defect a FreeCAD repair addresses: nothing to repair"),
                     "recommendation": _recommendation}
    if not diag["closed"] or diag["inconsistent_normals"] or _recommendation["items"]:
        repair_info = meshops.repair(base, authorized=authorized)
        work = repair_info["mesh"]
        diag = repair_info["after"]
        repair_status = {"executed": True, "success": repair_info.get("success"),
                         "success_reasons": repair_info.get("success_reasons"),
                         "recommendation": repair_info.get("recommendation"),
                         "recommendation_after": repair_info.get("recommendation_after"),
                         "authorized": sorted(set(authorized) or ()),
                         "quality_after": repair_info.get("quality_after"),
                         "checkpoint": repair_info.get("checkpoint")}
        if not diag["closed"]:
            # H4 (large dropouts): a controlled PARTIAL-EVIDENCE route. The mesh is
            # NOT filled and the original stays untouched; reconstruction proceeds
            # ONLY when every remaining opening is a FLAT dropout-class region and a
            # minority of the surface (< 25 %) — the adjacent measured planes bound
            # what a flat dropout can hide, the missing footprints feed the
            # measured-only deviation mask, and the outcome is capped at
            # partially-verified. Anything else (outer rim = a one-sided scan, a hole
            # opening = an unseen real feature, a curved dropout, too much missing)
            # keeps the honest refusal, now with per-loop reasons.
            from .meshops import _fill_policy

            sigma_val = float((repair_info.get("quality") or {}).get("sigma_mm") or 0.0)
            _fill, missing_regions, loops = _fill_policy(work, sigma_val)
            reasons = []
            missing_share = 0.0
            for l in loops:
                share = float(l.get("area_share") or 0.0)
                if l.get("kind") == "outer_rim":
                    reasons.append("outer scan rim (a one-sided scan: the far side was "
                                   "never measured)")
                elif l.get("kind") in ("hole_opening", "bore_end"):
                    reasons.append(f"a {l['kind']} (a real opening whose wall was never "
                                   "scanned — a reconstruction would guess it)")
                elif l.get("kind") == "dropout":
                    # planarity is judged HERE (the classifier's pinhole branch fires
                    # before its own planarity test, so the detail alone cannot gate)
                    diameter = 2.0 * float(l.get("radius_mm") or 0.0)
                    planarity = l.get("planarity_rms_mm")
                    planar = float(planarity if planarity is not None else 1e9) <=                         0.05 * diameter + 2.0 * sigma_val   # NB: `or` would turn a
                        # truthful 0.0 (a perfectly flat rim) into the refusal default
                    if not planar:
                        reasons.append("a non-flat dropout (its completion is not "
                                       "bounded by adjacent measured planes)")
                    else:
                        missing_share += share
            if not loops:
                reasons.append("open boundary chains that never close (torn scan)")
            if missing_share > 0.25:
                reasons.append(f"missing flat regions span {missing_share:.0%} of the "
                               "surface (> 25 %: too little measured geometry)")
            if reasons:
                missing = repair_info.get("missing_regions") or missing_regions
                note = ("reconstruction refused — the open mesh's openings are not "
                        "safely bypassable: " + "; ".join(reasons[:3]) +
                        ". Measure those regions or supply a patched mesh; authorize "
                        "fillupHoles for tiny flat pinholes only (G6 policy)")
                return None, {"supported": False, "blocked": "mesh_not_closed",
                        "note": note, "missing_regions": missing,
                        "loop_reasons": reasons,
                        "diagnostics": diag, "repair": repair_info,
                        "repair_status": repair_status,
                        "units": units_report, "base_digest": base_digest}
            partial_meta = {
                "partial_evidence": {
                    "missing_regions": len(loops),
                    "missing_area_share": round(missing_share, 4),
                    "note": "flat scan dropout(s) bypassed WITHOUT filling: the model "
                            "is built from measured regions only, the missing "
                            "footprints are excluded from deviation coverage, and the "
                            "outcome is capped at partially-verified"}}
    # #59: a scan beyond the analysis facet budget is decimated for the ANALYSIS
    # (survey + planning) with the native edge collapse — the decimation's own
    # induced deviation is measured exactly (both surface directions) and REFUSED
    # beyond decimate.DECIMATION_TOL_MM, in which case the full-resolution scan is
    # analysed (slow but honest). The scan-quality report, the measured mask and —
    # in reconstruct() — the final deviation rows always measure the FULL-resolution
    # work mesh: decimation never touches a number that judges the model.
    from . import decimate

    work_analysis, decimation_record = decimate.analysis_mesh(work)
    # P3.2 digest-keyed stage cache: the survey of an unchanged work mesh is
    # deterministic, so analyse → plan → parametric sequences (and repeated
    # parametric calls) reuse it instead of re-running region growing + fits.
    # The key is the ANALYSIS mesh's content digest (the work mesh, or its
    # #59 decimation when the budget applied) plus whether repair evidence
    # tags were applied — a changed mesh or a different evidence basis misses.
    stage("feature_recognition")
    global _SURVEY_CACHE
    _prov_ledger = (repair_info or {}).get("provenance")
    _cache_key = (_SURVEY_CACHE_VERSION, provenance.mesh_digest(work_analysis),
                  bool(_prov_ledger))
    _hit = _SURVEY_CACHE.get(_cache_key)
    if _hit is not None:
        diag, survey = _hit["diag"], _hit["survey"]
    else:
        survey = recognize.survey(work_analysis, diag, provenance=_prov_ledger)
        if len(_SURVEY_CACHE) >= 6:
            _SURVEY_CACHE.pop(next(iter(_SURVEY_CACHE)))
        _SURVEY_CACHE[_cache_key] = {"diag": diag, "survey": survey}
    stage("uncertainty_analysis")
    # G5: the scan-quality report gates the outcome — DEGRADED readiness (doubled
    # surfaces, missing regions, unscanned hole walls) caps it at partially-verified
    from . import quality as _quality

    scan_report = None
    try:
        scan_report = _quality.scan_quality(
            work, est=(repair_info or {}).get("quality") or survey.get("quality") or None,
            units_status=units_report.get("status"))
    except Exception:  # noqa: BLE001 - the report must never break the reconstruction
        scan_report = None
    measured_mask = _measured_mask(base, work, scan_report)   # G6: measured regions only
    planned, early = _plan_with_recovery(
        survey, diag, work=work_analysis, repair_info=repair_info, scan_report=scan_report,
        units_report=units_report, user_unit=user_unit, prefer_class=prefer_class,
        plan_override=plan_override, partial_meta=partial_meta, base_digest=base_digest)
    if early is not None:
        if decimation_record is not None:
            early["decimation"] = decimation_record
        early["resources"] = _res.finish()
        return None, early
    plan, meta, klass, datum_summary, nominal_snaps = (
        planned[key] for key in ("plan", "meta", "klass", "datum_summary", "nominal_snaps"))
    if decimation_record is not None:
        meta["decimation"] = decimation_record
    meta["resources"] = _res.finish()
    def _state():
        return {"units_report": units_report, "effective_unit": effective_unit,
                "converted_from": converted_from, "conversion_factor": conversion_factor,
                "base": base, "base_digest": base_digest, "diag": diag,
                "partial_meta": partial_meta, "work": work, "repair_info": repair_info,
                "repair_status": repair_status, "authorized": tuple(authorized or ()),
                "survey": survey, "scan_report": scan_report, "measured_mask": measured_mask,
                "klass": klass, "plan": plan, "meta": meta, "datum_summary": datum_summary,
                "nominal_snaps": nominal_snaps, "source_digest": source_digest,
                "user_unit": user_unit, "engine_plan": plan_override is None}
    if preview:
        # P2.3: the plan WITHOUT the build — schema-validated, dimensioned,
        # nothing created; the agent reads it, amends it and passes it back as
        # plan_override (or lets the engine build its own)
        from ..plan import schema as _schema

        ok, errors, warnings = _schema.validate(plan)
        if carry is not None:
            carry.update(_state())          # the caller's dict: the build pass gets it back as `prepared`
        return None, {"supported": True, "preview": True, "plan": plan, "meta": meta,
                "validation": {"ok": ok, "errors": errors, "warnings": warnings},
                "survey": survey, "diagnostics": diag, "units": units_report,
                "scan_quality": scan_report,
                "classification": survey["classification"],
                "repair_status": repair_status,
                "nominal_snaps": nominal_snaps}

    return _state(), None

_ANALYSIS_STATE = ("units_report", "effective_unit", "converted_from", "conversion_factor", "base",
                   "base_digest", "diag", "partial_meta", "work", "repair_info", "repair_status",
                   "authorized", "survey", "scan_report",
                   "measured_mask", "klass", "plan", "meta", "datum_summary", "nominal_snaps",
                   "source_digest", "user_unit", "engine_plan")


def _prepared_matches(prepared, mesh, user_unit, authorized) -> bool:
    """``prepared`` is a complete analysis state computed for THIS mesh content, the same confirmed
    unit and the same gated repair authority — only then may the document pass skip the analysis.
    Anything else (another mesh, a changed unit decision, another set of authorized operations, an
    incomplete state) is ignored: the analysis then simply runs again. The digest of the live mesh is
    the proof that the detached copy the worker analysed and the document's mesh are the same
    geometry."""
    if not isinstance(prepared, dict) or any(key not in prepared for key in _ANALYSIS_STATE):
        return False
    if tuple(prepared.get("authorized") or ()) != tuple(authorized or ()):
        return False
    if prepared.get("user_unit") != user_unit:
        return False
    from . import provenance

    try:
        return prepared.get("source_digest") == provenance.mesh_digest(mesh)
    except Exception:  # noqa: BLE001 - an undigestable mesh just gets the full analysis
        return False


def reconstruct(doc, mesh, *, warn_mm=0.3, user_unit=None, authorized=(),
                preview=False, plan_override=None, prefer_class=None,
                progress=None, should_stop=None, source_path=None,
                prepared=None, pause=None, carry=None) -> dict:
    """Diagnose → safe-repair a copy → recognize → plan → build with the existing builder →
    deviation rows → honest outcome. The original mesh is never modified.

    K4: a unit-plausibility report is computed first (cheap: bbox + edges only). An
    unconfirmed POSSIBLE_MM_INCH_MISMATCH / SCALE_AMBIGUOUS never yields a VERIFIED outcome.
    A user-confirmed ``inch`` or ``cm`` source converts a working copy to mm (recorded
    separately in the provenance ledger; the original mesh and its source hash are untouched).

    G5: a scan-quality report (completeness / integrity / plausibility, recon.quality §2)
    is computed on the working mesh; DEGRADED readiness (doubled surfaces, missing regions,
    unscanned hole walls) caps the outcome at partially_verified_parametric with the
    reasons in ``meta['scan_degraded']``.

    G6: ``authorized`` names gated repair operations approved through the tool's human
    approval boundary — the loop-aware fill policy inside ``meshops.repair``
    still refuses to close anything but tiny flat pinholes, and larger openings come back
    as ``missing_regions``. Deviation is measured on MEASURED regions only (the
    ``_measured_mask``: synthetic fill vertices and missing-region footprints excluded,
    reported in a ``measured_only`` row and summarized in ``result['measured_mask']``).

    Two seams split the work between threads without repeating any of it. With
    ``preview=True``, ``carry`` (a dict the caller owns) receives the complete analysis
    state — everything the build and the validation need, the working meshes included. A
    worker thread runs that on a detached copy of the mesh; the GUI thread then passes the
    same dict back as ``prepared`` and this call goes straight to the native build instead
    of diagnosing and recognising the mesh again (``_prepared_matches`` decides: the state
    is used only for the same mesh digest and unit decision). ``pause`` — a cooperative GUI
    task's ``cad.dispatch.breathe`` — is called between the builder's features and inside
    the validation loops, so the event loop keeps running while they execute."""
    from . import provenance, units
    from .resources import MemoryBudgetExceeded

    def stage(name):
        if callable(should_stop) and should_stop():
            raise InterruptedError("mesh reconstruction cancelled at stage boundary")
        if callable(progress):
            try:
                progress(name)
            except Exception:  # noqa: BLE001 - progress reporting is advisory
                pass

    if _prepared_matches(prepared, mesh, user_unit, authorized):
        state = prepared
    else:
        try:
            state, early = _analyse_and_plan(
                mesh, warn_mm=warn_mm, user_unit=user_unit, authorized=authorized, preview=preview,
                plan_override=plan_override, prefer_class=prefer_class, source_path=source_path,
                stage=stage, carry=carry)
        except MemoryBudgetExceeded as exc:   # #59: an honest refusal, never a kill
            return {"supported": False, "blocked": "memory_budget", "note": str(exc)}
        if early is not None:
            return feature_state.attach(early)
    (units_report, effective_unit, converted_from, conversion_factor, base, base_digest, diag,
     partial_meta, work, repair_info, repair_status, _state_authorized, survey, scan_report,
     measured_mask, klass, plan, meta,
     datum_summary, nominal_snaps, _source_digest, _user_unit, engine_plan) = (
         state[key] for key in _ANALYSIS_STATE)
    meta = dict(meta)

    def _apply(plan_to_build):
        # `pause` is passed only when there is one, so apply_plan's other callers and test
        # doubles keep the plain (doc, plan) signature
        if pause is None:
            return builder.apply_plan(doc, plan_to_build)
        return builder.apply_plan(doc, plan_to_build, pause=pause)

    stage("native_cad_construction")
    report = _apply(plan)
    if not report.get("success"):
        # Workstreams C+E: a genuinely different native operation for the same
        # feature intent, tried ONCE per failed feature inside the bounded
        # recovery, before any drop — keeping the feature beats dropping it.  A
        # failed alternative changes nothing: the builder's per-feature
        # transaction has already rolled the document back to the last good
        # feature and the original failure stands.
        _failed_feat = next((f for f in plan["features"]
                             if f.get("id") == report.get("feature_id")), None)
        for _alt in _recovery.method_alternatives(plan, report.get("feature_id")):
            _plan_alt = _recovery.substitute_in_plan(plan, _failed_feat,
                                                     _alt["alternative_op"])
            if _plan_alt is None:
                continue
            _retry = _apply(_plan_alt)
            _alt_attempt = {"feature": _alt["feature"],
                            "original_op": _alt["original_op"],
                            "alternative_op": _alt["alternative_op"],
                            "reason": _alt["reason"],
                            "outcome": ("rebuilt" if _retry.get("success")
                                        else f"failed: {_retry.get('error')}")}
            meta.setdefault("recovery_attempts", []).append(_alt_attempt)
            if _retry.get("success"):
                meta["method_alternative"] = {key: _alt[key] for key in
                                              ("feature", "original_op",
                                               "alternative_op", "reason")}
                plan, report = _plan_alt, _retry
            break                           # ONE alternative, bounded by design
        # P1.1 recovery: a failed DRESSING never discards the successful base
        # build — retry without the failed op, then without any dressing, and
        # record what was dropped (the deviation rows carry the honest cost)
        failed_bevel = next((f for f in plan["features"]
                           if f.get("id") == report.get("feature_id")
                           and str(f.get("id", "")).startswith("bevel")), None)
        if failed_bevel is not None:
            # an inclined wall is modelled on measured evidence; when its op does not build, the
            # rest of the plan must survive: drop every bevel, build again, and say so (the face goes
            # back to the unmodelled report with its measured plane)
            bevel_ids = {f["id"] for f in plan["features"] if str(f.get("id", "")).startswith("bevel")}
            feats2 = [f for f in plan["features"] if f["id"] not in bevel_ids]
            blob = json.dumps(feats2)
            plan2 = {**plan, "features": feats2,
                     "parameters": {k: val for k, val in plan["parameters"].items()
                                    if f'"{k}"' in blob}}
            retry = _apply(plan2)
            if retry.get("success"):
                meta["bevels_dropped"] = {"features": sorted(bevel_ids), "failed": failed_bevel["id"],
                                          "reason": report.get("error") or "bevel build failure"}
                for bev in meta.pop("edge_bevels", []):
                    meta.setdefault("unmodelled_tilted_faces", []).append({
                        "area_mm2": bev.get("face_area_mm2"),
                        "tilt_from_perpendicular_wall_deg": round(90.0 - bev.get("angle_deg", 0.0), 1),
                        "normal": bev.get("plane_normal"), "point": bev.get("plane_point"),
                        "reason": "its inclined-wall op did not build and was dropped"})
                plan, report = plan2, retry
        failed = next((f for f in plan["features"]
                       if f.get("id") == report.get("feature_id")
                       and f.get("op") in ("fillet", "chamfer")), None)
        if not report.get("success") and failed is not None:
            dress_ids = {f["id"] for f in plan["features"]
                         if f.get("op") in ("fillet", "chamfer")}
            for drop in ({failed["id"]}, dress_ids):
                feats2 = [f for f in plan["features"] if f["id"] not in drop]
                blob = json.dumps(feats2)
                plan2 = {**plan, "features": feats2,
                         "parameters": {k: val for k, val in plan["parameters"].items()
                                        if f'"{k}"' in blob}}
                retry = _apply(plan2)
                if retry.get("success"):
                    meta["dressings_dropped"] = {
                        "features": sorted(dress_ids & drop),
                        "failed": failed["id"],
                        "reason": report.get("error") or "dressing build failure"}
                    plan, report = plan2, retry
                    break
    ledger = (repair_info or {}).get("provenance") or provenance.new_ledger()
    if nominal_snaps:
        ledger.setdefault("nominal_snaps", []).extend(nominal_snaps)   # G8: every
        # measured→nominal decision is provenance (band-protected, Δ and σ-ratio kept)
    conversion = None
    if converted_from is not None:
        conversion = units.record_conversion(ledger, conversion_factor, converted_from, base)
        conversion["validation"] = units.conversion_validation(converted_from, base,
                                                                conversion_factor)
    result = {"supported": True, "plan": plan, "meta": meta, "build": report,
              "survey": survey, "diagnostics": diag, "repair": repair_info,
              "repair_status": repair_status,
              "classification": survey["classification"],
              "provenance": ledger,
              "provenance_verification": provenance.verify_against_mesh(ledger, work),
              "units": units_report, "unit_conversion": conversion,
              "base_digest": base_digest, "scan_quality": scan_report,
              "nominal_snaps": nominal_snaps,
              "decimation": meta.get("decimation"),
              "resources": meta.get("resources")}
    # M12: what the deviation rows are measured against. The chain is the ORIGINAL scan (``mesh``)
    # -> a converted copy (``base``, only when the unit was not mm) -> the repaired working copy
    # (``work``). When nothing changed the geometry, ``work`` IS the original and the rows are
    # against it; when a repair or a conversion changed it, the rows are against the working copy
    # (measured regions only) and the pre-repair mesh is measured separately below.
    # #59: a decimated ANALYSIS mesh (if any) never enters this chain — the rows are
    # always against the full-resolution scan; the decimation record above carries its
    # own bounded, measured deviation.
    try:
        _orig_digest = provenance.mesh_digest(mesh)
        _work_digest = provenance.mesh_digest(work)
        _base_digest_now = provenance.mesh_digest(base) if base is not mesh else _orig_digest
        _decim = meta.get("decimation") or {}
        result["validation_reference"] = {
            "rows_reference": ("original_scan" if _work_digest == _orig_digest
                               else "repaired_working_copy"),
            "identical_to_original": _work_digest == _orig_digest,
            "identical_to_pre_repair": _work_digest == _base_digest_now,
            "unit_converted": converted_from is not None,
            "original_facets": int(mesh.CountFacets), "working_facets": int(work.CountFacets),
            "analysis_decimated": bool(_decim.get("used")),
            "analysis_mesh_facets": (int(_decim.get("facets_after") or 0)
                                     if _decim.get("used") else int(work.CountFacets)),
            "original_sha256": getattr(mesh, "OscarImportSha256", None)}
    except Exception:  # noqa: BLE001 - the reference note is evidence, never a blocker
        result["validation_reference"] = {"rows_reference": "repaired_working_copy",
                                          "note": "the original could not be digested"}
    if not report.get("success"):
        result["outcome"] = "reconstruction_failed"
        return _recovery.attach(result)
    from . import deviation

    # P5: a multi-part build reports every Body; the deviation gates measure the UNION
    # of the Bodies as one model shape, exactly as the single-body route measures its
    # one Body. Live OCC objects never leave the document's thread.
    model_shape, model_label, body = _build_model_shape(doc, report)
    if model_shape is None:
        result["outcome"] = "reconstruction_failed"
        result["build_error"] = "the build reported success without a Body to validate"
        return _recovery.attach(result)
    stage("geometric_validation")
    measured = deviation.registered_deviation(work, model_shape, a="scan", b=model_label,
                                              warn_mm=warn_mm, mask=measured_mask, pause=pause)
    rows = measured["raw"]
    result["deviation"] = rows                       # RAW stays authoritative for the outcome
    result["deviation_aligned"] = measured["aligned"]
    result["registration"] = measured["registration"]
    result["measured_mask"] = measured.get("mask")   # G6: what the rows do NOT cover
    hausdorff = next((r["value"] for r in rows if r["id"] == "hausdorff"), None)
    residual = None
    stage("exact_refinement")
    try:
        residual = deviation.exact_residuals(work, model_shape, a="scan", b=model_label,
                                             warn_mm=warn_mm, mask=measured_mask, pause=pause)
        result["deviation"] = rows + residual["rows"]
    except Exception:  # noqa: BLE001 - refinement is additive honesty, never a blocker
        residual = None
    result["residual_analysis"] = residual
    # L-2: localized deviation regions + feature attribution (diagnosis only — no rebuild)
    stage("localized_analysis")
    try:
        from . import localize as _localize
        result["localized_deviations"] = _localize.localize_deviations(
            residual, survey=survey, plan=plan, build=report, warn_mm=warn_mm)
    except Exception:  # noqa: BLE001 - localization is diagnostic, never a blocker
        result["localized_deviations"] = {"regions": [], "unattributed": 0,
                                         "note": "localization unavailable"}
    # issue #57 (generalizing M1): bounded deviation-driven REPLANNING —
    # engine-synthesized plans only (an explicit plan_override is the agent's
    # decision and is never silently edited), a declared budget in rounds AND wall
    # time, every attempt recorded (trigger, corrections, build outcome, the
    # measured deviation, and the builder's own failure fields when a rebuild
    # fails — the machine-readable causes feed the NEXT round's decision), the
    # best completed result kept (a non-improving round is reverted and ENDS the
    # loop: repeating it would repeat the same corrections), and no attempt
    # repeats: a correction already proposed in an earlier round has converged.
    if (engine_plan and _CORRECT_ROUNDS
            and os.environ.get("OSCAR_RECON_CORRECT", "1") == "1"
            and not (result.get("localized_deviations") or {}).get("regions")):
        # the loop is enabled but there is nothing to correct: the record still
        # exists (issue #57: every reconstruction carries its replan status)
        meta["replan"] = {"rounds_max": _REPLAN_ROUNDS_MAX, "budget_s": _REPLAN_BUDGET_S,
                          "rounds": [],
                          "stopped": "no localized deviation regions to correct"}
    if (engine_plan and _CORRECT_ROUNDS
            and os.environ.get("OSCAR_RECON_CORRECT", "1") == "1"
            and (result.get("localized_deviations") or {}).get("regions")):
        import time as _time

        replan_meta = {"rounds_max": _REPLAN_ROUNDS_MAX, "budget_s": _REPLAN_BUDGET_S,
                       "rounds": []}
        deadline = _time.monotonic() + _REPLAN_BUDGET_S
        proposed: set = set()
        for round_i in range(1, _REPLAN_ROUNDS_MAX + 1):
            if _time.monotonic() >= deadline:
                replan_meta["stopped"] = "budget exhausted"
                break
            stage("correction_round")
            corrections = corrections_from_regions(
                result["localized_deviations"]["regions"], survey, plan,
                warn_mm=warn_mm)
            fresh = [c for c in corrections
                     if (c["parameter"], round(float(c["to"]), 4)) not in proposed]
            if not corrections:
                replan_meta["stopped"] = "converged: no corrections proposed"
                break
            if not fresh:
                replan_meta["stopped"] = ("converged: every correction was already "
                                          "proposed by an earlier round")
                break
            for c in fresh:
                proposed.add((c["parameter"], round(float(c["to"]), 4)))
            attempt = {"round": round_i,
                       "trigger": "deviation attribution (HIGH confidence "
                                  "DIMENSION_ERROR)",
                       "corrections": fresh}
            replan_meta["rounds"].append(attempt)
            saved = {c["parameter"]: plan["parameters"][c["parameter"]]["value"]
                     for c in fresh}
            for change in fresh:
                plan["parameters"][change["parameter"]]["value"] = change["to"]
            report2 = _apply(plan)
            if not report2.get("success"):
                # diagnosis feeds the planner: the builder's own failure fields are
                # recorded machine-readably; a feature that failed to BUILD is not
                # retried by later rounds (its correction already proved unsafe)
                attempt["outcome"] = "build failed; reverted"
                attempt["build_failure"] = {k: report2.get(k)
                                            for k in ("error", "cause", "causes",
                                                      "failed_op", "note")
                                            if report2.get(k) is not None}
                for key, value in saved.items():
                    plan["parameters"][key]["value"] = value
                _apply(plan)
                break
            shape2, label2, body2 = _build_model_shape(doc, report2)
            rows2 = deviation.registered_deviation(
                work, shape2, a="scan", b=label2,
                warn_mm=warn_mm, mask=measured_mask, pause=pause)["raw"]
            hausdorff2 = next((r["value"] for r in rows2 if r["id"] == "hausdorff"), None)
            # the amended plan is kept only for an improvement beyond the build's own noise
            # (the same plan built twice differs by about 1e-5 mm)
            if hausdorff2 is not None and (hausdorff is None or hausdorff2 < hausdorff - 1e-3):
                residual2 = None
                try:
                    residual2 = deviation.exact_residuals(
                        work, shape2, a="scan", b=label2,
                        warn_mm=warn_mm, mask=measured_mask, pause=pause)
                    rows2 = rows2 + residual2["rows"]
                except Exception:  # noqa: BLE001 - additive honesty, never a blocker
                    residual2 = None
                report, rows, hausdorff = report2, rows2, hausdorff2
                result["build"], result["deviation"] = report2, rows2
                result["residual_analysis"] = residual2
                model_shape, model_label, body = shape2, label2, body2
                meta["corrections"] = fresh
                attempt["outcome"] = "kept"
                attempt["hausdorff_mm"] = hausdorff2
                # re-localize against the KEPT build so the next round corrects the
                # current geometry, never the previous round's
                if residual2 is not None:
                    try:
                        from . import localize as _localize2

                        result["localized_deviations"] = _localize2.localize_deviations(
                            residual2, survey=survey, plan=plan, build=report2,
                            warn_mm=warn_mm)
                    except Exception:  # noqa: BLE001 - localization is diagnostic
                        pass
            else:                                   # worse or unmeasured: revert honestly
                for key, value in saved.items():
                    plan["parameters"][key]["value"] = value
                _apply(plan)
                meta["corrections_reverted"] = fresh
                attempt["outcome"] = "reverted: no improvement"
                attempt["hausdorff_mm"] = hausdorff2
                break           # a non-improving round ends the loop
        meta["replan"] = replan_meta
    ok = _geometric_ok(hausdorff, result.get("deviation"), warn_mm)
    # M12: when a repair or a conversion changed the geometry, the rows above were measured against
    # the working copy only — the pre-repair mesh is measured against the same final body here,
    # unmasked, so the report carries the ORIGINAL scan's own numbers next to them.
    _vref = result.get("validation_reference") or {}
    if not _vref.get("identical_to_pre_repair") and report.get("success"):
        try:
            _pre_rows = deviation.registered_deviation(
                base, model_shape, a="pre_repair", b=model_label,
                warn_mm=warn_mm, pause=pause)["raw"]
            result["validation_reference"]["pre_repair_check"] = {
                r["id"]: r.get("value") for r in _pre_rows
                if r.get("id") in ("scan_to_model.max", "scan_to_model.rms", "model_to_scan.max",
                                   "model_to_scan.rms", "hausdorff", "scan_to_model.coverage",
                                   "model_to_scan.coverage")}
            result["validation_reference"]["pre_repair_rows"] = _pre_rows
        except Exception:  # noqa: BLE001 - additive evidence, never a blocker
            result["validation_reference"]["pre_repair_check"] = {"note": "not measured"}
    # V-1: exact worst-point refinement + signed missing/excess clusters (additive rows;
    # budget-guarded inside, masked to measured regions, never changes the outcome math)
    # D-1: the exact boolean IoU row — additive EVIDENCE beside the sampled rows (which stay
    # authoritative for the outcome); OPT-IN (OSCAR_RECON_IOU=1): on noisy scans the sew itself
    # can cost minutes (measured 418 s on the 2k-facet noisy bracket), which no laptop run
    # should pay by default. Honest note whenever it is not computed.
    result["exact_iou"] = {"kind": "exact_iou", "iou": None,
                           "note": "not computed (opt-in: OSCAR_RECON_IOU=1)"}
    if os.environ.get("OSCAR_RECON_IOU", "") == "1":
        try:
            result["exact_iou"] = deviation.exact_iou(work, model_shape, a="scan", b=model_label)
        except Exception:  # noqa: BLE001 - the metric is evidence, never a blocker
            result["exact_iou"] = {"kind": "exact_iou", "iou": None, "note": "not computed"}
    result["outcome"] = ("verified_parametric" if ok and "extra_geometry" not in meta
                                                  and "synthetic_dimension_flags" not in meta
                                                  and "provenance_uncertain" not in meta
                                                  and "units_unconfirmed" not in meta
                                                  and "scan_degraded" not in meta
                                                  and "partial_evidence_outcome_cap"
                                                  not in meta
                         else "partially_verified_parametric" if ok
                         else "reconstruction_unverified")
    # P5.1 coverage vector: what share of the scan the plan explains natively
    # (recognized surfaces the route represents as native features) vs what it
    # reports as unrecognized — never overlapping quantities, straight from
    # the survey's area shares
    _unrec = float(((survey.get("coverage") or {}).get("unrecognized")) or 0.0)
    meta["coverage_vector"] = {"recognized_native": round(1.0 - _unrec, 3),
                               "unrecognized": round(_unrec, 3),
                               "faceted_fallback": 0}
    if meta.get("skipped_bands"):
        meta["coverage_vector"]["skipped_level_bands"] = len(meta["skipped_bands"])
    # P5.2 evidence-vs-tree reconciliation: recognized features vs what the
    # feature tree actually realizes (patterns legitimately represent N
    # recognized holes with 1 original + occurrences; dressings group by rule)
    _feats = plan.get("features") or [f for p in (plan.get("parts") or [])
                                      for f in (p.get("features") or [])]
    _hole_ops = [f for f in _feats if f.get("op") == "hole"]
    _pats = meta.get("patterns") or []
    _realized_holes = len(_hole_ops) + sum(int(m.get("count", 1)) - 1
                                           for m in _pats if m.get("kind") == "polar") \
        + sum(int(m.get("count", 1)) - 1 for m in _pats if m.get("kind") == "linear")
    _recognized_holes = int(meta.get("holes") or 0)
    _dress_ops = sum(1 for f in _feats if f.get("op") in ("fillet", "chamfer"))
    meta["reconciliation"] = {
        "holes_recognized": _recognized_holes,
        "holes_native": _realized_holes,
        "dress_evidence_strips": int(meta.get("fillets") or 0) + int(meta.get("chamfers") or 0),
        "dress_ops": _dress_ops,
        "patterns": len(_pats),
        "unexplained": []}
    if _recognized_holes > _realized_holes:
        meta["reconciliation"]["unexplained"].append(
            f"{_recognized_holes - _realized_holes} recognized hole(s) not realized "
            "in the tree")
    if meta["reconciliation"]["unexplained"] and result["outcome"] == "verified_parametric":
        # completeness gate: the tree does not represent every recognized source feature —
        # a valid recompute of an incomplete tree is NOT a verified reconstruction
        result["outcome"] = "partially_verified_parametric"
        meta["completeness_cap"] = "recognized source feature(s) not realized in the tree"
    if result["outcome"] == "verified_parametric" and meta.get("unmodelled_tilted_faces"):
        # every scan point lies within the gate of this model - that is what verified means - so a tilted
        # face the inclined-wall route did not build is carried by another feature of the plan (measured on
        # the owner's Base.STL: two 45 deg strips of 82 mm2 each are a pocket's native edge chamfer). It is
        # not unmodelled, and the report must not call it so.
        meta["tilted_faces_by_other_features"] = meta.pop("unmodelled_tilted_faces")
    stage("finalization")
    return _recovery.attach(result)
