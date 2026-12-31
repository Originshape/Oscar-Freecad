"""Cooperative GUI tasks (``freecad.Oscar.cad.dispatch`` ``cooperative=True`` / ``breathe``) and the responsive
reconstruction path built on them.

Under ``freecadcmd`` there is no FreeCAD GUI, so the test thread IS the stand-in GUI thread: it owns the
QApplication (offscreen) and runs its event loop while a worker thread dispatches through the real queue
and wake signal. A 10 ms QTimer heartbeat records every moment the loop got to run: a plain task starves
it for its whole duration, a cooperative task lets it tick between the steps, and Stop (or the deadline)
cancels the task at its next pause.

The reconstruction cases run the real document pass — ``tools_recon._task`` building from a worker's
prepared analysis, exactly as ``reconstruct_mesh`` does — through that dispatcher: the heartbeat must keep
ticking through the native build and the scan validation, and a Stop during the validation must leave no
plan-built object behind."""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()   # temp settings / projects / logs / cache / downloads BEFORE importing oscar

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # a stand-in GUI thread, never a window

from freecad.Oscar.cad import dispatch  # noqa: E402

try:
    import FreeCAD as App  # noqa: E402
    import Mesh  # noqa: E402
    import Part  # noqa: E402
    from PySide import QtCore, QtWidgets  # noqa: E402
except ImportError:  # pragma: no cover - the pure-python job
    App = None


def _gui_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _drive(app, worker, timeout=300.0):
    """Run ``worker`` on a worker thread and pump ``app`` on this thread until it is done.
    Returns ``(result, heartbeat timestamps)``; the heartbeat timer ticks every 10 ms, a few times
    before the worker starts and for a moment after it has finished, so the timestamps before and
    after the task's own duration are always there to compare."""
    done = threading.Event()
    box = {}
    ticks = []
    beat = QtCore.QTimer()
    beat.setInterval(10)

    def _tick():
        ticks.append(time.monotonic())

    beat.timeout.connect(_tick)
    poll = QtCore.QTimer()
    poll.setInterval(10)
    finished_at = []

    def _poll():
        if done.is_set() and not finished_at:
            finished_at.append(time.monotonic())
        if finished_at and time.monotonic() - finished_at[0] > 0.12:   # a few ticks after the task too
            app.quit()

    poll.timeout.connect(_poll)

    def _run():
        try:
            time.sleep(0.12)                   # the loop ticks a few times before the task arrives
            box["value"] = worker()
        except BaseException as exc:  # noqa: BLE001 - reported, never lost
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True).start()
    beat.start()
    poll.start()
    t0 = time.monotonic()
    run_loop = getattr(app, "exec", None) or app.exec_
    while not finished_at and time.monotonic() - t0 < timeout:
        run_loop()
    beat.stop()
    poll.stop()
    done.wait(10)
    if "error" in box:
        raise box["error"]
    return box.get("value"), ticks


def _settle(app, event, timeout=10.0):
    """Pump the loop until a cancelled task has finished its own cleanup."""
    deadline = time.monotonic() + timeout
    while not event.is_set() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    return event.is_set()


