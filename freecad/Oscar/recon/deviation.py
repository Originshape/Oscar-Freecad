"""Bidirectional sampled deviation metrics between the source mesh and the reconstructed
model (master spec §18 / M6). Point-sample based: scan vertices against model-surface samples
and vice versa — an honest nearest-neighbour approximation of continuous surface distance
(the sample counts are reported with every number). scipy's cKDTree is used when importable
with a chunked numpy fallback so the engine stays one-plugin pure.

Pure-numpy/scipy; no document access, any thread.
"""

import math
import time

KIND = "recon_deviation"

# `_points_to_mesh_exact` handles at most this many point-triangle pairs per chunk when a cooperative
# GUI task pauses between chunks (measured on a 5.5k-facet scan: about 0.2 s per chunk), so a dense
# mesh gets smaller chunks and the same longest pause instead of one 70-second call.
_PAIRS_PER_CHUNK = 100_000

# Tessellation deflection of the exact boundary oracle's candidate search (mm) - the band within
# which the nearest face is looked for, never a tolerance of the reported distance (that is
# Face.distToShape itself).
_BOUNDARY_DEFLECTION = 0.01


def _subdivide(P, F, spacing, cap=8000):
    """Barycentric 4-way subdivision of triangles with an edge above ``spacing``
    (midpoints kept, centroids returned with the vertices), bounded by ``cap``.
    Vertices alone undersample FLAT regions of tessellated CAD — a coarse box
    has a handful of vertices, and point-sample deviation then reads whole
    edge lengths of phantom distance on a geometrically exact model."""
    import numpy as np

    P = np.asarray(P, dtype=float)
    F = np.asarray(F, dtype=int).reshape(-1, 3)
    if len(F) == 0:
        return P
    while True:
        tri = P[F]
        e01 = np.linalg.norm(tri[:, 1] - tri[:, 0], axis=1)
        e12 = np.linalg.norm(tri[:, 2] - tri[:, 1], axis=1)
        e20 = np.linalg.norm(tri[:, 0] - tri[:, 2], axis=1)
        big = (np.maximum(np.maximum(e01, e12), e20) > spacing)
        n_big = int(big.sum())
        if n_big == 0 or len(F) + 3 * n_big > cap:
            break
        idx = np.nonzero(big)[0]
        mid01 = (tri[idx, 0] + tri[idx, 1]) / 2.0
        mid12 = (tri[idx, 1] + tri[idx, 2]) / 2.0
        mid20 = (tri[idx, 2] + tri[idx, 0]) / 2.0
        base = len(P)
        cols = np.arange(n_big)
        # mid01 rows sit at base+cols, mid12 at base+n_big+cols, mid20 at
        # base+2*n_big+cols — index arithmetic that mixes the blocks builds
        # triangles from OTHER triangles' midpoints (points off the surface)
        P = np.vstack([P, mid01, mid12, mid20])
        a, b, c = F[idx].T
        m01 = base + cols
        m12 = base + n_big + cols
        m20 = base + 2 * n_big + cols
        new = np.vstack([
            np.stack([a, m01, m20], axis=1),
            np.stack([m01, b, m12], axis=1),
            np.stack([m12, c, m20], axis=1),
            np.stack([m20, m01, m12], axis=1),
        ])
        F = np.vstack([F[~big], new])
    return np.vstack([P, P[F].mean(axis=1)])


def _spacing_for(P) -> float:
    """A sampling spacing bounded to [0.3, 2.0] mm from the cloud's diagonal —
    fine enough that nearest-neighbour error stays below the usual warn
    thresholds, coarse enough to stay bounded on big parts."""
    import numpy as np

    P = np.asarray(P, dtype=float)
    if len(P) == 0:
        return 1.0
    dg = float(np.linalg.norm(np.ptp(P, axis=0)))
    return min(max(dg / 200.0, 0.3), 2.0)


def _mesh_points(mesh, dense=True, exclude_vertices=None):
    """Scan cloud. ``dense=False`` returns the RAW mesh vertices only (the
    measured data points — exact-residual refinement wants those, not
    interpolated facet interiors). ``exclude_vertices`` (the G6 mask's
    ``scan_exclude_indices``) drops those vertices, and facets touching them
    are poisoned for the SUBDIVISION (a synthetic fill's region must not
    re-enter through interpolated interiors) while untouched raw vertices
    always stay — the vertex-index mask contract is preserved while the
    cloud grows."""
    import numpy as np

    all_pts = [(p.x, p.y, p.z) for p in mesh.Topology[0]]
    fac = np.array(mesh.Topology[1], dtype=int).reshape(-1, 3)
    drop = {int(i) for i in (exclude_vertices or ())}
    if drop:
        kept = [k for k in range(len(all_pts)) if k not in drop]
        pts = [all_pts[k] for k in kept]
        fac = fac[~np.isin(fac, sorted(drop)).any(axis=1)]
        remap = np.full(len(all_pts), -1, dtype=int)      # the facets still name the OLD vertex
        remap[kept] = np.arange(len(kept))                # indices: without this the subdivision below
        fac = remap[fac]                                  # raised IndexError (swallowed) or mis-triangulated
    else:
        pts = list(all_pts)
    if dense:
        try:
            dense_pts = _subdivide(pts, fac, _spacing_for(pts))
            pts = [tuple(p) for p in dense_pts]
        except Exception:  # noqa: BLE001 - subdivision is an accuracy bonus only
            pass
    return pts


