"""Unit tests for Phase 1 client knobs: tool_choice, reasoning_effort, sticky 400 fallback, context_limit."""

from __future__ import annotations

import json

import httpx
import pytest

from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import GeminiClient
from ima.config import ImaSettings

TOKEN = "gsk_" + "t" * 32
GEMINI_KEY = "AIzaSyPhase1TestKey1234567890abcdefgh"

SAMPLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a local file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
]


def _sse(*events: dict | str) -> bytes:
    out = b""
    for item in events:
        payload = item if isinstance(item, str) else json.dumps(item)
        out += f"data: {payload}\n\n".encode("utf-8")
    return out


def _ok_openai_sse(text: str = "ok") -> httpx.Response:
    body = _sse(
        {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    )
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def _ok_gemini_sse(text: str = "ok") -> httpx.Response:
    body = _sse(
        {
            "candidates": [
                {"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}
            ]
        }
    )
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


async def _collect(agen) -> list[dict]:
    return [ev async for ev in agen]


def _settings(url: str = "https://api.example.com/v1") -> ImaSettings:
    return ImaSettings(gateway_url=url, gateway_token=TOKEN, vlm_model="test-model")


# ----------------------------------------------------------- GatewayClient ---


async def test_gateway_tool_choice_forwarding_requires_non_empty_tools() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _ok_openai_sse()

    client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        # Non-empty tools + tool_choice="none" keeps tools in prefix and sends tool_choice="none"
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=SAMPLE_TOOLS,
                tool_choice="none",
            )
        )
        assert seen[-1]["tools"] == SAMPLE_TOOLS
        assert seen[-1]["tool_choice"] == "none"

        # Dict tool_choice is forwarded when tools are non-empty
        fn_choice = {"type": "function", "function": {"name": "read_file"}}
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=SAMPLE_TOOLS,
                tool_choice=fn_choice,
            )
        )
        assert seen[-1]["tool_choice"] == fn_choice

        # Empty/None tools suppresses tool_choice even when requested
        await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], tools=[], tool_choice="none")
        )
        assert "tool_choice" not in seen[-1]
        await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], tools=None, tool_choice="auto")
        )
        assert "tool_choice" not in seen[-1]
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("thinking_level", "expected"),
    [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("max", "high"),
        ("HIGH", "high"),
        ("off", None),
        ("none", None),
        ("minimal", None),
        ("", None),
        (None, None),
    ],
)
async def test_gateway_openai_maps_thinking_level_to_reasoning_effort(
    thinking_level: str | None,
    expected: str | None,
) -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _ok_openai_sse()

    client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                thinking_level=thinking_level,
            )
        )
        assert seen[0].get("reasoning_effort") == expected
        if expected is None:
            assert "reasoning_effort" not in seen[0]
    finally:
        await client.aclose()


async def test_gateway_explicit_reasoning_effort_overrides_and_colab_defaults() -> None:
    openai_seen: list[dict] = []

    def openai_handler(req: httpx.Request) -> httpx.Response:
        openai_seen.append(json.loads(req.content))
        return _ok_openai_sse()

    openai_client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(openai_handler),
    )
    try:
        await _collect(
            openai_client.stream_chat(
                [{"role": "user", "content": "hi"}],
                thinking_level="max",
                reasoning_effort="low",
            )
        )
        assert openai_seen[-1]["reasoning_effort"] == "low"

        await _collect(
            openai_client.stream_chat(
                [{"role": "user", "content": "hi"}],
                reasoning_effort="none",
            )
        )
        assert openai_seen[-1]["reasoning_effort"] == "none"

        await _collect(
            openai_client.stream_chat(
                [{"role": "user", "content": "hi"}],
                reasoning_effort="max",
            )
        )
        assert openai_seen[-1]["reasoning_effort"] == "max"
    finally:
        await openai_client.aclose()

    colab_seen: list[dict] = []

    def colab_handler(req: httpx.Request) -> httpx.Response:
        colab_seen.append(json.loads(req.content))
        return _ok_openai_sse()

    colab_client = GatewayClient(
        _settings("https://demo.trycloudflare.com"),
        api_mode="colab",
        transport=httpx.MockTransport(colab_handler),
    )
    try:
        # Colab omits reasoning_effort derived from thinking_level
        await _collect(
            colab_client.stream_chat(
                [{"role": "user", "content": "hi"}],
                thinking_level="high",
            )
        )
        assert "reasoning_effort" not in colab_seen[-1]
        assert colab_seen[-1]["frequency_penalty"] == 0.3

        # Explicit reasoning_effort is forwarded even on colab; Phase 0 suppresses frequency_penalty with tools
        await _collect(
            colab_client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=SAMPLE_TOOLS,
                reasoning_effort="medium",
            )
        )
        assert colab_seen[-1]["reasoning_effort"] == "medium"
        assert "frequency_penalty" not in colab_seen[-1]
    finally:
        await colab_client.aclose()


