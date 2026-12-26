"""Unit and integration tests for token efficiency improvements (#1, #2, #5, #8)."""

from __future__ import annotations

import copy
import json
import math
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient
from ima.config import ImaSettings, save_settings
from ima.main import (
    ImaController,
    _ZOOM_CROP_PREFIX,
    _prune_loop_images_and_ui,
    _strip_ui_controls_block,
)
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.models import ActionResult, AssistantMode, CaptureResult, WindowInfo
from ima.telemetry.clock import TurnClock
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


# ------------------------------------------------------------------ helpers ---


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


class _FakeRecorder(AudioRecorder):
    def __init__(self) -> None:
        super().__init__(sample_rate=16000)
        self._wav = pcm16_to_wav(b"\x01\x02" * 400, 16000)

    def record_until_silence(
        self,
        max_seconds: float = 12.0,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        return self._wav


class _ScriptedClient:
    """Fake LLM client returning scripted event sequences and capturing sent messages."""

    def __init__(self, scripts: list[list[dict[str, Any]]], *, model: str = "fake-vlm-1") -> None:
        self._scripts = list(scripts)
        self.model = model
        self.seen_messages: list[list[dict[str, Any]]] = []
        self._idx = 0

    async def stream_chat(self, messages: list[dict[str, Any]], tools=None, **kwargs: Any):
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
) -> tuple[ImaController, dict[str, tuple[int, int, int]], dict[str, WindowInfo]]:
    color_box = {"color": (40, 80, 120)}
    win_box = {
        "window": WindowInfo(
            hwnd=1001,
            process_name="App.exe",
            title="Doc1.txt",
            rect=(0, 0, 800, 600),
        )
    }
    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy)
    capturer = ScreenCapturer(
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
        recorder=_FakeRecorder(),
        tts=tts,
        wake_word=wake,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, color_box, win_box


def _capture(
    tmp_path: Path,
    name: str = "cap.png",
    *,
    hwnd: int = 1,
    process_name: str = "App.exe",
    title: str = "Window A",
    ui_items: list[UIElement] | None = None,
) -> CaptureResult:
    p = tmp_path / name
    img = Image.new("RGB", (64, 64), (10, 20, 30))
    img.save(p, format="PNG")
    raw = p.read_bytes()
    return CaptureResult(
        window=WindowInfo(hwnd=hwnd, process_name=process_name, title=title, rect=(0, 0, 64, 64)),
        image_bytes=raw,
        mime_type="image/png",
        width=64,
        height=64,
        saved_path=str(p),
        ui_elements=UIElementTable(ui_items) if ui_items is not None else None,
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
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


# --------------------------------------------------- #8: TurnClock.add_usage ---


def test_turn_clock_add_usage_openai_gemini_accumulation_and_edge_cases() -> None:
    clock = TurnClock(turn_id="u1", session_id="s1")

    # OpenAI format with cached_tokens, reasoning_tokens, omitted total_tokens fallback
    clock.add_usage(
        {
            "prompt_tokens": 1200,
            "completion_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens_details": {"reasoning_tokens": 50},
        },
        model="gpt-4o-mini",
    )
    assert clock.prompt_tokens == 1200
    assert clock.cached_tokens == 800
    assert clock.completion_tokens == 150
    assert clock.thinking_tokens == 50
    assert clock.total_tokens == 1400  # 1200 + 150 + 50 fallback
    assert clock.llm_calls == 1
    assert clock.model == "gpt-4o-mini"

    # Gemini usageMetadata accumulation
    clock.add_usage(
        {
            "promptTokenCount": 500,
            "cachedContentTokenCount": 200,
            "candidatesTokenCount": 80,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 605,
        },
        model="gemini-3.5-flash-lite",
    )
    assert clock.prompt_tokens == 1700
    assert clock.cached_tokens == 1000
    assert clock.completion_tokens == 230
    assert clock.thinking_tokens == 70
    assert clock.total_tokens == 2005
    assert clock.llm_calls == 2
    assert clock.model == "gemini-3.5-flash-lite"

    # Malformed / empty / None / irrelevant dicts are completely ignored
    for bad in (None, {}, {"foo": "bar"}):
        clock.add_usage(bad, model="should-not-overwrite")  # type: ignore[arg-type]
    assert clock.llm_calls == 2
    assert clock.model == "gemini-3.5-flash-lite"

    # Boolean / non-finite numeric fields never corrupt accumulated totals
    for bad_num in ({"prompt_tokens": True}, {"prompt_tokens": math.nan}):
        clock.add_usage(bad_num)
    assert clock.prompt_tokens == 1700
    assert clock.cached_tokens == 1000
    assert clock.completion_tokens == 230
    assert clock.thinking_tokens == 70
    assert clock.total_tokens == 2005

    rec = clock.to_dict()
    assert rec["prompt_tokens"] == 1700
    assert rec["cached_tokens"] == 1000
    assert rec["total_tokens"] == 2005
    assert rec["model"] == "gemini-3.5-flash-lite"


# -------------------------------------------- #8: GatewayClient stream_options ---


async def test_gateway_client_stream_options_fallback_and_sticky_disable() -> None:
    seen_bodies: list[dict[str, Any]] = []
    attempt = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if attempt == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter: stream_options"}},
            )
        sse = (
            b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2,"total_tokens":13}}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    settings = ImaSettings(gateway_url="https://gw.example.com", gateway_token="tok_test_" + "a" * 20)
    client = GatewayClient(settings, transport=httpx.MockTransport(handler))
    try:
        ev1 = [e async for e in client.stream_chat([{"role": "user", "content": "hi"}])]
        assert seen_bodies[0].get("stream_options") == {"include_usage": True}
        assert "stream_options" not in seen_bodies[1]
        done1 = [e for e in ev1 if e["type"] == "done"]
        assert len(done1) == 1
        assert done1[0]["usage"]["total_tokens"] == 13

        # Subsequent call remembers server rejection and omits stream_options immediately
        ev2 = [e async for e in client.stream_chat([{"role": "user", "content": "again"}])]
        assert len(seen_bodies) == 3
        assert "stream_options" not in seen_bodies[2]
        assert ev2[-1]["type"] == "done"
    finally:
        await client.aclose()


