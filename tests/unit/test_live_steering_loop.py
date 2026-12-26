"""Unit and end-to-end async tests for 3-level live steering, cross-turn recovery, and Phase 2B capture refresh."""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings, load_settings, save_settings
from ima.controller.steering import (
    LIVE_STEERING_HEADER,
    SteeringMailbox,
    format_live_steering_message,
    should_refresh_voice_capture,
)
from ima.controller.task_state import (
    TaskStateLedger,
    should_rehydrate_interrupted_ledger,
)
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionResult,
    ActionType,
    AssistantMode,
    CaptureResult,
    WindowInfo,
)
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


# --------------------------------------------------------------------- fakes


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


class _ScriptedSteerClient:
    """Async streaming fake client supporting mid-stream pauses, abort(), and message recording."""

    def __init__(
        self,
        scripts: list[list[dict[str, Any]]],
        *,
        wait_on_round: dict[int, asyncio.Event] | None = None,
        on_round_start: Any = None,
    ) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self._wait_on_round = wait_on_round or {}
        self._on_round_start = on_round_start
        self.model = "steer-test-model"
        self.calls: list[list[dict[str, Any]]] = []
        self.abort_count = 0
        self._abort_evt: asyncio.Event | None = None

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ):
        call_idx = self._idx
        self._idx += 1
        self.calls.append(copy.deepcopy(messages))
        self._abort_evt = asyncio.Event()
        if callable(self._on_round_start):
            self._on_round_start(call_idx, messages)
        events = self._scripts[min(call_idx, len(self._scripts) - 1)]
        gate = self._wait_on_round.get(call_idx)
        for ev in events:
            if ev.get("type") == "__wait_gate__":
                if gate is not None:
                    gate.set()
                await self._abort_evt.wait()
                yield {"type": "error", "kind": "aborted", "message": "aborted by steer"}
                return
            if self._abort_evt.is_set():
                yield {"type": "error", "kind": "aborted", "message": "aborted by steer"}
                return
            yield ev

    def abort(self) -> None:
        self.abort_count += 1
        if self._abort_evt is not None:
            self._abort_evt.set()

    async def aclose(self) -> None:
        pass


class _RecordingExecutor(ActionExecutor):
    """ActionExecutor subclass recording executed actions and optional click callbacks."""

    def __init__(self, *args: Any, on_execute: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.executed: list[tuple[ActionType, str, str]] = []
        self.abort_events_bound: list[threading.Event] = []
        self._on_execute = on_execute

    def set_abort_event(self, ev: threading.Event | None) -> None:
        if ev is not None:
            self.abort_events_bound.append(ev)
        self._abort_event = ev

    def execute(self, proposal, approved: bool, session_id: str) -> ActionResult:  # noqa: ANN001
        self.executed.append((proposal.action_type, proposal.label, proposal.payload))
        if callable(self._on_execute):
            self._on_execute(proposal)
        return ActionResult(
            action_id=proposal.id,
            ok=True,
            decision="executed",
            output=f"Executed {proposal.label}",
        )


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
        "assistant_mode": "work",
        "agent_settle_ms": 0,
        "agent_takeover_enabled": False,
        "guide_refine_enabled": False,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
        "security_tier": "turbo",
    }
    base.update(overrides)
    return ImaSettings(**base)


