"""Shared feature lifecycle: one identity from recognition to validation.

The reconstruction pipeline keeps three aligned representations — recognition
survey records (``recon.recognize``), FeaturePlan features (``plan.schema``,
the canonical operation registry) and build report rows (``plan.builder``).
This module gives them one envelope: a typed ``FeatureRecord`` with a stable id
and an explicit state, held by a ``FeatureLedger`` that refuses duplicate ids,
validates every state transition and keeps the per-feature history (evidence,
object identity, failure reason, recovery) that failure reporting needs.

Only states the existing architecture actually reaches are defined.  The
recognition-side ids (``reg_000``…, ``hole_000``…, ``amb_000``…) are derived
from the survey's own record order; the planning-side id is the FeaturePlan
feature id — the identity the builder, replanning, regeneration and parameter
editing already share.  Where the pipeline can PROVE the correspondence (the
prismatic route plans ``hole_{i}`` features over the survey holes in order —
``recon/reconstruct.py``, ``for i, hole in enumerate(holes, start=1)``), the
plan record carries the recognition record as its ``source_id``.

``pipeline_report`` / ``attach`` derive a ledger from a reconstruction
result's own survey / plan / build / meta / outcome — nothing is invented:
every state comes from what the pipeline actually did.  The multi-component
(P5) and multi-round replan (issue #57) flows record their own attempt
metadata; per-feature recovery rows here cover this branch's dressing-drop
recovery, and the replanning loop's per-feature states are that branch's
documented follow-up.
"""

from __future__ import annotations

import re

DETECTED = "DETECTED"
INFERRED = "INFERRED"
PLANNED = "PLANNED"
CONSTRUCTED = "CONSTRUCTED"
VALIDATED = "VALIDATED"
AMBIGUOUS = "AMBIGUOUS"
UNSUPPORTED = "UNSUPPORTED"
FAILED = "FAILED"
INVALIDATED = "INVALIDATED"
RECOVERY_PENDING = "RECOVERY_PENDING"
ROLLED_BACK = "ROLLED_BACK"

STATES = frozenset({DETECTED, INFERRED, PLANNED, CONSTRUCTED, VALIDATED,
                    AMBIGUOUS, UNSUPPORTED, FAILED, INVALIDATED,
                    RECOVERY_PENDING, ROLLED_BACK})

#: Every valid state transition.  A feature only ever moves along one of these
#: edges; anything else (including re-entering the current state) is refused.
TRANSITIONS = {
    DETECTED: frozenset({INFERRED, AMBIGUOUS, PLANNED, UNSUPPORTED}),
    INFERRED: frozenset({AMBIGUOUS, PLANNED, UNSUPPORTED}),
    AMBIGUOUS: frozenset({INFERRED, PLANNED, UNSUPPORTED}),
    PLANNED: frozenset({CONSTRUCTED, FAILED, RECOVERY_PENDING, UNSUPPORTED}),
    CONSTRUCTED: frozenset({VALIDATED, FAILED, RECOVERY_PENDING}),
    VALIDATED: frozenset({INVALIDATED, RECOVERY_PENDING}),
    INVALIDATED: frozenset({RECOVERY_PENDING, ROLLED_BACK, FAILED}),
    RECOVERY_PENDING: frozenset({PLANNED, FAILED, ROLLED_BACK}),
    FAILED: frozenset({RECOVERY_PENDING, ROLLED_BACK}),
    ROLLED_BACK: frozenset({RECOVERY_PENDING, PLANNED}),
    UNSUPPORTED: frozenset(),          # an honest refusal is terminal
}

_HOLE_ID = re.compile(r"^hole_(\d+)$")


class InvalidTransition(ValueError):
    """A state change the lifecycle does not allow (rejected, never papered over)."""


class DuplicateFeature(ValueError):
    """A second record with an id the ledger already holds (identity is unique)."""


