"""Explicit dependency graph for an already validated FeaturePlan.

The FeaturePlan schema remains the canonical operation registry. This module projects its
references and Body ordering into a DAG so callers can inspect preconditions and validate
dependencies before asking the existing builder to execute the plan in its established order.
"""

from __future__ import annotations

from . import schema


def operation_graph(plan: dict, *, require_builders: bool = True) -> dict:
    """Return an auditable operation DAG, or a refusal with concrete validation errors.

    Nodes mirror plan features. Sketch references, sweep spines, loft sections, patterns and
    follow/mirror sources become explicit edges. Solid features in one Body also depend on the
    previous solid feature, preserving the native PartDesign body chain. Separate v2 parts do
    not acquire cross-Body edges.
    """
    # Builder import performs the canonical translator registrations for the current runtime.
    # It does not create or modify a document.
    from . import builder as _builder  # noqa: F401

    ok, errors, warnings = schema.validate(plan)
    if not ok:
        return {"valid": False, "nodes": [], "edges": [], "order": [],
                "errors": errors, "warnings": warnings}

    nodes: dict[str, dict] = {}
    edges: set[tuple[str, str]] = set()
    build_errors: list[str] = []
    from . import _sketchbuild

    for unit_index, unit in enumerate(schema.plan_units(plan)):
        part_id = unit.get("part")
        last_solid = None
        for feature in unit["features"]:
            fid, op = feature["id"], feature["op"]
            spec = schema.OPS[op]
            has_builder = (callable(_sketchbuild.build_sketch) if op == "sketch"
                           else callable(spec.builder))
            if require_builders and not has_builder:
                build_errors.append(f"feature {fid}: no registered native builder for {op}")
            references = []
            for field in spec.refs:
                value = feature.get(field)
                if isinstance(value, str):
                    references.append(value)
                elif isinstance(value, list):
                    references.extend(v for v in value if isinstance(v, str))
            for field in ("sections", "of"):
                value = feature.get(field)
                if isinstance(value, str):
                    references.append(value)
                elif isinstance(value, list):
                    references.extend(v for v in value if isinstance(v, str))
            dependencies = list(dict.fromkeys(references))
            if spec.kind != "sketch" and last_solid and last_solid not in dependencies:
                dependencies.append(last_solid)
            evidence = []
            parameters = plan.get("parameters") or {}
            for feature_id, role, ref, _rule in schema.dimension_refs(plan):
                if feature_id != fid or not isinstance(ref, str):
                    continue
                parameter = parameters.get(ref)
                if isinstance(parameter, dict):
                    evidence.append({"parameter": ref, "role": role,
                                     "source": parameter.get("source"),
                                     "evidence": parameter.get("evidence"),
                                     "assumption": parameter.get("assumption")})

            nodes[fid] = {
                "operation_id": fid,
                "objective": feature.get("note") or f"Create {op} feature",
                "selected_capability": f"feature.{op}",
                "input_evidence": evidence,
                "input_objects": references,
                "preconditions": {"feature_type": op, "required_fields": list(spec.required),
                                  "builder_registered": has_builder},
                "dependencies": dependencies,
                "expected_output": ("native sketch" if spec.kind == "sketch"
                                    else f"native {spec.kind} feature"),
                "validation": "FeaturePlan validation and native builder postconditions",
                "failure_alternatives": [],
                "cancellation_boundary": "between native feature transactions",
                "part": part_id,
                "part_index": unit_index,
            }
            for dependency in dependencies:
                edges.add((dependency, fid))
            if spec.kind == "solid":
                last_solid = fid

    if build_errors:
        errors.extend(build_errors)
    ordered_ids = [feature["id"] for unit in schema.plan_units(plan)
                   for feature in unit["features"]]
    known = set(ordered_ids)
    missing = sorted({parent for parent, _child in edges if parent not in known})
    if missing:
        errors.extend(f"operation dependency {parent!r} is not in the plan" for parent in missing)
    position = {fid: index for index, fid in enumerate(ordered_ids)}
    backwards = sorted((parent, child) for parent, child in edges
                       if parent in position and child in position
                       and position[parent] >= position[child])
    if backwards:
        errors.extend(f"dependency {parent!r} must precede {child!r}"
                      for parent, child in backwards)

    return {"valid": not errors, "nodes": list(nodes.values()),
            "edges": [{"from": parent, "to": child}
                      for parent, child in sorted(edges)],
            "order": ordered_ids, "errors": errors, "warnings": warnings}
