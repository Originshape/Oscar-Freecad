# SPDX-License-Identifier: Apache-2.0
"""Issue #58: the panel's reconstruction feedback.

* the reconstruction verdicts (verified / partially verified / refused) are
  turn-level outcomes with badges — the panel badge, the Build Summary and the
  turn header all show the word the engine measured;
* quantitative progress: every known pipeline stage carries a share of the whole
  pass (``_STAGE_PROGRESS_PCT``); stages that cannot be pre-counted (a
  clarification waiting on the user, the per-feature feed) carry none — the
  indeterminate rule;
* the evidence chip: a reconstruction step row shows its verdict, the measured
  Hausdorff deviation and the feature / hole counts WITHOUT expanding;
* the live feature feed: one ``feature_built`` progress payload per built feature
  (``builder.apply_plan(on_feature=...)``), accumulated by the turn view;
* keyboard accessibility: transcript links cycle with Tab / Shift+Tab and
  activate with Enter through the SAME ``anchorClicked`` signal the mouse uses.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # a stand-in GUI thread, never a window

import FreeCAD as App  # noqa: E402
from PySide import QtCore, QtGui, QtWidgets  # noqa: E402

from freecad.Oscar import flow  # noqa: E402
from freecad.Oscar.panel_blocks import LogBrowser  # noqa: E402
from freecad.Oscar.panel_render import (StepView, TurnView, outcome_badge, step_row_html)  # noqa: E402
from freecad.Oscar.plan import builder  # noqa: E402
from freecad.Oscar.tools_recon import _STAGE_PROGRESS_PCT  # noqa: E402


def _param(value: float) -> dict:
    return {"value": float(value), "source": {"kind": "user_requirement", "ref": "unit test requirement"}}


def _feed_plan() -> dict:
    """A 60x40x10 plate with one through hole — sketch, pad, hole: three features."""
    return {
        "schema_version": 2, "id": "feed58", "part_class": "plate", "units": "mm", "target": "freecad",
        "frame": {"planes": {
            "bottom": {"origin": [0, 0, 0], "normal": [0, 0, 1], "x_dir": [1, 0, 0]},
            "top": {"origin": [0, 0, "thickness"], "normal": [0, 0, 1], "x_dir": [1, 0, 0]}}},
        "parameters": {"plate_len": _param(60), "plate_wid": _param(40), "thickness": _param(10),
                       "hole_x": _param(0), "hole_d": _param(6)},
        "features": [
            {"id": "base_sk", "op": "sketch", "plane": {"frame_plane": "bottom"},
             "profile": {"shape": "rectangle", "width": "plate_len", "height": "plate_wid"}},
            {"id": "base_pad", "op": "pad", "sketch": "base_sk", "length": "thickness"},
            {"id": "hole1", "op": "hole", "plane": {"frame_plane": "top"},
             "position": {"x": "hole_x", "y": 0}, "diameter": "hole_d", "through": True}],
    }


def _gui():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _key(key, modifier=QtCore.Qt.NoModifier):
    return QtGui.QKeyEvent(QtCore.QEvent.KeyPress, key, modifier)


class VerdictBadgeTest(unittest.TestCase):
    def test_the_reconstruction_verdicts_are_turn_outcomes_with_badges(self):
        """verified / partially verified / refused are first-class turn outcomes, each
        with a badge; the pre-existing vocabulary and its badges are unchanged."""
        for verdict in ("verified_parametric", "partially_verified_parametric", "refused"):
            self.assertIn(verdict, flow.OUTCOMES)
            label, kind = outcome_badge(verdict)
            self.assertTrue(label, verdict)
            self.assertIn(kind, ("ok", "warn", "error"))
        self.assertEqual(outcome_badge("verified_parametric"), ("✓ verified", "ok"))
        self.assertEqual(outcome_badge("partially_verified_parametric"), ("◐ partially verified", "warn"))
        self.assertEqual(outcome_badge("refused"), ("■ refused", "error"))
        # backward compatibility: the original outcomes badge exactly as before
        self.assertIn("validated", flow.OUTCOMES)
        self.assertEqual(outcome_badge("validated"), ("✓ validated", "ok"))
        self.assertEqual(outcome_badge("answered"), ("", "ok"))


class StageProgressTest(unittest.TestCase):
    def test_every_pipeline_stage_carries_a_share_and_unknowns_stay_indeterminate(self):
        """The stage shares follow the pipeline order monotonically to 100; a stage
        that cannot be pre-counted (a clarification waiting on the user, the
        per-feature feed) carries NO share - the indeterminate rule."""
        values = list(_STAGE_PROGRESS_PCT.values())
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[-1], 100)
        for stage in ("mesh_diagnosis", "mesh_preparation", "feature_recognition",
                      "native_cad_construction", "geometric_validation", "final_result"):
            self.assertIn(stage, _STAGE_PROGRESS_PCT)
        for indeterminate in ("clarification", "feature_built", "correction_round"):
            self.assertNotIn(indeterminate, _STAGE_PROGRESS_PCT)


class EvidenceChipTest(unittest.TestCase):
    def test_the_step_row_shows_the_evidence_without_expanding(self):
        """A finished reconstruction step shows its verdict, the measured deviation
        and the feature / hole counts on the COLLAPSED row - no expansion needed."""
        view = StepView(call_id="c1", name="reconstruct_mesh", title="Mesh: parametric",
                        reconstruction_facts={"verdict": "verified_parametric",
                                              "hausdorff_mm": 0.068, "features": 5, "holes": 1})
        html = step_row_html(view, 1, 0)
        self.assertIn("✓ verified", html)
        self.assertIn("dev 0.068 mm", html)
        self.assertIn("5 features", html)
        self.assertIn("1 hole", html)
        self.assertNotIn("arguments:", html)          # the collapsed row shows no detail sections

    def test_a_refused_reconstruction_shows_the_refused_evidence(self):
        view = StepView(call_id="c2", name="reconstruct_mesh",
                        reconstruction_facts={"verdict": "refused", "holes": 4})
        html = step_row_html(view, 1, 1)
        self.assertIn("■ refused", html)
        self.assertIn("4 holes", html)
        self.assertNotIn("dev ", html)                # a refusal has no deviation to show

    def test_a_step_without_facts_shows_no_chip(self):
        view = StepView(call_id="c3", name="reconstruct_mesh", title="Mesh: parametric")
        html = step_row_html(view, 1, 2)
        self.assertNotIn("verified", html)
        self.assertNotIn("dev ", html)

    def test_step_finished_payloads_carry_the_facts(self):
        """The agent's payload field lands on the StepView; junk lands as None."""
        view = TurnView()
        ok = view.on_step_finished(json.dumps({
            "call_id": "c1", "name": "reconstruct_mesh", "title": "Mesh: parametric",
            "ok": True, "text": "…", "dur_s": 1.2,
            "reconstruction_facts": {"verdict": "partially_verified_parametric",
                                     "hausdorff_mm": 0.21}}))
        self.assertIsNotNone(ok)
        facts = view.steps[-1].reconstruction_facts
        self.assertEqual(facts["verdict"], "partially_verified_parametric")
        self.assertEqual(facts["hausdorff_mm"], 0.21)
        view.on_step_finished(json.dumps({
            "call_id": "c2", "name": "get_objects", "ok": True,
            "reconstruction_facts": "junk"}))
        self.assertIsNone(view.steps[-1].reconstruction_facts)


