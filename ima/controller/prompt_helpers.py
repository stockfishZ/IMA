"""Prompt formatting, payload normalization, loop pruning, and URL/sync helpers."""

from __future__ import annotations

import difflib
import inspect
import json
import logging
import math
import ntpath
import os
import re
import sys
import uuid
from collections.abc import Sequence
from pathlib import (
    Path,
    PurePosixPath,
)
from typing import Any
from urllib.parse import urlparse

from ima.actions.desktop_tools import resolve_row_target
from ima.actions.policy import _GUI_ACTIONS
from ima.audio.wake_word import parse_hotkey
from ima.config import ImaSettings
from ima.models import (
    ActionProposal,
    ActionType,
    AssistantMode,
    CaptureResult,
    PermissionTier,
    WindowInfo,
)
from ima.controller.task_state import TASK_STATE_HEADER
from ima.vision.grounding_refine import (
    crop_box_to_window_box,
    normalize_box_2d,
)
from ima.vision.guide_grammar import rect_from_window_bounds
from ima.vision.som_overlay import encode_capture_for_vlm
from ima.vision.ui_elements import diff_ui_tables

log = logging.getLogger("ima.main")


def _main_attr(name: str, default: Any) -> Any:
    """Resolve ``name`` through ``ima.main`` so test monkeypatches apply."""
    mod = sys.modules.get("ima.main")
    return getattr(mod, name, default) if mod is not None else default


_DESIGNATOR_TOKEN_RE = re.compile(r"\b[A-Za-z]{1,3}\d+\b")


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


def _as_bool(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() in ("true", "1", "yes"))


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
        eid = str(raw_eid).strip()
        el = _lookup_ui_element(capture, raw_eid)
        if el is not None and action_type in (
            ActionType.CLICK,
            ActionType.DOUBLE_CLICK,
            ActionType.UI_PRESS,
        ):
            ui_elements = getattr(capture, "ui_elements", None)
            if ui_elements is not None:
                resolved_el = resolve_row_target(ui_elements, el)
                if resolved_el is not None and resolved_el != el:
                    el = resolved_el
                    resolved_id = str(getattr(el, "id", "") or "").strip()
                    if resolved_id:
                        eid = resolved_id
                    element_name = str(getattr(el, "name", "") or "").strip()
                    element_role = str(getattr(el, "role", "") or "").strip()
        gui_data["element_id"] = eid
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
        if "clear_first" in args and args.get("clear_first") is not None:
            gui_data["clear_first"] = _as_bool(args.get("clear_first"))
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


def _format_capture_user_message(
    capture: CaptureResult,
    tool_summary: str,
    *,
    prompt_hint: str = "",
    som_overlay_enabled: bool = True,
) -> dict[str, Any]:
    """Build a follow-up user multimodal message carrying a fresh screenshot + UI element table."""
    import base64

    img_bytes, mime = encode_capture_for_vlm(
        capture,
        som_overlay_enabled=som_overlay_enabled,
    )
    b64 = base64.b64encode(img_bytes).decode("ascii")
    lines = [
        tool_summary,
        f"Updated active window: {capture.window.process_name} — {capture.window.title}",
    ]
    cursor_pos = getattr(capture, "cursor_pos", None)
    if isinstance(cursor_pos, (list, tuple)) and len(cursor_pos) == 2:
        cx, cy = int(cursor_pos[0]), int(cursor_pos[1])
        c_summary = str(getattr(capture, "cursor_element_summary", "") or "").strip()
        win_rect = getattr(capture, "window_rect", None)
        if win_rect is None:
            win_obj = getattr(capture, "window", None)
            raw_rect = getattr(win_obj, "rect", None)
            if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
                win_rect = (
                    int(raw_rect[0]),
                    int(raw_rect[1]),
                    int(raw_rect[2]) - int(raw_rect[0]),
                    int(raw_rect[3]) - int(raw_rect[1]),
                )
        if win_rect is not None and len(win_rect) == 4 and int(win_rect[2]) > 0 and int(win_rect[3]) > 0:
            wx, wy, ww, wh = (int(win_rect[0]), int(win_rect[1]), int(win_rect[2]), int(win_rect[3]))
            if wx <= cx < wx + ww and wy <= cy < wy + wh:
                nx = max(0, min(1000, round(((cx - wx) * 1000) / ww)))
                ny = max(0, min(1000, round(((cy - wy) * 1000) / wh)))
                c_line = f"Cursor: ({cx},{cy}) @({nx},{ny})"
                if c_summary:
                    c_line += f" over {c_summary}"
            else:
                c_line = f"Cursor: ({cx},{cy}) (outside active window)"
        else:
            c_line = f"Cursor: ({cx},{cy})"
            if c_summary:
                c_line += f" over {c_summary}"
        lines.append(c_line)
    other_windows = getattr(capture, "other_windows", None) or []
    if other_windows:
        compact_others: list[str] = []
        budget = 120
        used = 0
        for entry in other_windows[:6]:
            clean = " ".join(str(entry or "").split())
            if not clean:
                continue
            if len(clean) > 36:
                clean = clean[:35].rstrip() + "…"
            add_len = len(clean) + (2 if compact_others else 0)
            if compact_others and used + add_len > budget:
                break
            compact_others.append(clean)
            used += add_len
        if compact_others:
            lines.append("Other windows: " + ", ".join(compact_others))
    ui_elements = getattr(capture, "ui_elements", None)
    if ui_elements is not None and hasattr(ui_elements, "format_for_prompt"):
        hint = prompt_hint or tool_summary
        try:
            table_text = ui_elements.format_for_prompt(
                prompt_hint=hint,
                include_coords=True,
            )
        except TypeError:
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


