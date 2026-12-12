"""``reconstruct_mesh`` — the one-tool mesh workflow surface for the reconstruction engine
(M2-M6): ``analyse`` (diagnostics + recognition survey), ``repair`` (safe copy-based repair,
gated operations on explicit authorization), ``solid`` (the honest NON-PARAMETRIC faceted
solid via the existing converter) and ``parametric`` (the full route: diagnose → recognize →
FeaturePlan → the existing builder → deviation rows → classified outcome). Every mode reports
an explicit output classification; the original mesh is never modified.
"""

import functools
import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass

from .tools import ToolError, current_context, tool  # noqa: F401  (registry decorator + ctx)
from .tools_ref import _gui_call
from .tools_verify_text import fit_block  # noqa: F401

_DOC = {"type": "string", "description": "Name of the Oscar document"}
_MODES = ("parametric", "analyse", "repair", "solid", "plan")
_TIMEOUT_S = 600.0
_ACTIVE_RECON_LOCK = threading.Lock()
_ACTIVE_RECON_KEYS: set[tuple[str, str, str]] = set()


def _active_reconstruction(fn):
    """Reject concurrent duplicate work on the same open source object and operation."""
    @functools.wraps(fn)
    def wrapped(doc_name, object=None, mode="parametric", *args, **kwargs):  # noqa: A002
        ctx = current_context()
        prior_run = getattr(ctx, "state", {}).get("reconstruction_run")
        key = (str(doc_name or ""), str(object or ""), str(mode or "parametric"))
        lease = {"key": key, "lock": threading.Lock(), "complete": True,
                 "detached": False, "released": False}
        with _ACTIVE_RECON_LOCK:
            if key in _ACTIVE_RECON_KEYS:
                raise ToolError("reconstruct_mesh: this source already has an active operation")
            _ACTIVE_RECON_KEYS.add(key)
        ctx.state["_reconstruction_active_lease"] = lease
        try:
            result = fn(doc_name, object, mode, *args, **kwargs)
            trace = getattr(ctx, "state", {}).get("reconstruction_run")
            if trace is not None and trace is not prior_run:
                from .recon.run import finish

                finish(trace, status="failed" if isinstance(result, dict) and result.get("error") else "complete",
                       result=result if isinstance(result, dict) else None,
                       error=(result or {}).get("error", "") if isinstance(result, dict) else "")
            return result
        except BaseException as exc:   # noqa: BLE001 - a cancelled task closes its trace too
            trace = getattr(ctx, "state", {}).get("reconstruction_run")
            if trace is not None and trace is not prior_run:
                from .recon.run import finish

                cancelled = bool(getattr(ctx, "should_stop", lambda: False)())
                finish(trace, status="cancelled" if cancelled else "failed", error=str(exc))
            raise
        finally:
            with lease["lock"]:
                may_release = not lease["detached"] or lease["complete"]
            if may_release:
                _release_active_lease(lease)
            if ctx.state.get("_reconstruction_active_lease") is lease:
                ctx.state.pop("_reconstruction_active_lease", None)
    return wrapped


def _release_active_lease(lease):
    with lease["lock"]:
        if lease["released"]:
            return
        lease["released"] = True
    with _ACTIVE_RECON_LOCK:
        _ACTIVE_RECON_KEYS.discard(lease["key"])


def _reconstruction_gui_call(fn, op, timeout=_TIMEOUT_S, cooperative=False):
    """Keep the duplicate-run lease until a timed-out GUI callback actually returns.

    ``cooperative=True``: the callback pauses with ``cad.dispatch.breathe()`` between its
    steps, so FreeCAD's window keeps answering during the native build and the validation,
    and Stop cancels it at its next pause (the callback rolls the document back itself)."""
    lease = current_context().state.get("_reconstruction_active_lease")
    if lease is None:
        return _gui_call(fn, op, timeout, True) if cooperative else _gui_call(fn, op, timeout)
    started = threading.Event()
    with lease["lock"]:
        lease["complete"] = False
        lease["detached"] = False

    def tracked():
        started.set()
        try:
            return fn()
        finally:
            with lease["lock"]:
                lease["complete"] = True
                release = lease["detached"]
            if release:
                _release_active_lease(lease)

    result, failure = (_gui_call(tracked, op, timeout, True) if cooperative
                       else _gui_call(tracked, op, timeout))
    with lease["lock"]:
        if started.is_set() and not lease["complete"]:
            lease["detached"] = True
        elif not started.is_set():
            # Dispatch abandoned a queued operation before it could mutate a document.
            lease["complete"] = True
    return result, failure

# #58: the reconstruction pipeline's known stage order as a share of the whole pass
# (the tool's own stages and the engine's ``stage()`` calls all funnel through
# ``report_stage``). A stage NOT in the table — a clarification waiting on the user,
# an iteration the pipeline cannot pre-count — carries NO percentage: the
# indeterminate state, exactly the issue's rule for "an accurate percentage cannot
# be calculated". Elapsed time stays visible regardless (the progress payload keeps it).
_STAGE_PROGRESS_PCT = {
    "mesh_import_verification": 3,
    "mesh_diagnosis": 8, "mesh_preparation": 15, "feature_recognition": 30,
    "uncertainty_analysis": 35, "feature_planning": 40,
    "native_cad_construction": 60, "geometric_validation": 80,
    "exact_refinement": 85, "localized_analysis": 88,
    "finalization": 95, "final_result": 100,
}
_ACTIVE_RECON_LOCK = threading.Lock()
_ACTIVE_RECON_KEYS: set[tuple[str, str, str]] = set()


def _active_reconstruction(fn):
    """Reject concurrent duplicate work on the same open source object and operation."""
    @functools.wraps(fn)
    def wrapped(doc_name, object=None, mode="parametric", *args, **kwargs):  # noqa: A002
        ctx = current_context()
        prior_run = getattr(ctx, "state", {}).get("reconstruction_run")
        key = (str(doc_name or ""), str(object or ""), str(mode or "parametric"))
        lease = {"key": key, "lock": threading.Lock(), "complete": True,
                 "detached": False, "released": False}
        with _ACTIVE_RECON_LOCK:
            if key in _ACTIVE_RECON_KEYS:
                raise ToolError("reconstruct_mesh: this source already has an active operation")
            _ACTIVE_RECON_KEYS.add(key)
        ctx.state["_reconstruction_active_lease"] = lease
        try:
            result = fn(doc_name, object, mode, *args, **kwargs)
            trace = getattr(ctx, "state", {}).get("reconstruction_run")
            if trace is not None and trace is not prior_run:
                from .recon.run import finish

                finish(trace, status="failed" if isinstance(result, dict) and result.get("error") else "complete",
                       result=result if isinstance(result, dict) else None,
                       error=(result or {}).get("error", "") if isinstance(result, dict) else "")
            return result
        except BaseException as exc:   # noqa: BLE001 - a cancelled task closes its trace too
            trace = getattr(ctx, "state", {}).get("reconstruction_run")
            if trace is not None and trace is not prior_run:
                from .recon.run import finish

                cancelled = bool(getattr(ctx, "should_stop", lambda: False)())
                finish(trace, status="cancelled" if cancelled else "failed", error=str(exc))
            raise
        finally:
            with lease["lock"]:
                may_release = not lease["detached"] or lease["complete"]
            if may_release:
                _release_active_lease(lease)
            if ctx.state.get("_reconstruction_active_lease") is lease:
                ctx.state.pop("_reconstruction_active_lease", None)
    return wrapped


def _release_active_lease(lease):
    with lease["lock"]:
        if lease["released"]:
            return
        lease["released"] = True
    with _ACTIVE_RECON_LOCK:
        _ACTIVE_RECON_KEYS.discard(lease["key"])


def _reconstruction_gui_call(fn, op, timeout=_TIMEOUT_S, cooperative=False):
    """Keep the duplicate-run lease until a timed-out GUI callback actually returns.

    ``cooperative=True``: the callback pauses with ``cad.dispatch.breathe()`` between its
    steps, so FreeCAD's window keeps answering during the native build and the validation,
    and Stop cancels it at its next pause (the callback rolls the document back itself)."""
    lease = current_context().state.get("_reconstruction_active_lease")
    if lease is None:
        return _gui_call(fn, op, timeout, True) if cooperative else _gui_call(fn, op, timeout)
    started = threading.Event()
    with lease["lock"]:
        lease["complete"] = False
        lease["detached"] = False

    def tracked():
        started.set()
        try:
            return fn()
        finally:
            with lease["lock"]:
                lease["complete"] = True
                release = lease["detached"]
            if release:
                _release_active_lease(lease)

    result, failure = (_gui_call(tracked, op, timeout, True) if cooperative
                       else _gui_call(tracked, op, timeout))
    with lease["lock"]:
        if started.is_set() and not lease["complete"]:
            lease["detached"] = True
        elif not started.is_set():
            # Dispatch abandoned a queued operation before it could mutate a document.
            lease["complete"] = True
    return result, failure


@dataclass
class _RepairApproval:
    """One-use, in-memory human approval bound to a single repair call."""

    doc_name: str
    mesh_name: str
    mesh_digest: str
    operations: tuple[str, ...]
    specs: tuple[tuple[str, tuple[tuple[str, object], ...]], ...]
    request_digest: str
    turn_id: str
    call_id: str
    binding: str
    used: bool = False


def _request_digest(request: str) -> str:
    return hashlib.sha256(str(request).encode("utf-8")).hexdigest()


def _repair_binding(mesh_digest: str, specs: dict, request: str,
                    turn_id: str, call_id: str) -> str:
    payload = {"mesh_digest": mesh_digest, "operations": specs,
               "request": str(request), "turn_id": str(turn_id), "call_id": str(call_id)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                    default=str).encode("utf-8")).hexdigest()


def _repair_proposal(mesh):
    """The exact gated operation names and effective arguments used by meshops.repair."""
    from .recon.meshops import GATED_OPERATIONS, _predicted_spec
    from .recon.quality import estimate_sigma

    try:
        mean_edge = estimate_sigma(mesh).get("mean_edge_mm")
    except Exception:  # noqa: BLE001 - a failed estimate uses the repair engine's fallback
        mean_edge = None
    return {op: _predicted_spec(op, mean_edge) for op in GATED_OPERATIONS}


def _repair_preflight(doc_name: str, wanted: str):
    """Read the mesh identity and gated operation proposal on the GUI thread."""
    import FreeCAD as App

    from .recon import provenance

    doc = App.getDocument(doc_name) if doc_name in App.listDocuments() else None
    if doc is None:
        return {"error": f"document '{doc_name}' is not open"}
    mesh_obj, problem = _find_mesh(doc, wanted)
    if mesh_obj is None:
        return {"error": problem}
    return {"mesh_name": mesh_obj.Name,
            "mesh_digest": provenance.mesh_digest(mesh_obj.Mesh),
            "specs": _repair_proposal(mesh_obj.Mesh)}


def _consume_repair_approval(approval, doc_name, mesh_obj, request, turn_id, call_id):
    """Validate and consume an approval immediately before gated repair execution."""
    if approval is None:
        return ()
    from .recon import provenance

    if not isinstance(approval, _RepairApproval) or approval.used:
        raise ValueError("repair approval is missing, invalid, or already used")
    digest = provenance.mesh_digest(mesh_obj.Mesh)
    specs = _repair_proposal(mesh_obj.Mesh)
    operations = tuple(specs)
    packed_specs = tuple((op, tuple(sorted(spec.items()))) for op, spec in specs.items())
    if (approval.doc_name != doc_name or approval.mesh_name != mesh_obj.Name
            or approval.mesh_digest != digest or approval.operations != operations
            or approval.specs != packed_specs
            or approval.request_digest != _request_digest(request)
            or approval.turn_id != str(turn_id) or approval.call_id != str(call_id)):
        raise ValueError("repair approval is stale or does not match this mesh, request, or tool call")
    expected = _repair_binding(digest, specs, request, turn_id, call_id)
    if approval.binding != expected:
        raise ValueError("repair approval binding is invalid")
    approval.used = True
    return approval.operations


def _find_mesh(doc, wanted):
    if wanted:
        obj = doc.getObject(wanted)
        if obj is None or obj.TypeId != "Mesh::Feature":
            return None, f"'{wanted}' is not a Mesh::Feature of document '{doc.Name}'"
        return obj, ""
    for obj in doc.Objects:
        if obj.TypeId == "Mesh::Feature" and int(obj.Mesh.CountFacets) > 0:
            return obj, ""
    return None, f"document '{doc.Name}' holds no mesh; import it first (import_file)"


# ---- M5/M6: the repair recommendation and its approval inside the parametric workflow ----------

_APPROVE, _SAFE_ONLY, _CANCEL = "approve", "safe_only", "cancel"
_APPROVAL_CHOICES = (
    (_APPROVE, "Approve listed operations",
     "the listed operations run on a COPY of the mesh; each one is validated and re-diagnosed"),
    (_SAFE_ONLY, "Safe repairs only",
     "only the automatic repairs run; the operations that delete or invent surface are refused"),
    (_CANCEL, "Cancel reconstruction", "nothing is built; the mesh is left exactly as it is"))


def _gated_repair_card(repair_status: dict, mesh_name: str) -> tuple:
    """``(card, operations)`` for the gated repairs the diagnosis recommends on this mesh, or
    ``(None, ())`` when nothing needs a person's decision (healthy, or only automatic repairs)."""
    recommendation = (repair_status or {}).get("recommendation") or {}
    wanted = list(recommendation.get("needs_approval") or [])
    if not wanted:
        return None, ()
    items = {i.get("operation"): i for i in recommendation.get("items") or []}
    bits = [f"mesh '{mesh_name}'", f"{len(wanted)} repair operation(s) need your approval "
            f"(they run on a copy): " + "; ".join(
                f"{op} {items.get(op, {}).get('effect', '')}".strip() for op in wanted)]
    card = {"title": "Approve mesh repair operations?",
            "subtitle": " | ".join(bits)[:400],
            "options": [{"label": label, "description": desc, "likeliest": key == _SAFE_ONLY}
                        for key, label, desc in _APPROVAL_CHOICES],
            "allow_free_text": False}
    return card, tuple(wanted)


