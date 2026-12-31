"""Dependency-aware recovery regions and method-level alternatives (Workstreams C + E).

One recovery contract for construction failures: the failed feature, its
upstream (preserved — their geometry stands), its downstream dependents
(invalidated — they consume geometry that is no longer as planned), the
smallest safe rebuild region, and the machine-readable outcome of every
recovery attempt.  The feature lifecycle itself stays in ``plan.feature_state``
(PR #61) — this module computes regions, substitutes genuinely different
native operations, and records attempts against that ledger's states; it never
duplicates them.

Method-level alternatives (Workstream E) are grounded in the op vocabulary's
actual capabilities — never invented: ``fillet`` ↔ ``chamfer`` re-express the
SAME edge-dressing intent (same ``size``, same edge rule) through a genuinely
different native FreeCAD operation.  A substitute is checked against the
schema's required and allowed fields BEFORE any build (an unsuitable
alternative is rejected by inspection, not by trial), executed once per failed
feature inside the existing bounded recovery, and only kept when the rebuild
succeeds — otherwise the builder's transactional rollback has already restored
the document and the original failure stands.
"""

from __future__ import annotations

#: Genuinely different native operations for the same feature intent.  Each
#: entry is checked against ``schema.OPS`` before use; anything not listed has
#: no honest method-level alternative (the drop fallback remains terminal).
METHOD_ALTERNATIVES = {
    "fillet": ("chamfer",),
    "chamfer": ("fillet",),
}

#: The recovery outcome vocabulary (Workstream C): what actually happened,
#: never a blended success.
OUTCOMES = ("recovered",                 # an alternative rebuilt the feature
            "recovered_partial",         # a dressing was dropped to save the build
            "failed_construction",       # the build failed; the model was rolled back
            "failed_validation",         # built, but the deviation gates refused
            "recovery_exhausted",        # every bounded attempt was tried
            "unsupported")               # no route / no alternative ever existed


def _features(plan: dict) -> list[dict]:
    """The plan's v1 feature list (the routes' plans; v2 multi-part plans keep
    their own ordering and have no substitution path yet)."""
    return [f for f in (plan.get("features") or []) if isinstance(f, dict)]


def failure_region(plan: dict, failed_id) -> dict:
    """The smallest safe recovery region for a failed feature, from the plan's
    own operation graph: ``upstream`` (the failed feature's direct dependencies
    — valid, preserved), ``downstream`` (everything transitively depending on
    it — invalidated), ``unaffected`` (preserved untouched), and
    ``rebuild_region`` (the failed feature plus its downstream, in plan order —
    what any recovery must rebuild).  Without a computable graph the region is
    honestly just the failed feature."""
    unknown = {"failed": failed_id, "upstream": [], "downstream": [],
               "unaffected": [], "rebuild_region": [failed_id] if failed_id else [],
               "note": "the plan's dependency graph could not be computed"}
    try:
        from . import graph
        dag = graph.operation_graph(plan)
    except Exception:                     # the region is reporting, never a blocker
        return unknown
    if not dag or not dag.get("valid"):
        return unknown
    direct = {}
    for node in dag["nodes"]:
        direct[node["operation_id"]] = list(node["dependencies"])
    order = [n["operation_id"] for n in dag["nodes"]]
    if failed_id not in direct:
        return unknown
    downstream, frontier = set(), [failed_id]
    while frontier:
        current = frontier.pop()
        for candidate, deps in direct.items():
            if current in deps and candidate not in downstream:
                downstream.add(candidate)
                frontier.append(candidate)
    downstream_ordered = [fid for fid in order if fid in downstream]
    unaffected = [fid for fid in order
                  if fid not in downstream and fid != failed_id]
    return {"failed": failed_id,
            "upstream": list(direct[failed_id]),
            "downstream": downstream_ordered,
            "unaffected": unaffected,
            "rebuild_region": [failed_id] + downstream_ordered}


