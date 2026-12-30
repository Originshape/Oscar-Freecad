"""Conservative, validated interpretation of a user's CAD request.

This module is deliberately pure Python. It records explicit language and does not
turn absent dimensions or design intent into guessed values.

What the reading holds (brief sections 10.1-10.3):

* the exact request (``task.original_prompt``) and every explicit number with its unit, role, the feature it
  belongs to and the words it was read from; numbers the user presents as the *present* state (a measurement,
  the original part) are tagged ``kind="current_state"`` and are never treated as a requested value;
* the features that were named, with explicit counts, locations, the parameters that were stated for each and
  the ones that were not (``missing_information``); values that were not stated stay ``None`` / ``unknown``;
* the relationships between features and the constraints of the request as the user worded them (spacing,
  symmetry, alignment, concentricity, inside/outside, order, dependencies, negation, optional parts, ranges,
  tolerances) - and, in ``ambiguities``, the phrases that admit more than one reading;
* the provenance of every fact (``source`` on each row, ``PROVENANCE_CATEGORIES``).

Nothing here converts an inference into a user requirement: a row may say ``source="user"`` only when its
evidence is a quotation of the request (``validate()`` rejects anything else), derived facts are tagged
``inferred``, and units, tolerances, confidence values and nominal dimensions are never invented.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any

SCHEMA_VERSION = "1.0"

# ---- provenance (brief 10.2) ----------------------------------------------------------------------------
# Every row of every list carries ``source``. ``build()`` reads ONE request and produces ``user`` rows (each
# quoting the words it was read from), ``inferred`` rows for what it derived from them, and ``unknown`` rows for
# values that were not stated. ``mesh_measured`` and ``user_confirmed`` belong to the callers that hold that
# knowledge (the reconstruction pipeline, a later confirmation turn): ``validate()`` accepts them, ``build()``
# never produces them from a prompt alone.
PROVENANCE_CATEGORIES = {
    "user": "user-provided: quoted from the request",
    "mesh_measured": "measured from the mesh",
    "inferred": "inferred from evidence (a derivation, never a user requirement)",
    "user_confirmed": "user-confirmed: a measured or inferred value the user confirmed",
    "unknown": "unknown: not stated, no value",
}
_ALLOWED_SOURCES = frozenset(PROVENANCE_CATEGORIES) | {"system"}   # ``system``: legacy token, not produced

# ---- numeric tokens ------------------------------------------------------------------------------------
_AHEAD = r"(?=$|[^a-z])"                      # a unit word ends here
_NUMBER = r"(?:(?<![\d/])(?!0+\d)\d+(?:\.\d+)?|(?<![\w.])\.\d+)"   # not the tail of a fraction or of a number
_UNIT_WORD = r"(?:millimeters?|millimetres?|centimeters?|centimetres?|meters?|metres?|mm|cm|inch(?:es)?|in|feet|foot|ft|m|\")"
_UNIT_ANGLE = r"(?:" + _UNIT_WORD + r"|degrees?|deg|°)"
_CLAUSE_BREAK = re.compile(r"[,;:\n()!?]|(?<!\d)\.(?!\d)")
_SENTENCE_BREAK = re.compile(r"[;\n!?]|(?<!\d)\.(?!\d)")

_DIMENSION = re.compile(r"(?P<value>" + _NUMBER + r")[-\s]*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_FRACTION_DIMENSION = re.compile(
    r"(?<![\d/])(?:(?P<whole>\d+)\s+)?(?P<num>\d+)/(?P<den>\d+)[-\s]*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_RANGE = re.compile(                                  # one trailing unit for both bounds
    r"(?P<between>between\s+)?(?P<low>" + _NUMBER + r")\s*(?P<join>to|-|–|—|~|…|through|and)\s*"
    r"(?P<high>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_RANGE_BOTH = re.compile(                             # a unit on each bound
    r"(?P<between>between\s+)?(?P<low>" + _NUMBER + r")\s*(?P<low_unit>" + _UNIT_WORD + r")" + _AHEAD +
    r"\s*(?P<join>to|–|—|-|~|…|and)\s*(?P<high>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_ROLE_WORDS_BOUND = r"(?:\s+(?:depth|diameter|length|width|height|thickness|of|the|size|wall))*"
_MIN_BOUND = re.compile(
    r"\b(?:at\s+least|no\s+less\s+than|no\s+smaller\s+than|no\s+thinner\s+than|not\s+less\s+than|(?:a\s+|the\s+)?minimum(?:\s+of)?|"
    r"min\.?|greater\s+than\s+or\s+equal\s+to|>\s*=|≥)" + _ROLE_WORDS_BOUND + r"\s*(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_MAX_BOUND = re.compile(
    r"\b(?:at\s+most|no\s+(?:more|greater|larger|bigger|thicker)\s+than|not\s+more\s+than|(?:a\s+|the\s+)?maximum(?:\s+of)?|"
    r"max\.?|less\s+than\s+or\s+equal\s+to|<\s*=|≤|up\s+to|(?:not|never)\s+exceed(?:ing|s)?|shall\s+not\s+exceed)" +
    _ROLE_WORDS_BOUND + r"\s*(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_POST_MIN = re.compile(
    r"(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")\s*(?:(?:thick|long|wide|deep|high|tall|diameter|radius)\s+)?"
    r"(?:or\s+(?:more|greater|larger|thicker|bigger)|minimum|min)\b", re.I)
_POST_MAX = re.compile(
    r"(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")\s*(?:(?:thick|long|wide|deep|high|tall|diameter|radius)\s+)?"
    r"(?:or\s+(?:less|smaller|fewer|thinner)|maximum|max)\b", re.I)
_STRICT_MIN = re.compile(r"\b(?:greater|larger|bigger|wider|deeper|thicker|longer|higher|more)\s+than\s+(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_STRICT_MAX = re.compile(r"\b(?:less|smaller|narrower|shallower|thinner|shorter|lower|fewer|under|below)\s*(?:than\s+)?(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_STRICT_MIN_WORD = re.compile(r"\b(?:over|above)\s*(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_TOLERANCE_ASYM = re.compile(
    r"(?P<sign1>[+-])\s*(?P<a>" + _NUMBER + r")\s*(?P<ua>" + _UNIT_ANGLE + r")?\s*/\s*(?P<sign2>[+-])\s*(?P<b>" + _NUMBER + r")\s*"
    r"(?P<ub>" + _UNIT_ANGLE + r")" + _AHEAD, re.I)
_TOLERANCE = re.compile(
    r"(?:±|\+/-"
    r"|\b(?:tolerance|tol)\.?\s*(?:of|is|:|=)?\s*"
    r"|\bheld\s+(?:to|within)\s+"
    r"|\b(?:accurate|precise|true)\s+to\s+(?:within\s+)?"
    r"|\b(?:precision|accuracy)\s+of\s+"
    r"|\bto\s+(?:a\s+)?tolerance\s+of\s+"
    r"|\bwith(?:in)?\s+(?:a\s+)?tolerance(?:\s+of)?\s*"
    r"|\bwithin\s+(?!\s*of\b))\s*"
    r"(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_ANGLE + r")" + _AHEAD, re.I)
_WITHIN_OF = re.compile(
    r"\bwithin\s+(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD +
    r"\s+of\s+(?:the\s+|its\s+)?(?P<target>[^,.;]{1,40})", re.I)
_LOCATION = re.compile(
    r"\b(?P<axis>[xyz])\s*=\s*(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")?" + _AHEAD, re.I)
_ANGLE = re.compile(r"(?P<value>" + _NUMBER + r")\s*(?P<unit>degrees?|deg|°)" + _AHEAD, re.I)
_CHAIN = re.compile(                                   # several numbers, ONE trailing unit ("100 x 60 x 5 mm")
    r"(?P<head>" + _NUMBER + r"(?:\s*(?:x|×|\*|&|\band\b|\bor\b|,\s+)\s*" + _NUMBER + r")+)"
    r"\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_CHAIN_NUMBER = re.compile(_NUMBER)
_UNQUALIFIED_DIMENSION = re.compile(
    r"(?P<value>" + _NUMBER + r")\s*(?P<role>thickness|thick|length|long|width|wide|height|tall|high|depth|deep|"
    r"diameter|dia\.?|radius|rad\.?|apart|pitch|spacing)\b", re.I)
_UNQUALIFIED_ROLE_FIRST = re.compile(
    r"\b(?P<role>thickness|length|width|height|depth|diameter|dia\.?|radius|rad\.?|spacing|pitch)\s*"
    r"(?:of|is|:|=|should\s+be|must\s+be)?\s*(?P<value>" + _NUMBER + r")"
    r"(?!\d|\.\d|\s*(?:" + _UNIT_WORD + r")|\s*(?:to|x|×|-|–|and|or|through)\s*" + _NUMBER + r")", re.I)
_UNQUALIFIED_DIAMETER = re.compile(r"(?P<symbol>[Ø⌀ø])\s*(?P<value>" + _NUMBER + r")(?!\d|\.\d|\s*(?:" + _UNIT_WORD + r"))", re.I)
_UNQUALIFIED_RADIUS = re.compile(r"(?<![A-Za-z\d])R\s*(?P<value>" + _NUMBER + r")(?!\d|\.\d|\s*(?:" + _UNIT_WORD + r"))", re.I)
_THREAD = re.compile(r"(?<![A-Za-z\d.])(?:M\d{1,3}(?:\.\d+)?(?:\s*[x×]\s*\d+(?:\.\d+)?)?|#[1-9]\d?(?:-\d{1,3})?|"
                     r"[1-9]\d?/\d{1,2}-\d{1,3})(?![A-Za-z\d.])")
_UNIT_DECLARATION = re.compile(
    r"(?:\b(?:(?:all|the)\s+(?:of\s+the\s+)?(?:dimensions?|units?|measurements?|values?|sizes?)|dimensions?|units?|measurements?)\s*"
    r"(?:(?:are|is|should\s+be|must\s+be|will\s+be)\s+)?(?:(?:expressed|given|stated|quoted)\s+)?(?:in|as|:|=|at)\s*"
    r"|\(\s*(?:all\s+)?(?:in\s+)?)"
    r"(?P<unit>" + _UNIT_WORD + r")(?:\s*\))?" + _AHEAD, re.I)
_DECLARATION_NOUN = re.compile(r"\b(?:dimensions?|units?|measurements?|values?|sizes?)\b", re.I)   # what introduces the unit

# ---- roles of a number ----------------------------------------------------------------------------------
# (role, words that may stand BEFORE the number, words that may stand AFTER it). The seven standard roles existed
# before; ``spacing`` and ``offset`` are read only when no standard role word is next to the number.
_STD_ROLES = (
    ("diameter", re.compile(r"\b(?:diameter|dia\.?|bolt\s+circles?|pcd|pitch\s+circle)\b|[Ø⌀ø]", re.I),
                re.compile(r"\b(?:diameter|dia\.?|holes?|bores?|counterbores?|countersinks?|bolt\s+circles?|pcd|pitch\s+circle)\b|[Ø⌀ø]", re.I)),
    ("radius", re.compile(r"\b(?:radius|rad\.?|radii)\b", re.I), re.compile(r"\b(?:radius|rad\.?|radii)\b", re.I)),
    ("thickness", re.compile(r"\b(?:thickness|thick)\b", re.I), re.compile(r"\b(?:thickness|thick)\b", re.I)),
    ("length", re.compile(r"\b(?:length|long)\b", re.I), re.compile(r"\b(?:length|long)\b", re.I)),
    ("width", re.compile(r"\b(?:width|wide)\b", re.I), re.compile(r"\b(?:width|wide)\b", re.I)),
    ("height", re.compile(r"\b(?:height|tall|vertical)\b", re.I),
               re.compile(r"\b(?:height|tall|vertical|high(?!\s*[- ]\s*(?:precision|tolerance|quality|accuracy|speed|strength|"
                          r"resolution|performance|temperature|density|stress|load)))\b", re.I)),
    ("depth", re.compile(r"\b(?:depth|deep)\b", re.I), re.compile(r"\b(?:depth|deep)\b", re.I)),
)
_EXT_ROLES = (
    ("spacing", re.compile(r"\b(?:spacing|pitch|interval)\b", re.I),
                re.compile(r"\b(?:apart|pitch|spacing|on\s+cent(?:er|re)|cent(?:er|re)\s*-?\s*to\s*-?\s*cent(?:er|re)|c\s*/\s*c)\b", re.I)),
    ("offset", None,
               re.compile(r"\b(?:from|off|away\s+from|in\s+from|inboard\s+of|outboard\s+of|clear\s+of)\b", re.I)),
)
_ROLE_NAMES = ("length", "width", "height", "thickness", "diameter", "radius", "depth")
_AFTER_BRIDGE = re.compile(r"\s*(?:[A-Za-z][A-Za-z\-]*\s*){0,2}")      # at most two words between number and feature
_LIST_CONTINUATION = re.compile(r"\s*(?:and|or|&|\+|plus|then)\s*(?P<value>" + _NUMBER + r")\s*(?P<unit>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_AFTER_A_NUMBER = re.compile(r"\d\s*(?:" + _UNIT_WORD + r")\s*(?:[A-Za-z]+\s+)?$", re.I)   # a role word that follows a value
_ROLE_OF_TO = re.compile(   # "the depth of the pocket to 12 mm", "the width of the slot at 4 mm"
    r"\b(?P<role>depth|diameter|length|width|height|thickness)\s+of\s+(?:the\s+|a\s+|an\s+|its\s+)?(?:[A-Za-z]+\s+){0,2}(?:to|at)\s*$", re.I)
_PREDICATE_END = re.compile(r"\s+(?:and|or|but|then|which|whereas|while)\b", re.I)
_BEFORE_BRIDGE_TOKENS = r"(?:of|to|the|is|are|was|were|to\s+be|should\s+be|must\s+be|=|:|diameter|dia\.?|radius|depth|length|width|height|thick|thickness|size|nominal|overall|exact)"
_BEFORE_BRIDGE = re.compile(r"(?:\s*(?:" + _BEFORE_BRIDGE_TOKENS + r")){0,3}\s*")
_QUALIFIER_OUTER = re.compile(r"\b(?:outer|outside|external|overall|body)\s+(?:\w+\s+)?$", re.I)
_QUALIFIER_INNER = re.compile(r"\b(?:inner|inside|internal|central|cent(?:er|re)|bore|through)\s+(?:\w+\s+)?$", re.I)
_QUALIFIER_BASE = re.compile(r"\b(?:base|bottom|floor)\s+(?:\w+\s+)?$", re.I)
_APPROX_BEFORE = re.compile(r"(?:about|approximately|approx\.?|roughly|around|close\s+to|almost|nearly|circa|somewhere\s+(?:around|near|about)|~|≈)\s*$", re.I)
_APPROX_AFTER = re.compile(r"^\s*(?:or\s+so|give\s+or\s+take|approximately|roughly|about)\b", re.I)
_CURRENT_CUE = re.compile(r"\b(?:measured|measures|measurement|actual|currently|current|existing|original|old|as[- ]built|was|were|reads|shows)\b", re.I)
_TARGET_CUE = re.compile(
    r"\b(?:make|makes|use|using|want|wants|need|needs|require|requires|should|shall|must|target|design|nominal|instead|change|changed|set|new|"
    r"to|into|increase|decrease|extend|shorten|reduce|grow|lengthen|widen|narrow|thicken|enlarge|shrink|raise|lower|adjust|revise|"
    r"model|models|modelled|modeled|build|built|create|recreate|reconstruct|draw|sketch|extrude|cut|drill|add|adds|added)\b", re.I)


def _unit(unit: str) -> str:
    unit = unit.lower()
    if unit.startswith("mm") or unit.startswith("millimet"):
        return "mm"
    if unit.startswith("cm") or unit.startswith("centimet"):
        return "cm"
    if unit in ('"', "in", "inch", "inches"):
        return "inch"
    if unit in ("m", "meter", "meters", "metre", "metres"):
        return "m"
    if unit in ("ft", "foot", "feet"):
        return "ft"
    if unit.startswith("deg") or unit == "°":
        return "deg"
    return unit


# mm-per-unit of the length units the reader knows (pure conversion factors; the recon flow has
# its own table in recon.units — this one keeps task_spec importable without FreeCAD).
_UNIT_TO_MM_FACT = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "inch": 25.4, "ft": 304.8}
# a part-scale advisory band in mm: outside it a stated dimension is worth ONE confirmation
# question, never a rejection and never a silent change (a 500 mm plate is unusual, not invalid)
_PLAUSIBLE_MM = (0.05, 2000.0)


def _unit_facts(numeric: dict, unqualified: list) -> dict:
    """Plain facts about the request's unit usage (no preference is invented): the units actually
    stated, how many numbers carry none, and whether more than one unit appears. The copilot asks
    the units question ONCE when numbers lack units (mm, cm, m, inch, ft, or auto-detect), and every
    number with an explicit unit keeps its meaning exactly — 25.4 mm is never reinterpreted.

    Only facts that carry signal are emitted: a fully-stated single-unit request adds nothing
    to the block (the injected spec has a size budget — the block must not swell on requests
    that need no guidance)."""
    stated = sorted({str(u) for u in (numeric.get("units") or set())})
    facts: dict = {}
    if len(stated) > 1:
        facts["stated_units"] = stated
        facts["mixed_units"] = True
    if unqualified:
        facts["unqualified_numbers"] = len(unqualified)
    return facts


def _plausibility(dimensions: list) -> list:
    """ADVISORY plausibility notes for STATED dimensions — never a rejection, never a change:
    an unusual size under its own unit (a possible slip: '1000 inches long', '500 mm thick') or a
    stated hole diameter that cannot fit inside the stated host face. The copilot confirms with the
    user before building; a confirmed value is built exactly as stated."""
    out = []

    def mm_of(row) -> float | None:
        value = row.get("value") if isinstance(row, dict) else None
        factor = _UNIT_TO_MM_FACT.get(str(row.get("unit") or "")) if isinstance(row, dict) else None
        return float(value) * factor if _number(value) and factor else None

    for row in dimensions:
        size_mm = mm_of(row)
        if size_mm is None or row.get("kind") == "current_state":
            continue
        role, value, unit = str(row.get("role") or "?"), row.get("value"), row.get("unit")
        if size_mm > _PLAUSIBLE_MM[1]:
            out.append({"kind": "unusually_large", "role": role, "value": value, "unit": unit,
                        "as_mm": round(size_mm, 3), "source": "inferred", "evidence": row.get("evidence"),
                        "note": f"{value} {unit} = {round(size_mm, 1)} mm — unusually large for a part; "
                                "confirm it is intentional (never changed silently)"})
        elif 0.0 < size_mm < _PLAUSIBLE_MM[0]:
            out.append({"kind": "unusually_small", "role": role, "value": value, "unit": unit,
                        "as_mm": round(size_mm, 6), "source": "inferred", "evidence": row.get("evidence"),
                        "note": f"{value} {unit} = {round(size_mm, 6)} mm — unusually small for a part; "
                                "confirm it is intentional (never changed silently)"})
    # a stated thickness larger than the host's stated face extents reads like a slip, not an error
    extents = [mm_of(row) for row in dimensions
               if str(row.get("role") or "") in ("length", "width", "unspecified")]
    for row in dimensions:
        thick_mm = mm_of(row) if str(row.get("role") or "") == "thickness" else None
        if thick_mm is not None and extents and all(e is not None for e in extents) and thick_mm > max(extents):
            out.append({"kind": "thickness_exceeds_face", "role": "thickness", "value": row.get("value"),
                        "unit": row.get("unit"), "as_mm": round(thick_mm, 3),
                        "face_mm": round(max(extents), 3), "source": "inferred", "evidence": row.get("evidence"),
                        "note": f"a {round(thick_mm, 1)} mm thickness exceeds the stated face extent of "
                                f"{round(max(extents), 1)} mm — plausible but unusual; confirm it is intentional "
                                "(never changed silently)"})
    # a stated hole diameter larger than the host's smallest stated face extent cannot fit inside it
    # (a bare "100 mm plate" carries role "unspecified" — it is still the host's only stated extent)
    faces = [mm_of(row) for row in dimensions
             if str(row.get("role") or "") in ("length", "width", "unspecified")]
    holes = [row for row in dimensions if str(row.get("role") or "") == "diameter"]
    if faces and all(f is not None for f in faces) and holes:
        min_face = min(f for f in faces if f is not None)
        for row in holes:
            hole_mm = mm_of(row)
            if hole_mm is not None and hole_mm > min_face:
                out.append({"kind": "cannot_fit", "role": "diameter", "value": row.get("value"),
                            "unit": row.get("unit"), "as_mm": round(hole_mm, 3), "host_face_mm": round(min_face, 3),
                            "source": "inferred", "evidence": row.get("evidence"),
                            "note": f"a {round(hole_mm, 1)} mm hole cannot fit entirely inside a face of "
                                    f"{round(min_face, 1)} mm — ask how to proceed (larger plate, smaller "
                                    "hole or a different arrangement)"})
    return out


def _sentence_start(prompt: str, position: int) -> int:
    """Offset of the sentence (text after the last ``. ; ? !`` or new line) that holds ``prompt[position]``."""
    start = 0
    for match in _SENTENCE_BREAK.finditer(prompt, 0, position):
        start = match.end()
    return start


def _clause_prefix(prompt: str, start: int, window: int) -> str:
    """The last ``window`` characters before ``start``, cut at the last clause break."""
    return _CLAUSE_BREAK.split(prompt[max(0, start - window):start])[-1]


_NEGATED_BEFORE = re.compile(r"(?:\bnot|n't|\bnever|\bno\s+need\s+(?:to\s+be|to|for)|\bneedn't|\bwithout|\bavoid)\b[^.;]{0,22}$", re.I)


def _negated_before(prompt: str, position: int):
    """The negation that governs the word at ``position`` ("don't", "never", "no need to be"), as a match whose
    span ends at ``position`` - or None."""
    return _NEGATED_BEFORE.search(prompt, max(0, position - 40), position)


def _words(text: str, limit: int) -> str:
    """``text`` trimmed to its first ``limit`` words (the tail of a quoted phrase)."""
    words = text.split()
    return " ".join(words[:limit])


# ---- features ------------------------------------------------------------------------------------------
def _f(feature_type: str, pattern: str, roles: str | tuple[str, ...] = (), implied: str | None = None, flags=re.I) -> dict:
    """One feature-noun class: its words, the roles of the numbers it may own, and the role that "N unit <feature>"
    alone states (only where that reading is already the convention of this module: holes are diameters, a fillet
    is a radius)."""
    return {"type": feature_type, "rx": re.compile(pattern, flags), "roles": frozenset((roles,)) if isinstance(roles, str) else frozenset(roles),
            "implied": implied}


# In order: a noun of an earlier class hides the general noun it contains ("through holes" is not also a "hole").
_FEATURES = (
    _f("through_hole", r"\b(?:through|thru)[- ]holes?\b", ("diameter", "depth"), "diameter"),
    _f("blind_hole", r"\bblind[- ]holes?\b", ("diameter", "depth"), "diameter"),
    _f("tapped_hole", r"\b(?:tapped|threaded)(?:\s+(?:M\d{1,3}(?:\.\d+)?(?:\s*[x×]\s*\d+(?:\.\d+)?)?|[Ø⌀ø]\s*\d+(?:\.\d+)?))*\s+holes?\b",
       ("diameter", "depth"), "diameter"),
    _f("hole", r"\b(?:holes?|bores?)\b", ("diameter", "depth"), "diameter"),
    _f("counterbore", r"\b(?:counter[- ]?bores?|counter[- ]?bored|cbores?)\b", ("diameter", "depth"), "diameter"),
    _f("countersink", r"\b(?:counter[- ]?sinks?|counter[- ]?sunk|csks?)\b", ("diameter", "depth", "angle"), "diameter"),
    _f("keyway", r"\bkey[- ]?ways?\b|\bkey\s+slots?\b", ("width", "length", "depth")),
    _f("bearing_seat", r"\b(?:bearing|shaft|motor|gear|pulley|coupling)\s+(?:seats?|fits?|pockets?|bores?|holes?)\b", ("diameter", "depth"), "diameter"),
    _f("slot", r"\bslots?\b", ("length", "width", "depth")),
    _f("boss", r"\bboss(?:es)?\b", ("diameter", "height")),       # "bosses?" never matched the singular noun
    _f("pocket", r"\bpockets?\b", ("length", "width", "depth")),
    _f("pad", r"\bpads?\b", ("length", "width", "height", "thickness")),
    _f("fillet", r"\bfillets?\b|\brounded\s+(?:corners?|edges?)\b|\bround\s+the\s+(?:corners?|edges?)\b|\bcorner\s+radi(?:us|i)\b|"
                 r"\bedge\s+radi(?:us|i)\b|\bradiused\b", ("radius",), "radius"),
    _f("chamfer", r"\bchamfers?\b", ("length", "width")),
    _f("groove", r"\bgrooves?\b", ("width", "depth")),
    _f("step", r"\b[Ss]teps?\b"),                                  # case-sensitive: not the STEP file format
    _f("recess", r"\brecess(?:es)?\b", ("length", "width", "depth")),
    _f("wall", r"\bwalls?\b", ("height", "thickness")),
    _f("thin_section", r"\bthin[- ](?:sections?|panels?)\b", ("thickness",)),
    _f("spherical_feature", r"\b(?:spherical|spheres?)\b"),
    _f("curved_surface", r"\bcurved surfaces?\b"),
    _f("bolt_circle", r"\b(?:bolt|pitch|hole)\s+circles?\b|\bbolt\s+patterns?\b|\bpcd\b", ("diameter",), "diameter"),
    _f("pattern", r"\b(?:patterns?|arrays?)\b"),
    _f("thread", r"\bthreads?\b|\bthreaded\b", ("diameter", "length")),
    _f("shaft", r"\bshafts?\b", ("diameter", "length")),
    _f("hub", r"\bhubs?\b", ("diameter", "length", "height")),
    _f("flange", r"\bflanges?\b", ("diameter", "thickness")),
    _f("rib", r"\b(?:ribs?|gussets?)\b", ("thickness", "height", "length")),
    _f("standoff", r"\bstandoffs?\b", ("diameter", "height", "length")),
    _f("lid", r"\b(?:lids?|covers?)\b", ("thickness",)),
    _f("lip", r"\b(?:lips?|rims?)\b", ("thickness", "width")),
    _f("snap_fit", r"\bsnap[- ]fits?\b|\bsnap\s+(?:hooks?|latches?|tabs?)\b"),
    _f("vent", r"\bvents?\b", ("width", "length", "depth")),
    _f("cutout", r"\b(?:cut[- ]?outs?|openings?|apertures?)\b", ("width", "length", "depth", "diameter")),
    _f("notch", r"\bnotch(?:es)?\b", ("width", "depth", "length")),
    _f("shell", r"\b(?:hollow|shells?|shelled|cavities|cavity)\b", ("thickness",)),
    _f("leg", r"\blegs?\b", ("length", "width", "thickness")),
    _f("tab", r"\b(?:tabs?|ears?|lugs?)\b", ("thickness", "width", "diameter")),
    _f("shoulder", r"\bshoulders?\b", ("diameter", "length")),
    _f("taper", r"\b(?:tapers?|tapered|cones?|conical)\b", ("diameter", "length", "angle")),
    _f("bend", r"\bbends?\b", ("radius", "angle")),
)
_FEATURE_BY_TYPE = {entry["type"]: entry for entry in _FEATURES}

# The parameters that define a feature of each class ("a|b": either one). Used only to say which ones the request
# did NOT state; no value is ever filled in.
_FEATURE_PARAMETERS = {
    "through_hole": ("diameter",), "hole": ("diameter",), "tapped_hole": ("diameter",),
    "blind_hole": ("diameter", "depth"), "counterbore": ("diameter", "depth"), "countersink": ("diameter", "angle"),
    "slot": ("width", "length|depth"), "keyway": ("width", "length|depth"), "groove": ("width", "depth"),
    "pocket": ("width", "length|diameter", "depth"), "recess": ("width", "length|diameter", "depth"),
    "boss": ("diameter", "height"), "pad": ("width", "length|diameter", "height|thickness"),
    "fillet": ("radius",), "chamfer": ("length|width",), "rib": ("thickness", "height"),
    "wall": ("thickness",), "thin_section": ("thickness",), "shell": ("thickness",),
    "shaft": ("diameter", "length"), "hub": ("diameter", "length|height"), "standoff": ("diameter", "height|length"),
    "flange": ("diameter", "thickness"), "bolt_circle": ("diameter",), "thread": ("diameter",),
    "lid": ("thickness",), "lip": ("thickness",), "tab": ("thickness",), "leg": ("length", "thickness"),
    "bend": ("radius|angle",), "taper": ("angle|diameter",), "shoulder": ("diameter", "length"),
    "notch": ("width", "depth"), "bearing_seat": ("diameter", "depth"),
}
_ARCHETYPE_PARAMETERS = {
    "plate": ("length", "width", "thickness"), "thin_panel": ("length", "width", "thickness"),
    "bracket": ("length", "width", "thickness"), "enclosure": ("length", "width", "height", "thickness"),
    "box": ("length", "width", "height"), "block": ("length", "width", "height"),
    "shaft": ("diameter", "length"), "flange": ("diameter", "thickness"),
    "disk": ("diameter", "thickness"), "rotational_part": ("diameter", "length"),
}

_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "both": 2, "a pair of": 2, "a couple of": 2, "a dozen of": 12}
_COUNT_FILLER = (r"equal|identical|matching|same|through|thru|blind|tapped|threaded|counterbored|countersunk|drilled|reamed|"
                 r"plain|straight|pilot|clearance|locating|fixing|mounting|pivot|guide|small|large|big|little|tiny|deep|shallow|"
                 r"round|circular|square|rectangular|simple|separate|different|additional|extra|new|vertical|horizontal|"
                 r"radial|axial|central|centred|centered|aligned|equally|evenly|spaced|symmetrical|symmetric|internal|external|"
                 r"closed|open|side|top|bottom|front|back|corner")
_COUNT_PREFIX = re.compile(
    r"(?<![\w./-])(?<!\d\s[x×]\s)(?<!\d\s[x×])(?<!\d[x×]\s)(?<!\d[x×])"
    r"(?P<n>\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|both|a\s+pair\s+of|a\s+couple\s+of|a\s+dozen\s+of)"
    r"(?P<sep>\s*[x×]\s*)?"
    r"(?:\s+(?:" + _COUNT_FILLER + r")"
    r"|\s+M\d{1,3}(?:\.\d+)?(?:\s*[x×]\s*\d+(?:\.\d+)?)?"
    r"|\s+(?:#[1-9]\d?(?:-\d{1,3})?|[1-9]\d?/\d{1,2}-\d{1,3})"
    r"|\s+[Ø⌀ø]\s*\d+(?:\.\d+)?"
    r"|\s+" + _NUMBER + r"\s*(?:" + _UNIT_WORD + r")" + r"(?=$|[^a-z]))*\s*$", re.I)
_NEGATION = re.compile(
    r"\b(?:(?:no|without|exclude|excluding|omit|omitting|avoid|avoiding|ignore|ignoring|skip|skipping|disregard|disregarding|"
    r"leave\s+out|leaving\s+out|leave\s+off|drop|dropping|but\s+not|except\s+for|except)\s+"
    r"(?:any\s+|the\s+|all\s+|a\s+|an\s+|my\s+|those\s+|these\s+|other\s+|more\s+)?(?:\w+\s+){0,2}"
    r"|no\s+need\s+(?:to\s+|for\s+)(?:\w+\s+){0,3}"
    r"|(?:do\s+not|don't|dont|never|must\s+not|mustn't|should\s+not|shouldn't|not)\s+"
    r"(?:add|include|make|create|put|cut|drill|model|use|apply|bother\s+with|want|need|have)\s+(?:any\s+|the\s+|a\s+|an\s+)?(?:\w+\s+){0,2})$",
    re.I)
_NEGATION_VERB = re.compile(r"^\s*(?:no|without|exclude|excluding|omit|omitting|avoid|avoiding|ignore|ignoring|skip|skipping|disregard|"
                            r"disregarding|leave\s+out|leaving\s+out|leave\s+off|drop|dropping|but\s+not|except\s+for|except|"
                            r"do\s+not|don't|dont|never|must\s+not|mustn't|should\s+not|shouldn't|not)\b", re.I)
_DETERMINER = re.compile(r"^(?:any|the|all|a|an|my|those|these|other|more)\s+", re.I)
_QUALIFIER_STOP = {"or", "and", "of", "to", "for", "with", "any", "the", "a", "an", "all", "those", "these", "other", "more"}
_FEATURE_CONDITION = re.compile(
    r"^\s*(?:(?:larger|bigger|greater|smaller|less|thinner|deeper|shallower|wider|narrower)\s+than\s+|(?:under|below|over|above)\s+)[^,.;]{1,30}", re.I)
_OPTIONAL_BEFORE = re.compile(
    r"\b(?:optional(?:ly)?|if\s+(?:desired|possible|convenient|easy|it\s+helps|time\s+permits)|nice\s+to\s+have|"
    r"not\s+(?:required|necessary|mandatory|essential)|can\s+be\s+omitted|feel\s+free\s+to|(?:may|might)\s+(?:have|include|add|get|be))\s+(?:\w+\s+){0,2}$", re.I)
_OPTIONAL_AFTER = re.compile(
    r"^\s*(?:is|are|would\s+be|can\s+be)?\s*(?:optional|nice\s+to\s+have|not\s+(?:required|necessary)|can\s+be\s+(?:omitted|left\s+out|skipped))\b", re.I)


def _feature_count(prompt: str, start: int, noun: str):
    """The count stated right before a feature noun ("four 8 mm holes", "4x M6 tapped holes"), or None."""
    prefix = _clause_prefix(prompt, start, 48)
    match = _COUNT_PREFIX.search(prefix)
    if not match:
        return None
    if match.group("sep") and prefix[match.end("sep"):].lstrip()[:1].isdigit():
        return None                                  # "40 x 20 mm opening": a size, not 40 openings
    token = match.group("n").lower()
    value = int(token) if token.isdigit() else _COUNT_WORDS[token]
    rest = prefix[match.end("n"):]
    if token.isdigit() and not noun.endswith("s") and re.fullmatch(r"\s*(?:mm|cm|in|inch(?:es)?|\")\s*", rest, re.I):
        return None                                  # "a 4 mm hole": the 4 is the size of one hole
    if token.isdigit() and not noun.endswith("s") and re.search(
            r"\b(?:a|an|one)\s+$", prefix[:match.start("n")], re.I) and not rest.strip():
        return None                                  # "a 12 hole": one hole of size 12 — a unitless size, never 12 holes
    return value


def _optional(prompt: str, start: int, end: int) -> bool:
    prefix = prompt[max(0, start - 40):start]
    return bool(_OPTIONAL_BEFORE.search(prefix) or _OPTIONAL_AFTER.match(prompt[end:end + 40]))


def _feature_mentions(prompt: str) -> list[dict]:
    """Every feature noun of the request in the order of the vocabulary: the kept (non-overlapping, most specific
    first) matches with their count, optionality and the negation they sit in, if any."""
    kept: list[dict] = []
    for entry in _FEATURES:
        for match in entry["rx"].finditer(prompt):
            start, end = match.span()
            if any(start < item["end"] and end > item["start"] for item in kept):
                continue
            negation = _NEGATION.search(prompt[max(0, start - 48):start])
            tail = _FEATURE_CONDITION.match(prompt[end:end + 40])
            kept.append({"type": entry["type"], "start": start, "end": end, "text": match.group(0),
                         "count": _feature_count(prompt, start, match.group(0)),
                         "optional": _optional(prompt, start, end),
                         "negation": negation.group(0).strip() if negation else None,
                         "condition": (tail.group(0).strip(), end, end + tail.end()) if tail else None})
    return kept


def _positive(mentions: list[dict]) -> list[dict]:
    return [item for item in mentions if not item["negation"]]


def _feature_before(mentions: list[dict], prompt: str, position: int, limit: int = 80, strict: bool = False):
    """The nearest requested (not excluded) feature noun before ``position`` in the same sentence, or None.
    ``strict`` (ownership of a value): a clause that names another subject or holds another number ends the reach."""
    base = _sentence_start(prompt, position)
    best = None
    for item in _positive(mentions):
        if base <= item["end"] <= position and item["end"] > position - limit and (best is None or item["end"] > best["end"]):
            if strict and _introduces_subject(prompt[item["end"]:position]):
                break
            best = item
    return best


_SUBJECT_NOUNS = re.compile(r"bracket|plate|enclosure|housing|casing|shaft|flange|panel|box|case|block|disk|washer|part|body|model|"
                            r"component|piece|item", re.I)


def _introduces_subject(text: str) -> bool:
    """The words between a feature noun and a value hold another number, or a determiner followed by a part or
    feature noun ("..., and the plate about 5 mm"): the value is not the feature's."""
    if re.search(r"\d", text):
        return True
    return any(_feature_noun(found.group(1)) or _SUBJECT_NOUNS.fullmatch(found.group(1))
               for found in re.finditer(r"\b(?:the|a|an|its|their|my|this|that)\s+([A-Za-z]+)", text, re.I))


