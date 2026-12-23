"""Mesh sectioning and profile extraction (R-2 / Report 2 §G3): the path from a scanned
mesh to NON-RECTANGULAR editable outlines.

``slice_loops`` cuts the mesh ``Topology`` with a plane: every facet edge crossing the
plane contributes an interpolated crossing point; the points chain into closed loops
(the outer boundary plus any interior hole boundaries) expressed in plane coordinates
(u, v). ``fit_loop`` runs split-and-merge polyline fitting on a loop: total-least-squares
line runs and geometric-circle arc runs, merged while a combined fit stays within the
tolerance, near-H/V lines snapped, arc tangency respected. ``detect_shape`` recognises the
whole-loop shapes (rectangle / circle / slot) when the loop is one.

Open loops (scan holes in the outline) are reported and NOT silently closed — the caller
falls back to the bounding-box outline, flagged as an approximation (Report 2 §G3 limits).

Pure NumPy on ``mesh.Topology``; read-only on the mesh; deterministic.
"""

import math

import numpy as np

MERGE_TOL_DEFAULT = 0.15        # mm: combined-fit band for merging runs (>= 2.5σ on
                                # clean tessellations; callers pass their σ-derived tol)
SNAP_DEG = 2.0                  # near-H/V snap band for line runs
MIN_ARC_SEGMENTS = 3            # an arc run needs at least this many raw points
ENDPOINT_QUANT = 6              # decimals for loop chaining


def _plane_frame(normal):
    n = np.asarray(normal, dtype=float)
    n = n / (np.linalg.norm(n) + 1e-12)
    ref = np.array([1.0, 0.0, 0.0]) if abs(n[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    u = np.cross(n, ref)
    u /= np.linalg.norm(u) + 1e-12
    v = np.cross(n, u)
    return n, u, v


def slice_loops(mesh, origin, normal, u_dir=None):
    """Closed intersection loops of ``mesh`` with the plane (origin, normal), as (u, v)
    point sequences. Every facet the plane cuts contributes a CHORD (its two edge
    crossings, interpolated); chords chain by shared mesh-edge endpoints — exact, because
    adjacent facets share the crossed edge. Interior loops (holes, cutouts) come back
    alongside the outer loop, largest-area first. Open chains are NOT closed: they are
    returned in ``open_chains`` (the outline is incomplete — the caller falls back).
    ``u_dir`` fixes the in-plane u axis (the caller's sketch frame); v = n × u."""
    origin = np.asarray(origin, dtype=float)
    n, u0, v0 = _plane_frame(normal)
    if u_dir is not None:
        u = np.asarray(u_dir, dtype=float)
        u = u - float(u @ n) * n
        u = u / (np.linalg.norm(u) + 1e-12)
        v = np.cross(n, u)
    else:
        u, v = u0, v0
    points, facets = mesh.Topology
    P = np.array([[p.x, p.y, p.z] for p in points], dtype=float)
    F = np.array([tuple(f) for f in facets], dtype=int).reshape(-1, 3)
    d = (P - origin) @ n
    chords = []          # ((u,v), (u,v))
    for tri in F:
        dt = d[tri]
        pos = [k for k in range(3) if dt[k] > 0]
        neg = [k for k in range(3) if dt[k] <= 0]
        if not pos or not neg:
            continue
        crossing = []
        for i in pos:
            for j in neg:
                if dt[i] == dt[j]:
                    continue
                t = dt[i] / (dt[i] - dt[j])
                ga, gb = tri[i], tri[j]
                X = P[ga] + t * (P[gb] - P[ga])
                crossing.append((X @ u - float(origin @ u), X @ v - float(origin @ v)))
        if len(crossing) >= 2:
            chords.append((crossing[0], crossing[1]))
    if not chords:
        return [], []
    return _chain_chords(chords)


def _chain_chords(chords):
    """Chain chords into closed loops by quantized shared endpoints."""
    q = ENDPOINT_QUANT
    key = lambda p: (round(p[0], q), round(p[1], q))
    by_start: dict = {}
    for idx, (a, b) in enumerate(chords):
        by_start.setdefault(key(a), []).append(idx)
        by_start.setdefault(key(b), []).append(idx)
    used = [False] * len(chords)
    loops, opens = [], []
    for start in range(len(chords)):
        if used[start]:
            continue
        used[start] = True
        a, b = chords[start]
        chain = [a, b]
        head, tail = key(a), key(b)
        # extend at the tail
        while True:
            nxt = next((i for i in by_start.get(tail, ()) if not used[i]), None)
            if nxt is None:
                break
            used[nxt] = True
            ca, cb = chords[nxt]
            ka, kb = key(ca), key(cb)
            step = cb if ka == tail else ca
            nk = key(step)
            if nk == head:                      # closed
                loops.append(chain)
                chain = None
                break
            chain.append(step)
            tail = nk
        if chain is not None:
            opens.append(chain)
    loops.sort(key=lambda lp: -_polygon_area(np.array(lp)))
    return loops, opens


def _polygon_area(pts):
    x, y = pts[:, 0], pts[:, 1]
    return 0.5 * abs(float(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1))))


