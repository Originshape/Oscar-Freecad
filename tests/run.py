"""Test runner for console-mode execution.

The bundled interpreter cannot ``import FreeCAD`` directly (FreeCAD.so sits in Resources/lib, off
sys.path), so the suite runs under the console binary instead. ``scripts/test.sh {fast|full|gui}`` wraps
the whole recipe (isolated user home, OSCAR_* sandbox, the right ``-c`` string); by hand:

    <app>/Contents/Resources/bin/freecadcmd -c \\
      "import sys; sys.argv=['run.py']; __file__='<mod>/tests/run.py'; exec(open(__file__, encoding='utf-8').read())"

freecadcmd defines no ``__file__``, hands over its own argv and reads files with the locale encoding, so
the recipe sets all three; this file is pure ASCII for the same reason and finds its own directory from
``__file__``, ``sys.argv[0]`` or the working directory (in that order).

Selection (all combinable, in this order of appearance):

* no names: every ``test_*.py`` next to this file is discovered (new files need no registration);
* names from ``OSCAR_TEST_MODULES`` (comma separated: freecadcmd -c dies above ~400 characters of argv)
  and from argv: ``test_flow``, ``test_flow.GateTest``, ``test_flow.GateTest.test_x``, ``tests/test_flow.py``;
* the token ``fast`` (or ``--fast``) selects ``FAST_MODULES``, ``pure`` (or ``--pure``) selects ``PURE_MODULES``
  and ``recon`` (or ``--recon``) selects ``RECON_MODULES`` (the K1-K4 reconstruction stages; FreeCAD only)
  (those that exist): the pure ones need no FreeCAD, so the fast CI job runs them on a plain python;
* ``--list`` prints the selected test ids and exits without running them.

Guards: it FAILS (exit 2) when zero tests were collected, and refuses to run (exit 3) when
``FREECAD_USER_HOME`` is unset, because the installed app's user Mod dir may be a symlink to the main
checkout and ``import freecad.Oscar`` would then silently test the wrong code; set ``OSCAR_TEST_ALLOW_REAL_HOME=1``
to override (CI does). Exit code: 0 all passed, 1 failures/errors, 2 nothing collected, 3 refused. The
process ends with ``os._exit(code)`` after flushing stdout/stderr, because freecadcmd aborts at teardown
(code 134, recursive_mutex) and the real status must survive. It also ignores SIGPIPE (freecadcmd leaves it at the
default, so a write to a closed socket would kill the run with exit code 141).

Per-test timeout: ``OSCAR_TEST_TIMEOUT`` (seconds, 0/unset = off) names and kills a single
test that exceeds its budget with exit code 4 (TIMEOUT) -- a hung native call can no longer
stall a sweep. A hang that also blocks the watchdog (native code holding the interpreter
lock, or a hang before the first test) is caught by the per-module ``timeout`` wrapper in
``scripts/test.sh full`` (``OSCAR_MODULE_TIMEOUT``, default 1800 s).

Exit code: 0 all passed, 1 failures/errors, 2 nothing collected, 3 refused, 4 per-test
timeout (GNU ``timeout`` wrappers report 124/137 for the per-module budget). The per-module
status line in ``scripts/test.sh full`` maps these to PASS / FAIL / BLOCKED / TIMEOUT.
"""

import os
import signal
import sys
import threading
import time
import traceback
import unittest

# "fast" = flow, agent loop, providers, tools, netguard, project, prompt, context (+ the support and guard tests).
# Names that do not exist yet (a later stage's file) are skipped, so the set can list what is coming.
FAST_MODULES = (
    "test_stage0", "test_suite_guard", "test_turnlog", "test_runner", "test_scripted_server", "test_personas",
    "test_flow", "test_flow_guard", "test_loopcore", "test_agent_loop", "test_agent_loop_surface", "test_oscar_regressions",
    "test_providers", "test_provider_faults", "test_provider_catalogue", "test_models",
    "test_tools_and_params", "test_tool_registry", "test_tools_ask", "test_netguard",
    "test_recon_pointcloud", "test_recon_askwire", "test_recon_classify", "test_recon_accuracy_gates", "test_recon_correct", "test_recon_localize", "test_recon_partialarc",
    "test_project", "test_prompt", "test_context", "test_context_guard",
)