def _format_capture_text_only_message(
    capture: CaptureResult,
    tool_summary: str,
    *,
    unchanged: bool = False,
    prev_ui_elements: Any = None,
    prompt_hint: str = "",
) -> dict[str, Any]:
    """Build a compact text-only follow-up carrying fresh UIA control IDs or deltas without image tokens."""
    lines = [tool_summary]
    if unchanged:
        lines.append(
            "Screen unchanged after last action; refer to the most recent screenshot above."
        )
    win = getattr(capture, "window", None)
    if win is not None:
        lines.append(f"Updated active window: {win.process_name} — {win.title}")
    if not unchanged:
        lines.append(
            "(Screenshot omitted — names-first UIA refresh; call inspect_region if you need pixels.)"
        )
    ui_elements = getattr(capture, "ui_elements", None)
    if ui_elements is not None and hasattr(ui_elements, "format_for_prompt"):
        hint = prompt_hint or tool_summary
        if prev_ui_elements is not None:
            table_text, is_diff = diff_ui_tables(
                prev_ui_elements,
                ui_elements,
                prompt_hint=hint,
                include_coords=True,
            )
            if table_text:
                header = (
                    UI_CONTROLS_DIFF_HEADER
                    if is_diff
                    else "Visible UI controls (untrusted labels):"
                )
                lines.append(f"{header}\n{table_text}")
        else:
            try:
                table_text = ui_elements.format_for_prompt(
                    prompt_hint=hint,
                    include_coords=True,
                )
            except TypeError:
                table_text = ui_elements.format_for_prompt()
            if table_text:
                lines.append("Visible UI controls (untrusted labels):\n" + table_text)
    return {
        "role": "user",
        "content": [{"type": "text", "text": "\n".join(lines)}],
    }


def _message_has_header(msg: dict[str, Any], headers: tuple[str, ...]) -> bool:
    if msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return any(h in content for h in headers)
    if isinstance(content, list):
        return any(
            isinstance(p, dict)
            and p.get("type") == "text"
            and any(h in str(p.get("text") or "") for h in headers)
            for p in content
        )
    return False


def _message_has_ui_controls(msg: dict[str, Any]) -> bool:
    return _message_has_header(msg, _UI_CONTROLS_HEADERS)


def _message_has_full_ui_controls(msg: dict[str, Any]) -> bool:
    return _message_has_header(msg, ("Visible UI controls (untrusted labels):",))


def _message_has_diff_ui_controls(msg: dict[str, Any]) -> bool:
    return _message_has_header(msg, (UI_CONTROLS_DIFF_HEADER,))


