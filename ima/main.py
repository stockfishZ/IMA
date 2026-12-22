"""IMA v1 Desktop Companion — Async PySide6 + qasync orchestrator and entrypoint."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import ntpath
import os
import re
import sys
import threading
import time
import uuid
import wave
import webbrowser
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from ima.actions import input_win32
from ima.actions.acting_lock import ActingLock
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor, _DefaultPointerBackend
from ima.actions.instant import InstantCommandMatcher, InstantMatch, LocalControlCommand
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy, _GUI_ACTIONS
from ima.actions.takeover import TakeoverMonitor
from ima.audio.recorder import AudioRecorder, play_wake_chime
from ima.audio.speech_filter import IncrementalSpeechChunker, filter_for_speech
from ima.audio.stt import LocalSherpaSTT
from ima.audio.tts import LocalTTS, SpeechStream
from ima.audio.wake_word import WakeWordListener, parse_hotkey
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
    apply_security_tier_to_settings,
    default_settings_path,
    load_settings,
    normalize_security_tier,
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
    AssistantMode,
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
    GuideAnnotation,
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
from ima.vision.capture import (
    CaptureError,
    ScreenCapturer,
    exclude_window_from_capture,
    extract_ui_for_capture,
)
from ima.vision.change_gate import ChangeGate, diff_score, thumbnail
from ima.vision.grounding_refine import (
    RefineOutcome,
    apply_zoom_relative_payload,
    box_around_point,
    crop_box_to_window_box,
    is_canvas_dismiss_label,
    normalize_box_2d,
    refine_annotation_payload,
    refine_gui_target,
)
from ima.vision.privacy_guard import PrivacyBlockedError, PrivacyGuard

log = logging.getLogger(__name__)

DEFAULT_STT_PROMPT = "IMA, Hey IMA."
MAX_TOOL_ROUNDS = 4
_WORK_CAPTURE_MIN_MAX_EDGE = 1920
_REFINED_TARGET_CACHE_MAX = 16
_REFINED_TARGET_TTL_S = 90.0
_REFINED_TARGET_MAX_MAD = 15.0
_REFINED_WINDOW_SHIFT_FRAC = 0.10
_SPATIAL_MISS_RADIUS_PX = 80.0
_SPATIAL_MISS_LIMIT = 3
_NOT_FOUND_ABORT_LIMIT = 2
_SPATIAL_GUARD_ACTIONS = frozenset(
    {
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
    }
)
_DESIGNATOR_TOKEN_RE = re.compile(r"\b[A-Za-z]{1,3}\d+\b")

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
    {
        "type": "function",
        "function": {
            "name": ActionType.CLICK.value,
            "description": (
                "Left-click a UI control or screen coordinate. Prefer element_id ('#N' from Visible UI controls), "
                "or pass tight box_2d: [ymin, xmin, ymax, xmax] / point_2d: [y, x] in 0-1000 normalized window coords. "
                "For dense schematics/canvases without '#id', aim at the symbol body (plates, coil, gate, resistor zigzag — "
                "NOT floating text labels) or call inspect_region first and pass zoom_relative: true. Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "UI control ID like '#12' from Visible UI controls."},
                    "point_2d": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Target point [y, x] in 0-1000 normalized window coords (symbol body, not floating label).",
                    },
                    "box_2d": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "Target bounding box [ymin, xmin, ymax, xmax] in 0-1000 normalized coords around the exact symbol/control.",
                    },
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d are 0-1000 relative to the most recent inspect_region zoomed crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical virtual-screen X pixel."},
                    "y": {"type": "integer", "description": "Optional physical virtual-screen Y pixel."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                    "prefer_uia": {"type": "boolean", "description": "Try UI Automation invoke before SendInput click."},
                    "label": {"type": "string", "description": "Required specific target label, e.g. 'C2 capacitor body' or 'OK button'."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.DOUBLE_CLICK.value,
            "description": (
                "Double-click a UI control or screen coordinate using element_id ('#N'), "
                "tight box_2d / point_2d: [y, x] in 0-1000 normalized coords, or physical x/y. "
                "For dense schematics/canvases without '#id', aim at the symbol body (not floating text labels) "
                "or call inspect_region first with zoom_relative: true. Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "UI control ID like '#12'."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [ymin, xmin, ymax, xmax] (0-1000)."},
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d are 0-1000 relative to the most recent inspect_region zoomed crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical virtual-screen X pixel."},
                    "y": {"type": "integer", "description": "Optional physical virtual-screen Y pixel."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                    "label": {"type": "string", "description": "Required specific target label, e.g. 'C2 capacitor body' or 'file item'."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.RIGHT_CLICK.value,
            "description": (
                "Right-click a UI control or screen coordinate to open a context menu, using element_id ('#N'), "
                "tight box_2d / point_2d: [y, x] in 0-1000 normalized coords, or physical x/y. "
                "For dense schematics/canvases without '#id', aim at the symbol body (not floating text labels) "
                "or call inspect_region first with zoom_relative: true. Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "UI control ID like '#12'."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [ymin, xmin, ymax, xmax] (0-1000)."},
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d are 0-1000 relative to the most recent inspect_region zoomed crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical virtual-screen X pixel."},
                    "y": {"type": "integer", "description": "Optional physical virtual-screen Y pixel."},
                    "label": {"type": "string", "description": "Required specific target label, e.g. 'C2 capacitor body' or 'R1 resistor body'."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.MOVE_MOUSE.value,
            "description": (
                "Move/hover the mouse pointer over a UI control or coordinate using element_id ('#N'), "
                "tight box_2d / point_2d: [y, x] in 0-1000 normalized coords, or physical x/y. "
                "Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "UI control ID like '#12'."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [ymin, xmin, ymax, xmax] (0-1000)."},
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d are 0-1000 relative to the most recent inspect_region zoomed crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical virtual-screen X pixel."},
                    "y": {"type": "integer", "description": "Optional physical virtual-screen Y pixel."},
                    "label": {"type": "string", "description": "Required specific target label describing what to hover."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.DRAG.value,
            "description": (
                "Drag from a start point to an end point using point_2d/box_2d and to_point_2d/to_box_2d in 0-1000 "
                "normalized window coords, element_id for start, or physical (x1, y1)/(x2, y2) coordinates. "
                "Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "Optional start UI control ID like '#12'."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Start point [y, x] (0-1000)."},
                    "to_point_2d": {"type": "array", "items": {"type": "number"}, "description": "End point [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional start box [ymin, xmin, ymax, xmax] (0-1000)."},
                    "to_box_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional end box [ymin, xmin, ymax, xmax] (0-1000)."},
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d/to_point_2d/to_box_2d are relative to the most recent inspect_region crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical start X pixel."},
                    "y": {"type": "integer", "description": "Optional physical start Y pixel."},
                    "x1": {"type": "integer", "description": "Optional physical start X pixel (alias of x)."},
                    "y1": {"type": "integer", "description": "Optional physical start Y pixel (alias of y)."},
                    "x2": {"type": "integer", "description": "Optional physical end X pixel."},
                    "y2": {"type": "integer", "description": "Optional physical end Y pixel."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                    "label": {"type": "string", "description": "Required specific label describing the drag target."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.SCROLL.value,
            "description": (
                "Scroll the mouse wheel at a target point or control. Negative dy scrolls down; "
                "positive dy scrolls up. Positive dx scrolls right. Always include a specific label."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "Optional UI control ID to scroll over."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Target [ymin, xmin, ymax, xmax] (0-1000)."},
                    "zoom_relative": {
                        "type": "boolean",
                        "description": "Set true when point_2d/box_2d are 0-1000 relative to the most recent inspect_region zoomed crop.",
                    },
                    "x": {"type": "integer", "description": "Optional physical virtual-screen X pixel."},
                    "y": {"type": "integer", "description": "Optional physical virtual-screen Y pixel."},
                    "dx": {"type": "integer", "description": "Horizontal wheel ticks."},
                    "dy": {"type": "integer", "description": "Vertical wheel ticks (negative=down, positive=up)."},
                    "label": {"type": "string", "description": "Required specific label describing the region to scroll."},
                },
                "required": ["label"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.TYPE_TEXT.value,
            "description": (
                "Type text into the focused input (requires user confirmation on SafetySheet; "
                "blocked on password fields)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Exact text to type."},
                    "element_id": {"type": "string", "description": "Optional target UI control ID for safety checks."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional target [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional target [ymin, xmin, ymax, xmax] (0-1000)."},
                    "x": {"type": "integer", "description": "Optional physical X pixel."},
                    "y": {"type": "integer", "description": "Optional physical Y pixel."},
                    "label": {"type": "string", "description": "Short label describing the input."},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.PRESS_KEY.value,
            "description": (
                "Press a key or hotkey combination such as 'Ctrl+F', 'Tab', 'Shift+Tab', 'Esc', 'Enter', "
                "'Up', 'Down', 'PageDown'. Safe navigation keys auto-run; others require confirmation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keys": {"type": "string", "description": "Key or hotkey spec, e.g. 'Ctrl+F' or 'Enter'."},
                    "label": {"type": "string", "description": "Short label describing the key press."},
                },
                "required": ["keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.UI_PRESS.value,
            "description": (
                "Invoke/press a named UI control via Windows UI Automation first (falls back to click if "
                "unsupported). Always prefer passing element_id ('#N') from Visible UI controls."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "Exact UI control ID like '#12'."},
                    "element_name": {"type": "string", "description": "Optional control name for verification."},
                    "element_role": {"type": "string", "description": "Optional control role (Button, TabItem, ...)."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional [ymin, xmin, ymax, xmax] (0-1000)."},
                    "x": {"type": "integer", "description": "Optional physical X pixel."},
                    "y": {"type": "integer", "description": "Optional physical Y pixel."},
                    "label": {"type": "string", "description": "Short label describing the control."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": ActionType.UI_SET_VALUE.value,
            "description": (
                "Set the value of a standard text input/combo control via Windows UI Automation "
                "(requires user confirmation on SafetySheet; blocked on password fields)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "value": {"type": "string", "description": "Text value to set on the control."},
                    "element_id": {"type": "string", "description": "Exact UI control ID like '#12'."},
                    "element_name": {"type": "string", "description": "Optional control name for verification."},
                    "element_role": {"type": "string", "description": "Optional control role (Edit, ComboBox, ...)."},
                    "point_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional [y, x] (0-1000)."},
                    "box_2d": {"type": "array", "items": {"type": "number"}, "description": "Optional [ymin, xmin, ymax, xmax] (0-1000)."},
                    "x": {"type": "integer", "description": "Optional physical X pixel."},
                    "y": {"type": "integer", "description": "Optional physical Y pixel."},
                    "label": {"type": "string", "description": "Short label describing the input."},
                },
                "required": ["value"],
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


def _parse_assistant_mode(raw: AssistantMode | str | None) -> AssistantMode:
    if isinstance(raw, AssistantMode):
        return raw
    return AssistantMode.WORK if str(raw or "").strip().lower() == "work" else AssistantMode.BUDDY


def _capture_window_rect(capture: CaptureResult | None) -> tuple[int, int, int, int] | None:
    """Return physical virtual-screen ``(left, top, width, height)`` for ``capture``, never Qt DIPs."""
    if capture is None:
        return None
    if capture.window_rect is not None and capture.window_rect[2] > 0 and capture.window_rect[3] > 0:
        return (
            int(capture.window_rect[0]),
            int(capture.window_rect[1]),
            int(capture.window_rect[2]),
            int(capture.window_rect[3]),
        )
    if (
        capture.window is not None
        and capture.window.rect[2] > capture.window.rect[0]
        and capture.window.rect[3] > capture.window.rect[1]
    ):
        r = rect_from_window_bounds(capture.window.rect)
        return (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
    return None


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _map_norm_point(pt: Any, win_rect: tuple[int, int, int, int] | None) -> tuple[int, int] | None:
    """Map ``[y, x]`` in ``[0, 1000]`` strictly via physical ``win_rect=(left, top, width, height)``."""
    if win_rect is None or not isinstance(pt, (list, tuple)) or len(pt) != 2:
        return None
    try:
        ny = max(0.0, min(1000.0, float(pt[0])))
        nx = max(0.0, min(1000.0, float(pt[1])))
    except (TypeError, ValueError):
        return None
    left, top, width, height = win_rect
    return (
        int(round(left + (nx / 1000.0) * width)),
        int(round(top + (ny / 1000.0) * height)),
    )


def _map_norm_box(box: Any, win_rect: tuple[int, int, int, int] | None) -> tuple[int, int, int, int] | None:
    """Map ``[ymin, xmin, ymax, xmax]`` in ``[0, 1000]`` to physical ``(left, top, width, height)``."""
    if win_rect is None or not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    try:
        y0 = max(0.0, min(1000.0, float(box[0])))
        x0 = max(0.0, min(1000.0, float(box[1])))
        y1 = max(0.0, min(1000.0, float(box[2])))
        x1 = max(0.0, min(1000.0, float(box[3])))
    except (TypeError, ValueError):
        return None
    ymin, ymax = (y0, y1) if y0 <= y1 else (y1, y0)
    xmin, xmax = (x0, x1) if x0 <= x1 else (x1, x0)
    left, top, width, height = win_rect
    bx = int(round(left + (xmin / 1000.0) * width))
    by = int(round(top + (ymin / 1000.0) * height))
    bw = max(1, int(round(((xmax - xmin) / 1000.0) * width)))
    bh = max(1, int(round(((ymax - ymin) / 1000.0) * height)))
    return (bx, by, bw, bh)


def _lookup_ui_element(capture: CaptureResult | None, raw_element_id: Any) -> Any:
    if capture is None or raw_element_id is None:
        return None
    ui_elements = getattr(capture, "ui_elements", None)
    if ui_elements is None:
        return None
    eid = str(raw_element_id).strip()
    if not eid:
        return None
    norm_id = eid if eid.startswith("#") else f"#{eid}"
    getter = getattr(ui_elements, "get", None)
    if callable(getter):
        found = getter(norm_id)
        if found is not None:
            return found
    if isinstance(ui_elements, (list, tuple)):
        for el in ui_elements:
            cand = str(getattr(el, "id", "") or "").strip()
            if cand == norm_id or cand == eid or (cand and (cand if cand.startswith("#") else f"#{cand}") == norm_id):
                return el
    return None


def _map_zoom_relative_point(
    pt: Any,
    inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None,
) -> list[float] | None:
    if inspect_crop is None or not isinstance(pt, (list, tuple)) or len(pt) != 2:
        return None
    try:
        py, px = float(pt[0]), float(pt[1])
    except (TypeError, ValueError):
        return None
    crop_rect, image_size = inspect_crop
    wy, wx, _, _ = crop_box_to_window_box((py, px, py, px), crop_rect, image_size)
    return [wy, wx]


def _map_zoom_relative_box(
    box: Any,
    inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None,
) -> list[float] | None:
    if inspect_crop is None:
        return None
    norm = normalize_box_2d(box)
    if norm is None:
        return None
    crop_rect, image_size = inspect_crop
    wy0, wx0, wy1, wx1 = crop_box_to_window_box(norm, crop_rect, image_size)
    return [wy0, wx0, wy1, wx1]


def _build_gui_payload(
    action_type: ActionType,
    args: dict[str, Any],
    capture: CaptureResult | None,
    *,
    inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None = None,
) -> tuple[str, str]:
    """Resolve GUI args into a physical-pixel JSON payload and concise default label."""
    target_window = capture.window if capture is not None else None
    win_rect = _capture_window_rect(capture)
    gui_data: dict[str, Any] = {}
    use_zoom = bool(args.get("zoom_relative")) and inspect_crop is not None

    rect: tuple[int, int, int, int] | None = None
    px_x: int | None = None
    px_y: int | None = None
    element_name = str(args.get("element_name") or "").strip()
    element_role = str(args.get("element_role") or "").strip()

    raw_eid = args.get("element_id")
    if raw_eid is not None and str(raw_eid).strip():
        gui_data["element_id"] = str(raw_eid).strip()
        el = _lookup_ui_element(capture, raw_eid)
        if el is not None:
            el_rect = getattr(el, "rect", None)
            if isinstance(el_rect, (list, tuple)) and len(el_rect) == 4:
                rv = [_coerce_int(v) for v in el_rect]
                if all(v is not None for v in rv) and rv[2] > 0 and rv[3] > 0:  # type: ignore[operator]
                    rect = (int(rv[0]), int(rv[1]), int(rv[2]), int(rv[3]))  # type: ignore[arg-type]
                    px_x = rect[0] + rect[2] // 2
                    px_y = rect[1] + rect[3] // 2
            if not element_name:
                element_name = str(getattr(el, "name", "") or "").strip()
            if not element_role:
                element_role = str(getattr(el, "role", "") or "").strip()

    if px_x is None or px_y is None:
        raw_pt = args.get("point_2d") or args.get("start_point_2d")
        if use_zoom and raw_pt is not None:
            raw_pt = _map_zoom_relative_point(raw_pt, inspect_crop) or raw_pt
        mapped_pt = _map_norm_point(raw_pt, win_rect)
        if mapped_pt is not None:
            px_x, px_y = mapped_pt

    if rect is None and "box_2d" in args:
        raw_box = args.get("box_2d")
        if use_zoom and raw_box is not None:
            raw_box = _map_zoom_relative_box(raw_box, inspect_crop) or raw_box
        mapped_box = _map_norm_box(raw_box, win_rect)
        if mapped_box is not None:
            rect = mapped_box
            if px_x is None or px_y is None:
                px_x = rect[0] + rect[2] // 2
                px_y = rect[1] + rect[3] // 2

    if px_x is None:
        px_x = _coerce_int(args.get("x", args.get("x1")))
    if px_y is None:
        px_y = _coerce_int(args.get("y", args.get("y1")))

    if rect is not None:
        gui_data["rect"] = [rect[0], rect[1], rect[2], rect[3]]
    if px_x is not None:
        gui_data["x"] = px_x
    if px_y is not None:
        gui_data["y"] = px_y

    if action_type == ActionType.DRAG:
        raw_end_pt = args.get("to_point_2d") or args.get("end_point_2d")
        if use_zoom and raw_end_pt is not None:
            raw_end_pt = _map_zoom_relative_point(raw_end_pt, inspect_crop) or raw_end_pt
        end_pt = _map_norm_point(raw_end_pt, win_rect)
        if end_pt is not None:
            px_x2, px_y2 = end_pt
        else:
            raw_end_box = args.get("to_box_2d")
            if use_zoom and raw_end_box is not None:
                raw_end_box = _map_zoom_relative_box(raw_end_box, inspect_crop) or raw_end_box
            end_box = _map_norm_box(raw_end_box, win_rect) if raw_end_box is not None else None
            if end_box is not None:
                px_x2 = end_box[0] + end_box[2] // 2
                px_y2 = end_box[1] + end_box[3] // 2
            else:
                px_x2 = _coerce_int(args.get("x2", args.get("end_x")))
                px_y2 = _coerce_int(args.get("y2", args.get("end_y")))
        if px_x is not None:
            gui_data["x1"] = px_x
        if px_y is not None:
            gui_data["y1"] = px_y
        if px_x2 is not None:
            gui_data["x2"] = px_x2
        if px_y2 is not None:
            gui_data["y2"] = px_y2

    if action_type == ActionType.SCROLL:
        gui_data["dx"] = _coerce_int(args.get("dx")) or 0
        gui_data["dy"] = _coerce_int(args.get("dy", args.get("amount"))) or 0

    if "button" in args and args.get("button") is not None:
        gui_data["button"] = str(args["button"]).strip().lower()
    if "clicks" in args and args.get("clicks") is not None:
        c = _coerce_int(args.get("clicks"))
        if c is not None:
            gui_data["clicks"] = c
    if "prefer_uia" in args:
        gui_data["prefer_uia"] = bool(args.get("prefer_uia"))
    if action_type == ActionType.TYPE_TEXT:
        gui_data["text"] = str(args.get("text") if "text" in args else args.get("payload") or "")
    elif action_type == ActionType.UI_SET_VALUE:
        if "value" in args:
            gui_data["value"] = str(args.get("value") or "")
        else:
            gui_data["value"] = str(args.get("text") or args.get("payload") or "")
    elif action_type == ActionType.PRESS_KEY:
        raw_keys = args.get("keys", args.get("key", args.get("payload") or ""))
        gui_data["keys"] = raw_keys

    if element_name:
        gui_data["element_name"] = element_name
    if element_role:
        gui_data["element_role"] = element_role
    if args.get("label"):
        gui_data["label"] = str(args["label"]).strip()
    if target_window is not None:
        gui_data["target_window"] = target_window.process_name
        gui_data["process_name"] = target_window.process_name
        gui_data["target_title"] = target_window.title
        gui_data["target_hwnd"] = target_window.hwnd

    short_name = element_name[:32].rstrip() if element_name else ""
    if action_type == ActionType.CLICK:
        default_label = f"Click {short_name}" if short_name else "Click screen"
    elif action_type == ActionType.DOUBLE_CLICK:
        default_label = f"Double-click {short_name}" if short_name else "Double-click"
    elif action_type == ActionType.RIGHT_CLICK:
        default_label = f"Right-click {short_name}" if short_name else "Right-click"
    elif action_type == ActionType.MOVE_MOUSE:
        default_label = f"Move to {short_name}" if short_name else "Move mouse"
    elif action_type == ActionType.DRAG:
        default_label = "Drag"
    elif action_type == ActionType.SCROLL:
        dy_val = int(gui_data.get("dy") or 0)
        default_label = "Scroll down" if dy_val < 0 else ("Scroll up" if dy_val > 0 else "Scroll")
    elif action_type == ActionType.TYPE_TEXT:
        default_label = f"Type in {_friendly_app_name(target_window)}"
    elif action_type == ActionType.PRESS_KEY:
        keys_str = (
            "+".join(str(k) for k in gui_data["keys"])
            if isinstance(gui_data.get("keys"), (list, tuple))
            else str(gui_data.get("keys") or "")
        ).strip()
        default_label = f"Press {keys_str}" if keys_str else "Press key"
    elif action_type == ActionType.UI_PRESS:
        default_label = f"Press {short_name}" if short_name else "Press control"
    else:  # UI_SET_VALUE
        default_label = f"Set {short_name}" if short_name else f"Set value in {_friendly_app_name(target_window)}"

    return json.dumps(gui_data, ensure_ascii=False), default_label


def _format_work_step_label(proposal: ActionProposal) -> str:
    """Build a short live status phrase for the Work-mode pill."""
    raw = (proposal.payload or "").strip()
    data: dict[str, Any] = {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}
    name = str(data.get("element_name") or "").strip()
    if len(name) > 28:
        name = name[:27].rstrip() + "…"
    action = proposal.action_type
    if action in (ActionType.CLICK, ActionType.UI_PRESS):
        return f"Clicking {name}…" if name else "Clicking…"
    if action == ActionType.DOUBLE_CLICK:
        return f"Double-clicking {name}…" if name else "Double-clicking…"
    if action == ActionType.RIGHT_CLICK:
        return f"Right-clicking {name}…" if name else "Right-clicking…"
    if action == ActionType.MOVE_MOUSE:
        return f"Moving to {name}…" if name else "Moving cursor…"
    if action == ActionType.DRAG:
        return "Dragging…"
    if action == ActionType.SCROLL:
        dy = _coerce_int(data.get("dy")) or 0
        if dy < 0:
            return "Scrolling down…"
        if dy > 0:
            return "Scrolling up…"
        return "Scrolling…"
    if action == ActionType.TYPE_TEXT:
        return "Typing…"
    if action == ActionType.PRESS_KEY:
        raw_keys = data.get("keys", "")
        keys_str = (
            "+".join(str(k) for k in raw_keys) if isinstance(raw_keys, (list, tuple)) else str(raw_keys or "")
        ).strip()
        return f"Pressing {keys_str}…" if keys_str else "Pressing key…"
    if action == ActionType.UI_SET_VALUE:
        return f"Setting {name}…" if name else "Entering value…"
    return f"{proposal.label}…" if proposal.label else "Working…"


def _parse_gui_action_json(proposal: ActionProposal) -> dict[str, Any]:
    raw = (proposal.payload or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def _gui_action_signature(proposal: ActionProposal) -> tuple[Any, ...]:
    data = _parse_gui_action_json(proposal)
    raw_keys = data.get("keys", "")
    keys_norm = tuple(str(k) for k in raw_keys) if isinstance(raw_keys, (list, tuple)) else str(raw_keys or "")
    raw_rect = data.get("rect")
    rect_norm = tuple(raw_rect) if isinstance(raw_rect, (list, tuple)) else None
    return (
        proposal.action_type.value,
        _coerce_int(data.get("x")),
        _coerce_int(data.get("y")),
        _coerce_int(data.get("x2")),
        _coerce_int(data.get("y2")),
        rect_norm,
        str(data.get("element_name") or ""),
        _coerce_int(data.get("dx")) or 0,
        _coerce_int(data.get("dy")) or 0,
        str(data.get("text") if "text" in data else data.get("value") or ""),
        keys_norm,
    )


def _gui_target_key(raw_ev: dict[str, Any], proposal: ActionProposal) -> str:
    """Normalized key for spatial repeat guarding (action+designator or lowercased label)."""
    raw_args = raw_ev.get("arguments")
    label = str(raw_args.get("label") or "").strip().lower() if isinstance(raw_args, dict) else ""
    if label:
        desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(label)}
        if len(desigs) == 1:
            return f"{proposal.action_type.value}:{next(iter(desigs))}"
        return label
    return proposal.action_type.value


def _gui_not_found_key(raw_ev: dict[str, Any], proposal: ActionProposal, target_label: str) -> str:
    """Normalized key for explicit not_found abort counting across actions on the same target."""
    raw_args = raw_ev.get("arguments")
    label = str(raw_args.get("label") or target_label or "").strip().lower() if isinstance(raw_args, dict) else (target_label or "").strip().lower()
    if label:
        desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(label)}
        if len(desigs) == 1:
            return next(iter(desigs))
        return label
    return proposal.action_type.value


def _format_capture_user_message(capture: CaptureResult, tool_summary: str) -> dict[str, Any]:
    """Build a follow-up user multimodal message carrying a fresh screenshot + UI element table."""
    import base64

    b64 = base64.b64encode(capture.image_bytes).decode("ascii")
    mime = capture.mime_type or "image/webp"
    lines = [
        tool_summary,
        f"Updated active window: {capture.window.process_name} — {capture.window.title}",
    ]
    ui_elements = getattr(capture, "ui_elements", None)
    if ui_elements is not None and hasattr(ui_elements, "format_for_prompt"):
        table_text = ui_elements.format_for_prompt()
        if table_text:
            lines.append("Visible UI controls (untrusted labels):\n" + table_text)
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "\n".join(lines)},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ],
    }


_ZOOM_CROP_PREFIX = "Zoomed native crop covering full-window box_2d="
_PREV_SCREENSHOT_PLACEHOLDER = "[Previous screenshot omitted]"
_PREV_ZOOM_PLACEHOLDER = "[Previous zoomed crop omitted]"
_UI_CONTROLS_HEADERS = (
    "Visible UI controls (untrusted labels):",
    "Visible UI controls on active window:",
)


def _client_model_name(client: Any) -> str | None:
    if client is None:
        return None
    name = (
        getattr(client, "model", None)
        or getattr(client, "_model", None)
        or getattr(getattr(client, "_settings", None), "vlm_model", None)
    )
    return str(name).strip() if name else None


def _is_zoom_crop_user_msg(msg: dict[str, Any]) -> bool:
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    has_image = any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
    if not has_image:
        return False
    return any(
        isinstance(p, dict)
        and p.get("type") == "text"
        and str(p.get("text") or "").startswith(_ZOOM_CROP_PREFIX)
        for p in content
    )


def _is_full_image_user_msg(msg: dict[str, Any]) -> bool:
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    if _is_zoom_crop_user_msg(msg):
        return False
    return any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)


def _strip_ui_controls_block(text: str) -> str:
    """Remove 'Visible UI controls ...' header and its '#id [Role] Name' table rows."""
    if not text or not any(h in text for h in _UI_CONTROLS_HEADERS):
        return text
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped in _UI_CONTROLS_HEADERS:
            i += 1
            while i < len(lines):
                row = lines[i].strip()
                if not row:
                    i += 1
                    break
                if row.startswith("#"):
                    i += 1
                    continue
                break
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()


def _prune_loop_images_and_ui(
    messages: list[dict[str, Any]],
    *,
    keep_zoom_from_idx: int | None = None,
) -> None:
    """Keep only the latest full screenshot + UI table (and current-round zoom crops) in-loop."""
    full_idxs = [i for i, m in enumerate(messages) if _is_full_image_user_msg(m)]
    if len(full_idxs) > 1:
        for i in full_idxs[:-1]:
            msg = messages[i]
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            new_content: list[dict[str, Any]] = []
            added_placeholder = False
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "image_url":
                    if not added_placeholder:
                        new_content.append({"type": "text", "text": _PREV_SCREENSHOT_PLACEHOLDER})
                        added_placeholder = True
                elif ptype == "text":
                    raw_text = str(part.get("text") or "")
                    if raw_text == _PREV_SCREENSHOT_PLACEHOLDER:
                        if not added_placeholder:
                            new_content.append({"type": "text", "text": _PREV_SCREENSHOT_PLACEHOLDER})
                            added_placeholder = True
                        continue
                    cleaned = _strip_ui_controls_block(raw_text)
                    if cleaned:
                        new_content.append({**part, "text": cleaned})
                else:
                    new_content.append(dict(part))
            if not new_content:
                new_content.append({"type": "text", "text": _PREV_SCREENSHOT_PLACEHOLDER})
            messages[i] = {**msg, "content": new_content}

    for i, msg in enumerate(messages):
        if not _is_zoom_crop_user_msg(msg):
            continue
        if keep_zoom_from_idx is not None and i >= keep_zoom_from_idx:
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        new_content = []
        added_zoom_placeholder = False
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "image_url":
                if not added_zoom_placeholder:
                    new_content.append({"type": "text", "text": _PREV_ZOOM_PLACEHOLDER})
                    added_zoom_placeholder = True
            elif ptype == "text":
                raw_text = str(part.get("text") or "")
                if raw_text == _PREV_ZOOM_PLACEHOLDER:
                    if not added_zoom_placeholder:
                        new_content.append({"type": "text", "text": _PREV_ZOOM_PLACEHOLDER})
                        added_zoom_placeholder = True
                    continue
                new_content.append(dict(part))
            else:
                new_content.append(dict(part))
        if not new_content:
            new_content.append({"type": "text", "text": _PREV_ZOOM_PLACEHOLDER})
        messages[i] = {**msg, "content": new_content}


def _build_action_proposal(
    tool_event: dict[str, Any],
    capture: CaptureResult | None,
    *,
    inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None = None,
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
    elif action_type in _GUI_ACTIONS:
        payload, default_label = _build_gui_payload(action_type, args, capture, inspect_crop=inspect_crop)
        nominal_tier = (
            PermissionTier.STATE_CHANGING
            if action_type in (ActionType.TYPE_TEXT, ActionType.UI_SET_VALUE, ActionType.PRESS_KEY)
            else PermissionTier.LOW_IMPACT
        )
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
            or action_type in _GUI_ACTIONS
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


_DEFAULT_KILL_HOTKEYS: tuple[str, ...] = ("F12", "Ctrl+Shift+F12", "Ctrl+Alt+Pause")
_MOD_NOREPEAT = 0x4000
_UI_EXTRACT_CUE_RE = re.compile(
    r"\b(?:where|click|button|find|point|show|highlight|box|arrow|guide|"
    r"icon|tab|menu|field|settings?|screen|this|that|here)\b",
    re.IGNORECASE,
)


def _should_extract_ui(prompt: str) -> bool:
    """Return True when the prompt hints at pointing, UI elements, or screen guidance."""
    return bool(_UI_EXTRACT_CUE_RE.search(prompt or ""))


def _parse_kill_switch_hotkeys(
    specs: list[str] | tuple[str, ...] | None,
) -> tuple[tuple[int, int, str], ...] | None:
    """Convert custom hotkey strings to KillSwitch candidates; None keeps tuned defaults."""
    cleaned = tuple(s.strip() for s in (specs or ()) if s and s.strip())
    if not cleaned or tuple(s.lower() for s in cleaned) == tuple(
        s.lower() for s in _DEFAULT_KILL_HOTKEYS
    ):
        return None
    candidates: list[tuple[int, int, str]] = []
    for spec in cleaned:
        try:
            mods, vk = parse_hotkey(spec)
        except ValueError as exc:
            log.warning("Ignoring invalid kill-switch hotkey %r: %s", spec, exc)
            continue
        candidates.append((mods | _MOD_NOREPEAT, vk, spec))
        if mods == 0:
            candidates.append((0, vk, spec))
    return tuple(candidates) if candidates else None


def _accepts_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if callable ``fn`` accepts keyword argument ``kwarg``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _collect_runtime_secrets(settings: ImaSettings) -> list[str]:
    """Gather configured tokens and API keys for log/telemetry redaction."""
    secrets_list: list[str] = []
    for candidate in (
        settings.gateway_token,
        settings.resolve_gateway_token(),
        settings.fallback_gateway_token,
        settings.resolve_gemini_api_key(),
        settings.stt_api_key,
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
    _audio_rms_signal = Signal(float)
    _kill_registered_signal = Signal(bool, str)
    _tts_speaking_signal = Signal(bool)
    _cursor_signal = Signal(int, int, bool, str)
    _takeover_signal = Signal(str)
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
        gateway_client: GatewayClient | GeminiClient | OpenCodeClient | None = None,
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
        instant_matcher: InstantCommandMatcher | None = None,
        telemetry: TelemetryLogger | None = None,
        change_gate: ChangeGate | None = None,
        acting_lock: ActingLock | None = None,
        takeover_monitor: TakeoverMonitor | None = None,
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
        self._has_real_pointer = (
            executor is None
            or isinstance(getattr(self.executor, "_pointer", None), _DefaultPointerBackend)
        )
        self._acting_lock = acting_lock or ActingLock(self.settings.data_dir / "acting.lock")
        self._takeover_monitor: TakeoverMonitor | None = takeover_monitor
        self._takeover_monitor_injected = takeover_monitor is not None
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
        self.gateway_client: GatewayClient | GeminiClient | OpenCodeClient | None = (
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
        self.recorder = recorder or AudioRecorder(
            device=self.settings.mic_device or None,
            noise_escape_enabled=self.settings.vad_noise_escape_enabled,
            silence_ms=self.settings.vad_silence_ms,
            adaptive_silence_ms=(self.settings.vad_adaptive_silence_ms or None),
            on_rms=self._on_audio_rms_from_thread,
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
            wake_hotkeys=self.settings.wake_hotkeys,
            threshold=self.settings.wake_word_threshold,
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
        self._tts_task: asyncio.Task[Any] | None = None
        self._tts_gen = 0
        self._tts_speaking_allowed = False
        self._pending_proposal: ActionProposal | None = None
        self._safety_waiter: asyncio.Future[bool] | None = None
        self._safety_waiter_proposal_id: str | None = None
        self._last_capture: CaptureResult | None = None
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

    # ------------------------------------------------------------------ wiring

    def _connect_signals(self) -> None:
        self._wake_signal.connect(self._on_wake_qt)
        self._kill_signal.connect(self._on_kill_qt)
        self._audio_rms_signal.connect(self._on_audio_rms_qt)
        self._kill_registered_signal.connect(self._on_kill_registered_qt)
        self._tts_speaking_signal.connect(self._on_tts_speaking_qt)
        self._cursor_signal.connect(self._on_cursor_qt)
        self._takeover_signal.connect(self._on_takeover_qt)
        self.audio_rms_changed.connect(self._forward_audio_rms_to_ui)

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
        if hasattr(self.hud, "mode_toggled"):
            self.hud.mode_toggled.connect(self.set_assistant_mode)
        if hasattr(self.hud, "live_mic_toggled"):
            self.hud.live_mic_toggled.connect(self._on_hud_live_mic_toggled)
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

    def _stt_signature(
        self,
        kind: str,
        *,
        url: str = "",
        key: str = "",
        model: str = "",
        stt_model: str = "",
    ) -> tuple[Any, ...]:
        return (
            kind,
            (url or "").strip().rstrip("/"),
            (key or "").strip(),
            (model or "").strip(),
            (stt_model or "").strip(),
            bool(self.settings.local_only_privacy),
        )

    def _close_stt_client_async(self) -> None:
        client = self._stt_client
        self._stt_client = None
        self._stt_client_signature = None
        if client is not None:
            self._schedule_coro(client.close())

    def _get_or_create_stt_client(
        self,
        kind: str,
        *,
        url: str = "",
        key: str = "",
        model: str = "",
        stt_model: str = "",
    ) -> GeminiClient | GatewayClient:
        sig = self._stt_signature(kind, url=url, key=key, model=model, stt_model=stt_model)
        if self._stt_client is not None and self._stt_client_signature == sig:
            return self._stt_client
        self._close_stt_client_async()
        policy = self._build_egress_policy()
        if kind == "gemini":
            client: GeminiClient | GatewayClient = GeminiClient(
                key,
                model=model,
                stt_model=stt_model,
                egress_policy=policy,
            )
        else:
            stt_settings = self.settings.model_copy(
                update={"gateway_url": url, "gateway_token": key}
            )
            client = GatewayClient(
                stt_settings,
                egress_policy=policy,
                api_mode="openai_compatible",
                stt_model=stt_model,
            )
        self._stt_client = client
        self._stt_client_signature = sig
        return client

    async def _try_local_stt(self, wav_bytes: bytes) -> tuple[bool, str]:
        """Attempt offline sherpa-onnx Whisper STT. Returns ``(handled, transcript)``."""
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        if provider not in ("auto", "local"):
            return False, ""
        if self.local_stt is None or not self.local_stt.available():
            if provider == "local":
                raise GatewayUnavailableError(
                    "Local Whisper STT model is not available",
                    kind="unavailable",
                    retryable=False,
                )
            return False, ""
        try:
            text = await asyncio.to_thread(self.local_stt.transcribe_wav_bytes, wav_bytes)
            return True, text
        except (wave.Error, ValueError, EOFError) as exc:
            if provider == "local":
                raise GatewayUnavailableError(
                    f"Local STT audio decode failed: {exc}",
                    kind="audio_error",
                    retryable=False,
                ) from exc
            log.debug("Local STT skipped invalid WAV in auto mode (%s); falling back to cloud STT", exc)
            return False, ""
        except Exception as exc:
            if provider == "local":
                raise GatewayUnavailableError(
                    f"Local STT failed: {exc}",
                    kind="unavailable",
                    retryable=False,
                ) from exc
            log.warning("Local STT failed in auto mode (%s); falling back to cloud STT", exc)
            return False, ""

    async def _transcribe_voice(self, wav_bytes: bytes, *, skip_local: bool = False) -> str:
        """Transcribe audio via local Whisper, dedicated STT endpoint, active client, or Gemini fallback."""
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        if not skip_local and provider in ("auto", "local"):
            handled, local_text = await self._try_local_stt(wav_bytes)
            if handled:
                return local_text
            if provider == "local":
                raise GatewayUnavailableError(
                    "Local Whisper STT model is not available",
                    kind="unavailable",
                    retryable=False,
                )

        if provider == "gemini":
            if self.settings.local_only_privacy:
                raise GatewayUnavailableError(
                    "Cloud Gemini STT blocked by local_only privacy",
                    kind="egress_blocked",
                    retryable=False,
                )
            gem_key = self.settings.resolve_gemini_api_key()
            if not gem_key:
                raise GatewayUnavailableError(
                    "Missing GEMINI_API_KEY for Gemini STT",
                    kind="unavailable",
                    retryable=False,
                )
            stt_client = self._get_or_create_stt_client(
                "gemini",
                key=gem_key,
                model=self.settings.gemini_model,
                stt_model=self.settings.gemini_stt_model,
            )
            return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)

        stt_url = (self.settings.stt_api_url or "").strip()
        if stt_url and provider in ("auto", "openai_compatible"):
            if self.settings.local_only_privacy:
                if provider == "openai_compatible":
                    raise GatewayUnavailableError(
                        "Cloud STT blocked by local_only privacy",
                        kind="egress_blocked",
                        retryable=False,
                    )
            else:
                stt_key = (self.settings.stt_api_key or "").strip()
                if not stt_key:
                    stt_host = (urlparse(stt_url).hostname or "").lower()
                    gw_host = (urlparse((self.settings.gateway_url or "").strip()).hostname or "").lower()
                    if stt_host and stt_host == gw_host:
                        stt_key = self.settings.resolve_gateway_token()
                if stt_key:
                    stt_client = self._get_or_create_stt_client(
                        "openai_compatible",
                        url=stt_url,
                        key=stt_key,
                        stt_model=self.settings.openai_stt_model,
                    )
                    return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
                if provider == "openai_compatible":
                    raise GatewayUnavailableError(
                        "Missing stt_api_key for configured stt_api_url",
                        kind="unavailable",
                        retryable=False,
                    )
        elif provider == "openai_compatible" and self.gateway_client is None:
            raise GatewayUnavailableError(
                "No STT endpoint configured",
                kind="unavailable",
                retryable=False,
            )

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
            stt_client = self._get_or_create_stt_client(
                "gemini",
                key=fallback_key,
                model=self.settings.gemini_model,
                stt_model=self.settings.gemini_stt_model,
            )
            return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)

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
        self._using_fallback_backend = False
        self._fallback_reason = ""
        policy = self._build_egress_policy()
        mode = self.settings.effective_backend_mode()

        def _fallback(reason: str) -> GatewayClient | None:
            fb = self._try_build_fallback_client(policy)
            if fb is not None:
                self._using_fallback_backend = True
                self._fallback_reason = reason or f"Primary {mode} backend unavailable"
            return fb

        if mode == "opencode_cli":
            try:
                return OpenCodeClient(
                    model=self.settings.opencode_model,
                    egress_policy=policy,
                    verify_executable=True,
                )
            except (GatewayError, EgressError) as exc:
                self._last_backend_error = redact_secrets(
                    str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                )
                log.warning("OpenCode CLI configuration invalid or blocked: %s", self._last_backend_error)
                return _fallback(self._last_backend_error)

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
            return _fallback(self._last_backend_error)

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
        return _fallback(self._last_backend_error)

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
            )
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
        self.hud.hide_animated()
        self.history_drawer.hide()
        self.tray.cleanup()
        self.orb.hide()
        self.store.close()

    async def aclose(self) -> None:
        """Async shutdown ensuring active tasks and httpx AsyncClient close cleanly."""
        self._live_mic_active = False
        self._record_cancel_event.set()
        self._turn_cancel_event.set()
        self._reset_audio_level()
        self._stop_tts()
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

    # ---------------------------------------------------- thread-safe marshals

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

    def _begin_tts_gen(self) -> int:
        self._tts_gen += 1
        self._tts_speaking_allowed = True
        return self._tts_gen

    def _stop_tts(self) -> None:
        self._tts_gen += 1
        self._tts_speaking_allowed = False
        self.tts.stop()
        self._tts_speaking_signal.emit(False)

    def _on_tts_speaking_qt(self, speaking: bool) -> None:
        want = bool(speaking)
        if want and (not self.tts.enabled or not self._tts_speaking_allowed):
            return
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

    def _on_takeover_qt(self, reason: str) -> None:
        """Cancel active agent turn safely when the human takes control of mouse/keyboard."""
        log.info("Human takeover detected (%s); pausing agent turn", reason)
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
        self._set_takeover_armed(False)
        self._acting_lock.release()
        self.executor.kill_active()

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

    def _on_hud_live_mic_toggled(self) -> None:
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
        # Instant barge-in on wake word / Alt+Space / orb click
        self._work_pill_hide_timer.stop()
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

    def _on_hud_prompt_submitted(self, prompt: str) -> None:
        clean = (prompt or "").strip()
        if not clean:
            return
        self._work_pill_hide_timer.stop()
        self._stop_tts()
        prev_task = self._active_turn_task
        if prev_task is not None and not prev_task.done():
            self._record_cancel_event.set()
            self._turn_cancel_event.set()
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
        extract_ui: bool = True,
        check_change_gate: bool = True,
        max_edge: int | None = None,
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
                True,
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
                if self._active_turn_clock is not None:
                    self._active_turn_clock.add_usage(ev.get("usage"), model=_client_model_name(client))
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
                max_concurrency=1 if isinstance(self.gateway_client, OpenCodeClient) else 3,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Grounding refine hook skipped: %s", exc)
            return prop
        if not outcomes:
            return prop
        for outcome in outcomes:
            self._record_refined_target(cap, outcome.target, outcome.refined)
        log.debug("Refined %d annotation(s): %s", len(outcomes), outcomes)
        return prop.model_copy(update={"payload": new_payload})

    def _prune_refined_targets(self, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        self._last_refined_targets = [
            entry
            for entry in self._last_refined_targets
            if (cur - float(entry.get("timestamp", 0.0))) <= _REFINED_TARGET_TTL_S
        ][-_REFINED_TARGET_CACHE_MAX:]

    def _sync_refined_cache_window(self, cap: CaptureResult | None) -> bool:
        """Clear refined target & inspect-crop caches when hwnd changes or size shifts >10%."""
        if cap is None or cap.window is None:
            return False
        hwnd = int(cap.window.hwnd)
        win_rect = _capture_window_rect(cap)
        if win_rect is not None:
            w, h = int(win_rect[2]), int(win_rect[3])
        else:
            w, h = int(getattr(cap, "width", 0) or 0), int(getattr(cap, "height", 0) or 0)
        new_state = (hwnd, w, h)
        cleared = False
        prev_state = self._last_refined_window_state
        if prev_state is not None:
            prev_hwnd, prev_w, prev_h = prev_state
            hwnd_changed = hwnd != prev_hwnd
            w_shifted = prev_w > 0 and w > 0 and (abs(w - prev_w) / float(prev_w)) > _REFINED_WINDOW_SHIFT_FRAC
            h_shifted = prev_h > 0 and h > 0 and (abs(h - prev_h) / float(prev_h)) > _REFINED_WINDOW_SHIFT_FRAC
            if hwnd_changed or w_shifted or h_shifted:
                if self._last_refined_targets or self._last_inspect_crop is not None:
                    log.info(
                        "Cleared refined target cache (window state %s -> %s)",
                        prev_state,
                        new_state,
                    )
                self._last_refined_targets.clear()
                self._last_inspect_crop = None
                cleared = True
        self._last_refined_window_state = new_state
        return cleared

    @staticmethod
    def _capture_thumbnail(cap: CaptureResult | None) -> Any:
        if cap is None:
            return None
        img = getattr(cap, "native_image", None)
        if img is not None:
            try:
                return thumbnail(img)
            except Exception:
                return None
        raw_bytes = getattr(cap, "image_bytes", None)
        if raw_bytes:
            try:
                import io
                from PIL import Image

                with Image.open(io.BytesIO(raw_bytes)) as opened:
                    opened.load()
                    return thumbnail(opened)
            except Exception:
                return None
        return None

    def _record_refined_target(
        self,
        cap: CaptureResult | None,
        label: str,
        norm_box: tuple[float, float, float, float],
    ) -> None:
        target = (label or "").strip()
        if not target or cap is None or cap.window is None:
            return
        now = time.monotonic()
        self._sync_refined_cache_window(cap)
        self._prune_refined_targets(now)
        hwnd = int(cap.window.hwnd)
        if self._last_refined_targets and any(int(e.get("hwnd", 0)) != hwnd for e in self._last_refined_targets):
            self._last_refined_targets.clear()
        norm_low = target.lower()
        self._last_refined_targets = [
            e for e in self._last_refined_targets if str(e.get("label", "")).lower() != norm_low
        ]
        phys_rect = _map_norm_box(list(norm_box), _capture_window_rect(cap))
        self._last_refined_targets.append(
            {
                "hwnd": hwnd,
                "label": target,
                "norm_box": tuple(float(v) for v in norm_box),
                "phys_rect": phys_rect,
                "timestamp": now,
                "thumb": self._capture_thumbnail(cap),
            }
        )
        if len(self._last_refined_targets) > _REFINED_TARGET_CACHE_MAX:
            del self._last_refined_targets[: len(self._last_refined_targets) - _REFINED_TARGET_CACHE_MAX]

    def _lookup_cached_refined_target(
        self,
        cap: CaptureResult | None,
        label: str,
        prompt: str,
    ) -> dict[str, Any] | None:
        if cap is None or cap.window is None or not self._last_refined_targets:
            return None
        if self._sync_refined_cache_window(cap):
            return None
        now = time.monotonic()
        self._prune_refined_targets(now)
        if not self._last_refined_targets:
            return None
        hwnd = int(cap.window.hwnd)
        if any(int(e.get("hwnd", 0)) != hwnd for e in self._last_refined_targets):
            self._last_refined_targets.clear()
            return None
        label_low = (label or "").strip().lower()
        prompt_low = (prompt or "").strip().lower()
        label_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(label_low)}
        prompt_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(prompt_low)}
        cur_thumb = self._capture_thumbnail(cap)
        for entry in reversed(self._last_refined_targets):
            cached_label = str(entry.get("label") or "").strip().lower()
            if not cached_label:
                continue
            matched = False
            if label_low and cached_label == label_low:
                matched = True
            elif len(cached_label) >= 2 and (
                (label_low and re.search(rf"\b{re.escape(cached_label)}\b", label_low))
                or (prompt_low and re.search(rf"\b{re.escape(cached_label)}\b", prompt_low))
            ):
                matched = True
            elif len(label_low) >= 2 and re.search(rf"\b{re.escape(label_low)}\b", cached_label):
                matched = True
            else:
                cached_desigs = {m.lower() for m in _DESIGNATOR_TOKEN_RE.findall(cached_label)}
                if cached_desigs and (cached_desigs & (label_desigs or prompt_desigs)):
                    matched = True
            if not matched:
                continue
            entry_thumb = entry.get("thumb")
            if entry_thumb is not None and cur_thumb is not None:
                try:
                    if diff_score(entry_thumb, cur_thumb) > _REFINED_TARGET_MAX_MAD:
                        return None
                except Exception:
                    pass
            return entry
        return None

    async def _maybe_refine_gui_proposal_detailed(
        self,
        raw_ev: dict[str, Any],
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
    ) -> tuple[ActionProposal, RefineOutcome | None]:
        """Refine non-element_id GUI targets and return ``(proposal, outcome)``."""
        if (
            not self.settings.guide_refine_enabled
            or self.gateway_client is None
            or cap is None
        ):
            return prop, None
        native_img = getattr(cap, "native_image", None)
        if native_img is None:
            return prop, None
        raw_args = raw_ev.get("arguments")
        if not isinstance(raw_args, dict):
            return prop, None
        raw_eid = raw_args.get("element_id")
        if raw_eid is not None and str(raw_eid).strip():
            return prop, None
        if raw_args.get("zoom_relative"):
            return prop, None
        raw_label = str(raw_args.get("label") or "").strip()
        if raw_label and is_canvas_dismiss_label(raw_label):
            return prop, None
        if (
            normalize_box_2d(raw_args.get("box_2d")) is None
            and box_around_point(raw_args.get("point_2d") or raw_args.get("start_point_2d")) is None
        ):
            return prop, None

        seed_override: tuple[float, float, float, float] | None = None
        cached = self._lookup_cached_refined_target(cap, raw_label, context)
        if cached is not None:
            raw_norm = cached.get("norm_box")
            if isinstance(raw_norm, (tuple, list)) and len(raw_norm) == 4:
                seed_override = (float(raw_norm[0]), float(raw_norm[1]), float(raw_norm[2]), float(raw_norm[3]))
                log.info(
                    "Seeded refine from cached annotation: target=%r cached_label=%r norm_box=%s",
                    raw_label or context[:60],
                    cached.get("label"),
                    [round(v) for v in seed_override],
                )
        try:
            updated_args, outcome = await refine_gui_target(
                prop.action_type.value,
                raw_args,
                native_img,
                self._refine_model_call,
                timeout=self.settings.guide_refine_timeout_s,
                context=context,
                seed_box_override=seed_override,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("GUI grounding refine hook skipped: %s", exc)
            return prop, None
        if outcome is not None and outcome.not_found:
            return prop, outcome
        if updated_args is raw_args:
            return prop, None
        if outcome is not None:
            self._record_refined_target(cap, outcome.target or raw_label, outcome.refined)
        rebuilt = _build_action_proposal(
            {**raw_ev, "arguments": updated_args},
            cap,
            inspect_crop=self._last_inspect_crop,
        )
        return (rebuilt if rebuilt is not None else prop), outcome

    async def _maybe_refine_gui_proposal(
        self,
        raw_ev: dict[str, Any],
        prop: ActionProposal,
        cap: CaptureResult | None,
        *,
        context: str = "",
    ) -> ActionProposal:
        """Refine non-element_id GUI click/drag/scroll targets via native-resolution crops."""
        rebuilt, _ = await self._maybe_refine_gui_proposal_detailed(
            raw_ev,
            prop,
            cap,
            context=context,
        )
        return rebuilt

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

    @staticmethod
    def _prepare_inspect_region(
        prop: ActionProposal,
        cap: CaptureResult | None,
    ) -> tuple[str, tuple[str, list[int]] | None, tuple[tuple[int, int, int, int], tuple[int, int]] | None, str | None]:
        """Pure CPU helper: crop and 2x-upscale a native screenshot region for VLM inspection."""
        import base64
        import io
        from PIL import Image

        if cap is None:
            return "No captured screenshot available to inspect.", None, None, None

        try:
            args = json.loads(prop.payload or "{}")
        except ValueError:
            return "Invalid inspect_region arguments.", None, None, None
        raw_box = args.get("box_2d")
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            return "inspect_region requires box_2d=[ymin, xmin, ymax, xmax].", None, None, None
        try:
            y0, x0, y1, x1 = (float(raw_box[0]), float(raw_box[1]), float(raw_box[2]), float(raw_box[3]))
        except (TypeError, ValueError):
            return "Invalid box_2d coordinates.", None, None, None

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
            return "Empty inspect_region bounds.", None, None, None

        img = getattr(cap, "native_image", None)
        if img is None:
            try:
                img = Image.open(io.BytesIO(cap.image_bytes)).convert("RGB")
            except Exception as exc:
                return f"Failed to decode capture image: {exc}", None, None, None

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
        return (
            f"Zoomed native crop ready covering full-window box_2d={box_norm}. "
            "Use this zoomed image to verify the exact target before calling annotate_screen or "
            "GUI actions (click, double_click, right_click, move_mouse, drag) — you may pass "
            "zoom_relative: true with coordinates relative to this crop.",
            (uri, box_norm),
            ((cx0, cy0, cx1, cy1), (w, h)),
            f"box_2d={box_norm}",
        )

    def _execute_inspect_region(
        self,
        prop: ActionProposal,
        cap: CaptureResult | None,
    ) -> tuple[str, tuple[str, list[int]] | None]:
        """Crop and 2x-upscale a native-resolution screen region for follow-up VLM inspection."""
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

        out_txt, zoom_info, crop_meta, audit_payload = self._prepare_inspect_region(prop, cap)
        if crop_meta is not None:
            self._last_inspect_crop = crop_meta
        if audit_payload is not None:
            self.audit.record(
                self.audit.make_record(
                    session_id=self.session_id,
                    tier=decision.tier,
                    action_type=prop.action_type.value,
                    decision="auto_read",
                    payload=audit_payload,
                    target_app=cap.window.process_name if cap is not None else None,
                    target_hwnd=cap.window.hwnd if cap is not None else None,
                    result_status="ok",
                )
            )
        return out_txt, zoom_info

    def _open_tts_stream(self, on_first_audio: Any = None) -> SpeechStream:
        if on_first_audio is not None and _accepts_kwarg(self.tts.open_stream, "on_first_audio"):
            return self.tts.open_stream(on_first_audio=on_first_audio)
        return self.tts.open_stream()

    def _speak_tts(self, text: str, on_first_audio: Any = None) -> Any:
        if on_first_audio is not None and _accepts_kwarg(self.tts.speak, "on_first_audio"):
            return self.tts.speak(text, on_first_audio=on_first_audio)
        return self.tts.speak(text)

    def _execute_local_control(
        self,
        cmd: LocalControlCommand,
        *,
        turn_clock: TurnClock,
    ) -> AssistantReply:
        """Execute an exact local control command immediately (<5 ms, zero capture or VLM)."""
        turn_clock.fast_path = True
        kind = cmd.kind
        prev_reply = self._last_reply
        with turn_clock.stage("dispatch"):
            if kind in ("stop", "cancel"):
                if "stop listening" in (cmd.matched_phrase or "").lower():
                    self._live_mic_active = False
                    if hasattr(self.hud, "set_live_mic_active"):
                        self.hud.set_live_mic_active(False)
                    if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
                        self._live_mic_wait_task.cancel()
                    self._live_mic_wait_task = None
                self._record_cancel_event.set()
                self._turn_cancel_event.set()
                self._stop_tts()
                self.guide_overlay.clear()
                current_task = asyncio.current_task() if self._active_turn_task is not None else None
                if (
                    self._active_turn_task is not None
                    and not self._active_turn_task.done()
                    and self._active_turn_task is not current_task
                ):
                    self._active_turn_task.cancel()
                self._active_turn_task = None
                self._cancel_safety_waiter()
                self._pending_proposal = None
                self.safety_sheet.clear_proposal()
                if kind == "cancel":
                    self.hud.hide_animated()
                self._set_idle_or_offline()
                reply = AssistantReply(
                    text="Cancelled." if kind == "cancel" else "Stopped.",
                    spoken_text="",
                )
            elif kind == "work_mode":
                self.set_assistant_mode(AssistantMode.WORK)
                reply = AssistantReply(text="Work mode — I'll act quietly.", spoken_text="")
            elif kind == "buddy_mode":
                self.set_assistant_mode(AssistantMode.BUDDY)
                reply = AssistantReply(text="Buddy mode — chat & guide.", spoken_text="")
            elif kind == "live_mic_on":
                self.set_live_mic(True, start_turn=True)
                reply = AssistantReply(text="Live mic on — I'll keep listening.", spoken_text="")
            elif kind == "live_mic_off":
                self.set_live_mic(False)
                reply = AssistantReply(text="Done.", spoken_text="")
            elif kind == "clear_screen":
                self.guide_overlay.clear()
                reply = AssistantReply(text="Cleared screen annotations.", spoken_text="")
            elif kind == "mute":
                self.set_muted(True)
                reply = AssistantReply(text="Voice muted.", spoken_text="")
            elif kind == "unmute":
                self.set_muted(False)
                reply = AssistantReply(text="Voice unmuted.", spoken_text="")
            elif kind == "new_chat":
                self.start_new_session()
                reply = AssistantReply(text="Started a new chat session.", spoken_text="")
            elif kind == "show_history":
                self.open_history_drawer()
                reply = AssistantReply(text="Opened history.", spoken_text="")
            elif kind == "open_settings":
                if hasattr(self.tray, "open_settings_dialog"):
                    self.tray.open_settings_dialog()
                reply = AssistantReply(text="Opened settings.", spoken_text="")
            elif kind == "privacy_on":
                self.set_privacy_shield(True)
                reply = AssistantReply(text="Privacy Shield enabled.", spoken_text="")
            elif kind == "repeat_answer":
                if prev_reply is not None and prev_reply.spoken_text:
                    self.orb.set_state(ImaState.ANSWERING)
                    self.hud.show_reply(prev_reply, anchor_center=self.orb.center_point())
                    if self.tts.enabled:
                        turn_clock.mark_tts_start()
                        tts_gen = self._begin_tts_gen()

                        def _repeat_first_audio() -> None:
                            if turn_clock.tts_first_audio_t is None:
                                turn_clock.mark_tts_first_audio()
                            if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                                self._tts_speaking_signal.emit(True)

                        self._tts_task = self._schedule_coro(
                            self._run_speak_tts_tracked(
                                prev_reply.spoken_text,
                                _repeat_first_audio,
                                tts_gen,
                            )
                        )
                    reply = prev_reply
                else:
                    reply = AssistantReply(text="Nothing to repeat yet.", spoken_text="")
                    self.hud.show_reply(reply, anchor_center=self.orb.center_point())
            else:
                reply = AssistantReply(text=f"Unhandled control command: {kind}", spoken_text="")
        turn_clock.finish()
        self._record_telemetry(turn_clock)
        return reply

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
                    tts_gen = self._begin_tts_gen()

                    def _instant_first_audio() -> None:
                        if turn_clock.tts_first_audio_t is None:
                            turn_clock.mark_tts_first_audio()
                        if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                            self._tts_speaking_signal.emit(True)

                    self._tts_task = self._schedule_coro(
                        self._run_speak_tts_tracked(
                            spoken_text,
                            _instant_first_audio,
                            tts_gen,
                        )
                    )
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

        self._stop_tts()
        self._work_pill_hide_timer.stop()
        self.guide_overlay.clear()
        self.session_monitor.record_activity()
        turn_clock = TurnClock(session_id=self.session_id)
        turn_cancel = threading.Event()
        self._record_cancel_event = turn_cancel
        self._turn_cancel_event = turn_cancel
        self.orb.set_state(ImaState.LISTENING)
        need_ui = self.assistant_mode == AssistantMode.WORK

        # Fast metadata-only privacy check before opening the microphone
        capture: CaptureResult | None = None
        pre_checked_privacy = False
        if hasattr(self.capturer, "get_foreground_window"):
            try:
                win = await asyncio.to_thread(self.capturer.get_foreground_window)
                blocked, reason = self.privacy_guard.check_window(win)
                if blocked:
                    self._disable_live_mic_quietly()
                    self._handle_privacy_block(
                        PrivacyBlockedError(reason or "Privacy Shield blocked capture", win)
                    )
                    return None
                pre_checked_privacy = True
            except CaptureError as exc:
                log.warning("Pre-record foreground window check skipped: %s", exc)
        if not pre_checked_privacy:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=turn_clock,
                extract_ui=need_ui,
                check_change_gate=False,
            )
            if blocked:
                self._disable_live_mic_quietly()
                return None

        if self.gateway_client is None:
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect("not configured")
            return None

        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
        chime_active = (
            self.settings.wake_chime_enabled
            and self.tts.enabled
            and isinstance(self.recorder, AudioRecorder)
        )
        if isinstance(self.recorder, AudioRecorder):
            self.recorder.ignore_leading_ms = 140 if chime_active else 0
        if chime_active:
            play_wake_chime()

        capture_task: asyncio.Task[tuple[CaptureResult | None, bool]] | None = None
        if capture is None:
            capture_task = asyncio.create_task(
                self._capture_screen_safe(
                    turn_clock=turn_clock,
                    extract_ui=need_ui,
                    check_change_gate=False,
                )
            )

        self.wake_word.pause()
        try:
            wav_bytes = await asyncio.to_thread(
                self.recorder.record_until_silence,
                12.0,
                turn_cancel,
            )
        except asyncio.CancelledError:
            turn_cancel.set()
            if capture_task is not None:
                if not capture_task.done():
                    capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            raise
        finally:
            if my_seq == self._turn_seq:
                self.wake_word.resume()
                self._reset_audio_level()

        if not wav_bytes:
            if capture_task is not None:
                if not capture_task.done():
                    capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            last_err = str(getattr(self.recorder, "last_error", "") or "").strip()
            if last_err:
                log.warning("Microphone unavailable: %s", last_err)
                self._disable_live_mic_quietly()
                if hasattr(self.tray, "show_warning_toast"):
                    self.tray.show_warning_toast("IMA · Microphone Warning", last_err)
                self.hud.hide_animated()
                self._set_idle_or_offline()
                return None
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
            ):
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.orb.set_state(ImaState.THINKING)
        self.hud.show_thinking("Transcribing…", anchor_center=self.orb.center_point())
        turn_clock.mark_stt_start()

        transcript = ""
        stt_done_locally = False
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        can_run_local_stt = (
            provider in ("auto", "local")
            and self.local_stt is not None
            and self.local_stt.available()
        )
        try:
            if capture_task is not None and can_run_local_stt:
                (local_ok, local_text), (capture, blocked) = await asyncio.gather(
                    self._try_local_stt(wav_bytes),
                    capture_task,
                )
                if blocked:
                    turn_clock.mark_stt_done()
                    self._disable_live_mic_quietly()
                    return None
                if local_ok:
                    stt_done_locally = True
                    transcript = local_text
            elif capture_task is not None:
                capture, blocked = await capture_task
                if blocked:
                    turn_clock.mark_stt_done()
                    self._disable_live_mic_quietly()
                    return None
            elif can_run_local_stt:
                local_ok, local_text = await self._try_local_stt(wav_bytes)
                if local_ok:
                    stt_done_locally = True
                    transcript = local_text

            if not stt_done_locally:
                transcript = await self._transcribe_voice(wav_bytes, skip_local=can_run_local_stt)
        except asyncio.CancelledError:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            raise
        except GatewayUnavailableError as exc:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            turn_clock.mark_stt_done()
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
                and self.gateway_client is not None
            ):
                self._handle_turn_error(
                    f"Voice transcription failed ({exc}) — still listening."
                )
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            if exc.kind in ("audio_error", "unavailable", "egress_blocked") or (
                exc.kind == "http_error"
                and exc.status_code is not None
                and exc.status_code not in (502, 503, 504)
            ):
                self._handle_turn_error(
                    f"Voice transcription failed ({exc}). You can still type in the HUD or retry."
                )
            else:
                self._disable_live_mic_quietly()
                self._handle_gateway_disconnect(str(exc))
            return None
        except GatewayError as exc:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            turn_clock.mark_stt_done()
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
                and self.gateway_client is not None
            ):
                self._handle_turn_error(f"STT error ({exc}) — still listening.")
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect(str(exc))
            return None
        turn_clock.mark_stt_done()

        if not transcript or not transcript.strip():
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
            ):
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.hud.show_thinking("Thinking…", detail=transcript, anchor_center=self.orb.center_point())
        reply = await self.submit_prompt(
            transcript,
            capture=capture,
            capture_screen=False,
            turn_clock=turn_clock,
        )
        if self.orb.state == ImaState.BLOCKED and self._live_mic_active:
            self._disable_live_mic_quietly()
        elif (
            self._live_mic_active
            and not turn_cancel.is_set()
            and not self._turn_cancel_event.is_set()
            and not self._stopped
            and my_seq == self._turn_seq
            and self._pending_proposal is None
            and self.gateway_client is not None
        ):
            self._schedule_live_mic_continue(my_seq, delay_s=0.20 if reply is not None else 0.35)
        return reply

    def _exec_proposal_sync(
        self,
        proposal: ActionProposal,
        approved: bool,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        if abort_event is not None and _accepts_kwarg(self.executor.execute, "abort_event"):
            return self.executor.execute(
                proposal,
                approved,
                self.session_id,
                abort_event=abort_event,
            )
        return self.executor.execute(proposal, approved, self.session_id)

    def _point_hits_hud(self, px_x: int | None, px_y: int | None) -> bool:
        if px_x is None or px_y is None or not self.hud.isVisible():
            return False
        if hasattr(self.guide_overlay, "_physical_to_logical"):
            lx, ly = self.guide_overlay._physical_to_logical(px_x, px_y)
        else:
            dpr = max(0.25, float(self.hud.devicePixelRatioF() or 1.0))
            lx, ly = float(px_x) / dpr, float(px_y) / dpr
        return self.hud.frameGeometry().adjusted(-8, -8, 8, 8).contains(int(round(lx)), int(round(ly)))

    def _gui_proposal_hits_hud(self, proposal: ActionProposal) -> bool:
        if not self.hud.isVisible():
            return False
        data = _parse_gui_action_json(proposal)
        pts: list[tuple[int | None, int | None]] = [
            (_coerce_int(data.get("x")), _coerce_int(data.get("y")))
        ]
        if proposal.action_type == ActionType.DRAG:
            pts.append((_coerce_int(data.get("x2")), _coerce_int(data.get("y2"))))
        return any(self._point_hits_hud(px, py) for px, py in pts)

    def _show_uipi_guide_fallback(
        self,
        proposal: ActionProposal,
        cap: CaptureResult | None,
    ) -> str:
        """Draw a Guide highlight pointing at an elevated/UIPI-blocked control instead of retrying."""
        win = proposal.target_window or (cap.window if cap is not None else None)
        target_exe = _friendly_app_name(win)
        data = _parse_gui_action_json(proposal)
        raw_rect = data.get("rect")
        px_x = _coerce_int(data.get("x"))
        px_y = _coerce_int(data.get("y"))
        label_text = f"{target_exe} (elevated)"

        target_rect = _capture_window_rect(cap)
        dpi_scale = float(cap.dpi_scale) if cap is not None and cap.dpi_scale > 0 else None
        annotations: list[GuideAnnotation] = []
        to_logical = getattr(self.guide_overlay, "_physical_to_logical", None)

        if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
            vals = [_coerce_int(v) for v in raw_rect]
            if all(v is not None for v in vals) and vals[2] > 0 and vals[3] > 0:  # type: ignore[operator]
                rx, ry, rw, rh = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])  # type: ignore[arg-type]
                if callable(to_logical):
                    lx1, ly1 = to_logical(rx, ry)
                    lx2, ly2 = to_logical(rx + rw, ry + rh)
                else:
                    scale = dpi_scale or 1.0
                    lx1, ly1 = rx / scale, ry / scale
                    lx2, ly2 = (rx + rw) / scale, (ry + rh) / scale
                annotations.append(
                    GuideAnnotation(
                        kind=AnnotationKind.BOX,
                        x=float(lx1),
                        y=float(ly1),
                        w=max(8.0, float(lx2 - lx1)),
                        h=max(8.0, float(ly2 - ly1)),
                        label=label_text,
                        color="#F59E0B",
                        space="screen",
                    )
                )
        elif px_x is not None and px_y is not None:
            if callable(to_logical):
                lx, ly = to_logical(px_x, px_y)
            else:
                scale = dpi_scale or 1.0
                lx, ly = px_x / scale, px_y / scale
            annotations.append(
                GuideAnnotation(
                    kind=AnnotationKind.POINT,
                    x=float(lx),
                    y=float(ly),
                    label=label_text,
                    color="#F59E0B",
                    space="screen",
                )
            )

        if annotations and hasattr(self.guide_overlay, "show_annotations"):
            self.guide_overlay.show_annotations(
                annotations,
                target_rect=(
                    (float(target_rect[0]), float(target_rect[1]), float(target_rect[2]), float(target_rect[3]))
                    if target_rect is not None
                    else None
                ),
                dpi_scale=dpi_scale,
            )
        return target_exe

    async def _wait_for_safety_decision(self, gated: ActionProposal) -> bool:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[bool] = loop.create_future()
        self._safety_waiter = waiter
        self._safety_waiter_proposal_id = gated.id
        self._pending_proposal = gated
        self.orb.set_state(ImaState.SAFETY_GATE)
        self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())
        try:
            return bool(await waiter)
        finally:
            if self._safety_waiter is waiter:
                self._safety_waiter = None
                self._safety_waiter_proposal_id = None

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
        self.session_monitor.record_activity()

        if self.settings.instant_commands_enabled:
            ctrl_cmd = self.instant_matcher.match_control(text_prompt)
            if ctrl_cmd is not None:
                return self._execute_local_control(ctrl_cmd, turn_clock=clock)

        self._work_pill_hide_timer.stop()
        self._stop_tts()
        self.guide_overlay.clear()
        self._last_inspect_crop = None

        if self.settings.instant_commands_enabled:
            instant_match = self.instant_matcher.match(text_prompt)
            if instant_match is not None:
                return await self._execute_instant_match(
                    text_prompt,
                    instant_match,
                    capture=capture,
                    turn_clock=clock,
                )

        if self._maybe_auto_refresh_session():
            clock.session_id = self.session_id

        is_work_mode = self.assistant_mode == AssistantMode.WORK
        turn_cancel = threading.Event()
        self._turn_cancel_event = turn_cancel
        if hasattr(self.executor, "clear_kill"):
            self.executor.clear_kill()

        if capture is None and capture_screen:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=clock,
                extract_ui=is_work_mode,
                check_change_gate=False,
            )
            if blocked:
                return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.orb.set_state(ImaState.THINKING)
        if is_work_mode:
            if hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step("Looking…", anchor_center=self.orb.center_point())
            else:
                self.hud.show_thinking("Working…", anchor_center=self.orb.center_point())
        elif not (self.hud.isVisible() and self.hud.capsule_mode == "thinking"):
            self.hud.show_thinking("Thinking…", detail=text_prompt, anchor_center=self.orb.center_point())

        use_screen = True if is_work_mode else _should_attach_screen(text_prompt)
        if use_screen and capture is not None and clock.screen_changed is None:
            try:
                gate_input = (
                    capture.native_image
                    if getattr(capture, "native_image", None) is not None
                    else capture.image_bytes
                )
                changed, mad = self.change_gate.check(gate_input)
                clock.screen_changed = changed
                clock.extra["screen_mad"] = mad
            except Exception as exc:
                log.debug("ChangeGate check skipped: %s", exc)

        effective_capture = capture if use_screen else None
        if capture is not None:
            self._sync_refined_cache_window(capture)
        dedup_omitted = False
        if (
            not is_work_mode
            and effective_capture is not None
            and clock.screen_changed is False
            and not _explicit_screen_look_request(text_prompt)
            and self._prev_user_turn_attached_same_window(effective_capture)
        ):
            effective_capture = None
            dedup_omitted = True

        if (
            effective_capture is not None
            and effective_capture.ui_elements is None
            and (is_work_mode or _should_extract_ui(text_prompt))
        ):
            effective_capture.ui_elements = await asyncio.to_thread(
                extract_ui_for_capture,
                effective_capture,
            )

        # Build 3-layer prompt BEFORE persisting the current turn (ContextBuilder contract)
        if _accepts_kwarg(self.context_builder.build_messages, "assistant_mode"):
            messages = self.context_builder.build_messages(
                self.session_id,
                text_prompt,
                effective_capture,
                include_screen_history=use_screen,
                assistant_mode=self.assistant_mode.value,
            )
        else:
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
        use_agent_loop = is_work_mode
        max_rounds = max(1, int(self.settings.agent_max_steps)) if use_agent_loop else MAX_TOOL_ROUNDS
        holding_acting_lock = False
        takeover_armed = False
        last_gui_sig: tuple[Any, ...] | None = None
        no_change_streak = 0
        recent_gui_clicks: list[tuple[str, int, int, int]] = []
        not_found_counts: dict[str, int] = {}
        work_notice_shown = False

        def _mark_first_audio() -> None:
            if clock.tts_first_audio_t is None:
                clock.mark_tts_first_audio()

        def _emit_speech(chunks: list[str]) -> None:
            nonlocal speech_stream, streamed_any_speech
            if not chunks or not self.tts.enabled or is_work_mode:
                return
            if speech_stream is None:
                if clock.tts_start_t is None:
                    clock.mark_tts_start()
                tts_gen = self._begin_tts_gen()

                def _stream_first_audio() -> None:
                    _mark_first_audio()
                    if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                        self._tts_speaking_signal.emit(True)

                speech_stream = self._open_tts_stream(_stream_first_audio)
                self._tts_task = self._schedule_coro(
                    self._run_speech_stream_tracked(speech_stream, tts_gen)
                )
            for chunk in chunks:
                if not self.tts.enabled:
                    break
                speech_stream.push(chunk)
                streamed_any_speech = True

        def _abort_speech_stream() -> None:
            if speech_stream is not None:
                speech_stream.abort()
            self._stop_tts()

        prev_active_clock = self._active_turn_clock
        self._active_turn_clock = clock
        try:
            round_idx = 0
            while round_idx < max_rounds:
                if turn_cancel.is_set():
                    return None
                round_text = ""
                round_tool_events: list[dict[str, Any]] = []
                started_stream_ui = False
                if round_idx < max_rounds - 1:
                    round_tools = (
                        IMA_TOOLS
                        if self.settings.guide_overlay_enabled
                        else [
                            t
                            for t in IMA_TOOLS
                            if t.get("function", {}).get("name") != ActionType.ANNOTATE_SCREEN.value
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
                        round_text += delta
                        if not is_work_mode:
                            if not started_stream_ui:
                                started_stream_ui = True
                                self.orb.set_state(ImaState.ANSWERING)
                                self.hud.show_reply(
                                    AssistantReply(text="", spoken_text=""),
                                    anchor_center=self.orb.center_point(),
                                )
                            self.hud.stream_token(delta)
                            if self.tts.enabled:
                                _emit_speech(speech_chunker.feed(delta))

                    elif ev_type == "tool_call":
                        round_tool_events.append(event)

                    elif ev_type == "error":
                        _abort_speech_stream()
                        kind = str(event.get("kind") or "")
                        if kind == "aborted":
                            turn_cancel.set()
                            return None
                        if kind in ("client", "server", "bad_tool_call") or self._live_mic_active:
                            msg = str(event.get("message") or kind or "request error")
                            if self._live_mic_active and kind not in ("client", "server", "bad_tool_call"):
                                msg = f"{msg} — still listening."
                            self._handle_turn_error(msg)
                            return None
                        self._handle_gateway_disconnect(str(event.get("message") or kind or "gateway error"))
                        return None

                    elif ev_type == "done":
                        clock.add_usage(event.get("usage"), model=_client_model_name(self.gateway_client))
                        break

                if not round_tool_events:
                    full_text = round_text
                    break

                auto_read_pairs: list[tuple[dict[str, Any], ActionProposal]] = []
                auto_read_results: list[tuple[dict[str, Any], ActionProposal, str]] = []
                gui_planned: list[tuple[dict[str, Any], ActionProposal]] = []
                zoom_images: list[tuple[str, list[int]]] = []
                followup_user_msgs: list[dict[str, Any]] = []
                clock.mark_dispatch_start()
                active_cap = effective_capture or capture or self._last_capture

                # Pass 1: sync partition and deterministic policy checks on Qt thread
                planned: list[tuple[int, str, dict[str, Any], ActionProposal, Any]] = []
                coro_indices: list[int] = []
                coros: list[Any] = []
                io_labels: list[str] = []
                has_inspect = False
                has_read = False
                for idx, raw_ev in enumerate(round_tool_events):
                    prop = _build_action_proposal(
                        raw_ev,
                        active_cap,
                        inspect_crop=self._last_inspect_crop,
                    )
                    if prop is None:
                        continue
                    if prop.action_type == ActionType.ANNOTATE_SCREEN:
                        planned.append((idx, "annotate", raw_ev, prop, None))
                        coro_indices.append(idx)
                        coros.append(
                            self._maybe_refine_annotate_payload(
                                prop,
                                active_cap,
                                context=text_prompt,
                            )
                        )
                    elif prop.action_type == ActionType.INSPECT_REGION:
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
                                        target_app=(
                                            prop.target_window.process_name
                                            if prop.target_window
                                            else None
                                        ),
                                        target_hwnd=(
                                            prop.target_window.hwnd
                                            if prop.target_window
                                            else None
                                        ),
                                        result_status=decision.reason,
                                    )
                                )
                            planned.append(
                                (
                                    idx,
                                    "blocked_read",
                                    raw_ev,
                                    prop,
                                    f"Blocked by local safety policy: {decision.reason}",
                                )
                            )
                        else:
                            has_inspect = True
                            io_labels.append("Inspecting region…")
                            planned.append((idx, "inspect", raw_ev, prop, decision))
                            coro_indices.append(idx)
                            coros.append(
                                asyncio.to_thread(
                                    self._prepare_inspect_region,
                                    prop,
                                    active_cap,
                                )
                            )
                    elif prop.action_type in (
                        ActionType.READ_FILE,
                        ActionType.LIST_DIRECTORY,
                        ActionType.SEARCH_FILES,
                    ):
                        decision = self.policy.evaluate(prop)
                        if decision.allowed and not decision.requires_approval:
                            has_read = True
                            io_labels.append(f"{prop.label}…")
                            planned.append((idx, "read", raw_ev, prop, decision))
                            coro_indices.append(idx)
                            coros.append(
                                asyncio.to_thread(
                                    self.executor.execute,
                                    prop,
                                    True,
                                    self.session_id,
                                )
                            )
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
                            planned.append(
                                (
                                    idx,
                                    "blocked_read",
                                    raw_ev,
                                    prop,
                                    f"Blocked by local safety policy: {decision.reason}",
                                )
                            )
                    elif prop.action_type in _GUI_ACTIONS:
                        use_agent_loop = True
                        max_rounds = max(max_rounds, max(1, int(self.settings.agent_max_steps)))
                        gui_planned.append((raw_ev, prop))
                    elif proposal is None:
                        proposal = prop
                    else:
                        log.warning(
                            "Dropping extra non-read action proposal %s (%s) in same tool round",
                            prop.id,
                            prop.action_type.value,
                        )

                # Pass 2: run all auto-read / refine / inspect work concurrently
                if has_inspect or has_read:
                    status_text = (
                        io_labels[0]
                        if len(io_labels) == 1
                        else f"Running {len(io_labels)} read tools…"
                    )
                    self.orb.set_state(ImaState.THINKING)
                    if is_work_mode and hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step(status_text, anchor_center=self.orb.center_point())
                    else:
                        self.hud.show_thinking(status_text, anchor_center=self.orb.center_point())

                batch_map: dict[int, Any] = {}
                if coros:
                    gathered = await asyncio.gather(*coros)
                    batch_map = dict(zip(coro_indices, gathered))

                # Pass 3: apply results synchronously in original index order on Qt thread
                for idx, kind, raw_ev, prop, meta in planned:
                    auto_read_pairs.append((raw_ev, prop))
                    if kind == "annotate":
                        refined_prop = batch_map[idx]
                        out_txt = self._execute_annotate_screen(refined_prop, active_cap)
                    elif kind == "inspect":
                        out_txt, zoom_info, crop_meta, audit_payload = batch_map[idx]
                        if crop_meta is not None:
                            self._last_inspect_crop = crop_meta
                        if zoom_info is not None:
                            zoom_images.append(zoom_info)
                        if audit_payload is not None:
                            self.audit.record(
                                self.audit.make_record(
                                    session_id=self.session_id,
                                    tier=meta.tier,
                                    action_type=prop.action_type.value,
                                    decision="auto_read",
                                    payload=audit_payload,
                                    target_app=active_cap.window.process_name if active_cap is not None else None,
                                    target_hwnd=active_cap.window.hwnd if active_cap is not None else None,
                                    result_status="ok",
                                )
                            )
                    elif kind == "read":
                        res = batch_map[idx]
                        out_txt = res.output if res.ok else (res.error or "Failed to read target")
                    else:
                        out_txt = str(meta)
                    auto_read_results.append((raw_ev, prop, out_txt))

                # Pass 4: execute GUI actions sequentially with ActingLock, TakeoverMonitor, UIPI fallback, verify
                stop_loop_early = False
                for raw_ev, prop in gui_planned:
                    if turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    pre_decision = self.policy.evaluate(prop)
                    if not pre_decision.allowed or pre_decision.tier == PermissionTier.HARD_BLOCKED:
                        auto_read_pairs.append((raw_ev, prop))
                        self.audit.record(
                            self.audit.make_record(
                                session_id=self.session_id,
                                tier=pre_decision.tier,
                                action_type=prop.action_type.value,
                                decision="blocked_policy",
                                payload=prop.payload,
                                target_app=prop.target_window.process_name if prop.target_window else None,
                                target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                                result_status=pre_decision.reason,
                            )
                        )
                        out_txt = f"Blocked by local safety policy: {pre_decision.reason}"
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    prop, refine_outcome = await self._maybe_refine_gui_proposal_detailed(
                        raw_ev,
                        prop,
                        active_cap,
                        context=text_prompt,
                    )
                    if turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    auto_read_pairs.append((raw_ev, prop))
                    if refine_outcome is not None and refine_outcome.not_found:
                        raw_args_nf = raw_ev.get("arguments")
                        raw_label_nf = (
                            str(raw_args_nf.get("label") or "").strip()
                            if isinstance(raw_args_nf, dict)
                            else ""
                        )
                        target_label = (refine_outcome.target or raw_label_nf or prop.label or "target").strip()
                        crop_desc = (
                            list(refine_outcome.crop_rect)
                            if refine_outcome.crop_rect is not None
                            else "unknown"
                        )
                        out_txt = (
                            f"NOT EXECUTED: Target '{target_label}' was not found inside crop {crop_desc} "
                            "or on the full screenshot. Re-scan carefully from the full image — do not retry near that empty region."
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        nf_key = _gui_not_found_key(raw_ev, prop, target_label)
                        not_found_counts[nf_key] = not_found_counts.get(nf_key, 0) + 1
                        if not_found_counts[nf_key] >= _NOT_FOUND_ABORT_LIMIT:
                            notice = f"Couldn't locate {target_label}"
                            if hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    notice,
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(2500)
                            work_notice_shown = True
                            full_text = notice
                            stop_loop_early = True
                            break
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                f"Couldn't find {target_label} — re-scanning…",
                                anchor_center=self.orb.center_point(),
                            )
                        continue
                    decision = self.policy.evaluate(prop)
                    if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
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
                        out_txt = f"Blocked by local safety policy: {decision.reason}"
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    exec_prop = prop
                    if decision.requires_approval:
                        if takeover_armed:
                            self._set_takeover_armed(False)
                            takeover_armed = False
                        gated = prop.model_copy(
                            update={"tier": decision.tier, "requires_approval": True}
                        )
                        approved = await self._wait_for_safety_decision(gated)
                        if not approved:
                            await asyncio.to_thread(
                                self._exec_proposal_sync,
                                gated,
                                False,
                                turn_cancel,
                            )
                            auto_read_results.append(
                                (raw_ev, prop, "User declined this action on SafetySheet.")
                            )
                            continue
                        exec_prop = gated

                    if not holding_acting_lock:
                        if not self._acting_lock.acquire():
                            if hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    "Another agent is using the mouse",
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(2500)
                            work_notice_shown = True
                            auto_read_results.append(
                                (raw_ev, prop, "Acting lock is busy — another agent is controlling input.")
                            )
                            stop_loop_early = True
                            break
                        holding_acting_lock = True

                    self._ensure_takeover_armed()
                    takeover_armed = True
                    step_label = _format_work_step_label(exec_prop)
                    prev_win = active_cap.window if active_cap is not None else None
                    prev_hwnd = int(prev_win.hwnd) if prev_win is not None else 0
                    prev_title = str(prev_win.title or "") if prev_win is not None else ""
                    exec_data = _parse_gui_action_json(exec_prop)
                    is_spatial_click = (
                        exec_prop.action_type in _SPATIAL_GUARD_ACTIONS
                        and not str(exec_data.get("element_id") or "").strip()
                    )
                    click_x = _coerce_int(exec_data.get("x"))
                    click_y = _coerce_int(exec_data.get("y"))
                    self.orb.set_state(ImaState.THINKING)
                    if hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

                    hid_hud_for_click = self._gui_proposal_hits_hud(exec_prop)
                    if hid_hud_for_click:
                        self.hud.hide()
                        await asyncio.sleep(0.03)
                    try:
                        res = await asyncio.to_thread(
                            self._exec_proposal_sync,
                            exec_prop,
                            True,
                            turn_cancel,
                        )
                    finally:
                        if hid_hud_for_click and not turn_cancel.is_set() and hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

                    if turn_cancel.is_set() or res.decision == "killed":
                        turn_cancel.set()
                        stop_loop_early = True
                        break

                    if res.decision == "blocked_uipi":
                        target_exe = self._show_uipi_guide_fallback(exec_prop, active_cap)
                        msg = (
                            f"{target_exe} is elevated — pointing instead"
                        )
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                msg,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(3000)
                        work_notice_shown = True
                        auto_read_results.append(
                            (
                                raw_ev,
                                prop,
                                f"Blocked by Windows UIPI: {target_exe} is elevated; pointed at the target on screen instead.",
                            )
                        )
                        full_text = msg
                        stop_loop_early = True
                        break

                    if not res.ok:
                        out_txt = res.error or f"Action failed ({res.decision})."
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    out_txt = res.output.strip() or f"Completed {exec_prop.action_type.value}."
                    settle_s = max(0.0, float(self.settings.agent_settle_ms) / 1000.0)
                    if settle_s > 0.0:
                        cancelled_during_settle = await asyncio.to_thread(turn_cancel.wait, settle_s)
                        if cancelled_during_settle or turn_cancel.is_set():
                            stop_loop_early = True
                            break

                    clock.screen_changed = None
                    new_cap, blocked = await self._capture_screen_safe(
                        turn_clock=clock,
                        extract_ui=True,
                        check_change_gate=True,
                        max_edge=(
                            max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE)
                            if (is_work_mode or use_agent_loop)
                            else None
                        ),
                    )
                    if blocked or turn_cancel.is_set():
                        stop_loop_early = True
                        break

                    sig = _gui_action_signature(exec_prop)
                    screen_changed = clock.screen_changed
                    if sig == last_gui_sig and screen_changed is False:
                        no_change_streak += 1
                    else:
                        last_gui_sig = sig
                        no_change_streak = 1 if screen_changed is False else 0

                    if new_cap is not None:
                        cap_prev_win = getattr(active_cap, "window", None)
                        cap_prev_hwnd = getattr(cap_prev_win, "hwnd", None)
                        cap_prev_title = getattr(cap_prev_win, "title", None)
                        cap_new_win = getattr(new_cap, "window", None)
                        cap_new_hwnd = getattr(cap_new_win, "hwnd", None)
                        cap_new_title = getattr(cap_new_win, "title", None)
                        window_changed = (cap_prev_hwnd is not None and cap_new_hwnd != cap_prev_hwnd) or (
                            cap_prev_title is not None and cap_new_title != cap_prev_title
                        )
                        has_prior_screen = any(_is_full_image_user_msg(m) for m in messages) or any(
                            _is_full_image_user_msg(m) for m in followup_user_msgs
                        )

                        capture = new_cap
                        effective_capture = new_cap
                        active_cap = new_cap
                        self._last_capture = new_cap
                        self._last_inspect_crop = None
                        self._sync_refined_cache_window(new_cap)
                        if screen_changed is False and has_prior_screen and not window_changed:
                            followup_user_msgs.append(
                                {
                                    "role": "user",
                                    "content": (
                                        f"{out_txt}\nScreen unchanged after last action; "
                                        "refer to the most recent screenshot above."
                                    ),
                                }
                            )
                        else:
                            followup_user_msgs.append(_format_capture_user_message(new_cap, out_txt))

                    post_win = new_cap.window if new_cap is not None else prev_win
                    post_hwnd = int(post_win.hwnd) if post_win is not None else prev_hwnd
                    post_title = str(post_win.title or "") if post_win is not None else prev_title
                    opened_new_window = (post_hwnd != prev_hwnd) or (post_title != prev_title)
                    spatial_miss_limit_hit = False
                    spatial_miss_label = ""
                    if is_spatial_click and click_x is not None and click_y is not None and not opened_new_window:
                        target_key = _gui_target_key(raw_ev, exec_prop)
                        recent_gui_clicks.append((target_key, click_x, click_y, post_hwnd))
                        region_misses = sum(
                            1
                            for k, px, py, ph in recent_gui_clicks
                            if k == target_key
                            and ph == post_hwnd
                            and math.hypot(click_x - px, click_y - py) <= _SPATIAL_MISS_RADIUS_PX
                        )
                        if region_misses >= _SPATIAL_MISS_LIMIT:
                            spatial_miss_limit_hit = True
                            raw_args_sp = raw_ev.get("arguments")
                            raw_label_sp = (
                                str(raw_args_sp.get("label") or "").strip()
                                if isinstance(raw_args_sp, dict)
                                else ""
                            )
                            spatial_miss_label = raw_label_sp or exec_prop.label or "target"

                    auto_read_results.append((raw_ev, prop, out_txt))
                    if no_change_streak >= 3:
                        notice = "Stopped — screen didn't change"
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                notice,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(2500)
                        work_notice_shown = True
                        full_text = notice
                        stop_loop_early = True
                        break
                    if spatial_miss_limit_hit:
                        notice = f"Couldn't locate {spatial_miss_label}"
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                notice,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(2500)
                        work_notice_shown = True
                        full_text = notice
                        stop_loop_early = True
                        break

                clock.mark_dispatch_done()

                if stop_loop_early or turn_cancel.is_set():
                    if turn_cancel.is_set():
                        return None
                    break

                if auto_read_results:
                    if not is_work_mode and self.tts.enabled:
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
                    round_zoom_start_idx: int | None = len(messages) if zoom_images else None
                    for zoom_uri, box_norm in zoom_images:
                        messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            f"Zoomed native crop covering full-window box_2d={box_norm} (0-1000). "
                                            "If the control is in Visible UI controls, pass its element_id to annotate_screen "
                                            "or click/ui_press; otherwise pass zoom_relative: true with box_2d/point_2d "
                                            "relative to this crop (0=top/left, 1000=bottom/right), or full-window box_2d "
                                            "inside this region."
                                        ),
                                    },
                                    {"type": "image_url", "image_url": {"url": zoom_uri}},
                                ],
                            }
                        )
                    for user_msg in followup_user_msgs:
                        messages.append(user_msg)
                    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=round_zoom_start_idx)
                    round_idx += 1
                    continue

                full_text = round_text
                break
        except asyncio.CancelledError:
            _abort_speech_stream()
            raise
        except GatewayError as exc:
            _abort_speech_stream()
            if self._live_mic_active and not turn_cancel.is_set() and self.gateway_client is not None:
                self._handle_turn_error(f"{exc} — still listening.")
            else:
                self._handle_gateway_disconnect(str(exc))
            return None
        except Exception as exc:
            _abort_speech_stream()
            log.exception("Unexpected error during chat stream")
            if self._live_mic_active and not turn_cancel.is_set() and self.gateway_client is not None:
                self._handle_turn_error(f"{exc} — still listening.")
            else:
                self._handle_gateway_disconnect(str(exc))
            return None
        finally:
            self._active_turn_clock = prev_active_clock
            if takeover_armed:
                self._set_takeover_armed(False)
            if holding_acting_lock:
                self._acting_lock.release()
            self._cancel_safety_waiter()

        spoken_text = "" if is_work_mode else filter_for_speech(full_text)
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

        if is_work_mode:
            if not work_notice_shown and not turn_cancel.is_set() and proposal is None:
                if self._live_mic_active:
                    if hasattr(self.guide_overlay, "hide_cursor"):
                        self.guide_overlay.hide_cursor()
                    if hasattr(self.hud, "show_listening"):
                        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                else:
                    if hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step("Done", done=True, anchor_center=self.orb.center_point())
                    self._schedule_work_pill_hide(1600)
                self._set_idle_or_offline()
            elif proposal is not None:
                self.handle_action_request(proposal, preserve_hud_text=False)
            elif hasattr(self.guide_overlay, "hide_cursor"):
                self.guide_overlay.hide_cursor()
                self._set_idle_or_offline()
            clock.finish()
            self._record_telemetry(clock)
            return reply

        # Render final 3-layer Q&A HUD + Dual-Channel Local TTS (Buddy mode)
        self.orb.set_state(ImaState.ANSWERING)
        if not work_notice_shown:
            self.hud.show_reply(reply, anchor_center=self.orb.center_point())
        if hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if proposal is not None:
            self.handle_action_request(proposal, preserve_hud_text=True)

        if self.tts.enabled:
            _emit_speech(speech_chunker.finish())
        if speech_stream is not None:
            speech_stream.finish()
        elif self.tts.enabled and spoken_text and not streamed_any_speech:
            if clock.tts_start_t is None:
                clock.mark_tts_start()
            tts_gen = self._begin_tts_gen()

            def _speak_first_audio() -> None:
                _mark_first_audio()
                if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                    self._tts_speaking_signal.emit(True)

            self._tts_task = self._schedule_coro(
                self._run_speak_tts_tracked(spoken_text, _speak_first_audio, tts_gen)
            )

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

    def handle_action_request(
        self,
        proposal: ActionProposal,
        *,
        preserve_hud_text: bool = False,
    ) -> None:
        """Evaluate proposal deterministically; hard-block Tier 3, auto-run low-risk, or open SafetySheet."""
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
            note = f"Blocked by local safety policy: {decision.reason}"
            if preserve_hud_text and self._last_reply is not None and self._last_reply.text.strip():
                refusal = self._last_reply.model_copy(
                    update={
                        "text": f"{self._last_reply.text.rstrip()}\n\n{note}",
                        "spoken_text": "",
                        "proposal": None,
                    }
                )
            else:
                refusal = AssistantReply(text=note, spoken_text="")
            self._last_reply = refusal
            self.hud.show_reply(refusal, anchor_center=self.orb.center_point())
            return

        if not decision.requires_approval:
            approved_prop = proposal.model_copy(
                update={"tier": decision.tier, "requires_approval": False}
            )
            task = self._schedule_coro(self._run_action_approved_async(approved_prop))
            if task is None:
                result = self.executor.execute(
                    approved_prop,
                    approved=True,
                    session_id=self.session_id,
                )
                self._apply_action_result(approved_prop, result)
            return

        # Enforce authoritative local tier and Ask-Every-Time approval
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

    async def _run_action_approved_async(self, proposal: ActionProposal) -> None:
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
        if (
            self._safety_waiter is not None
            and not self._safety_waiter.done()
            and self._safety_waiter_proposal_id == proposal.id
        ):
            self._safety_waiter.set_result(True)
            return None

        task = self._schedule_coro(self._run_action_approved_async(proposal))
        if task is not None:
            return None

        result = self.executor.execute(proposal, approved=True, session_id=self.session_id)
        self._apply_action_result(proposal, result)
        return result

    def _on_safety_cancelled(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None
        if (
            self._safety_waiter is not None
            and not self._safety_waiter.done()
            and self._safety_waiter_proposal_id == proposal.id
        ):
            self._safety_waiter.set_result(False)
            return None

        result = self.executor.execute(proposal, approved=False, session_id=self.session_id)
        self._set_idle_or_offline()
        return result

    # ---------------------------------------------- HUD controls & pin manager

    def set_muted(self, muted: bool) -> None:
        self.settings.tts_enabled = not muted
        self.tts.set_enabled(not muted)
        if muted:
            self._stop_tts()
        self.hud.set_muted(muted)
        save_settings(self.settings, self._settings_path)

    def _on_hud_copy_clicked(self, _snippet: str) -> None:
        self.orb.set_expression(MascotExpression.WINK)
        self._wink_timer.start()

    def _on_hud_closed(self) -> None:
        self._stop_tts()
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

    def _maybe_auto_refresh_session(self) -> bool:
        """Rotate to a fresh SQLite session when idle or turn-limit thresholds are reached."""
        max_turns = int(getattr(self.settings, "session_max_turns", 20))
        idle_minutes = float(getattr(self.settings, "session_idle_reset_minutes", 10.0))
        if max_turns <= 0 and idle_minutes <= 0:
            return False
        rows = [
            m
            for m in self.store.get_messages(self.session_id)
            if m.get("role") in ("user", "assistant")
        ]
        if not rows:
            return False

        completed_turns = 0
        idx = 0
        while idx < len(rows):
            msg = rows[idx]
            if msg["role"] == "user":
                if idx + 1 < len(rows) and rows[idx + 1]["role"] == "assistant":
                    if (msg.get("content") or "").strip() and (rows[idx + 1].get("content") or "").strip():
                        completed_turns += 1
                    idx += 2
                    continue
            idx += 1

        last_ts = max(int(m.get("created_at") or 0) for m in rows)
        idle_s = max(0.0, time.time() - last_ts) if last_ts > 0 else 0.0
        turns_hit = max_turns > 0 and completed_turns >= max_turns
        idle_hit = idle_minutes > 0 and last_ts > 0 and idle_s >= idle_minutes * 60.0
        if not (turns_hit or idle_hit):
            return False

        reason = f"idle={idle_s / 60.0:.1f}m, turns={completed_turns}"
        self.start_new_session()
        log.info("Auto-refreshed session (%s)", reason)
        return True

    def start_new_session(self) -> str:
        """Start a fresh SQLite conversation session so prior replies stop biasing the prompt."""
        self._stop_tts()
        self.guide_overlay.clear()
        self._pending_proposal = None
        self._last_capture = None
        self._last_inspect_crop = None
        self._last_refined_targets.clear()
        self._last_refined_window_state = None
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
        if hasattr(self.guide_overlay, "set_theme"):
            self.guide_overlay.set_theme(theme)
        save_settings(self.settings, self._settings_path)

    def set_privacy_shield(self, enabled: bool) -> None:
        self.privacy_guard.set_manual_shield(enabled)
        self.safety_sheet.privacy_btn.setChecked(enabled)
        self.safety_sheet._privacy_enabled = bool(enabled)
        self.tray.set_privacy_shield(enabled)

    def _switch_backend_client(self, *, poll: bool = True) -> bool:
        """Close the current backend client cleanly and connect the newly configured backend."""
        self._close_stt_client_async()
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
        if isinstance(self.recorder, AudioRecorder):
            self.recorder.noise_escape_enabled = bool(self.settings.vad_noise_escape_enabled)
            self.recorder.silence_ms = int(self.settings.vad_silence_ms)
            self.recorder.adaptive_silence_ms = (
                int(self.settings.vad_adaptive_silence_ms)
                if self.settings.vad_adaptive_silence_ms > 0
                else None
            )
        if self.local_stt is not None and hasattr(self.local_stt, "configure"):
            self.local_stt.configure(model_name=self.settings.local_stt_model)
        normalized_tier = normalize_security_tier(getattr(self.settings, "security_tier", "balanced"))
        self.settings.security_tier = normalized_tier
        self._sync_policy_from_settings()
        if hasattr(self.tray, "set_security_tier"):
            self.tray.set_security_tier(normalized_tier)
        self.set_assistant_mode(
            self.settings.assistant_mode,
            persist=False,
            show_feedback=False,
        )
        if not self.settings.agent_cursor_enabled and hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if not self.settings.agent_takeover_enabled and not self._takeover_monitor_injected:
            self._stop_takeover_monitor()
        elif not self.settings.agent_takeover_enabled:
            self._set_takeover_armed(False)
        if hasattr(self.change_gate, "heartbeat_s"):
            self.change_gate.heartbeat_s = (
                float(self.settings.screen_heartbeat_s)
                if self.settings.screen_heartbeat_s > 0
                else None
            )
        if self._stt_client is not None:
            if self.settings.local_only_privacy:
                self._close_stt_client_async()
            elif self._stt_client_signature is not None:
                kind = self._stt_client_signature[0]
                if kind == "gemini":
                    expected = self._stt_signature(
                        "gemini",
                        key=self.settings.resolve_gemini_api_key(),
                        model=self.settings.gemini_model,
                        stt_model=self.settings.gemini_stt_model,
                    )
                else:
                    stt_url = (self.settings.stt_api_url or "").strip()
                    stt_key = (self.settings.stt_api_key or "").strip()
                    if not stt_key and stt_url:
                        stt_host = (urlparse(stt_url).hostname or "").lower()
                        gw_host = (
                            urlparse((self.settings.gateway_url or "").strip()).hostname or ""
                        ).lower()
                        if stt_host and stt_host == gw_host:
                            stt_key = self.settings.resolve_gateway_token()
                    expected = self._stt_signature(
                        "openai_compatible",
                        url=stt_url,
                        key=stt_key,
                        stt_model=self.settings.openai_stt_model,
                    )
                if expected != self._stt_client_signature:
                    self._close_stt_client_async()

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
            if (
                self.settings.effective_backend_mode() in ("gemini", "opencode_cli")
                and self.gateway_client is not None
            ):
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
            if self._using_fallback_backend:
                reason = self._fallback_reason or "Primary backend unavailable"
                self.tray.settings_dialog.set_diagnostic(f"Using fallback backend ({reason})")
            else:
                self.tray.settings_dialog.set_diagnostic("")
        else:
            parts = [
                p
                for p in (
                    self.session_monitor.last_error,
                    self._fallback_reason if self._using_fallback_backend else "",
                    self._sync_file_diagnostic_hint(),
                )
                if p
            ]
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
        if not (self.settings.gateway_url or self.settings.gateway_sync_file):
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