# ------------------------------------------------------------------ run fitting
def _fit_line_run(pts):
    """Total-least-squares line through 2-D points: (unit direction, rms)."""
    c = pts.mean(axis=0)
    _, _, vt = np.linalg.svd(pts - c, full_matrices=False)
    d = vt[0]
    rms = float(np.sqrt((((pts - c) @ vt[1]) ** 2).mean()))
    return d, c, rms


def _fit_arc_run(pts):
    """Geometric circle fit (Kåsa seed + algebraic) on 2-D points: (centre, r, rms)."""
    x, y = pts[:, 0], pts[:, 1]
    A = np.column_stack([2 * x, 2 * y, np.ones_like(x)])
    try:
        sol, *_ = np.linalg.lstsq(A, x * x + y * y, rcond=None)
    except np.linalg.LinAlgError:
        return None
    a, b, cc = sol
    r2 = cc + a * a + b * b
    if r2 <= 1e-12:
        return None
    r = math.sqrt(r2)
    rms = float(np.sqrt((np.hypot(x - a, y - b) - r) ** 2).mean())
    return np.array([a, b]), r, rms


CORNER_DEG = 25.0             # a turn above this is a CORNER (hard edge)
CURVED_DEG = 0.6              # per-vertex turn at/above this means CURVED. Tessellated
                              # arcs turn 180°/n_vertices (measured: 0.3-2.9° on r=5-15 at
                              # tess 0.2-0.8); straight edges turn ~0 exactly. The arc/line
                              # ACCEPTANCE still guards with rms, so this is only the split.
ARC_MIN_TOTAL_DEG = 15.0      # a curved span needs this much total turn to be an ARC


def _refit(run, w):
    """``run`` refitted on the point sequence ``w`` (its flags travel with it)."""
    out = dict(run)
    out["pts"] = w
    if run["kind"] == "line":
        if len(w) < 2:
            return None
        dirc, c, rms = _fit_line_run(w)
        out["fit"] = {"kind": "line", "dir": dirc, "c": c, "rms": rms}
        return out
    if len(w) < 3:
        return None
    arc = _fit_arc_run(w)
    if arc is None:
        return None
    ctr, r, rms = arc
    out["fit"] = {"kind": "arc", "center": ctr, "radius": r, "rms": rms}
    return out


