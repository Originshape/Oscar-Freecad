"""tests/support/isolation.py - keep every test away from the user's real data.

Call ``isolate_process()`` at the top of each test module BEFORE importing ``oscar``.
It is idempotent and process-wide: one temp sandbox per test process, removed at exit.
It sets OSCAR_* variables only (settings, projects, logs, cache, downloads, and the account and script
switches: no real keychain, no reachable OriginShape server, scripts allowed without a dialog, no settings sync started
by the panel or the dialog). And it counts every AI service as allowed by the user (``data_consent.allowed``), so that no
test waits for an answer to a dialog; ``asking_for_consent`` gives the tests of the question the real behaviour.
"""

import atexit
import contextlib
import os
import shutil
import tempfile

_ROOT: str | None = None
_CONSENTED = None   # the real data_consent.allowed
PINNED: set[str] = set()   # OSCAR_* variables the caller (scripts/test.sh, CI) had already set: honoured, not overridden


def sandbox_root() -> str:
    """The sandbox directory (created on first use)."""
    return isolate_process()


def isolate_process() -> str:
    global _ROOT
    if _ROOT:
        return _ROOT
    _ROOT = tempfile.mkdtemp(prefix="oscar_test_")
    atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
    env = os.environ
    PINNED.update(k for k in ("OSCAR_AI_SETTINGS", "OSCAR_PROJECTS_DIR", "OSCAR_LOG_DIR",
                              "OSCAR_CACHE_DIR", "OSCAR_DOWNLOAD_DIR", "OSCAR_ALLOW_CODE", "OSCAR_UPDATE_CHECK",
                              "OSCAR_CREDENTIAL_STORE", "OSCAR_API_URL", "OSCAR_SETTINGS_SYNC") if k in env)
    env.setdefault("OSCAR_AI_SETTINGS", os.path.join(_ROOT, "settings.json"))
    env.setdefault("OSCAR_PROJECTS_DIR", os.path.join(_ROOT, "projects"))
    env.setdefault("OSCAR_LOG_DIR", os.path.join(_ROOT, "logs"))
    env.setdefault("OSCAR_CACHE_DIR", os.path.join(_ROOT, "cache"))
    env.setdefault("OSCAR_DOWNLOAD_DIR", os.path.join(_ROOT, "downloads"))
    env.setdefault("OSCAR_ALLOW_CODE", "1")              # scripts run without the approval dialog
    env.setdefault("OSCAR_UPDATE_CHECK", "0")            # no daily update check (the tests of it turn it on)
    env.setdefault("OSCAR_SETTINGS_SYNC", "0")           # no AI settings sync on its own (its tests turn it on)
    env.setdefault("OSCAR_CREDENTIAL_STORE", "memory")   # never the real keychain or credential file
    env.setdefault("OSCAR_API_URL", "http://127.0.0.1:9")  # unroutable: no test reaches a real OriginShape server
    # An inherited RELATIVE OSCAR_*_DIR would follow the process CWD (a chdir mid-run relocates the
    # sandbox; A8 traced the stray ctl_ac/ pre_ac/ dirs in the repo root to exactly that): pin every
    # inherited value to the directory the run started in.
    for key in ("OSCAR_PROJECTS_DIR", "OSCAR_LOG_DIR", "OSCAR_CACHE_DIR", "OSCAR_DOWNLOAD_DIR"):
        if key in env and not os.path.isabs(env[key]):
            env[key] = os.path.abspath(os.path.expanduser(env[key]))
    # HOME is deliberately NOT overridden: tests that spawn the bundled python need the real user-site
    # packages found through HOME.
    from freecad.Oscar import data_consent

    global _CONSENTED
    _CONSENTED = data_consent.allowed
    data_consent.allowed = lambda _service: True
    return _ROOT


@contextlib.contextmanager
def asking_for_consent():
    """Inside it, nothing is sent to a service the user hasn't allowed, as in FreeCAD."""
    from freecad.Oscar import data_consent

    everything = data_consent.allowed
    data_consent.allowed = _CONSENTED
    try:
        yield
    finally:
        data_consent.allowed = everything


def fresh_dir(prefix: str = "t_") -> str:
    """A new empty directory inside the sandbox."""
    return tempfile.mkdtemp(prefix=prefix, dir=isolate_process())
