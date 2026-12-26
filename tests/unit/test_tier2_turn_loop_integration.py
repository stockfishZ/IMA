"""Wave 2 integration tests: split turn_loop_mixin + tool_dispatch + post_action_verify + main.py wiring."""

from __future__ import annotations

import asyncio
import copy
import json
import math
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings, save_settings
from ima.controller.post_action_verify import (
    DistressLadder,
    supplement_ocr_if_sparse,
)
from ima.controller.tool_dispatch import (
    can_micro_batch_next,
    salvage_leaked_tool_calls,
    strip_leaked_tool_markup,
)
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionResult,
    ActionType,
    AssistantMode,
    CaptureResult,
    ImaState,
    PermissionTier,
    PolicyDecision,
    WindowInfo,
)
from ima.vision.capture import ScreenCapturer
from ima.vision.change_gate import ChangeGate, ChangeGateResult
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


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


class _RecordingClient:
    """Capable fake client capturing kwargs (model, thinking_level, tools, messages) and prewarm calls."""

    def __init__(self, scripts: list[list[dict[str, Any]]], *, hang_round: int | None = None) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self._hang_round = hang_round
        self.model = "fast-model"
        self.calls: list[dict[str, Any]] = []
        self.prewarm_calls = 0
        self.aborted = False

    async def prewarm(self, *, force: bool = False) -> None:
        self.prewarm_calls += 1

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ):
        call_idx = self._idx
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "thinking_level": thinking_level,
                "tool_choice": tool_choice,
            }
        )
        self._idx += 1
        if self._hang_round is not None and call_idx == self._hang_round:
            await asyncio.sleep(5.0)
        events = self._scripts[min(call_idx, len(self._scripts) - 1)]
        for ev in events:
            yield ev

    def abort(self) -> None:
        self.aborted = True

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
    change_gate: ChangeGate | None = None,
    grab_fn: Any = None,
):
    win_box = {
        "window": WindowInfo(hwnd=3001, process_name="chrome.exe", title="Workspace", rect=(0, 0, 800, 600))
    }
    img_box = {"image": Image.new("RGB", (800, 600), color=(30, 50, 70))}
    ui_box: dict[str, UIElementTable | None] = {"table": None}
    capture_count = {"n": 0}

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
            capture_count["n"] += 1
            cap = super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)
            if extract_ui and ui_box["table"] is not None:
                cap = cap.model_copy(update={"ui_elements": ui_box["table"]})
            return cap

    capturer = _DynCapturer(
        settings,
        privacy,
        window_provider=lambda: win_box["window"],
        grab_fn=grab_fn or (lambda _r: img_box["image"].copy()),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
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
        change_gate=change_gate,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, win_box, img_box, ui_box, capture_count


def _all_text(msg: dict[str, Any]) -> str:
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return ""


# ----------------- 1. Voice partial reuse, PCM16 STT & wake prewarm ---


async def test_voice_turn_reuses_partial_transcript_and_pcm16_fast_path(qtbot, tmp_path: Path) -> None:
    class _PartialRecorder(AudioRecorder):
        def __init__(self, match_partial: bool) -> None:
            super().__init__(sample_rate=16000)
            self._match = match_partial
            self._wav = pcm16_to_wav(b"\x01\x02" * 400, 16000)
            self.last_partial_text = "summarize my open code"
            self.last_pcm16 = np.zeros(400, dtype=np.int16)

        def last_partial_matches_voiced(self) -> bool:
            return self._match

        def record_until_silence(self, max_seconds=12.0, cancel_event=None, **kwargs) -> bytes:
            return self._wav

    class _SpyLocalSTT:
        def __init__(self) -> None:
            self.pcm_calls = 0
            self.wav_calls = 0

        def available(self) -> bool:
            return True

        def transcribe_pcm16(self, pcm16, sample_rate=16000) -> str:
            self.pcm_calls += 1
            return "transcribed from pcm"

        def transcribe_wav_bytes(self, wav_bytes: bytes) -> str:
            self.wav_calls += 1
            return "transcribed from wav"

    # Case A: matching partial reused directly -> 0 STT calls!
    stt_a = _SpyLocalSTT()
    client_a = _RecordingClient([[{"type": "delta", "content": "Opening."}, {"type": "done"}]])
    ctrl_a, *_ = _make_controller(
        qtbot, tmp_path / "reuse", client_a, recorder=_PartialRecorder(True), local_stt=stt_a
    )
    try:
        ctrl_a._maybe_prewarm_client()  # noqa: SLF001
        await asyncio.sleep(0.01)
        reply_a = await ctrl_a.handle_voice_turn(source="wake_word")
        assert reply_a is not None and reply_a.text == "Opening."
        assert stt_a.pcm_calls == 0 and stt_a.wav_calls == 0
        assert client_a.prewarm_calls >= 1
    finally:
        await ctrl_a.aclose()

    # Case B: partial mismatch -> uses transcribe_pcm16 directly (0 WAV calls!)
    stt_b = _SpyLocalSTT()
    client_b = _RecordingClient([[{"type": "delta", "content": "Got PCM."}, {"type": "done"}]])
    ctrl_b, *_ = _make_controller(
        qtbot, tmp_path / "pcm", client_b, recorder=_PartialRecorder(False), local_stt=stt_b
    )
    try:
        reply_b = await ctrl_b.handle_voice_turn(source="wake_word")
        assert reply_b is not None and reply_b.text == "Got PCM."
        assert stt_b.pcm_calls == 1 and stt_b.wav_calls == 0
    finally:
        await ctrl_b.aclose()


# ------- 2. Inline power tools, search_memory & safe micro-batching ---


async def test_work_mode_inline_power_tools_and_search_memory(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_file = tmp_path / "notes.txt"
    client = _RecordingClient(
        [
            [
                {"type": "tool_call", "id": "m1", "name": "search_memory", "arguments": {"query": "LM2596"}},
                {"type": "tool_call", "id": "w1", "name": "write_file", "arguments": {"path": str(target_file), "content": "hello world"}},
                {"type": "tool_call", "id": "c1", "name": "copy_to_clipboard", "arguments": {"payload": "copied-token"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "All three power tools ran inline."}, {"type": "done"}],
        ]
    )
    ctrl, *_ = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    ctrl.store.add_message(ctrl.session_id, "assistant", "Earlier we inspected LM2596 buck converter.")
    monkeypatch.setattr(
        ctrl,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(ok=True, decision="executed", output=f"Ran {prop.action_type.value}"),
    )
    try:
        cap = ctrl.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await ctrl.submit_prompt("Search memory, write file, and copy", capture=cap)
        assert reply is not None and reply.text == "All three power tools ran inline."
        assert reply.proposal is None  # Executed inline, NOT deferred!
        assert len(client.calls) == 2
        assert client.calls[0]["thinking_level"] == "off"
        r1_tools = [m["content"] for m in client.calls[1]["messages"] if m.get("role") == "tool"]
        assert any("LM2596" in t for t in r1_tools)
        assert any("Ran write_file" in t for t in r1_tools)
        assert any("Ran copy_to_clipboard" in t for t in r1_tools)
    finally:
        await ctrl.aclose()


async def test_safe_micro_batching_skips_mid_captures_but_breaks_on_new_target(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify pure predicate first
    allow_dec = PolicyDecision(allowed=True, tier=PermissionTier.LOW_IMPACT, requires_approval=False, reason="ok")
    gate_dec = PolicyDecision(allowed=True, tier=PermissionTier.STATE_CHANGING, requires_approval=True, reason="ask")
    type_prop = ActionProposal(id="p1", action_type=ActionType.TYPE_TEXT, tier=PermissionTier.LOW_IMPACT, payload='{"text":"hi"}', label="Type")
    click_prop = ActionProposal(id="p2", action_type=ActionType.CLICK, tier=PermissionTier.LOW_IMPACT, payload='{"x":10,"y":10}', label="Click")

    assert can_micro_batch_next(ActionType.CLICK, {"label": "Search box"}, {"arguments": {"text": "hi"}}, type_prop, allow_dec, prev_ok=True, prev_window_changed=False) is True
    assert can_micro_batch_next(ActionType.CLICK, {"label": "Search box"}, {"arguments": {"text": "hi", "element_id": "#2"}}, type_prop, allow_dec, prev_ok=True, prev_window_changed=False) is False
    assert can_micro_batch_next(ActionType.CLICK, {"label": "Search box"}, {"arguments": {"text": "hi"}}, type_prop, gate_dec, prev_ok=True, prev_window_changed=False) is False
    assert can_micro_batch_next(ActionType.CLICK, {"label": "Options menu"}, {"arguments": {"text": "hi"}}, type_prop, allow_dec, prev_ok=True, prev_window_changed=False) is False
    assert can_micro_batch_next(ActionType.CLICK, {"label": "A"}, {"arguments": {"label": "B"}}, click_prop, allow_dec, prev_ok=True, prev_window_changed=False) is False

    # End-to-end: click -> type_text -> press_key("Enter") does ONLY 1 tail capture!
    client = _RecordingClient(
        [
            [
                {"type": "tool_call", "id": "b1", "name": "click", "arguments": {"point_2d": [500, 500], "label": "Search input"}},
                {"type": "tool_call", "id": "b2", "name": "type_text", "arguments": {"text": "ima"}},
                {"type": "tool_call", "id": "b3", "name": "press_key", "arguments": {"keys": "Enter"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Searched."}, {"type": "done"}],
        ]
    )
    ctrl, _wb, _ib, _ub, cap_count = _make_controller(
        qtbot, tmp_path, client, settings_overrides={"assistant_mode": "work", "agent_max_steps": 4}
    )
    monkeypatch.setattr(
        ctrl,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(ok=True, decision="executed", output=f"Did {prop.action_type.value}"),
    )
    try:
        cap0 = ctrl.capturer.capture_foreground(save=False, extract_ui=True)
        cap_count["n"] = 0
        reply = await ctrl.submit_prompt("Fill the query box with ima", capture=cap0)
        assert reply is not None and reply.text == "Searched."
        # 3 chained GUI actions produced ONLY 1 tail capture (not 3)!
        assert cap_count["n"] == 1
    finally:
        await ctrl.aclose()


# --- 3. Heartbeat immunity, local 200px ROI, OBSERVATION & 3-rung ladder ---


async def test_heartbeat_never_poisons_no_change_and_local_roi_detects_small_edit(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: ChangeGate returning heartbeat_due=True, pixel_changed=False MUST trigger no_change distress!
    class _HeartbeatOnlyGate(ChangeGate):
        def check(self, image_or_bytes: Any) -> ChangeGateResult:
            self.last_pixel_changed = False
            self.last_heartbeat_due = True
            return ChangeGateResult(True, 0.0, pixel_changed=False, heartbeat_due=True)

    client_hb = _RecordingClient(
        [
            [{"type": "tool_call", "id": "h1", "name": "click", "arguments": {"point_2d": [500, 500], "label": "Stuck"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "h2", "name": "click", "arguments": {"point_2d": [500, 500], "label": "Stuck"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "h3", "name": "click", "arguments": {"point_2d": [500, 500], "label": "Stuck"}}, {"type": "done"}],
            [{"type": "delta", "content": "Unreachable"}, {"type": "done"}],
        ]
    )
    ctrl_hb, *_ = _make_controller(
        qtbot,
        tmp_path / "hb",
        client_hb,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5, "escalation_model": "strong-model"},
        change_gate=_HeartbeatOnlyGate(),
    )
    monkeypatch.setattr(
        ctrl_hb,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(ok=True, decision="executed", output="Clicked Stuck."),
    )
    try:
        cap0 = ctrl_hb.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await ctrl_hb.submit_prompt("Click stuck", capture=cap0)
        assert reply is not None
        assert "Stopped — screen didn't change" in reply.text
        # Escalated off -> high -> max despite heartbeat_due=True!
        assert [c["thinking_level"] for c in client_hb.calls] == ["off", "high", "max"]
    finally:
        await ctrl_hb.aclose()

    # Part B: Small localized 20x20 patch change near clicked point registers local_changed=True & [OBSERVATION] <= 60 tokens
    client_roi = _RecordingClient(
        [
            [{"type": "tool_call", "id": "r1", "name": "click", "arguments": {"point_2d": [500, 500], "label": "Save"}}, {"type": "done"}],
            [{"type": "delta", "content": "Verified."}, {"type": "done"}],
        ]
    )
    ctrl_roi, _wb, img_box, _ub, _cc = _make_controller(
        qtbot, tmp_path / "roi", client_roi, settings_overrides={"assistant_mode": "work", "agent_max_steps": 4}
    )

    def _paint_local_patch(prop, *a, **kw):
        im = img_box["image"].copy()
        ImageDraw.Draw(im).rectangle((380, 280, 420, 320), fill=(255, 255, 255))
        img_box["image"] = im
        return ActionResult(ok=True, decision="executed", output='Clicked [Button] "Cancel" at (400, 300) [left x1] (expected "Save", actual "Cancel")')

    monkeypatch.setattr(ctrl_roi, "_exec_proposal_sync", _paint_local_patch)
    try:
        cap0 = ctrl_roi.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await ctrl_roi.submit_prompt("Click Save", capture=cap0)
        assert reply is not None
        r2_tail = _all_text(client_roi.calls[1]["messages"][-1])
        assert "[OBSERVATION]" in r2_tail
        assert 'ClickVerify: MISMATCH expected="Save" actual="Cancel"' in r2_tail
        obs_line = next(line for line in r2_tail.splitlines() if line.startswith("[OBSERVATION]"))
        assert math.ceil(len(obs_line) / 4) <= 60
        # Click mismatch triggered Rung-1 distress escalation ("high")
        assert client_roi.calls[1]["thinking_level"] == "high"
    finally:
        await ctrl_roi.aclose()


def test_distress_ladder_three_rungs_and_ocr_supplement(monkeypatch: pytest.MonkeyPatch) -> None:
    ladder = DistressLadder(max_escalations_per_subgoal=2)
    assert ladder.next_thinking_level == "off"
    assert ladder.record_distress("miss 1", has_escalation_model=True) == 1
    assert ladder.next_thinking_level == "high"
    assert "Rung 1" in (ladder.consume_reflection() or "")

    assert ladder.record_distress("miss 2", has_escalation_model=True) == 2
    assert ladder.next_thinking_level == "max"
    assert ladder.force_visual_next is True

    assert ladder.record_distress("miss 3", has_escalation_model=True) == 3
    assert ladder.consume_escalation_model() is True

    ladder.record_progress(new_subgoal=True)
    assert ladder.next_thinking_level == "off"
    assert ladder.subgoal_escalations == 0

    # Sparse UIA merges OCR spans cleanly
    monkeypatch.setattr(
        "ima.controller.post_action_verify.ocr_image_spans",
        lambda _b: [{"text": "Play", "left": 10, "top": 10, "right": 80, "bottom": 40}],
    )
    cap = CaptureResult(
        window=WindowInfo(hwnd=1, process_name="game.exe", title="Canvas", rect=(0, 0, 200, 200)),
        image_bytes=b"fake-img",
        mime_type="image/png",
        width=200,
        height=200,
        window_rect=(0, 0, 200, 200),
        ui_elements=UIElementTable(),
    )
    added = supplement_ocr_if_sparse(cap, sparse_threshold=8)
    assert added == 1
    assert cap.ui_elements is not None and len(cap.ui_elements) == 1


# -- 4. Stream watchdog, DSML salvage, validation error, live thoughts & main.py --


async def test_watchdog_releases_lock_dsml_salvage_validation_and_live_thoughts(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stream watchdog releases ActingLock and never marks OFFLINE
    hang_client = _RecordingClient([[{"type": "delta", "content": "late"}, {"type": "done"}]], hang_round=0)
    ctrl_h, *_ = _make_controller(qtbot, tmp_path / "hang", hang_client, settings_overrides={"assistant_mode": "work"})
    ctrl_h.orb.set_gpu_connected(True)
    ctrl_h._stream_idle_timeout_s = 0.05  # type: ignore[attr-defined]
    ctrl_h._stream_total_timeout_s = 0.10  # type: ignore[attr-defined]
    try:
        cap = ctrl_h.capturer.capture_foreground(save=False, extract_ui=False)
        res = await ctrl_h.submit_prompt("Do thing", capture=cap)
        assert res is None
        assert hang_client.aborted is True
        assert ctrl_h._acting_lock.is_held is False  # noqa: SLF001
        assert ctrl_h.orb.state != ImaState.OFFLINE
    finally:
        await ctrl_h.aclose()

    # DSML salvage + Live Work Thoughts + Validation Error feedback
    assert len(salvage_leaked_tool_calls('<tool_call>{"name":"wait","arguments":{"seconds":0.1}}</tool_call>')) == 1
    assert strip_leaked_tool_markup("Hello <tool_call>{}</tool_call> world") == "Hello  world"

    thoughts_seen: list[str] = []
    client_live = _RecordingClient(
        [
            [
                {"type": "delta", "content": "Checking files in workspace"},
                {"type": "tool_call", "id": "bad1", "name": "nonexistent_tool", "arguments": {}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Done safely."}, {"type": "done"}],
        ]
    )
    ctrl_l, *_ = _make_controller(
        qtbot, tmp_path / "live", client_live, settings_overrides={"assistant_mode": "work", "work_live_thoughts": True}
    )
    orig_thought = ctrl_l.hud.set_work_thought
    ctrl_l.hud.set_work_thought = lambda t, action_label="", **kw: (thoughts_seen.append(t), orig_thought(t, action_label, **kw))[-1]  # type: ignore[method-assign]
    try:
        cap = ctrl_l.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await ctrl_l.submit_prompt("Inspect workspace", capture=cap)
        assert reply is not None and reply.text == "Done safely."
        assert reply.spoken_text == ""
        assert any("Checking files in workspace" in t for t in thoughts_seen)
        r1_tools = [m["content"] for m in client_live.calls[1]["messages"] if m.get("role") == "tool"]
        assert any("Tool error (nonexistent_tool)" in t for t in r1_tools)
    finally:
        await ctrl_l.aclose()


def test_main_wiring_kill_release_inputs_work_prewarm_and_permanent_wda(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = {"n": 0}
    prewarmed_shell = {"n": 0}
    wda_calls: list[tuple[int, bool]] = []

    class _SpyDriver:
        def release_all_inputs(self) -> None:
            released["n"] += 1

    monkeypatch.setattr("ima.main.input_win32.Win32InputDriver", _SpyDriver)
    monkeypatch.setattr("ima.main.exclude_window_from_capture", lambda hwnd, excluded=True: wda_calls.append((hwnd, excluded)) or True)

    client = _RecordingClient([])
    ctrl, *_ = _make_controller(qtbot, tmp_path, client, settings_overrides={"assistant_mode": "buddy"})
    ctrl._has_real_pointer = True  # noqa: SLF001
    monkeypatch.setattr(ctrl.executor, "prewarm_shell_async", lambda: prewarmed_shell.__setitem__("n", prewarmed_shell["n"] + 1))
    try:
        ctrl.set_assistant_mode(AssistantMode.WORK, persist=False, show_feedback=False)
        assert prewarmed_shell["n"] == 1

        ctrl._on_kill_qt()  # noqa: SLF001
        # Wait briefly for daemon release thread
        import time

        deadline = time.monotonic() + 1.0
        while released["n"] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert released["n"] == 1

        ctrl.orb.show()
        ctrl._ensure_non_guide_capture_excluded()  # noqa: SLF001
        orb_hwnd = int(ctrl.orb.winId())
        assert (orb_hwnd, True) in wda_calls
        assert (orb_hwnd, False) not in wda_calls
    finally:
        ctrl.stop()
