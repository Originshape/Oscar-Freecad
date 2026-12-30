# SPDX-License-Identifier: Apache-2.0
"""Issue #59: the GUI interaction-freeze ledger (``panel_turn._StallLedger``).

The P0-a heartbeat monitor fires one ``gui_stall`` event per event-loop stall; #59
aggregates them per turn (count, total frozen seconds, worst gap, the activity at
the worst stall) into one ``gui_stall_summary`` record when the turn ends. Pure
timestamp bookkeeping: these tests drive the ledger directly — the panel path (the
1 s QTimer slot feeding it, the ``log_event`` calls) is exercised by the responsive
and GUI-smoke suites.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # a stand-in GUI thread, never a window

from freecad.Oscar.panel_turn import _HEARTBEAT_STALL_S, _StallLedger  # noqa: E402


class StallLedgerTest(unittest.TestCase):
    def test_a_late_fire_while_a_turn_runs_is_one_stall_event(self):
        """Beats at 0, 1, 1.2 s then a 6 s fire: the 4.8 s gap is the stall — the
        event carries the rounded seconds and the activity running at the time."""
        ledger = _StallLedger()
        self.assertIsNone(ledger.fire(0.0, True, "running_tool"))
        self.assertIsNone(ledger.fire(1.0, True, "running_tool"))
        self.assertIsNone(ledger.fire(1.2, True, "validating"))
        event = ledger.fire(6.0, True, "validating")
        self.assertEqual(event, {"seconds": 4.8, "activity": "validating"})

    def test_idle_beats_never_count(self):
        """While no turn is active the baseline still advances — an idle gap is not
        a stall, and the turn's FIRST beat never counts the idle time before it."""
        ledger = _StallLedger()
        self.assertIsNone(ledger.fire(0.0, False))
        self.assertIsNone(ledger.fire(60.0, False))          # an idle minute
        self.assertIsNone(ledger.fire(60.5, True, "thinking"))   # first beat of a turn
        self.assertIsNone(ledger.fire(61.5, True, "thinking"))

    def test_the_summary_aggregates_the_turn_and_resets(self):
        """Two stalls in one turn: the summary names the count, the total frozen
        seconds, the worst gap and the activity at the worst; the worker going idle
        is the turn's end — reset afterwards, so the next turn starts clean."""
        ledger = _StallLedger()
        ledger.fire(0.0, True, "running_tool")
        ledger.fire(1.0, True, "running_tool")
        ledger.fire(5.0, True, "validating")                 # stall 1: 4.0 s
        ledger.fire(6.0, True, "validating")
        ledger.fire(6.4, True, "running_tool")
        ledger.fire(11.0, True, "running_tool")              # stall 2: 4.6 s (worst)
        summary = ledger.summary()
        self.assertEqual(summary["stalls"], 2)
        self.assertEqual(summary["total_s"], 8.6)
        self.assertEqual(summary["worst_s"], 4.6)
        self.assertEqual(summary["worst_activity"], "running_tool")
        # the turn ends (worker idle): the next fire neither counts nor carries
        self.assertIsNone(ledger.fire(12.0, False))
        ledger.reset()
        self.assertIsNone(ledger.summary())                  # nothing after the reset
        self.assertIsNone(ledger.fire(100.0, True, "thinking"))   # a fresh baseline

    def test_no_stalls_no_summary(self):
        """A clean turn records nothing — the monitor has no false positives."""
        ledger = _StallLedger()
        for t in range(12):
            self.assertIsNone(ledger.fire(float(t), True, "running_tool"))
        self.assertIsNone(ledger.summary())
        ledger.reset()

    def test_the_threshold_is_the_p0a_boundary(self):
        """The ledger inherits the production 2.5 s boundary — anything at or under
        it is normal scheduling jitter, not a freeze; just over it is."""
        ledger = _StallLedger()
        self.assertEqual(ledger.threshold_s, _HEARTBEAT_STALL_S)
        ledger.fire(0.0, True, "running_tool")
        self.assertIsNone(ledger.fire(_HEARTBEAT_STALL_S, True, "running_tool"))     # exactly at
        event = ledger.fire(2 * _HEARTBEAT_STALL_S + 0.01, True, "running_tool")
        self.assertIsNotNone(event)               # a 2.51 s gap IS a stall
        self.assertEqual(ledger.stalls, 1)


if __name__ == "__main__":
    unittest.main()
