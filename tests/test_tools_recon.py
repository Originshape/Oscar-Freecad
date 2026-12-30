"""Stage 12: the ``reconstruct_mesh`` tool — every mode through the real registry, on real
FreeCAD documents: analyse (read-only), repair (a COPY, original untouched, gated refusal),
solid (honest NON-PARAMETRIC classification) and parametric (native features + bound sheet +
deviation rows + RESULT CLASS). Registration pins included (tool #45).
"""

import math
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402
import Mesh  # noqa: E402
import Part  # noqa: E402

from freecad.Oscar import prompt, tools  # noqa: E402
from freecad.Oscar.flow import tool_category  # noqa: E402
from freecad.Oscar.toolctx import ToolContext, use_context  # noqa: E402
from freecad.Oscar.toolrun import LITE_TOOLS, tool_meta  # noqa: E402


def bracket_mesh():
    shape = Part.makeBox(60, 40, 10)
    for x, y in ((15, 10), (45, 10), (15, 30), (45, 30)):
        shape = shape.cut(Part.makeCylinder(3.3, 30, App.Vector(x, y, -10)))
    return Mesh.Mesh(shape.tessellate(0.3))


class ReconToolCase(unittest.TestCase):
    def setUp(self):
        self._made = []
        self.addCleanup(self._close)

    def _close(self):
        from freecad.Oscar.cad.health_eval import clear_cache

        for name in self._made:
            if name in App.listDocuments():
                App.closeDocument(name)
        clear_cache()

    def doc_with_mesh(self, name, mesh=None):
        doc = App.newDocument(name)
        self._made.append(doc.Name)
        obj = doc.addObject("Mesh::Feature", "Scan")
        obj.Mesh = mesh if mesh is not None else bracket_mesh()
        doc.recompute()
        return doc

    def run_tool(self, _ctx=None, **args):
        with use_context(_ctx or ToolContext()):
            return tools.run_tool("reconstruct_mesh", args)