def _refine_boundaries(runs, pts, n, reach=3):
    """Move each boundary between an arc and its neighbour (up to ``reach`` vertices) to the
    position where the WORSE of the two refitted rms is smallest. The curvature gate classifies a
    vertex from its neighbours too (see fit_loop), so a boundary lands a vertex or two off, and a
    short straight side next to a big arc reads as curved (measured on a real scan: a 17.5 mm ear
    came out as r = 17.64, rms 0.077 instead of 17.49, rms 0.009). Refitting both sides is what
    decides where a run really ends."""
    m = len(runs)
    for a in range(m):
        b = (a + 1) % m
        A, B = runs[a], runs[b]
        if a == b or "arc" not in (A["kind"], B["kind"]) or A.get("unfitted") or B.get("unfitted"):
            continue
        len_a, len_b = len(A["pts"]), len(B["pts"])
        min_a, min_b = (3 if A["kind"] == "arc" else 2), (3 if B["kind"] == "arc" else 2)
        best = (max(A["fit"]["rms"], B["fit"]["rms"]), 0, None, None)
        for shift in range(-reach, reach + 1):
            if not shift or len_a + shift < min_a or len_b - shift < min_b:
                continue
            joint = (A["i"] + len_a - 1 + shift) % n            # the new shared vertex
            wa = pts[(A["i"] + np.arange(len_a + shift)) % n]
            wb = pts[(joint + np.arange(len_b - shift)) % n]
            ra, rb = _refit(A, wa), _refit(B, wb)
            if ra is None or rb is None:
                continue
            score = max(ra["fit"]["rms"], rb["fit"]["rms"])
            if score < best[0] - 1e-6:
                best = (score, shift, ra, rb)
        if best[1]:
            ra, rb = best[2], best[3]
            ra["i"], ra["j"] = A["i"], (A["i"] + len(ra["pts"]) - 1) % n
            rb["i"], rb["j"] = ra["j"], B["j"]            # both runs hold the shared vertex
            runs[a], runs[b] = ra, rb


