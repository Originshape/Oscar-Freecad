"""Typed, run-scoped uncertainties of one mesh reconstruction — the general form of the units and
the classification question: a DESIGN decision the measured geometry cannot settle (a bore that may
be through or blind, a measured diameter that may be a stock drill size, ...).

Pure python; no FreeCAD, no Qt. ``collect_*`` reads the worker's analysis state (the plan, the
nominal-snap log, the survey) and returns ``Uncertainty`` rows — only where the evidence leaves a
real choice: a measured fact is never asked for, and an inference is never turned into a confirmed
requirement on its own. ``resolve`` asks the rows one at a time through the ask_user transport,
validates every answer against the row's typed answer definition, brings it into the plan — a
parameter value directly, or a re-plan from the corrected reading of the evidence — re-validates the
plan and records what was decided, so the SAME reconstruction continues with a plan that carries the
user's decisions and an honest list of what is still an assumption.

The general schema — one record per uncertainty (``Uncertainty.to_record``): a stable id, the run
id, the source mesh digest, the topic, the feature identity, the question, the reason, the measured
value, the evidence, the candidate interpretations, the typed answer definition, the allowed values,
the affected FeaturePlan path, the plan revision the question was raised against, and whether a user
confirmation is required.

Answers come back through the real transport (``askwire.structured_answer``) and are read by one
typed answer definition per kind: boolean, single choice, multiple choice, a numeric dimension with
units, a numeric range, text, a confirmation, a structured feature selection. An answer that fails
its definition — or that was accepted for another chat or turn — is never applied and never
persisted; the same question is asked again with the reason.

A decision that was CONFIRMED for a mesh is kept in a ``DecisionStore`` keyed by the mesh digest and
by a digest of the evidence it answered, so the same mesh reuses it while a different mesh — or the
same mesh read differently — cannot. ``run.RunRegistry`` keeps a run whose call ended with questions
still pending for the next call of the same chat on the same mesh.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

MAX_ASKS_PER_ROW = 3          # an answer the row cannot read is asked again (with the reason), this often

SCHEMA_VERSION = 2            # the general uncertainty / decision record schema
ANSWER_TYPES = ("boolean", "single_choice", "multiple_choice", "number", "range", "text",
                "confirmation", "feature_selection")
CONFIRMED = ("applied", "kept")            # a decision the plan carries
SETTLED = ("applied", "kept", "declined")  # decided for this run; "declined" stays an assumption
RETENTION_S = 30 * 24 * 3600.0             # a durable decision is reused for this long, then asked again
MAX_DURABLE = 500                          # decisions kept in one store file (the oldest are dropped)
MAX_TEXT = 200                             # characters of one free-text answer
CSINK_FLAT_ANGLE_DEG = 140.0               # a "cone" flatter than this is within noise of a counterbore step
_EPS = 1e-6


class InvalidAnswer(ValueError):
    """An answer that does not satisfy the row's type (not a number, an unknown unit, out of range,
    a value that is not allowed, or an answer that belongs to another chat or turn)."""


# --------------------------------------------------------------------------- the record (11.1)


@dataclass
class Uncertainty:
    """One unresolved design decision and how an answer reaches the plan.

    ``options``: ``[{"label", "description", "likeliest", "value", "apply": [ops]}]`` — the likeliest
    (and first) option is always the reading the measured evidence supports. ``custom`` (optional):
    ``{"label", "unit", "min"?, "max"?, "apply": [ops]}`` for a typed value. An op is
    ``{"parameter": name}`` (the value becomes that plan parameter), ``{"evidence": hole_index,
    "set": {...}}`` / ``{"evidence_depth": hole_index}`` (the survey's reading of that hole is
    corrected and the plan is synthesised again from it).

    The general-schema fields are optional; ``bind`` fills them: the stable ``id`` (the same
    question of the same run), the durable ``key`` (the same evidence of the same mesh in any run),
    ``run_id``, ``source_mesh_digest``, ``feature`` (a content-derived identity of the feature) and
    the ``plan_revision`` the question was raised against."""

    topic: str
    target: str
    question: str
    reason: str
    measured: object
    options: list
    custom: dict | None = None
    kind: str = "choice"                 # "choice" | "number" | "range" | "text" | "multi": how a typed value is read
    evidence: dict = field(default_factory=dict)
    id: str | None = None                # stable within the run: hash(run, topic, feature, evidence)
    key: str | None = None               # durable: hash(mesh digest, topic, feature, evidence)
    run_id: str | None = None
    source_mesh_digest: str | None = None
    feature: str | None = None
    candidates: list | None = None       # candidate interpretations [{value, label, likeliest}]
    answer_type: str | None = None       # one of ANSWER_TYPES; None = derived (see resolved_answer_type)
    allowed_values: object = None        # what a valid answer may be; None = derived
    affected_plan_path: str | None = None
    plan_revision: str | None = None
    requires_confirmation: bool = False

    def resolved_answer_type(self) -> str:
        if self.answer_type:
            return self.answer_type
        return {"number": "number", "range": "range", "text": "text", "multi": "multiple_choice"}.get(
            self.kind, "confirmation" if self.requires_confirmation else "single_choice")

    def feature_identity(self) -> str:
        return self.feature or self.target

    def candidates_list(self) -> list:
        if self.candidates is not None:
            return list(self.candidates)
        return [{"value": o.get("value"), "label": o.get("label"), "likeliest": bool(o.get("likeliest"))}
                for o in self.options]

    def allowed(self) -> dict:
        """What a valid answer may be: the option values, how many may be chosen, the typed entry."""
        out = {"option_values": [o.get("value") for o in self.options]}
        if self.resolved_answer_type() in ("multiple_choice", "feature_selection"):
            out["min_selected"] = int((self.custom or {}).get("min_selected", 1))
            out["max_selected"] = int((self.custom or {}).get(
                "max_selected", len((self.custom or {}).get("features") or self.options)))
        if self.custom:
            out["custom"] = {k: self.custom[k] for k in (
                "unit", "min", "max", "format", "min_length", "max_length", "features", "multiple")
                if k in self.custom}
        return out

    def plan_path(self) -> str:
        if self.affected_plan_path:
            return self.affected_plan_path
        return (f"plan.parameters[{self.target}]"
                if self.topic in ("hole_nominal_diameter", "nominal_length")
                else f"plan.features[{self.target}]")

    def to_record(self) -> dict:
        """The general schema (11.1) as one JSON-able record."""
        return {"schema": SCHEMA_VERSION, "id": self.id, "run_id": self.run_id,
                "source_mesh_digest": self.source_mesh_digest, "topic": self.topic,
                "feature": self.feature_identity(), "question": self.question, "reason": self.reason,
                "measured": self.measured, "evidence": copy.deepcopy(self.evidence),
                "candidates": self.candidates_list(), "answer_type": self.resolved_answer_type(),
                "allowed_values": self.allowed(), "affected_plan_path": self.plan_path(),
                "plan_revision": self.plan_revision,
                "requires_confirmation": bool(self.requires_confirmation)}


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def plan_revision(plan) -> "str | None":
    """The revision of a plan: a digest of its whole content (the formula ``run.finish`` records)."""
    if not isinstance(plan, dict):
        return None
    return hashlib.sha256(_canonical(plan).encode("utf-8")).hexdigest()[:16]


def evidence_digest(evidence: dict) -> str:
    return hashlib.sha256(_canonical(evidence or {}).encode("utf-8")).hexdigest()[:16]


def uncertainty_id(run_id, topic, feature, digest: str) -> str:
    return hashlib.sha256("|".join(("uncertainty", str(run_id or ""), str(topic), str(feature),
                                    digest)).encode("utf-8")).hexdigest()[:20]


def decision_key(mesh_digest, topic, feature, digest: str) -> str:
    return hashlib.sha256("|".join(("decision", str(mesh_digest or ""), str(topic), str(feature),
                                    digest)).encode("utf-8")).hexdigest()[:24]


def bind(rows: list, *, run_id=None, source_mesh_digest=None, plan=None) -> list:
    """Fill the general-schema identity of every row in place. ``source_mesh_digest`` and ``plan``
    default to what the state carries, so the same evidence of the same mesh gets the same ``key``
    in every run and the same ``id`` within one run."""
    revision = plan_revision(plan)
    for row in rows:
        if not row.feature:
            row.feature = row.target
        row.run_id = row.run_id or run_id
        row.source_mesh_digest = row.source_mesh_digest or source_mesh_digest
        row.plan_revision = row.plan_revision or revision
        digest = evidence_digest(row.evidence)
        row.id = uncertainty_id(row.run_id, row.topic, row.feature, digest)
        row.key = decision_key(row.source_mesh_digest, row.topic, row.feature, digest)
    return rows


# --------------------------------------------------------------------------- small readers


def _as_number(value):
    """A finite number, or None (booleans and text are not measurements)."""
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        try:
            value = value.item()
        except (AttributeError, ValueError):
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _vec3(value):
    try:
        out = [float(v) for v in (value if value is not None else ())]
    except (TypeError, ValueError):
        return None
    return out if len(out) == 3 else None


def _unit(vec):
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm > 1e-12 else None


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _bore(hole: dict) -> str:
    """Content-derived identity of a bore — where it is and how wide it is: the same for the same
    mesh in any run, whatever the survey's order."""
    center = _vec3(hole.get("center")) or [0.0, 0.0, 0.0]
    return "bore(%.2f,%.2f,%.2f;r%.3f)" % (center[0], center[1], center[2],
                                           _as_number(hole.get("radius")) or 0.0)


def _sigma(survey) -> float:
    return _as_number(((survey or {}).get("quality") or {}).get("sigma_mm")) or 0.0


def _holes(survey) -> list:
    return [h for h in ((survey or {}).get("holes") or []) if isinstance(h, dict)]


def _has_hole_feature(plan) -> bool:
    return any(isinstance(f, dict) and f.get("op") == "hole" for f in (plan or {}).get("features") or [])


def _where(hole) -> str:
    center = _vec3(hole.get("center")) or [0.0, 0.0, 0.0]
    return "(%g, %g, %g) mm" % tuple(round(v, 3) + 0.0 for v in center)


def _unfloored(hole: dict) -> bool:
    """The recogniser found no trustworthy floor for this blind bore (``collect_unfloored_blind_holes``)."""
    basis = str(hole.get("depth_basis") or "")
    return not (basis.startswith("entry face to floor plane") and hole.get("confidence") == "high")


def _is_user(spec) -> bool:
    return isinstance(spec, dict) and (spec.get("source") or {}).get("kind") == "user_requirement"


# --------------------------------------------------------------------------- collectors


