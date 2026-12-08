"""Mesh diagnostics and repair for the reconstruction workflow (master spec §8, M2; K2).

``diagnose`` reads a mesh and reports every affordable defect class FreeCAD can see — the
duplicate/degenerate counts recovered from throwaway copies (1.1.x has no read-only flags), plus
K2's numpy-on-``Topology`` layer: boundary edges and boundary loops/open chains
(with perimeter/size/position), zero-area / small / sliver / repeated-index facet counts
(scale-aware against the mesh's own median edge and median facet area), per-component detail
(count only, via the read-only ``countComponents``, unless the mesh is small enough to afford
``getSeparateComponents`` copies), tiny isolated components flagged as *candidates* (never
deleted), and, up to ``MAX_SELF_INTERSECTION_FACETS``, the kernel's ``getSelfIntersections``
pairs (confirmed intersections; the kernel already excludes adjacent triangles sharing an edge —
verified by fixture 2026-11-14). Larger scans report that this check was skipped instead of
blocking FreeCAD. A mesh
with boundary loops is not automatically defective: open meshes are legitimate.

``repair`` works on a COPY of the mesh only; the original imported scan is never touched. Safe
operations run by default, geometry-altering ones only when explicitly authorized. K2 adds
per-operation validation: every operation runs on its own trial copy, before/after snapshots
(vertex/facet/component counts, boundary edges and loops, area, volume only when the mesh is
closed both sides, bbox, sampled vertex displacement via the K1 neighbour kernel) are compared
against explicit, scale-aware rules (K1 sigma + mean edge), and the operation is ACCEPTED,
REJECTED (the trial copy is discarded — the mesh keeps the last good state), NEEDS_REVIEW, or
FAILED. The output being closed or having fewer defects is never itself a reason to accept.

``recommend`` (M5) turns a diagnosis into what may be done about it: one item per applicable
kernel repair in one of five classes — safe automatic, conditional, user approval required —
plus the manual actions and what FreeCAD cannot do; a healthy mesh is skipped with the reason
said. The class comes from what each operation was MEASURED to do on FreeCAD 1.1.4
(``_MEASURED_EFFECT``): ``removeNonManifolds``, ``fixSelfIntersections`` and ``removeComponents``
repair by DELETING facets, so they never run unasked. ``repair`` records whether it SUCCEEDED
from the re-diagnosis (never from an operation having returned), the quality verdict of the
repaired mesh, and a checkpoint (the state before and after, bound to the mesh digests).

Synthetic geometry: facets a fillupHoles added are identified by coordinate-keyed set
difference and recorded per operation (with parameters and the before/after measurements), and
registered as an in-mesh segment (``addSegment``) for THIS session. LIMITATION (verified):
FreeCAD mesh segments do NOT survive save/reopen of the document — the durable record is the
repair history returned here (tools persist it as an object property), so downstream stages
must read provenance from that record, not from the mesh. Honest by construction: synthetic
facet lists are data, never "measured scan evidence".

FreeCAD module (``Mesh``) + numpy; no document access, so any thread may call it.
"""

import math

import numpy as np

from . import provenance
from .quality import _knn, estimate_sigma

SAFE_OPERATIONS = ("harmonizeNormals", "fixIndices", "removeDuplicatedPoints",
                   "removeDuplicatedFacets", "fixDegenerations")
GATED_OPERATIONS = ("fillupHoles", "removeNonManifolds", "fixSelfIntersections",
                    "removeFoldsOnSurface")

# ---- diagnostic limits (documented, configurable; all scale-aware where they judge geometry)
MAX_INTERSECTION_PAIRS = 50       # pairs listed per report; the COUNT is always complete
# Measured on FreeCAD 1.1.4 (2026-12-01, read-only ``getSelfIntersections``): 0.016 s at 1,734
# facets, 0.115 s at 5,458 (the owner's Base.STL — 7 pairs), 0.066 s at 7,232 and 0.393 s at
# 29,472 facets. The former limit of 1,500 skipped the check on every real scan, so the owner's
# part reported "skipped" while it carried confirmed self-intersecting facets. Above this bound
# the check is still skipped — and said so — rather than blocking the GUI thread.
MAX_SELF_INTERSECTION_FACETS = 150_000
MAX_COMPONENT_DETAILS = 16        # per-component copies only for few components …
MAX_DETAIL_FACETS = 200_000       # … and small meshes; otherwise the count only (read-only)
MAX_LOOPS_LISTED = 20             # loops listed per report; counts are complete
ZERO_AREA_REL = 1e-10             # area ≤ rel·median_edge² → zero-area (absolute scale floor)
SMALL_AREA_REL = 0.01             # area < rel·median_facet_area → small (relative, evidence-free
                                  # claim about DEFECT, not about legitimate small detail)
SLIVER_ANGLE_DEG = 5.0            # min triangle angle below this → sliver
TINY_COMPONENT_FACETS = 8         # isolated component ≤ this many facets → junk CANDIDATE

# ---- repair validation thresholds (scale-aware; sigma from K1 when available)
AREA_REVIEW_REL = 0.005           # |Δarea| above this share (or 4·σ·√A) → NEEDS_REVIEW …
AREA_REJECT_REL = 0.05            # … above this share → REJECTED
VOLUME_REVIEW_REL = 0.005         # closed meshes only: |Δvol| shares as above
VOLUME_REJECT_REL = 0.05
DISPLACEMENT_SIGMA_MULT = 2.0     # sampled vertex displacement above max(2σ, 0.1·edge) …
DISPLACEMENT_EDGE_MULT = 0.1      # … means geometry MOVED → REJECTED for cleanup-class ops
FILL_SMALL_PERIMETER_EDGES = 10.0  # a fill closing a loop longer than 10·mean_edge → NEEDS_REVIEW
FILL_ARG_EDGES = 1.5              # fillupHoles max-edge argument = 1.5·mean_edge (G6 policy;
                                  # ≥5 floor kept: arg ≤2 was measured to close nothing on a
                                  # 20 mm box — Stage-1 probe)
FILL_MAX_EDGES = 8                # G6: a fillable loop is TINY (<= 8 edges) and flat —
                                  # everything else is never auto-filled (missing_region)

# ---- the recommendation vocabulary (M5): what may be done about each defect class, decided from
# measured behaviour of the FreeCAD 1.1.4 kernel on synthetic meshes (2026-12-01, probes in
# D:\tmp\mp-audit\audit3\fc_repair_behaviour.txt), never from a docstring
RECOMMEND_CLASSES = ("safe_automatic", "conditional", "user_approval_required", "manual",
                     "unsupported")
# what each kernel operation was MEASURED to do to the geometry it repairs
_MEASURED_EFFECT = {
    "harmonizeNormals": "re-winds reversed facets in place (volume restored exactly)",
    "fixIndices": "repairs neighbour indices; touches no coordinates",
    "removeDuplicatedPoints": "merges points that share coordinates",
    "removeDuplicatedFacets": "deletes a repeated facet (volume restored exactly)",
    "fixDegenerations": "deletes zero-area facets (the mesh is otherwise unchanged)",
    "fillupHoles": "adds flat facets over a hole (SYNTHETIC surface, recorded as such)",
    "removeNonManifolds": "DELETES the facets that make an edge non-manifold (a flap is lost)",
    "fixSelfIntersections": "DELETES the intersecting facets (their surface is lost)",
    "removeFoldsOnSurface": "collapses folds by moving/deleting facets (no read-only detector)",
}


