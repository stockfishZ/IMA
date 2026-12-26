"""Tool schemas and loop/guard constants for ``ImaController``."""

from __future__ import annotations

import copy
from typing import Any

from ima.models import ActionType, AssistantMode
from ima.vision.guide_grammar import (
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    INSPECT_REGION_TOOL_SCHEMA,
)


DEFAULT_STT_PROMPT = "IMA, Hey IMA."

MAX_TOOL_ROUNDS = 4

_WORK_CAPTURE_MIN_MAX_EDGE = 1280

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

SEARCH_MEMORY_TOOL_NAME = "search_memory"

SEARCH_MEMORY_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SEARCH_MEMORY_TOOL_NAME,
        "description": "Search local past session history (SQLite FTS5).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords to search."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    },
}

_TARGET_PROPS: dict[str, dict[str, Any]] = {
    "element_id": {"type": "string", "description": "Preferred: '#N'"},
    "point_2d": {
        "type": "array",
        "items": {"type": "number"},
        "description": "0-1000 [y,x]",
    },
    "box_2d": {
        "type": "array",
        "items": {"type": "number"},
        "description": "0-1000 [ymin,xmin,ymax,xmax]",
    },
}
_ZOOM_REL: dict[str, Any] = {
    "type": "boolean",
    "description": "True if 0-1000 coords are relative to last inspect_region crop.",
}
_BUTTON_PROP: dict[str, Any] = {"type": "string", "enum": ["left", "right", "middle"]}
_UIA_META_PROPS: dict[str, dict[str, Any]] = {
    "element_name": {"type": "string"},
    "element_role": {"type": "string"},
}
_LABEL_PROP: dict[str, Any] = {"type": "string", "description": "Short target name."}


def _target_props(
    *,
    prefix: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    zoom: bool = False,
    button: bool = False,
    prefer_uia: bool = False,
    uia_meta: bool = False,
) -> dict[str, Any]:
    props: dict[str, Any] = {}
    if prefix:
        props.update(copy.deepcopy(prefix))
    props["element_id"] = copy.deepcopy(_TARGET_PROPS["element_id"])
    if uia_meta:
        props.update(copy.deepcopy(_UIA_META_PROPS))
    props["point_2d"] = copy.deepcopy(_TARGET_PROPS["point_2d"])
    if extra and "to_point_2d" in extra:
        props["to_point_2d"] = copy.deepcopy(extra["to_point_2d"])
    props["box_2d"] = copy.deepcopy(_TARGET_PROPS["box_2d"])
    if extra:
        for k, v in extra.items():
            if k != "to_point_2d":
                props[k] = copy.deepcopy(v)
    if zoom:
        props["zoom_relative"] = copy.deepcopy(_ZOOM_REL)
    if button:
        props["button"] = copy.deepcopy(_BUTTON_PROP)
    if prefer_uia:
        props["prefer_uia"] = {"type": "boolean"}
    props["label"] = copy.deepcopy(_LABEL_PROP)
    return props


def _tool(
    action: ActionType | str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    name = action.value if isinstance(action, ActionType) else str(action)
    params: dict[str, Any] = {"type": "object", "properties": properties}
    if required is not None:
        params["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": params,
        },
    }