class FeatureFeedTest(unittest.TestCase):
    def test_the_live_feature_feed_accumulates_per_feature_events(self):
        """One payload per built feature, kept in order with its index/total; a
        malformed feature event or a plain stage payload leaves the feed alone."""
        view = TurnView()
        for i, (fid, op, obj) in enumerate((("base_pad", "pad", "Pad"),
                                            ("hole1", "hole", "Hole001"))):
            self.assertTrue(view.on_progress(json.dumps(
                {"activity": "feature_built", "id": fid, "op": op, "object": obj,
                 "index": i + 1, "total": 2})))
        self.assertEqual([e["object"] for e in view.feature_events], ["Pad", "Hole001"])
        self.assertEqual(view.feature_events[-1]["index"], 2)
        self.assertEqual(view.feature_events[-1]["total"], 2)
        view.on_progress(json.dumps({"activity": "feature_built", "id": "x"}))   # no object
        self.assertEqual(len(view.feature_events), 2)
        view.on_progress(json.dumps({"activity": "geometric_validation", "progress_pct": 80}))
        self.assertEqual(len(view.feature_events), 2)
        self.assertEqual(view.progress.get("progress_pct"), 80)   # the stage payload itself is kept

    def test_apply_plan_reports_every_feature_as_it_builds_it(self):
        """The builder's on_feature feed fires once per feature, in build order,
        with the feature's id / op / object and its index over the plan's total."""
        events: list[dict] = []
        doc = App.newDocument("feed58")
        try:
            report = builder.apply_plan(doc, _feed_plan(),
                                         on_feature=lambda f: events.append(dict(f)))
            self.assertTrue(report.get("success"), report)
            self.assertEqual([e["id"] for e in events], ["base_sk", "base_pad", "hole1"])
            self.assertEqual([e["op"] for e in events], ["sketch", "pad", "hole"])
            self.assertEqual(events[-1]["index"], 3)
            self.assertEqual(events[-1]["total"], 3)
            self.assertTrue(events[-1]["object"])       # the real FreeCAD object name
            self.assertEqual(report["feature_count"], 3)
        finally:
            App.closeDocument(doc.Name)


