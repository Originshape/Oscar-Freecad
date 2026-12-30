"""Inclined planar walls of a prismatic part: an EDGE BEVEL, i.e. a wedge cut along one host edge.

The survey reports a planar region that is neither a plate face nor a wall as ``unmodelled_tilted_faces``
(measured on a real scan: a 15 deg inclined bottom wall of 756 mm2, the last 1.5 mm of deviation). This module
decides whether such a region is one native feature and measures it:

* the region's facets give its boundary loop; the loop's convex hull, simplified, must be a QUADRILATERAL
  whose two long sides are parallel (the ``hinge`` side and the ``far`` side) and whose two short sides are
  the ends;
* one long side lies on a WALL of the host (plane F1) and the other on a PLATE FACE (F2), and F1 is
  perpendicular to F2; their intersection is the host edge ``E`` the bevel runs along;
* the inclined plane ``P`` meets F1 in the hinge line and F2 in the far line; both are parallel to E;
* each end side lies in the plane through the hinge corner, the far corner and the point where the
  section through the far corner meets E — that plane is the end face, and the end face is a right
  triangle of legs ``c`` (in the plane of F1... its base) and ``b`` (the rise along F2).

The wedge is built natively in one of three ways, decided on MEASURED evidence:

* ``draft`` - the ends lean at the wall's own angle (the designer's cut tapers uniformly): a rectangle on
  the face the wall rises from (the hinge line to beyond the host edge) and one ``pocket`` with a taper
  angle of the measured depth. FreeCAD 1.1.4 measured: a -75 deg taper of a 2.0 mm deep pocket shifts each
  wall 7.46 mm, exactly the scan. The cut's overrun leaves the part, so the face it runs to must be the
  part's base or far face; anything else is reported.
* ``pocket`` - the ends are perpendicular to the wall: the end triangle sketched on one end face and
  pocketed the length of the wall (true planar faces).

Which side of the face is material is read from the scan - its own inside test at the wedge's corner, or
the facets' winding calibrated on the base face - and when neither tells, the face is reported. A wall
that stands in the corner as material (a ramp or a gusset) is reported too: the prismatic plan cannot
leave room for it. Which of
the two host faces the wall rises from is not assumed either: the wedge is measured both ways round and
the drafted cut is the one whose ends lean at the wall's angle. (A ruled loft between the two end
triangles was tried first: PartDesign refuses point sections, a line-to-rectangle loft is invalid, and
between mirrored end triangles the kernel pairs the vertices unreliably - 0 to 525 mm3 for a 750 mm3
wedge, whichever way the sketches are oriented.)

The outline is re-measured on a section clear of every wall before the base sketch is fitted (a section inside
the wall's depth reads the inclined face as the edge of the part: measured on a real scan, 0.39 mm high).

Nothing is assumed: every length is measured from the scan, and whatever does not fit this family is returned
with the reason it was not modelled. Deterministic: hull, line and plane fits are closed-form.
"""

import math

import numpy as np

MIN_AREA_MM2 = 20.0          # below this a tilted patch is noise or a sliver, not a wall
MIN_LEG_MM = 0.3             # a bevel leg the scan can resolve
OVERHANG_MM = 0.5          # how far a cut is carried past the part, wherever nothing lies beyond it


def _unit(x):
    x = np.asarray(x, dtype=float)
    length = float(np.linalg.norm(x))
    return x / length if length > 1e-12 else x


def _angle_deg(a, b):
    return math.degrees(math.acos(min(1.0, abs(float(np.dot(_unit(a), _unit(b)))))))


def _fit_line(pts):
    """(point, direction) of the least-squares line through ``pts`` (n, 3)."""
    centre = pts.mean(axis=0)
    _u, _s, vt = np.linalg.svd(pts - centre, full_matrices=False)
    return centre, _unit(vt[0])


def _fit_plane(pts):
    """(point, unit normal) of the least-squares plane through ``pts`` (n, 3)."""
    centre = pts.mean(axis=0)
    _u, _s, vt = np.linalg.svd(pts - centre, full_matrices=False)
    return centre, _unit(vt[-1])


def _hull(points):
    """Indices of the convex hull of 2-D ``points`` (counter-clockwise, monotone chain)."""
    order = sorted(range(len(points)), key=lambda i: (points[i][0], points[i][1]))
    if len(order) <= 3:
        return order

    def cross(o, a, b):
        return ((points[a][0] - points[o][0]) * (points[b][1] - points[o][1])
                - (points[a][1] - points[o][1]) * (points[b][0] - points[o][0]))

    lower, upper = [], []
    for i in order:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], i) <= 0:
            lower.pop()
        lower.append(i)
    for i in reversed(order):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], i) <= 0:
            upper.pop()
        upper.append(i)
    return lower[:-1] + upper[:-1]


def _rdp(points, tol):
    """Indices of ``points`` (an OPEN polyline) after Douglas-Peucker simplification; both ends are kept."""
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last - first < 2:
            continue
        a, b = points[first], points[last]
        d = b - a
        seg = points[first + 1:last]
        if float(d @ d) > 1e-24:
            dist = np.abs((seg - a)[:, 0] * d[1] - (seg - a)[:, 1] * d[0]) / math.sqrt(float(d @ d))
        else:
            dist = np.hypot(*(seg - a).T)
        worst = int(np.argmax(dist))
        if float(dist[worst]) > tol:
            keep[first + 1 + worst] = True
            stack.append((first, first + 1 + worst))
            stack.append((first + 1 + worst, last))
    return [i for i, k in enumerate(keep) if k]


def _rdp_closed(points, tol):
    """Indices of the vertices of a CLOSED polygon after Douglas-Peucker simplification. A closed polygon has
    no natural ends: the two vertices farthest apart anchor it (for a convex outline, its opposite corners)
    and each open chain between them is simplified. (Anchoring it at an arbitrary vertex would keep a
    collinear point of a side as a 'corner': measured on a rectangle whose first hull vertex was a side
    point, by float32 noise in x.) Deterministic."""
    p = np.asarray(points, dtype=float)
    n = len(p)
    if n <= 3:
        return list(range(n))
    d2 = ((p[:, None, :] - p[None, :, :]) ** 2).sum(axis=2)
    i, j = np.unravel_index(int(np.argmax(d2)), d2.shape)
    if i > j:
        i, j = j, i
    chains = (list(range(i, j + 1)), list(range(j, n)) + list(range(0, i + 1)))
    keep = {int(i), int(j)}
    for chain in chains:
        keep.update(chain[t] for t in _rdp(p[chain], tol))
    return sorted(keep)