def collect_nominal_diameters(plan: dict, nominal_snaps: list) -> list[Uncertainty]:
    """Hole diameters that sit within the noise band of a stock drill size.

    ``intent.apply_nominals`` only SUGGESTS a drill size for a measured bore (it never forces one: a
    worn drill or a non-stock size is real). A suggestion inside the evidence band is a design
    question the scan cannot answer, so it is asked once per distinct (measured, nominal) pair; one
    outside the band is not the stock size and is never asked about."""
    from .intent import SIGMA_BAND

    groups: dict[tuple, list[str]] = {}
    evidence: dict[tuple, dict] = {}
    for snap in nominal_snaps or ():
        if snap.get("role") != "diameter" or snap.get("applied"):
            continue
        measured, nominal, ratio = snap.get("measured"), snap.get("nominal"), snap.get("sigma_ratio")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (measured, nominal)):
            continue
        if not isinstance(ratio, (int, float)) or float(ratio) > SIGMA_BAND:
            continue
        key = (round(float(measured), 3), round(float(nominal), 3))
        groups.setdefault(key, []).append(str(snap.get("param")))
        evidence[key] = {"sigma_ratio": float(ratio), "delta": round(abs(measured - nominal), 5)}
    rows = []
    for (measured, nominal), names in sorted(groups.items()):
        names = sorted(n for n in names if n in (plan.get("parameters") or {}))
        if not names:
            continue
        rows.append(Uncertainty(
            topic="hole_nominal_diameter", target="+".join(names), kind="number",
            question=(f"Use a standard drill size for the {len(names)} hole dimension(s) that "
                      f"measure Ø{measured:g} mm?"),
            reason=(f"each measures Ø{measured:g} mm — {evidence[(measured, nominal)]['delta']:.3g} mm "
                    f"from the standard Ø{nominal:g} mm drill, inside the scan's noise band, so it "
                    "may be that stock size"),
            measured=f"Ø{measured:g} mm measured",
            options=[
                {"label": f"Ø{measured:g} mm (as measured)", "likeliest": True, "value": measured,
                 "description": "keep the measured bore diameter", "apply": []},
                {"label": f"Ø{nominal:g} mm (standard drill)", "likeliest": False, "value": float(nominal),
                 "description": "the design-intent size; the model is built with it and measured "
                                "against the scan again", "apply": [{"parameter": n} for n in names]},
            ],
            custom={"label": "Another diameter", "unit": "mm", "min": 0.1, "max": 5000.0,
                    "apply": [{"parameter": n} for n in names]},
            feature=f"plan.parameters[{' + '.join(names)}]",
            evidence={"parameters": names, "measured": measured, "nominal": nominal,
                      **evidence[(measured, nominal)]}))
    return rows


def collect_unfloored_blind_holes(plan: dict, survey: dict) -> list[Uncertainty]:
    """Bores the scan shows as blind WITHOUT a measured floor.

    ``recognize`` calls a bore blind when it finds fewer than two exit faces. When a floor plane was
    measured at the bottom the evidence settles it; when only the wall was seen the depth is an
    estimate and the bore may continue through a face the scan did not capture — a material choice
    the user can settle and the mesh cannot."""
    if not _has_hole_feature(plan):
        return []
    rows = []
    for index, hole in enumerate(_holes(survey)):
        if hole.get("kind") != "blind" or hole.get("through") or hole.get("user_confirmed"):
            continue
        if not _unfloored(hole):
            continue
        depth = _as_number(hole.get("depth"))
        radius = _as_number(hole.get("radius"))
        if depth is None or radius is None:
            continue
        basis = str(hole.get("depth_basis") or "")
        why = ("no floor plane was measured at the bottom of this bore — the scan shows only its "
               f"wall, {depth:g} mm long" if not basis.startswith("entry face") else
               "the floor of this bore is not clearly measured")
        if hole.get("dimension_basis"):
            why += "; and repair changed or created the wall it was measured from"
        rows.append(Uncertainty(
            topic="hole_through_or_blind", target=f"survey.holes[{index}]",
            question=f"Is the Ø{2 * radius:g} mm bore at {_where(hole)} through or blind?",
            reason=why + "; it may continue out of a face the scan did not capture",
            measured=f"wall {depth:g} mm, no floor seen",
            options=[
                {"label": f"Blind, {depth:g} mm deep (as measured)", "likeliest": True, "value": "blind",
                 "description": "what the scan shows: a bore that stops", "apply": []},
                {"label": "Through hole", "likeliest": False, "value": "through",
                 "description": "it continues out of the far face",
                 "apply": [{"evidence": index, "set": {"through": True}}]},
            ],
            custom={"label": "Blind with another depth", "unit": "mm", "min": 0.05, "max": 100000.0,
                    "apply": [{"evidence_depth": index}]},
            evidence={"hole_index": index, "depth": depth, "radius": radius,
                      "depth_basis": basis or None, "confidence": hole.get("confidence"),
                      "bores": {str(index): _bore(hole)}}))
    return rows


def collect_pattern_breaks(plan: dict, survey: dict) -> list[Uncertainty]:
    """F1 (PART 7): collinear same-size holes whose pitch spread fails the pattern gate.

    The planner records each break in ``survey["pattern_breaks"]``; the question offers the
    measured reading (individual holes — nothing forced onto weak evidence) or a pattern
    with the mean pitch, which re-plans the group as one native linear pattern with the
    user's pitch."""
    if isinstance(survey.get("pattern"), dict):
        return []                # already answered: the survey carries the confirmed reading
    rows = []
    for index, brk in enumerate(survey.get("pattern_breaks") or []):
        members = [int(i) for i in brk.get("holes") or []]
        if len(members) < 3:
            continue
        spacing = _as_number(brk.get("spacing"))
        if spacing is None or spacing <= 0:
            continue
        n = len(members)
        rows.append(Uncertainty(
            topic="hole_pattern", target=f"survey.pattern_breaks[{index}]",
            question=f"{n} collinear holes with a {spacing:g} mm mean pitch that is not "
                     "regular within the measurement gate — a repeating row?",
            reason=f"the hole-to-hole pitch varies by {brk.get('spread'):g} mm; the pattern "
                   "gate needs a regular pitch, and the mesh alone cannot tell intent",
            measured=f"pitch {spacing:g} mm ± {brk.get('spread'):g} mm over {n} holes",
            options=[
                {"label": "Individual holes (as measured)", "likeliest": True, "value": "individual",
                 "description": "nothing is forced onto weak evidence", "apply": []},
                {"label": f"Linear pattern, {spacing:g} mm pitch", "likeliest": False, "value": "pattern",
                 "description": "one native LinearPattern with the mean pitch",
                 "apply": [{"survey_set": {"pattern": {"members": members, "spacing": spacing}}}]},
            ],
            custom={"label": "Linear pattern with another pitch", "unit": "mm", "min": 0.5,
                    "max": 10000.0,
                    "apply": [{"survey_set": {"pattern": {"members": members, "spacing": "$value"}}}]},
            evidence={"pattern_index": index, "holes": members, "spacing": spacing,
                      "spread": brk.get("spread")}))
    return rows


def collect_boundary_open_pockets(plan: dict, survey: dict) -> list[Uncertainty]:
    """F2 (PART 7): a recess that opens at the scan's boundary face may be a through slot.

    The planner flags pockets whose opening is the frame's origin face (``opens_at_boundary``):
    a one-sided scan would not have captured the exit, if there is one. The measured depth is
    the honest default; the answer can make the cut a through slot."""
    rows = []
    for feat in plan.get("features") or []:
        if feat.get("op") != "pocket" or not feat.get("opens_at_boundary"):
            continue
        pid = str(feat.get("id"))
        depth_param = feat.get("depth")
        depth = None
        if isinstance(depth_param, str):
            depth = _as_number(((plan.get("parameters") or {}).get(depth_param) or {}).get("value"))
        options = [
            {"label": (f"Blind, {depth:g} mm deep (as measured)" if depth is not None
                       else "Blind (as measured)"), "likeliest": True, "value": "blind",
             "description": "what the scan shows: a recess that stops", "apply": []},
            {"label": "Cut through (a slot)", "likeliest": False, "value": "through",
             "description": "it continues out of the far face",
             "apply": [{"feature_edit": {"id": pid,
                                         "set": {"through": True, "opens_at_boundary": None,
                                                 "depth": None}}}]},
        ]
        custom = None
        if depth is not None and isinstance(depth_param, str):
            custom = {"label": "Blind with another depth", "unit": "mm", "min": 0.05,
                      "max": 100000.0, "apply": [{"parameter": depth_param}]}
        rows.append(Uncertainty(
            topic="pocket_through_or_blind", target=f"plan.features[{pid}]",
            question=f"Is the recess '{pid}' a through slot or blind?",
            reason="the recess opens at the face the scan anchored on — the exit, if there "
                   "is one, was not captured; the mesh cannot tell",
            measured=(f"{depth:g} mm deep (opens at the scan's boundary face)" if depth is not None
                      else "opens at the scan's boundary face"),
            options=options, custom=custom,
            evidence={"pocket_id": pid, "depth": depth, "opens_at_boundary": True}))
    return rows


def collect_ambiguous_cylinders(plan: dict, survey: dict) -> list[Uncertainty]:
    """F3 (PART 7): a cylinder wall that half faces its axis and half away (a bore with a
    locally flipped capture, a reflected wall) — bore or boss is a material choice.

    ``recognize`` records the wall's away-share in ``survey["ambiguous_cylinders"]`` and still
    makes the cylinder a hole candidate: the measured reading (a bore — it is drilled) is the
    default; the answer can keep the protrusion unmodelled (reported, not drilled)."""
    if not _has_hole_feature(plan):
        return []
    rows = []
    holes = _holes(survey)
    for entry in survey.get("ambiguous_cylinders") or []:
        hi = entry.get("hole_index")
        if hi is None or not (0 <= int(hi) < len(holes)):
            continue
        hole = holes[int(hi)]
        if hole.get("user_confirmed") or hole.get("role"):
            continue                    # already answered (a role is set) or user-confirmed
        radius = _as_number(hole.get("radius"))
        if radius is None:
            continue
        share = _as_number(entry.get("away_share"))
        if share is None:
            continue
        rows.append(Uncertainty(
            topic="bore_or_boss", target=f"survey.holes[{hi}]",
            question=f"Is the Ø{2 * radius:g} mm cylinder at {_where(hole)} a bore or a boss?",
            reason=f"{share * 100:.0f} % of its wall facets face away from the axis and "
                   f"{100 - share * 100:.0f} % face it — the wall disagrees with itself; "
                   "whether the material lies inside (a boss) or outside (a bore) is a "
                   "material choice",
            measured=f"away-share {share:.2f}",
            options=[
                {"label": "Bore (drill it, as measured)", "likeliest": True, "value": "bore",
                 "description": "the reading the recognition kept", "apply": []},
                {"label": "Boss (a protrusion: leave it)", "likeliest": False, "value": "boss",
                 "description": "the cylinder is material, not a hole — reported, not drilled",
                 "apply": [{"evidence": int(hi), "set": {"role": "boss"}}]},
            ],
            evidence={"hole_index": int(hi), "away_share": share,
                      "bores": {str(int(hi)): _bore(hole)}}))
    return rows


