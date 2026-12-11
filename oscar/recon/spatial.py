"""Exact point-to-triangle-soup distance, accelerated by a conservative bounding-volume hierarchy.

`point_to_mesh_distance(points, A, B, C)` returns, bit for bit, what the brute-force
``deviation._points_to_mesh_exact`` returns: ``out[i] = min over triangles T of f(p_i, T)``, where ``f``
is that function's closed-triangle distance — the distance to the plane projection when the triangle has
area and its barycentric test says the projection is inside, else the smallest distance to the three
closed segments — with its ``1e-30`` clamps. There the kernel runs on all ``n * m`` pairs (71 s for 1,600
points against a 34,628-facet scan); here it runs only on the triangles that can still be the nearest
one. They are found through lower bounds on ``f`` that are proven below never to exclude the true
minimum, so the minimum over the evaluated triangles IS the minimum over all of them — the same
float64, not a close one: every evaluated ``f(p, T)`` is the same operation sequence as the reference's,
and the reference takes its minimum over a superset of the evaluated pairs.

Pure numpy (scipy's cKDTree, when importable, only seeds the first upper bound); no document access;
any thread (no shared state: an index is built per call or reused read-only through ``index=``).
"""

import numpy as np

try:
    from scipy.spatial import cKDTree as _cKDTree      # the first upper bound only; optional
except Exception:  # noqa: BLE001 - pragma: no cover - without scipy the numpy descent seeds instead
    _cKDTree = None

__all__ = ["point_to_mesh_distance", "TriangleSoupIndex"]

_EPS = float(np.finfo(np.float64).eps)     # 2^-52: twice the IEEE round-to-nearest unit 2^-53
_NN_MIN = 1e-20      # a triangle WITH area but |n|^2 below this: its 1e-30 clamps are near binding
_MU_MAX = 0.01       # ... and one that needs a wider relative margin than this: evaluated for EVERY point
_LEAFSIZE = 8        # triangles per leaf of the hierarchy
_SEED_K = 4          # nearest centroids evaluated exactly first: the first upper bound
_POINTS_PER_BLOCK = 1024    # points between two pause() calls
_DENSE_FRACTION = 0.5       # more than this share of a block's pairs reached at leaf level: run it densely
_DENSE_MAX_COORD = 1e60     # beyond this the formula risks overflow (terms ~ coordinate^4): run unfiltered