class FeatureRecord:
    """One feature's shared envelope: stable id, type, state and the evidence
    the pipeline accumulated for it.  Optional fields stay ``None`` until the
    pipeline stage that owns them fills them in — nothing is fabricated."""

    __slots__ = ("feature_id", "feature_type", "state", "history", "source_id",
                 "evidence", "confidence", "operation", "dependencies",
                 "object_name", "validation", "failure", "recovery")

    def __init__(self, feature_id, feature_type, state=DETECTED, *, source_id=None,
                 evidence=None, confidence=None, operation=None, dependencies=(),
                 object_name=None, validation=None, failure=None, recovery=None):
        if not isinstance(feature_id, str) or not feature_id:
            raise ValueError("feature_id must be a non-empty string")
        if not isinstance(feature_type, str) or not feature_type:
            raise ValueError(f"feature {feature_id}: feature_type must be a non-empty string")
        if state not in STATES:
            raise ValueError(f"feature {feature_id}: unknown state {state!r}")
        if not isinstance(dependencies, (list, tuple)) or \
                not all(isinstance(dep, str) for dep in dependencies):
            raise ValueError(f"feature {feature_id}: dependencies must be a list of "
                             f"feature ids, got {dependencies!r}")
        self.feature_id = feature_id
        self.feature_type = feature_type
        self.state = state
        self.history: list[tuple[str, str]] = [(state, "created")]
        self.source_id = source_id
        self.evidence = evidence
        self.confidence = confidence
        self.operation = operation
        self.dependencies = list(dependencies)
        self.object_name = object_name
        self.validation = validation
        self.failure = failure
        self.recovery = recovery

    def transition(self, new_state, reason: str = "") -> "FeatureRecord":
        """Move to ``new_state`` (validated against :data:`TRANSITIONS`) and
        append the reason to the record's history."""
        if new_state not in STATES:
            raise InvalidTransition(f"feature {self.feature_id}: unknown state {new_state!r}")
        if new_state == self.state:
            raise InvalidTransition(f"feature {self.feature_id}: {new_state} is the current "
                                    f"state — a transition must change it")
        allowed = TRANSITIONS[self.state]
        if new_state not in allowed:
            options = ", ".join(sorted(allowed)) or "none (terminal)"
            raise InvalidTransition(f"feature {self.feature_id}: {self.state} -> {new_state} "
                                    f"is not a valid transition (from {self.state}: {options});"
                                    f" reason: {reason!r}")
        self.state = new_state
        self.history.append((new_state, str(reason)))
        return self

    def to_dict(self) -> dict:
        """The reporting row: identity, type, state and full history, plus
        every optional field the pipeline actually filled in."""
        row = {"feature_id": self.feature_id, "feature_type": self.feature_type,
               "state": self.state,
               "history": [{"state": state, "reason": reason}
                           for state, reason in self.history]}
        for key in ("source_id", "evidence", "confidence", "operation", "dependencies",
                    "object_name", "validation", "failure", "recovery"):
            value = getattr(self, key)
            if value is not None and value != []:
                row[key] = value
        return row


class FeatureLedger:
    """Id-keyed registry of :class:`FeatureRecord`: one record per feature
    identity, updated in place (identity preserved), duplicates refused."""

    def __init__(self):
        self._records: dict[str, FeatureRecord] = {}

    def add(self, record: FeatureRecord) -> FeatureRecord:
        if record.feature_id in self._records:
            raise DuplicateFeature(f"feature {record.feature_id!r} is already in the ledger")
        self._records[record.feature_id] = record
        return record

    def get(self, feature_id: str) -> FeatureRecord:
        return self._records[feature_id]

    def __contains__(self, feature_id) -> bool:
        return feature_id in self._records

    def __len__(self) -> int:
        return len(self._records)

    def __iter__(self):
        return iter(self._records.values())

    def transition(self, feature_id: str, new_state, reason: str = "") -> FeatureRecord:
        return self.get(feature_id).transition(new_state, reason)

    def link(self, feature_id: str, source_id: str) -> None:
        """Declare that plan feature ``feature_id`` IS recognition record
        ``source_id`` — one identity, two pipeline roles.  Both must exist."""
        record = self.get(feature_id)
        source = self.get(source_id)
        record.source_id = source.feature_id
        source.history.append((source.state,
                               f"matched plan feature {feature_id}"))

    def feature_report(self) -> list[dict]:
        return [record.to_dict() for record in self]


def survey_records(survey: dict | None) -> FeatureLedger:
    """Recognition records → envelopes.  Stable ids come from the survey's own
    record order (``reg_000``…, ``hole_000``…, ``amb_000``…): deterministic for
    the same survey.  The measurement dict rides along as evidence; a
    per-record confidence, where recognition recorded one, rides along too."""
    ledger = FeatureLedger()
    if not survey:
        return ledger
    for i, region in enumerate(survey.get("regions") or []):
        if not isinstance(region, dict):
            continue
        state = AMBIGUOUS if region.get("ambiguous") else DETECTED
        ledger.add(FeatureRecord(f"reg_{i:03d}",
                                 str(region.get("type") or "region"), state,
                                 evidence=region,
                                 confidence=region.get("confidence")))
    for i, hole in enumerate(survey.get("holes") or []):
        if not isinstance(hole, dict):
            continue
        ledger.add(FeatureRecord(f"hole_{i:03d}", "hole", DETECTED,
                                 evidence=hole, confidence=hole.get("confidence")))
    for i, amb in enumerate(survey.get("ambiguous_cylinders") or []):
        if not isinstance(amb, dict):
            continue
        ledger.add(FeatureRecord(f"amb_{i:03d}", "cylinder", AMBIGUOUS,
                                 evidence=amb, confidence=amb.get("confidence")))
    return ledger