@unittest.skipUnless(App is not None, "FreeCAD + PySide console run only")
class CooperativeDispatchTest(unittest.TestCase):
    """The mechanism itself: a synthetic sliced task against the event loop."""

    @classmethod
    def setUpClass(cls):
        cls.app = _gui_app()
        dispatch.shutdown()
        dispatch.init()                      # the wake bridge must live on THIS (GUI) thread

    def _sliced(self, steps, cooperative, should_stop=None, settled=None):
        def task():
            try:
                for _i in range(steps):
                    time.sleep(0.05)
                    if cooperative:
                        dispatch.breathe()
                return "done"
            finally:
                if settled is not None:
                    settled.set()

        return dispatch.dispatch(task, timeout=60, op="sliced task", should_stop=should_stop,
                                 cooperative=cooperative)

    def test_a_plain_task_starves_the_event_loop_for_its_whole_duration(self):
        (result, failed), ticks = _drive(self.app, lambda: self._sliced(10, False))
        self.assertEqual((result, failed), ("done", False))
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        # 10 x 50 ms without one breath: one long silent stretch, and (a missed QTimer interval
        # coalesces into one timeout) almost no tick while the task ran
        self.assertGreater(max(gaps), 0.4)
        self.assertLess(len(ticks), 40)

    def test_a_cooperative_task_lets_the_event_loop_run_between_its_steps(self):
        (result, failed), ticks = _drive(self.app, lambda: self._sliced(20, True))
        self.assertEqual((result, failed), ("done", False))
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        # the loop ran throughout the task, step by step: 20 steps are 20 breaths, and every breath
        # lets the heartbeat fire at least once (an idle machine gives ~100 ticks in that second).
        # The bound is the mechanism, not the machine's speed: under CPU load the same code gave
        # 21 ticks, which is the contract met, not a regression.
        # floor 10: the slowest contended macOS runner measured 19; the slice count
        # is the proof the loop ran between the steps, not the absolute number
        self.assertGreaterEqual(len(ticks), 10)
        self.assertLess(max(gaps), 0.4)                # ... and never stayed blind for more than a few steps

    def test_breathe_is_a_no_op_outside_a_cooperative_task(self):
        calls = []
        (result, failed), _ticks = _drive(
            self.app,
            lambda: dispatch.dispatch(lambda: (dispatch.breathe(), calls.append(1), "ok")[-1],
                                      timeout=60, op="plain task"))
        self.assertEqual((result, failed), ("ok", False))
        self.assertEqual(calls, [1])
        dispatch.breathe()                          # called directly on the GUI thread: nothing happens
        self.assertEqual(dispatch._depth(), 0)

    def test_stop_cancels_a_cooperative_task_at_its_next_pause(self):
        finished, rolled_back, steps_run = [], [], []
        settled = threading.Event()

        def task():
            try:
                for i in range(40):
                    steps_run.append(i)
                    time.sleep(0.05)
                    dispatch.breathe()
                finished.append(True)
                return "done"
            finally:
                rolled_back.append(len(steps_run))
                settled.set()

        def stop_after_a_few_steps():
            # the stand-in user presses Stop once the task is clearly under way (the poll is consulted
            # on the worker thread, so it needs no event loop)
            started = time.monotonic()
            return dispatch.dispatch(task, timeout=60, op="sliced task",
                                     should_stop=lambda: time.monotonic() - started > 0.4,
                                     cooperative=True)

        result, failed = _drive(self.app, stop_after_a_few_steps)[0]
        self.assertTrue(failed)
        # a str result (a dispatch-level error text) fails WITH its content —
        # a CI failure mode names itself instead of an AttributeError
        self.assertIsInstance(result, dict, f"result={result!r}")
        self.assertTrue(result.get("stopped"), f"result={result!r}")
        self.assertTrue(_settle(self.app, settled))
        self.assertLess(rolled_back[0], 40)          # it did NOT run on to the end ...
        self.assertGreater(rolled_back[0], 0)        # ... but did start, and cleaned up after itself
        self.assertEqual(finished, [])

    def test_a_deadline_cancels_a_cooperative_task_instead_of_letting_it_run_on(self):
        finished = []
        settled = threading.Event()

        def task():
            try:
                for _i in range(40):
                    time.sleep(0.05)
                    dispatch.breathe()
                finished.append(True)
                return "done"
            finally:
                settled.set()

        def work():
            with mock.patch.object(dispatch, "_RUNNING_GRACE", 0.2):
                return dispatch.dispatch(task, timeout=0.4, op="sliced task", cooperative=True)

        result, failed = _drive(self.app, work)[0]
        self.assertTrue(failed)
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["still_running"])
        self.assertIn("being cancelled at its next pause point", result["error"])
        self.assertTrue(_settle(self.app, settled))
        self.assertEqual(finished, [])               # cancelled between steps: never reached the end

    def test_the_queue_is_free_again_after_a_cancelled_task(self):
        result, failed = _drive(self.app, lambda: dispatch.dispatch(lambda: "next", timeout=60))[0]
        self.assertEqual((result, failed), ("next", False))

    def test_a_question_card_the_panel_refuses_fails_the_tool_at_once(self):
        """Live-GUI finding: the panel refuses a card that belongs to another chat; that refusal is raised
        inside the GUI-thread call, which the dispatcher reports as a VALUE — the tool used to ignore that
        value and wait out its whole request timeout for an answer to a card nobody ever saw."""
        from freecad.Oscar import askuser, toolctx, tools_ask
        from freecad.Oscar.tools import ToolError

        def refuse(_request):
            raise RuntimeError("the decision belongs to another chat")

        saved = tools_ask.surface
        tools_ask.surface = refuse
        try:
            def ask():
                with toolctx.use_context(toolctx.ToolContext(conversation_id="chat-1", turn_id="turn-1")):
                    return tools_ask.ask_user(title="Which unit?",
                                              options=[{"label": "Millimetres", "likeliest": True},
                                                       {"label": "Inches"}])
            started = time.monotonic()
            with self.assertRaises(ToolError) as raised:
                _drive(self.app, ask)
            self.assertLess(time.monotonic() - started, 10.0)      # at once, not after the 30-minute timeout
        finally:
            tools_ask.surface = saved
            askuser.REGISTRY.shutdown()
        self.assertIn("could not be displayed", str(raised.exception))
        self.assertIn("another chat", str(raised.exception))
        self.assertEqual(askuser.REGISTRY.pending(), [])           # nothing is left waiting


