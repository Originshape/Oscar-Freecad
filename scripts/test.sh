#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run the Oscar test suite against an official FreeCAD build, in a throw-away FreeCAD user home.
#
#   scripts/test.sh fast                    # the fast set, one process
#   scripts/test.sh full [test_module ...]  # every (or the named) test module, ONE PROCESS PER MODULE
#   scripts/test.sh gui                     # GUI smoke test (needs a display; Xvfb on Linux)
#
# One process per module because a long single freecadcmd run can hit order-dependent native crashes
# in the CAD kernel; isolated modules do not. FREECADCMD / FREECAD_GUI point at the console and GUI
# binaries (defaults: /Applications/FreeCAD.app on macOS, freecadcmd / freecad on PATH elsewhere).
# Exit code: 0 when every module passed.
set -uo pipefail
MODE="${1:-}"; shift || true
case "$MODE" in fast | full | gui) ;; *) sed -n '2,12p' "$0"; exit 2 ;; esac
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${FREECAD_APP:-/Applications/FreeCAD.app}"
if [ -x "$APP/Contents/Resources/bin/freecadcmd" ]; then
  FREECADCMD="${FREECADCMD:-$APP/Contents/Resources/bin/freecadcmd}"
  FREECAD_GUI="${FREECAD_GUI:-$APP/Contents/Resources/bin/freecad}"
else
  FREECADCMD="${FREECADCMD:-$(command -v freecadcmd || command -v FreeCADCmd || true)}"
  FREECAD_GUI="${FREECAD_GUI:-$(command -v freecad || command -v FreeCAD || true)}"
fi
TESTS="$ROOT/tests"
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 LC_ALL="${OSCAR_TEST_LOCALE:-en_US.UTF-8}"

sandbox() {   # a fresh FreeCAD user home with the addon linked in; prints its path
  local scr; scr="$(mktemp -d "${TMPDIR:-/tmp}/oscar-test.XXXXXX")"
  mkdir -p "$scr/fchome/Mod" "$scr/projects" "$scr/logs" "$scr/cache" "$scr/downloads"
  ln -sfn "$ROOT" "$scr/fchome/Mod/Oscar"
  echo "$scr"
}
use() {
  # the sandbox locations cross into Windows-native FreeCAD as ENV VARS (no MSYS argv
  # conversion): POSIX spellings (/tmp/...) reach Python as-is while the engine writes
  # the Windows spelling of the same directory, so tests comparing paths against the
  # env value see a mismatch. cygpath -w (C:\...) is the native form both sides then
  # share; unchanged on macOS/Linux/CI where the sandbox path is already native.
  # the separator follows the platform: a literal backslash inside a POSIX path (Linux/macOS
  # runners, where cygpath is absent) reaches the FreeCAD C++ file layer as part of a
  # directory NAME and its zip writer then fails to open the file (the CI saveCopy failure)
  local loc sep
  loc="$(cygpath -w "$1" 2>/dev/null || true)"
  if [ -n "$loc" ]; then sep='\'; else loc="$1"; sep='/'; fi
  export FREECAD_USER_HOME="$loc${sep}fchome" OSCAR_AI_SETTINGS="$loc${sep}settings.json" OSCAR_PROJECTS_DIR="$loc${sep}projects"
  export OSCAR_LOG_DIR="$loc${sep}logs" OSCAR_CACHE_DIR="$loc${sep}cache" OSCAR_DOWNLOAD_DIR="$loc${sep}downloads"
  # model-written scripts are off by default and asked about per call; the suite (and the GUI smoke test) runs them unasked
  export OSCAR_ALLOW_CODE=1
  # no daily "is there a newer Oscar?" request to the OriginShape server from a test run
  export OSCAR_UPDATE_CHECK=0
  # API keys and sign-ins stay in the test process: never in the keychain of whoever runs the suite
  export OSCAR_CREDENTIAL_STORE=memory
  # no AI model settings sync started by the panel or the dialog (its own tests run it against the fake server)
  export OSCAR_SETTINGS_SYNC=0
}
# a path the runner's Python can open on every platform: Git Bash hands Windows binaries
# POSIX-style paths (/d/...) which open() cannot resolve, and a path embedded in the -c
# string gets no MSYS argv conversion — cygpath -m (D:/...) when available, unchanged on
# macOS/Linux/CI where $TESTS is already native
TESTS_RUN="$(cygpath -m "$TESTS" 2>/dev/null || echo "$TESTS")"
RUN_RECIPE="import sys; sys.argv=['run.py']; __file__='$TESTS_RUN/run.py'; exec(open(__file__, encoding='utf-8').read())"
run_py() {    # run tests/run.py under freecadcmd with OSCAR_TEST_MODULES already set
  "$FREECADCMD" -c "$RUN_RECIPE"
}

