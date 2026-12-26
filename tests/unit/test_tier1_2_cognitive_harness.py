"""Unit tests for Wave 1 Lane B Tier 1 & Tier 2 Model-Agnostic Cognitive Harness upgrades."""

from __future__ import annotations

import io
import json
import math
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ima.config import ImaSettings
from ima.controller.prompt_helpers import (
    _build_action_proposal,
    format_observation_block,
    format_tool_validation_error,
    resolve_tool_alias,
)
from ima.controller.task_state import (
    DEFAULT_MAX_PROMPT_TOKENS,
    OscillationTracker,
    TaskStateLedger,
    quantize_action_sig,
)
from ima.controller.tools import (
    IMA_TOOLS,
    SEARCH_MEMORY_TOOL_NAME,
    _WORK_CAPTURE_MIN_MAX_EDGE,
    get_tools_for_mode,
)
from ima.memory.context_builder import (
    WORK_SYSTEM_PROMPT,
    ContextBuilder,
    get_app_playbook,
)
from ima.memory.store import MemoryStore
from ima.memory.visual_notes import VisualNoteCompressor
from ima.models import ActionType, AssistantMode, CaptureResult, WindowInfo
from ima.vision.grounding_refine import (
    _GUI_REFINE_ACTIONS,
    _REFINEABLE_ACTIONS,
    build_full_window_locate_prompt,
    build_refine_prompt,
    is_cad_eda_process,
    refine_gui_target,
)
from ima.vision.ui_elements import UIElement, UIElementTable


def _make_capture(
    tmp_path: Path,
    *,
    process_name: str,
    title: str,
    name: str = "cap.png",
    ui_items: list[UIElement] | None = None,
) -> CaptureResult:
    path = tmp_path / name
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (30, 60, 90)).save(buf, "PNG")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
    return CaptureResult(
        window=WindowInfo(hwnd=42, process_name=process_name, title=title, rect=(0, 0, 64, 48)),
        image_bytes=buf.getvalue(),
        mime_type="image/png",
        width=64,
        height=48,
        saved_path=str(path),
        ui_elements=UIElementTable(ui_items) if ui_items is not None else None,
    )


def _user_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


# ----------------------------------------- 1. Mode-scoped frozen tools ---


def test_get_tools_for_mode_is_frozen_static_and_removes_stale_wording() -> None:
    assert _WORK_CAPTURE_MIN_MAX_EDGE == 1280

    work_a = get_tools_for_mode("work", include_guide=False)
    work_b = get_tools_for_mode(AssistantMode.WORK, include_guide=False)
    assert json.dumps(work_a, separators=(",", ":")) == json.dumps(work_b, separators=(",", ":"))

    work_names = {t["function"]["name"] for t in work_a}
    assert SEARCH_MEMORY_TOOL_NAME in work_names
    assert ActionType.ANNOTATE_SCREEN.value not in work_names
    assert ActionType.CLICK.value in work_names

    work_with_guide = get_tools_for_mode("work", include_guide=True)
    assert ActionType.ANNOTATE_SCREEN.value in {t["function"]["name"] for t in work_with_guide}

    buddy = get_tools_for_mode("buddy", include_guide=False)
    buddy_names = {t["function"]["name"] for t in buddy}
    assert SEARCH_MEMORY_TOOL_NAME in buddy_names
    assert ActionType.READ_FILE.value in buddy_names
    assert ActionType.CLICK.value not in buddy_names
    assert ActionType.DRAG.value not in buddy_names
    assert ActionType.ANNOTATE_SCREEN.value not in buddy_names

    buddy_guide = get_tools_for_mode("buddy", include_guide=True)
    assert ActionType.ANNOTATE_SCREEN.value in {t["function"]["name"] for t in buddy_guide}

    guide_only = get_tools_for_mode("guide")
    guide_names = {t["function"]["name"] for t in guide_only}
    assert ActionType.ANNOTATE_SCREEN.value in guide_names
    assert ActionType.INSPECT_REGION.value in guide_names
    assert ActionType.RUN_SHELL_COMMAND.value not in guide_names

    # No stale "Propose ..." or "(approval required)" wording, no raw x/y properties
    for tool in IMA_TOOLS:
        fn = tool["function"]
        desc = fn["description"]
        assert "propose " not in desc.lower(), f"Stale 'Propose' in {fn['name']}: {desc}"
        assert "approval required" not in desc.lower(), f"Stale approval wording in {fn['name']}: {desc}"
        props = fn["parameters"]["properties"]
        assert "x" not in props and "y" not in props, f"Raw x/y still on {fn['name']}"
        assert "x1" not in props and "y2" not in props, f"Raw drag px still on {fn['name']}"

    type_props = next(
        t["function"]["parameters"]["properties"]
        for t in IMA_TOOLS
        if t["function"]["name"] == ActionType.TYPE_TEXT.value
    )
    assert type_props["clear_first"]["type"] == "boolean"
    assert "Preferred: '#N'" in type_props["element_id"]["description"]
    assert "0-1000 [y,x]" in type_props["point_2d"]["description"]