class ReconToolModesTest(ReconToolCase):
    def test_registration_pins(self):
        self.assertIn("reconstruct_mesh", LITE_TOOLS)
        self.assertEqual(tool_category("reconstruct_mesh"), "build")
        self.assertIn("reconstruct_mesh", prompt.KNOWN_TOOLS)
        self.assertIsNotNone(tool_meta("reconstruct_mesh"))

    def test_analyse_changes_nothing_and_classifies_the_scan(self):
        doc = self.doc_with_mesh("RAnal")
        before = sorted(o.Name for o in doc.Objects)
        text, _img, is_error = self.run_tool(doc_name=doc.Name, mode="analyse")
        self.assertFalse(is_error, text)
        self.assertIn("closed=True", text)
        self.assertIn("class=prismatic", text)
        self.assertIn("SCAN QUALITY: READY", text)
        self.assertIn("RESULT CLASS: ANALYSIS ONLY", text)
        self.assertEqual(sorted(o.Name for o in doc.Objects), before)

    def test_repair_creates_a_copy_and_names_the_refused_operations(self):
        doc = self.doc_with_mesh("RRep")
        ctx = ToolContext(turn_id="turn-repair", call_id="call-repair",
                          request="Repair the imported scan")
        with mock.patch("freecad.Oscar.netguard.ask_user", return_value="safe_only"):
            text, _img, is_error = self.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertFalse(is_error, text)
        self.assertIsNotNone(doc.getObject("Scan_repaired"))
        self.assertEqual(int(doc.getObject("Scan").Mesh.CountFacets),
                         int(doc.getObject("Scan_repaired").Mesh.CountFacets))
        self.assertIn("gated operations not run without human approval", text)
        self.assertIn("RESULT CLASS: REPAIRED MESH", text)

    def test_llm_cannot_supply_repair_authorization(self):
        doc = self.doc_with_mesh("RNoLLMAuth")
        text, _img, is_error = self.run_tool(doc_name=doc.Name, mode="repair",
                                             authorize_repair=["fillupHoles"])
        self.assertTrue(is_error)
        self.assertIn("unknown parameter", text)
        self.assertIsNone(doc.getObject("Scan_repaired"))

    def test_explicit_human_approval_is_bound_to_this_mesh_request_and_call(self):
        doc = self.doc_with_mesh("RApproved")
        ctx = ToolContext(turn_id="turn-approved", call_id="call-approved",
                          request="Repair only this imported scan")
        with mock.patch("freecad.Oscar.netguard.ask_user", return_value="approve") as ask:
            text, _img, is_error = self.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertFalse(is_error, text)
        self.assertIsNotNone(doc.getObject("Scan_repaired"))
        self.assertIn("RESULT CLASS: REPAIRED MESH", text)
        args, kwargs = ask.call_args
        self.assertIn("Approve mesh repair operations", args[0])
        self.assertIn(ctx.request, kwargs["informative"])
        self.assertIn("Mesh digest:", kwargs["informative"])
        self.assertEqual(kwargs["default"], "cancel")

    def test_rejected_repair_never_executes(self):
        doc = self.doc_with_mesh("RRejected")
        ctx = ToolContext(turn_id="turn-rejected", call_id="call-rejected",
                          request="Repair this scan")
        with mock.patch("freecad.Oscar.netguard.ask_user", return_value="cancel"):
            text, _img, is_error = self.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertTrue(is_error, text)
        self.assertIn("user approval was not granted", text)
        self.assertIsNone(doc.getObject("Scan_repaired"))

    def test_repair_approval_uses_gui_dispatch_for_preflight_and_execution(self):
        from freecad.Oscar import tools_recon

        doc = self.doc_with_mesh("RDispatch")
        ctx = ToolContext(turn_id="turn-dispatch", call_id="call-dispatch",
                          request="Repair this scan")
        real_gui_call = tools_recon._gui_call
        dispatched = []

        def record_dispatch(fn, op, timeout=tools_recon._TIMEOUT_S, cooperative=False):
            dispatched.append(op)
            return real_gui_call(fn, op, timeout, cooperative)

        with mock.patch.object(tools_recon, "_gui_call", side_effect=record_dispatch), \
                mock.patch("freecad.Oscar.netguard.ask_user", return_value="approve"):
            text, _img, is_error = self.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertFalse(is_error, text)
        self.assertEqual(dispatched, ["reconstruct_mesh repair approval", "reconstruct_mesh"])
        self.assertIsNotNone(doc.getObject("Scan_repaired"))

    def test_repair_mode_runs_cooperatively_and_pauses_between_operation_trials(self):
        """P0-b: repair-mode document work dispatches with cooperative=True and hands
        meshops.repair the task's pause, so each independent operation trial yields the
        event loop back (and a Stop is honoured at the next trial boundary)."""
        from freecad.Oscar import tools_recon
        from freecad.Oscar.recon import meshops

        doc = self.doc_with_mesh("RCoopRepair")
        ctx = ToolContext(turn_id="turn-coop-repair", call_id="call-coop-repair",
                          request="Repair the imported scan")
        real_repair, real_recon_call = meshops.repair, tools_recon._reconstruction_gui_call
        pause_calls, coop_flags = [], []

        def spy_repair(mesh, authorized=(), pause=None):
            def counted_pause():
                pause_calls.append(1)
                if pause is not None:
                    pause()

            return real_repair(mesh, authorized=authorized, pause=counted_pause)

        def spy_recon_call(fn, op, timeout=tools_recon._TIMEOUT_S, cooperative=False):
            coop_flags.append(cooperative)
            return real_recon_call(fn, op, timeout, cooperative)

        with mock.patch("freecad.Oscar.recon.meshops.repair", side_effect=spy_repair), \
                mock.patch.object(tools_recon, "_reconstruction_gui_call",
                                  side_effect=spy_recon_call), \
                mock.patch("freecad.Oscar.netguard.ask_user", return_value="safe_only"):
            text, _img, is_error = self.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertFalse(is_error, text)
        self.assertIn(True, coop_flags, "repair document work must run in a cooperative task")
        self.assertGreaterEqual(len(pause_calls), len(meshops.SAFE_OPERATIONS),
                                "every repair trial must be offered a pause boundary")
        self.assertIsNotNone(doc.getObject("Scan_repaired"))

    def test_stale_and_reused_repair_approvals_are_rejected(self):
        from freecad.Oscar import tools_recon
        from freecad.Oscar.recon import provenance

        doc = self.doc_with_mesh("RStaleApproval")
        mesh_obj = doc.getObject("Scan")
        mesh = mesh_obj.Mesh
        request, turn_id, call_id = "repair this scan", "turn", "call"
        specs = tools_recon._repair_proposal(mesh)
        digest = provenance.mesh_digest(mesh)
        packed = tuple((op, tuple(sorted(spec.items()))) for op, spec in specs.items())
        approval = tools_recon._RepairApproval(
            doc_name=doc.Name, mesh_name=mesh_obj.Name, mesh_digest=digest,
            operations=tuple(specs), specs=packed,
            request_digest=tools_recon._request_digest(request), turn_id=turn_id,
            call_id=call_id,
            binding=tools_recon._repair_binding(digest, specs, request, turn_id, call_id))
        self.assertEqual(tools_recon._consume_repair_approval(
            approval, doc.Name, mesh_obj, request, turn_id, call_id), tuple(specs))
        with self.assertRaisesRegex(ValueError, "already used"):
            tools_recon._consume_repair_approval(
                approval, doc.Name, mesh_obj, request, turn_id, call_id)

        request_mismatch = tools_recon._RepairApproval(
            doc_name=doc.Name, mesh_name=mesh_obj.Name, mesh_digest=digest,
            operations=tuple(specs), specs=packed,
            request_digest=tools_recon._request_digest(request), turn_id=turn_id,
            call_id=call_id,
            binding=tools_recon._repair_binding(digest, specs, request, turn_id, call_id))
        with self.assertRaisesRegex(ValueError, "stale"):
            tools_recon._consume_repair_approval(
                request_mismatch, doc.Name, mesh_obj, "different repair request", turn_id, call_id)
        # A rejected mismatched attempt does not consume the still-valid approval.
        self.assertEqual(tools_recon._consume_repair_approval(
            request_mismatch, doc.Name, mesh_obj, request, turn_id, call_id), tuple(specs))

        specs = tools_recon._repair_proposal(mesh)
        digest = provenance.mesh_digest(mesh)
        stale = tools_recon._RepairApproval(
            doc_name=doc.Name, mesh_name=mesh_obj.Name, mesh_digest=digest,
            operations=tuple(specs),
            specs=tuple((op, tuple(sorted(spec.items()))) for op, spec in specs.items()),
            request_digest=tools_recon._request_digest(request), turn_id=turn_id,
            call_id=call_id,
            binding=tools_recon._repair_binding(digest, specs, request, turn_id, call_id))
        mesh_obj.Mesh = Mesh.Mesh(Part.makeBox(70, 40, 10).tessellate(0.3))
        with self.assertRaisesRegex(ValueError, "stale"):
            tools_recon._consume_repair_approval(
                stale, doc.Name, mesh_obj, request, turn_id, call_id)

    def test_solid_is_honestly_labelled_non_parametric(self):
        doc = self.doc_with_mesh("RSol")
        text, _img, is_error = self.run_tool(doc_name=doc.Name, mode="solid")
        self.assertFalse(is_error, text)
        solid = doc.getObject("Scan_solid")
        self.assertIsNotNone(solid)
        self.assertEqual(solid.TypeId, "Part::Feature")
        self.assertTrue(solid.Shape.isValid())
        self.assertIn("RESULT CLASS: NON-PARAMETRIC SOLID", text)

    def test_parametric_builds_native_features_with_deviation_and_result_class(self):
        doc = self.doc_with_mesh("RPar")
        text, _img, is_error = self.run_tool(doc_name=doc.Name)     # mode defaults to parametric
        self.assertFalse(is_error, text)
        self.assertEqual(len([o for o in doc.Objects if o.TypeId == "PartDesign::Hole"]), 4)
        sheets = [o for o in doc.Objects
                  if o.TypeId == "Spreadsheet::Sheet" and o.Name != "OscarParameterProbe"]
        self.assertEqual(len(sheets), 1)
        self.assertIn("scan_to_model.rms", text)
        self.assertIn("RESULT CLASS: PARAMETRIC CAD MODEL", text)
        body = next(o for o in doc.Objects if o.TypeId == "PartDesign::Body")
        expected = 60 * 40 * 10 - 4 * math.pi * 3.3 ** 2 * 10
        self.assertAlmostEqual(body.Shape.Volume, expected, delta=expected * 0.02)

    def test_errors_carry_the_reason(self):
        doc = self.doc_with_mesh("RErr")
        text, _img, is_error = self.run_tool(doc_name=doc.Name, object="NoSuch")
        self.assertTrue(is_error, text)
        self.assertIn("NoSuch", text)