def _vertex_ids(points):
    """A canonical index per vertex POSITION (coincident points get one id): a repaired mesh may keep two
    indices for one corner, and an edge whose two facets use different indices would not count as shared."""
    _keys, inverse = np.unique(np.round(np.asarray(points, dtype=float), 4), axis=0, return_inverse=True)
    return np.asarray(inverse, dtype=int).reshape(-1)


def _loops(points, facets, facet_ids):
    """Vertex loops (canonical ids) along the boundary of the facet set ``facet_ids``: the edges used by
    exactly one facet of the set, chained through canonical vertex ids. Every edge is consumed once, so a
    branching outline cannot make the walk repeat; the loops are returned longest first."""
    ids = _vertex_ids(points)
    # a representative ORIGINAL index per canonical id: the loops are returned in the points' own indices
    rep = np.zeros(int(ids.max()) + 1, dtype=int)
    rep[ids] = np.arange(len(ids))
    counts = {}
    for f in facet_ids:
        a, b, c = (int(ids[int(facets[f][k])]) for k in range(3))
        for p, q in ((a, b), (b, c), (c, a)):
            key = (p, q) if p < q else (q, p)
            counts[key] = counts.get(key, 0) + 1
    edges = {edge for edge, count in counts.items() if count == 1}
    adjacent = {}
    for p, q in edges:
        adjacent.setdefault(p, set()).add(q)
        adjacent.setdefault(q, set()).add(p)
    loops = []
    for start in list(adjacent):
        for first in list(adjacent[start]):
            if (min(start, first), max(start, first)) not in edges:
                continue                       # consumed by an earlier loop
            loop, cur = [start], first
            edges.discard((min(start, cur), max(start, cur)))
            while cur != start:
                loop.append(cur)
                step = next((w for w in adjacent[cur]
                             if (min(cur, w), max(cur, w)) in edges), None)
                if step is None:
                    break                       # an open chain (a mesh boundary)
                edges.discard((min(cur, step), max(cur, step)))
                cur = step
            loops.append(loop)
    loops.sort(key=len, reverse=True)
    return [[int(rep[c]) for c in loop] for loop in loops]


def _plane_line(p1, n1, p2, n2):
    """(point, unit direction) of the intersection line of two planes ``n1 . x = n1 . p1`` and
    ``n2 . x = n2 . p2``; direction = n1 x n2. A point on the line is
    ``((c1 n2 - c2 n1) x d) / |d|^2`` with ``d`` the UNNORMALISED cross product (a normalised ``d`` there
    scales the point by 1/|d|: measured, a 15 deg plane met z = 0 at y = 17.47 instead of 4.5)."""
    raw = np.cross(n1, n2)
    den = float(raw @ raw)
    if den < 1e-16:
        return None, None
    c1, c2 = float(p1 @ n1), float(p2 @ n2)
    base = np.cross(c1 * n2 - c2 * n1, raw) / den
    return base, _unit(raw)


def _tri_area(a, b, c):
    return 0.5 * float(np.linalg.norm(np.cross(b - a, c - a)))


def _facet_normal(points, facets, ids):
    """``(mean unit normal, agreement)`` of the facets ``ids`` by the scan's own vertex order, or ``None``
    when there is nothing to read. ``agreement`` is the fraction of facets that agree with the mean."""
    ids = sorted(int(i) for i in ids or ())
    if not ids:
        return None
    tri = points[np.asarray(facets, dtype=int)[ids]]
    raw = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    length = np.linalg.norm(raw, axis=1)
    keep = length > 1e-12
    if not keep.any():
        return None
    unit = raw[keep] / length[keep][:, None]
    mean = unit.sum(axis=0)
    size = float(np.linalg.norm(mean))
    if size < 1e-9:
        return None
    mean = mean / size
    return mean, float((unit @ mean > 0).mean())


def _orientation(points, facets, regions, frame, tol):
    """``1`` when the scan's facets wind outward (their normals point out of the material), ``-1`` when
    they wind inward, ``None`` when it cannot be told. Read off a face lying in the base or the far plane,
    where the outward direction is known: the survey's own plane normals are canonicalised into a
    half-space and carry no material side."""
    n = _unit(frame["n"])
    origin = np.asarray(frame["origin"], dtype=float)
    thickness = float(frame["thickness"])
    for r in regions:
        rn = _unit(r["normal"])
        if abs(float(rn @ n)) < math.cos(math.radians(5.0)) or not r.get("_idx"):
            continue
        d = float((np.asarray(r["point"], dtype=float) - origin) @ n)
        expected = -n if abs(d) <= tol else (n if abs(d - thickness) <= tol else None)
        if expected is None:
            continue
        got = _facet_normal(points, facets, r["_idx"])
        if got is None or got[1] < 0.9:
            continue
        dot = float(got[0] @ expected)
        if abs(dot) > 0.9:
            return 1 if dot > 0 else -1
    return None


def _meet(line, plane_p, plane_n):
    """The point where a line ``(point, direction)`` meets a plane, or ``None`` when they are parallel."""
    base, d = line
    den = float(d @ plane_n)
    if abs(den) < 1e-9:
        return None
    return base + float((plane_p - base) @ plane_n) / den * d


def inside_test(points, facets):
    """A point-in-mesh test of the scan, as a callable ``inside(point) -> bool``: the generalised winding
    number of the closed, consistently wound mesh - Van Oosterom & Strackee's solid-angle formula summed
    over every triangle - with ``|w| > 1/2`` reading as inside. FreeCAD 1.1.4's ``Mesh.Mesh`` has no
    ``isInside`` (measured: AttributeError), and nothing here may depend on the kernel. Closed-form and
    deterministic; on an open mesh the number is only approximately whole, so keep probes clear of faces."""
    P = np.asarray(points, dtype=float)
    T = np.asarray(facets, dtype=int).reshape(-1, 3)
    A, B, C = P[T[:, 0]], P[T[:, 1]], P[T[:, 2]]

    def inside(q):
        a, b, c = A - q, B - q, C - q
        la, lb, lc = (np.linalg.norm(a, axis=1), np.linalg.norm(b, axis=1), np.linalg.norm(c, axis=1))
        numerator = np.einsum("ij,ij->i", a, np.cross(b, c))
        denominator = (la * lb * lc + np.einsum("ij,ij->i", a, b) * lc
                       + np.einsum("ij,ij->i", b, c) * la + np.einsum("ij,ij->i", c, a) * lb)
        omega = 2.0 * np.arctan2(numerator, denominator)
        return abs(float(omega.sum()) / (4.0 * math.pi)) > 0.5
    return inside