# -------------------------- 2. Lean Work system prompt + App Playbooks ---


def test_work_system_prompt_is_lean_static_and_playbooks_stay_in_user_turn(tmp_path: Path) -> None:
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )
    store = MemoryStore(settings.db_path)
    try:
        sid = store.create_session("work-playbooks")
        builder = ContextBuilder(store, settings)

        cap_chrome = _make_capture(tmp_path, process_name="chrome.exe", title="GitHub - Google Chrome", name="c.png")
        cap_code = _make_capture(tmp_path, process_name="Code.exe", title="tools.py - IMA - Visual Studio Code", name="v.png")
        cap_geo = _make_capture(tmp_path, process_name="chrome.exe", title="GeoGuessr - Let's explore the world!", name="g.png")
        cap_lt = _make_capture(tmp_path, process_name="XVIIx64.exe", title="Buck.asc", name="l.png")

        msgs_chrome = builder.build_messages(sid, "Open PRs", cap_chrome, assistant_mode="work")
        msgs_code = builder.build_messages(sid, "Edit file", cap_code, assistant_mode="work")
        msgs_geo = builder.build_messages(sid, "Zoom street sign", cap_geo, assistant_mode="work")
        msgs_lt = builder.build_messages(sid, "Click R1", cap_lt, assistant_mode="work")

        # KV-Cache Guardrail #1: system prompt is 100% byte-identical across every app!
        sys_prompt = msgs_chrome[0]["content"]
        assert sys_prompt == msgs_code[0]["content"]
        assert sys_prompt == msgs_geo[0]["content"]
        assert sys_prompt == msgs_lt[0]["content"]
        assert "Playbook (" not in sys_prompt
        # Lean Work prompt drops Buddy spoken banter/voice cadence examples
        assert "Spoken cadence" not in sys_prompt
        assert "nine-point-five" not in sys_prompt
        assert "Micro-batching" in WORK_SYSTEM_PROMPT
        assert "Live Work ticker" in WORK_SYSTEM_PROMPT

        # Dynamic user turn carries the app-specific playbook
        assert "Playbook (Browser)" in _user_text(msgs_chrome[-1])
        assert "Playbook (VS Code)" in _user_text(msgs_code[-1])
        assert "Playbook (Visual Canvas)" in _user_text(msgs_geo[-1])
        assert "Playbook (EDA/Schematic)" in _user_text(msgs_lt[-1])

        assert "Explorer" in (get_app_playbook("explorer.exe") or "")
        assert "Office" in (get_app_playbook("EXCEL.EXE") or "")
        assert get_app_playbook("unknown_app.exe", "Plain Window") is None
    finally:
        store.close()


# ------------------------------------ 3. Generalized VisualNote entities ---