class ScanQualityRenderTest(unittest.TestCase):
    """G5: the SCAN QUALITY block and the degraded-outcome LIMITATION wording (pure
    renderer tests — the detector itself is covered by tests/test_recon_quality.py)."""

    @staticmethod
    def _parametric(scan_quality=None, scan_degraded=None):
        meta = {"route": "prismatic_extrusion", "holes": 0}
        if scan_degraded:
            meta["scan_degraded"] = scan_degraded
        return {"mode": "parametric", "mesh": "Scan", "meta": meta, "supported": True,
                "build": {"success": True, "body": "Body", "spreadsheet": "Parameters",
                          "feature_count": 2, "parameter_count": 3},
                "classification": {"class": "prismatic"},
                "units": None, "deviation": [], "registration": None,
                "scan_quality": scan_quality}

    def test_a_degraded_parametric_result_states_the_cap_and_the_reasons(self):
        from freecad.Oscar.tools_recon import _render

        text = _render(self._parametric(
            scan_degraded=["1 doubled-surface region(s) (offsets [0.5] mm)"]))
        self.assertIn("LIMITATION: scan quality DEGRADED — the outcome is capped at "
                      "PARTIAL", text)
        self.assertIn("doubled-surface", text)

    def test_a_caution_scan_reports_its_notes_without_capping(self):
        from freecad.Oscar.tools_recon import _render

        sq = {"readiness": {"verdict": "caution", "reasons": [],
                            "notes": ["outer scan rim present (one-sided/open scan)"]}}
        text = _render(self._parametric(scan_quality=sq))
        self.assertIn("scan note: outer scan rim present", text)
        self.assertNotIn("capped at PARTIAL", text)

    def test_the_analysis_payload_carries_the_scan_quality_digest(self):
        from freecad.Oscar.tools_recon import _scan_quality_digest

        sq = {"readiness": {"verdict": "degraded", "reasons": ["r"], "notes": []},
              "completeness": {"boundary_loops": 1, "open_chains": 0,
                               "loops": [{"kind": "hole_opening", "detail": "",
                                          "n_edges": 16, "spanned_area_mm2": 113.0,
                                          "area_share": 0.09, "radius_mm": 6.0,
                                          "rim_alignment": 1.0,
                                          "through": {"other": 1, "depth_mm": 6.0}}]},
              "integrity": {"spikes": {"count": 0, "estimated": False, "examples": []},
                            "doubled_surfaces": []},
              "plausibility": {"bbox_diagonal_mm": 43.9}}
        digest = _scan_quality_digest(sq)
        self.assertEqual(digest["readiness"]["verdict"], "degraded")
        self.assertEqual(digest["loops"][0]["kind"], "hole_opening")
        self.assertEqual(digest["loops"][0]["through"]["depth_mm"], 6.0)
        self.assertIsNone(_scan_quality_digest(None))


class G6FillPolicyRenderTest(unittest.TestCase):
    """G6: the repair-mode surface of the loop-aware fill policy — SKIPPED authorization,
    MISSING REGIONS, and the measured-only deviation line."""

    @staticmethod
    def holed_sheet(n=21, drop_i=(9, 12)):
        """An open grid sheet with a 3×3-cell dropout (a 12-edge non-fillable loop)."""
        import numpy as np

        xs = np.linspace(0, 20, n)
        X, Y = np.meshgrid(xs, xs)
        pts = np.column_stack([X.ravel(), Y.ravel(), np.zeros(n * n)])
        dropped = {(i, j) for i in range(*drop_i) for j in range(*drop_i)}
        facs = []
        for i in range(n - 1):
            for j in range(n - 1):
                if (i, j) in dropped:
                    continue
                a, b, c, e = i * n + j, i * n + j + 1, (i + 1) * n + j, (i + 1) * n + j + 1
                facs += [(a, b, e), (a, e, c)]
        return Mesh.Mesh(([App.Vector(*p) for p in pts], facs))

    def test_repair_mode_reports_the_skip_and_the_missing_regions(self):
        case = ReconToolCase()
        case.setUp()
        self.addCleanup(case._close)
        doc = case.doc_with_mesh("G6Rep", mesh=self.holed_sheet())
        ctx = ToolContext(turn_id="turn-g6", call_id="call-g6", request="Repair the mesh")
        with mock.patch("freecad.Oscar.netguard.ask_user", return_value="approve"):
            text, _img, is_error = case.run_tool(_ctx=ctx, doc_name=doc.Name, mode="repair")
        self.assertFalse(is_error, text)
        self.assertIn("SKIPPED fillupHoles: G6 fill policy", text)
        self.assertIn("MISSING REGIONS: 1 unfilled opening(s)", text)
        self.assertIn("never auto-filled", text)
        self.assertEqual(int(doc.getObject("Scan").Mesh.CountFacets),
                         int(doc.getObject("Scan_repaired").Mesh.CountFacets),
                         "a skipped fill must not change a single facet")

    def test_parametric_render_states_the_measured_only_mask(self):
        from freecad.Oscar.tools_recon import _render

        text = _render({"mode": "parametric", "mesh": "Scan", "supported": True,
                        "meta": {"route": "prismatic_extrusion", "holes": 0},
                        "build": {"success": True, "body": "Body",
                                  "spreadsheet": "Parameters", "feature_count": 2,
                                  "parameter_count": 3},
                        "classification": {"class": "prismatic"},
                        "units": None, "deviation": [], "registration": None,
                        "measured_mask": {"scan_excluded": 4, "model_excluded": 0,
                                          "regions": 0, "note": ""}})
        self.assertIn("MEASURED-ONLY DEVIATION: 4 synthetic scan vertex/vertices", text)
        self.assertIn("measured regions only", text)