def _approval_answer(answer) -> str:
    """The choice behind what ``ask_user`` returned, or ``""`` when it cannot be read."""
    from .recon.askwire import structured_answer

    structured = structured_answer(answer)
    index = structured.get("index")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(_APPROVAL_CHOICES):
        return _APPROVAL_CHOICES[index][0]
    label = str(structured.get("answer") or "").strip()
    for key, text, _desc in _APPROVAL_CHOICES:
        if label == text:
            return key
    return ""


def _analysis_payload(mode, mesh_obj, doc_name, diag, survey, provenance, verification,
                      extra=None):
    """K3: the structured analysis-evidence record for one mesh (diagnostics digest +
    quality/tolerances + survey digest + the four-category provenance ledger). The mesh
    digest lets any later reader detect STALE evidence: if the mesh's digest differs from
    the file's, the file describes a different geometric state. G5 adds the scan-quality
    digest (readiness verdict + loop/spike/doubled-surface evidence) when the caller
    passes one in ``extra['scan_quality']``."""
    from .recon import provenance as _prov

    regions = (survey or {}).get("regions") or []
    extra = dict(extra or {})
    scan_quality = extra.pop("scan_quality", None)
    return {
        "schema": 1, "mode": mode, "mesh": mesh_obj.Name, "document": doc_name,
        "source_sha256": getattr(mesh_obj, "OscarImportSha256", None),
        "mesh_digest": _prov.mesh_digest(mesh_obj.Mesh),
        "facets": int(mesh_obj.Mesh.CountFacets), "points": int(mesh_obj.Mesh.CountPoints),
        "diagnostics": {k: diag.get(k) for k in (
            "closed", "non_manifold", "self_intersections", "inconsistent_normals",
            "components", "boundary_edges", "boundary_loops", "open_chains",
            "self_intersection_pairs_count", "size_mm", "area_mm2", "warnings")}
        if diag else None,
        "quality": (survey or {}).get("quality"),
        "classification": (survey or {}).get("classification"),
        "coverage": (survey or {}).get("coverage"),
        "holes": (survey or {}).get("holes", []),
        "region_digest": {
            "count": len(regions),
            "by_type": {t: sum(1 for r in regions if r["type"] == t)
                        for t in {r["type"] for r in regions}},
            "evidence": {e: sum(1 for r in regions if r.get("evidence") == e)
                         for e in {r.get("evidence") for r in regions if r.get("evidence")}},
            "sample": [{k: r[k] for k in ("type", "area_mm2", "rms_mm", "evidence")
                        if k in r} for r in regions[:50]]},
        "provenance": provenance,
        "provenance_verification": verification,
        "scan_quality": _scan_quality_digest(scan_quality),
        "extra": extra,
    }


def _plan_digest(plan):
    """V-4: the per-feature/per-parameter digest of a reconstruction plan for the
    accuracy report (values with their evidence wording; snaps live in the log)."""
    if not plan:
        return None
    params = {}
    for name, spec in (plan.get("parameters") or {}).items():
        value = spec.get("value") if isinstance(spec, dict) else None
        source = spec.get("source") if isinstance(spec, dict) else None
        params[name] = {"value": value,
                        "source": str((source or {}).get("ref", ""))[:140]}
    return {"id": plan.get("id"),
            "features": [{"id": f.get("id"), "op": f.get("op")}
                         for f in (plan.get("features") or [])[:60]],
            "parameters": params}


def _scan_quality_digest(sq):
    """G5: the persisted scan-quality evidence (readiness + classified loops capped at 20
    with the full count + spikes/doubled surfaces + plausibility)."""
    if not sq:
        return None
    comp, integ = sq.get("completeness") or {}, sq.get("integrity") or {}
    loops = comp.get("loops") or []
    return {
        "readiness": sq.get("readiness"),
        "boundary_loops": comp.get("boundary_loops"),
        "open_chains": comp.get("open_chains"),
        "loops": [{k: l.get(k) for k in ("kind", "detail", "n_edges", "spanned_area_mm2",
                                         "area_share", "radius_mm", "rim_alignment",
                                         "through")}
                  for l in loops[:20]] + ([f"+{len(loops) - 20} more (count complete)"]
                                         if len(loops) > 20 else []),
        "spikes": integ.get("spikes"),
        "doubled_surfaces": integ.get("doubled_surfaces"),
        "plausibility": sq.get("plausibility"),
    }


def _units_lines(report, user_unit=None):
    """K4: plain-language unit status; a suspected mm/inch issue asks the user to confirm."""
    if not report:
        return []
    out = [f"UNITS: {report['status']} · source unit "
           f"{report.get('source_unit', 'unknown')} · dims "
           f"{report['dims_source']} source = {report.get('dims_mm')} mm = "
           f"{report.get('dims_inch')} in"]
    if report.get("source_unit_note"):
        out.append(f"  source note: {report['source_unit_note']}")
    if user_unit:
        out.append(f"  user confirmed: {user_unit}")
    if report["status"] in ("POSSIBLE_MM_INCH_MISMATCH", "SCALE_AMBIGUOUS") and not user_unit:
        out.append("  The dimensions may indicate a unit-interpretation issue. I cannot "
                   "confirm the original units from this file alone — please confirm the "
                   "intended units (confirm_units='mm', 'cm', or 'inch') before relying on any "
                   "reconstruction of it.")
    for w in report.get("warnings", [])[:2]:
        out.append(f"  note: {w}")
    return out


def _mesh_flow(mode, mesh_obj, result, authorized: "tuple | list" = ()) -> dict:
    """W-1: the structured facts of one reconstruct_mesh call for the flow Ledger
    (``ctx.state["extra"]["mesh_flow"]`` → ``Ledger._on_mesh_recon``). Facts only — a step
    completes on what is RECORDED here, never on the call having happened.

    Geometry identity (W-1 final fix): ``input_digest`` = the working mesh this call
    operated on; ``output_digest`` = the post-repair/post-conversion working copy when the
    call produced one (the K3 ``provenance.mesh_digest`` — reused, not reinvented). M5-M7
    evidence is bound to these, so a changed working mesh can never read as the geometry
    the recorded repair facts were about."""
    from .recon import provenance as _prov
    from .recon.meshops import GATED_OPERATIONS

    units = result.get("units") or {}
    rep = result.get("repair") or {}
    verdicts: dict = {}
    for v in rep.get("validation") or []:
        verdicts[v.get("verdict")] = verdicts.get(v.get("verdict"), 0) + 1
    # G6: an authorized operation the fill policy SKIPPED did not execute — it must not
    # read as "authorized and ran" in the Ledger evidence
    ops = {a.get("operation") for a in rep.get("actions") or []
           if a.get("verdict") != "SKIPPED"}
    gated_ran = sorted(ops & set(GATED_OPERATIONS))
    build = result.get("build") or {}
    source_digest = _prov.mesh_digest(mesh_obj.Mesh)
    conv = result.get("unit_conversion")
    base_digest = result.get("base_digest")   # the mm mesh repair actually operated on
    input_digest = base_digest or source_digest
    input_unit = "mm" if base_digest else ("mm" if conv else "unknown")
    input_mm = input_digest if input_unit == "mm" else None
    output_digest = ((rep.get("provenance") or {}).get("mesh_digest")
                     or (result.get("provenance") or {}).get("mesh_digest"))
    if not output_digest and mode in ("parametric", "modify") and result.get("supported"):
        output_digest = input_digest       # no repair/conversion: the work copy is the input
    # the working pipeline (repair/conversion) is always in mm; repair MODE on a
    # unit-unknown source keeps the source representation for its output
    output_unit = input_unit if mode == "repair" else "mm"
    output_mm = output_digest if output_unit == "mm" else None
    executed = sorted(({"op": a.get("operation"), "params": dict(a.get("spec") or {})}
                       for a in rep.get("actions") or [] if a.get("operation") in set(gated_ran)),
                      key=lambda s: s["op"])
    payload = {
        "mode": mode,
        "sha256": getattr(mesh_obj, "OscarImportSha256", None),
        "facets": int(mesh_obj.Mesh.CountFacets),
        "source_digest": source_digest,
        "input_digest": input_digest,
        "input_unit": input_unit,
        "input_mm": input_mm,
        "converted": bool(conv),
        "output_digest": output_digest,
        "output_unit": output_unit,
        "output_mm": output_mm,
        "authorized_ops": executed,
        "diag": bool(result.get("diag") or result.get("diagnostics") or rep.get("after")),
        "units": units.get("status"),
        "units_unconfirmed": units.get("status") in ("POSSIBLE_MM_INCH_MISMATCH",
                                                     "SCALE_AMBIGUOUS")
                             and not result.get("user_unit"),
        "quality": bool((result.get("survey") or {}).get("quality")),
        "repair_verdicts": verdicts or None,
        "gated_needed": bool(rep.get("refused")) or bool(gated_ran),
        "authorized": bool(gated_ran),
        "solid_created": mode == "solid" and bool(result.get("created")),
        "survey": bool(result.get("survey")),
        "plan": bool(result.get("plan")),
        "deviation": bool(result.get("deviation")),
        "outcome": result.get("outcome"),
    }
    if result.get("supported") and build:
        payload["build_success"] = bool(build.get("success"))
        payload["build_error"] = str(build.get("error") or "")[:160]
    return payload


def tools_ask_surface_live() -> bool:
    """A live decision-card surface AND a bound conversation (the panel mounts mid-session)."""
    from . import tools_ask
    from .tools import current_context

    ctx = current_context()
    return (tools_ask.surface is not None
            and bool(str(getattr(ctx, "conversation_id", "") or "")))


def _askuser_store(root, ctx):
    from .recon.approve import AnswerStore

    return AnswerStore(os.path.join(root, "analysis"),
                       str(getattr(getattr(ctx, "project", None), "name", "") or "oscar"))


def _clarification_store(ctx):
    """The durable store of this chat's confirmed clarification decisions (11.5): the project's own
    analysis folder, like the units answers — one chat's decisions are never read for another chat's.
    ``None`` without a project: then a decision lives in its run only."""
    root = str(getattr(getattr(ctx, "project", None), "root", "") or "")
    if not root:
        return None
    from .recon.uncertainty import DecisionStore

    try:
        return DecisionStore.for_project(
            root, str(getattr(getattr(ctx, "project", None), "name", "") or "oscar"))
    except Exception:  # noqa: BLE001 - persistence is an enhancement, never a blocker
        return None


def _classification_probe(doc_name, wanted, survey=None):
    """Read a classification from a supplied survey, or fall back to a GUI-thread probe."""
    if isinstance(survey, dict):
        return survey.get("classification")
    import FreeCAD as App

    from .recon import recognize

    doc = App.getDocument(doc_name) if doc_name in App.listDocuments() else None
    if doc is None:
        return None
    mesh_obj, _problem = _find_mesh(doc, wanted)
    if mesh_obj is None:
        return None
    return recognize.survey(mesh_obj.Mesh).get("classification")


def _mesh_worker_snapshot(doc_name, wanted):
    """Copy mesh data and identity on the GUI thread; the worker receives no document object."""
    import FreeCAD as App

    doc = App.getDocument(doc_name) if doc_name in App.listDocuments() else None
    if doc is None:
        return None
    mesh_obj, problem = _find_mesh(doc, wanted)
    if mesh_obj is None:
        return {"error": problem}
    mesh = mesh_obj.Mesh.copy()
    return {"mesh": mesh, "name": str(mesh_obj.Name),
            "source_path": str(getattr(mesh_obj, "OscarImportPath", "") or "") or None,
            "user_unit": str(getattr(mesh_obj, "OscarSourceUnit", "") or "") or None}


def _units_gate_report(doc_name, wanted):
    """(read-only, GUI thread) the units report when it is gate-ambiguous AND no durable
    user decision exists, else None — the §16 units ask is needed only then."""
    import FreeCAD as App

    from .recon import units as _units

    doc = App.getDocument(doc_name) if doc_name in App.listDocuments() else None
    if doc is None:
        return None
    mesh_obj, _problem = _find_mesh(doc, wanted)
    if mesh_obj is None:
        return None
    report = _units.analyse_units(mesh_obj.Mesh,
                                  source_path=getattr(mesh_obj, "OscarImportPath", None),
                                  user_unit=getattr(mesh_obj, "OscarSourceUnit", None) or None)
    return report if report.get("status") in _units.GATE_STATUSES else None