def collect_datum_ambiguities(plan: dict, meta: dict) -> list[Uncertainty]:
    """F4 (PART 7): the 3-2-1 datum proposal is a PROPOSAL — when two planes of nearly equal
    area compete for primary, the choice is confirmed, not measured. The answer is recorded
    in the report (``meta["datums"]["user"]``); it changes no geometry, by design: the
    construction frame is measured, and the record says which datum the user stands behind."""
    datums = (meta or {}).get("datums") or {}
    notes = [str(a) for a in datums.get("ambiguities") or []]
    if not notes or datums.get("user"):
        return []
    if datums.get("rotational_symmetry") or datums.get("mirror_symmetry"):
        return []        # the part's own symmetry settles the choice: not the user's to make
    return [Uncertainty(
        topic="datum_frame", target="meta.datums",
        question="The 3-2-1 datum frame is ambiguous — keep the proposed primary plane?",
        reason="; ".join(notes[:2]),
        measured="two planes of nearly equal area compete for the primary datum",
        options=[
            {"label": "Keep the proposed frame", "likeliest": True, "value": "keep",
             "description": "the largest plane, flipped away from the material",
             "apply": [{"meta_note": {"key": "datums.user",
                                      "value": {"choice": "keep",
                                                "note": "user-confirmed proposal"}}}]},
            {"label": "The alternative primary plane", "likeliest": False, "value": "alternative",
             "description": "recorded in the report as the user's datum choice (the "
                            "construction frame is measured and does not change)",
             "apply": [{"meta_note": {"key": "datums.user",
                                      "value": {"choice": "alternative",
                                                "note": "the user prefers the second plane "
                                                        "as primary"}}}]},
        ],
        evidence={"ambiguities": notes})]


def collect_untrusted_blind_depths(plan: dict, survey: dict) -> list[Uncertainty]:
    """Blind bores whose measured depth rests on repair-synthesized evidence.

    ``recognize`` marks a bore ``dimension_basis`` when the wall it was measured from was changed or
    created by repair (evidence synthetic / mixed): the number is not a measurement of the scan, so
    the depth — and whether the bore stops at all — is the user's to say. A cleanly measured floor is
    never asked about; a bore without a measured floor is asked by ``collect_unfloored_blind_holes``."""
    if not _has_hole_feature(plan):
        return []
    rows = []
    for index, hole in enumerate(_holes(survey)):
        basis = str(hole.get("dimension_basis") or "")
        if (hole.get("kind") != "blind" or hole.get("through") or hole.get("user_confirmed")
                or not basis or _unfloored(hole)):
            continue
        depth, radius = _as_number(hole.get("depth")), _as_number(hole.get("radius"))
        if depth is None or radius is None:
            continue
        rows.append(Uncertainty(
            topic="hole_blind_depth", target=f"survey.holes[{index}]", kind="number",
            question=f"What is the depth of the Ø{2 * radius:g} mm blind bore at {_where(hole)}?",
            reason=(f"its measured depth of {depth:g} mm comes from walls that repair changed or "
                    f"created ({basis.split(' — ')[0]}), so the scan does not settle it"),
            measured=f"{depth:g} mm (synthetic-influenced measurement)",
            options=[
                {"label": f"{depth:g} mm (as measured)", "likeliest": True, "value": depth,
                 "description": "keep the depth the repaired walls gave", "apply": []},
                {"label": "It is a through hole", "likeliest": False, "value": "through",
                 "description": "the floor may be repair geometry: the bore continues out of the far face",
                 "apply": [{"evidence": index, "set": {"through": True}}]},
            ],
            custom={"label": "The true depth", "unit": "mm", "min": 0.05, "max": 100000.0,
                    "apply": [{"evidence_depth": index}]},
            evidence={"hole_index": index, "depth": depth, "radius": radius,
                      "dimension_basis": basis, "bores": {str(index): _bore(hole)}}))
    return rows


def _position_frame(plan: dict):
    """The frame the planner measures positions in. The base sketch is recentred on the measured
    section (its origin IS the plate's centre) and positions are measured from the frame's base
    origin, which a plain hole's own sketch plane carries: ``origin = base + x·u + y·v``. Returns
    ``{"u", "v", "base_u", "base_v", "c_u", "c_v"}`` (in-plane coordinates: point·axis − base·axis),
    or None when the plan does not expose both."""
    features = [f for f in (plan.get("features") or []) if isinstance(f, dict)]
    base = next((f for f in features if f.get("op") == "sketch"
                 and (f.get("profile") or {}).get("shape") == "rectangle"), None)
    if base is None:
        return None
    plane = base.get("plane") or {}
    normal, x_dir, origin = _vec3(plane.get("normal")), _vec3(plane.get("x_dir")), _vec3(plane.get("origin"))
    if not normal or not x_dir or not origin:
        return None
    n, u = _unit(normal), _unit(x_dir)
    if not n or not u:
        return None
    v = _cross(n, u)
    for feat, x, y, _width in _plain_holes(plan):
        here = _vec3((feat.get("plane") or {}).get("origin"))
        if not here:
            continue
        frame = {"u": u, "v": v,
                 "base_u": sum(here[k] * u[k] for k in range(3)) - x,
                 "base_v": sum(here[k] * v[k] for k in range(3)) - y}
        frame["c_u"] = sum(origin[k] * u[k] for k in range(3)) - frame["base_u"]
        frame["c_v"] = sum(origin[k] * v[k] for k in range(3)) - frame["base_v"]
        return frame
    return None


def _at(frame: dict, point) -> "tuple[float, float]":
    """A world point's in-plane position, in the coordinates the plan measures positions in."""
    point = _vec3(point)
    if point is None:
        return (math.inf, math.inf)
    return (sum(point[k] * frame["u"][k] for k in range(3)) - frame["base_u"],
            sum(point[k] * frame["v"][k] for k in range(3)) - frame["base_v"])


def _plain_holes(plan: dict) -> list:
    """``(feature, x, y, diameter)`` of every hole feature that carries its own measured position:
    the prismatic planner writes a plain hole with the numeric position ``(0, 0)`` and places its
    sketch plane at the bore; the measured position is in ``hole_x{i}`` / ``hole_y{i}``. A bolt-circle
    original (``position.x`` is a pattern parameter) and a pattern member do not qualify."""
    params = plan.get("parameters") or {}
    out = []
    for feat in plan.get("features") or []:
        pos = feat.get("position") if isinstance(feat, dict) else None
        match = re.fullmatch(r"hole_(\d+)", str((feat or {}).get("id") or ""))
        if not isinstance(feat, dict) or feat.get("op") != "hole" or not match \
                or any(isinstance((pos or {}).get(key), str) for key in ("x", "y")):
            continue
        x = _as_number((params.get(f"hole_x{match.group(1)}") or {}).get("value"))
        y = _as_number((params.get(f"hole_y{match.group(1)}") or {}).get("value"))
        bore = _as_number((params.get(feat.get("diameter")) or {}).get("value"))   # a diameter
        if x is not None and y is not None and bore:
            out.append((feat, x, y, bore))
    return out


def collect_counterbore_or_pocket(plan: dict, survey: dict) -> list[Uncertainty]:
    """A round pocket concentric with a hole: the hole's counterbore, or a separate pocket?

    A counterbored hole and a through (or blind) hole with a coaxial round pocket are the same shape.
    When the recogniser sees the two coaxial cylinders it emits a hole with its counterbore and
    nothing is asked; when it does not — the step was read on its own — ``reconstruct`` emits the
    hole and a native Pocket of the measured circular opening, and only the designer can say which
    was meant. Only a CIRCULAR pocket centred on a hole's axis, wider than the hole, whose hole is
    still a plain bore, is asked about: a pocket of any other shape or place is a pocket by the
    evidence."""
    features = [f for f in (plan.get("features") or []) if isinstance(f, dict)]
    params = plan.get("parameters") or {}
    by_id = {f.get("id"): f for f in features}
    pockets = []
    for feat in features:
        if feat.get("op") != "pocket" or feat.get("through"):
            continue
        sketch = by_id.get(feat.get("sketch")) or {}
        profile = sketch.get("profile") or {}
        if profile.get("shape") != "circle":
            continue
        diameter = _as_number((params.get(profile.get("diameter")) or {}).get("value"))
        depth = _as_number((params.get(feat.get("depth")) or {}).get("value"))
        origin = _vec3((sketch.get("plane") or {}).get("origin"))
        if diameter and depth and origin:
            pockets.append((str(feat.get("id")), diameter, depth, origin))
    frame = _position_frame(plan) if pockets else None
    if frame is None:
        return []
    holes = _holes(survey)
    placed = [(i, _at(frame, h.get("center"))) for i, h in enumerate(holes)]
    rows, asked = [], set()
    for pocket, diameter, depth, origin in pockets:
        px, py = _at(frame, origin)
        under = next(((feat, x, y, width) for feat, x, y, width in _plain_holes(plan)
                      if math.hypot(x - px, y - py) <= max(0.05, 0.01 * diameter)
                      and diameter >= 1.15 * width), None)
        if under is None:
            continue
        _feat, x, y, bore = under
        index = next((i for i, (hx, hy) in placed if i not in asked
                      and not holes[i].get("user_confirmed") and holes[i].get("kind") != "counterbore"
                      and math.hypot(hx - x, hy - y) <= 0.05
                      and abs((_as_number(holes[i].get("radius")) or 0.0) - bore / 2.0) <= 0.02 * (bore / 2.0)),
                     None)
        if index is None:
            continue          # the bore under the pocket is not a plain surveyed bore: nothing is asked
        asked.add(index)
        hole = holes[index]
        reading = {"kind": "counterbore", "countersink": None,
                   "counterbore": {"diameter": round(diameter, 3), "depth": round(depth, 3)},
                   "entry_point": [round(v, 4) for v in origin]}
        rows.append(Uncertainty(
            topic="counterbore_or_pocket", target=f"survey.holes[{index}]",
            question=(f"A round Ø{diameter:g} mm pocket {depth:g} mm deep sits concentric with the "
                      f"Ø{bore:g} mm {'through hole' if hole.get('through') else 'blind bore'} at "
                      f"{_where(hole)}. Is the pocket that hole's counterbore, or a separate pocket?"),
            reason=("a counterbored hole and a hole with a coaxial round pocket are the same geometry, "
                    "so the scan cannot tell which the designer meant"),
            measured=f"Ø{bore:g} mm hole under a Ø{diameter:g} × {depth:g} mm round pocket ({pocket})",
            options=[
                {"label": "A separate pocket (as planned)", "likeliest": True, "value": "pocket",
                 "description": "what the plan builds now: the hole, and a native pocket of the measured "
                                "opening", "apply": []},
                {"label": "The hole's counterbore", "likeliest": False, "value": "counterbore",
                 "description": "one native hole feature with its counterbore",
                 "apply": [{"evidence": index, "set": reading}]},
            ],
            custom={"label": "A counterbore of another depth", "unit": "mm", "min": 0.05, "max": 100000.0,
                    "apply": [{"evidence": index, "set": {
                        **reading, "counterbore": {"diameter": round(diameter, 3), "depth": "$value"}}}]},
            evidence={"hole_index": index, "pocket": pocket, "recess_diameter": diameter,
                      "recess_depth": depth, "bores": {str(index): _bore(hole)}}))
    return rows


