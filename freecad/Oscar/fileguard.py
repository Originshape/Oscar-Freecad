# SPDX-License-Identifier: Apache-2.0
"""Approval for the files the AI model picks: the gate of every tool that reads or writes a file at a path in its arguments.

What the model reads (a document, a web page, a file's contents) can carry instructions somebody else planted, so a path
the model came up with is shown to the user first and used only after a yes to that path. Nothing is asked for a file the
user already chose or that belongs to the chat:

* a file inside the chat's own project folder;
* a file the user attached to this chat, or that Oscar downloaded in it after the user allowed the download (``remember``).

``gate`` is called by ``import_file``, ``import_reference_part`` (reading), ``save_document`` and ``export_model`` with a
path of their own (writing), and by ``create_object`` / ``edit_object`` for a property that names a file
(``cad.properties.FileAccessNeeded``). A yes or no holds for that path until the turn ends. Oscar's file access from inside a
script is the script's approval (``codeguard``), and an MCP client's calls go through that client's own approval.

A session without a window has nobody to ask, so it refuses, except where scripts already run unasked
(``codeguard.env_override``: they can open any file) and while recorded steps are replayed (``recorded_steps``: each was
allowed when it was made, and the scripts among them run again too).

PURE PYTHON apart from the dialog, which netguard builds on the GUI thread.
"""

import contextlib
import contextvars
import os
from typing import Any, Iterable, Iterator

from . import codeguard, netguard
from .toolctx import current_context

READ, SAVE, EXPORT, USE = "read", "save", "export", "use"

# per-turn keys in ToolContext.state (the agent creates one state dict per turn)
_USER_FILES_KEY = "user_files"       # {normalised path}: attached to, or downloaded in, this turn
_ANSWERS_KEY = "file_answers"        # {(mode, normalised path): "" allowed | the refusal}

# The same for the earlier turns of each chat, by chat id. Only in memory: after a restart Oscar asks once more.
_CHAT_FILES: dict[str, set[str]] = {}

_replaying: "contextvars.ContextVar[bool]" = contextvars.ContextVar("oscar_file_replay", default=False)

_TITLES = {READ: "Oscar — open a file?", SAVE: "Oscar — save a file?", EXPORT: "Oscar — export files?",
           USE: "Oscar — use a file?"}
_BUTTONS = {READ: ("Open it", "Don't open it"), SAVE: ("Save it", "Don't save it"), EXPORT: ("Export", "Don't export"),
            USE: ("Allow it", "Don't allow it")}
_INSTEAD = {
    READ: "ask the user to attach the file to this chat if it is needed",
    SAVE: "omit 'path' to save in the project folder",
    EXPORT: "omit 'directory' to export into the project folder",
    USE: "continue without it, or ask the user to attach the file",
}


def real_path(path: str) -> str:
    """The file ``path`` really means: ``~`` expanded, absolute, symlinks followed."""
    return os.path.realpath(os.path.expanduser(str(path)))


def _norm(path: str) -> str:
    return os.path.normcase(real_path(path))


def _state() -> dict:
    """The turn's scratch dict (a throwaway one when no tool context is bound)."""
    state = current_context().state
    return state if isinstance(state, dict) else {}


def remember(paths: Iterable[str], *, conversation_id: str = "", state: dict | None = None) -> None:
    """The user chose these files for the chat (attached them, or allowed their download): they are not asked about."""
    found = {_norm(path) for path in paths or () if path}
    if not found:
        return
    if state is not None:
        state.setdefault(_USER_FILES_KEY, set()).update(found)
    if conversation_id:
        _CHAT_FILES.setdefault(conversation_id, set()).update(found)


def attached(paths: Iterable[str], conversation_id: str) -> dict[str, Any]:
    """``remember`` for the files attached to a message, as entries of the new turn's ``ToolContext.state``."""
    state: dict[str, Any] = {}
    remember(paths, conversation_id=conversation_id, state=state)
    return state


def remember_download(path: str) -> None:
    """``remember`` for a file a tool of the current turn downloaded with the user's permission."""
    ctx = current_context()
    remember([path], conversation_id=ctx.conversation_id, state=ctx.state)


@contextlib.contextmanager
def recorded_steps() -> Iterator[None]:
    """While a project's recorded steps are replayed: their files were allowed when the steps were made."""
    token = _replaying.set(True)
    try:
        yield
    finally:
        _replaying.reset(token)