def _task(doc_name, mode, wanted, warn_mm, confirm_units=None,
          plan_override=None, repair_decision="", repair_approval=None,
          request="", turn_id="", call_id="", prefer_class=None,
          progress=None, should_stop=None, prepared=None, worker_result=None,
          pause=None, gated_authorized=()):
    """The document half of ``reconstruct_mesh`` — it runs on the GUI thread.

    ``prepared`` is the worker's complete analysis of a detached copy of this very mesh
    (``recon.reconstruct(carry=...)``): with it the parametric build starts at the native
    features instead of diagnosing and recognising the mesh again here. ``worker_result``
    is that analysis's own result when it already ended without a buildable plan (an
    honest refusal, an unsupported class, or the ``plan`` mode preview): it is returned
    as it is. ``pause`` is the cooperative task's ``cad.dispatch.breathe``."""
    import FreeCAD as App

    from .recon import meshops, reconstruct, units

    doc = App.getDocument(doc_name) if doc_name in App.listDocuments() else None
    if doc is None:
        return {"error": f"document '{doc_name}' is not open"}
    mesh_obj, problem = _find_mesh(doc, wanted)
    if mesh_obj is None:
        return {"error": problem}
    authorized = ()
    if mode == "repair":
        if repair_decision not in ("approved", "safe_only"):
            return {"error": "repair requires a fresh decision from the user approval dialog"}
        if repair_decision == "approved":
            try:
                authorized = _consume_repair_approval(
                    repair_approval, doc_name, mesh_obj, request, turn_id, call_id)
            except ValueError as exc:
                return {"error": str(exc)}
        elif repair_approval is not None:
            return {"error": "safe-only repair cannot carry gated-operation approval"}
    if confirm_units in ("mm", "cm", "inch"):
        # durable user decision, travels with the document (K4-E)
        if "OscarSourceUnit" not in mesh_obj.PropertiesList:
            mesh_obj.addProperty("App::PropertyString", "OscarSourceUnit", "Oscar",
                                 "user-confirmed source unit of this mesh")
        mesh_obj.OscarSourceUnit = confirm_units
    user_unit = confirm_units or getattr(mesh_obj, "OscarSourceUnit", None) or None
    mesh = mesh_obj.Mesh
    before = list(doc.Objects)        # the rollback compares identity, not names (see builder._newer)
    doc.openTransaction("Oscar: reconstruct_mesh")
    try:
        if mode == "analyse":
            diag = meshops.diagnose(mesh)
            survey = reconstruct.recognize.survey(mesh, diag)
            units_report = units.analyse_units(
                mesh, source_path=getattr(mesh_obj, "OscarImportPath", None),
                user_unit=user_unit)
            from .recon import datums as _datums
            from .recon import quality as _quality

            try:
                scan_quality = _quality.scan_quality(
                    mesh, units_status=units_report.get("status"))
            except Exception:  # noqa: BLE001 - the report must never fail the analysis
                scan_quality = None
            datum_proposal = None
            try:
                datum_proposal = _datums.propose_datums(mesh, survey)
            except Exception:  # noqa: BLE001 - a proposal must never fail the analysis
                datum_proposal = None
            doc.abortTransaction()          # analysis changes nothing
            return {"mode": mode, "diag": diag, "survey": survey, "mesh": mesh_obj.Name,
                    "recommendation": meshops.recommend(diag),
                    "mesh_flow": _mesh_flow(mode, mesh_obj,
                                            {"diag": diag, "survey": survey,
                                             "units": units_report,
                                             "user_unit": user_unit}),
                    "units": units_report, "user_unit": user_unit,
                    "scan_quality": scan_quality, "datum_proposal": datum_proposal,
                    "analysis_payload": _analysis_payload(
                        mode, mesh_obj, doc_name, diag, survey, None, None,
                        extra={"units": units_report, "user_unit": user_unit,
                               "scan_quality": scan_quality})}
        if mode == "plan":
            # P2.3: the plan WITHOUT the build — the agent reads it, amends it,
            # and passes it back as plan_override (or lets the engine build)
            result = (dict(worker_result) if isinstance(worker_result, dict) else
                      reconstruct.reconstruct(doc, mesh, warn_mm=warn_mm,
                                             user_unit=user_unit,
                                             authorized=authorized, preview=True,
                                             progress=progress, should_stop=should_stop,
                                             pause=pause,
                                             source_path=getattr(mesh_obj, "OscarImportPath", None)))
            doc.abortTransaction()              # a preview changes nothing
            result["mode"] = mode
            result["mesh"] = mesh_obj.Name
            result["user_unit"] = user_unit
            result["mesh_flow"] = _mesh_flow(mode, mesh_obj, result, authorized)
            result["analysis_payload"] = _analysis_payload(
                mode, mesh_obj, doc_name, result.get("diagnostics"),
                result.get("survey"), None, None,
                extra={"preview": True, "plan": _plan_digest(result.get("plan")),
                       "units": result.get("units"), "user_unit": user_unit,
                       "scan_quality": result.get("scan_quality")})
            return result
        if mode == "repair":
            result = meshops.repair(mesh, authorized=authorized, pause=pause)
            fixed = doc.addObject("Mesh::Feature", f"{mesh_obj.Name}_repaired")
            fixed.Mesh = result["mesh"]
            fixed.Label = f"{mesh_obj.Name} repaired"
            if result.get("synthetic"):
                # durable provenance: mesh segments do NOT survive save/reopen (verified),
                # so the synthetic-region record travels as an object property
                if "OscarSyntheticRegions" not in fixed.PropertiesList:
                    fixed.addProperty("App::PropertyString", "OscarSyntheticRegions", "Oscar",
                                      "repair-created geometry (NOT measured scan evidence)")
                fixed.OscarSyntheticRegions = json.dumps(
                    [{"operation": s["operation"], "facet_count": s["count"]} for s in
                     result["synthetic"]], separators=(",", ":"))
            from .recon import provenance as _prov

            if "OscarProvenance" not in fixed.PropertiesList:
                fixed.addProperty("App::PropertyString", "OscarProvenance", "Oscar",
                                  "four-category provenance digest (K3)")
            fixed.OscarProvenance = json.dumps(
                _prov.digest_for_property(result.get("provenance") or {},
                                          result.get("provenance_verification") or {}),
                separators=(",", ":"), default=str)
            doc.recompute()
            doc.commitTransaction()
            return {"mode": mode, "repair": result, "mesh": mesh_obj.Name,
                    "created": fixed.Name,
                    "mesh_flow": _mesh_flow(mode, mesh_obj, result, authorized),
                    "analysis_payload": _analysis_payload(
                        mode, mesh_obj, doc_name, result["after"], None,
                        result.get("provenance"), result.get("provenance_verification"),
                        extra={"created": fixed.Name,
                               "validation": [{k: v[k] for k in ("operation", "verdict")}
                                              for v in result.get("validation", [])],
                               "missing_regions": [
                                   {k: l.get(k) for k in ("kind", "detail", "n_edges",
                                                          "perimeter_mm",
                                                          "spanned_area_mm2",
                                                          "centroid_mm")}
                                   for l in (result.get("missing_regions") or [])[:10]]})}
        if mode == "solid":
            from .cad.imported import solid_from_mesh

            shape, why = solid_from_mesh(mesh)
            if shape is None:
                doc.abortTransaction()
                return {"error": f"the mesh cannot become a solid: {why}"}
            obj = doc.addObject("Part::Feature", f"{mesh_obj.Name}_solid")
            obj.Shape = shape
            obj.Label = f"{mesh_obj.Name} solid (non-parametric)"
            doc.recompute()
            doc.commitTransaction()
            return {"mode": mode, "mesh": mesh_obj.Name, "created": obj.Name,
                    "facets": int(mesh.CountFacets),
                    "mesh_flow": _mesh_flow(mode, mesh_obj,
                                            {"created": obj.Name,
                                             "diag": meshops.diagnose(mesh),
                                             "survey": None})}
        # The worker already ran the document-free analysis (units, diagnosis, repair of a
        # copy, recognition, scan quality, the plan) against a detached copy of this mesh.
        # With that state the GUI thread builds and validates only; the engine's own plan
        # stays the engine's (its metadata and its bounded correction round are intact) and
        # an explicit agent amendment is the plan inside that state. Without it (a direct
        # call, or a mesh that changed since the snapshot) the analysis runs here as before.
        if (prepared is None and isinstance(worker_result, dict)
                and not worker_result.get("supported")):
            result = dict(worker_result)        # the honest refusal / unsupported report
        else:
            result = reconstruct.reconstruct(doc, mesh, warn_mm=warn_mm, user_unit=user_unit,
                                            prefer_class=prefer_class,
                                            authorized=tuple(gated_authorized or ()),
                                            plan_override=plan_override,
                                            progress=progress, should_stop=should_stop,
                                            prepared=prepared, pause=pause,
                                            source_path=getattr(mesh_obj, "OscarImportPath", None))
        if pause is not None:
            pause()          # a cancellation that arrives here still rolls everything back
        if result.get("build", {}).get("success") or not result.get("supported"):
            doc.commitTransaction()
        else:
            doc.commitTransaction()     # the builder already rolled its own features back
        result["mesh"] = mesh_obj.Name
        result["user_unit"] = user_unit
        result["mesh_flow"] = _mesh_flow(mode, mesh_obj, result, gated_authorized)
        result["analysis_payload"] = _analysis_payload(
            mode, mesh_obj, doc_name, result.get("diagnostics"),
            result.get("survey"),
            result.get("provenance") or (result.get("repair") or {}).get("provenance"),
            result.get("provenance_verification")
            or (result.get("repair") or {}).get("provenance_verification"),
            extra={"outcome": result.get("outcome"), "supported": result.get("supported"),
                   "blocked": result.get("blocked"),
                   "units": result.get("units"), "user_unit": user_unit,
                   "unit_conversion": result.get("unit_conversion"),
                   "scan_quality": result.get("scan_quality"),
                   "measured_mask": result.get("measured_mask"),
                   "nominal_snaps": result.get("nominal_snaps") or [],
                   "residual_clusters": (result.get("residual_analysis") or {}).get("clusters") or [],
                   "plan": _plan_digest(result.get("plan")),
                   "missing_regions": len(result.get("missing_regions") or
                                          ((result.get("repair") or {}).get(
                                              "missing_regions") or [])),
                   "synthetic_dimension_flags": result.get("meta", {}).get(
                       "synthetic_dimension_flags")})
        return result
    except BaseException as exc:
        # BaseException: a Stop at a stage boundary (InterruptedError) or a cooperative task cancelled
        # at a pause (cad.dispatch.TaskCancelled) must leave no half-built tree behind. The outer abort
        # does not undo the builder's committed per-feature transactions (verified on 1.1.4), so the
        # plan's own objects are removed explicitly; any other exception keeps the historic behaviour.
        from .cad.dispatch import TaskCancelled
        from .plan import builder as _builder

        if doc_name not in App.listDocuments():
            # The window stays responsive between the slices, so the user may close the document while
            # the task runs: nothing is left to abort or remove and the wrapper must not be touched.
            # FreeCAD raises ReferenceError on the next access of a closed document; it becomes the
            # readable reason (a cancellation, so no recovery path carries on building).
            if isinstance(exc, TaskCancelled):
                raise
            raise TaskCancelled("the document was closed during the reconstruction") from exc
        if isinstance(exc, ReferenceError):
            # the document is open but an object of it (the mesh) was deleted while the task ran
            raise RuntimeError(f"an object of document '{doc_name}' was deleted while the "
                               "reconstruction ran (the mesh was removed); the reconstruction "
                               "was stopped") from exc
        doc.abortTransaction()
        if isinstance(exc, (InterruptedError, TaskCancelled)):
            _builder.remove_created_tree(doc, before)
        raise


def _fmt_list(items, limit=8):
    return ", ".join(str(i) for i in items[:limit]) + ("…" if len(items) > limit else "")


def _provenance_line(ledger, verification, facet_count, survey=None):
    """H6: plain-language provenance summary. Counts are COMPLETE (ledger.counts); the scope
    wording never implies full verification when only a subset was checked."""
    if not ledger or not (ledger.get("operations")):
        return "PROVENANCE: all original — no repair was applied to this mesh"
    counts = ledger.get("counts") or {}
    synthetic = counts.get("synthetic", len(ledger.get("synthetic") or []))
    modified = counts.get("modified", len(ledger.get("modified") or []))
    removed = counts.get("removed", len(ledger.get("removed") or []))
    uncertain = counts.get("uncertain", 0)
    original = max(0, (facet_count or 0) - synthetic - modified)
    verdict = (verification or {}).get("verdict", "UNKNOWN")
    scope = (verification or {}).get("scope") or ""
    line = (f"PROVENANCE: {verdict} · {original} original · {modified} modified · "
            f"{synthetic} synthetic · {removed} removed facet(s)")
    if scope == "partial":
        line += " · PARTIAL check (key lists were truncated)"
    if uncertain:
        line += f" · {uncertain} low-confidence region match(es)"
    reasons = (verification or {}).get("reasons") or []
    if verdict != "VERIFIED":
        line += " — some repaired regions could not be matched confidently to the scan"
        if reasons:
            line += " (" + "; ".join(reasons[:2]) + ")"
    return line


def _scan_quality_lines(sq) -> list:
    """G5: the human-readable SCAN QUALITY block (verdict first, evidence after)."""
    if not sq:
        return []
    r = sq.get("readiness") or {}
    comp, integ = sq.get("completeness") or {}, sq.get("integrity") or {}
    pl = sq.get("plausibility") or {}
    parts = []
    loops = comp.get("loops") or []
    if loops:
        kinds = {}
        for l in loops:
            kinds[l.get("kind", "?")] = kinds.get(l.get("kind", "?"), 0) + 1
        parts.append("%d boundary loop(s): %s" % (comp.get("boundary_loops", len(loops)),
                                                  ", ".join(f"{v}×{k}"
                                                            for k, v in sorted(kinds.items()))))
    paired = sum(1 for l in loops if l.get("through"))
    if paired:
        parts.append(f"{paired // 2} through-paired opening(s)")
    if integ.get("spikes", {}).get("count"):
        parts.append(f"{integ['spikes']['count']} spike(s)")
    ds = integ.get("doubled_surfaces") or []
    if ds:
        parts.append(f"{len(ds)} doubled-surface region(s) (first offset "
                     f"{ds[0]['offset_mm']} mm)")
    if pl.get("scale_status"):
        parts.append(f"scale {pl['scale_status']}")
    if pl.get("min_detectable_hole_radius_mm") is not None:
        parts.append(f"holes below r={pl['min_detectable_hole_radius_mm']} mm are below "
                     "scan resolution")
    out = ["SCAN QUALITY: %s%s" % (str(r.get("verdict", "unknown")).upper(),
                                   " · " + " · ".join(parts) if parts else "")]
    for reason in (r.get("reasons") or [])[:3]:
        out.append(f"  DEGRADED: {reason}")
    for note in (r.get("notes") or [])[:3]:
        out.append(f"  note: {note}")
    return out


def _mismatch_kinds(result) -> list[str]:
    """The KINDS of mismatch the evidence shows, one line each (a diagnosis of what is wrong where:
    it never changes the outcome, which the raw deviation rows decide). Every line comes from a
    measurement already in the result — nothing here re-measures or guesses."""
    meta = result.get("meta") or {}
    out = []

    def _hausdorff(rows):
        return next((r["value"] for r in rows or [] if r.get("id") == "hausdorff"), None)

    reg = result.get("registration") or {}
    raw_h, aligned_h = _hausdorff(result.get("deviation")), _hausdorff(result.get("deviation_aligned"))
    if (raw_h is not None and aligned_h is not None and reg.get("valid") and not reg.get("ambiguous")
            and aligned_h < 0.5 * raw_h):
        out.append(f"alignment mismatch — a rigid re-alignment would lower the Hausdorff from "
                   f"{raw_h:.2f} to {aligned_h:.2f} mm: the model sits offset or rotated against "
                   "the scan's frame")
    if meta.get("units_unconfirmed"):
        out.append(f"scale (unit) mismatch not excluded: {meta['units_unconfirmed']}")
    clusters = (result.get("residual_analysis") or {}).get("clusters") or []
    for kind, words in (("missing", "missing material — the scan has surface the model lacks"),
                        ("excess", "excess material — the model has surface the scan does not")):
        count = sum(1 for c in clusters if c.get("kind") == kind)
        if count:
            out.append(f"{words} ({count} cluster(s))")
    for note in (meta.get("reconciliation") or {}).get("unexplained") or []:
        out.append(f"missing feature: {note}")
    unrecognized = float((meta.get("coverage_vector") or {}).get("unrecognized") or 0.0)
    if unrecognized > 0:
        out.append(f"unsupported surface: {unrecognized:.0%} of the scan area is not represented "
                   "by a native feature")
    mask = result.get("measured_mask") or {}
    if mask.get("regions"):
        out.append(f"insufficient coverage: {mask['regions']} missing region(s) were excluded from "
                   "the comparison")
    if meta.get("scan_degraded"):
        out.append("mesh damage: " + "; ".join(str(r) for r in meta["scan_degraded"][:2]))
    return out