def collect_shallow_countersinks(plan: dict, survey: dict) -> list[Uncertainty]:
    """A "countersink" whose cone is too shallow to tell from a flat counterbore step.

    ``recognize`` accepts a cone at a bore entry as a countersink when it beats a sphere fit — it
    never compares the cone with the flat annulus of a counterbore. A cone flatter than any standard
    countersink, or one whose height sits inside the scan's noise, is indistinguishable from a step:
    the designer can say which it is. A standard-angle cone of real depth is never asked about."""
    if not _has_hole_feature(plan):
        return []
    sigma = _sigma(survey)
    rows = []
    for index, hole in enumerate(_holes(survey)):
        cut = hole.get("countersink")
        if hole.get("kind") != "countersink" or not isinstance(cut, dict) or hole.get("user_confirmed"):
            continue
        radius = _as_number(hole.get("radius"))
        diameter, angle = _as_number(cut.get("diameter")), _as_number(cut.get("angle"))
        if radius is None or not diameter or not angle or not 0 < angle < 180 or diameter <= 2 * radius:
            continue
        height = (diameter / 2.0 - radius) / math.tan(math.radians(angle / 2.0))
        flat = angle >= CSINK_FLAT_ANGLE_DEG
        in_noise = bool(sigma) and height <= 3.0 * sigma
        if not flat and not in_noise:
            continue                          # a real cone: the evidence settles it
        why = (f"its {angle:g}° included angle is flatter than any standard countersink (82°–120°): "
               "the scan cannot tell a shallow cone from a flat counterbore step" if flat else
               f"the cone is only {height:.2f} mm deep — inside the scan's noise (σ {sigma:g} mm) — "
               "so it cannot be told from a flat counterbore step")
        rows.append(Uncertainty(
            topic="countersink_or_counterbore", target=f"survey.holes[{index}]",
            question=(f"The Ø{2 * radius:g} mm bore at {_where(hole)} opens into a shallow Ø{diameter:g} mm "
                      f"flare {height:.2f} mm deep ({angle:g}° included). Is that a countersink or a "
                      "counterbore?"),
            reason=why,
            measured=f"Ø{diameter:g} mm flare, {height:.2f} mm deep, {angle:g}°",
            options=[
                {"label": f"Countersink, {angle:g}° (as measured)", "likeliest": True, "value": "countersink",
                 "description": "keep the measured cone", "apply": []},
                {"label": f"Counterbore Ø{diameter:g} × {height:.2f} mm", "likeliest": False,
                 "value": "counterbore", "description": "a flat-bottomed step of the measured opening",
                 "apply": [{"evidence": index, "set": {
                     "kind": "counterbore", "countersink": None,
                     "counterbore": {"diameter": round(diameter, 3), "depth": round(height, 3)}}}]},
            ],
            evidence={"hole_index": index, "diameter": diameter, "angle": angle,
                      "cone_height": round(height, 4), "sigma_mm": sigma or None,
                      "bores": {str(index): _bore(hole)}}))
    return rows


_LENGTH_NAMES = re.compile(r"^(?:pocket\d+_(?:l|w|d|dp)|pad\d+_(?:len|wid|t)|pat\d+_pitch)$")
_FRIENDLY = {"dp": "depth", "l": "length", "w": "width", "d": "diameter", "t": "thickness",
             "len": "length", "wid": "width", "pitch": "pitch"}


def _friendly(name: str) -> str:
    head, _, tail = name.rpartition("_")
    return f"{re.sub(r'(?<=[A-Za-z])(?=[0-9])', ' ', head)} {_FRIENDLY.get(tail, tail)}"


def collect_unsnapped_nominal_lengths(plan: dict, survey: dict) -> list[Uncertainty]:
    """Pocket, pad and pattern-pitch sizes the engine's nominal rule does not reach.

    ``intent.apply_nominals`` snaps plate sizes and bore depths inside the noise band and leaves
    positions alone, but it has no rule for pocket / pad sizes and pattern pitch: those keep their
    measured value even when they sit within the band of a coarse nominal. That is the same
    measured-or-nominal question the drill sizes pose, asked once per distinct (measured, nominal)
    pair. Without a noise estimate nothing is asked: an exact measurement has nothing to be worn from."""
    from .intent import SIGMA_BAND, length_candidate

    sigma = _sigma(survey)
    if not sigma:
        return []
    groups: dict[tuple, list[str]] = {}
    evidence: dict[tuple, dict] = {}
    for name, spec in (plan.get("parameters") or {}).items():
        if not _LENGTH_NAMES.match(name) or not isinstance(spec, dict) or _is_user(spec):
            continue
        value = _as_number(spec.get("value"))
        if value is None:
            continue
        got = length_candidate(value, sigma)
        if not got:
            continue
        nominal, delta, ratio = got
        key = (round(value, 4), round(float(nominal), 4))
        groups.setdefault(key, []).append(name)
        evidence[key] = {"sigma_ratio": round(float(ratio), 3), "delta": round(delta, 5)}
    rows = []
    for (measured, nominal), names in sorted(groups.items()):
        names = sorted(names)
        rows.append(Uncertainty(
            topic="nominal_length", target="+".join(names), kind="number",
            question=(f"Use the nominal size for the {len(names)} dimension(s) that measure "
                      f"{measured:g} mm ({', '.join(_friendly(n) for n in names)})?"),
            reason=(f"each measures {measured:g} mm — {evidence[(measured, nominal)]['delta']:.3g} mm from "
                    f"the nominal {nominal:g} mm, inside the scan's noise band ({SIGMA_BAND:g} σ); the "
                    "engine snaps no dimension of this kind on its own"),
            measured=f"{measured:g} mm measured",
            options=[
                {"label": f"{measured:g} mm (as measured)", "likeliest": True, "value": measured,
                 "description": "keep the measured size", "apply": []},
                {"label": f"{nominal:g} mm (nominal)", "likeliest": False, "value": float(nominal),
                 "description": "the design-intent size; the model is built with it and measured "
                                "against the scan again", "apply": [{"parameter": n} for n in names]},
            ],
            custom={"label": "Another size", "unit": "mm", "min": 0.01, "max": 100000.0,
                    "apply": [{"parameter": n} for n in names]},
            feature=f"plan.parameters[{' + '.join(names)}]",
            evidence={"parameters": names, "measured": measured, "nominal": nominal,
                      "sigma_mm": sigma, **evidence[(measured, nominal)]}))
    return rows


def collect_hole_symmetry(plan: dict, survey: dict) -> list[Uncertainty]:
    """Hole pairs that miss exact mirror symmetry by less than the scan's noise.

    Positions are measured, never snapped (``intent``: no design convention), so two holes that are
    mirror images of each other within the noise band may be symmetric by design or simply noisy:
    the scan cannot tell. Each pair is offered; a confirmed pair's two surveyed centres are moved to
    exact symmetry (each by half the miss) and the plan is made again from them — the planner then
    writes the position into the parameters AND into the hole's sketch plane, which is what places
    the built hole (a parameter alone would move the sheet and not the model). Exactly symmetric
    pairs, pairs further off than the band, a scan without a noise estimate, a plan whose centre
    cannot be read, and bores the survey does not name are never asked about."""
    from .intent import SIGMA_BAND

    sigma = _sigma(survey)
    frame = _position_frame(plan) if sigma else None
    if frame is None:
        return []
    c_u, c_v, u, v = frame["c_u"], frame["c_v"], frame["u"], frame["v"]
    params = plan.get("parameters") or {}
    length = _as_number((params.get("plate_len") or {}).get("value"))
    width = _as_number((params.get("plate_wid") or {}).get("value"))
    holes = _holes(survey)
    where = [_at(frame, h.get("center")) for h in holes]
    placed = []
    for feat, x, y, _width in _plain_holes(plan):
        name = str(feat.get("id"))
        if length and width and not (abs(x - c_u) < 0.5 * length and abs(y - c_v) < 0.5 * width):
            return []                 # the centre does not describe this plan: nothing is asked
        number = name[5:]
        if any(_is_user(params.get(f"{axis}{number}")) for axis in ("hole_x", "hole_y")):
            continue                  # already the user's number
        index = next((i for i, (hx, hy) in enumerate(where)
                      if not holes[i].get("position_confirmed") and math.hypot(hx - x, hy - y) <= 0.05), None)
        if index is None:
            continue                  # the survey does not name this bore: its position cannot be corrected
        placed.append((name, index, x, y, where[index]))
    band = SIGMA_BAND * sigma
    pairs = {"u": [], "v": []}
    for a in range(len(placed)):
        for b in range(a + 1, len(placed)):
            (id_a, _ia, xa, ya, _sa), (id_b, _ib, xb, yb, _sb) = placed[a], placed[b]
            for axis, along, across in (("u", abs(xa + xb - 2 * c_u), abs(ya - yb)),
                                        ("v", abs(ya + yb - 2 * c_v), abs(xa - xb))):
                miss = max(along, across)
                if _EPS < miss <= band:
                    pairs[axis].append((a, b, miss))
    rows = []
    for axis in ("u", "v"):
        found = pairs[axis]
        for start in range(0, len(found), 3):
            chunk = found[start:start + 3]
            # the measured reading leads, as on every card; a pair is picked by its button or typed
            # by its number (the value), so "1, 2" names pairs, never the leading "None"
            options = [{"label": "None — keep the measured positions", "likeliest": True,
                        "value": "none", "exclusive": True, "apply": [],
                        "description": "the misses are noise or the design: every hole stays where it "
                                       "measured"}]
            members, names, bores = [], [], {}
            for number, (a, b, miss) in enumerate(chunk, start=1):
                (id_a, ia, xa, ya, (sxa, sya)), (id_b, ib, xb, yb, (sxb, syb)) = placed[a], placed[b]
                if axis == "u":
                    half = abs(xb - xa) / 2.0
                    first = c_u - half if xa <= xb else c_u + half
                    targets = ((first, (ya + yb) / 2.0), (2 * c_u - first, (ya + yb) / 2.0))
                    starts = ((sxa, sya), (sxb, syb))
                else:
                    half = abs(yb - ya) / 2.0
                    first = c_v - half if ya <= yb else c_v + half
                    targets = (((xa + xb) / 2.0, first), ((xa + xb) / 2.0, 2 * c_v - first))
                    starts = ((sxa, sya), (sxb, syb))
                ops = []
                for index, (tx, ty), (sx, sy) in zip((ia, ib), targets, starts):
                    center = _vec3(holes[index].get("center"))
                    ops.append({"evidence": index, "set": {
                        "center": [round(center[k] + (tx - sx) * u[k] + (ty - sy) * v[k], 5) for k in range(3)],
                        "position_confirmed": True}})
                    bores[str(index)] = _bore(holes[index])
                options.append({"label": f"{number}: {id_a} ↔ {id_b} ({miss:.3g} mm off)",
                                "likeliest": False, "value": str(number),
                                "description": "place the pair exactly symmetric", "apply": ops})
                members += [ia, ib]
                names += [id_a, id_b]
            worst = max(miss for _a, _b, miss in chunk)
            rows.append(Uncertainty(
                topic="hole_symmetry", target="+".join(f"survey.holes[{i}]" for i in members), kind="multi",
                question=(f"{len(chunk)} pair(s) of holes miss mirror symmetry about the plate's centre "
                          f"by {worst:.3g} mm or less. Which are symmetric by design?"),
                reason=(f"the measured positions are within the noise band ({band:.3g} mm) of exact "
                        "symmetry, so the scan cannot tell a symmetric design from measurement noise"),
                measured="; ".join(o["label"] for o in options if not o.get("exclusive")),
                options=options,
                custom={"label": "Type numbers to select several, e.g. 1, 2", "min_selected": 1,
                        "max_selected": len(chunk)},
                affected_plan_path=f"plan.features[{','.join(names)}] via survey.holes[{','.join(str(i) for i in members)}]",
                evidence={"pairs": [[placed[a][0], placed[b][0]] for a, b, _m in chunk], "axis": axis,
                          "band_mm": band, "sigma_mm": sigma, "hole_indices": members,
                          "positions": {p[0]: [p[2], p[3]] for p in placed if p[0] in names},
                          "bores": bores}))
    return rows