class TranscriptLinkKeyboardTest(unittest.TestCase):
    def test_tab_cycles_anchors_and_enter_activates_them(self):
        """Transcript links are keyboard-navigable: Tab walks the anchors in document
        order (Shift+Tab backwards), Enter activates the anchor under the cursor
        through the SAME anchorClicked signal the mouse click uses."""
        app = _gui()   # noqa: F841 - the offscreen application the browser needs
        browser = LogBrowser()
        browser.setHtml("<p>See <a href='step:1:0'>the step</a> and "
                        "<a href='rewind:1:0'>the rewind</a> here.</p>")
        anchors = browser._anchors()
        self.assertEqual([h for _p, _l, h in anchors], ["step:1:0", "rewind:1:0"])
        fired: list[str] = []
        browser.anchorClicked.connect(lambda url: fired.append(url.toString()))

        QtWidgets.QApplication.sendEvent(browser, _key(QtCore.Qt.Key_Tab))
        self.assertEqual(browser.textCursor().position(), anchors[0][0])
        QtWidgets.QApplication.sendEvent(browser, _key(QtCore.Qt.Key_Return))
        self.assertEqual(fired, ["step:1:0"])

        QtWidgets.QApplication.sendEvent(browser, _key(QtCore.Qt.Key_Tab))
        self.assertEqual(browser.textCursor().position(), anchors[1][0])
        QtWidgets.QApplication.sendEvent(browser, _key(QtCore.Qt.Key_Return))
        self.assertEqual(fired, ["step:1:0", "rewind:1:0"])

        QtWidgets.QApplication.sendEvent(
            browser, _key(QtCore.Qt.Key_Backtab, QtCore.Qt.ShiftModifier))
        self.assertEqual(browser.textCursor().position(), anchors[0][0])   # wraps back

    def test_a_document_without_anchors_keeps_the_default_key_handling(self):
        app = _gui()   # noqa: F841
        browser = LogBrowser()
        browser.setHtml("<p>plain text, no links</p>")
        self.assertEqual(browser._anchors(), [])
        QtWidgets.QApplication.sendEvent(browser, _key(QtCore.Qt.Key_Tab))   # no crash, passes through


if __name__ == "__main__":
    unittest.main()