def find_edge_bevels(survey, points, facets, frame, sigma=0.0, trace=None, inside=None):
    """Inclined planar regions that are an edge bevel.

    ``survey``: the survey (``regions`` with ``_idx``, ``type``, ``normal``, ``point``, ``area_mm2``);
    ``points`` (m, 3), ``facets`` (k, 3): the work mesh; ``frame``: ``{"origin", "n", "thickness"}`` of the
    plate (``n`` from the base face toward the far face); ``sigma``: the scan's noise estimate (mm);
    ``inside(point) -> bool``: the scan's own test of whether a point is in the material (``inside_test``).
    It decides which side of the inclined face is material, where the part ends and where a host face has
    material beyond it; without it the facets' winding is used for the first and the rest stays exact, and
    when neither tells, the face is reported.
    Returns ``(bevels, rejects)``: each bevel carries its measured geometry and the two end triangles; each
    reject names the region (area and point) and why it is not a bevel. The planner decides what a reject
    means: a face a built chamfer covers is modelled, any other is reported as unmodelled."""
    n = _unit(frame["n"])
    origin = np.asarray(frame["origin"], dtype=float)
    thickness = float(frame["thickness"])
    tol = min(0.6, max(0.12, 4.0 * float(sigma or 0.0)))
    regions = [r for r in (survey.get("regions") or []) if r.get("type") == "plane"
               and r.get("normal") is not None and r.get("point") is not None]
    # The host faces an inclined wall can run between, as ``(kind, point, normal, facet ids)``: the
    # part's base and far planes, the vertical planar faces of the part (a side wall, the end of a rib, a
    # pocket's wall) and the faces parallel to the plate (a floor, a step, a ledge). Base and far lead the
    # list, so a region's face lying in one of them is kept as that plane.
    plate_faces = [("base", origin, -n, None), ("far", origin + thickness * n, n, None)]
    plate_faces += [("face", np.asarray(r["point"], dtype=float), _unit(r["normal"]), r.get("_idx")) for r in regions
                    if math.degrees(math.asin(min(1.0, abs(float(_unit(r["normal"]) @ n))))) >= 85.0
                    and float(r.get("area_mm2") or 0.0) >= MIN_AREA_MM2]
    walls = [("wall", np.asarray(r["point"], dtype=float), _unit(r["normal"]), r.get("_idx")) for r in regions
             if math.degrees(math.asin(min(1.0, abs(float(_unit(r["normal"]) @ n))))) < 5.0]
    hosts = plate_faces + walls
    orient = _orientation(points, facets, regions, frame, tol)
    tilted = []
    for r in regions:
        area = float(r.get("area_mm2") or 0.0)
        rn = _unit(r["normal"])
        tilt = math.degrees(math.asin(min(1.0, abs(float(rn @ n)))))
        if area < MIN_AREA_MM2 or not 10.0 <= tilt <= 80.0:
            continue
        tilted.append(r)
    # coplanar pieces of one face -> one region
    groups = []
    for r in tilted:
        rn = _unit(r["normal"])
        rp = np.asarray(r["point"], dtype=float)
        for g in groups:
            if abs(float(rn @ g["normal"])) > math.cos(math.radians(0.5)) \
                    and abs(float((rp - g["point"]) @ g["normal"])) <= max(0.1, 2.0 * tol):
                g["idx"].update(int(i) for i in r.get("_idx") or ())
                g["area"] += float(r.get("area_mm2") or 0.0)
                g["regions"].append(r)
                break
        else:
            groups.append({"normal": rn, "point": rp, "idx": set(int(i) for i in r.get("_idx") or ()),
                           "area": float(r.get("area_mm2") or 0.0), "regions": [r]})
    def say(*a):
        if trace is not None:
            trace.append(" ".join(str(x) for x in a))

    bevels, rejects = [], []
    for g in groups:
        say(f"region area {g['area']:.1f} tol {tol:.3f} normal {np.round(g['normal'], 4).tolist()} point {np.round(g['point'], 3).tolist()}")
        if not g["idx"]:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]], "reason": "the region carries no facet indices"})
            continue
        loops = _loops(points, facets, g["idx"])
        # every boundary loop: the face's outline, and any hole in it (a face the survey returned in pieces
        # has one loop per piece)
        loop = [i for part in loops for i in part]
        if len(loop) < 4:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]], "reason": "the region's boundary is not a loop"})
            continue
        pts = points[loop]                                            # (m, 3) boundary points
        _where = {orig: k for k, orig in enumerate(loop)}
        loop_parts = [[_where[i] for i in part] for part in loops]  # the loops as positions in pts
        allpts = points[np.unique(facets[sorted(g["idx"])].reshape(-1))]
        p0, pn = _fit_plane(allpts)
        say("fit plane point", np.round(p0, 3).tolist(), "normal", np.round(pn, 4).tolist(), "region plane point",
            np.round(g["point"], 3).tolist(), "normal", np.round(g["normal"], 4).tolist(), "n pts", len(allpts),
            "n facets", len(g["idx"]), "facet ids", sorted(g["idx"])[:12])
        # orient P's normal away from the material: toward the side the region's own normal points
        if float(pn @ g["normal"]) < 0:
            pn = -pn
        # 2-D frame of P: x along the longest boundary spread
        centre, xdir = _fit_line(pts)
        xdir = _unit(xdir - float(xdir @ pn) * pn)
        ydir = np.cross(pn, xdir)
        flat = np.stack([(pts - centre) @ xdir, (pts - centre) @ ydir], axis=1)
        hull = _hull(flat)
        if len(hull) < 3:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]], "reason": "degenerate outline"})
            continue
        # The sampling sets what an outline can resolve: a corner cannot be placed finer than about one mesh
        # edge, so the simplification tolerance is one and a half edges. Where the survey could not return
        # a face's corner triangles (a near-tangent junction, measured: an inclined face meeting its wall at
        # 165 deg; or noise on small triangles), the outline arrives with that corner cut by an edge or
        # two; the tolerance removes the two spurious corners. Nothing measurable is then taken from the outline's points: each side's
        # line is fitted through the points clear of the corners, and every corner of the wedge is the
        # intersection of measured lines and planes.
        region_tri = points[facets[sorted(g["idx"])]]
        mean_edge = float(np.linalg.norm(region_tri - np.roll(region_tri, -1, axis=1), axis=2).mean())
        # ... and never more than a quarter of the outline's narrowest span: a wall narrower than a few
        # mesh edges must keep its corners (measured on the owner's Base.STL: a 7.8 mm wall on a mesh of
        # several-millimetre triangles collapsed to two corners at 1.5 edges)
        _u, _s, _vt = np.linalg.svd(flat[hull] - flat[hull].mean(axis=0), full_matrices=False)
        narrow = float(np.ptp(flat[hull] @ _vt[1]))
        rdp_tol = max(0.15, 3.0 * tol, min(1.5 * mean_edge, 0.25 * narrow))
        corners = [hull[c] for c in _rdp_closed(flat[hull], rdp_tol)]
        say("loops", [len(x) for x in loops], "hull", len(hull),
            "corners", [tuple(round(c, 2) for c in flat[c]) for c in corners], "mean edge", round(mean_edge, 3),
            "rdp tol", round(rdp_tol, 3), "narrow span", round(narrow, 3), "corners xyz", [np.round(pts[c], 2).tolist() for c in corners])
        if len(corners) != 4:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": f"the outline has {len(corners)} corners, not the 4 of a bevel face"})
            continue
        quad = pts[corners]                                           # 4 x 3, in order
        outline_area = _tri_area(quad[0], quad[1], quad[2]) + _tri_area(quad[2], quad[3], quad[0])
        if outline_area > 1.5 * float(g["area"]) + 25.0:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": f"the outline spans {outline_area:.0f} mm2 but the region has "
                                      f"{g['area']:.0f} mm2 of facets: separate faces, not one wall"})
            continue

        def _off_line(line, samples):
            base_p, direction = line
            rel = samples - base_p
            return np.linalg.norm(rel - (rel @ direction)[:, None] * direction, axis=1)

        def side(k):
            """``(indices, inner, line)`` of outline side ``k`` (corner ``k`` to corner ``k + 1``): its
            boundary points, those of them clear of both corners (beyond one mesh edge) that lie on its
            line, and that line. The points are the chain of the boundary loop that holds both corners -
            the shorter way round, whichever way the loop runs; where no one loop does (a face the survey
            returned in pieces), they are taken from every loop by position. The line is fitted robustly:
            one pass drops the points off it, so a notch where facets were lost neither bends the side
            nor turns it away from its host face."""
            ca, cb = corners[k], corners[(k + 1) % 4]
            a, b = pts[ca], pts[cb]
            d = _unit(b - a)
            length = float(np.linalg.norm(b - a))

            def along(t):
                return float((pts[t] - a) @ d)
            idxs = None
            for part in loop_parts:
                if ca in part and cb in part:
                    ia, ib = part.index(ca), part.index(cb)
                    forward = part[ia:ib + 1] if ia < ib else part[ia:] + part[:ib + 1]
                    backward = part[ib:ia + 1] if ib < ia else part[ib:] + part[:ia + 1]

                    def length_of(idxs_):
                        return sum(float(np.linalg.norm(pts[idxs_[t + 1]] - pts[idxs_[t]]))
                                   for t in range(len(idxs_) - 1))
                    idxs = forward if length_of(forward) <= length_of(backward) else backward
                    break
            if idxs is None:
                idxs = [t for t in range(len(pts))
                        if -2.5 * tol <= along(t) <= length + 2.5 * tol
                        and float(np.linalg.norm((pts[t] - a) - along(t) * d)) <= 2.5 * tol]
            inner = [t for t in idxs if mean_edge < along(t) < length - mean_edge] or idxs
            line = _fit_line(pts[inner])
            off = _off_line(line, pts[inner])
            keep = off <= max(0.3, 2.5 * tol)
            if keep.any() and not keep.all():
                inner = [t for t, k_ in zip(inner, keep) if k_]
                line = _fit_line(pts[inner])
            return idxs, inner, line
        sides = [side(k) for k in range(4)]
        lines = [line for _idxs, _inner, line in sides]                  # each side's fitted line
        lengths = [float(np.linalg.norm(pts[corners[(k + 1) % 4]] - pts[corners[k]])) for k in range(4)]
        pair = None
        for i, j in ((0, 2), (1, 3)):
            ang = _angle_deg(lines[i][1], lines[j][1])
            if ang <= 3.0 and (pair is None or min(lengths[i], lengths[j]) > pair[0]):
                pair = (min(lengths[i], lengths[j]), i, j)
        if pair is None:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "no two opposite sides of the outline are parallel"})
            continue
        _score, i, j = pair
        ends = [k for k in range(4) if k not in (i, j)]

        def on_host(k):
            """The faces outline side ``k`` lies in (its line parallel to a face and its points clear of the
            corners on that face, within the tolerance): ``(kind, point, normal, facet ids)``, one entry
            per distinct plane."""
            d = lines[k][1]
            hits = []
            for kind, hp, hn, idx in hosts:
                if abs(float(d @ hn)) <= math.sin(math.radians(3.0)) \
                        and max(abs(float((pts[t] - hp) @ hn)) for t in sides[k][1]) <= 2.5 * tol:
                    if any(abs(float(hn @ kept[2])) > math.cos(math.radians(1.0))
                           and abs(float((hp - kept[1]) @ hn)) <= tol for kept in hits):
                        continue
                    hits.append((kind, hp, hn, idx))
            return hits

        def inward_normal(kind, hp, hn, idx):
            """The normal of a host face that points INTO the material: known for the base and far
            planes; for one of the part's own faces, read with the scan's own inside test half a
            millimetre either side of it; without that test, from its facets' winding when the scan is
            consistently wound, else toward the middle of the plate."""
            if kind == "base":
                return n
            if kind == "far":
                return -n
            if inside is not None:
                try:
                    plus, minus = bool(inside(hp + 0.3 * hn)), bool(inside(hp - 0.3 * hn))
                    if plus and not minus:
                        return hn
                    if minus and not plus:
                        return -hn
                except Exception:  # noqa: BLE001 - undecidable: the winding is the fallback
                    pass
            got = _facet_normal(points, facets, idx) if idx else None
            if orient and got is not None and got[1] >= 0.9 and abs(float(got[0] @ hn)) > 0.9:
                return -orient * got[0]
            middle = origin + 0.5 * thickness * n
            return hn if float((middle - hp) @ hn) > 0 else -hn
        def end_plane(k):
            """The plane ``(point, unit normal)`` of the end face along outline side ``k``, or ``None``
            when the scan shows none (a rounded, damaged or open end). The survey's own plane regions are
            read first - the end face is a planar face of the part, and the side's points lie in it - else
            the facets outside the inclined face along the side, when they agree on one plane."""
            inner = pts[sides[k][1]]
            best = None
            for r in regions:
                ids = r.get("_idx")
                if not ids or g["idx"].intersection(int(i) for i in ids):
                    continue                     # the inclined face itself is no end face
                rn = _unit(r["normal"])
                rp = np.asarray(r["point"], dtype=float)
                if max(abs(float((x - rp) @ rn)) for x in inner) > max(3.0 * tol, 0.3):
                    continue
                verts = points[np.unique(facets[list(ids)].reshape(-1))]
                touch = sum(1 for x in pts[sides[k][0]]
                            if float(np.linalg.norm(verts - x, axis=1).min()) <= 0.05)
                if best is None or touch > best[0]:
                    best = (touch, ids)
            if best is not None:
                return _fit_plane(points[np.unique(facets[list(best[1])].reshape(-1))])
            at = [set(int(f) for f in np.flatnonzero(
                np.isin(facets, np.flatnonzero(np.linalg.norm(points - pts[t], axis=1) <= 0.05)).any(axis=1)))
                for t in sides[k][0]]
            outside = set()
            for i in range(len(at)):
                for j in range(i + 1, len(at)):
                    outside.update(f for f in at[i] & at[j] if f not in g["idx"])
            if not outside:                       # no two points of the side share a facet
                for incident in at:
                    outside.update(f for f in incident if f not in g["idx"])
            ids_f = sorted(outside)
            if not ids_f:
                return None
            tri_f = points[facets[ids_f]]
            raw = np.cross(tri_f[:, 1] - tri_f[:, 0], tri_f[:, 2] - tri_f[:, 0])
            unit = raw / np.maximum(np.linalg.norm(raw, axis=1)[:, None], 1e-12)
            mean = unit.sum(axis=0)
            size = float(np.linalg.norm(mean))
            if size < 1e-9:
                return None
            agree = unit @ (mean / size) > math.cos(math.radians(3.0))
            if not agree.any():
                return None
            verts = points[np.unique(facets[[ids_f[q] for q in np.flatnonzero(agree)]].reshape(-1))]
            pe, ne = _fit_plane(verts)
            if float(np.sqrt((((verts - pe) @ ne) ** 2).mean())) > tol:
                return None
            return pe, ne
        hi, hj = on_host(i), on_host(j)
        say("side dirs", [np.round(l[1], 3).tolist() for l in lines], "hosts of i/j", [[h[0] for h in hi], [h[0] for h in hj]],
            "nearest hosts", sorted((round(abs(float(lines[k][1] @ hn)), 3),
                                     round(max(abs(float((pts[t] - hp) @ hn)) for t in sides[k][1]), 3), kind)
                                    for k in (i, j) for kind, hp, hn, idx in hosts)[:8])
        pairs = [(a, b) for a in hi for b in hj if abs(float(a[2] @ b[2])) <= 0.03]
        if not pairs:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the inclined face does not run between two perpendicular faces of the "
                                      "part (a plate face and a wall)"})
            continue
        (ka, fap, fan, ia), (kb, fbp, fbn, ib) = pairs[0]
        base_e, e = _plane_line(fap, fan, fbp, fbn)            # the host edge E
        la = _plane_line(p0, pn, fap, fan)                     # the side of P in face A
        lb = _plane_line(p0, pn, fbp, fbn)                     # the side of P in face B
        if base_e is None or la[0] is None or lb[0] is None:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]], "reason": "degenerate plane intersection"})
            continue
        if max(_angle_deg(la[1], e), _angle_deg(lb[1], e)) > 3.0:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the inclined face's long sides are not parallel to the host edge"})
            continue
        # The end faces are MEASURED, not assumed: the plane of the scan's end face at each end of the
        # wall, and with it the end triangle - its corner C on the host edge E, its corner U in face A and
        # its corner W in face B, each the intersection of that plane with a measured line. (Measured on a
        # real scan: the ends were drafted 15 deg like the wall itself, where the outline alone suggests
        # vertical planes.)
        triangles, end_planes, end_problem = [], [], None
        for k in ends:
            plane = end_plane(k)
            if plane is None:
                end_problem = (f"the scan shows no single planar face at the end of the inclined wall near "
                              f"{np.round(pts[corners[k]], 1).tolist()} - the end is rounded, damaged or open")
                break
            p_end, n_end = plane
            if abs(float(e @ n_end)) < math.sin(math.radians(5.0)):
                end_problem = "an end face of the inclined wall is parallel to the host edge"
                break
            C = _meet((base_e, e), p_end, n_end)
            U = _meet(la, p_end, n_end)
            W_ = _meet(lb, p_end, n_end)
            if C is None or U is None or W_ is None \
                    or min(float(np.linalg.norm(U - C)), float(np.linalg.norm(W_ - C))) < MIN_LEG_MM:
                end_problem = "an end face of the inclined wall meets the host edge at a degenerate corner"
                break
            triangles.append((U, C, W_))
            end_planes.append(plane)
        if end_problem is not None:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]], "reason": end_problem})
            continue
        A, B = triangles[0][0], triangles[1][0]                # the side's corners in face A
        A2, B2 = triangles[0][2], triangles[1][2]              # the side's corners in face B
        # legs, each end: the end face is a right triangle (the host faces are perpendicular) with one
        # side in face A and one in face B
        legs = [(float(np.linalg.norm(U - C)), float(np.linalg.norm(W_ - C))) for U, C, W_ in triangles]
        base = 0.5 * (legs[0][0] + legs[1][0])                 # the side in face A
        rise = 0.5 * (legs[0][1] + legs[1][1])                 # the side in face B
        hinge_a, hinge_b = float(abs((B - A) @ e)), float(abs((B2 - A2) @ e))   # per face's side
        if min(base, rise) < MIN_LEG_MM or max(hinge_a, hinge_b) < max(4.0 * MIN_LEG_MM, 2.0 * min(base, rise)):
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": f"legs {base:.2f} x {rise:.2f} mm or hinge length "
                                      f"{max(hinge_a, hinge_b):.2f} mm "
                                      "are below what the scan resolves"})
            continue
        # every boundary point must lie on one of the faces of the wedge (within tolerance)
        worst = 0.0
        for x in pts:
            dists = [abs(float((x - p0) @ pn)), abs(float((x - fap) @ fan)), abs(float((x - fbp) @ fbn))]
            for U, C, W_ in triangles:
                dists.append(abs(float((x - U) @ _unit(np.cross(C - U, W_ - U)))))
            worst = max(worst, min(dists))
        if worst > 2.5 * tol:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": f"the face's boundary leaves the wedge by {worst:.2f} mm "
                                      "(an end face is not planar, or the face is incomplete)"})
            continue
        if max(abs(legs[0][k] - legs[1][k]) for k in range(2)) > 3.0 * tol:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the two ends of the face are not alike"})
            continue
        # Which side of the face is material: a point just inside the wedge, on the host edge's side of
        # the face, read with the scan's own inside test; else from the facets' winding (calibrated on the
        # base face); else it cannot be told and the face is reported, not guessed.
        U0, C0, W0 = triangles[0]
        probe = 0.5 * (C0 + triangles[1][1]) + 0.3 * min(base, rise) * (_unit(U0 - C0) + _unit(W0 - C0))
        material = None
        if inside is not None:
            try:
                material = bool(inside(probe))
            except Exception:  # noqa: BLE001 - the facets' winding is the fallback
                material = None
        if material is None and orient:
            got = _facet_normal(points, facets, g["idx"])
            if got is not None and got[1] >= 0.9:
                material = bool(float((probe - p0) @ got[0]) * orient < 0)
        if material is None:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the scan does not show which side of the inclined face is material "
                                      "(it is not closed and its facets are not consistently wound)"})
            continue
        if material:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the inclined wall stands in the corner as material (a ramp or a gusset "
                                      "between a plate face and a wall): the prismatic plan cannot leave room "
                                      "for it - not implemented"})
            continue
        # Where the wall's ends lie: at the part's own boundary (nothing of the part lies beyond the end
        # face, inside the wedge's cross-section) or inside the material (a free-standing end face). A cut
        # that ends ON an existing face runs along it by a micrometre on a noisy scan and leaves degenerate
        # faces (measured: a bottom face under the wedge, facing the wrong way, 3 mm from the scan), so it
        # is carried past the part where nothing lies beyond. Three probes per end, just inside the wedge's
        # cross-section, read with the scan's own inside test; undecidable keeps the exact end.
        beyond = [True, True]
        if inside is not None:
            sign = 1.0 if float((B - A) @ e) > 0 else -1.0
            for k, (U, C, W_) in enumerate(triangles):
                centre = (U + C + W_) / 3.0
                outward = -sign * e if k == 0 else sign * e
                hits = False
                for corner in (U, C, W_):
                    try:
                        hits = hits or bool(inside(corner + 0.2 * (centre - corner)
                                                   + (OVERHANG_MM + 0.1) * outward))
                    except Exception:  # noqa: BLE001 - undecidable: keep the exact end
                        hits = True
                beyond[k] = hits
        # Beyond each HOST face, inside the wedge's cross-section: is there material? The end triangle's
        # leg in that face's plane then becomes a NEW face of the part (nothing to run along), and the cut
        # must stop exactly at the face (measured: on a diagonal notch the vertical host face has material
        # on its far side, and carrying the cut past it removed 1.25 mm of it). Where nothing lies beyond,
        # the face is the part's own outer face and the cut is carried past it. Probes along each leg at
        # both ends and in between, just inside the cross-section and just beyond the face.
        host_beyond = [False, False]          # [face A, face B]
        if inside is not None:
            mids = [0.5 * (triangles[0][k] + triangles[1][k]) for k in range(3)]     # between the two ends
            for U, C, W_ in (triangles[0], tuple(mids), triangles[1]):
                away_a = -_unit(W_ - C)       # beyond face A: away from the triangle, out of face A's plane
                away_b = -_unit(U - C)        # beyond face B
                for f in (0.25, 0.5, 0.75):
                    for side, q in ((0, U + f * (C - U) + (OVERHANG_MM + 0.1) * away_a),
                                    (1, C + f * (W_ - C) + (OVERHANG_MM + 0.1) * away_b)):
                        try:
                            host_beyond[side] = host_beyond[side] or bool(inside(q))
                        except Exception:  # noqa: BLE001 - undecidable: keep the exact face
                            host_beyond[side] = True
        say("beyond ends", beyond, "material beyond host faces", host_beyond)
        # How the wedge is cut natively is decided on measured evidence, never assumed - not even which
        # host face the wall rises from. The wedge is measured both ways round (order 0: face A carries
        # the hinge, order 1: face B does). A drafted cut is the one whose end faces lean at the wall's own
        # angle. End faces perpendicular to the host edge make a prism: the end triangle, pocketed.
        per_end = [(abs(float((W_ - C) @ fan)), abs(float((W_ - C) @ e)), float((W_ - C) @ e),
                    abs(float((U - C) @ fbn)), abs(float((U - C) @ e)), float((U - C) @ e))
                   for U, C, W_ in triangles]
        to_b = float((B - A) @ e) > 0
        ways = []
        for k in (0, 1):
            depth_k = 0.5 * sum(pe[3 * k] for pe in per_end)
            run_k = 0.5 * sum(pe[3 * k + 1] for pe in per_end)
            legs_k = (base, rise) if k == 0 else (rise, base)
            toward = ((per_end[0][3 * k + 2] > 0) == to_b) and ((per_end[1][3 * k + 2] > 0) == (not to_b))
            ways.append({"depth": depth_k, "run": run_k, "base": legs_k[0], "rise": legs_k[1], "toward": toward,
                         "taper": math.degrees(math.atan(run_k / depth_k)) if depth_k > 1e-9 else 90.0,
                         "wall": math.degrees(math.atan(legs_k[0] / depth_k)) if depth_k > 1e-9 else 90.0})
        ends_square = all(abs(float(end_planes[k][1] @ e)) > math.cos(math.radians(1.0)) for k in (0, 1))
        draft = None
        if not ends_square:
            draft = next((k for k in (0, 1) if ways[k]["toward"]
                          and min(ways[k]["depth"], ways[k]["run"]) >= MIN_LEG_MM
                          and abs(ways[k]["taper"] - ways[k]["wall"]) <= 0.75), None)
        if ends_square:
            kind, order = "pocket", 0
        elif draft is None:
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the ends of the inclined wall are neither perpendicular to it nor drafted "
                                      "like it (measured end planes kept) - no native construction is implemented "
                                      "for that end geometry"})
            continue
        elif (kb if draft == 0 else ka) not in ("base", "far"):     # the face the wall runs to
            rejects.append({"area_mm2": round(g["area"], 1), "point": [round(float(c), 3) for c in g["point"]],
                            "reason": "the ends are drafted like the wall, but the face the wall runs to is not "
                                      "the part's base or far face: the drafted cut's overrun would not leave "
                                      "the material"})
            continue
        else:
            kind, order = "draft", draft
        way = ways[order]
        hinge_len = hinge_a if order == 0 else hinge_b         # the hinge lies on the face it rises from
        say("legs (face A, face B) per end", [tuple(round(x, 3) for x in leg) for leg in legs], "worst", round(worst, 3),
            "material corner side", material, "ends square", ends_square, "ways",
            [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in w.items()} for w in ways])
        say("found: kind", kind, "order", order, "base", round(way["base"], 3), "rise", round(way["rise"], 3),
            "depth", round(way["depth"], 3), "taper", round(way["taper"], 2), "hinge_len", round(hinge_len, 3))
        say("triangles", [[np.round(c, 3).tolist() for c in tri] for tri in triangles], "ends", ends,
            "i,j", (i, j), "ka,kb", (ka, kb), "hinge corners A,B", [np.round(A, 3).tolist(), np.round(B, 3).tolist()])
        if order == 0:
            f1, f2, k1, k2 = (fap, fan, ia), (fbp, fbn, ib), ka, kb
            hinge_line, far_line, tris = la, lb, triangles
            corners_a, corners_b = (A, B), (A2, B2)
        else:
            f1, f2, k1, k2 = (fbp, fbn, ib), (fap, fan, ia), kb, ka
            hinge_line, far_line, tris = lb, la, [(W_, C, U) for U, C, W_ in triangles]
            corners_a, corners_b = (A2, B2), (A, B)
        bevels.append({
            "plane": {"point": p0, "normal": pn},
            "hinge_line": hinge_line, "far_line": far_line, "edge": (base_e, e),
            "f1": (f1[0], f1[1]), "f2": (f2[0], f2[1]),
            "A": corners_a[0], "B": corners_a[1], "A2": corners_b[0], "B2": corners_b[1], "triangles": tris,
            "base": way["base"], "rise": way["rise"], "hinge_len": hinge_len,
            "end_planes": end_planes,
            "kind": kind, "depth": way["depth"], "taper_deg": way["taper"],
            "inward": inward_normal(k1, f1[0], f1[1], f1[2]),
            "side": "material" if material else "void",     # the host edge's side of the face
            "beyond": list(beyond),             # per end: does material lie beyond it? (False: carry past)
            "host_beyond": list(host_beyond),   # per host face [A, B]: material beyond it? (True: stop at it)
            # the base or far plane among the two hosts, if any, and how far the wedge reaches from it (the
            # leg along the other face, which is parallel to the plate's normal): the planner re-measures the
            # outlines of the bands inside that reach on a section clear of the wall
            "face": k2 if k2 in ("base", "far") else k1,
            "face_depth": way["base"] if k2 in ("base", "far") else way["rise"],
            "angle_deg": math.degrees(math.acos(min(1.0, abs(float(pn @ f1[1]))))),
            "face_area_mm2": float(g["area"]),
            "outline_area_mm2": _tri_area(quad[0], quad[1], quad[2]) + _tri_area(quad[2], quad[3], quad[0]),
            "regions": [r.get("point") for r in g["regions"]],
            "tol": tol,
        })
    return bevels, rejects


