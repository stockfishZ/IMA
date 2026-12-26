"""Tier 3 Wave 2 integration tests: DSML/multi-model salvage, mid-stream Tier-0 speculation,
instant non-visual capture skip, Direct UIA button binding, zero-clip wake pre-roll, and opt-in CDP wiring.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import threading
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

import ima.actions.executor as executor_mod
import ima.controller.turn_loop_mixin as tlm_mod
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings, save_settings
from ima.controller.prompt_helpers import _build_action_proposal
from ima.controller.tool_dispatch import (
    is_speculative_tier0_eligible,
    salvage_leaked_tool_calls,
    strip_leaked_tool_markup,
)
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import ActionResult, ActionType, CaptureResult, PermissionTier, WindowInfo
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


class _FakeTTSBackend:
    name = "fake-tts"

    def speak(self, text: str, stop_event: threading.Event) -> None:
        pass

    def stop(self) -> None:
        pass


class _NoopHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class _RecordingPointer:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def move_to(self, x: int, y: int) -> None:
        self.events.append(("move_to", x, y))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y, button, clicks))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event=None) -> None:
        self.events.append(("drag", x1, y1, x2, y2, button))

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self.events.append(("scroll", x, y, dx, dy))

    def type_text(self, text: str, *, abort_event=None, expected_hwnd: int | None = None) -> None:
        self.events.append(("type_text", text, expected_hwnd))

    def press_key(self, keys: str | list[str]) -> None:
        self.events.append(("press_key", keys))


class _FakeUia:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def press(self, hwnd: int | None, *, element_name: str = "", element_role: str = "", rect=None) -> str:
        self.calls.append(("press", hwnd, element_name, element_role, rect))
        return "uia_invoked"

    def set_value(
        self, hwnd: int | None, value: str, *, element_name: str = "", element_role: str = "", rect=None
    ) -> str:
        self.calls.append(("set_value", hwnd, value, element_name, element_role, rect))
        return "uia_invoked"


class _ScriptedClient:
    def __init__(self, scripts: list[list[dict[str, Any]]]) -> None:
        self._scripts = scripts
        self.calls: list[dict[str, Any]] = []
        self._idx = 0
        self.aborted = False

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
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
                "thinking_level": thinking_level,
            }
        )
        self._idx += 1
        events = self._scripts[min(call_idx, len(self._scripts) - 1)]
        for ev in events:
            yield ev

    def abort(self) -> None:
        self.aborted = True

    async def aclose(self) -> None:
        pass


def _make_controller(
    qtbot: Any,
    tmp_path: Path,
    client: Any,
    *,
    settings_overrides: dict[str, Any] | None = None,
    win: WindowInfo | None = None,
    ui_table: UIElementTable | None = None,
    recorder: AudioRecorder | None = None,
    local_stt: Any = None,
    wake_word: WakeWordListener | None = None,
) -> tuple[ImaController, _RecordingPointer, _FakeUia]:
    data_dir = tmp_path / "data"
    base_cfg: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "shots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "wake_word_enabled": False,
        "tts_enabled": False,
        "agent_settle_ms": 0,
        "guide_refine_enabled": False,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
        "security_tier": "turbo",
        "safety_wait_timeout_s": 1.0,
    }
    base_cfg.update(settings_overrides or {})
    settings = ImaSettings(**base_cfg)
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    target_win = win or WindowInfo(hwnd=3100, process_name="chrome.exe", title="Workspace - Google Chrome", rect=(0, 0, 1280, 720))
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
    ptr = _RecordingPointer()
    uia = _FakeUia()

    class _TestCapturer(ScreenCapturer):
        def get_foreground_window(self) -> WindowInfo:
            return target_win

        def capture_foreground(self, save: bool = True, extract_ui: bool = True, max_edge: int | None = None) -> CaptureResult:
            cap = super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)
            if extract_ui and ui_table is not None:
                cap.ui_elements = ui_table
            return cap

    capturer = _TestCapturer(
        settings,
        privacy,
        window_provider=lambda: target_win,
        grab_fn=lambda _rect: Image.new("RGB", (1280, 720), color=(40, 60, 80)),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: target_win,
        pointer_backend=ptr,
        uia_backend=uia,
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: target_win.hwnd,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        window_pid_fn=lambda _h: 100,
        window_owner_fn=lambda _h: 0,
        list_windows_fn=lambda max_windows=32: [target_win],
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    ctrl = ImaController(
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
        wake_word=wake_word or WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
    )
    qtbot.addWidget(ctrl.orb)
    qtbot.addWidget(ctrl.hud)
    qtbot.addWidget(ctrl.safety_sheet)
    qtbot.addWidget(ctrl.history_drawer)
    qtbot.addWidget(ctrl.tray.settings_dialog)
    qtbot.addWidget(ctrl.guide_overlay)
    qtbot.addWidget(ctrl.aura_overlay)
    ctrl._safety_wait_timeout_s = 1.0
    return ctrl, ptr, uia


# -------------------------------------------- 1. Multi-model leaked tool salvage ---


def test_salvage_leaked_tool_calls_parses_deepseek_qwen_and_anthropic_xml() -> None:
    # DeepSeek fullwidth DSML with bool/number/array coercion + string="true" preservation
    dsml_full = (
        "Let me open a tab.\n"
        '<｜DSML｜function_calls>'
        '<｜DSML｜invoke name="press_key">'
        '<｜DSML｜parameter name="keys" string="true">Ctrl+T</｜DSML｜parameter>'
        "</｜DSML｜invoke>"
        '<｜DSML｜invoke name="click">'
        '<｜DSML｜parameter name="point_2d" string="false">[500, 320]</｜DSML｜parameter>'
        '<｜DSML｜parameter name="prefer_uia" string="false">true</｜DSML｜parameter>'
        '<｜DSML｜parameter name="label" string="true">123</｜DSML｜parameter>'
        "</｜DSML｜invoke>"
        "</｜DSML｜function_calls>"
    )
    calls_ds = salvage_leaked_tool_calls(dsml_full)
    assert len(calls_ds) == 2
    assert calls_ds[0]["name"] == "press_key"
    assert calls_ds[0]["arguments"] == {"keys": "Ctrl+T"}
    assert calls_ds[1]["name"] == "click"
    assert calls_ds[1]["arguments"] == {"point_2d": [500, 320], "prefer_uia": True, "label": "123"}
    assert strip_leaked_tool_markup(dsml_full) == "Let me open a tab."

    # ASCII |DSML| variant
    dsml_ascii = (
        '<|DSML|function_calls><|DSML|invoke name="scroll">'
        '<|DSML|parameter name="point_2d">[400, 400]</|DSML|parameter>'
        '<|DSML|parameter name="dy">-3</|DSML|parameter>'
        "</|DSML|invoke></|DSML|function_calls>"
    )
    calls_ascii = salvage_leaked_tool_calls(dsml_ascii)
    assert len(calls_ascii) == 1
    assert calls_ascii[0]["name"] == "scroll"
    assert calls_ascii[0]["arguments"] == {"point_2d": [400, 400], "dy": -3}

    # Qwen / Hermes with broken Windows backslash (\r, \n, \t, \b, \f) + trailing comma auto-repaired!
    qwen_bad_json = r'<tool_call>{"name": "read_file", "arguments": {"path": "C:\Users\new\test\report.txt",}}</tool_call>'
    calls_qwen = salvage_leaked_tool_calls(qwen_bad_json)
    assert len(calls_qwen) == 1
    assert calls_qwen[0]["name"] == "read_file"
    assert calls_qwen[0]["arguments"] == {"path": r"C:\Users\new\test\report.txt"}

    # Anthropic / generic XML
    xml_leak = '<invoke name="window_control"><parameter name="op">snap_left</parameter></invoke>'
    calls_xml = salvage_leaked_tool_calls(xml_leak)
    assert len(calls_xml) == 1
    assert calls_xml[0]["name"] == "window_control"
    assert calls_xml[0]["arguments"] == {"op": "snap_left"}


async def test_turn_loop_salvages_deepseek_dsml_and_executes_directly_through_policy(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tlm_mod, "is_cdp_available", lambda: False)
    note_file = tmp_path / "readme.txt"
    note_file.write_text("TIER3_SALVAGE_OK", encoding="utf-8")

    dsml_turn = (
        "<｜DSML｜function_calls>"
        '<｜DSML｜invoke name="read_file">'
        f'<｜DSML｜parameter name="path" string="true">{note_file}</｜DSML｜parameter>'
        "</｜DSML｜invoke>"
        "</｜DSML｜function_calls>"
    )
    client = _ScriptedClient(
        [
            [{"type": "delta", "content": dsml_turn}, {"type": "done"}],
            [{"type": "delta", "content": "Read TIER3_SALVAGE_OK cleanly."}, {"type": "done"}],
        ]
    )
    ctrl, _ptr, _uia = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    try:
        cap = ctrl.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await ctrl.submit_prompt("Inspect and summarize readme.txt", capture=cap)
        assert reply is not None
        assert reply.text == "Read TIER3_SALVAGE_OK cleanly."
        # Executed directly without wasting a retry round!
        assert len(client.calls) == 2
        tool_msgs = [m["content"] for m in client.calls[1]["messages"] if m.get("role") == "tool"]
        assert any("TIER3_SALVAGE_OK" in msg for msg in tool_msgs)
        # Raw DSML markup was stripped from assistant history & SQLite
        all_msgs = "\n".join(str(m.get("content") or "") for m in client.calls[1]["messages"])
        assert "DSML" not in all_msgs
    finally:
        await ctrl.aclose()


# -------------------------------------------- 2. Mid-stream Tier-0 speculation ---


async def test_mid_stream_speculative_tier0_starts_early_and_never_speculates_mutations(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tlm_mod, "is_cdp_available", lambda: False)
    assert is_speculative_tier0_eligible({"name": "read_file", "arguments": {"path": "a"}}) is True
    assert is_speculative_tier0_eligible({"name": "browser_read_dom", "arguments": {}}) is True
    assert is_speculative_tier0_eligible({"name": "browser_tabs", "arguments": {"action": "list"}}) is True
    assert is_speculative_tier0_eligible({"name": "browser_tabs", "arguments": {"action": "close"}}) is False
    assert is_speculative_tier0_eligible({"name": "click", "arguments": {"point_2d": [1, 1]}}) is False
    assert is_speculative_tier0_eligible({"name": "press_key", "arguments": {"keys": "Ctrl+T"}}) is False
    assert is_speculative_tier0_eligible({"name": "window_control", "arguments": {"op": "close"}}) is False
    assert is_speculative_tier0_eligible({"name": "browser_act", "arguments": {"action": "click", "selector_or_id": "d1"}}) is False

    target_file = tmp_path / "spec.txt"
    target_file.write_text("SPECULATIVE_CONTENT", encoding="utf-8")

    stream_gate = asyncio.Event()
    read_started = asyncio.Event()
    exec_counts: list[str] = []

    class _SpeculativeStreamClient:
        def __init__(self) -> None:
            self.round = 0
            self.calls: list[dict[str, Any]] = []

        async def stream_chat(self, messages: list[dict[str, Any]], **kwargs: Any):
            self.calls.append({"messages": copy.deepcopy(messages)})
            r = self.round
            self.round += 1
            if r == 0:
                # Emit ready events mid-stream for a Tier-0 read AND a mutation
                yield {
                    "type": "tool_call_ready",
                    "tool_call": {"id": "tc_read", "name": "read_file", "arguments": {"path": str(target_file)}},
                }
                yield {
                    "type": "tool_call_ready",
                    "tool_call": {"id": "tc_key", "name": "press_key", "arguments": {"keys": "Ctrl+T"}},
                }
                # Wait until speculative read_file actually starts while SSE is still open!
                await asyncio.wait_for(read_started.wait(), timeout=2.0)
                assert "press_key" not in exec_counts
                await stream_gate.wait()
                yield {"type": "tool_call", "id": "tc_read", "name": "read_file", "arguments": {"path": str(target_file)}}
                yield {"type": "done", "finish_reason": "tool_calls", "usage": None}
            else:
                yield {"type": "delta", "content": "Got SPECULATIVE_CONTENT."}
                yield {"type": "done", "finish_reason": "stop", "usage": None}

        def abort(self) -> None:
            pass

        async def aclose(self) -> None:
            pass

    client = _SpeculativeStreamClient()
    ctrl, _ptr, _uia = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    orig_exec = ctrl.executor.execute

    def spy_exec(proposal, approved, session_id="default", **kw):
        exec_counts.append(proposal.action_type.value)
        if proposal.action_type == ActionType.READ_FILE:
            read_started.set()
            stream_gate.set()
        return orig_exec(proposal, approved, session_id, **kw)

    monkeypatch.setattr(ctrl.executor, "execute", spy_exec)
    try:
        cap = ctrl.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await ctrl.submit_prompt("Check the status in spec.txt", capture=cap)
        assert reply is not None and reply.text == "Got SPECULATIVE_CONTENT."
        # Executed ONCE (reused pre-started speculative task, zero duplicate execution!)
        assert exec_counts == ["read_file"]
        tool_msgs = [m["content"] for m in client.calls[1]["messages"] if m.get("role") == "tool"]
        assert any("SPECULATIVE_CONTENT" in m for m in tool_msgs)
    finally:
        await ctrl.aclose()


# ----------------------------- 3. Wake pre-roll, non-visual instant skip & Direct UIA binding ---


async def test_voice_turn_passes_wake_preroll_and_skips_capture_on_non_visual_instant(
    qtbot: Any, tmp_path: Path
) -> None:
    recorded_kwargs: dict[str, Any] = {}
    wav = pcm16_to_wav(b"\x10\x00" * 400, 16000)

    class _PreRollRecorder(AudioRecorder):
        def __init__(self) -> None:
            super().__init__(sample_rate=16000)

        def record_until_silence(self, max_seconds=12.0, cancel_event=None, **kwargs):
            recorded_kwargs["ignore_leading_ms"] = self.ignore_leading_ms
            recorded_kwargs.update(kwargs)
            self.last_pcm16 = np.zeros(1600, dtype=np.int16)
            return wav

    class _InstantLocalSTT:
        def available(self) -> bool:
            return True

        def transcribe_pcm16(self, pcm16: Any, sr: int = 16000) -> str:
            return "new tab"

        def transcribe_wav_bytes(self, wav_b: bytes) -> str:
            return "new tab"

    capture_cancelled = {"hit": False}
    client = _ScriptedClient([])  # MUST NOT be called (0 LLM tokens!)
    settings_stub = ImaSettings(
        data_dir=tmp_path / "wdata",
        db_path=tmp_path / "wdata" / "ima.db",
        screenshots_dir=tmp_path / "wdata" / "shots",
        audit_jsonl_path=tmp_path / "wdata" / "logs" / "audit.jsonl",
        wake_word_enabled=True,
    )
    wake = WakeWordListener(lambda _s: None, settings_stub, hotkey_backend=_NoopHotkey())
    assert wake.shared_ring is not None
    wake.shared_ring.push(np.full(1600, 500, dtype=np.int16))

    ctrl, ptr, _uia = _make_controller(
        qtbot,
        tmp_path,
        client,
        recorder=_PreRollRecorder(),
        local_stt=_InstantLocalSTT(),
        wake_word=wake,
        settings_overrides={"wake_chime_enabled": True, "tts_enabled": False},
    )

    async def slow_capture(**_kw: Any):
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            capture_cancelled["hit"] = True
            raise
        return None, False

    ctrl._capture_screen_safe = slow_capture  # type: ignore[method-assign]
    try:
        reply = await ctrl.handle_voice_turn(source="wake_word")
        assert reply is not None
        # Pre-roll passed into recorder & 140 ms chime skip dropped
        assert "pre_roll_pcm16" in recorded_kwargs
        assert len(recorded_kwargs["pre_roll_pcm16"]) > 0
        assert recorded_kwargs["ignore_leading_ms"] == 0
        # Non-visual instant command cancelled slow capture and ran Ctrl+T with 0 VLM calls!
        assert capture_cancelled["hit"] is True
        assert client.calls == []
        assert ptr.events == [("press_key", "Ctrl+T")]
    finally:
        await ctrl.aclose()


async def test_direct_uia_button_binding_executes_unambiguous_and_defers_ambiguous_to_vlm(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tlm_mod, "is_cdp_available", lambda: False)
    win = WindowInfo(hwnd=3100, process_name="chrome.exe", title="Chrome", rect=(0, 0, 1280, 720))
    ui_table = UIElementTable(
        elements=[
            UIElement(id="#1", role="Button", name="New Tab", rect=(100, 10, 40, 30)),
            UIElement(id="#2", role="Button", name="Save", rect=(200, 10, 60, 30)),
            UIElement(id="#3", role="Button", name="Save", rect=(300, 10, 60, 30)),
            UIElement(id="#4", role="Button", name="OldNext", rect=(400, 10, 60, 30)),
        ],
    )
    client = _ScriptedClient(
        [
            [{"type": "delta", "content": "Which Save button?"}, {"type": "done"}],
            [{"type": "delta", "content": "No Next button."}, {"type": "done"}],
        ]
    )
    ctrl, _ptr, uia = _make_controller(qtbot, tmp_path, client, win=win, ui_table=ui_table)
    try:
        cap = ctrl.capturer.capture_foreground(save=False, extract_ui=True)
        # 1 unambiguous control ("New Tab") -> instant UI_PRESS, 0 VLM calls!
        r1 = await ctrl.submit_prompt("click New Tab", capture=cap)
        assert r1 is not None
        assert client.calls == []
        assert len(uia.calls) == 1
        assert uia.calls[0][0] == "press" and uia.calls[0][2] == "New Tab"

        # 2 matching controls ("Save") -> falls through to VLM
        r2 = await ctrl.submit_prompt("click Save", capture=cap)
        assert r2 is not None and r2.text == "Which Save button?"
        assert len(client.calls) == 1

        # Unanchored substring ("Next" vs "OldNext") MUST NOT falsely bind!
        r3 = await ctrl.submit_prompt("Click Next", capture=cap)
        assert r3 is not None and r3.text == "No Next button."
        assert len(client.calls) == 2
    finally:
        await ctrl.aclose()


# -------------------------------------------- 4. Tier 3 proposals & Opt-in CDP loop ---


def test_build_action_proposal_supports_tier3_window_and_cdp_tools_and_aliases() -> None:
    win = WindowInfo(hwnd=77, process_name="chrome.exe", title="Docs", rect=(0, 0, 1280, 720))
    cap = CaptureResult(window=win, image_bytes=b"x", width=1280, height=720)

    p_wc = _build_action_proposal({"id": "1", "name": "snap_window", "arguments": {"op": "snap_left", "target": "chrome"}}, cap)
    assert p_wc is not None and p_wc.action_type == ActionType.WINDOW_CONTROL
    assert json.loads(p_wc.payload) == {"op": "snap_left", "target": "chrome"}

    p_close = _build_action_proposal({"id": "2", "name": "close_window", "arguments": {"target": "notepad"}}, cap)
    assert p_close is not None and p_close.action_type == ActionType.WINDOW_CONTROL
    assert json.loads(p_close.payload)["op"] == "close"
    assert p_close.tier == PermissionTier.STATE_CHANGING

    p_tabs = _build_action_proposal({"id": "3", "name": "list_tabs", "arguments": {}}, cap)
    assert p_tabs is not None and p_tabs.action_type == ActionType.BROWSER_TABS
    assert p_tabs.tier == PermissionTier.READ_ONLY and p_tabs.requires_approval is False

    p_new = _build_action_proposal({"id": "4", "name": "new_tab", "arguments": {"url": "https://example.com"}}, cap)
    assert p_new is not None and p_new.action_type == ActionType.BROWSER_TABS
    assert json.loads(p_new.payload) == {"action": "new", "url": "https://example.com"}

    p_nav = _build_action_proposal({"id": "5", "name": "browser_navigate", "arguments": {"url": "https://docs.python.org"}}, cap)
    assert p_nav is not None and p_nav.action_type == ActionType.BROWSER_NAVIGATE

    p_dom = _build_action_proposal({"id": "6", "name": "read_dom", "arguments": {"max_elements": 40}}, cap)
    assert p_dom is not None and p_dom.action_type == ActionType.BROWSER_READ_DOM
    assert p_dom.requires_approval is False

    p_act = _build_action_proposal({"id": "7", "name": "browser_click", "arguments": {"selector_or_id": "d1"}}, cap)
    assert p_act is not None and p_act.action_type == ActionType.BROWSER_ACT
    assert json.loads(p_act.payload) == {"action": "click", "selector_or_id": "d1"}


async def test_turn_loop_probes_cdp_once_per_turn_and_dispatches_cdp_and_window_control(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cdp_probes = {"n": 0}
    monkeypatch.setattr(tlm_mod, "is_cdp_available", lambda: (cdp_probes.__setitem__("n", cdp_probes["n"] + 1), True)[1])

    wc_calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        executor_mod,
        "window_control_action",
        lambda op, target=None, *, hwnd=None: (wc_calls.append((op, target)), (True, f"Applied {op}", None))[1],
        raising=False,
    )

    fake_cdp = types.ModuleType("ima.actions.browser_cdp")
    fake_cdp.is_cdp_available = lambda *a, **kw: True  # type: ignore[attr-defined]
    fake_cdp.browser_tabs = lambda action="list", tab_id=None, url=None, port=9222: (True, "0: [t1] Docs", None)  # type: ignore[attr-defined]
    fake_cdp.browser_read_dom = lambda tab_id=None, max_elements=60, max_text_chars=2400, port=9222: (True, '[d1] button "Search"', None)  # type: ignore[attr-defined]
    fake_cdp.browser_act = lambda action, selector_or_id, value="", tab_id=None, port=9222: (True, f"Clicked {selector_or_id}", None)  # type: ignore[attr-defined]
    fake_cdp.browser_navigate = lambda url, tab_id=None, port=9222: (True, f"Navigated {url}", None)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ima.actions.browser_cdp", fake_cdp)

    client = _ScriptedClient(
        [
            [
                {"type": "tool_call", "id": "c1", "name": "browser_tabs", "arguments": {"action": "list"}},
                {"type": "tool_call", "id": "c2", "name": "browser_read_dom", "arguments": {}},
                {"type": "done"},
            ],
            [
                {"type": "tool_call", "id": "c3", "name": "window_control", "arguments": {"op": "snap_left", "target": "chrome"}},
                {"type": "tool_call", "id": "c4", "name": "browser_act", "arguments": {"action": "click", "selector_or_id": "d1"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Snapped Chrome and clicked Search."}, {"type": "done"}],
        ]
    )
    ctrl, _ptr, _uia = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5},
    )
    try:
        cap = ctrl.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await ctrl.submit_prompt("Snap Chrome left and click Search", capture=cap)
        assert reply is not None and reply.text == "Snapped Chrome and clicked Search."
        # Probed ONCE for the whole 3-round turn (KV-cache frozen!)
        assert cdp_probes["n"] == 1
        assert len(client.calls) == 3
        tool_names_r0 = {t["function"]["name"] for t in (client.calls[0]["tools"] or [])}
        tool_names_r1 = {t["function"]["name"] for t in (client.calls[1]["tools"] or [])}
        assert {"browser_tabs", "browser_navigate", "browser_read_dom", "browser_act", "window_control"}.issubset(tool_names_r0)
        assert tool_names_r0 == tool_names_r1
        assert wc_calls == [("snap_left", "chrome")]
    finally:
        await ctrl.aclose()