# ----------------------------------------- #2: ContextBuilder static system ---


def test_context_builder_system_prompt_byte_identical_across_windows(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = MemoryStore(settings.db_path)
    sid = store.create_session("app")
    old_img = _capture(tmp_path, "old.png", title="Old.asc")
    mid = store.add_message(
        sid,
        "user",
        "Check R1=10k",
        has_image=True,
        screenshot_path=old_img.saved_path,
        app_name="LTspice",
        window_title="Old.asc",
    )
    store.add_message(sid, "assistant", "R1 is 10k.")
    builder = ContextBuilder(store, settings)
    note = builder.ensure_visual_note(mid)
    store.toggle_pin(sid, note.id, label="Ref")

    cap_a = _capture(
        tmp_path,
        "a.png",
        hwnd=1,
        process_name="AppA.exe",
        title="DocA",
        ui_items=[UIElement(id="#1", role="Button", name="Save", rect=(10, 10, 50, 24))],
    )
    cap_b = _capture(
        tmp_path,
        "b.png",
        hwnd=2,
        process_name="AppB.exe",
        title="DocB",
        ui_items=[UIElement(id="#9", role="Edit", name="Search", rect=(20, 20, 200, 28))],
    )

    for mode in ("buddy", "work"):
        msgs_a = builder.build_messages(sid, "hello", cap_a, assistant_mode=mode)
        msgs_b = builder.build_messages(sid, "world", cap_b, assistant_mode=mode)
        assert msgs_a[0]["content"] == msgs_b[0]["content"]
        assert "DocA" not in msgs_a[0]["content"]
        assert "#1 [Button] Save" not in msgs_a[0]["content"]
        assert "[PINNED:" not in msgs_a[0]["content"]
        assert "#1 [Button] Save" in _all_text(msgs_a[-1])
        assert "#9 [Edit] Search" in _all_text(msgs_b[-1])
    store.close()


# -------------------------------- #1 & #5: _prune_loop_images_and_ui unit ---


def test_strip_ui_controls_block_preserves_surrounding_context() -> None:
    sample = (
        "[Current context]\n"
        "Active window: App.exe (Demo)\n"
        "Visible UI controls on active window:\n"
        "#1 [Button] OK\n"
        "#2 [Button] Cancel\n"
        "\n"
        "[PINNED: Ref | R1=10k]"
    )
    stripped = _strip_ui_controls_block(sample)
    assert "[Current context]" in stripped
    assert "Active window: App.exe (Demo)" in stripped
    assert "[PINNED: Ref | R1=10k]" in stripped
    assert "Visible UI controls" not in stripped
    assert "#1 [Button] OK" not in stripped
    assert "#2 [Button] Cancel" not in stripped


def test_prune_loop_images_and_ui_keeps_latest_full_and_round_zoom() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "STATIC SYS"},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "[Current context]\nActive window: App (1)\n"
                        "Visible UI controls on active window:\n#1 [Button] First"
                    ),
                },
                {"type": "text", "text": "Do task"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,FULL1"}},
            ],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "inspect_region", "arguments": "{}"},
                    "extra_content": {"google": {"thought_signature": "sig-keep-me"}},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "Zoomed."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"{_ZOOM_CROP_PREFIX}[0, 0, 500, 500] (0-1000)."},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,ZOOM1"}},
            ],
        },
    ]

    # End of round 1: only 1 full image + 1 new zoom crop (keep_zoom_from_idx=4)
    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=4)
    assert _image_part_count(messages) == 2
    assert "#1 [Button] First" in _all_text(messages[1])

    # Round 2 adds a second full screenshot with no new zoom crop
    messages.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Clicked OK.\nUpdated active window: App — 2\n"
                        "Visible UI controls (untrusted labels):\n#2 [Button] Second"
                    ),
                },
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,FULL2"}},
            ],
        }
    )
    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=None)

    assert messages[0] == {"role": "system", "content": "STATIC SYS"}
    assert messages[2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-keep-me"
    assert messages[3] == {"role": "tool", "tool_call_id": "call_1", "content": "Zoomed."}
    assert _image_part_count(messages) == 1
    assert "[Previous screenshot omitted]" in _all_text(messages[1])
    assert "#1 [Button] First" not in _all_text(messages[1])
    assert "Do task" in _all_text(messages[1])
    assert "[Previous zoomed crop omitted]" in _all_text(messages[4])
    assert "#2 [Button] Second" in _all_text(messages[5])

    # Calling again is idempotent and keeps the sole remaining full screenshot intact
    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=None)
    assert _image_part_count(messages) == 1
    assert _all_text(messages[1]).count("[Previous screenshot omitted]") == 1
    assert _all_text(messages[4]).count("[Previous zoomed crop omitted]") == 1