def alternative_feature(feature: dict, alternative_op: str) -> dict | None:
    """The same feature intent through ``alternative_op``, or ``None`` when the
    feature's fields cannot carry it — checked against the schema's required
    and allowed fields BEFORE any build.  Identity is preserved: the same
    ``id``, the same ``size``, the same edge rule; only the native operation
    changes."""
    from . import schema
    spec = schema.OPS.get(alternative_op)
    if spec is None or not isinstance(feature, dict):
        return None
    allowed = set(spec.keys) | {"id", "op", "note"}
    missing = [field for field in spec.required
               if field not in feature and field != "op"]
    if missing:
        return None
    out = {key: value for key, value in feature.items()
           if key in allowed and key != "op"}
    out["id"] = feature.get("id")
    out["op"] = alternative_op
    return out


def substitute_in_plan(plan: dict, feature: dict, alternative_op: str) -> dict | None:
    """A copy of the v1 plan with ONE feature re-expressed through the
    alternative operation (identity, dimensions and references preserved).
    ``None`` when the plan or substitution is not applicable."""
    if not isinstance(plan.get("features"), list) or not isinstance(feature, dict):
        return None
    replacement = alternative_feature(feature, alternative_op)
    if replacement is None:
        return None
    features = [replacement if f.get("id") == feature.get("id") else f
                for f in plan["features"]]
    return {**plan, "features": features}


def method_alternatives(plan: dict, failed_id) -> list[dict]:
    """The honest candidate list for a failed feature: each entry carries the
    alternative op, why it is applicable (the shared intent), and the
    pre-checked substitute feature.  Features whose op has no listed
    alternative, or whose fields cannot carry it, get an EMPTY list — no
    invention, no trial-and-error."""
    feature = next((f for f in _features(plan) if f.get("id") == failed_id), None)
    if feature is None:
        return []
    out = []
    for alternative_op in METHOD_ALTERNATIVES.get(str(feature.get("op")), ()):
        replacement = alternative_feature(feature, alternative_op)
        if replacement is None:
            continue
        out.append({"feature": failed_id, "original_op": feature.get("op"),
                    "alternative_op": alternative_op,
                    "reason": (f"{feature.get('op')} and {alternative_op} dress the "
                               f"same edges with the same size; the native "
                               f"{alternative_op} operation may build where the "
                               f"{feature.get('op')} arc cannot"),
                    "substitute": replacement})
    return out


def summarize(*, failed, region, attempts, outcome, rolled_back=False,
              preserved=(), downstream=()) -> dict:
    """The unified machine-readable recovery record the reporting path (PR #67)
    reads: outcome (one of :data:`OUTCOMES`), the failed feature, its region,
    every attempt, whether the previous valid geometry was restored, and
    whether the user must intervene."""
    return {"outcome": outcome,
            "failed": failed,
            "upstream": list((region or {}).get("upstream", ())),
            "downstream": list(downstream if downstream
                               else (region or {}).get("downstream", ())),
            "preserved": list(preserved or (region or {}).get("unaffected", ())),
            "attempts": [dict(a) for a in (attempts or [])],
            "rolled_back": bool(rolled_back),
            "manual_intervention": outcome in ("failed_construction", "recovery_exhausted")}