def _feature_after(mentions: list[dict], prompt: str, position: int, limit: int = 40):
    """The nearest requested feature noun after ``position`` in the same sentence, or None."""
    best = None
    for item in _positive(mentions):
        if position <= item["start"] < position + limit and _sentence_start(prompt, item["start"]) == _sentence_start(prompt, max(0, position - 1)) \
                and (best is None or item["start"] < best["start"]):
            best = item
    return best


def _before_adjacent(prompt: str, start: int, mentions: list[dict]):
    """The feature noun a number hangs on from the left ("wall thickness 3 mm", "holes of 6 mm"), or None."""
    best = None
    for item in mentions:
        if start - 22 < item["end"] <= start and (best is None or item["end"] > best["end"]):
            best = item
    if best and _BEFORE_BRIDGE.fullmatch(prompt[best["end"]:start]):
        return best
    return None


def _role_of(prompt: str, start: int, end: int, mentions: list[dict], window: int = 18) -> dict:
    """What the number at ``prompt[start:end]`` measures and the feature it is attached to.

    ``role``: a standard role word after the number wins ("120 mm long"), then the feature noun after it ("10 mm
    counterbore" - a diameter by the convention of this module), then a standard role word before it ("thickness
    5 mm"), and only then the extended words ("25 mm apart", "10 mm from the edge"). ``owner``: the feature class
    named right next to the number. A role word that sits in another clause never reaches over the clause break.
    ``window``: how far back a role word is looked for (wider for ranges, bounds and tolerances: "the thickness
    should be between 2 mm and 3 mm")."""
    tail = prompt[end:end + 40]
    continuation = _LIST_CONTINUATION.match(tail)    # "5 mm and 8 mm thickness": the words after the LAST value
    while continuation is not None:
        tail = tail[continuation.end():]
        continuation = _LIST_CONTINUATION.match(tail)
    after = _CLAUSE_BREAK.split(tail, maxsplit=1)[0]
    after = _PREDICATE_END.split(after, maxsplit=1)[0]   # "12 mm and decrease the slot width to 4": a new predicate
    after = re.split(r"\d", after, maxsplit=1)[0]          # a role word beyond the next number is not this one's
    std_after = sorted((m.start(), m.end(), role) for role, _before, rx in _STD_ROLES for m in [rx.search(after)] if m)
    named = None
    for item in mentions:                                   # the NEAREST feature noun after the number
        offset = item["start"] - end
        if 0 <= offset and item["end"] - end <= len(after):
            if named is None or item["start"] < named["start"]:
                if _AFTER_BRIDGE.fullmatch(after[:offset]):
                    named = item
    adjacent = _before_adjacent(prompt, start, mentions)
    owner = tuple(dict.fromkeys(((named["type"],) if named is not None else ())
                                + ((adjacent["type"],) if adjacent is not None else ())))
    owner_text = tuple(item["text"] for item in (named, adjacent) if item is not None)
    word = None
    role = None
    if named is None:
        if std_after:
            role, word = std_after[0][2], (end + std_after[0][0], end + std_after[0][1])
        else:
            for name, _before, rx in _EXT_ROLES:
                found = rx.search(after)
                if found:
                    role, word = name, (end + found.start(), end + found.end())
                    break
        if role is None:
            before = prompt[max(0, start - window):start]
            if window > 18:
                before = re.split(r"\d", before)[-1]           # a role word before another number is that one's
            best = None
            for name, rx, _after in _STD_ROLES:
                for found in rx.finditer(before):
                    if _AFTER_A_NUMBER.search(prompt[max(0, start - window - 14):start - len(before) + found.start()]):
                        continue                           # "60 mm wide plate with 5 mm": "wide" is the 60's
                    if best is None or found.start() > best[0]:
                        best = (found.start(), found.end(), name)
            if best is None:
                stated = _ROLE_OF_TO.search(prompt[max(0, start - max(44, window)):start])   # "increase the depth of the pocket to 12 mm"
                if stated is not None:
                    best = (0, 0, stated.group("role").lower())
            if best is None:
                for name, rx, _after in _EXT_ROLES:
                    if rx is None:
                        continue
                    for found in rx.finditer(before):
                        if best is None or found.start() > best[0]:
                            best = (found.start(), found.end(), name)
            if best is not None:
                role, word = best[2], (start - len(before) + best[0], start - len(before) + best[1])
    else:
        if std_after and std_after[0][0] < named["start"] - end:
            role, word = std_after[0][2], (end + std_after[0][0], end + std_after[0][1])
        else:
            later = [item for item in std_after if item[0] >= named["end"] - end]
            if later:
                role, word = later[0][2], (end + later[0][0], end + later[0][1])
            else:
                role = _FEATURE_BY_TYPE[named["type"]]["implied"]
    if role is None and adjacent is not None:
        role = _FEATURE_BY_TYPE[adjacent["type"]]["implied"]
    return {"role": role or "unspecified", "owner": owner, "owner_text": owner_text, "word": word}


