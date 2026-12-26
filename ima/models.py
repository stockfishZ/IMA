"""Frozen shared Pydantic models and enums for all IMA subsystems."""

from __future__ import annotations

from enum import Enum, IntEnum
from typing import Any

from pydantic import BaseModel, Field


class MascotExpression(str, Enum):
    """Canonical 12 mascot eye expressions from mascot-expressions.jpg."""

    NEUTRAL = "neutral"
    HAPPY = "happy"
    SAD = "sad"
    SURPRISED = "surprised"
    ANGRY = "angry"
    CONFUSED = "confused"
    EXCITED = "excited"
    TIRED = "tired"
    WINK = "wink"
    WORRIED = "worried"
    MISCHIEVOUS = "mischievous"
    LAUGHING = "laughing"


class ImaState(str, Enum):
    """Top-level desktop assistant lifecycle states."""

    IDLE = "idle"
    OFFLINE = "offline"
    LISTENING = "listening"
    THINKING = "thinking"
    ANSWERING = "answering"
    SAFETY_GATE = "safety_gate"
    BLOCKED = "blocked"


class GlassTheme(str, Enum):
    """Liquid Glass surface themes."""

    DARK = "dark"
    LIGHT = "light"


class AssistantMode(str, Enum):
    """Top-level assistant interaction modes."""

    BUDDY = "buddy"
    WORK = "work"


class WindowInfo(BaseModel):
    """Win32 foreground window snapshot bound to captures and actions."""

    hwnd: int
    process_name: str
    title: str
    rect: tuple[int, int, int, int]


class CaptureResult(BaseModel):
    """Resized screenshot payload paired with its foreground window metadata."""

    window: WindowInfo
    image_bytes: bytes
    mime_type: str = "image/webp"
    width: int
    height: int
    saved_path: str | None = None
    window_rect: tuple[int, int, int, int] | None = None
    dpi_scale: float = 1.0
    ui_elements: Any = Field(default=None, exclude=True)
    native_image: Any = Field(default=None, exclude=True)
    cursor_pos: tuple[int, int] | None = None
    cursor_element_summary: str = ""
    other_windows: list[str] = Field(default_factory=list)
    captured_at_monotonic: float = 0.0


class PermissionTier(IntEnum):
    """Deterministic 4-tier safety classification enforced locally."""

    READ_ONLY = 0
    LOW_IMPACT = 1
    STATE_CHANGING = 2
    HARD_BLOCKED = 3


class ActionType(str, Enum):
    """Permitted action tool names exposed to the assistant."""

    READ_FILE = "read_file"
    LIST_DIRECTORY = "list_directory"
    SEARCH_FILES = "search_files"
    GREP_FILES = "grep_files"
    WRITE_FILE = "write_file"
    PATCH_FILE = "patch_file"
    LIST_WINDOWS = "list_windows"
    FOCUS_WINDOW = "focus_window"
    READ_CLIPBOARD = "read_clipboard"
    READ_SCREEN_TEXT = "read_screen_text"
    WAIT = "wait"
    OPEN_APP = "open_app"
    PASTE_TO_ACTIVE_WINDOW = "paste_to_active_window"
    RUN_SHELL_COMMAND = "run_shell_command"
    OPEN_URL = "open_url"
    COPY_TO_CLIPBOARD = "copy_to_clipboard"
    ANNOTATE_SCREEN = "annotate_screen"
    INSPECT_REGION = "inspect_region"
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    MOVE_MOUSE = "move_mouse"
    DRAG = "drag"
    SCROLL = "scroll"
    TYPE_TEXT = "type_text"
    PRESS_KEY = "press_key"
    UI_PRESS = "ui_press"
    UI_SET_VALUE = "ui_set_value"
    WINDOW_CONTROL = "window_control"
    BROWSER_TABS = "browser_tabs"
    BROWSER_NAVIGATE = "browser_navigate"
    BROWSER_READ_DOM = "browser_read_dom"
    BROWSER_ACT = "browser_act"


class ActionProposal(BaseModel):
    """Structured tool call awaiting deterministic policy check and user approval."""

    id: str
    action_type: ActionType
    tier: PermissionTier
    payload: str
    label: str
    target_window: WindowInfo | None = None
    working_dir: str | None = None
    requires_approval: bool = True


class PolicyDecision(BaseModel):
    """Outcome of local deterministic policy evaluation."""

    allowed: bool
    tier: PermissionTier
    requires_approval: bool
    reason: str


class ActionResult(BaseModel):
    """Result after Safety Gate decision and executor invocation."""

    ok: bool
    decision: str
    output: str = ""
    error: str | None = None


class VisualNote(BaseModel):
    """Layer-2 compressed ~60-token summary of an archived screenshot."""

    id: str
    message_id: str
    session_id: str
    app_name: str
    window_title: str
    entities: dict[str, str] = Field(default_factory=dict)
    summary: str
    screenshot_path: str
    created_at: int


class PinRecord(BaseModel):
    """Layer-3 pinned screen card retained across app switches."""

    id: str
    session_id: str
    visual_note_id: str
    label: str
    active: bool = True
    created_at: int


class GatewayHealth(BaseModel):
    """Authenticated /health payload returned by Colab Pro gateway."""

    status: str
    gpu: str
    vram_free_mb: int
    vlm_model: str
    stt_model: str
    context_limit: int


class AssistantReply(BaseModel):
    """Parsed dual-channel assistant response for HUD, TTS, and Safety Gate."""

    text: str
    spoken_text: str
    snippet: str | None = None
    proposal: ActionProposal | None = None
    visual_note_summary: str | None = None
    visual_entities: dict[str, str] = Field(default_factory=dict)


class AuditRecord(BaseModel):
    """Immutable audit trail entry persisted to SQLite and JSONL."""

    id: str
    session_id: str
    tier: PermissionTier
    action_type: str
    target_app: str | None = None
    target_hwnd: int | None = None
    payload_preview: str
    decision: str
    result_status: str | None = None
    created_at: int