def _make_controller(
    qtbot,
    tmp_path: Path,
    client: Any,
    *,
    settings_overrides: dict[str, Any] | None = None,
    recorder: AudioRecorder | None = None,
    local_stt: Any = None,
    on_execute: Any = None,
    steer_listener: Any = None,
    takeover_monitor: Any = None,
):
    win_box = {
        "window": WindowInfo(
            hwnd=5001,
            process_name="outlook.exe",
            title="Inbox - Mail",
            rect=(0, 0, 1000, 700),
        )
    }
    img_box = {"color": (30, 40, 50)}
    ui_box: dict[str, UIElementTable | None] = {
        "table": UIElementTable(
            [
                UIElement(id="#1", role="ListItem", name="Email A (Wrong)", rect=(40, 100, 300, 40)),
                UIElement(id="#2", role="ListItem", name="Email B (Correct)", rect=(40, 150, 300, 40)),
                UIElement(id="#3", role="Button", name="Reply", rect=(600, 80, 90, 32)),
            ]
        )
    }
    capture_calls: list[dict[str, Any]] = []

    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=True,
        auto_approve_allowlisted_apps=True,
        agent_tier1_auto=True,
        security_tier=settings.security_tier,
    )

    class _DynCapturer(ScreenCapturer):
        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            capture_calls.append({"save": save, "extract_ui": extract_ui, "hwnd": win_box["window"].hwnd})
            cap = super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)
            if extract_ui and ui_box["table"] is not None:
                cap = cap.model_copy(update={"ui_elements": ui_box["table"]})
            return cap

    capturer = _DynCapturer(
        settings,
        privacy,
        window_provider=lambda: win_box["window"],
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=img_box["color"]),
        max_edge=settings.capture_max_edge,
    )
    executor = _RecordingExecutor(
        policy,
        audit,
        on_execute=on_execute,
        verify_foreground_fn=lambda _t: win_box["window"],
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=client,
        recorder=recorder,
        local_stt=local_stt,
        tts=LocalTTS(enabled=False, backends=[_FakeTTSBackend()]),
        wake_word=WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
        steer_listener=steer_listener,
        takeover_monitor=takeover_monitor,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, win_box, img_box, ui_box, executor, capture_calls


# ----------------------------------------- 1. Config & Pure Unit Tests ---


def test_settings_live_steering_and_som_overlay_roundtrip(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    assert s.live_steering_enabled is True
    assert s.som_overlay_enabled is True

    s.live_steering_enabled = False
    s.som_overlay_enabled = False
    path = save_settings(s, tmp_path / "data" / "settings.json")
    loaded = load_settings(path)
    assert loaded.live_steering_enabled is False
    assert loaded.som_overlay_enabled is False


def test_steering_mailbox_and_task_state_helpers() -> None:
    mb = SteeringMailbox()
    assert not mb.has_pending_steer()
    assert not mb.is_voice_held()

    mb.set_voice_hold(True)
    assert mb.is_voice_held()
    assert mb.enqueue_steer("  wrong email, meant the second one ")
    assert not mb.is_voice_held()
    assert mb.has_pending_steer()
    assert mb.steer_interrupt_event.is_set()
    assert mb.drain_steers() == "wrong email, meant the second one"
    assert not mb.has_pending_steer()
    assert not mb.steer_interrupt_event.is_set()

    msg = format_live_steering_message("hey wrong email, I meant this one")
    assert LIVE_STEERING_HEADER in msg
    assert "hey wrong email, I meant this one" in msg

    ledger = TaskStateLedger(goal="Reply to Sarah's email", active_window="Inbox")
    ledger.record("click", '#1 "Email A"', "ok", "Email A")
    ledger.apply_live_steer("hey wrong email, I meant this one")
    assert len(ledger.entries) == 1
    assert "hey wrong email" in ledger.goal
    assert any("Steer:" in f for f in ledger.facts)
    assert any("Wrong target:" in a for a in ledger.avoid)

    ledger.paused_reason = "Paused — you took control"
    assert should_rehydrate_interrupted_ledger(ledger, elapsed_s=15.0, text_prompt="open Alex's email instead")
    assert not should_rehydrate_interrupted_ledger(ledger, elapsed_s=65.0, text_prompt="open Alex's email instead")
    assert not should_rehydrate_interrupted_ledger(ledger, elapsed_s=5.0, text_prompt="   ")
    ledger.paused_reason = None
    assert not should_rehydrate_interrupted_ledger(ledger, elapsed_s=5.0, text_prompt="open Alex's email")


def test_should_refresh_voice_capture_triggers() -> None:
    assert should_refresh_voice_capture(
        elapsed_s=0.5, initial_hwnd=100, current_hwnd=100, initial_cursor=(10, 10), current_cursor=(20, 20)
    )[0] is False
    assert should_refresh_voice_capture(
        elapsed_s=1.8, initial_hwnd=100, current_hwnd=100, initial_cursor=(10, 10), current_cursor=(10, 10)
    )[0] is True
    assert should_refresh_voice_capture(
        elapsed_s=0.2, initial_hwnd=100, current_hwnd=200, initial_cursor=(10, 10), current_cursor=(10, 10)
    )[0] is True
    assert should_refresh_voice_capture(
        elapsed_s=0.2, initial_hwnd=100, current_hwnd=100, initial_cursor=(10, 10), current_cursor=(120, 10)
    )[0] is True


# ----------------------------------------- 2. Scenario (a): Wrong Email Mid-Flight ---


async def test_wrong_email_voice_hold_pauses_next_click_and_midflight_steer_redirects(
    qtbot, tmp_path: Path
) -> None:
    """(a) Voice hold pauses click #2; mid-flight steer aborts in-flight LLM stream, refreshes screen, preserves history, redirects."""
    stream_gate = asyncio.Event()
    clicked_email_a = asyncio.Event()

    scripts = [
        # Round 0: model emits click(Email A) then click(Reply)
        [
            {
                "type": "tool_call",
                "id": "call_open_wrong",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Click Email A"},
            },
            {
                "type": "tool_call",
                "id": "call_reply_wrong",
                "name": "click",
                "arguments": {"element_id": "#3", "label": "Click Reply"},
            },
            {"type": "done"},
        ],
        # Round 1: starts streaming after Email A opened -> hangs at __wait_gate__ until mid-stream steer aborts it!
        [
            {"type": "delta", "content": "Drafting reply on Email A..."},
            {"type": "__wait_gate__"},
        ],
        # Round 2 (post-steer): model sees [LIVE USER STEERING] + fresh screen and clicks Email B instead!
        [
            {
                "type": "tool_call",
                "id": "call_open_correct",
                "name": "click",
                "arguments": {"element_id": "#2", "label": "Click Email B"},
            },
            {"type": "done"},
        ],
        # Round 3: final summary
        [
            {"type": "delta", "content": "Opened Email B instead."},
            {"type": "done"},
        ],
    ]

    client = _ScriptedSteerClient(scripts, wait_on_round={1: stream_gate})
    controller_box: dict[str, ImaController] = {}

    def _on_exec(prop) -> None:
        if prop.label == "Click Email A":
            # User sees wrong email open -> voice hold fires immediately BEFORE Click Reply can run!
            win_box["window"] = WindowInfo(
                hwnd=5001, process_name="outlook.exe", title="Email A (Wrong) - Mail", rect=(0, 0, 1000, 700)
            )
            img_box["color"] = (90, 20, 20)
            controller_box["ctrl"].on_steer_voice_hold()
            clicked_email_a.set()

    ctrl, win_box, img_box, _ui_box, executor, capture_calls = _make_controller(
        qtbot, tmp_path, client, on_execute=_on_exec
    )
    controller_box["ctrl"] = ctrl
    try:
        turn_task = asyncio.create_task(ctrl.submit_prompt("Reply to my latest email", capture_screen=True))
        await asyncio.wait_for(clicked_email_a.wait(), timeout=2.0)

        # Wait briefly while voice hold is active: Click Reply MUST NOT execute!
        await asyncio.sleep(0.08)
        assert [lbl for _t, lbl, _p in executor.executed] == ["Click Email A"]

        # Release voice hold (simulating short pause before utterance lands during next LLM round)
        # Wait: if we release without steer, Click Reply WOULD run — instead, let's test BOTH:
        # First send steer text while voice is held so Click Reply is skipped AND we jump to Round 1!
        # Wait: Round 1 has __wait_gate__ so let's make sure we exercise BOTH voice_hold skipping Click Reply
        # AND mid-stream pre-emption on Round 1!
        assert ctrl.steer_active_turn("wait, not that email") is True

        # Wait until Round 1 enters streaming and hits __wait_gate__
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)
        assert [lbl for _t, lbl, _p in executor.executed] == ["Click Email A"]

        # Now fire the second mid-flight steer while Round 1 LLM stream is in-flight!
        win_box["window"] = WindowInfo(
            hwnd=5001, process_name="outlook.exe", title="Email A (Still Open) - Mail", rect=(0, 0, 1000, 700)
        )
        img_box["color"] = (120, 40, 40)
        assert ctrl.steer_active_turn("hey wrong email, I meant this one") is True

        reply = await asyncio.wait_for(turn_task, timeout=3.0)
        assert reply is not None
        assert "Email B" in reply.text
        assert client.abort_count >= 1
        # Click Reply on the wrong email was NEVER executed!
        executed_labels = [lbl for _t, lbl, _p in executor.executed]
        assert "Click Email A" in executed_labels
        assert "Click Email B" in executed_labels
        assert "Click Reply" not in executed_labels

        # Verify live messages on Round 2 preserved prior tool call (Email A) AND appended [LIVE USER STEERING] + fresh screen
        round2_msgs = client.calls[2]
        assert any(
            m.get("role") == "assistant"
            and any(tc.get("function", {}).get("name") == "click" for tc in (m.get("tool_calls") or []))
            for m in round2_msgs
        )
        combined_r2 = "\n".join(_all_text(m) for m in round2_msgs)
        assert LIVE_STEERING_HEADER in combined_r2
        assert "hey wrong email, I meant this one" in combined_r2
        assert "Email A (Still Open) - Mail" in combined_r2

        # Steer utterance persisted to store
        stored_user_texts = [
            m["content"] for m in ctrl.store.get_messages(ctrl.session_id) if m.get("role") == "user"
        ]
        assert "hey wrong email, I meant this one" in stored_user_texts
        # Executor received the active turn_cancel event
        assert len(executor.abort_events_bound) >= 1
    finally:
        await ctrl.aclose()


# ----------------------------------------- 3. Scenario (b): False Voice Trigger ---


async def test_false_voice_trigger_resumes_seamlessly_without_losing_step(qtbot, tmp_path: Path) -> None:
    """(b) voice_hold -> voice_release with no steer pauses then resumes seamlessly with all steps executed."""
    step1_done = asyncio.Event()
    scripts = [
        [
            {
                "type": "tool_call",
                "id": "call_1",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Step One"},
            },
            {
                "type": "tool_call",
                "id": "call_2",
                "name": "click",
                "arguments": {"element_id": "#2", "label": "Step Two"},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Both steps finished."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedSteerClient(scripts)
    ctrl_box: dict[str, ImaController] = {}

    def _on_exec(prop) -> None:
        if prop.label == "Step One":
            ctrl_box["ctrl"].on_steer_voice_hold()
            step1_done.set()

    ctrl, _win_box, _img_box, _ui_box, executor, _caps = _make_controller(
        qtbot, tmp_path, client, on_execute=_on_exec
    )
    ctrl_box["ctrl"] = ctrl
    try:
        turn_task = asyncio.create_task(ctrl.submit_prompt("Run two clicks", capture_screen=True))
        await asyncio.wait_for(step1_done.wait(), timeout=2.0)

        # While held, Step Two must stay paused
        await asyncio.sleep(0.08)
        assert [lbl for _t, lbl, _p in executor.executed] == ["Step One"]

        # False trigger ends -> release voice hold with no steer text
        ctrl.on_steer_voice_release()

        reply = await asyncio.wait_for(turn_task, timeout=2.0)
        assert reply is not None
        assert reply.text == "Both steps finished."
        assert [lbl for _t, lbl, _p in executor.executed] == ["Step One", "Step Two"]
    finally:
        await ctrl.aclose()


# ----------------------------------------- 4. Scenario (c): Spoken "stop" ---


async def test_spoken_stop_during_live_steering_escalates_to_hard_stop_and_saves_ledger(
    qtbot, tmp_path: Path
) -> None:
    """(c) Spoken 'stop' during live steering escalates via instant_matcher to hard stop and saves ledger."""
    stream_gate = asyncio.Event()
    scripts = [
        [
            {
                "type": "tool_call",
                "id": "call_1",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Open Email A"},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Working on next step..."},
            {"type": "__wait_gate__"},
        ],
    ]
    client = _ScriptedSteerClient(scripts, wait_on_round={1: stream_gate})
    ctrl, _win_box, _img_box, _ui_box, _executor, _caps = _make_controller(qtbot, tmp_path, client)
    try:
        turn_task = asyncio.create_task(ctrl.submit_prompt("Handle my inbox", capture_screen=True))
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)

        assert ctrl.steer_active_turn("stop") is True
        res = await asyncio.wait_for(turn_task, timeout=2.0)
        assert res is None
        assert ctrl._turn_cancel_event.is_set()
        assert ctrl._last_task_ledger is not None
        assert ctrl._last_task_ledger.paused_reason
        assert len(ctrl._last_task_ledger.entries) == 1
        assert ctrl._last_task_ledger_at is not None
    finally:
        await ctrl.aclose()


# ----------------------------------------- 5. Scenario (d): Cross-Turn Ledger Recovery ---


async def test_cross_turn_ledger_recovery_after_takeover_for_non_continue_prompt(
    qtbot, tmp_path: Path
) -> None:
    """(d) Takeover saves active ledger; a non-'continue' follow-up within 60s rehydrates [TASK STATE]."""
    stream_gate = asyncio.Event()
    scripts = [
        # Turn 1, round 0: clicks Email A
        [
            {
                "type": "tool_call",
                "id": "call_1",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Click Email A"},
            },
            {"type": "done"},
        ],
        # Turn 1, round 1: waits for human takeover
        [
            {"type": "__wait_gate__"},
        ],
        # Turn 2: non-'continue' correction arrives within 60s
        [
            {"type": "delta", "content": "Switching to Alex's email now."},
            {"type": "done"},
        ],
        # Turn 3: stale ledger (>60s) should NOT rehydrate for non-continue prompt
        [
            {"type": "delta", "content": "Fresh task started."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedSteerClient(scripts, wait_on_round={1: stream_gate})
    ctrl, _win_box, _img_box, _ui_box, _executor, _caps = _make_controller(qtbot, tmp_path, client)
    try:
        turn1 = asyncio.create_task(ctrl.submit_prompt("Reply to Sarah's email", capture_screen=True))
        ctrl._active_turn_task = turn1
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)

        # Simulate physical takeover on Qt thread
        ctrl._on_takeover_qt("mouse_move")
        assert ctrl._last_task_ledger is not None
        assert "took control" in (ctrl._last_task_ledger.paused_reason or "").lower()
        assert len(ctrl._last_task_ledger.entries) == 1
        await asyncio.gather(turn1, return_exceptions=True)

        # Follow up within 60s with a non-"continue" prompt
        reply2 = await ctrl.submit_prompt("actually open Alex's email instead", capture_screen=True)
        assert reply2 is not None
        assert "Alex" in reply2.text

        turn2_msgs = client.calls[2]
        turn2_text = "\n".join(_all_text(m) for m in turn2_msgs)
        assert "[TASK STATE]" in turn2_text
        assert "Reply to Sarah's email" in turn2_text
        assert "Click Email A" in turn2_text

        # Now simulate an expired interrupted ledger (>60s old): non-continue prompt must NOT rehydrate
        stale_ledger = TaskStateLedger(goal="Old interrupted goal", paused_reason="Paused — you took control")
        stale_ledger.record("click", '#1 "Old"', "ok")
        ctrl._last_task_ledger = stale_ledger
        ctrl._last_task_ledger_at = time.monotonic() - 90.0

        reply3 = await ctrl.submit_prompt("open notepad", capture_screen=True)
        # Note: 'open notepad' is instant command; use a non-instant prompt to reach LLM
        ctrl._last_task_ledger = stale_ledger
        ctrl._last_task_ledger_at = time.monotonic() - 90.0
        reply3 = await ctrl.submit_prompt("summarize the visible window", capture_screen=True)
        assert reply3 is not None
        turn3_text = "\n".join(_all_text(m) for m in client.calls[-1])
        assert "Old interrupted goal" not in turn3_text
    finally:
        await ctrl.aclose()


# ----------------------------------------- 6. Scenario (e): End-of-Speech Fresh Capture ---


async def test_end_of_speech_fresh_capture_triggers_on_elapsed_hwnd_and_cursor(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(e) handle_voice_turn refreshes capture preserving save=save_cap (True in Buddy, False in Work)
    when >1.5s elapsed, HWND changed, or cursor moved >80px."""
    import ima.controller.turn_loop_mixin as tlm
    import ima.controller.steering as steering_mod

    wav_data = pcm16_to_wav(b"\x01\x02" * 400, 16000)

    class _HookRecorder(AudioRecorder):
        def __init__(self, on_record) -> None:
            super().__init__(sample_rate=16000)
            self._on_record = on_record

        def record_until_silence(self, max_seconds=12.0, cancel_event=None, **kwargs) -> bytes:
            self._on_record()
            return wav_data

    class _FakeLocalSTT:
        def available(self) -> bool:
            return True

        def transcribe_wav_bytes(self, wav_bytes: bytes) -> str:
            return "click this button right here"

    # Case 1: HWND changed during recording (Buddy mode preserves save=True)
    client1 = _ScriptedSteerClient([[{"type": "delta", "content": "Saw new window."}, {"type": "done"}]])
    win_box_ref: dict[str, WindowInfo] = {}

    def _switch_window() -> None:
        win_box_ref["window"] = WindowInfo(
            hwnd=9999, process_name="code.exe", title="New Active Window", rect=(0, 0, 800, 600)
        )

    ctrl1, win_box1, _, _, _, cap_calls1 = _make_controller(
        qtbot,
        tmp_path / "hwnd",
        client1,
        settings_overrides={"assistant_mode": "buddy"},
        recorder=_HookRecorder(_switch_window),
        local_stt=_FakeLocalSTT(),
    )
    win_box_ref = win_box1
    monkeypatch.setattr(steering_mod, "get_cursor_pos_safe", lambda: (100, 100))
    monkeypatch.setattr(tlm, "get_cursor_pos_safe", lambda: (100, 100))
    try:
        reply1 = await ctrl1.handle_voice_turn(source="hotkey")
        assert reply1 is not None
        assert cap_calls1[-1]["hwnd"] == 9999
        assert cap_calls1[-1]["save"] is True
    finally:
        await ctrl1.aclose()

    # Case 2: Cursor moved > 80px during recording (Buddy mode preserves save=True)
    cursor_state = {"pos": (100, 100)}
    monkeypatch.setattr(tlm, "get_cursor_pos_safe", lambda: cursor_state["pos"])
    client2 = _ScriptedSteerClient([[{"type": "delta", "content": "Saw cursor move."}, {"type": "done"}]])

    def _move_cursor() -> None:
        cursor_state["pos"] = (350, 100)

    ctrl2, _, _, _, _, cap_calls2 = _make_controller(
        qtbot,
        tmp_path / "cursor",
        client2,
        settings_overrides={"assistant_mode": "buddy"},
        recorder=_HookRecorder(_move_cursor),
        local_stt=_FakeLocalSTT(),
    )
    try:
        reply2 = await ctrl2.handle_voice_turn(source="hotkey")
        assert reply2 is not None
        assert len(cap_calls2) >= 2
        assert cap_calls2[-1]["save"] is True
    finally:
        await ctrl2.aclose()

    # Case 3: >1.5s elapsed during recording (Work mode keeps zero-disk-I/O save=False)
    fake_clock = {"t": 1000.0}
    orig_monotonic = tlm.time.monotonic
    monkeypatch.setattr(tlm.time, "monotonic", lambda: fake_clock["t"])
    cursor_state["pos"] = (100, 100)
    client3 = _ScriptedSteerClient([[{"type": "delta", "content": "Saw fresh frame."}, {"type": "done"}]])

    def _advance_clock() -> None:
        fake_clock["t"] += 2.2

    ctrl3, _, _, _, _, cap_calls3 = _make_controller(
        qtbot,
        tmp_path / "elapsed",
        client3,
        settings_overrides={"assistant_mode": "work"},
        recorder=_HookRecorder(_advance_clock),
        local_stt=_FakeLocalSTT(),
    )
    try:
        reply3 = await ctrl3.handle_voice_turn(source="hotkey")
        assert reply3 is not None
        assert cap_calls3[-1]["save"] is False
    finally:
        monkeypatch.setattr(tlm.time, "monotonic", orig_monotonic)
        await ctrl3.aclose()


# ----------------------------------------- 7. Scenario (f): HUD Prompt Routes to Steer ---


async def test_hud_prompt_submitted_routes_to_steer_active_turn_while_working(
    qtbot, tmp_path: Path
) -> None:
    """(f) _on_hud_prompt_submitted routes to steer_active_turn during active Work turn instead of cancelling."""
    stream_gate = asyncio.Event()
    scripts = [
        [
            {"type": "delta", "content": "Checking tab 1..."},
            {"type": "__wait_gate__"},
        ],
        [
            {"type": "delta", "content": "Switched to the blue tab as requested."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedSteerClient(scripts, wait_on_round={0: stream_gate})
    ctrl, _win_box, _img_box, _ui_box, _executor, _caps = _make_controller(qtbot, tmp_path, client)
    try:
        active_task = asyncio.create_task(ctrl.submit_prompt("Find the invoice tab", capture_screen=True))
        ctrl._active_turn_task = active_task
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)

        # Submit text via HUD while Work turn is actively running
        ctrl._on_hud_prompt_submitted("no, click the blue tab instead")

        # Must NOT cancel the running task or set turn_cancel!
        assert not active_task.cancelled()
        assert ctrl._active_turn_task is active_task
        assert not ctrl._turn_cancel_event.is_set()

        reply = await asyncio.wait_for(active_task, timeout=2.0)
        assert reply is not None
        assert "blue tab" in reply.text
        combined = "\n".join(_all_text(m) for m in client.calls[1])
        assert LIVE_STEERING_HEADER in combined
        assert "no, click the blue tab instead" in combined
    finally:
        await ctrl.aclose()


# ----------------------------------------- 8. Tier-0 read_screen_text, Guide OCR, Listener & Takeover Wiring ---


async def test_read_screen_text_tool_dispatch_and_guide_ocr_and_listener_wiring(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify read_screen_text dispatch, Guide Mode sparse OCR, SteerListener lifecycle/TTS mute, and Takeover own-window hook."""
    import ima.actions.desktop_tools as dt_mod
    import ima.controller.turn_loop_mixin as tlm

    class _SpySteerListener:
        def __init__(self) -> None:
            self.starts = 0
            self.stops = 0
            self.muted_history: list[bool] = []

        def start(self) -> None:
            self.starts += 1

        def stop(self) -> None:
            self.stops += 1

        def set_muted(self, muted: bool) -> None:
            self.muted_history.append(bool(muted))

    class _SpyTakeover:
        def __init__(self) -> None:
            self.running = True
            self.armed = False
            self.own_checker = None

        def set_own_window_checker(self, fn) -> None:
            self.own_checker = fn

        def start(self) -> bool:
            self.running = True
            return True

        def set_armed(self, armed: bool) -> None:
            self.armed = armed

        def stop(self) -> None:
            self.running = False

    monkeypatch.setattr(
        dt_mod,
        "execute_read_screen_text",
        lambda capture, *, max_chars=4000: {"ok": True, "text": "Invoice #9042 Total $120"},
        raising=False,
    )

    spy_listener = _SpySteerListener()
    spy_takeover = _SpyTakeover()
    scripts = [
        [
            {
                "type": "tool_call",
                "id": "call_rst",
                "name": "read_screen_text",
                "arguments": {"max_chars": 1000},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "The invoice total is $120."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedSteerClient(scripts)
    ctrl, _win_box, _img_box, _ui_box, _executor, _caps = _make_controller(
        qtbot,
        tmp_path / "work",
        client,
        steer_listener=spy_listener,
        takeover_monitor=spy_takeover,
    )
    try:
        assert spy_takeover.own_checker is not None

        # TTS speaking signal mutes and unmutes SteerListener
        ctrl.tts.set_enabled(True)
        ctrl._tts_speaking_allowed = True
        ctrl._on_tts_speaking_qt(True)
        ctrl._stop_tts()
        assert True in spy_listener.muted_history
        assert False in spy_listener.muted_history

        reply = await ctrl.submit_prompt("Read the invoice total", capture_screen=True)
        assert reply is not None
        assert "$120" in reply.text
        assert spy_listener.starts == 1
        assert spy_listener.stops >= 1

        tool_msgs = [m for m in client.calls[1] if m.get("role") == "tool"]
        assert any("Invoice #9042 Total $120" in str(m.get("content") or "") for m in tool_msgs)
    finally:
        await ctrl.aclose()

    # Guide Mode runs supplement_ocr_if_sparse
    ocr_calls = {"n": 0}
    monkeypatch.setattr(tlm, "supplement_ocr_if_sparse", lambda cap: ocr_calls.__setitem__("n", ocr_calls["n"] + 1))
    client_guide = _ScriptedSteerClient([[{"type": "delta", "content": "The button is top-right."}, {"type": "done"}]])
    ctrl_g, _, _, _, _, _ = _make_controller(
        qtbot,
        tmp_path / "guide",
        client_guide,
        settings_overrides={"assistant_mode": "buddy", "guide_overlay_enabled": True},
    )
    try:
        reply_g = await ctrl_g.submit_prompt("Where is the Reply button?", capture_screen=True)
        assert reply_g is not None
        assert ocr_calls["n"] >= 1
    finally:
        await ctrl_g.aclose()


# ----------------------------------------- 9. QA Regression Guards (P0/P1/P2 Fixes) ---


async def test_pill_mic_click_during_work_turn_toggles_steer_mute_without_cancelling(
    qtbot, tmp_path: Path
) -> None:
    """Clicking pill_mic_btn during an active Work turn with _live_mic_active=False must toggle
    SteerListener mute instead of calling set_live_mic(False) and cancelling the turn."""
    stream_gate = asyncio.Event()

    class _SpySteerListener:
        def __init__(self) -> None:
            self.is_muted = False
            self.starts = 0
            self.stops = 0

        def start(self) -> None:
            self.starts += 1

        def stop(self) -> None:
            self.stops += 1

        def set_muted(self, muted: bool) -> None:
            self.is_muted = bool(muted)

    spy = _SpySteerListener()
    scripts = [
        [{"type": "delta", "content": "Working…"}, {"type": "__wait_gate__"}],
        [{"type": "delta", "content": "Done."}, {"type": "done"}],
    ]
    client = _ScriptedSteerClient(scripts, wait_on_round={0: stream_gate})
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path, client, steer_listener=spy)
    try:
        task = asyncio.create_task(ctrl.submit_prompt("Check inbox", capture_screen=True))
        ctrl._active_turn_task = task
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)

        assert ctrl._live_mic_active is False
        assert ctrl.hud.steer_listening_active is True
        assert ctrl.hud.pill_mic_btn.isVisible()

        # First click mutes SteerListener without cancelling the active turn!
        ctrl.hud.pill_mic_btn.click()
        assert spy.is_muted is True
        assert ctrl.hud.steer_muted is True
        assert not task.cancelled()
        assert ctrl._active_turn_task is task
        assert not ctrl._turn_cancel_event.is_set()

        # Second click unmutes SteerListener
        ctrl.hud.pill_mic_btn.click()
        assert spy.is_muted is False
        assert ctrl.hud.steer_muted is False
        assert not task.cancelled()

        # Let turn finish normally
        ctrl.steer_active_turn("proceed")
        reply = await asyncio.wait_for(task, timeout=2.0)
        assert reply is not None
    finally:
        await ctrl.aclose()


async def test_on_steer_text_qt_does_not_double_enqueue_or_abort_drained_steer(
    qtbot, tmp_path: Path
) -> None:
    """When _on_steer_text_from_thread enqueues and the loop already drained the steer before
    _on_steer_text_qt runs, _on_steer_text_qt must neither re-enqueue nor abort the new stream."""
    client = _ScriptedSteerClient([[{"type": "done"}]])
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path, client)
    try:
        mailbox = ctrl._active_steering_mailbox = SteeringMailbox()
        ctrl._on_steer_text_from_thread("use email B")
        assert mailbox.has_pending_steer() is True

        # Simulate asyncio loop draining the steer and starting a new steered stream BEFORE Qt slot runs
        drained = mailbox.drain_steers()
        assert drained == "use email B"
        assert mailbox.has_pending_steer() is False

        # Now the queued Qt slot runs — must NOT re-enqueue and must NOT call gateway_client.abort()
        aborts_before = client.abort_count
        ctrl._on_steer_text_qt("use email B")
        assert mailbox.has_pending_steer() is False
        assert client.abort_count == aborts_before
    finally:
        await ctrl.aclose()


async def test_mic_hub_start_failure_and_idle_stop_and_kill_stops_steer_listener(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify:
    1. _start_steer_listener_if_enabled returns False and leaves HUD inactive if MicHub.start() fails.
    2. _stop_steer_listener stops a lazily-created MicHub when no subscribers remain.
    3. _on_kill_qt stops SteerListener immediately.
    4. _parse_ignored_wake_hotkeys forwards custom wake_hotkeys to TakeoverMonitor."""
    import ima.main as main_mod
    from ima.audio.mic_hub import MicHub

    class _FakeLocalSTT:
        def available(self) -> bool:
            return True

    # Case 1: MicHub.start() failure -> returns False, HUD does NOT show false-active steer mic
    class _FailingMicHub(MicHub):
        def start(self) -> bool:
            self.last_error = "No mic device"
            return False

    monkeypatch.setattr(main_mod, "MicHub", _FailingMicHub)
    client1 = _ScriptedSteerClient([[{"type": "done"}]])
    ctrl1, _, _, _, _, _ = _make_controller(
        qtbot,
        tmp_path / "fail_mic",
        client1,
        local_stt=_FakeLocalSTT(),
        settings_overrides={"wake_hotkeys": ["Ctrl+Space"]},
    )
    try:
        assert ctrl1._start_steer_listener_if_enabled() is False
        assert ctrl1.hud.steer_listening_active is False
        # Custom wake hotkey parsed cleanly for TakeoverMonitor
        parsed = ctrl1._parse_ignored_wake_hotkeys()
        assert parsed == {(0x0002, 0x20)}  # MOD_CONTROL, VK_SPACE
    finally:
        await ctrl1.aclose()

    # Case 2: Lazily-created MicHub stops when SteerListener stops and no subscribers remain; F12 stops listener
    stop_calls = {"n": 0}

    class _OkMicHub(MicHub):
        def start(self) -> bool:
            self._running = True
            return True

        def stop(self) -> None:
            stop_calls["n"] += 1
            self._running = False

    monkeypatch.setattr(main_mod, "MicHub", _OkMicHub)
    client2 = _ScriptedSteerClient([[{"type": "done"}]])
    ctrl2, _, _, _, _, _ = _make_controller(
        qtbot,
        tmp_path / "ok_mic",
        client2,
        local_stt=_FakeLocalSTT(),
    )
    try:
        assert ctrl2._start_steer_listener_if_enabled() is True
        assert ctrl2._mic_hub is not None and ctrl2._mic_hub.is_running is True
        assert ctrl2.hud.steer_listening_active is True

        ctrl2._on_kill_qt()
        assert ctrl2._steer_listener is None
        assert ctrl2.hud.steer_listening_active is False
        assert ctrl2._mic_hub.is_running is False
        assert stop_calls["n"] >= 1
    finally:
        await ctrl2.aclose()


async def test_continuous_listening_auto_activates_on_wake_and_stops_when_done(
    qtbot, tmp_path: Path
) -> None:
    """Waking via wake_word/hotkey/orb with continuous_listening=True (default) keeps IMA
    listening automatically after each completed task until the user says 'I'm done'."""
    from ima.config import ImaSettings, load_settings, save_settings

    # Verify config default & persistence round-trip
    cfg_path = tmp_path / "settings.json"
    default_s = ImaSettings()
    assert default_s.continuous_listening is True
    save_settings(ImaSettings(continuous_listening=False), cfg_path)
    assert load_settings(cfg_path).continuous_listening is False

    # Case 1: continuous_listening=True auto-enables _live_mic_active on wake_word & hotkey
    client = _ScriptedSteerClient([
        [{"type": "delta", "content": "Opened inbox."}, {"type": "done"}],
    ])
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path / "cont_on", client)
    try:
        scheduled_sources: list[str] = []

        async def _fake_voice_turn(*, source: str = "wake_word", wait_for_prev=None):
            scheduled_sources.append(source)
            return None

        ctrl.handle_voice_turn = _fake_voice_turn  # type: ignore[method-assign]
        assert ctrl._live_mic_active is False
        ctrl._on_wake_qt("wake_word")
        await asyncio.sleep(0.05)
        assert ctrl._live_mic_active is True
        assert ctrl.hud.live_mic_active is True
        assert scheduled_sources == ["wake_word"]

        # Saying "that's it" or "i'm done" disables continuous listening cleanly
        ctrl.set_live_mic(True, start_turn=False)
        cmd = ctrl.instant_matcher.match_control("that's it")
        assert cmd is not None and cmd.kind == "live_mic_off"
        await ctrl.submit_prompt("I'm done", capture_screen=False)
        assert ctrl._live_mic_active is False
        assert ctrl.hud.live_mic_active is False
    finally:
        await ctrl.aclose()

    # Case 2: continuous_listening=False preserves single-shot wake behavior
    client2 = _ScriptedSteerClient([[{"type": "done"}]])
    ctrl2, _, _, _, _, _ = _make_controller(
        qtbot,
        tmp_path / "cont_off",
        client2,
        settings_overrides={"continuous_listening": False},
    )
    try:
        async def _fake_voice_turn2(*, source: str = "wake_word", wait_for_prev=None):
            return None

        ctrl2.handle_voice_turn = _fake_voice_turn2  # type: ignore[method-assign]
        ctrl2._on_wake_qt("hotkey")
        await asyncio.sleep(0.05)
        assert ctrl2._live_mic_active is False
        assert ctrl2.hud.live_mic_active is False
    finally:
        await ctrl2.aclose()


async def test_live_steer_im_done_stops_active_task_and_continuous_listening(
    qtbot, tmp_path: Path
) -> None:
    """Saying 'I'm done' via live steering mid-task cleanly stops both the task and live mic."""
    stream_gate = asyncio.Event()
    client = _ScriptedSteerClient(
        [[{"type": "delta", "content": "Working…"}, {"type": "__wait_gate__"}]],
        wait_on_round={0: stream_gate},
    )
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path, client)
    try:
        ctrl.set_live_mic(True, start_turn=False)
        assert ctrl._live_mic_active is True

        task = asyncio.create_task(ctrl.submit_prompt("Sort my inbox", capture_screen=True))
        ctrl._active_turn_task = task
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)

        assert ctrl.steer_active_turn("I'm done") is True
        await asyncio.wait_for(task, timeout=2.0)

        assert ctrl._live_mic_active is False
        assert ctrl.hud.live_mic_active is False
    finally:
        await ctrl.aclose()


async def test_wait_tool_is_interrupted_immediately_by_live_steering(
    qtbot, tmp_path: Path
) -> None:
    """A long wait(5) tool call in Pass 2 must wake immediately (<0.5s) when live steering arrives."""
    scripts = [
        [
            {"type": "tool_call", "id": "tc_wait", "name": "wait", "arguments": {"seconds": 5}},
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Switched to the second email."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedSteerClient(scripts)
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path, client)
    try:
        t0 = time.monotonic()
        task = asyncio.create_task(ctrl.submit_prompt("Monitor the inbox status", capture_screen=True))
        ctrl._active_turn_task = task
        deadline = time.monotonic() + 2.0
        while ctrl._active_steering_mailbox is None and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.10)
        assert ctrl.steer_active_turn("hey wrong email, open the second one") is True
        reply = await asyncio.wait_for(task, timeout=2.5)
        elapsed = time.monotonic() - t0
        assert reply is not None
        assert elapsed < 2.0, f"wait(5) blocked live steering for {elapsed:.2f}s"
        assert len(client.calls) >= 2
        assert any(
            "LIVE USER STEERING" in str(m.get("content", ""))
            for m in client.calls[-1]
        )
    finally:
        await ctrl.aclose()


async def test_voice_hold_pauses_takeover_and_switches_orb_to_listening(
    qtbot, tmp_path: Path
) -> None:
    """When voice hold fires mid-task, TakeoverMonitor disarms temporarily (so pointing the mouse
    while speaking doesn't kill the run) and the Orb switches to LISTENING, then restores on release."""
    from ima.models import ImaState

    class _FakeMonitor:
        def __init__(self) -> None:
            self.armed_history: list[bool] = []
            self.running = True

        def set_armed(self, armed: bool) -> None:
            self.armed_history.append(bool(armed))

        def stop(self) -> None:
            self.running = False

    mon = _FakeMonitor()
    stream_gate = asyncio.Event()
    client = _ScriptedSteerClient(
        [[{"type": "delta", "content": "Working…"}, {"type": "__wait_gate__"}], [{"type": "done"}]],
        wait_on_round={0: stream_gate},
    )
    ctrl, _, _, _, _, _ = _make_controller(qtbot, tmp_path, client)
    ctrl._takeover_monitor = mon
    ctrl._takeover_monitor_injected = True
    try:
        task = asyncio.create_task(ctrl.submit_prompt("Check Gmail", capture_screen=True))
        ctrl._active_turn_task = task
        await asyncio.wait_for(stream_gate.wait(), timeout=2.0)
        ctrl._active_turn_state.takeover_armed = True

        ctrl.on_steer_voice_hold()
        qtbot.waitUntil(lambda: ctrl.orb.state == ImaState.LISTENING, timeout=1000)
        assert mon.armed_history[-1] is False

        ctrl.on_steer_voice_release()
        qtbot.waitUntil(lambda: ctrl.orb.state == ImaState.THINKING, timeout=1000)
        assert mon.armed_history[-1] is True

        ctrl.steer_active_turn("stop")
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        await ctrl.aclose()


def test_steer_listener_smart_endpoint_extends_incomplete_clause_and_tolerates_loud_onset() -> None:
    """Trailing incomplete clause ('Yeah, and then I want you to') must not cut off at 850ms,
    and a loud opening syllable must not drop normal-volume speech right after it."""
    import numpy as np
    from ima.audio.mic_hub import MicHub
    from ima.audio.steer_listener import SteerListener

    sr = 16000
    frame_samples = 512  # 32 ms
    hub = MicHub(sample_rate=sr, blocksize=frame_samples)

    def _tone(amp: int, n_frames: int) -> list[bytes]:
        t = np.arange(frame_samples, dtype=np.float32) / sr
        wave = (np.sin(2 * np.pi * 300.0 * t) * amp).astype("<i2").tobytes()
        return [wave] * n_frames

    class _PartialSTT:
        def __init__(self) -> None:
            self.finished = False

        def transcribe_pcm16(self, samples, sample_rate=16000) -> str:
            if not self.finished:
                return "Yeah, and then I want you to"
            return "Yeah, and then I want you to open Gmail"

    stt = _PartialSTT()
    holds: list[bool] = []
    steers: list[str] = []
    listener = SteerListener(
        hub,
        stt,
        on_voice_hold=lambda: holds.append(True),
        on_voice_release=lambda: holds.append(False),
        on_partial=lambda _t: None,
        on_steer_text=steers.append,
        min_speech_ms=160,
        silence_ms=850,
        loopback_guard=False,
        async_transcribe=False,
    )
    listener.start()
    try:
        # Quiet room baseline (320ms)
        for f in _tone(40, 10):
            hub.feed_pcm16(f)
        # Loud opening ("HEY!", amp 12000 -> RMS ~0.26) for 224ms -> confirms hold
        for f in _tone(12000, 7):
            hub.feed_pcm16(f)
        assert holds == [True]
        # Normal-volume continuation (amp 1000 -> RMS ~0.022) for 480ms -> triggers partial "Yeah, and then I want you to"
        for f in _tone(1000, 15):
            hub.feed_pcm16(f)
        assert not steers, "Loud opening must not cause normal speech to be treated as silence"
        # 1.0s thinking pause (31 frames = 992ms > 850ms base, < 1650ms unfinished extension!)
        for f in _tone(40, 31):
            hub.feed_pcm16(f)
        assert not steers, "Incomplete clause 'want you to' should wait past 850ms instead of cutting off"
        # Finish sentence + trailing silence (1.75s)
        stt.finished = True
        for f in _tone(1500, 8):
            hub.feed_pcm16(f)
        for f in _tone(40, 56):
            hub.feed_pcm16(f)
        assert steers == ["Yeah, and then I want you to open Gmail"]
    finally:
        listener.stop()


