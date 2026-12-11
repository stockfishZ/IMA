"""IMA v1 Desktop Companion — Async PySide6 + qasync orchestrator and entrypoint."""

from __future__ import annotations

import asyncio
import logging
import ntpath
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder
from ima.audio.speech_filter import filter_for_speech
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient, GatewayConfigError, GatewayError
from ima.client.session_monitor import SessionMonitor
from ima.config import ImaSettings, default_settings_path, load_settings, save_settings
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.memory.visual_notes import VisualNoteCompressor
from ima.models import (
    ActionProposal,
    ActionResult,
    ActionType,
    AssistantReply,
    CaptureResult,
    GatewayHealth,
    GlassTheme,
    ImaState,
    MascotExpression,
    PermissionTier,
    PinRecord,
    VisualNote,
    WindowInfo,
)
from ima.ui.history_drawer import HistoryDrawer
from ima.ui.hud_window import HudWindow
from ima.ui.orb_window import OrbWindow
from ima.ui.safety_sheet import SafetySheet
from ima.ui.tray_settings import TrayController
from ima.vision.capture import CaptureError, ScreenCapturer
from ima.vision.privacy_guard import PrivacyBlockedError, PrivacyGuard

log = logging.getLogger(__name__)

DEFAULT_STT_PROMPT = "LTspice, KiCad, MOSFET, Schmitt, picofarad, DigiKey, Mouser"

# OpenAI-compatible tool definitions exposed to the VLM.
# Every proposed tool call is validated deterministically by ActionPolicy and gated by SafetySheet.
IMA_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": ActionType.PASTE_TO_ACTIVE_WINDOW.value,
            "description": "Propose pasting a short snippet or directive into the currently focused application window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "payload": {"type": "string", "description": "Exact text to paste."},
                    "label": {"type": "string", "description": "Short button label, e.g. 'Paste into LTspice'."},
                },
                "required": ["payload"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.RUN_SHELL_COMMAND.value,
            "description": "Propose running a non-elevated PowerShell command inside an allowed project directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to propose."},
                    "working_dir": {"type": "string", "description": "Explicit working directory path."},
                    "label": {"type": "string", "description": "Short button label."},
                },
                "required": ["command", "working_dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.OPEN_URL.value,
            "description": "Propose opening an http/https URL in the user's default browser.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "HTTP or HTTPS URL to open."},
                    "label": {"type": "string", "description": "Short button label."},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.COPY_TO_CLIPBOARD.value,
            "description": "Propose copying a snippet to the clipboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "payload": {"type": "string", "description": "Exact text to copy."},
                    "label": {"type": "string", "description": "Short button label."},
                },
                "required": ["payload"],
            },
        },
    },
]

_FENCED_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)
_SPICE_LINE_RE = re.compile(r"^\s*(\.(?:param|ac|dc|tran|op|step|meas|model)\b.*)$", re.IGNORECASE | re.MULTILINE)


def _friendly_app_name(window: WindowInfo | None) -> str:
    if window is None:
        return "window"
    proc = ntpath.basename((window.process_name or "").replace("/", "\\"))
    low = proc.lower()
    if low in ("xviix64.exe", "xviix86.exe", "ltspice.exe"):
        return "LTspice"
    if low == "code.exe":
        return "VS Code"
    stem = proc[:-4] if low.endswith(".exe") else proc
    return stem or "window"


def _extract_snippet(markdown_text: str, proposal: ActionProposal | None) -> str | None:
    if proposal is not None and proposal.payload:
        single = proposal.payload.strip()
        if "\n" not in single and len(single) <= 120:
            return single
    spice_match = _SPICE_LINE_RE.search(markdown_text or "")
    if spice_match:
        return spice_match.group(1).strip()
    fence_match = _FENCED_BLOCK_RE.search(markdown_text or "")
    if fence_match:
        first_line = fence_match.group(1).strip().splitlines()[0].strip() if fence_match.group(1).strip() else ""
        if first_line and len(first_line) <= 120:
            return first_line
    return None


