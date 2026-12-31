"""Evidence-driven selection among the automatic reconstruction routes that exist today.

This is a small strategy layer over the existing reconstruction functions, not a second CAD
tool registry. It selects only routes whose geometry class matches and whose required native
builders are registered. Recognition confidence and route alternatives are returned as evidence;
ambiguous classification remains governed by the existing clarification path.
"""

from __future__ import annotations


ROUTES = (
    {"id": "prismatic_extrusion", "classes": ("prismatic", "thin_panel"),
     "required_operations": ("sketch", "pad"),
     "purpose": "Measured sections built as native sketch and extrusion features"},
    {"id": "rotational_revolution", "classes": ("rotational",),
     "required_operations": ("sketch", "revolution"),
     "purpose": "Measured axial profile built as a native revolution"},
    {"id": "loft_transition", "classes": ("lofted",),
     "required_operations": ("sketch", "loft"),
     "purpose": "Measured cross-section stations grown into a native AdditiveLoft"},
    {"id": "swept_component", "classes": ("swept",),
     "required_operations": ("sketch", "sweep"),
     "purpose": "A measured constant section swept along a measured path (AdditivePipe)"},
    {"id": "multi_body", "classes": ("multi_component",),
     "required_operations": ("sketch", "pad"),
     "purpose": "Each contiguous solid of a multi-component scan as its own Body"},
)


def _available_native_operations() -> set[str]:
    """Load the canonical builder registrations and return operations actually buildable here."""
    from ..plan import _featurebuild, _sketchbuild, builder as _builder  # noqa: F401
    from ..plan import schema

    available = set()
    for name, spec in schema.OPS.items():
        if name == "sketch" and callable(_sketchbuild.build_sketch):
            available.add(name)
        elif callable(spec.builder) or name in _featurebuild.SOLID_BUILDERS:
            available.add(name)
    return available


def select_strategy(classification: dict, *, available_operations=None) -> dict:
    """Select a single evidenced automatic route or return an honest refusal record.

    The class is supplied by the current mesh survey. This function does not infer geometry from
    a user prompt. Callers may inject an operation set in tests; production discovers actual
    registrations from the existing FreeCAD builder architecture.
    """
    classification = classification if isinstance(classification, dict) else {}
    geometry_class = classification.get("class")
    operations = (set(available_operations) if available_operations is not None
                  else _available_native_operations())
    candidates = []
    eligible = []
    for route in ROUTES:
        matches = geometry_class in route["classes"]
        missing = [op for op in route["required_operations"] if op not in operations]
        row = {"id": route["id"], "purpose": route["purpose"],
               "geometry_match": matches, "required_operations": list(route["required_operations"]),
               "missing_operations": missing,
               "status": "ELIGIBLE" if matches and not missing else
                         "MISSING_CAPABILITY" if matches else "GEOMETRY_MISMATCH"}
        candidates.append(row)
        if matches and not missing:
            eligible.append(route["id"])

    selected = eligible[0] if len(eligible) == 1 else None
    if len(eligible) > 1:
        reason = "more than one route matches; the planner requires a more specific evidence gate"
    elif selected:
        reason = "recognized geometry class matches one available automatic route"
    elif any(row["geometry_match"] for row in candidates):
        reason = "the matching route is missing one or more registered native operations"
    else:
        reason = ("no automatic route is available; reconstruction for this geometry class is "
                  "not implemented")
    alternatives = ([route_id for route_id in eligible if route_id != selected]
                    if selected is not None else [])
    return {"geometry_class": geometry_class,
            "recognition_confidence": classification.get("confidence"),
            "selected": selected, "candidates": candidates,
            "alternatives": alternatives,
            "selection_reason": reason}
