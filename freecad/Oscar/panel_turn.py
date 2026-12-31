"""The live turn of the Oscar panel: what the worker's signals do to the screen, as a mixin of ``OscarPanel``.

Signals consumed. The legacy ones keep their exact behaviour (``text_delta``,
``reasoning_delta``, ``tool_started``, ``tool_finished``, ``turn_finished``, ``notice``, ``flow_paused``); the
additive ones feed a ``panel_render.TurnView`` and the widgets built here:

- ``plan_changed`` -> the compact, initially collapsed plan strip (``plan:toggle`` expands it on demand) and
  ``session["ledger"]`` (what the next turn carries over);
- ``step_started`` / ``step_finished`` -> the SAME ``Step`` row the legacy ``tool_started`` created (rich view:
  title, delta, health, thumbnail, code / output on demand; the legacy ``tool_finished`` that follows never
  replaces what ``step_finished`` set; never two rows for one call);
- ``progress`` -> the heartbeat row (``round 7/30 · BUILD · thinking 12 s``), re-drawn once a second by the panel's
  own timer, and the Act-now button;
- ``round_reset`` -> the partial reply of the round is void and is removed;
- ``artifacts_changed`` -> the artifacts strip; ``turn_outcome`` -> the outcome badge on the card header and the
  Build Summary card, which is rendered ONCE (``turn_finished``'s text is cut at the first ``## Build Summary``);
- ``account_problem`` (just before ``turn_outcome``: the turn failed for an OriginShape account reason) -> the
  matching ``ACCOUNT`` card replaces the raw "Provider error: ..." line (``panel_render.account_problem_card``), and
  when the turn's very first request failed the message goes back into the input (``_give_back_turn``).

When the turn has ended (answered, failed or stopped; not when its message went back to the input), ``_record_turn``
hands it to ``freecad.Oscar.records``, whichever AI answered it (``records.applies``: only while the user shares their
chats and is signed in to an account that accepted the current Terms, never for a workspace turn).

Thumbnails: each snapshot PNG is decoded once into ``self._thumbs`` and served to the log document by URL
(``panel_blocks.LogBrowser``); the registration is repeated after every ``setHtml``.

Provider call ids are not unique across turns (some local servers answer ``call_0`` every time), so rows and
thumbnails are keyed by ``panel_render.unique_call_id`` (turn sequence + ordinal + id).

The mixin relies on the host panel for ``blocks``, ``worker``, ``log``, ``_append``, ``_render``, ``_set_status``,
``_set_busy``, ``_on_notice``, ``_current_session`` / ``_session_ledger`` / ``_project_of`` / ``_persist_*``
(``panel_session``), ``_MUTATING_TOOLS`` and the status / render timers.
"""

import json
import os
import time

from PySide import QtCore, QtWidgets

from . import panel_theme as _theme
from .panel_blocks import Block, Step, ThumbCache, _accent, _font_size, _muted
from .turnlog import log_event
from .panel_render import (RECON_STAGE_WORDS, TurnView, account_problem_card, artifacts_strip_html,
                           header_text, make_turn_meta, outcome_badge, parse_clarification,
                           plan_strip_html, split_build_summary, trim_turn_metas, unique_call_id)

# Status texts that only mean "busy": the first streamed text supersedes them. Anything else (waiting
# for an approval, pausing, stopping, a tool name) stays until the next status change.
_GENERIC_STATUS = ("Thinking", "Working…")
_PROVIDER_ACTIVITIES = ("thinking", "writing", "tool_args")   # Act now only makes sense while a provider call is open
_MAX_THUMB_LOADS_PER_PASS = 2                                 # decode at most this many PNGs in one render pass
_HEARTBEAT_STALL_S = 2.5                                      # a 1 s timer this late = the event loop was stalled (P0-a)


class _StallLedger:
    """#59: per-turn aggregation of the P0-a event-loop stall monitor — the interaction-level
    freeze record. One heartbeat at a time it counts stalls (a fire later than the threshold
    while a turn is active), the total frozen seconds, the worst gap and the activity at the
    worst stall, and emits ONE ``gui_stall_summary`` at the turn's end (turnlog's ``gui_stall``
    events keep firing one-per-stall as before). Pure timestamp bookkeeping — the heartbeat
    slot feeds it, the tests drive it directly. It never terminates or interrupts anything:
    it records, and the health reports read."""

    def __init__(self, threshold_s: float = _HEARTBEAT_STALL_S):
        self.threshold_s = float(threshold_s)
        self._last: float | None = None
        self.stalls = 0
        self.total_s = 0.0
        self.worst_s = 0.0
        self.worst_activity: str | None = None

    def fire(self, now: float, worker_active: bool, activity: str = "") -> dict | None:
        """One heartbeat at ``now``: returns the stall event dict when this fire is late
        (gap over the threshold) and a turn is active — the late fire itself resets the
        baseline — otherwise ``None``. The baseline advances on every fire, idle or not,
        so a turn's first heartbeat never counts the idle gap before it."""
        previous, self._last = self._last, now
        if previous is None or not worker_active:
            return None
        gap = now - previous
        if gap <= self.threshold_s:
            return None
        self.stalls += 1
        self.total_s += gap
        if gap > self.worst_s:
            self.worst_s, self.worst_activity = gap, activity
        return {"seconds": round(gap, 1), "activity": activity}

    def summary(self) -> dict | None:
        """The turn-end record, or ``None`` when no stall fired during the turn."""
        if not self.stalls:
            return None
        return {"stalls": self.stalls, "total_s": round(self.total_s, 1),
                "worst_s": round(self.worst_s, 1), "worst_activity": self.worst_activity}

    def reset(self) -> None:
        self._last = None
        self.stalls = 0
        self.total_s = 0.0
        self.worst_s = 0.0
        self.worst_activity = None