# ---- honest outcomes (M11): SUCCESS / PARTIAL / FAILURE from what was measured, never from a call
# having returned; the eight-point failure report; the review list (M13); the checkpoint (M8)

_OUTCOME_CAPS = ("units_unconfirmed", "scan_degraded", "extra_geometry", "partial_evidence_outcome_cap",
                 "synthetic_dimension_flags", "provenance_uncertain", "completeness_cap",
                 "bevels_dropped", "dressings_dropped", "reopen_unverified")
_CAP_TEXT = {
    "units_unconfirmed": "the source unit is unconfirmed ({value}): the model's scale is an assumption",
    "scan_degraded": "the scan quality is degraded: {first}",
    "extra_geometry": "{value}",
    "partial_evidence_outcome_cap": "built from the measured regions only; the missing regions are "
                                    "excluded from the deviation rows",
    "synthetic_dimension_flags": "{value} hole dimension(s) rest on synthetic (filled) surface",
    "provenance_uncertain": "the provenance of the repaired copy could not be fully verified",
    "completeness_cap": "{value}",
    "bevels_dropped": "inclined wall(s) {ids} did not build and were dropped from the plan",
    "dressings_dropped": "dressing(s) {ids} did not build and were dropped from the plan",
    "reopen_unverified": "the save/reopen round trip did not verify the model: {value}",
}


def _cap_text(key: str, meta: dict) -> str:
    value = meta.get(key)
    text = _CAP_TEXT.get(key, key)
    try:
        if key == "scan_degraded":
            return text.format(first=(value or [""])[0] if isinstance(value, list) else value)
        if key in ("bevels_dropped", "dressings_dropped"):
            return text.format(ids=", ".join(str(i) for i in (value or {}).get("features", [])))
        return text.format(value=value)
    except Exception:  # noqa: BLE001
        return f"{key}: {value}"


def _row_value(result: dict, row_id: str, field: str = "value"):
    return next((r.get(field) for r in result.get("deviation") or [] if r.get("id") == row_id), None)


def _outcome_status(result: dict) -> dict:
    """``{"status": SUCCESS | PARTIAL | FAILURE, "reasons": [{"code", "detail"}], "caps": [...]}``.
    Judged from the evidence in ``result``: a built body that does not verify is PARTIAL, never
    SUCCESS; a refused route, a blocked mesh and a failed build are FAILURE."""
    if result.get("error"):
        return {"status": "FAILURE", "reasons": [{"code": "tool_error",
                                                  "detail": str(result["error"])[:300]}], "caps": []}
    mode = result.get("mode", "parametric")
    if mode == "analyse" or result.get("preview"):
        return {"status": "SUCCESS", "reasons": [{"code": "nothing_built",
                                                  "detail": "the analysis (or plan preview) is the "
                                                            "requested result; nothing was created"}],
                "caps": []}
    if mode == "solid":
        return {"status": "SUCCESS", "reasons": [{"code": "non_parametric",
                                                  "detail": "a faceted solid, not parametric CAD"}],
                "caps": []}
    if mode == "repair":
        rep = result.get("repair") or {}
        reasons = [{"code": "repair_verified" if rep.get("success") else "repair_incomplete",
                    "detail": "; ".join(rep.get("success_reasons") or [])[:300]}]
        after = rep.get("recommendation_after") or {}
        if after.get("items") or after.get("manual"):
            reasons.append({"code": "defects_remain",
                            "detail": "; ".join(i["reason"] for i in after.get("items") or [])[:200]
                                      + ("; " + "; ".join(after["manual"]) if after.get("manual") else "")})
        return {"status": "SUCCESS" if rep.get("success") and not after.get("items") else "PARTIAL",
                "reasons": reasons, "caps": []}
    if not result.get("supported"):
        return {"status": "FAILURE",
                "reasons": [{"code": str(result.get("blocked") or "route_not_implemented"),
                             "detail": str(result.get("note") or "")[:300]}], "caps": []}
    build = result.get("build") or {}
    if not build.get("success"):
        feature = build.get("feature_id")
        return {"status": "FAILURE",
                "reasons": [{"code": "build_failed",
                             "detail": (str(build.get("error") or "the native build did not complete")[:300]
                                        + (f" (at feature '{feature}')" if feature else "")),
                             "feature": feature}], "caps": []}
    meta = result.get("meta") or {}
    caps = [k for k in _OUTCOME_CAPS if k in meta]
    reasons = []
    if result.get("outcome") == "reconstruction_unverified":
        reasons.append({"code": "deviation_beyond_gate",
                        "detail": f"hausdorff {_row_value(result, 'hausdorff')} mm against the warn "
                                  f"threshold {_row_value(result, 'hausdorff', 'limit')} mm"})
    reasons.extend({"code": k, "detail": _cap_text(k, meta)} for k in caps)
    if result.get("outcome") == "verified_parametric" and not caps:
        reasons.insert(0, {"code": "verified", "detail": "every measured sample of the scan lies "
                                                        "within the warn threshold of the native model"})
        return {"status": "SUCCESS", "reasons": reasons, "caps": []}
    return {"status": "PARTIAL", "reasons": reasons, "caps": caps}


def _reopen_after_reconstruction(ctx, doc_name: str, result: dict) -> dict:
    """W2: run the existing save/reopen verification (``tools_verify._reopen_probe``) on the
    reconstruction document and apply the outcome semantics. The probe saves a COPY (the
    user's document is never closed) and cleans up its temp file and reopened document in
    ``finally``; this wrapper restores the active document afterwards. Outcomes:
    ``ok`` → the deviation-based outcome stands; ``failed`` or ``inconclusive`` → the outcome
    caps at ``partially_verified_parametric`` with the ``reopen_unverified`` meta cap (the
    deviation evidence is untouched and separately represented); ``skipped`` (explicit
    opt-out) → reported, outcome untouched."""
    import FreeCAD as App
    from . import tools_verify

    active = App.ActiveDocument.Name if App.ActiveDocument is not None else None
    try:
        reopen = tools_verify._reopen_probe(ctx, doc_name)
    finally:
        if active is not None and active in App.listDocuments():
            try:
                App.setActiveDocument(active)
            except Exception:  # noqa: BLE001 - restoring the view is cosmetic
                pass
    if not isinstance(reopen, dict):
        reopen = {"checked": False, "note": "the reopen probe returned no result"}
    try:
        from .turnlog import log_event as _log

        # W3: the W2 round trip is a first-class stage event (ok / skipped / the reason);
        # W6: its per-phase durations ride along (absent — never zero — when the probe did
        # not complete, e.g. cancelled or opt-out)
        timings = reopen.get("timings") or {}
        _log("recon_stage", stage="reopen_verification",
             ok=bool(reopen.get("ok")), skipped=bool(reopen.get("skipped")),
             note=str(reopen.get("note") or "")[:160] or None,
             seconds=(round(sum(float(v) for v in timings.values()), 3) if timings else None),
             **{k: v for k, v in timings.items() if isinstance(v, (int, float))})
    except Exception:  # noqa: BLE001 - observability must never fail the result
        pass
    if reopen.get("skipped"):
        return reopen
    if reopen.get("checked") and reopen.get("ok"):
        return reopen
    # failed (checked, not ok) or inconclusive (not checked, not skipped): never verified
    reason = str(reopen.get("note") or "the save/reopen round trip failed")[:300]
    if not reopen.get("checked"):
        reason = f"inconclusive: {reason}"
    result["outcome"] = "partially_verified_parametric"
    result.setdefault("meta", {})["reopen_unverified"] = reason
    return reopen


def _failure_report(result: dict, status: dict) -> dict:
    """The eight points a person needs when a reconstruction did not succeed (M11)."""
    meta = result.get("meta") or {}
    diag = result.get("diagnostics") or (result.get("repair") or {}).get("after") or {}
    build = result.get("build") or {}
    codes = [r["code"] for r in status.get("reasons") or []]
    if "mesh_not_closed" in codes:
        stage = "mesh preparation (the scan is not a closed surface)"
    elif "build_failed" in codes:
        stage = "native CAD construction (the plan did not build)"
    elif "deviation_beyond_gate" in codes:
        stage = "geometric validation (the model was built but does not match the scan)"
    elif result.get("supported") is False:
        stage = "feature recognition / planning (no native route for this geometry)"
    else:
        stage = "the tool call"
    plan = result.get("plan") or {}
    attempted = (f"mode '{result.get('mode', 'parametric')}'"
                 + (f", route {meta.get('route')}" if meta.get("route") else "")
                 + (f", a plan of {len(plan.get('features') or [])} feature(s)" if plan else "")
                 + (f", {len(result.get('deviation') or [])} deviation row(s)" if result.get("deviation") else ""))
    measured = (f"{diag.get('facets', '?')} facet(s), closed={diag.get('closed')}, "
                f"non-manifold edges={diag.get('nonmanifold_edges')}, "
                f"self-intersections={diag.get('self_intersections')}, "
                f"boundary loops={diag.get('boundary_loops', 0)}, components={diag.get('components')}")
    holes = meta.get("holes")
    if holes is not None:
        measured += f"; {holes} hole(s) recognised"
    why = "; ".join(f"{r['code']}: {r.get('detail', '')}" for r in status.get("reasons") or [])[:600]
    if build.get("success"):
        exists = (f"the native tree exists in the document: body '{build.get('body')}' with "
                  f"{build.get('feature_count')} feature(s) and {build.get('parameter_count')} "
                  "parameter(s) — editable, but see the validation")
    elif build:
        exists = ("nothing half-built: the builder rolled back its own features when the build "
                  f"failed at '{build.get('feature_id')}'")
    else:
        exists = "nothing was created in the document; the mesh is exactly as it was"
    not_done = "no approximation was labelled a reconstruction"
    if build.get("success"):
        not_done += ("; the deviation rows are against the working copy, not the original scan"
                     if not (result.get("validation_reference") or {}).get("identical_to_original")
                     else "")
    elif result.get("supported") is False:
        not_done += "; no plan was synthesised and no model was built"
    else:
        not_done += "; no validation was run (there is no model to validate)"
    next_steps = []
    if "mesh_not_closed" in codes:
        next_steps.append("measure the missing regions or supply a patched mesh; a tiny flat pinhole "
                          "can be filled after your approval (answer the repair question)")
    if result.get("supported") is False and "mesh_not_closed" not in codes:
        next_steps.append("this geometry class has no native route yet: list the classes the "
                          "survey found (mode='analyse') and model the unsupported features by hand")
    if "build_failed" in codes:
        next_steps.append("read the feature named in the error; mode='plan' shows the plan without "
                          "building, and plan_override lets you amend it")
    if "deviation_beyond_gate" in codes:
        clusters = ((result.get("residual_analysis") or {}).get("clusters")) or []
        next_steps.append(f"review the {len(clusters)} residual cluster(s) in the localization block; "
                          "they name where the model and the scan disagree")
    if not next_steps:
        next_steps.append("re-run with mode='analyse' to read the diagnosis, survey and datums")
    evidence = [p for p in (result.get("analysis_file"), result.get("macro_file"),
                            result.get("checkpoint_file")) if p]
    where = ("; ".join(evidence) if evidence else
             "in this result only (no project folder is bound to this chat)")
    run_id = (result.get("clarification_run") or {}).get("run_id")
    if run_id:
        where += f"; run {run_id}"
    return {"1_stage": stage, "2_attempted": attempted, "3_measured": measured, "4_why": why,
            "5_in_the_document": exists, "6_not_done": not_done,
            "7_next_steps": " · ".join(next_steps), "8_evidence": where}


def _review_items(result: dict, status: dict) -> list:
    """M13: what a person should look at before trusting this result, most important first."""
    items = []
    meta = result.get("meta") or {}
    for reason in status.get("reasons") or []:
        if reason["code"] not in ("verified", "nothing_built", "non_parametric", "repair_verified"):
            items.append(f"{reason['code']}: {reason.get('detail', '')}")
    tilted = meta.get("unmodelled_tilted_faces")
    if tilted:
        items.append(f"{len(tilted)} inclined face(s) are reported, not modelled")
    clusters = ((result.get("residual_analysis") or {}).get("clusters")) or []
    if clusters:
        items.append(f"{len(clusters)} residual cluster(s) beyond the warn threshold (see the "
                     "localization block)")
    for assumption in (result.get("assumptions") or [])[:3]:
        items.append(f"assumption: {assumption}")
    after = ((result.get("repair") or {}).get("recommendation_after")
             or (result.get("repair_status") or {}).get("recommendation_after") or {})
    if after.get("needs_approval"):
        items.append("repair not run (needs approval): " + ", ".join(after["needs_approval"]))
    vref = result.get("validation_reference") or {}
    if vref and not vref.get("identical_to_original"):
        pre = vref.get("pre_repair_check") or {}
        items.append("the deviation rows are against the repaired copy; against the pre-repair "
                     f"mesh: hausdorff {pre.get('hausdorff', 'not measured')} mm")
    return items[:8]


