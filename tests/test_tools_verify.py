"""The verification tools (``freecad.Oscar.tools_verify``): ``validate_model``, ``check_fit``,
``run_validation`` and the ``feature_tree_status`` delegation, on REAL FreeCAD documents under ``freecadcmd`` (the
dispatcher runs inline there).

Covered: the exact text of both tools, a failing validation, the Origin-feature and ``App::Part`` traps, the gate rules
(baseline / touched / Ref_* findings never fail the gate of a user's pre-existing problem), Project and Ledger folding,
Stop, argument errors, ``deep`` editability, and the registry facts of the two tools."""

import json
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache / downloads BEFORE importing oscar (HOME is NOT touched)

import FreeCAD as App  # noqa: E402
import Part  # noqa: E402
import verify_support as S  # noqa: E402

from freecad import Oscar as oscar  # noqa: E402
from freecad.Oscar import tools, tools_verify as TV  # noqa: E402
from freecad.Oscar.cad import dispatch, health, health_eval  # noqa: E402
from freecad.Oscar.cad.health_types import Finding, HealthReport  # noqa: E402
from freecad.Oscar.flow import Ledger  # noqa: E402
from freecad.Oscar.toolctx import ToolContext, use_context  # noqa: E402


class VerifyCase(unittest.TestCase):
    """A fresh FreeCAD document per call of ``self.new_doc``; everything is closed afterwards."""

    def setUp(self):
        health_eval.clear_cache()
        self._made = []
        self.addCleanup(self._close)

    def _close(self):
        for name in self._made:
            if name in App.listDocuments():
                App.closeDocument(name)
        health_eval.clear_cache()

    def new_doc(self, name="VT"):
        doc = App.newDocument(name)
        self._made.append(doc.Name)
        return doc

    def enclosure(self, **kw):
        doc = self.new_doc("Enc")
        self.objs = S.build_enclosure(doc, **kw)
        return doc

    def run_tool(self, name, ctx=None, **args):
        with use_context(ctx or ToolContext()):
            return tools.run_tool(name, args)

    def broken_cut(self, doc, name="UserCut"):
        """A Cut with a Base and no Tool: an error in STRICT mode (BOOLEAN_INPUT_MISSING + RECOMPUTE_ERROR)."""
        cut = doc.addObject("Part::Cut", name)
        cut.Base = doc.addObject("Part::Box", name + "Base")
        doc.recompute()
        return cut


# ---------------------------------------------------------------------------------------------- validate_model


class ValidateModelTest(VerifyCase):
    def test_a_sound_model_is_valid_and_prints_the_documented_blocks(self):
        doc = self.enclosure()
        text, image, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertIsNone(image)
        lines = text.split("\n")
        self.assertEqual(lines[0], f"VALIDATE doc '{doc.Name}' (deep=False)")
        self.assertTrue(lines[1].startswith(f"[health] doc '{doc.Name}': "), lines[1])
        self.assertIn("VALID", lines[1])
        self.assertIn("PARAMETERS (sheet 'Params', 6 rows, 0 bound to objects)", text)
        self.assertIn("wall_t", text)
        self.assertEqual(lines[-1], "RESULT: VALID")
        self.assertNotIn("EDITABILITY", text)

    def test_the_parameter_table_counts_bound_rows(self):
        doc = self.new_doc("Par")
        S.build_parametric(doc)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertIn("PARAMETERS (sheet 'Params', 4 rows, 4 bound to objects)", text)
        header = next(line for line in text.split("\n") if line.startswith("name"))
        self.assertEqual(header.split(), ["name", "value", "unit", "source", "bound"])
        self.assertRegex(text, r"slot\s+8\s+mm\s+assumption\s+1")

    def test_include_params_false_leaves_the_table_out(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name, include_params=False)
        self.assertFalse(is_error)
        self.assertNotIn("PARAMETERS", text)
        self.assertTrue(text.endswith("RESULT: VALID"))

    def test_a_document_without_a_parameter_sheet_says_so(self):
        doc = self.new_doc()
        doc.addObject("Part::Box", "Box")
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error)
        self.assertIn("PARAMETERS: no 'Params' or 'Parameters' spreadsheet in this document", text)

    def test_a_long_parameter_table_is_capped_at_40_rows(self):
        doc = self.new_doc()
        S.params(doc, [(f"param_{i:02d}", f"={i + 1} mm", "mm", "assumption") for i in range(45)])
        text, _, _ = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertIn("PARAMETERS (sheet 'Params', 45 rows, 0 bound to objects)", text)
        self.assertIn("param_39", text)
        self.assertNotIn("param_40 ", text)
        self.assertIn("(+5 more)", text)

    def test_an_unknown_document_is_a_model_readable_error(self):
        self.new_doc("Known")
        text, _, is_error = self.run_tool("validate_model", doc_name="Nope")
        self.assertTrue(is_error)
        self.assertIn("Document 'Nope' is not open", text)
        self.assertIn("Known", text)

    def test_a_failing_model_is_invalid_with_the_findings_and_is_an_error(self):
        doc = self.enclosure()
        # a shell that is two floating pieces, and a boolean with no tool
        doc.removeObject("Shell")
        S.feature(doc, "Shell", Part.makeCompound([S.box(0, 0, 0, 5, 5, 5), S.box(20, 0, 0, 5, 5, 5)]),
                  role="shell", stage="shell", part="Shell")
        self.broken_cut(doc)
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertRegex(text, r"RESULT: INVALID \(\d+ errors\)")
        self.assertIn("ERROR [FRAGMENTS] Shell", text)
        self.assertIn("UserCut", text)
        self.assertTrue(text.startswith(f"VALIDATE doc '{doc.Name}' (deep=False)"))

    def test_a_single_error_says_error_not_errors(self):
        doc = self.new_doc()
        S.feature(doc, "Shell", Part.makeCompound([S.box(0, 0, 0, 5, 5, 5), S.box(20, 0, 0, 5, 5, 5)]), role="shell")
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("RESULT: INVALID (1 error)", text)

    def test_origin_features_never_show_up_as_geometry(self):
        """The Origin of a Body / App::Part reports a 2e+100 bounding box and a garbage volume."""
        doc = self.new_doc()
        body = doc.addObject("PartDesign::Body", "Body")
        body.newObject("PartDesign::AdditiveBox", "AddBox")
        part = doc.addObject("App::Part", "Part")
        box = doc.addObject("Part::Box", "Cube")
        part.addObject(box)
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertNotIn("e+", text)
        self.assertNotIn("X_Axis", text)
        self.assertNotIn("XY_Plane", text)
        self.assertNotIn("Origin", text)
        self.assertIn("Cube", text)
        self.assertEqual(text.split("\n")[1].split(": ")[1].split(",")[1].strip(), "2 solids")
        self.assertFalse(is_error, text)

    def test_a_shape_inside_a_placed_part_is_recorded_in_the_global_frame(self):
        doc = self.new_doc()
        part = doc.addObject("App::Part", "Holder")
        cube = doc.addObject("Part::Box", "Cube")
        part.addObject(cube)
        part.Placement = App.Placement(App.Vector(0, 0, 50), App.Rotation())
        doc.recompute()
        project = S.FakeProject()
        self.run_tool("validate_model", ToolContext(project=project), doc_name=doc.Name)
        rows = {r["name"]: r for r in project.recorded[-1]["health"]["rows"]}
        self.assertEqual((rows["Cube"]["bbox"][2], rows["Cube"]["bbox"][5]), (50.0, 60.0))
        self.assertEqual(cube.Shape.BoundBox.ZMin, 0.0)       # the container frame (the trap)

    def test_the_stop_button_abandons_the_check(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("validate_model", ToolContext(should_stop=lambda: True), doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("could not be checked", text)
        self.assertIn("Stop", text)

    def test_it_works_without_any_bound_context(self):
        doc = self.enclosure()
        text, _, is_error = tools.run_tool("validate_model", {"doc_name": doc.Name})
        self.assertFalse(is_error, text)

    def test_arguments_are_coerced_from_strings_like_every_tool(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name, deep="false", include_params="false")
        self.assertFalse(is_error, text)
        self.assertIn("(deep=False)", text)
        self.assertNotIn("PARAMETERS", text)


class ObjectTypesTest(VerifyCase):
    """validate_model reads every object type: sketches (DoF, conflicts), PartDesign, meshes, expressions, spreadsheets."""

    def sketch(self, doc, name="Sketch"):
        import Sketcher

        sk = doc.addObject("Sketcher::SketchObject", name)
        sk.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(10, 0, 0)))
        sk.addGeometry(Part.LineSegment(App.Vector(10, 0, 0), App.Vector(10, 5, 0)))
        doc.recompute()
        return sk, Sketcher

    def test_an_under_constrained_sketch_shows_its_dof_as_info_and_is_still_valid(self):
        doc = self.new_doc()
        self.sketch(doc)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertRegex(text, r"INFO \[SKETCH_UNDERCONSTRAINED\] Sketch: .*DoF")
        self.assertTrue(text.endswith("RESULT: VALID"))

    def test_a_fully_constrained_sketch_has_no_dof_line(self):
        doc = self.new_doc()
        sk, Sketcher = self.sketch(doc)
        for c in (Sketcher.Constraint("Coincident", 0, 1, 1, 1), Sketcher.Constraint("Coincident", 0, 1, -1, 1),
                  Sketcher.Constraint("Horizontal", 0), Sketcher.Constraint("Vertical", 1),
                  Sketcher.Constraint("DistanceX", 0, 1, 0, 2, 10.0), Sketcher.Constraint("DistanceY", 1, 1, 1, 2, 5.0)):
            sk.addConstraint(c)
        doc.recompute()
        self.assertEqual(sk.solve(), 0)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("SKETCH_UNDERCONSTRAINED", text)

    def test_a_conflicting_sketch_is_an_error(self):
        doc = self.new_doc()
        sk, Sketcher = self.sketch(doc)
        sk.addConstraint(Sketcher.Constraint("Horizontal", 0))
        sk.addConstraint(Sketcher.Constraint("Vertical", 0))
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("ERROR [SKETCH_CONFLICT] Sketch", text)

    def test_a_partdesign_body_and_a_mesh_are_rows_not_noise(self):
        import Mesh

        doc = self.new_doc()
        body = doc.addObject("PartDesign::Body", "Body")
        body.newObject("PartDesign::AdditiveBox", "AddBox")
        mesh = doc.addObject("Mesh::Feature", "Imported")
        mesh.Mesh = Mesh.createBox(4, 4, 4)
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertRegex(text, r"Body\s+PartDesign::Body")
        self.assertRegex(text, r"Imported\s+Mesh::Feature")

    def test_an_expression_naming_a_missing_parameter_is_an_error(self):
        doc = self.new_doc()
        S.params(doc, [("wall_t", "=2 mm", "mm", "assumption")])
        box = doc.addObject("Part::Box", "Cube")
        box.setExpression("Length", "Params.wall_t")
        doc.recompute()
        box.setExpression("Width", "Params.no_such_row")
        doc.recompute()
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("ERROR [EXPRESSION_ERROR] Cube", text)
        self.assertRegex(text, r"PARAMETERS \(sheet 'Params', 1 rows, 1 bound to objects\)")

    def test_a_sheet_formula_error_that_leaves_the_dependents_valid_is_still_caught(self):
        """``=1 mm/0`` leaves the sheet and every object bound to it 'Valid' (verified): only the value shows it."""
        doc = self.new_doc()
        sheet = S.params(doc, [("ratio", "=1 mm/0", "mm", "assumption")])
        box = doc.addObject("Part::Box", "Cube")
        box.setExpression("Length", "Params.ratio")
        doc.recompute()
        self.assertNotIn("Invalid", box.State)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("EXPRESSION_ERROR", text)
        self.assertIsNotNone(sheet)

    def test_a_modified_unsaved_document_with_a_touched_object_is_recomputed_once_and_judged(self):
        doc = self.new_doc()
        box = doc.addObject("Part::Box", "Cube")
        doc.recompute()
        box.Length = 25                                   # touched, not recomputed
        self.assertIn("Touched", box.State)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("Touched", box.State)
        self.assertEqual(box.Shape.BoundBox.XLength, 25.0)