# ----------------------------------------------------------------------------------------------------------
# THE BOUND (proof; the worked derivation is in
# docs/research/mesh-to-parametric-implementation/SPATIAL_ACCELERATION.md)
# ----------------------------------------------------------------------------------------------------------
# One triangle T with corners a, b, c and one query point p — finite float64 values. With
# ab = b - a, ac = c - a, n = ab x ac, and eps = 2^-52, store per triangle
#     r     = max over corners v of fl(|v - g|)   bounding radius about the centroid g
#     L     = fl(longest edge),   s = fl(shortest of ab, ac)
#     sinA  = |n| / (|ab| |ac|)                  sine of the corner angle at a
#     mu    = 384 eps / sinA^3 + 512 eps / sinA^2 + 40000 eps^2 (L / s) / sinA^5 + 64 eps
# and per call X = the largest |coordinate| over every corner and every query point. For ANY box lo..hi
# around T write LB = dist(p, box) and diag = its diagonal, and
#     W = LB + diag + r + L + X,
#     h = the formula's own dplane = fl(|n . (p - a)| / fl(sqrt(max(|n|^2, 1e-30)))).
#
# CLAIM, for every p:
#   (a) a triangle WITHOUT area (the reference's has_area is false):          f(p, T) >= LB - 64 eps W
#   (b) a triangle with area, |n|^2 >= 1e-20 and mu <= 0.01:   f >= LB - mu W   and   f >= h - mu W.
# Hence a triangle with (1 - mu) LB > best + mu (diag + r + L + X), or (case b) with
# (1 - mu) h > best + mu (diag + r + L + X) + mu LB, cannot have f < best: ``best`` is an exact value of
# an evaluated candidate and the final minimum is <= every such value. (mu := 64 eps in case (a).)
#
# Derivation (first order in the IEEE rounding unit u = 2^-53; eps = 2u doubles every constant; a star
# marks the exact real value of the float inputs). The triangle lies in its box, so dist(p, T) >= LB; the
# centroid is a convex combination of the corners, so it lies in it too: |p - g| <= LB + diag, and every
# scale the rounding analysis involves (|p - corner|, |p - a|) is at most W.
# 1. Segment branch (inside false; the ONLY branch of a triangle without area). f = de = min of three
#    computed segment distances. The computed closest point fl(x + fl(tt * d)) has tt in [0, 1] and lies
#    within 2 eps (|x| + |d|) of a point of the segment whatever tt is, so de >= dist(p, T) - 10 eps W.
#    This needs nothing from the triangle: it holds for any finite corners, degenerate ones included.
# 2. Plane branch (inside true; reachable only when has_area is true, and for a case-(b) triangle neither
#    1e-30 clamp binds). Put rho = u / sinA, N = |ab| |ac|, p* = the exact projection of p, h* = its
#    distance to the plane, vb*, wc* = the exact barycentric coordinates of p* (Cramer's rule on the
#    same Gram system):
#      normal:       |n - n*| <= 8 u N
#      dot:          |dot - n*.(p - a)| <= 6 u |n*| |p - a| + 8 u N |p - a|
#      plane:        |dplane - h*| <= 30 rho |p - a|
#      projection:   |(proj - a) - (p* - a)| <= 32 rho |p - a| + 5 u (X + |p - a|)
#      barycentric:  |dvb| <= 170 rho (X + |p - a|) / (|ab| sinA^2) + 34 u |vb*| / sinA^2   (and so dwc),
#                    since |den - |n*|^2| <= 33 u N^2 and |ab|^2 |ac|^2 - (ab.ac)^2 = |n*|^2.
#    `inside` forces vb* >= -|dvb|, wc* >= -|dwc|, vb* + wc* <= 1 + |dvb| + |dwc|, so p* lies at most
#    (|dvb| + |dwc|) outside T measured by |ab| sinA, |ac| sinA and the altitude from a (|ac| / |bc| <=
#    1 / sinA), with |vb*| + |wc*| <= 1 + 3 (|dvb| + |dwc|) in the absolute parts:
#        inplane <= (170 eps / sinA^3 + 204 eps / sinA^2 + 17340 eps^2 (L / s) / sinA^5) W.
#    dist(p, T)^2 = h*^2 + inplane^2, so
#        f = dplane >= dist(p, T) - (185 / sinA^3 + 204 / sinA^2 + 17340 eps (L / s) / sinA^5) eps W.
# 3. Both branches: f >= dist(p, T) - (mu - 64 eps) W >= LB - mu W. mu exceeds every derived term (384,
#    512, 40000 eps, 64: factors 2.1, 2.5, 2.3, 6 over 185, 204, 17340 and the segment branch's 10); the
#    64 eps also covers the rounding of the stored r, L, diag and of the tests themselves. Plane bound:
#    in the plane branch f = h; in the segment branch f >= dist(p, T) - 10 eps W >= h* - 10 eps W >=
#    h - 15 eps W / sinA - 10 eps W. A triangle with area but |n|^2 < 1e-20 or mu > 0.01 is NOT covered:
#    it is never filtered (evaluated for every point). The plane test is skipped for case (a): the plane
#    of a triangle without area is rounding noise, h is not a bound there.
#
# How the filter uses it. The triangles are the leaves of a balanced binary hierarchy of boxes (z-order
# of the centroids, _LEAFSIZE per leaf; a node's box contains every member box). With mu, r, L replaced
# by their maxima over a node's members — call them mu_N — the box test is valid for the node as a
# whole: for a member T, LB_T >= LB_N and (1 - mu_T) LB_T >= (1 - mu_N) LB_N, so
#     f >= (1 - mu_T) LB_T - mu_T (LB_T + diag_T + r_T + L_T + X)
#       >= (1 - mu_N) LB_N - mu_N (diag_N + r_N + L_N + X);
# a node that fails it holds no triangle with f < best. Per point the traversal carries (point, node)
# pairs down the levels — each survivor's two children take the node test — until the leaves; their
# members take the triangle's own box test, then the plane test, then the exact kernel. Neither
# ``best`` nor the order of the nodes changes the result: ``best`` only ever decreases and every test is
# applied against its value at the time. (In an adversarial probe of 139,520 prunable pairs the largest
# share of its margin any formula shortfall used stayed below 1e-4; tests/test_recon_spatial.py re-runs
# a slice of it.)
# ----------------------------------------------------------------------------------------------------------


_PRE_KEYS = ("ab", "ac", "n", "safe", "root_safe", "d00", "d01", "d11", "den", "has_area",
             "bc", "l_bc", "ca", "l_ca")
_U64 = np.uint64