class ExactIouRenderTest(unittest.TestCase):
    """D-1: the opt-in exact IoU is evidence the operator can see — rendered when it was
    computed and when an opted-in run says why it could not compute; silent by default."""

    @staticmethod
    def _parametric(exact_iou):
        return {"mode": "parametric", "mesh": "Scan", "supported": True,
                "meta": {"route": "prismatic_extrusion", "holes": 0},
                "build": {"success": True, "body": "Body", "spreadsheet": "Parameters",
                          "feature_count": 2, "parameter_count": 3},
                "classification": {"class": "prismatic"},
                "units": None, "deviation": [], "registration": None,
                "exact_iou": exact_iou}

    def test_a_computed_iou_reaches_the_tool_text(self):
        from freecad.Oscar.tools_recon import _render

        text = _render(self._parametric({"kind": "exact_iou", "iou": 0.9938, "note": "",
                                         "elapsed_s": 6.2}))
        self.assertIn("EXACT IOU", text)
        self.assertIn("0.9938", text)
        self.assertIn("not used by the result class", text)

    def test_the_default_path_stays_silent(self):
        from freecad.Oscar.tools_recon import _render

        with mock.patch.dict(os.environ, {"OSCAR_RECON_IOU": ""}):
            text = _render(self._parametric({"kind": "exact_iou", "iou": None,
                                             "note": "not computed (opt-in: OSCAR_RECON_IOU=1)"}))
        self.assertNotIn("EXACT IOU", text)

    def test_an_opted_in_run_that_could_not_compute_says_why(self):
        from freecad.Oscar.tools_recon import _render

        note = "skipped: 34628 facets above the 20000 cap (boolean cost)"
        with mock.patch.dict(os.environ, {"OSCAR_RECON_IOU": "1"}):
            text = _render(self._parametric({"kind": "exact_iou", "iou": None, "note": note}))
        self.assertIn("EXACT IOU", text)
        self.assertIn(note, text)

    def test_an_opted_in_reconstruction_shows_its_iou_and_the_default_does_not(self):
        case = ReconToolCase()
        case.setUp()
        self.addCleanup(case._close)
        box = Mesh.Mesh(Part.makeBox(20, 10, 5).tessellate(0.3))
        with mock.patch.dict(os.environ, {"OSCAR_RECON_IOU": ""}):
            default, _img, is_error = case.run_tool(
                doc_name=case.doc_with_mesh("RIouDefault", mesh=box).Name)
        with mock.patch.dict(os.environ, {"OSCAR_RECON_IOU": "1"}):
            opted, _img, is_error_opted = case.run_tool(
                doc_name=case.doc_with_mesh("RIouOptedIn", mesh=box).Name)
        self.assertFalse(is_error, default)
        self.assertFalse(is_error_opted, opted)
        self.assertIn("RESULT CLASS: PARAMETRIC CAD MODEL", default)
        self.assertNotIn("EXACT IOU", default)
        self.assertIn("EXACT IOU", opted)


class PlanPreviewTest(ReconToolCase):
    """P2.3/P2.4: mode='plan' previews the FeaturePlan (validated, nothing
    built); plan_override builds the agent's amended plan through the same
    builder, honesty caps and deviation rows."""

    def test_plan_mode_previews_without_building(self):
        doc = self.doc_with_mesh("RPlan")
        before = sorted(o.Name for o in doc.Objects)
        text, _img, is_error = self.run_tool(doc_name=doc.Name, mode="plan")
        self.assertFalse(is_error, text)
        self.assertIn("RESULT CLASS: PLAN PREVIEW", text)
        self.assertIn("feature(s)", text)
        self.assertEqual(sorted(o.Name for o in doc.Objects), before,
                         "a preview creates nothing")
        self.assertNotIn("Body", [o.TypeId for o in doc.Objects])

    def test_plan_override_builds_the_amended_plan(self):
        import json

        doc = self.doc_with_mesh("ROver")
        text, _img, is_error = self.run_tool(doc_name=doc.Name, mode="plan")
        self.assertFalse(is_error, text)
        # amend: thicken the plate by editing the plan the preview returned —
        # fetch it through the engine (the render is text; the plan rides in
        # the analysis payload path, so rebuild it via reconstruct.preview)
        from freecad.Oscar.recon import reconstruct

        result = reconstruct.reconstruct(doc, doc.getObject("Scan").Mesh,
                                         warn_mm=0.5, preview=True)
        self.assertTrue(result["preview"])
        self.assertTrue(result["validation"]["ok"], result["validation"])
        plan = result["plan"]
        plan["parameters"]["plate_t"]["value"] = 12.0     # the amendment
        text, _img, is_error = self.run_tool(doc_name=doc.Name,
                                             plan_override=plan)
        self.assertFalse(is_error, text)
        self.assertIn("agent_amended_plan", text)
        body = next(o for o in doc.Objects if o.TypeId == "PartDesign::Body")
        bb = body.Shape.BoundBox
        self.assertAlmostEqual(bb.ZLength, 12.0, delta=0.05,
                               msg="the amended thickness drives the build")
        sheet = doc.getObject("Parameters")
        self.assertAlmostEqual(float(sheet.get("plate_t")), 12.0, delta=1e-6)

    def test_the_survey_cache_reuses_the_recognition(self):
        from freecad.Oscar.recon import reconstruct

        doc = self.doc_with_mesh("RCache")
        mesh = doc.getObject("Scan").Mesh
        r1 = reconstruct.reconstruct(doc, mesh, warn_mm=0.5)
        self.assertTrue(r1["build"]["success"], r1["build"])
        key = next(k for k in reconstruct._SURVEY_CACHE
                   if k[1:] and r1["survey"] is reconstruct._SURVEY_CACHE[k]["survey"])
        r2 = reconstruct.reconstruct(doc, mesh, warn_mm=0.5)
        self.assertTrue(r2["build"]["success"], r2["build"])
        self.assertIs(r2["survey"], reconstruct._SURVEY_CACHE[key]["survey"],
                      "the second call reuses the cached survey")


if __name__ == "__main__":
    unittest.main()


class UnitsAskGateTest(ReconToolCase):
    """§16 units ask wired into reconstruct_mesh: a gate-ambiguous mesh with a live card surface
    asks once through the ask_user seam, the answer becomes the durable OscarSourceUnit, and the
    same execution continues (no second run)."""

    def test_a_gate_ambiguous_mesh_asks_through_the_card_and_applies_the_answer(self):
        from test_recon_units import box_mesh

        from freecad.Oscar import tools_ask

        doc = self.doc_with_mesh("UnitsAskT", box_mesh(50.8, 25.4, 12.7))
        cards = []

        def fake_ask(**card):
            cards.append(card)
            index = next(i for i, o in enumerate(card["options"]) if o["label"].startswith("inch"))
            return {"answer": "inch", "index": index}

        surface_keep = tools_ask.surface
        tools_ask.surface = lambda request: None          # the panel is mounted
        try:
            with mock.patch.object(tools_ask, "ask_user", side_effect=fake_ask):
                text, _img, is_error = self.run_tool(
                    ToolContext(conversation_id="chat-1", turn_id="turn-1"),
                    doc_name=doc.Name, mode="parametric")
        finally:
            tools_ask.surface = surface_keep
        self.assertFalse(is_error, text)
        self.assertEqual(len(cards), 1, "exactly one card, no re-ask")
        self.assertTrue(any(o.get("likeliest") for o in cards[0]["options"]), cards[0])
        self.assertEqual(doc.getObject("Scan").OscarSourceUnit, "inch")

    def test_headless_stays_silent_and_honest(self):
        from test_recon_units import box_mesh

        from freecad.Oscar import tools_ask

        doc = self.doc_with_mesh("UnitsAskHeadless", box_mesh(50.8, 25.4, 12.7))
        surface_keep = tools_ask.surface
        tools_ask.surface = None                          # no panel: no card may appear
        try:
            with mock.patch.object(tools_ask, "ask_user",
                                   side_effect=AssertionError("no surface, no ask")):
                text, _img, is_error = self.run_tool(ToolContext(), doc_name=doc.Name,
                                                     mode="parametric")
        finally:
            tools_ask.surface = surface_keep
        self.assertFalse(is_error, text)
        self.assertNotIn("OscarSourceUnit", doc.getObject("Scan").PropertiesList)