def bevel_features(bevel, index, param_source):
    """The plan features of one bevel and the parameters they reference (``param_source(text)`` builds a
    parameter's source record; coordinates are expression-bound to the parameters where a number would do).

    ``draft``: a rectangle sketched on the wall (F1) - the hinge line to beyond the host edge, the hinge
    length wide - and a ``pocket`` of the measured depth with a taper angle, so the cut narrows as it goes
    and its three faces inside the part are the wall and the two ends; the pocket's fourth face lies beyond
    the plate face, outside the material.
    ``pocket``: the end triangle (hinge corner, host edge, far corner) sketched on one end face, pocketed
    the length of the wall - true planar faces, as a designer would cut a full-length bevel."""
    bid = f"bevel{index}"
    features = []
    if bevel["kind"] == "draft":
        e = bevel["edge"][1]
        normal = -bevel["inward"]                       # out of the material: the pocket cuts inward
        x_dir = _unit(e)
        y_dir = _unit(np.cross(normal, x_dir))
        origin = bevel["triangles"][0][1]               # a point of the host edge E, which lies in F1
        A, B = bevel["A"], bevel["B"]
        ua, ub = float((A - origin) @ x_dir), float((B - origin) @ x_dir)
        va = float((A - origin) @ y_dir)                # the hinge line's position in the sketch
        over = bevel["depth"] * math.tan(math.radians(bevel["taper_deg"])) + 0.3
        lo, hi = (min(va, 0.0) - over, max(va, 0.0)) if va >= 0 else (min(va, 0.0), max(va, 0.0) + over)
        if ua > ub:
            ua, ub = ub, ua
        len_id, span_id, depth_id, taper_id = (f"{bid}_len", f"{bid}_span", f"{bid}_depth", f"{bid}_taper")
        params = {
            len_id: {"value": round(bevel["hinge_len"], 3),
                     "source": param_source(f"inclined wall length: {bevel['hinge_len']:.2f} mm along the host edge "
                                           "(the two end corners of the hinge line)")},
            span_id: {"value": round(hi - lo, 3),
                      "source": param_source(f"inclined wall span: {bevel['base']:.2f} mm from the hinge line to the "
                                             f"host edge, plus {over - bevel['base']:.2f} mm beyond it so the pocket's "
                                             "far side never cuts inside the part")},
            depth_id: {"value": round(bevel["depth"], 3),
                       "source": param_source(f"inclined wall depth: {bevel['depth']:.2f} mm from the wall to the "
                                              "plate face (the scan's end face)")},
            taper_id: {"value": -round(bevel["taper_deg"], 3),
                       "source": param_source(f"inclined wall taper: {bevel['taper_deg']:.2f} deg from the wall's "
                                              "normal (the wall and both ends lean alike; negative = the cut narrows "
                                              "with depth, FreeCAD's convention)")},
        }
        features.append({"id": f"{bid}_sk", "op": "sketch",
                         "note": f"inclined wall {index}: its footprint on the wall (measured hinge line, "
                                 "hinge length, and past the host edge)",
                         "plane": {"normal": normal.tolist(), "origin": np.asarray(origin).tolist(),
                                   "x_dir": x_dir.tolist()},
                         "profile": {"shape": "rectangle", "width": len_id, "height": span_id,
                                     "center": [round(0.5 * (ua + ub), 4), round(0.5 * (lo + hi), 4)]}})
        features.append({"id": bid, "op": "pocket", "sketch": f"{bid}_sk", "depth": depth_id, "taper": taper_id,
                         "note": f"inclined wall {index}: {bevel['angle_deg']:.1f} deg to the wall, hinge "
                                 f"{bevel['hinge_len']:.1f} mm long, {bevel['base']:.2f} mm deep in the wall's "
                                 f"plane, rising {bevel['depth']:.2f} mm (a drafted pocket)"})
        return params, features
    # ``pocket``: the wall's end triangle, pocketed the length of the wall - a prism with true planar
    # faces. The tool is NOT the bare triangle (hinge corner H, host edge corner C, far corner F): its legs
    # run along the wall and the plate face, and a cut that runs along an existing face by a micrometre
    # (a noisy scan's measured values never agree that closely) leaves degenerate faces behind. The tool is
    # the inclined line carried 0.5 mm past the part wherever nothing of the part lies beyond - per host
    # face, decided by probes in the scan (a host face with material beyond it is a face the cut CREATES:
    # the cut stops exactly at it). Where nothing of the part lies beyond an end, the cut is carried
    # 0.5 mm past that end too.
    base_id, rise_id, len_id = f"{bid}_base", f"{bid}_rise", f"{bid}_len"
    L = f"sqrt({base_id} ^ 2 + {rise_id} ^ 2)"
    past_a, past_b = [not hits for hits in (bevel.get("host_beyond") or (True, True))]
    t = OVERHANG_MM if past_a else 0.0         # how far the inclined line runs past the hinge corner
    u = OVERHANG_MM if past_b else 0.0         # ... past the far corner

    def _d(ref):
        return {"kind": "derived", "ref": ref}
    params = {base_id: {"value": round(bevel["base"], 3),
                        "source": param_source(f"inclined wall base: {bevel['base']:.2f} mm from the hinge "
                                               f"corner to the host edge along the wall (the scan's end face)")},
              rise_id: {"value": round(bevel["rise"], 3),
                        "source": param_source(f"inclined wall rise: {bevel['rise']:.2f} mm from the host edge "
                                               f"to the far corner along the other host face (the scan's end "
                                               "face)")},
              # the tool's corners: the measured triangle's inclined line, carried past the part wherever
              # nothing lies beyond (expression-bound to the measured legs)
              f"{bid}_hx": {"expr": f"0 - {t} * {base_id} / {L}" if past_a else "0",
                            "source": _d("the wall's base and rise: the cut's first corner, on the inclined "
                                         "line past the hinge corner when nothing lies beyond that face")},
              f"{bid}_hy": {"expr": f"0 - {t} * {rise_id} / {L}" if past_a else "0",
                            "source": _d("the wall's base and rise: the cut's first corner, on the inclined "
                                         "line past the hinge corner when nothing lies beyond that face")},
              f"{bid}_fx": {"expr": f"{base_id} + {u} * {base_id} / {L}" if past_b else base_id,
                            "source": _d("the wall's base and rise: the cut's second corner, on the inclined "
                                         "line past the far corner when nothing lies beyond that face")},
              f"{bid}_fy": {"expr": f"{rise_id} + {u} * {rise_id} / {L}" if past_b else rise_id,
                            "source": _d("the wall's base and rise: the cut's second corner, on the inclined "
                                         "line past the far corner when nothing lies beyond that face")},
              f"{bid}_gx": {"expr": f"{base_id} + {2.0 * OVERHANG_MM}" if past_b else base_id,
                            "source": _d("the wall's base: the cut's third corner, past the second host face "
                                         "when nothing lies beyond it, else on it")},
              f"{bid}_gy": {"expr": f"0 - {2.0 * OVERHANG_MM}" if past_a else "0",
                            "source": _d("past the first host face when nothing lies beyond it, else on it")}}
    H, C, F_ = bevel["triangles"][0]
    A, B = bevel["A"], bevel["B"]
    x_dir = _unit(C - H)                       # the base: hinge corner to the host edge corner
    y_dir = _unit(F_ - C)                      # the rise: host edge corner to the far corner (perpendicular)
    # the end face's normal, right-handed with both - there is no freedom left: flipping the normal AND x
    # would keep y, and mirror the triangle out of the part
    normal = _unit(np.cross(x_dir, y_dir))
    along = 1.0 if float((B - A) @ normal) > 0 else -1.0     # +1: the other end lies along the normal
    overrun = [0.0 if hits else OVERHANG_MM for hits in bevel.get("beyond") or (True, True)]
    params[len_id] = {"value": round(bevel["hinge_len"] + overrun[0] + overrun[1], 3),
                      "source": param_source(
                          f"inclined wall length: {bevel['hinge_len']:.2f} mm between its two end faces"
                          + (f", plus {overrun[0]:.1f} mm past the first end and {overrun[1]:.1f} mm past the "
                             f"second, where nothing of the part lies beyond" if any(overrun) else ""))}
    features.append({"id": f"{bid}_sk", "op": "sketch",
                     "note": f"inclined wall {index}: its end face - the measured triangle (hinge corner, host "
                             "edge, far corner), its sides carried past the part wherever nothing lies beyond",
                     "plane": {"normal": normal.tolist(), "origin": np.asarray(H - along * overrun[0] * normal).tolist(),
                               "x_dir": x_dir.tolist()},
                     "profile": {"shape": "profile", "start": [f"{bid}_hx", f"{bid}_hy"],
                                 "segments": [{"type": "line", "to": [f"{bid}_fx", f"{bid}_fy"]},
                                              {"type": "line", "to": [f"{bid}_gx", f"{bid}_gy"]},
                                              {"type": "line", "to": [f"{bid}_hx", f"{bid}_hy"]}]}})
    feat = {"id": bid, "op": "pocket", "sketch": f"{bid}_sk", "depth": len_id,
            "note": f"inclined wall {index}: {bevel['angle_deg']:.1f} deg to the wall, {bevel['hinge_len']:.1f} mm "
                    f"long between square ends, base {bevel['base']:.2f} mm, rise {bevel['rise']:.2f} mm "
                    "(the end triangle, pocketed)"}
    if along > 0:
        # the other end lies along the sketch normal, and a pocket drills AGAINST it (FreeCAD 1.1.4,
        # measured: "pocket cut nothing" when the cut ran the other way)
        feat["invert"] = True
    features.append(feat)
    return params, features
