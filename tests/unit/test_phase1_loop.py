"""Phase 1 Worker D tests: stable tool_choice='none', adaptive reasoning, UIA diffs, popup blind spot, oscillation, DSML repair, and mid-loop compaction."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings, save_settings
from ima.controller.prompt_helpers import (
    UI_CONTROLS_DIFF_HEADER,
    _format_capture_text_only_message,
    _message_has_ui_controls,
    _prune_loop_images_and_ui,
    compact_loop_messages,
    estimate_loop_tokens,
)
from ima.controller.task_state import TaskStateLedger
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import ActionResult, CaptureResult, WindowInfo
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


# ------------------------------------------------------------------ helpers ---


class _NoopHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class _FakeTTSBackend:
    name = "fake-tts"

    def speak(self, text: str, stop_event: threading.Event) -> None:
        pass

    def stop(self) -> None:
        pass


class _Phase1Client:
    """Capable fake client declaring explicit tool_choice and thinking_level."""

    def __init__(
        self,
        scripts: list[list[dict[str, Any]]],
        *,
        context_limit: int = 128000,
        model: str = "phase1-test-model",
    ) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self.model = model
        self.context_limit = context_limit
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ):
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
                "temperature": temperature,
                "max_tokens": max_tokens,
                "thinking_level": thinking_level,
                "tool_choice": tool_choice,
            }
        )
        events = self._scripts[min(self._idx, len(self._scripts) - 1)]
        self._idx += 1
        for ev in events:
            yield ev

    def abort(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class _NoToolChoiceClient:
    """Legacy fake client that does NOT accept tool_choice."""

    def __init__(self, scripts: list[list[dict[str, Any]]]) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self.model = "legacy-model"
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(self, messages: list[dict[str, Any]], tools=None):  # noqa: ANN001
        self.calls.append({"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)})
        events = self._scripts[min(self._idx, len(self._scripts) - 1)]
        self._idx += 1
        for ev in events:
            yield ev

    def abort(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


def _make_settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    base: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "screenshots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "wake_word_enabled": False,
        "tts_enabled": False,
        "agent_settle_ms": 0,
        "guide_refine_enabled": False,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    base.update(overrides)
    return ImaSettings(**base)


def _make_ui_table(names: list[tuple[str, str]]) -> UIElementTable:
    return UIElementTable(
        [
            UIElement(
                id=f"#{i}",
                role=role,
                name=name,
                rect=(10 + i * 40, 10, 36, 24),
            )
            for i, (role, name) in enumerate(names, start=1)
        ]
    )


def _image_part_count(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            total += sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")
    return total


def _all_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def _make_controller(
    qtbot,
    tmp_path: Path,
    gateway_client: Any,
    *,
    settings_overrides: dict[str, Any] | None = None,
):
    color_box = {"color": (40, 80, 120)}
    win_box = {
        "window": WindowInfo(
            hwnd=1001,
            process_name="App.exe",
            title="Settings",
            rect=(0, 0, 800, 600),
        )
    }
    ui_box: dict[str, UIElementTable | None] = {"table": None}
    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=settings.auto_approve_copy,
        auto_approve_allowlisted_apps=settings.auto_approve_allowlisted_apps,
        agent_tier1_auto=settings.agent_tier1_auto,
        security_tier=settings.security_tier,
    )

    class _DynamicCapturer(ScreenCapturer):
        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            cap = super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)
            if extract_ui and ui_box["table"] is not None:
                cap = cap.model_copy(update={"ui_elements": ui_box["table"]})
            return cap

    capturer = _DynamicCapturer(
        settings,
        privacy,
        window_provider=lambda: win_box["window"],
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=color_box["color"]),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win_box["window"],
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    tts = LocalTTS(enabled=False, backends=[_FakeTTSBackend()])
    wake = WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey())

    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=gateway_client,
        tts=tts,
        wake_word=wake,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, color_box, win_box, ui_box


# ----------------------------- 1. Stable round_tools + tool_choice="none" ---


async def test_final_round_preserves_tools_sets_tool_choice_none_and_ignores_stray_calls(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []
    client = _Phase1Client(
        [
            [
                {"type": "tool_call", "id": "t1", "name": "click", "arguments": {"x": 50, "y": 50, "label": "Btn A"}},
                {"type": "done"},
            ],
            # Model ignores tool_choice="none" on final round and emits a stray tool call
            [
                {"type": "tool_call", "id": "t2", "name": "click", "arguments": {"x": 80, "y": 80, "label": "Btn B"}},
                {"type": "done"},
            ],
        ]
    )
    controller, _cb, _wb, _ub = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 2},
    )
    monkeypatch.setattr(
        controller,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: (
            executed.append(prop.label),
            ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
        )[1],
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Do two steps", capture=cap0)
        assert reply is not None
        assert len(client.calls) == 2
        assert client.calls[0]["tools"] is not None
        assert client.calls[0]["tool_choice"] is None
        # Byte-identical tool list preserved on final round for KV-cache prefix stability
        assert client.calls[1]["tools"] == client.calls[0]["tools"]
        assert client.calls[1]["tool_choice"] == "none"
        # Stray final-round tool call must NOT execute
        assert executed == ["Btn A"]
        assert "Paused at step 1/2" in reply.text
        saved = getattr(controller, "_last_task_ledger", None)
        assert isinstance(saved, TaskStateLedger)
        assert saved.paused_reason == "Reached step limit (2/2)"
    finally:
        await controller.aclose()

    # Fallback client without tool_choice still receives tools=None on final round
    legacy = _NoToolChoiceClient(
        [
            [{"type": "tool_call", "id": "l1", "name": "click", "arguments": {"x": 10, "y": 10, "label": "Go"}}, {"type": "done"}],
            [{"type": "delta", "content": "All set."}, {"type": "done"}],
        ]
    )
    ctrl2, _cb2, _wb2, _ub2 = _make_controller(
        qtbot,
        tmp_path / "legacy",
        legacy,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 2},
    )
    monkeypatch.setattr(
        ctrl2,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
    )
    try:
        cap2 = ctrl2.capturer.capture_foreground(save=False, extract_ui=True)
        reply2 = await ctrl2.submit_prompt("Run legacy", capture=cap2)
        assert reply2 is not None and reply2.text == "All set."
        assert legacy.calls[0]["tools"] is not None
        assert legacy.calls[1]["tools"] is None
    finally:
        await ctrl2.aclose()


# ------------------------------- 2. Adaptive reasoning + cap <= 2 / task ---


async def test_adaptive_reasoning_escalates_on_distress_resets_on_progress_and_caps_at_two(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: continuous distress -> low, high, max, low (cap=2)
    client = _Phase1Client(
        [
            [{"type": "tool_call", "id": "c1", "name": "click", "arguments": {"x": 20, "y": 20, "label": "One"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "c2", "name": "click", "arguments": {"x": 60, "y": 20, "label": "Two"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "c3", "name": "click", "arguments": {"x": 100, "y": 20, "label": "Three"}}, {"type": "done"}],
            [{"type": "delta", "content": "Stopped trying."}, {"type": "done"}],
        ]
    )
    controller, _cb, _wb, _ub = _make_controller(
        qtbot,
        tmp_path / "distress",
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 6},
    )
    monkeypatch.setattr(
        controller,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        await controller.submit_prompt("Click controls", capture=cap0)
        levels = [c["thinking_level"] for c in client.calls]
        assert levels == ["off", "high", "max", "off"]
    finally:
        await controller.aclose()

    # Part B: distress -> high (used=1), progress -> low, distress -> high (used=2), progress -> low
    client_b = _Phase1Client(
        [
            [{"type": "tool_call", "id": "b1", "name": "click", "arguments": {"x": 20, "y": 20, "label": "D1"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "b2", "name": "click", "arguments": {"x": 80, "y": 20, "label": "P1"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "b3", "name": "click", "arguments": {"x": 140, "y": 20, "label": "D2"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "b4", "name": "click", "arguments": {"x": 200, "y": 20, "label": "P2"}}, {"type": "done"}],
            [{"type": "delta", "content": "Done."}, {"type": "done"}],
        ]
    )
    ctrl_b, color_b, _wb_b, ui_b = _make_controller(
        qtbot,
        tmp_path / "reset",
        client_b,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 6},
    )
    step = {"n": 0}
    ui_b["table"] = _make_ui_table([("Button", f"B{i}") for i in range(5)])

    def _exec_b(prop, *a, **kw):
        step["n"] += 1
        if step["n"] in (2, 4):
            color_b["color"] = (10 + step["n"] * 40, 120, 180)
            ui_b["table"] = _make_ui_table(
                [("Button", f"B{i}") for i in range(4)] + [("Button", f"New{step['n']}")]
            )
        return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked.")

    monkeypatch.setattr(ctrl_b, "_exec_proposal_sync", _exec_b)
    try:
        cap_b = ctrl_b.capturer.capture_foreground(save=False, extract_ui=True)
        await ctrl_b.submit_prompt("Click alternating", capture=cap_b)
        levels_b = [c["thinking_level"] for c in client_b.calls]
        assert levels_b == ["off", "high", "off", "high", "off"]
    finally:
        await ctrl_b.aclose()


# ----------------------------- 3. UIA delta diff + window-change fallback ---


async def test_uia_delta_diff_same_window_and_full_table_on_window_change(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Phase1Client(
        [
            [{"type": "tool_call", "id": "u1", "name": "click", "arguments": {"element_id": "#1", "label": "Save"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "u2", "name": "click", "arguments": {"element_id": "#1", "label": "Save"}}, {"type": "done"}],
            [{"type": "delta", "content": "Finished."}, {"type": "done"}],
        ]
    )
    controller, color_box, win_box, ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5},
    )
    base_controls = [
        ("Button", "Save"),
        ("Button", "Open"),
        ("Button", "Close"),
        ("Edit", "Search"),
        ("CheckBox", "Auto"),
        ("Button", "Refresh"),
        ("Button", "Print"),
        ("Button", "Help"),
    ]
    ui_box["table"] = _make_ui_table(base_controls)
    step = {"n": 0}

    def _fake_exec(prop, *a, **kw):
        step["n"] += 1
        if step["n"] == 1:
            # Small change in same window: 1 new control added -> diff emitted!
            color_box["color"] = (180, 90, 60)
            ui_box["table"] = _make_ui_table(base_controls + [("Button", "Export")])
        else:
            # Window switch -> full screenshot + full table header (never delta)
            win_box["window"] = WindowInfo(
                hwnd=2002,
                process_name="Other.exe",
                title="Dialog",
                rect=(0, 0, 800, 600),
            )
            color_box["color"] = (20, 140, 200)
            ui_box["table"] = _make_ui_table([("Button", "OK"), ("Button", "Cancel")])
        return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked.")

    monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        await controller.submit_prompt("Update view", capture=cap0)

        r2_tail = _all_text(client.calls[1]["messages"][-1])
        assert UI_CONTROLS_DIFF_HEADER in r2_tail
        assert "+ #9 [Button] Export" in r2_tail
        assert "Visible UI controls (untrusted labels):" not in r2_tail

        r3_tail = _all_text(client.calls[2]["messages"][-1])
        assert "Visible UI controls (untrusted labels):" in r3_tail
        assert UI_CONTROLS_DIFF_HEADER not in r3_tail
        assert "#1 [Button] OK" in r3_tail
        assert _image_part_count(client.calls[2]["messages"]) == 1
    finally:
        await controller.aclose()

    # Verify _message_has_ui_controls and _prune_loop_images_and_ui handle diff headers cleanly
    cap_diff = CaptureResult(
        window=win_box["window"],
        image_bytes=b"abc",
        mime_type="image/webp",
        width=100,
        height=100,
        ui_elements=_make_ui_table(base_controls + [("Button", "Export")]),
    )
    msg_old = _format_capture_text_only_message(
        cap_diff,
        "Step 1",
        prev_ui_elements=_make_ui_table(base_controls),
    )
    assert _message_has_ui_controls(msg_old) is True
    assert UI_CONTROLS_DIFF_HEADER in _all_text(msg_old)
    msg_new = _format_capture_text_only_message(
        cap_diff,
        "Step 2",
        prev_ui_elements=_make_ui_table(base_controls + [("Button", "Export")]),
    )
    pruned = [msg_old, msg_new]
    _prune_loop_images_and_ui(pruned)
    assert UI_CONTROLS_DIFF_HEADER not in _all_text(pruned[0])
    assert "+ #6 [Button] Export" not in _all_text(pruned[0])
    assert UI_CONTROLS_DIFF_HEADER in _all_text(pruned[1])


# ---------- 4. Popup-click / right_click / screen_changed-no-UIA-delta ---


@pytest.mark.parametrize(
    "case_name,tool_name,args,change_pixels,change_ui",
    [
        ("right_click_rich_uia", "right_click", {"element_id": "#1", "label": "Item"}, True, True),
        ("popup_menu_label", "click", {"x": 50, "y": 50, "label": "Options menu"}, True, True),
        ("canvas_popup_no_uia_delta", "click", {"element_id": "#1", "label": "Details"}, True, False),
    ],
)
async def test_popup_and_canvas_actions_attach_screenshot_with_rich_uia(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    tool_name: str,
    args: dict[str, Any],
    change_pixels: bool,
    change_ui: bool,
) -> None:
    client = _Phase1Client(
        [
            [{"type": "tool_call", "id": "p1", "name": tool_name, "arguments": args}, {"type": "done"}],
            [{"type": "delta", "content": "Saw popup."}, {"type": "done"}],
        ]
    )
    controller, color_box, _wb, ui_box = _make_controller(
        qtbot,
        tmp_path / case_name,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    base_ui = [
        ("Button", "Details"),
        ("Button", "Preview"),
        ("Button", "Help"),
        ("Edit", "Input"),
        ("CheckBox", "Lock"),
    ]
    ui_box["table"] = _make_ui_table(base_ui)

    def _fake_exec(prop, *a, **kw):
        if change_pixels:
            color_box["color"] = (220, 40, 140)
        if change_ui:
            ui_box["table"] = _make_ui_table(base_ui + [("MenuItem", "Delete")])
        return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Done action.")

    monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        await controller.submit_prompt("Open menu", capture=cap0)
        r2_msgs = client.calls[1]["messages"]
        assert _image_part_count(r2_msgs) == 1
        r2_tail = _all_text(r2_msgs[-1])
        assert "names-first UIA refresh" not in r2_tail
    finally:
        await controller.aclose()


# ----------------------------- 5. OscillationTracker 2-cycle detection ---


async def test_oscillation_cycle_warns_first_then_pauses_cleanly(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    btn_a = {"type": "tool_call", "id": "a", "name": "click", "arguments": {"x": 30, "y": 30, "label": "Btn A"}}
    btn_b = {"type": "tool_call", "id": "b", "name": "click", "arguments": {"x": 200, "y": 30, "label": "Btn B"}}
    client = _Phase1Client(
        [
            [dict(btn_a, id="r1"), {"type": "done"}],
            [dict(btn_b, id="r2"), {"type": "done"}],
            [dict(btn_a, id="r3"), {"type": "done"}],
            [dict(btn_b, id="r4"), {"type": "done"}],  # 1st 2-cycle [A, B, A, B] -> warning hint
            [dict(btn_a, id="r5"), {"type": "done"}],  # 2nd 2-cycle [B, A, B, A] -> abort cleanly
            [{"type": "delta", "content": "Should not reach."}, {"type": "done"}],
        ]
    )
    controller, _cb, _wb, _ub = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 8},
    )
    monkeypatch.setattr(
        controller,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Toggle buttons", capture=cap0)
        assert reply is not None
        assert reply.text == "Paused — repeating two actions with no screen change"
        # Round 5 (index 4) must have seen the recovery hint injected after round 4
        assert len(client.calls) == 5
        r5_text = "\n".join(_all_text(m) for m in client.calls[4]["messages"])
        assert "Loop detected: alternating between two no-effect actions." in r5_text
        saved = getattr(controller, "_last_task_ledger", None)
        assert isinstance(saved, TaskStateLedger)
        assert saved.paused_reason == "Paused — repeating two actions with no screen change"
    finally:
        await controller.aclose()


# ---------------------- 6. Live DSML leak repair retry + clean abort ---


async def test_live_dsml_leak_retries_once_then_aborts_without_persisting_markup(
    qtbot,
    tmp_path: Path,
) -> None:
    leaked_markup = '<tool_call>{"name":"click","arguments":{"x":10,"y":10}}</tool_call>'
    # Part A: first leak triggers 1-shot repair retry -> second round succeeds cleanly
    client_ok = _Phase1Client(
        [
            [{"type": "delta", "content": leaked_markup}, {"type": "done"}],
            [{"type": "delta", "content": "All good now."}, {"type": "done"}],
        ]
    )
    ctrl_ok, _cb1, _wb1, _ub1 = _make_controller(
        qtbot,
        tmp_path / "retry_ok",
        client_ok,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    try:
        cap1 = ctrl_ok.capturer.capture_foreground(save=False, extract_ui=False)
        reply_ok = await ctrl_ok.submit_prompt("Run check", capture=cap1)
        assert reply_ok is not None and reply_ok.text == "All good now."
        assert len(client_ok.calls) == 2
        assert client_ok.calls[1]["thinking_level"] == "high"
        retry_msg = _all_text(client_ok.calls[1]["messages"][-1])
        assert "Format error: raw tool markup leaked as plain text." in retry_msg
        assert "<tool_call>" not in "\n".join(_all_text(m) for m in client_ok.calls[1]["messages"])
        stored_ok = ctrl_ok.store.get_recent_messages(ctrl_ok.session_id, 20)
        assert not any("<tool_call>" in str(m.get("content") or "") for m in stored_ok)
    finally:
        await ctrl_ok.aclose()

    # Part B: two consecutive leaks abort honestly without persisting poisoned markup
    dsml_leak = "<DSML><invoke name='click'><parameter name='x'>5</parameter></invoke></DSML>"
    client_bad = _Phase1Client(
        [
            [{"type": "delta", "content": dsml_leak}, {"type": "done"}],
            [{"type": "delta", "content": dsml_leak}, {"type": "done"}],
        ]
    )
    ctrl_bad, _cb2, _wb2, _ub2 = _make_controller(
        qtbot,
        tmp_path / "abort",
        client_bad,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    work_steps: list[tuple[str, bool]] = []
    orig_show = ctrl_bad.hud.show_work_step
    ctrl_bad.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        work_steps.append((text, done)),
        orig_show(text, done=done, anchor_center=anchor_center),
    )[-1]
    try:
        cap2 = ctrl_bad.capturer.capture_foreground(save=False, extract_ui=False)
        reply_bad = await ctrl_bad.submit_prompt("Run check", capture=cap2)
        assert reply_bad is not None
        assert reply_bad.text == ""
        assert any("Paused — model emitted malformed tool markup" in t and d for t, d in work_steps)
        saved = getattr(ctrl_bad, "_last_task_ledger", None)
        assert isinstance(saved, TaskStateLedger)
        assert saved.paused_reason == "Paused — model emitted malformed tool markup"
        stored_bad = ctrl_bad.store.get_recent_messages(ctrl_bad.session_id, 20)
        assert not any("dsml" in str(m.get("content") or "").lower() for m in stored_bad)
        assert not any(m.get("role") == "assistant" for m in stored_bad)
    finally:
        await ctrl_bad.aclose()


# ---------------- 7. estimate_loop_tokens + compact_loop_messages ---


def test_estimate_loop_tokens_and_compact_preserves_system_and_tool_pairs() -> None:
    tools = [{"type": "function", "function": {"name": "click", "parameters": {"type": "object"}}}]
    expected_tool_chars = len(json.dumps(tools, separators=(",", ":"), ensure_ascii=False))
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "a" * 40},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "b" * 80},
                {"type": "image_url", "image_url": {"url": "data:image/webp;base64,AAA"}},
            ],
        },
    ]
    assert estimate_loop_tokens(msgs, tools) == ((expected_tool_chars + 120) // 4) + 1800

    conv: list[dict[str, Any]] = [
        {"role": "system", "content": "Immutable system prompt"},
        {"role": "user", "content": "Initial user task"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "click", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "Clicked 1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "click", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "Clicked 2"},
        {"role": "user", "content": "Latest UI snapshot"},
    ]
    ledger_block = "[TASK STATE]\nGoal: Test\nCompleted steps:\n1. click() -> ok"
    compacted = compact_loop_messages(conv, ledger_block, objective="Test objective", keep_tail=2)
    # messages[0] preserved verbatim
    assert compacted[0] == conv[0]
    # Checkpoint user message inserted right after system prompt
    assert compacted[1]["role"] == "user"
    assert "Test objective" in compacted[1]["content"]
    assert ledger_block in compacted[1]["content"]
    assert "Prior intermediate steps compacted; fresh UI snapshot follows." in compacted[1]["content"]
    # Tail walked back so assistant(c2) and tool(c2) stay paired together
    assert compacted[2:] == conv[4:]


async def test_mid_loop_compaction_triggers_and_resets_ui_diff_baseline(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    huge_output = "X" * 30000
    client = _Phase1Client(
        [
            [{"type": "tool_call", "id": "m1", "name": "click", "arguments": {"element_id": "#1", "label": "One"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "m2", "name": "click", "arguments": {"element_id": "#2", "label": "Two"}}, {"type": "done"}],
            [{"type": "delta", "content": "Compact ok."}, {"type": "done"}],
        ],
        context_limit=10000,  # trigger = min(6000, 32000) = 6000 tokens
    )
    controller, color_box, _wb, ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5},
    )
    base_ui = [("Button", f"Btn{i}") for i in range(1, 9)]
    ui_box["table"] = _make_ui_table(base_ui)

    def _fake_exec(prop, *a, **kw):
        color_box["color"] = (100, 140, 180)
        ui_box["table"] = _make_ui_table(base_ui + [("Button", "Extra")])
        return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output=huge_output)

    monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Run large loop", capture=cap0)
        assert reply is not None and reply.text == "Compact ok."
        # Round 2 (index 1) has len(messages) == 5 > 4 and est_tokens > 6000 -> compacted!
        r2_msgs = client.calls[1]["messages"]
        assert r2_msgs[0]["role"] == "system"
        assert "Prior intermediate steps compacted; fresh UI snapshot follows." in _all_text(r2_msgs[1])
        # After round 1 compacted last_ui_table = None, round 2's capture emits full UI table (not diff)
        r3_msgs = client.calls[2]["messages"]
        assert r3_msgs[0]["role"] == "system"
        assert "Prior intermediate steps compacted; fresh UI snapshot follows." in _all_text(r3_msgs[1])
        assert "Visible UI controls (untrusted labels):" in _all_text(r3_msgs[-1])
        assert UI_CONTROLS_DIFF_HEADER not in _all_text(r3_msgs[-1])
    finally:
        await controller.aclose()


def test_review_fixes_thinking_max_clamp_baseline_diff_carry_and_code_fence() -> None:
    from ima.client.gemini_client import _thinking_config_for_model
    from ima.memory.context_builder import is_poisoned_tool_markup

    # High #1: Gemini 3/4/pro clamps "max" -> "high" (2.5-flash still maps to budget 4096)
    assert _thinking_config_for_model("gemini-3.5-flash-lite", thinking_level="max") == {"thinkingLevel": "high"}
    assert _thinking_config_for_model("gemini-4-flash", thinking_level="max") == {"thinkingLevel": "high"}
    assert _thinking_config_for_model("gemini-2.5-flash", thinking_level="max") == {"thinkingBudget": 4096}

    # High #2: _prune_loop_images_and_ui keeps 1 baseline full UI table + 1 latest diff, dropping stale middle diff
    base_msg = {"role": "user", "content": [{"type": "text", "text": "Visible UI controls (untrusted labels):\n#1 [Button] OK\n#2 [Button] Save"}]}
    mid_diff = {"role": "user", "content": [{"type": "text", "text": f"{UI_CONTROLS_DIFF_HEADER}\n+ #3 [Button] Mid"}]}
    new_diff = {"role": "user", "content": [{"type": "text", "text": f"{UI_CONTROLS_DIFF_HEADER}\n+ #4 [Button] New"}]}
    msgs = [base_msg, mid_diff, new_diff]
    _prune_loop_images_and_ui(msgs)
    assert "#1 [Button] OK" in _all_text(msgs[0])
    assert "+ #3 [Button] Mid" not in _all_text(msgs[1])
    assert "+ #4 [Button] New" in _all_text(msgs[2])

    # Med #5: compact_loop_messages carries forward UI baseline when tail has only assistant(tool_calls)+tool(result)
    comp = compact_loop_messages(
        [
            {"role": "system", "content": "sys"},
            base_msg,
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "ok"},
        ],
        "[TASK STATE]\nstep 1",
        objective="Check file",
        keep_tail=2,
    )
    assert "#1 [Button] OK" in _all_text(comp[1])
    assert "latest UI state carried forward." in _all_text(comp[1])

    # Med #7: fenced/inline code blocks with </invoke> or <parameter > are not flagged as leaked markup
    assert is_poisoned_tool_markup("Example:\n```xml\n<parameter name='x'>1</parameter>\n</invoke>\n```") is False
    assert is_poisoned_tool_markup("Use `<tool_calls>` in docs.") is False
    assert is_poisoned_tool_markup("Here you go </invoke>") is True
    assert is_poisoned_tool_markup("<tool_call>{\"name\":\"click\"}</tool_call>") is True
