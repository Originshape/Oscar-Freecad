# SPDX-License-Identifier: Apache-2.0
"""``list_capabilities`` — the agent-facing reconstruction capability surface (P6).

The capability registry (``toolrun.capability_registry``) existed but nothing the model
can call exposed it: this module registers the read-only tool that does. It answers two
questions at runtime:

- WHAT exists: the live tool registry, the native FeaturePlan operations with builder
  and runtime availability, and the automatic reconstruction routes with the geometry
  classes each one serves;
- WHAT fits: given the survey's geometry class (and its measured confidence), the same
  evidence-driven route selection ``reconstruct_mesh`` itself uses, with the reason and
  the alternatives — never a guess: unknown suitability stays unknown.

The registry is a PROJECTION (toolrun projects ``_HANDLERS`` and ``schema.OPS`` live),
so this tool can never drift from what is actually registered. Route maturity is stated
honestly: availability is not tested-geometry support."""

from .tools import ToolError, _P, tool  # noqa: F401  (ToolError kept for the arg checks)
from .toolrun import capability_registry

_ROUTE_FACTS = {
    "prismatic_extrusion": "measured section stations between parallel planes; native "
                           "sketch/pad (holes, pockets, patterns, dressings, inclined walls)",
    "rotational_revolution": "measured coaxial cylinder radii over axial intervals; native "
                             "sketch/revolution (turned parts, flange bodies)",
    "loft_transition": "measured cross-section stations along the blend axis; native "
                       "AdditiveLoft through circle/rectangle/slot sections",
    "swept_component": "a measured constant section along a curved planar centreline; "
                       "native AdditivePipe (profile + spine sketches)",
    "multi_body": "each contiguous solid of a multi-component scan; per-component routes "
                  "merged into one Body per solid",
}


@tool(
    "list_capabilities",
    "List what this Oscar build can actually reconstruct: the registered tools, the native "
    "FeaturePlan operations (with builder and runtime availability), and the automatic "
    "reconstruction routes. With geometry_class, also recommend the route the survey's own "
    "evidence selects for that class, with the reason and alternatives. Read-only.",
    {"type": "object", "properties": {
        "geometry_class": {"type": "string",
                           "description": "Optional: the mesh survey's classification "
                                          "(prismatic, thin_panel, rotational, lofted, swept, "
                                          "multi_component, hybrid_mechanical, ...) — the "
                                          "recommendation then names the route its evidence "
                                          "selects, or why none is available."},
        "confidence": {"type": "number",
                       "description": "Optional: the survey classification's measured "
                                      "confidence (0-1), echoed in the recommendation."},
     }},
    category="read", phases=_P("XXXXXXX"),   # "what can you build?" is a fair question in
    #                                       every phase: INTAKE planning, mid-BUILD route
    #                                       checks, VERIFY comparisons
    title="List reconstruction capabilities",
)
def _list_capabilities(geometry_class=None, confidence=None):
    catalog = capability_registry()
    from .recon.strategy import ROUTES, select_strategy

    lines = []
    freecad = catalog.get("freecad_version")
    lines.append(f"Oscar capabilities (FreeCAD {freecad or 'unavailable'}"
                 + (f", modules: {', '.join(catalog.get('runtime_modules') or ['none'])}"
                    if freecad else ", runtime unavailable") + ")")
    tools_count = len(catalog.get("tools") or [])
    ops = catalog.get("native_operations") or []
    built = sum(1 for o in ops if str(o.get("maturity")).startswith("AVAILABLE"))
    lines.append(f"tools registered: {tools_count}; native FeaturePlan operations: {len(ops)} "
                 f"({built} with registered builders in this runtime)")
    missing = catalog.get("runtime_missing") or []
    if missing:
        lines.append(f"runtime missing: {', '.join(missing)}")
    lines.append("automatic reconstruction routes (geometry class -> route):")
    for route in ROUTES:
        facts = _ROUTE_FACTS.get(route["id"], "")
        lines.append(f"  {route['id']}: classes {', '.join(route['classes'])}; needs "
                     f"{', '.join(route['required_operations'])}"
                     + (f" — {facts}" if facts else ""))
    if geometry_class is not None:
        if not isinstance(geometry_class, str) or not geometry_class.strip():
            raise ToolError("list_capabilities: geometry_class must be a non-empty string "
                            "when given")
        recommendation = select_strategy({"class": geometry_class.strip(),
                                          "confidence": confidence})
        lines.append(f"recommendation for geometry class {geometry_class.strip()!r}:")
        lines.append(f"  selected: {recommendation['selected']!r}")
        lines.append(f"  reason: {recommendation['selection_reason']}")
        for row in recommendation["candidates"]:
            lines.append(f"  candidate {row['id']}: {row['status']}"
                         + (f" (missing: {', '.join(row['missing_operations'])})"
                            if row["missing_operations"] else ""))
        if recommendation.get("alternatives"):
            lines.append(f"  alternatives: {', '.join(recommendation['alternatives'])}")
    else:
        lines.append("give geometry_class for the route recommendation the survey's own "
                     "evidence selects")
    # the compact rows the model can quote: id + maturity per native op (top-level facts
    # only; the full schemas live in the registry the planner reads)
    by_maturity: dict[str, int] = {}
    for op in ops:
        by_maturity[str(op.get("maturity"))] = by_maturity.get(str(op.get("maturity")), 0) + 1
    lines.append("native operation maturity: "
                 + ", ".join(f"{k} x{v}" for k, v in sorted(by_maturity.items())))
    return "\n".join(lines), None