class GateRulesTest(VerifyCase):
    """Pre-existing problems of the user never fail a validation of THIS task's work."""

    def setUp(self):
        super().setUp()
        self.doc = self.enclosure()
        self.broken_cut(self.doc)
        self.baseline = {self.doc.Name: [list(k) for k in health.snapshot_via_dispatch(self.doc.Name).finding_keys]}

    def ctx(self, **state):
        return ToolContext(state={"baseline": self.baseline, **state})

    def test_without_a_baseline_every_error_counts(self):
        text, _, is_error = self.run_tool("validate_model", doc_name=self.doc.Name)
        self.assertTrue(is_error)
        self.assertIn("RESULT: INVALID", text)

    def test_a_pre_existing_error_on_an_untouched_object_is_shown_but_not_counted(self):
        text, _, is_error = self.run_tool("validate_model", self.ctx(), doc_name=self.doc.Name)
        self.assertFalse(is_error, text)
        self.assertRegex(text, r"RESULT: VALID \(\d+ pre-existing errors? not counted\)")
        self.assertIn("pre-existing (not caused by this task, not counted)", text)
        self.assertNotIn("ERROR [", text)           # shown as warnings: nothing invites the model to fix the user's object

    def test_the_same_error_counts_once_the_turn_touched_the_object(self):
        ctx = self.ctx(touched={self.doc.Name: {"UserCut"}})
        text, _, is_error = self.run_tool("validate_model", ctx, doc_name=self.doc.Name)
        self.assertTrue(is_error)
        self.assertIn("RESULT: INVALID", text)

    def test_a_new_error_counts_even_with_a_baseline(self):
        S.feature(self.doc, "Shell2", Part.makeCompound([S.box(0, 0, 0, 5, 5, 5), S.box(20, 0, 0, 5, 5, 5)]), role="shell")
        self.doc.recompute()
        text, _, is_error = self.run_tool("validate_model", self.ctx(), doc_name=self.doc.Name)
        self.assertTrue(is_error)
        self.assertIn("ERROR [FRAGMENTS] Shell2", text)
        self.assertIn("pre-existing", text)          # the user's cut is still listed, as a warning

    def test_a_document_missing_from_the_baseline_was_created_this_turn_so_everything_counts(self):
        ctx = ToolContext(state={"baseline": {"SomeOtherDoc": []}})
        _, _, is_error = self.run_tool("validate_model", ctx, doc_name=self.doc.Name)
        self.assertTrue(is_error)

    def test_split_findings_is_pure_and_keys_survive_a_json_round_trip(self):
        err = lambda code, obj: Finding("error", code, obj, "m")           # noqa: E731
        report = HealthReport(doc="D", ts=0.0, findings=[err("A", "x"), err("B", "y"), err("C", ""),
                                                          Finding("warning", "W", "x", "m")])
        baseline = {("A", "x"), ("C", "")}
        counted, pre = TV.split_findings(report, baseline, set())
        self.assertEqual([f.code for f in counted], ["B"])
        self.assertEqual([f.code for f in pre], ["A", "C"])
        counted, _ = TV.split_findings(report, baseline, {"x"})
        self.assertEqual([f.code for f in counted], ["A", "B"])
        counted, pre = TV.split_findings(report, None, set())
        self.assertEqual(([f.code for f in counted], pre), (["A", "B", "C"], []))
        stored = json.loads(json.dumps({"D": [list(k) for k in baseline]}))
        self.assertEqual(TV._baseline_keys(ToolContext(state={"baseline": stored}), "D"), baseline)
        self.assertIsNone(TV._baseline_keys(ToolContext(state={"baseline": stored}), "Other"))
        self.assertIsNone(TV._baseline_keys(ToolContext(), "D"))


