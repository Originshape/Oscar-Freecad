"""Run-scoped reconstruction trace stored inside the existing per-turn ToolContext, and the
in-process registry that keeps a suspended run for the next tool call of the same chat (11.6)."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time

RESUME_TTL_S = 1800.0            # a suspended run waits this long for the next call of its chat
MAX_SUSPENDED = 4                # parked runs kept in memory: each holds a copy of its analysis evidence
MAX_REMEMBERED = 64              # cancelled run ids remembered, so a late answer for one is refused by name
RUNNING, COMPLETE, FAILED, CANCELLED = "running", "complete", "failed", "cancelled"
RESUMABLE = (None, "", RUNNING, COMPLETE)   # how the call that parked a run may have ended


def begin(ctx, source_digest: str, mesh_name: str) -> dict:
    """Create or reuse the current call's trace; no independent persistence is introduced."""
    conversation = str(getattr(ctx, "conversation_id", "") or "")
    turn = str(getattr(ctx, "turn_id", "") or "")
    call = str(getattr(ctx, "call_id", "") or "")
    run_id = hashlib.sha256("|".join((conversation, turn, source_digest, call)).encode("utf-8")).hexdigest()[:20]
    state = getattr(ctx, "state", {})
    task_specification = state.get("cad_task_spec")
    trace = {
        "run_id": run_id,
        "conversation_id": conversation,
        "turn_id": turn,
        "call_id": call,
        "source_mesh_digest": str(source_digest),
        "source_mesh_name": str(mesh_name),
        "original_request": str(getattr(ctx, "request", "") or ""),
        "task_specification": task_specification,
        "unit_state": {"confirmed": None, "unit": None},
        "measured_facts": [],
        "inferences": [],
        "unknowns": list((task_specification or {}).get("unknowns") or []),
        "uncertainties": [],
        "accepted_answers": [],
        "feature_plan_revision": None,
        "execution_stage": "snapshot_complete",
        "progress": [],
        "cancellation_requested": False,
        "generated_body": None,
        "validation_evidence": None,
        "remaining_assumptions": [],
        "status": "running",
        "started_at": time.time(),
    }
    state["reconstruction_run"] = trace
    return trace


def advance(trace: dict, stage: str, **evidence) -> None:
    trace["execution_stage"] = str(stage)
    trace["progress"].append({"stage": str(stage), "at": time.time(), **evidence})


def record_uncertainty(trace: dict, topic: str, *, question: str, evidence=None,
                       affected_plan_path=None, decision=None, uncertainty_id=None) -> dict:
    """Record one source/run-bound decision and return its stable identifier.

    ``uncertainty_id``: the clarification row's own id (``uncertainty.bind``); without it the id is
    derived from the run, the topic and the evidence, as before."""
    evidence = evidence if isinstance(evidence, dict) else {"summary": str(evidence or "")}
    material = json.dumps(evidence, sort_keys=True, separators=(",", ":"), default=str)
    identity = str(uncertainty_id) if uncertainty_id else hashlib.sha256(
        "|".join((str(trace.get("run_id") or ""), str(topic), material)).encode("utf-8")).hexdigest()[:20]
    row = {"id": identity, "topic": str(topic), "question": str(question),
           "evidence": evidence, "affected_plan_path": affected_plan_path,
           "status": "answered" if decision is not None else "pending"}
    if decision is not None:
        row["decision"] = decision
    rows = trace.setdefault("uncertainties", [])
    prior = next((item for item in rows if item.get("id") == identity), None)
    if prior is None:
        rows.append(row)
    else:
        prior.update(row)
    return row


def record_decision(trace: dict, decision: dict) -> dict:
    """Record one clarification decision under its stable uncertainty id: the row's status and — when
    it confirmed a reading — the accepted answer, once (a decision a resumed or reused run reports
    again never duplicates it). The plan revision the decision left is the run's current one."""
    confirmed = decision.get("status") in ("applied", "kept")
    row = record_uncertainty(
        trace, str(decision.get("topic") or ""), question=str(decision.get("question") or ""),
        evidence={"measured": decision.get("measured"), **(decision.get("evidence") or {})},
        affected_plan_path=decision.get("affected_plan_path"),
        decision=decision if confirmed else None, uncertainty_id=decision.get("id"))
    if confirmed:
        answers = trace.setdefault("accepted_answers", [])
        if not any(isinstance(a, dict) and a.get("topic") == decision.get("topic")
                   and a.get("uncertainty_id") == row["id"] for a in answers):
            answers.append({"topic": decision.get("topic"), "uncertainty_id": row["id"],
                            "decision": decision})
    if decision.get("plan_revision_after"):
        trace["feature_plan_revision"] = decision["plan_revision_after"]
    return row