IMA_TOOLS: list[dict[str, Any]] = [
    _tool(
        ActionType.READ_FILE,
        "Read local text file.",
        {
            "path": {"type": "string"},
            "line_range": {"type": "string", "description": "'1:120'"},
        },
        ["path"],
    ),
    _tool(
        ActionType.LIST_DIRECTORY,
        "List directory entries.",
        {"path": {"type": "string"}},
        ["path"],
    ),
    _tool(
        ActionType.SEARCH_FILES,
        "Search filenames by glob/substring.",
        {"root_dir": {"type": "string"}, "pattern": {"type": "string"}},
        ["root_dir", "pattern"],
    ),
    copy.deepcopy(SEARCH_MEMORY_TOOL_SCHEMA),
    _tool(
        ActionType.WRITE_FILE,
        "Write UTF-8 file in allowed root.",
        {"path": {"type": "string"}, "content": {"type": "string"}, "label": {"type": "string"}},
        ["path", "content"],
    ),
    _tool(
        ActionType.OPEN_APP,
        "Launch app or open local file.",
        {"app": {"type": "string"}, "label": {"type": "string"}},
        ["app"],
    ),
    _tool(
        ActionType.PASTE_TO_ACTIVE_WINDOW,
        "Paste text into active window.",
        {"payload": {"type": "string"}, "label": {"type": "string"}},
        ["payload"],
    ),
    _tool(
        ActionType.RUN_SHELL_COMMAND,
        "Run PowerShell command in allowed dir.",
        {"command": {"type": "string"}, "working_dir": {"type": "string"}, "label": {"type": "string"}},
        ["command", "working_dir"],
    ),
    _tool(
        ActionType.OPEN_URL,
        "Open http(s) URL in browser.",
        {"url": {"type": "string"}, "label": {"type": "string"}},
        ["url"],
    ),
    _tool(
        ActionType.COPY_TO_CLIPBOARD,
        "Copy text to clipboard.",
        {"payload": {"type": "string"}, "label": {"type": "string"}},
        ["payload"],
    ),
    copy.deepcopy(ANNOTATE_SCREEN_TOOL_SCHEMA),
    copy.deepcopy(INSPECT_REGION_TOOL_SCHEMA),
    _tool(
        ActionType.CLICK,
        "Click '#N', 0-1000 [y,x]/[ymin,xmin,ymax,xmax], or zoom_relative crop.",
        _target_props(zoom=True, button=True, prefer_uia=True),
        ["label"],
    ),
    _tool(
        ActionType.DOUBLE_CLICK,
        "Double-click '#N', 0-1000 target, or zoom_relative crop.",
        _target_props(zoom=True, button=True),
        ["label"],
    ),
    _tool(
        ActionType.RIGHT_CLICK,
        "Right-click '#N', 0-1000 target, or zoom_relative crop.",
        _target_props(zoom=True),
        ["label"],
    ),
    _tool(
        ActionType.MOVE_MOUSE,
        "Hover '#N', 0-1000 target, or zoom_relative crop.",
        _target_props(zoom=True),
        ["label"],
    ),
    _tool(
        ActionType.DRAG,
        "Drag start to end (0-1000 point_2d/box_2d or zoom_relative).",
        _target_props(
            extra={
                "to_point_2d": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "End 0-1000 [y,x]",
                },
                "to_box_2d": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "End 0-1000 [ymin,xmin,ymax,xmax]",
                },
            },
            zoom=True,
            button=True,
        ),
        ["label"],
    ),
    _tool(
        ActionType.SCROLL,
        "Scroll wheel at target (-dy down, +dx right).",
        {
            **_target_props(zoom=True),
            "dx": {"type": "integer"},
            "dy": {"type": "integer"},
        },
        ["label"],
    ),
    _tool(
        ActionType.TYPE_TEXT,
        "Type text into input (blocks passwords).",
        _target_props(
            prefix={
                "text": {"type": "string"},
                "clear_first": {"type": "boolean", "description": "Clear field first."},
            },
        ),
        ["text"],
    ),
    _tool(
        ActionType.PRESS_KEY,
        "Press key or hotkey (e.g. 'Ctrl+L', 'Enter').",
        {"keys": {"type": "string"}, "label": {"type": "string"}},
        ["keys"],
    ),
    _tool(
        ActionType.UI_PRESS,
        "Invoke UIA control (click fallback). Prefer '#N'.",
        _target_props(uia_meta=True),
    ),
    _tool(
        ActionType.UI_SET_VALUE,
        "Set UIA input value (blocks passwords).",
        _target_props(prefix={"value": {"type": "string"}}, uia_meta=True),
        ["value"],
    ),
    _tool(
        ActionType.LIST_WINDOWS,
        "List visible windows.",
        {"max_windows": {"type": "integer"}},
    ),
    _tool(
        ActionType.FOCUS_WINDOW,
        "Focus window by hwnd/title/process.",
        {"target": {"type": "string"}},
        ["target"],
    ),
    _tool(
        ActionType.READ_CLIPBOARD,
        "Read clipboard text.",
        {},
    ),
    _tool(
        ActionType.WAIT,
        "Wait 0.1-10 s.",
        {"seconds": {"type": "number", "minimum": 0.1, "maximum": 10.0}},
        ["seconds"],
    ),
    _tool(
        ActionType.PATCH_FILE,
        "Replace exact text in file.",
        {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "replace_all": {"type": "boolean"},
        },
        ["path", "old_text", "new_text"],
    ),
    _tool(
        ActionType.GREP_FILES,
        "Regex search file contents.",
        {
            "root_dir": {"type": "string"},
            "pattern": {"type": "string"},
            "glob": {"type": "string"},
            "case_sensitive": {"type": "boolean"},
        },
        ["root_dir", "pattern"],
    ),
]

