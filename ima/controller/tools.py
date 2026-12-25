"""Tool schemas and loop/guard constants for ``ImaController``."""

from __future__ import annotations

import copy
from typing import Any

from ima.models import ActionType
from ima.vision.guide_grammar import (
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    INSPECT_REGION_TOOL_SCHEMA,
)


DEFAULT_STT_PROMPT = "IMA, Hey IMA."

MAX_TOOL_ROUNDS = 4

_WORK_CAPTURE_MIN_MAX_EDGE = 1920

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

_TARGET_PROPS: dict[str, dict[str, Any]] = {
    "element_id": {"type": "string"},
    "point_2d": {"type": "array", "items": {"type": "number"}},
    "box_2d": {"type": "array", "items": {"type": "number"}},
    "x": {"type": "integer"},
    "y": {"type": "integer"},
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
_LABEL_PROP: dict[str, Any] = {"type": "string"}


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
    props["x"] = copy.deepcopy(_TARGET_PROPS["x"])
    props["y"] = copy.deepcopy(_TARGET_PROPS["y"])
    if button:
        props["button"] = copy.deepcopy(_BUTTON_PROP)
    if prefer_uia:
        props["prefer_uia"] = {"type": "boolean"}
    props["label"] = copy.deepcopy(_LABEL_PROP)
    return props


def _tool(
    action: ActionType,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"type": "object", "properties": properties}
    if required is not None:
        params["required"] = required
    return {
        "type": "function",
        "function": {
            "name": action.value,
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
    _tool(
        ActionType.WRITE_FILE,
        "Propose writing UTF-8 file in allowed root (approval required).",
        {"path": {"type": "string"}, "content": {"type": "string"}, "label": {"type": "string"}},
        ["path", "content"],
    ),
    _tool(
        ActionType.OPEN_APP,
        "Propose launching app or local file.",
        {"app": {"type": "string"}, "label": {"type": "string"}},
        ["app"],
    ),
    _tool(
        ActionType.PASTE_TO_ACTIVE_WINDOW,
        "Propose pasting text into active window.",
        {"payload": {"type": "string"}, "label": {"type": "string"}},
        ["payload"],
    ),
    _tool(
        ActionType.RUN_SHELL_COMMAND,
        "Propose PowerShell command in allowed dir.",
        {"command": {"type": "string"}, "working_dir": {"type": "string"}, "label": {"type": "string"}},
        ["command", "working_dir"],
    ),
    _tool(
        ActionType.OPEN_URL,
        "Propose opening http(s) URL.",
        {"url": {"type": "string"}, "label": {"type": "string"}},
        ["url"],
    ),
    _tool(
        ActionType.COPY_TO_CLIPBOARD,
        "Propose copying text to clipboard.",
        {"payload": {"type": "string"}, "label": {"type": "string"}},
        ["payload"],
    ),
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    INSPECT_REGION_TOOL_SCHEMA,
    _tool(
        ActionType.CLICK,
        "Click '#N', 0-1000 [y,x]/[ymin,xmin,ymax,xmax] symbol body (not label), zoom_relative crop, or px.",
        _target_props(zoom=True, button=True, prefer_uia=True),
        ["label"],
    ),
    _tool(
        ActionType.DOUBLE_CLICK,
        "Double-click '#N', 0-1000 symbol body, zoom_relative, or px.",
        _target_props(zoom=True, button=True),
        ["label"],
    ),
    _tool(
        ActionType.RIGHT_CLICK,
        "Right-click '#N', 0-1000 symbol body, zoom_relative, or px.",
        _target_props(zoom=True),
        ["label"],
    ),
    _tool(
        ActionType.MOVE_MOUSE,
        "Hover '#N', 0-1000 coords, zoom_relative, or px.",
        _target_props(zoom=True),
        ["label"],
    ),
    _tool(
        ActionType.DRAG,
        "Drag start to end (0-1000 point_2d/box_2d, zoom_relative, or x1/y1->x2/y2 px).",
        {
            **_target_props(
                extra={
                    "to_point_2d": {"type": "array", "items": {"type": "number"}},
                    "to_box_2d": {"type": "array", "items": {"type": "number"}},
                },
                zoom=True,
                button=True,
            ),
            "x1": {"type": "integer"},
            "y1": {"type": "integer"},
            "x2": {"type": "integer"},
            "y2": {"type": "integer"},
        },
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
        "Type into focused input (confirmed; blocks passwords).",
        _target_props(prefix={"text": {"type": "string"}}),
        ["text"],
    ),
    _tool(
        ActionType.PRESS_KEY,
        "Press key/hotkey (e.g. 'Ctrl+F', 'Enter'; non-nav confirms).",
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
        "Set UIA input value (confirmed; blocks passwords).",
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