def collect_bbox_outline(plan: dict, meta: dict) -> list[Uncertainty]:
    """A plate outline taken from the scan's bounding box.

    ``_plan_prismatic`` measures the outline from a section; when the first level band has no
    closed section outline it falls back to the bounding box and says so in the parameter sources.
    The box is an approximation of the outline, not a measurement of it — only the user can confirm
    the design size or give it. A measured section outline, or numbers that are already the user's,
    is never asked about."""
    if (meta or {}).get("outline") != "bbox (approximation)":
        return []
    params = plan.get("parameters") or {}
    specs = [params.get("plate_len"), params.get("plate_wid")]
    length = _as_number(specs[0].get("value")) if isinstance(specs[0], dict) else None
    width = _as_number(specs[1].get("value")) if isinstance(specs[1], dict) else None
    if not length or not width or any(_is_user(s) for s in specs):
        return []
    ops = [{"parameter": "plate_len", "value_index": 0}, {"parameter": "plate_wid", "value_index": 1}]
    return [Uncertainty(
        topic="outline_size", target="plate_len+plate_wid", requires_confirmation=True,
        question=(f"The plate outline could not be measured from a section, so its size comes from the "
                  f"scan's bounding box: {length:g} × {width:g} mm. Are these the design sizes?"),
        reason=("no closed section outline was found for the first level band — the bounding box is an "
                "approximation of the outline, not a measurement of it"),
        measured=f"{length:g} × {width:g} mm (bounding box)",
        options=[
            {"label": f"Yes — {length:g} × {width:g} mm", "likeliest": True, "value": [length, width],
             "description": "the bounding-box size is the design size", "apply": ops},
            {"label": "Leave it an unconfirmed approximation", "likeliest": False, "value": "unconfirmed",
             "unresolved": True, "apply": [],
             "description": "the plan keeps the numbers and reports them as an assumption"},
        ],
        custom={"label": "The true size (length × width)", "unit": "mm", "format": "dims2",
                "min": 0.1, "max": 100000.0, "apply": ops},
        feature="plan.parameters[plate_len+plate_wid]",
        affected_plan_path="plan.parameters[plate_len,plate_wid]",
        evidence={"parameters": ["plate_len", "plate_wid"], "length": length, "width": width})]


def collect(state: dict, *, run_id=None) -> list[Uncertainty]:
    """Every material uncertainty of a prepared analysis state, in asking order: the readings of the
    evidence first (they change the feature set), then the parameter values."""
    if not isinstance(state, dict) or not state.get("engine_plan"):
        return []                        # an agent-amended plan is the agent's decision: never edited here
    plan, survey, meta = state.get("plan") or {}, state.get("survey") or {}, state.get("meta") or {}
    rows = (collect_unfloored_blind_holes(plan, survey)
            + collect_untrusted_blind_depths(plan, survey)
            + collect_counterbore_or_pocket(plan, survey)
            + collect_shallow_countersinks(plan, survey)
            + collect_pattern_breaks(plan, survey)
            + collect_boundary_open_pockets(plan, survey)
            + collect_ambiguous_cylinders(plan, survey)
            + collect_nominal_diameters(plan, state.get("nominal_snaps") or [])
            + collect_unsnapped_nominal_lengths(plan, survey)
            + collect_hole_symmetry(plan, survey)
            + collect_bbox_outline(plan, meta)
            + collect_datum_ambiguities(plan, meta))
    return bind(rows, run_id=run_id, source_mesh_digest=state.get("source_digest"), plan=plan)


# --------------------------------------------------------------------------- the card and typed answers


def card(row: Uncertainty, position: int, count: int, note: str = "") -> dict:
    """The ``ask_user`` payload of ``row``: the reason, the measured value and the question's place in
    the queue in the subtitle; the evidence-supported reading is the likeliest option, listed first."""
    bits = [row.reason, f"measured: {row.measured}"]
    if count > 1:
        bits.append(f"question {position} of {count}")
    if note:
        bits.append(note)
    payload = {"title": row.question, "subtitle": " | ".join(bits)[:400],
               "options": [{"label": o["label"], "description": o.get("description", ""),
                            "likeliest": bool(o.get("likeliest"))} for o in row.options][:4],
               "allow_free_text": False}
    if count > 1:
        payload["question_index"], payload["question_count"] = position, count   # "Question n of m" in the bar
    if row.custom:
        payload["custom_value"] = {"label": row.custom.get("label") or "Other value",
                                   "unit": row.custom.get("unit") or ""}
        payload["allow_free_text"] = True
    return payload