def _checkpoint_record(result: dict, doc_name: str, payload: "dict | None") -> dict:
    """M8: the checkpoint of one ``reconstruct_mesh`` call — the state of the mesh before and after
    repair, bound to its digests, with the outcome and the plan digest. Built for EVERY outcome,
    including nothing to repair, a refused route and a failed build."""
    repair = result.get("repair") if isinstance(result.get("repair"), dict) else {}
    status = result.get("repair_status")
    if status is None and repair:
        status = {"executed": True, "success": repair.get("success"),
                  "recommendation": repair.get("recommendation")}
    diag = result.get("diagnostics") or result.get("diag") or repair.get("after") or {}
    build = result.get("build") or {}
    return {"schema": 1, "mesh": result.get("mesh") or (payload or {}).get("mesh") or doc_name,
            "document": doc_name, "mode": result.get("mode", "parametric"),
            "outcome_status": _outcome_status(result)["status"],
            "outcome": result.get("outcome"),
            "source_digest": (payload or {}).get("mesh_digest"),
            "source_sha256": (payload or {}).get("source_sha256"),
            "facets": (payload or {}).get("facets"),
            "repair": {"executed": bool(status.get("executed")) if status else bool(repair),
                       "reason": (status or {}).get("reason"),
                       "success": (status or {}).get("success"),
                       "recommendation": (status or {}).get("recommendation"),
                       "repair_checkpoint": repair.get("checkpoint")},
            "build": {"success": build.get("success"), "body": build.get("body"),
                      "feature_count": build.get("feature_count"),
                      "error": build.get("error")},
            "plan": _plan_digest(result.get("plan")),
            "validation_reference": result.get("validation_reference"),
            "diagnostics": {k: diag.get(k) for k in (
                "closed", "non_manifold", "nonmanifold_edges", "self_intersections",
                "self_intersection_pairs_count", "inconsistent_normals", "misoriented_facets",
                "duplicate_points", "duplicate_facets", "degenerate_facets", "components",
                "boundary_edges", "boundary_loops", "open_chains", "facets", "points") if k in diag}}


def _deliver(ctx, doc_name: str, body: "str | None") -> dict:
    """M14: STEP and STL of the built body, written through the project's own exporter (every file
    re-imported and compared, V-2). Reported as what it is: a failed file is listed, never hidden,
    and nothing is saved unasked (the FCStd is the user's own ``save_document``)."""
    out = {"files": [], "errors": [], "notes": [],
           "note": "FCStd: save the document yourself (save_document); nothing is saved unasked"}
    try:
        from .project_export import export_tips

        exported = export_tips(getattr(ctx, "project", None), doc_name,
                               objects=[body] if body else None, formats=("step", "stl"),
                               per_part=False, print_orientation=False)
        out["files"] = [{"path": f.rel, "format": f.format, "bytes": f.bytes, "sha256": f.sha256,
                         "reimport": (f.verified or {}).get("verdict")} for f in exported.files]
        out["errors"] = [str(e)[:200] for e in exported.errors][:6]
        out["notes"] = [str(n)[:200] for n in exported.notes][:4]
    except Exception as exc:  # noqa: BLE001 - delivery is reported, never raised into the result
        out["errors"].append(f"{type(exc).__name__}: {exc}"[:200])
    return out


def _render(result) -> str:
    mode = result.get("mode", "parametric")
    lines = [f"RECONSTRUCT_MESH {mode} on '{result.get('mesh', '')}'"]
    if result.get("analysis_file"):
        lines.append(f"analysis evidence: {result['analysis_file']} "
                     "(diagnostics, tolerances, survey digest, provenance ledger)")
        if result.get("macro_file"):
            lines.append(f"plan macro: {result['macro_file']} "
                         "(rerunnable .FCMacro of the same FeaturePlan)")
    if result.get("error"):
        lines.append(f"error: {result['error']}")
        return "\n".join(lines)
    if result.get("preview"):
        plan = result.get("plan") or {}
        meta = result.get("meta") or {}
        val = result.get("validation") or {}
        lines.append(f"route {meta.get('route')} · {len(plan.get('features') or [])} "
                     f"feature(s) · {len(plan.get('parameters') or {})} parameter(s)")
        for f in (plan.get("features") or [])[:24]:
            dim = f.get("length") or f.get("depth") or f.get("size")                 or f.get("diameter") or f.get("spacing") or ""
            lines.append(f"  {str(f.get('op', '')):>14} {f.get('id', '')} {dim}")
        for k in ("pads", "pockets", "holes", "patterns", "dressings",
                  "skipped_bands", "datums", "fillets", "chamfers"):
            if k in meta:
                lines.append(f"  {k}: {meta[k]}")
        if (result.get("nominal_snaps") or []):
            applied = sum(1 for s in result["nominal_snaps"] if s.get("applied"))
            lines.append(f"  nominal snapping: {applied} applied, "
                         f"{len(result['nominal_snaps']) - applied} suggested")
        if val.get("errors"):
            lines.append("VALIDATION ERRORS (fix before building):")
            lines.extend(f"  - {e}" for e in val["errors"][:8])
        elif val.get("warnings"):
            lines.extend(f"warning: {w}" for w in val["warnings"][:4])
        lines.append("RESULT CLASS: PLAN PREVIEW (nothing was created) — amend and pass "
                     "back as plan_override, or call mode='parametric' to build "
                     "Oscar's own plan")
        return "\n".join(lines)
    if mode == "analyse":
        d, s = result["diag"], result["survey"]
        lines.append(f"closed={d['closed']} non_manifold={d['non_manifold']} "
                     f"self_intersections={d['self_intersections']} "
                     f"inconsistent_normals={d['inconsistent_normals']} "
                     f"duplicates(pts/facets)={d['duplicate_points']}/{d['duplicate_facets']} "
                     f"degenerate={d['degenerate_facets']} facets={d['facets']} "
                     f"components={d['components']} size={d['size_mm']} mm")
        lines.append(f"class={s['classification']['class']} evidence={s['classification']['evidence']}")
        q = s.get("quality") or {}
        if q.get("sigma_mm") is not None:
            lines.append(f"noise sigma={q['sigma_mm']} mm (mean edge {q.get('mean_edge_mm')} mm) "
                         f"→ gates: plane {q.get('plane_rms_mm')}, cylinder {q.get('cylinder_rms_mm')} mm")
        lines.append(_provenance_line(None, None, d.get("facets")))
        lines.extend(_units_lines(result.get("units"), result.get("user_unit")))
        lines.extend(_scan_quality_lines(result.get("scan_quality")))
        dp = result.get("datum_proposal") or {}
        if dp.get("primary_plane"):
            lines.append("DATUMS (proposal): primary plane %.1f mm2 · secondary %s"
                         " · tertiary %s%s" % (
                             dp["primary_plane"]["area_mm2"],
                             dp["secondary_axis"]["basis"],
                             dp["tertiary_point"]["basis"],
                             " · AMBIGUOUS" if dp.get("ambiguities") else ""))
        lines.append(f"coverage={s['coverage']} holes={len(s['holes'])} "
                     f"parallel_pairs={len(s['parallel_planes'])}")
        lines.extend(_recommendation_lines(result.get("recommendation")))
        lines.append("RESULT CLASS: ANALYSIS ONLY (nothing was created or changed)")
        return "\n".join(lines)
    if mode == "repair":
        r = result["repair"]
        lines.append(f"created '{result['created']}' (a repaired COPY; '{result['mesh']}' is untouched)")
        lines.append(f"actions: {_fmt_list([a['operation'] for a in r['actions']])}")
        verdicts = [v.get("verdict") for v in r.get("validation", [])]
        if verdicts:
            counts = {v: verdicts.count(v) for v in ("ACCEPTED", "NEEDS_REVIEW",
                                                     "REJECTED", "FAILED") if v in verdicts}
            lines.append("validation: " + ", ".join(f"{k}×{n}" for k, n in counts.items()))
            for v in r["validation"]:
                if v["verdict"] in ("REJECTED", "NEEDS_REVIEW", "FAILED"):
                    lines.append(f"  {v['operation']}: {v['verdict']} — "
                                 f"{_fmt_list(v.get('reasons', []))}")
        if r.get("synthetic"):
            total = sum(s["count"] for s in r["synthetic"])
            lines.append(f"SYNTHETIC: {total} filled facet(s) recorded on the copy — repair "
                         "geometry, NOT measured scan evidence (exclude from deviation "
                         "coverage)")
        for a in r.get("actions") or []:
            if a.get("verdict") == "SKIPPED":
                lines.append(f"SKIPPED {a['operation']}: {a.get('skipped', 'policy')}")
        missing = r.get("missing_regions") or []
        if missing:
            biggest = max(missing, key=lambda l: l["spanned_area_mm2"])
            lines.append(f"MISSING REGIONS: {len(missing)} unfilled opening(s) recorded "
                         f"(largest {biggest['spanned_area_mm2']} mm² at "
                         f"{biggest['centroid_mm']}) — never auto-filled (G6 policy), "
                         "excluded from deviation coverage as unmeasured")
        lines.append(_provenance_line(r.get("provenance"),
                                      r.get("provenance_verification"),
                                      r["after"].get("facets")))
        if r["refused"]:
            specs = r.get("refused_specs") or {}
            shown = [f"{op}({', '.join(f'{k}={v}' for k, v in sorted(specs[op].items()))})"
                     if specs.get(op) else op for op in r["refused"]]
            lines.append(f"gated operations not run without human approval: {_fmt_list(shown)} — "
                         "the approval dialog shows these effective parameters before execution")
        lines.append(f"before: closed={r['before']['closed']} facets={r['before']['facets']} · "
                     f"after: closed={r['after']['closed']} facets={r['after']['facets']}")
        if r["unresolved"]:
            lines.append(f"UNRESOLVED: {r['unresolved']}")
        lines.append("RESULT CLASS: REPAIRED MESH (a mesh, not CAD)")
        lines.extend(_outcome_lines(result))
        return "\n".join(lines)
    if mode == "solid":
        lines.append(f"created '{result['created']}' from {result['facets']:,} triangles — a "
                     "sewn faceted B-rep solid")
        lines.append("RESULT CLASS: NON-PARAMETRIC SOLID (no sketches, no features, no driving "
                     "dimensions — never report it as parametric CAD)")
        return "\n".join(lines)
    # parametric
    if not result.get("supported"):
        if result.get("blocked") == "mesh_not_closed":
            lines.append("BLOCKED: " + result["note"])
            if result.get("missing_regions"):
                lines.append(f"  {len(result['missing_regions'])} missing region(s) recorded "
                             "with their rings (repair.missing_regions) — mask/deviation "
                             "data for when those regions are measured")
            lines.append("RESULT CLASS: RECONSTRUCTION UNVERIFIED (nothing was built)")
            lines.extend(_outcome_lines(result))
            return "\n".join(lines)
        lines.append(f"route not implemented: {result.get('note', '')}")
        lines.append(f"classification: {result.get('classification')}")
        lines.append("RESULT CLASS: RECONSTRUCTION UNVERIFIED (no approximation was labelled a "
                     "reconstruction)")
        lines.extend(_outcome_lines(result))
        return "\n".join(lines)
    build = result.get("build", {})
    if not build.get("success"):
        lines.append(f"the plan build failed: {build.get('error', '')}")
        lines.append("RESULT CLASS: RECONSTRUCTION FAILED")
        lines.extend(_outcome_lines(result))
        return "\n".join(lines)
    meta = result.get("meta", {})
    lines.append(f"route={meta.get('route')} holes={meta.get('holes')} "
                 f"class={result['classification']['class']}")
    lines.extend(_units_lines(result.get("units"), result.get("user_unit")))
    if result.get("unit_conversion"):
        cv = result["unit_conversion"]
        lines.append(f"  applied conversion ×{cv['factor']} on a working copy (validated: "
                     f"{cv.get('validation', {}).get('valid')}) — the original mesh is "
                     "unchanged")
    if meta.get("units_unconfirmed"):
        lines.append("LIMITATION: the unit interpretation is UNCONFIRMED "
                     f"({meta['units_unconfirmed']}) — the outcome is capped at PARTIAL "
                     "until the user confirms the source units")
    if meta.get("scan_degraded"):
        for i, reason in enumerate(meta["scan_degraded"][:3]):
            lines.append(("LIMITATION: scan quality DEGRADED — the outcome is capped at "
                          "PARTIAL: " if i == 0 else "  ") + reason)
    elif (result.get("scan_quality") or {}).get("readiness", {}).get("verdict") == "caution":
        for note in result["scan_quality"]["readiness"].get("notes", [])[:2]:
            lines.append(f"scan note: {note}")
    lines.append(_provenance_line(
        result.get("provenance") or (result.get("repair") or {}).get("provenance"),
        result.get("provenance_verification")
        or (result.get("repair") or {}).get("provenance_verification"),
        (result.get("diagnostics") or {}).get("facets")))
    lines.append(f"body='{build.get('body')}' sheet='{build.get('spreadsheet')}' "
                 f"features={build.get('feature_count')} params={build.get('parameter_count')}")
    cv = meta.get("coverage_vector")
    if cv:
        cov = (f"coverage: native {cv.get('recognized_native')} · "
               f"unrecognized {cv.get('unrecognized')}")
        if cv.get("skipped_level_bands"):
            cov += f" · {cv['skipped_level_bands']} skipped level band(s)"
        lines.append(cov)
    rc = meta.get("reconciliation")
    if rc:
        rline = (f"reconciliation: holes {rc.get('holes_native')}/{rc.get('holes_recognized')} "
                 f"native · dressings {rc.get('dress_evidence_strips')} strip(s) → "
                 f"{rc.get('dress_ops')} op(s)")
        if rc.get("patterns"):
            rline += f" · {rc['patterns']} pattern(s)"
        lines.append(rline)
        for u in rc.get("unexplained") or []:
            lines.append(f"  UNEXPLAINED: {u}")
    if result.get("deviation"):
        lines.append(fit_block(result["deviation"]))
    iou = result.get("exact_iou") or {}
    if iou.get("iou") is not None:
        lines.append(f"EXACT IOU (opt-in evidence; volume overlap only, not used by the result "
                     f"class): {iou['iou']} · {iou.get('elapsed_s', 0.0)} s")
    elif os.environ.get("OSCAR_RECON_IOU", "") == "1":
        lines.append(f"EXACT IOU (opt-in): {iou.get('note') or 'not computed'}")
    from .recon.localize import localization_block
    kinds = _mismatch_kinds(result)
    if kinds:
        lines.append("MISMATCH REPORT: " + " | ".join(kinds[:4]))
    elif result.get("outcome") == "verified_parametric":
        lines.append("MISMATCH REPORT: none — the model agrees with the scan within the WARN "
                     "threshold on the measured regions")
    lines.extend(localization_block(result.get("localized_deviations")))
    mm = result.get("measured_mask")
    if mm and (mm.get("scan_excluded") or mm.get("model_excluded")):
        lines.append(f"MEASURED-ONLY DEVIATION: {mm['scan_excluded']} synthetic scan "
                     f"vertex/vertices and {mm['model_excluded']} model sample(s) in "
                     f"{mm['regions']} missing region(s) excluded — the rows above cover "
                     "measured regions only")
    reg = result.get("registration")
    if reg is not None:
        aligned = result.get("deviation_aligned")
        if reg.get("valid") and reg.get("ambiguous"):
            state = ("AMBIGUOUS — several alignments fit equally well; the aligned numbers "
                     "below are unreliable and never affect the outcome")
        elif reg.get("valid"):
            state = "valid and converged (a lower-bound diagnostic; it never affects the outcome)"
        else:
            state = "INVALID — aligned deviation withheld, raw numbers above remain authoritative"
        lines.append("REGISTRATION (ICP, %s): %s" % (reg.get("method"), state))
        if aligned:
            raw_h = next((r["value"] for r in result["deviation"] if r["id"] == "hausdorff"), None)
            alg_h = next((r["value"] for r in aligned if r["id"] == "hausdorff"), None)
            raw_r = next((r["value"] for r in result["deviation"] if r["id"] == "scan_to_model.rms"), None)
            alg_r = next((r["value"] for r in aligned if r["id"] == "scan_to_model.rms"), None)
            lines.append("  before → after registration: hausdorff %s → %s mm, scan_to_model.rms %s → %s mm "
                         "(aligned is a LOWER BOUND; the raw numbers decide the outcome)" %
                         (raw_h, alg_h, raw_r, alg_r))
        lines.append("  transform (scan→model): rotation %.4f deg, translation %.4f mm, %d iterations, "
                     "%d correspondences, residual RMSE %s mm" % (
                         reg.get("rotation_deg", 0.0), reg.get("translation_mm", 0.0),
                         reg.get("iterations", 0), reg.get("correspondences", 0),
                         reg.get("residual_rmse_mm")))
        if reg.get("weak_translation_axes"):
            lines.append("  WEAKLY OBSERVED translation along %s (e.g. planar faces cannot see "
                         "in-plane sliding)" % ", ".join(reg["weak_translation_axes"]))
        for warning in reg.get("warnings", [])[:4]:
            lines.append("  note: %s" % warning)
    if meta.get("extra_geometry"):
        lines.append("LIMITATION: " + meta["extra_geometry"])
    snaps = result.get("nominal_snaps") or []
    applied = [s for s in snaps if s.get("applied")]
    if applied:
        lines.append("NOMINALS (G8): " + "; ".join(
            f"{s['param']} {s['measured']:g}→{s['nominal']:g} "
            f"(Δ{s['delta']:.3g}, {s['sigma_ratio']:.2g}σ)" for s in applied[:4]) +
            ("…" if len(applied) > 4 else ""))
    suggested = [s for s in snaps if not s.get("applied")]
    if suggested:
        lines.append("  drill candidates (suggestion only, not forced): " + "; ".join(
            f"{s['param']} Ø{s['measured']:g}→{s['nominal']:g}" for s in suggested[:4]))
    decisions = result.get("clarifications") or []
    for decision in decisions[:6]:
        # every design decision the scan could not settle: what the user confirmed, and what is
        # still the measured reading because nobody did
        if decision.get("status") in ("applied", "kept"):
            changes = "; ".join(decision.get("changes") or [])
            origin = (" (reused: confirmed earlier for this mesh)" if decision.get("reused")
                      and not decision.get("reused_in_run") else
                      " (decided earlier in this run)" if decision.get("reused_in_run") else "")
            lines.append(f"CLARIFIED: {decision['question']} → {decision.get('value_label')}{origin}"
                         + (f" ({changes})" if changes else ""))
        else:
            lines.append(f"ASSUMPTION: {decision['question']} — not confirmed "
                         f"({decision.get('status')}); the plan keeps the measured reading "
                         f"({decision.get('measured')})")
    run_info = result.get("clarification_run")
    if run_info:
        confirmed = sum(1 for d in decisions if d.get("status") in ("applied", "kept"))
        lines.append(f"CLARIFICATION RUN: {run_info.get('run_id')} · plan revision "
                     f"{run_info.get('plan_revision')} · {confirmed} confirmed decision(s)"
                     + (" · resumed from its suspended state (no re-analysis)"
                        if run_info.get("resumed") else ""))
        if run_info.get("parked"):
            lines.append(f"CLARIFICATION PENDING: {run_info.get('pending')} question(s) unanswered — "
                         "this run is suspended for this mesh in this chat; call reconstruct_mesh "
                         "again to answer them without a new analysis")
    outcome = result.get("outcome", "reconstruction_unverified")
    label = {"verified_parametric": "PARAMETRIC CAD MODEL (verified against the scan)",
             "partially_verified_parametric": "PARTIALLY PARAMETRIC MODEL",
             }.get(outcome, "RECONSTRUCTION UNVERIFIED")
    lines.append(f"RESULT CLASS: {label}")
    lines.extend(_outcome_lines(result))
    reopen = result.get("reopen")
    if isinstance(reopen, dict):
        # W2: the round-trip outcome in one honest line — ok / skipped / the failure reason
        if reopen.get("skipped"):
            lines.append(f"REOPEN: skipped ({reopen.get('note') or 'opt-out'})")
        elif reopen.get("checked") and reopen.get("ok"):
            lines.append("REOPEN: ok — the saved copy reopened with the same bodies, volume and "
                         "expressions")
        else:
            lines.append(f"REOPEN: {reopen.get('note') or 'failed'} — the model is NOT verified "
                         "to survive save/reopen")
    return "\n".join(lines)


