"""IMA v1 Desktop Companion — Async PySide6 + qasync orchestrator and entrypoint."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import ntpath
import os
import re
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.instant import InstantCommandMatcher, InstantMatch
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, play_wake_chime
from ima.audio.speech_filter import IncrementalSpeechChunker, filter_for_speech
from ima.audio.tts import LocalTTS, SpeechStream
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import (
    GatewayClient,
    GatewayConfigError,
    GatewayError,
    GatewayUnavailableError,
)
from ima.client.gemini_client import GeminiClient
from ima.client.opencode_client import OpenCodeClient
from ima.client.session_monitor import SessionMonitor
from ima.config import (
    OPENAI_COMPATIBLE_HOSTS,
    ImaSettings,
    default_settings_path,
    load_settings,
    save_settings,
    set_windows_autostart,
)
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
from ima.security.egress import EgressError, EgressPolicy
from ima.security.instance_lock import LockUnavailableError, SingleInstanceLock
from ima.security.logging_setup import configure_file_logging, update_log_redaction_secrets
from ima.security.redact import redact_secrets
from ima.telemetry.clock import TelemetryLogger, TurnClock
from ima.ui.guide_grammar import (
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    INSPECT_REGION_TOOL_SCHEMA,
    AnnotationKind,
    parse_annotations,
    rect_from_window_bounds,
    resolve_element_annotations,
)
from ima.ui.guide_overlay import GuideOverlay
from ima.ui.history_drawer import HistoryDrawer
from ima.ui.hud_window import HudWindow
from ima.ui.orb_window import OrbWindow
from ima.ui.safety_sheet import SafetySheet
from ima.ui.tray_settings import (
    TrayController,
    format_sync_path_diagnostic,
    is_linux_drive_sync_path,
)
from ima.vision.capture import CaptureError, ScreenCapturer, exclude_window_from_capture
from ima.vision.change_gate import ChangeGate
from ima.vision.grounding_refine import apply_zoom_relative_payload, refine_annotation_payload
from ima.vision.privacy_guard import PrivacyBlockedError, PrivacyGuard

log = logging.getLogger(__name__)

DEFAULT_STT_PROMPT = "IMA, Hey IMA."
MAX_TOOL_ROUNDS = 4

# OpenAI-compatible tool definitions exposed to the VLM.
# Every proposed tool call is validated deterministically by ActionPolicy and gated by SafetySheet.
IMA_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": ActionType.READ_FILE.value,
            "description": "Read a text file on the user's PC so you can inspect its contents and answer questions accurately.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Full path to the file to read."},
                    "line_range": {
                        "type": "string",
                        "description": "Optional 1-based line range like '1:120' for large files.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.LIST_DIRECTORY.value,
            "description": "List files and folders inside a directory path on the user's PC.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Full directory path to list."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.SEARCH_FILES.value,
            "description": "Search for filenames matching a pattern or substring inside a folder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "root_dir": {"type": "string", "description": "Directory path to search in."},
                    "pattern": {"type": "string", "description": "Filename glob or substring, e.g. '*.c' or 'main'."},
                },
                "required": ["root_dir", "pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.WRITE_FILE.value,
            "description": "Propose creating or overwriting a text file inside an allowed project root (requires user approval).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Full file path to write."},
                    "content": {"type": "string", "description": "Complete UTF-8 file contents to write."},
                    "label": {"type": "string", "description": "Short button label, e.g. 'Write main.c'."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.OPEN_APP.value,
            "description": "Propose launching an application (e.g. notepad, calc, code, explorer) or opening a local file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "App name or path to launch."},
                    "label": {"type": "string", "description": "Short button label, e.g. 'Open Notepad'."},
                },
                "required": ["app"],
            },
        },
    },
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
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    INSPECT_REGION_TOOL_SCHEMA,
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

    if action_type == ActionType.READ_FILE:
        payload = str(args.get("path") or args.get("payload") or "")
        raw_range = args.get("line_range")
        working_dir = str(raw_range) if raw_range is not None else None
        default_label = f"Read {ntpath.basename(payload) or 'file'}"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.LIST_DIRECTORY:
        payload = str(args.get("path") or args.get("payload") or "")
        clean_dir = ntpath.basename(payload.rstrip("/\\"))
        default_label = f"List {clean_dir or payload or 'folder'}"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.SEARCH_FILES:
        payload = str(args.get("pattern") or args.get("payload") or "*")
        raw_root = args.get("root_dir") or args.get("working_dir") or args.get("path")
        working_dir = str(raw_root) if raw_root is not None else None
        default_label = f"Search {payload}"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.WRITE_FILE:
        payload = str(args.get("content") or args.get("payload") or "")
        raw_path = args.get("path") or args.get("working_dir")
        working_dir = str(raw_path) if raw_path is not None else None
        default_label = f"Write {ntpath.basename(working_dir or '') or 'file'}"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.OPEN_APP:
        payload = str(args.get("app") or args.get("payload") or "")
        default_label = f"Open {payload or 'app'}"
        nominal_tier = PermissionTier.LOW_IMPACT
    elif action_type == ActionType.PASTE_TO_ACTIVE_WINDOW:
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
    elif action_type == ActionType.ANNOTATE_SCREEN:
        if "annotations" in args or "type" in args or "kind" in args:
            payload = json.dumps(args, ensure_ascii=False)
        else:
            payload = str(args.get("payload") or "")
        default_label = "Annotate screen"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.INSPECT_REGION:
        payload = json.dumps(args, ensure_ascii=False)
        default_label = "Inspect screen region"
        nominal_tier = PermissionTier.READ_ONLY
    else:  # COPY_TO_CLIPBOARD
        payload = str(args.get("payload") or args.get("text") or "")
        default_label = "Copy to clipboard"
        nominal_tier = PermissionTier.LOW_IMPACT

    label = str(args.get("label") or "").strip() or default_label
    proposal_id = str(tool_event.get("id") or "").strip() or uuid.uuid4().hex
    req_approval = action_type not in (
        ActionType.READ_FILE,
        ActionType.LIST_DIRECTORY,
        ActionType.SEARCH_FILES,
        ActionType.ANNOTATE_SCREEN,
        ActionType.INSPECT_REGION,
    )

    return ActionProposal(
        id=proposal_id,
        action_type=action_type,
        tier=nominal_tier,
        payload=payload,
        label=label,
        target_window=(
            target_window
            if action_type in (ActionType.PASTE_TO_ACTIVE_WINDOW, ActionType.ANNOTATE_SCREEN, ActionType.INSPECT_REGION)
            else None
        ),
        working_dir=working_dir,
        requires_approval=req_approval,
    )


_SCREEN_OR_ACTION_CUES = (
    "screen",
    "see",
    "look",
    "looking",
    "showing",
    "window",
    "tab",
    "this",
    "here",
    "that",
    "file",
    "folder",
    "directory",
    "code",
    "error",
    "bug",
    "fix",
    "read",
    "write",
    "edit",
    "open",
    "paste",
    "run",
    "check",
    "inspect",
    "explain",
    "circuit",
    "schematic",
    "page",
    "video",
    "app",
    "browser",
    "project",
    "rust",
    "python",
    "ltspice",
    "kicad",
    "resistor",
    "capacitor",
    "voltage",
    "current",
    "bump",
    "lm2596",
)
_CASUAL_CHAT_EXACT = frozenset(
    {
        "hi",
        "hey",
        "hello",
        "yo",
        "sup",
        "hey ima",
        "hi ima",
        "ok",
        "okay",
        "thanks",
        "thank you",
        "nevermind",
        "never mind",
        "cool",
        "nice",
        "good morning",
        "good afternoon",
        "good evening",
        "good night",
    }
)
_CASUAL_CHAT_RE = re.compile(
    r"^(?:"
    r"(?:hey|hi|hello|yo)\b.*|"
    r"(?:how are you|how's it going|what's up|who are you|what are you|what is your job).*|"
    r"(?:tell me a joke|tell a joke|say something funny).*|"
    r"(?:on a scale|rate yourself).*|"
    r"(?:thanks|thank you|nevermind|never mind|bye|goodbye).*"
    r")$",
    re.IGNORECASE,
)


def _should_attach_screen(prompt: str) -> bool:
    """Skip sending desktop screenshots on pure greetings/banter so Qwen stops narrating the IDE."""
    clean = re.sub(r"[?!.,'\"]+", "", (prompt or "").strip().lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return True
    tokens = set(clean.split())
    if any(cue in tokens for cue in _SCREEN_OR_ACTION_CUES) or re.search(r"\b[rcl]\d+\b", clean):
        return True
    if clean in _CASUAL_CHAT_EXACT or _CASUAL_CHAT_RE.match((prompt or "").strip()):
        return False
    return True


_EXPLICIT_SCREEN_LOOK_RE = re.compile(
    r"\b(?:"
    r"look(?:ing)?|"
    r"re-?check|"
    r"check\s+(?:the\s+|my\s+|this\s+)?screen|"
    r"read\s+(?:the\s+|my\s+|this\s+)?screen|"
    r"see\s+(?:the\s+|my\s+|this\s+)?screen|"
    r"what(?:'s|s|\s+is)\s+on\s+(?:the\s+|my\s+)?screen|"
    r"screenshot|"
    r"capture"
    r")\b",
    re.IGNORECASE,
)
_BARE_COLAB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def _explicit_screen_look_request(prompt: str) -> bool:
    """Return True when the user explicitly asks IMA to look at, re-check, or read the screen."""
    return bool(_EXPLICIT_SCREEN_LOOK_RE.search(prompt or ""))


def _collect_runtime_secrets(settings: ImaSettings) -> list[str]:
    """Gather configured tokens and API keys for log/telemetry redaction."""
    secrets_list: list[str] = []
    for candidate in (
        settings.gateway_token,
        settings.resolve_gateway_token(),
        settings.fallback_gateway_token,
        settings.resolve_gemini_api_key(),
    ):
        clean = (candidate or "").strip()
        if clean and clean not in secrets_list:
            secrets_list.append(clean)
    return secrets_list


def _drive_sync_candidate_roots() -> list[Path]:
    """Return candidate local Google Drive roots on Windows for translating Colab /content/drive paths."""
    user_profile = os.environ.get("USERPROFILE", "").strip()
    home = Path(user_profile) if user_profile else Path.home()
    return [
        Path(r"G:\My Drive"),
        Path(r"H:\My Drive"),
        Path(r"D:\My Drive"),
        home / "Google Drive",
        home / "Google Drive" / "My Drive",
        home / "My Drive",
    ]


def _resolve_sync_file_path(raw_path: str) -> Path | None:
    """Resolve ``gateway_sync_file``, translating Linux Colab Drive paths to mounted Windows Drive paths."""
    clean = (raw_path or "").strip()
    if not clean:
        return None
    normalized = clean.replace("\\", "/")
    lower = normalized.lower()
    subpath: str | None = None
    for prefix in ("/content/drive/mydrive/", "/content/drive/my drive/"):
        if lower.startswith(prefix):
            subpath = normalized[len(prefix) :].lstrip("/")
            break
    if subpath is None:
        return Path(clean)

    parts = [p for p in PurePosixPath(subpath).parts if p not in ("", ".")]
    for root in _drive_sync_candidate_roots():
        candidate = root.joinpath(*parts) if parts else root
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _resolve_colab_notebook_url(raw_url: str, *, gateway_token: str = "") -> tuple[str, bool]:
    """Normalize a Colab notebook URL or bare Drive file ID. Returns ``(url, rejected_invalid)``."""
    raw = (raw_url or "").strip()
    if not raw:
        return ("https://colab.research.google.com/", False)
    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return (raw, False)
    if (
        "://" not in raw
        and raw != (gateway_token or "").strip()
        and _BARE_COLAB_ID_RE.fullmatch(raw)
        and (any(ch.isdigit() for ch in raw) or any(ch.isupper() for ch in raw))
    ):
        return (f"https://colab.research.google.com/drive/{raw}", False)
    return ("https://colab.research.google.com/", True)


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
        gateway_client: GatewayClient | GeminiClient | None = None,
        session_monitor: SessionMonitor | None = None,
        wake_word: WakeWordListener | None = None,
        recorder: AudioRecorder | None = None,
        tts: LocalTTS | None = None,
        orb: OrbWindow | None = None,
        hud: HudWindow | None = None,
        safety_sheet: SafetySheet | None = None,
        history_drawer: HistoryDrawer | None = None,
        tray: TrayController | None = None,
        guide_overlay: GuideOverlay | None = None,
        instant_matcher: InstantCommandMatcher | None = None,
        telemetry: TelemetryLogger | None = None,
        change_gate: ChangeGate | None = None,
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
        self.change_gate = change_gate or ChangeGate()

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
        self.policy = policy or ActionPolicy(self.settings, privacy_guard=self.privacy_guard)
        self.executor = executor or ActionExecutor(self.policy, self.audit)
        default_root = (
            self.settings.allowed_project_roots[0]
            if self.settings.allowed_project_roots
            else self.settings.project_root
        )
        self.instant_matcher = instant_matcher or InstantCommandMatcher(default_root=default_root)

        # Gateway & Session Monitor
        self._last_backend_error: str = ""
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
        self.recorder = recorder or AudioRecorder(
            device=self.settings.mic_device or None,
            noise_escape_enabled=self.settings.vad_noise_escape_enabled,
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
        self.wake_word = wake_word or WakeWordListener(
            self._on_wake_from_thread,
            self.settings,
            threshold=self.settings.wake_word_threshold,
        )

        # Kill Switch (F12)
        self.kill_switch = kill_switch or KillSwitch(
            self._on_kill_from_thread,
            audit=self.audit,
            session_id=self.session_id,
        )

        # Apple Liquid Glass UI & Guide Mode Overlay
        theme = self.settings.glass_theme
        self.orb = orb or OrbWindow(settings=self.settings)
        self.hud = hud or HudWindow(theme=theme)
        self.safety_sheet = safety_sheet or SafetySheet(theme=theme)
        self.history_drawer = history_drawer or HistoryDrawer(theme=theme)
        self.tray = tray or TrayController(settings=self.settings)
        self.guide_overlay = guide_overlay or GuideOverlay(exclude_from_capture=False)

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
        self._tts_task: asyncio.Task[Any] | None = None
        self._pending_proposal: ActionProposal | None = None
        self._last_capture: CaptureResult | None = None
        self._last_inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None = None
        self._last_user_message_id: str | None = None
        self._last_reply: AssistantReply | None = None
        self._last_visual_note_id: str | None = None
        self._sync_file_mtime_ns: int | None = None
        self._last_sync_path: str = (self.settings.gateway_sync_file or "").strip()
        self._was_connected: bool = False
        self._background_tasks: set[asyncio.Task[Any]] = set()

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

        self._connect_signals()

    # ------------------------------------------------------------------ wiring

    def _connect_signals(self) -> None:
        self._wake_signal.connect(self._on_wake_qt)
        self._kill_signal.connect(self._on_kill_qt)

        self.orb.clicked.connect(self._on_orb_clicked)
        self.orb.double_clicked.connect(self._on_orb_double_clicked)
        self.orb.history_requested.connect(self.open_history_drawer)

        self.hud.mute_toggled.connect(self.set_muted)
        self.hud.pin_toggled.connect(self._on_hud_pin_toggled)
        self.hud.copy_clicked.connect(self._on_hud_copy_clicked)
        self.hud.action_requested.connect(self.handle_action_request)
        self.hud.prompt_submitted.connect(self._on_hud_prompt_submitted)
        self.hud.voice_requested.connect(self._on_hud_voice_requested)
        self.hud.chat_requested.connect(self._on_hud_chat_requested)
        self.hud.closed.connect(self._on_hud_closed)

        self.safety_sheet.approved.connect(self._on_safety_approved)
        self.safety_sheet.cancelled.connect(self._on_safety_cancelled)
        self.safety_sheet.privacy_toggled.connect(self.set_privacy_shield)
        self.safety_sheet.kill_requested.connect(self.trigger_kill_switch)

        self.history_drawer.search_requested.connect(self._on_history_search)
        self.history_drawer.pin_toggled.connect(self._on_drawer_pin_toggled)
        self.history_drawer.item_selected.connect(self._on_history_item_selected)

        self.tray.theme_changed.connect(self.set_theme)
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

    def _build_egress_policy(self) -> EgressPolicy:
        return EgressPolicy.from_settings(
            self.settings,
            local_only=self.settings.local_only_privacy,
        )

    def _backend_signature(self) -> tuple[Any, ...]:
        return (
            self.settings.effective_backend_mode(),
            (self.settings.gateway_url or "").strip().rstrip("/"),
            self.settings.resolve_gateway_token(),
            (self.settings.fallback_gateway_url or "").strip().rstrip("/"),
            (self.settings.fallback_gateway_token or "").strip(),
            (self.settings.vlm_model or "").strip(),
            (self.settings.opencode_model or "").strip(),
            self.settings.resolve_gemini_api_key(),
            (self.settings.gemini_model or "").strip(),
            (self.settings.gemini_stt_model or "").strip(),
            (self.settings.openai_stt_model or "").strip(),
            bool(self.settings.local_only_privacy),
        )

    async def _transcribe_voice(self, wav_bytes: bytes) -> str:
        """Transcribe audio via the active client, falling back to Gemini STT if unsupported."""
        assert self.gateway_client is not None
        try:
            return await self.gateway_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
        except GatewayUnavailableError as exc:
            can_fallback_stt = (
                exc.kind == "http_error"
                and exc.status_code in (400, 404, 405, 501)
                and not isinstance(self.gateway_client, GeminiClient)
                and not self.settings.local_only_privacy
            )
            fallback_key = self.settings.resolve_gemini_api_key() if can_fallback_stt else ""
            if not fallback_key:
                raise
            log.info(
                "Active provider returned HTTP %s on /audio/transcriptions; falling back to Gemini STT",
                exc.status_code,
            )
            stt_client = GeminiClient(
                fallback_key,
                model=self.settings.gemini_model,
                stt_model=self.settings.gemini_stt_model,
                egress_policy=self._build_egress_policy(),
            )
            try:
                return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
            finally:
                await stt_client.close()

    def _try_build_fallback_client(self, policy: EgressPolicy) -> GatewayClient | None:
        fb_url = (self.settings.fallback_gateway_url or "").strip()
        fb_tok = (self.settings.fallback_gateway_token or "").strip()
        if not fb_url or not fb_tok:
            return None
        fb_host = (urlparse(fb_url).hostname or "").lower()
        fb_mode = "openai_compatible" if fb_host in OPENAI_COMPATIBLE_HOSTS else "colab"
        fb_settings = self.settings.model_copy(
            update={"gateway_url": fb_url, "gateway_token": fb_tok}
        )
        try:
            return GatewayClient(
                fb_settings,
                egress_policy=policy,
                api_mode=fb_mode,  # type: ignore[arg-type]
                stt_model=self.settings.openai_stt_model,
            )
        except (GatewayConfigError, EgressError) as exc:
            self._last_backend_error = redact_secrets(
                str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
            )
            log.warning("Fallback gateway configuration invalid or blocked: %s", self._last_backend_error)
            return None

    def _build_backend_client(self) -> GatewayClient | GeminiClient | OpenCodeClient | None:
        self._last_backend_error = ""
        policy = self._build_egress_policy()
        mode = self.settings.effective_backend_mode()

        if mode == "opencode_cli":
            try:
                return OpenCodeClient(
                    model=self.settings.opencode_model,
                    egress_policy=policy,
                )
            except (GatewayError, EgressError) as exc:
                self._last_backend_error = redact_secrets(
                    str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                )
                log.warning("OpenCode CLI configuration invalid or blocked: %s", self._last_backend_error)
                return self._try_build_fallback_client(policy)

        if mode == "gemini":
            key = self.settings.resolve_gemini_api_key()
            if key:
                try:
                    return GeminiClient(
                        key,
                        model=self.settings.gemini_model,
                        stt_model=self.settings.gemini_stt_model,
                        egress_policy=policy,
                    )
                except (GatewayError, EgressError) as exc:
                    self._last_backend_error = redact_secrets(
                        str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                    )
                    log.warning("Gemini client configuration invalid or blocked: %s", self._last_backend_error)
            else:
                self._last_backend_error = "Missing GEMINI_API_KEY"
            return self._try_build_fallback_client(policy)

        if (self.settings.gateway_url or "").strip() and self.settings.resolve_gateway_token():
            api_mode = "openai_compatible" if mode == "openai_compatible" else "colab"
            try:
                return GatewayClient(
                    self.settings,
                    egress_policy=policy,
                    api_mode=api_mode,  # type: ignore[arg-type]
                    stt_model=self.settings.openai_stt_model,
                )
            except (GatewayConfigError, EgressError) as exc:
                self._last_backend_error = redact_secrets(
                    str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                )
                log.warning("Gateway configuration invalid or blocked: %s", self._last_backend_error)
        else:
            self._last_backend_error = "Gateway not configured"
        return self._try_build_fallback_client(policy)

    def _try_build_gateway_client(self) -> GatewayClient | GeminiClient | OpenCodeClient | None:
        return self._build_backend_client()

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
        self._stopped = False
        self.orb.show()
        self.tray.show()
        self.wake_word.start()
        if hasattr(self.tts, "prewarm"):
            self.tts.prewarm()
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
        for t in (self._active_turn_task, self._tts_task, *list(self._background_tasks)):
            if t is not None and not t.done():
                t.cancel()
                tasks.append(t)
        self._active_turn_task = None
        self._tts_task = None
        return tasks

    def stop(self) -> None:
        """Stop background listeners, timers, active speech, and hide windows cleanly."""
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        self._uptime_timer.stop()
        self._sync_timer.stop()
        self._wink_timer.stop()
        self._record_cancel_event.set()
        self.tts.stop()
        close_tts = getattr(self.tts, "close", None)
        if callable(close_tts):
            close_tts()
        self.executor.kill_active()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self.session_monitor.stop()
        self._cancel_async_tasks()
        self.wake_word.stop()
        self.kill_switch.stop()
        self.safety_sheet.clear_proposal()
        self.guide_overlay.clear()
        self.hud.hide_animated()
        self.history_drawer.hide()
        self.tray.cleanup()
        self.orb.hide()
        self.store.close()

    async def aclose(self) -> None:
        """Async shutdown ensuring active tasks and httpx AsyncClient close cleanly."""
        self._record_cancel_event.set()
        self.tts.stop()
        self.executor.kill_active()
        if self.gateway_client is not None:
            self.gateway_client.abort()
        self.session_monitor.stop()
        pending = self._cancel_async_tasks()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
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
        self._wink_timer.stop()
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
        self.safety_sheet.clear_proposal()
        self.guide_overlay.clear()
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
            self.orb.set_state(ImaState.IDLE)
        self.hud.open_chat(anchor_center=self.orb.center_point())

    def _on_orb_double_clicked(self) -> None:
        if self.tts.is_speaking:
            self.tts.stop()
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        self._on_wake_qt("orb")

    def _on_hud_voice_requested(self) -> None:
        if self.tts.is_speaking:
            self.tts.stop()
        if self.gateway_client is None or not self.orb.gpu_connected:
            self.tray.open_settings_dialog()
            return
        self._on_wake_qt("hud_mic")

    def _on_hud_chat_requested(self) -> None:
        self._record_cancel_event.set()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        if self.orb.state == ImaState.LISTENING:
            self.orb.set_state(ImaState.IDLE)
        self.open_chat_hud()

    def _on_wake_qt(self, source: str) -> None:
        # Instant barge-in on wake word / Alt+Space / orb click
        self.tts.stop()
        prev_task = self._active_turn_task
        if prev_task is not None and not prev_task.done():
            self._record_cancel_event.set()
            prev_task.cancel()
        self._active_turn_task = self._schedule_coro(
            self.handle_voice_turn(source=source, wait_for_prev=prev_task)
        )

    def _on_hud_prompt_submitted(self, prompt: str) -> None:
        clean = (prompt or "").strip()
        if not clean:
            return
        self.tts.stop()
        prev_task = self._active_turn_task
        if prev_task is not None and not prev_task.done():
            self._record_cancel_event.set()
            prev_task.cancel()
        self._active_turn_task = self._schedule_coro(
            self.submit_prompt(clean, capture_screen=True)
        )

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

    async def _capture_screen_safe(
        self,
        *,
        turn_clock: TurnClock | None = None,
    ) -> tuple[CaptureResult | None, bool]:
        """Capture foreground window after privacy check. Returns (capture, blocked)."""
        hidden_hwnds: list[int] = []
        for win in (
            self.orb,
            self.hud,
            self.safety_sheet,
            self.history_drawer,
            self.tray.settings_dialog,
        ):
            if win is not None and win.isVisible():
                hwnd = int(win.winId())
                if hwnd:
                    exclude_window_from_capture(hwnd, True)
                    hidden_hwnds.append(hwnd)
        if self.guide_overlay is not None and self.guide_overlay.isVisible():
            g_hwnd = int(self.guide_overlay.winId())
            if g_hwnd:
                exclude_window_from_capture(g_hwnd, True)
                if not self.guide_overlay.exclude_from_capture_enabled:
                    hidden_hwnds.append(g_hwnd)
        if turn_clock is not None:
            turn_clock.mark_capture_start()
        try:
            capture = await asyncio.to_thread(self.capturer.capture_foreground, True)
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

        try:
            changed, mad = self.change_gate.check(capture.image_bytes)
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

    async def _refine_model_call(self, messages: list[dict[str, Any]]) -> str:
        """Issue one tool-less refinement request through the active backend client."""
        client = self.gateway_client
        if client is None:
            return ""
        kwargs: dict[str, Any] = {"tools": None}
        if isinstance(client, GeminiClient):
            kwargs.update({"temperature": 0.0, "max_tokens": 1024, "thinking_level": "low"})
        elif isinstance(client, (GatewayClient, OpenCodeClient)):
            kwargs.update({"temperature": 0.0, "max_tokens": 256})
        else:
            try:
                sig = inspect.signature(client.stream_chat)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "temperature" in sig.parameters:
                    kwargs["temperature"] = 0.0
                if has_var_kw or "max_tokens" in sig.parameters:
                    kwargs["max_tokens"] = 256
                if has_var_kw or "thinking_level" in sig.parameters:
                    kwargs["thinking_level"] = "low"
            except (TypeError, ValueError):
                pass
        chunks: list[str] = []
        async for ev in client.stream_chat(messages, **kwargs):
            ev_type = ev.get("type")
            if ev_type == "delta":
                chunks.append(str(ev.get("content") or ""))
            elif ev_type == "error":
                return ""
            elif ev_type == "done":
                break
        return "".join(chunks)

    async def _maybe_refine_annotate_payload(
        self,
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
    ) -> ActionProposal:
        """Run code-side native-crop refinement for box_2d/point_2d annotations when enabled."""
        if (
            not self.settings.guide_overlay_enabled
            or not self.settings.guide_refine_enabled
            or self.gateway_client is None
            or cap is None
        ):
            return prop
        native_img = getattr(cap, "native_image", None)
        if native_img is None:
            return prop
        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            return prop
        try:
            new_payload, outcomes = await refine_annotation_payload(
                prop.payload,
                native_img,
                self._refine_model_call,
                timeout=self.settings.guide_refine_timeout_s,
                context=context,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Grounding refine hook skipped: %s", exc)
            return prop
        if not outcomes:
            return prop
        log.debug("Refined %d annotation(s): %s", len(outcomes), outcomes)
        return prop.model_copy(update={"payload": new_payload})

    def _execute_annotate_screen(self, prop: ActionProposal, cap: CaptureResult | None) -> str:
        """Validate and render read-only Guide Mode annotations on the Qt overlay."""
        if not self.settings.guide_overlay_enabled:
            return "Guide Mode screen annotations are disabled in settings."

        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            if decision.tier == PermissionTier.HARD_BLOCKED:
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=prop.action_type.value,
                        decision="blocked_policy",
                        payload=prop.payload,
                        target_app=prop.target_window.process_name if prop.target_window else None,
                        target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                        result_status=decision.reason,
                    )
                )
            return f"Blocked by local safety policy: {decision.reason}"

        effective_payload = prop.payload
        if self._last_inspect_crop is not None:
            crop_rect, crop_img_size = self._last_inspect_crop
            effective_payload = apply_zoom_relative_payload(effective_payload, crop_rect, crop_img_size)
        else:
            effective_payload = apply_zoom_relative_payload(effective_payload, None, None)

        parsed = parse_annotations(effective_payload)
        if not parsed:
            return "Blocked by local safety policy: Empty or invalid annotation payload"

        target_rect: tuple[float, float, float, float] | None = None
        dpi_scale: float | None = None
        source_size: tuple[float, float] | None = None
        if cap is not None:
            if cap.window_rect is not None and cap.window_rect[2] > 0 and cap.window_rect[3] > 0:
                target_rect = (
                    float(cap.window_rect[0]),
                    float(cap.window_rect[1]),
                    float(cap.window_rect[2]),
                    float(cap.window_rect[3]),
                )
            elif cap.window is not None and cap.window.rect[2] > cap.window.rect[0] and cap.window.rect[3] > cap.window.rect[1]:
                r = rect_from_window_bounds(cap.window.rect)
                target_rect = (float(r[0]), float(r[1]), float(r[2]), float(r[3]))
            if cap.dpi_scale > 0:
                dpi_scale = float(cap.dpi_scale)
            if cap.width > 0 and cap.height > 0:
                source_size = (float(cap.width), float(cap.height))

        effective_dpi = dpi_scale if dpi_scale is not None else self.guide_overlay.resolve_dpi_scale(target_rect)
        resolved = resolve_element_annotations(
            parsed,
            getattr(cap, "ui_elements", None) if cap is not None else None,
            dpi_scale=effective_dpi,
        )
        if not resolved:
            return "No matching annotations or UI elements could be resolved on screen."

        if all(ann.kind == AnnotationKind.CLEAR for ann in resolved):
            self.guide_overlay.clear()
            result_msg = "Cleared screen annotations."
        elif all(ann.kind in (AnnotationKind.ERASE, AnnotationKind.CLEAR) for ann in resolved):
            remaining = self.guide_overlay.add_annotations(
                resolved,
                target_rect=target_rect,
                dpi_scale=dpi_scale,
                source_size=source_size,
            )
            result_msg = f"Updated screen annotations ({len(remaining)} active)."
        else:
            shown = self.guide_overlay.show_annotations(
                resolved,
                target_rect=target_rect,
                dpi_scale=dpi_scale,
                source_size=source_size,
            )
            result_msg = f"Displayed {len(shown)} screen annotation(s)."

        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=decision.tier,
                action_type=prop.action_type.value,
                decision="auto_read",
                payload=effective_payload,
                target_app=cap.window.process_name if cap is not None else None,
                target_hwnd=cap.window.hwnd if cap is not None else None,
                result_status="ok",
            )
        )
        return result_msg

    def _execute_inspect_region(
        self,
        prop: ActionProposal,
        cap: CaptureResult | None,
    ) -> tuple[str, tuple[str, list[int]] | None]:
        """Crop and 2x-upscale a native-resolution screen region for follow-up VLM inspection."""
        import base64
        import io
        from PIL import Image

        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.requires_approval:
            if decision.tier == PermissionTier.HARD_BLOCKED:
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=prop.action_type.value,
                        decision="blocked_policy",
                        payload=prop.payload,
                        target_app=prop.target_window.process_name if prop.target_window else None,
                        target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                        result_status=decision.reason,
                    )
                )
            return f"Blocked by local safety policy: {decision.reason}", None

        if cap is None:
            return "No captured screenshot available to inspect.", None

        try:
            args = json.loads(prop.payload or "{}")
        except ValueError:
            return "Invalid inspect_region arguments.", None
        raw_box = args.get("box_2d")
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            return "inspect_region requires box_2d=[ymin, xmin, ymax, xmax].", None
        try:
            y0, x0, y1, x1 = (float(raw_box[0]), float(raw_box[1]), float(raw_box[2]), float(raw_box[3]))
        except (TypeError, ValueError):
            return "Invalid box_2d coordinates.", None

        ymin, ymax = sorted((max(0.0, min(1000.0, y0)), max(0.0, min(1000.0, y1))))
        xmin, xmax = sorted((max(0.0, min(1000.0, x0)), max(0.0, min(1000.0, x1))))
        # Add 15% contextual padding around requested crop
        pad_y = max(20.0, (ymax - ymin) * 0.15)
        pad_x = max(20.0, (xmax - xmin) * 0.15)
        pymin = max(0, int(round(ymin - pad_y)))
        pxmin = max(0, int(round(xmin - pad_x)))
        pymax = min(1000, int(round(ymax + pad_y)))
        pxmax = min(1000, int(round(xmax + pad_x)))
        if pymax <= pymin or pxmax <= pxmin:
            return "Empty inspect_region bounds.", None

        img = getattr(cap, "native_image", None)
        if img is None:
            try:
                img = Image.open(io.BytesIO(cap.image_bytes)).convert("RGB")
            except Exception as exc:
                return f"Failed to decode capture image: {exc}", None

        w, h = img.size
        cx0 = max(0, min(w - 1, int(pxmin / 1000.0 * w)))
        cy0 = max(0, min(h - 1, int(pymin / 1000.0 * h)))
        cx1 = max(cx0 + 1, min(w, int(pxmax / 1000.0 * w)))
        cy1 = max(cy0 + 1, min(h, int(pymax / 1000.0 * h)))
        crop = img.crop((cx0, cy0, cx1, cy1))
        scale = 2.0
        longest = max(crop.size) * scale
        if longest > 1440:
            scale = 1440.0 / max(1, max(crop.size))
        if scale > 1.05:
            crop = crop.resize(
                (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
                Image.Resampling.LANCZOS,
            )

        buf = io.BytesIO()
        try:
            crop.save(buf, "WEBP", quality=88, method=1)
            mime = "image/webp"
        except Exception:
            buf = io.BytesIO()
            crop.save(buf, "PNG", optimize=False)
            mime = "image/png"
        uri = f"data:{mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
        box_norm = [pymin, pxmin, pymax, pxmax]
        self._last_inspect_crop = ((cx0, cy0, cx1, cy1), (w, h))
        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=decision.tier,
                action_type=prop.action_type.value,
                decision="auto_read",
                payload=f"box_2d={box_norm}",
                target_app=cap.window.process_name if cap is not None else None,
                target_hwnd=cap.window.hwnd if cap is not None else None,
                result_status="ok",
            )
        )
        return (
            f"Zoomed native crop ready covering full-window box_2d={box_norm}. "
            "Use this zoomed image to verify the exact target before calling annotate_screen "
            "(you may pass zoom_relative: true with coordinates relative to this crop).",
            (uri, box_norm),
        )

    async def _execute_instant_match(
        self,
        text_prompt: str,
        match: InstantMatch,
        *,
        capture: CaptureResult | None,
        turn_clock: TurnClock,
    ) -> AssistantReply:
        """Route a deterministic InstantCommandMatcher match strictly through ActionPolicy (zero VLM wait)."""
        turn_clock.fast_path = True
        target_win = (
            capture.window
            if capture is not None
            else (self._last_capture.window if self._last_capture is not None else None)
        )
        proposal = match.to_proposal(target_window=target_win)

        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=False,
            app_name=target_win.process_name if target_win is not None else None,
            window_title=target_win.title if target_win is not None else None,
        )
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        with turn_clock.stage("dispatch"):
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
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return refusal

            if not decision.requires_approval:
                res = await asyncio.to_thread(self.executor.execute, proposal, True, self.session_id)
                out_text = (res.output.strip() or match.spoken_ack) if res.ok else (res.error or f"Failed: {match.summary}")
                spoken_text = match.spoken_ack if res.ok else ""
                reply = AssistantReply(text=out_text, spoken_text=spoken_text)
                self._last_reply = reply
                self.store.add_message(
                    self.session_id,
                    "assistant",
                    out_text,
                    spoken_summary=spoken_text,
                    app_name=target_win.process_name if target_win is not None else None,
                    window_title=target_win.title if target_win is not None else None,
                )
                self.orb.set_state(ImaState.ANSWERING)
                self.hud.show_reply(reply, anchor_center=self.orb.center_point())
                if self.tts.enabled and spoken_text:
                    turn_clock.mark_tts_start()
                    turn_clock.mark_tts_first_audio()
                    self._tts_task = self._schedule_coro(self.tts.speak(spoken_text))
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return reply

            # Tier 1/2: gate with SafetySheet immediately (zero VLM wait, never auto-executes)
            gated = proposal.model_copy(update={"tier": decision.tier, "requires_approval": True})
            reply = AssistantReply(text=match.summary, spoken_text="", proposal=gated)
            self._last_reply = reply
            self.store.add_message(
                self.session_id,
                "assistant",
                match.summary,
                spoken_summary="",
                app_name=target_win.process_name if target_win is not None else None,
                window_title=target_win.title if target_win is not None else None,
            )
            self._pending_proposal = gated
            self.orb.set_state(ImaState.SAFETY_GATE)
            self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())

        turn_clock.finish()
        self._record_telemetry(turn_clock)
        return reply

    async def handle_voice_turn(
        self,
        source: str = "wake_word",
        wait_for_prev: asyncio.Task[Any] | None = None,
    ) -> AssistantReply | None:
        """Full voice summon pipeline: PrivacyGuard -> Capture -> Record -> STT -> VLM -> Dual-Channel Output."""
        self._turn_seq += 1
        my_seq = self._turn_seq
        if wait_for_prev is not None and not wait_for_prev.done():
            try:
                await asyncio.wait_for(asyncio.shield(wait_for_prev), timeout=0.5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        self.tts.stop()
        self.guide_overlay.clear()
        self.session_monitor.record_activity()
        turn_clock = TurnClock(session_id=self.session_id)
        turn_cancel = threading.Event()
        self._record_cancel_event = turn_cancel
        self.orb.set_state(ImaState.LISTENING)

        capture, blocked = await self._capture_screen_safe(turn_clock=turn_clock)
        if blocked:
            return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
        if self.settings.wake_chime_enabled and self.tts.enabled and type(self.recorder) is AudioRecorder:
            play_wake_chime()

        self.wake_word.pause()
        try:
            wav_bytes = await asyncio.to_thread(
                self.recorder.record_until_silence,
                12.0,
                turn_cancel,
            )
        except asyncio.CancelledError:
            turn_cancel.set()
            raise
        finally:
            if my_seq == self._turn_seq:
                self.wake_word.resume()

        if not wav_bytes:
            if self.recorder.last_error:
                log.warning("Microphone unavailable: %s", self.recorder.last_error)
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.orb.set_state(ImaState.THINKING)
        self.hud.show_thinking("Transcribing…", anchor_center=self.orb.center_point())
        turn_clock.mark_stt_start()
        try:
            transcript = await self._transcribe_voice(wav_bytes)
        except GatewayUnavailableError as exc:
            turn_clock.mark_stt_done()
            if (
                exc.kind == "http_error"
                and exc.status_code is not None
                and exc.status_code not in (502, 503, 504)
            ):
                self._handle_turn_error(
                    f"Voice transcription failed ({exc}). You can still type in the HUD or retry."
                )
            else:
                self._handle_gateway_disconnect(str(exc))
            return None
        except GatewayError as exc:
            turn_clock.mark_stt_done()
            self._handle_gateway_disconnect(str(exc))
            return None
        turn_clock.mark_stt_done()

        if not transcript or not transcript.strip():
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.hud.show_thinking("Thinking…", detail=transcript, anchor_center=self.orb.center_point())
        return await self.submit_prompt(
            transcript,
            capture=capture,
            capture_screen=False,
            turn_clock=turn_clock,
        )

    async def submit_prompt(
        self,
        prompt: str,
        *,
        capture: CaptureResult | None = None,
        capture_screen: bool = False,
        turn_clock: TurnClock | None = None,
    ) -> AssistantReply | None:
        """Send a transcribed or typed prompt through 3-layer memory, Colab VLM stream, HUD, and TTS."""
        text_prompt = (prompt or "").strip()
        if not text_prompt:
            return None

        clock = turn_clock or TurnClock(session_id=self.session_id)
        self.tts.stop()
        self.guide_overlay.clear()
        self._last_inspect_crop = None
        self.session_monitor.record_activity()

        if self.settings.instant_commands_enabled:
            instant_match = self.instant_matcher.match(text_prompt)
            if instant_match is not None:
                return await self._execute_instant_match(
                    text_prompt,
                    instant_match,
                    capture=capture,
                    turn_clock=clock,
                )

        if capture is None and capture_screen:
            capture, blocked = await self._capture_screen_safe(turn_clock=clock)
            if blocked:
                return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.orb.set_state(ImaState.THINKING)
        if not (self.hud.isVisible() and self.hud.capsule_mode == "thinking"):
            self.hud.show_thinking("Thinking…", detail=text_prompt, anchor_center=self.orb.center_point())

        use_screen = _should_attach_screen(text_prompt)
        effective_capture = capture if use_screen else None
        dedup_omitted = False
        if (
            effective_capture is not None
            and clock.screen_changed is False
            and not _explicit_screen_look_request(text_prompt)
            and self._prev_user_turn_attached_same_window(effective_capture)
        ):
            effective_capture = None
            dedup_omitted = True

        # Build 3-layer prompt BEFORE persisting the current turn (ContextBuilder contract)
        messages = self.context_builder.build_messages(
            self.session_id,
            text_prompt,
            effective_capture,
            include_screen_history=use_screen,
        )

        # Persist user message immediately so local SQLite history is never lost on mid-stream disconnect
        persist_win = (
            effective_capture.window
            if effective_capture is not None
            else (capture.window if capture is not None and use_screen else None)
        )
        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=effective_capture is not None,
            screenshot_path=effective_capture.saved_path if effective_capture is not None else None,
            app_name=persist_win.process_name if persist_win is not None else None,
            window_title=persist_win.title if persist_win is not None else None,
        )
        if not dedup_omitted:
            self._last_capture = effective_capture
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        full_text = ""
        proposal: ActionProposal | None = None
        speech_chunker = IncrementalSpeechChunker()
        speech_stream: SpeechStream | None = None
        streamed_any_speech = False

        def _emit_speech(chunks: list[str]) -> None:
            nonlocal speech_stream, streamed_any_speech
            if not chunks or not self.tts.enabled:
                return
            if speech_stream is None:
                if clock.tts_start_t is None:
                    clock.mark_tts_start()
                speech_stream = self.tts.open_stream()
                self._tts_task = self._schedule_coro(speech_stream.wait())
            for chunk in chunks:
                if not self.tts.enabled:
                    break
                if clock.tts_first_audio_t is None:
                    clock.mark_tts_first_audio()
                speech_stream.push(chunk)
                streamed_any_speech = True

        def _abort_speech_stream() -> None:
            if speech_stream is not None:
                speech_stream.abort()
            self.tts.stop()

        try:
            for round_idx in range(MAX_TOOL_ROUNDS):
                round_text = ""
                round_tool_events: list[dict[str, Any]] = []
                started_stream_ui = False
                if round_idx < MAX_TOOL_ROUNDS - 1:
                    round_tools = (
                        IMA_TOOLS
                        if self.settings.guide_overlay_enabled
                        else [
                            t
                            for t in IMA_TOOLS
                            if t.get("function", {}).get("name")
                            not in (ActionType.ANNOTATE_SCREEN.value, ActionType.INSPECT_REGION.value)
                        ]
                    )
                else:
                    round_tools = None

                if round_idx == 0:
                    clock.mark_request_sent()

                async for event in self.gateway_client.stream_chat(messages, tools=round_tools):
                    if clock.headers_t is None:
                        clock.mark_headers_received()
                    ev_type = event.get("type")
                    if ev_type == "delta":
                        delta = str(event.get("content") or "")
                        if not delta:
                            continue
                        if clock.first_token_t is None:
                            clock.mark_first_token()
                        if not started_stream_ui:
                            started_stream_ui = True
                            self.orb.set_state(ImaState.ANSWERING)
                            self.hud.show_reply(
                                AssistantReply(text="", spoken_text=""),
                                anchor_center=self.orb.center_point(),
                            )
                        round_text += delta
                        self.hud.stream_token(delta)
                        if self.tts.enabled:
                            _emit_speech(speech_chunker.feed(delta))

                    elif ev_type == "tool_call":
                        round_tool_events.append(event)

                    elif ev_type == "error":
                        _abort_speech_stream()
                        kind = str(event.get("kind") or "")
                        if kind == "aborted":
                            return None
                        if kind in ("client", "server", "bad_tool_call"):
                            self._handle_turn_error(str(event.get("message") or kind or "request error"))
                            return None
                        self._handle_gateway_disconnect(str(event.get("message") or kind or "gateway error"))
                        return None

                    elif ev_type == "done":
                        break

                if not round_tool_events:
                    full_text = round_text
                    break

                auto_read_pairs: list[tuple[dict[str, Any], ActionProposal]] = []
                auto_read_results: list[tuple[dict[str, Any], ActionProposal, str]] = []
                zoom_images: list[tuple[str, list[int]]] = []
                clock.mark_dispatch_start()
                for raw_ev in round_tool_events:
                    prop = _build_action_proposal(raw_ev, capture)
                    if prop is None:
                        continue
                    if prop.action_type == ActionType.ANNOTATE_SCREEN:
                        auto_read_pairs.append((raw_ev, prop))
                        active_cap = effective_capture or capture or self._last_capture
                        refined_prop = await self._maybe_refine_annotate_payload(
                            prop,
                            active_cap,
                            context=text_prompt,
                        )
                        out_txt = self._execute_annotate_screen(refined_prop, active_cap)
                        auto_read_results.append((raw_ev, prop, out_txt))
                    elif prop.action_type == ActionType.INSPECT_REGION:
                        auto_read_pairs.append((raw_ev, prop))
                        self.orb.set_state(ImaState.THINKING)
                        self.hud.show_thinking("Inspecting region…", anchor_center=self.orb.center_point())
                        out_txt, zoom_info = self._execute_inspect_region(
                            prop,
                            effective_capture or capture or self._last_capture,
                        )
                        if zoom_info is not None:
                            zoom_images.append(zoom_info)
                        auto_read_results.append((raw_ev, prop, out_txt))
                    elif prop.action_type in (
                        ActionType.READ_FILE,
                        ActionType.LIST_DIRECTORY,
                        ActionType.SEARCH_FILES,
                    ):
                        auto_read_pairs.append((raw_ev, prop))
                        decision = self.policy.evaluate(prop)
                        if decision.allowed and not decision.requires_approval:
                            self.orb.set_state(ImaState.THINKING)
                            self.hud.show_thinking(f"{prop.label}…", anchor_center=self.orb.center_point())
                            res = await asyncio.to_thread(self.executor.execute, prop, True, self.session_id)
                            out_txt = res.output if res.ok else (res.error or "Failed to read target")
                        else:
                            if decision.tier == PermissionTier.HARD_BLOCKED:
                                self.audit.record(
                                    self.audit.make_record(
                                        session_id=self.session_id,
                                        tier=decision.tier,
                                        action_type=prop.action_type.value,
                                        decision="blocked_policy",
                                        payload=prop.payload,
                                        result_status=decision.reason,
                                    )
                                )
                            out_txt = f"Blocked by local safety policy: {decision.reason}"
                        auto_read_results.append((raw_ev, prop, out_txt))
                    elif proposal is None:
                        proposal = prop
                clock.mark_dispatch_done()

                if auto_read_results:
                    if self.tts.enabled:
                        _emit_speech(speech_chunker.finish())
                    speech_chunker = IncrementalSpeechChunker()
                    def _format_assistant_tool_call(raw_ev: dict[str, Any], prop: ActionProposal) -> dict[str, Any]:
                        tc_entry: dict[str, Any] = {
                            "id": str(raw_ev.get("id") or prop.id),
                            "type": "function",
                            "function": {
                                "name": str(raw_ev.get("name") or prop.action_type.value),
                                "arguments": json.dumps(raw_ev.get("arguments") or {}),
                            },
                        }
                        thought_sig = raw_ev.get("thought_signature")
                        if isinstance(thought_sig, str) and thought_sig:
                            tc_entry["extra_content"] = {"google": {"thought_signature": thought_sig}}
                        return tc_entry

                    messages.append(
                        {
                            "role": "assistant",
                            "content": round_text or "",
                            "tool_calls": [
                                _format_assistant_tool_call(raw_ev, prop)
                                for raw_ev, prop in auto_read_pairs
                            ],
                        }
                    )
                    for raw_ev, prop, tool_out in auto_read_results:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(raw_ev.get("id") or prop.id),
                                "content": tool_out,
                            }
                        )
                    for zoom_uri, box_norm in zoom_images:
                        messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            f"Zoomed native crop covering full-window box_2d={box_norm} (0-1000). "
                                            "If the control is in Visible UI controls, pass its element_id to annotate_screen; "
                                            "otherwise pass zoom_relative: true with box_2d/point_2d relative to this crop "
                                            "(0=top/left, 1000=bottom/right), or full-window box_2d inside this region."
                                        ),
                                    },
                                    {"type": "image_url", "image_url": {"url": zoom_uri}},
                                ],
                            }
                        )
                    continue

                full_text = round_text
                break
        except asyncio.CancelledError:
            _abort_speech_stream()
            raise
        except GatewayError as exc:
            _abort_speech_stream()
            self._handle_gateway_disconnect(str(exc))
            return None
        except Exception as exc:
            _abort_speech_stream()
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

        # Persist Layer-2 visual note from VLM analysis when a screen capture accompanied this turn
        if effective_capture is not None and user_msg_id:
            note = self.compressor.build_note_record(
                message_id=user_msg_id,
                session_id=self.session_id,
                app_name=effective_capture.window.process_name,
                window_title=effective_capture.window.title,
                screenshot_path=effective_capture.saved_path or "",
                text=full_text,
                summary=visual_summary,
                entities=visual_entities,
            )
            saved_note = self.store.upsert_visual_note(note)
            self._last_visual_note_id = saved_note.id

        # Persist assistant turn to SQLite FTS5
        self.store.add_message(
            self.session_id,
            "assistant",
            full_text,
            spoken_summary=spoken_text,
            app_name=effective_capture.window.process_name if effective_capture is not None else None,
            window_title=effective_capture.window.title if effective_capture is not None else None,
        )

        # Render final 3-layer Q&A HUD + Dual-Channel Local TTS
        self.orb.set_state(ImaState.ANSWERING)
        self.hud.show_reply(reply, anchor_center=self.orb.center_point())

        if self.tts.enabled:
            _emit_speech(speech_chunker.finish())
        if speech_stream is not None:
            speech_stream.finish()
        elif self.tts.enabled and spoken_text and not streamed_any_speech:
            if clock.tts_start_t is None:
                clock.mark_tts_start()
            if clock.tts_first_audio_t is None:
                clock.mark_tts_first_audio()
            self._tts_task = self._schedule_coro(self.tts.speak(spoken_text))

        clock.finish()
        self._record_telemetry(clock)
        return reply

    def _prev_user_turn_attached_same_window(self, capture: CaptureResult) -> bool:
        """Return True if the immediately preceding hot user turn attached a screenshot for the same window."""
        if self.settings.hot_image_limit < 1:
            return False
        recent = self.store.get_recent_messages(self.session_id, max(2, self.settings.hot_text_turns))
        for msg in reversed(recent):
            if msg.get("role") != "user":
                continue
            return (
                bool(msg.get("has_image"))
                and (msg.get("app_name") or "") == (capture.window.process_name or "")
                and (msg.get("window_title") or "") == (capture.window.title or "")
            )
        return False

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

    def _apply_action_result(self, proposal: ActionProposal, result: ActionResult) -> None:
        if result.ok:
            self.orb.set_state(ImaState.ANSWERING)
            self.orb.set_expression(MascotExpression.WINK)
            self._wink_timer.start()
            if proposal.action_type == ActionType.RUN_SHELL_COMMAND and result.output.strip():
                shell_reply = AssistantReply(
                    text=f"```\n{result.output.strip()}\n```",
                    spoken_text="",
                )
                self._last_reply = shell_reply
                self.hud.show_reply(shell_reply, anchor_center=self.orb.center_point())
            elif proposal.action_type in (ActionType.WRITE_FILE, ActionType.OPEN_APP) and result.output.strip():
                done_reply = AssistantReply(
                    text=result.output.strip(),
                    spoken_text="",
                )
                self._last_reply = done_reply
                self.hud.show_reply(done_reply, anchor_center=self.orb.center_point())
        else:
            self.orb.set_state(ImaState.BLOCKED)
            err_msg = result.error or f"Action did not complete ({result.decision})."
            self.hud.show_reply(
                AssistantReply(text=err_msg, spoken_text=""),
                anchor_center=self.orb.center_point(),
            )

    async def _run_shell_approved_async(self, proposal: ActionProposal) -> None:
        result = await asyncio.to_thread(
            self.executor.execute,
            proposal,
            True,
            self.session_id,
        )
        self._apply_action_result(proposal, result)

    def _on_safety_approved(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None

        if proposal.action_type == ActionType.RUN_SHELL_COMMAND:
            task = self._schedule_coro(self._run_shell_approved_async(proposal))
            if task is not None:
                return None

        result = self.executor.execute(proposal, approved=True, session_id=self.session_id)
        self._apply_action_result(proposal, result)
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
        save_settings(self.settings, self._settings_path)

    def _on_hud_copy_clicked(self, _snippet: str) -> None:
        self.orb.set_expression(MascotExpression.WINK)
        self._wink_timer.start()

    def _on_hud_closed(self) -> None:
        self.tts.stop()
        self.guide_overlay.clear()
        if self._pending_proposal is None:
            self._set_idle_or_offline()

    def _restore_after_wink(self) -> None:
        if self.orb.state == ImaState.ANSWERING:
            self.orb.set_expression(MascotExpression.HAPPY)

    def _on_hud_pin_toggled(self, pinned: bool) -> None:
        if self._last_user_message_id is None:
            self.hud.set_pinned(False)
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
                saved = self.store.upsert_visual_note(note)
                note_id = saved.id
            else:
                self.hud.set_pinned(False)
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

    def start_new_session(self) -> str:
        """Start a fresh SQLite conversation session so prior replies stop biasing the prompt."""
        self.tts.stop()
        self.guide_overlay.clear()
        self._pending_proposal = None
        self._last_capture = None
        self._last_user_message_id = None
        self._last_reply = None
        self._last_visual_note_id = None
        self.session_id = self.store.create_session("IMA Session")
        self.hud.hide_animated()
        self._set_idle_or_offline()
        if self.history_drawer.isVisible():
            self._refresh_history_drawer()
        return self.session_id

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
        query = self.history_drawer.search_input.text().strip()
        if query:
            pins_now, notes_now = self._load_pins_and_notes()
            self.history_drawer.set_pins(pins_now, notes_now)
            self._on_history_search(query)
        else:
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
        self._last_user_message_id = message_id
        note = self.store.get_visual_note_for_message(message_id)
        self._last_visual_note_id = note.id if note is not None else None
        is_pinned = bool(
            note is not None
            and any(p.visual_note_id == note.id for p in self.store.list_active_pins(None))
        )
        self.hud.set_pinned(is_pinned)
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
        self.safety_sheet._privacy_enabled = bool(enabled)
        self.tray.set_privacy_shield(enabled)

    def _switch_backend_client(self, *, poll: bool = True) -> bool:
        """Close the current backend client cleanly and connect the newly configured backend."""
        old_client = self.gateway_client
        if old_client is not None:
            old_client.abort()
            self._schedule_coro(old_client.aclose())

        new_client = self._build_backend_client()
        self.gateway_client = new_client
        self._active_backend_signature = self._backend_signature()
        self.session_monitor.set_client(new_client)
        self._was_connected = False
        self.orb.set_gpu_connected(False)
        self.tray.set_connected(False)
        if new_client is None:
            return False
        self.session_monitor.begin_session()
        if poll:
            self._schedule_coro(self.session_monitor.poll_once())
        return True

    def apply_settings(self) -> None:
        """Propagate updated ImaSettings flags (egress, TTS, capture profile, Guide Mode, VAD, logging) live."""
        policy = self._build_egress_policy()
        self._egress_policy = policy
        runtime_secrets = _collect_runtime_secrets(self.settings)
        update_log_redaction_secrets(runtime_secrets)
        if hasattr(self.telemetry, "_extra_secrets"):
            self.telemetry._extra_secrets = tuple(runtime_secrets)
        if hasattr(self.tts, "set_allow_cloud_tts"):
            self.tts.set_allow_cloud_tts(policy.can_use_cloud_tts())
        if hasattr(self.tts, "set_egress_policy"):
            self.tts.set_egress_policy(policy)
        if hasattr(self.tts, "configure_voice"):
            self.tts.configure_voice(
                provider=self.settings.tts_provider,
                pocket_voice=self.settings.pocket_tts_voice,
                voice=self.settings.tts_voice,
                edge_voice=self.settings.edge_tts_voice,
                chatterbox_variant=self.settings.chatterbox_variant,
                chatterbox_voice_prompt=self.settings.chatterbox_voice_prompt,
                chatterbox_device=self.settings.chatterbox_device,
                chatterbox_exaggeration=self.settings.chatterbox_exaggeration,
                chatterbox_cfg_weight=self.settings.chatterbox_cfg_weight,
            )
        if hasattr(self.capturer, "set_capture_profile") and self.settings.capture_max_edge > 0:
            self.capturer.set_capture_profile(self.settings.capture_max_edge)
        if not self.settings.guide_overlay_enabled:
            self.guide_overlay.clear()
        self.telemetry.enabled = bool(self.settings.telemetry_enabled)
        if type(self.recorder) is AudioRecorder:
            self.recorder.noise_escape_enabled = bool(self.settings.vad_noise_escape_enabled)

        new_sig = self._backend_signature()
        if new_sig != self._active_backend_signature:
            self._switch_backend_client(poll=True)
        elif self.gateway_client is not None and hasattr(self.gateway_client, "set_egress_policy"):
            self.gateway_client.set_egress_policy(policy)

        save_settings(self.settings, self._settings_path)

    def preview_voice(self, provider: str, pocket_voice: str) -> None:
        """Preview a voice selection live from the Settings dialog."""
        clean_provider = (provider or "auto").strip().lower() or "auto"
        clean_voice = (pocket_voice or "").strip()
        if clean_provider in ("edge", "gemini") and not self.settings.local_only_privacy:
            preview_policy = EgressPolicy.from_settings(
                self.settings,
                local_only=False,
                allow_cloud_tts=True,
            )
            if hasattr(self.tts, "set_allow_cloud_tts"):
                self.tts.set_allow_cloud_tts(True)
            if hasattr(self.tts, "set_egress_policy"):
                self.tts.set_egress_policy(preview_policy)
        else:
            if hasattr(self.tts, "set_allow_cloud_tts"):
                self.tts.set_allow_cloud_tts(self._egress_policy.can_use_cloud_tts())
            if hasattr(self.tts, "set_egress_policy"):
                self.tts.set_egress_policy(self._egress_policy)
        if hasattr(self.tts, "configure_voice"):
            if clean_provider == "edge":
                edge_voice = (
                    clean_voice
                    if ("-" in clean_voice or "Neural" in clean_voice)
                    else self.settings.edge_tts_voice
                )
                self.tts.configure_voice(provider=clean_provider, edge_voice=edge_voice)
            else:
                self.tts.configure_voice(provider=clean_provider, pocket_voice=clean_voice)
        speak_fn = getattr(self.tts, "speak", None)
        if callable(speak_fn):
            self._schedule_coro(speak_fn("Hey — all systems green. What are we building?"))

    def update_gateway(self, url: str, token: str, *, check_sync: bool = True) -> bool:
        """Persist new gateway URL & Bearer token and rewire active client + SessionMonitor."""
        clean_url = (url or "").strip().rstrip("/")
        clean_tok = (token or "").strip()
        cur_sync = (self.settings.gateway_sync_file or "").strip()
        if cur_sync != self._last_sync_path:
            self._last_sync_path = cur_sync
            self._sync_file_mtime_ns = None

        self.settings.gateway_url = clean_url
        self.settings.gateway_token = clean_tok
        prev_client = self.gateway_client
        self.apply_settings()

        if check_sync and cur_sync and (not clean_url or not clean_tok) and self.settings.effective_backend_mode() != "gemini":
            if self.check_gateway_sync_file(force=True):
                return True

        if self.gateway_client is prev_client:
            if self.settings.effective_backend_mode() == "gemini" and self.gateway_client is not None:
                if not self.orb.gpu_connected:
                    self._schedule_coro(self.session_monitor.poll_once())
                return True
            ok = self._switch_backend_client(poll=True)
            if not ok:
                self._handle_gateway_disconnect(self._last_backend_error or "not configured")
            return ok

        if self.gateway_client is None:
            self._handle_gateway_disconnect(self._last_backend_error or "not configured")
            return False
        return True

    def _on_health_update(self, connected: bool, health: GatewayHealth | None) -> None:
        if connected and health is not None and health.vlm_model:
            self.settings.vlm_model = health.vlm_model
        gpu_name = health.gpu if health is not None else ""
        if connected and not self._was_connected:
            self.tray.show_connected_toast(gpu_name)
        self._was_connected = bool(connected)
        self.orb.set_gpu_connected(connected)
        self.tray.set_connected(connected, gpu_name)
        if connected:
            self.tray.settings_dialog.set_diagnostic("")
        else:
            parts = [p for p in (self.session_monitor.last_error, self._sync_file_diagnostic_hint()) if p]
            self.tray.settings_dialog.set_diagnostic(" · ".join(parts))
        self._refresh_uptime_ui()

    def _on_idle_ccu_warning(self, idle_minutes: int) -> None:
        self.tray.show_ccu_warning(idle_minutes)

    @staticmethod
    def _format_age(seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        return f"{secs // 3600}h {(secs % 3600) // 60}m ago"

    def _sync_file_diagnostic_hint(self) -> str:
        if self.settings.effective_backend_mode() != "colab":
            return ""
        raw_path = (self.settings.gateway_sync_file or "").strip()
        if not raw_path:
            return ""
        sync_path = _resolve_sync_file_path(raw_path)
        if sync_path is None:
            return format_sync_path_diagnostic(raw_path)
        try:
            st = sync_path.stat()
        except OSError:
            return format_sync_path_diagnostic(raw_path)
        ts = st.st_mtime
        try:
            payload = json.loads(sync_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("updated_at"), (int, float)):
                ts = float(payload["updated_at"])
        except (OSError, ValueError):
            pass
        return f"Drive sync JSON: {self._format_age(time.time() - ts)}"

    def open_colab_notebook(self) -> bool:
        """Open the configured Colab notebook URL (or Colab home) in the default browser."""
        raw = (self.settings.colab_notebook_url or "").strip()
        target, rejected = _resolve_colab_notebook_url(raw, gateway_token=self.settings.gateway_token)
        if rejected and raw:
            log.warning("Ignoring invalid colab_notebook_url (%r); opening Colab home", raw[:24])
        try:
            return bool(webbrowser.open(target))
        except Exception as exc:
            log.warning("Failed to open Colab notebook URL %r: %s", target, exc)
            return False

    def set_autostart(self, enabled: bool) -> bool:
        """Enable or disable launching IMA automatically when Windows starts."""
        actual = set_windows_autostart(enabled, project_root=self.settings.project_root)
        self.tray.set_autostart_checked(actual)
        return actual

    def sync_gateway_from_drive_now(self) -> bool:
        """Persist Drive sync / notebook fields and force an immediate reload + health poll."""
        if not self.orb.gpu_connected:
            self.tray.settings_dialog.set_diagnostic("Checking Google Drive sync & gateway…")
        save_settings(self.settings, self._settings_path)
        changed = self.check_gateway_sync_file(force=True)
        if not changed and self.gateway_client is not None:
            self._schedule_coro(self.session_monitor.poll_once())
        elif self.gateway_client is None and not self.orb.gpu_connected:
            self.tray.settings_dialog.set_diagnostic(
                self._sync_file_diagnostic_hint() or "Gateway not configured"
            )
        self.tray.settings_dialog.sync_from_settings()
        return changed

    def check_gateway_sync_file(self, *, force: bool = False) -> bool:
        """Auto-reload gateway URL & token when ``settings.gateway_sync_file`` updates (e.g. via Google Drive)."""
        raw_path = (self.settings.gateway_sync_file or "").strip()
        if not raw_path:
            return False
        if raw_path != self._last_sync_path:
            self._last_sync_path = raw_path
            self._sync_file_mtime_ns = None
        sync_path = _resolve_sync_file_path(raw_path)
        if sync_path is None:
            if is_linux_drive_sync_path(raw_path):
                log.debug("Linux Drive sync path %r could not be mapped to a mounted Windows drive yet", raw_path)
            return False
        try:
            st = sync_path.stat()
        except OSError:
            return False
        if not force and self._sync_file_mtime_ns == st.st_mtime_ns:
            return False
        try:
            payload = json.loads(sync_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Failed to parse gateway sync file %s: %s", sync_path, exc)
            return False
        if not isinstance(payload, dict):
            return False
        url = str(payload.get("gateway_url") or "").strip().rstrip("/")
        token = str(payload.get("gateway_token") or "").strip()
        vlm_model = str(payload.get("vlm_model") or "").strip()
        if not url or not token:
            return False
        self._sync_file_mtime_ns = st.st_mtime_ns
        if vlm_model:
            self.settings.vlm_model = vlm_model
        cur_url = (self.settings.gateway_url or "").strip().rstrip("/")
        cur_token = (self.settings.gateway_token or "").strip()
        if url != cur_url or token != cur_token:
            ok = self.update_gateway(url, token, check_sync=False)
            self.tray.settings_dialog.sync_from_settings()
            return ok
        if not self.orb.gpu_connected and self.gateway_client is not None:
            self._schedule_coro(self.session_monitor.poll_once())
            return True
        return False

    def _poll_gateway_sync(self) -> None:
        self.check_gateway_sync_file()

    def _refresh_uptime_ui(self) -> None:
        self.check_gateway_sync_file()
        self.tray.update_uptime(self.session_monitor.uptime_seconds())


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