_NUMBER = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+))\s*([A-Za-zµ\"']*)\s*$")
_FRACTION = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*([A-Za-z\"']*)\s*$")
_TO_MM = {"": None, "mm": 1.0, "millimeter": 1.0, "millimeters": 1.0, "millimetre": 1.0,
          "millimetres": 1.0, "cm": 10.0, "centimeter": 10.0, "centimeters": 10.0,
          "centimetre": 10.0, "centimetres": 10.0, "m": 1000.0, "in": 25.4, "inch": 25.4,
          "inches": 25.4, '"': 25.4, "ft": 304.8, "feet": 304.8, "mil": 0.0254, "thou": 0.0254}
_QTY = r"([-+]?(?:\d+\.?\d*|\.\d+)(?:\s*/\s*\d+)?)\s*([A-Za-zµ\"']*)"
_DIMS2 = re.compile(r"^\s*" + _QTY + r"\s*(?:x|×|\*|by|;)\s*" + _QTY + r"\s*$", re.IGNORECASE)
_RANGE = re.compile(r"^\s*" + _QTY + r"\s*(?:-|–|—|\.\.|to|,)\s*" + _QTY + r"\s*$", re.IGNORECASE)
_SPLIT = re.compile(r"\s*(?:,|;|\+|\||\band\b)\s*", re.IGNORECASE)
_IDS = re.compile(r"\s*[,;+]\s*")


def _in_mm(text, default_unit: str) -> float:
    """One quantity in millimetres: ``8``, ``8.0 mm``, ``1/2 in``, ``0.25"`` … A bare number is in
    ``default_unit``; any other unit is converted."""
    if isinstance(text, (int, float)):
        return float(text) * _TO_MM.get(default_unit, 1.0)
    match = _NUMBER.match(text)
    frac = None if match else _FRACTION.match(text)
    if match:
        number, unit = float(match.group(1)), match.group(2).lower().rstrip(".")
    elif frac:
        if not int(frac.group(2)):
            raise InvalidAnswer("the denominator cannot be zero")
        number, unit = int(frac.group(1)) / int(frac.group(2)), frac.group(3).lower()
    else:
        raise InvalidAnswer(f"'{str(text).strip()[:40]}' is not a number")
    if unit not in _TO_MM:
        raise InvalidAnswer(f"unknown unit '{unit}' — use mm, cm, in or a bare number (mm)")
    return number * (_TO_MM[unit] if unit else _TO_MM.get(default_unit, 1.0))


def _within(value_mm: float, spec: dict) -> None:
    low, high = spec.get("min"), spec.get("max")
    unit = spec.get("unit") or "mm"
    if low is not None and value_mm < float(low) - 1e-9:
        raise InvalidAnswer(f"the value must be at least {low:g} {unit}")
    if high is not None and value_mm > float(high) + 1e-9:
        raise InvalidAnswer(f"the value must be at most {high:g} {unit}")


def parse_number(text, spec: "dict | None") -> float:
    """A typed value in millimetres: ``8``, ``8.0 mm``, ``1/2 in``, ``0.25"`` … A bare number is in
    the row's unit (mm); any other unit is converted; an unknown unit, a non-number or a value outside
    the row's range is an ``InvalidAnswer``."""
    spec = spec or {}
    if isinstance(text, bool) or not isinstance(text, (int, float, str)):
        raise InvalidAnswer("enter a number")
    value_mm = _in_mm(text, str(spec.get("unit") or "mm").lower())
    _within(value_mm, spec)
    return value_mm


def _pair(text, pattern, what: str) -> tuple:
    """The two quantities of a two-number answer. A unit given once counts for both; two different
    units are refused (never guessed which was meant)."""
    match = pattern.match(text) if isinstance(text, str) else None
    if not match:
        raise InvalidAnswer(f"'{str(text).strip()[:40]}' is not {what}")
    number_a, unit_a, number_b, unit_b = match.groups()
    unit_a, unit_b = unit_a.lower().rstrip("."), unit_b.lower().rstrip(".")
    if unit_a and unit_b and unit_a != unit_b:
        raise InvalidAnswer("give both values in one unit")
    shared = unit_a or unit_b
    return number_a, shared, number_b, shared


def parse_dimensions(text, spec: "dict | None") -> list:
    """Two lengths with units — ``60 x 40 mm``, ``2.5 × 1.5 in``, ``1/2 by 1/4"`` — in millimetres.
    A unit given once counts for both; none given means the row's unit. Also a pair of numbers."""
    spec = spec or {}
    if isinstance(text, (list, tuple)) and len(text) == 2:
        return [parse_number(text[0], spec), parse_number(text[1], spec)]
    number_a, unit_a, number_b, unit_b = _pair(text, _DIMS2, "a size (write it as length × width)")
    return [round(parse_number(f"{number_a} {unit_a}" if unit_a else number_a, spec), 6),
            round(parse_number(f"{number_b} {unit_b}" if unit_b else number_b, spec), 6)]


def parse_range(text, spec: "dict | None") -> list:
    """A numeric range with units — ``5-8 mm``, ``0.25–0.5 in``, ``9 to 10`` — as ``[low, high]`` in
    millimetres. Both bounds must sit inside the row's range and the lower must not exceed the upper.
    Also a pair, or ``{"low": …, "high": …}``."""
    spec = spec or {}
    if isinstance(text, dict):
        text = [text.get("low", text.get("min")), text.get("high", text.get("max"))]
    if isinstance(text, (list, tuple)):
        if len(text) != 2:
            raise InvalidAnswer("a range needs a lower and an upper value")
        low, high = parse_number(text[0], spec), parse_number(text[1], spec)
    else:
        number_a, unit_a, number_b, unit_b = _pair(text, _RANGE, "a range (write it as low–high)")
        low = parse_number(f"{number_a} {unit_a}" if unit_a else number_a, spec)
        high = parse_number(f"{number_b} {unit_b}" if unit_b else number_b, spec)
    if low > high:
        raise InvalidAnswer("the lower bound must not exceed the upper bound")
    return [round(low, 6), round(high, 6)]


def parse_text(text, spec: "dict | None") -> str:
    """A free-text answer: stripped, not empty, within the row's length, no control characters."""
    spec = spec or {}
    if isinstance(text, bool) or not isinstance(text, (int, float, str)):
        raise InvalidAnswer("enter text")
    value = str(text).strip()
    if not value:
        raise InvalidAnswer("enter a value")
    if any(ord(ch) < 32 and ch != "\t" for ch in value):
        raise InvalidAnswer("the text contains characters that cannot be used")
    low = int(spec.get("min_length") or 1)
    if len(value) < low:
        raise InvalidAnswer(f"the text must be at least {low} character(s)")
    high = int(spec.get("max_length") or MAX_TEXT)
    if len(value) > high:
        raise InvalidAnswer(f"the text must be at most {high} characters")
    return value


def _custom_format(row: Uncertainty) -> str:
    """How the row's typed entry is read: the entry's declared format, the row's own kind, a unit
    (a dimension in that unit), else text."""
    custom = row.custom or {}
    if custom.get("format"):
        return str(custom["format"])
    if row.kind in ("range", "text"):
        return row.kind
    return "number" if custom.get("unit") else "text"


def _tokens(raw, pattern) -> list:
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if isinstance(raw, str):
        return [t for t in pattern.split(raw.strip()) if t.strip()]
    raise InvalidAnswer("enter the numbers of the choices, e.g. 1, 3")


def _select_many(row: Uncertainty, raw) -> "tuple[list, list]":
    """Several of the row's options: typed as their numbers (``1, 3``), their labels or their values;
    a structured list is read the same way (a number there is an option's value first, its place second)."""
    items = row.options
    picked = []
    for token in _tokens(raw, _SPLIT):
        text = str(token).strip()
        found = None
        for i, option in enumerate(items):
            if text.lower() == str(option.get("label") or "").strip().lower() or text == str(option.get("value")):
                found = i
                break
        if found is None and text.isdigit() and 1 <= int(text) <= len(items):
            found = int(text) - 1
        if found is None:
            raise InvalidAnswer(f"'{text[:40]}' is not one of the choices (use their numbers, e.g. 1, 3)")
        if found in picked:
            raise InvalidAnswer(f"'{items[found]['label']}' is repeated")
        picked.append(found)
    custom = row.custom or {}
    low, high = int(custom.get("min_selected", 1)), int(custom.get("max_selected", len(items)))
    if len(picked) > 1 and any(items[i].get("exclusive") for i in picked):
        raise InvalidAnswer("'None' cannot be combined with other choices" if any(
            items[i].get("value") == "none" for i in picked) else "that choice cannot be combined with others")
    if len(picked) < low:
        raise InvalidAnswer(f"choose at least {low}" + ("" if low == 1 else " choices"))
    if len(picked) > high:
        raise InvalidAnswer(f"choose at most {high} choice" + ("" if high == 1 else "s"))
    picked.sort()
    value = [items[i].get("value") for i in picked]
    return ([] if value == ["none"] else value), [op for i in picked for op in (items[i].get("apply") or [])]


def _select_features(row: Uncertainty, raw) -> "tuple[list, list]":
    """Feature ids from the row's allowed set (typed ``hole_2, hole_3`` or a structured list)."""
    custom = row.custom or {}
    allowed = [str(f) for f in (custom.get("features") or [])]
    if isinstance(raw, dict):
        raw = raw.get("features")
    ids = [str(t).strip() for t in _tokens(raw, _IDS)]
    unknown = [i for i in ids if i not in allowed]
    if unknown:
        raise InvalidAnswer(f"'{unknown[0][:40]}' is not one of the features to choose from")
    if len(set(ids)) != len(ids):
        raise InvalidAnswer("a feature is repeated")
    if not ids:
        raise InvalidAnswer("choose a feature")
    if not custom.get("multiple") and len(ids) != 1:
        raise InvalidAnswer("choose exactly one feature")
    by_feature = custom.get("apply_by_feature") or {}
    return ids, [op for i in ids for op in (by_feature.get(i) or [])]


def check_binding(structured: dict, binding: "dict | None") -> None:
    """The answer's own routing must be this chat's and this turn's: a record that was accepted for
    another conversation or run cannot settle this question (``askwire.answer_mismatch``)."""
    from .askwire import answer_mismatch

    binding = binding or {}
    why = answer_mismatch(structured, conversation_id=binding.get("conversation_id"),
                          turn_id=binding.get("turn_id"))
    if why:
        raise InvalidAnswer(why)


def validate_answer(row: Uncertainty, structured, *, binding: "dict | None" = None) -> tuple:
    """``(value, ops)`` for one structured ask_user answer to ``row`` — read by the row's typed answer
    definition. Anything that does not satisfy it is an ``InvalidAnswer`` that says why, and is never
    applied or persisted: an index outside the options, a value of the wrong type, unit or range, a
    choice that is not allowed, or an answer that belongs to another chat or turn."""
    from .askwire import structured_answer

    structured = structured_answer(structured)
    check_binding(structured, binding)
    kind = row.resolved_answer_type()
    index = structured.get("index")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(row.options):
        option = row.options[index]
        value, ops = option.get("value"), list(option.get("apply") or [])
        if kind == "boolean" and not isinstance(value, bool):
            raise InvalidAnswer("that choice is not a yes or no")
        if kind == "multiple_choice" and not option.get("exclusive"):
            return _select_many(row, [value])
        if kind == "feature_selection":
            return ([str(value)], ops)
        return value, ops
    if index == -1 and row.custom:
        raw = structured.get("value")
        if raw in (None, ""):
            raw = structured.get("answer")
        if kind == "multiple_choice":
            return _select_many(row, raw)
        if kind == "feature_selection":
            return _select_features(row, raw)
        readers = {"number": parse_number, "range": parse_range, "dims2": parse_dimensions,
                   "text": parse_text}
        return readers[_custom_format(row)](raw, row.custom), list(row.custom.get("apply") or [])
    raise InvalidAnswer("choose one of the options or enter a value")


def parse_answer(row: Uncertainty, answer) -> "tuple[object, list]":
    """``(value, ops)`` for a structured ask_user answer (a dict, or the tool's text block): the chosen
    option's value and its ops, or — for the custom entry — a validated value and the custom ops."""
    from .askwire import structured_answer

    return validate_answer(row, structured_answer(answer))


def option_label(row: Uncertainty, value) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(option_label(row, v) for v in value) if value else "none"
    for option in row.options:
        if option.get("value") == value:
            return str(option["label"])
    unit = (row.custom or {}).get("unit") or "mm"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g} {unit}"
    return str(value)


# --------------------------------------------------------------------------- answer → plan (11.4)


def _origin(source) -> SimpleNamespace:
    """What a parameter's provenance needs, from a row or from an earlier decision record."""
    get = source.get if isinstance(source, dict) else (lambda key: getattr(source, key, None))
    return SimpleNamespace(question=str(get("question") or ""), measured=get("measured"),
                           id=get("id"), run_id=get("run_id"))


def _source_of(origin) -> dict:
    """A parameter's source for a value the user gave or confirmed."""
    source = {"kind": "user_requirement",
              "ref": f"the user's answer to: {origin.question} (measured: {origin.measured})"}
    if origin.id:
        source["note"] = f"clarification {origin.id}" + (f" (run {origin.run_id})" if origin.run_id else "")
    return source


def _set_parameter(plan: dict, name: str, value, origin) -> str:
    spec = plan["parameters"][name]
    before = spec.get("value")
    spec["value"] = round(float(value), 4)
    spec["source"] = _source_of(origin)
    spec.pop("expr", None)
    return f"{name} {before if isinstance(before, (int, float)) else ''}→{spec['value']:g}"


def _relabel(plan: dict, name, origin) -> None:
    """The parameter keeps its value — the planner derived it from a reading the user confirmed —
    and its source becomes the user's answer."""
    spec = (plan.get("parameters") or {}).get(name)
    if isinstance(spec, dict):
        spec["source"] = _source_of(origin)


def _sub(template, value):
    """``$value`` inside an op's payload is the answer itself."""
    if isinstance(template, str):
        return copy.deepcopy(value) if template == "$value" else template
    if isinstance(template, dict):
        return {k: _sub(v, value) for k, v in template.items()}
    if isinstance(template, (list, tuple)):
        return [_sub(v, value) for v in template]
    return template


def _parameters(plan: dict, value, ops: list, origin) -> "tuple[bool, list[str]]":
    """Every parameter op of one answer: the value (or the part / the number the op names) becomes the
    parameter, with the user's answer as its source."""
    changes = []
    for op in ops or ():
        if "parameter" not in op:
            continue
        name = str(op["parameter"])
        if name not in plan.get("parameters", {}):
            return False, [f"parameter {name} is not in the plan"]
        if "value_index" in op:
            if not isinstance(value, (list, tuple)) or int(op["value_index"]) >= len(value):
                return False, [f"the answer has no part {op['value_index']} for parameter {name}"]
            chosen = value[int(op["value_index"])]
        else:
            chosen = op["value"] if "value" in op else value
        if _as_number(chosen) is None:
            return False, [f"parameter {name} needs a number"]
        changes.append(_set_parameter(plan, name, chosen, origin))
    return True, changes


def _note(plan: dict, origin, label: str) -> None:
    """The decision in the plan's own notes (where the planner records its nominal snapping too) —
    once per decision: the same answer again does not move the plan."""
    note = f"user decision{' ' + origin.id if origin.id else ''}: {origin.question} -> {label}"
    notes = plan.setdefault("notes", [])
    if note not in notes:
        notes.append(note)


def _reapply(state: dict, skip_id) -> list[str]:
    """Parameter decisions an evidence re-plan regenerated away are set again — the planner rebuilds
    every parameter from the evidence, and the user's numbers are not evidence."""
    out = []
    for decision in state.get("decisions") or []:
        ops = decision.get("ops") or []
        if (decision.get("status") != "applied" or not ops or decision.get("id") == skip_id
                or not all("parameter" in op for op in ops)
                or any(str(op["parameter"]) not in (state["plan"].get("parameters") or {}) for op in ops)):
            continue
        ok, changes = _parameters(state["plan"], decision.get("value"), ops, _origin(decision))
        if ok and changes:
            out.append("set again after re-planning: " + "; ".join(changes))
    return out


def _pin(plan: dict, holes: list, given: dict, origin) -> list[str]:
    """What the user gave for a bore survives the re-plan.

    A NUMBER the user gave (a typed depth, a typed counterbore depth) is the plan's number: the
    planner derives it from the corrected evidence, and its own nominal rule may then move it onto a
    round value — measured on the console: a confirmed 5.08 mm depth came back as 5.0. A
    user-confirmed value is a requirement, not a measurement to snap: it is set on the re-planned
    parameter with the user's answer as its source. A POSITION the user confirmed keeps the
    planner's number (it wrote it from the corrected centre, into the parameter and into the sketch
    plane that places the hole) and only its source says it is the user's. Returns the changes that
    moved a number."""
    if not given:
        return []
    frame = _position_frame(plan)
    if frame is None:
        return []
    out = []
    placed = _plain_holes(plan)
    for index, numbers in given.items():
        hx, hy = _at(frame, holes[index].get("center"))
        feat = next((f for f, x, y, _width in placed if math.hypot(x - hx, y - hy) <= 0.05), None)
        if feat is None:
            continue
        number = str(feat.get("id"))[5:]
        if numbers.get("position"):
            for axis in ("hole_x", "hole_y"):
                _relabel(plan, f"{axis}{number}", origin)
        cut = feat.get("counterbore") if isinstance(feat.get("counterbore"), dict) else {}
        for name, value in ((feat.get("depth"), numbers.get("depth")),
                            (cut.get("cb_depth"), numbers.get("counterbore_depth"))):
            if isinstance(name, str) and name in plan.get("parameters", {}) and _as_number(value) is not None:
                moved = abs((_as_number(plan["parameters"][name].get("value")) or 0.0) - float(value)) > 1e-6
                change = _set_parameter(plan, name, value, origin)
                if moved:
                    out.append("the user's number stands against the nominal rule: " + change)
    return out


def _feature_edit(plan: dict, spec) -> "str | None":
    """F2: edit a PLANNER-SYNTHESIZED feature (the pocket's through/depth) directly. The
    evidence-derived features (holes read from the survey) are never edited here — only what
    the planner itself synthesized; a reading of the evidence is corrected through the
    evidence ops and a re-plan instead. A dropped key that bound a parameter orphans it: the
    parameter goes too when nothing else in the plan references its name. Returns a problem
    string, or None when applied."""
    if not isinstance(spec, dict) or not spec.get("id"):
        return "a feature edit needs the feature id"
    fid = str(spec["id"])
    feat = next((f for f in plan.get("features") or [] if str(f.get("id")) == fid), None)
    if feat is None:
        return f"feature {fid} is no longer in the plan"
    dropped = []
    for key, val in (spec.get("set") or {}).items():
        if val is None:
            dropped.append(feat.pop(key, None))
        else:
            feat[key] = copy.deepcopy(val)
    blob = repr(plan.get("features") or [])
    for name in dropped:
        if isinstance(name, str) and name in plan.get("parameters", {}) and name not in blob:
            plan["parameters"].pop(name, None)
    return None


def _record_meta_notes(state: dict, meta_notes: list) -> None:
    """F4: write the recorded answers (``{"key": "datums.user", "value": {...}}``) into the
    state's meta — a dotted key walks the dict. Pure recording: no geometry changes."""
    for note in meta_notes:
        target = state.setdefault("meta", {})
        for key in str(note.get("key") or "").split("."):
            if not key:
                return
            target = target.setdefault(key, {})
        target.update(copy.deepcopy(note.get("value") or {}))


def apply(state: dict, row: Uncertainty, value, ops: list) -> "tuple[bool, list[str]]":
    """Bring an accepted answer into ``state``: plan parameters directly, or a corrected reading of
    the evidence (a bore's kind, depth, counterbore, centre …) by planning again from a copy of the
    survey (``reconstruct._plan_from_survey``) — never a hand edit of an evidence-derived feature. A
    question about evidence that changed since it was asked is refused. The plan is re-validated
    (every feature, so everything that depends on the changed one) before it replaces the old one.
    Returns ``(applied, changes)``; a refusal leaves the state untouched."""
    plan = copy.deepcopy(state.get("plan") or {})
    origin = _origin(row)
    if row.resolved_answer_type() == "feature_selection":
        ids = {str(f.get("id")) for f in plan.get("features") or []}
        gone = [str(v) for v in (value if isinstance(value, (list, tuple)) else [value]) if str(v) not in ids]
        if gone:
            return False, [f"feature {gone[0]} is no longer in the plan"]
    ok, changes = _parameters(plan, value, ops, origin)
    if not ok:
        return False, changes
    edits: dict[int, dict] = {}            # survey index → {"set": {...hole fields...}, "depth"?: mm}
    given: dict[int, dict] = {}            # what the user gave for a bore, by survey index
    survey_set: dict = {}                  # F1: the confirmed reading of a survey-level question
    meta_notes: list = []                  # F4: answers recorded in the report, no geometry change
    for op in ops or ():
        if "evidence" in op:
            edits.setdefault(int(op["evidence"]), {}).setdefault("set", {}).update(
                _sub(op.get("set") or {}, value))
            sets = op.get("set") or {}
            cut = sets.get("counterbore")
            if isinstance(cut, dict) and cut.get("depth") == "$value":
                given.setdefault(int(op["evidence"]), {})["counterbore_depth"] = value
            if "center" in sets:
                given.setdefault(int(op["evidence"]), {})["position"] = True
        elif "evidence_depth" in op:
            edits.setdefault(int(op["evidence_depth"]), {})["depth"] = float(value)
            given.setdefault(int(op["evidence_depth"]), {})["depth"] = float(value)
        elif "survey_set" in op:
            survey_set.update(_sub(op.get("survey_set") or {}, value))
        elif "feature_edit" in op:
            problem = _feature_edit(plan, op["feature_edit"])
            if problem:
                return False, [problem]
        elif "meta_note" in op:
            meta_notes.append(op["meta_note"] or {})
    if not edits and not survey_set:
        if not ops:
            state.setdefault("confirmed", {})[row.topic + ":" + row.target] = {"value": value, "ops": []}
            return True, ["kept as measured"]
        from ..plan import schema as _schema

        ok, errors, _warnings = _schema.validate(plan)
        if not ok:
            return False, [f"the plan with that value is not valid: {errors[0]}"]
        _record_meta_notes(state, meta_notes)
        _note(plan, origin, option_label(row, value))
        state["plan"] = plan
        state["plan_revision"] = plan_revision(plan)
        return True, changes + [f"recorded: {n.get('key')}" for n in meta_notes]
    holes = [dict(h) for h in (state.get("survey") or {}).get("holes") or []]
    if any(i < 0 or i >= len(holes) for i in edits):
        return False, ["the bore this question is about is not in the survey"]
    expected = (row.evidence or {}).get("bores") or {}
    for index in edits:
        want = expected.get(str(index))
        if want is not None and _bore(holes[index]) != want:
            return False, ["the evidence this question was about has changed since it was asked"]
    for index, change in edits.items():
        hole = holes[index]
        sets = change.get("set") or {}
        through = bool(sets.get("through", hole.get("through")))
        if "kind" in sets or "through" in sets:       # the bore's reading itself is corrected
            kind = (sets.get("kind") or ("through" if through else "blind") or hole.get("kind")
                    or ("through" if through else "blind"))
            hole.update(kind=kind, through=through, confidence="high", user_confirmed=True)
            if through:
                hole.pop("depth", None)
                hole["depth_basis"] = "user-confirmed through hole"
        if "depth" in change:
            hole["depth"] = change["depth"]
            hole["depth_basis"] = "user-confirmed depth"
            hole["user_confirmed"] = True
        for key, val in sets.items():                 # anything else the op names: set, or dropped when None
            if key in ("kind", "through"):
                continue
            if val is None:
                hole.pop(key, None)
            else:
                hole[key] = copy.deepcopy(val)
    from . import reconstruct as _recon

    survey_next = {**state["survey"], "holes": holes}
    survey_next.update(survey_set)        # F1: the confirmed pattern reading re-plans with the survey
    planned, early = _recon._plan_from_survey(
        survey_next, state["diag"], work=state["work"],
        repair_info=state["repair_info"], scan_report=state["scan_report"],
        units_report=state["units_report"], user_unit=state["user_unit"],
        prefer_class=state["klass"], plan_override=None, partial_meta=state["partial_meta"],
        base_digest=state.get("base_digest"))
    if early is not None:
        return False, [f"planning again from the confirmed reading was refused: "
                       f"{early.get('note') or early.get('blocked')}"]
    from ..plan import schema as _schema

    # the planner rebuilds every parameter: the user's own numbers stand, the user's earlier numbers
    # are set again, then the whole plan is validated again — every feature, so everything that
    # depends on the changed bore too
    pinned = _pin(planned["plan"], holes, given, origin)
    again = _reapply({**state, "plan": planned["plan"]}, row.id)
    ok, errors, _warnings = _schema.validate(planned["plan"])
    if not ok:
        return False, [f"the re-planned plan is not valid: {errors[0]}"]
    _note(planned["plan"], origin, option_label(row, value))
    state.update(plan=planned["plan"], meta=planned["meta"], klass=planned["klass"],
                 datum_summary=planned["datum_summary"], nominal_snaps=planned["nominal_snaps"],
                 survey=survey_next)
    state["plan_revision"] = plan_revision(planned["plan"])
    _record_meta_notes(state, meta_notes)
    return True, (changes + ["plan synthesised again from the confirmed reading of the evidence"]
                  + [f"recorded: {n.get('key')}" for n in meta_notes] + pinned + again)


def accept(state: dict, row: Uncertainty, value, ops: list, *, answer=None, reused=False,
           origin=None, store=None) -> dict:
    """Apply one validated answer and record the decision in the run (``state['decisions']``) and —
    when it confirmed a reading — in the durable store. Returns the decision record. A question this
    run already settled is not applied again: its earlier decision comes back (a duplicate answer is
    idempotent — the plan does not move twice)."""
    earlier = next((d for d in state.get("decisions") or []
                    if d.get("id") == row.id and d.get("status") in SETTLED), None)
    if earlier is not None:
        return {**earlier, "reused": True, "reused_in_run": True, "duplicate": True}
    before = state.get("plan_revision") or plan_revision(state.get("plan"))
    applied, changes = apply(state, row, value, ops)
    kept = not ops
    declined = kept and any(o.get("unresolved") for o in row.options if o.get("value") == value)
    after = (state.get("plan_revision") or before) if (applied or kept) else before
    decision = {"id": row.id, "key": row.key, "topic": row.topic, "target": row.target,
                "feature": row.feature_identity(), "question": row.question, "measured": row.measured,
                "reason": row.reason, "affected_plan_path": row.plan_path(),
                "answer_type": row.resolved_answer_type(), "evidence": copy.deepcopy(row.evidence),
                "status": "declined" if declined else "kept" if kept else "applied" if applied else "rejected",
                "value": value, "ops": list(ops or []), "value_label": option_label(row, value),
                "changes": changes, "run_id": row.run_id, "source_mesh_digest": row.source_mesh_digest,
                "plan_revision": row.plan_revision, "plan_revision_before": before,
                "plan_revision_after": after, "replanned": bool(ops) and applied and after != before,
                "reused": bool(reused)}
    if reused:
        decision["origin_run_id"] = origin
    if decision["status"] != "rejected":
        decision["answer"] = {k: answer[k] for k in ("answer", "index", "value")
                              if isinstance(answer, dict) and k in answer}
        state.setdefault("decisions", []).append(decision)
        state["plan_revision"] = after
    if store is not None and decision["status"] in CONFIRMED:
        decision["persisted"] = store.record_decision(row, decision)
    return decision


# --------------------------------------------------------------------------- asking (11.3, 11.4, 11.5)


def _record_of(row: Uncertainty, status="not_asked") -> dict:
    record = row.to_record()
    record.pop("schema", None)
    record["status"] = status
    return record


def _replay(row: Uncertainty, state: dict, store) -> "dict | None":
    """A confirmed answer the store holds for this exact evidence of this mesh is validated against the
    row again and applied to this run — or, when it no longer fits, dropped from the store."""
    from .askwire import structured_answer

    stored = store.lookup(row)
    if not stored:
        return None
    try:
        value, ops = validate_answer(row, structured_answer(stored.get("answer")))
        decision = accept(state, row, value, ops, answer=stored.get("answer"), reused=True,
                          origin=stored.get("run_id"), store=store)
    except Exception:  # noqa: BLE001 - unreadable for this plan now: ask again rather than fail the run
        decision = None
    if decision is None or decision["status"] == "rejected":
        store.forget(key=row.key)
        return None
    decision["confirmed_at"] = stored.get("ts")
    return decision


def _asked(row: Uncertainty, ask, state: dict, binding: dict, store, position: int, total: int) -> dict:
    """One row through the transport: ask, read the answer by its typed definition, ask again (with
    the reason) while it is not accepted, at most ``MAX_ASKS_PER_ROW`` times, then apply it."""
    from .askwire import structured_answer

    note, value, ops, settled, structured = "", None, [], False, None
    for _attempt in range(MAX_ASKS_PER_ROW):
        answer = ask(card(row, position, total, note))
        structured = structured_answer(answer)
        try:
            value, ops = validate_answer(row, structured, binding=binding)
        except InvalidAnswer as exc:
            note = f"that answer was not accepted: {exc}"
            continue                       # the same question again, with the reason
        settled = True
        break
    if not settled:
        return _record_of(row, "invalid_answer") | {"note": note}
    return accept(state, row, value, ops, answer=structured, store=store)


def resolve(rows: list, state: dict, *, ask, should_stop=None, on_decision=None, recollect=None,
            binding=None, store=None, rows_out=None) -> list[dict]:
    """Ask ``rows`` in order and bring every accepted answer into ``state``.

    ``ask(card)`` is the ask_user seam (its result: the tool's text block or the structured record);
    ``None`` asks nothing and every row stays an unresolved assumption. A card that fails ends the
    queue (the remaining rows stay unresolved too); a Stop that arrives during a card is re-raised.
    ``binding`` (``{"conversation_id", "turn_id"}``) refuses an answer that was accepted for another
    chat or turn. ``store`` (a ``DecisionStore``) replays a confirmed answer the same mesh already
    gave for the same evidence without asking, and keeps every newly confirmed one. A row this run
    already decided (``state['decisions']``) is not asked again. ``recollect`` re-reads the state
    after an answer re-planned it, so a question whose evidence changed is never asked stale.
    Returns one decision record per row: ``status`` is ``applied`` (and ``changes`` says what moved),
    ``kept`` (the measured reading was confirmed), ``declined`` (the user left it an assumption),
    ``rejected`` (the plan refused the value), ``not_asked``, ``ask_failed`` or ``invalid_answer``."""
    bind([row for row in rows if not row.id])
    binding = dict(binding or {})
    earlier = {d.get("id"): d for d in state.get("decisions", []) if isinstance(d, dict)}
    records: dict = {}                     # this call's decisions, by uncertainty id
    order: list = []                       # ... in decision order
    asked: list = []                       # the ids the transport was actually asked for

    def will_ask(other) -> bool:           # not decided in this run, and no stored answer to replay
        settled = earlier.get(other.id)
        if settled is not None and settled.get("status") in SETTLED:
            return False
        return store is None or store.lookup(other) is None

    queue, index = list(rows), 0
    while index < len(queue):
        row, index = queue[index], index + 1
        if row.id in records:
            continue
        prior = earlier.get(row.id)
        if prior is not None and prior.get("status") in SETTLED:
            decision = _record_of(row, prior["status"])
            decision.update({k: prior[k] for k in (
                "value", "value_label", "changes", "ops", "answer", "plan_revision_after", "replanned")
                if k in prior})
            decision.update(reused=True, reused_in_run=True)
        else:
            decision = _replay(row, state, store) if store is not None else None
            if decision is None:
                if ask is None:
                    decision = _record_of(row)
                else:
                    try:
                        decision = _asked(row, ask, state, binding, store, len(asked) + 1,
                                          len(asked) + 1 + sum(1 for r in queue[index:] if will_ask(r)))
                    except Exception as exc:  # noqa: BLE001 - the card failed: the queue ends here
                        if callable(should_stop) and should_stop():
                            raise
                        decision = _record_of(row, "ask_failed") | {"error": f"{type(exc).__name__}: {exc}"[:200]}
                    if decision["status"] != "ask_failed":
                        asked.append(row.id)
        records[row.id] = decision
        order.append(row.id)
        if rows_out is not None and decision["status"] not in SETTLED:
            rows_out.append(row)
        if callable(on_decision):
            on_decision(decision)
        if decision["status"] == "ask_failed":
            break                                  # nobody is answering: the rest stays unresolved
        if decision.get("replanned") and callable(recollect):
            fresh = bind(recollect())              # the evidence changed: ask what is still open now
            live = {r.id for r in fresh}
            rest = [r for r in queue[index:] if r.id in live]
            queue = rest + [r for r in fresh if r.id not in {x.id for x in rest} and r.id not in records]
            index = 0
    tail = [_record_of(row) for row in queue[index:] if row.id not in records]
    return [records[i] for i in order] + tail


def unresolved(decisions: list) -> list[str]:
    """The assumption lines a result reports for every question that got no confirmed answer."""
    lines = []
    for decision in decisions or ():
        if decision.get("status") in CONFIRMED:
            continue
        lines.append(f"{decision['question']} — not confirmed ({decision.get('status')}); "
                     f"the plan keeps the measured reading: {decision['measured']}")
    return lines


def pending(decisions: list) -> list:
    """The uncertainty ids of the questions a run is still waiting for."""
    return [d["id"] for d in decisions or [] if d.get("status") not in SETTLED]


# --------------------------------------------------------------------------- durable persistence (11.5)


def _safe_name(text) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(text or ""))[:80].strip("_")
    return safe or "default"