def _recommendation_lines(recommendation: "dict | None") -> list:
    """M5: the repair recommendation in plain words — one line per operation with its class."""
    if not recommendation:
        return []
    if recommendation.get("healthy"):
        return ["REPAIR RECOMMENDATION: none needed — " + str(recommendation.get("skip_reason") or "")]
    out = ["REPAIR RECOMMENDATION:"]
    for item in recommendation.get("items") or []:
        out.append(f"  {item.get('operation')}: {item.get('class')} — {item.get('reason')}")
    for text in recommendation.get("manual") or []:
        out.append(f"  manual: {text}")
    for text in recommendation.get("unsupported") or []:
        out.append(f"  not possible with FreeCAD's native repair: {text}")
    return out


def _recovery_facts(result: dict) -> dict:
    """The recovery facts for the verdict channel (Workstream D): reads the
    unified recovery record PR #65 produces — absent records give an empty
    dict (the panel then shows no recovery chip). Shared by the tool's facts
    assembly and the integration tests so both read the SAME code."""
    record = result.get("recovery")
    if not (isinstance(record, dict) and record.get("outcome")):
        return {}
    facts = {"recovery_outcome": str(record.get("outcome"))}
    if record.get("failed"):
        facts["recovery_failed"] = str(record.get("failed"))
    if isinstance(record.get("downstream"), (list, tuple)):
        facts["recovery_affected"] = len(record["downstream"])
    facts["rolled_back"] = bool(record.get("rolled_back"))
    return facts


def _recovery_lines(result: dict) -> list:
    """Workstream D (recovery & failure intelligence): what failed, which
    features were affected, what recovery was attempted, whether the previous
    valid geometry was preserved and whether the user must intervene — from the
    reconstruction's own recovery record and feature-state rows (PRs #61/#65
    produce them). Absent keys produce no lines: the report never invents."""
    record = result.get("recovery")
    rows = result.get("feature_states") or []
    out: list = []
    if isinstance(record, dict) and record.get("outcome"):
        parts = [f"RECOVERY: {record['outcome']}"]
        if record.get("failed"):
            parts.append(f"failed feature '{record['failed']}'")
        if record.get("downstream"):
            parts.append("affected: " + ", ".join(str(f) for f in record["downstream"][:6]))
        if isinstance(record.get("preserved"), (list, tuple)):
            parts.append(f"{len(record['preserved'])} feature(s) preserved")
        if record.get("rolled_back"):
            parts.append("the previous valid model was restored (rollback)")
        if record.get("manual_intervention"):
            parts.append("manual intervention required")
        out.append(" — ".join(parts))
        for attempt in (record.get("attempts") or [])[:4]:
            if not isinstance(attempt, dict):
                continue
            method = attempt.get("alternative_op") or attempt.get("strategy") or "retry"
            out.append(f"  attempted {method} for '{attempt.get('feature')}': "
                       f"{attempt.get('outcome')}")
    for row in rows:
        if not isinstance(row, dict) or row.get("state") not in (
                "FAILED", "INVALIDATED", "ROLLED_BACK"):
            continue
        history = row.get("history") or []
        last = history[-1] if history and isinstance(history[-1], dict) else {}
        reason = last.get("reason") or row.get("failure") or ""
        out.append(f"  feature '{row.get('feature_id')}' ({row.get('feature_type')}): "
                   f"{row.get('state')} — {reason}")
        if len(out) > 12:
            break
    return out


def _outcome_lines(result: dict) -> list:
    """The honest outcome (SUCCESS / PARTIAL / FAILURE with structured reasons), the eight-point
    failure report when it failed, and the review list (M11, M13)."""
    status = _outcome_status(result)
    out = [f"OUTCOME: {status['status']} — "
           + "; ".join(f"{r['code']}" for r in status.get("reasons") or [])[:300]]
    if status["status"] == "FAILURE":
        report = _failure_report(result, status)
        out.append("FAILURE REPORT:")
        for key in sorted(report):
            out.append(f"  {key.replace('_', ' ')}: {report[key]}")
    out.extend(_recovery_lines(result))
    for item in _review_items(result, status):
        out.append(f"REVIEW: {item}")
    vref = result.get("validation_reference") or {}
    if vref:
        out.append("VALIDATION REFERENCE: the deviation rows are measured against the "
                   + ("ORIGINAL scan (no repair or conversion changed it)" if vref.get("identical_to_original")
                      else f"repaired working copy ({vref.get('working_facets')} facet(s); the "
                           f"original has {vref.get('original_facets')})"))
    if result.get("repair_decision"):
        out.append(f"REPAIR DECISION: {result['repair_decision'].get('decision')} — "
                   + ", ".join(result["repair_decision"].get("operations") or []))
    status_rep = result.get("repair_status") or {}
    if status_rep.get("executed") is False and result.get("mode", "parametric") == "parametric":
        out.append(f"REPAIR: skipped — {status_rep.get('reason')}")
    if result.get("checkpoint_file"):
        out.append(f"CHECKPOINT: {result['checkpoint_file']} (state before and after repair)")
    if result.get("delivery"):
        delivered = result["delivery"]
        for f in delivered.get("files") or []:
            out.append(f"DELIVERED: {f.get('path')} ({f.get('format')}, {f.get('bytes')} bytes, "
                       f"sha256 {str(f.get('sha256'))[:12]}…)")
        for err in delivered.get("errors") or []:
            out.append(f"DELIVERY ERROR: {err}")
        if delivered.get("note"):
            out.append(f"DELIVERY: {delivered['note']}")
    return out