def _qualifier(prompt: str, reading: dict) -> str | None:
    """What the measured quantity belongs to when the words say so: a lexical qualifier ("outer diameter",
    "base thickness"), then the feature class next to the number ("10 mm counterbore" against "8 mm holes"),
    with a bore kept apart from other holes. Values of one role with different qualifiers are different
    quantities, not a conflict."""
    word = reading["word"]
    if word is not None:
        before = prompt[max(0, word[0] - 16):word[0]]
        for pattern, name in ((_QUALIFIER_OUTER, "outer"), (_QUALIFIER_INNER, "inner"), (_QUALIFIER_BASE, "base")):
            if pattern.search(before):
                return name
    if reading["owner"]:
        if reading["owner"] == ("hole",) and any(text.lower().startswith("bore") for text in reading.get("owner_text", ())):
            return "bore"
        return "+".join(dict.fromkeys(reading["owner"]))
    return None


def _is_current_state(prompt: str, start: int) -> bool:
    """The number describes the PRESENT state (what the mesh or the old part measures), not a requested value: a
    state word earlier in the same sentence and no request word between it and the number."""
    text = prompt[_sentence_start(prompt, start):start]
    cues = list(_CURRENT_CUE.finditer(text))
    return bool(cues) and not _TARGET_CUE.search(text, cues[-1].end())


def _is_approximate(prompt: str, start: int, end: int) -> bool:
    return bool(_APPROX_BEFORE.search(prompt[max(0, start - 24):start]) or _APPROX_AFTER.match(prompt[end:end + 20]))


_OP_NOUNS = {"drill": "hole", "bore": "hole", "tap": "hole", "pocket": "pocket", "pad": "pad", "padd": "pad",
             "fillet": "fillet", "filett": "fillet", "chamfer": "chamfer", "counterbore": "counterbore",
             "countersink": "countersink", "groove": "groove", "thread": "thread", "revolv": "revolution",
             "extrude": "pad"}


def _op_term(word: str) -> str:
    """The feature an operation word names ("drilling" -> hole, "extruded" -> pad); a feature noun
    names itself; a verb with no single feature ("mill", "cut") stays the verb."""
    w = word.lower()
    if w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if w.endswith("ing"):
        w = w[:-3]
    return _OP_NOUNS.get(w, w)


def _operation_order(prompt: str) -> list[dict]:
    """Record a simple explicit feature order without inferring dependencies: feature nouns
    ("pocket after pad") and operation phrases ("drill the holes before milling the slot"). The
    operation words keep what they name — "drill" is a hole, "mill" stays "mill"."""
    terms = "pad|pocket|hole|slot|boss|fillet|chamfer|groove|counterbore|countersink|revolution"
    verbs = (r"drill\w*|bor(?:e|ing)\w*|tap\w*|pocket\w*|pad\w*|fillet\w*|chamfer\w*|counterbore\w*|countersink\w*|"
             r"groove\w*|thread\w*|revolv\w*|extrud\w*|mill\w*|cut\w*")
    gap = r"[^.;:!?]{0,40}?"
    patterns = (
        re.compile(rf"\b(?P<first>{terms})s?\s+before\s+(?:a\s+|the\s+)?(?P<second>{terms})s?\b", re.I),
        re.compile(rf"\b(?P<second>{terms})s?\s+after\s+(?:a\s+|the\s+)?(?P<first>{terms})s?\b", re.I),
        re.compile(rf"\b(?P<first>{terms})s?\s+(?:then|followed\s+by)\s+(?:a\s+|the\s+)?(?P<second>{terms})s?\b", re.I),
        re.compile(rf"\b(?P<first>{verbs})\b{gap}\b(?:before|then|followed\s+by)\b{gap}\b(?P<second>{verbs})\b",
                   re.I),
        re.compile(rf"\b(?P<second>{verbs})\b{gap}\bafter\b{gap}\b(?P<first>{verbs})\b", re.I),
    )
    rows = []
    for pattern in patterns:
        for match in pattern.finditer(prompt):
            before, after = _op_term(match.group("first")), _op_term(match.group("second"))
            if before == after or any(row["before"] == before and row["after"] == after for row in rows):
                continue
            rows.append({"id": f"operation_order_{len(rows) + 1:03d}", "before": before, "after": after,
                         "source": "user", "evidence": match.group(0)})
    return rows


# ---- numbers ---------------------------------------------------------------------------------------------
_REFERENCE_TARGET = re.compile(r"\b(?:mesh|original|scan|reference|source|import(?:ed)?|model|part|file|stl|obj|design|drawing)\b", re.I)
_FROM_TO = re.compile(r"\bfrom\s+(?P<a>" + _NUMBER + r")\s*(?P<au>" + _UNIT_WORD + r")" + _AHEAD +
                      r"\s+(?:to|into|down\s+to|up\s+to)\s+(?P<b>" + _NUMBER + r")\s*(?P<bu>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_CHANGE_WORD = re.compile(
    r"\b(?:change|changed|increase|increased|decrease|decreased|extend|extended|shorten|shortened|reduce|reduced|grow|"
    r"lengthen|widen|narrow|thicken|adjust|adjusted|set|make|made|go|goes|went|revise|revised|raise|raised|lower|lowered|"
    r"resize|edit|modified?|altered?|vary|varies)\b", re.I)
_UNQUALIFIED_ROLE_NAMES = {"thick": "thickness", "long": "length", "wide": "width", "tall": "height", "high": "height",
                           "deep": "depth", "apart": "spacing", "pitch": "spacing", "dia": "diameter", "rad": "radius"}
_NUMERIC_KEYS = ("ranges", "tolerances", "locations", "angles", "dimensions", "unqualified")
_BOUNDS = ((_MIN_BOUND, "minimum", True), (_MAX_BOUND, "maximum", True), (_POST_MIN, "minimum", True),
           (_POST_MAX, "maximum", True), (_STRICT_MIN, "minimum", False), (_STRICT_MIN_WORD, "minimum", False),
           (_STRICT_MAX, "maximum", False))


def _extract_numeric(prompt: str, mentions: list[dict], modifying: bool) -> tuple[dict, dict]:
    """Every number of the request in the class it was stated in (range, one-sided bound, tolerance, coordinate,
    angle, dimension, unitless value), read in that order so that no number is claimed twice. Rows keep their
    text position in the parallel ``spans`` lists. Keys starting with ``_`` are resolved by ``build()``."""
    out = {"ranges": [], "tolerances": [], "locations": [], "angles": [], "dimensions": [], "unqualified": [],
           "chains": [], "changes": [], "within": [], "units": set()}
    spans = {key: [] for key in _NUMERIC_KEYS}
    special: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return not any(start < b and end > a for a, b in special)

    def keep(key: str, start: int, end: int, row: dict) -> dict:
        out[key].append(row)
        spans[key].append((start, end))
        special.append((start, end))
        return row

    def dimension(start: int, end: int, value: float, unit_text: str, evidence: str) -> dict:
        reading = _role_of(prompt, start, end, mentions)
        row = {"role": reading["role"], "value": value, "unit": _unit(unit_text), "evidence": evidence,
               "_owner": reading["owner"], "_qualifier": _qualifier(prompt, reading)}
        if _is_current_state(prompt, start):
            row["kind"] = "current_state"            # a measurement / the old part: not a requested value
        if _is_approximate(prompt, start, end):
            row["approximate"] = True                # "about 10 mm": the tolerance is NOT invented
        return row

    def qualified(row: dict, start: int, end: int) -> dict:
        """A range, bound or tolerance with its role (looked for further back) and, when the words name one, the
        feature it belongs to ("the lid no more than 2 mm thick")."""
        reading = _role_of(prompt, start, end, mentions, 44)
        row["role"] = reading["role"]
        qualifier = _qualifier(prompt, reading)
        if qualifier is None:
            near = _feature_before(mentions, prompt, start, 60, strict=True)
            if near is not None and reading["role"] in _FEATURE_BY_TYPE[near["type"]]["roles"]:
                qualifier = near["type"]
        if qualifier:
            row["qualifier"] = qualifier
        return row

    for match in _WITHIN_OF.finditer(prompt):        # "within 0.1 mm of the mesh" (accuracy) / "… of the edge"
        target = _words(match.group("target"), 4)
        out["within"].append({"kind": "accuracy" if _REFERENCE_TARGET.search(target) else "near",
                              "value": float(match.group("value")), "unit": _unit(match.group("unit")), "target": target,
                              "evidence": match.group(0), "start": match.start()})
        special.append(match.span())
    for match in _TOLERANCE_ASYM.finditer(prompt):   # "+0.1/-0.2 mm": a band, not a diameter of 0.2 mm
        upper = lower = None
        for sign, number in ((match.group("sign1"), match.group("a")), (match.group("sign2"), match.group("b"))):
            if sign == "+":
                upper = float(number)
            else:
                lower = -float(number)
        keep("tolerances", *match.span(), qualified({
            "value": None, "upper": upper, "lower": lower, "unit": _unit(match.group("ub")), "evidence": match.group(0)}, *match.span()))
    for match in _TOLERANCE.finditer(prompt):
        start, end = match.span()
        if free(start, end):
            unit = _unit(match.group("unit"))
            keep("tolerances", start, end, qualified({"value": float(match.group("value")), "unit": unit, "evidence": match.group(0)}, start, end))
            if unit != "deg":
                out["units"].add(unit)
    for match in _FROM_TO.finditer(prompt):          # "from 60 mm to 75 mm"
        start, end = match.span()
        if not free(start, end):
            continue
        first = _role_of(prompt, match.start("a"), match.end("au"), mentions, 44)
        out["units"].update((_unit(match.group("au")), _unit(match.group("bu"))))
        if modifying or _CHANGE_WORD.search(prompt[_sentence_start(prompt, start):start]):
            before = dimension(match.start("a"), match.end("au"), float(match.group("a")), match.group("au"),
                               prompt[match.start("a"):match.end("au")])
            before["kind"] = "current_state"         # the value that is being changed
            after = dimension(match.start("b"), match.end("bu"), float(match.group("b")), match.group("bu"),
                              prompt[match.start("b"):match.end("bu")])
            after["role"], after["_owner"] = first["role"], first["owner"]
            keep("dimensions", match.start("a"), match.end("au"), before)
            keep("dimensions", match.start("b"), match.end("bu"), after)
            out["changes"].append({"role": first["role"], "_from": before, "_to": after, "evidence": match.group(0)})
        else:                                        # "lengths from 90 mm to 100 mm": a span, not two values
            keep("ranges", start, end, qualified({"minimum": float(match.group("a")), "maximum": float(match.group("b")),
                                                  "unit": _unit(match.group("bu")), "evidence": match.group(0), "_from_to": True}, start, end))
    for pattern in (_RANGE, _RANGE_BOTH):
        for match in pattern.finditer(prompt):
            start, end = match.span()
            if not free(start, end) or (match.group("join") == "and" and not match.group("between")):
                continue
            low, high = float(match.group("low")), float(match.group("high"))
            unit = _unit(match.group("unit"))
            row = {"minimum": min(low, high), "maximum": max(low, high), "unit": unit, "evidence": match.group(0)}
            if low > high:
                row["_swapped"] = True
            keep("ranges", start, end, qualified(row, start, end))
            out["units"].add(unit)
    conditions = [(item["condition"][1], item["condition"][2]) for item in mentions if item["condition"]]
    for pattern, side, inclusive in _BOUNDS:
        for match in pattern.finditer(prompt):
            start, end = match.span()
            if not free(start, end) or any(start < b and end > a for a, b in conditions):
                continue                                # a size condition of a feature ("holes under 3 mm")
            unit = _unit(match.group("unit"))
            keep("ranges", start, end, qualified({"minimum": None, "maximum": None, "unit": unit, "evidence": match.group(0)},
                                                 start, match.end("unit"))
                 | {side: float(match.group("value"))} | ({} if inclusive else {"inclusive": False}))
            out["units"].add(unit)
    for match in _LOCATION.finditer(prompt):
        if free(*match.span()):
            unit = _unit(match.group("unit")) if match.group("unit") else None
            keep("locations", *match.span(), {"axis": match.group("axis").lower(), "value": float(match.group("value")),
                                              "unit": unit, "evidence": match.group(0)})
            if unit:
                out["units"].add(unit)
    for match in _ANGLE.finditer(prompt):
        if free(*match.span()):
            keep("angles", *match.span(), {"value": float(match.group("value")), "unit": "deg", "evidence": match.group(0)})
    for match in _FRACTION_DIMENSION.finditer(prompt):     # "3/4 inch" (was read as 4 inch)
        if free(*match.span()) and int(match.group("den")):
            row = dimension(*match.span(), float(match.group("whole") or 0) + int(match.group("num")) / int(match.group("den")),
                            match.group("unit"), match.group(0))
            row["expression"] = (match.group("whole") + " " if match.group("whole") else "") + f"{match.group('num')}/{match.group('den')}"
            keep("dimensions", *match.span(), row)
            out["units"].add(row["unit"])
    for match in _CHAIN.finditer(prompt):            # "100 x 60 x 5 mm": one unit, several numbers
        start, end = match.span()
        if not free(start, end):
            continue
        numbers = [(match.start("head") + found.start(), match.start("head") + found.end())
                   for found in _CHAIN_NUMBER.finditer(match.group("head"))]
        if any(not free(a, b) for a, b in numbers):
            continue
        chain = {"id": f"chain_{len(out['chains']) + 1:03d}", "unit": _unit(match.group("unit")), "evidence": match.group(0),
                 "values": len(numbers), "_last": numbers[-1],
                 "_list": bool(re.search(r"\b(?:and|or)\b|,\s", match.group("head"), re.I))}
        out["chains"].append(chain)
        for a, b in numbers[:-1]:
            keep("unqualified", a, b, {"role": _role_of(prompt, a, b, mentions)["role"], "value": float(prompt[a:b]),
                                       "unit": None, "evidence": prompt[a:b], "group": chain["id"]})
    last_of_chain = {chain["_last"]: chain["id"] for chain in out["chains"]}

    def claimed(start: int, end: int) -> bool:           # inside "holes under 3 mm": a feature condition, not a dimension
        return any(start < b and end > a for a, b in conditions)

    for match in _DIMENSION.finditer(prompt):
        start, end = match.span()
        if not free(start, end) or claimed(start, end):
            continue
        row = dimension(start, end, float(match.group("value")), match.group("unit"), match.group(0))
        if (start, match.end("value")) in last_of_chain:
            row["group"] = last_of_chain[(start, match.end("value"))]
        keep("dimensions", start, end, row)
        out["units"].add(row["unit"])
    for match in _UNQUALIFIED_DIMENSION.finditer(prompt):     # "5 thick", "120 long", "25 apart"
        start, end = match.span()
        if free(start, end) and not claimed(start, end):
            name = _UNQUALIFIED_ROLE_NAMES.get(match.group("role").lower().rstrip("."), match.group("role").lower().rstrip("."))
            keep("unqualified", start, end, {"role": name, "value": float(match.group("value")), "unit": None,
                                             "evidence": match.group(0)})
    for pattern, name in ((_UNQUALIFIED_ROLE_FIRST, None), (_UNQUALIFIED_DIAMETER, "diameter"), (_UNQUALIFIED_RADIUS, "radius")):
        for match in pattern.finditer(prompt):                # "thickness 5", "Ø10", "R5"
            start, end = match.span()
            if free(start, end) and not claimed(start, end):
                word = name or _UNQUALIFIED_ROLE_NAMES.get(match.group("role").lower().rstrip("."), match.group("role").lower())
                keep("unqualified", start, end, {"role": word, "value": float(match.group("value")), "unit": None,
                                                 "evidence": match.group(0)})
    for item in mentions:                                   # "a 12 hole": the size of ONE feature, its unit left out
        if item["negation"] or item["text"].endswith("s") or item["count"] is not None:
            continue
        window = prompt[max(0, item["start"] - 14):item["start"]]
        found = re.search(r"(?<![\w./-])(?P<value>" + _NUMBER + r")\s+$", window)
        if not found or not re.search(r"\b(?:a|an|one)\s+$", window[:found.start("value")], re.I):
            continue
        a = max(0, item["start"] - 14) + found.start("value")
        b = max(0, item["start"] - 14) + found.end("value")
        if not free(a, b) or claimed(a, b):
            continue
        implied = _FEATURE_BY_TYPE[item["type"]]["implied"]
        keep("unqualified", a, b, {"role": (implied or "diameter").split("|")[0], "value": float(found.group("value")),
                                   "unit": None, "evidence": prompt[a:item["end"]], "size_of": item["type"]})
    for key in ("ranges", "tolerances", "locations", "angles"):     # text order, so ids and later zips agree
        order = sorted(range(len(out[key])), key=lambda index: spans[key][index][0])
        out[key] = [out[key][index] for index in order]
        spans[key] = [spans[key][index] for index in order]
    return out, spans


