"""Shared feature lifecycle tests (FreeCAD console runtime).

Workstream A: one identity from recognition through planning, construction and
validation — the typed state machine, the ledger's duplicate/transition
refusals, the pipeline derivation from a real reconstruction's own evidence,
and the end-to-end ``result['feature_states']`` on a verified plate."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Part  # noqa: E402
from FreeCAD import Vector as V  # noqa: E402

from freecad.Oscar.plan import builder, feature_state  # noqa: E402
from freecad.Oscar.recon import reconstruct  # noqa: E402


def _plate_plan():
    param = lambda value: {"value": value, "assumption": "feature state fixture"}
    return {
        "schema_version": 1, "id": "fs_plate", "part_class": "plate",
        "units": "mm", "target": "freecad",
        "frame": {"planes": {"bottom": {
            "origin": [0, 0, 0], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}}},
        "parameters": {"width": param(20), "height": param(15),
                       "thickness": param(4)},
        "features": [
            {"id": "outline", "op": "sketch", "plane": {"frame_plane": "bottom"},
             "profile": {"shape": "rectangle", "width": "width", "height": "height",
                         "center": [0, 0]}},
            {"id": "base", "op": "pad", "sketch": "outline", "length": "thickness"},
        ],
    }


class FeatureStateMachineTest(unittest.TestCase):
    def test_the_full_lifecycle_chain_is_valid(self):
        record = feature_state.FeatureRecord("f1", "hole", feature_state.DETECTED)
        record.transition(feature_state.PLANNED, "recognized hole enters the plan")
        record.transition(feature_state.CONSTRUCTED, "builder created the hole")
        record.transition(feature_state.VALIDATED, "deviation gates passed")
        self.assertEqual(record.state, feature_state.VALIDATED)
        self.assertEqual([step[0] for step in record.history],
                         [feature_state.DETECTED, feature_state.PLANNED,
                          feature_state.CONSTRUCTED, feature_state.VALIDATED])

    def test_invalid_transitions_are_rejected(self):
        record = feature_state.FeatureRecord("f1", "hole", feature_state.VALIDATED)
        with self.assertRaises(feature_state.InvalidTransition):
            record.transition(feature_state.PLANNED, "cannot silently re-plan a "
                              "validated feature")
        with self.assertRaises(feature_state.InvalidTransition):
            record.transition(feature_state.DETECTED, "validation does not un-recognize")

    def test_a_refusal_is_terminal(self):
        record = feature_state.FeatureRecord("f1", "freeform", feature_state.UNSUPPORTED)
        with self.assertRaises(feature_state.InvalidTransition):
            record.transition(feature_state.PLANNED, "no automatic route exists")

    def test_re_entering_the_current_state_is_not_a_transition(self):
        record = feature_state.FeatureRecord("f1", "hole", feature_state.PLANNED)
        with self.assertRaises(feature_state.InvalidTransition):
            record.transition(feature_state.PLANNED, "no-op")

    def test_unknown_states_are_refused_at_construction(self):
        with self.assertRaises(ValueError):
            feature_state.FeatureRecord("f1", "hole", "HYPOTHETICAL")
        with self.assertRaises(ValueError):
            feature_state.FeatureRecord("", "hole")

    def test_recovery_transitions_follow_the_bounded_loop(self):
        record = feature_state.FeatureRecord("f1", "bevel", feature_state.PLANNED)
        record.transition(feature_state.FAILED, "the bevel op did not build")
        record.transition(feature_state.RECOVERY_PENDING, "bounded retry without it")
        record.transition(feature_state.ROLLED_BACK, "dropped from the rebuilt plan")
        record.transition(feature_state.PLANNED, "a later turn re-plans it")
        self.assertEqual(record.state, feature_state.PLANNED)
        self.assertEqual(len(record.history), 5)


class FeatureLedgerTest(unittest.TestCase):
    def test_duplicate_feature_ids_are_refused(self):
        ledger = feature_state.FeatureLedger()
        ledger.add(feature_state.FeatureRecord("hole_1", "hole"))
        with self.assertRaises(feature_state.DuplicateFeature):
            ledger.add(feature_state.FeatureRecord("hole_1", "hole"))

    def test_updates_preserve_identity(self):
        ledger = feature_state.FeatureLedger()
        record = ledger.add(feature_state.FeatureRecord("hole_1", "hole"))
        ledger.transition("hole_1", feature_state.PLANNED, "enters the plan")
        ledger.transition("hole_1", feature_state.CONSTRUCTED, "built")
        self.assertIs(ledger.get("hole_1"), record)      # same object, never re-created
        self.assertEqual(len(ledger), 1)

    def test_link_records_the_shared_identity(self):
        ledger = feature_state.FeatureLedger()
        ledger.add(feature_state.FeatureRecord("hole_000", "hole"))
        ledger.add(feature_state.FeatureRecord("hole_1", "hole",
                                               feature_state.PLANNED))
        ledger.link("hole_1", "hole_000")
        self.assertEqual(ledger.get("hole_1").source_id, "hole_000")
        self.assertIn("matched plan feature hole_1",
                      ledger.get("hole_000").history[-1][1])


class SurveyRecordsTest(unittest.TestCase):
    def test_survey_records_get_stable_ids_and_states(self):
        survey = {"regions": [
            {"type": "plane", "area_mm2": 2400.0, "rms_mm": 0.01},
            {"type": "cylinder", "radius": 4.0, "ambiguous": True},
        ], "holes": [{"center": [15, 10, 0], "radius": 4.0}],
            "ambiguous_cylinders": [{"axis": [0, 0, 1]}]}
        ledger = feature_state.survey_records(survey)
        self.assertEqual([r.feature_id for r in ledger],
                         ["reg_000", "reg_001", "hole_000", "amb_000"])
        self.assertEqual(ledger.get("reg_000").state, feature_state.DETECTED)
        self.assertEqual(ledger.get("reg_001").state, feature_state.AMBIGUOUS)
        self.assertEqual(ledger.get("hole_000").state, feature_state.DETECTED)
        self.assertEqual(ledger.get("reg_000").evidence["area_mm2"], 2400.0)

    def test_an_empty_survey_is_an_empty_ledger(self):
        self.assertEqual(len(feature_state.survey_records(None)), 0)
        self.assertEqual(len(feature_state.survey_records({})), 0)


class PipelineReportTest(unittest.TestCase):
    def test_recognition_and_planning_share_identity_where_provable(self):
        survey = {"holes": [{"center": [0, 0, 0], "radius": 4.0}]}
        plan = _plate_plan()
        plan["features"].append({"id": "hole_1", "op": "hole", "diameter": "hole_d",
                                 "plane": {"frame_plane": "bottom"},
                                 "position": {"x": 0.0, "y": 0.0}})
        plan["parameters"]["hole_d"] = {"value": 8.0}
        rows = feature_state.pipeline_report(
            survey=survey, plan=plan, meta={"route": "prismatic_extrusion"})
        hole = next(r for r in rows if r["feature_id"] == "hole_1")
        self.assertEqual(hole["state"], feature_state.PLANNED)
        self.assertEqual(hole["source_id"], "hole_000")
        self.assertEqual(hole["operation"], "feature.hole")

    def test_a_build_failure_transitions_the_failed_feature(self):
        plan = _plate_plan()
        build = {"success": False, "features": [
            {"id": "outline", "op": "sketch", "object": "Sketch"}],
            "feature_id": "base", "error": "pad failed"}
        rows = feature_state.pipeline_report(plan=plan, build=build)
        states = {r["feature_id"]: r["state"] for r in rows}
        self.assertEqual(states["outline"], feature_state.CONSTRUCTED)
        self.assertEqual(states["base"], feature_state.FAILED)
        failed = next(r for r in rows if r["feature_id"] == "base")
        self.assertIn("pad failed", failed["failure"])

    def test_a_dropped_dressing_is_rolled_back_not_lost(self):
        plan = _plate_plan()
        meta = {"dressings_dropped": {"features": ["cham_1"], "failed": "cham_1",
                                      "reason": "chamfer build failure"}}
        rows = feature_state.pipeline_report(plan=plan, meta=meta,
                                             outcome="verified_parametric")
        dropped = next(r for r in rows if r["feature_id"] == "cham_1")
        self.assertEqual(dropped["state"], feature_state.ROLLED_BACK)
        self.assertEqual(dropped["recovery"][0]["strategy"], "drop_op")
        self.assertIn("chamfer build failure", dropped["history"][1]["reason"])

    def test_a_refusal_marks_the_recognized_records_unsupported(self):
        survey = {"regions": [{"type": "plane", "area_mm2": 10.0}]}
        rows = feature_state.pipeline_report(survey=survey, plan=None,
                                             note="no automatic route is available")
        self.assertEqual(rows[0]["state"], feature_state.UNSUPPORTED)
        self.assertIn("no automatic route", rows[0]["history"][-1]["reason"])


class BuildLifecycleTest(unittest.TestCase):
    """A real native build: identity from the plan through construction and
    regeneration (the builder's idempotent re-apply)."""

    def _build(self, doc, plan):
        report = builder.apply_plan(doc, plan)
        self.assertTrue(report.get("success"), report.get("error"))
        return report

    def test_plan_features_build_validate_and_regenerate_with_identity(self):
        plan = _plate_plan()
        doc = App.newDocument("fs_build")
        self.addCleanup(App.closeDocument, doc.Name)
        first = self._build(doc, plan)
        rows = feature_state.pipeline_report(plan=plan, build=first,
                                             outcome="verified_parametric")
        self.assertEqual([r["state"] for r in rows],
                         [feature_state.VALIDATED] * 2)
        self.assertTrue(all(r["object_name"] for r in rows))

        second = self._build(doc, plan)          # idempotent re-apply = regeneration
        rows2 = feature_state.pipeline_report(plan=plan, build=second,
                                              outcome="verified_parametric")
        self.assertEqual([r["feature_id"] for r in rows2],
                         [r["feature_id"] for r in rows])   # identity preserved
        self.assertEqual([r["state"] for r in rows2],
                         [feature_state.VALIDATED] * 2)


class ReconstructionFeatureStatesTest(unittest.TestCase):
    """End-to-end: the reconstruction result carries the shared lifecycle."""

    def _run(self):
        shape = Part.makeBox(60, 40, 10)
        for x, y in ((15, 10), (45, 10), (15, 30), (45, 30)):
            shape = shape.cut(Part.makeCylinder(4, 30, V(x, y, -10)))
        import Mesh
        mesh = Mesh.Mesh(shape.tessellate(0.3))
        doc = App.newDocument("fs_recon")
        self.addCleanup(App.closeDocument, doc.Name)
        obj = doc.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = mesh
        return reconstruct.reconstruct(doc, obj.Mesh)

    def test_a_verified_plate_reports_validated_feature_states(self):
        result = self._run()
        self.assertEqual(result["outcome"], "verified_parametric")
        rows = result["feature_states"]
        self.assertIsInstance(rows, list)
        ids = [r["feature_id"] for r in rows]
        self.assertEqual(len(ids), len(set(ids)))          # no duplicate features
        plan_ids = {f["id"] for f in result["plan"]["features"]}
        holes = [r for r in rows if r["feature_id"] in plan_ids
                 and r["feature_type"] == "hole"]
        self.assertEqual(len(holes), 4)
        self.assertTrue(all(r["state"] == feature_state.VALIDATED for r in holes))
        self.assertEqual({r["source_id"] for r in holes},
                         {"hole_000", "hole_001", "hole_002", "hole_003"})
        survey_holes = [r for r in rows if r["feature_id"].startswith("hole_")
                        and r["feature_id"] not in plan_ids]
        self.assertEqual(len(survey_holes), 4)             # recognition rows keep their own ids
        self.assertTrue(all(r["state"] == feature_state.DETECTED for r in survey_holes))
        for row in rows:
            self.assertIn(row["state"], feature_state.STATES)
        plan_rows = [r for r in rows if r["feature_id"] in
                     {f["id"] for f in result["plan"]["features"]}]
        self.assertTrue(all(r["state"] == feature_state.VALIDATED
                            for r in plan_rows))


if __name__ == "__main__":
    unittest.main()