def _dtri(p, a, b, c, pre=None):
    """The reference's closed-triangle distance, elementwise on mutually broadcastable ``(..., 3)``
    corners.

    Every intermediate is the same float64 operation in the same order as in
    ``deviation._points_to_mesh_exact`` (only the twice-computed ``(n * ap).sum(-1)`` and ``proj - a``
    are computed once, and the per-triangle terms may come in precomputed through ``pre``: elementwise
    ufuncs and 3-element last-axis sums are bit-identical across array layouts — verified in
    tests/test_recon_spatial.py)."""
    if pre is None:
        ab, ac = b - a, c - a
        n = np.cross(ab, ac)
        nn = (n * n).sum(-1)
        safe = np.maximum(nn, 1e-30)
        root_safe = np.sqrt(safe)
        d00 = (ab * ab).sum(-1)
        d01 = (ab * ac).sum(-1)
        d11 = (ac * ac).sum(-1)
        den_raw = d00 * d11 - d01 * d01
        den = np.maximum(den_raw, 1e-30)
        has_area = den_raw > 1e-12 * (d00 * d11)
        bc, l_bc = c - b, ((c - b) ** 2).sum(-1)
        ca, l_ca = a - c, ((a - c) ** 2).sum(-1)
    else:
        ab, ac, n, safe, root_safe, d00, d01, d11, den, has_area, bc, l_bc, ca, l_ca = (
            pre[k] for k in _PRE_KEYS)
    ap = p - a
    dot = (n * ap).sum(-1)
    dplane = np.abs(dot / root_safe)
    proj = p - (dot / safe)[..., None] * n
    u = proj - a
    d20 = (ab * u).sum(-1)
    d22 = (ac * u).sum(-1)
    vb = (d11 * d20 - d01 * d22) / den
    wc = (d00 * d22 - d01 * d20) / den
    inside = has_area & (vb >= 0.0) & (wc >= 0.0) & (vb + wc <= 1.0)
    tt = np.clip((ap * ab).sum(-1) / np.maximum(d00, 1e-30), 0.0, 1.0)          # _seg(p, a, ab, d00)
    q = a + tt[..., None] * ab
    d = np.sqrt(((p - q) ** 2).sum(-1))
    pb = p - b
    tt = np.clip((pb * bc).sum(-1) / np.maximum(l_bc, 1e-30), 0.0, 1.0)         # _seg(p, b, c - b, ...)
    q = b + tt[..., None] * bc
    d = np.minimum(d, np.sqrt(((p - q) ** 2).sum(-1)))
    pc = p - c
    tt = np.clip((pc * ca).sum(-1) / np.maximum(l_ca, 1e-30), 0.0, 1.0)         # _seg(p, c, a - c, ...)
    q = c + tt[..., None] * ca
    d = np.minimum(d, np.sqrt(((p - q) ** 2).sum(-1)))
    return np.where(inside, dplane, d)


def _corners(A, B, C):
    """The three corner arrays as C-contiguous float64 ``(m, 3)`` copies (lists, float32, views:
    converted)."""
    out = []
    for name, arr in (("A", A), ("B", B), ("C", C)):
        arr = np.ascontiguousarray(np.asarray(arr, dtype=np.float64))
        if arr.ndim == 1 and arr.size == 0:
            arr = arr.reshape(0, 3)
        if arr.ndim != 2 or arr.shape[1] != 3:
            raise ValueError(f"corner array {name} must have shape (m, 3), got {arr.shape}")
        out.append(arr)
    if not (len(out[0]) == len(out[1]) == len(out[2])):
        raise ValueError("A, B and C must hold the same number of triangles")
    return out


def _per_triangle(A, B, C):
    """The formula's per-triangle terms (the same operations as `_dtri`, once per triangle) plus the
    filter's own quantities: bounding radius, longest edge, box, the relative margin ``mu`` and the
    ``ok`` mask of triangles the bound applies to."""
    ab, ac = B - A, C - A
    n = np.cross(ab, ac)
    nn = (n * n).sum(-1)
    safe = np.maximum(nn, 1e-30)
    d00 = (ab * ab).sum(-1)
    d01 = (ab * ac).sum(-1)
    d11 = (ac * ac).sum(-1)
    den_raw = d00 * d11 - d01 * d01
    den = np.maximum(den_raw, 1e-30)
    has_area = den_raw > 1e-12 * (d00 * d11)
    bc, l_bc = C - B, ((C - B) ** 2).sum(-1)
    ca, l_ca = A - C, ((A - C) ** 2).sum(-1)
    pre = dict(zip(_PRE_KEYS, (ab, ac, n, safe, np.sqrt(safe), d00, d01, d11, den, has_area,
                               bc, l_bc, ca, l_ca)))

    G = (A + B + C) / 3.0
    r = np.sqrt(np.maximum(np.maximum(((A - G) ** 2).sum(-1), ((B - G) ** 2).sum(-1)),
                           ((C - G) ** 2).sum(-1)))
    L = np.sqrt(np.maximum(np.maximum(d00, l_bc), l_ca))
    s = np.sqrt(np.minimum(d00, d11))
    lo = np.minimum(np.minimum(A, B), C)
    hi = np.maximum(np.maximum(A, B), C)
    with np.errstate(all="ignore"):
        sin_a = np.sqrt(nn) / (np.sqrt(d00) * np.sqrt(d11))
        sin_a = np.maximum(sin_a, 1e-30)      # keeps mu finite (and huge) for anything degenerate
        full = (_EPS * 384.0 / sin_a ** 3 + _EPS * 512.0 / sin_a ** 2
                + _EPS * _EPS * 40000.0 * (L / s) / sin_a ** 5 + _EPS * 64.0)
        # without area the plane branch is unreachable (step 2 only); with area the full margin is needed
        mu = np.where(has_area, full, _EPS * 64.0)
        ok = ~has_area | ((nn >= _NN_MIN) & (full <= _MU_MAX) & np.isfinite(full))
    pre.update(G=G, r=r, L=L, mu=mu, ok=ok, lo=lo, hi=hi)
    return pre