@tool(
    "reconstruct_mesh",
    "Mesh workflows for an imported scan: parametric (default: native editable CAD), analyse, "
    "repair (a copy; gated ops require explicit user approval), solid (non-parametric), plan (PREVIEW the "
    "FeaturePlan without building; amend it and pass it back as plan_override). Always states "
    "its RESULT CLASS.",
    {"type": "object", "properties": {
        "doc_name": _DOC,
        "object": {"type": "string", "description": "The mesh object; default = the document's mesh."},
        "mode": {"type": "string", "enum": list(_MODES), "default": "parametric"},
        "warn_mm": {"type": "number", "default": 0.3, "minimum": 0.01, "maximum": 5,
                    "description": "WARN threshold for the deviation rows, mm."},
        "confirm_units": {"type": "string", "enum": ["mm", "cm", "inch"],
                          "description": "The user-confirmed source unit of the mesh. "
                                         "'cm' or 'inch' converts a working copy to mm before "
                                         "reconstruction (the original is never modified); "
                                         "recorded on the mesh as OscarSourceUnit."},
        "plan_override": {"type": "object",
                          "description": "An AMENDED FeaturePlan (the object returned by "
                                         "mode='plan') to build AS GIVEN instead of the "
                                         "engine's own synthesis — same builder, same "
                                         "honesty caps, same deviation rows."},
        "export": {"type": "string", "enum": ["none", "exports"], "default": "none",
                   "description": "'exports' also writes STEP and STL of the built body into the "
                                  "project's exports folder (each file re-imported and compared). "
                                  "The document is never saved unasked (use save_document)."}},
     "required": ["doc_name"]},
    category="build", mutating=True, geometry=True,
    title=lambda a: "Mesh: %s" % (a.get("mode") or "parametric"),
)
@_active_reconstruction
def _reconstruct_mesh(doc_name: str, object: str | None = None, mode: str = "parametric",  # noqa: A002
                      warn_mm: float = 0.3, confirm_units: "str | None" = None,
                      plan_override: "dict | None" = None, export: str = "none"):
    ctx = current_context()
    if mode not in _MODES:
        from .tools import ToolError

        raise ToolError(f"reconstruct_mesh: mode must be one of {', '.join(_MODES)}")
    if export not in ("none", "exports"):
        from .tools import ToolError

        raise ToolError("reconstruct_mesh: export must be 'none' (default) or 'exports' (STEP and "
                        "STL of the built body in the project's exports folder)")
    if confirm_units is not None and confirm_units not in ("mm", "cm", "inch"):
        from .tools import ToolError

        raise ToolError("reconstruct_mesh: confirm_units must be 'mm', 'cm', or 'inch' "
                        "(omit it to leave the source unit unknown)")

    if plan_override is not None and not isinstance(plan_override, dict):
        from .tools import ToolError

        raise ToolError("reconstruct_mesh: plan_override must be the plan OBJECT "
                        "(as returned by mode='plan'), not a string")

    request = str(getattr(ctx, "request", "") or
                  getattr(getattr(ctx, "ledger", None), "request", "") or "")
    repair_decision = ""
    repair_approval = None
    if mode == "repair":
        if not request.strip():
            from .tools import ToolError

            raise ToolError("reconstruct_mesh repair: the original user request is unavailable; "
                            "gated repair cannot be approved safely")
        if not str(getattr(ctx, "turn_id", "") or "") or not str(getattr(ctx, "call_id", "") or ""):
            from .tools import ToolError

            raise ToolError("reconstruct_mesh repair: missing turn or tool-call identity; "
                            "gated repair cannot be approved safely")
        proposal, failure = _reconstruction_gui_call(
            lambda: _repair_preflight(doc_name, str(object or "")),
            "reconstruct_mesh repair approval", _TIMEOUT_S)
        if failure or not isinstance(proposal, dict):
            from .tools import ToolError

            raise ToolError(f"reconstruct_mesh repair: approval preflight failed: {failure or 'no result'}")
        if proposal.get("error"):
            from .tools import ToolError

            raise ToolError(f"reconstruct_mesh repair: {proposal['error']}")
        specs = proposal["specs"]
        digest = str(proposal["mesh_digest"])
        mesh_name = str(proposal["mesh_name"])
        detail = "\n".join(f"- {op}: {json.dumps(spec, sort_keys=True) or '(no parameters)'}"
                            for op, spec in specs.items())
        from .netguard import Choice, ask_user

        answer = ask_user(
            "Approve mesh repair operations?",
            f"The repair will work on a copy of mesh '{mesh_name}'. Review the gated operations below.",
            informative=(f"Original request: {request[:1000]}\n"
                         f"Mesh digest: {digest}\n"
                         "Approval is for this mesh and this repair call only."),
            detailed=detail,
            choices=(Choice("approve", "Approve listed operations"),
                     Choice("safe_only", "Safe repairs only", role="NoRole"),
                     Choice("cancel", "Cancel repair", role="RejectRole")),
            default="cancel", object_name="oscarRepairApproval", op="reconstruct_mesh_repair")
        if answer == "approve":
            operations = tuple(specs)
            packed_specs = tuple((op, tuple(sorted(spec.items()))) for op, spec in specs.items())
            repair_approval = _RepairApproval(
                doc_name=doc_name, mesh_name=mesh_name, mesh_digest=digest,
                operations=operations, specs=packed_specs,
                request_digest=_request_digest(request), turn_id=str(ctx.turn_id),
                call_id=str(ctx.call_id),
                binding=_repair_binding(digest, specs, request, ctx.turn_id, ctx.call_id))
            repair_decision = "approved"
        elif answer == "safe_only":
            repair_decision = "safe_only"
        else:
            from .tools import ToolError

            raise ToolError(f"reconstruct_mesh repair: user approval was not granted ({answer})")

    progress = getattr(ctx, "state", {}).get("report_progress")
    run_trace = None

    def report_stage(activity, **extra):
        is_feature_feed = str(activity) == "feature_built"   # #58: not a stage — a live event
        if run_trace is not None and not is_feature_feed:
            from .recon.run import advance

            advance(run_trace, activity, **extra)
        _pct = _STAGE_PROGRESS_PCT.get(str(activity))
        if _pct is not None:
            extra.setdefault("progress_pct", _pct)
        if callable(progress):
            progress(activity, **extra)
        if is_feature_feed:
            return                              # the cad_feature events already log per feature
        # W3 (2026-12-05 brief): persist the stage boundary — the elapsed time since the
        # previous stage of THIS call, and the stage's own facts (never invented: a stage
        # that did not report is absent, not zero). Turn context rides the turnlog context.
        try:
            from .turnlog import log_event

            now = time.monotonic()
            previous = getattr(report_stage, "_last", None)
            report_stage._last = now
            log_event("recon_stage", stage=str(activity),
                      seconds=(round(now - previous, 2) if previous is not None else None),
                      **{k: v for k, v in extra.items() if isinstance(v, (int, float, bool, str))})
        except Exception:  # noqa: BLE001 - observability must never fail the reconstruction
            pass

    should_stop = getattr(ctx, "should_stop", lambda: False)
    if callable(progress):
        progress("mesh_import_verification", operation="reconstruct_mesh")
    if should_stop():
        from .tools import ToolError

        raise ToolError("reconstruct_mesh: cancelled before mesh snapshot")

    authorized = ()                 # M6: the gated repairs a person approved for THIS run
    repair_decision_record = None   # … and what that person decided

    # Mesh wrapper copying needs the GUI/document boundary, but recognition and plan
    # synthesis run against this detached copy on the AgentWorker. FreeCAD 1.1.4
    # worker-thread probes verified this path; live document objects never cross over.
    preview = None
    snapshot = None
    initial_plan_unit = None
    resumed = None                      # 11.6: the suspended run this call continues, if any
    if mode in ("parametric", "plan"):
        snapshot, snapshot_failure = _reconstruction_gui_call(
            lambda: _mesh_worker_snapshot(doc_name, str(object or "")),
            "reconstruct_mesh mesh snapshot", _TIMEOUT_S)
        if snapshot_failure or not isinstance(snapshot, dict):
            from .tools import ToolError

            raise ToolError(f"reconstruct_mesh: mesh snapshot failed: {snapshot_failure or 'no result'}")
        if snapshot.get("error"):
            from .tools import ToolError

            raise ToolError(f"reconstruct_mesh: {snapshot['error']}")
        from .recon import provenance as _provenance
        from .recon import run as _run
        from .recon.run import begin as _begin_run

        source_digest = _provenance.mesh_digest(snapshot["mesh"])
        initial_plan_unit = confirm_units or snapshot.get("user_unit")
        # 11.6 cross-turn resumption: a run of THIS chat that was suspended on THIS mesh with the same
        # unit decision continues here — its identity, accepted answers, analysis evidence and plan
        # revision are the parked ones. Anything else (another mesh, a cancelled or failed run, an
        # application restart, an expired entry) starts cleanly as a new run with a full analysis.
        if mode == "parametric" and plan_override is None:
            resumed, _why = _run.RUNS.resume(str(getattr(ctx, "conversation_id", "") or ""),
                                             source_digest, user_unit=initial_plan_unit)
        if resumed is not None:
            run_trace = resumed["trace"]
            ctx.state["reconstruction_run"] = run_trace     # this call finishes the SAME run's trace
        else:
            run_trace = _begin_run(ctx, source_digest, snapshot["name"])
        if should_stop():
            from .tools import ToolError

            raise ToolError("reconstruct_mesh: cancelled after mesh snapshot")
        from .recon import reconstruct as _reconstruct

        carry = {}                      # the complete analysis state, handed back as `prepared`
        if resumed is not None:
            # no second analysis: the parked state is the worker's own analysis of this very mesh
            carry = resumed["state"]
            _state = resumed["state"]
            preview = {"supported": True, "preview": True, "plan": _state.get("plan"),
                       "meta": _state.get("meta"), "units": _state.get("units_report"),
                       "survey": _state.get("survey"), "diagnostics": _state.get("diag"),
                       "scan_quality": _state.get("scan_report"),
                       "classification": (_state.get("survey") or {}).get("classification"),
                       "nominal_snaps": _state.get("nominal_snaps")}
        else:
            preview = _reconstruct.reconstruct(
                None, snapshot["mesh"], warn_mm=float(warn_mm),
                user_unit=initial_plan_unit, preview=True, plan_override=plan_override,
                progress=report_stage, should_stop=should_stop,
                source_path=snapshot.get("source_path"), carry=carry)
        if not isinstance(preview, dict):
            from .tools import ToolError

            raise ToolError("reconstruct_mesh: worker preview returned no analysis")
        # M5/M6: the diagnosis recommends repairs; the gated ones (they delete or invent surface)
        # need a person's decision before they may run. Asked here, on the worker, through the same
        # in-chat card the clarification questions use; headless keeps the automatic repairs only.
        authorized = tuple(carry.get("authorized") or ()) if resumed is not None else ()
        if resumed is None and mode == "parametric" and isinstance(carry, dict):
            card, wanted = _gated_repair_card(carry.get("repair_status") or {}, snapshot["name"])
            if card is not None and tools_ask_surface_live():
                from . import tools_ask

                report_stage("clarification", topic="repair_approval")
                choice = ""
                try:
                    from .recon import askwire as _askwire

                    answer = tools_ask.ask_user(**card)
                    mismatch = _askwire.answer_mismatch(
                        _askwire.structured_answer(answer),
                        conversation_id=str(getattr(ctx, "conversation_id", "") or ""),
                        turn_id=str(getattr(ctx, "turn_id", "") or ""))
                    if mismatch:
                        raise ValueError(f"the approval cannot settle this run: {mismatch}")
                    choice = _approval_answer(answer)
                except Exception:   # noqa: BLE001 - a Stop propagates; a failed card approves nothing
                    if should_stop():
                        raise
                    choice = ""
                repair_decision_record = {
                    "topic": "repair_approval", "decision": choice or "unanswered",
                    "operations": list(wanted),
                    "recommendation": (carry.get("repair_status") or {}).get("recommendation")}
                if run_trace is not None:
                    from .recon.run import record_uncertainty as _record_u

                    _record_u(run_trace, "repair_approval",
                              question="Approve the repair operations this mesh needs?",
                              evidence={"operations": list(wanted),
                                        "classes": (carry.get("repair_status") or {})
                                        .get("recommendation", {}).get("classes")},
                              affected_plan_path="repair",
                              decision=repair_decision_record if choice else None)
                if choice == _CANCEL:
                    from .tools import ToolError

                    raise ToolError("reconstruct_mesh: the user cancelled the reconstruction at "
                                    "the repair approval; nothing was built")
                if choice == _APPROVE:
                    # the analysis runs again with the approved authority: every gated repair is
                    # validated on its own trial copy and re-diagnosed, as in the repair mode
                    authorized = tuple(wanted)
                    carry = {}
                    preview = _reconstruct.reconstruct(
                        None, snapshot["mesh"], warn_mm=float(warn_mm),
                        user_unit=initial_plan_unit, preview=True, plan_override=plan_override,
                        authorized=authorized, progress=report_stage, should_stop=should_stop,
                        source_path=snapshot.get("source_path"), carry=carry)
                    if not isinstance(preview, dict):
                        from .tools import ToolError

                        raise ToolError("reconstruct_mesh: worker preview with the approved "
                                        "repairs returned no analysis")
        survey_evidence = preview.get("survey") or {}
        classification_evidence = preview.get("classification") or survey_evidence.get("classification") or {}
        run_trace["unit_state"] = {
            "unit": (confirm_units or snapshot.get("user_unit")),
            "confirmed": bool(confirm_units or snapshot.get("user_unit")),
            "analysis_status": ((preview.get("units") or {}).get("status")),
        }
        run_trace["measured_facts"] = [
            {"kind": "mesh_survey_summary", "source": "mesh_measured",
             "region_count": len(survey_evidence.get("regions") or []),
             "hole_count": len(survey_evidence.get("holes") or []),
             "coverage": survey_evidence.get("coverage")},
        ]
        run_trace["inferences"] = [{"kind": "geometric_classification",
                                     "source": "inferred",
                                     "class": classification_evidence.get("class"),
                                     "alternatives": classification_evidence.get("alternatives") or []}]
        task_specification = run_trace.get("task_specification") or {}
        run_trace["unknowns"] = list(task_specification.get("unknowns") or [])
        report_stage("feature_planning", supported=bool(preview.get("supported")))

    prefer_class = None
    if resumed is not None:
        # the suspended run already settled its units and its interpretation when it started: the
        # parked analysis carries both decisions, so neither gate asks again
        prefer_class = resumed.get("prefer_class")
    units_decision = None
    if resumed is None and mode in ("parametric", "plan") and not confirm_units:
        # §16 units ask: only when the evidence is gate-ambiguous, a live decision-card surface
        # exists and this chat can answer it. Headless behaviour is unchanged (honest gate).
        try:
            from . import tools_ask

            if tools_ask.surface is not None and str(getattr(ctx, "conversation_id", "") or ""):
                report = (preview or {}).get("units")
                gate_failure = "" if report is not None else "no worker preview unit report"
                if report is None:
                    report, gate_failure = _reconstruction_gui_call(
                        lambda: _units_gate_report(doc_name, str(object or "")),
                        "reconstruct_mesh units check", _TIMEOUT_S)
                if not gate_failure and isinstance(report, dict):
                    from .recon import askwire
                    from .recon.approve import AnswerStore

                    root = str(getattr(getattr(ctx, "project", None), "root", "") or "")
                    store = AnswerStore(os.path.join(root, "analysis"),
                                        str(getattr(getattr(ctx, "project", None), "name", "")
                                            or "oscar")) if root else None
                    report_stage("clarification", topic="source_units")
                    unit, units_decision = askwire.resolve_units(
                        report, ask=lambda card: tools_ask.ask_user(**card), store=store,
                        scope=run_trace.get("source_mesh_digest") if run_trace else None)
                    if unit in ("mm", "cm", "inch"):
                        confirm_units = unit
                    if run_trace is not None and (units_decision or {}).get("decision") != "not_required":
                        from .recon.run import record_uncertainty

                        uncertainty = record_uncertainty(
                            run_trace, "source_units",
                            question="Which source unit should be used for this mesh?",
                            evidence={"status": report.get("status"),
                                      "dimensions": report.get("dims_source") or report.get("dims_mm"),
                                      "options": ["mm", "cm", "inch"]},
                            affected_plan_path="units.length",
                            decision=units_decision if units_decision.get("decision") == "answered" else None)
                        if units_decision.get("decision") == "answered":
                            run_trace["accepted_answers"].append({
                                "topic": "source_units", "uncertainty_id": uncertainty["id"],
                                "decision": units_decision})
                        run_trace["unit_state"] = {"unit": confirm_units or snapshot.get("user_unit"),
                                                    "confirmed": bool(confirm_units or snapshot.get("user_unit")),
                                                    "analysis_status": report.get("status")}
        except Exception:   # noqa: BLE001 - the ask is an enhancement, never a blocker
            units_decision = None
    prefer_class = prefer_class if resumed is not None else None
    if resumed is None and mode in ("parametric", "plan") and tools_ask_surface_live():
        # §16 ambiguous interpretation: approve's own gate fires only for a low-confidence
        # classification WITH a real alternative — a clear winner never asks. The user's
        # confirmed alternative steers THIS run; headless keeps the measured classification.
        try:
            from . import tools_ask
            from .recon import askwire

            classification = _classification_probe(
                doc_name, str(object or ""), (preview or {}).get("survey"))
            probe_failure = "" if classification is not None else "worker preview has no classification"
            if classification is None and not snapshot:
                classification, probe_failure = _reconstruction_gui_call(
                    lambda: _classification_probe(doc_name, str(object or "")),
                    "reconstruct_mesh classification probe", _TIMEOUT_S)
            if (not probe_failure and isinstance(classification, dict)
                    and classification.get("alternatives")):
                report_stage("clarification", topic="feature_interpretation")
                root = str(getattr(getattr(ctx, "project", None), "root", "") or "")
                store = _askuser_store(root, ctx) if root else None
                prefer_class, _decision = askwire.resolve_interpretation(
                    classification, ask=lambda card: tools_ask.ask_user(**card), store=store,
                    scope=run_trace.get("source_mesh_digest") if run_trace else None)
                if run_trace is not None and (_decision or {}).get("decision") != "not_required":
                    from .recon.run import record_uncertainty

                    uncertainty = record_uncertainty(
                        run_trace, "feature_interpretation",
                        question="Which geometric interpretation should guide the reconstruction?",
                        evidence={"measured_class": classification.get("class"),
                                  "alternatives": classification.get("alternatives") or [],
                                  "confidence": classification.get("confidence")},
                        affected_plan_path="part_class",
                        decision=_decision if _decision.get("decision") == "answered" else None)
                    if _decision.get("decision") == "answered":
                        run_trace["accepted_answers"].append(
                            {"topic": "feature_interpretation", "uncertainty_id": uncertainty["id"],
                             "decision": _decision})
        except Exception:   # noqa: BLE001 - the ask is an enhancement, never a blocker
            prefer_class = None

    prepared = None
    if (mode == "parametric" and isinstance(preview, dict) and preview.get("supported")
            and isinstance(preview.get("plan"), dict)):
        # If clarification changed a planning input (unit or class), refresh the analysis
        # against the same owned mesh snapshot on this worker before it reaches the
        # document thread.
        planned_unit = confirm_units or snapshot.get("user_unit")
        planned_class = ((preview.get("classification") or {}).get("class")
                         or ((preview.get("survey") or {}).get("classification") or {}).get("class"))
        if resumed is None and (planned_unit != initial_plan_unit
                                or (prefer_class and prefer_class != planned_class)):
            carry = {}
            preview = _reconstruct.reconstruct(
                None, snapshot["mesh"], warn_mm=float(warn_mm), user_unit=planned_unit,
                preview=True, prefer_class=prefer_class, plan_override=plan_override,
                authorized=authorized, progress=report_stage, should_stop=should_stop,
                source_path=snapshot.get("source_path"), carry=carry)
            if not isinstance(preview, dict) or not isinstance(preview.get("plan"), dict):
                from .tools import ToolError

                raise ToolError("reconstruct_mesh: refreshed worker plan is unavailable")
        if carry:
            # the document pass builds and validates from this state; _prepared_matches()
            # re-checks the mesh digest and the unit decision before trusting it
            prepared = dict(carry)
    clarifications = None
    parked = False                       # 11.6: the run waits for a later call of its chat
    if (mode == "parametric" and isinstance(prepared, dict) and prepared.get("engine_plan")
            and str(getattr(ctx, "conversation_id", "") or "")):
        from . import tools_ask
        from .recon import run as _run
        from .recon import uncertainty as _uncertainty

        if tools_ask.surface is not None:            # a live question surface: no surface, no question
            prepared["plan_revision"] = _uncertainty.plan_revision(prepared.get("plan"))
            run_id = run_trace.get("run_id") if run_trace else None
            rows = _uncertainty.bind(_uncertainty.collect(prepared), run_id=run_id)
            if rows:
                report_stage("clarification", topic="design_decisions", questions=len(rows))

                def _record(decision, _trace=run_trace):
                    if _trace is not None:
                        _run.record_decision(_trace, decision)

                open_rows = []                       # the questions still without an answer at the end
                try:
                    clarifications = _uncertainty.resolve(
                        rows, prepared, ask=lambda card: tools_ask.ask_user(**card),
                        should_stop=should_stop, on_decision=_record,
                        recollect=lambda: _uncertainty.bind(_uncertainty.collect(prepared), run_id=run_id),
                        binding={"conversation_id": str(getattr(ctx, "conversation_id", "") or ""),
                                 "turn_id": str(getattr(ctx, "turn_id", "") or "")},
                        store=_clarification_store(ctx), rows_out=open_rows)
                except Exception:  # noqa: BLE001 - a card that failed ends the queue; Stop propagates
                    if should_stop():
                        if run_trace is not None:    # a cancelled run is never parked, never resumes
                            _run.RUNS.cancel(run_trace.get("run_id"))
                        raise
                    clarifications = None
                if clarifications:
                    report_stage("feature_planning", supported=bool(preview.get("supported")),
                                 clarified=sum(1 for d in clarifications
                                               if d.get("status") in ("applied", "kept")))
                    waiting = _uncertainty.pending(clarifications)
                    if waiting and run_trace is not None and not should_stop():
                        # this call ends with questions still pending and nobody cancelled: the run —
                        # its identity, accepted answers, analysis evidence, plan revision and the
                        # pending questions — waits for the next call on this mesh in this chat
                        parked = _run.RUNS.suspend(run_trace, state=prepared, pending=waiting,
                                                   rows=open_rows, prefer_class=prefer_class) == ""
    worker_result = preview if isinstance(preview, dict) else None

    def pause():
        """Cooperative pause point of the native build and validation: hands the event loop
        back (a no-op outside a cooperative GUI task) and raises cad.dispatch.TaskCancelled
        when the caller gave up on the task — or when the user closed the document while the
        window was responsive (nothing may touch a closed document's wrapper)."""
        from .cad import dispatch

        dispatch.breathe()
        import FreeCAD as App

        if doc_name not in App.listDocuments():
            raise dispatch.TaskCancelled("the document was closed during the reconstruction")

    # P0-b (2026-12-04 brief): repair-mode document work runs cooperatively too — the repair
    # operations pause between their independent trials (meshops.repair), so the event loop is
    # serviced and Stop lands at a safe boundary instead of freezing the window for the whole
    # pass ("analyse"/"solid" stay plain: their single-pass Mesh API sweeps are sub-second at
    # every size the limits allow).
    cooperative = mode in ("parametric", "plan", "repair")

    def task():
        if should_stop():
            raise InterruptedError("reconstruct_mesh cancelled before document construction")
        report_stage("native_cad_construction", mesh=snapshot.get("name") if snapshot else str(object or ""))
        return _task(doc_name, mode, str(object or ""), float(warn_mm),
                     confirm_units, plan_override, repair_decision, repair_approval,
                     request, str(getattr(ctx, "turn_id", "") or ""),
                     str(getattr(ctx, "call_id", "") or ""), prefer_class,
                     progress=report_stage, should_stop=should_stop,
                     prepared=prepared, worker_result=worker_result,
                     pause=pause if cooperative else None,
                     gated_authorized=authorized)

    if should_stop():
        from .tools import ToolError

        raise ToolError("reconstruct_mesh: cancelled before native CAD construction")
    result, failure = _reconstruction_gui_call(task, "reconstruct_mesh", _TIMEOUT_S,
                                               cooperative=cooperative)
    if not failure and mode == "parametric" and (result.get("build") or {}).get("success"):
        # W2 (2026-12-05 brief): REOPEN verification is default-on after a successful
        # parametric build — save a copy, reopen it, prove the feature tree, the volume and
        # the expressions survived. A failed or inconclusive round trip caps the outcome
        # (never `verified_parametric`); the explicit opt-out (OSCAR_VALIDATE_REOPEN=0)
        # reports `skipped` and leaves the deviation-based outcome as it was.
        result["reopen"] = _reopen_after_reconstruction(ctx, doc_name, result)
    if repair_decision_record is not None:
        # M6: what the user decided about the gated repairs travels with the result
        result["repair_decision"] = repair_decision_record
    if clarifications:
        # the decisions travelled inside the prepared state; the result reports them, and what is
        # still an unconfirmed assumption
        result["clarifications"] = clarifications
        result["assumptions"] = list(result.get("assumptions") or []) + \
            _uncertainty.unresolved(clarifications)
        result["clarification_run"] = {
            "run_id": run_trace.get("run_id") if run_trace else None,
            "resumed": resumed is not None, "parked": parked,
            "pending": len(_uncertainty.pending(clarifications)),
            "plan_revision": prepared.get("plan_revision") if isinstance(prepared, dict) else None}
    if failure or not isinstance(result, dict):
        from .tools import ToolError

        raise ToolError(f"reconstruct_mesh: {failure or 'the task returned nothing'}")
    report_stage("final_result", outcome=result.get("outcome") or result.get("mode"))
    if units_decision is not None:
        result["units_decision"] = units_decision
    mesh_flow = result.pop("mesh_flow", None)
    if mesh_flow is not None:
        # the flow Ledger's evidence channel (same pattern as reference_result / param_names)
        ctx.state.setdefault("extra", {})["mesh_flow"] = mesh_flow
    if mode == "parametric":
        # #58: the reconstruction verdict rides the outcome's extra (the same channel as
        # mesh_flow) so the agent's turn can END as its own verdict — the panel badge, the
        # build summary and the turn header then all show the word the engine measured.
        # The compact FACTS (measured deviation, feature and hole counts) ride with it so
        # the step row can show the evidence without expanding it.
        verdict = result.get("outcome")
        if verdict not in ("verified_parametric", "partially_verified_parametric"):
            verdict = "refused" if result.get("supported") is False else None
        if verdict is not None:
            facts = {"verdict": verdict}
            hausdorff = next((r.get("value") for r in result.get("deviation") or []
                              if r.get("id") == "hausdorff"), None)
            if isinstance(hausdorff, (int, float)):
                facts["hausdorff_mm"] = round(float(hausdorff), 3)
            feature_count = (result.get("build") or {}).get("feature_count")
            if isinstance(feature_count, int):
                facts["features"] = feature_count
            holes = result.get("survey") or {}
            if isinstance(holes.get("holes"), list):
                facts["holes"] = len(holes["holes"])
            facts.update(_recovery_facts(result))
            ctx.state.setdefault("extra", {})["reconstruction_verdict"] = verdict
            ctx.state.setdefault("extra", {})["reconstruction_facts"] = facts
    payload = result.pop("analysis_payload", None)
    if payload is not None and getattr(ctx, "project", None) is not None:
        try:                                    # evidence file must never fail the tool
            result["analysis_file"] = ctx.project.write_analysis(
                payload.get("mesh") or doc_name, payload)
        except Exception:  # noqa: BLE001
            result["analysis_file"] = None
        plan = result.get("plan")
        if plan is not None:
            try:                                # S8: the plan as a rerunnable .FCMacro
                from .plan.builder import macro_text

                macro_dir = ctx.project.path("analysis")
                os.makedirs(macro_dir, exist_ok=True)
                macro_path = os.path.join(
                    macro_dir, f"{payload.get('mesh') or doc_name}_recon.FCMacro")
                with open(macro_path, "w", encoding="utf-8") as fh:
                    fh.write(macro_text(plan))
                result["macro_file"] = ctx.project.rel(macro_path) or macro_path
            except Exception:  # noqa: BLE001 - the macro is a bonus, never a blocker
                result["macro_file"] = None
    # M8: the checkpoint — ALWAYS, whatever happened (nothing to repair, a refused repair, a failed
    # build): the state before and after repair bound to the mesh digests, with the outcome status.
    # It lives in the result; with a project it is also written next to the analysis evidence.
    try:
        checkpoint = _checkpoint_record(result, doc_name, payload)
    except Exception:  # noqa: BLE001 - the checkpoint is evidence, never a blocker
        checkpoint = {"note": "the checkpoint could not be assembled", "mode": result.get("mode")}
    result["checkpoint"] = checkpoint
    if getattr(ctx, "project", None) is not None:
        try:
            import time as _time

            ckpt_dir = ctx.project.path("analysis")
            os.makedirs(ckpt_dir, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(doc_name))[:80]
            ckpt_path = os.path.join(ckpt_dir, f"{safe}_recon_checkpoint.json")
            with open(ckpt_path, "w", encoding="utf-8") as fh:
                json.dump({**checkpoint, "written": _time.strftime("%Y-%m-%d %H:%M:%S")},
                          fh, indent=1, default=str)
            result["checkpoint_file"] = ctx.project.rel(ckpt_path) or ckpt_path
        except Exception:  # noqa: BLE001
            result["checkpoint_file"] = None
    # M11: the honest outcome with structured reasons, the eight-point failure report, the review list
    status = _outcome_status(result)
    result["outcome_status"] = status
    result["review"] = _review_items(result, status)
    if status["status"] == "FAILURE":
        result["failure_report"] = _failure_report(result, status)
    # M14: delivery on request — the built body as STEP and STL in the project's exports folder (each
    # file re-imported and compared). Never unasked; the FCStd is the user's save_document call.
    if (export == "exports" and result.get("mode", "parametric") == "parametric"
            and (result.get("build") or {}).get("success")):
        result["delivery"] = _deliver(ctx, doc_name, result["build"].get("body"))
    text = _render(result)
    rows = result.get("deviation") or []
    if rows and getattr(ctx, "project", None) is not None:
        try:
            from .tools_verify import _after_step, _persist, _ran_ids

            _persist(ctx, {"doc": doc_name, "fit_rows": rows, "fit_ran": True, "fail_rows": [],
                           "ran": _ran_ids(False, rows, True, [], {}),
                           "after_step": _after_step(ctx)}, doc_name)
        except Exception:  # noqa: BLE001 - persistence must never fail the reconstruction
            pass
    if result.get("error"):
        from .tools import ToolError

        raise ToolError(text)
    return text, None