def finish(trace: dict, *, status: str, result=None, error="") -> None:
    trace["status"] = str(status)
    trace["finished_at"] = time.time()
    if error:
        trace["error"] = str(error)[:500]
    if isinstance(result, dict):
        trace["unit_state"] = {"confirmed": result.get("user_unit") is not None,
                               "unit": result.get("user_unit") or result.get("units", {}).get("user_unit")}
        plan = result.get("plan")
        if isinstance(plan, dict):
            trace["feature_plan_revision"] = (result.get("plan_revision") or plan.get("revision") or
                                               hashlib.sha256(json.dumps(
                                                   plan, sort_keys=True, separators=(",", ":"),
                                                   default=str).encode("utf-8")).hexdigest()[:16])
        build = result.get("build") if isinstance(result.get("build"), dict) else {}
        trace["generated_body"] = (result.get("body") or result.get("body_name") or
                                   build.get("body") or result.get("created"))
        trace["validation_evidence"] = result.get("deviation") or result.get("validation")
        trace["remaining_assumptions"] = list(result.get("assumptions") or [])
        decision = result.get("units_decision")
        already_recorded = any(
            answer.get("topic") == "source_units" and answer.get("decision") == decision
            for answer in trace.get("accepted_answers", []) if isinstance(answer, dict))
        if isinstance(decision, dict) and decision.get("decision") == "answered" and not already_recorded:
            trace["accepted_answers"].append({"topic": "source_units", "decision": decision})