def fit_loop(points, tol=MERGE_TOL_DEFAULT, _started=False):
    """Curvature-signature segmentation of one closed loop (rms alone cannot separate a
    fine arc from a line — sagitta shrinks quadratically with tessellation density — but
    the TURN STRUCTURE cannot lie: a straight edge has ~zero turn per vertex, an arc has
    steady same-sign small turns, a corner is one large turn).

    Vertices classify as CORNER (|turn| > 25°), CURVED (|turn| >= 3°) or STRAIGHT.
    Maximal straight spans between boundaries become LINE runs; maximal curved spans
    with >= 15° consistent total turn become ARC runs (verified against tol); adjacent
    collinear lines merge; near-H/V lines snap exactly. Returns fitted run dicts
    (line/arc) in loop order, or None when the loop degenerates."""
    pts = np.asarray(points, dtype=float)
    n = len(pts)
    if n < 4:
        return None
    # GEOMETRY smoothing first (circular 3-point mean): the chord zigzag alternates
    # between two tessellation grid rows, so averaging neighbours collapses it while
    # preserving arcs (steady curvature). CORNER-PRESERVING: raw turns are computed
    # first and any vertex whose own or a NEIGHBOUR's raw turn exceeds CORNER_DEG
    # keeps its raw position — smoothing a corner drags it inward, and when the loop
    # carries an asymmetric mid-edge tessellation vertex the dragged corner's turn
    # falls below the corner gate, a "straight" run then spans the corner and its
    # fitted direction invents a diagonal (measured on a filleted bracket: padded
    # bbox +7 %).
    d_raw = np.roll(pts, -1, axis=0) - pts
    ang_raw = np.arctan2(d_raw[:, 1], d_raw[:, 0])
    turn_raw = np.abs(np.degrees((ang_raw - np.roll(ang_raw, 1) + math.pi)
                                 % (2 * math.pi) - math.pi))
    # A CORNER is a direction change above CORNER_DEG at ONE vertex (the raw turn). Windowing the
    # turn over several chords — tried for noise robustness — is wrong on coarse polygons: a flat
    # face is one chord, so a 3-chord window straddles several real corners (measured: the two
    # 45 deg corners of a 2 mm chamfer on a 12-point outline went undetected and an arc of r = 26 mm
    # was fitted through them; the plate came out 5 mm off). Scan noise does turn single vertices
    # past the gate (0.05 mm on 0.38 mm chords: turns up to 35 deg); the straight edges it splits
    # are put back together by the merge below, which fits the union as one line within tol.
    corner = turn_raw > CORNER_DEG
    hot = corner
    keep = hot | np.roll(hot, 1) | np.roll(hot, -1)
    pts_s = (pts + np.roll(pts, 1, axis=0) + np.roll(pts, -1, axis=0)) / 3.0
    pts_s[keep] = pts[keep]
    d = np.roll(pts_s, -1, axis=0) - pts_s
    ang = np.arctan2(d[:, 1], d[:, 0])
    turn = np.degrees((ang - np.roll(ang, 1) + math.pi) % (2 * math.pi) - math.pi)

    turn_s = turn     # geometry smoothing already removed the zigzag
    is_corner = corner
    # ZIGZAG-ROBUST curved/straight gate. A tessellated arc turns with one sign at every vertex,
    # but some tessellations alternate the SIZE (measured on a real 5,458-facet scan: 2.1, 0.1,
    # 2.1, 2.1, 0.2, 2.0 ... degrees), so the per-vertex gate flipped to "straight" inside the
    # arc and split one semicircle into arcs and 23-point "lines" 11 degrees off. A vertex is
    # CURVED on its own turn, or when both neighbours turn the same way above the gate and its
    # own turn has that sign or none (the small turn of a zigzag pair). The first vertex of a
    # straight edge beside an arc has one curved and one straight neighbour and stays straight,
    # so the boundary stays where it is: averaging the neighbours' turns moved it by a vertex or
    # two and let a short straight side vanish into the arcs. A corner's own turn is left out,
    # so the straight edge beside a corner does not read as curved.
    turn_c = np.where(is_corner, 0.0, turn)
    own_curved = np.abs(turn_c) >= CURVED_DEG
    left, right = np.roll(turn_c, 1), np.roll(turn_c, -1)
    flanked = (np.roll(own_curved, 1) & np.roll(own_curved, -1)
               & (np.sign(left) == np.sign(right)) & (np.sign(turn_c) * np.sign(left) >= 0))
    is_curved = own_curved | (flanked & ~is_corner)
    # CANONICAL START. The walk below begins at index 0 — wherever the slicer happened to meet
    # the loop's first chord in facet order — so a primitive straddling index 0 was cut in two.
    # Measured on a real scan: the same slot came out as 2 lines + 2 arcs in one section frame and
    # as 16 mixed runs in another. Begin at the sharpest corner (a corner splits runs anyway, so
    # nothing straddles it), else at a straight/curved transition: never inside a run.
    if not _started:
        if bool(corner.any()):
            start = int(np.flatnonzero(corner)[int(turn_raw[corner].argmax())])
        else:
            flips = np.flatnonzero(is_curved != np.roll(is_curved, 1))
            start = int(flips[0]) if len(flips) else 0
        if start:
            return fit_loop(np.roll(pts, -start, axis=0), tol, _started=True)

    def make(a, length, kind, gated):
        """The span ``a .. a + length`` as one run of ``kind``; ``gated`` refuses a LINE whose rms
        exceeds ``tol`` (arcs were always refused)."""
        idx = np.arange(a, a + length + 1) % n
        w = pts[idx]
        if kind == "line":
            dirc, c, rms = _fit_line_run(w)
            if gated and rms > tol:
                return None
            return {"i": int(a), "j": int((a + length) % n), "kind": "line",
                    "fit": {"kind": "line", "dir": dirc, "c": c, "rms": rms}, "pts": w}
        arc = _fit_arc_run(w)
        if arc is None:
            return None
        ctr, r, rms = arc
        if rms > tol:
            return None
        return {"i": int(a), "j": int((a + length) % n), "kind": "arc",
                "fit": {"kind": "arc", "center": ctr, "radius": r, "rms": rms}, "pts": w}

    def emit(a, length, kind):
        return make(a, length, kind, gated=False)

    def split_to_fit(a, length):
        """``length`` consecutive points from ``a`` as runs holding ONE primitive each: the whole
        span when it is an arc or a line within ``tol``, otherwise its two halves, recursively
        (pieces of at least 3 points). The largest fitting pieces are kept, so a clean arc is
        never fragmented. [] when even the smallest pieces fit nothing — the caller then keeps a
        chord and FLAGS it, where it used to keep one silently (measured: two 38-point chords of
        rms 0.56 and 0.63 mm across corner arcs on a real scan)."""
        if length < 3:
            return []
        d = np.roll(pts, -1, axis=0) - pts
        ang_w = np.arctan2(d[:, 1], d[:, 0])
        turns = np.degrees((ang_w - np.roll(ang_w, 1) + math.pi) % (2 * math.pi) - math.pi)
        total = float(turns[(np.arange(a + 1, a + length)) % n].sum())
        order = ("arc", "line") if abs(total) >= ARC_MIN_TOTAL_DEG else ("line", "arc")
        for kind in order:
            run = make(a, length, kind, gated=True)
            if run is not None:
                run["split"] = True
                return [run]
        if length < 6:
            return []
        half = length // 2
        first = split_to_fit(a, half)
        second = split_to_fit(a + half, length - half)
        return first + second if first and second else []

    runs = []
    # walk boundaries: corners split first; within each corner-free arc, split at
    # straight/curved transitions
    k = 0
    while k < n:
        state = "curved" if is_curved[k] else "straight"
        length = 1
        while length < n:
            nxt = (k + length) % n
            if is_corner[nxt]:
                break
            nxt_state = "curved" if is_curved[nxt] else "straight"
            if nxt_state != state:
                break
            length += 1
        if state == "curved":
            total = float(turn_s[(np.arange(k + 1, k + length)) % n].sum())
            run = None
            if abs(total) >= ARC_MIN_TOTAL_DEG and length >= MIN_ARC_SEGMENTS:
                run = emit(k, length, "arc")
                if run is not None:
                    flat = emit(k, length, "line")
                    # A noisy STRAIGHT edge fits a circle of huge radius just as well as a line
                    # (measured: 0.05 mm of noise turned every edge of a plate into an arc of
                    # radius 1e4). The simpler primitive wins when it fits within tol and is no
                    # worse than the circle; a real arc's line residual is far above tol.
                    if (flat is not None and flat["fit"]["rms"] <= tol
                            and flat["fit"]["rms"] <= run["fit"]["rms"] + 0.25 * tol):
                        run = flat
            if run is not None:
                runs.append(run)
                k += length
                continue
            # not ONE arc (two radii, an arc and a line, noise): the largest pieces that fit
            pieces = split_to_fit(k, length)
            if pieces:
                runs.extend(pieces)
                k += length
                continue
            # a curved span too short / inconsistent for any primitive: a chord, flagged
            run = emit(k, length, "line")
            if run is not None:
                run["ambiguous"] = run["unfitted"] = True
                runs.append(run)
                k += length
                continue
        else:
            run = emit(k, length, "line")
            if run is not None and run["fit"]["rms"] <= tol:
                runs.append(run)
                k += length
                continue
            # a "straight" span that is not straight within tol: fit its pieces, or flag the chord
            pieces = split_to_fit(k, length)
            if pieces:
                runs.extend(pieces)
                k += length
                continue
            if run is not None:
                run["unfitted"] = True
                runs.append(run)
                k += length
                continue
        k += length if length > 1 else 1     # unconsumable span: skip its extent
    if len(runs) < 2:
        return None
    # two passes: a boundary moved early in the pass changes what its neighbour should do
    _refine_boundaries(runs, pts, n)
    _refine_boundaries(runs, pts, n)
    # merge adjacent runs that are ONE primitive cut in two, greedily until nothing merges:
    #  * two arcs with the same centre and radius (a semicircle split at the loop's start);
    #  * any two runs whose points together lie on ONE line within ``tol`` and not worse than
    #    the parts — collinear lines, and the fragments scan noise makes of a straight edge
    #    (measured: 0.05 mm of noise cut one edge of a plate into a 127-point line, a 7-point
    #    "arc" of r 2.7 and a 10-point line). A flagged chord joins such a merge too: inside
    #    the merged line it is within tolerance, so the flag goes with it.
    changed = True
    while changed and len(runs) > 2:
        changed = False
        for a in range(len(runs)):
            b = (a + 1) % len(runs)
            A, B = runs[a], runs[b]
            if a == b:
                continue
            w = np.concatenate([A["pts"], B["pts"]])
            worse = max(A["fit"]["rms"], B["fit"]["rms"])
            merged = None
            if A["kind"] == "arc" and B["kind"] == "arc" and not (A.get("unfitted") or B.get("unfitted")):
                if (np.hypot(*(A["fit"]["center"] - B["fit"]["center"])) <= tol
                        and abs(A["fit"]["radius"] - B["fit"]["radius"]) <= tol):
                    merged = _refit(A, w)
                    if merged is not None and merged["fit"]["rms"] > max(worse, 0.5 * tol):
                        merged = None
            if merged is None:
                flat = _refit({**A, "kind": "line"}, w)
                if flat is not None and flat["fit"]["rms"] <= tol and flat["fit"]["rms"] <= worse + 0.5 * tol:
                    merged = flat
                    merged.pop("unfitted", None)
                    merged.pop("ambiguous", None)
            if merged is None:
                continue
            merged["i"], merged["j"] = A["i"], B["j"]
            merged.pop("split", None)
            runs[a] = merged
            runs.pop(b)
            changed = True
            break
    for run in runs:
        if run["kind"] == "line":
            dirc = run["fit"]["dir"]
            # angle to the NEAREST axis: 0° = horizontal (1,0), 90° = vertical (0,1)
            a_deg = abs(math.degrees(math.atan2(abs(dirc[1]), abs(dirc[0]))))
            if min(a_deg, 90.0 - a_deg) <= SNAP_DEG:
                run["snap"] = "h" if a_deg < 45.0 else "v"
    return runs if len(runs) >= 2 else None