def _bracket_mesh():
    """A 60 x 40 x 10 plate with four 3.3 mm through holes, tessellated like an imported scan."""
    shape = Part.makeBox(60, 40, 10)
    for x, y in ((12, 10), (48, 10), (12, 30), (48, 30)):
        shape = shape.cut(Part.makeCylinder(3.3, 20, App.Vector(x, y, -5)))
    return Mesh.Mesh(shape.tessellate(0.3))


@unittest.skipUnless(App is not None, "FreeCAD + PySide console run only")
class ResponsiveReconstructionTest(unittest.TestCase):
    """The real document pass, dispatched exactly as ``reconstruct_mesh`` dispatches it."""

    @classmethod
    def setUpClass(cls):
        cls.app = _gui_app()
        dispatch.shutdown()
        dispatch.init()

    def setUp(self):
        from freecad.Oscar.recon import reconstruct

        self.doc = App.newDocument("responsive_probe")
        self.obj = self.doc.addObject("Mesh::Feature", "Mesh")
        self.obj.Mesh = _bracket_mesh()
        self.doc_name = self.doc.Name      # the wrapper itself raises once the document is closed
        self.before = {o.Name for o in self.doc.Objects}
        self.reconstruct = reconstruct
        self.stages = []

    def tearDown(self):
        if getattr(self, "doc_name", None) in App.listDocuments():
            App.closeDocument(self.doc_name)

    def _prepared(self):
        """The worker's analysis of a detached copy — the state ``reconstruct_mesh`` hands over."""
        carry = {}
        preview = self.reconstruct.reconstruct(None, self.obj.Mesh.copy(), preview=True, carry=carry)
        self.assertTrue(preview.get("supported"))
        return carry

    def _document_pass(self, prepared, should_stop=None):
        from freecad.Oscar import tools_recon

        def task():
            return tools_recon._task(self.doc.Name, "parametric", "", 0.3, progress=self.stages.append,
                                     should_stop=should_stop, prepared=prepared, pause=dispatch.breathe)

        return dispatch.dispatch(task, timeout=600, op="reconstruct_mesh", should_stop=should_stop,
                                 cooperative=True)

    def test_build_and_validation_run_in_slices_and_the_document_pass_needs_no_analysis(self):
        prepared = self._prepared()
        (result, failed), ticks = _drive(self.app, lambda: self._document_pass(prepared))
        self.assertFalse(failed, result)
        self.assertTrue(result.get("supported"), result)
        self.assertTrue(result["build"].get("success"), result.get("build"))
        self.assertIn("geometric_validation", self.stages)
        self.assertIn("finalization", self.stages)
        self.assertNotIn("mesh_diagnosis", self.stages)       # the analysis ran on the worker, once
        self.assertNotIn("feature_recognition", self.stages)
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        # the floor, not strictly more — and low enough for the slowest CONTENDED macOS
        # runner: observed 8-11 ticks across runs; a handful of pumps between the slices
        # is the responsiveness proof, the count itself varies with runner load
        self.assertGreaterEqual(len(ticks), 5)                    # the loop ran throughout the build + validation
        self.assertLess(max(gaps), 1.5, "the GUI thread stayed blind for %.2f s" % max(gaps))

    def test_stop_during_the_validation_rolls_the_built_tree_back(self):
        prepared = self._prepared()
        flag = threading.Event()
        settled = threading.Event()

        def progress(activity, **_extra):
            self.stages.append(activity)
            if activity == "geometric_validation":            # the tree is built: Stop while it is measured
                flag.set()

        from freecad.Oscar import tools_recon
        from freecad.Oscar.plan import builder

        def task():
            try:
                return tools_recon._task(self.doc.Name, "parametric", "", 0.3, progress=progress,
                                         should_stop=flag.is_set, prepared=prepared, pause=dispatch.breathe)
            finally:
                settled.set()

        (result, failed), _ticks = _drive(
            self.app, lambda: dispatch.dispatch(task, timeout=600, op="reconstruct_mesh",
                                                should_stop=flag.is_set, cooperative=True))
        self.assertTrue(failed)
        # a str result (a dispatch-level error text) fails WITH its content —
        # a CI failure mode names itself instead of an AttributeError
        self.assertIsInstance(result, dict, f"result={result!r}")
        self.assertTrue(result.get("stopped"), f"result={result!r}")
        self.assertTrue(_settle(self.app, settled))          # the cancelled task finished its rollback
        self.assertEqual({o.Name for o in self.doc.Objects}, self.before)
        self.assertFalse(any(builder._marked(o) for o in self.doc.Objects))
        self.assertNotIn("finalization", self.stages)

    def test_closing_the_document_during_the_build_ends_the_task_cleanly(self):
        """The window is responsive between the slices, so the user can close the document while it is
        being built. The next pause must end the task without touching the closed document."""
        prepared = self._prepared()
        settled, close_now = threading.Event(), threading.Event()
        stages, name = [], self.doc.Name

        def progress(activity, **_extra):
            stages.append(activity)
            if activity == "native_cad_construction":
                close_now.set()

        from freecad.Oscar import tools_recon

        def task():
            try:
                return tools_recon._task(name, "parametric", "", 0.3, progress=progress,
                                         prepared=prepared, pause=dispatch.breathe)
            finally:
                settled.set()

        closer = QtCore.QTimer()
        # interval 0: fires on every event-loop pass, so the close lands at the FIRST
        # pause after the build begins — a 10 ms interval lost the race on fast Linux
        # runners (the task reached finalization inside one timer period)
        closer.setInterval(0)
        done_closing = threading.Event()

        def _close_between_slices():
            # runs on the GUI thread, i.e. between two slices of the cooperative task — like File > Close
            if close_now.is_set() and name in App.listDocuments():
                App.closeDocument(name)
                done_closing.set()

        closer.timeout.connect(_close_between_slices)
        closer.start()
        (result, failed), ticks = _drive(
            self.app, lambda: dispatch.dispatch(task, timeout=600, op="reconstruct_mesh", cooperative=True))
        closer.stop()
        self.assertTrue(done_closing.is_set(), "the document was never closed during the build")
        self.assertTrue(failed)
        # whichever came first — the pause after a slice, or FreeCAD's own ReferenceError on the next
        # access — the task ends with a readable reason, never a crash and never a committed half-build
        self.assertIn("closed", str(result))
        self.assertNotIn("ReferenceError", str(result))
        self.assertTrue(_settle(self.app, settled))
        self.assertNotIn(name, App.listDocuments())
        self.assertNotIn("finalization", stages)
        # the dispatcher and the event loop are intact afterwards
        # the floor, not strictly more — and low enough for the slowest CONTENDED macOS
        # runner: observed 8-11 ticks across runs; a handful of pumps between the slices
        # is the responsiveness proof, the count itself varies with runner load
        self.assertGreaterEqual(len(ticks), 5)
        alive, alive_failed = _drive(self.app, lambda: dispatch.dispatch(lambda: "alive", timeout=10))[0]
        self.assertEqual((alive, alive_failed), ("alive", False))
        self.doc = None                            # nothing left to close: the document is gone

    def test_stop_during_a_rebuild_of_an_existing_build_leaves_no_half_built_tree(self):
        """The realistic case: a document that already holds this plan's build is rebuilt and the
        user stops it. The builder replaces the previous Body with a new one of the SAME name, so a
        rollback that compares names would keep the new half-built tree (seen in the real GUI)."""
        prepared = self._prepared()
        (first, failed), _ticks = _drive(self.app, lambda: self._document_pass(prepared))
        self.assertFalse(failed, first)
        self.assertTrue(first["build"].get("success"), first.get("build"))
        self.assertTrue(any(o.TypeId == "PartDesign::Body" for o in self.doc.Objects))
        flag = threading.Event()
        settled = threading.Event()
        stages = []

        def progress(activity, **_extra):
            stages.append(activity)
            if activity == "native_cad_construction":
                flag.set()

        from freecad.Oscar import tools_recon
        from freecad.Oscar.plan import builder

        def task():
            try:
                return tools_recon._task(self.doc.Name, "parametric", "", 0.3, progress=progress,
                                         should_stop=flag.is_set, prepared=self._prepared(),
                                         pause=dispatch.breathe)
            finally:
                settled.set()

        (result, failed), _ticks = _drive(
            self.app, lambda: dispatch.dispatch(task, timeout=600, op="reconstruct_mesh",
                                                should_stop=flag.is_set, cooperative=True))
        self.assertTrue(failed)
        # a str result (a dispatch-level error text) fails WITH its content —
        # a CI failure mode names itself instead of an AttributeError
        self.assertIsInstance(result, dict, f"result={result!r}")
        self.assertTrue(result.get("stopped"), f"result={result!r}")
        self.assertTrue(_settle(self.app, settled))
        self.assertNotIn("finalization", stages)
        leftovers = [o.Name for o in self.doc.Objects
                     if o.TypeId.startswith(("PartDesign::", "Sketcher::", "App::Origin", "App::Plane",
                                             "App::Line"))]
        self.assertEqual(leftovers, [], "a half-built tree survived the Stop")
        # the parameter sheet is the FIRST build's object, updated in place by design: it stays
        self.assertTrue(any(builder._marked(o) for o in self.doc.Objects if o.TypeId == "Spreadsheet::Sheet"))

    def test_a_prepared_state_for_another_mesh_is_not_trusted(self):
        prepared = self._prepared()
        shape = Part.makeBox(30, 20, 5).cut(Part.makeCylinder(2, 20, App.Vector(15, 10, -5)))
        self.obj.Mesh = Mesh.Mesh(shape.tessellate(0.3))      # the document's mesh is no longer the analysed one
        (result, failed), _ticks = _drive(self.app, lambda: self._document_pass(prepared))
        self.assertFalse(failed, result)
        self.assertTrue(result.get("supported"), result)
        self.assertIn("mesh_diagnosis", self.stages)          # so the analysis ran again, here
        box = self.doc.getObject(result["build"]["body"]).Shape.BoundBox
        self.assertAlmostEqual(box.XLength, 30.0, places=2)   # and the model is the mesh on screen
        self.assertAlmostEqual(box.ZLength, 5.0, places=2)


if __name__ == "__main__":
    unittest.main()