class DeepEditabilityTest(VerifyCase):
    def test_deep_rebuilds_with_each_driver_parameter_and_restores_the_sheet(self):
        doc = self.new_doc("Deep")
        objs = S.build_parametric(doc, slot=8.0)
        before = {c: objs["sheet"].getContents(c) for c in ("B2", "B3", "B4", "B5")}
        volume = objs["body"].Shape.Volume
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name, deep=True)
        self.assertFalse(is_error, text)
        self.assertIn("(deep=True)", text)
        self.assertRegex(text, r"EDITABILITY \(4 parameters, \+-10%, [\d.]+ s\)")
        self.assertIn("slot +10% ok, -10% ok", text)
        self.assertIn("len +10% ok, -10% ok", text)
        self.assertTrue(text.endswith("RESULT: VALID"))
        self.assertEqual({c: objs["sheet"].getContents(c) for c in before}, before)
        self.assertAlmostEqual(objs["body"].Shape.Volume, volume, places=6)
        self.assertNotIn("Touched", objs["body"].State)

    def test_a_parameter_that_breaks_the_model_makes_it_invalid(self):
        doc = self.new_doc("Fragile")
        objs = S.build_parametric(doc, slot=9.5)
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name, deep=True)
        self.assertTrue(is_error)
        self.assertRegex(text, r"slot \+10% FAIL\(FRAGMENTS Body\)")
        self.assertIn("RESULT: INVALID", text)
        self.assertEqual(objs["sheet"].getContents("B5"), "=9.5 mm")       # restored even after the break
        self.assertEqual(len(objs["body"].Shape.Solids), 1)

    def test_run_validation_turns_an_editability_break_into_a_gate_error(self):
        doc = self.new_doc("Fragile2")
        S.build_parametric(doc, slot=9.5)
        result = TV.run_validation(doc.Name, deep=True)
        self.assertFalse(result.ok)
        codes = [e["code"] for e in result.gate_errors]
        self.assertIn("EDITABILITY", codes)
        edit = next(e for e in result.gate_errors if e["code"] == "EDITABILITY")
        self.assertEqual(edit["object"], "slot")
        self.assertIn("by +10% breaks the model", edit["message"])
        self.assertIn("editability", result.ran)
        self.assertTrue(result.editability["broken"])

    def test_deep_without_driver_parameters_says_why_and_stays_valid(self):
        doc = self.enclosure()           # the fixture's Params rows are bound to nothing
        text, _, is_error = self.run_tool("validate_model", doc_name=doc.Name, deep=True)
        self.assertFalse(is_error, text)
        self.assertIn("EDITABILITY not run: no bound numeric parameter to edit", text)


# ---------------------------------------------------------------------------------------------- check_fit


class ValidationRecordTest(VerifyCase):
    """F-3: the verdict record the agent's turn-outcome counter reads — ``run_tool`` moves the stash the
    handler leaves in ``ctx.state["extra"]`` into ``ctx.outcome.extra["validation"]`` (the real wiring the
    agent-loop suite pins on the fake pipeline)."""

    def test_validate_model_leaves_the_record_in_the_outcome_extra(self):
        doc = self.enclosure()
        ctx = ToolContext()
        text, _image, is_error = self.run_tool("validate_model", ctx=ctx, doc_name=doc.Name)
        self.assertFalse(is_error, text)
        record = ctx.outcome.extra.get("validation")
        self.assertIsInstance(record, dict)
        self.assertTrue(record["ok"])
        self.assertEqual(record["doc"], doc.Name)
        self.assertIn("RESULT: VALID", record["text"])
        self.assertNotIn("health", record)          # trimmed: no whole-document blob rides the outcome

    def test_check_fit_leaves_the_record_in_the_outcome_extra(self):
        doc = self.enclosure()
        ctx = ToolContext()
        text, _image, is_error = self.run_tool("check_fit", ctx=ctx, doc_name=doc.Name)
        self.assertFalse(is_error, text)
        record = ctx.outcome.extra.get("validation")
        self.assertIsInstance(record, dict)
        self.assertTrue(record["ok"])
        self.assertEqual(record["doc"], doc.Name)
        self.assertTrue(record["fit_ran"])
        self.assertEqual(record["fail_rows"], [])