def enrich(result: dict) -> dict:
    """Fold the recovery attempts and the dependency region into a
    reconstruction result's ``feature_states`` rows (already derived by
    ``feature_state.attach``): a successful method alternative becomes the
    feature's recovery history; a total build failure INVALIDATES exactly the
    failed feature's downstream, leaves upstream and unrelated rows untouched;
    the unified ``result['recovery']`` record reflects the FINAL outcome — a
    recovery is only 'recovered' when the model-level validation passed."""
    rows = result.get("feature_states")
    meta = result.get("meta") or {}
    if not isinstance(rows, list):
        return result
    by_id = {row.get("feature_id"): row for row in rows if isinstance(row, dict)}
    attempts = [dict(a) for a in (meta.get("recovery_attempts") or [])]
    dropped = []
    for key in ("dressings_dropped", "bevels_dropped"):
        dropped += list((meta.get(key) or {}).get("features") or [])
        if isinstance(meta.get(key), dict):
            attempts.append({"strategy": "drop_op",
                             "feature": meta[key].get("failed"),
                             "outcome": "dropped from the rebuilt plan",
                             "reason": meta[key].get("reason")})

    alternative = meta.get("method_alternative")
    if isinstance(alternative, dict):
        row = by_id.get(alternative.get("feature"))
        if row is not None:
            entries = [
                {"state": "RECOVERY_PENDING",
                 "reason": f"method alternative: {alternative['alternative_op']}"},
                {"state": "CONSTRUCTED",
                 "reason": f"rebuilt as {alternative['alternative_op']} "
                           f"(was {alternative['original_op']})"}]
            # the recovery happened BEFORE the final validation: insert its
            # history ahead of the VALIDATED entry so the row ends in the state
            # the final model actually reached
            validated_at = next(
                (i for i, entry in enumerate(row["history"])
                 if isinstance(entry, dict) and entry.get("state") == "VALIDATED"),
                None)
            if validated_at is None:
                row["history"].extend(entries)
                row["state"] = "CONSTRUCTED"    # validation continues in the normal flow
            else:
                row["history"][validated_at:validated_at] = entries
            row["recovery"] = [{"strategy": "method_alternative",
                                "alternative_op": alternative["alternative_op"],
                                "reason": alternative.get("reason"),
                                "outcome": "rebuilt"}]

    outcome = result.get("outcome")
    if outcome == "reconstruction_failed":
        failed = (result.get("build") or {}).get("feature_id")
        region = failure_region(result.get("plan") or {}, failed)
        for fid in region["downstream"]:
            row = by_id.get(fid)
            if row is not None and row.get("state") in ("PLANNED", "CONSTRUCTED",
                                                        "VALIDATED"):
                row["history"].append(
                    {"state": "INVALIDATED",
                     "reason": f"its dependency {failed} failed to build"})
                row["state"] = "INVALIDATED"
        result["recovery"] = summarize(
            failed=failed, region=region, attempts=attempts,
            outcome=("recovery_exhausted" if attempts else "failed_construction"),
            rolled_back=True)
        return result

    if isinstance(alternative, dict):
        if outcome in ("verified_parametric", "partially_verified_parametric"):
            result["recovery"] = summarize(
                failed=alternative.get("feature"), region={}, attempts=attempts,
                outcome="recovered", rolled_back=False,
                preserved=[fid for fid in by_id])
            if outcome == "partially_verified_parametric":
                result["recovery"]["note"] = ("recovered, with the model-level "
                                              "validation capped at partially verified")
        else:
            result["recovery"] = summarize(
                failed=alternative.get("feature"), region={}, attempts=attempts,
                outcome="failed_validation", rolled_back=True,
                preserved=[fid for fid in by_id])
    elif dropped:
        result["recovery"] = summarize(
            failed=dropped[0] if dropped else None, region={}, attempts=attempts,
            outcome="recovered_partial", rolled_back=False,
            preserved=[fid for fid in by_id if fid not in set(dropped)])
        result["recovery"]["dropped"] = dropped
    return result


def attach(result: dict) -> dict:
    """``feature_state.attach`` plus the recovery enrichment — one call at each
    return site.  Reporting only: never fails the reconstruction."""
    from . import feature_state
    try:
        feature_state.attach(result)
    except Exception:                         # feature_state guards itself; belt and braces
        pass
    try:
        enrich(result)
    except Exception as exc:                   # noqa: BLE001 - reporting, never a blocker
        result["recovery"] = {"outcome": "unsupported",
                              "note": f"recovery reporting unavailable: {exc}"}
    return result