def _box_lb(lo, hi, p):
    """Distance from ``p`` to the boxes ``lo..hi`` (all broadcastable ``(..., 3)``); +inf for an empty box.
    (A bound, not a value of the formula: the column sum replaces a reduction purely for speed.)"""
    t = lo - p
    np.maximum(t, p - hi, out=t)
    np.maximum(t, 0.0, out=t)
    return np.sqrt(t[..., 0] * t[..., 0] + t[..., 1] * t[..., 1] + t[..., 2] * t[..., 2])


def _morton(q):
    """Z-order keys of integer triples ``q`` (n, 3), components in [0, 2^21): bit i of x at 3i, of y at
    3i + 1, of z at 3i + 2 (63-bit keys)."""
    spread = []
    for col in (q[:, 0], q[:, 1], q[:, 2]):
        v = col.astype(_U64)
        v = (v | (v << _U64(32))) & _U64(0x1F00000000FFFF)
        v = (v | (v << _U64(16))) & _U64(0x1F0000FF0000FF)
        v = (v | (v << _U64(8))) & _U64(0x100F00F00F00F00F)
        v = (v | (v << _U64(4))) & _U64(0x10C30C30C30C30C3)
        v = (v | (v << _U64(2))) & _U64(0x1249249249249249)
        spread.append(v)
    return spread[0] | (spread[1] << _U64(1)) | (spread[2] << _U64(2))


class _Pacer:
    """Cooperative pacing: ``rest()`` calls ``pause`` once ``budget`` pairs were evaluated since the last
    call. Whatever ``pause`` raises propagates (nothing here catches)."""
    __slots__ = ("pause", "budget", "since")

    def __init__(self, pause, budget):
        self.pause, self.budget, self.since = pause, budget, 0

    def rest(self):
        if self.pause is not None and self.since >= self.budget:
            self.pause()
            self.since = 0


_STAT_KEYS = ("listed_per_point", "box_kept_per_point", "plane_kept_per_point", "exact_per_point")


