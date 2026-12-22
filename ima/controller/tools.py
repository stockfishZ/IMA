"""Tool schemas and loop/guard constants for ``ImaController``."""

from __future__ import annotations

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