def test_visual_notes_generalized_entities_preserve_ee_and_extract_windows_facts() -> None:
    comp = VisualNoteCompressor()
    text = (
        "In VS Code, opened D:\\Project\\IMA\\ima\\controller\\tools.py and "
        "https://docs.python.org/3/library/asyncio.html after hitting HTTP 503 and "
        "TimeoutError: stream stalled while chrome.exe was open."
    )
    ents = comp.extract_entities(text)
    vals = list(ents.values())
    assert any("tools.py" in v for v in vals)
    assert any("docs.python.org" in v for v in vals)
    assert any("HTTP 503" in v or "TimeoutError" in v for v in vals)
    assert any("VS Code" in v or "chrome.exe" in v for v in vals)

    # EE component extraction still works cleanly
    ee = comp.extract_entities("Buck converter R2=10k, C1=100nF, LM2596")
    assert ee["R2"] == "10k"
    assert ee["C1"] == "100nF"
    assert "LM2596" in ee.values()


# ---------------- 4. TaskStateLedger v2 <=120 tokens & circuit breakers ---


def test_task_state_ledger_v2_structured_and_capped_under_120_tokens() -> None:
    ledger = TaskStateLedger(goal="Update settings in Chrome and verify download path", active_window="Settings - Chrome")
    ledger.set_plan(["Open Chrome Settings", "Navigate to Downloads", "Change folder path", "Verify change"])
    ledger.mark_subgoal_done(0)
    ledger.add_fact(r"Download path: D:\Downloads\IMA")
    ledger.add_fact("Config saved to settings.json")
    ledger.add_avoid('#14 "Broken Link" gave no change')
    ledger.add_avoid("Region [100,100,200,200] not found")
    for i in range(1, 10):
        ledger.record("click", f'#{i} "Control {i}"', "ok (changed)", window_title="Downloads - Chrome")

    block = ledger.render_prompt_block()
    est_tokens = math.ceil(len(block) / 4)
    assert est_tokens <= DEFAULT_MAX_PROMPT_TOKENS, f"Ledger exceeded 120 tokens: {est_tokens} ({len(block)} chars)"
    assert "[TASK STATE]" in block
    assert "Plan:" in block
    assert "[x]Open Chrome Settings" in block
    assert "[>]Navigate to Downloads" in block
    assert "Facts:" in block
    assert "Avoid:" in block


def test_oscillation_tracker_quantized_2_and_3_cycles_and_zero_progress() -> None:
    assert quantize_action_sig("click|502,310") == quantize_action_sig("click|508,314")

    # Quantized jittered 2-cycle
    t2 = OscillationTracker(window_size=6, coord_bucket_px=24)
    t2.record("click|102,204", False, 77)
    t2.record("click|402,204", False, 77)
    t2.record("click|106,208", False, 77)
    t2.record("click|405,201", False, 77)
    cyc2 = t2.detect_cycle()
    assert cyc2 is not None and len(cyc2) == 2
    cb = t2.check_circuit_breaker()
    assert cb is not None and cb[0] == "oscillation"

    # Quantized 3-cycle [A, B, C, A', B', C']
    t3 = OscillationTracker(window_size=6, coord_bucket_px=24)
    for sig in ("click|100,100", "click|300,100", "click|500,100", "click|104,98", "click|298,103", "click|505,102"):
        t3.record(sig, False, 88)
    cyc3 = t3.detect_cycle()
    assert cyc3 is not None and len(cyc3) == 3

    # 3-step zero-progress even across distinct actions
    tz = OscillationTracker(window_size=6, zero_progress_limit=3)
    tz.record("click(#1)", False, 99)
    tz.record("click(#2)", False, 99)
    assert tz.detect_zero_progress() is False
    tz.record("click(#3)", False, 99)
    assert tz.detect_zero_progress() is True
    cb_z = tz.check_circuit_breaker()
    assert cb_z is not None and cb_z[0] == "zero_progress"

    # A single progress step resets zero-progress streak
    tz.record("click(#4)", True, 99)
    assert tz.zero_progress_streak() == 0
    assert tz.detect_zero_progress() is False


# ---------------- 5. Grounding refine scope + CAD/EDA prompt gating ---