class DecisionStore:
    """Confirmed clarification decisions, persisted per mesh digest.

    ``for_project`` puts the file where the units answers live (``<project>/analysis/<project>/``),
    so one chat's decisions are never read for another. Every record carries the mesh digest, the
    topic, the feature identity and the evidence digest it answered; ``lookup`` returns it only when
    all four match the row asking now — the same mesh reuses a valid confirmed answer, a different
    mesh or changed evidence cannot. The file is read defensively (absent or corrupt: start empty)
    and written atomically; the same answer recorded twice changes nothing."""

    def __init__(self, path, *, retention_s=RETENTION_S, capacity=MAX_DURABLE, clock=time.time):
        self.path = os.path.abspath(str(path))
        self.retention_s, self.capacity, self.clock = float(retention_s), max(1, int(capacity)), clock
        self.duplicates = 0
        self._lock = threading.Lock()
        self._data = None

    @classmethod
    def for_project(cls, root, project, **options) -> "DecisionStore | None":
        """The store of one project folder; ``None`` without a project (then nothing is durable)."""
        if not root:
            return None
        return cls(os.path.join(str(root), "analysis", _safe_name(project or "oscar"),
                                "clarifications.json"), **options)

    def _load(self) -> dict:
        if self._data is None:
            data = {"schema": SCHEMA_VERSION, "decisions": {}}
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict) and isinstance(loaded.get("decisions"), dict):
                    data["decisions"] = {k: v for k, v in loaded["decisions"].items() if isinstance(v, dict)}
            except (OSError, ValueError):
                pass                  # absent or corrupt: start empty, never guess, never crash
            self._data = data
        return self._data

    def _save(self) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.tmp-{os.getpid()}-{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=1, default=str)
                fh.flush()
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False              # the disk refuses: the caller reports that nothing was persisted

    def _fresh(self, record: dict) -> bool:
        try:
            age = self.clock() - float(record.get("ts"))
        except (TypeError, ValueError):
            return False
        return 0 <= age <= self.retention_s

    def lookup(self, row: Uncertainty) -> "dict | None":
        """The confirmed decision stored for exactly this evidence of this mesh, or None.

        A record is returned only when the mesh digest, the topic, the feature identity, the
        evidence digest and the age all match the row asking now. Whatever the store holds under
        this question's identity but for OTHER evidence is dropped on the way (the same mesh read
        differently, or a record too old): a stale answer is never reused and does not linger."""
        if not getattr(row, "key", None) or not row.source_mesh_digest:
            return None
        with self._lock:
            decisions = self._load()["decisions"]
            record = decisions.get(row.key)
            if isinstance(record, dict) and (
                    record.get("schema") == SCHEMA_VERSION
                    and record.get("mesh_digest") == row.source_mesh_digest
                    and record.get("topic") == row.topic
                    and record.get("feature") == row.feature_identity()
                    and record.get("evidence_digest") == evidence_digest(row.evidence)
                    and record.get("status") in CONFIRMED and self._fresh(record)):
                return copy.deepcopy(record)
            stale = [key for key, rec in decisions.items()
                     if rec.get("mesh_digest") == row.source_mesh_digest
                     and rec.get("topic") == row.topic and rec.get("feature") == row.feature_identity()]
            for key in stale:
                decisions.pop(key, None)
            if stale:
                self._save()
            return None

    def record_decision(self, row: Uncertainty, decision: dict) -> bool:
        """Keep a CONFIRMED decision for its mesh. The same answer again is idempotent; a later
        different confirmed answer replaces the earlier one. False when nothing was persisted."""
        if not getattr(row, "key", None) or not row.source_mesh_digest or decision.get("status") not in CONFIRMED:
            return False
        record = {"schema": SCHEMA_VERSION, "key": row.key, "mesh_digest": row.source_mesh_digest,
                  "topic": row.topic, "feature": row.feature_identity(),
                  "evidence_digest": evidence_digest(row.evidence), "question": row.question,
                  "answer_type": row.resolved_answer_type(), "answer": decision.get("answer") or {},
                  "value": decision.get("value"), "value_label": decision.get("value_label"),
                  "ops": decision.get("ops") or [], "status": decision["status"],
                  "run_id": row.run_id, "ts": self.clock()}
        with self._lock:
            decisions = self._load()["decisions"]
            prior = decisions.get(row.key)
            if (isinstance(prior, dict) and prior.get("answer") == record["answer"]
                    and prior.get("status") == record["status"] and self._fresh(prior)):
                self.duplicates += 1
                return True
            decisions[row.key] = record
            if len(decisions) > self.capacity:
                for key in sorted(decisions, key=lambda k: _as_number(decisions[k].get("ts")) or 0.0)[:-self.capacity]:
                    decisions.pop(key, None)
            self._data = {"schema": SCHEMA_VERSION, "decisions": decisions}
            return self._save()

    def forget(self, *, key=None, mesh_digest=None) -> int:
        """Drop one decision (``key``) or every decision of one mesh; returns how many went."""
        with self._lock:
            decisions = self._load()["decisions"]
            gone = [k for k, v in decisions.items()
                    if (key is None or k == key) and (mesh_digest is None or v.get("mesh_digest") == mesh_digest)]
            for k in gone:
                decisions.pop(k, None)
            if gone:
                self._save()
            return len(gone)

    def count(self) -> int:
        with self._lock:
            return len(self._load()["decisions"])