def _shape_points(shape, max_points=30000):
    """Model surface samples: tessellation vertices, subdivision of the
    tessellation triangles, and discretized EDGES.

    P1.2: OCC tessellates FLAT faces as two giant triangles whatever the
    deflection, so a prismatic model's cloud can miss its own corners (a scan
    vertex at a concave corner then reads a full edge-length away). The scan
    cloud is subdivided to match, keeping both directions of the sampled
    nearest-neighbour estimate at the same density."""
    import numpy as np

    try:
        verts, facets = shape.tessellate(0.3)
    except Exception:  # noqa: BLE001 - a null or untessellable shape has no surface samples
        return []
    pts = [(p.x, p.y, p.z) for p in verts]
    try:
        dense = _subdivide(pts, np.array(facets, dtype=int).reshape(-1, 3),
                           _spacing_for(pts))
        pts = [tuple(p) for p in dense]
    except Exception:  # noqa: BLE001 - subdivision is an accuracy bonus only
        pass
    try:
        for e in shape.Edges:
            n = max(2, min(256, int(e.Length / 0.5) + 1))
            try:
                pts.extend((p.x, p.y, p.z) for p in e.discretize(Number=n))
            except Exception:  # noqa: BLE001 - one edge's discretization is optional
                pass
    except Exception:  # noqa: BLE001 - edges are a bonus, never a blocker
        pass
    if len(pts) > max_points:
        # a stride over the tessellation's own order picks different points from build to build (FreeCAD
        # does not reproduce that order): stride over the cloud in canonical order
        pts = sorted(pts, key=lambda p: (round(p[0], 4), round(p[1], 4), round(p[2], 4)))
        step = max(1, len(pts) // max_points)
        pts = pts[::step]
    return pts


def shape_points_and_normals(shape, max_points=30000, min_samples=1024):
    """Sampled model surface as ``(points, unit_normals)`` for point-to-plane ICP
    (registration stage), DENSIFIED beyond the raw triangle centroids: a prismatic solid
    tessellates each planar face into ~2 triangles, so the centroids alone are a dozen
    points that cannot anchor a registration (issue #13 — the aligned diagnostic must
    also exist for simple geometry). Area-weighted barycentric samples fill the faces up
    to ``min_samples`` (still capped by ``max_points``); the fixed seed keeps sampling
    deterministic between runs."""
    import numpy as np

    verts, facets = shape.tessellate(0.3)
    pts = [(p.x, p.y, p.z) for p in verts]
    tri = [(pts[a], pts[b], pts[c]) for a, b, c in facets]
    # canonical order (by centroid, then first corner): the strides and the seeded extra samples below
    # must not depend on the tessellation's own order, which FreeCAD does not reproduce between builds
    tri = sorted(tri, key=lambda t: (round((t[0][0] + t[1][0] + t[2][0]) / 3.0, 4),
                                     round((t[0][1] + t[1][1] + t[2][1]) / 3.0, 4),
                                     round((t[0][2] + t[1][2] + t[2][2]) / 3.0, 4),
                                     round(t[0][0], 4), round(t[0][1], 4), round(t[0][2], 4)))
    if len(tri) > max_points:
        step = max(1, len(tri) // max_points)
        tri = tri[::step]
    P = np.array([[[t[0][0], t[0][1], t[0][2]],
                   [t[1][0], t[1][1], t[1][2]],
                   [t[2][0], t[2][1], t[2][2]]] for t in tri], dtype=float)   # (n, 3, 3)
    v0, v1, v2 = P[:, 0], P[:, 1], P[:, 2]
    cross = np.cross(v1 - v0, v2 - v0)
    n = cross / (np.linalg.norm(cross, axis=1, keepdims=True) + 1e-12)
    centroids = (v0 + v1 + v2) / 3.0
    target = min(max(len(tri), min(min_samples, max_points)), max_points)
    extra = target - len(tri)
    if extra <= 0 or not len(tri):
        return centroids, n
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    weights = areas / max(float(areas.sum()), 1e-12)
    rng = np.random.default_rng(20261119)
    # the tessellation VERTICES ride along (an owning-triangle normal each): a coarse or
    # CAD-tessellated scan's own vertices are exactly these corners — corner-to-corner
    # correspondences are what makes a prismatic part's registration converge tightly
    verts_arr, vert_n = P.reshape(-1, 3), np.repeat(n, 3, axis=0)
    if len(centroids) + len(verts_arr) > max_points:
        vstep = max(1, (len(centroids) + len(verts_arr)) // (max_points - len(centroids) or 1))
        verts_arr, vert_n = verts_arr[::vstep], vert_n[::vstep]
    extra = min(extra, max(max_points - len(centroids) - len(verts_arr), 0))
    pick = np.minimum(np.searchsorted(np.cumsum(weights), rng.random(extra), side="right"),
                      len(tri) - 1)
    r1, r2 = rng.random(extra), rng.random(extra)
    s = np.sqrt(r1)                       # uniform barycentric mapping on each triangle
    b0, b1, b2 = (1.0 - s), s * (1.0 - r2), s * r2
    samples = (v0[pick] * b0[:, None] + v1[pick] * b1[:, None] + v2[pick] * b2[:, None])
    return (np.vstack([centroids, verts_arr, samples]),
            np.vstack([n, vert_n, n[pick]]))


def _region_keep_mask(points, regions):
    """Boolean keep-mask over ``points``: False where a point lies inside a missing
    region's planar ring footprint — within ``tol_mm`` of the ring's plane AND inside the
    ring polygon (even-odd ray casting in the ring plane). Regions come from the G5 loop
    classification: dropout-class loops mark surface the scan never measured, so model
    samples there are excluded from the metrics instead of warning as "extra geometry"."""
    import numpy as np

    pts = np.asarray(points, dtype=float)
    keep = np.ones(len(pts), dtype=bool)
    for region in regions or []:
        ring = np.asarray(region["points"], dtype=float)
        if len(ring) < 3:
            continue
        n = np.asarray(region["normal"], dtype=float)
        n = n / max(float(np.linalg.norm(n)), 1e-12)
        ref = np.array([1.0, 0.0, 0.0])
        if abs(float(n @ ref)) > 0.9:
            ref = np.array([0.0, 1.0, 0.0])
        u = np.cross(n, ref)
        u = u / max(float(np.linalg.norm(u)), 1e-12)
        v = np.cross(n, u)
        c = ring.mean(axis=0)
        d = pts - c
        near = np.abs(d @ n) <= float(region.get("tol_mm", 0.0))
        x, y = d @ u, d @ v
        rx, ry = (ring - c) @ u, (ring - c) @ v
        crossings = np.zeros(len(pts), dtype=int)
        for i in range(len(rx)):
            j = (i + 1) % len(rx)
            if ry[i] == ry[j]:
                continue
            between = (y >= min(ry[i], ry[j])) & (y < max(ry[i], ry[j]))   # half-open
            xint = rx[i] + (y - ry[i]) * (rx[j] - rx[i]) / (ry[j] - ry[i])
            crossings += (between & (x < xint)).astype(int)
        keep &= ~(near & (crossings % 2 == 1))
    return keep


def _apply_mask(scan_pts, model_pts, mask, excluded_scan=0):
    """G6 measured-only mask: the SCAN exclusion happens at cloud build
    (``_mesh_points(exclude_vertices=...)`` — a poisoned facet leaves the
    dense cloud too); this pass drops model samples inside recorded missing
    regions and reports the summary. ``None`` mask → unchanged."""
    if not mask:
        return scan_pts, model_pts, None
    import numpy as np

    model = model_pts
    excluded_model = 0
    regions = mask.get("model_regions") or []
    if regions:
        keep = _region_keep_mask(model_pts, regions)
        excluded_model = int((~keep).sum())
        model = [tuple(p) for p in np.asarray(model_pts, dtype=float)[keep]]
    return scan_pts, model, {"scan_excluded": int(excluded_scan),
                             "model_excluded": excluded_model, "regions": len(regions),
                             "note": str(mask.get("note") or "")}


def _measured_only_row(summary, a, b):
    return _row("measured_only", "excluded_samples", summary["model_excluded"], 0, "PASS",
                f"measured-only mask: {summary['scan_excluded']} scan vertex/vertices "
                "excluded (synthetic fill geometry is NOT measurement), "
                f"{summary['model_excluded']} model sample(s) excluded across "
                f"{summary['regions']} missing region(s) — all metrics above cover "
                "MEASURED regions only"
                + (f"; {summary['note']}" if summary["note"] else ""), a, b)


# ------------------------------------------------------------- V-1: exact residuals
MAX_EXACT_MODEL_SCAN_FACETS = 1_500  # laptop profile: avoid triangle-BRep sewing on larger scans
# the model side of the exact pass measures EVERY surface sample up to this many (a count, so the
# result cannot depend on the tessellation's vertex order); above it a canonical-order stride
EXACT_MODEL_ALL_CENTROIDS = 4_000


class _BoundaryOracle:
    """A shape's boundary as an exact distance oracle, fast enough for the validation passes.

    ``Shape.distToShape`` on the whole reconstructed body costs O(edges) per point (measured on
    FreeCAD 1.1.4: 28 ms a point on a 116-face body — 44.8 s for the 1,600 scan points of one
    validation — and a single planar face carrying ~100 edges costs 11 ms by itself). That
    distance is the minimum over the faces, so only the faces that can be the nearest need
    evaluating, and only the way OCC itself would evaluate them:

    * candidates — the shape is tessellated once (``_BOUNDARY_DEFLECTION``) and its triangles go
      into one bounding-volume hierarchy (spatial.py); a point's candidates are the faces with a
      triangle within ``d_tess + 4 x deflection``. A face's triangles lie within the deflection of
      its surface and cover the face within the deflection, so the nearest face is always among
      them and the minimum over the candidates IS the minimum over all faces;
    * inside — for a plane, cylinder, cone or sphere the surface's own projection of the point
      is exact and unique (planes: the foot; a cylinder's nearest line; the meridian foot of a
      cone; the near pole of a sphere), so when it lies in the face's domain
      (``Face.isPartOfDomain``) the distance is the analytic one;
    * boundary — otherwise the nearest point of the closed face is on its boundary, so only the
      edges whose bounding box reaches within the upper bound take ``Edge.distToShape``;
    * anything else (a torus, a B-spline or extrusion surface, a face that could not be
      tessellated, a bound the deflection guarantee would contradict) takes the whole
      ``Face.distToShape`` call.

    Every number is the one the whole-shape call gives (tests/test_recon_boundary.py: agreement
    to 1e-9 with ``Face.distToShape`` over every face and point class).

    One deliberate difference from the whole-shape call: a primitive solid (Part.makeBox & co.)
    answers 0 for a point INSIDE it (OCC's "inner solution"), a boolean result answers its
    boundary distance. The oracle always answers the distance to the boundary — what a
    surface-to-surface comparison means, and what lets the residual classifier's "excess" sign
    (a scan point inside the model) carry a real depth."""

    _ANALYTIC = ("Cylinder", "Cone", "Sphere")     # surfaces whose nearest point of the unbounded
    #                                              surface is unique and lands in the domain or not

    def __init__(self, shape, deflection=_BOUNDARY_DEFLECTION):
        import numpy as np
        from . import spatial

        self.margin = 4.0 * float(deflection)
        try:
            # Tessellating a shape REPLACES the triangulation cached on its faces, and the caller's
            # own sampling reads that cache (``_shape_points``): the same model would yield a
            # different point cloud after a validation than before it. Never the caller's shape.
            work = shape.copy()
            faces = list(work.Faces)
            if not faces:
                raise ValueError("the shape has no faces")
        except Exception:  # noqa: BLE001 - a shape that cannot be copied is read as it is
            work = shape
            faces = list(shape.Faces)
            if not faces:
                raise ValueError("the shape has no faces")
        try:
            work.tessellate(float(deflection))        # mesh the whole shape once (shared edges)
        except Exception:  # noqa: BLE001 - the per-face meshing below is the fallback
            pass
        self.face, self.plane, self.analytic = [], [], []
        self.edges, self.elo, self.ehi = [], [], []
        self.tri2d, self.bnd2d = [], []              # a planar face's triangles and boundary, in its plane
        self.curves = []                             # a planar face's boundary as lines and arcs, or None
        self.always = []                              # untessellable faces: every point
        A, B, C, owner = [], [], [], []
        for fi, face in enumerate(faces):
            try:
                verts, tris = face.tessellate(float(deflection))
            except Exception:  # noqa: BLE001 - reported as an untessellable face
                verts, tris = [], []
            V = np.array([[v.x, v.y, v.z] for v in verts], dtype=float).reshape(-1, 3)
            fan = []
            for t in tris:
                for k in range(1, len(t) - 1):        # triangles as they come; polygons fanned
                    fan.append((int(t[0]), int(t[k]), int(t[k + 1])))
            self.face.append(face)
            kind = type(face.Surface).__name__
            self.plane.append(self._plane_frame(face.Surface) if kind == "Plane" else None)
            self.analytic.append(face.Surface if kind in self._ANALYTIC else None)
            self.edges.append(face.Edges)
            boxes = [e.BoundBox for e in face.Edges]
            self.elo.append(np.array([[b.XMin, b.YMin, b.ZMin] for b in boxes], dtype=float).reshape(-1, 3))
            self.ehi.append(np.array([[b.XMax, b.YMax, b.ZMax] for b in boxes], dtype=float).reshape(-1, 3))
            self.tri2d.append(None)
            self.bnd2d.append(None)
            self.curves.append(self._planar_curves(face, self.plane[-1]) if self.plane[-1] is not None
                               else None)
            if not fan:
                self.always.append(fi)
                continue
            T = np.array(fan, dtype=int)
            A.append(V[T[:, 0]])
            B.append(V[T[:, 1]])
            C.append(V[T[:, 2]])
            owner.extend([fi] * len(T))
            if self.plane[-1] is not None:
                # the face's own region in the plane, from its tessellation: the triangles' 2D
                # corners and the segments that belong to one triangle (the region's boundary).
                # Straight edges are exact; a chord of a curve lies within the deflection.
                o, _n, xd, yd = self.plane[-1]
                rel = V - o
                V2 = np.column_stack((rel @ xd, rel @ yd))
                self.tri2d[fi] = V2[T]
                count = {}
                for tri in T:
                    for a_, b_ in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
                        count[(min(a_, b_), max(a_, b_))] = count.get((min(a_, b_), max(a_, b_)), 0) + 1
                self.bnd2d[fi] = np.array([V2[[a_, b_]] for (a_, b_), n in count.items() if n == 1],
                                          dtype=float).reshape(-1, 2, 2)
        if not A and not self.always:
            raise ValueError("no face of the shape could be tessellated")
        self.A = np.concatenate(A) if A else np.zeros((0, 3))
        self.B = np.concatenate(B) if B else np.zeros((0, 3))
        self.C = np.concatenate(C) if C else np.zeros((0, 3))
        self.owner = np.array(owner, dtype=np.intp)
        self.index = spatial.TriangleSoupIndex(self.A, self.B, self.C)

    @staticmethod
    def _plane_frame(surf):
        """``(origin, normal, x_dir, y_dir)`` numpy arrays of a Part.Plane: any orthonormal
        in-plane frame serves the region test (the ambiguous cases go through the kernel's own
        parametrisation)."""
        import numpy as np

        vec = lambda q: np.array([q.x, q.y, q.z], dtype=float)   # noqa: E731 - a 3-line helper
        o, n = vec(surf.Position), vec(surf.Axis)
        ref = np.array([0.0, 1.0, 0.0]) if abs(float(n[0])) > 0.9 else np.array([1.0, 0.0, 0.0])
        xd = np.cross(n, ref)
        xd /= np.linalg.norm(xd)
        return o, n, xd, np.cross(n, xd)

    @staticmethod
    def _cross2(a, b):
        return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]

    def _planar_curves(self, face, frame):
        """The boundary of a planar face as line segments and circular arcs in the plane frame —
        ``{"seg": (L, 2, 2), "arc": (K, 6) = cx, cy, r, start angle, sweep, direction (+1 CCW in the
        frame), "vert": (N, 2)}`` — or None when an edge is any other curve (that face keeps the
        tessellation verdict and the kernel's classifier). Read from the edges' own geometry, so
        the region and the distance to its boundary are exact, chords nowhere."""
        import numpy as np

        o, _n, xd, yd = frame

        def p2(q):
            rel = np.array([q.x, q.y, q.z], dtype=float) - o
            return np.array([rel @ xd, rel @ yd])

        segs, arcs, verts = [], [], []
        tau = 2.0 * math.pi
        for edge in face.Edges:
            curve = edge.Curve
            kind = type(curve).__name__
            if kind in ("Line", "LineSegment"):
                a, b = p2(edge.Vertexes[0].Point), p2(edge.Vertexes[-1].Point)
                segs.append((a, b))
                verts += [a, b]
            elif kind == "Circle":
                u0, u1 = float(edge.FirstParameter), float(edge.LastParameter)
                c = p2(curve.Center)
                P0, Pm, P1 = (p2(edge.valueAt(u)) for u in (u0, 0.5 * (u0 + u1), u1))
                ang = lambda P: math.atan2(P[1] - c[1], P[0] - c[0])   # noqa: E731
                t0, tm, t1 = ang(P0), ang(Pm), ang(P1)
                d1, dm = (t1 - t0) % tau, (tm - t0) % tau
                if d1 < 1e-9:
                    sweep, sign = tau, 1.0             # a closed edge: the full circle
                elif dm <= d1:
                    sweep, sign = d1, 1.0              # counter-clockwise in the frame
                else:
                    sweep, sign = tau - d1, -1.0       # clockwise in the frame
                arcs.append((c[0], c[1], float(curve.Radius), t0, sweep, sign))
                verts += [P0, P1]
            else:
                return None
        return {"seg": np.array(segs, dtype=float).reshape(-1, 2, 2),
                "arc": np.array(arcs, dtype=float).reshape(-1, 6),
                "vert": np.array(verts, dtype=float).reshape(-1, 2)}

    _RAY_ANGLES = tuple(math.radians(a) for a in (0.0, 23.43, 51.77, 78.91, 108.13, 133.33, 161.23, 197.0))

    def _planar_exact(self, q2, curves):
        """``(inside, gap)`` for a projection ``q2`` of a planar face bounded by lines and arcs:
        ``gap`` is the exact distance from the boundary curves; ``inside`` the parity of the
        crossings of a ray with them (every wire, so holes and islands need no nesting logic).
        A ray through a vertex or tangent to a circle is ambiguous and the next fixed direction
        is used; ``None`` when every direction is (the caller then falls back to the kernel)."""
        import numpy as np

        seg, arc, vert = curves["seg"], curves["arc"], curves["vert"]
        gap = math.inf
        if len(seg):
            s0, d = seg[:, 0], seg[:, 1] - seg[:, 0]
            tt = np.clip(((q2 - s0) * d).sum(-1) / np.maximum((d * d).sum(-1), 1e-30), 0.0, 1.0)
            r = s0 + tt[:, None] * d - q2
            gap = float(np.sqrt((r * r).sum(-1)).min())
        if len(arc):
            c, r = arc[:, :2], arc[:, 2]
            e = q2 - c
            th = np.arctan2(e[:, 1], e[:, 0])
            rel = np.where(arc[:, 5] > 0, th - arc[:, 3], arc[:, 3] - th) % (2.0 * math.pi)
            t1 = arc[:, 3] + arc[:, 5] * arc[:, 4]
            start = c + r[:, None] * np.column_stack((np.cos(arc[:, 3]), np.sin(arc[:, 3])))
            stop = c + r[:, None] * np.column_stack((np.cos(t1), np.sin(t1)))
            to_end = np.minimum(np.sqrt(((start - q2) ** 2).sum(-1)), np.sqrt(((stop - q2) ** 2).sum(-1)))
            d_arc = np.where(rel <= arc[:, 4], np.abs(np.sqrt((e * e).sum(-1)) - r), to_end)
            gap = min(gap, float(d_arc.min()))
        for phi in self._RAY_ANGLES:
            dv = np.array([math.cos(phi), math.sin(phi)])
            w = vert - q2
            along = w @ dv
            if np.any((along > 0) & (np.abs(self._cross2(dv, w)) <= 1e-9 * (1.0 + np.abs(along)))):
                continue                       # the ray runs through a vertex
            crossings = 0
            if len(seg):
                d = seg[:, 1] - seg[:, 0]
                s0, s1 = self._cross2(dv, seg[:, 0] - q2), self._cross2(dv, seg[:, 1] - q2)
                sd = self._cross2(dv, d)
                straddle = ((s0 > 0) & (s1 < 0)) | ((s0 < 0) & (s1 > 0))
                t = self._cross2(seg[:, 0] - q2, d) / np.where(sd == 0, 1.0, sd)
                crossings += int(np.count_nonzero(straddle & (t > 0)))
            if len(arc):
                f = self._cross2(dv, arc[:, :2] - q2)          # signed offset of the centre from the ray
                if np.any(np.abs(np.abs(f) - arc[:, 2]) <= 1e-9 * arc[:, 2]):
                    continue                   # tangent to a circle
                base = (arc[:, :2] - q2) @ dv
                disc = arc[:, 2] ** 2 - f ** 2
                for sign in (-1.0, 1.0):
                    t = base + sign * np.sqrt(np.maximum(disc, 0.0))
                    ok = (disc > 0) & (t > 0)
                    if not ok.any():
                        continue
                    x = q2 + t[ok][:, None] * dv
                    e = x - arc[ok, :2]
                    th = np.arctan2(e[:, 1], e[:, 0])
                    rel = np.where(arc[ok, 5] > 0, th - arc[ok, 3], arc[ok, 3] - th) % (2.0 * math.pi)
                    crossings += int(np.count_nonzero(rel <= arc[ok, 4]))
            return bool(crossings % 2), gap
        return None

    def _planar_region(self, q2, fi):
        """For a planar face's projection ``q2`` (plane coordinates): ``(verdict, gap)`` where
        ``verdict`` is ``True`` (inside), ``False`` (outside) or ``None`` (within ``margin`` of the
        region's boundary, where a chord's deflection could decide it either way) and ``gap`` the
        distance from the boundary of the tessellated region."""
        import numpy as np

        tri = self.tri2d[fi]
        a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
        d1 = self._cross2(b - a, q2 - a)
        d2 = self._cross2(c - b, q2 - b)
        d3 = self._cross2(a - c, q2 - c)
        inside = ((d1 >= 0) & (d2 >= 0) & (d3 >= 0)) | ((d1 <= 0) & (d2 <= 0) & (d3 <= 0))
        seg = self.bnd2d[fi]
        if not len(seg):
            return bool(inside.any()), math.inf
        s0, d = seg[:, 0], seg[:, 1] - seg[:, 0]
        tt = np.clip(((q2 - s0) * d).sum(-1) / np.maximum((d * d).sum(-1), 1e-30), 0.0, 1.0)
        r = s0 + tt[:, None] * d - q2
        gap = float(np.sqrt((r * r).sum(-1)).min())
        if gap > self.margin:
            return bool(inside.any()), gap
        return None, gap            # ambiguous under the chord deflection: the kernel decides

    def _whole(self, p, fi):
        import FreeCAD as App
        import Part

        return float(self.face[fi].distToShape(Part.Vertex(App.Vector(*map(float, p))))[0])

    def _face_distance(self, p, fi, upper):
        """The exact distance from ``p`` to face ``fi``, given that it is at most ``upper``
        (the face's tessellation distance plus the margin)."""
        import FreeCAD as App
        import Part
        import numpy as np

        face = self.face[fi]
        vertex = Part.Vertex(App.Vector(*map(float, p)))
        plane, surf = self.plane[fi], self.analytic[fi]
        if plane is None and surf is None:
            return float(face.distToShape(vertex)[0])
        v = App.Vector(*map(float, p))
        if plane is not None:
            o, nrm, xd, yd = plane
            rel = p - o
            d = float(rel @ nrm)
            if abs(d) > upper:
                return float(face.distToShape(vertex)[0])   # contradicts the bound: never guess
            q2 = np.array([rel @ xd, rel @ yd])
            curves = self.curves[fi]
            if curves is not None:
                exact = self._planar_exact(q2, curves)
                if exact is not None:
                    inside, gap = exact
                    return abs(d) if inside else math.hypot(d, gap)
            verdict, _gap = self._planar_region(q2, fi)
            if verdict is None:
                u, w = face.Surface.parameter(v - App.Vector(*map(float, nrm)) * d)
                verdict = bool(face.isPartOfDomain(u, w))
            if verdict:
                return abs(d)
        else:
            u, w = surf.parameter(v)
            dist = (v - surf.value(u, w)).Length
            if dist > upper:
                return float(face.distToShape(vertex)[0])
            if face.isPartOfDomain(u, w):
                return dist
        # the nearest point is on the boundary: the edges whose box reaches within the bound
        t = np.maximum(np.maximum(self.elo[fi] - p, p - self.ehi[fi]), 0.0)
        lb = np.sqrt((t * t).sum(-1))
        near = np.flatnonzero(lb <= upper + 1e-9)
        if not len(near):
            return float(face.distToShape(vertex)[0])
        return min(float(self.edges[fi][ei].distToShape(vertex)[0]) for ei in near)

    def distances(self, points, pause=None):
        """The exact distance from every point to the boundary; ``nan`` for a point the kernel
        refuses (one refusal never costs the others). ``pause`` is called between point blocks."""
        import numpy as np

        P = np.ascontiguousarray(np.asarray(points, dtype=float))
        out = np.full(len(P), np.nan)
        if not len(P):
            return out
        d_t = self.index.query(P, pause=pause)
        cand = self.index.within(P, d_t + self.margin)
        for k in range(len(P)):
            if pause is not None and k and k % 256 == 0:
                pause()                  # the per-point kernel calls: a breath every 256 points
            p = P[k]
            best = math.inf
            try:
                t = np.fromiter(cand[k], dtype=np.intp)
                if len(t):
                    vals = self.index._exact(P[k:k + 1], np.zeros(len(t), dtype=np.intp), t)
                    own = self.owner[t]
                    for fi in dict.fromkeys(own[np.argsort(vals, kind="stable")].tolist()):
                        dt = float(vals[own == fi].min())
                        if dt - self.margin > best:
                            break          # the faces come in order of their nearest triangle
                        best = min(best, self._face_distance(p, fi, dt + self.margin))
                for fi in self.always:
                    best = min(best, self._whole(p, fi))
            except Exception:  # noqa: BLE001 - a kernel refusal degrades to skip, not crash
                continue
            out[k] = best
        return out


def _boundary_distances(points, shape, pause=None):
    """``(distances, how)``: the exact distance from every point to ``shape``'s boundary — through
    the oracle, or, when that cannot be built, the minimum of ``Face.distToShape`` over every face
    (the same number, slower); ``(None, "")`` when the kernel refuses. ``pause`` is called between
    point blocks. Deterministic: the result depends on ``points`` and ``shape`` only."""
    import FreeCAD as App
    import Part

    if not len(points):
        return [], "oracle"
    try:
        return list(_BoundaryOracle(shape).distances(points, pause=pause)), "oracle"
    except Exception:  # noqa: BLE001 - the whole-face minimum below is the reference
        pass
    out = []
    for n, p in enumerate(points):
        if n and n % 32 == 0 and pause is not None:
            pause()
        try:
            vertex = Part.Vertex(App.Vector(float(p[0]), float(p[1]), float(p[2])))
            out.append(min(float(face.distToShape(vertex)[0]) for face in shape.Faces))
        except Exception:  # noqa: BLE001 - a kernel refusal degrades to skip, not crash
            out.append(math.nan)
    return out, "every face"


def _refine_exact(points, shape, clock=None, deadline=None, batch=8, pause=None):
    """Exact OCC distances (``Face.distToShape``) for EVERY point of ``points`` against
    ``shape`` **[RT]** — the sampled rows' lower bounds become exact values here.
    Deterministic: the result depends on ``points`` and ``shape`` only. ``clock`` /
    ``deadline`` are still accepted for callers that pass them but no longer cut the work:
    a wall-clock budget used to stop the refinement early, so under CPU load fewer points
    were refined and a smaller "exact maximum" could be reported for the same geometry.
    ``pause`` (a cooperative GUI task's ``cad.dispatch.breathe``) is called between point
    blocks; what it raises propagates. A kernel refusal on one point skips that point
    (never raises). The distance is to the shape's BOUNDARY (see `_BoundaryOracle`)."""
    dists = _boundary_distances(points, shape, pause=pause)[0]
    return [(i, float(d)) for i, d in enumerate(dists) if d == d and not math.isinf(d)]


def exact_residuals(mesh, shape, *, a="scan", b="model", warn_mm=0.3, worst_n=32,
                    sample_cap=250, mask=None, budget_s=6.0, clock=None, pause=None):
    """V-1: exact worst-point deviation + signed residual clusters.

    The sampled rows are nearest-neighbour approximations (their Hausdorff is a LOWER
    bound). This pass computes EXACT distances (``Shape.distToShape`` **[RT]**: a
    0.500 mm gap measures 0.500) for a capped sample of each side — exact for every
    value, so sparse planar tessellations cannot fake a gap — classifies each
    beyond-warn offender's sign, and clusters them:

    - scan point OUTSIDE the model solid (``Shape.isInside``) → the scan surface extends
      beyond the model → ``missing`` (the model lacks material the scan shows);
    - model sample on the OUTER side of the scan surface ((scan−model)·model_normal
      decisive; meshes have no kernel point-inside test — the model's own normal is the
      honest substitute) → ``excess`` (the model has material the scan does not show).

    Cluster areas are per-point-share ESTIMATES — uniform for uniformly sampled scans,
    crude when a side's planar faces tessellate sparsely (each model-side record carries
    that caveat). Additive to the sampled rows (both stay visible); masked points
    (synthetic fills, missing regions) never take part. Deterministic: the capped sample
    is seeded and the whole of it is always refined (``budget_s`` / ``clock`` are accepted
    for compatibility and no longer cut the work). Returns ``{"rows", "clusters",
    "refined"}``."""
    import numpy as np

    excl = [int(i) for i in (mask.get("scan_exclude_indices") or ())] if mask else []
    scan_pts = _mesh_points(mesh, dense=False, exclude_vertices=excl)
    model_pts = _shape_points(shape)
    scan_pts, model_pts, _masked = _apply_mask(scan_pts, model_pts, mask,
                                               excluded_scan=len(excl))
    rows, clusters = [], []
    refined = {"scan": 0, "model": 0}
    if not scan_pts or not model_pts:
        rows.append(_row("exact_scan_to_model.max", "exact_mm", 0.0, warn_mm, "SKIP",
                         "no sample points on one side — exact refinement unavailable",
                         a, b))
        return {"rows": rows, "clusters": clusters, "refined": refined}

    def _capped(points):
        if len(points) <= sample_cap:
            return list(points)
        rng = np.random.default_rng(20261114)     # unbiased sample (a stride would
        return [points[i] for i in sorted(        # systematically bias clustered regions)
            rng.choice(len(points), sample_cap, replace=False).tolist())]

    # scan side: exact distances for the capped sample, signs from the model solid
    scan_sample = _capped(scan_pts)
    got = _refine_exact(scan_sample, shape, pause=pause)
    refined["scan"] = len(got)
    if got:
        worst = max(dist for _, dist in got)
        rows.append(_row("exact_scan_to_model.max", "exact_mm", worst, warn_mm,
                         "PASS" if worst <= warn_mm else "WARN",
                         f"exact OCC distance (distToShape) of the worst of "
                         f"{len(got)} sampled scan point(s) — replaces the sampled "
                         "lower bound there", a, b))
        offenders, kinds, off_dists = [], [], []
        for pos, dist in got:
            if dist <= warn_mm:
                continue
            p = scan_sample[pos]
            try:
                kind = "excess" if bool(shape.isInside(_vec(p), 1e-7, True)) \
                    else "missing"
            except Exception:  # noqa: BLE001 - sign is optional honesty, distance is not
                kind = None
            offenders.append(np.asarray(p, dtype=float))
            kinds.append(kind)
            off_dists.append(float(dist))
        scan_per_point = (float(mesh.Area) or 1.0) / max(len(scan_sample), 1)
        clusters += _finish_clusters(offenders, kinds, scan_per_point, dists=off_dists,
                                     direction="s2m")
    else:
        rows.append(_row("exact_scan_to_model.max", "exact_mm", 0.0, warn_mm, "SKIP",
                         "budget exhausted before any scan refinement", a, b))

    # model side: exact distances for capped model samples against the scan converted to
    # a faceted solid (the repo's own converter — capped and closed-mesh-guarded)
    scan_shape, why = (None, "")
    facets = int(getattr(mesh, "CountFacets", 0))
    if facets > MAX_EXACT_MODEL_SCAN_FACETS:
        why = (f"laptop resource limit: model-to-scan exact refinement is limited to "
               f"{MAX_EXACT_MODEL_SCAN_FACETS:,} scan facets; the sampled reconstruction "
               "comparison remains authoritative")
    else:
        try:
            from ..cad.imported import solid_from_mesh

            scan_shape, why = solid_from_mesh(mesh)
        except Exception as exc:  # noqa: BLE001 - OCC raises its own types
            why = f"{type(exc).__name__}: {exc}"[:120]
    centroids, normals = shape_points_and_normals(shape)
    if scan_shape is not None and len(centroids):
        # EVERY surface sample up to EXACT_MODEL_ALL_CENTROIDS. A stride by index inherits the
        # tessellation's vertex order, which FreeCAD does not reproduce from build to build
        # (`_model_to_scan`), so the exact maximum came from whichever 250 happened to be picked.
        # Above the bound the stride runs over the samples in canonical order (1 µm buckets): that
        # is independent of the vertex order, and of the kernel's ~3e-6 mm build round-off except
        # for a sample sitting within that distance of a bucket edge (a residual, stated).
        if len(centroids) <= max(sample_cap, EXACT_MODEL_ALL_CENTROIDS):
            idx_m = list(range(len(centroids)))
        else:
            order = np.lexsort(np.asarray(centroids, dtype=float)[:, ::-1].round(3).T)
            step_m = max(1, (len(centroids) + sample_cap - 1) // sample_cap)
            idx_m = [int(i) for i in order[::step_m]]
        model_sample = [tuple(centroids[i]) for i in idx_m]
        got_m = _refine_exact(model_sample, scan_shape, pause=pause)
        refined["model"] = len(got_m)
        if got_m:
            worst = max(dist for _, dist in got_m)
            rows.append(_row("exact_model_to_scan.max", "exact_mm", worst, warn_mm,
                             "PASS" if worst <= warn_mm else "WARN",
                             f"exact OCC distance of the worst of {len(got_m)} sampled "
                             "model point(s) against the scan's faceted solid "
                             "(distToShape)", a, b))
            scan_arr = np.asarray(scan_pts, dtype=float)
            offenders_m, kinds_m, off_dists_m = [], [], []
            for pos, dist in got_m:
                if dist <= warn_mm:
                    continue
                q = np.asarray(model_sample[pos], dtype=float)
                n = np.asarray(normals[idx_m[pos]], dtype=float)
                side = 0.0
                if len(scan_arr):
                    near = scan_arr[int(np.argmin(((scan_arr - q) ** 2).sum(axis=1)))]
                    side = float((near - q) @ n)
                offenders_m.append(q)
                kinds_m.append(None if abs(side) <= 0.2 * dist
                               else "missing" if side > 0 else "excess")
                off_dists_m.append(float(dist))
            model_per_point = _shape_area(shape) / max(len(model_sample), 1)
            clusters += _finish_clusters(offenders_m, kinds_m, model_per_point,
                                         caveat="model-side sampling is "
                                                "tessellation-based and non-uniform on "
                                                "planar faces — the area estimate is "
                                                "crude there",
                                         dists=off_dists_m, direction="m2s")
        else:
            rows.append(_row("exact_model_to_scan.max", "exact_mm", 0.0, warn_mm,
                             "SKIP", "budget exhausted before any model refinement",
                             a, b))
    else:
        rows.append(_row("exact_model_to_scan.max", "exact_mm", 0.0, warn_mm, "SKIP",
                         f"model-side exact refinement unavailable (mesh→shape: {why})",
                         a, b))
    n_desc = "; ".join(f"{c['kind']} {c['points']} pts ~{c['area_mm2']} mm² at "
                       f"{c['centroid_mm']}" for c in clusters[:4])
    rows.append(_row("residual_clusters", "clusters", len(clusters), 0, "PASS",
                     ("beyond-warn offenders clustered by sign: " + n_desc)
                     if clusters else "no beyond-warn offenders among the refined "
                     "worst points — no missing/excess clusters", a, b))
    return {"rows": rows, "clusters": clusters, "refined": refined}


def _vec(p):
    import FreeCAD as App

    return App.Vector(p[0], p[1], p[2])


def _shape_area(shape) -> float:
    try:
        return float(shape.Area)
    except Exception:  # noqa: BLE001
        return 0.0


def _finish_clusters(offenders, kinds, per_point_area, caveat="", dists=None,
                     direction=None, member_cap=200):
    """Cluster beyond-warn offenders: merge radius from the offenders' own LOCAL spacing
    (3× their median nearest-neighbour distance — self-consistent even when planar faces
    are sparsely tessellated), area = member count × the side's per-point sampling share,
    kind by majority sign. The caveat lands on every record so a crude estimate is never
    read as exact.

    ``dists`` (optional, one exact distance per offender, same order) adds
    ``mean_dist_mm`` / ``max_dist_mm`` to every record — the magnitude evidence a
    dimension correction needs (area is a per-point-share estimate, never a distance).
    Backwards compatible: new keys only, absent when ``dists`` is not given."""

    import numpy as np

    from .quality import _clusters_labels

    if not offenders:
        return []
    pts = np.asarray(offenders, dtype=float)
    if len(pts) >= 2:
        d = np.sqrt(((pts[:, None, :] - pts[None, :, :]) ** 2).sum(axis=2))
        np.fill_diagonal(d, np.inf)
        spacing = float(np.median(d.min(axis=1)))
    else:
        spacing = 1.0
    labels = _clusters_labels(pts, max(3.0 * spacing, 1e-6))
    # thin-sample regime: a handful of offenders (long strips under-sampled by the refinement
    # cap) still cluster at 2 members — 2 spatially-agreeing points are evidence, 1 is noise
    min_members = 3 if len(pts) >= 30 else 2
    out = []
    for c in np.unique(labels):
        member = [i for i, l in enumerate(labels.tolist()) if l == c]
        if len(member) < min_members:
            continue
        votes = {"missing": 0, "excess": 0}
        for i in member:
            if kinds[i] in votes:
                votes[kinds[i]] += 1
        record = {"kind": max(votes, key=votes.get) if (votes["missing"] or
                                                        votes["excess"]) else "unsigned",
                  "points": len(member),
                  "area_mm2": round(len(member) * per_point_area, 2),
                  "centroid_mm": [round(float(x), 3) for x in pts[member].mean(axis=0)]}
        has_d = dists is not None and len(dists) == len(offenders)
        if direction is not None:
            # localization feed (L-1): the direction the cluster was found IN and a capped
            # set of member coordinates — enough for bounding boxes and feature association
            # without retaining every offender. Members are listed by POSITION (sorted), never in
            # sample order: the model side's sample order is the tessellation's, which FreeCAD
            # does not reproduce between builds, and the same clusters came back shuffled.
            by_pos = sorted(member, key=lambda i: tuple(np.round(pts[i], 6).tolist()))
            sel = by_pos if len(by_pos) <= member_cap else by_pos[::len(by_pos) // member_cap + 1]
            record["direction"] = direction
            record["member_points_mm"] = [[round(float(x), 3) for x in pts[i]] for i in sel]
            if has_d:
                record["member_dists_mm"] = [round(float(dists[i]), 4) for i in sel]
        if has_d:
            member_d = [float(dists[i]) for i in member]
            record["mean_dist_mm"] = round(sum(member_d) / len(member_d), 4)
            record["max_dist_mm"] = round(max(member_d), 4)
        if caveat:
            record["note"] = caveat
        out.append(record)
    # biggest first, ties by member count, kind and position: a fixed order whatever the sample order
    out.sort(key=lambda c: (-c["area_mm2"], -c["points"], c["kind"], c["centroid_mm"]))
    return out


def _distances(from_points, to_points):
    """Nearest-neighbour distances from_points → to_points, cKDTree when available. An empty side
    gives no distances (never raises): the caller reports the comparison as unavailable."""
    src_n, dst_n = len(from_points), len(to_points)
    if not src_n or not dst_n:
        return [], "no points on one side"
    try:
        from scipy.spatial import cKDTree

        import numpy as np

        tree = cKDTree(np.asarray(to_points, dtype=float))
        d, _ = tree.query(np.asarray(from_points, dtype=float), k=1)
        return [float(x) for x in d], "scipy.cKDTree"
    except Exception:  # noqa: BLE001 - chunked numpy fallback keeps the plugin dependency-free
        import numpy as np

        src = np.asarray(from_points, dtype=float)
        dst = np.asarray(to_points, dtype=float)
        out = []
        chunk = 512
        for start in range(0, len(src), chunk):
            block = src[start:start + chunk]
            d = numpy_linalg_norm(block, dst)
            out.extend(float(x) for x in d)
        return out, "numpy-chunked"


def numpy_linalg_norm(block, dst):
    import numpy as np

    return np.sqrt(((block[:, None, :] - dst[None, :, :]) ** 2).sum(axis=2)).min(axis=1)


def _stats(values):
    if not values:
        return {"rms": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "mean": 0.0}
    vs = sorted(values)
    n = len(vs)

    def pct(p):
        return vs[min(n - 1, int(math.ceil(p / 100.0 * n)) - 1)]

    return {"rms": math.sqrt(sum(v * v for v in vs) / n), "p95": pct(95), "p99": pct(99),
            "max": vs[-1], "mean": sum(vs) / n}


def _row(rid, metric, value, limit, status, detail, a, b):
    try:
        value = round(float(value), 4)
        if not math.isfinite(value):
            value = 0.0
    except (TypeError, ValueError):
        value = 0.0
    return {"id": rid, "kind": KIND, "a": a, "b": b, "metric": metric, "value": value,
            "limit": limit, "status": status, "detail": detail[:220]}


def _methods_text(distances, n_scan, n_model):
    """The reader-facing form of ``_methods``: which distance each direction's rows are
    built from, exact or approximate, and how many points the exact pass covered."""
    if distances is None:
        return (f"scan points {n_scan}, model samples {n_model}; both directions: sampled "
                "nearest-neighbour distances (approximate, not exact surface distance)")
    d_scan, scan_engine, d_model, model_engine = distances

    def one(values, engine, available):
        how = "exact" if engine.startswith("exact") else "APPROXIMATE nearest-neighbour"
        return f"{how} ({engine}), {len(values) if values is not None else 0} of {available} pts"

    return (f"scan points {n_scan}, model samples {n_model}; scan→model: "
            f"{one(d_scan, scan_engine, n_scan)}; model→scan: {one(d_model, model_engine, n_model)}")


def _build_rows(scan_pts, model_pts, *, a, b, warn_mm, engine_note="", distances=None):
    """The shared metric core: identical rows for raw AND aligned comparisons (one sampling
    policy, one distance implementation — the registration mandate's parity requirement).
    ``distances`` may carry precomputed ``(d_scan, scan_engine, d_model, model_engine)``
    — the exact path (``_exact_raw_distances``) uses it so the PRIMARY rows stop
    inheriting cloud-spacing error on flat faces."""
    if distances is not None:
        d_scan, scan_engine, d_model, model_engine = distances
        if d_scan is None:
            d_scan, scan_engine = _distances(scan_pts, model_pts)
        if d_model is None:
            d_model, model_engine = _distances(model_pts, scan_pts)
    else:
        d_scan, scan_engine = _distances(scan_pts, model_pts)
        d_model, model_engine = _distances(model_pts, scan_pts)
    # the first row names the engines the rows below are ACTUALLY built from
    rows = [_row("samples", "sample_counts", 0.0, 0, "PASS",
                 _methods_text((d_scan, scan_engine, d_model, model_engine),
                               len(scan_pts), len(model_pts)) + engine_note, a, b)]
    if len(scan_pts) == 0 or len(model_pts) == 0:
        return rows + [_row("deviation", "unavailable", 0.0, warn_mm, "SKIP",
                            "one side has no sample points", a, b)]
    exact_scan, exact_model = scan_engine.startswith("exact"), model_engine.startswith("exact")
    s1, s2 = _stats(d_scan), _stats(d_model)
    hausdorff = max(s1["max"], s2["max"])
    for name, s, d, exact in (("scan_to_model", s1, d_scan, exact_scan),
                              ("model_to_scan", s2, d_model, exact_model)):
        what = ("exact distance (deterministic point subset)" if exact
                else "sampled nearest-neighbour distance (approximate)")
        rows.append(_row(f"{name}.max", "max_mm", s["max"], warn_mm,
                         "PASS" if s["max"] <= warn_mm else "WARN",
                         f"{name}: maximum {what}", a, b))
        rows.append(_row(f"{name}.rms", "rms_mm", s["rms"], warn_mm,
                         "PASS" if s["rms"] <= warn_mm else "WARN",
                         f"{name}: RMS of {what}", a, b))
        rows.append(_row(f"{name}.p95", "p95_mm", s["p95"], warn_mm,
                         "PASS" if s["p95"] <= warn_mm else "WARN",
                         f"{name}: 95th percentile of {what}", a, b))
        rows.append(_row(f"{name}.p99", "p99_mm", s["p99"], warn_mm,
                         "PASS" if s["p99"] <= warn_mm else "WARN",
                         f"{name}: 99th percentile of {what}", a, b))
        inlier_share = sum(1 for v in d if v <= warn_mm) / float(len(d))
        rows.append(_row(f"{name}.coverage", "inlier_share", round(inlier_share, 4), 1.0,
                         "PASS" if inlier_share >= 0.95 else "WARN",
                         f"{name}: share of the compared points within {warn_mm} mm "
                         "(coverage; missing/extra geometry shows up here)", a, b))
    rows.append(_row("hausdorff", "hausdorff_mm", hausdorff, warn_mm,
                     "PASS" if hausdorff <= warn_mm else "WARN",
                     ("two-sided maximum of exact distances over deterministic point subsets "
                      "(exact per point; a lower bound of the true Hausdorff distance)"
                      if exact_scan and exact_model else
                      "two-sided estimate from sampled maxima (lower bound of the true "
                      "Hausdorff distance)"), a, b))
    return rows


class _TriBundle:
    """``_mesh_tri``'s triangle corner arrays with the acceleration index built on first use (the
    same mesh is queried many times: hole-rim probes, validation passes). Unpacks as ``(A, B, C)``,
    so every caller that takes plain corner arrays takes it unchanged."""

    __slots__ = ("A", "B", "C", "index", "fast")

    def __init__(self, A, B, C):
        self.A, self.B, self.C = A, B, C
        self.index = None
        self.fast = True

    def __iter__(self):
        return iter((self.A, self.B, self.C))


def _mesh_tri(mesh):
    """The mesh's triangle corner arrays ``(A, B, C)`` for `_points_to_mesh_exact` —
    prepared ONCE by callers that probe the SAME mesh repeatedly (hole-rim probes:
    ~45 calls x a 34k-facet re-preparation each was a measured case-07 hotspot).
    Byte-identical to the in-function preparation; as a `_TriBundle` it also carries the
    acceleration index from its first accelerated query."""
    import numpy as np

    V = np.array([[p.x, p.y, p.z] for p in mesh.Topology[0]], dtype=float)
    F = np.array(mesh.Topology[1], dtype=int).reshape(-1, 3)
    return _TriBundle(V[F[:, 0]], V[F[:, 1]], V[F[:, 2]])


# above this many point-triangle pairs the brute-force kernel is replaced by the accelerated
# exact evaluation (spatial.py: the same minimum over the triangles that can be the nearest
# one; about 0.1 s of kernel time at this size, against which the index build pays for itself)
_ACCELERATE_ABOVE_PAIRS = 200_000


def _points_to_mesh_exact(points, mesh, chunk=48, tri=None, pause=None, accelerate=True):
    """EXACT distance from every point to the mesh's triangle surface (pure
    numpy point-to-triangle, chunked). Replaces triangle-BRep sewing for the
    model→scan direction: sewing a mesh whose walls self-intersect (crossing
    holes) can hang the kernel outright, and the mesh IS the ground truth —
    its facets are exactly the measured surface. ``tri`` is a preprepared
    `_mesh_tri(mesh)` bundle (identical numerics, no re-preparation).

    ``pause`` (a cooperative GUI task's ``cad.dispatch.breathe``) is called after
    every chunk, and the chunk is then sized to ``_PAIRS_PER_CHUNK`` point-triangle
    pairs so no one chunk holds the GUI thread for long on a dense mesh. The chunk
    size never changes a number: each point's distance is its own minimum over
    the triangles.

    With ``accelerate`` (the default) and more than ``_ACCELERATE_ABOVE_PAIRS`` pairs, the same
    minimum is evaluated through the bounding-volume hierarchy of `spatial.py` — only on the
    triangles that can still be the nearest one — and comes back bit for bit what the kernel
    below returns (tests/test_recon_spatial.py); a prepared bundle keeps the index for its next
    query. Any failure of that path falls back to this kernel, whose result is the reference.
    ``accelerate=False`` is that reference itself, for the tests."""
    import numpy as np

    P = np.asarray(points, dtype=float)
    if P.ndim == 1 and P.size == 0:
        P = P.reshape(0, 3)
    prepared = isinstance(tri, _TriBundle)
    if tri is not None:
        A, B, C = tri
        if not len(P) or not len(A):
            return None
    else:
        V = np.array([[p.x, p.y, p.z] for p in mesh.Topology[0]], dtype=float)
        F = np.array(mesh.Topology[1], dtype=int).reshape(-1, 3)
        if not len(P) or not len(F):
            return None
        A, B, C = V[F[:, 0]], V[F[:, 1]], V[F[:, 2]]
    if (accelerate and len(P) * len(A) > _ACCELERATE_ABOVE_PAIRS
            and (tri is None or (prepared and tri.fast))):
        try:
            from . import spatial

            if prepared:
                if tri.index is None:
                    tri.index = spatial.TriangleSoupIndex(A, B, C)
                return tri.index.query(P, pause=pause)
            return spatial.point_to_mesh_distance(P, A, B, C, pause=pause)
        except Exception:  # noqa: BLE001 - a kernel refusal must not refuse the reference
            if prepared:
                tri.fast = False
                tri.index = None
    out = np.full(len(P), np.inf)
    if pause is not None:
        chunk = max(4, min(int(chunk), _PAIRS_PER_CHUNK // max(1, len(A))))

    def _seg(p, x, d, l2):
        tt = np.clip(((p - x) * d).sum(-1) / np.maximum(l2, 1e-30), 0.0, 1.0)
        q = x + tt[..., None] * d
        return np.sqrt(((p - q) ** 2).sum(-1))

    for s in range(0, len(P), chunk):
        if pause is not None and s:
            pause()
        p = P[s:s + chunk][:, None, :]                     # (c, 1, 3)
        a, b, c = A[None, :, :], B[None, :, :], C[None, :, :]
        ab, ac = b - a, c - a
        ap = p - a
        n = np.cross(ab, ac)
        nn = (n * n).sum(-1)
        safe = np.maximum(nn, 1e-30)
        dplane = np.abs((n * ap).sum(-1) / np.sqrt(safe))
        # barycentric coordinates of the plane projection
        proj = p - ((n * ap).sum(-1) / safe)[..., None] * n
        d00 = (ab * ab).sum(-1)
        d01 = (ab * ac).sum(-1)
        d11 = (ac * ac).sum(-1)
        d20 = (ab * (proj - a)).sum(-1)
        d22 = (ac * (proj - a)).sum(-1)
        den_raw = d00 * d11 - d01 * d01
        den = np.maximum(den_raw, 1e-30)
        vb = (d11 * d20 - d01 * d22) / den
        wc = (d00 * d22 - d01 * d20) / den
        # A degenerate (zero-area / collinear) triangle has no interior: its barycentric test is
        # 0/0 and used to read vb = wc = 0 ("inside") with a plane distance of 0, so ANY point
        # measured 0 mm from it — one sliver facet in a scan could not fail the model→scan
        # comparison. Such a triangle now contributes only its edges (always a valid upper bound
        # of the true distance). The test is relative (sin² of the corner angle), so ordinary
        # triangles keep their exact numbers whatever the mesh's scale.
        has_area = den_raw > 1e-12 * (d00 * d11)
        inside = has_area & (vb >= 0.0) & (wc >= 0.0) & (vb + wc <= 1.0)
        de = np.minimum(
            np.minimum(_seg(p, a, ab, d00),
                       _seg(p, b, c - b, ((c - b) ** 2).sum(-1))),
            _seg(p, c, a - c, ((a - c) ** 2).sum(-1)))
        dtri = np.where(inside, dplane, de)
        out[s:s + chunk] = dtri.min(axis=1)
    return out


def _drop_phantom_max(model_pts, dists, shape, pause=None):
    """Exclude PHANTOM model samples from the worst-offender end: OCC's
    BRepMesh can shortcut a planar face's inner wire (a triangle whose three
    vertices sit on a hole rim and whose interior spans the open hole). Such a
    sample lies in mid-air — no material within a small probe on ANY side —
    while every real boundary point has material on one side. Only the worst
    offenders are probed (they are what drives the max); returns
    (model_pts, dists, dropped_count). ``pause`` (a cooperative GUI task's
    ``cad.dispatch.breathe``) is called before each probed point."""
    import FreeCAD as App

    if dists is None or not len(dists):
        return model_pts, dists, 0
    worst = sorted(range(len(dists)),
                   key=lambda k: (-round(float(dists[k]), 6),
                                 tuple(round(float(c), 4) for c in model_pts[k])))[:32]
    drop = set()
    probes = ((0.05, 0, 0), (-0.05, 0, 0), (0, 0.05, 0),
              (0, -0.05, 0), (0, 0, 0.05), (0, 0, -0.05))
    for k in worst:
        if pause is not None:
            pause()
        p = model_pts[k]
        try:
            if not any(shape.isInside(
                    App.Vector(float(p[0] + dx), float(p[1] + dy),
                               float(p[2] + dz)), 1e-6, True)
                    for dx, dy, dz in probes):
                drop.add(k)
        except Exception:  # noqa: BLE001 - an undecidable point is kept
            continue
    if not drop:
        return model_pts, dists, 0
    kept = [k for k in range(len(dists)) if k not in drop]
    return [model_pts[k] for k in kept], [dists[k] for k in kept], len(drop)


def _worst_on_surface(model_pts, dists, shape, mesh, limit, pause=None, batch=32, rounds=10):
    """Measure the model samples that exceed ``limit`` from the model's REAL surface; returns ``(dists, measured_count)``.

    A sample inside a triangle of the model's tessellation lies off the surface by up to the deflection, 0.3 mm: as much
    as the usual limit. Its distance to the scan is then the model's error plus the triangle's, and which samples exist
    depends on the tessellation, which FreeCAD does not reproduce from build to build: the same square-to-circle loft,
    0.10 mm off its scan, read 0.41 mm in about one build of twenty. So the worst samples are moved to the nearest point
    of the boundary and measured again, until one of those exceeds the limit too (a real error: the verdict stands) or
    none is left. Distances within the limit are never touched."""
    import FreeCAD as App
    import Part

    dists = [float(x) for x in dists]
    left = sorted((k for k, d in enumerate(dists) if d > limit),
                  key=lambda k: (-round(dists[k], 6), tuple(round(float(c), 4) for c in model_pts[k])))
    done = 0
    boundary = Part.Compound(shape.Faces) if left else None
    for start in range(0, min(len(left), batch * rounds), batch):
        chosen = left[start:start + batch]
        moved = []
        for k in chosen:
            if pause is not None:
                pause()
            pairs = Part.Vertex(App.Vector(*(float(c) for c in model_pts[k]))).distToShape(boundary)[1]
            moved.append(tuple(pairs[0][1]))
        exact = [float(x) for x in _points_to_mesh_exact(moved, mesh, pause=pause)]
        for k, d in zip(chosen, exact):
            dists[k] = d
        done += len(chosen)
        if max(exact) > limit:
            break
    return dists, done


def _importance_sample(scan_pts, model_pts, cap_fn, seed_top=64):
    """``cap_fn(points)`` (the historic uniform cap) seeded with the ``seed_top`` worst
    sampled-NN offenders first, then uniform-filled to the same size. Bounded: never
    exceeds the cap. Falls back to pure uniform when the NN pass is unavailable."""
    base = cap_fn(scan_pts)
    if len(scan_pts) <= len(base) or len(scan_pts) < 3 * seed_top:
        return base
    try:
        import numpy as np

        d, _ = _distances(scan_pts, model_pts)
        order = sorted(range(len(d)),                 # worst first; equal distances by the point's position
                       key=lambda k: (-round(float(d[k]), 6), tuple(np.round(scan_pts[k], 4))))
        chosen = list(dict.fromkeys(int(i) for i in order[:seed_top]))
        rng = np.random.default_rng(0)
        rest = [i for i in rng.permutation(len(scan_pts)) if i not in set(chosen)]
        need = max(0, len(base) - len(chosen))
        idx = chosen + [int(i) for i in rest[:need]]
        return [scan_pts[i] for i in sorted(set(idx))][:len(base)]
    except Exception:  # noqa: BLE001 - sampling strategy, never worth failing for
        return base


def _model_to_scan(model_pts, mesh, max_points, pause=None):
    """Exact model→scan distances: over EVERY model sample when the accelerated kernel serves the
    whole cloud, else over the stride subset with the reference kernel. Returns ``(distances or
    None, points measured, engine)``.

    The subset is the fallback, not the rule. Its points are picked by index from the model cloud,
    and the cloud's order is the tessellation's vertex order — which FreeCAD does not reproduce from
    build to build. The same plan built twice gives the same solid (centroids within 2e-6 mm) and a
    different vertex order (measured 2026-11-29 on Base.STL: 28 of 5,858 positions equal), so the
    strided rows read rms 0.1484 from one build and 0.1506 from another; reversing the cloud alone
    does the same. Over the whole cloud the rows are functions of the geometry alone: the reversed
    cloud gives bit-identical distances and 3e-6 mm of coordinate noise moves them by 1e-5. Cost on
    Base.STL: 27,044 points in 1.4 s against 0.9 s for the 1,591-point subset."""
    import numpy as np

    if len(model_pts) > max_points:
        try:
            from . import spatial

            exact = spatial.point_to_mesh_distance(np.asarray(model_pts, dtype=float),
                                                   *_mesh_tri(mesh), pause=pause)
            if exact is not None and len(exact) == len(model_pts):
                return exact, list(model_pts), "exact point-to-mesh (numpy; every model sample)"
        except Exception:  # noqa: BLE001 - the reference kernel on the subset remains
            pass
    used = _stride_subset(model_pts, max_points)
    return _points_to_mesh_exact(used, mesh, pause=pause), used, "exact point-to-mesh (numpy)"


def _stride_subset(points, max_points):
    """The uniform cap: every ``stride``-th point of ``points`` (all of them when they fit)."""
    if len(points) <= max_points:
        return list(points)
    stride = max(1, (len(points) + max_points - 1) // max_points)
    return points[::stride]


def _exact_raw_distances(mesh, shape, scan_pts, model_pts, budget_s=15.0,
                         max_points=1600, max_sew_facets=200_000, pause=None, warn_mm=None):
    """EXACT point-to-surface distances on a deterministic subset; sampled nearest-neighbour
    only where the exact method is unavailable for a GEOMETRIC reason.

    Sampled nearest-neighbour carries a cloud-spacing error that no budget can
    remove from FLAT faces (OCC tessellates them as two giant triangles, and a
    capped subdivision still leaves grid-vs-grid misalignment of whole
    millimetres on a geometrically exact model). ``distToShape`` has none: a
    point on the surface measures 0 whatever the tessellation. Scan→model is
    exact per point against the real shape; model→scan is exact per point
    against the scan's own triangles (up to ``max_sew_facets``); anything beyond
    those bounds, or refused by the kernel, falls back to the sampled clouds —
    and the returned engine string says which it is.

    Deterministic. ``budget_s`` is accepted for compatibility and NOT used: the
    scan→model pass used to be abandoned after 15 s of wall-clock time and
    silently replaced by sampled distances, so the same geometry reported a
    maximum of 20.9 mm under CPU load and 5.3 mm on a quiet machine. Both passes
    are bounded by counts, so their result depends on the geometry alone; only
    the time it takes depends on the machine. ``pause`` (a cooperative GUI task's
    ``cad.dispatch.breathe``) is called every 32 exact scan distances and between
    the model-side chunks.

    Scan→model measures the stride/importance subset (at most ``max_points`` scan
    points). Model→scan measures EVERY model sample whenever the accelerated
    kernel serves the whole cloud (`_model_to_scan`): the model cloud's order is
    the tessellation's vertex order, which FreeCAD does not reproduce from build
    to build, so a subset picked by index from it gave different rows for the
    same solid. The samples beyond ``warn_mm`` are measured from the model's own
    surface (``_worst_on_surface``)."""
    d_scan = d_model = None
    eng_scan = eng_model = "sampled-NN"

    try:
        # the cap closes over THIS call's max_points (``_stride_subset`` takes it as an argument):
        # a bare reference to the module function raised inside this try and silently degraded
        # the rows to sampled distances — caught by test_tools_recon on 2026-12-03
        sel = _importance_sample(scan_pts, model_pts,
                                 lambda pts: _stride_subset(pts, max_points))
        out, how = _boundary_distances(sel, shape, pause=pause)
        out = [float(x) for x in out if x == x and not math.isinf(x)]
        d_scan = out or None
        eng_scan = ("exact distToShape to the model boundary (candidate faces by tessellation "
                    "hierarchy)" if how == "oracle" else
                    "exact distToShape to the model boundary (every face)")
    except Exception:  # noqa: BLE001 - the sampled fallback always remains
        d_scan = None
    if d_scan is None:
        d_scan, eng_scan = _distances(scan_pts, model_pts)
        eng_scan += " (fallback: the exact pass was refused)"

    try:
        import numpy as np

        # the numpy point-to-mesh pass never SEWS (the triangle-BRep sewing
        # that hung the kernel on self-intersecting meshes is gone); the old
        # 4,000-facet gate was that sewing gate — the sampled-NN fallback it
        # forced on big meshes read whole millimetres of phantom distance on
        # flat faces (case 07: m2s.max 7.5 mm while the exact s2m bound was
        # 0.72). Chunks bound the memory; the facet count bounds the work.
        if int(getattr(mesh, "CountFacets", 10 ** 9)) <= max_sew_facets:
            exact, used, eng_model = _model_to_scan(model_pts, mesh, max_points, pause=pause)
            if exact is not None and np.all(np.isfinite(exact)):
                used, exact, dropped = _drop_phantom_max(used, [float(x) for x in exact],
                                                         shape, pause=pause)
                d_model = list(exact)
                if dropped:
                    eng_model += f"; {dropped} tessellation-phantom sample(s) excluded"
                if warn_mm is not None:
                    try:
                        d_model, moved = _worst_on_surface(used, d_model, shape, mesh, float(warn_mm), pause=pause)
                    except Exception:  # noqa: BLE001 - a kernel refusal keeps the samples as they are
                        moved = 0
                    if moved:
                        eng_model += f"; the {moved} worst measured from the model's surface"
    except Exception:  # noqa: BLE001
        d_model = None
    if d_model is None:
        d_model, eng_model = _distances(model_pts, scan_pts)
        eng_model += (" (fallback: the scan has more than "
                      f"{max_sew_facets:,} facets)" if int(getattr(mesh, "CountFacets", 0)) > max_sew_facets
                      else " (fallback: the exact pass was refused)")
        _pts, d_model, dropped = _drop_phantom_max(model_pts, d_model, shape, pause=pause)
        if dropped:
            eng_model += f"; {dropped} tessellation-phantom sample(s) excluded"
    return d_scan, eng_scan, d_model, eng_model


def _methods(distances, scan_pts, model_pts):
    """How each direction's distances were obtained, as data (value, method, exact or
    approximate, how many points the exact pass covered) — the ``samples`` row's text
    carries the same facts for the reader."""
    d_scan, scan_engine, d_model, model_engine = distances

    def one(values, engine, available):
        return {"engine": engine, "exact": engine.startswith("exact"),
                "points": len(values) if values is not None else 0, "available_points": len(available),
                "completion": "complete" if values else "unavailable"}

    return {"scan_to_model": one(d_scan, scan_engine, scan_pts),
            "model_to_scan": one(d_model, model_engine, model_pts)}


def deviation_rows(mesh, shape, *, a="scan", b="model", warn_mm=0.3, budget_s=20.0,
                   clock=None, mask=None, pause=None) -> list:
    """PASS/WARN deviation rows (never FAIL) comparing the source mesh with the reconstructed
    ``shape``: per-direction RMS / P95 / P99 / max and the two-sided Hausdorff estimate.

    G6 measured-only ``mask``: ``{"scan_exclude_indices": [vertex indices into the mesh],
    "model_regions": [{"points": closed 3D ring, "normal": plane normal, "tol_mm": band}],
    "note": str}`` — scan vertices on synthetic (repair-created) facets and model samples
    inside missing regions are excluded, and a ``measured_only`` row reports the counts so
    the masking is never silent. ``None`` (default) keeps the historic behaviour."""
    excl = [int(i) for i in (mask.get("scan_exclude_indices") or ())] if mask else []
    scan_pts = _mesh_points(mesh, exclude_vertices=excl)
    model_pts = _shape_points(shape)
    scan_pts, model_pts, masked = _apply_mask(scan_pts, model_pts, mask,
                                              excluded_scan=len(excl))
    rows = _build_rows(scan_pts, model_pts, a=a, b=b, warn_mm=warn_mm,
                       distances=_exact_raw_distances(mesh, shape, scan_pts, model_pts,
                                                      pause=pause, budget_s=budget_s, warn_mm=warn_mm))
    if masked is not None:
        rows.append(_measured_only_row(masked, a, b))
    return rows


def registered_deviation(mesh, shape, *, a="scan", b="model", warn_mm=0.3, budget_s=20.0,
                   max_icp_points=4000, clock=None, mask=None, register=True, pause=None):
    """Raw deviation + numpy ICP registration + aligned deviation, one sampling policy for
    both sides (registration mandate 2026-11-14). Returns ``{"raw", "aligned",
    "registration", "mask"}``; ``aligned`` is None whenever the registration is invalid or
    non-converged — it is reported as a lower bound only and NEVER changes the
    reconstruction outcome (the caller keeps using ``raw``). The transform maps scan→model
    (``p' = R @ p + t``). The G6 ``mask`` (see ``deviation_rows``) is applied ONCE, by
    index, before anything else — raw and aligned rows therefore measure the identical
    measured-only point sets (parity preserved; exclusions are index-based so they are
    transform-invariant).

    ``register=False`` skips the ICP block entirely (the refinement re-measure path:
    RAW is what decides, and the aligned rows are not needed to compare two candidate
    states of the same frame) — ``aligned``/``registration`` come back None and the raw
    rows are byte-identical to the registered call's."""
    import numpy as np

    # Deterministic: ``budget_s`` / ``clock`` are accepted for compatibility and not used. The
    # registration used to be skipped when the raw rows had used up the wall-clock budget, so the
    # same geometry had aligned rows on a quiet machine and none under load.
    excl = [int(i) for i in (mask.get("scan_exclude_indices") or ())] if mask else []
    scan_pts = _mesh_points(mesh, exclude_vertices=excl)
    model_pts = _shape_points(shape)
    scan_pts, model_pts, masked = _apply_mask(scan_pts, model_pts, mask,
                                              excluded_scan=len(excl))
    distances = _exact_raw_distances(mesh, shape, scan_pts, model_pts, pause=pause, warn_mm=warn_mm)
    methods = _methods(distances, scan_pts, model_pts)
    raw = _build_rows(scan_pts, model_pts, a=a, b=b, warn_mm=warn_mm, distances=distances)
    if masked is not None:
        raw.append(_measured_only_row(masked, a, b))
    if not register:
        return {"raw": raw, "aligned": None, "registration": None, "mask": masked, "methods": methods}
    from . import register

    if len(scan_pts) < 4 or len(model_pts) < 4:
        return {"raw": raw, "aligned": None, "registration": None, "mask": masked,
                "methods": methods}
    stride = max(1, (len(scan_pts) + max_icp_points - 1) // max_icp_points)
    scan_sub = np.asarray(scan_pts[::stride], dtype=float)
    centroids, normals = shape_points_and_normals(shape)
    mstride = max(1, (len(centroids) + max_icp_points - 1) // max_icp_points)
    centroids, normals = centroids[::mstride], normals[::mstride]
    reg = register.icp_register(scan_sub, centroids, normals, method="auto")
    if not reg.get("valid"):
        # planar-blind rescue: point-to-plane on the sampled surface cannot see in-plane
        # sliding (a box's flat faces); the DENSIFIED surface samples (issue #13 — raw
        # tessellation vertices are a prismatic solid's 8 corners, far too few) make
        # point-to-point observable and converge where the normal-only view cannot
        retry = register.icp_register(scan_sub, centroids, None,
                                      method="point_to_point")
        if retry.get("valid"):
            retry["method"] = "point_to_plane→point_to_point(surface samples)"
            retry["warnings"] = (["point-to-plane on the surface samples did not converge; "
                                  "sample-based point_to_point fallback: "]
                                 + (reg.get("warnings") or []) + retry.get("warnings", []))
            reg = retry
    if not reg.get("valid"):
        return {"raw": raw, "aligned": None, "registration": reg, "mask": masked, "methods": methods}
    # Issue #13: a CONVERGED registration can still be one of several equally good alignments
    # (symmetric or degenerate geometry admits 180°-flip twins). The bounded PCA second
    # opinion marks it — the aligned rows stay (a lower bound of SOME good alignment) but are
    # reported unreliable; they never touch the outcome either way.
    try:
        _, amb = register._pca_init(scan_sub, centroids)
        if amb.get("ambiguous"):
            reg = dict(reg)
            reg["ambiguous"] = True
            reg["warnings"] = reg.get("warnings", []) + [
                "alignment AMBIGUOUS (symmetric or degenerate geometry): several rigid "
                "transforms fit equally well — the aligned numbers are unreliable"]
    except Exception:  # noqa: BLE001 - the probe is advisory and never blocks the rows
        pass
    R, t = np.asarray(reg["R"]), np.asarray(reg["t"])
    aligned_pts = (R @ np.asarray(scan_pts, dtype=float).T).T + t
    aligned = _build_rows(aligned_pts, model_pts, a=a, b=b, warn_mm=warn_mm,
                          engine_note="; AFTER ICP registration (aligned = lower bound; "
                                      "raw remains authoritative)")
    raw_h = next((r["value"] for r in raw if r["id"] == "hausdorff"), math.inf)
    alg_h = next((r["value"] for r in aligned if r["id"] == "hausdorff"), math.inf)
    if alg_h > raw_h:
        # a converged ICP can still be a WRONG local minimum (e.g. partial overlap): a
        # registration that worsens the deviation is harmful and gets discarded
        reg = dict(reg)
        reg["valid"] = False
        reg["warnings"] = reg.get("warnings", []) + [
            f"registration WORSENED the deviation ({raw_h:.3f} → {alg_h:.3f} mm Hausdorff; "
            "wrong local minimum) — aligned result discarded, raw stays authoritative"]
        return {"raw": raw, "aligned": None, "registration": reg, "mask": masked, "methods": methods}
    return {"raw": raw, "aligned": aligned, "registration": reg, "mask": masked, "methods": methods}


def exact_iou(mesh, shape, *, facet_cap: int = 20000, a: str = "scan", b: str = "model") -> dict:
    """Exact OCC boolean intersection-over-union: ``volume(A∩B) / volume(A∪B)`` between the
    reconstructed ``shape`` and the SEWN scan solid (D-1; the CADBench-comparable acceptance
    metric, DISTINCT from the sampled deviation rows — those stay authoritative for the outcome).

    Honest on every failure mode: a mesh above ``facet_cap`` facets (boolean cost on ordinary
    laptops), a sew failure, a boolean error, an invalid shape or a degenerate union each return
    ``{"iou": None, "note": <the reason>}`` — never a substituted metric, never a guessed value.
    The elapsed time is reported so the caller can tighten the cap from evidence."""
    t0 = time.monotonic()
    out = {"kind": "exact_iou", "a": a, "b": b, "iou": None, "note": "",
           "elapsed_s": 0.0}
    try:
        facets = int(mesh.CountFacets)
    except Exception:  # noqa: BLE001 - no facet count, no honest cost bound
        out["note"] = "facet count unavailable"
        return out
    if facets > facet_cap:
        out["note"] = f"skipped: {facets} facets above the {facet_cap} cap (boolean cost)"
        return out
    from ..cad.imported import solid_from_mesh

    try:
        scan_solid, _sew_note = solid_from_mesh(mesh)
    except Exception as exc:  # noqa: BLE001 - a failed sew is a reported skip
        out["note"] = f"sew failed: {type(exc).__name__}"
        return out
    if scan_solid is None or scan_solid.Volume <= 0:
        out["note"] = "scan solid not sewable (open or zero-volume)"
        return out
    if shape is None or not shape.isValid() or shape.Volume <= 0:
        out["note"] = "reconstructed shape invalid or zero-volume"
        return out
    try:
        inter = shape.common(scan_solid).Volume
        union = shape.Volume + scan_solid.Volume - inter
    except Exception as exc:  # noqa: BLE001 - OCC boolean failures are a reported skip
        out["note"] = f"boolean failed: {type(exc).__name__}"
        return out
    out["elapsed_s"] = round(time.monotonic() - t0, 2)
    if union <= 0:
        out["note"] = "degenerate union (zero volume)"
        return out
    if inter <= 0:
        # physically impossible for solids whose bounding boxes overlap: the sew of a
        # NOISY mesh can yield a degenerate solid against which OCC's common() silently
        # returns empty (observed: iou 0.0 with both volumes positive on the noisy
        # bracket). Reporting 0.0 would claim a measured zero overlap that does not
        # exist — the honest outcome is "cannot compute".
        bi = shape.BoundBox
        bj = scan_solid.BoundBox
        overlap = (min(bi.XMax, bj.XMax) - max(bi.XMin, bj.XMin) > 0
                   and min(bi.YMax, bj.YMax) - max(bi.YMin, bj.YMin) > 0
                   and min(bi.ZMax, bj.ZMax) - max(bi.ZMin, bj.ZMin) > 0)
        out["note"] = ("empty intersection despite overlapping bounding boxes "
                       "(degenerate sewn solid)" if overlap
                       else "the shapes' bounding boxes do not overlap (frame mismatch?)")
        return out
    out["iou"] = round(inter / union, 4)
    return out