def _flags(mesh, *, check_self_intersections=True) -> dict:
    return {
        "closed": bool(mesh.isSolid()),
        "non_manifold": bool(mesh.hasNonManifolds()),
        "self_intersections": (bool(mesh.hasSelfIntersections())
                                if check_self_intersections else None),
        "inconsistent_normals": bool(mesh.hasNonUniformOrientedFacets()),
    }


def _counts_probe(mesh, operations) -> dict:
    """Facet/point counts after running ``operations`` on a throwaway copy — the only way to
    MEASURE duplicates and degenerates on FreeCAD 1.1.x (no read-only flags exist)."""
    work = mesh.copy()
    removed_facets = 0
    for op in operations:
        try:
            before_facets = int(work.CountFacets)
            getattr(work, op)()
            if op == "removeDuplicatedFacets":
                removed_facets = before_facets - int(work.CountFacets)
        except Exception:  # noqa: BLE001 - a probe that cannot run reports "unknown"
            return {}
    return {"facets": int(work.CountFacets), "points": int(work.CountPoints),
            "duplicate_facets": removed_facets}


def _arrays(mesh):
    """(n,3) float vertices and (m,3) int facets from ``mesh.Topology``."""
    from ._arrays import mesh_arrays

    return mesh_arrays(mesh)   # P4.1: the one shared materializer


def _edge_face_counts(fac):
    """Sorted undirected edge → number of incident facets (vectorized)."""
    e = np.concatenate([fac[:, [0, 1]], fac[:, [1, 2]], fac[:, [2, 0]]])
    e.sort(axis=1)
    edges, counts = np.unique(e, axis=0, return_counts=True)
    return edges, counts


def boundary(mesh) -> dict:
    """Boundary edges, closed loops and open chains (numpy on Topology, read-only).

    Loops/chains carry perimeter, bbox size and centroid so a caller can tell a small bore rim
    from an outer scan boundary. A boundary vertex with more than two boundary edges is a
    junction (non-manifold boundary); chains stop there and are counted, not guessed shut.
    """
    pts, fac = _arrays(mesh)
    return _boundary_arrays(pts, fac)


def _boundary_arrays(pts, fac) -> dict:
    """Boundary report from an already materialized topology array pair."""
    if len(fac) == 0:
        return {"edges": 0, "loops": [], "open_chains": [], "junctions": 0}
    edges, counts = _edge_face_counts(fac)
    bnd = edges[counts == 1]
    adj: dict = {}
    for a, b in bnd:
        adj.setdefault(int(a), []).append(int(b))
        adj.setdefault(int(b), []).append(int(a))
    junctions = sum(1 for v, ns in adj.items() if len(ns) > 2)

    def _emit(chain):
        ring = chain[:-1] if chain[0] == chain[-1] and len(chain) > 1 else chain
        v = pts[np.unique(ring)]
        size = v.max(axis=0) - v.min(axis=0)
        seg = pts[list(ring)]
        closed = ring[0] == chain[-1] and len(chain) > 1
        pts_ring = np.vstack([seg, seg[0]]) if closed else seg
        return {"vertices": len(set(ring)),
                # G5: the ordered ring (walk order, closing repeat stripped) so callers
                # can compute Newell normals / roundness without re-walking the boundary
                "ring": [int(i) for i in ring],
                "perimeter_mm": round(float(
                    np.linalg.norm(np.diff(pts_ring, axis=0), axis=1).sum()), 3),
                "size_mm": [round(float(s), 3) for s in size],
                "centroid_mm": [round(float(c), 3) for c in v.mean(axis=0)]}

    loops, chains = [], []
    visited = set()
    for a0, b0 in bnd:
        key = (int(a0), int(b0))
        if key in visited:
            continue
        walk, prev, cur = [int(a0)], int(a0), int(b0)
        visited.add((int(a0), int(b0)))
        visited.add((int(b0), int(a0)))
        while True:
            walk.append(cur)
            nxt = [n for n in adj.get(cur, []) if (cur, n) not in visited]
            if not nxt:
                break
            n = nxt[0]
            visited.add((cur, n))
            visited.add((n, cur))
            prev, cur = cur, n
            if cur == walk[0]:
                walk.append(cur)
                break
        if len(walk) > 2 and walk[0] == walk[-1]:
            loops.append(_emit(walk))
        else:
            chains.append(_emit(walk))
    return {"edges": int(len(bnd)), "loops": loops, "open_chains": chains,
            "junctions": junctions}


def _facet_quality_arrays(pts, fac) -> dict:
    """Scale-aware facet defect counts on raw (pts, fac) arrays: zero-area, small, sliver
    (min angle), repeated-index facets. Thresholds are RELATIVE to the mesh's own median
    edge / median facet area, so a legitimately fine tessellation is not misread as
    defective. (Array-level so the math is testable without the kernel's constructor-time
    sanitization, which silently drops hand-built degenerate facets.)"""
    out = {"zero_area_facets": 0, "small_facets": 0, "sliver_facets": 0,
           "repeated_index_facets": 0}
    if len(fac) == 0:
        return out
    p = pts[fac]
    cross = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    areas = 0.5 * np.linalg.norm(cross, axis=1)
    edges = np.stack([p[:, 1] - p[:, 0], p[:, 2] - p[:, 1], p[:, 0] - p[:, 2]], axis=1)
    lengths = np.linalg.norm(edges, axis=2)
    median_edge = float(np.median(lengths))
    median_area = float(np.median(areas))
    repeated = (fac[:, 0] == fac[:, 1]) | (fac[:, 1] == fac[:, 2]) | (fac[:, 0] == fac[:, 2])
    out["repeated_index_facets"] = int(repeated.sum())
    zero = areas <= ZERO_AREA_REL * max(median_edge, 1e-12) ** 2
    out["zero_area_facets"] = int(zero.sum())
    if median_area > 0:
        out["small_facets"] = int(((areas < SMALL_AREA_REL * median_area) & ~zero).sum())
    e = np.maximum(lengths, 1e-15)
    cos_a = np.clip((e[:, 0] ** 2 + e[:, 1] ** 2 - e[:, 2] ** 2) / (2 * e[:, 0] * e[:, 1]),
                    -1.0, 1.0)
    cos_b = np.clip((e[:, 1] ** 2 + e[:, 2] ** 2 - e[:, 0] ** 2) / (2 * e[:, 1] * e[:, 2]),
                    -1.0, 1.0)
    cos_c = np.clip((e[:, 2] ** 2 + e[:, 0] ** 2 - e[:, 1] ** 2) / (2 * e[:, 2] * e[:, 0]),
                    -1.0, 1.0)
    min_ang = np.degrees(np.arccos(np.maximum.reduce([cos_a, cos_b, cos_c])))
    out["sliver_facets"] = int(((min_ang < SLIVER_ANGLE_DEG) & ~zero).sum())
    return out