if [ "$MODE" = gui ]; then
  [ -x "$FREECAD_GUI" ] || { echo "test.sh: GUI binary not found (set FREECAD_GUI)" >&2; exit 2; }
  SCR="$(sandbox)"; use "$SCR"
  export OSCAR_SMOKE_LOG="$SCR/gui_smoke.log" OSCAR_BRIDGE_PORT="${OSCAR_BRIDGE_PORT:-19876}"
  export OSCAR_SMOKE_MOCK_PORT="${OSCAR_SMOKE_MOCK_PORT:-18765}"
  mkdir -p "$SCR/gui" && cd "$SCR/gui"
  # a portable time limit: stock macOS has no GNU `timeout`
  "$FREECAD_GUI" "$ROOT/tests/gui_smoke.py" & PID=$!
  LIMIT="${OSCAR_GUI_TIMEOUT:-300}"; WAITED=0
  while kill -0 "$PID" 2>/dev/null; do
    if [ "$WAITED" -ge "$LIMIT" ]; then
      echo "test.sh: GUI smoke test exceeded ${LIMIT}s; killing it" >&2
      kill "$PID" 2>/dev/null; sleep 2; kill -9 "$PID" 2>/dev/null; break
    fi
    sleep 1; WAITED=$((WAITED + 1))
  done
  wait "$PID"; CODE=$?
  [ -f "$OSCAR_SMOKE_LOG" ] && tail -n 40 "$OSCAR_SMOKE_LOG"
  grep -q OSCAR_SMOKE_OK "$OSCAR_SMOKE_LOG" 2>/dev/null || CODE=1
  exit "$CODE"
fi

[ -x "$FREECADCMD" ] || { echo "test.sh: freecadcmd not found (set FREECADCMD)" >&2; exit 2; }
cd "$ROOT"
if [ "$MODE" = fast ]; then
  SCR="$(sandbox)"; use "$SCR"
  export OSCAR_TEST_MODULES="fast${*:+,$(IFS=,; echo "$*")}"
  run_py; exit $?
fi

if [ $# -gt 0 ]; then MODULES=("$@"); else
  MODULES=(); for f in "$TESTS"/test_*.py; do MODULES+=("$(basename "$f" .py)"); done
fi
# Fail-fast budgets (override per invocation): one test may take up to OSCAR_TEST_TIMEOUT
# seconds before the in-process watchdog names it and kills the run (exit 4); one MODULE may
# take up to OSCAR_MODULE_TIMEOUT seconds of wall clock before GNU timeout kills the process
# (124/137) — that catches hangs the watchdog cannot see (native code holding the interpreter
# lock, or a hang before the first test). A sweep can no longer stall indefinitely.
export OSCAR_TEST_TIMEOUT="${OSCAR_TEST_TIMEOUT:-600}"
MODULE_TIMEOUT="${OSCAR_MODULE_TIMEOUT:-1800}"
TIMEOUTED=(); FAILED=(); TOTAL=0
for m in "${MODULES[@]}"; do
  SCR="$(sandbox)"; use "$SCR"
  export OSCAR_TEST_MODULES="$m"
  if command -v timeout >/dev/null 2>&1; then
    OUT="$(timeout --kill-after=15 "$MODULE_TIMEOUT" "$FREECADCMD" -c "$RUN_RECIPE" 2>&1)"; CODE=$?
  else
    OUT="$(run_py 2>&1)"; CODE=$?
  fi
  # not anchored at the line start: FreeCAD's progress output (stdout, no newline) can precede it on the same line
  LINE="$(printf '%s\n' "$OUT" | grep -oE 'OSCAR_TESTS: ran [0-9]+.*' | tail -n 1)"
  TIMEOUT_LINE="$(printf '%s\n' "$OUT" | grep -oE 'OSCAR_TESTS: TIMEOUT: .*' | tail -n 1)"
  N="$(printf '%s' "$LINE" | sed -E 's/.*ran ([0-9]+).*/\1/')"; TOTAL=$((TOTAL + ${N:-0}))
  # status vocabulary: PASS / FAIL / TIMEOUT / BLOCKED (2: nothing collected, 3: environment
  # guard refused — never a product defect; 124/137: the outer budget killed the module)
  case "$CODE" in
    0)   STATUS=PASS ;;
    2|3) STATUS=BLOCKED ;;
    4|124|137) STATUS=TIMEOUT ;;
    *)   STATUS=FAIL ;;
  esac
  printf '%-40s %-8s %s\n' "$m" "$STATUS" "${LINE#OSCAR_TESTS: }"
  [ -n "$TIMEOUT_LINE" ] && printf '%s\n' "$TIMEOUT_LINE"
  # a failed module prints its COMPLETE captured output: the old FAIL:/ERROR: header grep hid the
  # tracebacks (unittest prints them inside the captured stream), which made CI failures
  # un-diagnosable from the logs alone. Successful modules stay one summary line.
  if [ "$CODE" -ne 0 ]; then
    case "$STATUS" in TIMEOUT) TIMEOUTED+=("$m") ;; *) FAILED+=("$m") ;; esac
    printf '===== %s %s (exit %s) — full captured output =====\n' "$m" "$STATUS" "$CODE"
    printf '%s\n' "$OUT"
  fi
  [ "${OSCAR_TEST_KEEP:-0}" = 1 ] || rm -rf "$SCR"
done
echo "OSCAR_TESTS_TOTAL: $TOTAL tests in ${#MODULES[@]} modules; failed modules: ${FAILED[*]:-none}; timeout modules: ${TIMEOUTED[*]:-none} (budgets: test ${OSCAR_TEST_TIMEOUT}s, module ${MODULE_TIMEOUT}s)"
[ ${#FAILED[@]} -eq 0 ] && [ ${#TIMEOUTED[@]} -eq 0 ]