def _build_action_proposal(
    tool_event: dict[str, Any],
    capture: CaptureResult | None,
) -> ActionProposal | None:
    """Convert a parsed GatewayClient tool_call event into an ActionProposal."""
    raw_name = str(tool_event.get("name") or "").strip()
    try:
        action_type = ActionType(raw_name)
    except ValueError:
        log.warning("Ignoring unknown tool call %r from gateway", raw_name)
        return None

    args = tool_event.get("arguments") or {}
    if not isinstance(args, dict):
        return None

    target_window = capture.window if capture is not None else None
    working_dir: str | None = None

    if action_type == ActionType.PASTE_TO_ACTIVE_WINDOW:
        payload = str(args.get("payload") or args.get("text") or "")
        default_label = f"Paste into {_friendly_app_name(target_window)}"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.RUN_SHELL_COMMAND:
        payload = str(args.get("command") or args.get("payload") or "")
        raw_cwd = args.get("working_dir")
        working_dir = str(raw_cwd) if raw_cwd is not None else None
        default_label = "Run shell command"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.OPEN_URL:
        payload = str(args.get("url") or args.get("payload") or "")
        default_label = "Open URL"
        nominal_tier = PermissionTier.LOW_IMPACT
    else:  # COPY_TO_CLIPBOARD
        payload = str(args.get("payload") or args.get("text") or "")
        default_label = "Copy to clipboard"
        nominal_tier = PermissionTier.LOW_IMPACT

    label = str(args.get("label") or "").strip() or default_label
    proposal_id = str(tool_event.get("id") or "").strip() or uuid.uuid4().hex

    return ActionProposal(
        id=proposal_id,
        action_type=action_type,
        tier=nominal_tier,
        payload=payload,
        label=label,
        target_window=target_window if action_type == ActionType.PASTE_TO_ACTIVE_WINDOW else None,
        working_dir=working_dir,
        requires_approval=True,
    )