def detect_shape(points, tol=MERGE_TOL_DEFAULT, u_dir=None):
    """Whole-loop shape detection: returns one of {"shape": "circle", r, c},
    {"shape": "rectangle", w, h, c}, {"shape": "slot", ...} or {"shape": "profile",
    segments} (the split-and-merge segments) for anything else."""
    pts = np.asarray(points, dtype=float)
    arc = _fit_arc_run(pts)
    if arc is not None and arc[2] <= tol and arc[1] > 1e-6:
        ctr, r, rms = arc
        # circle: every point equidistant AND angular coverage near-full
        ang = np.sort(np.degrees(np.arctan2(pts[:, 1] - ctr[1], pts[:, 0] - ctr[0])))
        if True:   # the angular-gap test was disabled; the span check below decides
            spans = np.diff(np.concatenate([ang, [ang[0] + 360.0]]))
            if float(spans.max()) < 15.0:
                return {"shape": "circle", "center": ctr.tolist(), "radius": r}
    # rectangle: 4 corner clusters (direction histogram at ~90°)
    runs = fit_loop(points, tol)
    if runs and len(runs) == 4 and all(r["kind"] == "line" for r in runs):
        dirs = [r["fit"]["dir"] for r in runs]
        ang0 = math.degrees(math.atan2(dirs[0][1], dirs[0][0]))
        # in loop order: runs 1 and 3 are ADJACENT (≈90° to run 0), run 2 is OPPOSITE
        # (≈0° mod 180 — parallel sides). The turn is folded into [0, 90]: a parallel
        # side turned the OTHER way is -0.01° from run 0, and `x % 180` of that reads
        # as 179.99° — so the gate took a rectangle only when its opposite side leaned
        # one way (measured 2026-11-29: a noisy 60 x 40 plate, four clean lines, every
        # side within 0.08 mm of its opposite, reported as a profile).
        def rel(d):
            turn = (math.degrees(math.atan2(d[1], d[0])) - ang0) % 180.0
            return min(turn, 180.0 - turn)
        ok = (abs(rel(dirs[1]) - 90.0) < 12.0 and rel(dirs[2]) < 12.0
              and abs(rel(dirs[3]) - 90.0) < 12.0)
        if ok:
            # sizes from the FITTED edges, not the point-cloud extents: a
            # rectangle rotated relative to the section axes overshoots its
            # own bbox by whole millimetres. Opposite runs must agree, else
            # the shape is a trapezoid and falls through to the profile.
            # An edge runs from CORNER to corner — the intersection of consecutive fitted
            # lines: a run's own raw endpoints stop short of the corner wherever the boundary
            # between two runs fell (on a noisy loop up to three chords, 0.9 mm, per end).
            corners_pts = [_line_line(runs[i]["fit"], runs[(i + 1) % 4]["fit"]) for i in range(4)]
            if all(c is not None for c in corners_pts):
                def _run_len(i):
                    return float(abs((corners_pts[i] - corners_pts[(i - 1) % 4]) @ runs[i]["fit"]["dir"]))
            else:
                def _run_len(i):
                    raw = runs[i]["pts"]
                    return float(abs((raw[-1] - raw[0]) @ runs[i]["fit"]["dir"]))

            l0, l1, l2, l3 = (_run_len(i) for i in range(4))
            if (abs(l0 - l2) <= max(0.02 * max(l0, l2), 0.2)
                    and abs(l1 - l3) <= max(0.02 * max(l1, l3), 0.2)):
                # width belongs to the SECTION'S u axis (the caller's sketch
                # frame): the chain may start with either edge family — the
                # canonical start is a corner, and which corner is not fixed.
                # The fitted dirs are 2-D in (u, v) coordinates, so the u axis
                # is simply (1, 0) here.
                w_a, w_b = (l0 + l2) / 2.0, (l1 + l3) / 2.0
                if abs(float(np.asarray(dirs[0])[0])) < 0.7:
                    w_a, w_b = w_b, w_a
                xs, ys = pts[:, 0], pts[:, 1]
                # the centre is the BBOX centre, not the point-cloud mean: loop
                # sampling is lopsided on fused faces and the mean displaces the
                # sketch by whole millimetres (a rectangle is centrally
                # symmetric, so its bbox centre IS its centre at any angle)
                return {"shape": "rectangle", "width": w_a, "height": w_b,
                        "center": [float((xs.min() + xs.max()) / 2.0),
                                   float((ys.min() + ys.max()) / 2.0)]}
    if runs:
        out = _runs_to_segments(runs, pts, tol)
        if out is not None:
            segs, start = out
            # what the fit could not represent is reported with the profile, never dropped:
            # ``unfitted`` runs keep a chord (the plan and its reports say so), ``rms_max`` is
            # the worst residual of the fitted primitives
            return {"shape": "profile", "segments": segs, "start": start,
                    "unfitted": sum(1 for r in runs if r.get("unfitted")),
                    "rms_max": round(max(float(r["fit"]["rms"]) for r in runs), 4),
                    "runs": len(runs)}
    return {"shape": "unknown"}