_BUDDY_BASE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        ActionType.READ_FILE.value,
        ActionType.LIST_DIRECTORY.value,
        ActionType.SEARCH_FILES.value,
        ActionType.GREP_FILES.value,
        SEARCH_MEMORY_TOOL_NAME,
        ActionType.WRITE_FILE.value,
        ActionType.PATCH_FILE.value,
        ActionType.OPEN_APP.value,
        ActionType.OPEN_URL.value,
        ActionType.RUN_SHELL_COMMAND.value,
        ActionType.COPY_TO_CLIPBOARD.value,
        ActionType.PASTE_TO_ACTIVE_WINDOW.value,
        ActionType.LIST_WINDOWS.value,
        ActionType.FOCUS_WINDOW.value,
        ActionType.READ_CLIPBOARD.value,
        ActionType.INSPECT_REGION.value,
    }
)

_GUIDE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        ActionType.ANNOTATE_SCREEN.value,
        ActionType.INSPECT_REGION.value,
        ActionType.READ_FILE.value,
        ActionType.LIST_DIRECTORY.value,
        ActionType.SEARCH_FILES.value,
        ActionType.GREP_FILES.value,
        SEARCH_MEMORY_TOOL_NAME,
        ActionType.LIST_WINDOWS.value,
        ActionType.READ_CLIPBOARD.value,
    }
)

WINDOW_CONTROL_TOOL_NAME = "window_control"
READ_SCREEN_TEXT_TOOL_NAME = ActionType.READ_SCREEN_TEXT.value
BROWSER_TABS_TOOL_NAME = "browser_tabs"
BROWSER_NAVIGATE_TOOL_NAME = "browser_navigate"
BROWSER_READ_DOM_TOOL_NAME = "browser_read_dom"
BROWSER_ACT_TOOL_NAME = "browser_act"

READ_SCREEN_TEXT_TOOL_SCHEMA: dict[str, Any] = _tool(
    ActionType.READ_SCREEN_TEXT,
    "Read visible text from the active screen via local WinRT OCR.",
    {
        "max_chars": {
            "type": "integer",
            "minimum": 100,
            "maximum": 16000,
            "description": "Maximum characters to return (default 4000).",
        },
    },
)

WINDOW_CONTROL_TOOL_SCHEMA: dict[str, Any] = _tool(
    WINDOW_CONTROL_TOOL_NAME,
    "Minimize, maximize, restore, snap, or close a window.",
    {
        "op": {
            "type": "string",
            "enum": ["minimize", "maximize", "restore", "snap_left", "snap_right", "close"],
        },
        "target": {"type": "string", "description": "Optional hwnd/title/process."},
    },
    ["op"],
)

BROWSER_TABS_TOOL_SCHEMA: dict[str, Any] = _tool(
    BROWSER_TABS_TOOL_NAME,
    "List/open/switch/close CDP tabs.",
    {
        "action": {"type": "string", "enum": ["list", "new", "switch", "close"]},
        "tab_id": {"type": "string"},
        "url": {"type": "string"},
    },
    ["action"],
)

BROWSER_NAVIGATE_TOOL_SCHEMA: dict[str, Any] = _tool(
    BROWSER_NAVIGATE_TOOL_NAME,
    "Navigate CDP tab to http(s) URL.",
    {
        "url": {"type": "string"},
        "tab_id": {"type": "string"},
    },
    ["url"],
)

BROWSER_READ_DOM_TOOL_SCHEMA: dict[str, Any] = _tool(
    BROWSER_READ_DOM_TOOL_NAME,
    "Read CDP DOM [dN] and page text.",
    {
        "tab_id": {"type": "string"},
        "max_elements": {"type": "integer"},
        "max_text_chars": {"type": "integer"},
    },
)

BROWSER_ACT_TOOL_SCHEMA: dict[str, Any] = _tool(
    BROWSER_ACT_TOOL_NAME,
    "Act on CDP [dN]/selector (blocks passwords).",
    {
        "action": {"type": "string", "enum": ["click", "fill", "select", "submit", "scroll"]},
        "selector_or_id": {"type": "string", "description": "'[d1]'/CSS"},
        "value": {"type": "string"},
        "tab_id": {"type": "string"},
    },
    ["action", "selector_or_id"],
)

BROWSER_CDP_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    BROWSER_TABS_TOOL_SCHEMA,
    BROWSER_NAVIGATE_TOOL_SCHEMA,
    BROWSER_READ_DOM_TOOL_SCHEMA,
    BROWSER_ACT_TOOL_SCHEMA,
)