class TurnMixin:
    """Live-turn methods of the panel (see the module docstring)."""

    # ------------------------------------------------------------------
    # construction (called by OscarPanel.__init__ / _build_ui)
    # ------------------------------------------------------------------

    def _init_turn_state(self) -> None:
        self._turn_view: TurnView | None = None
        self._turn_seq = 0                              # keys rows and thumbnails of one turn apart from every other turn
        self._beat_at: float | None = None              # P0-a: last heartbeat fire; a late fire = an event-loop stall
        self._stall_ledger = _StallLedger()             # #59: per-turn stall aggregation (the gui_stall_summary record)
        self._worker_was_active = False                 # #59: the worker -> None transition emits the turn's summary
        self._steps_by_call: dict[str, Step] = {}
        self._thumbs = ThumbCache()
        self._thumb_retry = False
        self._plan_collapsed = True
        self._plan_rendered_collapsed = True
        self._plan_markup = ""
        self._artifacts: dict | None = None
        self._artifacts_markup = ""
        self._turn_outcome = ("", "")
        self._turn_request = ""
        self._act_now_armed = True
        # ``_carry_images`` is a PER-SESSION property (panel_session): images of an undelivered steer ride
        # the chat that steered them, never the one shown when the turn ends.
        self._turn_account: dict | None = None           # this turn's account_problem payload, decoded
        self._turn_sent: dict | None = None              # what _send put in (for _give_back_turn and the record)
        self._turn_ref: dict | None = None               # {"chat_id", "turn"} of the turn that ended last (ratings)
        self._turn_session: dict | None = None           # the chat that started the running turn (its history/plan/folder)
        self._waiting_sends: list[dict] = []             # sends queued in OTHER chats while a turn runs (see panel)
        self._persist_target: dict | None = None         # the chat a scheduled persist belongs to (panel_session)

    def _turn_chat(self) -> dict | None:
        """The chat the running turn belongs to (its history, plan and project folder): the chat that
        started it, not whichever is shown meanwhile."""
        session = getattr(self, "_turn_session", None)
        return session if session is not None else self._current_session()

    def _turn_chat_shown(self) -> bool:
        """Whether the RUNNING turn's chat is the one on screen: its live controls (pause, stop, Esc,
        heartbeat) and its status line show only there."""
        session = getattr(self, "_turn_session", None)
        return session is None or session is self._current_session()

    def _build_flow_widgets(self) -> None:
        """The plan strip, the artifacts strip, the heartbeat row (the host places them in its layout)."""
        self.plan_strip = QtWidgets.QTextBrowser()
        self.plan_strip.setObjectName("oscarPlanStrip")
        self.plan_strip.setOpenLinks(False)
        self.plan_strip.setOpenExternalLinks(False)
        self.plan_strip.anchorClicked.connect(self._on_anchor)
        self.plan_strip.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.plan_strip.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.plan_strip.setMinimumHeight(0)
        self.plan_strip.hide()
        self._plan_animation = QtCore.QPropertyAnimation(self.plan_strip, b"maximumHeight", self)
        self._plan_animation.setDuration(150)
        self._plan_animation.setEasingCurve(QtCore.QEasingCurve.OutCubic)

        self.artifacts_strip = QtWidgets.QLabel()
        self.artifacts_strip.setObjectName("oscarArtifactsStrip")
        self.artifacts_strip.setTextFormat(QtCore.Qt.RichText)
        self.artifacts_strip.setWordWrap(True)
        self.artifacts_strip.setOpenExternalLinks(False)
        self.artifacts_strip.linkActivated.connect(self._on_anchor_text)
        self.artifacts_strip.hide()

        self.activity_dot = QtWidgets.QLabel("●")
        self.activity_dot.setObjectName("oscarActivityDot")
        self.activity_dot.setStyleSheet(f"color:{_theme.TOKENS['attention']};font-size:10px;")
        self.activity_dot.setFixedWidth(12)
        self.activity_effect = QtWidgets.QGraphicsOpacityEffect(self.activity_dot)
        self.activity_effect.setOpacity(0.35)
        self.activity_dot.setGraphicsEffect(self.activity_effect)
        self.activity_pulse = QtCore.QPropertyAnimation(self.activity_effect, b"opacity", self)
        self.activity_pulse.setDuration(1150)
        self.activity_pulse.setStartValue(0.35)
        self.activity_pulse.setEndValue(1.0)
        self.activity_pulse.setLoopCount(-1)
        self.activity_pulse.setEasingCurve(QtCore.QEasingCurve.InOutSine)
        self.activity_dot.hide()

        self.heartbeat_label = QtWidgets.QLabel("")
        self.heartbeat_label.setObjectName("oscarHeartbeat")
        self.heartbeat_label.setTextFormat(QtCore.Qt.PlainText)   # the tool name comes from the model: never markup
        self.heartbeat_label.setStyleSheet(f"color:{_muted()};font-size:small;")
        self.act_now_btn = QtWidgets.QPushButton("Act now")
        self.act_now_btn.setObjectName("oscarActNowButton")
        self.act_now_btn.setToolTip("Stop the model's thinking and make it act now")
        self.act_now_btn.setFlat(True)
        self.act_now_btn.setStyleSheet(
            "QPushButton { padding:1px 8px; border:1px solid rgba(128,128,128,0.4); border-radius:8px;"
            " font-size:small; }")
        self.act_now_btn.clicked.connect(self._act_now)
        # Pause/resume lives here (shell redesign): the composer's trailing slot is the
        # Send/Stop toggle, so the flow's pause control moved into the heartbeat row.
        self.pause_btn = QtWidgets.QToolButton()
        self.pause_btn.setObjectName("oscarPauseButton")
        self.pause_btn.setText("⏸")
        self.pause_btn.setToolTip("Pause after the current step (Esc cancels)")
        self.pause_btn.clicked.connect(self._on_pause_button)
        self.heartbeat_row = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.heartbeat_row)
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(6)
        row.addWidget(self.activity_dot)
        row.addWidget(self.heartbeat_label, 1)
        row.addWidget(self.pause_btn)
        row.addWidget(self.act_now_btn)
        self.heartbeat_row.hide()

        self._heartbeat_timer = QtCore.QTimer(self)
        self._heartbeat_timer.setInterval(1000)
        self._heartbeat_timer.timeout.connect(self._update_heartbeat)
        self._persist_timer = QtCore.QTimer(self)
        self._persist_timer.setSingleShot(True)
        self._persist_timer.setInterval(1500)
        self._persist_timer.timeout.connect(self._persist_scheduled)

    # ------------------------------------------------------------------
    # plan strip / artifacts strip / heartbeat
    # ------------------------------------------------------------------

    def _plan_source(self) -> dict | None:
        view = self._turn_view
        if self.worker is not None and view is not None and view.plan is not None and self._turn_chat_shown():
            return view.plan_view()   # the live plan of the running turn — only while its chat is the one shown
        return self._session_ledger()

    def _refresh_plan_strip(self) -> None:
        """Redraw the pinned plan strip from the live ledger (or the chat's stored one); hidden without steps.
        The strip lives on the Chat page — the tab shell shows and hides it with that page. The
        markup is compared first: a progress tick that changes nothing visible costs one string compare."""
        markup = plan_strip_html(self._plan_source(), accent=_accent(), muted=_muted(),
                                 collapsed=self._plan_collapsed)
        if markup == self._plan_markup:
            return
        self._plan_markup = markup
        if not markup:
            self._plan_animation.stop()
            self.plan_strip.clear()
            self.plan_strip.hide()
            return
        bar = self.plan_strip.verticalScrollBar()
        scrolled = bar.value()
        appearing = self.plan_strip.isHidden()
        self.plan_strip.setHtml(f"<html><body style='font-size:{_font_size()}pt;'>{markup}</body></html>")
        self.plan_strip.setVisible(True)
        if appearing:   # a subtle 120–180 ms appear, never blocking the GUI thread
            _theme.fade_in(self.plan_strip)
        animate = self._plan_rendered_collapsed != self._plan_collapsed
        self._fit_plan_strip(animate=animate)
        self._plan_rendered_collapsed = self._plan_collapsed
        bar.setValue(min(scrolled, bar.maximum()))   # a plan the user scrolled stays where it was

    def _fit_plan_strip(self, *, animate: bool = False) -> None:
        """Height of the strip: its content, at most about 30% of the panel (it scrolls beyond that)."""
        document = self.plan_strip.document()
        width = self.plan_strip.viewport().width()
        document.setTextWidth(max(160, width))
        wanted = int(document.size().height()) + 12
        limit = max(90, int(self.height() * 0.22))
        target = min(wanted, limit)
        animation = getattr(self, "_plan_animation", None)
        if animate and animation is not None and self.plan_strip.isVisible():
            current = max(0, self.plan_strip.height())
            animation.stop()
            self.plan_strip.setMaximumHeight(max(current, target))
            animation.setStartValue(current)
            animation.setEndValue(target)
            animation.start()
        else:
            self.plan_strip.setMaximumHeight(target)

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if not self.plan_strip.isHidden():
            self._fit_plan_strip()

    def _artifacts_of(self, session: dict | None) -> dict | None:
        """The artifacts payload of ``session`` read from its Project folder (``None`` without a folder)."""
        project = self._project_of(session)
        root = getattr(project, "root", "") if project is not None else ""
        if not root or not os.path.isdir(root):
            return None
        try:
            files = list(project.artifact_list())
        except Exception as e:  # noqa: BLE001
            self._log_panel_error("artifact_list", e)
            files = []
        return {"project_dir": root, "files": files}

    def _refresh_artifacts_strip(self) -> None:
        markup = artifacts_strip_html(self._artifacts, muted=_muted())
        if markup == self._artifacts_markup:
            return
        self._artifacts_markup = markup
        self.artifacts_strip.setText(markup)
        self.artifacts_strip.setVisible(bool(markup))

    def _refresh_session_widgets(self) -> None:
        """The chat changed (switched, cleared, restored): plan strip, artifacts strip and heartbeat follow."""
        session = self._current_session()
        self._artifacts = self._artifacts_of(session)
        self._plan_markup = "\u0000"   # force one redraw
        self._refresh_plan_strip()
        self._refresh_artifacts_strip()
        self._update_heartbeat()

    def _update_heartbeat(self) -> None:
        """Show a short, user-facing description derived from the worker's current progress state — shown
        in the running turn's chat only (another chat's screen is idle).

        P0-a (2026-12-04 brief) — production event-loop stall monitor: this slot is driven by a 1 s
        QTimer on the GUI thread, so a fire that arrives late means the loop could not run (a plain
        GUI task, a kernel call, a modal). One ``gui_stall`` event per stall — the late fire itself
        resets the baseline — naming the activity and the length; nothing is logged while no turn is
        active. This is the GUI harness's longest-silence measurement shipped as a permanent,
        log-visible guard.

        #59 — the per-turn ``_StallLedger`` aggregates the same fires (count, total frozen seconds,
        worst gap, activity at the worst) and emits one ``gui_stall_summary`` when the turn ends, so
        a health report names the interaction-level problem in a single record. Recording only —
        nothing here interrupts or terminates anything."""
        now = time.monotonic()
        self._beat_at = now
        view = self._turn_view
        activity = ""
        if view is not None and isinstance(view.progress, dict):
            activity = str(view.progress.get("activity") or "")
        ledger = getattr(self, "_stall_ledger", None)
        busy = self.worker is not None
        if ledger is not None:
            event = ledger.fire(now, busy, activity)
            if event is not None:
                log_event("gui_stall", **event)
            if getattr(self, "_worker_was_active", False) and not busy:
                summary = ledger.summary()
                if summary is not None:
                    log_event("gui_stall_summary", **summary)
                ledger.reset()
            self._worker_was_active = busy
        busy = self.worker is not None and self._turn_chat_shown()
        self.heartbeat_row.setVisible(busy)
        self.activity_dot.setVisible(busy)
        if not busy:
            return
        view = self._turn_view
        activity = ""
        phase = ""
        if view is not None and isinstance(view.progress, dict):
            activity = str(view.progress.get("activity") or "")
            phase = str(view.progress.get("phase") or "").upper()
        sticky = str(getattr(self, "_status", "") or "").lower()
        if activity == "waiting_approval" or "approval" in sticky:
            text = "Oscar is waiting for your approval…"
        elif activity == "paused" or "paus" in sticky:
            text = "Oscar is paused."
        elif "stopp" in sticky:
            text = "Oscar is stopping…"
        elif activity == "retrying":
            text = "Oscar is retrying the current step…"
        elif activity == "validating" or phase == "VERIFY":
            text = "Oscar is validating the geometry…"
        elif activity in RECON_STAGE_WORDS:      # a mesh reconstruction stage (tools_recon progress)
            text = f"Oscar is {RECON_STAGE_WORDS[activity]}…"
        elif activity == "feature_built":
            # #58: the live feature feed — one payload per built feature
            index = total = None
            if view is not None and isinstance(view.progress, dict):
                index, total = view.progress.get("index"), view.progress.get("total")
            text = ("Oscar is building the model…"
                    + (f" · feature {index}/{total}" if index is not None and total else ""))
        elif activity == "running_tool":
            text = ("Oscar is building the model…" if phase == "BUILD" else
                    "Oscar is checking the source model…" if phase == "SOURCE" else
                    "Oscar is working on the current step…")
        elif phase == "PLAN":
            text = "Oscar is planning the construction…"
        elif phase == "SOURCE":
            text = "Oscar is analysing the source geometry…"
        elif phase == "DELIVER":
            text = "Oscar is preparing the result…"
        elif activity in _PROVIDER_ACTIVITIES:
            text = "Oscar is thinking…"
        else:
            text = "Oscar is working…"
        # #58: quantitative progress — the reconstruct tool's stage table sends
        # ``progress_pct`` with each stage boundary (a stage that cannot be pre-counted
        # sends none: the indeterminate state, the elapsed time stays visible). The
        # percentage is APPENDED to the heartbeat text, never replacing the stage word.
        pct = (view.progress.get("progress_pct")
               if view is not None and isinstance(view.progress, dict) else None)
        if isinstance(pct, (int, float)) and 0 <= pct <= 100:
            text = f"{text} · {int(pct)}%"
        self.heartbeat_label.setText(text)
        paused = bool(getattr(self, "_paused", False))
        self.pause_btn.setVisible(busy)
        self.pause_btn.setText("▶" if paused else "⏸")
        self.pause_btn.setToolTip("Resume" if paused else "Pause after the current step (Esc cancels)")
        self.act_now_btn.setEnabled(self._act_now_armed and activity in _PROVIDER_ACTIVITIES
                                    and callable(getattr(self.worker, "act_now", None)))
        self.act_now_btn.setVisible(callable(getattr(self.worker, "act_now", None)))

    def _act_now(self) -> None:
        """Act-now button: ask the worker to cut the current provider generation and act (watchdog path)."""
        act = getattr(self.worker, "act_now", None)
        if not callable(act):
            return
        self._act_now_armed = False   # one press per round: each press counts toward the watchdog's trip budget
        self.act_now_btn.setEnabled(False)
        try:
            act()
        except Exception as e:  # noqa: BLE001
            self._set_status(f"Could not ask Oscar to act now: {e}")
            return
        self._set_status("Asking Oscar to stop thinking and act…")

    # ------------------------------------------------------------------
    # thumbnails
    # ------------------------------------------------------------------

    def _abs_snapshot(self, path: str) -> str:
        """``path`` made absolute: a stored relative path is resolved against the chat's project folder."""
        if not path or os.path.isabs(path):
            return path
        project = self._project_of(self._turn_chat())
        root = getattr(project, "root", "") if project is not None else ""
        return os.path.join(root, path) if root else path

    def _mark_snapshot_missing(self, view) -> None:
        view.snapshot_path = ""
        view.snapshot_note = view.snapshot_note or "snapshot file not found"
        view.touch()

    def _register_thumbnails(self) -> None:
        """After every ``setHtml``: decode the thumbnails the rows need (at most two PNGs per pass, the rest on
        the next one) and hand every cached image to the new document. A file that cannot be read turns its row
        into the muted ``snapshot_note`` instead of a broken image.

        Only the rows that are DRAWN need an image: the step rows of an expanded card (a collapsed card shows its
        header alone) and the thumbnails of a restore card. Those are protected from eviction, so the cache can
        always hold what is on screen: with more steps than the cache has room for, evicting a thumbnail that the
        next pass needs again made the retry loop re-render the whole log forever."""
        missing = False
        keep: set[str] = set()
        for block in self.blocks:
            if block.kind == Block.RESTORE and block.thumbs:
                keep |= block.thumbs
            elif block.kind == Block.PREVIEW and block.call_id:
                keep.add(block.call_id)
                if block.snapshot_path and not self._thumbs.has(block.call_id):
                    self._thumbs.load(block.call_id, block.snapshot_path, keep=keep)
        for block in self.blocks:
            if block.kind == Block.RESTORE and block.thumbs:
                alive = {t for t in block.thumbs if self._thumbs.has(t)}
                if alive != block.thumbs:   # the cache evicted some: the card must not point at vanished images
                    block.thumbs = alive
                    missing = True
        # Process snapshots are loaded only when the user opens the detailed Log tab; decoding them
        # on every completed geometry step stalls the GUI on workflows with many screenshots.
        self.log.register_thumbnails(self._thumbs)
        if missing and not self._thumb_retry:
            self._thumb_retry = True
            QtCore.QTimer.singleShot(0, self._retry_render)

    def _retry_render(self) -> None:
        self._thumb_retry = False
        self._render()

    # ------------------------------------------------------------------
    # the turn card
    # ------------------------------------------------------------------

    def _ensure_turn_view(self) -> TurnView:
        if self._turn_view is None:
            self._turn_view = TurnView()
        return self._turn_view

    def _ensure_card(self) -> Block:
        """This turn's single process card: thoughts AND tool steps."""
        if self._turn_card is None:
            card = self._turn_append(Block.TOOL, "")
            card.expanded = True
            card.t0 = time.monotonic()
            card.snapshot = self._turn_snapshot
            card.workspace_message = str((self._turn_sent or {}).get("workspace_message") or "")
            self._turn_card = card
            if not self._status_timer.isActive():
                self._status_timer.start()  # drives the Working… timer
        return self._turn_card

    def _close_live_thought(self):
        card = self._turn_card
        if card is None or not card.steps:
            return
        last = card.steps[-1]
        if last.is_thought and last.dur == 0:
            last.dur = max(0.0, time.monotonic() - (last.t0 or time.monotonic()))
            last.expanded = False
            if self._turn_view is not None:
                self._turn_view.add_thought(last.dur)

    def _close_remark(self):
        card = self._turn_card
        if card is None or not card.steps:
            return
        last = card.steps[-1]
        if last.plain and last.live:
            last.live = False

    def _fold_open_text(self):
        """A pre-tool remark ("Let me set that up…") is not an answer —
        fold it into the process card as a muted note instead of leaving a
        frozen message above the live thinking (Claude/GPT chat layout:
        only final answers render as messages)."""
        block = self._current
        self._current = None
        blocks = self._turn_target_blocks()
        if block is not None and block in blocks:
            # the remark moves INTO the card; left in place it would also
            # render as a chat message above the card (shown twice)
            blocks.remove(block)
        if block is None or not block.text.strip():
            return
        card = self._ensure_card()
        note = Step(summary=block.text.strip())
        note.plain = True
        card.steps.append(note)

    # -- legacy streaming callbacks (GUI thread, via queued signal connections) -----------------------

    def _on_reasoning_delta(self, chunk: str):
        # Reasoning models think before EACH round; every round becomes a
        # step inside the turn's process card, streaming its tail in gray.
        self._fold_open_text()
        self._close_remark()
        card = self._ensure_card()
        last = card.steps[-1] if card.steps else None
        if not (last and last.is_thought and last.dur == 0):
            last = Step(is_thought=True)
            last.t0 = time.monotonic()
            card.steps.append(last)
            card.expanded = True  # a new thinking round re-opens the card
        last.detail += chunk
        self._dirty = True  # the throttle only renders when dirty
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _on_text_delta(self, chunk: str):
        self._close_live_thought()
        if self._status in _GENERIC_STATUS:  # the model is visibly typing now
            self._status = ""
        if self._turn_card is not None:
            # Mid-flow remarks stream INSIDE the process card as a live
            # gray note — they never render as chat messages (so a
            # minimized card stays minimized); the round's final text
            # becomes the answer message when the turn ends.
            card = self._turn_card
            last = card.steps[-1] if card.steps else None
            if not (last and last.plain and last.live):
                last = Step("note")
                last.summary = ""   # Step() falls back to the name for an empty summary: the note starts blank
                last.plain = True
                last.live = True
                card.steps.append(last)
            last.summary += chunk
        else:
            if self._current is None:
                self._start_assistant_block()
            self._stream_buffer += chunk
            self._current.text = self._stream_buffer
        self._dirty = True  # the throttle only renders when dirty
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _on_tool_started(self, name: str):
        # Close the streaming block (model text preceding tool calls is
        # folded into the card) and add the call to this turn's card.
        self._render_timer.stop()
        self._flush_render()
        self._close_live_thought()
        self._close_remark()
        self._fold_open_text()
        card = self._ensure_card()
        step = Step(name, summary=f"{name} …")
        card.steps.append(step)
        self._active_step = step
        self._tool_t0 = time.monotonic()
        self._set_status(f"Running {name}")
        self._render()

    def _refresh_view_live(self, tool_label: str) -> None:
        """Throttled fit during a turn (follow-the-build, ``panel_follow``: never when the user moved the camera
        since the last fit) — only from the GUI thread (this is a slot on the worker's signals, already queued
        here)."""
        now = time.monotonic()
        if now - getattr(self, "_last_live_fit", 0.0) < 0.8:
            return
        self._last_live_fit = now
        self._fit_camera()

    def _refresh_credits_live(self) -> None:
        """During a turn on the OriginShape account, refresh the credits badge at most every 5 s: each tool call
        follows a model request the server has already settled, so the badge follows the spend as Oscar works
        (the end of the turn still forces a final refresh)."""
        sent = getattr(self, "_turn_sent", None)
        if not (sent and sent.get("account")):
            return
        now = time.monotonic()
        if now - getattr(self, "_last_live_credits", 0.0) < 5.0:
            return
        self._last_live_credits = now
        self._refresh_account(force=True, render=False)

    def _on_tool_finished(self, summary: str, ok: bool, result_text: str):
        self._close_live_thought()
        self._refresh_credits_live()
        step = self._active_step
        self._active_step = None
        dur = time.monotonic() - self._tool_t0 if self._tool_t0 else 0.0
        self._tool_t0 = 0.0
        if step is None:
            step = Step(summary or "tool")
            if self._turn_card is not None:
                self._turn_card.steps.append(step)
        step.summary = summary or "done"
        rich = step.view is not None and not step.view.running
        if rich:
            # step_finished already filled the row (full output, code, delta, health, thumbnail): the legacy
            # signal only completes what is still missing and never replaces the detail
            if step.ok is None:
                step.ok = ok
            if not step.dur:
                step.dur = dur
        else:
            step.ok = ok
            step.dur = dur
            step.detail = result_text.rstrip()
            step.expanded = not ok  # failures open with full context
        if ok:
            self._turn_used_cad = True
        self._set_status("Thinking")
        name = summary.split("(", 1)[0].strip()
        if ok and name in self._MUTATING_TOOLS:
            self._turn_mutated = True
            self._refresh_view_live(name)
        self._render()

    # -- new signals -----------------------------------------------------------------------------------

    def _unique_payload(self, payload) -> dict | None:
        """The decoded step payload with its ``call_id`` replaced by the turn-unique key (``None`` when the
        payload is not a JSON object)."""
        try:
            data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        data = dict(data)
        data["call_id"] = unique_call_id(data, self._turn_seq)
        return data

    def _on_plan_changed(self, payload) -> None:
        view = self._ensure_turn_view()
        if not view.on_plan(payload):
            return
        session = self._turn_chat()
        if session is not None:
            session["ledger"] = dict(view.plan)   # the plan the next turn carries over
        if self._artifacts is None and self._turn_chat_shown():
            self._artifacts = self._artifacts_of(session)   # the first plan of a work turn: the folder exists now
            self._refresh_artifacts_strip()                 # the strip shows the chat on screen
        self._refresh_plan_strip()
        self._persist_soon(session)

    def _on_step_started(self, payload) -> None:
        data = self._unique_payload(payload)
        if data is None:
            return
        view = self._ensure_turn_view().on_step_started(data)
        if view is None:
            return
        step = self._active_step
        if step is None or step.view is not None:
            # a worker that did not emit tool_started first, or a stale row of the previous call
            self._on_tool_started(view.name or "tool")
            step = self._active_step
        step.view = view
        step.call_id = view.call_id
        self._steps_by_call[view.call_id] = step
        self._act_now_armed = True
        self._set_status(f"Running {view.label}")
        self._render()

    def _on_step_finished(self, payload) -> None:
        data = self._unique_payload(payload)
        if data is None:
            return
        view = self._ensure_turn_view().on_step_finished(data)
        if view is None:
            return
        step = self._steps_by_call.get(view.call_id)
        if step is None:
            step = self._active_step if (self._active_step is not None and self._active_step.view is None) else None
            if step is None:
                step = Step(view.name or "tool", summary=view.label)
                self._ensure_card().steps.append(step)
            self._steps_by_call[view.call_id] = step
        step.view = view
        step.call_id = view.call_id
        step.summary = view.label
        step.ok = bool(view.ok)
        step.dur = view.dur_s
        step.detail = ""
        step.expanded = view.default_expanded   # a failed step opens with its full output
        if view.ok and view.mutating and not view.skipped:
            self._turn_mutated = True
            self._turn_used_cad = True
            self._follow_step(view)
        self._render()

    def _on_progress(self, payload) -> None:
        view = self._ensure_turn_view()
        if not view.on_progress(payload):
            return
        self._update_heartbeat()
        self._refresh_plan_strip()   # round / phase in the strip header move with every round

    def _on_round_reset(self, reason: str = "") -> None:
        """The partial reply of the current round is void (retry, dropped stream, watchdog, gate): remove the
        live streamed text so the retry does not append to it."""
        if self._turn_view is not None:
            self._turn_view.on_round_reset(reason)
        self._act_now_armed = True
        self._close_live_thought()
        card = self._turn_card
        if card is not None and card.steps and card.steps[-1].plain and card.steps[-1].live:
            card.steps.pop()
        if self._current is not None:
            blocks = self._turn_target_blocks()
            if self._current in blocks:
                blocks.remove(self._current)
            self._current = None
        self._stream_buffer = ""
        self._dirty = True
        self._flush_render()

    def _on_artifacts_changed(self, payload) -> None:
        view = self._ensure_turn_view()
        if not view.on_artifacts(payload):
            return
        session = self._turn_chat()
        root = str((view.artifacts or {}).get("project_dir") or "")
        if session is not None and root:
            session["project_dir"] = root
        if self._turn_chat_shown():
            self._artifacts = view.artifacts   # the strip shows the chat on screen
        self._refresh_artifacts_strip()

    def _on_turn_outcome(self, outcome: str, summary: str) -> None:
        """Just BEFORE ``turn_finished``: keep the outcome and the Build Summary for the card."""
        self._turn_outcome = (str(outcome or ""), str(summary or ""))
        self._ensure_turn_view().on_outcome(outcome, summary)

    def _on_account_problem(self, payload) -> None:
        """Just before ``turn_outcome``: the turn failed for an account reason (JSON ``{"code", "kind", "status",
        "message", "retry_after", "data", "first_request"}``); ``_on_turn_finished`` shows it."""
        try:
            data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
        except (TypeError, ValueError):
            data = None
        self._turn_account = data if isinstance(data, dict) else None

    def _give_back_turn(self, sent: dict | None) -> bool:
        """The turn's very first request failed for an account reason: nothing was generated, so the message leaves
        the chat and goes back (with its attachments, images and the notes it carried) and the plan is what it was
        before — into the input when its chat is shown, otherwise into that chat's OWN draft, never into the chat on
        screen. ``sent`` is what ``_send`` recorded. Not when the turn already carried a steered message (those
        bubbles stay), and not for a workspace turn: its message came from the browser, which shows the problem, and
        FreeCAD's input box was never involved. True when done."""
        message = sent.get("message") if sent else None
        if sent and sent.get("workspace"):
            return False
        session = self._turn_chat()
        history = session["history"] if session is not None else self.history
        if message is None or not history or history[-1] is not message or self._queued_blocks:
            return False
        shown = session is None or session is self._current_session()
        blocks = self._turn_target_blocks()
        history.pop()
        bubble = sent.get("bubble")
        if bubble in blocks:
            blocks.remove(bubble)
        request = str(sent.get("typed") or "")
        if shown:
            typed = self.input.toPlainText().strip()
            if request:
                self.input.setPlainText(f"{request}\n\n{typed}" if typed else request)
            self.pending = list(dict.fromkeys(list(sent.get("pending") or []) + list(self.pending)))
            self._refresh_attach_bar()
            self._carry_images = list(sent.get("carried") or []) + list(self._carry_images)
            notes = list(sent.get("notes") or [])
            if notes:
                self._pending_notes = notes + [n for n in self._pending_notes if n not in notes]
        elif session is not None:
            # another chat is on screen: the message, its attachments and its images go back to THEIR
            # chat's draft and per-chat state — the input box belongs to the chat shown
            draft = str(session.get("_draft") or "").strip()
            if request:
                session["_draft"] = f"{request}\n\n{draft}" if draft else request
            session["pending"] = list(dict.fromkeys(list(sent.get("pending") or []) + list(session.get("pending") or [])))
            session["carry_images"] = list(sent.get("carried") or []) + list(session.get("carry_images") or [])
            notes = list(sent.get("notes") or [])
            if notes:
                session["pending_notes"] = notes + [n for n in session.get("pending_notes", []) if n not in notes]
        if session is not None:
            if sent.get("had_ledger"):
                session["ledger"] = sent.get("ledger")
            else:
                session.pop("ledger", None)
        return True

    # ------------------------------------------------------------------
    # end of the turn
    # ------------------------------------------------------------------

    def _fit_view_after_turn(self, force: bool = False):
        """Frame the model once when a turn that ran CAD tools ends.

        Mid-turn captures no longer move the user's camera (views.capture
        restores it), so the zoom the user kept through the turn may
        predate the new geometry. One fit — in the user's own
        orientation — shows the finished result, unless the user moved the camera since the last fit or turned
        "Follow the build" off (``force`` = an explicit user action such as opening a file or a rewind).
        Pure-chat turns never touch the camera at all.
        """
        self._fit_camera(force)

    def _adopt_worker_ledger(self, worker) -> None:
        """The plan the next turn carries: the worker's live ledger after a WORK turn; after a question /
        inspect / other turn the previous plan stays as it was (the worker's ledger is a throwaway then)."""
        ledger = getattr(worker, "ledger", None)
        session = self._turn_chat()
        if ledger is None or session is None:
            return
        try:
            if ledger.is_work_turn():
                session["ledger"] = ledger.to_dict()
        except Exception as e:  # noqa: BLE001
            self._log_panel_error("adopt_ledger", e)

    def _on_turn_finished(self, ok: bool, text: str):
        self._render_timer.stop()
        self._heartbeat_timer.stop()
        self._close_live_thought()
        outcome, summary = self._turn_outcome
        view = self._turn_view
        if view is not None and not view.finished:
            view.finish()
        # turn_finished is emitted from INSIDE run(); nulling the panel's
        # reference before the thread exits lets Python destroy the QThread
        # wrapper mid-run — Qt then aborts the whole app ("QThread:
        # Destroyed while thread is still running"). Hold the reference
        # until the thread has fully stopped, then queue C++ cleanup.
        worker = self.worker
        self.worker = None
        unsent: list[dict] = []
        if worker is not None:
            worker.wait()
            self._adopt_worker_ledger(worker)
            drain = getattr(worker, "drain_unsent", None)
            if callable(drain):  # steered messages that arrived too late to be delivered
                try:
                    unsent = list(drain() or [])
                except Exception:
                    unsent = []
            worker.deleteLater()
        if self._turn_used_cad:
            self._fit_view_after_turn()
        # The Build Summary is rendered once, as its own card: cut it from the text (invariant I2 puts it
        # after the model's commentary) and prefer the block turn_outcome carried.
        answer, text_summary = split_build_summary(text)
        summary = summary.strip() or text_summary
        # Collapse the turn's process card into its summary.
        card = self._turn_card
        self._turn_card = None
        if ok and answer and card is not None and card.steps:
            last = card.steps[-1]
            if last.plain and last.live:
                # it was the streaming preview of the final answer — the
                # answer message below supersedes it
                card.steps.pop()
        if card is not None:
            total = max(0.0, time.monotonic() - card.t0) if card.t0 else 0.0
            thoughts = [s for s in card.steps if s.is_thought]
            tools = [s for s in card.steps if not s.is_thought and not s.plain]
            failed = sum(1 for s in tools if s.ok is False)
            card.text = header_text(thought_s=sum(s.dur for s in thoughts) if thoughts else None, steps=len(tools),
                                    total_s=total, failed=bool(failed), outcome=outcome)
            card.header_kind = outcome_badge(outcome)[1] if outcome else ""
            card.t0 = 0.0
            # Offer a revert only when a mutating tool really succeeded AND the turn-start snapshot can
            # drive it (a card whose link can only refuse is worse than no link).
            card.revertible = self._turn_mutated and self._snapshot_usable(card.snapshot)
            if not failed:
                card.expanded = False
        problem, self._turn_account = self._turn_account, None
        sent, self._turn_sent = self._turn_sent, None
        given_back = bool(not ok and problem and problem.get("first_request")) and self._give_back_turn(sent)
        card_kind = account_problem_card(problem) if (problem and not ok) else ""
        if not ok and answer:
            if card_kind:   # the account card says what to do; the raw "Provider error: HTTP 402 ..." line does not
                self._show_account_card(card_kind, returned=given_back)
            else:
                self._turn_append(Block.ERROR, answer)
                if given_back:
                    self._on_notice("Your message is back in the input: send it again when you are ready."
                                    if self._turn_chat_shown() else
                                    "Your message is back in its chat's input: open that chat to send it again.")
        elif ok and answer:
            clarification = parse_clarification(answer) if outcome == "needs_input" else None
            if clarification is not None:
                # The blocked plan is persisted in this chat; turn the grounded question into
                # inline choices. The composer remains the custom-answer path.
                if self._current is not None and self._current in self.blocks:
                    self.blocks.remove(self._current)
                body = clarification["context"] or "Choose an option, or type your own answer below."
                question = Block(Block.QUESTION, f"{clarification['question']}\n{body}")
                question.key = str(question.bid)
                question.detail = "clarification_pending"
                question.actions = [(f"oscar://clarify/{question.key}/{i}", option)
                                    for i, option in enumerate(clarification["options"])]
                self.blocks.append(question)
                # the quick answer surface under the transcript (the card above stays the record)
                shower = getattr(self, "_show_question_bar", None)
                if callable(shower):
                    shower(f"{clarification['question']}\n{body}", clarification["options"])
            elif self._current is not None and not self._current.text.strip():
                self._current.text = answer
            elif self._current is None:
                # turn ended without any streamed text (e.g. tool-only turn)
                self._turn_append(Block.ASSISTANT, answer)
        self._current = None
        if ok and card is not None:
            self._append_cad_preview(card)
        actions = [("continue:", "Continue")] if outcome == "capped" else []
        if summary or actions:
            self._turn_append(Block.SUMMARY, summary).actions = actions
        if given_back:
            self._persist_current(self._turn_session)   # the chat without the message; no turn record: nothing happened
        else:
            self._remember_turn(outcome, card)
        self._update_revert_flags(self._turn_target_blocks())
        self._set_status("")
        self._set_busy(False)
        queued = list(self._queued_blocks)
        self._settle_queued(unsent, ok)
        self._finish_turn_widgets()
        # the turn a rating of it names (rating_gui), and its record on the OriginShape account (records)
        self._turn_ref = None if given_back or not sent else {"chat_id": sent.get("chat_id"), "turn": sent.get("turn")}
        turn_blocks = self._turn_target_blocks()
        if not given_back:
            steered = [b.steer_text or b.text for b in queued if b in turn_blocks]   # delivered while the turn ran
            self._record_turn(sent, ok, text, outcome, card, steered)
        if ok and answer and not given_back and self._turn_chat_shown():
            self._maybe_offer_rating(answer, outcome, card)   # the card goes to the chat shown
        self._render()
        if problem or (sent and sent.get("account")):
            self._refresh_account(force=True)   # credits were spent, or the account is why the turn failed
        self._turn_session = None   # the turn is fully closed: whatever comes next belongs to the chat shown
        self._restore_composer_focus()   # #58: the keyboard belongs back in the composer after a turn
        QtCore.QTimer.singleShot(0, self._deliver_waiting_sends)   # after any queued re-send of this turn's steers

    def _restore_composer_focus(self) -> None:
        """#58: after a turn finishes, return the keyboard to the composer — but only
        when it is not already somewhere that needs it (an open decision card, another
        chat's input, any text entry). Focus that sits on a read-only surface of THIS
        chat (the transcript, the plan strip) or nowhere at all moves back to the
        input; everything else is left exactly where the user put it."""
        try:
            from PySide import QtWidgets

            focus = QtWidgets.QApplication.focusWidget()
        except Exception:  # noqa: BLE001 - focus restoration is a nicety, never a failure
            return
        read_only = (focus is None or focus is self.log
                     or focus is getattr(self, "plan_strip", None))
        if read_only:
            self.input.setFocus()

    def _record_turn(self, sent: dict | None, ok: bool, text: str, outcome: str, card: Block | None,
                     steered: list[str]) -> None:
        """Hand the finished turn to ``freecad.Oscar.records`` (sent on its own thread) when the user shares their chats with
        OriginShape and is signed in, whichever AI answered (``records.applies``): the prompt as typed (and what was typed to
        steer it), the reply, the steps, the files attached to the message and those the turn wrote in the project
        folder. Never raises: a record is never a reason for the chat to fail."""
        if not sent:
            return
        try:
            from . import params, records

            state = self._account_state()
            if not records.applies(workspace=bool(sent.get("workspace")), state=state):
                return
            if not ok and outcome != "stopped":   # a provider's error, which can quote pieces of its key
                text = records.error_text(text, [p.api_key for p in params.load_profiles()])
            session = self._turn_chat()
            project = self._project_of(session)
            root = str(getattr(project, "root", "") or "")
            root = root if root and os.path.isdir(root) else ""
            started = float(sent.get("started_at") or 0.0)
            prompt = "\n\n".join(t.strip() for t in [str(sent.get("typed") or ""), *steered] if t and t.strip())
            record = records.TurnRecord(
                chat_id=str(sent.get("chat_id") or ""), turn=sent.get("turn"), prompt=prompt, reply=text or "",
                steps=self._record_steps(card), model=str(sent.get("model") or ""),
                project=os.path.basename(root) if root else "",
                title=str(session.get("title") or "") if session is not None else "", ok=bool(ok),
                stopped=outcome == "stopped", started_at=started, finished_at=time.time(),
                attachments=list(sent.get("pending") or []),
                outputs=records.output_files(root, started) if root else [])
            records.record_turn(record, workspace=False, state=state)
        except Exception as e:  # noqa: BLE001
            self._log_panel_error("record_turn", e)

    def _record_steps(self, card: Block | None) -> list:
        """The turn's steps for its record: the step rows the worker described (``TurnView``), else the card's rows."""
        from . import records

        view = self._turn_view
        if view is not None and view.steps:
            return [records.Step(v.name or "tool", v.title or v.name, None if v.running else bool(v.ok), v.code,
                                 v.script_path, v.text) for v in view.steps]
        rows = [s for s in card.steps if not s.is_thought and not s.plain] if card is not None else []
        return [records.Step(s.name or "tool", s.summary, s.ok, "", "", s.detail) for s in rows]

    def _maybe_offer_rating(self, answer: str, outcome: str, card: Block | None) -> None:
        """Now and then, after a substantial turn, the "How did Oscar do?" card (``rating_gui``)."""
        try:
            from . import rating_gui

            rating_gui.maybe_offer(self, answer, outcome, card)
        except Exception as e:  # noqa: BLE001 - a rating card is never a reason for a turn to fail
            self._log_panel_error("rating_offer", e)

    def _remember_turn(self, outcome: str, card: Block | None) -> None:
        """Append the finished turn's compact record to the chat's ``blocks_meta`` and persist the chat."""
        session = self._turn_chat()
        view = self._turn_view
        if session is None:
            return
        if view is not None and (view.steps or outcome not in ("", "answered")):
            project = session.get("_project")
            root = getattr(project, "root", "") or session.get("project_dir") or ""
            meta = make_turn_meta(self._turn_request, outcome, card.text if card is not None else "",
                                  view.steps, root=root)
            asks = list(getattr(self, "_turn_asks", None) or [])
            if asks:
                meta["asks"] = asks
            session["blocks_meta"] = trim_turn_metas(list(session.get("blocks_meta") or []) + [meta])
        manifest = getattr(session.get("_project"), "manifest", None)
        note = str(manifest.get("storage_note") or "") if isinstance(manifest, dict) else ""
        if note and session.get("_storage_note") != note:
            session["_storage_note"] = note
            self._on_notice(note)
        self._persist_current(session)

    def _finish_turn_widgets(self) -> None:
        """Strips and heartbeat after a turn: the plan stays pinned with its final state, the artifacts are
        re-read from the project folder (exports, NOTES.md and rebuild.py were written at the end)."""
        self._act_now_armed = True
        session = self._turn_chat()
        project = self._project_of(session)
        manifest = getattr(project, "manifest", None)
        bound_doc = str(manifest.get("active_doc") or "") if isinstance(manifest, dict) else ""
        if session is not None and bound_doc:
            if session.get("doc_name") != bound_doc:
                session["doc_name"] = bound_doc
                self._persist_current(session)
        fresh = self._artifacts_of(session)
        if fresh is not None and self._turn_chat_shown():
            self._artifacts = fresh   # the strip shows the chat on screen
        has_model = any(str(item.get("kind") or "") == "fcstd"
                        and str(item.get("name") or "") == "model.FCStd"
                        for item in (self._artifacts or {}).get("files") or [] if isinstance(item, dict))
        for block in self.blocks:
            if block.kind == Block.PREVIEW:
                action = ("oscar://artifact/open-doc", "model.FCStd")
                if has_model and action not in block.actions:
                    block.actions.append(action)
                elif not has_model and action in block.actions:
                    block.actions.remove(action)
        self._refresh_artifacts_strip()
        self._refresh_plan_strip()
        self._update_heartbeat()
        # Shell redesign: the turn may have changed the document — refresh the visible side
        # views (Parameters on its page, Logs on its own)
        refresh = getattr(self, "_refresh_side_views", None)
        if callable(refresh):
            refresh()

    def _append_cad_preview(self, card: Block) -> None:
        """Show the newest successful geometry snapshot in Chat, reusing the step's saved image."""
        for index in range(len(card.steps) - 1, -1, -1):
            step = card.steps[index]
            view = step.view
            path = self._abs_snapshot(str(getattr(view, "snapshot_path", "") or "")) if view is not None else ""
            if step.is_thought or step.plain or step.ok is not True or not path or not os.path.isfile(path):
                continue
            call_id = str(getattr(view, "call_id", "") or step.call_id or f"preview-{card.bid}-{index}")
            if self._thumbs.load(call_id, path, keep={call_id}) is None:
                return
            preview = self._append(Block.PREVIEW, str(getattr(view, "title", "") or step.summary or "CAD preview"))
            preview.snapshot_path = path
            preview.call_id = call_id
            if card.revertible:
                preview.actions.append((f"revert:{card.bid}", "↶ Revert"))
            files = (getattr(self, "_artifacts", {}) or {}).get("files") or []
            if any(str(item.get("kind") or "") == "fcstd"
                   and str(item.get("name") or "") == "model.FCStd" for item in files if isinstance(item, dict)):
                preview.actions.append(("oscar://artifact/open-doc", "model.FCStd"))
            return

    def _settle_queued(self, unsent: list[dict], ok: bool) -> None:
        """End of turn for the steered ("queued") bubbles: delivered ones become plain bubbles; the ones
        the worker could not deliver (``unsent``) leave the chat and are re-sent as the next turn after a
        normal finish, or put back into the input when the turn was stopped / failed (a stop must never
        start new work by itself). Images of an undelivered message travel with it.

        An undelivered item is matched to its bubble by what was handed to the worker (``Block.steer_key``: the
        typed text PLUS the attachment block when an image rode along), not by what the bubble shows, and it is
        re-sent as the typed text (``Block.steer_text``): the image travels as an image, never as the attachment
        note, and no second bubble appears."""
        items = [i for i in unsent if isinstance(i, dict) and str(i.get("text", "")).strip()]
        images = [img for i in items for img in (i.get("images") or []) if img]
        waiting = list(self._queued_blocks)
        blocks = self._turn_target_blocks()
        texts: list[str] = []
        for item in items:
            key = str(item.get("text", "")).strip()
            block = next((b for b in waiting if (b.steer_key or b.text.strip()) == key), None)
            if block is not None:
                waiting.remove(block)
                if block in blocks:
                    blocks.remove(block)  # the re-send (or the input box) shows it again
            texts.append((block.steer_text.strip() if block is not None else "") or key)
        for block in self._queued_blocks:
            block.queued = False
        self._queued_blocks = []
        if not texts:
            return
        joined = "\n\n".join(texts)
        session = self._turn_chat()
        shown = session is None or session is self._current_session()
        if ok:
            if not shown:
                # the steered text belongs to the turn's chat, not the one on screen: it waits for its own
                self._waiting_sends.append({"session": session, "text": joined, "images": list(images)})
            elif images:
                QtCore.QTimer.singleShot(0, lambda: self._send_text(joined, images=images))
            else:
                QtCore.QTimer.singleShot(0, lambda: self._send_text(joined))
        elif shown:
            self._carry_images = list(images)
            if not self.input.toPlainText().strip():
                self.input.setPlainText(joined)
            self._on_notice("Your queued message was not delivered; it is back in the input.")
        else:
            if images:
                session["carry_images"] = list(images)   # home to the chat that steered them, not the one shown
            draft = str(session.get("_draft") or "").strip()
            session["_draft"] = f"{joined}\n\n{draft}" if draft else joined   # the text waits in its chat's composer
            self._on_notice("Your queued message was not delivered; it is back in its chat's input.")

    def _send_text(self, text: str, images=()) -> None:
        """Send ``text`` as a new turn without losing what the user is typing meanwhile."""
        if self.worker is not None:
            return
        typed = self.input.toPlainText()
        self.input.setPlainText(text)
        if images:
            self._carry_images = list(images)
        self._send()
        if self.worker is None or not self.input.toPlainText().strip():
            # the send never started (blocked: the queued text was never the user's typing) or it did and
            # cleared the box — either way what the user typed comes back
            self.input.setPlainText(typed)

    def _continue_turn(self) -> None:
        """``continue:`` link (after the round cap): send the plan's resume prompt as the next message."""
        if self._busy():
            self._set_status("Wait for the current turn to finish first.")
            return
        self._send_text(self._resume_text())
