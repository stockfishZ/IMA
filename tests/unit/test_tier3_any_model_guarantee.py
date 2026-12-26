"""Tier 3 Wave 1 (Lane 3) tests: any-model guarantee, live-log root-cause fixes, and Tier 3 executor wiring."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

import ima.actions.executor as executor_mod
import ima.client.gateway_client as gw_mod
import ima.client.gemini_client as gemini_mod
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.file_and_shell_executor import _shell_timeout_and_hint
from ima.actions.policy import ActionPolicy
from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import GeminiClient, _thinking_config_for_model
from ima.config import ImaSettings
from ima.controller.grounding_mixin import GroundingMixin, _REFINE_MAX_TOKENS, _REFINE_REASONING_RETRY_MAX_TOKENS
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionType,
    CaptureResult,
    PermissionTier,
    PolicyDecision,
    WindowInfo,
)

TOKEN = "sk-deepseek-" + "d" * 24
GEMINI_KEY = "AIzaSyTier3AnyModelTestKey1234567890ab"


def _sse(*events: dict[str, Any] | str) -> bytes:
    out = b""
    for item in events:
        payload = item if isinstance(item, str) else json.dumps(item)
        out += f"data: {payload}\n\n".encode("utf-8")
    return out


async def _collect(agen: Any) -> list[dict[str, Any]]:
    return [ev async for ev in agen]


# ------------------------------------------------ 1. HTTP/2 & DeepSeek / Gemini thinking ---


def test_http2_available_in_venv() -> None:
    assert gw_mod._http2_available() is True
    assert gemini_mod._http2_available() is True


async def test_gateway_deepseek_thinking_off_sends_disabled_and_sticky_400_fallback() -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        sse = _sse(
            {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            "[DONE]",
        )
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    settings = ImaSettings(
        gateway_url="https://api.example.com/v1",
        gateway_token=TOKEN,
        vlm_model="deepseek-flash",
    )
    client = GatewayClient(settings, api_mode="openai_compatible", transport=httpx.MockTransport(handler))
    try:
        await _collect(client.stream_chat([{"role": "user", "content": "hi"}], thinking_level="off"))
        assert seen[-1]["thinking"] == {"type": "disabled"}
        assert seen[-1]["reasoning_effort"] == "none"

        await _collect(client.stream_chat([{"role": "user", "content": "hi"}], thinking_level="none"))
        assert seen[-1]["thinking"] == {"type": "disabled"}
        assert seen[-1]["reasoning_effort"] == "none"
    finally:
        await client.aclose()

    # Also triggers when base_url targets deepseek even with generic model name
    seen_url: list[dict[str, Any]] = []

    def url_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_url.append(body)
        if "thinking" in body:
            return httpx.Response(400, json={"error": {"message": "Unknown parameter: 'thinking'"}})
        return httpx.Response(
            200,
            content=_sse(
                {"choices": [{"index": 0, "delta": {"content": "fallback"}, "finish_reason": "stop"}]},
                "[DONE]",
            ),
        )

    ds_settings = ImaSettings(
        gateway_url="https://api.deepseek.com/v1",
        gateway_token=TOKEN,
        vlm_model="custom-chat",
    )
    ds_client = GatewayClient(ds_settings, api_mode="openai_compatible", transport=httpx.MockTransport(url_handler))
    try:
        ev1 = await _collect(ds_client.stream_chat([{"role": "user", "content": "hi"}], thinking_level="off"))
        assert [e["content"] for e in ev1 if e["type"] == "delta"] == ["fallback"]
        assert len(seen_url) == 2
        assert seen_url[0]["thinking"] == {"type": "disabled"}
        assert "thinking" not in seen_url[1]

        # Sticky: next call omits thinking immediately
        ev2 = await _collect(ds_client.stream_chat([{"role": "user", "content": "hi2"}], thinking_level="off"))
        assert [e["content"] for e in ev2 if e["type"] == "delta"] == ["fallback"]
        assert len(seen_url) == 3
        assert "thinking" not in seen_url[2]
    finally:
        await ds_client.aclose()


def test_gemini_thinking_off_maps_to_budget_zero_for_gemini_25_models() -> None:
    assert _thinking_config_for_model("gemini-2.5-flash", thinking_level="off") == {"thinkingBudget": 0}
    assert _thinking_config_for_model("gemini-2.5-flash", thinking_level="none") == {"thinkingBudget": 0}
    assert _thinking_config_for_model("gemini-2.5-pro", thinking_level="off") == {"thinkingBudget": 0}
    assert _thinking_config_for_model("gemini-2.5-pro", thinking_level="none") == {"thinkingBudget": 0}
    assert _thinking_config_for_model("gemini-2.5-pro", thinking_level="low") == {"thinkingBudget": 512}
    # Gemini 3 preserves thinkingLevel contract
    assert _thinking_config_for_model("gemini-3.5-flash-lite", thinking_level="off") == {"thinkingLevel": "off"}


async def test_gemini_marks_saw_reasoning_when_thought_parts_present() -> None:
    sse = _sse(
        {
            "candidates": [
                {
                    "content": {"parts": [{"text": "internal thought", "thought": True}]},
                    "finishReason": "MAX_TOKENS",
                }
            ],
            "usageMetadata": {"thoughtsTokenCount": 256, "candidatesTokenCount": 256},
        }
    )
    client = GeminiClient(
        GEMINI_KEY,
        model="gemini-2.5-flash",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=sse)),
    )
    try:
        events = await _collect(client.stream_chat([{"role": "user", "content": "locate"}], thinking_level="off"))
        done = [e for e in events if e["type"] == "done"][0]
        assert client._last_stream_saw_reasoning is True
        assert done["finish_reason"] == "max_tokens"
    finally:
        await client.aclose()


# ------------------------------------------------ 2. Mid-stream tool_call_ready ---


async def test_gateway_stream_chat_emits_tool_call_ready_mid_stream_and_keeps_final_tool_calls() -> None:
    gate = asyncio.Event()

    class _IncrementalStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "tc_0", "function": {"name": "read_file", "arguments": '{"pa'}}
                                ]
                            },
                            "finish_reason": None,
                        }
                    ]
                }
            )
            yield _sse(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [{"index": 0, "function": {"arguments": 'th": "a.py"}'}}]
                            },
                            "finish_reason": None,
                        }
                    ]
                }
            )
            # Transition from index 0 -> index 1 must emit tool_call_ready for index 0 immediately
            yield _sse(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {"index": 1, "id": "tc_1", "function": {"name": "grep_files", "arguments": '{"pattern":'}}
                                ]
                            },
                            "finish_reason": None,
                        }
                    ]
                }
            )
            await gate.wait()
            yield _sse(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [{"index": 1, "function": {"arguments": '"TODO"}'}}]
                            },
                            "finish_reason": None,
                        }
                    ]
                }
            )
            yield _sse(
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 20}},
                "[DONE]",
            )

        async def aclose(self) -> None:
            pass

    settings = ImaSettings(
        gateway_url="https://api.example.com/v1",
        gateway_token=TOKEN,
        vlm_model="deepseek-flash",
    )
    client = GatewayClient(
        settings,
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=_IncrementalStream())),
    )
    events: list[dict[str, Any]] = []
    try:
        agen = client.stream_chat([{"role": "user", "content": "inspect"}])
        # First event arrives BEFORE gate is set (proving true mid-stream emission!)
        first_ev = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        assert first_ev == {
            "type": "tool_call_ready",
            "tool_call": {"id": "tc_0", "name": "read_file", "arguments": {"path": "a.py"}},
        }
        events.append(first_ev)
        gate.set()
        async for ev in agen:
            events.append(ev)

        ready_events = [e for e in events if e["type"] == "tool_call_ready"]
        final_calls = [e for e in events if e["type"] == "tool_call"]
        assert len(ready_events) == 2
        assert ready_events[1]["tool_call"] == {
            "id": "tc_1",
            "name": "grep_files",
            "arguments": {"pattern": "TODO"},
        }
        # Backwards compatibility: final tool_call events still emitted in order before done
        assert len(final_calls) == 2
        assert [c["name"] for c in final_calls] == ["read_file", "grep_files"]
        assert [c["arguments"] for c in final_calls] == [{"path": "a.py"}, {"pattern": "TODO"}]
        assert events[-1]["type"] == "done"
        assert events.index(ready_events[1]) < events.index(final_calls[0])
    finally:
        await client.aclose()


# ------------------------------------------------ 3. Grounding refine & inspect_region ---


class _DummyGroundingHost(GroundingMixin):
    def __init__(self, client: Any, policy: ActionPolicy, audit: AuditLogger) -> None:
        self.gateway_client = client
        self.policy = policy
        self.audit = audit
        self.session_id = "s1"
        self._active_turn_clock = None
        self._last_inspect_crop = None
        self._inspect_crops: dict[str, Any] = {}


async def test_refine_model_call_disables_deepseek_thinking_and_retries_768_on_reasoning_starvation(
    tmp_path: Path,
) -> None:
    assert _REFINE_MAX_TOKENS == 256
    assert _REFINE_REASONING_RETRY_MAX_TOKENS == 768

    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            # First call starved by reasoning tokens at max_tokens=256 -> empty content + finish_reason=length
            sse = _sse(
                {"choices": [{"index": 0, "delta": {"reasoning_content": "thinking hard..."}, "finish_reason": None}]},
                {
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                    "usage": {
                        "completion_tokens": 256,
                        "completion_tokens_details": {"reasoning_tokens": 256},
                    },
                },
                "[DONE]",
            )
            return httpx.Response(200, content=sse)
        # Retry with max_tokens=768 succeeds with valid JSON box
        sse = _sse(
            {"choices": [{"index": 0, "delta": {"content": '{"box_2d":[120,220,320,420]}'}, "finish_reason": "stop"}]},
            "[DONE]",
        )
        return httpx.Response(200, content=sse)

    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
        gateway_url="https://api.deepseek.com/v1",
        gateway_token=TOKEN,
        vlm_model="deepseek-flash",
    )
    store = MemoryStore(settings.db_path)
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)
    client = GatewayClient(settings, api_mode="openai_compatible", transport=httpx.MockTransport(handler))
    host = _DummyGroundingHost(client, policy, audit)

    try:
        reply = await host._refine_model_call([{"role": "user", "content": "locate button"}], timeout=2.5)
        assert reply == '{"box_2d":[120,220,320,420]}'
        assert len(seen_bodies) == 2
        assert seen_bodies[0]["max_tokens"] == 256
        assert seen_bodies[0]["thinking"] == {"type": "disabled"}
        assert seen_bodies[0]["reasoning_effort"] == "none"
        assert seen_bodies[1]["max_tokens"] == 768
    finally:
        await client.aclose()
        store.close()


async def test_refine_model_call_does_not_retry_explicit_null_or_non_reasoning_garbage(tmp_path: Path) -> None:
    calls = 0

    def make_client(reply: str) -> GatewayClient:
        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                content=_sse(
                    {"choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": "stop"}]},
                    "[DONE]",
                ),
            )

        settings = ImaSettings(
            gateway_url="https://api.deepseek.com/v1",
            gateway_token=TOKEN,
            vlm_model="deepseek-flash",
        )
        return GatewayClient(settings, api_mode="openai_compatible", transport=httpx.MockTransport(handler))

    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )
    store = MemoryStore(settings.db_path)
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)

    c1 = make_client('{"box_2d": null}')
    c2 = make_client("not json at all")
    try:
        h1 = _DummyGroundingHost(c1, policy, audit)
        assert await h1._refine_model_call([{"role": "user", "content": "x"}]) == '{"box_2d": null}'
        assert calls == 1

        calls = 0
        h2 = _DummyGroundingHost(c2, policy, audit)
        assert await h2._refine_model_call([{"role": "user", "content": "x"}]) == "not json at all"
        assert calls == 1
    finally:
        await c1.aclose()
        await c2.aclose()
        store.close()


def test_inspect_region_blocks_degenerate_fullscreen_box_and_allows_quadrant(tmp_path: Path) -> None:
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )
    store = MemoryStore(settings.db_path)
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)
    host = _DummyGroundingHost(None, policy, audit)

    win = WindowInfo(hwnd=1001, process_name="chrome.exe", title="New Tab", rect=(0, 0, 1280, 720))
    img = Image.new("RGB", (1280, 720), color=(240, 240, 240))
    cap = CaptureResult(
        window=win,
        image_bytes=b"",
        width=1280,
        height=720,
        native_image=img,
    )

    try:
        for bad_box in ([0, 0, 1000, 1000], [50, 50, 950, 950]):
            prop = ActionProposal(
                id="ins1",
                action_type=ActionType.INSPECT_REGION,
                tier=PermissionTier.READ_ONLY,
                payload=json.dumps({"box_2d": bad_box}),
                label="inspect",
                target_window=win,
                requires_approval=False,
            )
            out_txt, zoom_info = host._execute_inspect_region(prop, cap)
            assert zoom_info is None
            assert out_txt == (
                "Box covers almost the entire screen; zoom into a specific quadrant or region (<=50% area) instead."
            )
            assert host._last_inspect_crop is None

        # Valid quadrant (16% area) succeeds
        good_prop = ActionProposal(
            id="ins2",
            action_type=ActionType.INSPECT_REGION,
            tier=PermissionTier.READ_ONLY,
            payload=json.dumps({"box_2d": [100, 100, 500, 500]}),
            label="inspect",
            target_window=win,
            requires_approval=False,
        )
        out_ok, zoom_ok = host._execute_inspect_region(good_prop, cap)
        assert zoom_ok is not None
        assert "Zoomed native crop" in out_ok
        assert host._last_inspect_crop is not None
    finally:
        store.close()


# ------------------------------------------------ 4. Live Ctrl+T auto-focus fix ---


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


def _make_exec(
    tmp_path: Path,
    *,
    win: WindowInfo,
    pointer: Any = None,
    **kwargs: Any,
) -> tuple[ActionExecutor, MemoryStore, _RecordingPointer]:
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
        security_tier="turbo",
    )
    store = MemoryStore(settings.db_path)
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings, security_tier="turbo")
    ptr = pointer or _RecordingPointer()
    base: dict[str, Any] = {
        "verify_foreground_fn": lambda _t: win,
        "pointer_backend": ptr,
        "elevated_check_fn": lambda _h: False,
        "window_at_point_fn": lambda _x, _y: win.hwnd,
        "password_check_fn": lambda _x, _y: False,
        "own_window_fn": lambda _h: False,
        "window_pid_fn": lambda _h: 100,
        "window_owner_fn": lambda _h: 0,
        "sleep_fn": lambda _s: None,
        "is_elevated_fn": lambda: False,
    }
    base.update(kwargs)
    return ActionExecutor(policy, audit, **base), store, ptr


def test_gui_auto_focuses_unfocused_chrome_before_ctrl_t_and_blocks_on_focus_failed(tmp_path: Path) -> None:
    chrome = WindowInfo(hwnd=1001, process_name="chrome.exe", title="Google Chrome", rect=(0, 0, 1280, 720))
    fg_state = {"hwnd": 9999}
    focused_calls: list[int] = []

    def focus_succeeds(h: int) -> bool:
        focused_calls.append(h)
        fg_state["hwnd"] = h
        return True

    ex, store, ptr = _make_exec(
        tmp_path / "ok",
        win=chrome,
        foreground_hwnd_fn=lambda: fg_state["hwnd"],
        focus_hwnd_fn=focus_succeeds,
    )
    try:
        # 1. Chrome unfocused -> auto-focuses 1001 -> Ctrl+T succeeds!
        res = ex.execute(
            ActionProposal(
                id="p1",
                action_type=ActionType.PRESS_KEY,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"keys": "Ctrl+T"}),
                label="new tab",
                target_window=chrome,
                requires_approval=False,
            ),
            approved=True,
            session_id="s1",
        )
        assert res.ok, res.error
        assert focused_calls == [1001]
        assert ptr.events == [("press_key", "Ctrl+T")]

        # 2. Already focused -> skips redundant focus_window_hardened call
        focused_calls.clear()
        ptr.events.clear()
        res2 = ex.execute(
            ActionProposal(
                id="p2",
                action_type=ActionType.PRESS_KEY,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"keys": "Ctrl+L"}),
                label="address bar",
                target_window=chrome,
                requires_approval=False,
            ),
            approved=True,
            session_id="s1",
        )
        assert res2.ok
        assert focused_calls == []
        assert ptr.events == [("press_key", "Ctrl+L")]

        # 3. Pointer actions (CLICK, DOUBLE_CLICK, RIGHT_CLICK, SCROLL, DRAG) also auto-focus when unfocused
        for action_type, payload in (
            (ActionType.CLICK, {"x": 100, "y": 100}),
            (ActionType.DOUBLE_CLICK, {"x": 100, "y": 100}),
            (ActionType.RIGHT_CLICK, {"x": 100, "y": 100}),
            (ActionType.SCROLL, {"x": 100, "y": 100, "dy": -3}),
            (ActionType.DRAG, {"x": 100, "y": 100, "x2": 200, "y2": 200}),
        ):
            fg_state["hwnd"] = 8888
            focused_calls.clear()
            r = ex.execute(
                ActionProposal(
                    id=f"p_{action_type.value}",
                    action_type=action_type,
                    tier=PermissionTier.LOW_IMPACT,
                    payload=json.dumps(payload),
                    label=action_type.value,
                    target_window=chrome,
                    requires_approval=False,
                ),
                approved=True,
                session_id="s1",
            )
            assert r.ok, r.error
            assert focused_calls == [1001], f"{action_type} did not auto-focus"
    finally:
        store.close()

    # 4. If focus fails for PRESS_KEY or TYPE_TEXT -> returns focus_failed and NEVER fires input!
    fail_focus_calls: list[int] = []
    ex_fail, store_fail, ptr_fail = _make_exec(
        tmp_path / "fail",
        win=chrome,
        foreground_hwnd_fn=lambda: 9999,
        focus_hwnd_fn=lambda h: (fail_focus_calls.append(h), False)[1],
    )
    try:
        res_key = ex_fail.execute(
            ActionProposal(
                id="pf1",
                action_type=ActionType.PRESS_KEY,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"keys": "Ctrl+T"}),
                label="new tab",
                target_window=chrome,
                requires_approval=False,
            ),
            approved=True,
            session_id="s1",
        )
        assert res_key.ok is False
        assert res_key.decision == "focus_failed"
        assert "1001" in (res_key.error or "")
        assert ptr_fail.events == []

        res_type = ex_fail.execute(
            ActionProposal(
                id="pf2",
                action_type=ActionType.TYPE_TEXT,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"text": "hello"}),
                label="type",
                target_window=chrome,
                requires_approval=False,
            ),
            approved=True,
            session_id="s1",
        )
        assert res_type.ok is False
        assert res_type.decision == "focus_failed"
        assert ptr_fail.events == []
        assert fail_focus_calls == [1001, 1001]
    finally:
        store_fail.close()


# ------------------------------------------------ 5. Tier 3 WINDOW_CONTROL & BROWSER_* ---


class _PermissivePolicyStub:
    """Allows dispatching Tier 3 action strings cleanly even before Lane 2 adds enum/policy entries."""

    def __init__(self, inner: ActionPolicy) -> None:
        self._privacy = inner._privacy
        self._settings = inner._settings

    def evaluate(self, proposal: Any) -> PolicyDecision:
        return PolicyDecision(
            allowed=True,
            tier=proposal.tier,
            requires_approval=False,
            reason="stub_allowed",
        )


def test_tier3_window_control_and_browser_cdp_dispatch_lazy_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = WindowInfo(hwnd=5050, process_name="chrome.exe", title="Docs", rect=(0, 0, 1280, 720))
    ex, store, _ = _make_exec(tmp_path, win=win)
    ex._policy = _PermissivePolicyStub(ex._policy)  # type: ignore[assignment]

    # 1. WINDOW_CONTROL dispatch
    wc_calls: list[tuple[str, str | None, int | None]] = []

    def fake_window_control(op: str, target: str | None = None, *, hwnd: int | None = None) -> tuple[bool, str, str | None]:
        wc_calls.append((op, target, hwnd))
        return True, f"Window {op} applied to {target or hwnd}", None

    monkeypatch.setattr(executor_mod, "window_control_action", fake_window_control, raising=False)

    fake_prop_wc = types.SimpleNamespace(
        id="wc1",
        action_type=types.SimpleNamespace(value="window_control"),
        tier=PermissionTier.LOW_IMPACT,
        payload=json.dumps({"op": "snap_left", "target": "chrome"}),
        label="snap left",
        target_window=win,
        working_dir=None,
        requires_approval=False,
    )
    res_wc = ex.execute(fake_prop_wc, approved=True, session_id="s1")  # type: ignore[arg-type]
    assert res_wc.ok and "snap_left" in res_wc.output
    assert wc_calls == [("snap_left", "chrome", None)]

    # 2. BROWSER_* dispatch via lazy-imported ima.actions.browser_cdp
    cdp_calls: list[tuple[str, Any]] = []
    fake_cdp = types.ModuleType("ima.actions.browser_cdp")

    def browser_tabs(action: str = "list", tab_id: str | None = None, url: str | None = None, port: int = 9222):
        cdp_calls.append(("browser_tabs", (action, tab_id, url, port)))
        return True, "0: [t1] Docs (https://docs.example.com)", None

    def browser_navigate(url: str, tab_id: str | None = None, port: int = 9222):
        cdp_calls.append(("browser_navigate", (url, tab_id, port)))
        return True, f"Navigated to {url}", None

    def browser_read_dom(tab_id: str | None = None, max_elements: int = 60, max_text_chars: int = 2400, port: int = 9222):
        cdp_calls.append(("browser_read_dom", (tab_id, max_elements, max_text_chars, port)))
        return True, '[d1] button "New Tab" token=sk-1234567890abcdefXYZ', None

    def browser_act(action: str, selector_or_id: str, value: str = "", tab_id: str | None = None, port: int = 9222):
        cdp_calls.append(("browser_act", (action, selector_or_id, value, tab_id, port)))
        if selector_or_id == "pw_field":
            return False, "", "blocked_password: refused password input"
        return True, f"Executed {action} on {selector_or_id}", None

    fake_cdp.browser_tabs = browser_tabs  # type: ignore[attr-defined]
    fake_cdp.browser_navigate = browser_navigate  # type: ignore[attr-defined]
    fake_cdp.browser_read_dom = browser_read_dom  # type: ignore[attr-defined]
    fake_cdp.browser_act = browser_act  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ima.actions.browser_cdp", fake_cdp)

    try:
        p_tabs = types.SimpleNamespace(
            id="bt1",
            action_type=types.SimpleNamespace(value="browser_tabs"),
            tier=PermissionTier.READ_ONLY,
            payload=json.dumps({"action": "list"}),
            label="list tabs",
            target_window=win,
            working_dir=None,
            requires_approval=False,
        )
        r_tabs = ex.execute(p_tabs, approved=True, session_id="s1")  # type: ignore[arg-type]
        assert r_tabs.ok and r_tabs.decision == "auto_read"
        assert "Docs" in r_tabs.output

        p_nav = types.SimpleNamespace(
            id="bn1",
            action_type=types.SimpleNamespace(value="browser_navigate"),
            tier=PermissionTier.STATE_CHANGING,
            payload=json.dumps({"url": "https://example.org", "tab_id": "t1"}),
            label="nav",
            target_window=win,
            working_dir=None,
            requires_approval=False,
        )
        r_nav = ex.execute(p_nav, approved=True, session_id="s1")  # type: ignore[arg-type]
        assert r_nav.ok and "https://example.org" in r_nav.output

        p_dom = types.SimpleNamespace(
            id="bd1",
            action_type=types.SimpleNamespace(value="browser_read_dom"),
            tier=PermissionTier.READ_ONLY,
            payload=json.dumps({"max_elements": 30, "max_text_chars": 1200}),
            label="read dom",
            target_window=win,
            working_dir=None,
            requires_approval=False,
        )
        r_dom = ex.execute(p_dom, approved=True, session_id="s1")  # type: ignore[arg-type]
        assert r_dom.ok and r_dom.decision == "auto_read"
        assert "sk-1234567890abcdefXYZ" not in r_dom.output
        assert "[REDACTED]" in r_dom.output

        p_act = types.SimpleNamespace(
            id="ba1",
            action_type=types.SimpleNamespace(value="browser_act"),
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"action": "click", "selector_or_id": "d1"}),
            label="click d1",
            target_window=win,
            working_dir=None,
            requires_approval=False,
        )
        r_act = ex.execute(p_act, approved=True, session_id="s1")  # type: ignore[arg-type]
        assert r_act.ok and "d1" in r_act.output

        p_act_pw = types.SimpleNamespace(
            id="ba2",
            action_type=types.SimpleNamespace(value="browser_act"),
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"action": "fill", "selector_or_id": "pw_field", "value": "secret"}),
            label="fill pw",
            target_window=win,
            working_dir=None,
            requires_approval=False,
        )
        r_act_pw = ex.execute(p_act_pw, approved=True, session_id="s1")  # type: ignore[arg-type]
        assert r_act_pw.ok is False and r_act_pw.decision == "blocked_password"
    finally:
        store.close()


# ------------------------------------------------ 6. Runaway recursive shell guard ---


def test_shell_unbounded_recursive_scan_guard_caps_and_advises_depth_or_search_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pure helper checks
    t_broad, hint_broad = _shell_timeout_and_hint(
        r"Get-ChildItem -Path C:\Users\iwank -Recurse -Filter *.pdf", 15.0
    )
    assert t_broad == 8.0
    assert hint_broad is not None and "-Depth 3" in hint_broad and "search_files" in hint_broad

    t_safe, hint_safe = _shell_timeout_and_hint(
        r"Get-ChildItem -Path C:\Users\iwank -Recurse -Depth 2", 15.0
    )
    assert t_safe == 15.0 and hint_safe is None

    t_normal, hint_normal = _shell_timeout_and_hint("Start-Sleep -Seconds 30", 15.0)
    assert t_normal == 15.0 and hint_normal is None

    # End-to-end persistent shell timeout returns actionable guidance
    seen_timeouts: list[float] = []

    class _TimeoutSession:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, command: str, *, working_dir: str | None = None, timeout_s: float = 15.0):
            seen_timeouts.append(timeout_s)
            return -1, "", "", True

        def kill_active(self) -> None:
            pass

    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _TimeoutSession)
    win = WindowInfo(hwnd=1, process_name="notepad.exe", title="t", rect=(0, 0, 800, 600))
    ex, store, _ = _make_exec(tmp_path, win=win, shell_timeout_seconds=15.0)
    try:
        res = ex.execute(
            ActionProposal(
                id="sh1",
                action_type=ActionType.RUN_SHELL_COMMAND,
                tier=PermissionTier.STATE_CHANGING,
                payload=r"Get-ChildItem -Path C:\Users\iwank -Recurse -Filter *.pdf",
                label="scan",
                working_dir=str(tmp_path),
                requires_approval=False,
            ),
            approved=True,
            session_id="s1",
        )
        assert res.ok is False and res.decision == "timeout"
        assert seen_timeouts == [8.0]
        assert "-Depth 3" in (res.error or "")
        assert "search_files" in (res.error or "")
    finally:
        store.close()