def _components_detail(mesh, facets: int):
    """Read-only component count always; per-component copies only for few/small meshes."""
    try:
        count = int(mesh.countComponents())            # read-only, no copies
    except Exception:  # noqa: BLE001 - older kernels: fall back to the copying path
        try:
            return len(mesh.getSeparateComponents() or [mesh]), []
        except Exception:  # noqa: BLE001
            return 1, []
    if count <= 1:
        return max(count, 1), []
    detail = []
    if count <= MAX_COMPONENT_DETAILS and facets <= MAX_DETAIL_FACETS:
        try:
            for comp in mesh.getSeparateComponents():
                box = comp.BoundBox
                f = int(comp.CountFacets)
                detail.append({"facets": f, "points": int(comp.CountPoints),
                               "size_mm": [round(box.XLength, 3), round(box.YLength, 3),
                                           round(box.ZLength, 3)],
                               "tiny_candidate": f <= TINY_COMPONENT_FACETS})
        except Exception:  # noqa: BLE001 - detail is optional; the count stays
            detail = []
    return count, detail


def diagnose(mesh) -> dict:
    """Everything knowable about ``mesh`` without changing it: topology flags, counts, size,
    area, volume (only meaningful when closed), component count and detail, boundary edges /
    loops / open chains, facet-quality counts, confirmed self-intersection pairs (adjacency
    excluded by the kernel), tiny isolated components as candidates, and explicit warnings and
    limitations. Read-only (the duplicate/degenerate probe runs on a throwaway copy)."""
    facets, points = int(mesh.CountFacets), int(mesh.CountPoints)
    base = _flags(mesh, check_self_intersections=False)
    intersection_pairs = None
    intersection_count = None
    if facets <= MAX_SELF_INTERSECTION_FACETS:
        try:
            # One kernel query returns both the boolean and the localized pairs. Calling
            # hasSelfIntersections() first repeats the same expensive topology traversal.
            intersection_pairs = mesh.getSelfIntersections() or ()
            base["self_intersections"] = bool(intersection_pairs)
            intersection_count = len(intersection_pairs)
        except Exception:  # noqa: BLE001 - retain an honest unavailable result
            pass
    else:
        limitations_note = (f"self-intersection check skipped above the laptop resource limit "
                            f"({MAX_SELF_INTERSECTION_FACETS:,} facets)")
    if facets <= MAX_SELF_INTERSECTION_FACETS and intersection_pairs is None:
        limitations_note = "localized self-intersection pairs unavailable on this kernel"
    box = mesh.BoundBox
    warnings, limitations = [], []
    if facets > MAX_SELF_INTERSECTION_FACETS or intersection_pairs is None:
        limitations.append(limitations_note)
    out = {
        **base,
        "facets": facets,
        "points": points,
        "size_mm": [round(box.XLength, 4), round(box.YLength, 4), round(box.ZLength, 4)],
        "area_mm2": round(float(mesh.Area), 4),
        "components": 0,
    }
    if base["closed"]:
        out["volume_mm3"] = round(float(mesh.Volume), 4)
    count, detail = _components_detail(mesh, facets)
    out["components"] = count
    if detail:
        out["components_detail"] = detail
        tiny = [i for i, c in enumerate(detail) if c["tiny_candidate"]]
        if tiny:
            out["tiny_components"] = tiny
            warnings.append(f"{len(tiny)} tiny isolated component(s) — junk CANDIDATES, "
                            "nothing was deleted; inspect before authorizing removal")
    elif count > 1:
        limitations.append("per-component detail skipped (too many components or a very "
                           "large mesh); the count is complete")
    pts, fac = _arrays(mesh)
    bnd = _boundary_arrays(pts, fac)
    out["boundary_edges"] = bnd["edges"]
    out["boundary_loops"] = len(bnd["loops"])
    out["open_chains"] = len(bnd["open_chains"])
    if bnd["loops"] or bnd["open_chains"]:
        out["loops"] = (bnd["loops"] + bnd["open_chains"])[:MAX_LOOPS_LISTED]
    if bnd["junctions"]:
        out["boundary_junctions"] = bnd["junctions"]
        warnings.append(f"{bnd['junctions']} boundary junction vertex/vertices (>2 boundary "
                        "edges): loop/chain counts there are conservative")
    out.update(_facet_quality_arrays(pts, fac))
    # a non-manifold EDGE is an edge three or more facets share; the kernel only answers the
    # boolean ``hasNonManifolds`` (edges and points together), the count comes from the topology
    _, _edge_use = _edge_face_counts(fac)
    out["nonmanifold_edges"] = int((_edge_use >= 3).sum())
    out["self_intersection_pairs_count"] = intersection_count
    if intersection_pairs is not None:
        out["self_intersection_pairs"] = [((int(p[0]), int(p[1]))) for p in
                                          intersection_pairs[:MAX_INTERSECTION_PAIRS]]
        if len(intersection_pairs) > MAX_INTERSECTION_PAIRS:
            limitations.append(f"{len(intersection_pairs) - MAX_INTERSECTION_PAIRS} more intersection "
                               "pairs not listed (count is complete)")
    dedup = _counts_probe(mesh, ("removeDuplicatedPoints", "removeDuplicatedFacets"))
    degen = _counts_probe(mesh, ("fixDegenerations",))
    if dedup:
        out["duplicate_points"] = points - dedup["points"]
        out["duplicate_facets"] = max(0, dedup["duplicate_facets"])
    else:
        out["duplicate_points"] = None
        out["duplicate_facets"] = None
    if degen:
        out["degenerate_facets"] = facets - degen["facets"]
    else:
        out["degenerate_facets"] = None
    # read-only kernel integrity queries (FreeCAD 1.1.4: each is a question, nothing is repaired
    # here). A query this kernel cannot answer stays None and is listed — never reported as "fine".
    for key, name in (("invalid_points", "hasInvalidPoints"),
                      ("invalid_neighbourhood", "hasInvalidNeighbourhood"),
                      ("corrupted_facets", "hasCorruptedFacets"),
                      ("facets_out_of_range", "hasFacetsOutOfRange"),
                      ("points_out_of_range", "hasPointsOutOfRange")):
        try:
            out[key] = bool(getattr(mesh, name)())
        except Exception:  # noqa: BLE001
            out[key] = None
            limitations.append(f"{key} could not be queried on this kernel")
    try:
        out["misoriented_facets"] = int(mesh.countNonUniformOrientedFacets())
    except Exception:  # noqa: BLE001
        out["misoriented_facets"] = None
    if out["nonmanifold_edges"]:
        warnings.append(f"{out['nonmanifold_edges']} non-manifold edge(s): three or more facets "
                        "share them")
    if base["self_intersections"] and intersection_count:
        warnings.append(f"{intersection_count} confirmed self-intersecting facet pair(s)")
    if any(out.get(k) for k in ("invalid_points", "invalid_neighbourhood", "corrupted_facets",
                                "facets_out_of_range", "points_out_of_range")):
        warnings.append("the mesh has corrupt data (invalid points, facets or indices)")
    if not base["closed"] and bnd["edges"]:
        warnings.append("open mesh: boundary loops are geometry information, not "
                        "automatically defects")
    out["warnings"] = warnings
    out["limitations"] = limitations
    return out