class TriangleSoupIndex:
    """Prepared acceleration structure for ONE fixed triangle soup ``(A, B, C)`` (corner arrays of shape
    ``(m, 3)``). Building costs O(m log m); a caller that queries the same mesh repeatedly (the hole-rim
    probes) builds it once and passes it as ``index=``. Immutable and shareable between threads."""

    def __init__(self, A, B, C):
        A, B, C = _corners(A, B, C)
        self.A, self.B, self.C = A, B, C
        self.m = m = len(A)
        self.n_unfilterable = m
        self.depth = 0
        self._dense = True            # no filtering at all: the reference's own full pass
        self._pre = None
        self._bad = np.zeros(0, dtype=np.intp)
        self._pre_bad = None
        self._ok = self._bad
        self.X0 = 0.0
        self._N = self._RS = self._lo = self._hi = None
        self._leaf = self._LO = self._HI = self._LOc = self._HIc = self._MU = self._node_base = None
        self._tree = None
        if not m:
            return
        finite = bool(np.isfinite(A).all() and np.isfinite(B).all() and np.isfinite(C).all())
        pre = _per_triangle(A, B, C)
        self._pre = pre
        self.X0 = float(max(np.abs(A).max(), np.abs(B).max(), np.abs(C).max())) if finite else np.inf
        self._N = np.where(pre["has_area"][:, None], pre["n"], 0.0)    # plane test only where it is a bound
        self._RS = pre["root_safe"]
        self._mu, self._r, self._L = pre["mu"], pre["r"], pre["L"]
        self._bad = np.flatnonzero(~pre["ok"])
        self.n_unfilterable = int(len(self._bad))
        self._pre_bad = {k: pre[k][self._bad][None] for k in _PRE_KEYS} if len(self._bad) else None
        if not finite or self.X0 > _DENSE_MAX_COORD:
            return                   # keep _dense
        self._dense = False
        self._build(pre)

    def _build(self, pre):
        """The box hierarchy over the triangles the bound applies to (positions 0..M-1 = entries of
        ``self._ok``): leaves of ``_LEAFSIZE`` consecutive triangles in z-order, and per level the box and
        the margin maxima of every node (an empty, never-passing box for the padding nodes)."""
        ok = self._ok = np.flatnonzero(pre["ok"])
        M = len(ok)
        if not M:
            return
        lo, hi = pre["lo"][ok], pre["hi"][ok]
        self._lo, self._hi = lo, hi
        diag_t = np.sqrt(((hi - lo) ** 2).sum(-1))
        self._base_t = pre["mu"][ok] * (diag_t + pre["r"][ok] + pre["L"][ok])      # X is added per call
        G = pre["G"][ok]
        base = G.min(0)
        span = G.max(0) - base
        scale = np.where(span > 0, ((1 << 21) - 1) / np.where(span > 0, span, 1.0), 0.0)
        q = np.clip(np.floor((G - base) * scale), 0, (1 << 21) - 1).astype(np.int64)
        order = np.argsort(_morton(q), kind="stable")

        leaf = _LEAFSIZE
        n_leaves = -(-M // leaf)
        depth = (n_leaves - 1).bit_length()
        pad = 1 << depth
        table = np.full((pad, leaf), -1, dtype=np.intp)
        table.ravel()[:M] = np.arange(M, dtype=np.intp)[order]
        self._leaf = table
        self.depth = depth
        self._tree = _cKDTree(np.ascontiguousarray(G)) if _cKDTree is not None else None
        starts = np.arange(0, M, leaf)
        stacks = []
        for arr, fn in ((lo[order], np.minimum), (hi[order], np.maximum), (G[order], np.minimum),
                        (G[order], np.maximum)):
            level = np.full((pad, 3), np.inf if fn is np.minimum else -np.inf)
            level[:n_leaves] = fn.reduceat(arr, starts, axis=0)
            stacks.append([level])
        for arr in (pre["mu"][ok], pre["r"][ok], pre["L"][ok]):
            level = np.zeros(pad)
            level[:n_leaves] = np.maximum.reduceat(arr[order], starts)
            stacks.append([level])
        for _ in range(depth):
            for stack, fn in ((stacks[0], np.minimum), (stacks[1], np.maximum), (stacks[2], np.minimum),
                              (stacks[3], np.maximum), (stacks[4], np.maximum), (stacks[5], np.maximum),
                              (stacks[6], np.maximum)):
                below = stack[-1]
                stack.append(fn(below[0::2], below[1::2]))
        self._LO, self._HI = stacks[0][::-1], stacks[1][::-1]
        self._LOc, self._HIc = stacks[2][::-1], stacks[3][::-1]      # centroid boxes: the descent only
        self._MU, r_n, L_n = stacks[4][::-1], stacks[5][::-1], stacks[6][::-1]
        self._node_base = []          # per level: mu_N (diag_N + r_N + L_N); X is added per call
        for level in range(depth + 1):
            diag = np.sqrt(((self._HI[level] - self._LO[level]) ** 2).sum(-1))
            with np.errstate(invalid="ignore"):
                self._node_base.append(self._MU[level] * (diag + r_n[level] + L_n[level]))

    #  reuse guard -----------------------------------------------------------------------------------------
    def check(self, A, B, C):
        """Raise ``ValueError`` unless ``A, B, C`` are the triangles this index was built from."""
        for name, arr, ref in (("A", A, self.A), ("B", B, self.B), ("C", C, self.C)):
            arr = np.asarray(arr)
            if arr.shape != ref.shape or not np.array_equal(arr, ref):
                raise ValueError(f"index was built for other triangles (corner array {name} differs)")

    def triangles(self):
        """The indexed corner arrays ``(A, B, C)`` (float64, contiguous, shape ``(m, 3)``)."""
        return self.A, self.B, self.C

    #  the exact kernel on a pair list (also the tests' window into the per-pair values) -------------------
    def _exact(self, P, pidx, tidx):
        return _dtri(P[pidx], self.A[tidx], self.B[tidx], self.C[tidx])

    def _pair_distance(self, points, pidx, tidx):
        """Test hook: the reference's per-pair value ``f(points[pidx[k]], triangle tidx[k])`` for all k."""
        P = np.ascontiguousarray(np.asarray(points, dtype=np.float64))
        return self._exact(P, np.asarray(pidx, dtype=np.intp), np.asarray(tidx, dtype=np.intp))

    #  query -----------------------------------------------------------------------------------------------
    def query(self, points, *, pause=None, max_pairs=100_000, stats=None):
        """``out[i]`` = the exact distance from ``points[i]`` to the closed triangle soup, or ``None`` when
        ``points`` or the soup is empty — bit for bit ``deviation._points_to_mesh_exact``'s result.

        ``pause`` (a cooperative GUI task's ``cad.dispatch.breathe``) is called between point blocks (never
        before the first) and, inside a block, before further exact work once ``max_pairs`` pairs were
        evaluated since the last call; whatever it raises propagates. ``max_pairs`` bounds the
        point-triangle pairs of every vectorised block. ``stats`` (a dict) receives per-point counts
        (``listed``: leaf members reached by the traversal, ``box_kept`` / ``plane_kept``: those passing
        the triangle's box test / the plane test, ``exact``: exact kernel evaluations)."""
        P = np.ascontiguousarray(np.asarray(points, dtype=np.float64))
        if P.ndim == 1 and P.size == 0:
            P = P.reshape(0, 3)
        if P.ndim != 2 or P.shape[1] != 3:
            raise ValueError(f"points must have shape (n, 3), got {P.shape}")
        n = len(P)
        if not n or not self.m:
            return None
        max_pairs = max(1, int(max_pairs))
        if stats is not None:
            for key in _STAT_KEYS:
                stats[key] = np.zeros(n, dtype=np.int64)
            stats.update(depth=self.depth, unfilterable=self.n_unfilterable,
                         dense_pass=bool(self._dense), dense_blocks=0)
        if self._dense or not np.isfinite(P).all() or float(np.abs(P).max()) > _DENSE_MAX_COORD:
            if stats is not None:
                stats["exact_per_point"][:] = self.m
            return self._dense_pass(P, pause, max_pairs)
        X = max(self.X0, float(np.abs(P).max()))
        # per-call bound terms (they depend on X): passed down, never stored on the index
        ctx = ([], [], np.zeros(0), np.zeros(0))
        if len(self._ok):
            mu_t = self._mu[self._ok]
            ctx = ([1.0 - mu for mu in self._MU],
                   [b + mu * X for b, mu in zip(self._node_base, self._MU)],
                   1.0 - mu_t, self._base_t + mu_t * X)
        out = np.empty(n)
        pacer = _Pacer(pause, max_pairs)
        for start in range(0, n, _POINTS_PER_BLOCK):
            if pause is not None and start:
                pause()
            pacer.since = 0
            stop = min(n, start + _POINTS_PER_BLOCK)
            st = None
            if stats is not None:
                st = [stats[key][start:stop] for key in _STAT_KEYS] + [stats]
            out[start:stop] = self._block(P[start:stop], ctx, pacer, max_pairs, st)
        return out

    def within(self, points, radius):
        """Per point, the triangle indices whose bounding box lies within ``radius`` of it: a superset
        of the triangles whose distance to the point is at most ``radius`` (the distance to a box is a
        lower bound of the distance to anything inside it). The triangles the acceleration bound does
        not cover are always included. ``radius`` is one value or one value per point. The same
        hierarchy as ``query``, walked with a fixed radius in place of the running minimum."""
        P = np.ascontiguousarray(np.asarray(points, dtype=np.float64))
        if P.ndim == 1 and P.size == 0:
            P = P.reshape(0, 3)
        if P.ndim != 2 or P.shape[1] != 3:
            raise ValueError(f"points must have shape (n, 3), got {P.shape}")
        n = len(P)
        R = np.broadcast_to(np.asarray(radius, dtype=np.float64), (n,))
        out = [set(self._bad.tolist()) for _ in range(n)]
        if not n or not self.m:
            return out
        ok = self._ok
        if self._dense or not len(ok):
            lo, hi = self._lo, self._hi
            if not len(ok):
                lo, hi = self._pre["lo"], self._pre["hi"]
            every = np.arange(self.m, dtype=np.intp)
            for i in range(n):
                out[i].update(every[_box_lb(lo, hi, P[i]) <= R[i]].tolist())
            return out
        pidx = np.arange(n, dtype=np.intp)
        nid = np.zeros(n, dtype=np.intp)
        for level in range(self.depth + 1):
            lb = _box_lb(self._LO[level][nid], self._HI[level][nid], P[pidx])
            keep = lb <= R[pidx]
            if not keep.all():
                pidx, nid = pidx[keep], nid[keep]
            if not pidx.size:
                return out
            if level < self.depth:
                pidx = np.repeat(pidx, 2)
                nid = np.repeat(nid, 2)
                nid *= 2
                nid[1::2] += 1
        take = max(1, _POINTS_PER_BLOCK // _LEAFSIZE)
        for s in range(0, pidx.size, take):
            pi, leaves = pidx[s:s + take], self._leaf[nid[s:s + take]]
            pos, lb = self._leaf_lb(P, pi, leaves)
            keep = (leaves >= 0) & (lb <= R[pi][:, None])
            rr, cc = np.nonzero(keep)
            for r, c in zip(rr.tolist(), cc.tolist()):
                out[pi[r]].add(int(ok[pos[r, c]]))
        return out

    def _dense_pass(self, P, pause, max_pairs):
        """The reference's own pass (non-finite or astronomically large inputs): every pair, chunked."""
        rows = max(1, max_pairs // self.m)
        out = np.empty(len(P))
        pre = self._pre
        pb = {k: pre[k][None] for k in _PRE_KEYS}
        for s in range(0, len(P), rows):
            if pause is not None and s:
                pause()
            d = _dtri(P[s:s + rows][:, None, :], self.A[None], self.B[None], self.C[None], pb)
            out[s:s + rows] = d.min(axis=1)
        return out

    def _leaf_lb(self, Pb, pidx, leaves):
        """The leaf members' own box distances: ``leaves`` is a (k, _LEAFSIZE) slab of positions (-1
        padded), ``pidx`` the k points; returns the positions (padding mapped to 0) and the distances."""
        pos = np.where(leaves < 0, 0, leaves)
        return pos, _box_lb(self._lo[pos], self._hi[pos], Pb[pidx][:, None, :])

    def _block(self, Pb, ctx, pacer, max_pairs, st):
        """The distances of one block of points ``Pb`` (``ctx``: this call's bound terms — the node and
        triangle ``1 - mu`` and ``mu (diag + r + L + X)`` per level / per triangle; ``st``: counters)."""
        S_node, B_node, S_t, B_t = ctx
        c = len(Pb)
        best = np.full(c, np.inf)
        # 1. triangles the bound does not cover: evaluated for every point (as a dense block)
        bad = self._bad
        if len(bad):
            rows = max(1, max_pairs // len(bad))
            for s in range(0, c, rows):
                pacer.rest()
                d = _dtri(Pb[s:s + rows][:, None, :], self.A[bad][None], self.B[bad][None],
                          self.C[bad][None], self._pre_bad)
                best[s:s + rows] = np.minimum(best[s:s + rows], d.min(axis=1))
                pacer.since += d.size
                if st is not None:
                    st[3][s:s + rows] += len(bad)
        ok = self._ok
        if not len(ok):
            return best
        # 2. seed — the first (finite) upper bound every later test is compared against, so it must be
        #    TIGHT: a loose one lets the traversal reach most of the tree. The nearest centroids (a true
        #    kd-tree) are the best proxy for the nearest triangles; their exact values are evaluated.
        k = min(_SEED_K, len(ok))
        if self._tree is not None:
            seed_pos = self._tree.query(Pb, k=k)[1].reshape(c, k)
        else:
            # without scipy: descend through the centroid boxes to one leaf and take its nearest boxes
            nid = np.zeros(c, dtype=np.intp)
            for level in range(self.depth):
                child = nid[:, None] * 2 + np.array([[0, 1]])
                lb = _box_lb(self._LOc[level + 1][child], self._HIc[level + 1][child], Pb[:, None, :])
                nid = child[np.arange(c), lb.argmin(axis=1)]
            pos, lb = self._leaf_lb(Pb, np.arange(c), self._leaf[nid])
            near = np.argpartition(lb, k - 1, axis=1)[:, :k]
            seed_pos = pos[np.repeat(np.arange(c), k), near.ravel()].reshape(c, k)
        rows = np.repeat(np.arange(c), k)
        pacer.rest()
        f = self._exact(Pb, rows, ok[seed_pos.ravel()])
        pacer.since += f.size
        best = np.minimum(best, f.reshape(c, k).min(axis=1))
        if st is not None:
            st[3] += k
        # 3. the traversal: (point, node) pairs down the levels, each survivor's two children taking the
        #    node test; the leaves reached expand to their members
        pidx = np.arange(c, dtype=np.intp)
        nid = np.zeros(c, dtype=np.intp)
        for level in range(self.depth + 1):
            lb = _box_lb(self._LO[level][nid], self._HI[level][nid], Pb[pidx])
            keep = lb * S_node[level][nid] <= best[pidx] + B_node[level][nid]
            if not keep.all():
                pidx, nid = pidx[keep], nid[keep]
            if not pidx.size:
                return best
            if level < self.depth:
                pidx = np.repeat(pidx, 2)
                nid = np.repeat(nid, 2)
                nid *= 2                 # children 2i and 2i + 1 of every surviving node i
                nid[1::2] += 1
        # 4. the leaves reached: every member takes its own box test, then the plane test, then the kernel
        if pidx.size * _LEAFSIZE > _DENSE_FRACTION * c * len(ok):
            # more triangles reachable than half the soup: the reference's own dense pass is cheaper
            if st is not None:
                st[4]["dense_blocks"] += 1
            return self._dense_ok(Pb, best, pacer, max_pairs, st)
        take = max(1, max_pairs // _LEAFSIZE)
        for s in range(0, pidx.size, take):
            pi, leaves = pidx[s:s + take], self._leaf[nid[s:s + take]]
            pos, lb = self._leaf_lb(Pb, pi, leaves)
            keep = (leaves >= 0) & (lb * S_t[pos] <= best[pi][:, None] + B_t[pos])
            rr, cc = np.nonzero(keep)
            if not rr.size:
                continue
            if st is not None:
                st[0] += np.bincount(pi, minlength=c) * _LEAFSIZE
                st[1] += np.bincount(pi[rr], minlength=c)
            self._finish(Pb, pi[rr], pos[rr, cc], lb[rr, cc], ctx, best, pacer, st)
        return best

    def _dense_ok(self, Pb, best, pacer, max_pairs, st):
        """Brute force over the triangles the bound applies to, for the points of this block (the
        unfilterable ones were evaluated before). Never wrong — a superset of the candidates."""
        ok = self._ok
        pre = self._pre
        pre_ok = {key: pre[key][ok][None] for key in _PRE_KEYS}
        A, B, C = self.A[ok], self.B[ok], self.C[ok]
        rows = max(1, max_pairs // len(ok))
        for s in range(0, len(Pb), rows):
            pacer.rest()
            d = _dtri(Pb[s:s + rows][:, None, :], A[None], B[None], C[None], pre_ok)
            best[s:s + rows] = np.minimum(best[s:s + rows], d.min(axis=1))
            pacer.since += d.size
            if st is not None:
                st[3][s:s + rows] += len(ok)
        return best

    def _finish(self, Pb, pidx, pos, lb, ctx, best, pacer, st):
        """Candidates that passed the box test: the plane test, then the exact kernel; the per-point
        minimum folds into ``best``."""
        _, _, S_t, B_t = ctx
        t = self._ok[pos]
        h = np.abs((self._N[t] * (Pb[pidx] - self.A[t])).sum(-1) / self._RS[t])   # the formula's own dplane
        keep = h * S_t[pos] <= best[pidx] + B_t[pos] + self._mu[t] * lb           # plane test
        if st is not None:
            counts = np.bincount(pidx[keep], minlength=len(best))
            st[2] += counts
            st[3] += counts
        if not keep.all():
            pidx, t = pidx[keep], t[keep]
        if not pidx.size:
            return
        pacer.rest()
        f = _dtri(Pb[pidx], self.A[t], self.B[t], self.C[t])
        pacer.since += f.size
        starts = np.flatnonzero(np.concatenate(([True], pidx[1:] != pidx[:-1])))
        best[pidx[starts]] = np.minimum(best[pidx[starts]], np.minimum.reduceat(f, starts))


def point_to_mesh_distance(points, A, B, C, *, pause=None, max_pairs=100_000, index=None, stats=None):
    """EXACT distance from every point to the closed triangle soup of corners ``A[i], B[i], C[i]`` — bit
    for bit what ``deviation._points_to_mesh_exact(points, mesh, tri=(A, B, C))`` returns (``None`` when
    ``points`` or the soup is empty), computed on the triangles that can still be the nearest one only.

    ``points``: ``(n, 3)`` array-like (any float-convertible dtype). ``pause`` (a callable) is called
    between point blocks and, inside one, between vectorised blocks of ``max_pairs`` point-triangle
    pairs; whatever it raises propagates. ``index``: a `TriangleSoupIndex` built from the SAME ``A, B,
    C`` (verified; a mismatch raises ``ValueError``) skips the rebuild for repeated queries against one
    mesh. ``stats``: a dict that receives per-point counts (see `TriangleSoupIndex.query`)."""
    A, B, C = _corners(A, B, C)
    if index is not None:
        index.check(A, B, C)
    else:
        index = TriangleSoupIndex(A, B, C)
    return index.query(points, pause=pause, max_pairs=max_pairs, stats=stats)
