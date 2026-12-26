"""Phase 0 Worker B tests: Work Mode defaults, thinking budgets, deferred proposals, and ephemeral captures."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import _thinking_config_for_model
from ima.config import ImaSettings, save_settings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionResult,
    ActionType,
    CaptureResult,
    WindowInfo,
)
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


# ------------------------------------------------------------------ helpers ---


def _sse(*items: dict | str) -> bytes:
    lines: list[str] = []
    for item in items:
        if isinstance(item, str):
            lines.append(f"data: {item}\n\n")
        else:
            lines.append(f"data: {json.dumps(item)}\n\n")
    return "".join(lines).encode("utf-8")


async def _collect(agen) -> list[dict[str, Any]]:  # noqa: ANN001
    out: list[dict[str, Any]] = []
    async for ev in agen:
        out.append(ev)
    return out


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


class _CapableClient:
    """Fake client exposing temperature, max_tokens, thinking_level, and frequency_penalty."""

    def __init__(self, scripts: list[list[dict[str, Any]]], *, api_mode: str | None = None) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self.model = "gemini-2.5-flash"
        if api_mode is not None:
            self.api_mode = api_mode
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: str | None = None,
        frequency_penalty: float | None = None,
    ):
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "thinking_level": thinking_level,
                "frequency_penalty": frequency_penalty,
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


class _MinimalClient:
    """Minimal fake client accepting only (messages, tools=None)."""

    def __init__(self, scripts: list[list[dict[str, Any]]]) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ):
        self.calls.append({"messages": copy.deepcopy(messages), "tools": tools})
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


def _make_controller(
    qtbot,
    tmp_path: Path,
    gateway_client: Any,
    *,
    settings_overrides: dict[str, Any] | None = None,
) -> tuple[ImaController, list[bool], dict[str, tuple[int, int, int]]]:
    save_calls: list[bool] = []
    color_box = {"color": (40, 80, 120)}
    win = WindowInfo(hwnd=1001, process_name="App.exe", title="Editor", rect=(0, 0, 800, 600))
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

    class _SpyCapturer(ScreenCapturer):
        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            save_calls.append(save)
            return super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)

    capturer = _SpyCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=color_box["color"]),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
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
    return controller, save_calls, color_box


# ----------------------------------------- 1. GatewayClient frequency_penalty ---


async def test_gateway_client_suppresses_default_frequency_penalty_when_tools_present() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(200, content=_sse("[DONE]"))

    sample_tools = [{"type": "function", "function": {"name": "click", "parameters": {"type": "object"}}}]
    settings = ImaSettings(gateway_url="https://demo.trycloudflare.com", gateway_token="tok-test")
    colab = GatewayClient(settings, api_mode="colab", transport=httpx.MockTransport(handler))
    try:
        # tools=None -> keeps Colab default 0.3
        await _collect(colab.stream_chat([{"role": "user", "content": "hi"}], tools=None))
        assert seen_bodies[0]["frequency_penalty"] == 0.3

        # tools=[] -> empty list behaves like no tools, keeps Colab default 0.3
        await _collect(colab.stream_chat([{"role": "user", "content": "hi"}], tools=[]))
        assert seen_bodies[1]["frequency_penalty"] == 0.3

        # non-empty tools -> suppresses auto-injected 0.3
        await _collect(colab.stream_chat([{"role": "user", "content": "hi"}], tools=sample_tools))
        assert "frequency_penalty" not in seen_bodies[2]

        # explicit frequency_penalty still forwarded even with tools
        await _collect(
            colab.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=sample_tools,
                frequency_penalty=0.1,
            )
        )
        assert seen_bodies[3]["frequency_penalty"] == 0.1
    finally:
        await colab.aclose()


# ----------------------------------------- 2. Gemini 2.5-flash thinking budgets ---


@pytest.mark.parametrize(
    ("thinking_level", "expected_budget"),
    [
        (None, 0),
        ("", 0),
        ("off", 0),
        ("none", 0),
        ("minimal", 0),
        ("low", 512),
        ("medium", 1024),
        ("HIGH", 2048),
        ("max", 4096),
    ],
)
def test_gemini_25_flash_thinking_config_budgets(thinking_level: str | None, expected_budget: int) -> None:
    assert _thinking_config_for_model("gemini-2.5-flash", thinking_level=thinking_level) == {
        "thinkingBudget": expected_budget
    }
    assert _thinking_config_for_model("models/gemini-2.5-flash-lite", thinking_level=thinking_level) == {
        "thinkingBudget": expected_budget
    }


# ----------------------------------------- 3. Work mode stream_chat kwargs ---


async def test_work_mode_passes_deterministic_kwargs_to_capable_client(qtbot, tmp_path: Path) -> None:
    client = _CapableClient([[{"type": "delta", "content": "All done."}, {"type": "done"}]], api_mode="colab")
    controller, _save_calls, _color = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work"},
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await controller.submit_prompt("Inspect window", capture=cap0)
        assert reply is not None and reply.text == "All done."
        assert len(client.calls) == 1
        call = client.calls[0]
        assert call["temperature"] == 0.0
        assert call["max_tokens"] == 2048
        assert call["thinking_level"] == "off"
        assert call["frequency_penalty"] is None
    finally:
        await controller.aclose()


async def test_work_mode_works_with_minimal_fake_client(qtbot, tmp_path: Path) -> None:
    client = _MinimalClient([[{"type": "delta", "content": "Minimal ok."}, {"type": "done"}]])
    controller, _save_calls, _color = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work"},
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await controller.submit_prompt("Check status", capture=cap0)
        assert reply is not None and reply.text == "Minimal ok."
        assert len(client.calls) == 1
    finally:
        await controller.aclose()


# ----------------------------------------- 4. Extra non-GUI proposal feedback ---


async def test_extra_non_gui_proposal_emits_deferred_tool_result(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Work Mode runs power tools inline in Pass 3.5; Buddy Mode still defers extra non-GUI proposals."""
    # Part A: Work Mode executes both write_file and run_shell_command inline (Tier 2 Item 5)
    work_dir = tmp_path / "work_inline"
    work_client = _CapableClient(
        [
            [
                {
                    "type": "tool_call",
                    "id": "call_prop_1",
                    "name": "write_file",
                    "arguments": {"path": str(work_dir / "a.txt"), "content": "one"},
                },
                {
                    "type": "tool_call",
                    "id": "call_prop_2",
                    "name": "run_shell_command",
                    "arguments": {"command": "echo two", "working_dir": str(work_dir)},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Ran both inline."}, {"type": "done"}],
        ]
    )
    work_ctrl, _save_calls, _color = _make_controller(
        qtbot,
        work_dir,
        work_client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4, "security_tier": "turbo"},
    )
    async def _auto_approve(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(work_ctrl, "_wait_for_safety_decision", _auto_approve)
    monkeypatch.setattr(
        work_ctrl,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: ActionResult(ok=True, decision="executed", output=f"Inline {prop.action_type.value}"),
    )
    try:
        cap0 = work_ctrl.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await work_ctrl.submit_prompt("Write a.txt and run echo", capture=cap0)
        assert reply is not None
        assert reply.text == "Ran both inline."
        assert reply.proposal is None
        assert len(work_client.calls) == 2
        tool_msgs = [m for m in work_client.calls[1]["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 2
        assert any("Inline write_file" in m["content"] for m in tool_msgs)
        assert any("Inline run_shell_command" in m["content"] for m in tool_msgs)
    finally:
        await work_ctrl.aclose()

    # Part B: Buddy Mode preserves deferred proposal feedback for extra non-GUI calls
    client = _CapableClient(
        [
            [
                {
                    "type": "tool_call",
                    "id": "call_prop_1",
                    "name": "write_file",
                    "arguments": {"path": "a.txt", "content": "one"},
                },
                {
                    "type": "tool_call",
                    "id": "call_prop_2",
                    "name": "run_shell_command",
                    "arguments": {"command": "echo two"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Queued first edit."}, {"type": "done"}],
        ]
    )
    controller, _save_calls2, _color2 = _make_controller(
        qtbot,
        tmp_path / "buddy_defer",
        client,
        settings_overrides={"assistant_mode": "buddy", "agent_max_steps": 4},
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await controller.submit_prompt("Write a.txt and run echo", capture=cap0)
        assert reply is not None
        assert reply.text == "Queued first edit."
        assert reply.proposal is not None
        assert reply.proposal.action_type == ActionType.WRITE_FILE
        assert len(client.calls) == 2
        r1_msgs = client.calls[1]["messages"]
        tool_msgs = [m for m in r1_msgs if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == "call_prop_2"
        assert (
            tool_msgs[0]["content"]
            == "Not executed: 'write_file' is already queued for after this turn "
            "(limit: 1 non-GUI action per turn). Do NOT retry 'run_shell_command' now — "
            "reply briefly to finish so 'write_file' can run."
        )
        asst_msgs = [m for m in r1_msgs if m.get("role") == "assistant" and m.get("tool_calls")]
        assert len(asst_msgs) == 1
        assert asst_msgs[0]["tool_calls"][0]["id"] == "call_prop_2"
    finally:
        await controller.aclose()


async def test_repeated_deferred_non_gui_proposal_exits_loop_early(qtbot, tmp_path: Path) -> None:
    client = _CapableClient(
        [
            [
                {"type": "tool_call", "id": "p1", "name": "write_file", "arguments": {"path": "a.txt", "content": "1"}},
                {"type": "tool_call", "id": "p2", "name": "run_shell_command", "arguments": {"command": "echo 2"}},
                {"type": "done"},
            ],
            [
                {"type": "tool_call", "id": "p3", "name": "run_shell_command", "arguments": {"command": "echo 2"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Should not reach round 2."}, {"type": "done"}],
        ]
    )
    controller, _save_calls, _color = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "buddy", "agent_max_steps": 6},
    )
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=False)
        reply = await controller.submit_prompt("Do both", capture=cap0)
        assert reply is not None
        assert reply.proposal is not None and reply.proposal.action_type == ActionType.WRITE_FILE
        assert len(client.calls) == 2
    finally:
        await controller.aclose()


# ----------------------------------------- 5. Ephemeral captures & takeover ---


async def test_capture_screen_safe_forwards_save_flag_and_work_loop_uses_save_false(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _CapableClient(
        [
            [
                {"type": "tool_call", "id": "c1", "name": "click", "arguments": {"x": 20, "y": 20, "label": "Btn"}},
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Done clicking."}, {"type": "done"}],
        ]
    )
    controller, save_calls, color_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    monkeypatch.setattr(
        controller,
        "_exec_proposal_sync",
        lambda prop, *a, **kw: (
            color_box.__setitem__("color", (120, 40, 80)),
            ActionResult(proposal_id=prop.id, ok=True, decision="executed", output="Clicked."),
        )[-1],
    )
    try:
        # Direct _capture_screen_safe(save=False) & default save=True
        cap_nosave, blocked = await controller._capture_screen_safe(save=False, extract_ui=False)
        assert cap_nosave is not None and not blocked and cap_nosave.saved_path is None
        cap_save, blocked = await controller._capture_screen_safe(extract_ui=False)
        assert cap_save is not None and not blocked and cap_save.saved_path is not None
        assert save_calls == [False, True]

        # Intermediate Work-mode loop capture must pass save=False
        save_calls.clear()
        reply = await controller.submit_prompt("Click button", capture_screen=True)
        assert reply is not None and reply.text == "Done clicking."
        # Initial capture saves (True), post-click loop capture is ephemeral (False)
        assert save_calls == [True, False]
        # Final effective capture is persisted once for the Layer-2 visual note
        assert controller._last_visual_note_id is not None  # noqa: SLF001
        note = controller.store.get_visual_note(controller._last_visual_note_id)  # noqa: SLF001
        assert note is not None and note.screenshot_path and Path(note.screenshot_path).exists()
    finally:
        await controller.aclose()


def test_ensure_takeover_armed_forwards_settings_knobs(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, Any] = {}

    class _SpyTakeoverMonitor:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)
            self.running = False

        def start(self) -> bool:
            self.running = True
            return True

        def set_armed(self, armed: bool) -> None:
            self.armed = armed

        def stop(self) -> None:
            self.running = False

    monkeypatch.setattr("ima.main.TakeoverMonitor", _SpyTakeoverMonitor)
    client = _MinimalClient([])
    controller, _save_calls, _color = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={
            "agent_takeover_enabled": True,
            "takeover_esc_window_s": 0.75,
            "takeover_motion_events": 4,
            "takeover_motion_window_s": 0.4,
            "takeover_motion_jitter_px": 11,
            "takeover_ignore_modifier_keys": False,
        },
    )
    try:
        controller._has_real_pointer = True  # noqa: SLF001
        controller._ensure_takeover_armed()  # noqa: SLF001
        assert captured_kwargs["esc_window_s"] == 0.75
        assert captured_kwargs["motion_events"] == 4
        assert captured_kwargs["motion_window_s"] == 0.4
        assert captured_kwargs["motion_jitter_px"] == 11
        assert captured_kwargs["ignore_modifier_keys"] is False
    finally:
        controller._stop_takeover_monitor()  # noqa: SLF001
        controller.stop()