# Modules whose code under test is pure python: they must pass on an interpreter that cannot
# import FreeCAD, which is exactly how the fast CI job runs them (a module that stops being pure fails there).
PURE_MODULES = (
    "test_suite_guard", "test_turnlog", "test_runner", "test_flow", "test_flow_guard", "test_loopcore",
    "test_prompt", "test_context", "test_kit_spec", "test_refparts_identity", "test_panel_render", "test_project", "test_project_finalize_accuracy",
    "test_askuser",
    # the OriginShape account: the sign-in core, the P0 script and network gates, the OriginShape provider
    "test_auth_basics", "test_auth_device", "test_auth_fake", "test_auth_keystore", "test_auth_loopback",
    "test_auth_redaction", "test_auth_session", "test_netguard_threads", "test_codeguard", "test_fileguard",
    "test_provider_originshape",
    # the workspace: connect mode's protocol client and loop
    "test_connect",
    # what the model may see: credentials redacted, untrusted content labelled
    "test_context_guard",
    # sampled star ratings of turns
    "test_rating",
    # OriginShape's Terms (the consent prompt's logic) and the FreeCAD chat records kept on the account
    "test_consent", "test_records",
    # is there a newer Oscar? (the public update check)
    "test_updates",
    # the pen's region line and the chat search
    "test_markup", "test_chatsearch",
    # the AI model settings synced with the account: ids, the wire format, the merge, the sync, Test in FreeCAD
    "test_settings_sync",
)

# "recon" = the mesh-to-parametric reconstruction stages (K1-K5 + G-stages: quality/
# tolerances, mesh diagnostics and validated repair, provenance, units, recognition,
# reconstruction, deviation, the tool, plus the import and registry surfaces they touch).
# Runs ONLY under FreeCAD.
RECON_MODULES = (
    "test_recon_quality", "test_recon_meshops", "test_recon_provenance", "test_recon_units",
    "test_recon_recognize", "test_recon_reconstruct", "test_recon_fit", "test_recon_merge", "test_recon_section", "test_recon_holes",
    "test_recon_dressings", "test_recon_patterns", "test_recon_reopen",
    "test_plan_sweep_loft",
    "test_cadbench_adapter",
    "test_recon_deviation", "test_recon_register", "test_recon_nominal", "test_recon_datums", "test_tools_recon",
    "test_recon_approve",
    # the boundary oracle, the spatial kernel, the section fitter, determinism, the feature matrix and the
    # reconstruction run path (this changeset's stage tests)
    "test_recon_boundary", "test_recon_spatial", "test_recon_section_fit", "test_recon_determinism",
    "test_recon_fit_memo", "test_recon_feature_matrix", "test_recon_inclined", "test_recon_mismatch_report",
    "test_recon_progress_labels", "test_recon_responsive", "test_recon_run", "test_recon_clarify_realpath", "test_recon_uncertainty",
    "test_recon_units_endtoend", "test_plan_edge_rules_frame",
    # the repair recommendation (M2/M5/M7/M8): read-only diagnosis, five classes, success by
    # re-diagnosis, the checkpoint, the honest outcome and its failure report
    "test_recon_repair_recommend",
    "test_import_file", "test_tool_registry",
    "test_export_reimport", "test_export_drawing", "test_hide_source_mesh", "test_benchmark_recon",
)

EXIT_OK, EXIT_FAILED, EXIT_NO_TESTS, EXIT_REFUSED, EXIT_TIMEOUT = 0, 1, 2, 3, 4