class CheckFitTest(VerifyCase):
    def test_a_correct_enclosure_prints_one_line_per_row_and_the_count_line(self):
        doc = self.enclosure()
        text, image, is_error = self.run_tool("check_fit", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertIsNone(image)
        lines = text.split("\n")
        self.assertEqual(lines[0], f"CHECK_FIT doc '{doc.Name}' (lift_mm=0.5)")
        self.assertEqual(lines[1], "PASS interference.shell_lid  Shell vs Lid: common_volume_mm3 = 0.0 (<= 0.05)")
        self.assertEqual(lines[4], "PASS clearance.pcb_to_wall_min  Shell vs PCB: min_wall_distance_mm = 2.0 (>= 1.95)")
        self.assertTrue(lines[-2].startswith("WARN reference.status  reference is nominal board data"))
        self.assertEqual(lines[-1], "FIT: 6 PASS, 1 WARN, 0 FAIL, 0 SKIP")

    def test_a_fail_row_makes_the_result_an_error_with_the_fix_it_hint(self):
        doc = self.enclosure(overlap=True)
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("FAIL interference.shell_lid  Shell vs Lid: common_volume_mm3 = 40.0 (<= 0.05) - ", text)
        self.assertIn("FIT: 5 PASS, 1 WARN, 1 FAIL, 0 SKIP", text)
        self.assertIn("FAIL rows (interference.shell_lid) are defects", text)

    def test_every_documented_failure_mode_is_reported_as_its_own_row(self):
        for kw, rid in ((dict(overlap=True), "interference.shell_lid"), (dict(wide_pcb=True), "clearance.pcb_to_wall_min"),
                        (dict(ref_poke=True), "interference.reference_shell")):
            with self.subTest(rid=rid):
                doc = self.enclosure(**kw)
                text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name)
                self.assertTrue(is_error)
                self.assertRegex(text, rf"FAIL {rid.replace('.', r'[.]')}\b")
                App.closeDocument(doc.Name)

    def test_checks_selects_rows_by_id_or_family(self):
        doc = self.enclosure()
        text, _, _ = self.run_tool("check_fit", doc_name=doc.Name, checks=["interference.shell_lid"])
        self.assertEqual(text.split("\n")[1:], ["PASS interference.shell_lid  Shell vs Lid: common_volume_mm3 = 0.0 "
                                                 "(<= 0.05)", "FIT: 1 PASS, 0 WARN, 0 FAIL, 0 SKIP"])
        text, _, _ = self.run_tool("check_fit", doc_name=doc.Name, checks=["clearance"])
        self.assertIn("clearance.pcb_to_wall_min", text)
        self.assertIn("clearance.lid_to_tallest", text)
        self.assertNotIn("interference", text)

    def test_unknown_check_ids_are_all_listed_with_the_valid_ones(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name, checks=["nope", "interference.shell_lid", "x"])
        self.assertTrue(is_error)
        self.assertIn("'nope' is not a check id", text)
        self.assertIn("'x' is not a check id", text)
        self.assertIn("use one of: interference.shell_lid", text)

    def test_argument_problems_are_reported_together_before_any_document_work(self):
        text, _, is_error = self.run_tool("check_fit", doc_name="NoSuchDocument", parts=["only_one"],
                                          checks=["nope"])
        self.assertTrue(is_error)
        self.assertNotIn("is not open", text)         # the arguments are judged first
        self.assertIn("needs at least two object names", text)
        self.assertIn("'nope' is not a check id", text)
        text, _, is_error = self.run_tool("check_fit", doc_name="NoSuchDocument", lift_mm=9, spec=[1])
        self.assertTrue(is_error)                     # the registry already judges bounds and shapes
        self.assertIn("lift_mm", text)
        self.assertIn("spec", text)
        self.assertNotIn("is not open", text)

    def test_too_many_parts_are_refused(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name, parts=[f"P{i}" for i in range(11)])
        self.assertTrue(is_error)
        self.assertIn("at most 10", text)

    def test_unresolvable_parts_are_all_named(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name, parts=["Ghost", "Params", "Shell"])
        self.assertTrue(is_error)
        self.assertIn("'Ghost' is not an object of document", text)
        self.assertIn("'Params' is not solid geometry", text)

    def test_explicit_parts_and_reference_and_lift(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name, parts=["Shell", "Lid"], reference="Ref_TEST",
                                          lift_mm=1.0)
        self.assertFalse(is_error, text)
        self.assertIn("(lift_mm=1)", text)
        self.assertRegex(text, r"PASS retention.lid_lift  Shell vs Lid: lifted_common_volume_mm3 = [\d.]+ \(> 0\)")

    def test_an_unknown_document_lists_the_open_ones(self):
        self.new_doc("Open1")
        text, _, is_error = self.run_tool("check_fit", doc_name="Gone")
        self.assertTrue(is_error)
        self.assertIn("Document 'Gone' is not open", text)

    def test_the_stop_button_abandons_the_checks(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("check_fit", ToolContext(should_stop=lambda: True), doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("did not run", text)

    def test_the_assembled_pose_trap_with_a_lifted_lid(self):
        doc = self.enclosure(lid_lift=15.0, overlap=True)
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("FAIL interference.shell_lid", text)
        doc2 = self.enclosure(lid_lift=15.0)
        text, _, is_error = self.run_tool("check_fit", doc_name=doc2.Name)
        self.assertFalse(is_error, text)

    def test_the_reference_status_row_reads_the_ledger_then_the_project(self):
        doc = self.enclosure()
        ledger = S.FakeLedger(reference_status="step-imported")
        text, _, _ = self.run_tool("check_fit", ToolContext(ledger=ledger), doc_name=doc.Name)
        self.assertIn("PASS reference.status  reference_status=step-imported", text)
        project = S.FakeProject(reference_status="catalog-nominal")
        text, _, _ = self.run_tool("check_fit", ToolContext(project=project), doc_name=doc.Name)
        self.assertIn("WARN reference.status", text)

    def test_the_project_spec_adds_the_kit_rows_and_decides_retention(self):
        doc = self.enclosure(hooks=False)
        project = S.FakeProject(spec={"board": "rpi4b", "lid": {"style": "snap_fit"}})
        fake = [{"id": "containment.ports", "kind": "containment", "a": "Shell", "b": "usb_c", "metric": "margin_mm",
                 "value": 0.4, "limit": ">= 0", "status": "PASS", "detail": ""}]
        from freecad.Oscar.kit import checks as kit_checks

        with mock.patch.object(kit_checks, "fit_rows", return_value=fake):
            text, _, is_error = self.run_tool("check_fit", ToolContext(project=project), doc_name=doc.Name)
        self.assertTrue(is_error)                                         # the barb-less lid does not retain
        self.assertIn("PASS containment.ports  Shell vs usb_c: margin_mm = 0.4 (>= 0)", text)
        self.assertIn("FAIL retention.lid_lift", text)

    def test_a_spec_argument_overrides_the_project_spec(self):
        doc = self.enclosure(hooks=False)
        project = S.FakeProject(spec={"board": "rpi4b", "lid": {"style": "snap_fit"}})
        text, _, is_error = self.run_tool("check_fit", ToolContext(project=project), doc_name=doc.Name,
                                          spec={"board": "rpi4b", "lid": {"style": "screw"}})
        self.assertFalse(is_error, text)
        self.assertIn("SKIP retention.lid_lift  lid style 'screw' has no snap hooks", text)

    def test_origin_features_and_part_containers_do_not_confuse_the_checks(self):
        doc = self.enclosure()
        doc.addObject("PartDesign::Body", "Body")
        doc.recompute()
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("e+", text)
        text, _, is_error = self.run_tool("check_fit", doc_name=doc.Name, parts=["Origin", "Shell"])
        self.assertTrue(is_error)
        self.assertIn("is not solid geometry", text)


# ---------------------------------------------------------------------------------------------- run_validation


class RunValidationTest(VerifyCase):
    def test_the_result_has_every_documented_field(self):
        from support.fakes import FakeValidation
        import dataclasses

        fake_fields = {f.name for f in dataclasses.fields(FakeValidation)}
        mine = {f.name for f in dataclasses.fields(TV.ValidationResult)}
        self.assertLessEqual(fake_fields, mine)
        self.assertEqual(mine - fake_fields, {"editability", "reopen"})

    def test_a_sound_document_validates(self):
        doc = self.new_doc()
        S.build_parametric(doc)
        result = TV.run_validation(doc.Name)
        self.assertIsInstance(result, TV.ValidationResult)
        self.assertTrue(result.ok)
        self.assertEqual(result.doc, doc.Name)
        self.assertEqual((result.gate_errors, result.fail_rows, result.fit_rows, result.fit_ran), ([], [], [], False))
        self.assertEqual(result.ran, ["health"])
        # step_collision left the not_validated ledger on the 003 lineage (its catalog entry
        # remains, but run_validation no longer lists it for this model kind)
        self.assertEqual(result.not_validated, ["fit.interference", "fit.clearance", "fit.ports", "fit.retention",
                                                "dfm", "editability", "reference.deviation", "recon.deviation", "rebuild",
                                                "physical"])
        self.assertTrue(result.health["valid"])
        self.assertEqual(result.health["doc"], doc.Name)
        self.assertTrue(result.text.startswith("[health] doc "))
        json.dumps(result.to_dict(), default=str)

    def test_none_resolves_to_the_document_of_the_last_geometry_step_not_the_active_one(self):
        good = self.new_doc("Good")
        S.build_parametric(good)
        bad = self.new_doc("Bad")                       # the newest document is the ACTIVE one
        self.broken_cut(bad)
        self.assertEqual(App.ActiveDocument.Name, bad.Name)
        result = TV.run_validation(None, ctx=ToolContext(state={"last_doc": good.Name}))
        self.assertEqual(result.doc, good.Name)
        self.assertTrue(result.ok)
        by_default = TV.run_validation(None)
        self.assertEqual(by_default.doc, bad.Name)
        self.assertFalse(by_default.ok)

    def test_a_last_doc_that_was_closed_falls_back_to_the_active_document(self):
        doc = self.new_doc("Active")
        S.build_parametric(doc)
        result = TV.run_validation(None, ctx=ToolContext(state={"last_doc": "ClosedLongAgo"}))
        self.assertEqual(result.doc, doc.Name)

    def test_nothing_to_judge_is_none_never_a_clean_result(self):
        self.assertIsNone(TV.run_validation("NoSuchDocument"))
        doc = self.new_doc()
        S.build_parametric(doc)
        self.assertIsNone(TV.run_validation(doc.Name, ctx=ToolContext(should_stop=lambda: True)))

    def test_new_and_touched_errors_fail_the_gate_pre_existing_ones_do_not(self):
        doc = self.enclosure()
        self.broken_cut(doc)
        baseline = {doc.Name: [list(k) for k in health.snapshot_via_dispatch(doc.Name).finding_keys]}
        ok = TV.run_validation(doc.Name, ctx=ToolContext(state={"baseline": baseline}), fit=False)
        self.assertTrue(ok.ok)
        self.assertEqual(ok.gate_errors, [])
        self.assertTrue(any(f["object"] == "UserCut" and f["severity"] == "error" for f in ok.health["findings"]))
        touched = TV.run_validation(doc.Name, ctx=ToolContext(state={"baseline": baseline,
                                                                    "touched": {doc.Name: {"UserCut"}}}), fit=False)
        self.assertFalse(touched.ok)
        self.assertTrue(all(e["object"] == "UserCut" for e in touched.gate_errors))
        self.assertIn("not counted", ok.text)

    def test_an_invalid_vendor_solid_in_the_reference_part_never_fails_the_gate(self):
        doc = self.enclosure()
        bowtie = Part.Face(Part.makePolygon([App.Vector(0, 0, 0), App.Vector(4, 4, 0), App.Vector(4, 0, 0),
                                              App.Vector(0, 4, 0), App.Vector(0, 0, 0)]))
        bad = S.feature(doc, "VendorBad", bowtie.extrude(App.Vector(0, 0, 3)))
        self.objs["ref"].addObject(bad)
        doc.recompute()
        self.assertFalse(bad.Shape.isValid())
        result = TV.run_validation(doc.Name, fit=False)
        self.assertTrue(result.ok, result.gate_errors)
        warned = [f for f in result.health["findings"] if f["object"] == "VendorBad"]
        self.assertTrue(warned and all(f["severity"] == "warning" for f in warned))

    def test_fit_defaults_to_the_intent_or_an_existing_spec(self):
        doc = self.enclosure()
        none = TV.run_validation(doc.Name, ctx=ToolContext(intent="generic_part"))
        self.assertFalse(none.fit_ran)
        self.assertEqual(none.fit_rows, [])
        enc = TV.run_validation(doc.Name, ctx=ToolContext(intent="enclosure"))
        self.assertTrue(enc.fit_ran)
        self.assertEqual(len(enc.fit_rows), 7)
        self.assertEqual(enc.fail_rows, [])
        self.assertTrue(enc.ok)
        self.assertEqual(enc.ran, ["health", "fit.interference", "fit.clearance", "fit.retention"])
        self.assertIn("FIT: ", enc.text)
        spec = TV.run_validation(doc.Name, ctx=ToolContext(project=S.FakeProject(spec={"board": "rpi4b"})))
        self.assertTrue(spec.fit_ran)
        forced_off = TV.run_validation(doc.Name, ctx=ToolContext(intent="enclosure"), fit=False)
        self.assertFalse(forced_off.fit_ran)
        forced_on = TV.run_validation(doc.Name, fit=True)
        self.assertTrue(forced_on.fit_ran)

    def test_a_failing_fit_row_fails_the_result(self):
        doc = self.enclosure(overlap=True)
        result = TV.run_validation(doc.Name, ctx=ToolContext(intent="enclosure"))
        self.assertFalse(result.ok)
        self.assertEqual(result.gate_errors, [])
        self.assertEqual([r["id"] for r in result.fail_rows], ["interference.shell_lid"])
        self.assertIn("FAIL interference.shell_lid", result.text)

    def test_the_spec_adds_dfm_rows_and_the_kit_seam_rows(self):
        from freecad.Oscar.kit import spec as kit_spec

        doc = self.enclosure()
        project = S.FakeProject(spec=kit_spec.default_spec().to_dict())
        result = TV.run_validation(doc.Name, ctx=ToolContext(project=project, intent="enclosure"))
        self.assertTrue(result.dfm)
        self.assertEqual(result.dfm[0]["id"], "dfm.min_wall")
        self.assertIn("dfm", result.ran)
        self.assertIn("DFM: ", result.text)
        self.assertNotIn("dfm", result.not_validated)

    def test_the_result_is_persisted_through_the_project(self):
        doc = self.enclosure()
        project = S.FakeProject(last_geometry_step=7)
        result = TV.run_validation(doc.Name, ctx=ToolContext(project=project, intent="enclosure"))
        record = project.recorded[-1]
        self.assertEqual((record["doc"], record["after_step"]), (doc.Name, 7))
        self.assertEqual(result.after_step, 7)
        self.assertEqual(record["ran"], result.ran)
        self.assertEqual(len(record["fit_rows"]), 7)
        self.assertNotIn("text", record)

    def test_a_project_that_raises_never_breaks_the_validation(self):
        doc = self.enclosure()
        project = S.FakeProject()
        project.record_validation = mock.Mock(side_effect=OSError("disk full"))
        result = TV.run_validation(doc.Name, ctx=ToolContext(project=project))
        self.assertTrue(result.ok)

    def test_it_runs_from_any_thread(self):
        doc = self.enclosure()
        out = {}

        def work():
            out["result"] = TV.run_validation(doc.Name, ctx=ToolContext(intent="enclosure"))

        # a QApplication left behind by another test would queue the call for a GUI thread that never drains: the
        # console behaviour (inline dispatch, no GUI thread) is what this test is about
        with mock.patch.object(dispatch, "_run_inline", return_value=True):
            t = threading.Thread(target=work)
            t.start()
            t.join(60)
        self.assertIn("result", out, "run_validation did not finish on the helper thread")
        self.assertTrue(out["result"].ok)

    def test_the_bound_context_is_restored_after_the_call(self):
        doc = self.enclosure()
        outer = ToolContext(turn_id="outer")
        with use_context(outer):
            TV.run_validation(doc.Name, ctx=ToolContext(turn_id="inner"))
            self.assertIs(tools.current_context(), outer)


# ---------------------------------------------------------------------------------------------- persistence and ledger


class PartialRecordTest(VerifyCase):
    """``_persist`` hands the Project only what ran: the Project merges partial records (``project_validation``)."""

    def test_the_project_receives_a_partial_record_without_the_redundant_fields(self):
        doc = self.enclosure()
        project = S.FakeProject(last_geometry_step=5)
        self.run_tool("validate_model", ToolContext(project=project), doc_name=doc.Name)
        record = project.recorded[-1]
        self.assertEqual(sorted(record), ["after_step", "doc", "editability", "gate_errors", "health", "ran"])
        self.assertEqual((record["doc"], record["after_step"], record["ran"]), (doc.Name, 5, ["health"]))
        self.run_tool("check_fit", ToolContext(project=project), doc_name=doc.Name)
        fit = project.recorded[-1]
        self.assertEqual(sorted(fit), ["after_step", "doc", "fit_rows", "ran"])
        self.assertEqual(fit["ran"], ["fit.interference", "fit.clearance", "fit.retention"])

    def test_a_project_without_the_method_or_that_raises_is_tolerated(self):
        doc = self.enclosure()
        for project in (object(), mock.Mock(record_validation=mock.Mock(side_effect=ValueError("x")))):
            text, _, is_error = self.run_tool("validate_model", ToolContext(project=project), doc_name=doc.Name)
            self.assertFalse(is_error, text)

    def test_fit_entry_follows_the_build_summary_split(self):
        cases = {("interference", "interference.shell_lid"): "fit.interference",
                 ("clearance", "clearance.lid_to_tallest"): "fit.clearance",
                 ("retention", "retention.lid_lift"): "fit.retention",
                 ("alignment", "hooks.engagement"): "fit.retention",
                 ("alignment", "alignment.standoffs"): "fit.ports",
                 ("containment", "containment.ports"): "fit.ports",
                 ("recon_deviation", "scan_to_model.max"): "recon.deviation",
                 ("coverage", "reference.status"): ""}
        from freecad.Oscar import project_validation

        for (kind, rid), entry in cases.items():
            row = {"kind": kind, "id": rid}
            self.assertEqual(TV.fit_entry(row), entry, rid)
            self.assertEqual(project_validation.group_of(row) or "", entry, rid)

    def test_the_catalog_is_the_projects(self):
        from freecad.Oscar import project_validation

        self.assertEqual(TV._catalog(), project_validation.CATALOG)


class ProjectAndLedgerTest(VerifyCase):
    def test_validate_model_then_check_fit_leave_one_merged_validation_record(self):
        from support.fakes import temp_project

        doc = self.enclosure()
        project = temp_project()
        ctx = ToolContext(project=project)
        self.run_tool("validate_model", ctx, doc_name=doc.Name)
        record = project.read_validation()
        self.assertEqual((record["ran"], record["ok"], record["doc"]), (["health"], True, doc.Name))
        self.assertEqual(record["fit_rows"], [])
        self.run_tool("check_fit", ctx, doc_name=doc.Name)
        record = project.read_validation()
        self.assertEqual(record["ran"], ["health", "fit.interference", "fit.clearance", "fit.retention"])
        self.assertEqual(len(record["fit_rows"]), 7)
        self.assertTrue(record["ok"])
        self.assertTrue(record["health"]["valid"])
        self.assertEqual({r["status"] for r in record["fit_rows"]}, {"PASS", "WARN"})

    def test_a_later_failing_check_fit_flips_the_merged_record(self):
        from support.fakes import temp_project

        doc = self.enclosure(overlap=True)
        project = temp_project()
        ctx = ToolContext(project=project)
        self.run_tool("validate_model", ctx, doc_name=doc.Name)
        self.run_tool("check_fit", ctx, doc_name=doc.Name)
        record = project.read_validation()
        self.assertFalse(record["ok"])
        self.assertEqual([r["id"] for r in record["fit_rows"] if r["status"] == "FAIL"], ["interference.shell_lid"])

    def test_a_failing_validate_model_reopens_the_ledger_with_a_fix_step(self):
        doc = self.enclosure()
        self.broken_cut(doc)
        ledger = Ledger.from_request("Design a snap-fit enclosure for a Raspberry Pi 4", intent="enclosure")
        before = [s.id for s in ledger.steps]
        text, _, is_error = self.run_tool("validate_model", ToolContext(ledger=ledger, intent="enclosure"),
                                          doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertFalse(ledger.health_ok)
        self.assertTrue(ledger.open_problems)
        self.assertEqual([s.id for s in ledger.steps if s.id.startswith("F")], ["F1"])
        self.assertEqual(len(ledger.steps), len(before) + 1)

    def test_a_passing_validate_model_does_not_stand_in_for_the_fit_checks(self):
        doc = self.enclosure()
        fake = S.FakeLedger()
        self.run_tool("validate_model", ToolContext(ledger=fake, intent="enclosure"), doc_name=doc.Name)
        self.assertEqual(fake.applied, [])                  # the intent owes fit checks: the finish validation decides
        self.run_tool("validate_model", ToolContext(ledger=fake, intent="generic_part"), doc_name=doc.Name)
        self.assertEqual(len(fake.applied), 1)              # a COMPLETE validation for this turn: folded in
        self.assertTrue(fake.applied[0].ok)
        self.assertEqual(fake.applied[0].after_step, 3)

    def test_a_project_spec_also_means_fit_checks_are_owed(self):
        doc = self.enclosure()
        fake = S.FakeLedger()
        ctx = ToolContext(ledger=fake, project=S.FakeProject(spec={"board": "rpi4b"}), intent="generic_part")
        self.run_tool("validate_model", ctx, doc_name=doc.Name)
        self.assertEqual(fake.applied, [])

    def test_a_ledger_that_raises_never_breaks_the_tool(self):
        doc = self.enclosure()
        fake = S.FakeLedger()
        fake.apply_validation = mock.Mock(side_effect=RuntimeError("boom"))
        text, _, is_error = self.run_tool("validate_model", ToolContext(ledger=fake, intent="generic_part"),
                                          doc_name=doc.Name)
        self.assertFalse(is_error, text)

    def test_the_ledger_after_a_failure_then_a_fix_closes_the_fix_step(self):
        doc = self.enclosure()
        cut = self.broken_cut(doc)
        ledger = Ledger.from_request("Design a snap-fit enclosure for a Raspberry Pi 4", intent="enclosure")
        ctx = ToolContext(ledger=ledger, intent="generic_part")
        self.run_tool("validate_model", ctx, doc_name=doc.Name)
        self.assertTrue(any(s.id == "F1" and s.status != "done" for s in ledger.steps))
        doc.removeObject(cut.Name)
        doc.removeObject("UserCutBase")
        doc.recompute()
        _, _, is_error = self.run_tool("validate_model", ctx, doc_name=doc.Name)
        self.assertFalse(is_error)
        self.assertTrue(ledger.health_ok)
        self.assertTrue(any(s.id == "F1" and s.status == "done" for s in ledger.steps))


# ---------------------------------------------------------------------------------------------- delegation and registry


class FeatureTreeStatusTest(VerifyCase):
    def test_it_delegates_to_validate_model(self):
        doc = self.enclosure()
        text, _, is_error = self.run_tool("feature_tree_status", doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertTrue(text.startswith(f"VALIDATE doc '{doc.Name}' (deep=False)"))
        self.assertIn("PARAMETERS (sheet 'Params'", text)
        self.assertTrue(text.endswith("RESULT: VALID"))

    def test_it_reports_a_broken_feature_tree_as_an_error(self):
        doc = self.new_doc()
        self.broken_cut(doc)
        text, _, is_error = self.run_tool("feature_tree_status", doc_name=doc.Name)
        self.assertTrue(is_error)
        self.assertIn("RESULT: INVALID", text)

    def test_the_tool_name_and_schema_are_unchanged(self):
        entry = tools.tool_meta("feature_tree_status")
        self.assertEqual(entry.parameters["required"], ["doc_name"])
        self.assertEqual(list(entry.parameters["properties"]), ["doc_name"])
        self.assertEqual((entry.category, entry.mutating, entry.geometry), ("verify", False, False))
        self.assertIn("validate_model", entry.description)


class RegistryFactsTest(unittest.TestCase):
    def test_validate_model_follows_the_contract_schema(self):
        entry = tools.tool_meta("validate_model")
        self.assertEqual((entry.category, entry.mutating, entry.geometry), ("verify", False, False))
        self.assertEqual(entry.phases, ("BUILD", "VERIFY", "DELIVER"))
        props = entry.parameters["properties"]
        self.assertEqual(list(props), ["doc_name", "deep", "include_params"])
        self.assertEqual(entry.parameters["required"], ["doc_name"])
        self.assertIs(props["deep"]["default"], False)
        self.assertIs(props["include_params"]["default"], True)
        self.assertIn("VALID or INVALID", entry.description)
        self.assertIn("+-10%", entry.description)

    def test_check_fit_follows_the_contract_schema(self):
        entry = tools.tool_meta("check_fit")
        self.assertEqual((entry.category, entry.mutating, entry.geometry), ("verify", False, False))
        self.assertEqual(list(entry.parameters["properties"]),
                         ["doc_name", "parts", "reference", "checks", "spec", "lift_mm"])
        self.assertEqual(entry.parameters["required"], ["doc_name"])
        lift = entry.parameters["properties"]["lift_mm"]
        self.assertEqual((lift["default"], lift["minimum"], lift["maximum"]), (0.5, 0.05, 5))
        self.assertEqual(entry.parameters["properties"]["parts"]["items"], {"type": "string"})
        self.assertIn("A FAIL is a real defect to fix", entry.description)

    def test_the_schemas_use_no_oneof_anyof_or_ref(self):
        for name in ("validate_model", "check_fit"):
            text = json.dumps(tools.tool_meta(name).parameters)
            for banned in ("oneOf", "anyOf", "$ref", "allOf"):
                self.assertNotIn(banned, text, name)

    def test_the_titles_come_from_the_arguments(self):
        self.assertEqual(tools.derive_title("validate_model", {"deep": True}), "Validate model (deep)")
        self.assertEqual(tools.derive_title("validate_model", {}), "Validate model")
        self.assertEqual(tools.derive_title("check_fit", {}), "Check fit")

    def test_both_tools_are_offered_in_the_verify_phase_and_to_lite_models(self):
        verify = {s.name for s in tools.specs(phases=["VERIFY"])}
        self.assertLessEqual({"validate_model", "check_fit", "feature_tree_status"}, verify)
        self.assertNotIn("validate_model", {s.name for s in tools.specs(phases=["PLAN"])})
        self.assertLessEqual({"validate_model", "check_fit"}, {s.name for s in tools.specs(lite=True)})

    def test_a_non_mutating_verification_writes_no_step_record(self):
        project = S.FakeProject()
        project.on_tool_result = mock.Mock()
        doc = App.newDocument("NoStep")
        try:
            S.build_enclosure(doc)
            with use_context(ToolContext(project=project)):
                tools.run_tool("validate_model", {"doc_name": doc.Name})
        finally:
            App.closeDocument(doc.Name)
        project.on_tool_result.assert_not_called()


class LeftoverCutterGateTest(VerifyCase):
    """Issue 003 Area 5: THIS TURN'S visible, unconsumed helper cutters beside a distinct final solid
    are a gate error. False positives are pinned: the user's own primitives, consumed construction
    objects, hidden cutters and primitive-only models are never leftovers."""

    def final_solid(self, doc, name="FinalSolid"):
        import Part

        obj = doc.addObject("Part::Feature", name)
        obj.Shape = Part.makeBox(30.0, 20.0, 10.0)
        obj.Visibility = True
        doc.recompute()
        return obj

    def cutter(self, doc, name="LooseCutter", visible=True):
        obj = doc.addObject("Part::Cylinder", name)
        obj.Radius, obj.Height = 3.0, 12.0
        obj.Visibility = visible
        doc.recompute()
        return obj

    def touched_ctx(self, doc, *names):
        return ToolContext(state={"touched": {doc.Name: set(names)}})

    def test_a_visible_unconsumed_cutter_beside_a_final_solid_fails_validation(self):
        doc = self.new_doc("Cutter1")
        base = self.final_solid(doc, "Deliverable")
        used = self.cutter(doc, "UsedCutter")
        cut = doc.addObject("Part::Cut", "AppliedCut")      # boolean intent: one cutter was used ...
        cut.Base, cut.Tool = base, used
        base.Visibility = False
        doc.recompute()
        self.cutter(doc)                                     # ... and this one was left behind
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc, "Deliverable", "UsedCutter", "AppliedCut", "LooseCutter"),
            doc_name=doc.Name)
        self.assertTrue(is_error, text)
        error_line = next(line for line in text.splitlines() if line.startswith("ERROR LEFTOVER_CUTTERS"))
        self.assertIn("LooseCutter", error_line)
        self.assertNotIn("UsedCutter", error_line)

    def test_the_users_own_primitive_from_before_the_turn_is_never_a_leftover(self):
        doc = self.new_doc("Cutter2")
        self.final_solid(doc)
        self.cutter(doc, "UserBox")            # same shape, but NOT created this turn
        text, _img, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)

    def test_a_cutter_consumed_by_a_boolean_is_construction_not_a_leftover(self):
        doc = self.new_doc("Cutter3")
        base = self.final_solid(doc, "Deliverable")
        tool = self.cutter(doc, "ConsumedCutter")
        cut = doc.addObject("Part::Cut", "FinalCut")
        cut.Base, cut.Tool = base, tool
        base.Visibility = False
        doc.recompute()
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc, "Deliverable", "ConsumedCutter", "FinalCut"),
            doc_name=doc.Name)
        self.assertFalse(is_error, text)

    def test_a_primitive_only_model_is_the_deliverable_not_a_leftover(self):
        doc = self.new_doc("Cutter4")
        one = self.cutter(doc, "TheModel")
        two = self.cutter(doc, "AlsoTheModel")
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc, one.Name, two.Name), doc_name=doc.Name)
        self.assertFalse(is_error, text)

    def test_a_hidden_cutter_is_tolerated(self):
        doc = self.new_doc("Cutter5")
        self.final_solid(doc)
        self.cutter(doc, visible=False)
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.touched_ctx(doc, "FinalSolid", "LooseCutter"),
                                             doc_name=doc.Name)
        self.assertFalse(is_error, text)

    def test_a_sibling_primitive_apart_from_the_final_solid_is_a_deliverable(self):
        import Part

        doc = self.new_doc("Cutter6")
        self.final_solid(doc)
        sibling = doc.addObject("Part::Cylinder", "SiblingPart")
        sibling.Radius, sibling.Height = 5.0, 15.0
        sibling.Placement.Base = App.Vector(200.0, 0.0, 0.0)      # sits apart, does not overlap
        sibling.Visibility = True
        doc.recompute()
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.touched_ctx(doc, "FinalSolid", "SiblingPart"),
                                             doc_name=doc.Name)
        self.assertFalse(is_error, text)