def _project(run, p):
    """``p`` on the run's fitted primitive: the orthogonal foot on a line, the radial foot on a circle."""
    if run["kind"] == "line":
        c, d = run["fit"]["c"], run["fit"]["dir"]
        return c + float((p - c) @ d) * d
    ctr, r = run["fit"]["center"], run["fit"]["radius"]
    v = p - ctr
    return ctr + r * v / (float(np.hypot(v[0], v[1])) + 1e-30)


def _line_line(f1, f2):
    d1, d2 = f1["dir"], f2["dir"]
    den = float(d1[0] * d2[1] - d1[1] * d2[0])
    if abs(den) < 1e-9:
        return None
    t = ((f2["c"][0] - f1["c"][0]) * d2[1] - (f2["c"][1] - f1["c"][1]) * d2[0]) / den
    return f1["c"] + t * d1


def _line_circle(fline, farc):
    c, d = fline["c"], fline["dir"]
    ctr, r = farc["center"], farc["radius"]
    foot = c + float((ctr - c) @ d) * d
    h2 = r * r - float(((ctr - foot) ** 2).sum())
    if h2 < 0.0:
        return []
    h = math.sqrt(h2)
    return [foot - h * d, foot + h * d]


def _circle_circle(f1, f2):
    c1, r1 = f1["center"], f1["radius"]
    c2, r2 = f2["center"], f2["radius"]
    v = c2 - c1
    d = float(np.hypot(v[0], v[1]))
    if d < 1e-12 or d > r1 + r2 or d < abs(r1 - r2):
        return []
    a = (r1 * r1 - r2 * r2 + d * d) / (2.0 * d)
    h2 = r1 * r1 - a * a
    if h2 < 0.0:
        return []
    mid = c1 + a * v / d
    h = math.sqrt(max(h2, 0.0))
    n = np.array([-v[1], v[0]]) / d
    return [mid + h * n, mid - h * n]