class InterpretationAskGateTest(ReconToolCase):
    """§16 ambiguous-interpretation ask wired into reconstruct_mesh: the classification probe
    feeds the card, the user's accepted alternative steers THIS run (prefer_class), and headless
    never asks. The probe seam is faked here; its real classification path is covered by
    test_recon_classify."""

    AMBIGUOUS_ROTATIONAL = {"class": "rotational", "confidence": 0.45,
                            "alternatives": ["prismatic_extrusion"]}

    def test_accepting_the_alternative_steer_prefer_class_into_reconstruct(self):
        from test_recon_units import box_mesh

        from freecad.Oscar import tools_ask, tools_recon
        from freecad.Oscar.recon import reconstruct as _recon

        doc = self.doc_with_mesh("InterpAskT", box_mesh(50.0, 25.0, 12.0))   # mm grid: no units card
        cards = []

        def fake_ask(**card):
            cards.append(card)
            index = next(i for i, o in enumerate(card["options"]) if o["label"].startswith("Accept"))
            return {"answer": "Accept the alternative", "index": index}

        seen = {}

        def recording_reconstruct(*args, **kwargs):
            seen["prefer_class"] = kwargs.get("prefer_class")
            seen.setdefault("handoffs", []).append({
                "preview": kwargs.get("preview"),
                "plan_override": kwargs.get("plan_override"),
                "prepared": kwargs.get("prepared"),
            })
            return _real_reconstruct(*args, **kwargs)

        _real_reconstruct = _recon.reconstruct
        surface_keep = tools_ask.surface
        tools_ask.surface = lambda request: None
        try:
            with mock.patch.object(tools_ask, "ask_user", side_effect=fake_ask), \
                    mock.patch.object(tools_recon, "_classification_probe",
                                      return_value=dict(self.AMBIGUOUS_ROTATIONAL)), \
                    mock.patch.object(_recon, "reconstruct", side_effect=recording_reconstruct):
                text, _img, is_error = self.run_tool(
                    ToolContext(conversation_id="chat-1", turn_id="turn-1"),
                    doc_name=doc.Name, mode="parametric")
        finally:
            tools_ask.surface = surface_keep
        self.assertFalse(is_error, text)
        self.assertEqual(len(cards), 1, "exactly one card")
        self.assertTrue(any(o.get("likeliest") for o in cards[0]["options"]), cards[0])
        self.assertEqual(seen.get("prefer_class"), "prismatic")   # the accepted alternative
        final_calls = [call for call in seen["handoffs"] if not call["preview"]]
        self.assertEqual(len(final_calls), 1)
        self.assertIsInstance(final_calls[0]["prepared"], dict,
                              "the clarified worker analysis is what the document pass builds from")
        self.assertIsNone(final_calls[0]["plan_override"],
                          "the ENGINE plan is not an agent amendment: its metadata and correction "
                          "round stay intact (it must not travel as plan_override)")

    def test_headless_probes_nothing(self):
        from test_recon_units import box_mesh

        from freecad.Oscar import tools_ask, tools_recon

        doc = self.doc_with_mesh("InterpAskHeadless", box_mesh(50.8, 25.4, 12.7))
        surface_keep = tools_ask.surface
        tools_ask.surface = None
        try:
            with mock.patch.object(tools_recon, "_classification_probe",
                                   side_effect=AssertionError("no surface, no probe")):
                text, _img, is_error = self.run_tool(ToolContext(), doc_name=doc.Name,
                                                     mode="parametric")
        finally:
            tools_ask.surface = surface_keep
        self.assertFalse(is_error, text)


