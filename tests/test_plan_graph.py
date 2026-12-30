"""Execution graph tests (FreeCAD console runtime).

The plan-graph and strategy-selection classes come from the same source file in
the owner's tree as the capability-projection test; that class needs the live
``tools.capability_registry()`` projection, which lives in the tool-surface
closure this branch does not carry, so it rides the panel-feedback branch
instead. Everything here runs against this branch's own ``plan`` stack."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD  # noqa: E402,F401

from freecad.Oscar.plan import builder, graph, schema  # noqa: E402
from freecad.Oscar.recon.strategy import select_strategy  # noqa: E402


def _param(value):
    return {"value": value, "assumption": "graph test fixture value"}


def _plate():
    return {
        "schema_version": 1, "id": "graph_plate", "part_class": "plate",
        "units": "mm", "target": "freecad",
        "frame": {"planes": {"bottom": {
            "origin": [0, 0, 0], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}}},
        "parameters": {"width": _param(20), "height": _param(15),
                       "thickness": _param(4)},
        "features": [
            {"id": "outline", "op": "sketch", "plane": {"frame_plane": "bottom"},
             "profile": {"shape": "rectangle", "width": "width", "height": "height",
                         "center": [0, 0]}},
            {"id": "base", "op": "pad", "sketch": "outline", "length": "thickness"},
        ],
    }


def _parts():
    """Two v2 parts. ``shell_a`` (thickness) references no other feature, so
    its graph edge can only come from the Body chain; part B must never gain
    edges into part A."""
    sketch = lambda ident: {"id": ident, "op": "sketch",
                            "plane": {"frame_plane": "bottom"},
                            "profile": {"shape": "rectangle", "width": "width",
                                        "height": "height", "center": [0, 0]}}
    pad = lambda ident, src: {"id": ident, "op": "pad", "sketch": src,
                              "length": "thickness"}
    return {
        "schema_version": 2, "id": "graph_parts", "part_class": "plate",
        "units": "mm", "target": "freecad",
        "frame": {"planes": {"bottom": {
            "origin": [0, 0, 0], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}}},
        "parameters": {"width": _param(20), "height": _param(15),
                       "thickness": _param(4), "wall": _param(1)},
        "parts": [
            {"id": "a", "features": [
                sketch("outline_a"), pad("base_a", "outline_a"),
                {"id": "shell_a", "op": "thickness", "wall": "wall"}]},
            {"id": "b", "features": [
                sketch("outline_b"), pad("base_b", "outline_b")]},
        ],
    }


class OperationGraphTest(unittest.TestCase):
    def test_graph_exposes_feature_dependency_and_execution_contract(self):
        result = graph.operation_graph(_plate())
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["order"], ["outline", "base"])
        self.assertEqual(result["edges"], [{"from": "outline", "to": "base"}])
        node = result["nodes"][1]
        self.assertEqual(node["selected_capability"], "feature.pad")
        self.assertEqual(node["dependencies"], ["outline"])
        self.assertTrue(node["preconditions"]["builder_registered"])
        self.assertEqual(node["input_evidence"][0]["parameter"], "thickness")
        self.assertIn("assumption", node["input_evidence"][0])
        self.assertTrue(node["cancellation_boundary"])

    def test_missing_native_builder_blocks_selection_before_execution(self):
        original = schema.OPS["pad"].builder
        try:
            schema.OPS["pad"].builder = None
            result = graph.operation_graph(_plate())
        finally:
            schema.OPS["pad"].builder = original
        self.assertFalse(result["valid"])
        self.assertTrue(any("no registered native builder for pad" in error
                            for error in result["errors"]))

    def test_invalid_feature_reference_never_becomes_an_execution_graph(self):
        plan = _plate()
        plan["features"][1]["sketch"] = "missing_sketch"
        result = graph.operation_graph(plan)
        self.assertFalse(result["valid"])
        self.assertFalse(result["nodes"])
        self.assertTrue(result["errors"])


class GraphCoverageTest(unittest.TestCase):
    """The DAG contract the planner, recovery and failure reporting rely on:
    Body-chain edges for reference-free solids, multi-Body isolation,
    downstream discovery from the edges, and the graph's own defense checks
    (dangling and backwards dependencies) for plans that pass schema
    validation."""

    def test_solid_without_references_joins_the_body_chain(self):
        result = graph.operation_graph(_parts())
        self.assertTrue(result["valid"], result["errors"])
        shell = next(n for n in result["nodes"]
                     if n["operation_id"] == "shell_a")
        self.assertEqual(shell["dependencies"], ["base_a"])
        self.assertIn({"from": "base_a", "to": "shell_a"}, result["edges"])

    def test_separate_parts_share_no_cross_body_edges(self):
        result = graph.operation_graph(_parts())
        self.assertTrue(result["valid"], result["errors"])
        part_of = {n["operation_id"]: n["part"] for n in result["nodes"]}
        for edge in result["edges"]:
            self.assertEqual(part_of[edge["from"]], part_of[edge["to"]], edge)
        self.assertEqual(part_of["base_a"], "a")
        self.assertEqual(part_of["base_b"], "b")

    def test_edges_support_downstream_feature_discovery(self):
        result = graph.operation_graph(_parts())
        self.assertTrue(result["valid"], result["errors"])
        downstream = lambda fid: sorted(
            e["to"] for e in result["edges"] if e["from"] == fid)
        self.assertEqual(downstream("outline_a"), ["base_a"])
        self.assertEqual(downstream("base_a"), ["shell_a"])
        self.assertEqual(downstream("outline_b"), ["base_b"])
        self.assertEqual(downstream("shell_a"), [])

    def test_dangling_dependency_is_reported_not_silenced(self):
        original = schema.validate
        try:
            schema.validate = lambda plan: (True, [], [])
            plan = _plate()
            plan["features"][1]["sketch"] = "ghost"
            result = graph.operation_graph(plan)
        finally:
            schema.validate = original
        self.assertFalse(result["valid"])
        self.assertTrue(any("is not in the plan" in error
                            for error in result["errors"]))

    def test_backwards_dependency_is_refused(self):
        original = schema.validate
        try:
            schema.validate = lambda plan: (True, [], [])
            plan = _plate()
            plan["features"] = [plan["features"][1], plan["features"][0]]
            result = graph.operation_graph(plan)
        finally:
            schema.validate = original
        self.assertFalse(result["valid"])
        self.assertTrue(any("must precede" in error
                            for error in result["errors"]))


class StrategySelectionTest(unittest.TestCase):
    def test_runtime_selects_only_a_route_with_registered_freecad_builders(self):
        result = select_strategy({"class": "rotational", "confidence": 0.9})
        self.assertEqual(result["selected"], "rotational_revolution")
        candidate = result["candidates"][1]
        self.assertEqual(candidate["missing_operations"], [])

    def test_measured_prismatic_class_selects_existing_extrusion_strategy(self):
        result = select_strategy({"class": "prismatic", "confidence": 0.91},
                                 available_operations={"sketch", "pad", "revolution"})
        self.assertEqual(result["selected"], "prismatic_extrusion")
        self.assertEqual(result["recognition_confidence"], 0.91)
        rotational = next(row for row in result["candidates"]
                          if row["id"] == "rotational_revolution")
        self.assertEqual(rotational["status"], "GEOMETRY_MISMATCH")

    def test_measured_rotational_class_selects_existing_revolution_strategy(self):
        result = select_strategy({"class": "rotational", "confidence": 0.94},
                                 available_operations={"sketch", "pad", "revolution"})
        self.assertEqual(result["selected"], "rotational_revolution")

    def test_matching_route_is_refused_when_required_builder_is_missing(self):
        result = select_strategy({"class": "rotational"}, available_operations={"sketch"})
        self.assertIsNone(result["selected"])
        candidate = next(row for row in result["candidates"]
                         if row["id"] == "rotational_revolution")
        self.assertEqual(candidate["status"], "MISSING_CAPABILITY")
        self.assertEqual(candidate["missing_operations"], ["revolution"])

    def test_unsupported_class_does_not_select_a_route(self):
        result = select_strategy({"class": "freeform", "confidence": 0.99},
                                 available_operations={"sketch", "pad", "revolution"})
        self.assertIsNone(result["selected"])
        self.assertIn("no automatic route", result["selection_reason"])


if __name__ == "__main__":
    unittest.main()
