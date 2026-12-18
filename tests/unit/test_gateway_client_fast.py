"""Tests for OpenAI-compatible routing, granular timeouts, retries, and abort in GatewayClient."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import ima.client.gateway_client as gw_mod
from ima.client.gateway_client import (
    GatewayAuthError,
    GatewayBadResponseError,
    GatewayClient,
    GatewayConfigError,
    GatewayUnavailableError,
)
from ima.config import ImaSettings
from ima.models import GatewayHealth

TOKEN = "gsk_" + "a" * 32


def _settings(
    url: str = "https://api.groq.com/openai/v1",
    token: str = TOKEN,
    vlm_model: str = "meta-llama/llama-4-scout-17b-16e-instruct",
) -> ImaSettings:
    return ImaSettings(gateway_url=url, gateway_token=token, vlm_model=vlm_model)


def _sse(*events: dict | str) -> bytes:
    out = b""
    for item in events:
        payload = item if isinstance(item, str) else json.dumps(item)
        out += f"data: {payload}\n\n".encode("utf-8")
    return out


async def _collect(agen) -> list[dict]:
    return [ev async for ev in agen]


# ------------------------------------------------ prefix & timeout checks ---


def test_endpoint_url_preserves_path_prefixes() -> None:
    groq = GatewayClient(
        _settings("https://api.groq.com/openai/v1/"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert groq._endpoint_url("chat/completions") == "https://api.groq.com/openai/v1/chat/completions"
    assert groq._endpoint_url("/models") == "https://api.groq.com/openai/v1/models"

    openrouter = GatewayClient(
        _settings("https://openrouter.ai/api/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert openrouter._endpoint_url("chat/completions") == "https://openrouter.ai/api/v1/chat/completions"
    assert openrouter._endpoint_url("audio/transcriptions") == "https://openrouter.ai/api/v1/audio/transcriptions"

    colab = GatewayClient(
        _settings("https://demo-tunnel.trycloudflare.com"),
        api_mode="colab",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert colab._endpoint_url("v1/chat/completions") == "https://demo-tunnel.trycloudflare.com/v1/chat/completions"
    assert colab._endpoint_url("health") == "https://demo-tunnel.trycloudflare.com/health"


def test_invalid_api_mode_and_granular_timeout() -> None:
    with pytest.raises(GatewayConfigError):
        GatewayClient(_settings(), api_mode="invalid")  # type: ignore[arg-type]

    client = GatewayClient(
        _settings(),
        timeout=75.0,
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    assert client._client.timeout == httpx.Timeout(connect=8.0, read=75.0, write=30.0, pool=8.0)


# ---------------------------------------------- openai_compatible routing ---


async def test_openai_compatible_health_uses_models_cache_and_omits_tunnel_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    now = [1000.0]
    monkeypatch.setattr(gw_mod.time, "monotonic", lambda: now[0])

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "meta-llama/llama-4-scout-17b-16e-instruct"},
                    {"id": "whisper-large-v3-turbo"},
                ],
            },
        )

    client = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        stt_model="whisper-large-v3",
        health_cache_ttl_s=45.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        h1 = await client.health()
        assert isinstance(h1, GatewayHealth)
        assert h1.status == "ok"
        assert h1.gpu == "Cloud OpenAI-Compatible API"
        assert h1.vram_free_mb == 0
        assert h1.vlm_model == "meta-llama/llama-4-scout-17b-16e-instruct"
        assert h1.stt_model == "whisper-large-v3"
        assert h1.context_limit == 128000

        assert len(seen) == 1
        assert str(seen[0].url) == "https://api.groq.com/openai/v1/models"
        assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
        assert "x-pinggy-no-screen" not in seen[0].headers
        assert "ngrok-skip-browser-warning" not in seen[0].headers
        assert seen[0].extensions.get("timeout", {}).get("read") == 8.0

        # Cached within 45s TTL (check_health alias hits same cache)
        now[0] += 20.0
        h2 = await client.check_health()
        assert h2 == h1
        assert len(seen) == 1

        # Expires after 45s TTL
        now[0] += 30.0
        h3 = await client.health()
        assert h3 == h1
        assert len(seen) == 2
    finally:
        await client.aclose()


async def test_openai_compatible_health_falls_back_to_first_model_and_rejects_bad_payload() -> None:
    client = GatewayClient(
        _settings("https://openrouter.ai/api/v1", vlm_model=""),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"data": [{"id": "qwen/qwen2.5-vl-72b-instruct"}]})
        ),
    )
    try:
        health = await client.health()
        assert health.vlm_model == "qwen/qwen2.5-vl-72b-instruct"
    finally:
        await client.aclose()

    bad = GatewayClient(
        _settings("https://openrouter.ai/api/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"unexpected": True})),
    )
    try:
        with pytest.raises(GatewayBadResponseError):
            await bad.health()
    finally:
        await bad.aclose()


async def test_openai_compatible_transcribe_sends_model_and_no_tunnel_headers() -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json={"text": " measure Vout on C3 "})

    client = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        stt_model="whisper-large-v3-turbo",
        transport=httpx.MockTransport(handler),
    )
    try:
        text = await client.transcribe(b"RIFFwave", prompt="KiCad", language="en")
        assert text == "measure Vout on C3"
        req = captured[0]
        assert str(req.url) == "https://api.groq.com/openai/v1/audio/transcriptions"
        assert "x-pinggy-no-screen" not in req.headers
        assert "ngrok-skip-browser-warning" not in req.headers
        assert b'name="model"' in req.content
        assert b"whisper-large-v3-turbo" in req.content
    finally:
        await client.aclose()


async def test_openai_compatible_stream_chat_routing_and_frequency_penalty() -> None:
    seen_reqs: list[tuple[str, dict[str, str], dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_reqs.append((str(req.url), dict(req.headers), json.loads(req.content)))
        sse = _sse(
            {"choices": [{"index": 0, "delta": {"content": "Looks good."}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            "[DONE]",
        )
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    client = GatewayClient(
        _settings("https://openrouter.ai/api/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(handler),
    )
    try:
        events = await _collect(client.stream_chat([{"role": "user", "content": "hi"}]))
        assert [e["content"] for e in events if e["type"] == "delta"] == ["Looks good."]
        url, headers, body = seen_reqs[0]
        assert url == "https://openrouter.ai/api/v1/chat/completions"
        assert "x-pinggy-no-screen" not in headers
        assert "ngrok-skip-browser-warning" not in headers
        assert "frequency_penalty" not in body

        # Explicitly supplied frequency_penalty is forwarded
        await _collect(client.stream_chat([{"role": "user", "content": "hi"}], frequency_penalty=0.15))
        assert seen_reqs[1][2]["frequency_penalty"] == 0.15
    finally:
        await client.aclose()

    # Colab mode keeps tunnel headers and default frequency_penalty=0.3
    colab_seen: list[dict] = []

    def colab_handler(req: httpx.Request) -> httpx.Response:
        colab_seen.append(json.loads(req.content))
        return httpx.Response(200, content=_sse("[DONE]"))

    colab = GatewayClient(
        _settings("https://demo.trycloudflare.com"),
        api_mode="colab",
        transport=httpx.MockTransport(colab_handler),
    )
    try:
        await _collect(colab.stream_chat([{"role": "user", "content": "hi"}]))
        assert colab_seen[0]["frequency_penalty"] == 0.3
    finally:
        await colab.aclose()


# ------------------------------------------- transient retries & abort ------


async def test_transient_retries_succeed_with_expected_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(self, delay: float, cancel_event: asyncio.Event) -> bool:  # noqa: ARG001
        sleeps.append(delay)
        return not cancel_event.is_set()

    monkeypatch.setattr(GatewayClient, "_sleep_backoff", fake_sleep)

    # 1. health(): 502 -> 503 -> 200
    h_attempts = 0

    def health_handler(req: httpx.Request) -> httpx.Response:
        nonlocal h_attempts
        h_attempts += 1
        if h_attempts == 1:
            return httpx.Response(502, text="bad gateway")
        if h_attempts == 2:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"data": [{"id": "llama-4"}]})

    c1 = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(health_handler),
    )
    try:
        health = await c1.health()
        assert health.status == "ok"
        assert h_attempts == 3
        assert sleeps == [0.35, 0.85]
    finally:
        await c1.aclose()

    # 2. transcribe(): ConnectError -> 429 -> 200
    sleeps.clear()
    t_attempts = 0

    def transcribe_handler(req: httpx.Request) -> httpx.Response:
        nonlocal t_attempts
        t_attempts += 1
        if t_attempts == 1:
            raise httpx.ConnectError("reset")
        if t_attempts == 2:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        return httpx.Response(200, json={"text": "retried ok"})

    c2 = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(transcribe_handler),
    )
    try:
        assert await c2.transcribe(b"RIFFdata") == "retried ok"
        assert t_attempts == 3
        assert sleeps == [0.35, 0.85]
    finally:
        await c2.aclose()

    # 3. stream_chat(): ReadTimeout -> 503 -> 200 SSE
    sleeps.clear()
    s_attempts = 0

    def stream_handler(req: httpx.Request) -> httpx.Response:
        nonlocal s_attempts
        s_attempts += 1
        if s_attempts == 1:
            raise httpx.ReadTimeout("slow handshake")
        if s_attempts == 2:
            return httpx.Response(503, text="busy")
        return httpx.Response(
            200,
            content=_sse({"choices": [{"delta": {"content": "Recovered"}}]}, "[DONE]"),
            headers={"content-type": "text/event-stream"},
        )

    c3 = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(stream_handler),
    )
    try:
        events = await _collect(c3.stream_chat([{"role": "user", "content": "hi"}]))
        assert [e["content"] for e in events if e["type"] == "delta"] == ["Recovered"]
        assert events[-1]["type"] == "done"
        assert s_attempts == 3
        assert sleeps == [0.35, 0.85]
    finally:
        await c3.aclose()


async def test_non_retryable_auth_and_midstream_errors_do_not_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(self, delay: float, cancel_event: asyncio.Event) -> bool:  # noqa: ARG001
        sleeps.append(delay)
        return True

    monkeypatch.setattr(GatewayClient, "_sleep_backoff", fake_sleep)

    auth_attempts = 0

    def auth_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal auth_attempts
        auth_attempts += 1
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    c = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(auth_handler),
    )
    try:
        with pytest.raises(GatewayAuthError):
            await c.health()
        assert auth_attempts == 1
        assert sleeps == []
    finally:
        await c.aclose()

    # Mid-stream ReadTimeout AFTER first delta must NOT retry
    mid_attempts = 0

    class MidStreamTimeout(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse({"choices": [{"delta": {"content": "half "}}]})
            raise httpx.ReadTimeout("stalled mid-stream")

        async def aclose(self) -> None:
            pass

    def mid_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal mid_attempts
        mid_attempts += 1
        return httpx.Response(200, stream=MidStreamTimeout())

    c2 = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(mid_handler),
    )
    try:
        events = await _collect(c2.stream_chat([{"role": "user", "content": "hi"}]))
        assert events[0] == {"type": "delta", "content": "half "}
        assert events[-1]["type"] == "error" and events[-1]["kind"] == "timeout"
        assert mid_attempts == 1
        assert sleeps == []
    finally:
        await c2.aclose()


async def test_abort_skips_retries_and_allows_subsequent_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. abort() called inside attempt 1 skips retries immediately
    stream_calls = 0
    late_calls = 0

    def abort_stream_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal stream_calls
        stream_calls += 1
        c_stream.abort()
        return httpx.Response(503, text="unavailable")

    c_stream = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(abort_stream_handler),
    )
    try:
        events = await _collect(c_stream.stream_chat([{"role": "user", "content": "hi"}]))
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["kind"] == "aborted"
        assert stream_calls == 1
    finally:
        await c_stream.aclose()

    # 2. abort() called during backoff sleep wakes immediately & skips retry in transcribe()
    t_calls = 0

    def abort_transcribe_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal t_calls
        t_calls += 1
        if t_calls == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json={"text": "ok"})

    c_tr = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(abort_transcribe_handler),
    )
    try:
        async def _abort_soon() -> None:
            await asyncio.sleep(0.03)
            c_tr.abort()

        aborter = asyncio.create_task(_abort_soon())
        with pytest.raises(GatewayUnavailableError) as exc:
            await asyncio.wait_for(c_tr.transcribe(b"RIFFdata"), timeout=0.3)
        await aborter
        assert exc.value.kind == "aborted"
        assert t_calls == 1

        # Subsequent call on the same client still retries normally
        monkeypatch.setattr(gw_mod, "_RETRY_BACKOFFS", (0.01, 0.01))
        t_calls = 0
        assert await c_tr.transcribe(b"RIFFdata") == "ok"
        assert t_calls == 2
    finally:
        await c_tr.aclose()

    # 3. abort() skips retry in health() too
    def abort_health_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal late_calls
        late_calls += 1
        c_health.abort()
        return httpx.Response(503, text="down")

    c_health = GatewayClient(
        _settings("https://api.groq.com/openai/v1"),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(abort_health_handler),
    )
    try:
        with pytest.raises(GatewayUnavailableError) as exc:
            await c_health.health()
        assert exc.value.kind == "aborted"
        assert late_calls == 1
    finally:
        await c_health.aclose()