def _resolve_dimensions(numeric: dict, spans: dict, mentions: list[dict], prompt: str, declared, requested: set) -> tuple:
    """The dimension lists with their ids, in text order. A unit the request declares for all its dimensions
    ("all dimensions in mm") resolves the unitless values; without one they stay unqualified with ``unit: None``."""
    rows = [(start, end, row) for (start, end), row in zip(spans["dimensions"], numeric["dimensions"])]
    loose = [(start, end, row) for (start, end), row in zip(spans["unqualified"], numeric["unqualified"])]
    if declared is not None:
        rows += [(start, end, {**row, "unit": declared[0], "unit_evidence": declared[1],
                              "_owner": _role_of(prompt, start, end, mentions)["owner"]}) for start, end, row in loose]
        loose = []
    rows.sort(key=lambda item: item[0])
    dimensions, dim_spans = [], []
    for start, end, row in rows:
        owner = [name for name in row.pop("_owner", ()) if name in requested]
        named = bool(owner)
        if not owner:
            near = _feature_before(mentions, prompt, start, 60, strict=True)
            if near is not None and row["role"] in _FEATURE_BY_TYPE[near["type"]]["roles"]:
                owner = [near["type"]]
        qualifier = row.pop("_qualifier", None)
        if qualifier is None and not named and owner:
            qualifier = owner[0]
        row.update({"id": f"dimension_{len(dimensions) + 1:03d}", "source": "user", "confidence": None,
                    "_types": owner, "_named": named})
        if qualifier:
            row["qualifier"] = qualifier
        dimensions.append(row)
        dim_spans.append((start, end))
    unqualified, unq_spans = [], []
    for start, end, row in loose:
        reading = _role_of(prompt, start, end, mentions)
        owner = [name for name in reading["owner"] if name in requested]
        qualifier = _qualifier(prompt, reading) if owner else None
        row.update({"id": f"unqualified_dimension_{len(unqualified) + 1:03d}", "source": "user", "_types": owner})
        if qualifier:
            row["qualifier"] = qualifier
        unqualified.append(row)
        unq_spans.append((start, end))
    return dimensions, dim_spans, unqualified, unq_spans


# ---- features and what belongs to them -------------------------------------------------------------------
def _build_features(mentions: list[dict]) -> list[dict]:
    """One row per requested feature class, in the order of the vocabulary."""
    features = []
    for entry in _FEATURES:
        found = [item for item in _positive(mentions) if item["type"] == entry["type"]]
        if not found:
            continue
        counts = {item["count"] for item in found[:12] if item["count"] is not None}
        conditions = []
        for item in found:
            if item["condition"] is None:
                continue
            text = item["condition"][0]
            size = re.search(r"(" + _NUMBER + r")\s*(" + _UNIT_WORD + r")", text, re.I)
            conditions.append({"comparator": ">" if re.search(r"larger|bigger|greater|over|above|more", text, re.I) else "<",
                               "value": float(size.group(1)) if size else None, "unit": _unit(size.group(2)) if size else None,
                               "source": "user", "evidence": text})
        features.append({"id": f"feature_{len(features) + 1:03d}", "type": entry["type"],
                         "count": next(iter(counts)) if len(counts) == 1 else None,
                         "mentions": [{"count": item["count"], "optional": item["optional"], "evidence": item["text"]} for item in found[:12]],
                         "source": "user", "evidence": [item["text"] for item in found[:12]],
                         "dimension_ids": [], "confidence": None, "parameters": {}, "conditions": conditions})
    return features


def _exclusion_qualifier(negation: str) -> str | None:
    """The adjective that narrows an exclusion ("without the mounting bosses" -> "mounting"); None when the
    negation only lists features ("without holes or slots") or names none."""
    rest = re.sub(r"^\s*(?:no\s+need\s+(?:to|for))", "", negation, flags=re.I)
    rest = re.sub(r"^\s*(?:do\s+not|don't|dont|never|must\s+not|mustn't|should\s+not|shouldn't|not)\s+"
                  r"(?:add|include|make|create|put|cut|drill|model|use|apply|bother\s+with|want|need|have)\s+", "", rest, flags=re.I)
    verb = _NEGATION_VERB.match(rest)
    words = _DETERMINER.sub("", rest[verb.end():].strip() if verb else "").split()
    words = [word for word in words if word.lower() not in _QUALIFIER_STOP]
    return " ".join(words) if words and not any(_feature_noun(word) for word in words) else None


def _feature_noun(word: str) -> bool:
    return any(entry["rx"].fullmatch(word) for entry in _FEATURES)


def _build_exclusions(mentions: list[dict]) -> list[dict]:
    """The features the request rules out, with the words that narrow or size the exclusion when there are any."""
    rows = []
    for item in mentions:
        if not item["negation"]:
            continue
        row = {"id": f"exclusion_{len(rows) + 1:03d}", "type": item["type"], "source": "user", "evidence": item["text"]}
        qualifier = _exclusion_qualifier(item["negation"])
        if qualifier:
            row["qualifier"] = qualifier
        if item["condition"]:
            row["condition"] = item["condition"][0]
        rows.append(row)
    return rows


def _link_features(prompt: str, mentions: list[dict], features: list[dict], dimensions: list[dict], dim_spans: list,
                   unqualified: list[dict], unq_spans: list, angles: list[dict], angle_spans: list,
                   threads: list[dict], thread_spans: list) -> None:
    """Give every feature the ids of what was stated for it: ``dimension_ids`` (qualified dimensions it owns) and
    ``parameters`` (role -> ids, including unitless values, angles and thread designations)."""
    by_type = {feature["type"]: feature for feature in features}

    def attach(feature_type: str, role: str, row_id: str) -> None:
        feature = by_type.get(feature_type)
        if feature is not None:
            feature["parameters"].setdefault(role, []).append(row_id)

    for row in dimensions:
        for feature_type in row.get("_types", ()):
            by_type[feature_type]["dimension_ids"].append(row["id"])
            attach(feature_type, row["role"], row["id"])
    for (start, end), row in zip(unq_spans, unqualified):
        reading = _role_of(prompt, start, end, mentions)
        for feature_type in reading["owner"]:
            attach(feature_type, row["role"], row["id"])
        if not reading["owner"]:
            near = _feature_before(mentions, prompt, start, 60, strict=True)
            if near is not None and row["role"] in _FEATURE_BY_TYPE[near["type"]]["roles"]:
                attach(near["type"], row["role"], row["id"])
    for (start, end), row in zip(angle_spans, angles):
        near = _feature_after(mentions, prompt, end, 30) or _feature_before(mentions, prompt, start, 30)
        if near is not None:
            attach(near["type"], "angle", row["id"])
    for (start, end), row in zip(thread_spans, threads):
        near = _feature_after(mentions, prompt, end, 30) or _feature_before(mentions, prompt, start, 30)
        if near is not None:
            attach(near["type"], "thread", row["id"])


