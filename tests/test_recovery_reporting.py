"""Failure and recovery reporting (Workstream D, FreeCAD console runtime).

The renderers are exercised with exactly the result shapes PRs #61/#65
produce (``feature_states`` rows and the unified ``recovery`` record); this
branch's own reconstructions carry the feature-state rows (PR #61's carried
foundation), and the recovery records arrive with PR #65 — the renderers are
defensive and simply report what exists, never inventing the rest."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from support import isolation  # noqa: E402

isolation.isolate_process()

import FreeCAD as App  # noqa: E402

from oscar import tools_recon  # noqa: E402
from oscar.panel_render import _reconstruction_chip  # noqa: E402


def _recovered_result():
    """Scenario C's shape: a failed fillet recovered through a chamfer."""
    return {
        "outcome": "verified_parametric",
        "recovery": {
            "outcome": "recovered", "failed": "edge_dress",
            "downstream": [], "preserved": ["outline", "base", "edge_dress"],
            "attempts": [{"feature": "edge_dress", "original_op": "fillet",
                          "alternative_op": "chamfer",
                          "reason": "the same edges, a different native operation",
                          "outcome": "rebuilt"}],
            "rolled_back": False, "manual_intervention": False},
        "feature_states": [
            {"feature_id": "outline", "feature_type": "sketch", "state": "VALIDATED",
             "history": [{"state": "PLANNED", "reason": "created"}]},
            {"feature_id": "edge_dress", "feature_type": "fillet", "state": "VALIDATED",
             "history": [{"state": "PLANNED", "reason": "created"},
                         {"state": "CONSTRUCTED", "reason": "native builder created its object"},
                         {"state": "RECOVERY_PENDING", "reason": "method alternative: chamfer"},
                         {"state": "CONSTRUCTED", "reason": "rebuilt as chamfer (was fillet)"},
                         {"state": "VALIDATED", "reason": "model-level deviation gates passed"}],
             "recovery": [{"strategy": "method_alternative", "alternative_op": "chamfer",
                           "outcome": "rebuilt"}]}],
    }


def _failed_result():
    """Scenario A's shape: a total failure with the dependency chain."""
    return {
        "outcome": "reconstruction_failed",
        "recovery": {
            "outcome": "recovery_exhausted", "failed": "pocket",
            "downstream": ["pattern"], "preserved": ["outline", "base"],
            "attempts": [{"feature": "pocket", "strategy": "method_alternative",
                          "outcome": "failed: no alternative for a pocket"}],
            "rolled_back": True, "manual_intervention": True},
        "feature_states": [
            {"feature_id": "outline", "feature_type": "sketch", "state": "CONSTRUCTED",
             "history": [{"state": "PLANNED", "reason": "created"}]},
            {"feature_id": "base", "feature_type": "pad", "state": "CONSTRUCTED",
             "history": [{"state": "PLANNED", "reason": "created"}]},
            {"feature_id": "pocket", "feature_type": "pocket", "state": "FAILED",
             "history": [{"state": "PLANNED", "reason": "created"},
                         {"state": "FAILED", "reason": "the pocket removes no material"}],
             "failure": "the pocket removes no material"},
            {"feature_id": "pattern", "feature_type": "linear_pattern",
             "state": "INVALIDATED",
             "history": [{"state": "PLANNED", "reason": "created"},
                         {"state": "INVALIDATED",
                          "reason": "its dependency pocket failed to build"}]}],
        "build": {"success": False, "feature_id": "pocket",
                  "error": "the pocket removes no material"},
    }


class RecoveryLinesTest(unittest.TestCase):
    def test_a_recovered_failure_names_the_feature_and_the_alternative(self):
        lines = tools_recon._recovery_lines(_recovered_result())
        self.assertTrue(lines)
        self.assertIn("RECOVERY: recovered", lines[0])
        self.assertIn("failed feature 'edge_dress'", lines[0])
        self.assertIn("3 feature(s) preserved", lines[0])
        self.assertIn("attempted chamfer for 'edge_dress': rebuilt", lines[1])
        self.assertFalse(any("manual intervention" in line for line in lines))

    def test_a_total_failure_shows_the_chain_and_rollback(self):
        lines = tools_recon._recovery_lines(_failed_result())
        joined = " | ".join(lines)
        self.assertIn("RECOVERY: recovery_exhausted", joined)
        self.assertIn("affected: pattern", joined)
        self.assertIn("the previous valid model was restored (rollback)", joined)
        self.assertIn("manual intervention required", joined)
        self.assertIn("'pocket' (pocket): FAILED — the pocket removes no material", joined)
        self.assertIn("'pattern' (linear_pattern): INVALIDATED", joined)
        self.assertIn("its dependency pocket failed to build", joined)

    def test_absent_records_produce_no_lines(self):
        self.assertEqual(tools_recon._recovery_lines({}), [])
        self.assertEqual(tools_recon._recovery_lines({"recovery": None}), [])


class OutcomeLinesTest(unittest.TestCase):
    def test_the_tool_response_carries_the_recovery_block(self):
        lines = tools_recon._outcome_lines(_recovered_result())
        joined = " | ".join(lines)
        self.assertTrue(joined.startswith("OUTCOME:"))
        self.assertIn("RECOVERY: recovered", joined)
        self.assertIn("attempted chamfer for 'edge_dress': rebuilt", joined)

    def test_a_failure_report_includes_the_feature_state_rows(self):
        lines = tools_recon._outcome_lines(_failed_result())
        joined = " | ".join(lines)
        self.assertIn("OUTCOME: FAILURE", joined)
        self.assertIn("FAILURE REPORT:", joined)
        self.assertIn("'pattern' (linear_pattern): INVALIDATED", joined)


class PanelChipTest(unittest.TestCase):
    def test_the_chip_shows_the_recovery_outcome_and_rollback(self):
        facts = {"verdict": "refused", "recovery_outcome": "recovery_exhausted",
                 "recovery_affected": 1, "rolled_back": True}
        html = _reconstruction_chip(facts)
        self.assertIn("recovery: recovery_exhausted (1 affected) — rolled back", html)

    def test_a_recovered_chip_never_claims_rollback(self):
        facts = {"verdict": "verified_parametric", "recovery_outcome": "recovered"}
        html = _reconstruction_chip(facts)
        self.assertIn("recovery: recovered", html)
        self.assertNotIn("rolled back", html)

    def test_chips_without_recovery_information_are_unchanged(self):
        plain = _reconstruction_chip({"verdict": "verified_parametric",
                                      "hausdorff_mm": 0.18, "features": 37})
        self.assertIn("dev 0.18 mm", plain)
        self.assertNotIn("recovery", plain)


class ScenarioBEditFailureTest(unittest.TestCase):
    """Scenario B (parameter-edit failure) is the editing engine's own
    restore-on-failure contract: one undo transaction per edit, a refused edit
    leaving the document exactly as it was, and a failed stage rebuild
    restoring the previous cell and geometry. Those guarantees are pinned by
    this branch's existing suites (test_tools_kit, test_panel_params,
    test_kit_params), rerun as this campaign's regression — this file adds the
    REPORTING half; the engine half is not re-derived here."""


if __name__ == "__main__":
    unittest.main()