class RunRegistry:
    """In-process parked runs: everything a reconstruction whose tool call ended with questions
    still pending needs to continue in a LATER call of the same chat on the same mesh.

    What is kept, per parked run: its identity (the run trace — run id, original request, accepted
    answers, plan revision), its analysis evidence (the worker's prepared state: the survey, the
    plan and the working mesh copies), the plan revision and the pending questions with their rows.
    What is NOT kept: anything on disk. The registry is process memory, bounded (``capacity``) and
    expiring (``ttl_s``): an application restart finds nothing, an old entry is dropped, and the
    next call then starts cleanly as a new run (a full analysis, the durable decisions of the mesh
    still reused through ``uncertainty.DecisionStore``).

    A cancelled run is never parked and never resumes; a failed one does not resume either. A run
    resumes at most once per call (it is parked again only if that call again ends with questions
    pending)."""

    def __init__(self, ttl_s=RESUME_TTL_S, capacity=MAX_SUSPENDED, clock=time.monotonic):
        self.ttl_s, self.capacity, self.clock = float(ttl_s), max(1, int(capacity)), clock
        self._lock = threading.Lock()
        self._parked: dict[tuple[str, str], dict] = {}
        self._cancelled: list[str] = []
        self.resumed = 0                   # how many runs resumed (evidence for tests and reports)
        self.expired = 0

    @staticmethod
    def _key(conversation_id, source_mesh_digest) -> tuple:
        return (str(conversation_id or ""), str(source_mesh_digest or ""))

    # -- parking and resuming -------------------------------------------------------------------

    def suspend(self, trace: dict, *, state: dict, pending, rows=(), prefer_class=None) -> str:
        """Park the run behind ``trace`` with its prepared ``state`` and its pending questions.
        Returns ``""`` when parked, else the reason it was not."""
        if not isinstance(trace, dict) or not isinstance(state, dict) or not pending:
            return "nothing to park"
        if trace.get("status") == CANCELLED:
            return "the run was cancelled"
        conversation = str(trace.get("conversation_id") or "")
        digest = str(trace.get("source_mesh_digest") or state.get("source_digest") or "")
        if not conversation:
            return "no conversation is bound to the run"
        if not digest or (state.get("source_digest") or digest) != digest:
            return "the run has no source mesh digest to resume on"
        pending = [str(i) for i in pending]
        with self._lock:
            self._expire_locked()
            self._parked[self._key(conversation, digest)] = {
                "trace": trace, "state": state, "pending": pending,
                "rows": {row.id: row for row in rows if getattr(row, "id", None) in pending},
                "prefer_class": prefer_class, "parked_at": self.clock()}
            while len(self._parked) > self.capacity:
                self._parked.pop(next(iter(self._parked)))
        trace["suspended"] = {"pending": list(pending), "at": time.time(),
                              "resume": "call reconstruct_mesh again on this mesh in this chat"}
        return ""

    def resume(self, conversation_id, source_mesh_digest, *, user_unit=None) -> "tuple[dict | None, str]":
        """``(entry, "")`` when a parked run of ``conversation_id`` on ``source_mesh_digest``
        continues in this call, else ``(None, reason)``. The entry is removed: a run resumes once."""
        key = self._key(conversation_id, source_mesh_digest)
        with self._lock:
            self._expire_locked()
            entry = self._parked.get(key)
            if entry is None:
                return None, "no suspended run of this chat on this mesh"
            status = entry["trace"].get("status")
            if status not in RESUMABLE:
                del self._parked[key]
                return None, f"the run was {status}"
            if entry["state"].get("user_unit") != user_unit:
                del self._parked[key]
                return None, "the unit decision of this mesh changed"
            del self._parked[key]
            self.resumed += 1
        # the continuation is a record of its own (same run id, same request, same answers): the call
        # that parked the run keeps the trace it closed, and the resuming call closes this one
        trace = copy.deepcopy(entry["trace"])      # a record of its own: no list shared with the call that parked the run
        trace["status"] = RUNNING
        trace["execution_stage"] = "clarification"
        trace["suspended"] = None
        trace["resumed"] = list(entry["trace"].get("resumed") or []) + [{
            "at": time.time(), "pending": list(entry["pending"]),
            "plan_revision": entry["state"].get("plan_revision"),
            "decisions": len(entry["state"].get("decisions") or [])}]
        entry["trace"] = trace
        return entry, ""

    def cancel(self, run_id) -> bool:
        """A cancelled run is dropped and remembered: nothing resumes it and no late answer for it
        is accepted. True when it was parked."""
        run_id = str(run_id or "")
        with self._lock:
            for key, entry in list(self._parked.items()):
                if entry["trace"].get("run_id") == run_id:
                    del self._parked[key]
                    self._remember(run_id)
                    return True
            self._remember(run_id)
        return False

    def clear(self) -> int:
        with self._lock:
            count = len(self._parked)
            self._parked.clear()
            self._cancelled.clear()
            return count

    def _remember(self, run_id: str) -> None:
        if run_id and run_id not in self._cancelled:
            self._cancelled.append(run_id)
            del self._cancelled[:-MAX_REMEMBERED]

    def _expire_locked(self) -> int:
        now = self.clock()
        gone = [k for k, e in self._parked.items() if now - e["parked_at"] > self.ttl_s]
        for key in gone:
            del self._parked[key]
        self.expired += len(gone)
        return len(gone)

    # -- what is parked -------------------------------------------------------------------------

    def get(self, run_id) -> "dict | None":
        """The parked entry of ``run_id`` while it is still resumable, else None."""
        run_id = str(run_id or "")
        with self._lock:
            self._expire_locked()
            return next((e for e in self._parked.values() if e["trace"].get("run_id") == run_id), None)

    def was_cancelled(self, run_id) -> bool:
        return str(run_id or "") in self._cancelled

    def is_pending(self, run_id, uncertainty_id) -> bool:
        """True while ``uncertainty_id`` is an open question of the parked run ``run_id``."""
        entry = self.get(run_id)
        return entry is not None and str(uncertainty_id) in entry["pending"]

    def snapshot(self) -> list:
        """The parked runs as plain summaries (no state, no rows)."""
        with self._lock:
            return [{"run_id": e["trace"].get("run_id"), "conversation_id": e["trace"].get("conversation_id"),
                     "source_mesh_digest": e["trace"].get("source_mesh_digest"),
                     "pending": list(e["pending"]), "decisions": len(e["state"].get("decisions") or []),
                     "parked_for_s": round(self.clock() - e["parked_at"], 1)}
                    for e in self._parked.values()]

    # -- an answer between calls ----------------------------------------------------------------

    def submit(self, run_id, uncertainty_id, answer, *, conversation_id, store=None) -> "tuple[dict | None, str]":
        """Answer a pending question of a parked run between two tool calls.

        ``(decision, "")`` when the answer was applied to the parked state; ``(None, reason)``
        otherwise, and then nothing is applied and nothing is persisted: ``unknown run`` (nothing
        parked under that id — an old run's, or one a restart lost), ``the run was cancelled``,
        ``the run belongs to another chat``, ``duplicate answer`` (this run already decided that
        question), ``stale uncertainty id`` (not an open question of that run), or
        ``invalid answer: …`` (the row's typed answer definition refused it)."""
        from . import uncertainty as _unc
        from .askwire import structured_answer

        run_id, uncertainty_id = str(run_id or ""), str(uncertainty_id or "")
        if run_id in self._cancelled:
            return None, "the run was cancelled"
        entry = self.get(run_id)
        if entry is None:
            return None, f"unknown run {run_id}"
        trace, state = entry["trace"], entry["state"]
        if str(trace.get("conversation_id") or "") != str(conversation_id or ""):
            return None, "the run belongs to another chat"
        if any(d.get("id") == uncertainty_id for d in state.get("decisions") or []):
            return None, "duplicate answer: that question is already decided in this run"
        if uncertainty_id not in entry["pending"]:
            return None, f"stale uncertainty id {uncertainty_id}"
        row = entry["rows"].get(uncertainty_id)
        if row is None:
            return None, f"stale uncertainty id {uncertainty_id}"
        structured = structured_answer(answer)
        try:
            value, ops = _unc.validate_answer(row, structured, binding={
                "conversation_id": conversation_id, "turn_id": trace.get("turn_id")})
        except _unc.InvalidAnswer as exc:
            return None, f"invalid answer: {exc}"
        with self._lock:
            decision = _unc.accept(state, row, value, ops, answer=structured, store=store)
            if decision["status"] == "rejected":
                return None, "the plan refused the value: " + "; ".join(decision.get("changes") or [])
            entry["pending"] = [i for i in entry["pending"] if i != uncertainty_id]
            entry["rows"].pop(uncertainty_id, None)
        return decision, ""


RUNS = RunRegistry()