async def test_gateway_sticky_400_fallback_for_reasoning_effort() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter: 'reasoning_effort'"}},
            )
        return _ok_openai_sse("fallback-ok")

    client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        events1 = await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], thinking_level="high")
        )
        assert [e["content"] for e in events1 if e["type"] == "delta"] == ["fallback-ok"]
        assert len(seen) == 2
        assert seen[0]["reasoning_effort"] == "high"
        assert "reasoning_effort" not in seen[1]

        # Sticky: subsequent call omits reasoning_effort immediately (1 request)
        events2 = await _collect(
            client.stream_chat([{"role": "user", "content": "again"}], thinking_level="max")
        )
        assert [e["content"] for e in events2 if e["type"] == "delta"] == ["fallback-ok"]
        assert len(seen) == 3
        assert "reasoning_effort" not in seen[2]
    finally:
        await client.aclose()


async def test_gateway_sticky_400_fallback_for_tool_choice() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if "tool_choice" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unrecognized parameter tool_choice"}},
            )
        return _ok_openai_sse("tc-fallback-ok")

    client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        events1 = await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=SAMPLE_TOOLS,
                tool_choice="none",
            )
        )
        assert [e["content"] for e in events1 if e["type"] == "delta"] == ["tc-fallback-ok"]
        assert len(seen) == 2
        assert seen[0]["tool_choice"] == "none"
        assert seen[0]["tools"] == SAMPLE_TOOLS
        assert "tool_choice" not in seen[1]
        assert seen[1]["tools"] == SAMPLE_TOOLS

        # Sticky: subsequent call omits tool_choice immediately (1 request)
        events2 = await _collect(
            client.stream_chat(
                [{"role": "user", "content": "again"}],
                tools=SAMPLE_TOOLS,
                tool_choice="none",
            )
        )
        assert [e["content"] for e in events2 if e["type"] == "delta"] == ["tc-fallback-ok"]
        assert len(seen) == 3
        assert "tool_choice" not in seen[2]
        assert seen[2]["tools"] == SAMPLE_TOOLS
    finally:
        await client.aclose()


async def test_gateway_sticky_400_fallback_does_not_loop() -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={"error": {"message": "Invalid reasoning_effort and still bad"}},
        )

    client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        events = await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], thinking_level="high")
        )
        assert calls == 2
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["status"] == 400
    finally:
        await client.aclose()


async def test_gateway_context_limit_property_and_health_update() -> None:
    openai_client = GatewayClient(
        _settings(),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": [{"id": "m"}]})),
    )
    try:
        assert openai_client.context_limit == 128000
    finally:
        await openai_client.aclose()

    colab_health = {
        "status": "ok",
        "gpu": "NVIDIA L4",
        "vram_free_mb": 6420,
        "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct",
        "stt_model": "large-v3-turbo",
        "context_limit": 65536,
    }
    colab_client = GatewayClient(
        _settings("https://demo.trycloudflare.com"),
        api_mode="colab",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=colab_health)),
    )
    try:
        assert colab_client.context_limit == 32768
        await colab_client.health()
        assert colab_client.context_limit == 65536
    finally:
        await colab_client.aclose()


# ------------------------------------------------------------ GeminiClient ---


async def test_gemini_tool_choice_modes_and_default_omission() -> None:
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return _ok_gemini_sse()

    client = GeminiClient(GEMINI_KEY, transport=httpx.MockTransport(handler))
    try:
        # tool_choice=None leaves payload untouched (no toolConfig)
        await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], tools=SAMPLE_TOOLS)
        )
        assert "tools" in seen[-1]
        assert "toolConfig" not in seen[-1]

        # tool_choice="none" keeps tools in prefix and sets mode NONE
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=SAMPLE_TOOLS,
                tool_choice="none",
                thinking_level="low",
            )
        )
        assert "tools" in seen[-1]
        assert seen[-1]["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}
        assert seen[-1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}

        # auto / required / any mappings
        for raw, expected_mode in (("auto", "AUTO"), ("required", "ANY"), ("any", "ANY")):
            await _collect(
                client.stream_chat(
                    [{"role": "user", "content": "hi"}],
                    tools=SAMPLE_TOOLS,
                    tool_choice=raw,
                )
            )
            assert seen[-1]["toolConfig"] == {"functionCallingConfig": {"mode": expected_mode}}

        # Empty/None tools omits both tools and toolConfig
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=[],
                tool_choice="none",
            )
        )
        assert "tools" not in seen[-1]
        assert "toolConfig" not in seen[-1]
        await _collect(
            client.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=None,
                tool_choice="none",
            )
        )
        assert "tools" not in seen[-1]
        assert "toolConfig" not in seen[-1]
    finally:
        await client.aclose()
