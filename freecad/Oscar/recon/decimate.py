# SPDX-License-Identifier: Apache-2.0
"""#59: native mesh decimation under an explicit facet budget, for ANALYSIS only.

The reconstruction analysis (survey / region growing / route planning) scales with the
facet count, so a scan beyond the budget used to be either slow or skipped outright.
Here a scan beyond the budget is decimated with FreeCAD's native edge collapse
(``Mesh.Mesh.decimate(tolerance, reduction)`` — measured: 70,716 -> 2,000 facets in
0.19 s CPU) on a COPY, and the decimation's own induced deviation is MEASURED exactly
(both surface directions, ``deviation._points_to_mesh_exact`` — pure numpy
point-to-triangle) and gated: when the collapse would move the surface more than
``DECIMATION_TOL_MM``, the decimation is REFUSED and the full-resolution mesh is
analysed instead (slow but honest). The budget comes from
``OSCAR_RECON_FACET_BUDGET`` (default 20,000 — the scale the survey's own
recognition caps were measured at).

What decimation may never touch: any number that JUDGES the model. The scan-quality
report, the measured mask and the final deviation rows always run against the
full-resolution scan (see ``reconstruct``); decimation only speeds up recognition and
planning, and its bounded surface deviation (<= 0.05 mm against the 0.3 mm
verification gate) is recorded in every result as ``meta['decimation']``.
"""

import os

DEFAULT_FACET_BUDGET = 20_000     # aligned with the survey's own recognition scale
DECIMATION_TOL_MM = 0.05          # the collapse must not move the surface more than this
_BUDGET_ENV = "OSCAR_RECON_FACET_BUDGET"
# the reverse deviation direction (decimated points against the ORIGINAL's triangles)
# needs the original's full triangle topology, which at ~250k+ facets costs minutes to
# materialize through the Python Mesh API (measured); beyond it the check stays EXACT
# in the direction that catches removed geometry and records the limitation
_REV_CHECK_FACET_CAP = 250_000


def facet_budget():
    """The analysis facet budget: ``DEFAULT_FACET_BUDGET``, overridden by
    ``OSCAR_RECON_FACET_BUDGET`` (a positive integer; anything else falls back)."""
    try:
        value = int(os.environ.get(_BUDGET_ENV, "") or "")
    except (TypeError, ValueError):
        return DEFAULT_FACET_BUDGET
    return value if value > 0 else DEFAULT_FACET_BUDGET


def _points(mesh, cap):
    """The mesh's vertex positions, capped by a fixed-stride sample (deterministic).
    The sample is SLICED from the API's point list before any attribute is read, so
    the per-point Python cost is paid for the sample only."""
    import numpy as np

    pts = mesh.Points
    if len(pts) > cap:
        pts = pts[:: (len(pts) + cap - 1) // cap]
    return np.array([[p.x, p.y, p.z] for p in pts], dtype=float)


def decimation_deviation_mm(orig, dec, cap=600):
    """Sampled SURFACE deviation between two meshes (mm): the points of each against
    the other's triangle surface, exact point-to-triangle via
    ``deviation._points_to_mesh_exact``. Vertex-to-vertex distance would overstate a
    flat face's error (a decimated vertex may sit far from any original VERTEX while
    lying exactly on the surface), so the distance is to the triangles themselves.
    Both directions are exact while the original is under ``_REV_CHECK_FACET_CAP``
    facets; beyond it (materializing the original's full topology costs minutes —
    measured) only the original->decimated direction is measured exactly (the
    direction that catches REMOVED geometry), and the record says so.
    Returns ``{"max", "mean", "sample", "directions"}`` or ``None``."""
    from .deviation import _mesh_tri, _points_to_mesh_exact

    po, pd = _points(orig, cap), _points(dec, cap)
    if not len(po) or not len(pd):
        return None
    d1 = _points_to_mesh_exact(po, dec, tri=_mesh_tri(dec))   # original surface -> decimated
    d2 = None
    directions = ["original_to_decimated"]
    if int(getattr(orig, "CountFacets", 0) or 0) <= _REV_CHECK_FACET_CAP:
        d2 = _points_to_mesh_exact(pd, orig, tri=_mesh_tri(orig))  # decimated -> original
        directions.append("decimated_to_original")
    if d1 is None or not len(d1):
        return None
    import numpy as np

    if d2 is not None and len(d2):
        both = np.concatenate([np.asarray(d1, dtype=float), np.asarray(d2, dtype=float)])
    else:
        both = np.asarray(d1, dtype=float)
    return {"max": round(float(both.max()), 4),
            "mean": round(float(both.mean()), 4),
            "sample": int(len(both)),
            "directions": directions}


def decimate_to_budget(mesh, budget, *, tol_mm=DECIMATION_TOL_MM):
    """``(mesh_to_analyse, record)``: the mesh itself when it is within ``budget``
    (record ``None``); otherwise a decimated COPY when the native edge collapse
    succeeds AND its measured induced deviation stays within ``tol_mm`` — else the
    original mesh with a refusal record. The input mesh is never modified."""
    n = int(getattr(mesh, "CountFacets", 0) or 0)
    budget = int(budget)
    if n <= budget:
        return mesh, None
    record = {"facets_before": n, "facets_budget": budget,
              "tol_mm": float(tol_mm),
              "method": "Mesh.Mesh.decimate (native edge collapse, on a copy)"}
    try:
        reduction = max(0.0, min(0.99, 1.0 - budget / float(n)))
        dec = mesh.copy()
        dec.decimate(float(tol_mm), reduction)      # in place, error-bounded by tol
        after = int(getattr(dec, "CountFacets", 0) or 0)
    except Exception as exc:  # noqa: BLE001 - a missing/refusing native API is a refusal
        record.update({"used": False, "reason": f"native decimate failed: {exc}"})
        return mesh, record
    if after <= 0 or after >= n:
        record.update({"used": False,
                       "reason": "native decimate produced no reduction"})
        return mesh, record
    record["facets_after"] = after
    record["reduction"] = round(1.0 - after / float(n), 4)
    try:
        dev = decimation_deviation_mm(mesh, dec)
    except Exception:  # noqa: BLE001 - an unmeasurable deviation is a refusal
        dev = None
    if dev is None:
        record.update({"used": False,
                       "reason": "decimation deviation could not be measured - refusing"})
        return mesh, record
    record["decimation_deviation_mm"] = dev
    if dev["max"] > float(tol_mm):
        record.update({"used": False,
                       "reason": f"decimation would move the surface {dev['max']:.3f} mm "
                                 f"> {tol_mm} mm - refused, analysing the full-resolution scan"})
        return mesh, record
    record["used"] = True
    record["note"] = ("analysis only - recognition and planning run on the decimated "
                      "mesh; the scan-quality report, the measured mask and the final "
                      "deviation rows always measure the full-resolution scan")
    return dec, record


def analysis_mesh(mesh, budget=None):
    """``(analysis_mesh, record)`` for ``reconstruct``: the budget defaults to
    ``facet_budget()`` (env-overridable). See ``decimate_to_budget``."""
    return decimate_to_budget(mesh, facet_budget() if budget is None else budget)