async def test_grounding_refine_skips_scroll_move_mouse_and_gates_eda_hints() -> None:
    assert "scroll" not in _REFINEABLE_ACTIONS
    assert "move_mouse" not in _REFINEABLE_ACTIONS
    assert _REFINEABLE_ACTIONS == _GUI_REFINE_ACTIONS

    calls = 0

    async def fail_if_called(_msgs: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        return '{"box_2d": [100, 100, 200, 200]}'

    img = Image.new("RGB", (640, 480), (200, 200, 200))
    for action in ("scroll", "move_mouse"):
        args = {"point_2d": [500, 500], "label": "Main pane"}
        out_args, outcome = await refine_gui_target(action, args, img, fail_if_called, timeout=1.0)
        assert out_args is args
        assert outcome is None
    assert calls == 0

    assert is_cad_eda_process("XVIIx64.exe") is True
    assert is_cad_eda_process("C:\\Program Files\\KiCad\\kicad.exe") is True
    assert is_cad_eda_process("chrome.exe") is False

    ui_prompt = build_refine_prompt("Submit button", process_name="chrome.exe")
    assert "zig-zag" not in ui_prompt.lower()
    assert "clickable ui control" in ui_prompt.lower()

    eda_prompt = build_refine_prompt("R1", process_name="LTspice.exe")
    assert "zig-zag" in eda_prompt.lower()

    ui_full = build_full_window_locate_prompt("Export", process_name="Code.exe")
    assert "zig-zag" not in ui_full.lower()
    eda_full = build_full_window_locate_prompt("C2", process_name="kicad.exe")
    assert "capacitor plates" in eda_full.lower()


# ------ 6. Tool-name aliasing, validation errors & <=60-tok OBSERVATION ---


def test_tool_aliasing_validation_errors_and_observation_budget(tmp_path: Path) -> None:
    assert resolve_tool_alias("click_element") == "click"
    assert resolve_tool_alias("TYPE") == "type_text"
    assert resolve_tool_alias("press_hotkey") == "press_key"
    assert resolve_tool_alias("hotkey") == "press_key"
    assert resolve_tool_alias("shell") == "run_shell_command"
    assert resolve_tool_alias("memory_search") == "search_memory"

    cap = _make_capture(tmp_path, process_name="chrome.exe", title="Search")
    prop_click = _build_action_proposal(
        {"id": "a1", "name": "click_element", "arguments": {"point_2d": [500, 500], "label": "Go"}},
        cap,
    )
    assert prop_click is not None and prop_click.action_type == ActionType.CLICK

    prop_type = _build_action_proposal(
        {"id": "a2", "name": "type", "arguments": {"text": "hello", "clear_first": True}},
        cap,
    )
    assert prop_type is not None and prop_type.action_type == ActionType.TYPE_TEXT
    assert json.loads(prop_type.payload)["clear_first"] is True

    prop_scroll = _build_action_proposal(
        {"id": "a3", "name": "scroll_down", "arguments": {"label": "Page"}},
        cap,
    )
    assert prop_scroll is not None and prop_scroll.action_type == ActionType.SCROLL
    assert json.loads(prop_scroll.payload)["dy"] == -3

    err_alias = format_tool_validation_error("click_element", "unknown tool")
    assert "Use 'click' instead." in err_alias

    err_fuzzy = format_tool_validation_error("focuss_window", "unknown tool")
    assert "Use 'focus_window' instead." in err_fuzzy

    obs = format_observation_block(
        focus_before="none",
        focus_after='#12 [Edit] "Search repository files"',
        window_before="New Tab - Google Chrome",
        window_after="GitHub - Repositories - Google Chrome",
        ui_added=4,
        ui_removed=1,
        local_mad=18.4,
        global_mad=0.6,
        click_expected="Save",
        click_actual="Cancel",
    )
    assert obs.startswith("[OBSERVATION]")
    assert 'ClickVerify: MISMATCH expected="Save" actual="Cancel"' in obs
    assert math.ceil(len(obs) / 4) <= 60, f"Observation exceeded 60 tokens: {len(obs)} chars -> {obs}"