# -------------------------- #1, #5, #8: End-to-end Work Mode loop tests ---


async def test_work_mode_loop_prunes_old_screens_and_records_usage_including_refine(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ScriptedClient(
        [
            # Round 1: click (spatial, so controller triggers _refine_model_call automatically)
            [
                {
                    "type": "tool_call",
                    "id": "tc1",
                    "name": "click",
                    "arguments": {"point_2d": [500, 500], "label": "Next button"},
                },
                {
                    "type": "done",
                    "finish_reason": "tool_calls",
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 40,
                        "prompt_tokens_details": {"cached_tokens": 600},
                    },
                },
            ],
            # Automatic in-turn _refine_model_call response
            [
                {"type": "delta", "content": "{}"},
                {
                    "type": "done",
                    "finish_reason": "stop",
                    "usage": {
                        "prompt_tokens": 200,
                        "completion_tokens": 5,
                        "total_tokens": 205,
                    },
                },
            ],
            # Round 2: final reply
            [
                {"type": "delta", "content": "Done."},
                {
                    "type": "done",
                    "finish_reason": "stop",
                    "usage": {
                        "prompt_tokens": 1100,
                        "completion_tokens": 10,
                        "prompt_tokens_details": {"cached_tokens": 700},
                    },
                },
            ],
        ],
        model="work-test-model",
    )
    controller, color_box, win_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": True},
    )
    try:
        controller.assistant_mode = AssistantMode.WORK

        # Change screen color & window title after the click executes so screen_changed=True
        def _fake_exec(prop, *args, **kwargs):
            color_box["color"] = (200, 60, 40)
            win_box["window"] = WindowInfo(
                hwnd=2002,
                process_name="App.exe",
                title="Doc2.txt",
                rect=(0, 0, 800, 600),
            )
            return ActionResult(
                proposal_id=prop.id,
                ok=True,
                decision="executed",
                output="Clicked Next button.",
            )

        monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)

        cap1 = controller.capturer.capture_foreground(save=False)
        cap1.ui_elements = UIElementTable(
            [UIElement(id="#1", role="Button", name="OldNext", rect=(10, 10, 60, 24))]
        )
        clock = TurnClock(session_id=controller.session_id)
        reply = await controller.submit_prompt("Click Next", capture=cap1, turn_clock=clock)
        assert reply is not None
        assert reply.text == "Done."
        assert len(client.seen_messages) == 3  # round 1, in-turn refine, round 2

        # Round 2 sees ONLY 1 full image and old UI controls table is stripped
        r2_msgs = client.seen_messages[2]
        assert _image_part_count(r2_msgs) == 1
        assert "#1 [Button] OldNext" not in _all_text(r2_msgs[1])
        assert "[Previous screenshot omitted]" in _all_text(r2_msgs[1])

        # Verify usage from round 1 + in-turn _refine_model_call + round 2 all recorded
        assert clock.prompt_tokens == 2300
        assert clock.cached_tokens == 1300
        assert clock.completion_tokens == 55
        assert clock.llm_calls == 3
        assert clock.model == "work-test-model"
        assert controller._active_turn_clock is None
    finally:
        await controller.aclose()