def plan_records(plan: dict | None) -> list[FeatureRecord]:
    """Plan features → PLANNED envelopes.  The id IS the FeaturePlan feature
    id; dependencies come from the plan's own operation graph (a plan that
    does not validate simply reports no dependencies — the graph's refusal is
    the plan's, not the ledger's)."""
    if not plan:
        return []
    dependencies: dict[str, list[str]] = {}
    try:
        from . import graph
        result = graph.operation_graph(plan)
        if result.get("valid"):
            dependencies = {node["operation_id"]: list(node["dependencies"])
                            for node in result["nodes"]}
    except Exception:                       # the envelope is reporting, never a blocker
        dependencies = {}
    records = []
    for feature in _plan_features(plan):
        fid, op = feature.get("id"), feature.get("op")
        if not isinstance(fid, str) or not isinstance(op, str):
            continue
        records.append(FeatureRecord(fid, op, PLANNED, operation=f"feature.{op}",
                                     dependencies=dependencies.get(fid, [])))
    return records


def _plan_features(plan: dict) -> list[dict]:
    """The plan's features in order, v1 (``features``) and v2 (``parts``)."""
    if isinstance(plan.get("parts"), list):
        return [feature for part in plan["parts"] if isinstance(part, dict)
                for feature in (part.get("features") or [])
                if isinstance(feature, dict)]
    return [feature for feature in (plan.get("features") or [])
            if isinstance(feature, dict)]


def pipeline_report(*, survey=None, plan=None, build=None, meta=None,
                    outcome=None, note=None) -> list[dict]:
    """The ledger of one reconstruction: recognition rows plus the lifecycle of
    every plan feature through construction, recovery and validation, derived
    from the result's own evidence."""
    ledger = survey_records(survey)
    by_id: dict[str, FeatureRecord] = {}
    for record in plan_records(plan):
        ledger.add(record)
        by_id[record.feature_id] = record

    # provable recognition→planning identity: the prismatic route plans
    # hole_{i} features over the survey holes in order (enumerate start=1)
    if survey and str((meta or {}).get("route") or "") == "prismatic_extrusion":
        holes = survey.get("holes") or []
        for record in by_id.values():
            match = _HOLE_ID.match(record.feature_id)
            if match:
                index = int(match.group(1)) - 1
                if 0 <= index < len(holes) and f"hole_{index:03d}" in ledger:
                    ledger.link(record.feature_id, f"hole_{index:03d}")

    if build:
        for row in build.get("features") or []:
            record = by_id.get(row.get("id") if isinstance(row, dict) else None)
            if record is None or record.state != PLANNED:
                continue
            record.object_name = row.get("object")
            record.transition(CONSTRUCTED, "native builder created its FreeCAD object")
        if not build.get("success"):
            failed = by_id.get(build.get("feature_id"))
            if failed is not None and failed.state in (PLANNED, CONSTRUCTED):
                failed.failure = str(build.get("error") or build.get("cause")
                                     or "native build failure")
                failed.transition(FAILED, failed.failure)

    # this branch's P1.1 recovery: a failed dressing was dropped and the plan
    # rebuilt without it — the dropped feature is rolled back, not lost
    for key, kind in (("bevels_dropped", "bevel"), ("dressings_dropped", "dressing")):
        drop = (meta or {}).get(key)
        if not isinstance(drop, dict):
            continue
        reason = str(drop.get("reason") or "build failure")
        for fid in drop.get("features") or []:
            record = by_id.get(fid)
            if record is None:
                record = FeatureRecord(str(fid), kind, PLANNED, operation=f"feature.{kind}")
                ledger.add(record)
                by_id[fid] = record
            if record.state == PLANNED:
                record.transition(FAILED, reason)
            if record.state == FAILED:
                record.transition(RECOVERY_PENDING, "recovery: retry without the failed op")
            record.recovery = [{"strategy": "drop_op", "retry": "rebuilt without the failed op",
                                "outcome": "dropped from the rebuilt plan"}]
            record.transition(ROLLED_BACK, "dropped from the rebuilt plan")

    if outcome == "verified_parametric":
        for record in ledger:
            if record.state == CONSTRUCTED:
                record.validation = {"outcome": outcome,
                                     "gates": "model-level deviation gates"}
                record.transition(VALIDATED, "model-level deviation gates passed")
    elif outcome:
        for record in ledger:
            if record.state == CONSTRUCTED:
                record.validation = {"outcome": outcome}

    if not plan and note:
        # an honest refusal: the recognized records stand, no route exists
        for record in ledger:
            if record.state in (DETECTED, INFERRED, AMBIGUOUS):
                record.transition(UNSUPPORTED, str(note))
    return ledger.feature_report()


def attach(result: dict) -> dict:
    """Derive and set ``result['feature_states']`` from the result's own
    survey / plan / build / meta / outcome / note — one call at each return
    site.  The envelope is reporting: it never fails the reconstruction."""
    try:
        result["feature_states"] = pipeline_report(
            survey=result.get("survey"), plan=result.get("plan"),
            build=result.get("build"), meta=result.get("meta"),
            outcome=result.get("outcome"), note=result.get("note"))
    except Exception as exc:                 # noqa: BLE001 - reporting must not block a result
        result["feature_states"] = [{"note": f"feature states unavailable: {exc}"}]
    return result