class ParamsUnboundGateTest(VerifyCase):
    """M1 F4 (RC5): a deliverable parameter sheet whose parameters bind NOTHING is decoration, not
    a parametric model — validation fails when the document holds non-reference geometry but zero
    expression bindings. Bound sheets, sheet-only and geometry-only documents never trip it."""

    def sheet(self, doc, rows=(("plate_len", 60.0), ("plate_wid", 40.0)), name="Parameters"):
        obj = doc.addObject("Spreadsheet::Sheet", name)
        for i, (alias, value) in enumerate(rows, start=1):
            obj.set(f"A{i}", alias)
            obj.set(f"B{i}", repr(float(value)))
            obj.setAlias(f"B{i}", alias)
        doc.recompute()
        return obj

    def solid(self, doc, name="Deliverable"):
        import Part

        obj = doc.addObject("Part::Feature", name)
        obj.Shape = Part.makeBox(30.0, 20.0, 10.0)
        obj.Visibility = True
        doc.recompute()
        return obj

    def touched_ctx(self, doc, *names, request="Reconstruct the imported scan as an editable parametric model"):
        return ToolContext(state={"touched": {doc.Name: set(names)}, "request": request},
                           request=request)

    def test_an_unbound_sheet_beside_geometry_fails_validation(self):
        doc = self.new_doc("Unbound1")
        self.sheet(doc)
        self.solid(doc)
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.touched_ctx(doc, "Parameters", "Deliverable"),
                                             doc_name=doc.Name)
        self.assertTrue(is_error, text)
        error_line = next(line for line in text.splitlines() if line.startswith("ERROR PARAMS_UNBOUND"))
        self.assertIn("Parameters", error_line)
        self.assertIn("2 parameter", error_line)

    def test_a_bound_sheet_does_not_trip_the_gate(self):
        doc = self.new_doc("Unbound2")
        self.sheet(doc)
        box = doc.addObject("Part::Box", "Bound")
        box.setExpression("Length", "Parameters.plate_len")
        box.setExpression("Width", "Parameters.plate_wid")
        doc.recompute()
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.touched_ctx(doc, "Parameters", "Bound"),
                                             doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("PARAMS_UNBOUND", text)

    def test_a_partially_bound_sheet_reports_the_unbound_dimension(self):
        doc = self.new_doc("UnboundPartial")
        self.sheet(doc, rows=(("plate_len", 60.0), ("plate_wid", 40.0)))
        box = doc.addObject("Part::Box", "Bound")
        box.setExpression("Length", "Parameters.plate_len")
        doc.recompute()
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc, "Parameters", "Bound"), doc_name=doc.Name)
        self.assertTrue(is_error, text)
        error_line = next(line for line in text.splitlines() if line.startswith("ERROR PARAMS_UNBOUND"))
        self.assertIn("plate_wid", error_line)

    def test_a_sheet_without_geometry_or_geometry_without_a_sheet_is_fine(self):
        doc = self.new_doc("Unbound3")
        self.sheet(doc)
        text, _img, is_error = self.run_tool("validate_model", doc_name=doc.Name)
        self.assertFalse(is_error, text)                       # reference-only / sheet-only doc
        doc2 = self.new_doc("Unbound4")
        self.solid(doc2)
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc2, "Deliverable"), doc_name=doc2.Name)
        self.assertFalse(is_error, text)                       # no sheet at all

    def test_ordinary_build_does_not_require_every_reference_sheet_row_to_drive_geometry(self):
        doc = self.new_doc("UnboundOrdinary")
        self.sheet(doc)
        self.solid(doc)
        request = "Build a box for reference and keep the dimensions in a note"
        text, _img, is_error = self.run_tool(
            "validate_model", ctx=self.touched_ctx(doc, "Parameters", "Deliverable", request=request),
            doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("PARAMS_UNBOUND", text)


class NonParametricDeliverableGateTest(VerifyCase):
    """M1 F5 (RC4, the 16:54 session): a RECONSTRUCTION turn whose touched deliverable is loose
    solids and booleans — no native sketches or PartDesign features, nothing bound — cannot
    validate as a parametric reconstruction. Ordinary boolean workflows (no reconstruction
    wording) and feature-built deliverables never trip it."""

    RECON = "Convert the imported STEP model into an editable parametric body"

    def loose_build(self, doc):
        base = doc.addObject("Part::Feature", "BaseSolid")
        base.Shape = Part.makeBox(60.0, 40.0, 5.0)
        cutter = doc.addObject("Part::Cylinder", "BigHoleCutter")
        cutter.Radius, cutter.Height = 5.0, 20.0
        cut = doc.addObject("Part::Cut", "Cut1")
        cut.Base, cut.Tool = base, cutter
        base.Visibility = False
        doc.recompute()
        return ["BaseSolid", "BigHoleCutter", "Cut1"]

    def ctx_for(self, doc, names, request):
        from types import SimpleNamespace

        return ToolContext(ledger=SimpleNamespace(request=request),
                           state={"touched": {doc.Name: set(names)}})

    def test_loose_solids_cannot_validate_as_a_reconstruction(self):
        doc = self.new_doc("Loose1")
        names = self.loose_build(doc)
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.ctx_for(doc, names, self.RECON),
                                             doc_name=doc.Name)
        self.assertTrue(is_error, text)
        error_line = next(line for line in text.splitlines()
                          if line.startswith("ERROR NON_PARAMETRIC_DELIVERABLE"))
        self.assertIn("Cut1", error_line)

    def test_the_same_build_without_reconstruction_wording_stays_a_legit_boolean_workflow(self):
        doc = self.new_doc("Loose2")
        names = self.loose_build(doc)
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.ctx_for(doc, names, "Make an L-bracket 60 mm tall"),
                                             doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("NON_PARAMETRIC_DELIVERABLE", text)

    def test_a_feature_built_deliverable_does_not_trip_it(self):
        doc = self.new_doc("Loose3")
        S.build_parametric(doc)
        names = [o.Name for o in doc.Objects
                 if o.TypeId.startswith("PartDesign::") or o.TypeId == "Spreadsheet::Sheet"]
        text, _img, is_error = self.run_tool("validate_model",
                                             ctx=self.ctx_for(doc, names, self.RECON),
                                             doc_name=doc.Name)
        self.assertFalse(is_error, text)
        self.assertNotIn("NON_PARAMETRIC_DELIVERABLE", text)


