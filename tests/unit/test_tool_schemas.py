"""Regression guards for compacted IMA_TOOLS schemas."""

from __future__ import annotations

import json
from typing import Any

from ima.controller.tools import IMA_TOOLS, _TARGET_PROPS, _target_props
from ima.models import ActionType
from ima.vision.guide_grammar import AnnotationKind

_EXPECTED_REQUIRED: dict[str, list[str] | None] = {
    ActionType.READ_FILE.value: ["path"],
    ActionType.LIST_DIRECTORY.value: ["path"],
    ActionType.SEARCH_FILES.value: ["root_dir", "pattern"],
    ActionType.GREP_FILES.value: ["root_dir", "pattern"],
    ActionType.WRITE_FILE.value: ["path", "content"],
    ActionType.PATCH_FILE.value: ["path", "old_text", "new_text"],
    ActionType.OPEN_APP.value: ["app"],
    ActionType.PASTE_TO_ACTIVE_WINDOW.value: ["payload"],
    ActionType.RUN_SHELL_COMMAND.value: ["command", "working_dir"],
    ActionType.OPEN_URL.value: ["url"],
    ActionType.COPY_TO_CLIPBOARD.value: ["payload"],
    "annotate_screen": ["annotations"],
    "inspect_region": ["box_2d"],
    ActionType.CLICK.value: ["label"],
    ActionType.DOUBLE_CLICK.value: ["label"],
    ActionType.RIGHT_CLICK.value: ["label"],
    ActionType.MOVE_MOUSE.value: ["label"],
    ActionType.DRAG.value: ["label"],
    ActionType.SCROLL.value: ["label"],
    ActionType.TYPE_TEXT.value: ["text"],
    ActionType.PRESS_KEY.value: ["keys"],
    ActionType.UI_PRESS.value: None,
    ActionType.UI_SET_VALUE.value: ["value"],
    ActionType.LIST_WINDOWS.value: None,
    ActionType.FOCUS_WINDOW.value: ["target"],
    ActionType.READ_CLIPBOARD.value: None,
    ActionType.WAIT.value: ["seconds"],
}

_EXPECTED_PROPS: dict[str, set[str]] = {
    ActionType.READ_FILE.value: {"path", "line_range"},
    ActionType.LIST_DIRECTORY.value: {"path"},
    ActionType.SEARCH_FILES.value: {"root_dir", "pattern"},
    ActionType.GREP_FILES.value: {"root_dir", "pattern", "glob", "case_sensitive"},
    ActionType.WRITE_FILE.value: {"path", "content", "label"},
    ActionType.PATCH_FILE.value: {"path", "old_text", "new_text", "replace_all"},
    ActionType.OPEN_APP.value: {"app", "label"},
    ActionType.PASTE_TO_ACTIVE_WINDOW.value: {"payload", "label"},
    ActionType.RUN_SHELL_COMMAND.value: {"command", "working_dir", "label"},
    ActionType.OPEN_URL.value: {"url", "label"},
    ActionType.COPY_TO_CLIPBOARD.value: {"payload", "label"},
    "annotate_screen": {"annotations"},
    "inspect_region": {"box_2d", "reason"},
    ActionType.CLICK.value: {"element_id", "point_2d", "box_2d", "zoom_relative", "x", "y", "button", "prefer_uia", "label"},
    ActionType.DOUBLE_CLICK.value: {"element_id", "point_2d", "box_2d", "zoom_relative", "x", "y", "button", "label"},
    ActionType.RIGHT_CLICK.value: {"element_id", "point_2d", "box_2d", "zoom_relative", "x", "y", "label"},
    ActionType.MOVE_MOUSE.value: {"element_id", "point_2d", "box_2d", "zoom_relative", "x", "y", "label"},
    ActionType.DRAG.value: {
        "element_id", "point_2d", "to_point_2d", "box_2d", "to_box_2d",
        "zoom_relative", "x", "y", "x1", "y1", "x2", "y2", "button", "label",
    },
    ActionType.SCROLL.value: {"element_id", "point_2d", "box_2d", "zoom_relative", "x", "y", "dx", "dy", "label"},
    ActionType.TYPE_TEXT.value: {"text", "element_id", "point_2d", "box_2d", "x", "y", "label"},
    ActionType.PRESS_KEY.value: {"keys", "label"},
    ActionType.UI_PRESS.value: {"element_id", "element_name", "element_role", "point_2d", "box_2d", "x", "y", "label"},
    ActionType.UI_SET_VALUE.value: {"value", "element_id", "element_name", "element_role", "point_2d", "box_2d", "x", "y", "label"},
    ActionType.LIST_WINDOWS.value: {"max_windows"},
    ActionType.FOCUS_WINDOW.value: {"target"},
    ActionType.READ_CLIPBOARD.value: set(),
    ActionType.WAIT.value: {"seconds"},
}