# ---- how the features relate ------------------------------------------------------------------------------
_CONSTRAINTS = (
    ("symmetry", re.compile(r"\bsymmetr\w*\b", re.I)),
    ("equal_spacing", re.compile(r"\b(?:equally spaced|equal spacing)\b", re.I)),
    ("equal_dimensions", re.compile(r"\b(?:same size|identical|equal dimensions|equal (?:holes?|slots?|bosses?))\b", re.I)),
    ("alignment", re.compile(r"\b(?:aligned|alignment|line up|in line)\b", re.I)),
    ("concentricity", re.compile(r"\b(?:concentric|coaxial)\b", re.I)),
    ("parallelism", re.compile(r"\bparallel\b", re.I)),
    ("perpendicularity", re.compile(r"\bperpendicular\b", re.I)),
    ("inside", re.compile(r"\binside\b", re.I)),
    ("outside", re.compile(r"\boutside\b", re.I)),
)
_RELATIONSHIPS = (
    ("concentric_with", re.compile(r"\b(?:concentric|coaxial|co-axial)\s+(?:with|to|on|around|over)\s+(?:the\s+|its\s+|each\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("centered_on", re.compile(r"\b(?:centred|centered)\s+(?:on|around|over|at)\s+(?:the\s+|its\s+|each\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("parallel_to", re.compile(r"\bparallel\s+(?:to|with)\s+(?:the\s+|its\s+|each\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("perpendicular_to", re.compile(r"\b(?:perpendicular|square|normal)\s+(?:to|with)\s+(?:the\s+|its\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("aligned_with", re.compile(r"\b(?:aligned|in\s+line|lined\s+up|collinear)\s+(?:with|to)\s+(?:the\s+|its\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("flush_with", re.compile(r"\bflush\s+(?:with|against)\s+(?:the\s+|its\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("at_end_of", re.compile(r"\b(?:at|on|by)\s+(?:the\s+)?(?:(?:other|opposite|far|near)\s+)?ends?\s+of\s+(?:the\s+|its\s+|each\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("between", re.compile(r"\b(?:between|midway\s+between)\s+(?:the\s+)?(?P<target>[^,.;]{1,40})", re.I)),
    ("same_as", re.compile(r"\b(?:same\s+(?:[a-z]+\s+){0,2}as|identical\s+to|equal\s+to|matches?|matching)\s+(?:the\s+|its\s+|that\s+of\s+)?(?P<target>[^,.;]{0,40})", re.I)),
)
_TARGET_END = re.compile(r"\s+(?:and|or|but|then|so\s+that|so\s+the|which|whereas|while)\b", re.I)   # a second clause starts
_COORDINATED = re.compile(r"\s*(?:,|and|or|but|also|plus|as\s+well\s+as|\s)+\s*(?:also\s+)?", re.I)
_PREPOSITION_PARTICLE = re.compile(
    r"\b(?:depends?|dependent|based|count|focused|insist|rely|relies|agreed|decided|planned|work|working|keen|hooked|set|"
    r"built|carried|drawing|drawn|set)\s+$", re.I)
_PREPOSITIONS = (
    (re.compile(r"\b(?:inside(?:\s+of)?|within|in)\s+", re.I), "inside"),
    (re.compile(r"\b(?:outside(?:\s+of)?|off)\s+", re.I), "outside"),
    (re.compile(r"\b(?:on\s+top\s+of|atop|on)\s+", re.I), "on"),
    (re.compile(r"\b(?:underneath|beneath|under|below)\s+", re.I), "under"),
)
_PREPOSITION_BRIDGE = re.compile(
    r"(?:the\s+|a\s+|an\s+|its\s+|each\s+|every\s+)?(?:" + _NUMBER + r"\s*(?:" + _UNIT_WORD + r")\s*)?(?:[A-Za-z]+\s+)?")
_CORNER_SHAPE = re.compile(r"\b(?:rounded|round|sharp|chamfered|filleted|radiused|square|chamfer|fillet|smooth|soft)\s+$", re.I)
_LOCATIONS = (
    ("origin", re.compile(r"\b(?:at\s+the\s+origin|cent(?:ered|red)\s+on\s+the\s+origin)\b", re.I)),
    ("centerline", re.compile(r"\b(?:cent(?:er|re)\s*-?\s*(?:line|lines|axis|plane)|mid\s*-?\s*plane|midline|"
                              r"(?:along|on|around)\s+the\s+[xyz]\s*-?\s*axis)\b", re.I)),
    ("corner", re.compile(r"\b(?:(?:at|in|on|near|by|toward|towards|close\s+to)\s+)?(?:the\s+|each\s+|every\s+|"
                          r"all\s+(?:(?:four|4)\s+)?(?:of\s+the\s+)?(?:the\s+)?|both\s+)?"
                          r"(?:(?:outer|inner|top|bottom|front|back|rounded|mounting|far)\s+){0,2}corners?\b"
                          r"(?!\s*(?:radius|radii|fillet\w*|chamfer\w*|round\w*))", re.I)),
    ("center", re.compile(r"\b(?:at|in|on)\s+(?:the\s+|its\s+)?(?:very\s+)?(?:cent(?:er|re)|middle)\b"
                          r"(?:\s+of\s+(?:the\s+|its\s+)?(?P<reference>[a-z][a-z \-]{1,24}))?|"
                          r"\b(?:cent(?:ered|red)|in\s+the\s+middle)\b(?:\s+(?:on|in|at|over|along)\s+(?:the\s+|its\s+)?(?P<reference2>[a-z][a-z \-]{1,24}))?|"
                          r"\baround\s+the\s+cent(?:er|re)\b", re.I)),
    ("mid", re.compile(r"\bmid\s*-?\s*(?:length|width|height|way|ways|point|span)\b|\bhalf\s*-?\s*way\b(?:\s+(?:along|up|down|across)\b)?", re.I)),
    ("end", re.compile(r"\b(?:at|on|by|from|to)\s+(?:the\s+|its\s+|each\s+|both\s+|either\s+)?"
                       r"(?:(?:other|opposite|far|near|front|back|left|right|drive|driven|output|input|threaded|free|upper|lower)\s+){0,2}ends?\b"
                       r"(?:\s+of\s+(?:the\s+|its\s+)?(?P<reference3>[a-z][a-z \-]{1,24}))?|\bat\s+both\s+ends\b", re.I)),
    ("edge", re.compile(r"\b(?:from|in\s+from|off|near|by|along|next\s+to|close\s+to)\s+(?:the\s+|each\s+|every\s+|both\s+|either\s+|opposite\s+)?"
                        r"(?:(?:top|bottom|left|right|front|back|long|longer|short|shorter|near|far|inner|outer|inside|outside|upper|lower|straight|"
                        r"curved|bent|vertical|horizontal)\s+){0,2}edges?\b", re.I)),
    ("face", re.compile(r"\b(?:on|in|at|from|to|by)\s+(?:the\s+|its\s+|each\s+|every\s+|both\s+|either\s+|opposite\s+)?"
                        r"(?:(?:top|bottom|front|back|left|right|near|far|inner|outer|inside|outside|upper|lower|end|side|flat|vertical|horizontal|"
                        r"topmost|bottommost|inward|outward|uppermost)\s+){1,3}(?:faces?|sides?|surfaces?|walls?|ends?|base|underside|top)\b|"
                        r"\b(?:on\s+top|from\s+below|from\s+above|on\s+the\s+underside|underneath)\b", re.I)),
)
_OFFSET_REFERENCE = re.compile(r"\s*(?:from|off|away\s+from|in\s+from|inboard\s+of|outboard\s+of|clear\s+of)\s+([^,.;]{1,40})", re.I)
_OFFSET_TAIL = re.compile(r"(?:mm|cm|in|inch(?:es)?|\")\s*$", re.I)
_SPACING_EQUAL = re.compile(r"\b(?:equally|evenly|uniformly)\s+spaced|\bequal(?:ly)?\s+spacing|\beven\s+spacing|\bconstant\s+spacing|"
                            r"\bsame\s+spacing|\bidentical\s+spacing\b", re.I)
_ANGLE_INTERVAL = re.compile(r"^\s*(?:intervals?|apart|steps|spacing|increment)\b", re.I)
_SYMMETRY = re.compile(r"\bsymmetr\w*\b(?:\s*(?:about|around|across|along|with\s+respect\s+to|relative\s+to|"
                       r"on\s+(?:either\s+)?side\s+of|either\s+side\s+of|over)\s+(?:the\s+|its\s+)?"
                       r"(?P<about>(?:(?!\s+(?:and|or|but|then)\b)[^,.;]){1,40}))?|"
                       r"\bmirror(?:ed|ing)?\s+(?:about|across|around|over)\s+(?:the\s+|its\s+)?"
                       r"(?P<about2>(?:(?!\s+(?:and|or|but|then)\b)[^,.;]){1,40})", re.I)
_GRID = re.compile(r"\b(?:a\s+|an\s+)?(?P<rows>\d{1,2})\s*(?:x|×|by)\s*(?P<columns>\d{1,2})\s+(?P<what>array|grid|pattern|matrix|rows?|columns?)\b", re.I)
_ROWS_OF = re.compile(r"\b(?:a\s+|in\s+)?(?P<rows>\d{1,2})\s+(?P<what>rows?|columns?)\s+of\b", re.I)
_ONE_PER = re.compile(r"\b(?:one|a\s+single|1)\s+(?:[a-z]+\s+){0,2}?(?:per|in\s+each|on\s+each|at\s+each|for\s+each|in\s+every|on\s+every)\s+"
                      r"(?:the\s+|each\s+|every\s+)?(?P<place>[^,.;]{1,30})", re.I)
_REPEAT = re.compile(r"\b(?:repeat(?:ed|s)?|repl(?:y|ies|ied|icate[d]?|ication)|cop(?:y|ies|ied)|duplicat(?:e|es|ed|ion)|"
                     r"do\s+the\s+same|again|likewise|identically|same\s+(?:on|at|for|with))\b"
                     r"(?:\s+(?:the\s+)?(?:(?!\s+(?:and|or|but|then)\b)[^,.;]){0,40})?", re.I)
_BOTH = re.compile(r"\b(?:on|at|in|for)\s+both\s+(?:sides|faces|ends|walls|edges)\b|\b(?:both|all(?:\s+(?:four|4))?)\s+(?:sides|faces|ends|walls|edges)\b", re.I)
_DEPENDENCIES = (
    ("depends_on", re.compile(r"\b(?:depends?\s+on|dependent\s+on|driven\s+by|based\s+on|derived\s+from|determined\s+by|linked\s+to|tied\s+to|"
                              r"constrained\s+(?:to|by))\s+(?:the\s+|its\s+)?(?P<target>[^,.;]{1,50})", re.I)),
    ("requires", re.compile(r"\b(?:requires?|needs?(?!\s+(?:to\s+be|not)\b)|must\s+(?:have|include|fit|match|clear)|calls\s+for)\s+(?:the\s+|its\s+|a\s+|an\s+)?(?P<target>[^,.;]{1,50})", re.I)),
    ("enables", re.compile(r"\b(?:so\s+that|in\s+order\s+to|to\s+allow|to\s+let|so\s+the|which\s+lets|enabling|to\s+make\s+sure)\s+(?:the\s+)?(?P<target>[^,.;]{1,50})", re.I)),
    ("fit", re.compile(r"\b(?:to\s+fit|fits?\s+(?:around|over|into|onto|inside|within|on)|clearance\s+for|"
                       r"to\s+(?:match|clear|accommodate|accept|hold|house|mount|carry|support|seat|locate))\s*(?:the\s+|a\s+|an\s+)?(?P<target>[^,.;]{0,40})", re.I)),
)
_DESIGN_INTENT = (
    ("fastener", re.compile(r"\b(?:for|to\s+(?:fit|take|accept|hold))\s+(?:the\s+|a\s+|an\s+)?(?P<value>M\d{1,2}(?:\.\d+)?|#\d{1,2}(?:-\d{1,3})?|"
                            r"[1-9]\d?/\d{1,2}(?:-\d{1,3})?)\s+(?:x\s*\d+(?:\.\d+)?\s+)?(?P<kind>screws?|bolts?|machine\s+screws?|set\s+screws?|"
                            r"cap\s+screws?|nuts?|threads?)", re.I)),
    ("fit", re.compile(r"\b(?P<value>clearance|tight|press|interference|snug|sliding|running|loose|light\s+press|transition)\s+(?:fit|holes?)\b", re.I)),
    ("purpose", re.compile(r"\b(?:to|for)\s+(?P<value>mount\w*|hold\w*|support\w*|guid\w*|align\w*|locat\w*|clamp\w*|attach\w*|connect\w*|hous\w*|protect\w*|"
                           r"seal\w*|carry\w*|seat\w*|retain\w*|secure\w*|fasten\w*|hinge\w*|clip\w*|snap\w*|enclos\w*)", re.I)),
    ("manufacturing", re.compile(r"\b(?P<value>3d[- ]print\w*|fdm|sla|machin\w*|cnc|milled|turned|laser[- ]cut\w*|sheet\s+metal|bent|press[- ]brake|"
                                 r"injection[- ]mould\w*|injection[- ]mold\w*|casting|cast|extrud\w*|water[- ]jet)\b", re.I)),
    ("assembly", re.compile(r"\b(?P<value>mates?\s+with|assembl\w*|bolt(?:ed)?\s+to|screw(?:ed)?\s+(?:to|into)|plugs?\s+into|stacks?\s+(?:with|on)|"
                            r"aligns?\s+with)\b[^,.;]{0,30}", re.I)),
)
_NEGATIVE_PREFIX = re.compile(
    r"\b(?:(?:do\s+not|don't|dont|never|must\s+not|mustn't|should\s+not|shouldn't|shall\s+not|will\s+not|won't|cannot|"
    r"is\s+not\s+to|are\s+not\s+to|no\s+need\s+to|not\s+necessary\s+to|without|avoid|refrain\s+from|"
    r"make\s+sure\s+(?:not\s+to|you\s+don't|you\s+do\s+not)|be\s+careful\s+not\s+to)\s+)(?P<action>[^.;,\n]{1,70})", re.I)
_NEGATIVE_ACTION = re.compile(
    r"^\s*(?P<verb>approximat\w*|simplif\w*|guess\w*|assum\w*|infer\w*|estimat\w*|round\w*|merg\w*|smooth\w*|fillet\w*|chamfer\w*|"
    r"thicken\w*|rotat\w*|mov\w*|scal\w*|resiz\w*|rescal\w*|mirror\w*|convert\w*|chang\w*|modif\w*|alter\w*|split\w*|combin\w*|"
    r"delet\w*|remov\w*|omit\w*|extrud\w*|pattern\w*|us\w*|apply\w*|offset\w*|tweak\w*|adjust\w*|subdivid\w*|triangulat\w*|"
    r"heal\w*|repair\w*|fix\w*|clean\w*|decimat\w*|snap\w*|reposition\w*|renam\w*|group\w*|hid\w*|export\w*|sav\w*|overwrit\w*|"
    r"ask\w*|bother\w*|worry\w*|touch\w*|disturb\w*|distort\w*|boolean\w*|fuse\w*|unify\w*|refine\w*|"
    r"sharp\s+(?:edges?|corners?)|[a-z]+\s+(?:edges|corners))", re.I)
# ("don't approximate ...": the object must start with a modelling verb, "ignore the logo": any short object)
_NEGATIVE_PATTERNS = ((_NEGATIVE_PREFIX, "verb"), (re.compile(
    r"\b(?P<verb>leave\s+out|leaving\s+out|leave\s+off|ignore|ignoring|omit|omitting|skip|skipping|disregard|drop|dropping)\s+"
    r"(?P<action>(?:(?!\s+(?:and|or|but)\b)[^.;,\n]){1,50})", re.I), "object"))


def _statements(prompt: str, mentions: list[dict], dimensions: list[dict], dim_spans: list, unqualified: list[dict],
                unq_spans: list, angles: list[dict], angle_spans: list, features: list[dict]) -> dict:
    """The lists that hold what the request says about relations, places, arrangement, purpose and prohibitions.
    A phrase under negation is never recorded as a requirement: it goes to ``negated_requirements``."""
    out = {"constraints": [], "relationships": [], "negated_requirements": [], "feature_locations": [], "spacing": [],
           "symmetry": [], "repetition": [], "dependencies": [], "design_intent": [], "negative_instructions": []}
    seen_negations: set = set()

    def negated(position: int) -> bool:
        return _negated_before(prompt, position) is not None

    def add(name: str, row: dict, prefix: str) -> dict:
        row.update({"id": f"{prefix}_{len(out[name]) + 1:03d}", "source": "user"})
        out[name].append(row)
        return row

    def negated_row(type_name: str, **row) -> None:
        key = (type_name, row.get("evidence"))
        if key not in seen_negations:
            seen_negations.add(key)
            out["negated_requirements"].append({"id": f"negated_requirement_{len(out['negated_requirements']) + 1:03d}",
                                                "source": "user", "type": type_name, **row})

    for name, rx in _CONSTRAINTS:
        for match in rx.finditer(prompt):
            if negated(match.start()):
                negated_row(name, evidence=match.group(0))
            else:
                out["constraints"].append({"type": name, "source": "user", "evidence": match.group(0)})
    out["relationships"] = ([{"type": "around_each", "source": "user", "evidence": m.group(0)}
                             for m in re.finditer(r"\baround\s+each\s+hole\b", prompt, re.I)]
                            + [{"type": "preserve_positions", "source": "user", "evidence": m.group(0)}
                               for m in re.finditer(r"\b(?:keep|preserve|retain)\b.{0,35}\b(?:hole|feature) positions\b", prompt, re.I)])
    phrases = sorted((match.start(), name, match) for name, rx in _RELATIONSHIPS for match in rx.finditer(prompt))
    previous = None
    for start, name, match in phrases:
        target = _TARGET_END.split(match.group("target"), maxsplit=1)[0] if match.group("target") else ""
        end = match.start("target") + len(target) if match.group("target") else match.end()
        if name == "between" and re.match(r"\s*(?:the\s+|a\s+|an\s+)?\d", target):
            continue                                    # "between 2 mm and 3 mm": a range, not a relation
        if previous is not None and start < previous[1]:
            continue                                    # a phrase inside the one before it
        subject = None
        if previous is not None and _COORDINATED.fullmatch(prompt[previous[1]:start]):
            subject = previous[2]                       # "holes aligned with X and flush with Y": one subject
        if subject is None:
            found = _feature_before(mentions, prompt, start, 60)
            subject = found["type"] if found is not None else None
        row = {"type": name, "evidence": prompt[start:end]}
        if subject is not None:
            row["subject"] = subject
        if target.strip():
            row["target"] = _words(target, 5)
        if negated(start):
            negated_row(name, **row)
        else:
            out["relationships"].append({"id": f"relationship_{len(out['relationships']) + 1:03d}", "source": "user", **row})
        previous = (start, end, subject)
    for rx, name in _PREPOSITIONS:
        for match in rx.finditer(prompt):          # "holes in the 60 mm leg": a feature in / on / under another one
            if _PREPOSITION_PARTICLE.search(prompt[max(0, match.start() - 24):match.start()]):
                continue                               # "depends on": the particle of a verb, not a place
            target = None
            for item in _positive(mentions):
                if match.end() <= item["start"] < match.end() + 40 and _PREPOSITION_BRIDGE.fullmatch(prompt[match.end():item["start"]]):
                    target = item
                    break
            subject = _feature_before(mentions, prompt, match.start(), 40)
            if target is None or subject is None or negated(match.start()):
                continue
            out["relationships"].append({
                "id": f"relationship_{len(out['relationships']) + 1:03d}", "type": name, "source": "user",
                "subject": subject["type"], "target": target["type"], "target_evidence": prompt[match.end():target["end"]],
                "evidence": prompt[match.start():target["end"]]})
    taken: list[tuple[int, int]] = []
    located: list[tuple[int, dict]] = []
    mirrored = [found.span() for found in _SYMMETRY.finditer(prompt)]
    for place, rx in _LOCATIONS:
        for match in rx.finditer(prompt):
            start, end = match.span()
            if any(start < b and end > a for a, b in taken):
                continue
            if any(a <= start and end <= b for a, b in mirrored):
                continue                               # "symmetric about the centerline": the symmetry row says it
            if place == "corner" and _CORNER_SHAPE.search(prompt[max(0, start - 14):start]):
                continue                               # "rounded corners" names a fillet, not a place
            if place == "end" and prompt[end:end + 1] == ",":
                continue                               # "at the end, add ...": discourse, not a place
            if place == "edge" and _OFFSET_TAIL.search(prompt[max(0, start - 12):start]):
                continue                               # "20 mm from each edge": the offset row says it
            taken.append((start, end))
            subject = _feature_before(mentions, prompt, start, 80) or _feature_after(mentions, prompt, end, 40)
            text = match.group(0)
            row = {"feature": subject["type"] if subject else None,
                   "place": "around_center" if place == "center" and text.lower().startswith("around") else place,
                   "evidence": text}
            if re.search(r"\b(?:each|every)\b", text, re.I):
                row["per"] = "each"
            elif re.search(r"\b(?:all|both|four|4)\b", text, re.I):
                row["per"] = "all"
            reference = next((match.group(name) for name in ("reference", "reference2", "reference3") if name in rx.groupindex and match.group(name)), None)
            if reference:
                row["reference"] = _words(reference, 4)
            located.append((start, row))
    for index, row in enumerate(dimensions):
        if row["role"] != "offset":
            continue
        start, end = dim_spans[index]
        reference = _OFFSET_REFERENCE.match(prompt[end:end + 48])
        if reference is None:
            continue
        subject = _feature_before(mentions, prompt, start, 80)
        located.append((start, {"feature": subject["type"] if subject else None, "place": "offset",
                                "reference": _words(reference.group(1), 5), "offset_dimension_ids": [row["id"]],
                                "evidence": prompt[start:end] + reference.group(0)}))
    for _start, row in sorted(located, key=lambda item: item[0]):
        add("feature_locations", row, "feature_location")
    for match in _SPACING_EQUAL.finditer(prompt):
        row = {"kind": "equal", "value": None, "evidence": match.group(0)}
        subject = _feature_before(mentions, prompt, match.start(), 80)
        if subject is not None:
            row["feature"] = subject["type"]
        add("spacing", row, "spacing")
    for rows, spans in ((dimensions, dim_spans), (unqualified, unq_spans)):
        for (start, _end), row in zip(spans, rows):
            if row["role"] == "spacing":
                near = _feature_before(mentions, prompt, start, 80)
                add("spacing", {"kind": "value", "value": row["id"], "feature": near["type"] if near else None,
                                "evidence": row["evidence"]}, "spacing")
    for (start, end), row in zip(angle_spans, angles):
        interval = _ANGLE_INTERVAL.match(prompt[end:end + 20])
        every = re.search(r"\b(?:every|at)\s*$", prompt[max(0, start - 12):start], re.I) if interval is None else None
        if interval is not None or every is not None:    # "every 30 degrees", "30 degree intervals"
            near = _feature_before(mentions, prompt, start, 80)
            evidence = (prompt[start:end + interval.end()] if interval is not None
                        else prompt[max(0, start - 12) + every.start():end])
            add("spacing", {"kind": "angular", "value": row["id"], "feature": near["type"] if near else None,
                            "evidence": evidence}, "spacing")
    for feature in features:
        if feature["type"] == "bolt_circle":
            add("spacing", {"kind": "bolt_circle", "value": feature["parameters"].get("diameter", [None])[0],
                            "feature": "bolt_circle", "evidence": feature["evidence"][0]}, "spacing")
    for match in _SYMMETRY.finditer(prompt):
        about = match.group("about") or match.group("about2")
        row = {"evidence": prompt[match.start():match.start("about" if match.group("about") else "about2") + len(about)] if about
               else match.group(0)}
        reference = _words(about, 4) if about else None
        if reference:
            row["about"] = reference
        if negated(match.start()):
            negated_row("symmetry", **row)
        else:
            add("symmetry", row, "symmetry")
    for match in _GRID.finditer(prompt):
        subject = _feature_after(mentions, prompt, match.end(), 40) or _feature_before(mentions, prompt, match.start(), 40)
        add("repetition", {"kind": "grid", "rows": int(match.group("rows")), "columns": int(match.group("columns")),
                           "feature": subject["type"] if subject else None, "evidence": match.group(0)}, "repetition")
    for match in _ROWS_OF.finditer(prompt):
        after = _feature_after(mentions, prompt, match.end(), 40)
        add("repetition", {"kind": "rows", "rows": int(match.group("rows")), "feature": after["type"] if after else None,
                           "evidence": match.group(0)}, "repetition")
    for match in _ONE_PER.finditer(prompt):
        subject = _feature_before(mentions, prompt, match.start(), 40) or _feature_after(mentions, prompt, match.end(), 20)
        row = {"kind": "one_per", "place": _words(match.group("place"), 3), "evidence": match.group(0)}
        if subject is not None:
            row["feature"] = subject["type"]
        add("repetition", row, "repetition")
    for match in _REPEAT.finditer(prompt):
        text = match.group(0)
        subject = _feature_after(mentions, prompt, match.start(), 30) or _feature_before(mentions, prompt, match.start(), 60)
        detail = text[len(text.split()[0]):].strip()
        row = {"kind": "repeat", "detail": _words(detail, 6) or None, "evidence": text}
        if subject is not None:
            row["feature"] = subject["type"]
        add("repetition", row, "repetition")
    for match in _BOTH.finditer(prompt):
        subject = _feature_before(mentions, prompt, match.start(), 60)
        row = {"kind": "both_sides", "place": _words(match.group(0), 4), "evidence": match.group(0)}
        if subject is not None:
            row["feature"] = subject["type"]
        add("repetition", row, "repetition")
    for name, rx in _DEPENDENCIES:
        for match in rx.finditer(prompt):
            row = {"kind": name, "evidence": match.group(0)}
            found = _feature_before(mentions, prompt, match.start(), 60)
            if found is not None and name != "enables":     # what "so that" enables is the purpose, not the subject
                row["subject"] = found["type"]
            row["target"] = _words(_TARGET_END.split(match.group("target"), maxsplit=1)[0], 6) or None
            if negated(match.start()):
                negated_row(name, **row)
            else:
                add("dependencies", row, "dependency")
    for name, rx in _DESIGN_INTENT:
        for match in rx.finditer(prompt):
            row = {"kind": name, "value": _words(match.group("value"), 6), "evidence": match.group(0)}
            if "kind" in rx.groupindex and match.group("kind"):
                row["detail"] = match.group("kind").lower()
            add("design_intent", row, "design_intent")
    excluded = [(item["start"], item["end"]) for item in mentions if item["negation"]]
    for rx, mode in _NEGATIVE_PATTERNS:
        for match in rx.finditer(prompt):
            span = (match.start("action"), match.end("action"))
            if any(span[0] < b and span[1] > a for a, b in excluded):
                continue                               # a feature the request rules out: that is an exclusion row
            if mode == "object":                       # "leave out the logo", "ignore the text engraving"
                row = {"action": re.sub(r"\s+", " ", match.group("verb").lower()),
                       "evidence": prompt[match.start("verb"):match.end("action")]}
                row["object"] = _words(match.group("action"), 6)
                add("negative_instructions", row, "negative_instruction")
                continue
            action = _NEGATIVE_ACTION.match(match.group("action"))
            if action is None:
                continue
            start, end = match.start("action") + action.start("verb"), match.start("action") + action.end("verb")
            rest = match.group("action")[action.end("verb"):].strip(" ,")
            row = {"action": action.group("verb").lower(), "evidence": prompt[match.start():end]}
            if rest:
                row["object"] = _words(rest, 6)
            add("negative_instructions", row, "negative_instruction")
    return out


# ---- preferences, accuracy and requested output ---------------------------------------------------------
_PRECISION_WORD = re.compile(r"\b(?:accurate|accuracy|precise|precision|exact|exactly|faithful)\b", re.I)
_PRECISION_FLAG = re.compile(r"\b(?:accurate|accuracy|precise|precision)\b", re.I)
_NOT_IMPORTANT = re.compile(r"^\s*(?:is|are|was|were)?\s*(?:not|n't)\s+(?:very\s+)?(?:important|necessary|critical|required|needed|essential)", re.I)
_PRESERVE = re.compile(
    r"\b(?:preserve|retain|keep|maintain)\b[^.;]{0,30}?\b(?:(?:all|the|existing|original|identifiable|every|my|its|their|any)\s+)?"
    r"(?!(?:measured|nominal|stated|typed|new|requested|given|exact)\b)"
    r"(?:holes?|slots?|features?|details?|geometry|shape|dimensions?|positions?|bores?|bosses?|pockets?|fillets?|chamfers?)\b"
    r"(?!\s+(?:equally|evenly|aligned|symmetr|in\s+line|at|on|in|near|where|as\s+they)\b)", re.I)
_SIMPLE_TREE = re.compile(r"\b(?:simple|simpler)\b[^;\n]{0,60}?\b(?:tree|feature|history)\b", re.I)
_APPROX = re.compile(r"\b(?:approximation|approximated|approximate(?!ly)|approximating)\b", re.I)
_MEASURED = re.compile(
    r"\b(?:keep|preserve|retain|use|using|take)\b[^.;]{0,30}?\bmeasured\b|\bmeasured\b[^.;]{0,30}?\bmesh\b|\bdimensions\s+measured\s+from\b", re.I)
_OVERRIDE_WORDS = re.compile(r"\b(?:not|n't|never|instead|rather\s+than|ignore|disregard|override|don't|do\s+not)\b", re.I)
_NOMINAL = re.compile(
    r"\bnomin(?:al|ally)\b|\bround\s+(?:the\s+)?(?:dimensions|numbers|values)|\brounded\s+dimensions\b|\bwhole\s+millimetres\b|\bround\s+numbers\b", re.I)
_WORKBENCH = re.compile(r"\bpart\s*design\b|\bpart\s+workbench\b|\bsketch[- ]based\b", re.I)
_USER_OVER_MEASURED = re.compile(
    r"\b(?:my|the\s+(?:typed|stated|given|specified))\s+dimensions?\s+instead\s+of\s+the\s+measured\s+(?:ones|values|dimensions)?|"
    r"\b(?:ignore|disregard|override|do\s+not\s+use|don't\s+use)\s+(?:the\s+)?measured\s+(?:dimensions?|values?|ones)", re.I)
_VALIDATION_WORD = re.compile(r"\bvalidat", re.I)
_NATIVE_PARAMETRIC = re.compile(r"\b(?:parametric|editable|native\s+cad|feature\s+tree)\b", re.I)
_OUTPUTS = (
    ("native_parametric", re.compile(r"\b(?:parametric|editable|feature\s+tree|native\s+(?:free\s?cad|cad)|fully\s+editable)\b", re.I)),
    ("native_solid", re.compile(r"\b(?:solid\s+(?:body|model)|as\s+a\s+solid|a\s+solid\s+model)\b", re.I)),
    ("brep", re.compile(r"\bb[\s-]?rep\b|\bboundary\s+representation\b", re.I)),
    ("step_file", re.compile(r"\b(?:step|stp)\b", re.I)),
    ("iges_file", re.compile(r"\b(?:iges|igs)\b", re.I)),
    ("stl_file", re.compile(r"\bstl\b", re.I)),
    ("dxf_file", re.compile(r"\bdxf\b|\b2d\s+drawing\b|\btechnical\s+drawing\b|\bdrawing\b", re.I)),
    ("fcstd_file", re.compile(r"\bfcstd\b|\bfreecad\s+file\b", re.I)),
    ("measurement_report", re.compile(r"\b(?:measure(?:ment)?\s+report|report|list\s+of\s+dimensions|dimensions\s+(?:list|table)|measure\s+(?:the|it|this)|inspect|analy[sz]e)\b", re.I)),
    ("validation_report", re.compile(r"\b(?:validat\w+|verify|verification|deviation\s+report|compare\s+(?:to|with|against))\b", re.I)),
)
_FORMAT_KINDS = {"native_solid", "brep", "step_file", "iges_file", "stl_file", "dxf_file", "fcstd_file"}
_OUTPUT_VERB = re.compile(r"\b(?:export(?:ed|s)?|save[ds]?|convert(?:ed)?|output|deliver(?:ed)?|generate|produce|need|want|give\s+me|as|to|into)\s+(?:\w+\s+){0,3}$", re.I)
_INPUT_WORD = re.compile(r"\b(?:this|from|import(?:ed)?|load(?:ed)?|input|source|reconstruct(?:ed)?)\s+(?:\w+\s+){0,2}$", re.I)
_CORRECTION = re.compile(
    r"\b(?:actually|instead|sorry|i\s+mean(?:t)?|correction|oops|forget\s+(?:that|what)|scratch\s+that|never\s?mind|"
    r"on\s+second\s+thought|no\s+wait|hold\s+on)\b", re.I)
_INSTEAD_OF = re.compile(r"(?P<a>" + _NUMBER + r")\s*(?P<au>" + _UNIT_WORD + r")" + _AHEAD +
                         r"\s*,?\s*(?:instead\s+of|rather\s+than|not)\s+(?P<b>" + _NUMBER + r")\s*(?P<bu>" + _UNIT_WORD + r")" + _AHEAD, re.I)
_DIRECTION_BEFORE = re.compile(
    r"\b(?P<verb>increase|decrease|extend|shorten|reduce|grow|lengthen|widen|narrow|thicken|enlarge|shrink|raise|lower)\b[^.;]{0,30}?\bto\s+$", re.I)
_HOLE_TYPES = ("hole", "through_hole", "blind_hole", "tapped_hole")


def _requests(prompt: str) -> dict:
    """The user's preferences and accuracy requirements, each quoting the words it was read from. A phrase under
    negation never sets a flag: "use my dimensions instead of the measured ones" is the opposite of "use the
    measured dimensions" and is recorded as an override."""
    preference_rows: list[dict] = []
    accuracy_rows: list[dict] = []
    overrides: list[dict] = []
    for rx, kind in ((_NATIVE_PARAMETRIC, "native_parametric"), (_PRESERVE, "preserve_identifiable_features"),
                     (_SIMPLE_TREE, "simple_feature_tree"), (_APPROX, "allow_approximation"), (_WORKBENCH, "workbench")):
        for match in rx.finditer(prompt):
            if _negated_before(prompt, match.start()) is None and not any(row["kind"] == kind for row in preference_rows):
                preference_rows.append({"kind": kind, "value": True, "evidence": match.group(0)})
    for match in _MEASURED.finditer(prompt):
        if _OVERRIDE_WORDS.search(prompt[match.start():match.end() + 24]):
            continue
        accuracy_rows.append({"kind": "keep_measured_dimensions", "value": True, "evidence": match.group(0)})
    for match in _USER_OVER_MEASURED.finditer(prompt):
        overrides.append({"kind": "user_over_measurement", "role": None, "evidence": match.group(0)})
        accuracy_rows.append({"kind": "user_dimensions", "value": True, "evidence": match.group(0)})
    for match in _PRECISION_WORD.finditer(prompt):
        before = _negated_before(prompt, match.start())
        after = _NOT_IMPORTANT.match(prompt[match.end():match.end() + 40])
        if before is not None:
            accuracy_rows.append({"kind": "precision", "level": "not_required", "evidence": prompt[before.start():match.end()]})
        elif after is not None:
            accuracy_rows.append({"kind": "precision", "level": "not_required", "evidence": prompt[match.start():match.end() + after.end()]})
        else:
            accuracy_rows.append({"kind": "precision", "level": "high", "evidence": match.group(0)})
    for match in _NOMINAL.finditer(prompt):
        if _negated_before(prompt, match.start()) is None and not any(row["kind"] == "nominal_dimensions" for row in accuracy_rows):
            accuracy_rows.append({"kind": "nominal_dimensions", "value": True, "evidence": match.group(0)})
    for match in _VALIDATION_WORD.finditer(prompt):
        if not any(row["kind"] == "validation" for row in accuracy_rows):
            accuracy_rows.append({"kind": "validation", "value": True, "evidence": match.group(0)})
    return {"preference_statements": preference_rows, "accuracy_requirements": accuracy_rows, "overrides": overrides}


def _requested_output(prompt: str) -> list[dict]:
    """What the user asked to receive. A file format counts only as an output when it is what is to be produced
    ("export as STEP"), not what is read ("convert this STL")."""
    rows: list[dict] = []
    for kind, rx in _OUTPUTS:
        for match in rx.finditer(prompt):
            if any(row["kind"] == kind for row in rows):
                break
            before = prompt[max(0, match.start() - 30):match.start()]
            if kind in _FORMAT_KINDS and (not _OUTPUT_VERB.search(before) or _INPUT_WORD.search(before[-14:])):
                continue
            if _negated_before(prompt, match.start()) is None:
                rows.append({"kind": kind, "evidence": match.group(0)})
    return rows


def _threads(prompt: str) -> tuple[list[dict], list]:
    rows, spans = [], []
    for match in _THREAD.finditer(prompt):
        designation = re.sub(r"\s+", "", match.group(0))
        pitch = re.search(r"[x×](\d+(?:\.\d+)?)$", designation)
        rows.append({"id": f"thread_{len(rows) + 1:03d}", "designation": designation,
                     "pitch": float(pitch.group(1)) if pitch else None, "source": "user", "evidence": match.group(0)})
        spans.append(match.span())
    return rows, spans


def _hole_depth(features: list[dict], dimensions: list[dict]) -> list[dict]:
    """For every hole class: through, blind, a stated depth, or nothing said (``unknown``)."""
    rows = []
    by_id = {row["id"]: row for row in dimensions}
    for feature in features:
        if feature["type"] not in _HOLE_TYPES:
            continue
        depth = feature["parameters"].get("depth", [])
        kind = {"through_hole": "through", "blind_hole": "blind"}.get(feature["type"]) or ("depth" if depth else "unspecified")
        evidence = [feature["evidence"][0]]
        if depth:
            evidence.append(by_id[depth[0]]["evidence"])
        rows.append({"id": f"hole_depth_{len(rows) + 1:03d}", "feature_id": feature["id"], "feature_type": feature["type"],
                     "kind": kind, "depth": depth[0] if depth else None,
                     "source": "user" if kind != "unspecified" else "unknown", "evidence": evidence})
    return rows


def _missing_information(task_type: str, prompt: str, features: list[dict], dimensions: list[dict], unqualified: list[dict],
                         archetypes: list[dict], design_intent: list[dict]) -> list[dict]:
    """The parameters a part is defined by that the request did NOT state (creation requests only: an edit or a
    reconstruction has its geometry elsewhere). No value is filled in; the rows say what is open."""
    if task_type not in ("text_to_parametric", "add_feature"):
        return []
    rows = []
    for feature in features:
        expected = _FEATURE_PARAMETERS.get(feature["type"])
        if not expected:
            continue
        stated = set(feature["parameters"])
        unstated = list(feature["parameters"].get("unspecified", []))
        candidates = _FEATURE_BY_TYPE[feature["type"]]["roles"]
        missing = []
        for item in expected:
            options = item.split("|")
            if item == "diameter" and "thread" in stated:
                continue                          # "M6 tapped holes": the designation gives the size
            if any(option in stated for option in options):
                continue
            if unstated and any(option in candidates for option in options):
                continue                          # a value whose role was not said may be this parameter
            missing.append(item)
        if missing or unstated:
            row = {"subject": "feature:" + feature["type"], "evidence": feature["evidence"][0]}
            if missing:
                row["missing"] = missing
            if unstated:
                row["role_unstated"] = unstated
            rows.append(row)
    if task_type == "text_to_parametric":
        stated_roles = {row["role"] for row in dimensions} | {row["role"] for row in unqualified}
        free_values = [row["id"] for row in dimensions + unqualified
                       if row["role"] == "unspecified" and not row.get("_types")]
        expected_sets = [set(_ARCHETYPE_PARAMETERS.get(row["type"], ())) for row in archetypes]
        for archetype, expected in zip(archetypes, expected_sets):
            if not expected or any(expected < other for other in expected_sets):
                continue                        # "thin panel enclosure": the wider parameter set stands
            if re.search(r"\b(?:housings?|casings?)\b", archetype["evidence"], re.I):
                continue                        # a "housing" may be a box or a rotational part: no fixed parameter set
            missing = [item for item in _ARCHETYPE_PARAMETERS[archetype["type"]] if item not in stated_roles]
            if missing or free_values:
                row = {"subject": "part:" + archetype["type"], "evidence": archetype["evidence"]}
                if missing:
                    row["missing"] = missing
                if free_values:
                    row["role_unstated"] = list(free_values)
                rows.append(row)
        if not design_intent and prompt:
            rows.append({"subject": "design_intent", "missing": ["purpose (what the part is for) and how it is made"],
                         "evidence": prompt[:60]})
    return rows


def _overrides(prompt: str, dimensions: list[dict], dim_spans: list, changes: list[dict]) -> list[dict]:
    """Where the user replaced one statement by another: a correction ("100 mm. Actually, 120 mm"), an explicit
    "X instead of Y", a measured value the user overrules. The replaced value keeps its row and is marked
    ``superseded_by``; it no longer counts as a competing requirement."""
    rows: list[dict] = []
    at = {start: row for (start, _end), row in zip(dim_spans, dimensions)}
    for match in _INSTEAD_OF.finditer(prompt):
        kept, dropped = at.get(match.start("a")), at.get(match.start("b"))
        if kept is None or dropped is None:
            continue
        dropped["superseded_by"] = kept["id"]
        rows.append({"kind": "instead_of", "superseded": dropped["id"], "superseded_by": kept["id"], "evidence": match.group(0)})
    for marker in _CORRECTION.finditer(prompt):
        earlier = [row for (start, end), row in zip(dim_spans, dimensions)
                   if end <= marker.start() and end > marker.start() - 60 and not row.get("kind") and not row.get("superseded_by")]
        later = [row for (start, _end), row in zip(dim_spans, dimensions)
                 if start >= marker.end() and start < marker.end() + 60 and not row.get("kind")]
        if not earlier or not later:
            continue
        old, new = earlier[-1], later[0]
        if old["role"] == new["role"] and old.get("qualifier") == new.get("qualifier") and old["id"] != new["id"]:
            old["superseded_by"] = new["id"]
            rows.append({"kind": "correction", "superseded": old["id"], "superseded_by": new["id"],
                         "marker": marker.group(0), "evidence": marker.group(0)})
    for requirement in (row for row in dimensions if not row.get("kind") and not row.get("superseded_by")):
        for measured in (row for row in dimensions if row.get("kind") == "current_state"):
            if measured["role"] == requirement["role"] and measured.get("qualifier") == requirement.get("qualifier"):
                rows.append({"kind": "user_over_measurement", "role": requirement["role"], "requirement": requirement["id"],
                             "measurement": measured["id"], "evidence": [requirement["evidence"], measured["evidence"]]})
    return rows


def _ambiguities(numeric: dict, ranges: list[dict], numeric_ranges: list[dict], dimensions: list[dict], unqualified: list[dict],
                 declared) -> list[dict]:
    """Phrases that admit more than one reading and where the text does not decide between them."""
    rows: list[dict] = []
    if declared is None:
        for chain in numeric["chains"]:
            readings = ["the unit applies to every value of the group", "the unit applies to the last value only"]
            if chain["_list"]:
                readings.append("the values are a span from the first to the last")
            rows.append({"kind": "unit_scope", "subject": chain["id"], "readings": readings, "evidence": chain["evidence"]})
    for row, raw in zip(ranges, numeric_ranges):
        if raw.get("_from_to"):
            rows.append({"kind": "from_to", "subject": row["id"], "readings": ["a change from the first value to the second",
                                                                                 "a span between the two values"], "evidence": row["evidence"]})
    for row in dimensions + unqualified:
        if row["role"] != "unspecified":
            continue
        owners = [name for name in row.get("_types", ()) if name in _FEATURE_BY_TYPE]
        readings = sorted({role for name in owners for role in _FEATURE_BY_TYPE[name]["roles"]}) or list(_ROLE_NAMES)
        rows.append({"kind": "dimension_role", "subject": row["id"], "readings": readings, "evidence": row["evidence"]})
    return rows


# ---- classification, conflicts, open questions, provenance -----------------------------------------------
_OPERATION_TYPES = {"parametric": "mesh_to_parametric", "solid": "mesh_to_solid", "brep": "mesh_to_brep",
                    "analyse": "measure_geometry", "repair": "repair_geometry", "modify": "modify_existing_cad"}
_ARCHETYPES = (
    ("bracket", re.compile(r"\bbrackets?\b", re.I)), ("plate", re.compile(r"\bplates?\b", re.I)),
    ("enclosure", re.compile(r"\b(?:enclosures?|housings?|casings?)\b", re.I)),
    ("shaft", re.compile(r"\bshafts?\b", re.I)), ("flange", re.compile(r"\bflanges?\b", re.I)),
    ("thin_panel", re.compile(r"\bthin panels?\b", re.I)), ("rotational_part", re.compile(r"\brotational parts?\b", re.I)),
    ("box", re.compile(r"\b(?:box(?:es)?|cases?)\b", re.I)), ("block", re.compile(r"\bblocks?\b", re.I)),
    ("disk", re.compile(r"\b(?:de?isks?|washers?)\b", re.I)),
)
_ROW_LISTS = (
    "dimensions", "unqualified_dimensions", "ranges", "tolerances", "locations", "angles", "features", "archetypes",
    "exclusions", "operation_order", "relationships", "constraints", "requested_output", "unit_declarations", "changes",
    "overrides", "hole_depth", "feature_locations", "spacing", "symmetry", "repetition", "dependencies", "ambiguities",
    "design_intent", "missing_information", "negative_instructions", "accuracy_requirements", "preference_statements",
    "thread_designations", "provenance", "negated_requirements", "plausibility",
)
_REQUIRED_KEYS = {
    "requested_output": ("kind",), "unit_declarations": ("unit",), "overrides": ("kind",), "hole_depth": ("feature_id", "kind"),
    "feature_locations": ("place",), "spacing": ("kind",), "repetition": ("kind",), "dependencies": ("kind",),
    "ambiguities": ("kind", "readings"), "design_intent": ("kind", "value"), "missing_information": ("subject",),
    "negative_instructions": ("action",), "accuracy_requirements": ("kind",), "preference_statements": ("kind",),
    "thread_designations": ("designation",), "provenance": ("path", "basis"), "exclusions": ("type",),
    "operation_order": ("before", "after"), "relationships": ("type",), "constraints": ("type",), "changes": ("role",),
    "negated_requirements": ("type",),
}


def _classify(prompt: str) -> tuple[str, Any, str]:
    """``(task_type, operation, intent)``: the classification of the request. The rules are the ones the module
    always had (``flow_intent`` and the task rules below)."""
    from .flow_intent import classify_intent, mesh_operation

    operation = mesh_operation(prompt)
    intent = classify_intent(prompt)
    if operation in _OPERATION_TYPES:
        task_type = _OPERATION_TYPES[operation]
    elif re.search(r"\b(?:validate|validation|check)\b.*\b(?:model|geometry|solid|part)\b", prompt, re.I):
        task_type, operation = "validate_model", "validate"
    elif re.search(r"\b(?:repair|heal|fix)\b", prompt, re.I):
        task_type, operation = "repair_geometry", "repair"
    elif re.search(r"\b(?:remove|delete|erase|subtract)\b", prompt, re.I):
        task_type, operation = "remove_feature", "remove_feature"
    elif re.search(r"\b(?:add|insert|attach|drill|cut)\b", prompt, re.I):
        task_type, operation = "add_feature", "add_feature"
    elif re.search(r"\b(?:measure|inspect|analy[sz]e|dimension)\b", prompt, re.I):
        task_type, operation = "measure_geometry", "measure"
    elif intent == "modify":
        task_type, operation = "modify_existing_cad", "modify"
    elif intent in ("bracket", "fixture", "generic_part", "enclosure"):
        task_type, operation = "text_to_parametric", "create"
    else:
        task_type = "cad_request"
    return task_type, operation, intent


def _finalise(numeric: dict, spans: dict, key: str, prefix: str) -> list[dict]:
    """A numeric list in text order with its ids and its provenance."""
    return [{"id": f"{prefix}_{index + 1:03d}", **{name: value for name, value in row.items() if not name.startswith("_")},
             "source": "user"}
            for index, row in enumerate(numeric[key])]


def _changes(prompt: str, numeric: dict, dimensions: list[dict], dim_spans: list) -> list[dict]:
    """Before/after instructions: "from 60 mm to 75 mm", "increase the length to 120 mm"."""
    rows = [{"role": change["role"], "from": change["_from"]["id"], "to": change["_to"]["id"], "direction": None,
             "evidence": change["evidence"]} for change in numeric["changes"]]
    done = {row[key] for row in rows for key in ("from", "to")}
    for (start, _end), row in zip(dim_spans, dimensions):
        base = max(0, start - 60)
        match = _DIRECTION_BEFORE.search(prompt[base:start])
        if row.get("kind") or row["id"] in done or match is None:
            continue
        rows.append({"role": row["role"], "from": None, "to": row["id"], "direction": match.group("verb").lower(),
                     "evidence": prompt[base + match.start():start]})
    return [dict(row, id=f"change_{index + 1:03d}", source="user") for index, row in enumerate(rows)]


_INSTANCE_WORDS = re.compile(
    r"\b(?:stepped|respectively|one\s+end|the\s+other|other\s+side|each\s+(?:side|end|section|step|hole|slot)|per\s+side|"
    r"two\s+(?:different|sizes|sections)|different\s+(?:sizes|diameters))\b", re.I)


def _contradictions(prompt: str, units: set, dimensions: list[dict], unqualified: list[dict], features: list[dict],
                    ranges: list[dict], numeric_ranges: list[dict], tolerances: list[dict], exclusions: list[dict],
                    repetition: list[dict], dim_spans: list) -> list[dict]:
    """Statements that cannot all hold. Values the user replaced (``superseded_by``) and values that describe the
    present state (``kind="current_state"``) are not competing requirements."""
    rows: list[dict] = []
    if len(units) > 1:
        rows.append({"id": "unit_conflict", "issue": "The request contains dimensions in multiple units.",
                     "evidence": sorted(units), "requires_clarification": True})
    active = [row for row in dimensions + unqualified if not row.get("kind") and not row.get("superseded_by")]
    position = {row["id"]: span for span, row in zip(dim_spans, dimensions)}

    def separate(rows: list) -> bool:
        """The values are instances, not a clash: each is attached to its own feature mention ("a 6 mm hole and a
        10 mm hole") or the words between them say so ("40 mm long on one end ... 80 mm long on the other")."""
        if all(row.get("_named") for row in rows):
            return True
        spans = [position[row["id"]] for row in rows]
        return all(row["id"] in position for row in rows) and spans and bool(_INSTANCE_WORDS.search(prompt[spans[0][0]:spans[-1][1]]))

    for role in _ROLE_NAMES:
        groups: dict[Any, list] = {}
        for row in active:
            if row["role"] == role:
                groups.setdefault(row.get("qualifier"), []).append(row)
        plain_rows = groups.pop(None, [])
        plain = sorted({row["value"] for row in plain_rows})
        if len(plain) > 1 and not separate(plain_rows):
            rows.append({"id": f"{role}_conflict", "issue": f"Multiple explicit {role} values were supplied.",
                         "evidence": plain, "requires_clarification": True})
        for qualifier, group in sorted(groups.items(), key=lambda item: str(item[0])):
            values = sorted({row["value"] for row in group})
            combined = sorted(set(values) | set(plain))
            if len(values) > 1 and separate(group):
                continue                      # two instances of the feature, each with its own words
            if len(combined) > 1:
                rows.append({"id": f"{role}_conflict", "issue": f"Multiple explicit {role} values were supplied.",
                             "evidence": combined, "requires_clarification": True, "subjects": [qualifier]})
    for feature in features:
        counts = {mention["count"] for mention in feature.get("mentions", []) if mention.get("count") is not None}
        if len(counts) > 1:
            rows.append({"id": f"{feature['type']}_count_conflict", "issue": f"Conflicting explicit counts for {feature['type']}.",
                         "evidence": sorted(counts), "requires_clarification": True})
    positive_types = {feature["type"] for feature in features}
    excluded_types = {row.get("type") for row in exclusions}
    for feature_type in sorted(positive_types & excluded_types):
        rows.append({"id": f"{feature_type}_include_exclude_conflict", "issue": f"The request both includes and excludes {feature_type}.",
                     "evidence": [feature_type], "requires_clarification": True})
    qualified_ids = {row["id"] for row in dimensions}
    for bound, raw in zip(ranges, numeric_ranges):
        if raw.get("_swapped"):
            rows.append({"id": "range_order", "issue": "A range was stated with its larger value first; the bounds were swapped.",
                         "evidence": [bound["minimum"], bound["maximum"]], "requires_clarification": True})
        if raw.get("_from_to") or bound["role"] == "unspecified":
            continue
        inclusive = bound.get("inclusive", True)
        for row in active:
            if (row["role"] != bound["role"] or row.get("qualifier") != bound.get("qualifier")
                    or row["id"] not in qualified_ids):
                continue
            low, high, value = bound["minimum"], bound["maximum"], row["value"]
            if ((low is not None and (value < low or (value == low and not inclusive)))
                    or (high is not None and (value > high or (value == high and not inclusive)))):
                rows.append({"id": f"{bound['role']}_range_conflict",
                             "issue": f"An explicit {bound['role']} value lies outside the stated range.",
                             "evidence": [value] + [edge for edge in (low, high) if edge is not None], "requires_clarification": True})
    bands: dict[tuple, set] = {}
    for row in tolerances:
        if row["role"] != "unspecified":
            bands.setdefault((row["role"], row.get("qualifier")), set()).add((row.get("value"), row.get("upper"), row.get("lower")))
    for (role, qualifier), values in bands.items():
        if len(values) > 1:
            contradiction = {"id": "tolerance_conflict", "issue": f"Different tolerances were stated for the {role}.",
                             "evidence": sorted(value[0] for value in values if value[0] is not None), "requires_clarification": True}
            if qualifier:
                contradiction["subjects"] = [qualifier]
            rows.append(contradiction)
    counts = {feature["type"]: feature["count"] for feature in features if feature["count"] is not None}
    for row in repetition:
        if row["kind"] == "grid" and row.get("feature") in counts and counts[row["feature"]] != row["rows"] * row["columns"]:
            rows.append({"id": "pattern_count_conflict", "issue": "The stated feature count differs from the grid it was put in.",
                         "evidence": [counts[row["feature"]], row["rows"] * row["columns"]], "requires_clarification": True})
    return rows


def _unknowns(prompt: str, unit, dimensions: list[dict], unqualified: list[dict], features: list[dict],
              contradictions: list[dict], task_type: str) -> list[dict]:
    """The gate-level open questions the schema always had (what the reconstruction asks about). A hole whose
    depth WAS stated is not reported as open."""
    unknowns: list[dict] = []
    if ((unit is None and (dimensions or unqualified)) or unqualified) and not contradictions:
        unknowns.append({"id": "dimension_units", "issue": "The request has dimensions but no unambiguous common unit.",
                         "why_it_matters": "Units determine the model scale.", "requires_clarification": True})
    types = {feature["type"] for feature in features}
    if types & {"hole", "tapped_hole"} and not types & {"through_hole", "blind_hole"}:
        if not re.search(r"\b(?:blind|through)\s+holes?\b", prompt, re.I) and not any(
                feature["parameters"].get("depth") for feature in features if feature["type"] in ("hole", "tapped_hole")):
            unknowns.append({"id": "hole_depth_intent", "issue": "Hole depth or through/blind intent was not specified.",
                             "why_it_matters": "It changes the subtractive feature geometry.", "requires_clarification": True})
    if task_type == "add_feature" and not features:
        # the request adds something the vocabulary does not name ("a twisted spline blade"): recorded
        # as unknown with the user's own words, never guessed into a feature. A request whose only
        # "add" verbs are negated ("no fillets, do not add chamfers") adds nothing: its exclusions
        # are already recorded, and reporting an unrecognised request would invent one.
        verbs = list(re.finditer(r"\b(?:add|insert|attach)\b\s+(?:a|an|the)?\s*([^.,;]{3,60})", prompt, re.I))
        if verbs and all(re.search(r"\b(?:not|never|don't|dont)\s+\w*\s*$",
                                 prompt[max(0, cand.start() - 16):cand.start()], re.I) for cand in verbs):
            return unknowns
        named = verbs[0] if verbs else None
        unknowns.append({"id": "unrecognised_feature_request",
                         "issue": "The request adds something the specification vocabulary does not name; "
                                  "its geometry cannot be established from the text alone.",
                         "why_it_matters": "A feature that is not understood must not be guessed.",
                         "evidence": named.group(1).strip() if named else prompt[:60],
                         "requires_clarification": True})
    return unknowns


def _provenance(preferences: dict, accuracy: dict, preference_rows: list[dict], accuracy_rows: list[dict]) -> list[dict]:
    """The leaves of the dict-shaped sections that were DERIVED rather than quoted. A true flag is either read
    from the user's words (a statement row quotes them) or listed here as an inference; ``validate()`` enforces it."""
    rows = [{"path": "task.task_type", "source": "inferred",
             "basis": "lexical classification of the request (flow_intent.mesh_operation / classify_intent and the task rules of this module)"},
            {"path": "task.operation", "source": "inferred", "basis": "the classification that gave task.task_type"},
            {"path": "intent", "source": "inferred", "basis": "flow_intent.classify_intent"},
            {"path": "units.confirmed", "source": "inferred",
             "basis": "true when every stated value carries one single unit and none is unitless"}]
    if preferences.get("native_parametric") and not any(row["kind"] == "native_parametric" for row in preference_rows):
        rows.append({"path": "preferences.native_parametric", "source": "inferred",
                     "basis": "default of the mesh_to_parametric workflow; the user did not ask for it in words"})
    if accuracy.get("validation_required") and not any(row["kind"] == "validation" for row in accuracy_rows):
        rows.append({"path": "accuracy.validation_required", "source": "inferred",
                     "basis": "default of the mesh reconstruction workflow; the user did not ask for it in words"})
    return rows


def _strip_private(value: Any) -> Any:
    """Drop the ``_``-prefixed working keys of ``build()``."""
    if isinstance(value, dict):
        return {key: _strip_private(item) for key, item in value.items() if not key.startswith("_")}
    if isinstance(value, list):
        return [_strip_private(item) for item in value]
    return value


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _evidence_of(row: dict) -> list[str] | None:
    """The evidence of a row as a non-empty list of non-empty strings, or None."""
    evidence = row.get("evidence")
    if isinstance(evidence, str) and evidence.strip():
        return [evidence]
    if isinstance(evidence, list) and evidence and all(isinstance(item, str) and item.strip() for item in evidence):
        return evidence
    return None


def _row_errors(name: str, row: Any, original: str | None) -> list[str]:
    """The provenance rules every row of every list obeys."""
    if not isinstance(row, dict):
        return [f"{name} rows must be objects"]
    if row.get("source") not in _ALLOWED_SOURCES:
        return ["every dimension and feature must declare a valid evidence source"]
    errors = []
    if "confidence" in row and row["confidence"] is not None:
        errors.append("uncalibrated confidence values are not permitted")
    evidence = _evidence_of(row)
    if row["source"] == "user" and (not evidence or (original is not None and any(item not in original for item in evidence))):
        errors.append(f"a user row must quote the request ({name})")
    if row["source"] in ("mesh_measured", "inferred", "user_confirmed") and not evidence and not (
            isinstance(row.get("basis"), str) and row["basis"].strip()):
        errors.append(f"a {row['source']} row must state its evidence or basis ({name})")
    if row["source"] == "unknown" and row.get("value") is not None:
        errors.append("an unknown row carries no value")
    return errors


def validate(spec: Any) -> tuple[bool, list[str]]:
    """Validate the stable public structure, the provenance tags and the references between the lists.

    Provenance rules (brief 10.2): ``source`` is one of ``PROVENANCE_CATEGORIES`` (or the legacy ``system``); a
    ``user`` row must quote the request, so an inference can never be tagged as a user requirement; a ``mesh_measured``,
    ``inferred`` or ``user_confirmed`` row must state its evidence or basis; an ``unknown`` row carries no value; no
    row carries a confidence value."""
    errors: list[str] = []
    if not isinstance(spec, dict) or spec.get("schema_version") != SCHEMA_VERSION:
        return False, ["unsupported task specification schema"]
    task = spec.get("task")
    if not isinstance(task, dict) or not isinstance(task.get("original_prompt"), str):
        errors.append("task.original_prompt must be a string")
        task = task if isinstance(task, dict) else {}
    original = task.get("original_prompt") if isinstance(task.get("original_prompt"), str) else None
    lists: dict[str, list] = {}
    for key in _ROW_LISTS:
        rows = spec.get(key, [])
        if not isinstance(rows, list):
            errors.append(f"{key} must be a list when present")
            rows = []
        lists[key] = rows
    if any(not isinstance(spec.get(key, []), list) for key in ("dimensions", "unqualified_dimensions", "features")):
        errors.append("dimensions, unqualified_dimensions, and features must be lists")
    for key, rows in lists.items():
        for row in rows:
            errors.extend(_row_errors(key, row, original))
    known = {key: {row.get("id") for row in lists[key] if isinstance(row, dict)}
             for key in ("dimensions", "unqualified_dimensions", "angles", "thread_designations", "features")}
    all_value_ids = set().union(*(known[key] for key in ("dimensions", "unqualified_dimensions", "angles", "thread_designations")))
    for row in lists["dimensions"]:
        if not isinstance(row, dict):
            continue
        if not _number(row.get("value")) or not row.get("unit") or not isinstance(row.get("evidence"), str):
            errors.append("dimensions require a finite value, unit, and evidence")
        if row.get("kind", "current_state") != "current_state":
            errors.append("a dimension kind may only be current_state")
        for key in ("supersedes", "superseded_by"):
            if key in row and row[key] not in known["dimensions"]:
                errors.append(f"dimension {key} must refer to an extracted dimension")
    for row in lists["features"]:
        if not isinstance(row, dict):
            continue
        if (not isinstance(row.get("type"), str) or not isinstance(row.get("evidence"), list)
                or (row.get("count") is not None and (not isinstance(row.get("count"), int) or isinstance(row["count"], bool)
                                                      or row["count"] < 1))):
            errors.append("features require a type, evidence list, and positive explicit count when present")
        elif not isinstance(row.get("dimension_ids", []), list) or any(
                dimension_id not in known["dimensions"] for dimension_id in row.get("dimension_ids", [])):
            errors.append("feature dimension_ids must refer to extracted dimensions")
        parameters = row.get("parameters", {})
        if not isinstance(parameters, dict) or any(
                not isinstance(ids, list) or any(item not in all_value_ids for item in ids) for ids in parameters.values()):
            errors.append("feature parameters must map a role to extracted dimension, angle, or thread ids")
        for condition in row.get("conditions", []):
            errors.extend(_row_errors("feature conditions", condition, original))
    for row in lists["unqualified_dimensions"]:
        if not isinstance(row, dict):
            continue
        if (not _number(row.get("value")) or row.get("unit") is not None or not row.get("role")
                or not isinstance(row.get("evidence"), str)):
            errors.append("unqualified dimensions require a finite value, role, missing unit, and evidence")
    for row in lists["ranges"]:
        if not isinstance(row, dict):
            continue
        low, high = row.get("minimum"), row.get("maximum")
        if ((low is None and high is None) or not all(_number(edge) for edge in (low, high) if edge is not None)
                or (low is not None and high is not None and low > high) or not row.get("unit") or not isinstance(row.get("evidence"), str)):
            errors.append("ranges require ordered finite bounds (one side may be open), unit, and evidence")
    for row in lists["tolerances"]:
        if not isinstance(row, dict):
            continue
        value = row.get("value")
        symmetric = _number(value) and value >= 0
        asymmetric = (value is None and _number(row.get("upper")) and row["upper"] >= 0
                      and _number(row.get("lower")) and row["lower"] <= 0)
        if not (symmetric or asymmetric) or not row.get("unit") or not isinstance(row.get("evidence"), str):
            errors.append("tolerances require a nonnegative finite value (or an upper/lower pair), unit, and evidence")
    for row in lists["locations"]:
        if not isinstance(row, dict):
            continue
        if (row.get("axis") not in ("x", "y", "z") or not _number(row.get("value")) or not isinstance(row.get("evidence"), str)):
            errors.append("locations require a finite x/y/z coordinate and evidence")
    for row in lists["archetypes"]:
        if isinstance(row, dict) and (not isinstance(row.get("type"), str) or not isinstance(row.get("evidence"), str)):
            errors.append("archetypes require a type and evidence")
    for row in lists["angles"]:
        if isinstance(row, dict) and (not _number(row.get("value")) or row.get("unit") != "deg" or not isinstance(row.get("evidence"), str)):
            errors.append("angles require a finite degree value and evidence")
    feature_ids = {row.get("id") for row in lists["features"] if isinstance(row, dict)}
    feature_types = {row.get("type") for row in lists["features"] if isinstance(row, dict)}
    for key, required in _REQUIRED_KEYS.items():
        for row in lists[key]:
            if isinstance(row, dict) and any(row.get(name) is None for name in required):
                errors.append(f"{key} rows require {' and '.join(required)}")
    for row in lists["changes"]:
        if isinstance(row, dict) and ((row.get("from") is None and row.get("to") is None) or any(
                row.get(name) is not None and row[name] not in known["dimensions"] for name in ("from", "to"))):
            errors.append("changes must refer to extracted dimensions")
    for row in lists["overrides"]:
        if not isinstance(row, dict):
            continue
        if row.get("kind") in ("instead_of", "correction"):
            pair = ("superseded", "superseded_by")
            if any(row.get(name) is None or row[name] not in known["dimensions"] for name in pair):
                errors.append("overrides must refer to the replaced and the replacing dimension")
        elif row.get("kind") == "user_over_measurement":
            stated = [row.get(name) for name in ("requirement", "measurement")]
            if any(value is not None and value not in known["dimensions"] for value in stated) or any(
                    value is None for value in stated) and row.get("role") is not None:
                errors.append("a user-over-measurement override names both dimensions or is a statement without numbers")
    for row in lists["hole_depth"]:
        if isinstance(row, dict) and (row.get("feature_id") not in feature_ids or row.get("kind") not in ("through", "blind", "depth", "unspecified")
                                      or (row.get("depth") is not None and row["depth"] not in known["dimensions"])):
            errors.append("hole_depth rows must name an extracted feature, a depth kind, and a depth dimension when stated")
    for row in lists["feature_locations"]:
        if isinstance(row, dict) and ((row.get("feature") is not None and row["feature"] not in feature_types) or any(
                item not in known["dimensions"] for item in row.get("offset_dimension_ids", []))):
            errors.append("feature_locations must name an extracted feature and extracted offset dimensions")
    for row in lists["spacing"]:
        if isinstance(row, dict) and row.get("value") is not None and row["value"] not in known["dimensions"] | known["angles"]:
            errors.append("spacing values must refer to extracted dimensions or angles")
    for row in lists["repetition"]:
        if isinstance(row, dict) and row.get("kind") == "grid" and not (
                isinstance(row.get("rows"), int) and isinstance(row.get("columns"), int) and 0 < row["rows"] < 1000 and 0 < row["columns"] < 1000):
            errors.append("a grid repetition needs positive row and column counts")
    for row in lists["ambiguities"]:
        if isinstance(row, dict) and not (isinstance(row.get("readings"), list) and len(row["readings"]) >= 2
                                           and all(isinstance(item, str) and item for item in row["readings"])):
            errors.append("an ambiguity needs at least two readings")
    for row in lists["missing_information"]:
        if isinstance(row, dict) and not (row.get("missing") or row.get("role_unstated")):
            errors.append("a missing_information row needs missing parameters or values whose role was not stated")
    for row in lists["accuracy_requirements"]:
        if isinstance(row, dict) and _number(row.get("value")) and not row.get("unit"):
            errors.append("a numeric accuracy requirement needs its unit")
    for row in lists["provenance"]:
        if isinstance(row, dict) and row.get("source") not in ("inferred", "system", "user"):
            errors.append("a provenance entry is inferred, system, or user")
    # a true flag is read from the user's words or listed as derived: never an untagged derivation
    preference_kinds = {row.get("kind") for row in lists["preference_statements"] if isinstance(row, dict)}
    accuracy_kinds = {row.get("kind") for row in lists["accuracy_requirements"] if isinstance(row, dict)}
    derived = {row.get("path") for row in lists["provenance"] if isinstance(row, dict)}
    preferences = spec.get("preferences") if isinstance(spec.get("preferences"), dict) else {}
    accuracy = spec.get("accuracy") if isinstance(spec.get("accuracy"), dict) else {}
    output = spec.get("output") if isinstance(spec.get("output"), dict) else {}
    sections = {"preferences": preferences, "accuracy": accuracy, "output": output}
    for path, stated in (("preferences.native_parametric", "native_parametric" in preference_kinds),
                         ("preferences.preserve_identifiable_features", "preserve_identifiable_features" in preference_kinds),
                         ("preferences.simple_feature_tree", "simple_feature_tree" in preference_kinds),
                         ("preferences.allow_approximation", "allow_approximation" in preference_kinds),
                         ("accuracy.keep_measured_dimensions", "keep_measured_dimensions" in accuracy_kinds),
                         ("accuracy.validation_required", "validation" in accuracy_kinds)):
        section, leaf = path.split(".")
        if sections[section].get(leaf) and not (stated or path in derived):
            errors.append(f"a true {path} needs a user statement or a provenance entry")
    if accuracy.get("precision_preference") is not None and not any(
            isinstance(row, dict) and row.get("kind") == "precision" and row.get("level") == "high" for row in lists["accuracy_requirements"]):
        errors.append("a precision preference needs a precision statement of the user")
    if accuracy.get("requested_tolerance") is not None and not lists["tolerances"]:
        errors.append("a requested tolerance needs an extracted tolerance")
    mirrors = (("native_feature_tree", "preferences.native_parametric", "native_parametric" in preference_kinds),
               ("validation_report", "accuracy.validation_required", "validation" in accuracy_kinds))
    for leaf, path, stated in mirrors:
        if output.get(leaf) and not (stated or path in derived):
            errors.append(f"a true output.{leaf} needs a user statement or a provenance entry")
    return not errors, errors


def for_turn(request: str) -> dict | None:
    """The specification of one turn's request, or ``None`` when it cannot be built: the reading is
    an aid to the model and must never block a turn."""
    try:
        return build(request)
    except Exception:  # noqa: BLE001
        return None


def build(original_prompt: str, *, task_id: str | None = None) -> dict:
    """Extract explicit CAD requirements without filling gaps with defaults."""
    prompt = str(original_prompt or "")
    low = prompt.lower()
    task_type, operation, intent = _classify(prompt)
    modifying = task_type == "modify_existing_cad"

    mentions = _feature_mentions(prompt)
    numeric, spans = _extract_numeric(prompt, mentions, modifying)
    declaration = _UNIT_DECLARATION.search(prompt)
    declared = (_unit(declaration.group("unit")), declaration.group(0)) if declaration else None
    features = _build_features(mentions)
    dimensions, dim_spans, unqualified, unq_spans = _resolve_dimensions(
        numeric, spans, mentions, prompt, declared, {feature["type"] for feature in features})
    exclusions = _build_exclusions(mentions)
    angles = [dict(row, id=f"angle_{index + 1:03d}", source="user") for index, row in enumerate(numeric["angles"])]
    threads, thread_spans = _threads(prompt)
    ranges, tolerances, locations = (_finalise(numeric, spans, key, prefix) for key, prefix in
                                     (("ranges", "range"), ("tolerances", "tolerance"), ("locations", "location")))
    _link_features(prompt, mentions, features, dimensions, dim_spans, unqualified, unq_spans, angles, spans["angles"], threads, thread_spans)
    statements = _statements(prompt, mentions, dimensions, dim_spans, unqualified, unq_spans, angles, spans["angles"], features)
    requests = _requests(prompt)
    preference_rows = [dict(row, id=f"preference_{index + 1:03d}", source="user")
                       for index, row in enumerate(requests["preference_statements"])]
    accuracy_rows = [dict(row, id=f"accuracy_requirement_{index + 1:03d}", source="user")
                     for index, row in enumerate(requests["accuracy_requirements"])]
    for item in numeric["within"]:
        if item["kind"] == "accuracy":               # "within 0.1 mm of the original mesh"
            accuracy_rows.append({"id": f"accuracy_requirement_{len(accuracy_rows) + 1:03d}", "source": "user", "kind": "max_deviation",
                                  "value": item["value"], "unit": item["unit"], "target": item["target"], "evidence": item["evidence"]})
            continue
        subject = _feature_before(mentions, prompt, item["start"], 80)
        statements["feature_locations"].append({"id": f"feature_location_{len(statements['feature_locations']) + 1:03d}", "source": "user",
                                                "feature": subject["type"] if subject else None, "place": "within",
                                                "reference": item["target"], "evidence": item["evidence"]})
    changes = _changes(prompt, numeric, dimensions, dim_spans)
    overrides = [dict(row, id=f"override_{index + 1:03d}", source="user")
                 for index, row in enumerate(_overrides(prompt, dimensions, dim_spans, changes) + requests["overrides"])]
    if any(row["kind"] == "user_over_measurement" and row.get("measurement") for row in overrides):
        # "keep the measured diameter of 10.13 mm but model it as 10 mm": the user's value overrules the measurement
        accuracy_rows = [row for row in accuracy_rows if row["kind"] != "keep_measured_dimensions"]
    ambiguities = [dict(row, id=f"ambiguity_{index + 1:03d}", source="inferred")
                   for index, row in enumerate(_ambiguities(numeric, ranges, numeric["ranges"], dimensions, unqualified, declared))]
    kinds = {row["kind"] for row in preference_rows}
    preferences = {
        "native_parametric": "native_parametric" in kinds or task_type == "mesh_to_parametric",
        "preserve_identifiable_features": "preserve_identifiable_features" in kinds,
        "simple_feature_tree": "simple_feature_tree" in kinds,
        "allow_approximation": "allow_approximation" in kinds,
    }
    precision_high = any(_negated_before(prompt, found.start()) is None
                         and not _NOT_IMPORTANT.match(prompt[found.end():found.end() + 40])
                         for found in _PRECISION_FLAG.finditer(prompt))
    requested_tolerance = None
    if len(tolerances) == 1:
        first = tolerances[0]
        requested_tolerance = ({"value": first["value"], "unit": first["unit"]} if first.get("value") is not None
                               else {"upper": first.get("upper"), "lower": first.get("lower"), "unit": first["unit"]})
    accuracy = {
        "requested_tolerance": requested_tolerance,
        "keep_measured_dimensions": any(row["kind"] == "keep_measured_dimensions" for row in accuracy_rows),
        "precision_preference": "high" if precision_high else None,
        "validation_required": task_type.startswith("mesh_to_") or bool(_VALIDATION_WORD.search(low)),
    }
    hole_depth = _hole_depth(features, dimensions)
    plausibility_rows = [dict(row, id=f"plausibility_{index + 1:03d}")
                         for index, row in enumerate(_plausibility(dimensions))]
    archetypes = [{"type": name, "source": "user", "evidence": match.group(0)}
                  for name, pattern in _ARCHETYPES for match in [pattern.search(prompt)] if match]
    missing = [dict(row, id=f"missing_{index + 1:03d}", source="unknown")
               for index, row in enumerate(_missing_information(task_type, prompt, features, dimensions, unqualified, archetypes,
                                                                 statements["design_intent"]))]
    unit_declarations = [] if declared is None else [{
        "id": "unit_declaration_001", "unit": declared[0], "source": "user", "evidence": declared[1],
        "scope": "dimensions" if _DECLARATION_NOUN.search(declared[1]) else "request"}]
    if declared is not None:
        numeric["units"].add(declared[0])
    unit = next(iter(numeric["units"])) if len(numeric["units"]) == 1 else None
    contradictions = _contradictions(prompt, numeric["units"], dimensions, unqualified, features, ranges, numeric["ranges"],
                                     tolerances, exclusions, statements["repetition"], dim_spans)
    unknowns = _unknowns(prompt, unit, dimensions, unqualified, features, contradictions, task_type)
    output_rows = [dict(row, id=f"requested_output_{index + 1:03d}", source="user")
                   for index, row in enumerate(_requested_output(prompt))]
    provenance = [dict(row, id=f"provenance_{index + 1:03d}") for index, row in enumerate(_provenance(preferences, accuracy, preference_rows, accuracy_rows))]
    output = {"native_feature_tree": preferences["native_parametric"], "validation_report": accuracy["validation_required"]}
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    spec = {
        "schema_version": SCHEMA_VERSION,
        "task": {"task_id": task_id or f"cad_{digest}", "task_type": task_type,
                 "operation": operation, "target_object": None,
                 "expected_result": task_type, "original_prompt": prompt,
                 "objective": "Interpret the request and preserve explicit requirements."},
        "intent": intent,
        "units": {"length": unit, "angle": "deg" if re.search(r"\bdeg(?:ree)?s?\b|°", prompt, re.I) else None,
                  "confirmed": unit is not None and len(numeric["units"]) == 1 and not unqualified,
                  # the signal-only facts ride here (see _unit_facts: a fully-stated
                  # single-unit request adds nothing — the block has a size budget)
                  **_unit_facts(numeric, unqualified)},
        "dimensions": dimensions,
        "unqualified_dimensions": unqualified,
        "ranges": ranges,
        "tolerances": tolerances,
        "locations": locations,
        "angles": angles,
        "features": features,
        "archetypes": archetypes,
        "exclusions": exclusions,
        "operation_order": _operation_order(prompt),
        "relationships": statements["relationships"],
        "constraints": statements["constraints"],
        "preferences": preferences,
        "accuracy": accuracy,
        "unknowns": unknowns,
        "contradictions": contradictions,
        "assumptions": [],
        "output": output,
        # ---- continuation of phase 6 (additive; every row carries its provenance) ----
        "provenance": provenance,
        "requested_output": output_rows,
        "unit_declarations": unit_declarations,
        "preference_statements": preference_rows,
        "accuracy_requirements": accuracy_rows,
        "changes": changes,
        "overrides": overrides,
        "negated_requirements": statements["negated_requirements"],
        "negative_instructions": statements["negative_instructions"],
        "hole_depth": hole_depth,
        "feature_locations": statements["feature_locations"],
        "spacing": statements["spacing"],
        "symmetry": statements["symmetry"],
        "repetition": statements["repetition"],
        "dependencies": statements["dependencies"],
        "design_intent": statements["design_intent"],
        "missing_information": missing,
        "ambiguities": ambiguities,
        "thread_designations": threads,
    }
    if plausibility_rows:                 # an empty list costs block budget and says nothing
        spec["plausibility"] = plausibility_rows
    spec = _strip_private(spec)
    ok, errors = validate(spec)
    if not ok:
        raise ValueError("invalid generated CAD task specification: " + "; ".join(errors))
    return spec