if __name__ == "__main__":
    unittest.main()


class ReopenProbeTest(unittest.TestCase):
    """D-2 / W2 (2026-12-05): the save/reopen evidence row is DEFAULT-ON — a real round trip;
    the explicit opt-out (OSCAR_VALIDATE_REOPEN=0) reports `skipped`, never a pass."""

    def setUp(self):
        import FreeCAD as App

        self.doc = App.newDocument("ReopenT")
        self.addCleanup(App.closeDocument, self.doc.Name)

    def test_the_opt_out_reports_skipped_and_never_gates(self):
        import verify_support as S

        S.build_parametric(self.doc)
        self.doc.recompute()
        with mock.patch.dict(os.environ, {"OSCAR_VALIDATE_REOPEN": "0"}):
            result = TV.run_validation(self.doc.Name, deep=True)
        self.assertFalse(result.reopen.get("checked"))
        self.assertTrue(result.reopen.get("skipped"))
        self.assertIn("opt-out", result.reopen["note"])
        self.assertIn("REOPEN:", result.text)
        self.assertNotIn("REOPEN", " ".join(result.gate_errors))

    def test_default_on_verifies_a_parametric_document_round_trip(self):
        import verify_support as S

        S.build_parametric(self.doc)
        self.doc.recompute()
        result = TV.run_validation(self.doc.Name, deep=True)
        self.assertTrue(result.reopen.get("checked"), result.reopen)
        self.assertTrue(result.reopen.get("ok"), result.reopen)
        self.assertIn("REOPEN: ok", result.text)