def _in_project(path: str) -> bool:
    root = getattr(current_context().project, "root", "") or ""
    if not root:
        return False
    base = _norm(root)
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def allowed_already(path: str) -> bool:
    """Whether ``path`` needs no question: it is the chat's own, or the user chose it."""
    norm = _norm(path)
    chat = _CHAT_FILES.get(current_context().conversation_id, ())
    return _in_project(norm) or norm in _state().get(_USER_FILES_KEY, ()) or norm in chat


def _shown(text: str) -> str:
    """``text`` with the characters nobody can see on screen written out: they can disguise a path."""
    try:
        from .review_dialog import visible
    except Exception:  # noqa: BLE001 - no Qt: nothing is shown either
        return text
    return visible(text).replace("\n", "\u27e8U+000A\u27e9")


def _question(mode: str, path: str, what: str) -> tuple[str, str]:
    """(text, informative) of the dialog."""
    line = f"\n• {_shown(path)}"
    if mode == READ:
        return (f"Oscar wants to open a file you did not attach to this chat:{line}",
                "What Oscar reads in it (names, sizes, shapes) goes to the AI model you chat with.")
    if mode == SAVE:
        replaces = "This replaces the file that is there now." if os.path.exists(path) else ""
        return f"Oscar wants to save the document outside its project folder:{line}", replaces
    if mode == EXPORT:
        return f"Oscar wants to export files into a folder outside its project folder:{line}", ""
    return (f"Oscar wants {_shown(what) or 'an object'} to use this file or folder:{line}",
            "FreeCAD can read it, and write to it, each time the document is recalculated.")


def gate(path: str, mode: str, tool: str, *, what: str = "") -> str:
    """Ask the user about ``path`` when they have to be asked; ``""`` when the tool may use it, else the model-facing
    refusal. ``mode`` is READ, SAVE, EXPORT or USE (``what`` then names the object and property)."""
    from .turnlog import log_event

    def log(decision: str) -> None:
        log_event("file_permission", tool=tool, mode=mode, decision=decision)   # never the path

    if allowed_already(path):
        return ""
    if _replaying.get():
        log("allow_recorded_step")
        return ""
    if codeguard.env_override():
        log("allow_env_override")
        return ""
    answers = _state().setdefault(_ANSWERS_KEY, {})
    key = (mode, _norm(path))
    if key in answers:
        log("deny_cached_turn" if answers[key] else "allow_cached_turn")
        return answers[key]
    shown = real_path(path)
    text, informative = _question(mode, shown, what)
    yes, no = _BUTTONS[mode]
    answer = netguard.ask_user(
        _TITLES[mode], text, informative=informative,
        choices=(netguard.Choice("allow", yes, "YesRole"), netguard.Choice("deny", no, "RejectRole")),
        default="deny", object_name="oscarFileApproval", op="file_permission")
    if answer == "allow":
        log("allow")
        answers[key] = ""
        return ""
    if answer in (netguard.NO_QT, netguard.NO_HUMAN):
        log("deny_console")
        return (f"{tool}: using '{path}' needs the user's approval and nobody can be asked in this session, so nothing was "
                f"done; {_INSTEAD[mode]}.")
    if answer == "deny":
        log("deny")
        why = f"the user declined the use of '{path}'"
    else:
        log("deny_no_answer")
        why = f"nobody answered the question about '{path}'"
    answers[key] = f"{tool}: {why}, so nothing was done. Do not ask for this path again in this turn; {_INSTEAD[mode]}."
    return answers[key]


def with_files(tool: str, run: Any) -> dict:
    """``run(allowed)`` for an engine call that sets properties, where ``allowed`` holds the files it may set.

    A call that wants to set others changes nothing and returns them as ``needs_files`` (``[(path, "Object.Property")]``).
    The user is then asked about each one, and the call runs again with those they allowed; a refusal is returned as the
    call's ``error``."""
    result = run(frozenset())
    needed = result.get("needs_files") if isinstance(result, dict) else None
    if not needed:
        return result
    for path, what in needed:
        refusal = gate(path, USE, tool, what=what)
        if refusal:
            return {"success": False, "error": refusal}
    return run(frozenset(path for path, _what in needed))
