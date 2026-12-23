"""Cross-PR integration tests (FreeCAD console runtime): PR #61's feature
states, PR #65's recovery contract and PR #67's reporting surface as ONE
system.

The construction-failure and save/reopen-recovery classes need PR #65's
``freecad/Oscar/plan/recovery.py`` — on this branch alone (before #65 merges) they
SKIP with that reason; in the integration tree or after both PRs merge they
run the full chain from a REAL ``reconstruct()``: the failure is injected at
the op's registered native builder (the seam a real geometric failure flows
through), never by editing the final result.

The parameter-edit classes run everywhere: the editing engine and the builder
are this branch's own code. The deterministic edit failure is injected BY
VALUE (a chamfer size the geometry cannot carry — a genuine OCC recompute
error), never by monkeypatching."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Part  # noqa: E402
import Mesh  # noqa: E402
from FreeCAD import Vector as V  # noqa: E402

from freecad.Oscar import tools_recon  # noqa: E402
from freecad.Oscar.panel_render import _reconstruction_chip  # noqa: E402
from freecad.Oscar.plan import _featurebuild, builder, schema  # noqa: E402
from freecad.Oscar.recon import reconstruct  # noqa: E402

try:
    from freecad.Oscar.plan import recovery as _recovery       # PR #65's contract
    HAVE_RECOVERY = True
except ImportError:                                    # pragma: no cover
    HAVE_RECOVERY = False


def _param(value):
    return {"value": value, "assumption": "cross-PR integration fixture"}


def _plate_plan(*extra):
    return {
        "schema_version": 2, "id": "xpr_plate", "part_class": "plate",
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


def _close_later(test, name):
    """A rename- and duplicate-safe close: saveAs renames the document, so a
    plain addCleanup(closeDocument, name) can fire on an already-closed
    (renamed) document."""
    def _close():
        if name in App.listDocuments():
            App.closeDocument(name)
    test.addCleanup(_close)


def _fail_op(test, op):
    """Inject a controlled construction failure at the actual native builder
    seam (the op's registered SOLID_BUILDERS entry); a raw exception here is
    converted to the builder's BuildError contract by _build_one itself."""
    original = _featurebuild.SOLID_BUILDERS[op]

    def refusing(doc, body, feat, plan, built, ctx):
        raise RuntimeError(f"the {op} arc cannot fit this edge")
    _featurebuild.SOLID_BUILDERS[op] = refusing
    test.addCleanup(_featurebuild.SOLID_BUILDERS.__setitem__, op, original)


def _chamfered_mesh():
    """The scan already carries the dressed edges the recovery produces."""
    box = Part.makeBox(40, 30, 6, V(-20, -15, 0))
    vertical = [e for e in box.Edges
                if abs(e.Vertex1.X - e.Vertex2.X) < 1e-6
                and abs(e.Vertex1.Y - e.Vertex2.Y) < 1e-6]
    return Mesh.Mesh(box.makeChamfer(1.5, vertical).tessellate(0.4))


@unittest.skipUnless(HAVE_RECOVERY, "needs PR #65's recovery contract "
                     "(integration tree, or after #65 and #67 both merge)")
class ConstructionFailureChainTest(unittest.TestCase):
    """The full path: builder failure -> recovery -> reconstruction result ->
    tool response lines -> verdict facts -> the panel chip."""

    def _run(self, plan, mesh, fail_op_name=None):
        doc = App.newDocument("xpr_c")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        if fail_op_name:
            _fail_op(self, fail_op_name)
        return reconstruct.reconstruct(doc, obj.Mesh, plan_override=plan), doc

    def test_scenario_c_the_whole_chain_from_reconstruct_to_the_panel(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        plan = _plate_plan(fillet)
        result, doc = self._run(plan, _chamfered_mesh(), fail_op_name="fillet")

        # the reconstruction itself: recovered and validated
        self.assertEqual(result["outcome"], "verified_parametric",
                         result.get("recovery"))
        record = result["recovery"]
        self.assertEqual(record["outcome"], "recovered")
        self.assertEqual(record["failed"], "edge_dress")
        attempt = next(a for a in record["attempts"]
                       if a.get("alternative_op") == "chamfer")
        self.assertEqual(attempt["outcome"], "rebuilt")

        # the feature ledger reflects the actual outcome (PR #61's rows)
        row = next(r for r in result["feature_states"]
                   if r["feature_id"] == "edge_dress")
        self.assertEqual(row["state"], "VALIDATED")
        self.assertEqual([e["state"] for e in row["history"]],
                         ["PLANNED", "CONSTRUCTED", "RECOVERY_PENDING",
                          "CONSTRUCTED", "VALIDATED"])

        # the tool response text (PR #67's renderer) reports the same record
        lines = tools_recon._recovery_lines(result)
        self.assertIn("RECOVERY: recovered", lines[0])
        self.assertIn("failed feature 'edge_dress'", lines[0])
        self.assertIn("attempted chamfer for 'edge_dress': rebuilt", lines[1])

        # the verdict facts (the panel's channel) and the chip render them
        facts = {"verdict": result["outcome"]}
        facts.update(tools_recon._recovery_facts(result))
        self.assertEqual(facts["recovery_outcome"], "recovered")
        self.assertFalse(facts["rolled_back"])
        html = _reconstruction_chip(facts)
        self.assertIn("recovery: recovered", html)
        self.assertNotIn("rolled back", html)

    def test_scenario_a_total_failure_reaches_the_panel_as_rollback(self):
        pocket_sk = {"id": "pocket_sk", "op": "sketch",
                     "plane": {"frame_plane": "bottom"},
                     "profile": {"shape": "rectangle", "width": "size",
                                 "height": "size", "center": [20, 0]}}
        pocket = {"id": "pocket", "op": "pocket", "sketch": "pocket_sk",
                  "depth": "size"}
        pattern = {"id": "pattern", "op": "linear_pattern", "of": "pocket",
                   "count": "count", "spacing": "size", "direction": "x"}
        plan = _plate_plan(pocket_sk, pocket, pattern)
        plan["parameters"]["count"] = {"value": 3,
                                       "assumption": "cross-PR integration fixture"}
        mesh = Mesh.Mesh(Part.makeBox(40, 30, 6, V(-20, -15, 0)).tessellate(0.5))
        result, doc = self._run(plan, mesh, fail_op_name="pocket")

        self.assertEqual(result["outcome"], "reconstruction_failed")
        record = result["recovery"]
        self.assertIn(record["outcome"], ("failed_construction",
                                          "recovery_exhausted"))
        self.assertEqual(record["downstream"], ["pattern"])
        self.assertIn("outline", record["preserved"])
        self.assertTrue(record["rolled_back"])
        self.assertTrue(record["manual_intervention"])

        states = {r["feature_id"]: r["state"] for r in result["feature_states"]}
        self.assertEqual(states["pattern"], "INVALIDATED")
        self.assertIn(states["base"], ("CONSTRUCTED", "VALIDATED"))

        lines = tools_recon._recovery_lines(result)
        joined = " | ".join(lines)
        self.assertIn("RECOVERY:", joined)
        self.assertIn("the previous valid model was restored (rollback)", joined)
        self.assertIn("manual intervention required", joined)

        facts = {"verdict": "reconstruction_failed"}
        facts.update(tools_recon._recovery_facts(result))
        html = _reconstruction_chip(facts)
        self.assertIn("recovery:", html)
        self.assertIn("rolled back", html)

        # the failure region is the dependency region the tests asked for
        region = _recovery.failure_region(result["plan"], record["failed"])
        self.assertEqual(region["downstream"], ["pattern"])
        self.assertIn("outline", region["unaffected"])


@unittest.skipUnless(HAVE_RECOVERY, "needs PR #65's recovery contract "
                     "(integration tree, or after #65 and #67 both merge)")
class SaveReopenAfterRecoveryTest(unittest.TestCase):

    def test_the_recovered_model_reopens_volume_identical(self):
        fillet = {"id": "edge_dress", "op": "fillet", "size": "size",
                  "edges": "vertical"}
        plan = _plate_plan(fillet)
        doc = App.newDocument("xpr_s")
        _close_later(self, "xpr_s")
        _close_later(self, "xpr_recovered")
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = _chamfered_mesh()
        _fail_op(self, "fillet")
        result = reconstruct.reconstruct(doc, obj.Mesh, plan_override=plan)
        self.assertEqual(result["outcome"], "verified_parametric")
        self.assertEqual(result["recovery"]["outcome"], "recovered")
        body = doc.getObject("Body")
        volume = body.Shape.Volume
        path = os.path.join(tempfile.gettempdir(), "xpr_recovered.FCStd")
        doc.saveAs(path)
        App.closeDocument(doc.Name)
        reopened = App.openDocument(path)
        body2 = reopened.getObject("Body")
        self.assertAlmostEqual(body2.Shape.Volume, volume, places=4)
        self.assertTrue(reopened.getObject("edge_dress") is not None)
        # the tree is alive: a recompute changes nothing
        reopened.recompute()
        self.assertAlmostEqual(reopened.getObject("Body").Shape.Volume,
                               volume, places=4)


class ParameterEditFailureTest(unittest.TestCase):
    """Phase D end-to-end: the real editing engine, a failure injected BY
    VALUE (a chamfer the geometry cannot carry — a genuine OCC recompute
    error), and the previous valid parameter and geometry restored."""

    def _build(self):
        from freecad.Oscar import tools_kit_params
        plan = _plate_plan(
            {"id": "hole", "op": "hole",
             "plane": {"normal": [0, 0, -1], "origin": [0, 0, 0],
                       "x_dir": [1, 0, 0]},
             "position": {"x": 0, "y": 0}, "diameter": "hole_d",
             "through": True},
            {"id": "dress", "op": "chamfer", "size": "cham_s",
             "edges": "vertical"})
        plan["parameters"]["hole_d"] = _param(8)
        plan["parameters"]["cham_s"] = _param(1.5)
        doc = App.newDocument("xpr_e")
        _close_later(self, doc.Name)
        report = builder.apply_plan(doc, plan)
        self.assertTrue(report.get("success"), report.get("error"))
        return doc, tools_kit_params

    def test_a_failing_edit_restores_value_geometry_and_expressions(self):
        doc, tools = self._build()
        body, dress = doc.getObject("Body"), doc.getObject("dress")
        volume, bindings = body.Shape.Volume, dict(dress.ExpressionEngine)

        try:
            tools._set_parameters(doc.Name, [{"name": "cham_s", "value": 25.0,
                                              "source": "user_requirement"}])
            self.fail("the oversized chamfer must be refused")
        except Exception as exc:                       # the engine's refusal
            self.assertIn("nothing was changed", str(exc))
            self.assertIn("dress", str(exc))
        # the previous valid parameter and geometry are restored exactly
        self.assertAlmostEqual(doc.getObject("Body").Shape.Volume, volume,
                               places=4)
        from freecad.Oscar.kit.params import Params
        row = next(r for r in Params(doc, "Parameters").table()
                   if r["name"] == "cham_s")
        self.assertEqual(row["value"], 1.5)
        # expression bindings survive the rollback
        self.assertEqual(dict(doc.getObject("dress").ExpressionEngine), bindings)
        # feature identities remain stable
        self.assertIsNotNone(doc.getObject("outline"))
        self.assertIsNotNone(doc.getObject("base"))
        self.assertIsNotNone(doc.getObject("hole"))

    def test_an_invalid_value_is_rejected_before_any_modification(self):
        doc, tools = self._build()
        volume = doc.getObject("Body").Shape.Volume
        with self.assertRaises(Exception):
            tools._set_parameters(doc.Name, [{"name": "cham_s",
                                              "value": -1.0,
                                              "source": "user_requirement"}])
        self.assertAlmostEqual(doc.getObject("Body").Shape.Volume, volume,
                               places=4)

    def test_a_valid_edit_regenerates_and_unrelated_features_keep_identity(self):
        doc, tools = self._build()
        before = doc.getObject("Body").Shape.Volume
        hole_name = doc.getObject("hole").Name
        try:
            result = tools._set_parameters(
                doc.Name, [{"name": "cham_s", "value": 4.0,
                            "source": "user_requirement"}])
        except Exception as exc:
            self.fail(f"a valid chamfer edit must succeed: {exc}")
        self.assertIn("Set 1 parameter", str(result))
        # the hole (unrelated to the chamfer size) keeps its identity
        self.assertEqual(doc.getObject("hole").Name, hole_name)
        # the geometry changed: the bigger chamfer removed material
        self.assertLess(doc.getObject("Body").Shape.Volume, before)

    def test_save_reopen_after_rollback_preserves_the_valid_state(self):
        doc, tools = self._build()
        volume = doc.getObject("Body").Shape.Volume
        try:
            tools._set_parameters(doc.Name, [{"name": "cham_s", "value": 25.0,
                                              "source": "user_requirement"}])
            self.fail("must be refused")
        except Exception:
            pass
        path = os.path.join(tempfile.gettempdir(), "xpr_rollback.FCStd")
        _close_later(self, "xpr_rollback")
        doc.saveAs(path)
        App.closeDocument(doc.Name)
        reopened = App.openDocument(path)
        self.assertAlmostEqual(reopened.getObject("Body").Shape.Volume,
                               volume, places=4)
        from freecad.Oscar.kit.params import Params
        row = next(r for r in Params(reopened, "Parameters").table()
                   if r["name"] == "cham_s")
        self.assertEqual(row["value"], 1.5)


if __name__ == "__main__":
    unittest.main()