# ------------------------------------------------------------------ M5: the recommendation


def _defect_present(diag: dict, op: str) -> bool:
    """Is the defect ``op`` addresses present in a diagnosis? (None = not queried → not claimed.)"""
    return {
        "harmonizeNormals": bool(diag.get("inconsistent_normals") or diag.get("misoriented_facets")),
        "fixIndices": bool(diag.get("facets_out_of_range") or diag.get("points_out_of_range")
                           or diag.get("invalid_neighbourhood")),
        "removeDuplicatedPoints": bool(diag.get("duplicate_points")),
        "removeDuplicatedFacets": bool(diag.get("duplicate_facets")),
        "fixDegenerations": bool(diag.get("degenerate_facets")),
        "removeNonManifolds": bool(diag.get("non_manifold") or diag.get("nonmanifold_edges")),
        "fixSelfIntersections": diag.get("self_intersections") is True,
        "fillupHoles": bool(diag.get("boundary_edges")),
        "removeFoldsOnSurface": False,          # no read-only detector: never claimed either way
    }.get(op, False)


def recommend(diag: dict, mean_edge=None) -> dict:
    """M5: what may be done about what ``diagnose`` found — one item per applicable kernel repair,
    each in one of ``RECOMMEND_CLASSES``, plus the actions a person must take and what FreeCAD
    cannot do. A healthy mesh gets ``healthy`` True with the explicit reason why nothing is to be
    done (the caller then skips repair and says so). The class of every operation comes from what it
    was MEASURED to do to the geometry (``_MEASURED_EFFECT``): an operation that deletes surface or
    invents it never runs unasked. Read-only: nothing here touches a mesh."""
    items, manual, unsupported = [], [], []

    def add(op, cls, reason):
        items.append({"operation": op, "class": cls, "reason": reason,
                      "effect": _MEASURED_EFFECT.get(op, ""),
                      "spec": _predicted_spec(op, mean_edge)})

    mis = diag.get("misoriented_facets")
    if diag.get("inconsistent_normals") or mis:
        add("harmonizeNormals", "safe_automatic",
            f"{mis if mis else 'some'} facet(s) wound against their neighbours")
    if diag.get("facets_out_of_range") or diag.get("points_out_of_range") \
            or diag.get("invalid_neighbourhood"):
        add("fixIndices", "safe_automatic", "facet or point indices out of range, or a broken "
                                             "neighbourhood")
    if diag.get("duplicate_points"):
        add("removeDuplicatedPoints", "safe_automatic",
            f"{diag['duplicate_points']} duplicated point(s)")
    if diag.get("duplicate_facets"):
        add("removeDuplicatedFacets", "safe_automatic",
            f"{diag['duplicate_facets']} duplicated facet(s)")
    if diag.get("degenerate_facets"):
        add("fixDegenerations", "safe_automatic",
            f"{diag['degenerate_facets']} degenerate (zero-area) facet(s)")
    if diag.get("non_manifold") or diag.get("nonmanifold_edges"):
        add("removeNonManifolds", "user_approval_required",
            f"{diag.get('nonmanifold_edges') or 'some'} non-manifold edge(s) — the repair deletes "
            "the facets on them, so the surface they carry is lost")
    if diag.get("self_intersections") is True:
        add("fixSelfIntersections", "user_approval_required",
            f"{diag.get('self_intersection_pairs_count') or 'some'} self-intersecting facet "
            "pair(s) — the repair deletes the intersecting facets")
    if diag.get("boundary_edges"):
        add("fillupHoles", "conditional",
            f"{diag.get('boundary_loops') or 0} boundary loop(s), "
            f"{diag.get('open_chains') or 0} open chain(s): only tiny (<= 8-edge) flat pinholes "
            "are ever filled, and only after approval; every other opening is left as it is and "
            "recorded as a missing region")
        if diag.get("boundary_loops"):
            manual.append("a large or non-flat opening cannot be closed without inventing surface: "
                          "rescan that region or supply a patched mesh")
            unsupported.append("closing a large or curved dropout natively (FreeCAD fills a hole "
                               "with a flat patch only)")
        if diag.get("open_chains"):
            manual.append("open boundary chains (a torn scan): rescan or stitch the tear")
    if (diag.get("components") or 1) > 1:
        manual.append(f"{diag['components']} separate component(s) in the mesh: nothing is deleted "
                      "unasked; remove a junk component in a mesh editor, or keep it")
    if any(diag.get(k) for k in ("invalid_points", "corrupted_facets")):
        manual.append("the mesh carries invalid points (NaN) or corrupt facets: re-export the "
                      "scan from its source")
    if diag.get("sliver_facets") or diag.get("small_facets"):
        unsupported.append("folds on the surface: FreeCAD 1.1.4 has no read-only detector for "
                           "them (removeFoldsOnSurface exists but runs only after a person saw one)")
    classes = {i["operation"]: i["class"] for i in items}
    healthy = not items and not manual
    return {"healthy": healthy,
            "skip_reason": ("no defect class FreeCAD can see was detected: the mesh is reported "
                            "closed, consistently wound, free of non-manifold edges, "
                            "self-intersections, duplicates and degenerate facets" if healthy else None),
            "items": items, "manual": manual, "unsupported": unsupported, "classes": classes,
            "needs_approval": sorted(i["operation"] for i in items
                                     if i["class"] in ("user_approval_required", "conditional")),
            "safe": sorted(i["operation"] for i in items if i["class"] == "safe_automatic")}


def _repair_success(before: dict, after: dict, validation: list, recommendation_after: dict) -> tuple:
    """M7: whether the repair SUCCEEDED, judged from the re-diagnosis — never from an operation
    having returned without an exception. Every executed operation must have been ACCEPTED, every
    defect an executed operation addresses must be gone in ``after``, and no defect an AUTOMATIC
    repair addresses may remain. An operation that still needs a person's approval does not make
    the repair a failure: it is reported separately as pending. Returns ``(success, reasons)``; a
    repair with nothing to do is a success and says so."""
    reasons = []
    targeted = []
    for rec in validation:
        op = rec.get("operation")
        if rec.get("verdict") in ("REJECTED", "FAILED"):
            reasons.append(f"{op} was {rec['verdict']}: " + "; ".join(rec.get("reasons") or [])[:200])
        elif rec.get("verdict") == "SKIPPED":
            continue
        elif _defect_present(before, op):
            targeted.append(op)
    for op in targeted:
        if _defect_present(after, op):
            reasons.append(f"{op} ran but left its defect in the mesh (re-diagnosed: "
                           f"{_defect_evidence(after, op)})")
    for item in (recommendation_after or {}).get("items") or []:
        if item.get("class") == "safe_automatic":
            reasons.append(f"{item['operation']} still applies after the repair: "
                           f"{item.get('reason')}")
    if reasons:
        return False, reasons
    if not targeted:
        return True, ["nothing to repair: no executed operation addressed a detected defect"]
    return True, [f"{', '.join(targeted)} verified by re-diagnosis"]


