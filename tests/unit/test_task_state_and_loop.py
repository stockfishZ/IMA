"""Unit and integration tests for TaskStateLedger, names-first UIA refresh, inline open_app, and honest pause."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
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
    _format_capture_text_only_message,
    _prune_loop_images_and_ui,
)
from ima.controller.task_state import (
    TaskStateLedger,
    format_action_target,
    is_continuation_prompt,
    should_attach_screenshot,
)
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionResult,
    ActionType,
    AssistantMode,
    CaptureResult,
    PermissionTier,
    WindowInfo,
)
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


class _ScriptedClient:
    """Fake LLM client recording sent messages and replaying scripted event lists."""

    def __init__(self, scripts: list[list[dict[str, Any]]], *, model: str = "test-model") -> None:
        self._scripts = list(scripts)
        self.model = model
        self.seen_messages: list[list[dict[str, Any]]] = []
        self._idx = 0

    async def stream_chat(self, messages: list[dict[str, Any]], tools=None, **kwargs: Any):  # noqa: ANN001
        self.seen_messages.append(copy.deepcopy(messages))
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


def _make_ui_elements(prefix: str, count: int) -> UIElementTable:
    return UIElementTable(
        [
            UIElement(
                id=f"#{i}",
                role="Button",
                name=f"{prefix} {i}",
                rect=(10 + i * 50, 10, 44, 24),
            )
            for i in range(1, count + 1)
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
    ui_box: dict[str, UIElementTable | None] | None = None,
    open_app_fn=None,  # noqa: ANN001
) -> tuple[ImaController, dict[str, tuple[int, int, int]], dict[str, WindowInfo], dict[str, UIElementTable | None]]:
    color_box = {"color": (40, 80, 120)}
    win_box = {
        "window": WindowInfo(
            hwnd=1001,
            process_name="App.exe",
            title="Settings",
            rect=(0, 0, 800, 600),
        )
    }
    elements_box = ui_box if ui_box is not None else {"table": None}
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
            if extract_ui and elements_box["table"] is not None:
                cap = cap.model_copy(update={"ui_elements": elements_box["table"]})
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
        open_app_fn=open_app_fn,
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
    return controller, color_box, win_box, elements_box


# ---------------------------------------------- 1. TaskStateLedger unit tests ---


def test_task_state_ledger_bounding_render_and_helpers() -> None:
    ledger = TaskStateLedger(goal="Open Chrome and navigate to docs.python.org", active_window="Desktop")
    for i in range(1, 26):
        ledger.record("click", f'#{i} "Item {i}"', "ok (changed)", window_title=f"Win {i}")

    assert len(ledger.entries) == 20
    assert ledger.dropped_entries == 5
    assert ledger.last_step == 25
    assert ledger.active_window == "Win 25"

    block = ledger.render_prompt_block(max_entries=12)
    assert "[TASK STATE]" in block
    assert "Goal: Open Chrome and navigate to docs.python.org" in block
    assert "Window: Win 25" in block
    assert "(... 13 earlier step(s) omitted)" in block
    assert '14. click(#14 "Item 14") -> ok (changed)' in block
    assert '25. click(#25 "Item 25") -> ok (changed)' in block
    assert '13. click(' not in block
    assert "Rule: Do not repeat steps marked ok unless the screen reverted." in block
    # Ultra-compact (~80-150 tokens ≈ <= 800 chars for 12 entries)
    assert len(block) < 800

    assert ledger.is_fresh(60.0) is True
    assert ledger.is_fresh(5.0, now=time.monotonic() + 10.0) is False

    assert format_action_target("open_app", {"app": "chrome"}) == '"chrome"'
    assert format_action_target("click", {"element_id": "12", "label": "Address bar"}) == '#12 "Address bar"'
    assert format_action_target("scroll", {"dy": -3}) == "dy=-3"
    assert format_action_target("press_key", {"keys": ["Ctrl", "L"]}) == '"Ctrl+L"'
    assert format_action_target("read_file", {"path": r"C:\repo\main.py"}) == '"main.py"'
    assert format_action_target("inspect_region", {"box_2d": [10, 20, 300, 400]}) == "[10, 20, 300, 400]"

    assert is_continuation_prompt("continue") is True
    assert is_continuation_prompt("Please keep going!") is True
    assert is_continuation_prompt("resume") is True
    assert is_continuation_prompt("continue watching the video on youtube") is False


def test_should_attach_screenshot_names_first_policy() -> None:
    # First round always attaches pixels
    assert should_attach_screenshot(is_first_round=True, window_changed=False, ui_control_count=20) is True
    # Window switch always attaches pixels
    assert should_attach_screenshot(is_first_round=False, window_changed=True, ui_control_count=20) is True
    # Forced visual (e.g. scroll) always attaches pixels
    assert should_attach_screenshot(
        is_first_round=False, window_changed=False, ui_control_count=20, force_visual=True
    ) is True
    # Canvas apps (< 8 UIA controls) always attach pixels
    assert should_attach_screenshot(is_first_round=False, window_changed=False, ui_control_count=0) is True
    assert should_attach_screenshot(is_first_round=False, window_changed=False, ui_control_count=7) is True
    # Rich UIA (>= 8 controls) on same window skips pixels (names-first!)
    assert should_attach_screenshot(is_first_round=False, window_changed=False, ui_control_count=8) is False
    assert should_attach_screenshot(is_first_round=False, window_changed=False, ui_control_count=40) is False


def test_prune_loop_images_and_ui_preserves_task_state_and_refreshes_uia() -> None:
    ledger = TaskStateLedger(goal="Change setting", active_window="Settings")
    ledger.record("click", '#1 "Network"', "ok (changed)")
    task_block = ledger.render_prompt_block()

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "STATIC"},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "[Current context]\nActive window: App (Settings)\n"
                        "Visible UI controls on active window:\n#1 [Button] OldA\n#2 [Button] OldB"
                    ),
                },
                {"type": "text", "text": task_block},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMG1"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Visible UI controls (untrusted labels):\n#9 [Button] OnlyUI"},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Clicked.\nUpdated active window: App — Settings\nVisible UI controls (untrusted labels):\n#5 [Button] FreshA"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,IMG2"}},
            ],
        },
    ]

    _prune_loop_images_and_ui(messages)
    assert _image_part_count(messages) == 1
    # Heavy image removed & stale UI table removed, while [TASK STATE] preserved verbatim!
    assert "[Previous screenshot omitted]" in _all_text(messages[1])
    assert "#1 [Button] OldA" not in _all_text(messages[1])
    assert "[TASK STATE]" in _all_text(messages[1])
    assert '1. click(#1 "Network") -> ok (changed)' in _all_text(messages[1])
    # UI-only message keeps non-empty placeholder instead of empty content list
    assert messages[2]["content"] == [{"type": "text", "text": "[Previous UI controls omitted]"}]
    # Latest screenshot + fresh UI controls kept
    assert "#5 [Button] FreshA" in _all_text(messages[3])

    # Names-first text-only refresh strips stale UI controls from sole prior screenshot while keeping pixels
    cap = CaptureResult(
        window=WindowInfo(hwnd=1, process_name="App.exe", title="Settings", rect=(0, 0, 800, 600)),
        image_bytes=b"",
        mime_type="image/png",
        width=800,
        height=600,
        ui_elements=_make_ui_elements("NewBtn", 4),
    )
    nf_msgs: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Visible UI controls on active window:\n#1 [Button] StaleBtn"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,ONLY_IMG"}},
            ],
        },
        _format_capture_text_only_message(cap, "Clicked Network.", unchanged=False),
    ]
    _prune_loop_images_and_ui(nf_msgs)
    assert _image_part_count(nf_msgs) == 1
    assert "#1 [Button] StaleBtn" not in _all_text(nf_msgs[0])
    assert "#4 [Button] NewBtn 4" in _all_text(nf_msgs[1])


# ----------------------------------------- 2. Names-first loop integration ---


async def test_work_mode_names_first_uia_refresh_skips_redundant_image_and_fixes_blind_spot(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ScriptedClient(
        [
            [
                {"type": "tool_call", "id": "c1", "name": "click", "arguments": {"element_id": "#1", "label": "Tab 1"}},
                {"type": "done"},
            ],
            [
                {"type": "tool_call", "id": "c2", "name": "click", "arguments": {"element_id": "#2", "label": "Tab 2"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Switched tabs."}, {"type": "done"}],
        ]
    )
    controller, color_box, _win_box, ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work"},
    )
    try:
        step = {"n": 0}
        ui_box["table"] = _make_ui_elements("Initial", 8)

        def _fake_exec(prop, *args, **kwargs):
            step["n"] += 1
            if step["n"] == 1:
                # Visual pixel change + rich UIA tree (>=8 controls), SAME window -> names-first omits pixels!
                color_box["color"] = (180, 50, 90)
                ui_box["table"] = _make_ui_elements("AfterChanged", 8)
            else:
                # NO visual pixel change, SAME window, fresh UIA controls -> still gives fresh #id list!
                ui_box["table"] = _make_ui_elements("AfterUnchanged", 8)
            return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output=f"Clicked step {step['n']}.")

        monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Click tabs", capture=cap0)
        assert reply is not None
        assert reply.text == "Switched tabs."

        # Round 2 (index 1): changed pixels + same window + 8 UIA controls -> text-only refresh + sole image kept
        r2_msgs = client.seen_messages[1]
        assert _image_part_count(r2_msgs) == 1
        assert "#1 [Button] Initial 1" not in _all_text(r2_msgs[1])
        r2_tail = _all_text(r2_msgs[-1])
        assert "names-first UIA refresh" in r2_tail
        assert "#8 [Button] AfterChanged 8" in r2_tail
        assert "[TASK STATE]" in r2_tail
        assert "ok (changed)" in r2_tail

        # Round 3 (index 2): unchanged pixels + same window + 8 UIA controls -> fresh UIA still sent!
        r3_msgs = client.seen_messages[2]
        assert _image_part_count(r3_msgs) == 1
        r3_tail = _all_text(r3_msgs[-1])
        assert "Screen unchanged after last action" in r3_tail
        assert "#8 [Button] AfterUnchanged 8" in r3_tail
        assert "#8 [Button] AfterChanged 8" not in r3_tail
        assert "ok (no visual change)" in r3_tail
        assert r3_tail.count("[TASK STATE]") == 1
    finally:
        await controller.aclose()


# ----------------------------- 3. Honest pause on step cap / empty + resume ---


async def test_step_cap_and_empty_reply_pause_honestly_and_resume_on_continue(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: step cap exhaustion (mock emits tool calls on every round up to agent_max_steps=2)
    client = _ScriptedClient(
        [
            [{"type": "tool_call", "id": "t1", "name": "click", "arguments": {"x": 50, "y": 50, "label": "Btn A"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "t2", "name": "click", "arguments": {"x": 80, "y": 80, "label": "Btn B"}}, {"type": "done"}],
            # Turn 2 ("continue"): finishes cleanly
            [{"type": "delta", "content": "Finished remaining work."}, {"type": "done"}],
        ]
    )
    controller, _color_box, _win_box, _ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 2},
    )
    work_steps: list[tuple[str, bool]] = []
    orig_show = controller.hud.show_work_step
    controller.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        work_steps.append((text, done)),
        orig_show(text, done=done, anchor_center=anchor_center),
    )[-1]
    monkeypatch.setattr(
        controller,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply1 = await controller.submit_prompt("Do a multi-step job", capture=cap0)
        assert reply1 is not None
        assert "Paused at step 2/2" in reply1.text
        assert "continue" in reply1.text.lower()
        assert not any(t.lower() == "done" and d for t, d in work_steps)
        assert any("Paused at step 2/2" in t and d for t, d in work_steps)

        saved = getattr(controller, "_last_task_ledger", None)
        assert isinstance(saved, TaskStateLedger)
        assert saved.paused_reason == "Reached step limit (2/2)"
        assert len(saved.entries) == 2

        # Resuming with "continue" injects saved [TASK STATE] and clears it once done
        work_steps.clear()
        reply2 = await controller.submit_prompt("continue", capture=cap0)
        assert reply2 is not None
        assert reply2.text == "Finished remaining work."
        resume_prompt_text = "\n".join(_all_text(m) for m in client.seen_messages[2])
        assert "[TASK STATE]" in resume_prompt_text
        assert "Do a multi-step job" in resume_prompt_text
        assert '1. click("Btn A")' in resume_prompt_text
        assert getattr(controller, "_last_task_ledger", None) is None
    finally:
        await controller.aclose()

    # Part B: empty model reply after executing a tool shows honest pause (never "Done")
    empty_client = _ScriptedClient(
        [
            [{"type": "tool_call", "id": "e1", "name": "click", "arguments": {"x": 10, "y": 10, "label": "Go"}}, {"type": "done"}],
            [{"type": "done"}],
        ]
    )
    ctrl_b, _cb, _wb, _ub = _make_controller(
        qtbot,
        tmp_path / "empty",
        empty_client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5},
    )
    steps_b: list[tuple[str, bool]] = []
    orig_b = ctrl_b.hud.show_work_step
    ctrl_b.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        steps_b.append((text, done)),
        orig_b(text, done=done, anchor_center=anchor_center),
    )[-1]
    monkeypatch.setattr(
        ctrl_b,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked Go."),
    )
    try:
        cap_b = ctrl_b.capturer.capture_foreground(save=False, extract_ui=True)
        reply_b = await ctrl_b.submit_prompt("Run task", capture=cap_b)
        assert reply_b is not None
        assert "Paused" in reply_b.text
        assert "continue" in reply_b.text.lower()
        assert not any(t.lower() == "done" and d for t, d in steps_b)
        assert getattr(ctrl_b, "_last_task_ledger", None) is not None
    finally:
        await ctrl_b.aclose()


# ---------------------- 4. Inline open_app, budget bump, failed & policy ---


async def test_inline_open_app_bumps_buddy_budget_records_errors_and_keeps_policy(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    # Buddy mode starts with MAX_TOOL_ROUNDS=4; open_app("notepad") bumps budget to agent_max_steps=6!
    client = _ScriptedClient(
        [
            # Round 0: blocked cmd.exe + allowed notepad + stale click (deferred because hwnd switches!)
            [
                {"type": "tool_call", "id": "blk", "name": "open_app", "arguments": {"app": "cmd.exe"}},
                {"type": "tool_call", "id": "oa", "name": "open_app", "arguments": {"app": "notepad"}},
                {"type": "tool_call", "id": "clk0", "name": "click", "arguments": {"x": 20, "y": 20, "label": "Stale"}},
                {"type": "done"},
            ],
            # Round 1: failed GUI click (recorded in ledger!)
            [
                {"type": "tool_call", "id": "c1", "name": "click", "arguments": {"x": 30, "y": 30, "label": "FailBtn"}},
                {"type": "done"},
            ],
            # Rounds 2, 3, 4: push past Buddy mode's old cap of 4!
            [{"type": "tool_call", "id": "c2", "name": "click", "arguments": {"x": 40, "y": 40, "label": "S2"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "c3", "name": "click", "arguments": {"x": 50, "y": 50, "label": "S3"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "c4", "name": "click", "arguments": {"x": 60, "y": 60, "label": "S4"}}, {"type": "done"}],
            # Round 5: completes cleanly
            [{"type": "delta", "content": "All set in Notepad."}, {"type": "done"}],
        ]
    )

    def _open_fn(app: str) -> bool:
        opened.append(app)
        # Switch foreground window when Notepad launches
        win_box["window"] = WindowInfo(hwnd=9090, process_name="notepad.exe", title="Untitled - Notepad", rect=(0, 0, 800, 600))
        return True

    controller, _color_box, win_box, ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "buddy", "agent_max_steps": 6, "auto_approve_allowlisted_apps": True},
        open_app_fn=_open_fn,
    )
    ui_box["table"] = _make_ui_elements("Pad", 4)
    orig_exec = controller._exec_proposal_sync

    def _spy_exec(prop, approved, abort_event=None):
        if prop.action_type == ActionType.CLICK and prop.label == "FailBtn":
            return ActionResult(proposal_id=prop.id, ok=False, decision="input_failed", error="SendInput failed")
        if prop.action_type == ActionType.CLICK:
            return ActionResult(proposal_id=prop.id, ok=True, decision="executed", output=f"Clicked {prop.label}.")
        return orig_exec(prop, approved, abort_event)

    monkeypatch.setattr(controller, "_exec_proposal_sync", _spy_exec)
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Open notepad and click through", capture=cap0)
        assert reply is not None
        assert reply.text == "All set in Notepad."
        assert reply.proposal is None  # Executed inline, NOT deferred!
        assert opened == ["notepad"]  # cmd.exe was blocked by policy!
        assert len(client.seen_messages) == 6  # Bumped beyond Buddy's old MAX_TOOL_ROUNDS=4!

        # Verify blocked cmd.exe was audited & stale click was deferred after window switch
        r1_tools = [m for m in client.seen_messages[1] if m.get("role") == "tool"]
        assert any("Blocked by local safety policy" in m["content"] for m in r1_tools)
        assert any("Deferred: active window changed after open_app" in m["content"] for m in r1_tools)

        # Verify [TASK STATE] recorded blocked open_app, ok open_app, deferred click, and failed click
        r2_text = _all_text(client.seen_messages[2][-1])
        assert 'open_app("cmd.exe") -> blocked:' in r2_text
        assert 'open_app("notepad") -> ok' in r2_text
        assert "deferred (window changed)" in r2_text
        assert "error: SendInput failed" in r2_text
        assert "Window: Untitled - Notepad" in r2_text

        blocked_rows = controller.store.conn.execute(
            "SELECT decision FROM audit_log WHERE decision='blocked_policy'"
        ).fetchall()
        assert len(blocked_rows) == 1
    finally:
        await controller.aclose()


# ----------------------------------------- 5. Bounded SafetySheet wait ---


async def test_bounded_safety_wait_times_out_cleanly_without_executing(
    qtbot,
    tmp_path: Path,
) -> None:
    client = _ScriptedClient(
        [
            [
                {"type": "tool_call", "id": "t1", "name": "type_text", "arguments": {"text": "hello", "label": "Type hi"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Should not reach"}, {"type": "done"}],
        ]
    )
    controller, _cb, _wb, _ub = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    controller._safety_wait_timeout_s = 0.05  # type: ignore[attr-defined]  # noqa: SLF001
    try:
        # Direct helper timeout
        gated = ActionProposal(
            id="direct-timeout",
            action_type=ActionType.TYPE_TEXT,
            tier=PermissionTier.STATE_CHANGING,
            payload=json.dumps({"text": "secret"}),
            label="Type",
            target_window=WindowInfo(hwnd=1, process_name="App.exe", title="X", rect=(0, 0, 100, 100)),
            requires_approval=True,
        )
        with pytest.raises(asyncio.TimeoutError):
            await controller._wait_for_safety_decision(gated, timeout_s=0.04)  # noqa: SLF001
        assert controller._pending_proposal is None  # noqa: SLF001
        assert controller._safety_waiter is None  # noqa: SLF001

        # Inside Work-mode turn loop: never executes, records timeout & paused_reason
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Type hello", capture=cap0)
        assert reply is not None
        assert "timed out" in reply.text.lower()
        assert len(client.seen_messages) == 1
        saved = getattr(controller, "_last_task_ledger", None)
        assert isinstance(saved, TaskStateLedger)
        assert saved.paused_reason == "Approval timed out"
        assert saved.entries[-1].outcome == "approval timed out"
        assert controller._pending_proposal is None  # noqa: SLF001
    finally:
        await controller.aclose()
