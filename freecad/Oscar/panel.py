"""The Oscar chat panel — a dock widget beside the 3D view.

Pure QtWidgets (the application bundles no QtWebEngine). The conversation is
kept as render blocks and re-rendered as rich text with a light markdown
subset; streaming text updates are throttled through a timer so a fast token
stream does not re-render per chunk.

Layout: ``panel_render`` holds every pure (Qt-free) piece of presentation
logic (markdown, plan strip, step rows, heartbeat, badges, ``TurnView``),
``panel_blocks`` the ``Block`` / ``Step`` objects and the log browser,
``panel_session`` the task chats and their per-chat build state (Project,
plan, restore card), ``panel_turn`` what the worker's signals do to the screen
(plan strip, step rows, heartbeat, artifacts strip, outcome, Build Summary),
``panel_anchors`` every link, ``panel_revert`` the turn revert (undo stack, checkpoint
fallback), ``panel_rewind`` the per-step rewind and ``panel_follow`` follow-the-build;
this module is the widget itself and re-exports their public names.

Shell (2026-11-16 redesign): one compact header row (logo, chat selector, new /
delete chat, project folder, account badge, overflow menu, settings) over a
QTabWidget with exactly three pages — Chat (transcript, pinned plan strip, heartbeat,
question bar, composer), Parameters and Logs. The two side pages mount their own
modules defensively (``panel_tabs.make_params_tab`` / ``make_timeline_tab``:
``panel_params.ParamsTab`` / ``panel_timeline.TimelineTab``, with built-in fallbacks so a
missing module never crashes); the chat page mounts ``panel_questions.QuestionsBar``
below the transcript the same way (``_mount_questions_bar``). There is no Summary page.

Widgets located by object name (GUI tests): ``oscarLog``, ``oscarPlanStrip``,
``oscarArtifactsStrip``, ``oscarHeartbeat``, ``oscarStopButton``, ``oscarPauseButton``,
``oscarActNowButton``, ``oscarMenuButton`` (header menu with the ``oscarFollowAction`` toggle),
``oscarAccountBadge`` (the OriginShape account badge, menu ``oscarAccountMenu``);
header buttons ``oscarLogoLabel``, ``oscarChatSelector``, ``oscarNewChatButton``,
``oscarDeleteChatButton``, ``oscarFolderButton``,
``oscarSettingsButton``; the composer's ``oscarComposer`` / ``oscarSendButton`` /
``oscarCredits`` and the tabs widget ``oscarTabs``.

The OriginShape account: the badge before ⚙ reads *Sign in* / *42 credits* / *0 credits* (warning colour) /
*Waitlist* and carries the account menu; it shows for the account profile or a sign-in. Its state comes from the
process-wide ``settings_ui.AccountHub`` (``on_change`` of the sign-in plus a coalesced background ``/v1/me``), refreshed
when the panel opens, on a profile change, after Settings closes, at the end of a turn and on sign-in; nothing here
touches the network. The send gate uses local facts only: the account profile without a sign-in gets the onboarding
card instead of a turn, a waitlisted account (fresh snapshot) the waitlist card, an account that has not accepted the
current Terms the consent card and prompt (``consent_gui``, which also asks once after a sign-in); everything else goes
to the server, which decides about credits. A failed turn's ``account_problem`` (``AgentWorker``) shows the matching
card instead of the raw provider error, and when the turn's very first request failed the typed message goes back to
the input. While the user shares their chats, OriginShape gets a copy of each finished turn, whichever AI answered it
(``panel_turn._record_turn``, ``freecad.Oscar.records``).

Dock geometry follows the Help workbench pattern: persisted into user
parameters on dockLocationChanged, restored on creation, deduplicated by
objectName via findChild.
"""

import base64
import copy
import html
import os
import re
import threading
import time
import weakref

import FreeCAD as App
import FreeCADGui as Gui
from PySide import QtCore, QtGui, QtWidgets

from . import __version__
from . import attachments as _attach
from . import consent_gui, data_consent, data_consent_gui, panel_chats, paths
from . import panel_theme as _theme
from . import params as _params
from . import profile_gate as _profile_gate
from . import provider_keys as _provider_keys
from . import settings_sync as _settings_sync
from . import settings_ui
from .agent import AgentWorker
from .auth import consent as _consent
from .panel_anchors import AnchorMixin
from .panel_blocks import (  # noqa: F401 - re-exported: tests and gui_smoke import these from freecad.Oscar.panel
    _BLOCK_SEQ, _DETAIL_LIMIT, Block, LogBrowser, Step, ThumbCache, _accent, _font_size, _fg, _muted, _text_color)
from .panel_follow import FollowMixin
from .panel_render import (  # noqa: F401 - md_to_html stays importable from freecad.Oscar.panel
    _account_snapshot, account_balance, classify_file_link, md_to_html, TurnView, account_badge,
    account_card, account_menu, on_trial)
from .panel_revert import RevertMixin
from .panel_rewind import RewindMixin
from .panel_session import WELCOME, SessionMixin  # noqa: F401 - WELCOME stays importable from freecad.Oscar.panel
from .panel_turn import _GENERIC_STATUS, TurnMixin  # noqa: F401
from .providers import Message

DOCK_OBJECT_NAME = "OscarPanel"
_QUIT_WAIT_MS = 4000   # how long ``aboutToQuit`` waits for a running turn to end
_WAITLIST_FRESH_S = 300.0   # the send gate believes a "waitlisted" snapshot this young; the server decides after that
# The controlled dock size (fixed panel, internally scrollable chat): minimums keep a small or
# bottom-docked panel usable, the default sets the floating size. Docked areas keep managing the
# geometry — chat content never does (the question bar and every tab page are hint-bounded).
DOCK_MIN_WIDTH = 340
DOCK_MIN_HEIGHT = 360
DOCK_DEFAULT_WIDTH = 400
DOCK_DEFAULT_HEIGHT = 600


# ---------------------------------------------------------------------------
# The panel


def _scroll_target_for(value: int, maximum: int, tol: int = 8):
    """What the chat log should hold on to after the user moves the scrollbar: ``None`` = stay glued to the end
    (streaming follows), otherwise the pixel offset to keep."""
    return None if value >= maximum - tol else value


_STATIC_MUTATING = frozenset({
    "create_object", "edit_object", "delete_object", "import_file",
    "insert_part_from_library", "execute_code", "apply_feature_plan",
    "reapply_plan_feature", "run_fem_analysis",
})


def _workspace_message_id(workspace) -> str:
    """The OriginShape workspace message a connect-mode turn answers (its ``GuiTurn``'s job), or ""."""
    job = getattr(getattr(workspace, "turn", None), "job", None)
    return str(getattr(job, "message_id", "") or "")


def _mutating_tool_names() -> set[str]:
    """Tools whose success means the MODEL changed: the registry's ``mutating_names()`` when the tool
    registry offers it, always including the historical static list."""
    names = set(_STATIC_MUTATING)
    try:
        from . import tools as _tools

        names |= set(getattr(_tools, "mutating_names", lambda: ())())
    except Exception:
        pass
    return names


class _ModelCatalogSignals(QtCore.QObject):
    loaded = QtCore.Signal(int, str, object, str)


class _ModelCatalogJob(QtCore.QRunnable):
    """Fetch one provider's model catalog away from FreeCAD's GUI thread."""

    def __init__(self, generation: int, profile, signals):
        super().__init__()
        self.generation = generation
        self.profile = profile
        self.signals = signals

    def run(self):
        try:
            from .providers import list_models

            models, error = list_models(self.profile)
            self.signals.loaded.emit(self.generation, self.profile.name, models or [], str(error or ""))
        except Exception as exc:  # noqa: BLE001 - provider metadata is untrusted UI input
            self.signals.loaded.emit(self.generation, self.profile.name, [], f"{type(exc).__name__}: {exc}")


# Every OscarPanel ever built, newest last (weak: a destroyed panel drops out). The question
# surfaces (``tools_ask.surface``, ``netguard.panel_surface``) belong to the newest panel; when that
# one is destroyed they fall back to the previous one whose C++ widget is still alive — the Python
# wrapper of a deleted widget can outlive it, so a live weakref alone proves nothing.
_LIVE_PANELS: "list[weakref.ref]" = []


def _panel_alive(panel) -> bool:
    try:
        import shiboken6

        return bool(shiboken6.isValid(panel))
    except Exception:  # noqa: BLE001 - without shiboken: a deleted Qt widget raises on any call
        try:
            panel.objectName()
            return True
        except RuntimeError:
            return False


def _previous_living_panel(dying) -> "OscarPanel | None":
    for ref in reversed(_LIVE_PANELS):
        panel = ref()
        if panel is not None and panel is not dying and _panel_alive(panel):
            return panel
    return None