class _Watchdog:
    """Best-effort per-test timeout (``OSCAR_TEST_TIMEOUT`` seconds; 0/unset disables it).

    A watchdog thread names the running test and kills the process (exit ``EXIT_TIMEOUT``)
    when one test exceeds the budget, so a hung native call cannot stall a whole sweep.
    Best effort on purpose: a native call that holds the interpreter lock also blocks this
    thread -- the outer per-module timeout in ``scripts/test.sh full`` catches that case.
    Whole-module hangs before the first ``startTest`` (an import or ``setUpClass``) are the
    outer timeout's case too: the watchdog only measures test bodies.
    """

    def __init__(self, budget_s):
        self._budget = float(budget_s or 0)
        self._current = None
        self._started = 0.0
        self._lock = threading.Lock()
        if self._budget > 0:
            threading.Thread(target=self._loop, name="oscar-test-watchdog", daemon=True).start()

    def start(self, test_id):
        with self._lock:
            self._current, self._started = test_id, time.time()

    def stop(self):
        with self._lock:
            self._current = None

    def _loop(self):
        while True:
            time.sleep(0.5)
            with self._lock:
                current, started = self._current, self._started
            if current is None:
                continue
            elapsed = time.time() - started
            if elapsed > self._budget:
                _say("OSCAR_TESTS: TIMEOUT: %s exceeded the %.0fs per-test budget at %.0fs -- "
                     "killing the process so the sweep fails fast instead of stalling"
                     % (current, self._budget, elapsed))
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                except Exception:  # noqa: BLE001 - the streams may already be gone
                    pass
                os._exit(EXIT_TIMEOUT)


WATCHDOG = _Watchdog(os.environ.get("OSCAR_TEST_TIMEOUT", "0"))


class _WatchdogResult(unittest.TextTestResult):
    """The runner's result, feeding test ids to the watchdog (a no-op without a budget)."""

    def startTest(self, test):
        WATCHDOG.start(test.id())
        super().startTest(test)

    def stopTest(self, test):
        WATCHDOG.stop()
        super().stopTest(test)


def locate_tests_dir(file_hint=None, argv=None, cwd=None):
    """Directory holding this runner: ``file_hint`` (``__file__``), then ``argv[0]``, then the working directory
    (or its ``tests`` subdirectory). A candidate counts only when it contains ``run.py`` and ``support/``."""
    argv = sys.argv if argv is None else argv
    cwd = os.getcwd() if cwd is None else cwd
    candidates = []
    if file_hint:
        candidates.append(os.path.dirname(os.path.abspath(file_hint)))
    if argv and argv[0] and os.path.basename(argv[0]) == "run.py":
        candidates.append(os.path.dirname(os.path.abspath(argv[0])))
    candidates += [cwd, os.path.join(cwd, "tests")]
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "run.py")) and os.path.isdir(os.path.join(cand, "support")):
            return cand
    raise RuntimeError("cannot locate the tests directory (tried: %s)" % ", ".join(candidates))


def _normalise(name):
    """``tests/test_x.py`` -> ``test_x``; ``test_x.Case.test`` is kept as is."""
    name = name.strip().replace("\\", "/")
    if name.endswith(".py"):
        name = name[:-3]
    return name.rsplit("/", 1)[-1] if "/" in name else name


def select_names(tests_dir, argv, environ):
    """The module / class / test names asked for, ``fast`` expanded, duplicates removed, order kept.
    Returns ``(names, list_only)``; an empty ``names`` means "discover everything"."""
    raw = [n for n in (environ.get("OSCAR_TEST_MODULES") or "").split(",") if n.strip()]
    list_only = False
    for arg in argv:
        if arg == "--list":
            list_only = True
        elif arg == "--fast":
            raw.append("fast")
        elif arg == "--pure":
            raw.append("pure")
        elif arg == "--recon":
            raw.append("recon")
        elif not arg.startswith("-"):
            raw.append(arg)
    names = []
    groups = {"fast": FAST_MODULES, "pure": PURE_MODULES, "recon": RECON_MODULES}
    for item in raw:
        if item.strip() in groups:
            expanded = [m for m in groups[item.strip()] if os.path.isfile(os.path.join(tests_dir, m + ".py"))]
        else:
            expanded = [_normalise(item)]
        for n in expanded:
            if n and n not in names:
                names.append(n)
    return names, list_only


def build_suite(tests_dir, names):
    """The selected ``unittest.TestSuite`` (a module that fails to import becomes a failing test, never a
    silent omission)."""
    loader = unittest.TestLoader()
    if names:
        return unittest.TestSuite(loader.loadTestsFromName(n) for n in names)
    return loader.discover(tests_dir, pattern="test_*.py", top_level_dir=tests_dir)