def _defect_evidence(diag: dict, op: str) -> dict:
    keys = {"harmonizeNormals": ("inconsistent_normals", "misoriented_facets"),
            "fixIndices": ("facets_out_of_range", "points_out_of_range", "invalid_neighbourhood"),
            "removeDuplicatedPoints": ("duplicate_points",),
            "removeDuplicatedFacets": ("duplicate_facets",),
            "fixDegenerations": ("degenerate_facets",),
            "removeNonManifolds": ("non_manifold", "nonmanifold_edges"),
            "fixSelfIntersections": ("self_intersections", "self_intersection_pairs_count"),
            "fillupHoles": ("boundary_edges", "boundary_loops", "open_chains")}.get(op, ())
    return {k: diag.get(k) for k in keys}


def _requality(mesh, est) -> dict:
    """M7: the scan-quality verdict AFTER repair (the same G5 report that gates the outcome)."""
    try:
        from .quality import scan_quality

        report = scan_quality(mesh, est=est)
        readiness = dict(report.get("readiness") or {})
        comp = report.get("completeness") or {}
        return {"readiness": readiness.get("verdict"), "reasons": readiness.get("reasons") or [],
                "notes": readiness.get("notes") or [],
                "boundary_loops": comp.get("boundary_loops"),
                "open_chains": comp.get("open_chains")}
    except Exception:  # noqa: BLE001 - the re-quality is evidence, never a blocker
        return {"readiness": None, "reasons": ["scan quality could not be re-evaluated"]}


# ------------------------------------------------------------------ K2-B: repair validation

def _snapshot(mesh) -> dict:
    """The comparable before/after state of a repair step (all read-only)."""
    pts, fac = _arrays(mesh)
    bnd = boundary(mesh)
    snap = {"points": int(mesh.CountPoints), "facets": int(mesh.CountFacets),
            "components": None, "boundary_edges": bnd["edges"],
            "boundary_loops": len(bnd["loops"]), "open_chains": len(bnd["open_chains"]),
            "area_mm2": float(mesh.Area),
            "size_mm": [mesh.BoundBox.XLength, mesh.BoundBox.YLength, mesh.BoundBox.ZLength]}
    try:
        snap["components"] = int(mesh.countComponents())
    except Exception:  # noqa: BLE001
        pass
    if mesh.isSolid():
        # the volume of a mesh with facets wound against their neighbours is NOT the enclosed
        # volume (measured 2026-12-01: one reversed facet of a 10 mm cube reads 666.7 instead of
        # 1000 mm³): it is recorded, and the transition validation does not compare it
        try:
            snap["miswound"] = bool(mesh.hasNonUniformOrientedFacets())
        except Exception:  # noqa: BLE001
            snap["miswound"] = False
        snap["volume_mm3"] = float(mesh.Volume)
    return snap


