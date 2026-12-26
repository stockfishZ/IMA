"""IMA Desktop Operator — Async PySide6 + qasync orchestrator and entrypoint."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from ima.controller import (
    ActionsMixin,
    BackendsMixin,
    GroundingMixin,
    SettingsMixin,
    TurnLoopMixin,
)
from PySide6.QtCore import (
    QObject,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import QApplication

from ima.actions import input_win32
from ima.actions.acting_lock import ActingLock
from ima.actions.audit import AuditLogger
from ima.actions.executor import (
    ActionExecutor,
    _DefaultPointerBackend,
)
from ima.actions.instant import InstantCommandMatcher
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy
from ima.actions.takeover import TakeoverMonitor
from ima.audio.mic_hub import MicHub
from ima.audio.recorder import AudioRecorder
from ima.audio.stt import LocalSherpaSTT
from ima.audio.tts import (
    LocalTTS,
    SpeechStream,
)
from ima.audio.wake_word import (
    WakeWordListener,
    parse_hotkey,
)
from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import GeminiClient
from ima.client.session_monitor import SessionMonitor
from ima.config import (
    ImaSettings,
    apply_security_tier_to_settings,
    default_settings_path,
    load_settings,
    normalize_security_tier,
    save_settings,
)
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.memory.visual_notes import VisualNoteCompressor
from ima.models import (
    ActionProposal,
    AssistantMode,
    AssistantReply,
    CaptureResult,
    ImaState,
    MascotExpression,
    PermissionTier,
)
from ima.security.instance_lock import (
    LockUnavailableError,
    SingleInstanceLock,
)
from ima.security.logging_setup import configure_file_logging
from ima.telemetry.clock import (
    TelemetryLogger,
    TurnClock,
)
from ima.ui.guide_overlay import GuideOverlay
from ima.ui.history_drawer import HistoryDrawer
from ima.ui.hud_window import HudWindow
from ima.ui.orb_window import OrbWindow
from ima.ui.safety_sheet import SafetySheet
from ima.ui.skydive_aura import SkydiveAuraOverlay
from ima.ui.tray_controller import TrayController
from ima.vision.capture import (
    CaptureError,
    ScreenCapturer,
    exclude_window_from_capture,
)
from ima.vision.change_gate import ChangeGate
from ima.vision.privacy_guard import (
    PrivacyBlockedError,
    PrivacyGuard,
)
from ima.controller.prompt_helpers import (
    _ZOOM_CROP_PREFIX,
    _accepts_kwarg,
    _build_gui_payload,
    _collect_runtime_secrets,
    _drive_sync_candidate_roots,
    _parse_assistant_mode,
    _parse_kill_switch_hotkeys,
    _prune_loop_images_and_ui,
    _should_attach_screen,
    _strip_ui_controls_block,
)
from ima.controller.steering import SteeringMailbox
from ima.controller.task_state import TaskStateLedger
from ima.controller.tools import (
    IMA_TOOLS,
    _WORK_CAPTURE_MIN_MAX_EDGE,
)

log = logging.getLogger(__name__)


class ImaController(
    BackendsMixin,
    GroundingMixin,
    ActionsMixin,
    SettingsMixin,
    TurnLoopMixin,
    QObject,
):
    """Top-level desktop application controller wiring UI, audio, vision, memory, safety, and Colab gateway."""

    # Cross-thread signals (AutoConnection safely queues calls from background Win32 / audio threads onto Qt thread)
    _wake_signal = Signal(str)
    _kill_signal = Signal()
    _audio_rms_signal = Signal(float)
    _partial_text_signal = Signal(str)
    _kill_registered_signal = Signal(bool, str)
    _tts_speaking_signal = Signal(bool)
    _cursor_signal = Signal(int, int, bool, str)
    _takeover_signal = Signal(str)
    _steer_hud_signal = Signal(bool, str, bool)
    _steer_text_signal = Signal(str)
    audio_rms_changed = Signal(float)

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
        gateway_client: GatewayClient | GeminiClient | None = None,
        session_monitor: SessionMonitor | None = None,
        wake_word: WakeWordListener | None = None,
        recorder: AudioRecorder | None = None,
        local_stt: LocalSherpaSTT | None = None,
        tts: LocalTTS | None = None,
        orb: OrbWindow | None = None,
        hud: HudWindow | None = None,
        safety_sheet: SafetySheet | None = None,
        history_drawer: HistoryDrawer | None = None,
        tray: TrayController | None = None,
        guide_overlay: GuideOverlay | None = None,
        aura_overlay: SkydiveAuraOverlay | None = None,
        instant_matcher: InstantCommandMatcher | None = None,
        telemetry: TelemetryLogger | None = None,
        change_gate: ChangeGate | None = None,
        acting_lock: ActingLock | None = None,
        takeover_monitor: TakeoverMonitor | None = None,
        mic_hub: Any = None,
        steer_listener: Any = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings or ImaSettings()
        self.settings.ensure_data_dirs()
        self._settings_path = settings_path or default_settings_path(self.settings.data_dir)
        self._egress_policy = self._build_egress_policy()

        # Memory & Audit
        self.store = store or MemoryStore(self.settings.db_path)
        self.compressor = compressor or VisualNoteCompressor()
        self.context_builder = context_builder or ContextBuilder(
            self.store,
            self.settings,
            compressor=self.compressor,
        )
        self.audit = audit or AuditLogger(self.store, self.settings.audit_jsonl_path)

        # Telemetry & Change Gate
        extra_secrets = _collect_runtime_secrets(self.settings)
        self.telemetry = telemetry or TelemetryLogger(
            self.settings.data_dir / "logs" / "telemetry.jsonl",
            enabled=self.settings.telemetry_enabled,
            extra_secrets=extra_secrets,
        )
        self.change_gate = change_gate or ChangeGate(
            heartbeat_s=(
                float(self.settings.screen_heartbeat_s)
                if self.settings.screen_heartbeat_s > 0
                else None
            )
        )

        # Active session
        existing_sessions = self.store.list_sessions(limit=1)
        if existing_sessions:
            self.session_id = str(existing_sessions[0]["id"])
        else:
            self.session_id = self.store.create_session("IMA Session")

        # Vision & Privacy
        self.privacy_guard = privacy_guard or PrivacyGuard(self.settings)
        self.capturer = capturer or ScreenCapturer(
            self.settings,
            self.privacy_guard,
            max_edge=self.settings.capture_max_edge,
        )

        # Safety & Actions
        self._turn_cancel_event = threading.Event()
        self.policy = policy or ActionPolicy(
            self.settings,
            privacy_guard=self.privacy_guard,
            auto_approve_copy=self.settings.auto_approve_copy,
            auto_approve_allowlisted_apps=self.settings.auto_approve_allowlisted_apps,
            agent_tier1_auto=self.settings.agent_tier1_auto,
            security_tier=self.settings.security_tier,
        )
        self.executor = executor or ActionExecutor(
            self.policy,
            self.audit,
            own_window_fn=input_win32.is_own_window,
            cursor_callback=self._on_cursor_action_from_thread,
            abort_event=self._turn_cancel_event,
        )
        self._bind_turn_cancel(self._turn_cancel_event)
        self._has_real_pointer = (
            executor is None
            or isinstance(getattr(self.executor, "_pointer", None), _DefaultPointerBackend)
        )
        self._acting_lock = acting_lock or ActingLock(self.settings.data_dir / "acting.lock")
        self._takeover_monitor: TakeoverMonitor | None = takeover_monitor
        self._takeover_monitor_injected = takeover_monitor is not None
        if self._takeover_monitor is not None:
            own_checker_setter = getattr(self._takeover_monitor, "set_own_window_checker", None)
            if callable(own_checker_setter):
                own_checker_setter(input_win32.is_own_window)
        default_root = (
            self.settings.allowed_project_roots[0]
            if self.settings.allowed_project_roots
            else self.settings.project_root
        )
        self.instant_matcher = instant_matcher or InstantCommandMatcher(default_root=default_root)

        # Gateway & Session Monitor
        self._last_backend_error: str = ""
        self._using_fallback_backend: bool = False
        self._fallback_reason: str = ""
        self._stt_client: GeminiClient | GatewayClient | None = None
        self._stt_client_signature: tuple[Any, ...] | None = None
        self.gateway_client: GatewayClient | GeminiClient | None = (
            gateway_client if gateway_client is not None else self._build_backend_client()
        )
        self._active_backend_signature = self._backend_signature()
        self.session_monitor = session_monitor or SessionMonitor(
            self.gateway_client,
            self.settings,
            on_health=self._on_health_update,
            on_idle_warning=self._on_idle_ccu_warning,
        )

        # Audio & Voice
        self._last_rms_emit_t: float = 0.0
        self.last_audio_rms: float = 0.0
        self._last_wake_hotkey_label: str | None = None
        self._last_kill_hotkey_label: str | None = None
        self.local_stt = (
            local_stt
            if local_stt is not None
            else LocalSherpaSTT(
                models_root=self.settings.data_dir / "models" / "stt",
                model_name=self.settings.local_stt_model,
            )
        )
        self._mic_hub: Any = mic_hub
        self._mic_hub_injected: bool = mic_hub is not None
        if (
            self._mic_hub is None
            and wake_word is None
            and recorder is None
            and bool(getattr(self.settings, "wake_word_enabled", False))
            and bool(getattr(self.settings, "live_steering_enabled", True))
        ):
            self._mic_hub = MicHub(
                sample_rate=16000,
                blocksize=512,
                device=self.settings.mic_device or None,
            )
        self.wake_word = wake_word or WakeWordListener(
            self._on_wake_from_thread,
            self.settings,
            wake_hotkeys=self.settings.wake_hotkeys,
            threshold=self.settings.wake_word_threshold,
            mic_hub=self._mic_hub,
        )
        shared_ring = (
            self._mic_hub.shared_ring
            if self._mic_hub is not None
            else getattr(self.wake_word, "shared_ring", None)
        )
        self.recorder = recorder or AudioRecorder(
            device=self.settings.mic_device or None,
            noise_escape_enabled=self.settings.vad_noise_escape_enabled,
            silence_ms=self.settings.vad_silence_ms,
            adaptive_silence_ms=(self.settings.vad_adaptive_silence_ms or None),
            smart_endpoint_enabled=self.settings.vad_smart_endpoint_enabled,
            unfinished_silence_ms=self.settings.vad_unfinished_silence_ms,
            on_rms=self._on_audio_rms_from_thread,
            on_partial=self._on_partial_text_from_thread,
            shared_ring=shared_ring,
            mic_hub=self._mic_hub,
        )
        self.tts = tts or LocalTTS(
            enabled=self.settings.tts_enabled,
            voice=self.settings.tts_voice,
            pocket_voice=self.settings.pocket_tts_voice,
            edge_voice=self.settings.edge_tts_voice,
            speed=self.settings.tts_speed,
            model_dir=self.settings.data_dir / "models",
            provider=self.settings.tts_provider,
            allow_cloud_tts=self._egress_policy.can_use_cloud_tts(),
            egress_policy=self._egress_policy,
            gemini_api_key=self.settings.resolve_gemini_api_key(),
            gemini_tts_model=self.settings.gemini_tts_model,
            gemini_tts_voice=self.settings.gemini_tts_voice,
            chatterbox_variant=self.settings.chatterbox_variant,
            chatterbox_voice_prompt=self.settings.chatterbox_voice_prompt,
            chatterbox_device=self.settings.chatterbox_device,
            chatterbox_exaggeration=self.settings.chatterbox_exaggeration,
            chatterbox_cfg_weight=self.settings.chatterbox_cfg_weight,
        )

        # Kill Switch (F12)
        self.kill_switch = kill_switch or KillSwitch(
            self._on_kill_from_thread,
            audit=self.audit,
            session_id=self.session_id,
            fallback_hotkeys=_parse_kill_switch_hotkeys(self.settings.kill_switch_hotkeys),
            on_registered=self._on_kill_switch_registered_from_thread,
        )

        # Apple Liquid Glass UI & Guide Mode Overlay
        theme = self.settings.glass_theme
        self.orb = orb or OrbWindow(settings=self.settings)
        self.hud = hud or HudWindow(theme=theme)
        self.safety_sheet = safety_sheet or SafetySheet(theme=theme)
        self.history_drawer = history_drawer or HistoryDrawer(theme=theme)
        self.tray = tray or TrayController(settings=self.settings)
        self.guide_overlay = guide_overlay or GuideOverlay(exclude_from_capture=False, theme=theme)
        self.aura_overlay = aura_overlay or SkydiveAuraOverlay(theme=theme)
        if hasattr(self.guide_overlay, "set_theme"):
            self.guide_overlay.set_theme(theme)

        self.assistant_mode: AssistantMode = _parse_assistant_mode(self.settings.assistant_mode)
        self._live_mic_active: bool = False
        if hasattr(self.hud, "set_assistant_mode"):
            self.hud.set_assistant_mode(self.assistant_mode.value)
        if hasattr(self.tray, "set_assistant_mode"):
            self.tray.set_assistant_mode(self.assistant_mode.value)
        if hasattr(self.tray, "set_security_tier"):
            self.tray.set_security_tier(self.settings.security_tier)
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(False)

        self.hud.set_muted(not self.tts.enabled)
        if gateway_client is not None:
            self.orb.set_gpu_connected(True)
        else:
            # Never flip orb green optimistically before SessionMonitor confirms connectivity.
            self.orb.set_gpu_connected(False)
            self.tray.set_connected(False)

        # Runtime state
        self._started = False
        self._stopped = False
        self._turn_seq = 0
        self._record_cancel_event = threading.Event()
        self._active_turn_task: asyncio.Task[Any] | None = None
        self._active_turn_clock: TurnClock | None = None
        self._active_steering_mailbox: SteeringMailbox | None = None
        self._active_turn_state: Any = None
        self._last_task_ledger: TaskStateLedger | None = None
        self._last_task_ledger_at: float | None = None
        self._steer_listener: Any = steer_listener
        self._steer_listener_injected: bool = steer_listener is not None
        self._steer_user_muted: bool = False
        self._steer_voice_capture_active: bool = False
        self._tts_task: asyncio.Task[Any] | None = None
        self._tts_gen = 0
        self._tts_speaking_allowed = False
        self._pending_proposal: ActionProposal | None = None
        self._safety_waiter: asyncio.Future[bool] | None = None
        self._safety_waiter_proposal_id: str | None = None
        self._last_capture: CaptureResult | None = None
        self._last_foreground_window: Any = None
        self._last_inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None = None
        self._last_refined_targets: list[dict[str, Any]] = []
        self._last_refined_window_state: tuple[int, int, int] | None = None
        self._last_user_message_id: str | None = None
        self._last_reply: AssistantReply | None = None
        self._last_visual_note_id: str | None = None
        self._sync_file_mtime_ns: int | None = None
        self._last_sync_path: str = (self.settings.gateway_sync_file or "").strip()
        self._was_connected: bool = False
        self._live_mic_wait_task: asyncio.Task[Any] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._capture_excluded_hwnds: set[int] = set()

        # Timers
        self._uptime_timer = QTimer(self)
        self._uptime_timer.setInterval(30_000)
        self._uptime_timer.timeout.connect(self._refresh_uptime_ui)

        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(5_000)
        self._sync_timer.timeout.connect(self._poll_gateway_sync)

        self._wink_timer = QTimer(self)
        self._wink_timer.setSingleShot(True)
        self._wink_timer.setInterval(1200)
        self._wink_timer.timeout.connect(self._restore_after_wink)

        self._work_pill_hide_timer = QTimer(self)
        self._work_pill_hide_timer.setSingleShot(True)
        self._work_pill_hide_timer.setInterval(2000)
        self._work_pill_hide_timer.timeout.connect(self._hide_work_pill_and_cursor)

        self._connect_signals()

    def _connect_signals(self) -> None:
        self._wake_signal.connect(self._on_wake_qt)
        self._kill_signal.connect(self._on_kill_qt)
        self._audio_rms_signal.connect(self._on_audio_rms_qt)
        self._partial_text_signal.connect(self._on_partial_text_qt)
        self._kill_registered_signal.connect(self._on_kill_registered_qt)
        self._tts_speaking_signal.connect(self._on_tts_speaking_qt)
        self._cursor_signal.connect(self._on_cursor_qt)
        self._takeover_signal.connect(self._on_takeover_qt)
        self._steer_hud_signal.connect(self._on_steer_hud_qt)
        self._steer_text_signal.connect(self._on_steer_text_qt)
        self.audio_rms_changed.connect(self._forward_audio_rms_to_ui)

        self.orb.clicked.connect(self._on_orb_clicked)
        self.orb.double_clicked.connect(self._on_orb_double_clicked)
        self.orb.history_requested.connect(self.open_history_drawer)
        if hasattr(self.orb, "state_changed"):
            self.orb.state_changed.connect(self._sync_aura_for_state)
        settings_dlg = getattr(self.tray, "settings_dialog", None)
        aura_cb = getattr(settings_dlg, "aura_cb", None)
        if aura_cb is not None and hasattr(aura_cb, "toggled"):
            aura_cb.toggled.connect(self.aura_overlay.set_enabled)
            self.aura_overlay.set_enabled(bool(aura_cb.isChecked()))

        self.hud.mute_toggled.connect(self.set_muted)
        self.hud.pin_toggled.connect(self._on_hud_pin_toggled)
        self.hud.copy_clicked.connect(self._on_hud_copy_clicked)
        self.hud.action_requested.connect(self.handle_action_request)
        self.hud.prompt_submitted.connect(self._on_hud_prompt_submitted)
        self.hud.voice_requested.connect(self._on_hud_voice_requested)
        self.hud.chat_requested.connect(self._on_hud_chat_requested)
        if hasattr(self.hud, "mode_toggled"):
            self.hud.mode_toggled.connect(self.set_assistant_mode)
        if hasattr(self.hud, "live_mic_toggled"):
            self.hud.live_mic_toggled.connect(self._on_hud_live_mic_toggled)
        if hasattr(self.hud, "steer_mic_toggled"):
            self.hud.steer_mic_toggled.connect(self._on_hud_steer_mic_toggled)
        self.hud.closed.connect(self._on_hud_closed)

        self.safety_sheet.approved.connect(self._on_safety_approved)
        self.safety_sheet.cancelled.connect(self._on_safety_cancelled)
        self.safety_sheet.privacy_toggled.connect(self.set_privacy_shield)
        self.safety_sheet.kill_requested.connect(self.trigger_kill_switch)

        self.history_drawer.search_requested.connect(self._on_history_search)
        self.history_drawer.pin_toggled.connect(self._on_drawer_pin_toggled)
        self.history_drawer.item_selected.connect(self._on_history_item_selected)

        self.tray.theme_changed.connect(self.set_theme)
        if hasattr(self.tray, "mode_toggle_requested"):
            self.tray.mode_toggle_requested.connect(self.set_assistant_mode)
        if hasattr(self.tray, "security_tier_changed"):
            self.tray.security_tier_changed.connect(self.set_security_tier)
        self.tray.chat_requested.connect(self.open_chat_hud)
        self.tray.voice_requested.connect(self._on_hud_voice_requested)
        self.tray.gateway_updated.connect(self.update_gateway)
        self.tray.settings_updated.connect(self.apply_settings)
        self.tray.voice_preview_requested.connect(self.preview_voice)
        self.tray.sync_now_requested.connect(self.sync_gateway_from_drive_now)
        self.tray.colab_launch_requested.connect(self.open_colab_notebook)
        self.tray.privacy_shield_toggled.connect(self.set_privacy_shield)
        self.tray.autostart_toggled.connect(self.set_autostart)
        self.tray.new_session_requested.connect(self.start_new_session)
        self.tray.history_requested.connect(self.open_history_drawer)
        self.tray.quit_requested.connect(self._on_quit_requested)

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

    def start(self) -> None:
        """Start UI surfaces, wake-word listener, F12 kill switch, and Colab session monitor."""
        if self._started:
            return
        self._started = True
        self._stopped = False
        self.orb.show()
        self.tray.show()
        self._ensure_non_guide_capture_excluded()
        if self.assistant_mode == AssistantMode.WORK and hasattr(self.executor, "prewarm_shell_async"):
            self.executor.prewarm_shell_async()
        self.wake_word.start()
        if (
            self._mic_hub is not None
            and not getattr(self._mic_hub, "is_running", False)
            and getattr(self.wake_word, "_mic_hub", None) is self._mic_hub
            and getattr(self.wake_word, "wake_word_active", False)
        ):
            self._mic_hub.start()
        self._last_wake_hotkey_label = getattr(self.wake_word, "active_hotkey", None)
        self._refresh_hotkey_status()
        wake_warning = str(getattr(self.wake_word, "hotkey_warning", "") or "")
        wake_used_fb = bool(getattr(self.wake_word, "used_fallback", False))
        wake_active = bool(getattr(self.wake_word, "hotkey_active", True))
        if wake_used_fb or (wake_warning and not wake_active):
            log.warning("Wake hotkey status: %s", wake_warning)
            if hasattr(self.tray, "show_warning_toast"):
                self.tray.show_warning_toast(
                    "IMA · Wake Hotkey Warning",
                    wake_warning or "Wake hotkey fell back or could not be registered.",
                )
        if hasattr(self.tts, "prewarm"):
            self.tts.prewarm()
        if (
            self.settings.stt_provider in ("auto", "local")
            and self.local_stt is not None
            and self.local_stt.available()
        ):
            threading.Thread(
                target=self.local_stt.prewarm,
                name="ima-stt-prewarm",
                daemon=True,
            ).start()
        self.kill_switch.start()
        try:
            asyncio.get_running_loop()
            self.session_monitor.start()
        except RuntimeError:
            pass
        self._uptime_timer.start()
        self._sync_timer.start()
        self.check_gateway_sync_file()
        self._refresh_uptime_ui()

    def _cancel_async_tasks(self) -> list[asyncio.Task[Any]]:
        tasks: list[asyncio.Task[Any]] = []
        for t in (
            self._active_turn_task,
            self._tts_task,
            self._live_mic_wait_task,
            *list(self._background_tasks),
        ):
            if t is not None and not t.done():
                t.cancel()
                tasks.append(t)
        self._active_turn_task = None
        self._tts_task = None
        self._live_mic_wait_task = None
        self._cancel_safety_waiter()
        return tasks

    def _cancel_safety_waiter(self) -> None:
        waiter = self._safety_waiter
        self._safety_waiter = None
        self._safety_waiter_proposal_id = None
        if waiter is not None and not waiter.done():
            waiter.cancel()

    def _bind_turn_cancel(self, turn_cancel: threading.Event) -> None:
        """Bind the active turn cancellation event onto controller and ActionExecutor."""
        self._turn_cancel_event = turn_cancel
        setter = getattr(self.executor, "set_abort_event", None)
        if callable(setter):
            setter(turn_cancel)

    def _start_steer_listener_if_enabled(self) -> bool:
        """Start background live-steering listener during Work Mode turns when available."""
        if self._stopped or not bool(getattr(self.settings, "live_steering_enabled", True)):
            return False
        self._steer_user_muted = False
        if self._steer_listener is not None:
            try:
                if hasattr(self._steer_listener, "set_muted"):
                    self._steer_listener.set_muted(bool(self.tts.is_speaking))
                self._steer_listener.start()
                self._on_steer_hud_qt(True, "", False)
                return True
            except Exception as exc:
                log.debug("SteerListener start skipped: %s", exc)
                return False

        if self.local_stt is None or not callable(getattr(self.local_stt, "available", None)):
            return False
        try:
            if not self.local_stt.available():
                return False
        except Exception:
            return False

        try:
            from ima.audio.steer_listener import SteerListener
        except ImportError:
            return False

        try:
            if self._mic_hub is None:
                self._mic_hub = MicHub(
                    sample_rate=16000,
                    blocksize=512,
                    shared_ring=getattr(self.wake_word, "shared_ring", None),
                    device=self.settings.mic_device or None,
                )
            if not getattr(self._mic_hub, "is_running", False):
                if not self._mic_hub.start():
                    log.debug(
                        "Live steering listener skipped: MicHub failed to open (%s)",
                        getattr(self._mic_hub, "last_error", "unavailable"),
                    )
                    return False
            self._steer_listener = SteerListener(
                self._mic_hub,
                self.local_stt,
                on_voice_hold=self.on_steer_voice_hold,
                on_voice_release=self.on_steer_voice_release,
                on_partial=self._on_steer_partial_from_thread,
                on_steer_text=self._on_steer_text_from_thread,
            )
            if hasattr(self._steer_listener, "set_muted"):
                self._steer_listener.set_muted(bool(self.tts.is_speaking))
            self._steer_listener.start()
            log.info("Live steering listener active (MicHub running=%s)", getattr(self._mic_hub, "is_running", False))
            self._on_steer_hud_qt(True, "", False)
            return True
        except Exception as exc:
            log.warning("Live steering listener unavailable: %s", exc)
            return False

    def _stop_steer_listener(self) -> None:
        """Stop background live-steering listener cleanly."""
        self._steer_user_muted = False
        listener = self._steer_listener
        if listener is not None:
            try:
                listener.stop()
            except Exception as exc:
                log.debug("SteerListener stop skipped: %s", exc)
            if not self._steer_listener_injected:
                self._steer_listener = None
        if (
            self._mic_hub is not None
            and not self._mic_hub_injected
            and getattr(self._mic_hub, "is_running", False)
            and getattr(self._mic_hub, "subscriber_count", 0) == 0
        ):
            try:
                self._mic_hub.stop()
            except Exception as exc:
                log.debug("MicHub idle stop skipped: %s", exc)
        self._on_steer_hud_qt(False, "", False)

    def _is_active_work_or_tool_loop(self) -> bool:
        """Return True when an active Work or tool-loop turn can accept live steering."""
        if self._active_steering_mailbox is None or self._turn_cancel_event.is_set():
            return False
        task = self._active_turn_task
        if task is None or task.done():
            return False
        state = self._active_turn_state
        if state is not None and (getattr(state, "is_work_mode", False) or getattr(state, "use_agent_loop", False)):
            return True
        return self.assistant_mode == AssistantMode.WORK

    def steer_active_turn(self, text: str) -> bool:
        """Inject live steering text into the active turn without cancelling the turn task."""
        clean = " ".join(str(text or "").split())
        if not clean:
            return False
        mailbox = self._active_steering_mailbox
        if mailbox is None or self._turn_cancel_event.is_set():
            return False
        if not mailbox.enqueue_steer(clean):
            return False
        if self.gateway_client is not None:
            self.gateway_client.abort()
        set_steer = getattr(self.hud, "set_steer_listening", None)
        if callable(set_steer):
            set_steer(True, clean, False)
        if hasattr(self.hud, "show_work_step") and (
            self.assistant_mode == AssistantMode.WORK
            or bool(getattr(self._active_turn_state, "use_agent_loop", False))
        ):
            self.hud.show_work_step("Adjusting plan…", anchor_center=self.orb.center_point())
        return True

    def on_steer_voice_hold(self) -> None:
        """Thread-safe voice onset hook pausing the next Win32 click (<50 ms)."""
        mailbox = self._active_steering_mailbox
        if mailbox is not None:
            mailbox.set_voice_hold(True)
        # Pause motion takeover while the user is actively speaking (so pointing the mouse
        # at the right target while saying "I meant this one" never kills the run).
        self._set_takeover_armed(False)
        self._steer_hud_signal.emit(True, "", True)

    def on_steer_voice_release(self) -> None:
        """Thread-safe voice hold release hook resuming seamlessly if no steer arrived."""
        mailbox = self._active_steering_mailbox
        if mailbox is not None:
            mailbox.set_voice_hold(False)
        state = self._active_turn_state
        if state is not None and bool(getattr(state, "takeover_armed", False)) and not self._turn_cancel_event.is_set():
            self._set_takeover_armed(True)
        self._steer_hud_signal.emit(True, "", False)

    def _on_steer_partial_from_thread(self, text: str) -> None:
        clean = " ".join(str(text or "").split())
        self._steer_hud_signal.emit(True, clean, True)

    def _on_steer_text_from_thread(self, text: str) -> None:
        clean = " ".join(str(text or "").split())
        if not clean:
            self.on_steer_voice_release()
            return
        log.info("Live voice steer received: %r", clean[:100])
        mailbox = self._active_steering_mailbox
        if mailbox is not None and not self._turn_cancel_event.is_set():
            mailbox.enqueue_steer(clean)
        self._steer_text_signal.emit(clean)

    def _on_steer_hud_qt(self, active: bool, partial: str, holding: bool) -> None:
        set_steer = getattr(self.hud, "set_steer_listening", None)
        if callable(set_steer):
            set_steer(bool(active), str(partial or ""), bool(holding))
        if active and holding:
            if self.orb.state not in (ImaState.SAFETY_GATE, ImaState.BLOCKED, ImaState.OFFLINE):
                self.orb.set_state(ImaState.LISTENING)
        elif active and not holding and self.orb.state == ImaState.LISTENING and self._is_active_work_or_tool_loop():
            self.orb.set_state(ImaState.THINKING)

    def _on_steer_text_qt(self, text: str) -> None:
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        mailbox = self._active_steering_mailbox
        if mailbox is not None and not self._turn_cancel_event.is_set():
            # Enqueue happened strictly once in _on_steer_text_from_thread; only abort an
            # in-flight stale stream if this steer has not already been drained into a new round.
            if mailbox.has_pending_steer() and self.gateway_client is not None:
                self.gateway_client.abort()
            self._on_steer_hud_qt(True, clean, False)
            if hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step("Adjusting plan…", anchor_center=self.orb.center_point())

    async def _capture_steering_voice_for_active_turn(self, source: str = "wake_word") -> None:
        """Capture a short steering utterance while holding an active Work/tool turn."""
        if self._steer_voice_capture_active:
            return
        self._steer_voice_capture_active = True
        self.wake_word.pause()
        # Mute background SteerListener while explicit wake/hotkey capture runs so both
        # listeners never record and enqueue the same utterance twice.
        if self._steer_listener is not None and hasattr(self._steer_listener, "set_muted"):
            try:
                self._steer_listener.set_muted(True)
            except Exception:
                pass
        self._on_steer_hud_qt(True, "Listening…", True)
        try:
            max_s = min(12.0, float(getattr(self.settings, "vad_max_record_seconds", 40.0) or 12.0))
            wav_bytes = await asyncio.to_thread(
                self.recorder.record_until_silence, max_s, self._turn_cancel_event
            )
            if not wav_bytes or self._turn_cancel_event.is_set() or self._active_steering_mailbox is None:
                self.on_steer_voice_release()
                return
            transcript = await self._transcribe_voice(wav_bytes, skip_local=False)
            clean = str(transcript or "").strip()
            if clean:
                self.steer_active_turn(clean)
            else:
                self.on_steer_voice_release()
        except asyncio.CancelledError:
            self.on_steer_voice_release()
            raise
        except Exception as exc:
            log.debug("Voice steer capture (%s) skipped: %s", source, exc)
            self.on_steer_voice_release()
        finally:
            self._steer_voice_capture_active = False
            if self._steer_listener is not None and hasattr(self._steer_listener, "set_muted"):
                try:
                    self._steer_listener.set_muted(bool(self._steer_user_muted or self.tts.is_speaking))
                except Exception:
                    pass
            self.wake_word.resume()

    def _parse_ignored_wake_hotkeys(self) -> set[tuple[int, int]] | None:
        raw_specs = getattr(self.settings, "wake_hotkeys", None) or ()
        parsed: set[tuple[int, int]] = set()
        for spec in raw_specs:
            try:
                parsed.add(parse_hotkey(str(spec)))
            except Exception:
                continue
        return parsed or None

    def _ensure_takeover_armed(self) -> None:
        if not self.settings.agent_takeover_enabled:
            return
        if self._takeover_monitor is None:
            if not self._has_real_pointer:
                return
            self._takeover_monitor = TakeoverMonitor(
                on_kill=self._on_kill_from_thread,
                on_takeover=self._on_takeover_from_thread,
                armed=False,
                esc_window_s=self.settings.takeover_esc_window_s,
                motion_events=self.settings.takeover_motion_events,
                motion_window_s=self.settings.takeover_motion_window_s,
                motion_jitter_px=self.settings.takeover_motion_jitter_px,
                ignore_modifier_keys=self.settings.takeover_ignore_modifier_keys,
                ignored_hotkey_vks=self._parse_ignored_wake_hotkeys(),
            )
            own_checker_setter = getattr(self._takeover_monitor, "set_own_window_checker", None)
            if callable(own_checker_setter):
                own_checker_setter(input_win32.is_own_window)
        if not self._takeover_monitor.running:
            started = self._takeover_monitor.start()
            if not started:
                log.warning("TakeoverMonitor could not start; continuing without LL hooks")
                return
        self._takeover_monitor.set_armed(True)

    def _set_takeover_armed(self, armed: bool) -> None:
        mon = self._takeover_monitor
        if mon is not None:
            mon.set_armed(bool(armed))

    def _stop_takeover_monitor(self) -> None:
        mon = self._takeover_monitor
        if mon is not None:
            mon.set_armed(False)
            mon.stop()
            if not self._takeover_monitor_injected:
                self._takeover_monitor = None

    def _hide_work_pill_and_cursor(self) -> None:
        if hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if self._live_mic_active:
            return
        mode = getattr(self.hud, "capsule_mode", "")
        if self.hud.isVisible() and not self.hud.is_chat_mode() and mode in ("working", "work_done"):
            self.hud.hide_animated()
            if self._pending_proposal is None:
                self._set_idle_or_offline()

    def _schedule_work_pill_hide(self, delay_ms: int = 2000) -> None:
        self._work_pill_hide_timer.stop()
        self._work_pill_hide_timer.setInterval(max(100, int(delay_ms)))
        self._work_pill_hide_timer.start()

    def stop(self) -> None:
        """Stop background listeners, timers, active speech, and hide windows cleanly."""
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        self._live_mic_active = False
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(False)
        self._uptime_timer.stop()
        self._sync_timer.stop()
        self._wink_timer.stop()
        self._work_pill_hide_timer.stop()
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self._reset_audio_level()
        self._stop_tts()
        close_tts = getattr(self.tts, "close", None)
        if callable(close_tts):
            close_tts()
        self._stop_steer_listener()
        if self._mic_hub is not None:
            try:
                self._mic_hub.stop()
            except Exception:
                pass
            if not self._mic_hub_injected:
                self._mic_hub = None
        self._stop_takeover_monitor()
        self._acting_lock.release()
        self.executor.kill_active()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self.session_monitor.stop()
        self._cancel_async_tasks()
        self.wake_word.stop()
        self.kill_switch.stop()
        self.safety_sheet.clear_proposal()
        self.guide_overlay.clear()
        if hasattr(self, "aura_overlay") and self.aura_overlay is not None:
            self.aura_overlay.set_mode("off")
            self.aura_overlay.hide()
        self.hud.hide_animated()
        self.history_drawer.hide()
        self.tray.cleanup()
        self.orb.hide()
        close_telem = getattr(self.telemetry, "close", None)
        if callable(close_telem):
            close_telem()
        self.store.close()

    async def aclose(self) -> None:
        """Async shutdown ensuring active tasks and httpx AsyncClient close cleanly."""
        self._live_mic_active = False
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self._reset_audio_level()
        self._stop_tts()
        self._stop_steer_listener()
        if self._mic_hub is not None:
            try:
                self._mic_hub.stop()
            except Exception:
                pass
        self._stop_takeover_monitor()
        self._acting_lock.release()
        self.executor.kill_active()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self.session_monitor.stop()
        pending = self._cancel_async_tasks()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.stop()
        if self._stt_client is not None:
            stt_client = self._stt_client
            self._stt_client = None
            self._stt_client_signature = None
            await stt_client.close()
        if self.gateway_client is not None:
            await self.gateway_client.aclose()

    def _on_quit_requested(self) -> None:
        self.stop()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _on_wake_from_thread(self, source: str) -> None:
        """Called from WakeWordListener's background thread; marshal onto Qt thread."""
        self._wake_signal.emit(source)

    def _on_audio_rms_from_thread(self, level: float) -> None:
        """Throttled (~25 Hz) mic RMS callback from AudioRecorder thread."""
        now = time.monotonic()
        if (now - self._last_rms_emit_t) < 0.04:
            return
        self._last_rms_emit_t = now
        self._audio_rms_signal.emit(max(0.0, min(1.0, float(level))))

    def _on_audio_rms_qt(self, level: float) -> None:
        self.last_audio_rms = float(level)
        self.audio_rms_changed.emit(self.last_audio_rms)

    def _forward_audio_rms_to_ui(self, level: float) -> None:
        val = max(0.0, min(1.0, float(level)))
        if hasattr(self.hud, "set_audio_level"):
            self.hud.set_audio_level(val)
        if hasattr(self.orb, "set_audio_level"):
            self.orb.set_audio_level(val)

    def _reset_audio_level(self) -> None:
        self.last_audio_rms = 0.0
        self.audio_rms_changed.emit(0.0)

    def _on_partial_text_from_thread(self, text: str) -> None:
        """Thread-safe live partial transcript callback from AudioRecorder."""
        if self._stopped or self._record_cancel_event.is_set() or self._turn_cancel_event.is_set():
            return
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        self._partial_text_signal.emit(clean)

    def _on_partial_text_qt(self, text: str) -> None:
        if self._stopped or self._record_cancel_event.is_set() or self._turn_cancel_event.is_set():
            return
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        in_chat = bool(self.hud.is_chat_mode()) if hasattr(self.hud, "is_chat_mode") else False
        mode = getattr(self.hud, "capsule_mode", "")
        if self.orb.state == ImaState.LISTENING or (self.hud.isVisible() and not in_chat and mode == "listening"):
            self.hud.show_listening(clean, anchor_center=self.orb.center_point())

    def _begin_tts_gen(self) -> int:
        self._tts_gen += 1
        self._tts_speaking_allowed = True
        return self._tts_gen

    def _stop_tts(self) -> None:
        self._tts_gen += 1
        self._tts_speaking_allowed = False
        self.tts.stop()
        if self._steer_listener is not None and hasattr(self._steer_listener, "set_muted"):
            try:
                self._steer_listener.set_muted(bool(self._steer_user_muted))
            except Exception:
                pass
        self._tts_speaking_signal.emit(False)

    def _on_tts_speaking_qt(self, speaking: bool) -> None:
        want = bool(speaking)
        if want and (not self.tts.enabled or not self._tts_speaking_allowed):
            return
        if self._steer_listener is not None and hasattr(self._steer_listener, "set_muted"):
            try:
                self._steer_listener.set_muted(want or bool(self._steer_user_muted))
            except Exception:
                pass
        if hasattr(self.hud, "set_speaking"):
            self.hud.set_speaking(want)

    async def _run_speech_stream_tracked(self, stream: SpeechStream, gen: int) -> None:
        try:
            await stream.wait()
        finally:
            if gen == self._tts_gen:
                self._tts_speaking_allowed = False
                self._tts_speaking_signal.emit(False)

    async def _run_speak_tts_tracked(self, text: str, on_first_audio: Any, gen: int) -> None:
        try:
            await self._speak_tts(text, on_first_audio)
        finally:
            if gen == self._tts_gen:
                self._tts_speaking_allowed = False
                self._tts_speaking_signal.emit(False)

    def _on_kill_switch_registered_from_thread(self, registered: bool, active_label: str) -> None:
        """Called from KillSwitch's Win32 thread once RegisterHotKey finishes."""
        self._kill_registered_signal.emit(bool(registered), str(active_label or ""))

    def _refresh_hotkey_status(self) -> None:
        if hasattr(self.tray, "set_hotkey_status"):
            self.tray.set_hotkey_status(
                self._last_wake_hotkey_label,
                self._last_kill_hotkey_label,
            )

    def _on_kill_registered_qt(self, registered: bool, active_label: str) -> None:
        self._last_kill_hotkey_label = active_label if registered else None
        if hasattr(self.safety_sheet, "set_kill_hotkey_label"):
            self.safety_sheet.set_kill_hotkey_label(active_label if registered else "")
        self._refresh_hotkey_status()
        if not registered:
            err = str(getattr(self.kill_switch, "last_error", "") or "Global kill hotkey unavailable")
            log.warning("Kill hotkey unavailable: %s", err)
            if hasattr(self.tray, "show_warning_toast"):
                self.tray.show_warning_toast("IMA · Kill Switch Warning", err)
        elif bool(getattr(self.kill_switch, "used_fallback", False)):
            failed = getattr(self.kill_switch, "failed_hotkeys", [])
            failed_str = ", ".join(h for h, _err in failed) or "Primary kill hotkey"
            msg = f"{failed_str} unavailable; using {active_label} for Kill Switch"
            log.warning("%s", msg)
            if hasattr(self.tray, "show_warning_toast"):
                self.tray.show_warning_toast("IMA · Kill Switch Fallback", msg)

    def _on_cursor_action_from_thread(
        self,
        px_x: int,
        px_y: int,
        clicking: bool,
        label: str,
    ) -> None:
        """Thread-safe cursor update callback invoked by ActionExecutor."""
        self._cursor_signal.emit(int(px_x), int(px_y), bool(clicking), str(label or ""))

    def _on_cursor_qt(self, px_x: int, px_y: int, clicking: bool, label: str) -> None:
        if not self.settings.agent_cursor_enabled:
            return
        if hasattr(self.guide_overlay, "move_cursor_physical"):
            self.guide_overlay.move_cursor_physical(px_x, px_y, clicking=clicking, label=label)

    def _on_takeover_from_thread(self, reason: str) -> None:
        """Called from TakeoverMonitor's dispatch thread on physical user input."""
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self.executor.kill_active()
        self._takeover_signal.emit(str(reason or "human_takeover"))

    def _sync_aura_for_state(self, state: object) -> None:
        if not hasattr(self, "aura_overlay") or self.aura_overlay is None:
            return
        if state == ImaState.LISTENING:
            self.aura_overlay.set_mode("listening")
        elif state in (ImaState.THINKING, ImaState.ANSWERING):
            self.aura_overlay.set_mode("acting")
        elif state == ImaState.SAFETY_GATE:
            self.aura_overlay.set_mode("safety")
        else:
            self.aura_overlay.set_mode("off")

    def _on_takeover_qt(self, reason: str) -> None:
        """Cancel active agent turn safely when the human takes control of mouse/keyboard."""
        log.info("Human takeover detected (%s); pausing agent turn", reason)
        active_state = self._active_turn_state
        active_ledger = getattr(active_state, "ledger", None) if active_state is not None else None
        if isinstance(active_ledger, TaskStateLedger):
            active_ledger.paused_reason = f"Paused — you took control ({reason or 'human_takeover'})"
            active_ledger.updated_at = time.monotonic()
            self._last_task_ledger = active_ledger
            self._last_task_ledger_at = time.monotonic()
        self._stop_steer_listener()
        if hasattr(self, "aura_overlay") and self.aura_overlay is not None:
            self.aura_overlay.set_mode("paused")
        self._work_pill_hide_timer.stop()
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self._live_mic_active = False
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(False)
        if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
            self._live_mic_wait_task.cancel()
        self._live_mic_wait_task = None
        self._set_takeover_armed(False)
        self._cancel_safety_waiter()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        self._active_turn_task = None
        self._pending_proposal = None
        self.safety_sheet.clear_proposal()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self._acting_lock.release()
        if self._has_real_pointer:
            threading.Thread(
                target=input_win32.Win32InputDriver().release_all_inputs,
                name="ima-release-inputs",
                daemon=True,
            ).start()
        if hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if hasattr(self.hud, "show_work_step"):
            self.hud.show_work_step(
                "Paused — you took control",
                done=True,
                anchor_center=self.orb.center_point(),
            )
            self._schedule_work_pill_hide(2500)
        self._set_idle_or_offline()

    def _on_kill_from_thread(self) -> None:
        """Called from KillSwitch's background Win32 thread; immediate stop + Qt marshal."""
        # Immediate thread-safe aborts (<50 ms budget)
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self.tts.stop()
        self.executor.kill_active()
        self._tts_speaking_signal.emit(False)
        self._kill_signal.emit()

    def trigger_kill_switch(self) -> None:
        """Trigger the F12 KillSwitch programmatically (UI button / tests)."""
        self.kill_switch.trigger()

    def _on_kill_qt(self) -> None:
        """Complete kill-switch cancellation on the Qt/asyncio thread."""
        self._wink_timer.stop()
        self._work_pill_hide_timer.stop()
        self._live_mic_active = False
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(False)
        if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
            self._live_mic_wait_task.cancel()
        self._live_mic_wait_task = None
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self._reset_audio_level()
        self._stop_tts()
        self._stop_steer_listener()
        self._set_takeover_armed(False)
        self._acting_lock.release()
        self.executor.kill_active()
        if self._has_real_pointer:
            threading.Thread(
                target=input_win32.Win32InputDriver().release_all_inputs,
                name="ima-kill-release-inputs",
                daemon=True,
            ).start()

        if self.gateway_client is not None:
            self.gateway_client.abort()

        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        self._active_turn_task = None

        if self._tts_task is not None and not self._tts_task.done():
            self._tts_task.cancel()
        self._tts_task = None

        self._cancel_safety_waiter()
        self._pending_proposal = None
        self.safety_sheet.clear_proposal()
        self.guide_overlay.clear()
        if hasattr(self, "aura_overlay") and self.aura_overlay is not None:
            self.aura_overlay.set_mode("off")
            self.aura_overlay.hide()
        self.hud.hide_animated()
        self._set_idle_or_offline()

    def _set_idle_or_offline(self) -> None:
        if self.orb.gpu_connected and self.gateway_client is not None:
            self.orb.set_state(ImaState.IDLE)
        else:
            self.orb.set_state(ImaState.OFFLINE)

    def _on_orb_clicked(self) -> None:
        # Barge-in if IMA is currently speaking
        if self.tts.is_speaking:
            self._stop_tts()
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        if self.hud.is_chat_mode():
            self.hud.hide_animated()
            return
        self.open_chat_hud()

    def open_chat_hud(self) -> None:
        """Open the HUD straight into text chat beside the mascot."""
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        if self.orb.state == ImaState.LISTENING:
            self._record_cancel_event.set()
            if self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            self._reset_audio_level()
            self.orb.set_state(ImaState.IDLE)
        self.hud.open_chat(anchor_center=self.orb.center_point())

    def _on_orb_double_clicked(self) -> None:
        if self.tts.is_speaking:
            self._stop_tts()
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        self._on_wake_qt("orb")

    def set_assistant_mode(
        self,
        mode: AssistantMode | str,
        *,
        persist: bool = True,
        show_feedback: bool = True,
    ) -> None:
        """Switch between Buddy (chat & guide) and Work (silent autonomous doer) modes."""
        resolved = _parse_assistant_mode(mode)
        self.assistant_mode = resolved
        self.settings.assistant_mode = resolved.value
        if resolved == AssistantMode.WORK and hasattr(self.executor, "prewarm_shell_async"):
            self.executor.prewarm_shell_async()
        if hasattr(self.hud, "set_assistant_mode"):
            self.hud.set_assistant_mode(resolved.value)
        if hasattr(self.tray, "set_assistant_mode"):
            self.tray.set_assistant_mode(resolved.value)
        if persist:
            try:
                save_settings(self.settings, self._settings_path)
            except Exception as exc:
                log.warning("Failed to persist assistant_mode=%s: %s", resolved.value, exc)
        log.info("Assistant mode set to %s", resolved.value)
        if show_feedback and hasattr(self.hud, "show_work_step"):
            msg = (
                "Work mode — I'll act quietly"
                if resolved == AssistantMode.WORK
                else "Buddy mode — chat & guide"
            )
            self.hud.show_work_step(msg, done=True, anchor_center=self.orb.center_point())
            if not self._live_mic_active:
                self._schedule_work_pill_hide(2000)

    def _sync_policy_from_settings(self) -> None:
        if hasattr(self.policy, "_security_tier"):
            self.policy._security_tier = normalize_security_tier(
                getattr(self.settings, "security_tier", "balanced")
            )
        if hasattr(self.policy, "_auto_approve_copy"):
            self.policy._auto_approve_copy = bool(self.settings.auto_approve_copy)
        if hasattr(self.policy, "_auto_approve_allowlisted_apps"):
            self.policy._auto_approve_allowlisted_apps = bool(
                self.settings.auto_approve_allowlisted_apps
            )
        if hasattr(self.policy, "_agent_tier1_auto"):
            self.policy._agent_tier1_auto = bool(self.settings.agent_tier1_auto)

    def set_security_tier(
        self,
        tier: str,
        *,
        persist: bool = True,
        show_feedback: bool = True,
    ) -> None:
        """Switch Security Tier preset ('strict', 'balanced', 'turbo') live."""
        normalized = apply_security_tier_to_settings(self.settings, tier)
        self._sync_policy_from_settings()
        if hasattr(self.tray, "set_security_tier"):
            self.tray.set_security_tier(normalized)
        settings_dlg = getattr(self.tray, "settings_dialog", None)
        if settings_dlg is not None and hasattr(settings_dlg, "sync_from_settings"):
            settings_dlg.sync_from_settings()
        if persist:
            try:
                save_settings(self.settings, self._settings_path)
            except Exception as exc:
                log.warning("Failed to persist security_tier=%s: %s", normalized, exc)
        log.info("Security tier set to %s", normalized)
        if show_feedback and hasattr(self.hud, "show_work_step"):
            labels = {
                "strict": "Security: Strict — confirming every action",
                "balanced": "Security: Balanced — Tier-1 auto",
                "turbo": "Security: Turbo — auto type & edit",
            }
            self.hud.show_work_step(
                labels[normalized],
                done=True,
                anchor_center=self.orb.center_point(),
            )
            if not self._live_mic_active:
                self._schedule_work_pill_hide(2000)

    def set_live_mic(self, active: bool, *, start_turn: bool = False) -> None:
        """Enable or disable continuous hands-free listening mode."""
        want = bool(active)
        self._live_mic_active = want
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(want)
        if not want:
            if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
                self._live_mic_wait_task.cancel()
            self._live_mic_wait_task = None
            current_task = asyncio.current_task() if self._active_turn_task is not None else None
            if self.orb.state == ImaState.LISTENING or (
                self._active_turn_task is not None
                and not self._active_turn_task.done()
                and self._active_turn_task is not current_task
            ):
                self._record_cancel_event.set()
                if (
                    self._active_turn_task is not None
                    and not self._active_turn_task.done()
                    and self._active_turn_task is not current_task
                ):
                    self._active_turn_task.cancel()
                    self._active_turn_task = None
                self._reset_audio_level()
                self._set_idle_or_offline()
            if hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step(
                    "Done",
                    done=True,
                    anchor_center=self.orb.center_point(),
                )
                self._schedule_work_pill_hide(1600)
            return

        if start_turn and (self._active_turn_task is None or self._active_turn_task.done()):
            if self.gateway_client is not None and self.orb.gpu_connected:
                self._active_turn_task = self._schedule_coro(
                    self.handle_voice_turn(source="live_mic")
                )

    def _disable_live_mic_quietly(self) -> None:
        """Stop continuous live mic without showing the 'Done' notification."""
        self._live_mic_active = False
        if hasattr(self.hud, "set_live_mic_active"):
            self.hud.set_live_mic_active(False)
        if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
            self._live_mic_wait_task.cancel()
        self._live_mic_wait_task = None

    def _on_hud_steer_mic_toggled(self) -> None:
        """Toggle SteerListener mute (or trigger voice steer hold) without cancelling an active Work turn."""
        if self._steer_listener is not None and hasattr(self._steer_listener, "set_muted"):
            cur_muted = bool(getattr(self._steer_listener, "is_muted", self._steer_user_muted))
            want_muted = not cur_muted
            self._steer_user_muted = want_muted
            try:
                self._steer_listener.set_muted(want_muted or bool(self.tts.is_speaking))
            except Exception as exc:
                log.debug("SteerListener mute toggle skipped: %s", exc)
            set_steer = getattr(self.hud, "set_steer_listening", None)
            if callable(set_steer):
                try:
                    set_steer(True, "", False, muted=want_muted)
                except TypeError:
                    set_steer(True, "", False)
            return
        if self._is_active_work_or_tool_loop():
            self.on_steer_voice_hold()
            self._schedule_coro(self._capture_steering_voice_for_active_turn(source="hud_mic"))

    def _on_hud_live_mic_toggled(self) -> None:
        if not self._live_mic_active and (self._is_active_work_or_tool_loop() or self._steer_listener is not None):
            self._on_hud_steer_mic_toggled()
            return
        self.set_live_mic(False)

    def _schedule_live_mic_continue(self, completed_seq: int, *, delay_s: float = 0.20) -> None:
        if not self._live_mic_active or self._stopped:
            return
        if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
            self._live_mic_wait_task.cancel()
        self._live_mic_wait_task = self._schedule_coro(
            self._await_and_relisten(completed_seq, delay_s=delay_s)
        )

    async def _await_and_relisten(self, completed_seq: int, *, delay_s: float = 0.20) -> None:
        try:
            tts_task = self._tts_task
            if tts_task is not None and not tts_task.done():
                try:
                    await asyncio.shield(tts_task)
                except (asyncio.CancelledError, Exception):
                    pass
            while self.tts.is_speaking:
                if not self._live_mic_active or self._stopped or completed_seq != self._turn_seq:
                    return
                await asyncio.sleep(0.05)
            await asyncio.sleep(max(0.05, float(delay_s)))
            if not self._live_mic_active or self._stopped or completed_seq != self._turn_seq:
                return
            if self._pending_proposal is not None:
                return
            if self.gateway_client is None or not self.orb.gpu_connected:
                self._disable_live_mic_quietly()
                return
            self._active_turn_task = self._schedule_coro(
                self.handle_voice_turn(source="live_mic")
            )
        except asyncio.CancelledError:
            return
        finally:
            if self._live_mic_wait_task is asyncio.current_task():
                self._live_mic_wait_task = None

    def _on_hud_voice_requested(self) -> None:
        if self.tts.is_speaking:
            self._stop_tts()
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        if self._live_mic_active:
            self.set_live_mic(False)
            return
        self.set_live_mic(True)
        self._on_wake_qt("hud_mic")

    def _on_hud_chat_requested(self) -> None:
        self._record_cancel_event.set()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        if self.orb.state == ImaState.LISTENING:
            self._reset_audio_level()
            self.orb.set_state(ImaState.IDLE)
        self.open_chat_hud()

    def _on_wake_qt(self, source: str) -> None:
        # Hold active Work/tool loop and capture steering voice instead of wiping context
        if self._is_active_work_or_tool_loop() and bool(getattr(self.settings, "live_steering_enabled", True)):
            self._work_pill_hide_timer.stop()
            self._stop_tts()
            self.on_steer_voice_hold()
            self._schedule_coro(self._capture_steering_voice_for_active_turn(source=source))
            return
        # Instant barge-in on wake word / Alt+Space / orb click
        self._work_pill_hide_timer.stop()
        self._maybe_prewarm_client()
        if (
            bool(getattr(self.settings, "continuous_listening", True))
            and self.gateway_client is not None
            and self.orb.gpu_connected
            and not self._live_mic_active
        ):
            self._live_mic_active = True
            if hasattr(self.hud, "set_live_mic_active"):
                self.hud.set_live_mic_active(True)
        if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
            self._live_mic_wait_task.cancel()
        self._live_mic_wait_task = None
        self._stop_tts()
        prev_task = self._active_turn_task
        if prev_task is not None and not prev_task.done():
            self._record_cancel_event.set()
            prev_task.cancel()
        self._active_turn_task = self._schedule_coro(
            self.handle_voice_turn(source=source, wait_for_prev=prev_task)
        )

    async def _run_hud_prompt_turn(self, prompt: str) -> Any:
        my_seq = self._turn_seq
        reply = await self.submit_prompt(prompt, capture_screen=True)
        if self.orb.state == ImaState.BLOCKED and self._live_mic_active:
            self._disable_live_mic_quietly()
        elif (
            self._live_mic_active
            and not self._turn_cancel_event.is_set()
            and not self._stopped
            and my_seq == self._turn_seq
            and self._pending_proposal is None
            and self.gateway_client is not None
        ):
            self._schedule_live_mic_continue(my_seq, delay_s=0.20 if reply is not None else 0.35)
        return reply

    def _on_hud_prompt_submitted(self, prompt: str) -> None:
        clean = (prompt or "").strip()
        if not clean:
            return
        if self._is_active_work_or_tool_loop() and self.steer_active_turn(clean):
            return
        self._work_pill_hide_timer.stop()
        self._stop_tts()
        prev_task = self._active_turn_task
        if prev_task is not None and not prev_task.done():
            self._record_cancel_event.set()
            self._turn_cancel_event.set()
            prev_task.cancel()
        self._active_turn_task = self._schedule_coro(
            self._run_hud_prompt_turn(clean)
        )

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

    def _handle_turn_error(self, message: str) -> None:
        """Surface an HTTP 500/4xx turn error in HUD without falsely marking the tunnel offline."""
        self._set_idle_or_offline()
        self.orb.set_expression(MascotExpression.CONFUSED)
        reply = AssistantReply(text=message, spoken_text="")
        self._last_reply = reply
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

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

    def _ensure_non_guide_capture_excluded(self) -> None:
        """Permanently apply WDA_EXCLUDEFROMCAPTURE to the 6 non-guide Qt windows (GuideOverlay stays toggleable)."""
        for win in (
            self.orb,
            self.hud,
            self.safety_sheet,
            self.history_drawer,
            self.tray.settings_dialog,
            getattr(self, "aura_overlay", None),
        ):
            if win is not None and win.isVisible():
                hwnd = int(win.winId())
                if hwnd and hwnd not in self._capture_excluded_hwnds:
                    if exclude_window_from_capture(hwnd, True):
                        self._capture_excluded_hwnds.add(hwnd)

    async def _capture_screen_safe(
        self,
        *,
        turn_clock: TurnClock | None = None,
        extract_ui: bool = True,
        check_change_gate: bool = True,
        max_edge: int | None = None,
        save: bool = True,
    ) -> tuple[CaptureResult | None, bool]:
        """Capture foreground window after privacy check. Returns (capture, blocked)."""
        self._ensure_non_guide_capture_excluded()
        hidden_hwnds: list[int] = []
        if self.guide_overlay is not None and self.guide_overlay.isVisible():
            g_hwnd = int(self.guide_overlay.winId())
            if g_hwnd:
                exclude_window_from_capture(g_hwnd, True)
                if not self.guide_overlay.exclude_from_capture_enabled:
                    hidden_hwnds.append(g_hwnd)
        if turn_clock is not None:
            turn_clock.mark_capture_start()
        try:
            effective_max_edge = (
                max_edge
                if max_edge is not None
                else (
                    max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE)
                    if self.assistant_mode == AssistantMode.WORK
                    else None
                )
            )
            cap_kwargs: dict[str, Any] = {}
            if _accepts_kwarg(self.capturer.capture_foreground, "extract_ui"):
                cap_kwargs["extract_ui"] = extract_ui
            if effective_max_edge is not None and _accepts_kwarg(self.capturer.capture_foreground, "max_edge"):
                cap_kwargs["max_edge"] = effective_max_edge
            capture = await asyncio.to_thread(
                self.capturer.capture_foreground,
                save,
                **cap_kwargs,
            )
        except PrivacyBlockedError as exc:
            if turn_clock is not None:
                turn_clock.mark_capture_done()
            self._handle_privacy_block(exc)
            return None, True
        except CaptureError as exc:
            if turn_clock is not None:
                turn_clock.mark_capture_done()
            log.warning("Screen capture skipped: %s", exc)
            return None, False
        finally:
            for hwnd in hidden_hwnds:
                exclude_window_from_capture(hwnd, False)

        if turn_clock is not None:
            turn_clock.mark_capture_done()

        if check_change_gate:
            try:
                gate_input = (
                    capture.native_image
                    if getattr(capture, "native_image", None) is not None
                    else capture.image_bytes
                )
                changed, mad = self.change_gate.check(gate_input)
                if turn_clock is not None:
                    turn_clock.screen_changed = changed
                    turn_clock.extra["screen_mad"] = mad
            except Exception as exc:
                log.debug("ChangeGate check skipped: %s", exc)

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

    def _record_telemetry(self, clock: TurnClock) -> None:
        if not self.telemetry.enabled:
            return
        try:
            self.telemetry.record(clock)
        except Exception as exc:
            log.debug("Telemetry logging skipped: %s", exc)

    def _open_tts_stream(self, on_first_audio: Any = None) -> SpeechStream:
        if on_first_audio is not None and _accepts_kwarg(self.tts.open_stream, "on_first_audio"):
            return self.tts.open_stream(on_first_audio=on_first_audio)
        return self.tts.open_stream()

    def _speak_tts(self, text: str, on_first_audio: Any = None) -> Any:
        if on_first_audio is not None and _accepts_kwarg(self.tts.speak, "on_first_audio"):
            return self.tts.speak(text, on_first_audio=on_first_audio)
        return self.tts.speak(text)


def main(argv: list[str] | None = None) -> int:
    """Launch the IMA desktop companion with PySide6 + qasync."""
    import qasync

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    settings = load_settings()
    settings.ensure_data_dirs()
    configure_file_logging(
        settings.data_dir / "logs",
        extra_secrets=_collect_runtime_secrets(settings),
    )

    instance_lock = SingleInstanceLock(settings.data_dir / "ima.lock")
    try:
        acquired = instance_lock.acquire()
    except LockUnavailableError as exc:
        log.warning("Single-instance lock unavailable (%s); continuing startup.", exc)
        acquired = True
    if not acquired:
        log.warning("Another IMA instance is already running (%s); exiting.", instance_lock.path)
        return 0

    try:
        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv if argv is None else argv)
        app.setQuitOnLastWindowClosed(False)

        loop = qasync.QEventLoop(app)
        asyncio.set_event_loop(loop)

        controller = ImaController(settings=settings)
        app.aboutToQuit.connect(controller.stop)
        loop.call_soon(controller.start)

        with loop:
            try:
                return int(loop.run_forever() or 0)
            finally:
                try:
                    loop.run_until_complete(controller.aclose())
                except Exception:
                    controller.stop()
    finally:
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