def iter_tests(suite):
    """Every leaf test of ``suite``, flattened."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        else:
            yield item


def _say(text, stream=None):
    stream = stream or sys.stderr
    try:
        stream.write(text + "\n")
        stream.flush()
    except Exception:  # noqa: BLE001 - a broken console must not hide the result
        pass


def ignore_sigpipe():
    """Make a write to a closed socket raise ``BrokenPipeError`` instead of killing the process.

    A normal python start-up sets SIGPIPE to ignore; the embedded interpreter of freecadcmd leaves it at the
    default, so one test that writes to a connection its peer already closed (a Stop in the middle of a stream, a
    server handler answering a cancelled request) ends the WHOLE run with exit code 141 and no report.
    Returns True when the disposition was changed."""
    sigpipe = getattr(signal, "SIGPIPE", None)
    if sigpipe is None:  # Windows
        return False
    try:
        if signal.getsignal(sigpipe) == signal.SIG_IGN:
            return False
        signal.signal(sigpipe, signal.SIG_IGN)
        return True
    except (ValueError, OSError):  # not the main thread / not allowed
        return False


def _prepare_streams():
    """UTF-8 stdout/stderr (test names and messages may be non-ASCII under an ASCII locale) and UTF-8
    children (the geometry tests spawn the bundled python)."""
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - freecadcmd's console object may not support it
            pass


def _version_banner():
    """One line of environment facts for CI logs (K5-H): FreeCAD / python / numpy / scipy."""
    bits = ["python %s.%s.%s" % sys.version_info[:3]]
    try:
        import FreeCAD

        ver = FreeCAD.Version()
        bits.insert(0, "FreeCAD %s.%s.%s" % (ver[0], ver[1], ver[2] if len(ver) > 2 else "?"))
    except Exception:  # noqa: BLE001 - the pure job has no FreeCAD by design
        bits.insert(0, "FreeCAD absent (pure-python run)")
    try:
        import numpy

        bits.append("numpy %s" % numpy.__version__)
    except Exception:  # noqa: BLE001
        bits.append("numpy absent")
    try:
        import scipy

        bits.append("scipy %s" % scipy.__version__)
    except Exception:  # noqa: BLE001
        bits.append("scipy absent")
    return "OSCAR_TESTS env: " + " | ".join(bits)


def drain_deferred_deletes():
    """Qt's deferred deletes, as the application's event loop performs them between actions.

    Only deferred destruction is drained - no timers or other application events are pumped.
    ``finish`` drains at the end of the run; the runner drains again after every MODULE (below)."""
    try:
        from PySide import QtCore, QtWidgets

        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    except Exception:  # noqa: BLE001 - pure-Python or headless test runs may have no Qt
        pass


def module_suites(suite):
    """The top-level suites of ``suite`` (one per module, class or named test), in order."""
    for item in suite:
        yield item if isinstance(item, unittest.TestSuite) else unittest.TestSuite([item])


def main(argv=None, environ=None, tests_dir=None, file_hint=None, stream=None):
    """Run the selected tests; return the exit code (see the module docstring). Never raises."""
    environ = os.environ if environ is None else environ
    if argv is None:
        # freecadcmd hands over ITS argv unless the recipe replaced it: only trust a real "run.py" argv
        argv = sys.argv[1:] if sys.argv and os.path.basename(sys.argv[0]) == "run.py" else []
    argv = list(argv)
    try:
        tests_dir = tests_dir or locate_tests_dir(file_hint)
        mod_dir = os.path.dirname(tests_dir)
        for path in (mod_dir, tests_dir):
            if path not in sys.path:
                sys.path.insert(0, path)
        if not environ.get("FREECAD_USER_HOME") and environ.get("OSCAR_TEST_ALLOW_REAL_HOME") != "1":
            _say("OSCAR_TESTS: refusing to run: FREECAD_USER_HOME is not set, so 'import freecad.Oscar' may resolve to the "
                 "installed (symlinked) checkout instead of this one. Use scripts/test.sh, or set "
                 "OSCAR_TEST_ALLOW_REAL_HOME=1 to override.")
            return EXIT_REFUSED
        own = dict(globals())
        names, list_only = select_names(tests_dir, argv, environ)
        suite = build_suite(tests_dir, names)
        count = suite.countTestCases()
        _say(_version_banner())
        globals().update(own)   # FreeCAD 26.3, imported by a plain Python, deletes `time` and others from the main script
        scope = ", ".join(names) if names else "all test_*.py"
        _say("OSCAR_TESTS: %d tests selected (%s) in %s" % (count, scope, tests_dir))
        if count == 0:
            _say("OSCAR_TESTS: FAILED: no tests were collected")
            return EXIT_NO_TESTS
        if list_only:
            for test in iter_tests(suite):
                _say(test.id(), sys.stdout)
            return EXIT_OK
        started = time.time()
        # One module at a time, and Qt's deferred deletes drained between modules. A widget an
        # earlier module disposed with ``deleteLater()`` used to stay alive until the end of the run
        # (``finish``); a panel is the question surface while it lives, so the next module's
        # questions went to that earlier module's panel - measured at HEAD 4801d1c,
        # ``test_account_panel`` followed by ``test_codeguard`` hung the whole suite in that panel's
        # question loop. Between modules only, never between tests: Qt modules share singletons that
        # one test disposes with ``deleteLater()`` and later tests of the same module still use
        # (draining per test left 142 "Internal C++ object already deleted" errors in one run).
        class _Totals:
            testsRun = 0

            def __init__(self):
                self.failures, self.errors, self.skipped = [], [], []

            def wasSuccessful(self):
                return not (self.failures or self.errors)

        runner = unittest.TextTestRunner(stream=stream or sys.stderr, verbosity=2,
                                         resultclass=_WatchdogResult)
        result = _Totals()
        for module_suite in module_suites(suite):
            part = runner.run(module_suite)          # one summary block per module in the stream
            result.testsRun += part.testsRun
            result.failures += part.failures
            result.errors += part.errors
            result.skipped += part.skipped
            drain_deferred_deletes()
        _say("OSCAR_TESTS: ran %d, failures %d, errors %d, skipped %d in %.1fs" % (
            result.testsRun, len(result.failures), len(result.errors), len(result.skipped), time.time() - started))
        if result.testsRun == 0 and not result.skipped:
            _say("OSCAR_TESTS: FAILED: no tests ran")
            return EXIT_NO_TESTS
        if result.testsRun == 0:
            # every selected test was skipped (a whole class skips in setUpClass, e.g. the panel tests when the bundled
            # interpreter has no PySide): collected and honestly skipped, not "nothing ran"
            _say("OSCAR_TESTS: note: all %d selected test classes were skipped" % len(result.skipped))
        return EXIT_OK if result.wasSuccessful() else EXIT_FAILED
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_FAILED
    except BaseException:  # noqa: BLE001 - report, never swallow into a green exit
        _say("OSCAR_TESTS: runner crashed:\n" + traceback.format_exc())
        return EXIT_FAILED


def finish(code):
    """Flush the console streams and end the process with ``code`` (``os._exit``: freecadcmd aborts at normal
    teardown with exit code 134 after the tests are done, which would hide the real status)."""
    # The offscreen panel suites create Qt widgets and clean them up with deleteLater().
    # In a multi-module run, queued DeferredDelete events can remain when os._exit bypasses
    # Qt's normal event-loop teardown. FreeCAD 1.1.4's console host then fast-fails during
    # process shutdown (0xC0000409), after unittest has already reported success. Drain only
    # deferred destruction; do not pump timers or other application events here.
    try:
        from PySide import QtCore, QtWidgets

        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    except Exception:  # noqa: BLE001 - pure-Python or headless test runs may have no Qt
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)


if __name__ == "__main__":
    ignore_sigpipe()
    _prepare_streams()
    try:
        _hint = __file__
    except NameError:  # freecadcmd -c without the __file__ recipe
        _hint = None
    finish(main(file_hint=_hint))