class RealAskTransportTest(ReconToolCase):
    """The reconstruction questions through the REAL answer transport: tools_ask.ask_user ->
    askuser.REGISTRY -> the panel's surface -> REGISTRY.submit_answer -> the structured answer ->
    askwire. The gate tests above stub ``ask_user`` to return a dict; the real tool returns a text
    block whose last line is ``structured answer: {json}``, and a reader that accepts only the dict
    dropped every real answer (the units question was asked, answered, and then ignored)."""

    AMBIGUOUS_ROTATIONAL = InterpretationAskGateTest.AMBIGUOUS_ROTATIONAL

    def _answering_surface(self, pick):
        """A stand-in for the panel's ask surface: it answers like a user would, through the registry."""
        from freecad.Oscar import askuser

        def surface(request):
            answer = pick(request.payload)
            timer = threading.Timer(
                0.05, lambda: askuser.REGISTRY.submit_answer(
                    request.id, answer, conversation_id=request.conversation_id,
                    run_id=request.run_id))
            timer.daemon = True
            timer.start()
        return surface

    def _run_with_surface(self, surface, doc):
        from freecad.Oscar import tools_ask

        surface_keep = tools_ask.surface
        tools_ask.surface = surface
        try:
            with mock.patch.object(tools_ask, "ask_user", wraps=tools_ask.ask_user) as asked:
                text, _img, is_error = self.run_tool(
                    ToolContext(conversation_id="chat-1", turn_id="turn-1"),
                    doc_name=doc.Name, mode="parametric")
        finally:
            tools_ask.surface = surface_keep
        return text, is_error, asked

    @staticmethod
    def _body_box(doc):
        body = next(o for o in doc.Objects if o.TypeId == "PartDesign::Body")
        return body.Shape.BoundBox

    def test_a_units_option_answered_in_the_panel_reaches_the_model(self):
        from test_recon_units import box_mesh

        doc = self.doc_with_mesh("RealTransportUnits", box_mesh(50.8, 25.4, 12.7))

        def pick(question):
            index = next(i for i, o in enumerate(question["options"]) if o["label"].startswith("inch"))
            return {"answer": question["options"][index]["label"], "index": index}

        text, is_error, asked = self._run_with_surface(self._answering_surface(pick), doc)
        self.assertFalse(is_error, text)
        self.assertEqual(asked.call_count, 1, "one card, no re-ask")
        self.assertEqual(doc.getObject("Scan").OscarSourceUnit, "inch")
        self.assertAlmostEqual(self._body_box(doc).XLength, 50.8 * 25.4, delta=2.0)   # built in mm from inch

    def test_a_typed_unit_alias_answered_in_the_panel_reaches_the_model(self):
        from test_recon_units import box_mesh

        doc = self.doc_with_mesh("RealTransportAlias", box_mesh(50.8, 25.4, 12.7))
        typed = {"answer": "inches", "index": -1, "value": "inches"}
        text, is_error, asked = self._run_with_surface(self._answering_surface(lambda _q: typed), doc)
        self.assertFalse(is_error, text)
        self.assertEqual(asked.call_count, 1)
        self.assertEqual(doc.getObject("Scan").OscarSourceUnit, "inch")
        self.assertAlmostEqual(self._body_box(doc).XLength, 50.8 * 25.4, delta=2.0)

    def test_an_interpretation_answered_in_the_panel_steers_the_same_run(self):
        from test_recon_units import box_mesh

        from freecad.Oscar import tools_recon
        from freecad.Oscar.recon import reconstruct as _recon

        doc = self.doc_with_mesh("RealTransportInterp", box_mesh(50.0, 25.0, 12.0))   # mm grid: no units card
        seen = {}

        def pick(question):
            index = next(i for i, o in enumerate(question["options"]) if o["label"].startswith("Accept"))
            return {"answer": question["options"][index]["label"], "index": index}

        real = _recon.reconstruct

        def recording(*args, **kwargs):
            seen["prefer_class"] = kwargs.get("prefer_class")
            return real(*args, **kwargs)

        with mock.patch.object(tools_recon, "_classification_probe",
                               return_value=dict(self.AMBIGUOUS_ROTATIONAL)),                 mock.patch.object(_recon, "reconstruct", side_effect=recording):
            text, is_error, asked = self._run_with_surface(self._answering_surface(pick), doc)
        self.assertFalse(is_error, text)
        self.assertEqual(asked.call_count, 1)
        self.assertEqual(seen.get("prefer_class"), "prismatic")   # the accepted alternative steers THIS run


from freecad.Oscar import tools_recon  # noqa: E402  (the clarification wiring under test)


def _bore_plate(x=30.0, length=60.0):
    """A plate with one Ø8 blind bore 6 mm deep from the top face (a different mesh from
    ``bracket_mesh`` and from the other plates of the suite)."""
    return Part.makeBox(length, 40, 10).cut(Part.makeCylinder(4.0, 6.0, App.Vector(x, 20, 4)))


