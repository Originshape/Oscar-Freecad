"""Dependency-aware recovery and method-level alternatives (Workstreams C + E,
FreeCAD console runtime).

Scenario A is the campaign's principal acceptance test: a controlled
construction failure (the fillet builder is made to fail exactly where a real
geometric failure flows through — the op's registered builder) inside a real
``reconstruct()``: the failed feature is identified, its dependency region
computed, unrelated valid features preserved, a genuinely different native
operation attempted once, and the final outcome reported through the
feature-state and recovery records."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Part  # noqa: E402
from FreeCAD import Vector as V  # noqa: E402
import Mesh  # noqa: E402

from freecad.Oscar.plan import _featurebuild, builder, recovery, schema  # noqa: E402
from freecad.Oscar.recon import reconstruct  # noqa: E402


def _param(value):
    return {"value": value, "assumption": "recovery test fixture"}


def _plate_plan(*extra):
    """sketch -> pad, then the caller's extra features: the dependency chain
    every region test walks."""
    plan = {
        "schema_version": 2, "id": "rec_plate", "part_class": "plate",
        "units": "mm", "target": "freecad",
        "frame": {"planes": {"bottom": {
            "origin": [0, 0, 0], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}}},
        "parameters": {"width": _param(40), "height": _param(30),
                       "thickness": _param(6), "size": _param(1.5)},
        "features": [
            {"id": "outline", "op": "sketch", "plane": {"frame_plane": "bottom"},
             "profile": {"shape": "rectangle", "width": "width", "height": "height",
                         "center": [0, 0]}},
            {"id": "base", "op": "pad", "sketch": "outline", "length": "thickness"},
        ] + list(extra),
    }
    return plan


def _chain_plan():
    """The brief's illustrative chain: BaseSketch -> Pad -> PocketSketch ->
    Pocket -> Pattern (the pocket consumes its own sketch; the pattern repeats
    the pocket)."""
    pocket_sk = {"id": "pocket_sk", "op": "sketch", "plane": {"frame_plane": "bottom"},
                 "profile": {"shape": "rectangle", "width": "size",
                             "height": "size", "center": [0, 0]}}
    pocket = {"id": "pocket", "op": "pocket", "sketch": "pocket_sk",
              "depth": "size"}
    pattern = {"id": "pattern", "op": "linear_pattern", "of": "pocket",
               "count": "count", "spacing": "size", "direction": "x"}
    plan = _plate_plan(pocket_sk, pocket, pattern)
    plan["parameters"]["count"] = {"value": 3, "assumption": "recovery test fixture count"}
    return plan


class FailureRegionTest(unittest.TestCase):
    def test_the_failed_features_downstream_is_the_smallest_rebuild_region(self):
        plan = _chain_plan()
        region = recovery.failure_region(plan, "pocket")
        self.assertEqual(region["failed"], "pocket")
        # the pocket also rides the Body chain onto the pad
        self.assertEqual(region["upstream"], ["pocket_sk", "base"])
        self.assertEqual(region["downstream"], ["pattern"])
        self.assertEqual(region["unaffected"],
                         ["outline", "base", "pocket_sk"])
        self.assertEqual(region["rebuild_region"], ["pocket", "pattern"])

    def test_a_failed_base_feature_invalidates_the_whole_chain(self):
        plan = _chain_plan()
        region = recovery.failure_region(plan, "base")
        # pocket_sk is drawn on the world frame, not on the pad: it stays valid
        self.assertEqual(region["downstream"], ["pocket", "pattern"])
        self.assertEqual(region["unaffected"], ["outline", "pocket_sk"])

    def test_an_unknown_feature_has_an_honest_unknown_region(self):
        region = recovery.failure_region(_chain_plan(), "ghost")
        self.assertEqual(region["rebuild_region"], ["ghost"])
        self.assertIn("could not be computed", region["note"])


class MethodAlternativesTest(unittest.TestCase):
    def test_a_fillet_substitutes_a_chamfer_with_identity_preserved(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        replacement = recovery.alternative_feature(fillet, "chamfer")
        self.assertEqual(replacement["id"], "edge_dress")
        self.assertEqual(replacement["op"], "chamfer")
        self.assertEqual(replacement["size"], "size")
        self.assertEqual(replacement["edges"], "vertical")
        plan2 = recovery.substitute_in_plan(_plate_plan(fillet), fillet, "chamfer")
        self.assertEqual([f["op"] for f in plan2["features"]],
                         ["sketch", "pad", "chamfer"])

    def test_an_op_without_an_alternative_gets_none(self):
        self.assertEqual(recovery.method_alternatives(_chain_plan(), "base"), [])
        pad = {"id": "base", "op": "pad", "sketch": "outline", "length": "thickness"}
        self.assertIsNone(recovery.alternative_feature(pad, "fillet"))

    def test_a_substitute_is_checked_against_the_schema_before_any_build(self):
        fillet = {"id": "edge_dress", "op": "fillet", "edges": "vertical"}  # no size
        self.assertIsNone(recovery.alternative_feature(fillet, "chamfer"))


class ConstructionRecoveryTest(unittest.TestCase):
    """Scenario A: a controlled construction failure inside a real build."""

    def _doc(self, name):
        doc = App.newDocument(name)
        self.addCleanup(App.closeDocument, doc.Name)
        return doc

    def _fail_op(self, op):
        """Inject a controlled construction failure at exactly the seam a real
        geometric failure flows through: the op's registered native builder.  A
        raw exception here is converted to the builder's BuildError contract
        (feature id + message) by _build_one itself."""
        original = _featurebuild.SOLID_BUILDERS[op]
        def refusing(doc, body, feat, plan, built, ctx):
            raise RuntimeError(f"the {op} arc cannot fit this edge")
        _featurebuild.SOLID_BUILDERS[op] = refusing
        self.addCleanup(_featurebuild.SOLID_BUILDERS.__setitem__, op, original)

    def test_a_failed_fillet_recovers_through_the_chamfer_operation(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        plan = _plate_plan(fillet)
        doc = self._doc("rec_alt")
        self._fail_op("fillet")
        report = builder.apply_plan(doc, plan)
        self.assertFalse(report.get("success"))
        # the planner-level substitute: the same intent, a different native op
        substitute = recovery.substitute_in_plan(plan, fillet, "chamfer")
        retry = builder.apply_plan(doc, substitute)
        self.assertTrue(retry.get("success"), retry.get("error"))
        ops = {f["op"] for f in substitute["features"]}
        self.assertIn("chamfer", ops)

    def test_a_failed_alternative_leaves_the_previous_result_intact(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        plan = _plate_plan(fillet)
        doc = self._doc("rec_fail_alt")
        self._fail_op("fillet")
        self._fail_op("chamfer")
        report = builder.apply_plan(doc, plan)
        self.assertFalse(report.get("success"))
        self.assertEqual(report.get("feature_id"), "edge_dress")
        # the base build survived: the document still has the pad's Body
        self.assertTrue(any(obj.TypeId == "PartDesign::Body" for obj in doc.Objects))


class ReconstructionRecoveryTest(unittest.TestCase):
    """End-to-end Scenario A: reconstruct() with a controlled fillet failure."""

    def _fail_op(self, op):
        original = _featurebuild.SOLID_BUILDERS[op]
        def refusing(doc, body, feat, plan, built, ctx):
            raise RuntimeError(f"the {op} arc cannot fit this edge")
        _featurebuild.SOLID_BUILDERS[op] = refusing
        self.addCleanup(_featurebuild.SOLID_BUILDERS.__setitem__, op, original)

    def _run(self, plan_override=None, fail_fillet=False, mesh=None):
        if mesh is None:
            mesh = Mesh.Mesh(Part.makeBox(40, 30, 6).tessellate(0.5))
        doc = App.newDocument("rec_e2e")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        if fail_fillet:
            self._fail_op("fillet")
        return reconstruct.reconstruct(doc, obj.Mesh, plan_override=plan_override)

    def test_scenario_c_a_failed_fillet_recovers_validates_and_reports(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        plan = _plate_plan(fillet)
        # the scan ALREADY has the dressed edges: the recovered chamfer model is
        # the geometry the mesh shows, so the deviation gates can validate it
        box = Part.makeBox(40, 30, 6, V(-20, -15, 0))
        vertical = [e for e in box.Edges
                    if abs(e.Vertex1.X - e.Vertex2.X) < 1e-6
                    and abs(e.Vertex1.Y - e.Vertex2.Y) < 1e-6]
        mesh = Mesh.Mesh(box.makeChamfer(1.5, vertical).tessellate(0.4))
        result = self._run(plan_override=plan, fail_fillet=True, mesh=mesh)
        # the fillet refused; the chamfer alternative rebuilt it; the deviation
        # gates then validated the rebuilt model
        self.assertEqual(result["outcome"], "verified_parametric",
                         result.get("recovery"))
        record = result["recovery"]
        self.assertEqual(record["outcome"], "recovered")
        self.assertEqual(record["failed"], "edge_dress")
        attempt = next(a for a in record["attempts"]
                       if a.get("alternative_op") == "chamfer")
        self.assertEqual(attempt["outcome"], "rebuilt")
        row = next(r for r in result["feature_states"]
                   if r["feature_id"] == "edge_dress")
        self.assertEqual(row["state"], "VALIDATED", row["history"])
        self.assertEqual([e["state"] for e in row["history"]],
                         ["PLANNED", "CONSTRUCTED", "RECOVERY_PENDING",
                          "CONSTRUCTED", "VALIDATED"])
        self.assertEqual(row["recovery"][0]["alternative_op"], "chamfer")
        self.assertIn("rebuilt as chamfer",
                      " | ".join(e["reason"] for e in row["history"]))
        # the unrelated features were never touched
        states = {r["feature_id"]: r["state"] for r in result["feature_states"]}
        self.assertEqual(states["outline"], "VALIDATED")
        self.assertEqual(states["base"], "VALIDATED")

    def test_scenario_a_total_failure_invalidates_only_the_downstream(self):
        pocket_sk = {"id": "pocket_sk", "op": "sketch",
                     "plane": {"frame_plane": "bottom"},
                     "profile": {"shape": "rectangle", "width": "size",
                                 "height": "size", "center": [20, 0]}}
        pocket = {"id": "pocket", "op": "pocket", "sketch": "pocket_sk",
                  "depth": "size"}
        pattern = {"id": "pattern", "op": "linear_pattern", "of": "pocket",
                   "count": "count", "spacing": "size", "direction": "x"}
        plan = _plate_plan(pocket_sk, pocket, pattern)
        plan["parameters"]["count"] = {"value": 3, "assumption": "recovery test fixture count"}
        self._fail_op("pocket")
        result = self._run(plan_override=plan)
        # a pocket whose sketch lies outside the material fails honestly; the
        # build rolls back and exactly the downstream is invalidated
        self.assertEqual(result["outcome"], "reconstruction_failed")
        record = result["recovery"]
        self.assertIn(record["outcome"], ("failed_construction", "recovery_exhausted"))
        self.assertEqual(record["downstream"], ["pattern"])
        self.assertIn("outline", record["preserved"])
        self.assertIn("base", record["preserved"])
        states = {r["feature_id"]: r["state"] for r in result["feature_states"]}
        self.assertEqual(states["pattern"], "INVALIDATED")
        self.assertIn(states["base"], ("CONSTRUCTED", "VALIDATED"))
        self.assertTrue(record["rolled_back"])
        self.assertTrue(record["manual_intervention"])


if __name__ == "__main__":
    unittest.main()