def _junction(prev_run, next_run, raw, tol):
    """Where two neighbouring runs meet. The raw shared vertex sits on a tessellated polygon,
    up to a chord's length away from the true meeting point of the fitted primitives (a tangent
    point of a slot, a corner); the intersection of the two primitives nearest that vertex is
    the meeting point whenever one lies close by, else the vertex projected on the NEXT run
    (the chain continues there)."""
    kinds = (prev_run["kind"], next_run["kind"])
    cands = []
    if kinds == ("line", "line"):
        x = _line_line(prev_run["fit"], next_run["fit"])
        if x is not None:
            cands.append(x)
    elif set(kinds) == {"line", "arc"}:
        line = prev_run["fit"] if kinds[0] == "line" else next_run["fit"]
        arc = prev_run["fit"] if kinds[0] == "arc" else next_run["fit"]
        cands.extend(_line_circle(line, arc))
    else:
        cands.extend(_circle_circle(prev_run["fit"], next_run["fit"]))
    near = [x for x in cands if float(np.hypot(*(x - raw))) <= 4.0 * tol]
    if near:
        return min(near, key=lambda x: float(((x - raw) ** 2).sum()))
    return _project(next_run, raw)


def _runs_to_segments(runs, pts, tol=MERGE_TOL_DEFAULT):
    """Convert fitted runs into plan profile segments (line/arc) + the chain start point.
    Every segment ends where it meets the next one — the primitives' own intersection near the
    shared polygon vertex (``_junction``) — so a slot's straight sides end on its end circles and
    a corner is the corner of its two lines. Arcs carry their fitted centre and direction."""
    segs = []
    count = len(runs)
    for k, run in enumerate(runs):
        raw = run["pts"]
        # the merge pass concatenates windows, so i/j can be stale: the run's OWN
        # points are authoritative
        end = _junction(run, runs[(k + 1) % count], raw[-1], tol)
        if run["kind"] == "line":
            segs.append({"type": "line", "to": [round(float(x), 4) for x in end]})
            continue
        ctr, r = run["fit"]["center"], run["fit"]["radius"]
        a, b = raw[0], raw[-1]
        mid = raw[len(raw) // 2]
        ccw = True
        a0 = math.atan2(a[1] - ctr[1], a[0] - ctr[0])
        m = math.atan2(mid[1] - ctr[1], mid[0] - ctr[0])
        b0 = math.atan2(b[1] - ctr[1], b[0] - ctr[0])

        def norm180(x):
            return (x + 2 * math.pi) % (2 * math.pi)

        if norm180(m - a0) > norm180(b0 - a0):
            ccw = False
        segs.append({"type": "arc",
                     "to": [round(float(x), 4) for x in end],
                     "center": [round(float(x), 4) for x in ctr],
                     "ccw": ccw})
    if not segs:
        return None
    start_pt = segs[-1]["to"]
    return segs, [float(x) for x in start_pt]