class OscarPanel(SessionMixin, TurnMixin, AnchorMixin, RevertMixin, RewindMixin, FollowMixin, QtWidgets.QWidget):
    """Chat content of the dock; the dock wrapper lives below."""

    # netguard's permission-wait announcements (any thread → GUI thread)
    _netguard_wait = QtCore.Signal(bool)
    # Tools whose success means the MODEL changed — after these the viewport refreshes so the user watches
    # the part take shape piece by piece (a human draws layer by layer; a single end-of-turn reveal reads as
    # "everything dumped at once"). Derived from the tool registry (``tools.mutating_names()``) plus the
    # historical static list.
    _MUTATING_TOOLS = _mutating_tool_names()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.blocks: list[Block] = []
        self.history: list[Message] = []
        self.worker: AgentWorker | None = None
        self._stream_buffer = ""
        self._current: Block | None = None
        self._dirty = False
        self._welcome: Block | None = None
        self._status = ""  # "Thinking…" / "Running x…" while a turn is live
        self._status_dots = 0
        self._turn_card: Block | None = None  # this turn's process card
        self._turn_snapshot: dict = {}  # doc undo depths before the turn
        self._turn_used_cad = False  # any successful CAD tool ran this turn
        self._paused = False
        self._building = False  # the user message is being assembled (a PDF is read on a helper thread)
        self._active_step: Step | None = None
        self._tool_t0 = 0.0
        self._turn_mutated = False  # a mutating tool succeeded this turn (gates "revert changes")
        self._queued_blocks: list[Block] = []  # steered user bubbles waiting for delivery
        self._init_follow()  # follow-the-build preference and camera bookkeeping (panel_follow)
        self._init_turn_state()  # TurnView, plan / artifacts strips, thumbnails (panel_turn)
        self._frag_cache: dict[int, tuple[tuple, str]] = {}  # bid -> (signature, html) of settled blocks
        self._frag_style = ("", "")
        self._rendered_chat_items: list[tuple[int, tuple, str, int]] = []
        # Scroll bookkeeping across setHtml (Qt lays long documents out lazily, so the scroll range
        # keeps growing for a few ms after setHtml): see _render / _on_range_changed.
        self._scroll_mode = ""      # "" | "follow" (stay at the bottom) | "hold" (return to _scroll_target)
        self._scroll_target = 0
        self._scroll_set = 0        # the value this code last set; a different value means the user moved
        self._scroll_blocks = None  # the chat (blocks list) the scroll state belongs to
        # Task chats: multiple conversations, switchable, persisted. The
        # live session's history IS self.history; the worker holds that
        # list object for the whole turn, and _turn_session keeps the
        # running turn's writes in its own chat while another is shown.
        self.sessions: list[dict] = []
        self._session_loading = False
        # Facts the model must learn with the next message (e.g. the user
        # reverted a turn — otherwise it would keep building on objects
        # that no longer exist). Kept PER SESSION (see ``_pending_notes``).
        self._orphan_notes: list[str] = []
        # The per-chat ``pending`` attachments and ``_carry_images`` (both panel_session properties) need a
        # home before the first chat is activated / after the last one is gone:
        self._orphan_pending: list[str] = []
        self._orphan_carry_images: list[str] = []
        self._profiles: list = []
        self._model_catalogs: dict[str, dict] = {}
        self._catalog_generation = 0
        self._catalog_jobs = {}

        self._build_ui()
        self._init_tabs()          # the Chat / Parameters / Logs pages live in the tab shell
        self._register_question_surface()
        self._register_ask_surface()
        self._register_netguard_hook()
        self._register_quit_hook()
        self._init_account()
        self._init_settings_sync()
        self._append_empty_state()
        self._init_project_links()
        self._load_sessions()
        self._render()
        self._init_workspace()

    def _init_project_links(self) -> None:
        """Paths inside an Oscar project read as an "Oscar project" link in the chat, never the full folder."""
        try:
            from . import project_paths

            project_paths.install()
        except Exception as e:  # noqa: BLE001 - the chat still renders, with plain paths
            self._log_panel_error("project_links", e)

    def _init_workspace(self) -> None:
        """Connect mode (``freecad.Oscar.connect_gui``): with its setting on, the OriginShape workspace's tasks run in this
        panel. Created after the netguard hook, which it wraps. A failure here never keeps the panel from opening."""
        self._workspace = None
        try:
            from .connect_gui import WorkspaceConnector

            self._workspace = WorkspaceConnector(self)
        except Exception as e:  # noqa: BLE001
            self._log_panel_error("workspace", e)

    def _register_netguard_hook(self):
        """While a network-permission dialog is pending, the status line
        must say WHY the turn is paused — a silent spinner for two minutes
        reads as a hang (that is exactly how the first permission request
        was lost).

        netguard announces from the agent's WORKER thread; widgets may only
        be touched on the GUI thread, so the hook just emits a signal (a
        queued, thread-safe hop) and the slot updates the status."""
        self._netguard_wait.connect(self._on_netguard_wait)
        try:
            from . import netguard

            netguard.on_permission_wait = self._netguard_wait.emit
        except Exception:
            pass

    def _register_quit_hook(self) -> None:
        """Quitting while a turn runs must not destroy a running ``QThread`` ("QThread: Destroyed while thread is
        still running" aborts the process): ``aboutToQuit`` stops the workers first."""
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown)

    def _shutdown(self) -> None:
        """The application is quitting (``aboutToQuit``): stop connect mode, ask the running turn to stop and give its
        thread a few seconds to end (it polls its stop flag between provider chunks and tool calls). Never raises."""
        try:   # stop being the question surface so nothing waits on a dying panel
            from . import netguard as _netguard

            surface = getattr(_netguard, "panel_surface", None)
            if surface is not None and getattr(surface, "__self__", None) is self:
                _netguard.panel_surface = None
        except Exception:  # noqa: BLE001
            pass
        try:   # release every ask_user waiter and stop being its surface
            from . import askuser as _askuser
            from . import tools_ask as _tools_ask

            surface = getattr(_tools_ask, "surface", None)
            if surface is not None and getattr(surface, "__self__", None) is self:
                _tools_ask.surface = None
            _askuser.REGISTRY.shutdown()
        except Exception:  # noqa: BLE001
            pass
        workspace = getattr(self, "_workspace", None)
        if workspace is not None:
            try:
                workspace.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._shutdown_workers(_QUIT_WAIT_MS)

    def _shutdown_workers(self, timeout_ms: int = _QUIT_WAIT_MS) -> None:
        """Stop and join the agent thread. A QThread still running when Qt tears down aborts the
        whole process ("QThread: Destroyed while thread is still running"), so a quit mid-turn would crash instead
        of exiting.

        A paused turn is released first (it only polls the flag it holds, and ``resume`` is idempotent), then told to
        stop. A worker with ``isRunning`` is joined in short slices while the GUI event loop keeps running: tool
        calls hop to the GUI thread through a queued signal (cad/dispatch.py), so a blocking ``wait`` here would
        leave a worker that sits in one stuck for the whole dispatch timeout. A worker that cannot be polled gets one
        blocking ``wait``. Never raises: a destroyed C++ thread object (``RuntimeError``) or any other failure of one worker is
        tolerated, the quit goes on."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        # snapshot: pumping events below can deliver _on_turn_finished, which clears the panel's own references
        for worker in (getattr(self, "worker", None),):
            if worker is None:
                continue
            try:
                resume = getattr(worker, "resume", None)
                if resume is not None:
                    resume()   # also cancels a pause that was requested but not yet reached
                worker.stop()
                running = getattr(worker, "isRunning", None)
                if running is None:
                    worker.wait(timeout_ms)
                    continue
                while running() and time.monotonic() < deadline:
                    QtWidgets.QApplication.processEvents()
                    worker.wait(50)
                if running():
                    App.Console.PrintWarning("Oscar: a worker thread did not stop before quit\n")
            except RuntimeError:
                pass  # the C++ thread object is already gone
            except Exception as e:  # noqa: BLE001 - the application is going away anyway
                log = getattr(self, "_log_panel_error", None)
                if callable(log):
                    log("shutdown", e)

    def _on_netguard_wait(self, waiting: bool):
        if waiting:
            self._set_status("Waiting for your approval — see the "
                             "Oscar permission dialog…")
        else:
            self._set_status("Working…")

    # -- UI construction ---------------------------------------------------

    def _build_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        # Header (shell redesign): one compact row — logo, chat selector, new / delete chat,
        # project folder, account badge, overflow menu, settings. The ⋯ menu
        # keeps every historical action (clear / search / exports …); the hidden buttons
        # stay as attributes so tests and muscle memory keep working.
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(3)
        self.subtitle = QtWidgets.QLabel("")   # the "Oscar x.y is out" link — shown only when it applies
        self.subtitle.setTextFormat(QtCore.Qt.RichText)
        self.subtitle.setTextInteractionFlags(QtCore.Qt.LinksAccessibleByMouse)
        self.subtitle.linkActivated.connect(lambda _link: self._on_account_action("download"))
        self.subtitle.hide()
        logo_source = QtGui.QPixmap(paths.icon("OscarMark.png"))
        logo_pixmap = (logo_source.scaled(26, 26, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
                       if not logo_source.isNull() else None)
        self.logo_label = QtWidgets.QLabel()
        self.logo_label.setObjectName("oscarLogoLabel")
        if logo_pixmap is not None and not logo_pixmap.isNull():
            self.logo_label.setPixmap(logo_pixmap)
        else:   # no SVG icon plugin (headless): the compact wordmark stands in
            self.logo_label.setText("Oscar")
        self.logo_label.setToolTip(f"Oscar {__version__} — the FreeCAD building copilot")
        header.addWidget(self.logo_label)
        self.chat_combo = QtWidgets.QComboBox()
        self.chat_combo.setObjectName("oscarChatSelector")
        self.chat_combo.setMinimumWidth(90)
        self.chat_combo.setToolTip("Task chats — switch between separate "
                                   "conversations")
        self.chat_combo.activated.connect(self._on_chat_picked)
        header.addWidget(self.chat_combo, 1)
        self.new_chat_btn = QtWidgets.QToolButton()
        self.new_chat_btn.setObjectName("oscarNewChatButton")
        self.new_chat_btn.setText("＋")
        self.new_chat_btn.setToolTip("New chat (fresh task context)")
        self.new_chat_btn.clicked.connect(self._new_chat)
        header.addWidget(self.new_chat_btn)
        clear_chat_btn = QtWidgets.QToolButton()
        clear_chat_btn.setText("🗑")
        clear_chat_btn.setToolTip("Clear this chat's messages (the chat itself stays)")
        clear_chat_btn.clicked.connect(self._clear_chat)
        clear_chat_btn.hide()
        self.clear_chat_btn = clear_chat_btn
        self.del_chat_btn = QtWidgets.QToolButton()
        self.del_chat_btn.setObjectName("oscarDeleteChatButton")
        self.del_chat_btn.setText("🗑")
        self.del_chat_btn.setToolTip("Delete this chat")
        self.del_chat_btn.clicked.connect(self._delete_chat)
        header.addWidget(self.del_chat_btn)
        self.folder_btn = QtWidgets.QToolButton()
        self.folder_btn.setObjectName("oscarFolderButton")
        self.folder_btn.setText("📁")
        self.folder_btn.setToolTip("Open the project folder of this chat")
        self.folder_btn.clicked.connect(
            lambda: self._on_anchor_text("oscar://artifact/open-dir"))
        header.addWidget(self.folder_btn)

        # The OriginShape account: "Sign in" / "42 credits" / "0 credits" / "Waitlist", with the account menu
        self.account_btn = QtWidgets.QToolButton()
        self.account_btn.setObjectName("oscarAccountBadge")
        self.account_btn.setAutoRaise(True)
        self.account_btn.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.account_menu = QtWidgets.QMenu(self.account_btn)
        self.account_menu.setObjectName("oscarAccountMenu")
        self.account_btn.setMenu(self.account_menu)
        self.account_btn.hide()           # shown for the account profile or a sign-in (_apply_account_state)
        header.addWidget(self.account_btn)

        menu_btn = QtWidgets.QToolButton()
        menu_btn.setObjectName("oscarMenuButton")
        menu_btn.setText("⋯")
        menu_btn.setToolTip("Panel options")
        menu_btn.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.header_menu = QtWidgets.QMenu(menu_btn)
        self.header_menu.setObjectName("oscarHeaderMenu")
        self.follow_action = self.header_menu.addAction("Follow the build")
        self.follow_action.setObjectName("oscarFollowAction")
        self.follow_action.setCheckable(True)
        self.follow_action.setChecked(self._follow_build)
        self.follow_action.setToolTip("Highlight what each step creates and keep the model framed, "
                                      "unless you moved the camera")
        self.follow_action.toggled.connect(self._set_follow_build)
        self.header_menu.addSeparator()
        rename_action = self.header_menu.addAction("Rename chat…")
        rename_action.setObjectName("oscarRenameChatAction")
        rename_action.triggered.connect(lambda _checked=False: panel_chats.rename(self))
        search_action = self.header_menu.addAction("Search chats…")
        search_action.setObjectName("oscarSearchChatsAction")
        search_action.setToolTip("Find a chat by its title, what you asked or what Oscar answered")
        search_action.triggered.connect(lambda _checked=False: panel_chats.search(self))
        self.header_menu.addSeparator()
        self.header_menu.addAction("Clear this chat…").triggered.connect(
            lambda _checked=False: self._clear_chat())
        self.header_menu.addAction("Delete this chat…").triggered.connect(
            lambda _checked=False: self._delete_chat())
        self.header_menu.addSeparator()
        self.header_menu.addAction("Open project folder").triggered.connect(
            lambda _checked=False: self._on_anchor_text("oscar://artifact/open-dir"))
        self.header_menu.addAction("Exports folder").triggered.connect(
            lambda _checked=False: self._on_anchor_text("oscar://artifact/open-exports"))
        self.header_menu.addSeparator()
        self.header_menu.addAction("Settings…").triggered.connect(
            lambda _checked=False: self._open_settings())
        menu_btn.setMenu(self.header_menu)
        header.addWidget(menu_btn)
        self.settings_btn = QtWidgets.QToolButton()
        self.settings_btn.setObjectName("oscarSettingsButton")
        self.settings_btn.setText("⚙")
        self.settings_btn.setToolTip("Settings — profiles, account, permissions")
        self.settings_btn.clicked.connect(lambda: self._open_settings())
        header.addWidget(self.settings_btn)
        root.addLayout(header)

        # The flow widgets (plan strip, artifacts strip, heartbeat row) are built once;
        # the plan strip is PINNED at the top of the Chat page (the only page that shows
        # it — the Summary page is gone), then the tab shell with exactly one visible
        # page (Chat / Parameters / Logs).
        self._build_flow_widgets()
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setObjectName("oscarTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        chat_page = QtWidgets.QWidget()
        chat_layout = QtWidgets.QVBoxLayout(chat_page)
        chat_layout.setContentsMargins(0, 4, 0, 0)
        chat_layout.setSpacing(4)
        self._chat_page = chat_page

        # Pinned plan strip, then the transcript
        chat_layout.addWidget(self.plan_strip)

        # Chat log
        self.log = LogBrowser()
        self.log.setObjectName("oscarLog")
        self.log.setOpenLinks(False)  # every anchor goes through _on_anchor (web / file links via QDesktopServices)
        self.log.setOpenExternalLinks(False)
        self.log.anchorClicked.connect(self._on_anchor)
        self.log.verticalScrollBar().rangeChanged.connect(self._on_range_changed)
        chat_layout.addWidget(self.log, 1)
        chat_layout.addWidget(self.artifacts_strip)
        chat_layout.addWidget(self.heartbeat_row)
        # The chat question bar (seam: panel_questions.QuestionsBar, below the transcript,
        # above the composer; a hidden placeholder while that module is absent)
        chat_layout.addWidget(self._mount_questions_bar())

        # Pending attachments (chips; hidden while empty)
        self.attach_bar = QtWidgets.QWidget()
        attach_layout = QtWidgets.QHBoxLayout(self.attach_bar)
        attach_layout.setContentsMargins(0, 0, 0, 0)
        attach_layout.setSpacing(4)
        self.attach_bar.hide()
        chat_layout.addWidget(self.attach_bar)

        # Input area: the composer (UI redesign) — one recessed frame that lights its border
        # on focus, holding the auto-expanding text edit and the controls row.
        input_frame = QtWidgets.QFrame()
        input_frame.setObjectName("oscarComposer")
        input_box = QtWidgets.QVBoxLayout(input_frame)
        input_box.setContentsMargins(8, 5, 8, 5)
        input_box.setSpacing(3)
        self.input_frame = input_frame

        self.input = QtWidgets.QPlainTextEdit()
        self.input.setPlaceholderText(
            "Ask Oscar… (Enter to send · Shift+Enter for a new line · Esc stops)"
        )
        self.input.setFixedHeight(38)
        self.input.setMinimumHeight(38)
        self.input.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.input.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self._grow_input)
        input_box.addWidget(self.input)

        controls = QtWidgets.QHBoxLayout()
        controls.setSpacing(6)
        self.attach_btn = QtWidgets.QToolButton()
        self.attach_btn.setObjectName("oscarAttachButton")
        self.attach_btn.setText("📎")
        self.attach_btn.setToolTip(
            "Attach files for Oscar — images (the model sees them), text/CSV/JSON "
            "(inlined into the prompt), STEP/STL/DXF/FCStd… (imported as geometry)"
        )
        self.attach_btn.clicked.connect(self._pick_files)
        controls.addWidget(self.attach_btn)

        # Prompt templates (inserted into the input — copyable & editable
        # before sending). The parametric one is the canonical
        # feature-tree build request; "revert & re-run" redoes the last
        # build cleanly with it.
        self.templates_btn = QtWidgets.QToolButton()
        self.templates_btn.setText("📋")
        self.templates_btn.setToolTip("Prompt templates — click to insert "
                                      "into the input")
        self.templates_btn.clicked.connect(self._show_templates)
        controls.addWidget(self.templates_btn)

        self.profile_button = QtWidgets.QToolButton()
        self.profile_button.setObjectName("oscarProfileSelector")
        self.profile_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.profile_button.setToolButtonStyle(QtCore.Qt.ToolButtonTextOnly)
        self.profile_menu = QtWidgets.QMenu(self.profile_button)
        self.profile_menu.aboutToShow.connect(self._rebuild_profile_menu)
        self.profile_button.setMenu(self.profile_menu)
        self.profile_button.setMaximumWidth(126)
        controls.addWidget(self.profile_button)

        self.model_button = QtWidgets.QToolButton()
        self.model_button.setObjectName("oscarModelSelector")
        self.model_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.model_button.setToolButtonStyle(QtCore.Qt.ToolButtonTextOnly)
        self.model_menu = QtWidgets.QMenu(self.model_button)
        self.model_menu.aboutToShow.connect(self._rebuild_model_menu)
        self.model_button.setMenu(self.model_menu)
        self.model_button.setMaximumWidth(140)
        self.model_label = self.model_button   # compatibility for the workspace's temporary model display
        controls.addWidget(self.model_button)
        # Credit balance of the signed-in account (display only — the badge and Settings
        # keep the full account surface). Hidden when there is nothing to show.
        self.credits_label = QtWidgets.QLabel("")
        self.credits_label.setObjectName("oscarCredits")
        self.credits_label.setStyleSheet(f"color:{_muted()};font-size:small;"
                                         f"font-family:Consolas,monospace;")
        self.credits_label.hide()
        controls.addWidget(self.credits_label)

        # The trailing Send/Stop toggle: one slot, two widgets. Idle → ➤ Send; while a
        # turn runs → ■ Stop (same effect as Esc). Pause/Resume lives in the heartbeat row.
        self.stop_btn = QtWidgets.QPushButton("■")
        self.stop_btn.setObjectName("oscarStopButton")
        self.stop_btn.setFixedWidth(34)
        self.stop_btn.setToolTip("Stop the running turn (Esc)")
        self.stop_btn.clicked.connect(self._stop)
        self.stop_btn.hide()
        controls.addWidget(self.stop_btn)

        self.send_btn = QtWidgets.QPushButton("➤")
        self.send_btn.setObjectName("oscarSendButton")
        self.send_btn.setFixedWidth(34)
        self.send_btn.setToolTip("Send (Enter)")
        self.send_btn.clicked.connect(self._on_flow_button)
        controls.addWidget(self.send_btn)
        input_box.addLayout(controls)
        chat_layout.addWidget(input_frame)

        # Parameters and Logs pages (shell redesign) — _init_tabs mounts them through the
        # seam factories (panel_params / panel_timeline, with built-in fallbacks)
        self._params_page = QtWidgets.QWidget()
        self._logs_page = QtWidgets.QWidget()
        self.tabs.addTab(chat_page, "Chat")
        self.tabs.addTab(self._params_page, "Parameters")
        self.tabs.addTab(self._logs_page, "Logs")
        root.addWidget(self.tabs, 1)

        # Esc stops a running turn from ANYWHERE in the panel (the input's own
        # key filter only saw it while the input had focus). Enabled only
        # while busy, so an idle Esc still reaches the rest of the app.
        shortcut_cls = getattr(QtGui, "QShortcut", None) or getattr(QtWidgets, "QShortcut")
        self._esc_shortcut = shortcut_cls(QtGui.QKeySequence(QtCore.Qt.Key_Escape), self)
        self._esc_shortcut.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self._stop)
        self._esc_shortcut.setEnabled(False)

        # Throttled re-render while streaming
        self._render_timer = QtCore.QTimer(self)
        self._render_timer.setInterval(100)
        self._render_timer.timeout.connect(self._flush_render)

        # Animated status dots while a turn is live (Thinking… / Running…)
        self._status_timer = QtCore.QTimer(self)
        self._status_timer.setInterval(450)
        self._status_timer.timeout.connect(self._tick_status)

        self._reload_profiles()

    # -- profile / settings --------------------------------------------------

    def _reload_profiles(self):
        old = {p.name: p for p in self._profiles}
        old_default = getattr(self, "_profile_default_name", _params.active_profile_name())
        self._profiles, self._profiles_read = _params.load_profiles_checked()
        fresh = {p.name: p for p in self._profiles}
        new_default = _params.active_profile_name()
        for session in getattr(self, "sessions", []):
            if not session.get("profile_selection_explicit") and session.get("profile_name") in ("", old_default):
                default_profile = fresh.get(new_default)
                if default_profile is not None:
                    session["profile_name"] = new_default
                    session["model"] = default_profile.model
                    previous = configured = default_profile
                else:
                    previous = configured = None
            else:
                previous = old.get(str(session.get("profile_name") or ""))
                configured = fresh.get(str(session.get("profile_name") or ""))
            if (not session.get("profile_selection_explicit") and previous is not None and configured is not None
                    and session.get("model") == previous.model):
                session["model"] = configured.model
                if session.get("history"):
                    try:
                        from . import chats as _chats

                        _chats.save(session)
                    except Exception as exc:  # noqa: BLE001 - settings refresh must still update the visible selector
                        self._log_panel_error("profile_persist", exc)
        self._profile_default_name = new_default
        self._catalog_generation += 1
        self._model_catalogs = {}
        self._refresh_model_selector()
        self._refresh_account()

    def _model_catalog_loaded(self, generation: int, name: str, models, error: str) -> None:
        self._catalog_jobs.pop((generation, name), None)
        if generation != self._catalog_generation or not any(p.name == name for p in self._profiles):
            return
        from .panel_models import catalog_models

        self._model_catalogs[name] = {"models": catalog_models(models), "error": error, "loading": False}
        self._refresh_model_selector()
        if self.profile_menu.isVisible():
            self._rebuild_profile_menu()
        if self.model_menu.isVisible():
            self._rebuild_model_menu()

    def _fetch_profile_catalog(self, profile) -> None:
        key = (self._catalog_generation, profile.name)
        if key in self._catalog_jobs:
            return
        if not data_consent.allowed(data_consent.service_for(profile)):   # opening a menu never asks for it
            self._model_catalogs[profile.name] = {"models": [], "error": "Oscar asks you before it contacts this service",
                                                  "loading": False, "asks": True}
            return
        self._model_catalogs[profile.name] = {"models": [], "error": "Loading model catalog…", "loading": True}
        signals = _ModelCatalogSignals(self)
        signals.loaded.connect(self._model_catalog_loaded)
        job = _ModelCatalogJob(self._catalog_generation, copy.deepcopy(profile), signals)
        self._catalog_jobs[key] = job
        QtCore.QThreadPool.globalInstance().start(job)

    def _chat_profile(self, session=None):
        """The selected profile/model for one chat, isolated from other chat sessions."""
        profiles = self._profiles or list(_params.load_profiles())
        session = session if session is not None else self._current_session()
        name = str((session or {}).get("profile_name") or _params.active_profile_name())
        from .panel_models import selected_profile

        profile = selected_profile(profiles, name) or _params.active_profile()
        if profile is None:
            return None
        profile = copy.deepcopy(profile)
        if session is not None:
            before = (session.get("profile_name"), session.get("model"))
            if not session.get("profile_name") or session.get("profile_name") != profile.name:
                session["profile_name"] = profile.name
                session["model"] = profile.model
            profile.model = str(session.get("model") or profile.model)
            if before != (session.get("profile_name"), session.get("model")) and session.get("history"):
                self._persist_current()
        return profile

    def _refresh_model_selector(self) -> None:
        profile_button = getattr(self, "profile_button", None)
        model_button = getattr(self, "model_button", None)
        if profile_button is None or model_button is None:
            return
        profile = self._chat_profile()
        idle = getattr(self, "worker", None) is None
        if profile is None:
            profile_button.setText("Choose AI service")
            profile_button.setToolTip("No AI service is chosen yet. Open Settings to choose one.")
            profile_button.setEnabled(idle)
            model_button.setText("Choose model")
            model_button.setToolTip("Choose an AI service first.")
            model_button.setEnabled(False)
            return
        catalog = self._model_catalogs.get(profile.name, {})
        models = catalog.get("models") or []
        error = str(catalog.get("error") or "")
        availability = "Listed by provider" if profile.model in models else (
            "Loading model catalog…" if catalog.get("loading") else
            ("Unavailable: " + error if error else "Not verified by provider"))
        profile_button.setEnabled(idle)
        profile_button.setText(profile.name)
        profile_button.setToolTip(f"Profile: {profile.name}\nProvider: {profile.provider}")
        model_button.setEnabled(idle)
        model_button.setText(_params.model_display_name(profile) or "Choose model")
        model_button.setToolTip(f"Profile: {profile.name}\nModel: {profile.model or 'not configured'}\n"
                                f"Provider: {getattr(profile, 'provider', '') or 'unknown'}\n"
                                f"Status: {availability}")

    def _select_chat_model(self, profile_name: str, model: str | None = None) -> None:
        from .panel_models import selected_profile

        profile = selected_profile(self._profiles, profile_name)
        session = self._current_session()
        if profile is None or session is None:
            return
        keep_model = session.get("model") if session.get("profile_name") == profile_name else ""
        session["profile_name"] = profile_name
        session["model"] = str(model if model is not None else keep_model or profile.model or "")
        session["profile_selection_explicit"] = True
        _settings_sync.request("panel", prefer="local")   # the pick, on the website too (#34)
        self._persist_current()
        self._refresh_model_selector()
        self._refresh_account()

    def _rebuild_model_menu(self) -> None:
        menu = self.model_menu
        menu.clear()
        selected = self._chat_profile()
        if selected is None:
            empty = menu.addAction("Choose a profile first")
            empty.setEnabled(False)
            return
        if self._model_catalogs.get(selected.name, {"asks": True}).get("asks"):   # not read yet, or not allowed then
            self._fetch_profile_catalog(selected)
        catalog = self._model_catalogs.get(selected.name, {})
        models = list(catalog.get("models") or [])
        error = str(catalog.get("error") or "")
        loading = bool(catalog.get("loading"))
        if selected.model and selected.model not in models:
            models.insert(0, selected.model)
        if not models:
            status = "Loading model catalog…" if loading else (error or "No models listed by provider")
            item = menu.addAction(status)
            item.setEnabled(False)
        for model in models:
            from .panel_models import model_availability

            availability = model_availability(model, catalog.get("models") or [], error)
            action = menu.addAction(f"{model} · {selected.provider} · {availability}")
            action.setCheckable(True)
            action.setChecked(selected.model == model)
            action.setToolTip(f"Model: {model}\nProvider: {selected.provider}\nStatus: {availability}")
            action.triggered.connect(lambda _checked=False, n=selected.name, m=model:
                                     self._select_chat_model(n, m))
        menu.addSeparator()
        refresh = menu.addAction("Refresh model catalogs")
        refresh.triggered.connect(self._refresh_model_catalogs)

    def _rebuild_profile_menu(self) -> None:
        menu = self.profile_menu
        menu.clear()
        selected = self._chat_profile()
        for profile in self._profiles:
            if self._model_catalogs.get(profile.name, {"asks": True}).get("asks"):   # not read yet, or not allowed then
                self._fetch_profile_catalog(profile)
            catalog = self._model_catalogs.get(profile.name, {})
            models = catalog.get("models") or []
            if catalog.get("loading"):
                count = "loading…"
            elif catalog.get("asks"):
                count = "asks before sending"
            elif catalog.get("error") and not models:
                count = "unavailable"
            else:
                count = f"{len(models)} model{'s' if len(models) != 1 else ''}"
            action = menu.addAction(f"{profile.name} — {count}")
            action.setCheckable(True)
            action.setChecked(bool(selected and selected.name == profile.name))
            action.setToolTip(f"Profile: {profile.name}\nProvider: {profile.provider}\n"
                              f"Configured model: {profile.model or 'none'}")
            action.triggered.connect(lambda _checked=False, n=profile.name: self._select_chat_model(n))
        if not self._profiles:
            menu.addAction("Choose an AI service in Settings…").triggered.connect(lambda *_: self._open_settings())
        menu.addSeparator()
        refresh = menu.addAction("Refresh model catalogs")
        refresh.triggered.connect(self._refresh_model_catalogs)

    def _forget_model_catalogs(self) -> None:
        self._catalog_generation += 1
        self._model_catalogs = {}

    def _refresh_model_catalogs(self) -> None:
        selected = self._chat_profile()
        if selected is not None:
            data_consent_gui.ask_profile(self, selected)
        self._forget_model_catalogs()
        self._rebuild_profile_menu()
        self._rebuild_model_menu()


    def _init_settings_sync(self) -> None:
        """The AI model settings follow the OriginShape account (``settings_sync``): a sync when the panel starts, and
        the picker re-read when a pull changed the profiles."""
        try:
            settings_ui.account_hub().settings_synced.connect(self._on_settings_synced)
            _settings_sync.request("start")
        except Exception as e:  # noqa: BLE001 - the panel works without the sync
            self._log_panel_error("settings_sync", e)

    def _on_settings_synced(self, payload: str = "") -> None:
        """A sync's news (GUI thread): a pull that changed the profiles shows in the picker and the model label."""
        import json

        try:
            changed = json.loads(payload or "{}").get("event") == "changed"
        except (AttributeError, TypeError, ValueError):
            changed = False
        if changed:
            try:
                self._reload_profiles()
                notice = _params.pending_notice()   # the website picked a profile this computer can't use yet
                if notice:
                    self._flash_status(notice, 12000)
            except Exception as e:  # noqa: BLE001
                self._log_panel_error("settings_sync", e)

    def _open_settings(self, account_action: str = ""):
        """The settings dialog (modal). ``account_action`` (``"signin"`` / ``"device"``) starts that sign-in at once.
        A sign-in or sign-out takes effect without Save, so a cancelled dialog refreshes the panel too."""
        dialog = settings_ui.SettingsDialog(self)
        if account_action:
            start = getattr(dialog, "start_account_action", None)
            if callable(start):
                start(account_action)
        if dialog.exec() or getattr(dialog, "account_changed", False):
            self._reload_profiles()
        else:
            self._refresh_account()
        dispose = getattr(dialog, "deleteLater", None)   # a closed dialog must not keep following the account hub
        if callable(dispose):
            dispose()

    # -- the OriginShape account ----------------------------------------------------------------------------

    def _init_account(self) -> None:
        """Follow the process-wide account hub and take its state in (no network here: the hub fetches on a daemon
        thread)."""
        self._account_ready = True
        settings_ui.account_hub().changed.connect(self._on_account_changed)
        self._refresh_account(render=False)

    def _refresh_account(self, force: bool = False, render: bool = True) -> None:
        """Bring the badge, the menu and the empty-state card up to date; the hub reads local facts at once and asks
        the server on its daemon thread (one fetch at a time; ``force`` asks even when the snapshot is young)."""
        if not getattr(self, "_account_ready", False):   # still in __init__ (_build_ui reloads the profiles)
            return
        try:
            hub = settings_ui.account_hub()
            hub.refresh(force=force)
            hub.check_updates()           # a newer Oscar? at most once a day, also for people who never sign in
        except Exception as e:  # noqa: BLE001 - the account is a nicety of the panel, never a reason for it to fail
            self._log_panel_error("account_refresh", e)
        self._apply_account_state(render=render)

    def _on_account_changed(self, _payload: str = "") -> None:
        """The hub's state changed (GUI thread): a sign-in or sign-out, a fresh account snapshot."""
        self._apply_account_state()

    def _account_state(self) -> dict:
        return dict(settings_ui.account_hub().state)

    def _apply_account_state(self, render: bool = True) -> None:
        state = self._account_state()
        try:
            profile = self._chat_profile()
        except Exception:  # noqa: BLE001 - an unreadable settings file reads as "no profile" here
            profile = None
        show = _params.is_account_profile(profile) or bool(state.get("signed_in"))
        text, tone, tooltip = account_badge(state)
        self.account_btn.setText(text)
        self.account_btn.setToolTip(tooltip)
        self.account_btn.setStyleSheet("QToolButton { color: #d9902b; font-weight: 600; }" if tone == "warn" else "")
        self._rebuild_account_menu(state)
        self.account_btn.setVisible(show)
        # The composer's compact credit chip (display only — the badge/menu hold the real account)
        snapshot = _account_snapshot(state)
        balance, held = account_balance(snapshot)
        if show and balance > 0:
            self.credits_label.setText(f"{balance:,.2f} cr")
            self.credits_label.setToolTip("Credit balance" + (f" ({held:,.2f} held by running requests)" if held else ""))
            self.credits_label.show()
        else:
            self.credits_label.hide()
        # Without the badge (your own provider), a newer Oscar shows here instead: a link to the download page.
        newer = state.get("update") in ("available", "required") and state.get("latest_version")
        self.subtitle.setText(f"<a href='oscar://account/download'>Oscar {html.escape(str(newer))} is out</a>"
                              if newer else "copilot")
        self.subtitle.setVisible(not show)
        self.subtitle.setToolTip(f"A newer Oscar is available (this is {__version__}). Click to get it."
                                 if newer else "")
        changed = self._sync_onboarding(profile, state)
        try:
            changed = consent_gui.sync(self, state) or changed   # the Terms: the card and the prompt, or neither
        except Exception as e:  # noqa: BLE001 - the prompt is never a reason for the panel to fail
            self._log_panel_error("consent", e)
        if changed and render:
            self._render()

    def _rebuild_account_menu(self, state: dict) -> None:
        menu = self.account_menu
        menu.clear()
        for action, label in account_menu(state):
            if action == "-":
                menu.addSeparator()
                continue
            entry = menu.addAction(label)
            if not action:
                entry.setEnabled(False)
                continue
            entry.setObjectName(f"oscarAccount_{action}")
            entry.triggered.connect(lambda _checked=False, a=action: self._on_account_action(a))

    def _on_account_action(self, action: str) -> None:
        """A badge menu entry or an account link: ``signin``, ``device``, ``buy``, ``subscribe``, ``manage``,
        ``waitlist``, ``download``, ``refresh``, ``consent`` (the Terms prompt), ``signout``. Pages come from the
        account's own links, never from a link's text."""
        if action in ("signin", "device"):
            self._open_settings(account_action=action)
        elif action == "consent":
            consent_gui.open_dialog(self)
        elif action in ("buy", "subscribe", "manage", "waitlist", "download"):
            links = settings_ui.account_hub().links()
            page = {"manage": "manage", "waitlist": "waitlist", "download": "download"}.get(action, "billing")
            url = links.get(page) or links.get("app") or ""
            if not url:
                if not data_consent_gui.ask_account(self):
                    return
                self._refresh_account(force=True)
                self._flash_status("Oscar does not know the OriginShape website yet: it is checking your account; try "
                                   "again in a moment.", 6000)
                return
            self._open_external(url)
        elif action == "refresh":
            if not data_consent_gui.ask_account(self):
                return
            self._refresh_account(force=True)
            self._flash_status("Checking your OriginShape account…")
        elif action == "signout":
            settings_ui.account_hub().sign_out()
            self._flash_status("Signing out of OriginShape…")

    def _onboarding_reason(self, profile, state: dict) -> str:
        """Why the empty chat should offer a choice: ``no_service`` (no profile: Oscar never picks an AI service itself),
        ``signed_out`` (the account profile, known to be signed out), ``no_key`` (an Anthropic profile without its key),
        else ``""``. Local facts only."""
        if profile is None:
            return "no_service" if self._profiles_read else ""
        if _params.is_account_profile(profile):
            known = state.get("known") and state.get("error_code") not in ("invalid_url", "insecure_url")
            return "signed_out" if known and not state.get("signed_in") else ""
        if not getattr(profile, "api_key", "") and getattr(profile, "provider", "") == "anthropic":
            return "no_key"
        return ""

    def _sync_onboarding(self, profile=None, state: dict | None = None) -> bool:
        """The onboarding card of the empty chat: added after the welcome text when ``_onboarding_reason`` asks for
        it (``profile``: the active one when None), removed when it no longer applies. Only the chat on screen carries
        it (``_activate_session`` syncs a chat again when it is shown). True when a block list changed."""
        state = self._account_state() if state is None else state
        if profile is None:
            try:
                profile = self._chat_profile()
            except Exception:  # noqa: BLE001 - an unreadable settings file reads as "no profile" here
                profile = None
        reason = self._onboarding_reason(profile, state)
        changed = False
        lists = [self.blocks] + [s.get("blocks") for s in getattr(self, "sessions", [])]
        seen: set[int] = set()
        for blocks in lists:
            if not isinstance(blocks, list) or id(blocks) in seen:
                continue
            seen.add(id(blocks))
            for block in [b for b in blocks if b.kind == Block.ACCOUNT and b.detail == "onboarding"]:
                if reason and blocks is self.blocks and getattr(block, "reason", "") == reason:
                    continue
                blocks.remove(block)
                changed = True
        welcome = self._welcome
        if reason and welcome is not None and welcome in self.blocks and not any(
                b.kind == Block.ACCOUNT and b.detail == "onboarding" for b in self.blocks):
            card = self._account_block("onboarding", reason=reason)
            self.blocks.insert(self.blocks.index(welcome) + 1, card)
            changed = True
        return changed

    def _account_block(self, kind: str, *, reason: str = "", returned: bool = False) -> Block:
        """A new (unattached) ``ACCOUNT`` block of ``kind``."""
        snapshot = settings_ui.account_hub().state.get("snapshot")
        text, actions = account_card(kind, reason=reason, returned=returned, trial=on_trial(snapshot))
        block = Block(Block.ACCOUNT, text, detail=kind)
        block.actions = actions
        block.reason = reason
        return block

    def _show_account_card(self, kind: str, *, reason: str = "", returned: bool = False) -> None:
        """Append an account card, unless the chat already ends with the same card (pressing Send again must not
        stack them)."""
        blocks = self._turn_target_blocks()
        last = blocks[-1] if blocks else None
        if last is None or last.kind != Block.ACCOUNT or last.detail != kind or getattr(last, "reason", "") != reason:
            blocks.append(self._account_block(kind, reason=reason, returned=returned))
        self._render()

    def _send_blocker(self, profile) -> str:
        """Why a send must not start a turn, from LOCAL facts only (no network): ``no_profile``, ``endpoint`` (a sync
        made the profile or changed its provider or base URL, and the user hasn't confirmed it yet), ``key`` (its key
        could not be read from the keychain), ``no_key``, ``data_consent`` (the user hasn't allowed Oscar to send data to
        this service), ``server``
        (the configured OriginShape server is refused), ``signed_out``, ``waitlisted``, ``outdated`` (this Oscar is
        older than the server's minimum version), ``consent`` (the account has not accepted OriginShape's current
        Terms: never for another provider); ``""`` lets the turn go. The
        server stays authoritative: credits are never judged here (a stale "0" must not block someone who just bought
        some), and a sign-in that is not known yet (the OS keychain is still being read) is left to the turn."""
        if profile is None:
            return "no_profile"
        code = _profile_gate.refusal(profile)[0]
        if code and code != "data_consent":
            return {"endpoint_changed": "endpoint", "key_unreadable": "key"}.get(code, code)
        if not _params.is_account_profile(profile):
            if not profile.api_key and profile.provider == "anthropic":
                return "no_key"
            return code
        state = self._account_state()
        if state.get("error_code") in ("invalid_url", "insecure_url"):
            return "server"
        if not state.get("known"):
            return code
        if not state.get("signed_in"):
            return "signed_out"
        if code:
            return code
        snapshot = state.get("snapshot") or {}
        fresh = time.time() - float(snapshot.get("fetched_at") or 0.0) < _WAITLIST_FRESH_S
        if snapshot.get("status") == "waitlisted" and fresh:
            return "waitlisted"
        # Unlike the waitlist, this is believed at any age: the server refuses a waitlisted account itself, but
        # nothing on the server enforces its minimum version, so this is the only gate. A stale "required" heals
        # at once: the card's send forces a refresh (_block_send), and so does the connect loop on each reconnect.
        if state.get("update") == "required":
            return "outdated"
        # Believed at any age too: accepting again is harmless, and the card's send refreshes the account.
        if _consent.blocks_chat(snapshot, account_profile=True):
            return "consent"
        return ""

    def _block_send(self, blocker: str, profile=None) -> None:
        """Show why the send with ``profile`` did not start a turn; the typed text and the attachments stay where they
        are."""
        if blocker == "no_profile":
            if self._profiles_read:
                self._show_account_card("onboarding", reason="no_service")
            else:
                self._append(Block.ERROR, "Oscar could not read its settings file just now (another program may have it "
                                          "open). Try again in a moment.")
                self._render()
        elif blocker in ("endpoint", "key"):
            self._append(Block.ERROR, _profile_gate.refusal(profile or _params.active_profile())[1])
            self._render()
        elif blocker == "data_consent":
            self._append(Block.ERROR, f"Not sent. {_profile_gate.refusal(profile)[1]}")
            self._render()
        elif blocker == "server":
            problem = self._account_state().get("error") or "The OriginShape server URL cannot be used."
            self._append(Block.ERROR, f"{problem} Fix the Server field in ⚙ Settings (OriginShape account).")
            self._render()
        elif blocker == "no_key":
            self._show_account_card("onboarding", reason="no_key")
        elif blocker == "signed_out":
            self._show_account_card("onboarding", reason="signed_out")
        elif blocker == "waitlisted":
            self._show_account_card("waitlisted")
            self._refresh_account(force=True)     # approved meanwhile? the next send will know
        elif blocker == "outdated":
            self._show_account_card("outdated")
            self._refresh_account(force=True)     # the server may have lowered its minimum
        elif blocker == "consent":
            consent_gui.show_card(self)
            self._render()
            self._refresh_account(force=True)     # accepted on the website meanwhile? the next send will know

    # -- conversation --------------------------------------------------------

    def _append(self, kind: str, text: str = "") -> Block:
        block = Block(kind, text)
        self.blocks.append(block)
        return block

    def _turn_target_blocks(self) -> list[Block]:
        """The blocks list the RUNNING TURN writes to: its own chat's transcript, not the one shown."""
        session = getattr(self, "_turn_session", None)
        blocks = session.get("blocks") if session is not None else None
        return blocks if isinstance(blocks, list) else self.blocks

    def _turn_append(self, kind: str, text: str = "") -> Block:
        """``_append`` for the running turn's chat — the same chat while it is shown, its own transcript
        when another chat is displayed meanwhile."""
        blocks = self._turn_target_blocks()
        block = Block(kind, text)
        blocks.append(block)
        return block

    # -- attachments -----------------------------------------------------------

    _FILE_FILTERS = (
        "CAD, mesh & drawings "
        "(*.step *.stp *.iges *.igs *.brep *.stl *.obj *.3mf *.ply *.dxf *.svg *.FCStd);;"
        "Images (*.png *.jpg *.jpeg *.gif *.webp *.bmp *.tiff *.tif);;"
        "Text & data (*.txt *.md *.markdown *.csv *.tsv *.json *.xml *.yaml *.yml *.py *.scad *.log);;"
        "All files (*)"
    )

    PARAMPT = (
        "Build this component parametrically: one PartDesign Body, a "
        "\"Parameters\" spreadsheet where every dimension is a named cell, "
        "and real sketch-based features (Pad / Pocket / Revolution / Hole) "
        "bound to those parameters by expression. No scripting fused "
        "shapes, no boolean blobs — the feature tree must stay editable so "
        "changing one spreadsheet cell resizes the model. Build ONE "
        "feature per tool call so I can watch it take shape. When done, "
        "list the tree."
    )

    # Human labels of the starting messages in ``prompt.TEMPLATES`` (unknown keys get a title-cased label).
    _TEMPLATE_LABELS = {
        "enclosure_intake": "Enclosure for a board (insert)",
        "parametric_part": "Parametric part (insert)",
        "bracket": "Mounting bracket (insert)",
    }

    def _template_entries(self) -> list[tuple[str, str]]:
        """``(menu label, text)`` of the starting messages in ``prompt.TEMPLATES`` (guarded import: the menu
        keeps its historical entries when the prompt module is unavailable)."""
        try:
            from .prompt import TEMPLATES
        except Exception:  # noqa: BLE001 - a missing nicety must never break the menu
            return []
        return [(self._TEMPLATE_LABELS.get(key, key.replace("_", " ").capitalize() + " (insert)"), text)
                for key, text in TEMPLATES.items() if isinstance(text, str) and text.strip()]

    def _insert_template(self, text: str) -> None:
        """Put a template into the input (copyable and editable before sending) with its first
        ``<placeholder>`` selected, so typing overwrites it."""
        self.input.setPlainText(text)
        self.input.setFocus()
        match = re.search(r"<[^<>\n]{1,60}>", text)
        if match is not None:
            cursor = self.input.textCursor()
            cursor.setPosition(match.start())
            cursor.setPosition(match.end(), QtGui.QTextCursor.KeepAnchor)
            self.input.setTextCursor(cursor)

    def _show_templates(self):
        menu = QtWidgets.QMenu(self)
        insert_param = menu.addAction(
            "Parametric feature-tree build (insert)")
        rerun = menu.addAction(
            "Revert last turn & re-run parametric build")
        extra = {}
        entries = self._template_entries()
        if entries:
            menu.addSeparator()
            for label, text in entries:
                extra[menu.addAction(label)] = text
        chosen = menu.exec(QtGui.QCursor.pos())
        if chosen is insert_param:
            self.input.setPlainText(self.PARAMPT)
            self.input.setFocus()
        elif chosen is rerun:
            self._revert_and_rerun_parametric()
        elif chosen in extra:
            self._insert_template(extra[chosen])

    def _revert_and_rerun_parametric(self):
        """Clean slate, canonical prompt: revert the last revertible
        turn's CAD changes, then run the parametric build immediately."""
        if self._busy():
            self._set_status("Wait for the current turn to finish first.")
            return
        target = next((b for b in reversed(self.blocks)
                       if b.revertible and not b.reverted), None)
        if target is not None:
            if not self._revert_turn(target):
                # refused, failed or only partial (the card says why): rebuilding on top of the old geometry
                # would duplicate its parts
                self._on_notice("The revert did not happen, so the parametric build was not started.")
                self._set_status("Not rebuilding: the revert was not complete — see the note above.")
                return
        else:
            self._on_notice("No revertible turn found — building fresh.")
        self.input.setPlainText(self.PARAMPT)
        self._send()

    def _pick_files(self):
        if self.worker is not None:
            return
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, "Attach files for Oscar", os.path.expanduser("~"), self._FILE_FILTERS
        )
        self.add_attachments(paths)

    def add_attachments(self, paths) -> None:
        """Queue attachment paths (also the programmatic entry for tests)."""
        for path in paths:
            if path not in self.pending:
                self.pending.append(path)
        self._refresh_attach_bar()

    def _remove_attachment(self, path: str):
        if path in self.pending:
            self.pending.remove(path)
        self._refresh_attach_bar()

    def _refresh_attach_bar(self):
        layout = self.attach_bar.layout()
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not self.pending:
            self.attach_btn.setText("📎")
            self.attach_btn.setToolTip("Attach files to add context to your message")
            self.attach_bar.hide()
            return
        self.attach_btn.setText(f"📎 {len(self.pending)}")
        self.attach_btn.setToolTip(f"{len(self.pending)} attachment(s) queued as message context")
        for path in self.pending:
            chip = QtWidgets.QPushButton(f"{os.path.basename(path)}  ✕")
            chip.setToolTip(path)
            chip.setFlat(True)
            chip.setStyleSheet(
                "padding:1px 6px; border:1px solid palette(mid); border-radius:4px;"
            )
            chip.clicked.connect(lambda _checked=False, p=path: self._remove_attachment(p))
            layout.addWidget(chip)
        layout.addStretch(1)
        self.attach_bar.show()

    def _image_to_png_b64(self, path: str) -> str | None:
        """Decode an image and re-encode as downscaled PNG base64.

        PNG keeps the existing vision plumbing (Message.images) format-agnostic
        on the provider side; 1280 px is plenty of resolution for chat vision.
        """
        reader = QtGui.QImageReader(path)
        reader.setAutoTransform(True)
        image = reader.read()
        if image.isNull():
            return None
        longest = max(image.width(), image.height())
        if longest > 1280:
            scale = 1280.0 / longest
            image = image.scaled(
                max(1, round(image.width() * scale)),
                max(1, round(image.height() * scale)),
                QtCore.Qt.KeepAspectRatio,
                QtCore.Qt.SmoothTransformation,
            )
        buffer = QtCore.QBuffer()
        buffer.open(QtCore.QIODevice.WriteOnly)
        if not image.save(buffer, "PNG"):
            return None
        return base64.b64encode(bytes(buffer.data())).decode("ascii")

    def _late_image_attachments(self) -> tuple[list, list[str]]:
        """The pending attachments a steered message can carry: images that decode (``(attachments,
        base64 PNGs)``). Everything else (CAD files, text) stays pending for the next full turn."""
        found, encoded = [], []
        for path in list(self.pending):
            if _attach.classify(path) != "image":
                continue   # ``make`` hashes CAD files and PDFs (up to 256 MB): never on the GUI thread for a file that stays pending
            try:
                att = _attach.make(path)
            except Exception:  # noqa: BLE001 - an unreadable file simply stays pending
                continue
            if att.kind != "image":
                continue
            image = self._image_to_png_b64(att.path)
            if image:
                found.append(att)
                encoded.append(image)
        return found, encoded

    def _steer_while_busy(self) -> None:
        """Send pressed while a turn runs: hand the text (and any attached image) to the worker (``steer``)
        and show the bubble tagged "queued" instead of ignoring the click. Without ``AgentWorker.steer``
        (older worker) the text stays in the input and the status line says what to do."""
        text = self.input.toPlainText().strip()
        if not text:
            return
        steer = getattr(self.worker, "steer", None)
        if not callable(steer):
            self._set_status("Oscar is still working — press Esc to stop, then send again.")
            return
        attachments, images = self._late_image_attachments()
        content = _attach.build_user_message(text, attachments) if attachments else text
        try:
            if images:
                steer(content, images=images)
            else:
                steer(content)
        except Exception as e:
            self._set_status(f"Could not queue the message: {e}")
            return
        self.input.clear()
        display = text
        if attachments:
            display += "\n\n" + "\n".join(_attach.describe(a) for a in attachments)
            sent = {a.path for a in attachments}
            self.pending = [p for p in self.pending if p not in sent]
            self._refresh_attach_bar()
        block = self._append(Block.USER, display)
        block.queued = True
        block.steer_key = content.strip()
        block.steer_text = text
        self._queued_blocks.append(block)
        if self.pending:
            self._set_status("Attachments are sent with your next message once Oscar is done.")
        self._render()

    def _queue_busy_send(self) -> None:
        """Send pressed while ANOTHER chat's turn runs: steering would hand the text to that chat's
        conversation, so the message waits in its own chat instead (a "queued" bubble; it goes out by
        itself once the panel is free and its chat is the one shown — a chat opened only later asks
        first). Attached images ride with it; other attachments stay pending, exactly as with a steer."""
        text = self.input.toPlainText().strip()
        if not text:
            return
        attachments, images = self._late_image_attachments()
        sent = {a.path for a in attachments}
        if sent:
            self.pending = [p for p in self.pending if p not in sent]
            self._refresh_attach_bar()
        block = self._append(Block.USER, text)
        block.queued = True
        self._waiting_sends.append({"session": self._current_session(), "text": text, "images": images,
                                    "block": block})
        self.input.clear()
        if self.pending:
            self._set_status("Attachments are sent with your next message once Oscar is done.")
        else:
            self._set_status("Queued — sent when the turn in the other chat finishes.")
        self._render()

    def _deliver_waiting_sends(self, opening: bool = False) -> None:
        """Start the turns of the messages that queued while another chat's turn ran: only into their own
        chat, only while the panel is free. The queue is searched for the chat shown, so a message behind
        another chat's never blocks it; a chat that is not shown keeps waiting — its message goes out when
        the user opens it, and a waiting send is never sent into a different chat.

        ``opening``: the delivery runs because the user opened the chat, not because a turn just ended
        there — the message may be long stale, so it asks before it spends a request."""
        while not self._busy() and self._waiting_sends:
            self._waiting_sends = [w for w in self._waiting_sends if w.get("session") in self.sessions]
            current = self._current_session()
            index = next((i for i, w in enumerate(self._waiting_sends) if w.get("session") is current), None)
            if index is None:
                break                           # nothing waits for the chat shown: it delivers when the user opens it
            item = self._waiting_sends[index]
            if opening and not self._confirm_waiting_send(item):
                self._hold_waiting_send(item)   # not now: the text waits in the chat's composer instead
                continue
            self._send_text(str(item.get("text") or ""), images=list(item.get("images") or ()))
            if self.worker is None:
                break      # the send was blocked (signed out, Terms…): the message keeps waiting in its chat
            del self._waiting_sends[index]      # the turn started: only now does its bubble give way to the real one
            block = item.get("block")
            if block is not None and block in self.blocks:
                self.blocks.remove(block)       # the real send shows the message again
            self._render()

    def _confirm_waiting_send(self, item: dict) -> bool:
        """Ask about a waiting message the user only now returns to (it may be long outdated)."""
        session = item.get("session")
        title = str((session or {}).get("title") or "this chat")
        ret = QtWidgets.QMessageBox.question(
            self, "Oscar",
            f"Send the message that waited in “{title}”?",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        return ret == QtWidgets.QMessageBox.Yes

    def _hold_waiting_send(self, item: dict) -> None:
        """The user chose not to send a waiting message now: its text goes to the chat's composer (its
        images ride the next send from there) and the "queued" bubble gives way to it."""
        for i, w in enumerate(self._waiting_sends):
            if w is item:
                del self._waiting_sends[i]
                break
        block = item.get("block")
        if block is not None and block in self.blocks:
            self.blocks.remove(block)
        text = str(item.get("text") or "").strip()
        if text:
            draft = self.input.toPlainText().strip()
            self.input.setPlainText(f"{text}\n\n{draft}" if draft else text)
        images = list(item.get("images") or ())
        if images:
            self._carry_images = images + [i for i in self._carry_images if i not in images]
        self._render()

    def _build_content(self, text: str, attachments: list) -> str:
        """The stored user message (``attachments.build_user_message``). Reading a PDF can take seconds (poppler up to
        20 s, the built-in reader much longer on a large file), so it runs on a helper thread while a local event
        loop keeps the window alive; the panel is locked meanwhile (``_busy`` is true: no second send, no chat
        switch). Everything else is assembled inline."""
        if not any(a.kind == "pdf" for a in attachments):
            return _attach.build_user_message(text, attachments)
        result: dict = {}

        def work() -> None:
            try:
                result["content"] = _attach.build_user_message(text, attachments)
            except BaseException as e:  # noqa: BLE001 - reported below, never lost on the thread
                result["error"] = e

        thread = threading.Thread(target=work, name="oscar-attachments", daemon=True)
        self._building = True
        self.input.setEnabled(False)
        self.send_btn.setEnabled(False)
        self._set_status("Reading the attached PDF…")
        loop = QtCore.QEventLoop(self)
        timer = QtCore.QTimer(self)
        timer.setInterval(50)
        timer.timeout.connect(lambda: None if thread.is_alive() else loop.quit())
        try:
            thread.start()
            timer.start()
            loop.exec()
        finally:
            timer.stop()
            self._building = False
            self.input.setEnabled(True)
            self.send_btn.setEnabled(True)
            self._set_status("")
        content = result.get("content")
        if content is None:   # the application is quitting, or the assembly failed: send the typed text with a plain note
            reason = result.get("error")
            self._log_panel_error("attachments", reason if isinstance(reason, Exception) else RuntimeError("interrupted"))
            note = "\n\n".join(f"[attached file: {a.name}] — could not be read here; path: {a.path}" for a in attachments)
            return f"{text}\n\n--- attached files ---\n{note}"
        return content

    def _send(self, workspace=None):
        """Start a turn with the input box's message, or, given ``workspace`` (a ``connect_gui.WorkspaceSend``),
        with a message from the OriginShape workspace: its text, on the account with its model, the input box
        left alone; ``workspace.turn`` is told when the turn can't start and gets the worker before it runs."""
        if self._building:
            return
        if self.worker is not None:
            if workspace is not None:
                workspace.turn.refuse("Oscar is busy with another turn in FreeCAD.")
                return
            if not self._turn_chat_shown():
                self._queue_busy_send()   # another chat's turn runs: the message waits in ITS chat, never steers it
                return
            self._steer_while_busy()
            return
        # The latest AI model settings first, for the user's turns and the workspace's alike: a pull older than a
        # minute is renewed, waited for up to two seconds (then the turn goes on with what is here).
        _provider_keys.retry()   # unlocked the keychain meanwhile?
        _settings_sync.pull_before_turn()
        if workspace is not None:
            text, pending, profile = workspace.text.strip(), list(workspace.attachments), workspace.profile
        else:
            text, pending, profile = self.input.toPlainText().strip(), list(self.pending), self._chat_profile()
        if not text and not pending:
            return
        blocker = self._send_blocker(profile)
        if blocker == "data_consent" and workspace is None and data_consent_gui.ask_profile(self, profile):
            self._forget_model_catalogs()
            self._send()   # from the start: anything can have happened while the question was open
            return
        if blocker:
            self._block_send(blocker, profile)
            if workspace is not None:
                workspace.turn.refuse(blocker)
            elif blocker == "consent":   # the user is here and wants to chat: the prompt, at once
                QtCore.QTimer.singleShot(0, lambda: consent_gui.open_dialog(self))
            return
        self._settle_typed_clarification(text, pending)
        typed = text

        if workspace is None:
            self.input.clear()
            self.pending.clear()
            self._refresh_attach_bar()

        # The welcome banner (and the onboarding card under it) makes way for the real conversation.
        if self._welcome is not None and self._welcome in self.blocks:
            self.blocks.remove(self._welcome)
        self._welcome = None
        self.blocks[:] = [b for b in self.blocks if not (b.kind == Block.ACCOUNT and b.detail == "onboarding")]

        attachments = [_attach.make(path) for path in pending]
        images: list[str] = []
        for att in attachments:
            if att.kind == "image":
                encoded = self._image_to_png_b64(att.path)
                if encoded:
                    images.append(encoded)
                else:
                    att.kind = "other"  # unreadable image → metadata note only
        carried = list(self._carry_images)
        if self._carry_images:  # images of a steered message that arrived too late ride with its re-send
            images = list(self._carry_images) + images
            self._carry_images = []

        if not text:
            text = "Please work with the attached file(s)."
        content = self._build_content(text, attachments)
        notes = list(self._pending_notes)
        if self._pending_notes:
            content = "\n".join(self._pending_notes) + "\n\n" + content
            self._pending_notes.clear()
        display = text
        if attachments:
            display += "\n\n" + "\n".join(_attach.describe(a) for a in attachments)

        bubble = self._append(Block.USER, display)
        message = Message(role="user", content=content, images=images)
        started = time.time()
        chat = self._current_session()
        turn_index = None
        if chat is not None:
            from . import chats as _chats

            turn_index = _chats.next_turn(chat)   # this turn's index in the chat, saved with it just below
        self.history.append(message)
        self._title_current_from(text)
        self._persist_current()
        # The chat's Project is bound AFTER the title is set (the folder name derives from it); the folder
        # itself is created lazily on the worker thread, never here.
        session = self._current_session()
        project = self._bind_project(session)
        # What giving the message back takes, should the turn's very first request fail for an account reason
        # (panel_turn._give_back_turn): the stored message and its bubble, what the input held, the plan before it.
        self._turn_account = None
        self._turn_sent = {"message": message, "bubble": bubble, "typed": typed, "pending": pending, "carried": carried,
                           "notes": notes, "had_ledger": session is not None and "ledger" in session,
                           "workspace": workspace is not None,
                           # the workspace message this turn answers: its card is reverted by it
                           "workspace_message": _workspace_message_id(workspace),
                           "ledger": copy.deepcopy(session.get("ledger")) if session is not None else None,
                           "account": _params.is_account_profile(profile),
                           # what the turn's record says (panel_turn._record_turn)
                           "chat_id": str(session.get("id") or "") if session is not None else "",
                           "turn": turn_index, "started_at": started,
                           "model": (_params.account_model_alias(getattr(profile, "model", "") or "")
                                     if _params.is_account_profile(profile) else getattr(profile, "model", "") or "")}
        if workspace is not None and session is not None and self._turn_sent["workspace_message"]:
            # The workspace turns this FreeCAD run holds (runtime only, never saved: a restart forgets them, as it
            # forgets the cards and the undo stack). A revert from the browser can only reach these (§14).
            session.setdefault("_workspace_turns", set()).add(self._turn_sent["workspace_message"])
        # The assistant block is created lazily on the first text chunk, so
        # thinking and tool cards land ABOVE the response, in the order
        # they actually happened.
        self._set_busy(True)
        for block in self.blocks:  # no revert while a turn runs; _update_revert_flags re-enables the latest
            block.revert_enabled = False
        self._turn_seq += 1
        self._turn_view = TurnView()
        self._steps_by_call = {}
        self._turn_outcome = ("", "")
        self._turn_request = text
        self._act_now_armed = True
        self._render()

        try:
            self.worker = AgentWorker(
                self.history, project=project, ledger=self._session_ledger(session), request_text=text,
                attachments=[att.path for att in attachments],
                on_round=self._round_persister(session) if session is not None else None,
                session_id=str(session.get("id") or "") if session is not None else "",
                origin="workspace" if workspace is not None else "freecad",
                profile=profile)
            self._turn_session = session    # the chat this turn writes to, whichever is shown meanwhile
        except Exception as e:
            self._append(Block.ERROR, str(e))
            self._set_busy(False)
            self._update_revert_flags()
            self._render()
            if workspace is not None:
                workspace.turn.refuse(str(e))
            return
        if workspace is not None:
            workspace.turn.attach(self.worker)
        # Snapshot document undo depths BEFORE anything runs, so this turn's
        # CAD changes can be reverted from its process card.
        try:
            from .cad import get_engine

            self._turn_snapshot = get_engine().begin_turn_snapshot()
        except Exception:
            self._turn_snapshot = {}
        self._turn_used_cad = False
        self._turn_mutated = False
        self._queued_blocks = []
        self.worker.text_delta.connect(self._on_text_delta)
        self.worker.reasoning_delta.connect(self._on_reasoning_delta)
        self.worker.tool_started.connect(self._on_tool_started)
        self.worker.tool_finished.connect(self._on_tool_finished)
        self.worker.turn_finished.connect(self._on_turn_finished)
        self.worker.notice.connect(self._on_notice)
        self.worker.flow_paused.connect(self._on_flow_paused)
        # the additive signals; a worker without one of them simply never feeds that widget
        for name, slot in (("plan_changed", self._on_plan_changed), ("step_started", self._on_step_started),
                           ("step_finished", self._on_step_finished), ("progress", self._on_progress),
                           ("round_reset", self._on_round_reset), ("artifacts_changed", self._on_artifacts_changed),
                           ("turn_outcome", self._on_turn_outcome), ("account_problem", self._on_account_problem)):
            signal = getattr(self.worker, name, None)
            if signal is not None and hasattr(signal, "connect"):
                signal.connect(slot)
        ended = getattr(self.worker, "finished", None)   # QThread.finished: the safety net of _worker_ended
        if ended is not None and hasattr(ended, "connect"):
            ended.connect(self._worker_ended)
        self.worker.start()
        self._turn_card = None
        self._beat_at = None          # P0-a: a new turn's first heartbeat sets the stall baseline
        self._heartbeat_timer.start()
        self._update_heartbeat()
        self._set_status("Thinking")

    def _worker_ended(self) -> None:
        """``QThread.finished`` of a turn worker. ``turn_finished`` (emitted by the same thread just before) has
        normally cleared ``self.worker`` already and nothing happens. When the thread ended WITHOUT it (an error the
        worker could not report), the turn is closed as failed so the panel is not left busy with a Stop button
        that does nothing. The check is repeated one event-loop turn later, so a ``turn_finished`` that is still
        queued is always handled first (never two endings of one turn)."""
        worker = self.worker
        if worker is not None:
            QtCore.QTimer.singleShot(0, lambda: self._close_dead_worker(worker))

    def _close_dead_worker(self, worker) -> None:
        if self.worker is not worker or getattr(worker, "isRunning", lambda: True)():
            return
        self._log_panel_error("worker_ended", RuntimeError("the worker thread ended without turn_finished"))
        self._on_turn_outcome("failed", "")
        self._on_turn_finished(False, "Oscar's worker stopped unexpectedly before it could report; see the log. "
                                      "Send your message again.")

    def _start_assistant_block(self):
        self._stream_buffer = ""
        self._current = self._turn_append(Block.ASSISTANT, "")
        self._dirty = True

    def _stop(self):
        if self.worker is not None:
            if self._paused:
                self.worker.resume()
            self.worker.stop()
            self._set_status("stopping…")

    def _on_flow_button(self):
        """The trailing Send button (idle only — while a turn runs the Stop square takes
        its place; pause/resume lives in the heartbeat row). In another chat it sends all the
        same: that composer is idle and the message waits there."""
        if self.worker is None or not self._turn_chat_shown():
            self._send()

    def _on_pause_button(self):
        """The heartbeat row's pause/resume toggle: pause after the current step, resume a
        paused turn (the same flow ``Esc``'s stop releases before stopping)."""
        if self.worker is None:
            return
        if self._paused:
            self._paused = False
            self.worker.resume()
            self._set_status("Thinking")
            self._sync_turn_chrome()
        else:
            self.worker.pause()
            self._set_status("Pausing after the current step…")

    def _on_flow_paused(self, paused: bool):
        self._paused = bool(paused)
        self._sync_turn_chrome()
        self._update_heartbeat()
        self._set_status("⏸ Paused" if paused else "Thinking")

    def _set_busy(self, busy: bool):
        self.profile_button.setEnabled(not busy)
        self.model_button.setEnabled(not busy)
        if not busy:
            self._paused = False
        self._sync_turn_chrome(busy)

    def _sync_turn_chrome(self, busy: bool | None = None) -> None:
        """The turn controls belong to the chat whose turn is running: the Stop square, the sending frame,
        the activity pulse, Esc and the heartbeat. Another chat shown keeps its idle composer — its Send
        button shows and the message queues in it, Esc is the application's again, and pause / stop live in
        the turn's own chat (``busy``: the caller's word for it; default: a worker is running)."""
        if busy is None:
            busy = self.worker is not None
        active = bool(busy) and self._turn_chat_shown()
        # the Send/Stop toggle: exactly one of the two trailing widgets is shown
        self.stop_btn.setVisible(active)
        self.send_btn.setVisible(not active)
        self.input_frame.setProperty("sending", active)
        self.input_frame.style().unpolish(self.input_frame)
        self.input_frame.style().polish(self.input_frame)
        self._esc_shortcut.setEnabled(active)
        pulse = getattr(self, "activity_pulse", None)
        if pulse is not None:
            if active:
                if pulse.state() != QtCore.QAbstractAnimation.Running:
                    pulse.start()
            else:
                pulse.stop()
                effect = getattr(self, "activity_effect", None)
                if effect is not None:
                    effect.setOpacity(1.0)

    # -- turn status (Thinking… / Running tool… / live card timer) -----------

    def _set_status(self, text: str):
        """Show ``text`` as the sticky status line under the live card (``""`` clears it). The card
        narrates the steps, but only the status line can say WHY nothing moves (waiting for an approval,
        pausing, stopping), so it is never suppressed while a card exists."""
        self._status = text
        if self.worker is not None:
            refresh = getattr(self, "_update_heartbeat", None)
            if callable(refresh):
                refresh()
        if (text or self._turn_card is not None) and self.worker is not None:
            if not self._status_timer.isActive():
                self._status_timer.start()
        self._render()

    def _flash_status(self, text: str, ms: int = 2500) -> None:
        """A transient status line: shown now, cleared after ``ms`` when nothing replaced it meanwhile."""
        self._set_status(text)

        def clear() -> None:
            # the one-shot is not owned by the panel: it still fires after the panel was destroyed, and
            # rendering a dead panel raised "Internal C++ object (LogBrowser) already deleted"
            if not _panel_alive(self):
                return
            if self._status == text and self.worker is None:
                self._set_status("")

        QtCore.QTimer.singleShot(ms, clear)

    def _tick_status(self):
        if self.worker is None and not self._status:
            self._status_timer.stop()
            return
        self._status_dots = (self._status_dots + 1) % 4
        if self._status or self._turn_card is not None:
            self._render()  # dots cycle / Working… elapsed refresh

    def _on_notice(self, text: str):
        if text.startswith("Image input disabled") or text.startswith("Message queued"):
            # model-capability notices never clutter the chat; log only ("Message queued" is the worker's
            # echo of a steer: the "queued" tag on the user bubble already says it)
            App.Console.PrintLog(f"Oscar: {text}\n")
            return
        self._turn_append(Block.TOOL, text)   # a notice of the running turn belongs to its own chat; Block.html draws the ℹ
        self._render()

    # -- rendering -----------------------------------------------------------

    def _flush_render(self):
        if not self._dirty:
            return
        self._dirty = False
        self._render()

    def _fragment(self, block: Block) -> str:
        """HTML of one block. Settled blocks (no running clock) are cached by their signature, so a
        render during streaming only rebuilds the live card / streaming bubble."""
        if not block.settled():
            return block.html()
        signature = block.signature()
        cached = self._frag_cache.get(block.bid)
        if cached is not None and cached[0] == signature:
            return cached[1]
        fragment = block.html()
        self._frag_cache[block.bid] = (signature, fragment)
        return fragment

    def _on_range_changed(self, _low: int, high: int) -> None:
        """The log's scroll range changed (Qt grows it while it lays a long document out lazily): finish
        what ``_render`` started: stay at the bottom, or return to the position the user had. A value
        different from the one this code set means the user scrolled meanwhile: stop interfering."""
        bar = self.log.verticalScrollBar()
        if self._scroll_mode == "follow":
            if bar.value() >= self._scroll_set - 8:
                bar.setValue(high)
                self._scroll_set = bar.value()
            else:
                self._scroll_mode = ""
        elif self._scroll_mode == "hold":
            if bar.value() == self._scroll_set:
                want = min(self._scroll_target, high)
                if want != bar.value():
                    bar.setValue(want)
                    self._scroll_set = bar.value()
                if high >= self._scroll_target:
                    self._scroll_mode = ""
            else:
                self._scroll_mode = ""

    def _render(self):
        """Update only the changed transcript suffix; keep scroll position when the user scrolled up."""
        self._dirty = False
        bar = self.log.verticalScrollBar()
        value = bar.value()
        pinned = _scroll_target_for(value, bar.maximum()) is None
        if self.blocks is not self._scroll_blocks:
            # another chat: its newest message is what to show, not the pixel offset the previous conversation
            # was scrolled to
            self._scroll_blocks = self.blocks
            pinned = True
        style = (_muted(), _text_color())
        if style != self._frag_style:  # theme changed: cached colours are stale
            self._frag_cache.clear()
            self._frag_style = style
        # Chat is the user-facing conversation. Process cards collapse into the turn header; the
        # Build Summary stays in Chat as ONE card at the end of its turn — there is no Summary tab
        # (redesign 2026-11-16) and no other page shows it, so hiding it here loses the model's
        # report and its Continue link entirely.
        visible = [b for b in self.blocks if (b.kind != Block.TOOL or not b.steps)]
        items = [(b.bid, b.signature(), self._fragment(b)) for b in visible]
        self._frag_cache = {b.bid: self._frag_cache[b.bid] for b in visible if b.bid in self._frag_cache}
        if self._status and self.worker is None:
            status = self._status
            dots = "." * self._status_dots
            items.append(
                (0, (status, self._status_dots),
                 f"<div style='color:{_muted()};font-size:small;margin-top:6px;'>"
                 f"{html.escape(status)}{dots}</div>")
            )
        self._scroll_mode = ""
        old = self._rendered_chat_items
        prefix = 0
        while (prefix < len(old) and prefix < len(items)
               and old[prefix][0] == items[prefix][0]
               and old[prefix][1] == items[prefix][1]
               and old[prefix][2] == items[prefix][2]):
            prefix += 1
        cursor = QtGui.QTextCursor(self.log.document())
        if prefix < len(old):
            cursor.setPosition(old[prefix][3])
            cursor.movePosition(QtGui.QTextCursor.End, QtGui.QTextCursor.KeepAnchor)
            cursor.removeSelectedText()
            updated = old[:prefix]
        else:
            cursor.movePosition(QtGui.QTextCursor.End)
            updated = list(old)
        for index in range(prefix, len(items)):
            if updated or index:
                cursor.insertHtml("<br>")
            bid, signature, fragment = items[index]
            start = cursor.position()
            cursor.insertHtml(f"<span style='font-size:{_font_size()}pt;'>{fragment}</span>")
            updated.append((bid, signature, fragment, start))
        self._rendered_chat_items = updated
        self._register_thumbnails()   # the new document needs its images again (see panel_turn)
        if pinned:
            bar.setValue(bar.maximum())
            self._scroll_mode = "follow"
        else:
            bar.setValue(value)
            self._scroll_mode = "hold"
            self._scroll_target = value
        self._scroll_set = bar.value()
        self._refresh_side_views()   # the Summary/Log page, when visible, follows the transcript

    # -- events ---------------------------------------------------------------

    def eventFilter(self, obj, event):
        if obj is self.input:
            if event.type() == QtCore.QEvent.KeyPress:
                if event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
                    # Enter (and Ctrl+Enter, the spec's composer shortcut) send; Shift+Enter is a newline
                    if not event.modifiers() & QtCore.Qt.ShiftModifier:
                        self._send()
                        return True
                if event.key() == QtCore.Qt.Key_Escape and self._busy() and self._turn_chat_shown():
                    self._stop()
                    return True
            if event.type() == QtCore.QEvent.FocusIn:
                self._composer_focus(True)
            elif event.type() == QtCore.QEvent.FocusOut:
                self._composer_focus(False)
        return super().eventFilter(obj, event)

    # -- tabs, parameters, logs (shell redesign) ------------------------------

    def _init_tabs(self) -> None:
        """Mount the Parameters and Logs pages through the seam factories and apply the
        theme. Runs after ``_build_ui``."""
        from . import panel_tabs as _tabs

        self.setProperty("oscarTheme", True)
        self.setStyleSheet(_theme.panel_qss())
        self._open_questions: dict[str, dict] = {}

        params_layout = QtWidgets.QVBoxLayout(self._params_page)
        params_layout.setContentsMargins(0, 6, 0, 0)
        self.params_view = _tabs.make_params_tab(on_apply=self._apply_params)
        try:
            self.params_view.on_refresh = self._refresh_params   # the fallback view's refresh hook
        except Exception:   # noqa: BLE001 - a seam tab that rejects the attribute keeps its own refresh
            pass
        params_layout.addWidget(self.params_view)

        logs_layout = QtWidgets.QVBoxLayout(self._logs_page)
        logs_layout.setContentsMargins(0, 6, 0, 0)
        self.logs_view = _tabs.make_timeline_tab()
        opened = getattr(self.logs_view, "open_snapshot", None)
        if opened is not None and hasattr(opened, "connect"):
            opened.connect(self._open_local)
        logs_layout.addWidget(self.logs_view)

    def _on_tab_changed(self, index: int) -> None:
        if index:   # a light side page: subtle fade, never the heavy chat document
            _theme.fade_in(self.tabs.widget(index))
        if index == 1:
            self._refresh_params()
        elif index == 2:
            self._refresh_logs()

    def _grow_input(self) -> None:
        """Auto-expanding composer: one line up front, up to three lines, then it scrolls."""
        text = self.input.toPlainText()
        if not text:
            self.input.setFixedHeight(38)
            return
        lines = max(1, self.input.document().blockCount())
        line_height = self.input.fontMetrics().lineSpacing()
        self.input.setFixedHeight(max(38, min(76, 38 + (lines - 1) * line_height)))

    def showEvent(self, event):
        super().showEvent(event)
        # Becoming visible reflows the log (the tab shell's first show does it too) and the
        # reflow's scrollbar jump would read as a user scroll, cancelling follow-the-bottom.
        # Stay glued to the newest content — unless the user had deliberately scrolled up.
        log = getattr(self, "log", None)
        if log is None or getattr(self, "_scroll_mode", "") == "hold":
            return
        bar = log.verticalScrollBar()
        bar.setValue(bar.maximum())
        self._scroll_mode = "follow"
        self._scroll_set = bar.value()

    def _composer_focus(self, focused: bool) -> None:
        frame = getattr(self, "input_frame", None)
        if frame is None:
            return
        frame.setProperty("focused", bool(focused))
        frame.style().unpolish(frame)
        frame.style().polish(frame)

    def _active_doc(self):
        try:
            doc = App.ActiveDocument
        except Exception:   # noqa: BLE001 - headless test harnesses
            doc = None
        return doc

    def _params_document(self):
        """Resolve the FreeCAD document bound to this chat; a closed binding never falls through to another chat's active doc."""
        session = self._current_session()
        name = str((session or {}).get("doc_name") or "")
        if name:
            try:
                doc = App.listDocuments().get(name)
            except Exception:  # noqa: BLE001 - FreeCAD may be closing
                doc = None
            return doc
        doc = self._active_doc()
        if doc is not None and session is not None:
            session["doc_name"] = str(getattr(doc, "Name", "") or "")
            if session.get("history"):
                self._persist_current()
        return doc

    def _refresh_params(self) -> None:
        """Re-read the active document's parameter sheet (GUI thread; on demand, never polling).

        Two seam contracts exist: the built-in ``panel_tabs.ParamsView`` takes ``load(table)``,
        the redesigned ``panel_params.ParamsTab`` takes ``refresh_from(table)``. Both are fed the
        same ``project_gui.param_table`` output — the panel must not assume one of them."""
        view = getattr(self, "params_view", None)
        if view is None:
            return
        table = {"sheet": "", "rows": []}
        doc = self._params_document()
        if doc is not None:
            try:
                from . import project_gui as _pgui

                table = _pgui.param_table(doc)
            except Exception as e:   # noqa: BLE001 - a read failure must not break the panel
                self._log_panel_error("params_refresh", e)
        setter = getattr(view, "load", None) or getattr(view, "refresh_from", None)
        if callable(setter):
            setter(table)

    def _apply_params(self, edits: "list[dict]") -> dict:
        """Apply (N) on the Parameters page: the real write path (one undo transaction, dependent
        rebuild, rollback on failure), then the outcome is recorded in the chat."""
        session = self._current_session()
        doc = self._params_document()
        if doc is None:
            text = "The document bound to this chat is not open. Open it and refresh Parameters before applying."
            self._flash_status(text, 6000)
            return {"ok": False, "text": text}
        doc_name = str(getattr(doc, "Name", "") or "")
        if not doc_name:
            return {"ok": False, "text": "The bound FreeCAD document has no name."}
        project = self._bind_project(session) if session is not None else None
        spec_dict = None
        reference_status = ""
        if project is not None:
            try:
                if str((project.manifest or {}).get("active_doc") or "") == doc_name:
                    spec_dict = project.read_spec()
                    reference_status = project.reference_status()
            except Exception as e:  # noqa: BLE001 - spec is optional for ordinary Params sheets
                self._log_panel_error("params_spec", e)
        try:
            from .tools_kit_params import apply_parameter_edits

            result = apply_parameter_edits(doc_name, edits, spec_dict=spec_dict,
                                           reference_status=reference_status)
        except Exception as e:   # noqa: BLE001 - the helper reports failures itself
            self._log_panel_error("params_apply", e)
            result = {"ok": False, "text": f"Apply failed: {type(e).__name__}: {e}"}
        text = str(result.get("text") or ("Applied." if result.get("ok") else "Apply failed."))
        record = None
        if session is not None:
            try:
                if project is not None:
                    record = project.record_panel_action(
                        tool="apply_parameter_edits", title="Apply parameter edits",
                        args={"edits": edits}, text=text, ok=bool(result.get("ok")), doc=doc_name,
                        geometry=bool(result.get("ok")), turn_id=f"panel-{session.get('id') or ''}")
            except Exception as e:  # noqa: BLE001 - logging must not change the document apply outcome
                self._log_panel_error("params_activity", e)
        if result.get("ok"):
            if project is not None and result.get("spec"):
                try:
                    project.save_spec(result["spec"])
                except Exception as e:  # noqa: BLE001 - report persistence trouble without masking confirmed CAD update
                    self._log_panel_error("params_spec_save", e)
            if record is not None and record.snapshot:
                try:
                    path = self._abs_snapshot(record.snapshot)
                    call_id = f"panel-params-{record.index}"
                    if os.path.isfile(path) and self._thumbs.load(call_id, path, keep={call_id}) is not None:
                        preview = self._append(Block.PREVIEW, "Parameters updated")
                        preview.snapshot_path = path
                        preview.call_id = call_id
                        applied = result.get("applied") or []
                        preview.status = "Updated · " + ", ".join(str(name) for name in applied[:3])
                        files = (getattr(self, "_artifacts", {}) or {}).get("files") or []
                        if any(str(item.get("kind") or "") == "fcstd"
                               and str(item.get("name") or "") == "model.FCStd"
                               for item in files if isinstance(item, dict)):
                            preview.actions.append(("oscar://artifact/open-doc", "model.FCStd"))
                except Exception as e:  # noqa: BLE001 - preview trouble must not mask a confirmed edit
                    self._log_panel_error("params_preview", e)
            try:
                Gui.updateGui()   # recompute already updated the document; ask FreeCAD to repaint its tree and view
            except Exception:  # noqa: BLE001 - refresh is best effort after the confirmed model mutation
                pass
        self._append(Block.TOOL, ("⚙ " + text) if result.get("ok") else ("⚠ " + text))
        self._dirty = True
        self._render()
        self._refresh_params()
        if record is not None:
            self._logs_signature = None
            self._refresh_logs()
        if result.get("ok") and session is not None:
            self._persist_current()
        return result

    def _refresh_logs(self) -> None:
        """The Logs page, fed through whichever seam the tab exposes.

        ``panel_timeline.TimelineTab`` (the redesign) rebuilds itself from the chat's
        ``Project`` step journal — the authoritative record with the snapshot paths, which is
        what a *visual* timeline needs. The built-in fallback ``panel_tabs.LogsView`` takes the
        panel's in-memory ``load_events(events, thumbs)`` instead. Neither is polled: this runs on
        the tab switch and at the end of a turn, and the rebuild is skipped while the journal has
        not changed (``build_timeline`` hashes neighbouring snapshots, so a no-op must not run at
        streaming frequency)."""
        view = getattr(self, "logs_view", None)
        if view is None:
            return
        loader = getattr(view, "load_events", None)
        if callable(loader):
            loader(self._log_events(), getattr(self, "_thumbs", None))
            return
        refresh = getattr(view, "refresh_from", None)
        if not callable(refresh):
            return
        project = self._project_of(self._current_session())
        if project is None:
            return
        try:
            records = project.read_steps()
        except Exception as e:   # noqa: BLE001 - an unreadable journal shows the empty state
            self._log_panel_error("logs_refresh", e)
            return
        signature = (str(getattr(project, "root", "") or ""), len(records),
                     str((records[-1].to_line().get("ts") if records else "") or ""))
        if signature == getattr(self, "_logs_signature", None):
            return   # nothing new in the journal: keep the rendered rows
        self._logs_signature = signature
        refresh(project)

    def _refresh_side_views(self) -> None:
        tabs = getattr(self, "tabs", None)
        if tabs is None:
            return
        if tabs.currentIndex() == 1:
            self._refresh_params()
        elif tabs.currentIndex() == 2:
            self._refresh_logs()

    def _log_lines(self) -> "list[str]":
        """Execution events only, derived from the same recorded blocks and steps as the conversation."""
        lines: list[str] = []
        for block in self.blocks:
            if block.kind == Block.ERROR:
                detail = block.text.strip().splitlines()[0] if block.text.strip() else "Operation failed"
                lines.append(f"FAILED  | {detail[:140]}")
            elif block.kind == Block.QUESTION:
                state = block.detail or "pending"
                clarification = any(target.startswith("oscar://clarify/") for target, _ in block.actions)
                if clarification and state == "superseded":
                    continue
                title = block.text.splitlines()[0][:90]
                category = "User input" if clarification else "Approval"
                mark = state.upper()
                lines.append(f"{mark:7} | {category}: {title}"
                             + (f" — {block.reason}" if block.reason else ""))
            elif block.kind == Block.TOOL:
                if not block.steps:
                    if block.text.strip():
                        lines.append(f"EVENT   | {block.text.strip().splitlines()[0][:140]}")
                    continue
                for step in block.steps:
                    if step.is_thought or step.plain:
                        continue
                    skipped = bool(getattr(step.view, "skipped", False)) if step.view is not None else False
                    mark = "SKIPPED" if skipped else (
                        "RUNNING" if step.ok is None else ("SUCCESS" if step.ok else "FAILED"))
                    label = step.summary or step.name or "Operation"
                    duration = f" · {max(0.0, float(step.dur or 0.0)):.1f}s" if step.dur else ""
                    started_at = float(getattr(getattr(step, "view", None), "started_at", 0.0) or 0.0)
                    when = time.strftime("%H:%M:%S", time.localtime(started_at)) + " | " if started_at > 0 else ""
                    lines.append(f"{when}{mark:7} | {step.name or 'operation'} · {label[:100]}{duration}")
                    if step.detail.strip() and (not step.ok or "warn" in step.detail.lower()):
                        lines.append(f"        | {step.detail.strip().splitlines()[0][:140]}")
        return lines

    def _log_events(self) -> list[dict]:
        """Full execution records and the current chat's real workflow milestones."""
        events: list[dict] = []
        session = self._current_session()
        ledger = session.get("ledger") if isinstance(session, dict) else None
        if not isinstance(ledger, dict) and self._turn_view is not None:
            ledger = self._turn_view.plan
        steps = ledger.get("steps") if isinstance(ledger, dict) else None
        if isinstance(steps, list) and steps:
            events.append({"kind": "workflow", "title": "Workflow · " + str(ledger.get("intent") or "current task"),
                           "steps": steps})
        for block in self.blocks:
            if block.kind == Block.ERROR:
                events.append({"status": "FAILED", "tool": "Execution", "title": block.text.strip(),
                               "error": block.text.strip()})
            elif block.kind == Block.QUESTION:
                events.append({"status": (block.detail or "pending").upper(), "tool": "User input",
                               "title": block.text.splitlines()[0] if block.text else "Question",
                               "result": block.reason})
            elif block.kind == Block.TOOL:
                if not block.steps:
                    if block.text.strip():
                        events.append({"status": "EVENT", "tool": "Oscar", "title": block.text.strip()})
                    continue
                for step_index, step in enumerate(block.steps):
                    if step.is_thought or step.plain:
                        continue
                    view = step.view
                    skipped = bool(getattr(view, "skipped", False)) if view is not None else False
                    status = "SKIPPED" if skipped else (
                        "RUNNING" if step.ok is None else ("SUCCESS" if step.ok else "FAILED"))
                    started = float(getattr(view, "started_at", 0.0) or 0.0)
                    timestamp = time.strftime("%H:%M:%S", time.localtime(started)) if started > 0 else ""
                    delta = getattr(view, "delta", {}) if view is not None else {}
                    delta_text = "; ".join(f"{key}: {', '.join(map(str, value))}"
                                            for key, value in delta.items() if value)
                    health = getattr(view, "health", None) if view is not None else None
                    validation = str(health.get("line") or "") if isinstance(health, dict) else ""
                    snapshot = str(getattr(view, "snapshot_path", "") or "") if view is not None else ""
                    events.append({
                        "status": status, "timestamp": timestamp, "tool": step.name,
                        "title": step.summary, "duration": float(step.dur or 0.0),
                        "input": (getattr(view, "args_summary", "") or getattr(view, "args_json", "")
                                  or "" if view is not None else ""),
                        "result": (getattr(view, "text", "") or step.detail or "" if view is not None else step.detail),
                        "delta": delta_text, "validation": validation,
                        "warning": str(health.get("warnings") or "") if isinstance(health, dict) and health.get("warnings") else "",
                        "error": str(health.get("errors") or "") if isinstance(health, dict) and health.get("errors") else "",
                        "snapshot": self._abs_snapshot(snapshot) if snapshot else "",
                        "snapshot_key": str(getattr(view, "call_id", "") or step.call_id) if snapshot else "",
                        "block_id": block.bid, "step_index": step_index,
                    })
        return events

    # -- the in-chat question surface (netguard.panel_surface) -----------------

    def _register_question_surface(self) -> None:
        """Offer in-chat question cards; the modal dialog stays the fallback (netguard decides)."""
        self._open_questions = getattr(self, "_open_questions", {})
        try:
            from . import netguard as _netguard

            _netguard.panel_surface = self._question_surface
        except Exception:   # noqa: BLE001
            pass

    def _question_append(self, text: str) -> Block:
        """A QUESTION card goes to the RUNNING TURN's chat (its own context), or the shown
        chat when nothing runs — the same isolation rule every turn write follows."""
        blocks = self.blocks
        turn_blocks = getattr(self, "_turn_blocks", None)
        if getattr(self, "worker", None) is not None and turn_blocks is not None:
            blocks = turn_blocks
        block = Block(Block.QUESTION, text)
        blocks.append(block)
        return block

    def _question_surface(self, info, choices, remaining_s, cancelled, take_remote, by_remote):
        """``netguard.panel_surface``: render the question as a card and wait. Returns the clicked
        ``Choice.key``, ``""`` (settled unanswered) or ``None`` (cannot show → modal dialog)."""
        if self._current_session() is None:
            return None
        from PySide import QtCore as _qc

        qid = str(info.get("id"))
        title = str(info.get("title") or "Oscar needs your decision")
        body = str(info.get("text") or "")
        block = self._question_append(f"{title}\n{body}")
        block.actions = [(f"oscar://answer/{qid}/{choice.key}", choice.label) for choice in choices]
        block.key = qid
        block.detail = "pending"
        self._dirty = True
        self._render()
        # The bar under the transcript is the quick answer surface; the card above is the record.
        self._show_question_bar(f"{title}\n{body}" if body else title,
                                [choice.label for choice in (choices or [])], approve=True)
        self._bar_question_qid = qid      # the bar now speaks for THIS question (answer routing)

        # The loop and its timers belong to the thread that WAITS (the calling thread), never to
        # the panel: parented to the panel they run on the panel's thread, and a question asked
        # from any other thread then waited forever — neither the poll nor the expiry ever fired
        # (measured: the repository suite hung at HEAD 4801d1c as soon as a panel created by an
        # earlier test module held the question surface; a 60 s question never ended).
        loop = _qc.QEventLoop()
        settled: list[str] = []

        def settle(key: str) -> None:
            if settled:
                return
            settled.append(key)
            loop.quit()

        self._open_questions[qid] = {"settle": settle, "block": block,
                                     "choices": list(choices or [])}

        def _expire() -> None:
            settle("")

        timer = _qc.QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(_expire)
        timer.start(max(1, int(float(remaining_s) * 1000)))

        def _poll() -> None:
            if cancelled():
                settle("")
                return
            remote_choice = take_remote()
            if remote_choice is not None:
                by_remote.append(True)
                settle(remote_choice.key)

        poller = _qc.QTimer()
        poller.timeout.connect(_poll)
        poller.start(200)
        try:
            loop.exec_()
        finally:
            timer.stop()
            poller.stop()
            self._open_questions.pop(qid, None)

        key = settled[0] if settled else ""
        self._settle_question(block, key, choices or [], cancelled(), int(float(remaining_s)))
        return key or ""
    def _deliver_question_answer(self, qid: str, key: str) -> None:
        """Settle the open question ``qid`` with ``key`` — the ONE tail every answer path (card
        anchor, QuestionsBar) funnels into, so an answer reaches the waiting worker exactly once."""
        open_q = self._open_questions.pop(qid, None)   # close the double-click window first
        if open_q is None:
            self._flash_status("That question is no longer open.")
            return
        open_q["settle"](key)
        self._dirty = True
        self._render()

    def _question_bar_answer(self, label: str) -> bool:
        """A QuestionsBar option click answers the netguard question the bar was armed with (the
        same waiting worker a card click settles). True = consumed — the label never falls through
        to the chat as a message while a question waits for it."""
        qid = getattr(self, "_bar_question_qid", None)
        if qid is None:
            return False                       # the bar is not showing a netguard question
        open_q = self._open_questions.get(qid)
        if open_q is None:
            self._flash_status("That question is no longer open.")
            return True                        # answered after it settled: report it, never re-send it
        if open_q["block"] not in self.blocks:
            # the question belongs to another chat: chat isolation — answer where it was asked
            self._flash_status("Open this chat to answer that question.")
            return True
        choice = next((c for c in open_q["choices"] if c.label == label), None)
        if choice is None:
            self._flash_status("Pick one of the listed choices.")
            return True                  # not an option: tell the user, do not send it as a message
        self._deliver_question_answer(qid, choice.key)
        return True

    def _question_bar_custom(self, text: str) -> bool:
        """A typed bar answer cannot settle a netguard question (its choices are keyed, not free
        text): say so and consume it — never send it into the chat as if it had been accepted."""
        if getattr(self, "_bar_question_qid", None) is None:
            return False
        self._flash_status("That question needs one of the listed choices.")
        return True

    def _on_question_answer(self, spec: str) -> None:
        """`oscar://answer/<id>/<key>` — a click on a QUESTION card's button."""
        qid, _, key = spec.partition("/")
        open_q = self._open_questions.get(qid)
        if open_q is None:
            self._flash_status("That question is no longer open.")
            return
        block = open_q["block"]
        if block not in self.blocks:
            # the card belongs to another chat: chat isolation — answer where it was asked
            self._flash_status("Open this chat to answer that question.")
            return
        choice = next((c for c in open_q["choices"] if c.key == key), None)
        if choice is not None and getattr(choice, "role", "") in ("RejectRole", "NoRole"):
            text, ok = QtWidgets.QInputDialog.getText(
                self, "Reason (optional)", "Tell Oscar why (optional):")
            if ok and text.strip():
                block.reason = text.strip()
        self._deliver_question_answer(qid, key)

    def _settle_question(self, block, key: str, choices, was_cancelled: bool, timeout_s: int) -> None:
        """Flip the card to its final state (approved / rejected / timeout / cancelled)."""
        if key:
            role = next((getattr(c, "role", "") for c in choices if getattr(c, "key", "") == key), "")
            block.detail = "approved" if role in ("YesRole", "AcceptRole") else "rejected"
        elif was_cancelled:
            block.detail = "cancelled"
        else:
            block.detail = "timeout"
            block.reason = str(timeout_s or 120)
        self._dirty = True
        self._render()
        self._clear_question_bar()   # the question is no longer open

    def _register_ask_surface(self) -> None:
        """Become ``tools_ask.surface``: the ask_user tool renders its decision/wizard cards here. The
        card call is render-and-return — the agent worker waits on ``askuser.REGISTRY``, not on it.

        A panel that is destroyed must stop being the surface (and netguard's): a bound method of a
        deleted widget would fail every later ``ask_user`` with "could not be displayed" until some
        new panel happened to register. ``destroyed`` fires from the C++ destructor; the handler only
        compares Python objects, it never touches the widget, and it hands both surfaces back to the
        previous panel that is still alive (the docked one when a second panel instance was made
        and destroyed)."""
        self._open_asks = getattr(self, "_open_asks", {})
        self._turn_asks = getattr(self, "_turn_asks", [])
        _LIVE_PANELS[:] = [ref for ref in _LIVE_PANELS
                           if ref() is not None and _panel_alive(ref())]
        if not any(ref() is self for ref in _LIVE_PANELS):
            _LIVE_PANELS.append(weakref.ref(self))
        panel = self
        try:
            from . import netguard as _netguard
            from . import tools_ask as _tools_ask

            def _release(*_args):      # the signal passes the dying object: never let it shadow ``panel``
                successor = _previous_living_panel(panel)
                for module, attr in ((_tools_ask, "surface"), (_netguard, "panel_surface")):
                    surface = getattr(module, attr, None)
                    if surface is not None and getattr(surface, "__self__", None) is panel:
                        setattr(module, attr, None)
                if successor is not None:
                    successor._register_ask_surface()
                    successor._register_question_surface()
            self.destroyed.connect(_release)
            _tools_ask.surface = self._ask_surface
        except Exception:   # noqa: BLE001
            pass

    def _ask_questions(self, request) -> list:
        return request.payload.get("wizard") or [request.payload]

    def _ask_active_index(self, state) -> int:
        return next(i for i in range(len(self._ask_questions(state["request"]))) if i not in state["answers"])

    def _ask_card_text(self, request, active: int) -> str:
        """The card body: the question headline (and wizard progress / answered summary)."""
        questions = self._ask_questions(request)
        lines = []
        if request.wizard:
            lines.append(f"Decision wizard — question {active + 1} of {len(questions)}")
        question = questions[active]
        lines.append(question["title"])
        if question.get("subtitle"):
            lines.append(question["subtitle"])
        for i in range(active):
            lines.append("answered: " + questions[i]["title"])
        return "\n".join(lines)

    def _ask_actions(self, request, active: int):
        return [(f"oscar://ask/{request.id}/{active}/{i}", option["label"])
                for i, option in enumerate(self._ask_questions(request)[active]["options"])]

    def _ask_bar(self, request, active: int) -> None:
        question = self._ask_questions(request)[active]
        title = question["title"] + (f"\n{question['subtitle']}" if question.get("subtitle") else "")
        self._show_question_bar(title, [o["label"] for o in question["options"]],
                                position=(question.get("question_index"), question.get("question_count")))
        self._bar_ask_id = request.id     # the bar now speaks for THIS decision card (answer routing)

    def _reveal_for_question(self) -> None:
        """A question must be seen: when the panel is hidden (the user closed its dock) or its own
        floating dock is minimized, show and raise it. The application window itself is never
        restored — that is the user's doing. Never raises: revealing is a courtesy, the question
        stays answerable whenever the panel is reopened."""
        try:
            window = self.window()
            floating = isinstance(window, QtWidgets.QDockWidget)
            if self.isVisible() and not (floating and window.isMinimized()):
                return
            show_panel()
            if floating and window.isMinimized():
                window.showNormal()
        except Exception:  # noqa: BLE001 - presentation must never stop a question
            pass

    def _ask_surface(self, request) -> None:
        """``tools_ask.surface`` (GUI thread): append the decision card for ``request``, arm the bar and
        the settle poller. Raises when no chat is open or the card belongs to another chat — the tool
        then fails honestly instead of leaving an unanswerable question hanging."""
        session = self._current_session()
        if session is None:
            raise RuntimeError("no chat is open to show the decision card in")
        if str(session.get("id") or "") != request.conversation_id:
            raise RuntimeError("the decision belongs to another chat")
        self._reveal_for_question()
        block = self._question_append(self._ask_card_text(request, 0))
        block.key = request.id
        block.detail = "pending"
        block.actions = self._ask_actions(request, 0)
        state = {"request": request, "block": block, "answers": {}, "done": False}
        self._open_asks[request.id] = state
        self._dirty = True
        self._render()
        self._ask_bar(request, 0)

        from PySide import QtCore as _qc

        def _poll() -> None:
            if request.event.is_set():      # settled elsewhere: timeout, Stop, shutdown
                self._settle_ask(state)

        poller = _qc.QTimer(self)
        poller.timeout.connect(_poll)
        poller.start(200)
        state["poller"] = poller

    def _on_ask_answer(self, spec: str) -> None:
        """`oscar://ask/<id>/<question-index>/<option-index>` — an option click on a decision card."""
        rid, _, rest = spec.partition("/")
        qi_text, _, index_text = rest.partition("/")
        state = self._open_asks.get(rid)
        if state is None or state["done"]:
            self._flash_status("That decision is no longer open.")
            return
        try:
            qi, index = int(qi_text), int(index_text)
        except ValueError:
            return
        questions = self._ask_questions(state["request"])
        if not 0 <= qi < len(questions) or qi in state["answers"]:
            return
        options = questions[qi]["options"]
        if not 0 <= index < len(options):
            return
        state["answers"][qi] = {"answer": options[index]["label"], "index": index}
        self._ask_advance(state, qi)

    def _ask_advance(self, state, answered_qi: int) -> None:
        """Record the per-question answer, move the card to the next unanswered question, or resolve
        the request in the registry when the last one is in (the worker wakes on its Event)."""
        from . import askuser

        request = state["request"]
        questions = self._ask_questions(request)
        nxt = next((i for i in range(len(questions)) if i not in state["answers"]), None)
        if nxt is None:
            state["done"] = True
            session = self._current_session()
            conversation = str(session.get("id") or "") if session else request.conversation_id
            payload = ({"answers": [state["answers"][i] for i in range(len(questions))]}
                       if request.wizard else dict(state["answers"][0]))
            ok, err = askuser.REGISTRY.submit_answer(request.id, payload, conversation_id=conversation,
                                                     run_id=request.run_id)
            if not ok:
                state["done"] = False
                state["answers"].pop(answered_qi, None)   # the refused answer must not block the retry
                self._flash_status(f"Answer could not be submitted ({err}). Please try again.")
                return
            self._settle_ask(state)
            return
        block = state["block"]
        block.text = self._ask_card_text(request, nxt)
        block.actions = self._ask_actions(request, nxt)
        self._dirty = True
        self._render()
        self._ask_bar(request, nxt)

    def _open_ask_of_current_chat(self):
        session = self._current_session()
        chat = str(session.get("id") or "") if session else ""
        if not chat:
            return None
        for state in reversed(list(self._open_asks.values())):
            if not state["done"] and state["request"].conversation_id == chat:
                return state
        return None

    def _tracked_ask_state(self):
        """The decision-card state the bar was armed with: ``(state, err)`` — ``err`` flashes and
        consumes when the tracked card settled meanwhile or belongs to another chat."""
        rid = getattr(self, "_bar_ask_id", None)
        if rid is None:
            if getattr(self, "_bar_question_qid", None) is not None:
                return None, ""    # the bar speaks for a netguard question, never a decision card
            return self._open_ask_of_current_chat(), ""      # untracked: the per-chat fallback
        state = self._open_asks.get(rid)
        if state is None:
            return None, "That decision is no longer open."
        session = self._current_session()
        chat = str(session.get("id") or "") if session else ""
        if chat and state["request"].conversation_id != chat:
            return None, "Open this chat to answer that decision."
        return state, ""

    def _ask_bar_answer(self, label: str) -> bool:
        """A QuestionsBar option click answers the open decision card of THIS chat. True = consumed —
        the label never falls through to the chat as a message while the decision waits."""
        state, err = self._tracked_ask_state()
        if err:
            self._flash_status(err)
            return True
        if state is None:
            return False
        qi = self._ask_active_index(state)
        for i, option in enumerate(self._ask_questions(state["request"])[qi]["options"]):
            if option["label"] == label:
                state["answers"][qi] = {"answer": option["label"], "index": i}
                self._ask_advance(state, qi)
                return True
        if getattr(self, "_bar_ask_id", None) is not None:
            self._flash_status("Pick one of the listed choices.")
            return True                  # the bar speaks for this decision: no fall-through to send
        return False

    def _ask_bar_custom(self, text: str) -> bool:
        """A typed bar answer becomes the custom value of the open decision card (when it accepts
        one). True = consumed — never sent into the chat while the decision waits."""
        state, err = self._tracked_ask_state()
        if err:
            self._flash_status(err)
            return True
        if state is None:
            return False
        qi = self._ask_active_index(state)
        question = self._ask_questions(state["request"])[qi]
        if not (question.get("allow_free_text") or question.get("custom_value")):
            if getattr(self, "_bar_ask_id", None) is not None:
                self._flash_status("That decision takes one of the listed choices, not text.")
                return True              # the bar speaks for this decision: no fall-through to send
            return False
        state["answers"][qi] = {"answer": text, "index": -1, "value": text}
        self._ask_advance(state, qi)
        return True

    def _settle_ask(self, state) -> None:
        """Flip the decision card to its final state (answered summary / cancelled / timeout)."""
        from . import askuser

        request = state["request"]
        poller = state.pop("poller", None)
        if poller is not None:
            poller.stop()
            poller.deleteLater()
        self._open_asks.pop(request.id, None)
        self._turn_asks = getattr(self, "_turn_asks", None) or []
        self._turn_asks.append(request.record())      # persisted with the turn (blocks_meta["asks"])
        block = state["block"]
        if request.state == askuser.ANSWERED:
            answers = request.answer.get("answers") if request.wizard else [request.answer]
            block.detail = "answered"
            block.reason = " | ".join(str(a.get("answer")) for a in answers if a)
        else:
            block.detail = str(request.state)
            if request.state == askuser.TIMEOUT:
                # the honest duration the waiter allowed (the render otherwise assumes 120 s)
                block.reason = str(int(round(request.timeout_s)))
        self._dirty = True
        self._render()
        self._clear_question_bar()

    def _settle_typed_clarification(self, text: str, attachments) -> None:
        """Record a custom answer or a new request on this chat's latest open clarification."""
        if not text.strip() and not attachments:
            return
        block = next((b for b in reversed(self.blocks)
                      if b.kind == Block.QUESTION and b.detail == "clarification_pending"), None)
        if block is None:
            return
        try:
            from .flow_intent import answers_open_question

            answered = answers_open_question(
                text, self._session_ledger(), [str(path or "") for path in attachments])
        except Exception:  # noqa: BLE001 - presentation state must not prevent the user's send
            answered = bool(text.strip() or attachments)
        block.detail = "answered" if answered else "superseded"
        block.reason = text.strip() or ("Attached file" if len(attachments) == 1 else "Attached files")
        self._dirty = True
        self._render()
        self._clear_question_bar()   # a typed answer settled the open question

    def _on_clarification_option(self, spec: str) -> None:
        """Send a selected option as the next user turn in the chat that asked it."""
        qid, _, index_text = spec.partition("/")
        block = next((b for b in self.blocks if b.kind == Block.QUESTION and b.key == qid), None)
        if block is None or block.detail != "clarification_pending":
            self._flash_status("That clarification is no longer open.")
            return
        try:
            index = int(index_text)
            target, answer = block.actions[index]
        except (ValueError, IndexError):
            self._flash_status("That answer option is no longer available.")
            return
        if not target.startswith(f"oscar://clarify/{qid}/") or self._busy():
            self._flash_status("This clarification cannot be answered right now.")
            return
        block.detail = "answered"
        block.reason = answer
        self._render()
        self._clear_question_bar()
        self._send_text(answer)

    # -- the chat question bar (seam: panel_questions.QuestionsBar) -----------

    def _mount_questions_bar(self) -> QtWidgets.QWidget:
        """The strip below the transcript, above the composer: ``panel_questions.QuestionsBar``
        when that module exists, a hidden placeholder while it does not (a missing module never
        crashes the shell). ``answered`` / ``custom_answered`` route into the existing steer
        path: an option click answers the open clarification and sends; a custom answer settles
        the question and sends. The in-transcript question cards are unchanged."""
        try:
            from .panel_questions import QuestionsBar
            bar = QuestionsBar()
        except ImportError:
            bar = QtWidgets.QWidget()
            bar.setObjectName("oscarQuestionsBar")
            bar.hide()
            return bar
        bar.setObjectName("oscarQuestionsBar")
        loading = getattr(bar, "load", None)
        if callable(loading):
            self._questions_show = loading       # present a question in the bar
        clearing = getattr(bar, "reset", None)
        if callable(clearing):
            self._questions_clear = clearing
        answered = getattr(bar, "answered", None)
        if answered is not None and hasattr(answered, "connect"):
            answered.connect(lambda text: self._on_bar_answer(str(text)))
        custom = getattr(bar, "custom_answered", None)
        if custom is not None and hasattr(custom, "connect"):
            custom.connect(lambda text: self._on_bar_custom(str(text)))
        return bar

    def _show_question_bar(self, text: str, options, *, approve: bool = False, position=None) -> None:
        """Put an OPEN question in the bar under the transcript (a no-op when the seam is absent).

        ``options`` are the (label) choices; ``text`` may carry a title and body on two lines.
        ``position`` (``(index, count)``) is the question's place in a queue: the bar shows a compact
        "Question n of m" line inside its fixed height.
        The transcript card remains the durable record — the bar is the quick way to answer it.
        A new question re-arms the bar: previous answer routing (netguard question / decision
        card) is dropped — the caller re-declares what the bar now speaks for."""
        self._bar_question_qid = None
        self._bar_ask_id = None
        show = getattr(self, "_questions_show", None)
        if not callable(show):
            return
        labels = [str(option) for option in (options or [])][:6]
        data = {"text": str(text or ""), "options": labels, "approve": bool(approve),
                "allow_custom": True}
        if position and all(isinstance(v, int) and v > 0 for v in position):
            data["question_index"], data["question_count"] = position
        try:
            show(data)
        except Exception as e:   # noqa: BLE001 - the transcript cards still work
            self._log_panel_error("question_bar", e)

    def _clear_question_bar(self) -> None:
        self._bar_question_qid = None
        self._bar_ask_id = None
        clear = getattr(self, "_questions_clear", None)
        if callable(clear):
            try:
                clear()
            except Exception as e:   # noqa: BLE001
                self._log_panel_error("question_bar_clear", e)

    def _on_bar_answer(self, text: str) -> None:
        """``QuestionsBar.answered``: the chosen option settles whatever the bar speaks for — the
        open decision card, the open netguard question, or the open clarification (which becomes
        the next user message). An answer for a waiting question is NEVER sent as a message."""
        answer = str(text or "").strip()
        if not answer:
            return
        if self._ask_bar_answer(answer):
            return
        if self._question_bar_answer(answer):
            return
        block = next((b for b in reversed(self.blocks)
                      if b.kind == Block.QUESTION and b.detail == "clarification_pending"), None)
        if block is not None:
            block.detail = "answered"
            block.reason = answer
            self._dirty = True
            self._render()
        self._send_or_steer(answer)

    def _on_bar_custom(self, text: str) -> None:
        """``QuestionsBar.custom_answered``: a typed answer settles the open clarification the
        same way the composer's would, then sends; a waiting question that cannot take free text
        reports that instead of silently sending the text into the chat."""
        answer = str(text or "").strip()
        if not answer:
            return
        if self._ask_bar_custom(answer):
            return
        if self._question_bar_custom(answer):
            return
        self._settle_typed_clarification(answer, [])
        self._send_or_steer(answer)

    def _send_or_steer(self, text: str) -> None:
        """Deliver ``text`` from the question bar: a new turn when idle, the steer path
        (queued bubble) while a turn runs."""
        if self._busy():
            self.input.setPlainText(text)
            self._steer_while_busy()
            return
        self._send_text(text)


# ---------------------------------------------------------------------------
# Dock integration


def show_panel() -> None:
    """Create or raise the Oscar dock panel on the main window."""
    from . import params as _params
    from .cad import dispatch as _dispatch

    _dispatch.init()  # GUI thread here; arms the cross-thread dispatcher
    settings_ui.account_hub()   # the account hub lives on the GUI thread too (it receives the sign-in's on_change)
    mw = Gui.getMainWindow()
    dock = mw.findChild(QtWidgets.QDockWidget, DOCK_OBJECT_NAME)
    if dock is None:
        dock = QtWidgets.QDockWidget("Oscar", mw)
        dock.setObjectName(DOCK_OBJECT_NAME)
        dock.setWidget(OscarPanel())
        # Stored in Oscar's own settings file (FreeCAD's user
        # parameters can be silently dropped on exit — see freecad/Oscar/params.py).
        mw.addDockWidget(QtCore.Qt.DockWidgetArea(_restored_dock_area()), dock)
        dock.setFloating(_params.get_bool("DockFloating", False))
        _apply_default_dock_geometry(dock)
        mw.resizeDocks([dock], [400], QtCore.Qt.Orientation.Horizontal)

        # Keep floating state in sync so a restart restores the same layout.
        dock.dockLocationChanged.connect(
            lambda area=None, *_args: _save_dock_state(mw, dock, area))
        dock.topLevelChanged.connect(lambda floating: _save_floating(bool(floating)))
    dock.show()
    dock.raise_()


_DOCK_AREAS = (1, 2, 4, 8)  # Qt left, right, top, bottom — 2 (right) default


def _apply_default_dock_geometry(dock: QtWidgets.QDockWidget) -> None:
    """Apply the controlled default dock size (constants above). Called once at creation; the
    minimums survive every later docking/floating, and no chat content can push past them in
    the other direction either — the panel's size hints are content-independent."""
    dock.setMinimumWidth(DOCK_MIN_WIDTH)
    dock.setMinimumHeight(DOCK_MIN_HEIGHT)
    dock.resize(DOCK_DEFAULT_WIDTH, DOCK_DEFAULT_HEIGHT)


def _dock_area_value(area) -> int:
    """A Qt.DockWidgetArea as the plain int kept in settings (PySide6 enums
    are not int()-able; they carry .value)."""
    try:
        return int(getattr(area, "value", area))
    except (TypeError, ValueError):
        return 0


def _restored_dock_area() -> int:
    area = _params.get_int("DockArea", 2)
    return area if area in _DOCK_AREAS else 2


def _save_dock_state(mw, dock, area=None) -> None:
    """Remember where the dock is. Runs from a Qt signal: a settings file that is locked right now
    (``params.SettingsUnavailable``, nothing written) only costs this one update, never an exception in Qt."""
    value = _dock_area_value(area if area is not None
                             else dockWidgetAreaOf(mw, dock))
    try:
        # a floating dock reports NoDockWidgetArea (0); keep its last docked side
        if value in _DOCK_AREAS:
            _params.set_int("DockArea", value)
        _params.set_bool("DockFloating", dock.isFloating())
    except OSError as e:
        App.Console.PrintLog(f"Oscar: the dock position was not saved: {e}\n")


def _save_floating(floating: bool) -> None:
    try:
        _params.set_bool("DockFloating", floating)
    except OSError as e:   # see _save_dock_state
        App.Console.PrintLog(f"Oscar: the dock state was not saved: {e}\n")


def dockWidgetAreaOf(mw, dock):
    return mw.dockWidgetArea(dock)