class ImaController(QObject):
    """Top-level desktop application controller wiring UI, audio, vision, memory, safety, and Colab gateway."""

    # Cross-thread signals (AutoConnection safely queues calls from background Win32 / audio threads onto Qt thread)
    _wake_signal = Signal(str)
    _kill_signal = Signal()

    def __init__(
        self,
        settings: ImaSettings | None = None,
        *,
        settings_path: Path | None = None,
        store: MemoryStore | None = None,
        compressor: VisualNoteCompressor | None = None,
        context_builder: ContextBuilder | None = None,
        privacy_guard: PrivacyGuard | None = None,
        capturer: ScreenCapturer | None = None,
        policy: ActionPolicy | None = None,
        audit: AuditLogger | None = None,
        executor: ActionExecutor | None = None,
        kill_switch: KillSwitch | None = None,
        gateway_client: GatewayClient | None = None,
        session_monitor: SessionMonitor | None = None,
        wake_word: WakeWordListener | None = None,
        recorder: AudioRecorder | None = None,
        tts: LocalTTS | None = None,
        orb: OrbWindow | None = None,
        hud: HudWindow | None = None,
        safety_sheet: SafetySheet | None = None,
        history_drawer: HistoryDrawer | None = None,
        tray: TrayController | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings or ImaSettings()
        self.settings.ensure_data_dirs()
        self._settings_path = settings_path or default_settings_path(self.settings.data_dir)

        # Memory & Audit
        self.store = store or MemoryStore(self.settings.db_path)
        self.compressor = compressor or VisualNoteCompressor()
        self.context_builder = context_builder or ContextBuilder(
            self.store,
            self.settings,
            compressor=self.compressor,
        )
        self.audit = audit or AuditLogger(self.store, self.settings.audit_jsonl_path)

        # Active session
        existing_sessions = self.store.list_sessions(limit=1)
        if existing_sessions:
            self.session_id = str(existing_sessions[0]["id"])
        else:
            self.session_id = self.store.create_session("IMA Session")

        # Vision & Privacy
        self.privacy_guard = privacy_guard or PrivacyGuard(self.settings)
        self.capturer = capturer or ScreenCapturer(self.settings, self.privacy_guard)

        # Safety & Actions
        self.policy = policy or ActionPolicy(self.settings)
        self.executor = executor or ActionExecutor(self.policy, self.audit)

        # Gateway & Session Monitor
        self.gateway_client = gateway_client if gateway_client is not None else self._try_build_gateway_client()
        self.session_monitor = session_monitor or SessionMonitor(
            self.gateway_client,
            self.settings,
            on_health=self._on_health_update,
            on_idle_warning=self._on_idle_ccu_warning,
        )

        # Audio & Voice
        self.recorder = recorder or AudioRecorder()
        self.tts = tts or LocalTTS(enabled=self.settings.tts_enabled)
        self.wake_word = wake_word or WakeWordListener(self._on_wake_from_thread, self.settings)

        # Kill Switch (F12)
        self.kill_switch = kill_switch or KillSwitch(
            self._on_kill_from_thread,
            audit=self.audit,
            session_id=self.session_id,
        )

        # Apple Liquid Glass UI
        theme = self.settings.glass_theme
        self.orb = orb or OrbWindow(settings=self.settings)
        self.hud = hud or HudWindow(theme=theme)
        self.safety_sheet = safety_sheet or SafetySheet(theme=theme)
        self.history_drawer = history_drawer or HistoryDrawer(theme=theme)
        self.tray = tray or TrayController(settings=self.settings)

        self.hud.set_muted(not self.tts.enabled)
        if self.gateway_client is None:
            self.orb.set_gpu_connected(False)
            self.tray.set_connected(False)
        else:
            self.orb.set_gpu_connected(True)

        # Runtime state
        self._started = False
        self._record_cancel_event = threading.Event()
        self._active_turn_task: asyncio.Task[Any] | None = None
        self._tts_task: asyncio.Task[Any] | None = None
        self._pending_proposal: ActionProposal | None = None
        self._last_capture: CaptureResult | None = None
        self._last_user_message_id: str | None = None
        self._last_reply: AssistantReply | None = None
        self._last_visual_note_id: str | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Timers
        self._uptime_timer = QTimer(self)
        self._uptime_timer.setInterval(30_000)
        self._uptime_timer.timeout.connect(self._refresh_uptime_ui)

        self._wink_timer = QTimer(self)
        self._wink_timer.setSingleShot(True)
        self._wink_timer.setInterval(1200)
        self._wink_timer.timeout.connect(self._restore_after_wink)

        self._connect_signals()

    # ------------------------------------------------------------------ wiring

    def _connect_signals(self) -> None:
        self._wake_signal.connect(self._on_wake_qt)
        self._kill_signal.connect(self._on_kill_qt)

        self.orb.clicked.connect(self._on_orb_clicked)
        self.orb.history_requested.connect(self.open_history_drawer)

        self.hud.mute_toggled.connect(self.set_muted)
        self.hud.pin_toggled.connect(self._on_hud_pin_toggled)
        self.hud.copy_clicked.connect(self._on_hud_copy_clicked)
        self.hud.action_requested.connect(self.handle_action_request)
        self.hud.closed.connect(self._on_hud_closed)

        self.safety_sheet.approved.connect(self._on_safety_approved)
        self.safety_sheet.cancelled.connect(self._on_safety_cancelled)
        self.safety_sheet.privacy_toggled.connect(self.set_privacy_shield)
        self.safety_sheet.kill_requested.connect(self.trigger_kill_switch)

        self.history_drawer.search_requested.connect(self._on_history_search)
        self.history_drawer.pin_toggled.connect(self._on_drawer_pin_toggled)
        self.history_drawer.item_selected.connect(self._on_history_item_selected)

        self.tray.theme_changed.connect(self.set_theme)
        self.tray.gateway_updated.connect(self.update_gateway)
        self.tray.privacy_shield_toggled.connect(self.set_privacy_shield)
        self.tray.history_requested.connect(self.open_history_drawer)
        self.tray.quit_requested.connect(self._on_quit_requested)

    def _try_build_gateway_client(self) -> GatewayClient | None:
        if not (self.settings.gateway_url or "").strip() or not (self.settings.gateway_token or "").strip():
            return None
        try:
            return GatewayClient(self.settings)
        except GatewayConfigError as exc:
            log.warning("Gateway configuration invalid: %s", exc)
            return None

    def _schedule_coro(self, coro: Any) -> asyncio.Task[Any] | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return None
        task = loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # --------------------------------------------------------------- lifecycle

    def start(self) -> None:
        """Start UI surfaces, wake-word listener, F12 kill switch, and Colab session monitor."""
        if self._started:
            return
        self._started = True
        self.orb.show()
        self.tray.show()
        self.wake_word.start()
        self.kill_switch.start()
        try:
            asyncio.get_running_loop()
            self.session_monitor.start()
        except RuntimeError:
            pass
        self._uptime_timer.start()
        self._refresh_uptime_ui()

    def stop(self) -> None:
        """Stop background listeners, timers, active speech, and hide windows cleanly."""
        self._started = False
        self._uptime_timer.stop()
        self._wink_timer.stop()
        self._record_cancel_event.set()
        self.tts.stop()
        self.executor.kill_active()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self.session_monitor.stop()
        self.wake_word.stop()
        self.kill_switch.stop()
        self.safety_sheet.hide()
        self.hud.hide_animated()
        self.history_drawer.hide()
        self.tray.hide()
        self.orb.hide()
        self.store.close()

    async def aclose(self) -> None:
        """Async shutdown ensuring httpx AsyncClient closes cleanly."""
        self.stop()
        if self.gateway_client is not None:
            await self.gateway_client.aclose()

    def _on_quit_requested(self) -> None:
        self.stop()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # ---------------------------------------------------- thread-safe marshals

    def _on_wake_from_thread(self, source: str) -> None:
        """Called from WakeWordListener's background thread; marshal onto Qt thread."""
        self._wake_signal.emit(source)

    def _on_kill_from_thread(self) -> None:
        """Called from KillSwitch's background Win32 thread; immediate stop + Qt marshal."""
        # Immediate thread-safe aborts (<50 ms budget)
        self._record_cancel_event.set()
        self.tts.stop()
        self.executor.kill_active()
        self._kill_signal.emit()

    def trigger_kill_switch(self) -> None:
        """Trigger the F12 KillSwitch programmatically (UI button / tests)."""
        self.kill_switch.trigger()

    def _on_kill_qt(self) -> None:
        """Complete kill-switch cancellation on the Qt/asyncio thread."""
        self._record_cancel_event.set()
        self.tts.stop()
        self.executor.kill_active()

        if self.gateway_client is not None:
            self.gateway_client.abort()

        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        self._active_turn_task = None

        if self._tts_task is not None and not self._tts_task.done():
            self._tts_task.cancel()
        self._tts_task = None

        self._pending_proposal = None
        self.safety_sheet.hide()
        self.hud.hide_animated()
        self._set_idle_or_offline()

    # ----------------------------------------------------------- orb & wake UX

    def _set_idle_or_offline(self) -> None:
        if self.orb.gpu_connected and self.gateway_client is not None:
            self.orb.set_state(ImaState.IDLE)
        else:
            self.orb.set_state(ImaState.OFFLINE)

    def _on_orb_clicked(self) -> None:
        # Barge-in if IMA is currently speaking
        if self.tts.is_speaking:
            self.tts.stop()
        if self.gateway_client is None:
            self.tray.open_settings_dialog()
            return
        self._on_wake_qt("orb")

    def _on_wake_qt(self, source: str) -> None:
        # Instant barge-in on wake word / Alt+Space / orb click
        self.tts.stop()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._record_cancel_event.set()
            self._active_turn_task.cancel()
        self._active_turn_task = self._schedule_coro(self.handle_voice_turn(source=source))

    # --------------------------------------------------------- end-to-end flow

    def _handle_privacy_block(self, exc: PrivacyBlockedError) -> None:
        """Hard-abort capture locally, log blocked_privacy, set BLOCKED/worried, display HUD notice."""
        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=PermissionTier.READ_ONLY,
                action_type="capture_foreground",
                decision="blocked_privacy",
                payload=exc.reason,
                target_app=exc.window.process_name if exc.window else None,
                target_hwnd=exc.window.hwnd if exc.window else None,
                result_status="blocked",
            )
        )
        self.orb.set_state(ImaState.BLOCKED)
        self.orb.set_expression(MascotExpression.WORRIED)
        notice = AssistantReply(text=exc.reason, spoken_text="")
        self._last_reply = notice
        self.hud.show_reply(notice, anchor_center=self.orb.center_point())

    def _handle_gateway_disconnect(self, message: str) -> None:
        """Recover cleanly to OFFLINE (tired) without crashing or losing SQLite history."""
        self.orb.set_gpu_connected(False)
        self.orb.set_state(ImaState.OFFLINE)
        self.orb.set_expression(MascotExpression.TIRED)
        self.tray.set_connected(False)
        self.session_monitor.connected = False
        reply = AssistantReply(
            text=f"Colab gateway disconnected ({message}). Open Settings from the tray or click the orb to reconnect.",
            spoken_text="",
        )
        self._last_reply = reply
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

    async def _capture_screen_safe(self) -> tuple[CaptureResult | None, bool]:
        """Capture foreground window after privacy check. Returns (capture, blocked)."""
        try:
            capture = await asyncio.to_thread(self.capturer.capture_foreground, True)
        except PrivacyBlockedError as exc:
            self._handle_privacy_block(exc)
            return None, True
        except CaptureError as exc:
            log.warning("Screen capture skipped: %s", exc)
            return None, False

        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=PermissionTier.READ_ONLY,
                action_type="capture_foreground",
                decision="auto_read",
                payload=capture.window.title or capture.window.process_name,
                target_app=capture.window.process_name,
                target_hwnd=capture.window.hwnd,
                result_status="ok",
            )
        )
        return capture, False

    async def handle_voice_turn(self, source: str = "wake_word") -> AssistantReply | None:
        """Full voice summon pipeline: PrivacyGuard -> Capture -> Record -> STT -> VLM -> Dual-Channel Output."""
        self.tts.stop()
        self.session_monitor.record_activity()
        self._record_cancel_event = threading.Event()
        self.orb.set_state(ImaState.LISTENING)

        capture, blocked = await self._capture_screen_safe()
        if blocked:
            return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())

        self.wake_word.pause()
        try:
            wav_bytes = await asyncio.to_thread(
                self.recorder.record_until_silence,
                12.0,
                self._record_cancel_event,
            )
        except asyncio.CancelledError:
            self._record_cancel_event.set()
            raise
        finally:
            self.wake_word.resume()

        if not wav_bytes:
            if self.recorder.last_error:
                log.warning("Microphone unavailable: %s", self.recorder.last_error)
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.orb.set_state(ImaState.THINKING)
        try:
            transcript = await self.gateway_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
        except GatewayError as exc:
            self._handle_gateway_disconnect(str(exc))
            return None

        if not transcript or not transcript.strip():
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.hud.show_listening(transcript, anchor_center=self.orb.center_point())
        return await self.submit_prompt(transcript, capture=capture, capture_screen=False)

    async def submit_prompt(
        self,
        prompt: str,
        *,
        capture: CaptureResult | None = None,
        capture_screen: bool = False,
    ) -> AssistantReply | None:
        """Send a transcribed or typed prompt through 3-layer memory, Colab VLM stream, HUD, and TTS."""
        text_prompt = (prompt or "").strip()
        if not text_prompt:
            return None

        self.tts.stop()
        self.session_monitor.record_activity()

        if capture is None and capture_screen:
            capture, blocked = await self._capture_screen_safe()
            if blocked:
                return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.orb.set_state(ImaState.THINKING)

        # Build 3-layer prompt BEFORE persisting the current turn (ContextBuilder contract)
        messages = self.context_builder.build_messages(self.session_id, text_prompt, capture)

        # Persist user message immediately so local SQLite history is never lost on mid-stream disconnect
        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=capture is not None,
            screenshot_path=capture.saved_path if capture is not None else None,
            app_name=capture.window.process_name if capture is not None else None,
            window_title=capture.window.title if capture is not None else None,
        )
        self._last_capture = capture
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        full_text = ""
        proposal: ActionProposal | None = None
        started_stream_ui = False

        try:
            async for event in self.gateway_client.stream_chat(messages, tools=IMA_TOOLS):
                ev_type = event.get("type")
                if ev_type == "delta":
                    delta = str(event.get("content") or "")
                    if not delta:
                        continue
                    if not started_stream_ui:
                        started_stream_ui = True
                        self.orb.set_state(ImaState.ANSWERING)
                        self.hud.show_reply(
                            AssistantReply(text="", spoken_text=""),
                            anchor_center=self.orb.center_point(),
                        )
                    full_text += delta
                    self.hud.stream_token(delta)

                elif ev_type == "tool_call":
                    if proposal is None:
                        proposal = _build_action_proposal(event, capture)

                elif ev_type == "error":
                    kind = str(event.get("kind") or "")
                    if kind == "aborted":
                        return None
                    self._handle_gateway_disconnect(str(event.get("message") or kind or "gateway error"))
                    return None

                elif ev_type == "done":
                    break
        except asyncio.CancelledError:
            raise
        except GatewayError as exc:
            self._handle_gateway_disconnect(str(exc))
            return None
        except Exception as exc:
            log.exception("Unexpected error during chat stream")
            self._handle_gateway_disconnect(str(exc))
            return None

        spoken_text = filter_for_speech(full_text)
        snippet = _extract_snippet(full_text, proposal)
        visual_entities = self.compressor.extract_entities(full_text)
        visual_summary = self.compressor.summarize(full_text) if capture is not None else None

        reply = AssistantReply(
            text=full_text,
            spoken_text=spoken_text,
            snippet=snippet,
            proposal=proposal,
            visual_note_summary=visual_summary,
            visual_entities=visual_entities,
        )
        self._last_reply = reply

        # Persist assistant turn to SQLite FTS5
        self.store.add_message(
            self.session_id,
            "assistant",
            full_text,
            spoken_summary=spoken_text,
            app_name=capture.window.process_name if capture is not None else None,
            window_title=capture.window.title if capture is not None else None,
        )

        # Render final 3-layer Q&A HUD + Dual-Channel Local TTS
        self.orb.set_state(ImaState.ANSWERING)
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

        if self.tts.enabled and spoken_text:
            self._tts_task = self._schedule_coro(self.tts.speak(spoken_text))

        return reply

    # ---------------------------------------------------- safety gate & actions

    def handle_action_request(self, proposal: ActionProposal) -> None:
        """Evaluate proposal deterministically; hard-block Tier 3 or open SafetySheet for Tier 1/2."""
        decision = self.policy.evaluate(proposal)

        if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
            self._pending_proposal = None
            self.audit.record(
                self.audit.make_record(
                    session_id=self.session_id,
                    tier=decision.tier,
                    action_type=proposal.action_type.value,
                    decision="blocked_policy",
                    payload=proposal.payload,
                    target_app=proposal.target_window.process_name if proposal.target_window else None,
                    target_hwnd=proposal.target_window.hwnd if proposal.target_window else None,
                    result_status=decision.reason,
                )
            )
            self.orb.set_state(ImaState.BLOCKED)
            refusal = AssistantReply(
                text=f"Blocked by local safety policy: {decision.reason}",
                spoken_text="",
            )
            self._last_reply = refusal
            self.hud.show_reply(refusal, anchor_center=self.orb.center_point())
            return

        # Enforce authoritative local tier and mandatory Ask-Every-Time approval
        gated = proposal.model_copy(
            update={"tier": decision.tier, "requires_approval": True}
        )
        self._pending_proposal = gated
        self.orb.set_state(ImaState.SAFETY_GATE)
        self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())

    def _on_safety_approved(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None

        result = self.executor.execute(proposal, approved=True, session_id=self.session_id)
        if result.ok:
            self.orb.set_state(ImaState.ANSWERING)
            self.orb.set_expression(MascotExpression.WINK)
            self._wink_timer.start()
        else:
            self.orb.set_state(ImaState.BLOCKED)
            err_msg = result.error or f"Action did not complete ({result.decision})."
            self.hud.show_reply(
                AssistantReply(text=err_msg, spoken_text=""),
                anchor_center=self.orb.center_point(),
            )
        return result

    def _on_safety_cancelled(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None

        result = self.executor.execute(proposal, approved=False, session_id=self.session_id)
        self._set_idle_or_offline()
        return result

    # ---------------------------------------------- HUD controls & pin manager

    def set_muted(self, muted: bool) -> None:
        self.settings.tts_enabled = not muted
        self.tts.set_enabled(not muted)
        self.hud.set_muted(muted)

    def _on_hud_copy_clicked(self, _snippet: str) -> None:
        self.orb.set_expression(MascotExpression.WINK)
        self._wink_timer.start()

    def _on_hud_closed(self) -> None:
        self.tts.stop()
        if self._pending_proposal is None:
            self._set_idle_or_offline()

    def _restore_after_wink(self) -> None:
        if self.orb.state == ImaState.ANSWERING:
            self.orb.set_expression(MascotExpression.HAPPY)

    def _on_hud_pin_toggled(self, pinned: bool) -> None:
        if self._last_user_message_id is None:
            return
        note_id = self._last_visual_note_id
        if note_id is None:
            existing = self.store.get_visual_note_for_message(self._last_user_message_id)
            if existing is not None:
                note_id = existing.id
            elif self._last_capture is not None:
                reply_text = self._last_reply.text if self._last_reply else ""
                note = self.compressor.build_note_record(
                    message_id=self._last_user_message_id,
                    session_id=self.session_id,
                    app_name=self._last_capture.window.process_name,
                    window_title=self._last_capture.window.title,
                    screenshot_path=self._last_capture.saved_path or "",
                    text=reply_text,
                    summary=self._last_reply.visual_note_summary if self._last_reply else None,
                    entities=self._last_reply.visual_entities if self._last_reply else None,
                )
                self.store.add_visual_note(note)
                note_id = note.id
            else:
                return
            self._last_visual_note_id = note_id

        active_pins = self.store.list_active_pins(None)
        is_currently_active = any(p.visual_note_id == note_id for p in active_pins)
        if pinned != is_currently_active:
            label = None
            if self._last_capture is not None:
                label = f"{_friendly_app_name(self._last_capture.window)} · {self._last_capture.window.title}".strip(" ·")
            new_state = self.store.toggle_pin(self.session_id, note_id, label=label)
            self.hud.set_pinned(new_state)
        if self.history_drawer.isVisible():
            self._refresh_history_drawer()

    # --------------------------------------------- history drawer & FTS5 search

    def open_history_drawer(self) -> None:
        self._refresh_history_drawer()
        self.history_drawer.show_near(self.orb.center_point())

    def _load_pins_and_notes(self) -> tuple[list[PinRecord], dict[str, VisualNote]]:
        pins = self.store.list_active_pins(None)
        notes: dict[str, VisualNote] = {}
        for pin in pins:
            note = self.store.get_visual_note(pin.visual_note_id)
            if note is not None:
                notes[note.id] = note
        return pins, notes

    def _refresh_history_drawer(self) -> None:
        pins, notes = self._load_pins_and_notes()
        messages = self.store.get_recent_messages(self.session_id, 30)
        self.history_drawer.set_items(messages=messages, pins=pins, notes=notes)

    def _on_history_search(self, query: str) -> None:
        clean = (query or "").strip()
        if not clean:
            self._refresh_history_drawer()
            return
        rows = self.store.search_messages(clean, limit=25)
        normalized = [{**row, "id": row.get("id") or row.get("message_id", "")} for row in rows]
        self.history_drawer.set_search_results(normalized)

    def _on_drawer_pin_toggled(self, pin_id: str, _active: bool) -> None:
        pins = self.store.list_active_pins(None)
        target = next((p for p in pins if p.id == pin_id), None)
        if target is None:
            return
        new_active = self.store.toggle_pin(target.session_id, target.visual_note_id, label=target.label)
        if target.visual_note_id == self._last_visual_note_id:
            self.hud.set_pinned(new_active)
        self._refresh_history_drawer()

    def _on_history_item_selected(self, message_id: str) -> None:
        msg = self.store.get_message(message_id)
        if msg is None:
            return
        content = str(msg.get("content") or "")
        spoken = str(msg.get("spoken_summary") or filter_for_speech(content))
        reply = AssistantReply(
            text=content,
            spoken_text=spoken,
            snippet=_extract_snippet(content, None),
        )
        self._last_reply = reply
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

    # ------------------------------------------ tray, theme, privacy & session

    def set_theme(self, theme: GlassTheme) -> None:
        self.settings.glass_theme = theme
        self.orb.set_theme(theme)
        self.hud.set_theme(theme)
        self.safety_sheet.set_theme(theme)
        self.history_drawer.set_theme(theme)
        self.tray.set_theme(theme)
        save_settings(self.settings, self._settings_path)

    def set_privacy_shield(self, enabled: bool) -> None:
        self.privacy_guard.set_manual_shield(enabled)
        self.safety_sheet.privacy_btn.setChecked(enabled)

    def update_gateway(self, url: str, token: str) -> bool:
        """Persist new Colab gateway URL & Bearer token and rewire GatewayClient + SessionMonitor."""
        self.settings.gateway_url = (url or "").strip()
        self.settings.gateway_token = (token or "").strip()
        save_settings(self.settings, self._settings_path)

        old_client = self.gateway_client
        if old_client is not None:
            old_client.abort()
            self._schedule_coro(old_client.aclose())

        try:
            new_client = GatewayClient(self.settings)
        except GatewayConfigError as exc:
            self.gateway_client = None
            self.session_monitor._client = None
            self._handle_gateway_disconnect(str(exc))
            return False

        self.gateway_client = new_client
        self.session_monitor._client = new_client
        self.session_monitor.begin_session()
        self.orb.set_gpu_connected(True)
        self.tray.set_connected(True)
        self._schedule_coro(self.session_monitor.poll_once())
        return True

    def _on_health_update(self, connected: bool, health: GatewayHealth | None) -> None:
        gpu_name = health.gpu if health is not None else ""
        self.orb.set_gpu_connected(connected)
        self.tray.set_connected(connected, gpu_name)
        self._refresh_uptime_ui()

    def _on_idle_ccu_warning(self, idle_minutes: int) -> None:
        self.tray.show_ccu_warning(idle_minutes)

    def _refresh_uptime_ui(self) -> None:
        self.tray.update_uptime(self.session_monitor.uptime_seconds())


def main(argv: list[str] | None = None) -> int:
    """Launch the IMA desktop companion with PySide6 + qasync."""
    import qasync

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv if argv is None else argv)
    app.setQuitOnLastWindowClosed(False)

    settings = load_settings()
    settings.ensure_data_dirs()

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    controller = ImaController(settings=settings)
    app.aboutToQuit.connect(controller.stop)
    controller.start()

    with loop:
        return int(loop.run_forever() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