def _displacement(before_pts, after_pts, sample=400):
    """Max/rms nearest-neighbour distance of sampled before-vertices to the after-vertices
    (geometry-based, renumbering-safe). Uses the K1 neighbour kernel (cKDTree + fallback)."""
    step = max(1, len(before_pts) // sample)
    query = np.asarray(before_pts[::step], dtype=float)
    if len(query) == 0 or len(after_pts) == 0:
        return None
    d, _, _ = _knn(query, np.asarray(after_pts, dtype=float), 1, exclude_self=False)
    d = np.asarray(d, dtype=float).reshape(-1)
    return {"max_mm": round(float(d.max()), 6), "rms_mm": round(float(np.sqrt((d ** 2).mean())), 6),
            "sampled": int(len(query))}


def _validate_transition(op, before, after, sigma, mean_edge):
    """(verdict, reasons) for one repair operation. Explicit rules, scale-aware via the K1
    sigma and the mesh's mean edge; when safety cannot be established the answer is
    NEEDS_REVIEW, never a silent accept."""
    reasons = []
    diag = max(max(before["size_mm"]), 1e-9)
    scale = max(sigma or 0.0, 1e-9)
    edge = max(mean_edge or 0.0, 1e-9)
    reject = False
    review = False
    # An operation that DELETES facets (removeNonManifolds, fixSelfIntersections, …) changes the
    # bbox, the area and the volume by exactly the extent of what it removed. When every removed
    # facet was itself a defective one (``_removed_facets_explained``), those changes are the
    # defect's own and are not damage: the strict rules below are skipped for them and said so.
    removal = before.get("_explained_removal") or {}
    explained = bool(removal.get("removed")) and not removal.get("unexplained")
    if explained:
        reasons.append(f"removed {removal['removed']} defective facet(s) "
                       f"({removal.get('how', 'verified against the defect')}) — bbox, area and "
                       "volume changed by their extent only")
    # geometry must not move (all supported ops except none: fills add, they do not slide)
    if before["points"]:
        if after["points"] < 4 or after["facets"] < 4:
            reasons.append("operation left almost no geometry")
            reject = True
    for i, axis in enumerate("xyz"):
        d = abs(after["size_mm"][i] - before["size_mm"][i])
        if d > max(scale, 1e-6 * diag) and not explained:
            reasons.append(f"bbox {axis} changed by {d:.4f} mm")
            reject = True
    if before.get("components") is not None and after.get("components") is not None:
        if after["components"] > before["components"]:
            reasons.append(f"components split {before['components']}→{after['components']}")
            reject = True
        if after["components"] < before["components"]:
            reasons.append(f"components disappeared {before['components']}→"
                           f"{after['components']} — valid pieces may be gone")
            review = True
    a0, a1 = before["area_mm2"], after["area_mm2"]
    area_review = max(AREA_REVIEW_REL * a0, 4.0 * scale * math.sqrt(max(a0, 1e-12)))
    if op == "fillupHoles":
        # an authorized fill's area INCREASE is its purpose (it restores missing surface).
        # The explained cap is the isoperimetric bound of the loops it closed
        # (P²/4π each — the disk is the max-area curve for a given perimeter), computed by
        # the caller from the actual before/after loops; beyond it → damage.
        cap = before.get("_fill_area_cap")
        if a1 < a0 - area_review:
            reasons.append(f"fill DECREASED area {a0:.3f}→{a1:.3f} mm²")
            reject = True
        elif cap is not None and a1 > a0 + cap + 1e-6:
            reasons.append(f"fill added {a1 - a0:.1f} mm² — more than the closed loops can "
                           f"explain (isoperimetric cap {cap:.1f} mm²)")
            reject = True
    elif abs(a1 - a0) > AREA_REJECT_REL * a0 and not explained:
        reasons.append(f"area changed {a0:.3f}→{a1:.3f} mm² "
                       f"({100 * (a1 - a0) / a0:+.2f}%)")
        reject = True
    elif abs(a1 - a0) > area_review and not explained:
        reasons.append(f"area changed {100 * (a1 - a0) / a0:+.2f}% beyond the noise band")
        review = True
    if op == "harmonizeNormals" and before.get("miswound"):
        # the repair restores the winding; the volume it "changes" was computed from facets that
        # pointed the wrong way — it is not evidence of damage, so it is not compared
        reasons.append("volume not compared (facets were wound against their neighbours before "
                       "the repair: that volume was meaningless)")
    elif op != "fillupHoles" and "volume_mm3" in before and "volume_mm3" in after and not explained:
        v0, v1 = before["volume_mm3"], after["volume_mm3"]
        if abs(v1 - v0) > VOLUME_REJECT_REL * abs(v0):
            reasons.append(f"volume changed {v0:.3f}→{v1:.3f} mm³ "
                           f"({100 * (v1 - v0) / max(abs(v0), 1e-9):+.2f}%) on a closed mesh")
            reject = True
        elif abs(v1 - v0) > max(VOLUME_REVIEW_REL * abs(v0), 3.0 * scale * a0):
            reasons.append("volume moved beyond the noise band")
            review = True
    elif not explained:
        reasons.append("volume not compared (open mesh before or after — volume would be "
                       "meaningless)")
    if after["boundary_loops"] > before["boundary_loops"] or \
       after["open_chains"] > before["open_chains"]:
        reasons.append("boundary loops/chains increased")
        review = True
    if reject:
        return "REJECTED", reasons
    if op == "fillupHoles":
        closed = before["boundary_loops"] - after["boundary_loops"]
        # G6: judge the loops the fill ACTUALLY closed (the mesh's largest loop may be an
        # outer rim the fill never touched — flagging that was a false review)
        if closed > 0 and before.get("_max_closed_perimeter") is not None and \
                before["_max_closed_perimeter"] > FILL_SMALL_PERIMETER_EDGES * edge:
            reasons.append(f"a large hole was closed (perimeter "
                           f"{before['_max_closed_perimeter']:.2f} mm > "
                           f"{FILL_SMALL_PERIMETER_EDGES:.0f}·mean edge {edge:.2f} mm)")
            review = True
    if review:
        return "NEEDS_REVIEW", reasons
    return "ACCEPTED", reasons


def _synthetic_facets(before_mesh, after_mesh):
    """Facet indices of ``after_mesh`` whose triangle (by rounded vertex coordinates,
    renumbering-safe) did not exist before the operation — the geometry this operation
    CREATED. Facet-level diff: a fill may build new triangles over OLD vertices, so
    new-vertex detection alone would miss it (measured 2026-11-14)."""
    _, fb = _arrays(before_mesh)
    pa, fa = _arrays(after_mesh)
    if len(fa) == 0:
        return []

    def facet_keys(pts, facs):
        tri = np.round(pts[facs], 5)
        order = np.lexsort((tri[:, :, 2], tri[:, :, 1], tri[:, :, 0]))
        tri = np.take_along_axis(tri, order[:, :, None], axis=1)
        return set(map(tuple, tri.reshape(len(facs), -1)))

    before_keys = facet_keys(*_arrays(before_mesh))
    tri = np.round(pa[fa], 5)
    order = np.lexsort((tri[:, :, 2], tri[:, :, 1], tri[:, :, 0]))
    tri = np.take_along_axis(tri, order[:, :, None], axis=1)
    rows = tri.reshape(len(fa), -1)
    mask = np.array([tuple(r) not in before_keys for r in rows], dtype=bool)
    return np.nonzero(mask)[0].tolist()


def _facet_key(pts, facet):
    """A facet as its three vertex coordinates, rounded and sorted (renumbering-safe identity)."""
    tri = np.round(np.asarray(pts)[np.asarray(facet)], 5)
    order = np.lexsort((tri[:, 2], tri[:, 1], tri[:, 0]))
    return tuple(map(tuple, tri[order]))


def _removed_facets_explained(op, before_mesh, after_mesh) -> dict:
    """For an operation that DELETES facets: how many facets it removed, and how many of those were
    NOT defective facets of the kind this operation addresses (0 = every removal is explained by
    the defect itself). The evidence is read from the mesh before the operation: a zero-area facet
    for ``fixDegenerations``, a repeated facet for ``removeDuplicatedFacets``, a facet on an edge
    three or more facets share for ``removeNonManifolds``, a facet of a confirmed intersecting pair
    for ``fixSelfIntersections``. Anything else is unexplained — and the strict validation rules
    then apply to it."""
    if op not in ("removeNonManifolds", "fixSelfIntersections", "fixDegenerations",
                  "removeDuplicatedFacets"):
        return {"removed": 0, "unexplained": 0}
    from collections import Counter

    pts_b, fac_b = _arrays(before_mesh)
    pts_a, fac_a = _arrays(after_mesh)
    count_b = Counter(_facet_key(pts_b, f) for f in fac_b)
    count_a = Counter(_facet_key(pts_a, f) for f in fac_a)
    removed = []
    for key, n in count_b.items():
        gone = n - count_a.get(key, 0)
        if gone > 0:
            removed.extend([key] * gone)
    if not removed:
        return {"removed": 0, "unexplained": 0}
    if op == "removeDuplicatedFacets":
        # a key is removed only when it occurred more than once: the removed copies ARE the repeats
        return {"removed": len(removed), "unexplained": 0,
                "how": "each was a repeated facet"}
    if op == "fixDegenerations":
        bad = 0
        for key in removed:
            a, b, c = (np.asarray(v, dtype=float) for v in key)
            area2 = float(np.linalg.norm(np.cross(b - a, c - a)))
            longest = max(float(np.linalg.norm(b - a)), float(np.linalg.norm(c - b)),
                          float(np.linalg.norm(a - c)), 1e-12)
            if area2 > 1e-9 * longest * longest:
                bad += 1
        return {"removed": len(removed), "unexplained": bad, "how": "each had zero area"}
    # index-based evidence: map the rounded coordinates back to the facet list before the operation
    index_of = {_facet_key(pts_b, f): i for i, f in enumerate(fac_b)}
    if op == "removeNonManifolds":
        edges, counts = _edge_face_counts(fac_b)
        shared = {tuple(int(v) for v in e) for e, n in zip(edges, counts) if n >= 3}
        bad = 0
        for key in removed:
            i = index_of.get(key)
            if i is None:
                bad += 1
                continue
            a, b, c = (int(v) for v in fac_b[i])
            if not any(tuple(sorted(e)) in shared for e in ((a, b), (b, c), (c, a))):
                bad += 1
        return {"removed": len(removed), "unexplained": bad,
                "how": "each lay on an edge three or more facets share"}
    # fixSelfIntersections: the kernel's confirmed pairs before the operation
    try:
        pairs = before_mesh.getSelfIntersections() or ()
    except Exception:  # noqa: BLE001 - without the evidence nothing is explained
        pairs = None
    if pairs is None:
        return {"removed": len(removed), "unexplained": len(removed)}
    offending = {int(p[k]) for p in pairs for k in (0, 1)}
    bad = sum(1 for key in removed if index_of.get(key) not in offending)
    return {"removed": len(removed), "unexplained": bad,
            "how": "each was one of the confirmed self-intersecting facets"}


def _apply_op(mesh, op, mean_edge=None) -> dict:
    """Apply one named repair operation to ``mesh`` (in-place on the trial copy); returns
    the EFFECTIVE kernel arguments actually used (the fillupHoles max-edge integer is
    derived here from FILL_ARG_EDGES × mean_edge — approval binding records this exact
    value, so a changed derivation rule can never reuse an old authorization)."""
    fn = getattr(mesh, op)
    spec: dict = {}
    if op == "fillupHoles":
        arg = max(5, int(FILL_ARG_EDGES * (mean_edge or 1.0)))
        spec = {"max_edge": arg}
        try:
            fn(arg)
        except TypeError:
            fn()
    else:
        fn()
    return spec


def _predicted_spec(op: str, mean_edge) -> dict:
    """The spec a gated op WOULD use on this mesh — shown for refused (unauthorized)
    operations so the approval decision sees the effective parameters before granting."""
    if op == "fillupHoles":
        return {"max_edge": max(5, int(FILL_ARG_EDGES * (mean_edge or 1.0)))}
    return {}


def _component_sizes(mesh):
    """Sorted facet counts of the mesh's components, or None when unavailable."""
    try:
        return sorted(int(c.CountFacets) for c in mesh.getSeparateComponents())
    except Exception:  # noqa: BLE001
        return None


def _disappearances_explained(before_mesh, after_mesh):
    """True when every component the operation lost was tiny (degenerate debris — e.g. the
    pseudo-component a repeated-index facet forms), so the loss is explained, not damage."""
    b, a = _component_sizes(before_mesh), _component_sizes(after_mesh)
    if not b or not a:
        return False
    remaining = list(a)
    for size in b:
        if size in remaining:
            remaining.remove(size)
        elif size > TINY_COMPONENT_FACETS:
            return False           # a real piece vanished: unexplained
    return True


def _fill_policy(mesh, sigma):
    """G6: classify the mesh's boundary loops for the hole-fill policy, using the G5
    classifier. FILLABLE loops are tiny (<= FILL_MAX_EDGES) pinhole-class dropouts in a
    FLAT neighbourhood — a scan dropout small enough that an authorized flat fill is an
    interpolation, not an invention. Every other loop is NEVER auto-filled: dropout-class
    loops become ``missing_region`` records (they exclude from deviation coverage), and
    rims / hole openings / bore ends stay what they are — evidence about the part, not
    gaps to patch. Returns (fillable_perimeters, missing_regions, loops)."""
    from .quality import PLANAR_FRAC, _completeness, _pts_fac

    loops = _completeness(mesh, *_pts_fac(mesh), sigma or 0.0)["loops"]
    fillable = []
    for l in loops:
        tiny_flat = (l["kind"] == "dropout" and l["detail"] == "pinhole"
                     and l["n_edges"] <= FILL_MAX_EDGES
                     and l["planarity_rms_mm"] <= PLANAR_FRAC * 2.0 * l["radius_mm"]
                     + 2.0 * (sigma or 0.0))
        if tiny_flat:
            fillable.append(l["perimeter_mm"])
    missing = [l for l in loops if l["kind"] == "dropout"
               and not any(abs(l["perimeter_mm"] - f) < 1e-3 for f in fillable)]
    return fillable, missing, loops


def repair(mesh, authorized: "tuple | list" = (), pause=None) -> dict:
    """Repair a COPY of ``mesh``, one validated operation at a time.

    Safe operations always run; the gated, geometry-altering operations run only when named
    in ``authorized``. Every operation runs on its own TRIAL copy: baseline snapshot → apply
    → re-measure → explicit accept/reject rules (scale-aware: K1 sigma + mean edge) → verdict
    ACCEPTED / REJECTED (trial discarded) / NEEDS_REVIEW (kept, flagged) / FAILED. Facets a
    fill created are recorded as synthetic regions (and registered as a session segment —
    segments do NOT persist across save/reopen; the durable record is the returned history).

    G6 loop-aware fill policy: an authorized ``fillupHoles`` first classifies the boundary
    loops (G5 classifier). With NO fillable tiny flat pinhole it is SKIPPED (never executed);
    a fill that closes any loop the policy forbids (a genuine hole, opening or large
    dropout) is REJECTED wholesale. Dropout-class loops that survive repair are returned as
    ``missing_regions`` (evidence + ring indices into the returned mesh) for the
    measured-only deviation mask.

    Returns ``{"mesh", "actions", "before", "after", "resolved", "unresolved", "refused",
    "validation", "synthetic", "missing_regions", "quality"}`` — the original mesh is never
    modified."""
    before = diagnose(mesh)
    try:
        est = estimate_sigma(mesh)
        sigma, mean_edge = est["sigma_mm"], est["mean_edge_mm"]
    except Exception:  # noqa: BLE001 - validation degrades to edge-scale thresholds
        est, sigma, mean_edge = {}, None, None
    recommendation = recommend(before, mean_edge)      # M5: decided before anything runs
    source_digest = provenance.mesh_digest(mesh)
    work = mesh.copy()
    actions: list[dict] = []
    validation: list[dict] = []
    synthetic: list[dict] = []
    refused: list[str] = []
    ledger = provenance.new_ledger(mesh_name=getattr(mesh, "Name", None))
    order = list(SAFE_OPERATIONS) + [op for op in GATED_OPERATIONS if op in set(authorized)]
    refused.extend(op for op in GATED_OPERATIONS if op not in set(authorized))
    for op in order:
        if pause is not None:
            # P0-b (2026-12-04 brief): between the independent operation trials — each trial is
            # self-contained (its own copy, its own accept/reject), so this is a safe boundary:
            # the cooperative task's breathe hands the event loop back and raises TaskCancelled
            # when the caller gave up.
            pause()
        start = (int(work.CountFacets), int(work.CountPoints))
        fill_policy = None
        if op == "fillupHoles":
            # G6: decide from the loop classification BEFORE touching anything. The
            # kernel op is all-or-nothing, so with no fillable tiny-flat pinhole it could
            # only close loops the policy forbids — skip it entirely (recorded, honest).
            fillable, _missing_pre, loops_pre = _fill_policy(work, sigma)
            fill_policy = {"fillable": len(fillable),
                           "non_fillable": len(loops_pre) - len(fillable)}
            if not fillable:
                actions.append({"operation": op, "verdict": "SKIPPED",
                                "skipped": "G6 fill policy: no fillable loop (a tiny "
                                           "<= 8-edge flat pinhole); larger openings are "
                                           "recorded as missing_region and are never "
                                           "auto-filled",
                                "facets": start[0], "facets_after": start[0],
                                "spec": _predicted_spec(op, mean_edge)})
                validation.append({"operation": op, "verdict": "SKIPPED",
                                   "reasons": ["G6 fill policy: nothing on this mesh is a "
                                               "fillable tiny flat pinhole; the authorized "
                                               "operation was not executed"]})
                continue
        trial = work.copy()
        try:
            op_spec = _apply_op(trial, op, mean_edge)
        except Exception as exc:  # noqa: BLE001 - a failing operation is reported, not raised
            actions.append({"operation": op, "error": f"{type(exc).__name__}: {exc}"[:160],
                            "spec": _predicted_spec(op, mean_edge) if op in GATED_OPERATIONS else {}})
            validation.append({"operation": op, "verdict": "FAILED",
                               "reasons": [f"{type(exc).__name__}: {exc}"[:160]]})
            continue
        snap_b = _snapshot(work)
        bnd = boundary(work)
        if op == "fillupHoles":
            snap_b["_fillable_perimeters"] = fillable
            after_loops = {l["perimeter_mm"] for l in boundary(trial)["loops"]}
            closed = [l["perimeter_mm"] for l in bnd["loops"]
                      if not any(abs(l["perimeter_mm"] - p) < 1e-3 for p in after_loops)]
            snap_b["_fill_area_cap"] = round(
                sum(p * p for p in closed) / (4.0 * math.pi) * 1.05, 3)
            snap_b["_max_closed_perimeter"] = max(closed, default=0.0)
            snap_b["_policy_violations"] = [
                p for p in closed
                if not any(abs(p - f) < 1e-3 for f in fillable)]
        snap_a = _snapshot(trial)
        pts_b, _ = _arrays(work)
        pts_a, _ = _arrays(trial)
        try:
            snap_b["_explained_removal"] = _removed_facets_explained(op, work, trial)
        except Exception:  # noqa: BLE001 - without the evidence the strict rules apply
            snap_b["_explained_removal"] = {"removed": 0, "unexplained": 0}
        if op == "fillupHoles":
            # fills may ADD vertices; the originals must still be there (before→after)
            disp = _displacement(pts_b, pts_a)
            moved = bool(disp and disp["max_mm"] > max(
                DISPLACEMENT_SIGMA_MULT * (sigma or 0.0),
                DISPLACEMENT_EDGE_MULT * (mean_edge or 0.0), 1e-6))
        else:
            # cleanup/topology ops may REMOVE vertices (dedup, degenerate) but every
            # SURVIVING vertex must have existed before (after→before), else geometry moved
            disp = _displacement(pts_a, pts_b)
            moved = bool(disp and disp["max_mm"] > max(
                DISPLACEMENT_SIGMA_MULT * (sigma or 0.0),
                DISPLACEMENT_EDGE_MULT * (mean_edge or 0.0), 1e-6))
        verdict, reasons = _validate_transition(op, snap_b, snap_a, sigma, mean_edge)
        if verdict != "REJECTED" and snap_b.get("_policy_violations"):
            # G6: the fill closed a loop that is NOT a fillable tiny flat pinhole — a
            # genuine hole or opening. Never silently kept: the whole trial is discarded.
            verdict = "REJECTED"
            reasons = [*reasons,
                       f"closed {len(snap_b['_policy_violations'])} loop(s) the G6 fill "
                       "policy forbids (only tiny flat pinholes may be filled) — "
                       f"perimeters {[round(p, 2) for p in snap_b['_policy_violations'][:3]]}"
                       " mm"]
        if verdict == "NEEDS_REVIEW" and any("disappeared" in r for r in reasons) and \
                (snap_b.get("components") or 0) > (snap_a.get("components") or 0) and \
                _disappearances_explained(work, trial):
            verdict = "ACCEPTED"
            reasons = [r + " — explained: only tiny degenerate-debris components vanished"
                       if "disappeared" in r else r for r in reasons]
        if moved:
            # vertex movement beyond max(2σ, 0.1·edge) on an operation that must not move
            # geometry is decisive damage evidence — reject regardless of the other rules
            reasons = [*reasons, f"vertices moved up to {disp['max_mm']} mm "
                                 f"(> max(2σ, 0.1·edge))"]
            verdict = "REJECTED"
        record = {"operation": op, "verdict": verdict, "reasons": reasons,
                  "before": {k: v for k, v in snap_b.items() if not k.startswith("_")},
                  "after": snap_a, "displacement": disp}
        if verdict == "REJECTED":
            record["note"] = "trial discarded — the working mesh keeps the last good state"
        else:
            provenance.record_operation(ledger, op, verdict,
                                        provenance.diff_mesh(work, trial))
            if op == "fillupHoles":
                new_facets = _synthetic_facets(work, trial)
                if new_facets:
                    try:
                        trial.addSegment(new_facets)   # session-only; see module docstring
                    except Exception:  # noqa: BLE001
                        record["segment"] = "not registered (kernel refused addSegment)"
                    synthetic.append({"operation": op, "facets": new_facets,
                                      "count": len(new_facets),
                                      "note": "SYNTHETIC fill geometry — NOT measured scan "
                                              "evidence; exclude from deviation coverage"})
            work = trial
        validation.append(record)
        actions.append({"operation": op,
                        "facets": start[0], "facets_after": int(work.CountFacets),
                        "points": start[1], "points_after": int(work.CountPoints),
                        "verdict": verdict, "spec": op_spec,
                        **({"policy": fill_policy} if fill_policy else {})})
    after = diagnose(work)
    # G6: the missing-region record for the OUTPUT mesh — every dropout-class loop that
    # survives repair (the policy never fills them); ring indices address the returned
    # work mesh, so downstream stages can mask these regions without reclassifying.
    _, missing_regions, _ = _fill_policy(work, sigma)
    resolved = {key: bool(before.get(key) is True and after.get(key) is not True)
                for key in ("non_manifold", "self_intersections", "inconsistent_normals")}
    resolved["opened_to_closed"] = bool(not before["closed"] and after["closed"])
    unresolved = {key: after.get(key) for key in ("non_manifold", "self_intersections",
                                                  "inconsistent_normals")
                  if after.get(key)}
    if not after["closed"]:
        unresolved["not_closed"] = True
    ledger["mesh_digest"] = provenance.mesh_digest(work)   # complete-verification tier (H1)
    # M7: success is judged from the re-diagnosis and the verdicts, never from "no exception"
    after_recommendation = recommend(after, mean_edge)
    success, success_reasons = _repair_success(before, after, validation, after_recommendation)
    executed = [a["operation"] for a in actions if a.get("verdict") not in ("SKIPPED",)
                and not a.get("error")]
    return {"mesh": work, "actions": actions, "before": before, "after": after,
            "resolved": resolved, "unresolved": unresolved, "refused": refused,
            "refused_specs": {op: _predicted_spec(op, mean_edge) for op in refused},
            "validation": validation, "synthetic": synthetic,
            "missing_regions": missing_regions,
            "provenance": ledger,
            "provenance_verification": provenance.verify_against_mesh(ledger, work),
            "quality": {"sigma_mm": sigma, "mean_edge_mm": mean_edge,
                        **({"note": "sigma estimation failed — edge-scale thresholds only"}
                           if sigma is None else {})},
            # M5: what was recommended before, and what remains after
            "recommendation": recommendation,
            "recommendation_after": after_recommendation,
            # M7: the quality verdict of the repaired mesh (the report that gates the outcome)
            "quality_after": _requality(work, est if sigma is not None else None),
            "success": bool(success), "success_reasons": success_reasons,
            # what still needs a person's decision (an approval-gated repair that was not authorized)
            "pending_approval": list(after_recommendation.get("needs_approval") or []),
            # M8: the checkpoint record — the state before and after, bound to the two digests, so
            # the repair can be compared with, or undone back to, the source at any time
            "checkpoint": {"source_digest": source_digest,
                           "working_digest": ledger["mesh_digest"],
                           "changed": ledger["mesh_digest"] != source_digest,
                           "authorized": sorted(set(authorized) or ()),
                           "executed": executed,
                           "verdicts": {a["operation"]: a.get("verdict") for a in actions},
                           "diagnostics_before": before, "diagnostics_after": after,
                           "success": bool(success)}}