class DesignDecisionTransportTest(ReconToolCase):
    """Phase 7: a DESIGN decision of the reconstruction through the REAL answer transport
    (``tools_ask.ask_user`` -> ``askuser.REGISTRY`` -> the panel's surface -> ``REGISTRY.submit_answer``
    -> ``uncertainty.resolve`` -> the plan -> the built model), then what 11.5 and 11.6 promise across
    tool calls: a run whose call ends with its question unanswered is suspended and the next call of
    the same chat on the same mesh resumes it without a second analysis, a cancelled run is never
    suspended, and a confirmed answer of a mesh is reused by a later run on the same mesh only.

    The synthetic bore HAS a measured floor, so the recogniser settles it. The worker's preview is
    wrapped to read it like a real scan that missed the floor (the existing module's test patches the
    same reading) — on a COPY of the survey: the reconstructor's survey cache shares its objects."""

    def setUp(self):
        super().setUp()
        from freecad.Oscar.recon import run

        run.RUNS.clear()
        self.addCleanup(run.RUNS.clear)
        self.cards, self.analyses, self.calls = [], 0, 0

    def _wrapped(self):
        from freecad.Oscar.recon import reconstruct

        real = reconstruct.reconstruct

        def wrapped(*args, **kwargs):
            self.calls += 1
            out = real(*args, **kwargs)
            carry = kwargs.get("carry")
            if isinstance(out, dict) and out.get("supported") and isinstance(carry, dict) and carry.get("survey"):
                holes = [dict(h) for h in carry["survey"].get("holes") or []]
                for hole in holes:
                    if hole.get("kind") == "blind":
                        hole.update(depth_basis="cylinder wall axial extent (no floor plane seen)",
                                    confidence="medium")
                carry["survey"] = {**carry["survey"], "holes": holes}
                self.analyses += 1                 # one worker analysis of the mesh
            return out

        return real, wrapped

    def _surface(self, pick):
        """A stand-in for the panel's ask surface: it answers like a user would, through the registry."""
        from freecad.Oscar import askuser

        def surface(request):
            answer = pick(request.payload)
            timer = threading.Timer(
                0.05, lambda: askuser.REGISTRY.submit_answer(
                    request.id, answer, conversation_id=request.conversation_id,
                    run_id=request.run_id))
            timer.daemon = True
            timer.start()
        return surface

    def _pick(self, *labels):
        def pick(question):
            self.cards.append(question)
            label = labels[min(len(self.cards), len(labels)) - 1]
            if isinstance(label, dict):            # a typed entry
                return label
            index = next(i for i, o in enumerate(question["options"]) if o["label"].startswith(label))
            return {"answer": question["options"][index]["label"], "index": index}
        return pick

    def _run(self, ctx, doc, surface):
        from freecad.Oscar import tools_ask
        from freecad.Oscar.recon import reconstruct

        real, wrapped = self._wrapped()
        saved = tools_ask.surface
        tools_ask.surface = surface
        try:
            with mock.patch.object(reconstruct, "reconstruct", side_effect=wrapped):
                text, _img, is_error = self.run_tool(ctx, doc_name=doc.Name, mode="parametric")
        finally:
            tools_ask.surface = saved
        return text, is_error

    def _assert_through(self, doc, x=30.0):
        """The built solid has a through bore: a point on the axis BELOW the old blind floor is no
        longer inside the material."""
        body = next(o for o in doc.Objects if o.TypeId == "PartDesign::Body")
        self.assertFalse(body.Shape.isInside(App.Vector(x, 20, 2), 1e-6, True))

    def _hole(self, doc):
        return next(o for o in doc.Objects if o.TypeId == "PartDesign::Hole")

    def test_a_through_answer_in_the_panel_reaches_the_model_through_the_real_transport(self):
        from freecad.Oscar.recon import run

        doc = self.doc_with_mesh("DesignTransport", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        ctx = ToolContext(conversation_id="chat-1", turn_id="turn-1", request="Reconstruct the scanned plate")
        text, is_error = self._run(ctx, doc, self._surface(self._pick("Through hole")))
        self.assertFalse(is_error, text)
        self.assertEqual(len(self.cards), 1, "one card, no re-ask")
        self.assertIn("through or blind", self.cards[0]["title"])
        self.assertIn("CLARIFIED:", text)
        self.assertIn("→ Through hole", text)
        self.assertNotIn("ASSUMPTION:", text)
        self.assertNotIn("CLARIFICATION PENDING", text)
        self._assert_through(doc)
        trace = ctx.state["reconstruction_run"]
        self.assertEqual([a["topic"] for a in trace["accepted_answers"]], ["hole_through_or_blind"])
        self.assertEqual([row["status"] for row in trace["uncertainties"]], ["answered"])
        self.assertTrue(trace["feature_plan_revision"])
        self.assertEqual(run.RUNS.snapshot(), [])                    # nothing pending: nothing suspended

    def test_a_typed_dimension_in_inches_in_the_panel_reaches_the_built_hole(self):
        doc = self.doc_with_mesh("DesignTransportInches", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        ctx = ToolContext(conversation_id="chat-1", turn_id="turn-1")
        typed = {"answer": "0.2 in", "index": -1, "value": "0.2 in"}
        text, is_error = self._run(ctx, doc, self._surface(self._pick(typed)))
        self.assertFalse(is_error, text)
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(self.cards[0]["custom_value"]["unit"], "mm")
        self.assertAlmostEqual(self._hole(doc).Depth.Value, 5.08, places=3)   # 0.2 in, built
        self.assertIn("→ 5.08 mm", text)
        self._assert_not_through(doc)

    def _assert_not_through(self, doc):
        body = next(o for o in doc.Objects if o.TypeId == "PartDesign::Body")
        self.assertTrue(body.Shape.isInside(App.Vector(30, 20, 2), 1e-6, True))

    def test_an_invalid_custom_answer_is_asked_again_with_the_reason_and_records_nothing_until_valid(self):
        from freecad.Oscar.recon import run

        doc = self.doc_with_mesh("DesignTransportInvalid", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        ctx = ToolContext(conversation_id="chat-1", turn_id="turn-1")
        text, is_error = self._run(ctx, doc, self._surface(self._pick(
            {"answer": "deep", "index": -1, "value": "deep"}, {"answer": "4.5 mm", "index": -1, "value": "4.5 mm"})))
        self.assertFalse(is_error, text)
        self.assertEqual(len(self.cards), 2, "the same question again")
        self.assertIn("that answer was not accepted: 'deep' is not a number", self.cards[1]["subtitle"])
        self.assertIn("through or blind", self.cards[1]["title"])
        self.assertAlmostEqual(self._hole(doc).Depth.Value, 4.5, places=3)
        trace = ctx.state["reconstruction_run"]
        self.assertEqual(len(trace["accepted_answers"]), 1)         # the refused answer recorded nothing
        self.assertEqual(text.count("CLARIFIED:"), 1)
        self.assertEqual(run.RUNS.snapshot(), [])

    def test_a_call_that_ends_with_its_question_unanswered_suspends_the_run_and_the_next_call_resumes_it(self):
        from freecad.Oscar.recon import run

        doc = self.doc_with_mesh("DesignTransportResume", Mesh.Mesh(_bore_plate().tessellate(0.1)))

        def refused(_request):
            raise RuntimeError("the decision belongs to another chat")

        first = ToolContext(conversation_id="chat-1", turn_id="turn-1", request="Reconstruct the scanned plate")
        text, is_error = self._run(first, doc, refused)
        self.assertFalse(is_error, text)
        self.assertIn("ASSUMPTION:", text)                           # built with the measured reading
        self.assertIn("CLARIFICATION PENDING: 1 question(s) unanswered", text)
        trace = first.state["reconstruction_run"]
        run_id = trace["run_id"]
        self.assertEqual(trace["status"], "complete")
        self.assertEqual([s["run_id"] for s in run.RUNS.snapshot()], [run_id])
        self.assertEqual((self.analyses, self.calls), (1, 2))        # the worker's analysis and the document pass
        self._assert_not_through(doc)

        # the next call, in a LATER turn of the same chat on the same mesh
        second = ToolContext(conversation_id="chat-1", turn_id="turn-2", request="continue")
        self.cards = []
        text, is_error = self._run(second, doc, self._surface(self._pick("Through hole")))
        self.assertFalse(is_error, text)
        self.assertIn("CLARIFIED:", text)
        self.assertIn("→ Through hole", text)
        self.assertIn("resumed from its suspended state (no re-analysis)", text)
        self.assertNotIn("CLARIFICATION PENDING", text)
        self.assertEqual(len(self.cards), 1, "the pending question, and only it")
        resumed = second.state["reconstruction_run"]
        self.assertIsNot(resumed, trace)                             # a record of its own for this call
        self.assertEqual((trace["status"], len(trace["suspended"]["pending"])), ("complete", 1))
        self.assertEqual((resumed["run_id"], resumed["turn_id"]), (run_id, "turn-1"))   # the SAME run identity
        self.assertEqual(resumed["original_request"], "Reconstruct the scanned plate")
        self.assertEqual(len(resumed["resumed"]), 1)
        self.assertEqual((self.analyses, self.calls), (1, 3))        # NO second analysis of the mesh
        self._assert_through(doc)
        self.assertEqual(run.RUNS.snapshot(), [])                    # resumed once
        self.assertEqual(resumed["status"], "complete")

    def test_a_suspended_run_also_resumes_within_the_same_turn_and_its_trace_is_closed_by_that_call(self):
        doc = self.doc_with_mesh("DesignTransportSameTurn", Mesh.Mesh(_bore_plate().tessellate(0.1)))

        def refused(_request):
            raise RuntimeError("the decision belongs to another chat")

        state = {}                                   # one per-turn scratch dict, as the agent passes it
        first = ToolContext(conversation_id="chat-1", turn_id="turn-1", state=state)
        _text, is_error = self._run(first, doc, refused)
        self.assertFalse(is_error, is_error)
        parked = state["reconstruction_run"]
        self.assertEqual((parked["status"], parked["suspended"]["pending"] != []), ("complete", True))
        second = ToolContext(conversation_id="chat-1", turn_id="turn-1", state=state)
        self.cards = []
        text, is_error = self._run(second, doc, self._surface(self._pick("Through hole")))
        self.assertFalse(is_error, text)
        self.assertIn("resumed from its suspended state (no re-analysis)", text)
        self.assertEqual((self.analyses, self.calls), (1, 3))        # no second analysis in the same turn
        self.assertEqual(state["reconstruction_run"]["run_id"], parked["run_id"])
        self.assertEqual(state["reconstruction_run"]["status"], "complete")   # closed by the resuming call
        self.assertEqual(len(state["reconstruction_run"]["resumed"]), 1)
        self._assert_through(doc)

    def test_a_cancelled_run_is_never_suspended_and_the_next_call_starts_a_new_run(self):
        from freecad.Oscar import askuser
        from freecad.Oscar.recon import run

        doc = self.doc_with_mesh("DesignTransportCancel", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        stop = threading.Event()

        def stopped(request):
            stop.set()                                    # Stop pressed while the card is open
            askuser.REGISTRY.cancel_run(request.run_id)

        first = ToolContext(conversation_id="chat-1", turn_id="turn-1", should_stop=stop.is_set)
        _text, is_error = self._run(first, doc, stopped)
        self.assertTrue(is_error)
        trace = first.state["reconstruction_run"]
        self.assertEqual(trace["status"], "cancelled")
        self.assertEqual(run.RUNS.snapshot(), [])
        self.assertTrue(run.RUNS.was_cancelled(trace["run_id"]))
        second = ToolContext(conversation_id="chat-1", turn_id="turn-2")
        self.cards = []
        text, is_error = self._run(second, doc, self._surface(self._pick("Through hole")))
        self.assertFalse(is_error, text)
        self.assertNotIn("resumed from its suspended state", text)
        self.assertNotEqual(second.state["reconstruction_run"]["run_id"], trace["run_id"])
        self.assertEqual(len(self.cards), 1)                           # asked afresh in the new run
        self.assertEqual(self.analyses, 2)                             # a new run analyses again
        self._assert_through(doc)

    def test_the_same_mesh_reuses_a_confirmed_answer_in_a_later_run(self):
        from freecad.Oscar.recon import uncertainty

        doc = self.doc_with_mesh("DesignTransportReuse", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        store = uncertainty.DecisionStore(os.path.join(isolation.fresh_dir("store_"), "clarifications.json"))
        first = ToolContext(conversation_id="chat-1", turn_id="turn-1")

        def never(_request):
            raise AssertionError("the same mesh must reuse its confirmed answer")

        with mock.patch.object(tools_recon, "_clarification_store", return_value=store):
            text, is_error = self._run(first, doc, self._surface(self._pick("Through hole")))
            self.assertFalse(is_error, text)
            self.assertEqual(store.count(), 1)
            self.cards = []
            second = ToolContext(conversation_id="chat-1", turn_id="turn-2")
            text, is_error = self._run(second, doc, never)
        self.assertFalse(is_error, text)
        self.assertEqual(self.cards, [])                              # no card: reused, not re-asked
        self.assertIn("CLARIFIED:", text)
        self.assertIn("→ Through hole (reused: confirmed earlier for this mesh)", text)
        self.assertNotIn("ASSUMPTION:", text)
        self.assertNotEqual(second.state["reconstruction_run"]["run_id"],
                            first.state["reconstruction_run"]["run_id"])
        self.assertEqual(len(second.state["reconstruction_run"]["accepted_answers"]), 1)
        self._assert_through(doc)
        self.assertEqual(store.count(), 1)

    def test_another_mesh_cannot_reuse_the_answer(self):
        from freecad.Oscar.recon import uncertainty

        store = uncertainty.DecisionStore(os.path.join(isolation.fresh_dir("store_"), "clarifications.json"))
        first_doc = self.doc_with_mesh("DesignTransportMeshA", Mesh.Mesh(_bore_plate().tessellate(0.1)))
        second_doc = self.doc_with_mesh("DesignTransportMeshB", Mesh.Mesh(_bore_plate(31.0, 62.0).tessellate(0.1)))
        with mock.patch.object(tools_recon, "_clarification_store", return_value=store):
            text, is_error = self._run(ToolContext(conversation_id="chat-1", turn_id="turn-1"),
                                       first_doc, self._surface(self._pick("Through hole")))
            self.assertFalse(is_error, text)
            self.cards = []
            text, is_error = self._run(ToolContext(conversation_id="chat-1", turn_id="turn-2"),
                                       second_doc, self._surface(self._pick("Blind")))
        self.assertFalse(is_error, text)
        self.assertEqual(len(self.cards), 1)                          # another mesh: asked
        self.assertNotIn("reused: confirmed earlier for this mesh", text)
        self._assert_through(first_doc)
        body = next(o for o in second_doc.Objects if o.TypeId == "PartDesign::Body")
        self.assertTrue(body.Shape.isInside(App.Vector(31, 20, 2), 1e-6, True))   # kept blind, as answered
        self.assertEqual(store.count(), 2)                            # each mesh its own decision

    def test_another_chat_cannot_resume_a_suspended_run(self):
        from freecad.Oscar.recon import run

        doc = self.doc_with_mesh("DesignTransportChat", Mesh.Mesh(_bore_plate().tessellate(0.1)))

        def refused(_request):
            raise RuntimeError("the decision belongs to another chat")

        first = ToolContext(conversation_id="chat-1", turn_id="turn-1")
        _text, is_error = self._run(first, doc, refused)
        self.assertFalse(is_error, is_error)
        trace = first.state["reconstruction_run"]
        self.assertEqual([s["run_id"] for s in run.RUNS.snapshot()], [trace["run_id"]])
        other = ToolContext(conversation_id="chat-2", turn_id="turn-9")
        text, is_error = self._run(other, doc, self._surface(self._pick("Through hole")))
        self.assertFalse(is_error, text)
        self.assertNotIn("resumed from its suspended state", text)
        self.assertNotEqual(other.state["reconstruction_run"]["run_id"], trace["run_id"])
        self.assertEqual(self.analyses, 2)                            # another chat: a new run, its own analysis
        self.assertEqual(len(run.RUNS.snapshot()), 1)                 # chat 1's run still waits for chat 1