def _by_name() -> dict[str, dict[str, Any]]:
    return {tool["function"]["name"]: tool["function"] for tool in IMA_TOOLS}


def _iter_containers(obj: Any) -> list[Any]:
    out: list[Any] = []
    if isinstance(obj, dict):
        out.append(obj)
        for value in obj.values():
            out.extend(_iter_containers(value))
    elif isinstance(obj, list):
        out.append(obj)
        for item in obj:
            out.extend(_iter_containers(item))
    return out


def test_tool_count_names_and_compact_size() -> None:
    names = [tool["function"]["name"] for tool in IMA_TOOLS]
    assert len(names) == 27
    assert len(set(names)) == 27
    assert set(names) == set(_EXPECTED_REQUIRED)

    compact_bytes = len(json.dumps(IMA_TOOLS, separators=(",", ":")))
    assert compact_bytes <= 11500, f"IMA_TOOLS compact JSON grew to {compact_bytes} bytes"


def test_required_fields_props_and_enums_intact() -> None:
    tools = _by_name()
    for name, expected_req in _EXPECTED_REQUIRED.items():
        params = tools[name]["parameters"]
        assert params["type"] == "object"
        assert set(params["properties"]) == _EXPECTED_PROPS[name], f"Prop mismatch on {name}"
        if expected_req is None:
            assert "required" not in params
        else:
            assert params.get("required") == expected_req, f"Required mismatch on {name}"

    for mouse_tool in (ActionType.CLICK.value, ActionType.DOUBLE_CLICK.value, ActionType.DRAG.value):
        button = tools[mouse_tool]["parameters"]["properties"]["button"]
        assert button["type"] == "string"
        assert button["enum"] == ["left", "right", "middle"]

    ann_fn = tools["annotate_screen"]
    ann_items = ann_fn["parameters"]["properties"]["annotations"]["items"]["properties"]
    assert set(ann_items["type"]["enum"]) == {k.value for k in AnnotationKind}
    assert ann_items["zoom_relative"]["type"] == "boolean"
    assert "symbol" in ann_items["box_2d"]["description"].lower()
    assert "symbol" in ann_fn["description"].lower() or "zig-zag" in ann_fn["description"].lower()


def test_shared_target_props_are_not_aliased() -> None:
    seen_ids: set[int] = set()
    for container in _iter_containers(IMA_TOOLS):
        cid = id(container)
        assert cid not in seen_ids, "Shared mutable dict/list detected in IMA_TOOLS"
        seen_ids.add(cid)

    template_ids = {id(c) for c in _iter_containers(_TARGET_PROPS)}
    assert seen_ids.isdisjoint(template_ids)

    fresh = _target_props(zoom=True, button=True)
    fresh["box_2d"]["items"]["type"] = "string"
    assert _TARGET_PROPS["box_2d"]["items"]["type"] == "number"
    assert _by_name()[ActionType.CLICK.value]["parameters"]["properties"]["box_2d"]["items"]["type"] == "number"