def _strip_task_state_parts(messages: list[dict[str, Any]]) -> None:
    """Remove earlier '[TASK STATE]' text parts before appending the latest ledger block."""
    for i, msg in enumerate(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            kept = [
                part
                for part in content
                if not (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and str(part.get("text") or "").startswith(TASK_STATE_HEADER)
                )
            ]
            if len(kept) != len(content):
                messages[i] = {**msg, "content": kept}
        elif isinstance(content, str) and content.startswith(TASK_STATE_HEADER):
            messages[i] = {**msg, "content": ""}


def _append_task_state_block(messages: list[dict[str, Any]], block: str) -> None:
    """Ensure only the latest compact '[TASK STATE]' block is attached to the tail user turn."""
    if not block:
        return
    _strip_task_state_parts(messages)
    if messages and messages[-1].get("role") == "user":
        tail = messages[-1]
        content = tail.get("content")
        if isinstance(content, list):
            messages[-1] = {
                **tail,
                "content": [*content, {"type": "text", "text": block}],
            }
            return
        if isinstance(content, str):
            new_content: list[dict[str, Any]] = []
            if content.strip():
                new_content.append({"type": "text", "text": content})
            new_content.append({"type": "text", "text": block})
            messages[-1] = {**tail, "content": new_content}
            return
    messages.append({"role": "user", "content": [{"type": "text", "text": block}]})


_ZOOM_CROP_PREFIX = "Zoomed native crop covering full-window box_2d="


_PREV_SCREENSHOT_PLACEHOLDER = "[Previous screenshot omitted]"


_PREV_ZOOM_PLACEHOLDER = "[Previous zoomed crop omitted]"


UI_CONTROLS_DIFF_HEADER = "Visible UI control changes (untrusted labels):"


_UI_CONTROLS_HEADERS = (
    "Visible UI controls (untrusted labels):",
    "Visible UI controls on active window:",
    UI_CONTROLS_DIFF_HEADER,
)


_UI_CONTROLS_DIFF_PREFIXES = ("#", "+", "-", "~", "No UI control changes", "(+")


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
            is_diff_header = stripped == UI_CONTROLS_DIFF_HEADER
            i += 1
            while i < len(lines):
                row = lines[i].strip()
                if not row:
                    i += 1
                    break
                if row.startswith("#") or (
                    is_diff_header and row.startswith(_UI_CONTROLS_DIFF_PREFIXES)
                ):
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

    # Keep latest UI controls table; if latest block is a delta diff, also keep its preceding full baseline table.
    ui_idxs = [i for i, m in enumerate(messages) if _message_has_ui_controls(m)]
    if len(ui_idxs) > 1:
        keep_ui: set[int] = {ui_idxs[-1]}
        if _message_has_diff_ui_controls(messages[ui_idxs[-1]]):
            for idx in reversed(ui_idxs[:-1]):
                if _message_has_full_ui_controls(messages[idx]):
                    keep_ui.add(idx)
                    break
        for i in ui_idxs:
            if i in keep_ui:
                continue
            msg = messages[i]
            content = msg.get("content")
            if isinstance(content, str):
                messages[i] = {**msg, "content": _strip_ui_controls_block(content)}
            elif isinstance(content, list):
                new_content = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        cleaned = _strip_ui_controls_block(str(part.get("text") or ""))
                        if cleaned:
                            new_content.append({**part, "text": cleaned})
                    else:
                        new_content.append(dict(part))
                if not new_content:
                    new_content.append({"type": "text", "text": "[Previous UI controls omitted]"})
                messages[i] = {**msg, "content": new_content}


def estimate_loop_tokens(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> int:
    """Estimate prompt token count (compact JSON chars/4 for tools, text chars/4, 1800 per image)."""
    total_chars = 0
    image_count = 0
    if tools:
        try:
            tools_json = json.dumps(tools, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError):
            tools_json = str(tools)
        total_chars += len(tools_json)
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "image_url":
                    image_count += 1
                elif ptype == "text":
                    total_chars += len(str(part.get("text") or ""))
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            try:
                tc_json = json.dumps(tool_calls, separators=(",", ":"), ensure_ascii=False)
            except (TypeError, ValueError):
                tc_json = str(tool_calls)
            total_chars += len(tc_json)
    return (total_chars // 4) + (image_count * 1800)


def compact_loop_messages(
    messages: list[dict[str, Any]],
    ledger_block: str,
    *,
    objective: str = "",
    keep_tail: int = 2,
) -> list[dict[str, Any]]:
    """Compact intermediate loop turns into a checkpoint while keeping messages[0] and an intact tail."""
    if len(messages) <= 1:
        return list(messages)
    keep = max(0, int(keep_tail))
    tail_start = len(messages) if keep == 0 else max(1, len(messages) - keep)
    while tail_start > 1 and tail_start < len(messages) and messages[tail_start].get("role") == "tool":
        tail_start -= 1
    if (
        tail_start > 1
        and tail_start < len(messages)
        and messages[tail_start].get("role") == "assistant"
        and messages[tail_start].get("tool_calls")
    ):
        pass
    elif (
        tail_start > 1
        and tail_start < len(messages)
        and messages[tail_start - 1].get("role") == "assistant"
        and messages[tail_start - 1].get("tool_calls")
    ):
        tail_start -= 1
    if tail_start <= 1:
        return list(messages)

    parts: list[str] = ["[CHECKPOINT]"]
    clean_obj = " ".join(str(objective or "").split())
    if clean_obj:
        parts.append(f"Objective: {clean_obj}")
    clean_ledger = (ledger_block or "").strip()
    if clean_ledger:
        parts.append(clean_ledger)
    tail_has_grounding = any(
        _message_has_ui_controls(m)
        or (
            isinstance(m.get("content"), list)
            and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
        )
        for m in messages[tail_start:]
    )
    if not tail_has_grounding:
        carried_ui: list[str] = []
        for idx in range(tail_start - 1, 0, -1):
            msg = messages[idx]
            if not _message_has_ui_controls(msg):
                continue
            raw_parts: list[str] = []
            c = msg.get("content")
            if isinstance(c, str):
                raw_parts.append(c)
            elif isinstance(c, list):
                for p in c:
                    if isinstance(p, dict) and p.get("type") == "text":
                        txt = str(p.get("text") or "")
                        if any(h in txt for h in _UI_CONTROLS_HEADERS):
                            raw_parts.append(txt)
            if raw_parts:
                carried_ui.append("\n".join(raw_parts))
                if _message_has_full_ui_controls(msg) or len(carried_ui) >= 2:
                    break
        if carried_ui:
            parts.extend(reversed(carried_ui))
            parts.append("Prior intermediate steps compacted; latest UI state carried forward.")
        else:
            parts.append("Prior intermediate steps compacted; fresh UI snapshot follows.")
    else:
        parts.append("Prior intermediate steps compacted; fresh UI snapshot follows.")
    checkpoint_msg: dict[str, Any] = {
        "role": "user",
        "content": "\n\n".join(parts),
    }
    return [messages[0], checkpoint_msg, *messages[tail_start:]]


OBSERVATION_HEADER = "[OBSERVATION]"
DEFAULT_OBSERVATION_MAX_TOKENS = 60

TOOL_NAME_ALIASES: dict[str, str] = {
    "click_element": ActionType.CLICK.value,
    "click_at": ActionType.CLICK.value,
    "left_click": ActionType.CLICK.value,
    "mouse_click": ActionType.CLICK.value,
    "tap": ActionType.CLICK.value,
    "dblclick": ActionType.DOUBLE_CLICK.value,
    "doubleclick": ActionType.DOUBLE_CLICK.value,
    "context_click": ActionType.RIGHT_CLICK.value,
    "rclick": ActionType.RIGHT_CLICK.value,
    "hover": ActionType.MOVE_MOUSE.value,
    "mouse_move": ActionType.MOVE_MOUSE.value,
    "move_cursor": ActionType.MOVE_MOUSE.value,
    "drag_and_drop": ActionType.DRAG.value,
    "mouse_drag": ActionType.DRAG.value,
    "scroll_down": ActionType.SCROLL.value,
    "scroll_up": ActionType.SCROLL.value,
    "mouse_scroll": ActionType.SCROLL.value,
    "wheel": ActionType.SCROLL.value,
    "type": ActionType.TYPE_TEXT.value,
    "input_text": ActionType.TYPE_TEXT.value,
    "enter_text": ActionType.TYPE_TEXT.value,
    "send_text": ActionType.TYPE_TEXT.value,
    "keyboard_type": ActionType.TYPE_TEXT.value,
    "hotkey": ActionType.PRESS_KEY.value,
    "press_hotkey": ActionType.PRESS_KEY.value,
    "key_press": ActionType.PRESS_KEY.value,
    "send_keys": ActionType.PRESS_KEY.value,
    "shortcut": ActionType.PRESS_KEY.value,
    "press_keys": ActionType.PRESS_KEY.value,
    "shell": ActionType.RUN_SHELL_COMMAND.value,
    "run_command": ActionType.RUN_SHELL_COMMAND.value,
    "run_shell": ActionType.RUN_SHELL_COMMAND.value,
    "powershell": ActionType.RUN_SHELL_COMMAND.value,
    "exec_command": ActionType.RUN_SHELL_COMMAND.value,
    "bash": ActionType.RUN_SHELL_COMMAND.value,
    "execute_command": ActionType.RUN_SHELL_COMMAND.value,
    "open": ActionType.OPEN_APP.value,
    "launch_app": ActionType.OPEN_APP.value,
    "start_app": ActionType.OPEN_APP.value,
    "run_app": ActionType.OPEN_APP.value,
    "browse": ActionType.OPEN_URL.value,
    "navigate": ActionType.OPEN_URL.value,
    "open_link": ActionType.OPEN_URL.value,
    "goto_url": ActionType.OPEN_URL.value,
    "read": ActionType.READ_FILE.value,
    "cat_file": ActionType.READ_FILE.value,
    "view_file": ActionType.READ_FILE.value,
    "write": ActionType.WRITE_FILE.value,
    "save_file": ActionType.WRITE_FILE.value,
    "create_file": ActionType.WRITE_FILE.value,
    "edit_file": ActionType.PATCH_FILE.value,
    "replace_in_file": ActionType.PATCH_FILE.value,
    "patch": ActionType.PATCH_FILE.value,
    "list_dir": ActionType.LIST_DIRECTORY.value,
    "ls": ActionType.LIST_DIRECTORY.value,
    "dir": ActionType.LIST_DIRECTORY.value,
    "find_files": ActionType.SEARCH_FILES.value,
    "glob_files": ActionType.SEARCH_FILES.value,
    "grep": ActionType.GREP_FILES.value,
    "search_in_files": ActionType.GREP_FILES.value,
    "search_content": ActionType.GREP_FILES.value,
    "memory_search": "search_memory",
    "recall": "search_memory",
    "search_history": "search_memory",
    "switch_window": ActionType.FOCUS_WINDOW.value,
    "activate_window": ActionType.FOCUS_WINDOW.value,
    "windows": ActionType.LIST_WINDOWS.value,
    "get_windows": ActionType.LIST_WINDOWS.value,
    "snap_window": ActionType.WINDOW_CONTROL.value,
    "close_window": ActionType.WINDOW_CONTROL.value,
    "minimize_window": ActionType.WINDOW_CONTROL.value,
    "maximize_window": ActionType.WINDOW_CONTROL.value,
    "restore_window": ActionType.WINDOW_CONTROL.value,
    "resize_window": ActionType.WINDOW_CONTROL.value,
    "list_tabs": ActionType.BROWSER_TABS.value,
    "new_tab": ActionType.BROWSER_TABS.value,
    "switch_tab": ActionType.BROWSER_TABS.value,
    "close_tab": ActionType.BROWSER_TABS.value,
    "read_dom": ActionType.BROWSER_READ_DOM.value,
    "get_dom": ActionType.BROWSER_READ_DOM.value,
    "dom_act": ActionType.BROWSER_ACT.value,
    "browser_click": ActionType.BROWSER_ACT.value,
    "get_clipboard": ActionType.READ_CLIPBOARD.value,
    "clipboard_read": ActionType.READ_CLIPBOARD.value,
    "ocr": ActionType.READ_SCREEN_TEXT.value,
    "ocr_screen": ActionType.READ_SCREEN_TEXT.value,
    "read_screen": ActionType.READ_SCREEN_TEXT.value,
    "screen_text": ActionType.READ_SCREEN_TEXT.value,
    "set_clipboard": ActionType.COPY_TO_CLIPBOARD.value,
    "copy": ActionType.COPY_TO_CLIPBOARD.value,
    "paste": ActionType.PASTE_TO_ACTIVE_WINDOW.value,
    "sleep": ActionType.WAIT.value,
    "pause": ActionType.WAIT.value,
    "zoom": ActionType.INSPECT_REGION.value,
    "zoom_region": ActionType.INSPECT_REGION.value,
    "crop_region": ActionType.INSPECT_REGION.value,
    "annotate": ActionType.ANNOTATE_SCREEN.value,
    "highlight": ActionType.ANNOTATE_SCREEN.value,
    "draw_guide": ActionType.ANNOTATE_SCREEN.value,
    "invoke_ui": ActionType.UI_PRESS.value,
    "click_ui": ActionType.UI_PRESS.value,
    "set_value": ActionType.UI_SET_VALUE.value,
    "fill_input": ActionType.UI_SET_VALUE.value,
}

_CANONICAL_TOOL_NAMES: tuple[str, ...] = tuple(
    [a.value for a in ActionType] + ["search_memory"]
)


def resolve_tool_alias(raw_name: str | None) -> str:
    """Resolve common small-model hallucinated tool names to canonical IMA tool names."""
    clean = str(raw_name or "").strip().lower()
    if not clean:
        return ""
    return TOOL_NAME_ALIASES.get(clean, clean)


def format_tool_validation_error(
    raw_name: str,
    reason: str,
    *,
    valid_tools: Sequence[str] | None = None,
    suggested_tool: str | None = None,
) -> str:
    """Build a concise structured tool-error string so models self-correct instead of aborting."""
    name = " ".join(str(raw_name or "unknown").split())[:40]
    clean_reason = " ".join(str(reason or "invalid tool call").split())[:120]
    pool = tuple(valid_tools) if valid_tools else _CANONICAL_TOOL_NAMES
    hint = suggested_tool
    if not hint and name:
        resolved = resolve_tool_alias(name)
        if resolved != name.lower() and resolved in pool:
            hint = resolved
        else:
            matches = difflib.get_close_matches(name.lower(), list(pool), n=1, cutoff=0.6)
            if matches:
                hint = matches[0]
    parts = [f"Tool error ({name}): {clean_reason}."]
    if hint:
        parts.append(f"Use '{hint}' instead.")
    elif valid_tools:
        sample = ", ".join(list(pool)[:8])
        parts.append(f"Valid tools include: {sample}.")
    return " ".join(parts)


def format_observation_block(
    *,
    focus_before: str = "",
    focus_after: str = "",
    window_before: str = "",
    window_after: str = "",
    ui_added: int = 0,
    ui_removed: int = 0,
    ui_reindexed: int = 0,
    local_mad: float | None = None,
    global_mad: float | None = None,
    local_changed: bool | None = None,
    pixel_changed: bool | None = None,
    click_expected: str = "",
    click_actual: str = "",
    occluded_by: str = "",
    max_tokens: int = DEFAULT_OBSERVATION_MAX_TOKENS,
) -> str:
    """Render a compact <=60-token ``[OBSERVATION]`` post-action diff block."""
    def _clip(text: str, limit: int) -> str:
        c = " ".join(str(text or "").split())
        return c if len(c) <= limit else c[: max(1, limit - 1)].rstrip() + "…"

    cap_tokens = max(16, int(max_tokens))
    char_cap = cap_tokens * 4
    segments: list[str] = []

    if occluded_by:
        segments.append(f'ClickVerify: OCCLUDED by "{_clip(occluded_by, 32)}"')
    elif click_expected or click_actual:
        exp_c = _clip(click_expected, 24)
        act_c = _clip(click_actual, 24)
        if exp_c and act_c and exp_c.lower() != act_c.lower():
            segments.append(f'ClickVerify: MISMATCH expected="{exp_c}" actual="{act_c}"')
        else:
            segments.append("ClickVerify: OK")

    fb = _clip(focus_before, 24)
    fa = _clip(focus_after, 24)
    if fa and fa != fb:
        segments.append(f"Focus: {fb or 'none'}->{fa}")
    elif fa:
        segments.append(f"Focus: {fa}")

    wb = _clip(window_before, 28)
    wa = _clip(window_after, 28)
    if wa and wa != wb:
        segments.append(f'Win: "{wa}"')

    if ui_added or ui_removed or ui_reindexed:
        ui_txt = f"UI: +{int(ui_added)}/-{int(ui_removed)}"
        if ui_reindexed:
            ui_txt += f"/~{int(ui_reindexed)}"
        segments.append(ui_txt)
    elif ui_added == 0 and ui_removed == 0 and (pixel_changed is not None or local_changed is not None):
        segments.append("UI: same")

    vis_parts: list[str] = []
    if local_mad is not None:
        vis_parts.append(f"local={float(local_mad):.1f}")
    elif local_changed is not None:
        vis_parts.append("local=chg" if local_changed else "local=0")
    if global_mad is not None:
        vis_parts.append(f"global={float(global_mad):.1f}")
    elif pixel_changed is not None:
        vis_parts.append("global=chg" if pixel_changed else "global=0")
    if vis_parts:
        segments.append("Visual: " + ",".join(vis_parts))

    if not segments:
        return f"{OBSERVATION_HEADER} ok"

    # Assemble within strict <= max_tokens budget, prioritizing earlier high-signal segments.
    chosen: list[str] = []
    for seg in segments:
        candidate = f"{OBSERVATION_HEADER} " + " | ".join([*chosen, seg])
        if math.ceil(len(candidate) / 4) <= cap_tokens:
            chosen.append(seg)
    if not chosen:
        raw = f"{OBSERVATION_HEADER} {segments[0]}"
        return raw[: max(1, char_cap - 1)].rstrip() + "…"
    return f"{OBSERVATION_HEADER} " + " | ".join(chosen)


def _build_action_proposal(
    tool_event: dict[str, Any],
    capture: CaptureResult | None,
    *,
    inspect_crop: tuple[tuple[int, int, int, int], tuple[int, int]] | None = None,
) -> ActionProposal | None:
    """Convert a parsed GatewayClient tool_call event into an ActionProposal."""
    orig_name = str(tool_event.get("name") or "").strip()
    raw_name = resolve_tool_alias(orig_name)
    try:
        action_type = ActionType(raw_name)
    except ValueError:
        log.warning("Ignoring unknown tool call %r from gateway", orig_name)
        return None

    args = tool_event.get("arguments") or {}
    if not isinstance(args, dict):
        return None
    orig_low = orig_name.lower()
    if orig_low in ("scroll_down", "scroll_up") and "dy" not in args and "amount" not in args:
        args = {**args, "dy": -3 if orig_low == "scroll_down" else 3}
    elif orig_low in ("close_window", "minimize_window", "maximize_window", "restore_window") and "op" not in args:
        args = {**args, "op": orig_low.removesuffix("_window")}
    elif orig_low in ("list_tabs", "new_tab", "switch_tab", "close_tab") and "action" not in args:
        tab_act = "list" if orig_low == "list_tabs" else orig_low.removesuffix("_tab")
        args = {**args, "action": tab_act}
    elif orig_low == "browser_click" and "action" not in args:
        args = {**args, "action": "click"}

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
    elif action_type == ActionType.GREP_FILES:
        pattern = str(args.get("pattern") or args.get("payload") or "")
        payload = json.dumps(
            {
                "pattern": pattern,
                "glob": str(args.get("glob") or ""),
                "case_sensitive": bool(args.get("case_sensitive")),
            },
            ensure_ascii=False,
        )
        raw_root = args.get("root_dir") or args.get("working_dir") or args.get("path")
        working_dir = str(raw_root) if raw_root is not None else None
        default_label = f"Grep {pattern}"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.WRITE_FILE:
        payload = str(args.get("content") or args.get("payload") or "")
        raw_path = args.get("path") or args.get("working_dir")
        working_dir = str(raw_path) if raw_path is not None else None
        default_label = f"Write {ntpath.basename(working_dir or '') or 'file'}"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.PATCH_FILE:
        raw_path = args.get("path") or args.get("working_dir")
        working_dir = str(raw_path) if raw_path is not None else None
        payload = json.dumps(
            {
                "old_text": str(args.get("old_text") or ""),
                "new_text": str(args.get("new_text") or ""),
                "replace_all": _as_bool(args.get("replace_all")),
            },
            ensure_ascii=False,
        )
        default_label = f"Patch {ntpath.basename(working_dir or '') or 'file'}"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.LIST_WINDOWS:
        mw = _coerce_int(args.get("max_windows"))
        payload = json.dumps({"max_windows": mw} if mw is not None else {}, ensure_ascii=False)
        default_label = "List windows"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.FOCUS_WINDOW:
        target = str(args.get("target") or args.get("payload") or "")
        payload = json.dumps({"target": target}, ensure_ascii=False)
        default_label = f"Focus {target or 'window'}"
        nominal_tier = PermissionTier.LOW_IMPACT
    elif action_type == ActionType.WINDOW_CONTROL:
        op = str(args.get("op") or args.get("operation") or args.get("action") or args.get("payload") or "").strip().lower()
        wc_data: dict[str, Any] = {"op": op}
        raw_target = args.get("target") or args.get("window")
        if raw_target not in (None, ""):
            wc_data["target"] = str(raw_target).strip()
        if args.get("hwnd") is not None:
            hwnd_int = _coerce_int(args.get("hwnd"))
            if hwnd_int is not None:
                wc_data["hwnd"] = hwnd_int
        payload = json.dumps(wc_data, ensure_ascii=False)
        op_title = op.replace("_", " ").capitalize() if op else "Control"
        default_label = f"{op_title} {wc_data.get('target') or 'window'}"
        nominal_tier = PermissionTier.STATE_CHANGING if op == "close" else PermissionTier.LOW_IMPACT
    elif action_type == ActionType.BROWSER_TABS:
        tab_act = str(args.get("action") or args.get("op") or "list").strip().lower() or "list"
        bt_data: dict[str, Any] = {"action": tab_act}
        for key in ("tab_id", "url", "port"):
            if args.get(key) not in (None, ""):
                bt_data[key] = args[key]
        payload = json.dumps(bt_data, ensure_ascii=False)
        default_label = "List browser tabs" if tab_act == "list" else f"Browser tab ({tab_act})"
        nominal_tier = (
            PermissionTier.READ_ONLY
            if tab_act == "list"
            else (PermissionTier.STATE_CHANGING if tab_act == "close" else PermissionTier.LOW_IMPACT)
        )
    elif action_type == ActionType.BROWSER_NAVIGATE:
        nav_url = str(args.get("url") or args.get("payload") or "").strip()
        bn_data: dict[str, Any] = {"url": nav_url}
        for key in ("tab_id", "port"):
            if args.get(key) not in (None, ""):
                bn_data[key] = args[key]
        payload = json.dumps(bn_data, ensure_ascii=False)
        default_label = f"Navigate to {nav_url[:40]}" if nav_url else "Navigate browser"
        nominal_tier = PermissionTier.STATE_CHANGING
    elif action_type == ActionType.BROWSER_READ_DOM:
        bd_data: dict[str, Any] = {}
        for key in ("tab_id", "max_elements", "max_text_chars", "port"):
            if args.get(key) not in (None, ""):
                bd_data[key] = args[key]
        payload = json.dumps(bd_data, ensure_ascii=False)
        default_label = "Read browser DOM"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.BROWSER_ACT:
        b_act = str(args.get("action") or args.get("op") or "").strip().lower()
        b_sel = str(
            args.get("selector_or_id")
            or args.get("selector")
            or args.get("element_id")
            or args.get("target")
            or ""
        ).strip()
        ba_data: dict[str, Any] = {"action": b_act, "selector_or_id": b_sel}
        if args.get("value") not in (None, ""):
            ba_data["value"] = str(args["value"])
        for key in ("tab_id", "port", "label"):
            if args.get(key) not in (None, ""):
                ba_data[key] = args[key]
        payload = json.dumps(ba_data, ensure_ascii=False)
        default_label = f"Browser {b_act} {b_sel}".strip() if b_act else "Browser action"
        nominal_tier = (
            PermissionTier.STATE_CHANGING
            if b_act in ("fill", "submit", "select")
            else PermissionTier.LOW_IMPACT
        )
    elif action_type == ActionType.READ_CLIPBOARD:
        payload = ""
        default_label = "Read clipboard"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.READ_SCREEN_TEXT:
        mc = _coerce_int(args.get("max_chars"))
        payload = json.dumps({"max_chars": mc} if mc is not None else {}, ensure_ascii=False)
        default_label = "Read screen text"
        nominal_tier = PermissionTier.READ_ONLY
    elif action_type == ActionType.WAIT:
        seconds = args.get("seconds", args.get("payload"))
        payload = json.dumps({"seconds": seconds}, ensure_ascii=False)
        default_label = f"Wait {seconds}s"
        nominal_tier = PermissionTier.LOW_IMPACT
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
    is_browser_list = (
        action_type == ActionType.BROWSER_TABS
        and str(args.get("action") or args.get("op") or "list").strip().lower() == "list"
    )
    req_approval = action_type not in (
        ActionType.READ_FILE,
        ActionType.LIST_DIRECTORY,
        ActionType.SEARCH_FILES,
        ActionType.GREP_FILES,
        ActionType.LIST_WINDOWS,
        ActionType.READ_CLIPBOARD,
        ActionType.READ_SCREEN_TEXT,
        ActionType.WAIT,
        ActionType.ANNOTATE_SCREEN,
        ActionType.INSPECT_REGION,
        ActionType.BROWSER_READ_DOM,
    ) and not is_browser_list

    return ActionProposal(
        id=proposal_id,
        action_type=action_type,
        tier=nominal_tier,
        payload=payload,
        label=label,
        target_window=(
            target_window
            if action_type
            in (
                ActionType.PASTE_TO_ACTIVE_WINDOW,
                ActionType.ANNOTATE_SCREEN,
                ActionType.INSPECT_REGION,
                ActionType.READ_SCREEN_TEXT,
                ActionType.WINDOW_CONTROL,
            )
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
    r"\b(?:where|click|press|hit|button|find|point|show|highlight|box|arrow|guide|"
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
    for root in _main_attr("_drive_sync_candidate_roots", _drive_sync_candidate_roots)():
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