BROWSER_CDP_TOOL_NAMES: frozenset[str] = frozenset(
    {
        BROWSER_TABS_TOOL_NAME,
        BROWSER_NAVIGATE_TOOL_NAME,
        BROWSER_READ_DOM_TOOL_NAME,
        BROWSER_ACT_TOOL_NAME,
    }
)

_BROWSER_CDP_GUIDE_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    BROWSER_TABS_TOOL_SCHEMA,
    BROWSER_READ_DOM_TOOL_SCHEMA,
)


def _freeze_subset(
    allowed: frozenset[str] | None,
    *,
    include_annotate: bool,
    include_window_control: bool = False,
    include_read_screen_text: bool = True,
    browser_cdp_schemas: tuple[dict[str, Any], ...] = (),
) -> tuple[dict[str, Any], ...]:
    out: list[dict[str, Any]] = []
    for tool in IMA_TOOLS:
        name = str(tool.get("function", {}).get("name") or "")
        if name == ActionType.ANNOTATE_SCREEN.value and not include_annotate:
            continue
        if allowed is not None and name not in allowed and not (
            include_annotate and name == ActionType.ANNOTATE_SCREEN.value
        ):
            continue
        out.append(copy.deepcopy(tool))
    if include_read_screen_text:
        out.append(copy.deepcopy(READ_SCREEN_TEXT_TOOL_SCHEMA))
    if include_window_control:
        out.append(copy.deepcopy(WINDOW_CONTROL_TOOL_SCHEMA))
    for tool in browser_cdp_schemas:
        out.append(copy.deepcopy(tool))
    return tuple(out)


# Frozen static subsets per mode (KV-Cache Guardrail #1: byte-identical across steps).
_MODE_TOOL_CACHE: dict[tuple[str, bool, bool], tuple[dict[str, Any], ...]] = {
    ("work", False, False): _freeze_subset(None, include_annotate=False, include_window_control=True),
    ("work", True, False): _freeze_subset(None, include_annotate=True, include_window_control=True),
    ("work", False, True): _freeze_subset(
        None, include_annotate=False, include_window_control=True, browser_cdp_schemas=BROWSER_CDP_TOOL_SCHEMAS
    ),
    ("work", True, True): _freeze_subset(
        None, include_annotate=True, include_window_control=True, browser_cdp_schemas=BROWSER_CDP_TOOL_SCHEMAS
    ),
    ("buddy", False, False): _freeze_subset(
        _BUDDY_BASE_TOOL_NAMES, include_annotate=False, include_window_control=True
    ),
    ("buddy", True, False): _freeze_subset(
        _BUDDY_BASE_TOOL_NAMES, include_annotate=True, include_window_control=True
    ),
    ("buddy", False, True): _freeze_subset(
        _BUDDY_BASE_TOOL_NAMES,
        include_annotate=False,
        include_window_control=True,
        browser_cdp_schemas=BROWSER_CDP_TOOL_SCHEMAS,
    ),
    ("buddy", True, True): _freeze_subset(
        _BUDDY_BASE_TOOL_NAMES,
        include_annotate=True,
        include_window_control=True,
        browser_cdp_schemas=BROWSER_CDP_TOOL_SCHEMAS,
    ),
    ("guide", False, False): _freeze_subset(_GUIDE_TOOL_NAMES, include_annotate=True),
    ("guide", True, False): _freeze_subset(_GUIDE_TOOL_NAMES, include_annotate=True),
    ("guide", False, True): _freeze_subset(
        _GUIDE_TOOL_NAMES, include_annotate=True, browser_cdp_schemas=_BROWSER_CDP_GUIDE_TOOL_SCHEMAS
    ),
    ("guide", True, True): _freeze_subset(
        _GUIDE_TOOL_NAMES, include_annotate=True, browser_cdp_schemas=_BROWSER_CDP_GUIDE_TOOL_SCHEMAS
    ),
}


def get_tools_for_mode(
    mode: str | AssistantMode,
    *,
    include_guide: bool = False,
    include_browser_cdp: bool = False,
) -> list[dict[str, Any]]:
    """Return a frozen static tool list for ``mode`` to preserve LLM KV-cache prefixes."""
    raw = mode.value if isinstance(mode, AssistantMode) else str(mode or "buddy")
    norm = raw.strip().lower()
    if norm not in ("work", "buddy", "guide"):
        norm = "buddy"
    return list(_MODE_TOOL_CACHE[(norm, bool(include_guide), bool(include_browser_cdp))])