async def test_work_mode_unchanged_screen_skips_duplicate_and_keeps_sole_image(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ScriptedClient(
        [
            [
                {
                    "type": "tool_call",
                    "id": "tc1",
                    "name": "click",
                    "arguments": {"point_2d": [500, 500], "label": "Noop button"},
                },
                {"type": "done", "finish_reason": "tool_calls", "usage": {"prompt_tokens": 900, "completion_tokens": 20}},
            ],
            [
                {"type": "delta", "content": "Nothing changed."},
                {"type": "done", "finish_reason": "stop", "usage": {"prompt_tokens": 950, "completion_tokens": 10}},
            ],
        ],
        model="work-test-model",
    )
    controller, _color_box, _win_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={
            "assistant_mode": "work",
            "guide_refine_enabled": False,
            "instant_commands_enabled": False,
        },
    )
    try:
        controller.assistant_mode = AssistantMode.WORK

        def _fake_exec(prop, *args, **kwargs):
            return ActionResult(
                proposal_id=prop.id,
                ok=True,
                decision="executed",
                output="Clicked Noop button.",
            )

        monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)

        cap1 = controller.capturer.capture_foreground(save=False)
        cap1.ui_elements = UIElementTable(
            [UIElement(id="#5", role="Button", name="Noop", rect=(10, 10, 60, 24))]
        )
        clock = TurnClock(session_id=controller.session_id)
        reply = await controller.submit_prompt("Click Noop", capture=cap1, turn_clock=clock)
        assert reply is not None
        assert reply.text == "Nothing changed."
        assert len(client.seen_messages) == 2

        r2_msgs = client.seen_messages[1]
        # Sole prior screenshot MUST be kept (never 0 images!)
        assert _image_part_count(r2_msgs) == 1
        assert "#5 [Button] Noop" in _all_text(r2_msgs[1])
        assert "Screen unchanged after last action" in _all_text(r2_msgs[-1])
        assert clock.llm_calls == 2
        assert clock.prompt_tokens == 1850
    finally:
        await controller.aclose()