# ---------------------------------------------------------------------------------------------- P0-e honesty
# A verification probe that could not run is never a vacuous pass: the four probe-gated
# validations used to return [] when their scan failed (documented "Silent when the scan cannot
# run"), and the DFM advice rows vanished on a kit failure. Each must now be an explicit,
# model-visible error/line (brief 2026-12-04, work package P0-e).


class ProbeFailureHonestyTest(VerifyCase):
    def _ctx(self):
        return ToolContext(conversation_id="probe-chat", turn_id="probe-turn")

    def test_parametric_probe_failure_is_a_gate_error_not_a_pass(self):
        with mock.patch.object(TV, "_parametric_state", return_value=None):
            errors = TV._parametric_gate_errors(self._ctx(), "Doc", set())
        self.assertEqual([e["code"] for e in errors], ["PARAMETRIC_UNCHECKED"], errors)
        self.assertIn("could not be checked", errors[0]["message"])
        self.assertIn("validate_model again", errors[0]["message"])

    def test_params_unbound_probe_failure_is_a_gate_error_not_a_pass(self):
        ctx = ToolContext(state={"touched": {"Doc": {"Parameters"}}},
                          request="Reconstruct the imported scan as an editable parametric model")
        with mock.patch.object(TV, "_gui", return_value=(None, "simulated: GUI thread busy")):
            errors = TV._params_unbound_gate_errors(ctx, "Doc")
        self.assertEqual([e["code"] for e in errors], ["PARAMS_UNCHECKED"], errors)
        self.assertIn("GUI thread busy", errors[0]["message"])

    def test_non_parametric_probe_failure_is_a_gate_error_not_a_pass(self):
        import types

        ctx = ToolContext(state={"touched": {"Doc": {"Body"}}},
                          ledger=types.SimpleNamespace(request="reconstruct the scanned bracket"))
        with mock.patch.object(TV, "_gui", return_value=(None, "simulated: GUI thread busy")):
            errors = TV._non_parametric_gate_errors(ctx, "Doc")
        self.assertEqual([e["code"] for e in errors], ["NON_PARAMETRIC_UNCHECKED"], errors)

    def test_cutter_probe_failure_is_a_gate_error_not_a_pass(self):
        with mock.patch.object(TV, "_gui", return_value=(None, "simulated: GUI thread busy")):
            errors = TV._cutter_gate_errors(self._ctx(), "Doc")
        self.assertEqual([e["code"] for e in errors], ["CUTTERS_UNCHECKED"], errors)

    def test_a_failed_dfm_scan_returns_its_reason_not_silence(self):
        from freecad.Oscar.kit import checks as kit_checks

        with mock.patch.object(kit_checks, "dfm_rows", side_effect=RuntimeError("kit scan broke")):
            rows, error = TV._dfm({"board": "rpi4b"})
        self.assertEqual(rows, [])
        self.assertIn("kit scan broke", error)

    def test_a_failed_dfm_scan_is_stated_in_the_validation_text(self):
        from freecad.Oscar.kit import checks as kit_checks, spec as kit_spec

        doc = self.enclosure()
        project = S.FakeProject(spec=kit_spec.default_spec().to_dict())
        ctx = ToolContext(project=project, intent="enclosure")
        with mock.patch.object(kit_checks, "dfm_rows", side_effect=RuntimeError("kit scan broke")):
            result = TV.run_validation(doc.Name, ctx=ctx)
        self.assertIn("DFM checks did not run: ", result.text)
        self.assertIn("kit scan broke", result.text)
        self.assertNotIn("dfm", result.ran)
        self.assertIn("dfm", result.not_validated)
