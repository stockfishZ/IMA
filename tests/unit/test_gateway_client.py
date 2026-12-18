"""Gateway client (httpx.MockTransport) + SessionMonitor tests (Review Focus #4: tunnel disconnect)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from ima.client.gateway_client import (
    GatewayAuthError,
    GatewayClient,
    GatewayConfigError,
    GatewayUnavailableError,
    validate_gateway_url,
)
from ima.client.session_monitor import SessionMonitor
from ima.config import ImaSettings
from ima.models import GatewayHealth

URL = "https://abc.trycloudflare.com"
TOKEN = "tok_" + "x" * 40

HEALTH = {
    "status": "ok",
    "gpu": "NVIDIA L4",
    "vram_free_mb": 6420,
    "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct",
    "stt_model": "large-v3-turbo",
    "context_limit": 32768,
}


def _settings(url: str = URL, token: str = TOKEN) -> ImaSettings:
    return ImaSettings(gateway_url=url, gateway_token=token)


def _client(handler, url: str = URL, token: str = TOKEN) -> GatewayClient:
    return GatewayClient(_settings(url, token), transport=httpx.MockTransport(handler))


def _sse(*events: dict | str) -> bytes:
    out = b""
    for e in events:
        payload = e if isinstance(e, str) else json.dumps(e)
        out += f"data: {payload}\n\n".encode()
    return out


def _delta(text: str) -> dict:
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


async def _collect(agen) -> list[dict]:
    return [e async for e in agen]


# ------------------------------------------------------------------ TLS ---


@pytest.mark.parametrize(
    "url",
    ["https://abc.trycloudflare.com", "https://x.ngrok.app/", "http://127.0.0.1:8000", "http://localhost:8000/", "https://127.0.0.1"],
)
def test_validate_accepts_https_and_local_http(url: str) -> None:
    assert validate_gateway_url(url).startswith(("https://", "http://"))
    assert not validate_gateway_url(url).endswith("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://abc.trycloudflare.com",
        "http://192.168.1.5:8000",
        "http://127.0.0.1.evil.com",
        "http://localhost.evil.com",
        "ftp://x.com",
        "abc.trycloudflare.com",
        "https://",
        "",
        "http://user@127.0.0.1@evil.com",
    ],
)
def test_validate_rejects_insecure_or_malformed(url: str) -> None:
    with pytest.raises(GatewayConfigError):
        validate_gateway_url(url)


def test_client_requires_token_and_valid_url() -> None:
    with pytest.raises(GatewayConfigError):
        GatewayClient(_settings(token=""))
    with pytest.raises(GatewayConfigError):
        GatewayClient(_settings(url="http://evil.example.com"))


# --------------------------------------------------------------- health ---


async def test_health_sends_bearer_and_parses() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=HEALTH)

    c = _client(handler)
    health = await c.check_health()
    assert isinstance(health, GatewayHealth) and health.gpu == "NVIDIA L4"
    assert seen[0].url == httpx.URL(URL + "/health")
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"
    await c.aclose()


async def test_health_auth_failure_maps_to_auth_error() -> None:
    c = _client(lambda r: httpx.Response(401, json={"detail": "nope"}))
    with pytest.raises(GatewayAuthError) as exc:
        await c.check_health()
    assert TOKEN not in str(exc.value)
    await c.aclose()


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_health_tunnel_down_maps_to_unavailable(status: int) -> None:
    c = _client(lambda r: httpx.Response(status, text="Bad gateway"))
    with pytest.raises(GatewayUnavailableError) as exc:
        await c.check_health()
    assert exc.value.status_code == status and exc.value.retryable
    await c.aclose()


async def test_health_connect_error_and_timeout_mapped() -> None:
    def boom(req):
        raise httpx.ConnectError("tunnel gone")

    def slow(req):
        raise httpx.ReadTimeout("slow")

    for handler, kind in ((boom, "unreachable"), (slow, "timeout")):
        c = _client(handler)
        with pytest.raises(GatewayUnavailableError) as exc:
            await c.check_health()
        assert exc.value.kind == kind
        await c.aclose()


async def test_health_malformed_body_is_bad_response() -> None:
    c = _client(lambda r: httpx.Response(200, json={"hello": "world"}))
    with pytest.raises(Exception) as exc:
        await c.check_health()
    assert getattr(exc.value, "kind", "") == "bad_response"
    await c.aclose()


async def test_redirects_are_not_followed_so_token_never_leaks() -> None:
    hits: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hits.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://evil.example.com/health"})

    c = _client(handler)
    with pytest.raises(Exception):
        await c.check_health()
    assert hits == [URL + "/health"]
    await c.aclose()


# ---------------------------------------------------------- transcription ---


async def test_transcribe_multipart_and_auth() -> None:
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["auth"] = req.headers["Authorization"]
        captured["ct"] = req.headers["content-type"]
        captured["body"] = req.content
        captured["url"] = str(req.url)
        return httpx.Response(200, json={"text": " bump R2 to 47k ", "duration_ms": 210})

    c = _client(handler)
    text = await c.transcribe(b"RIFFfakewav", prompt="LTspice, DigiKey")
    assert text == "bump R2 to 47k"
    assert captured["url"] == URL + "/v1/audio/transcriptions"
    assert captured["auth"] == f"Bearer {TOKEN}"
    assert captured["ct"].startswith("multipart/form-data")
    body = captured["body"]
    assert b"RIFFfakewav" in body and b'name="file"' in body and b"LTspice, DigiKey" in body
    assert b'name="language"' in body
    await c.aclose()


async def test_transcribe_server_error_is_mapped() -> None:
    c = _client(lambda r: httpx.Response(503, text="down"))
    with pytest.raises(GatewayUnavailableError):
        await c.transcribe(b"x")
    await c.aclose()


# ------------------------------------------------------------------ SSE ---


async def test_stream_chat_parses_deltas_and_done() -> None:
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["auth"] = req.headers["Authorization"]
        captured["body"] = json.loads(req.content)
        body = _sse(
            _delta("Bumping "),
            ": keep-alive comment",
            _delta("R2 to 47k"),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"total_tokens": 9}},
            "[DONE]",
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    c = _client(handler)
    events = await _collect(c.stream_chat([{"role": "user", "content": "hi"}]))
    deltas = [e["content"] for e in events if e["type"] == "delta"]
    assert "".join(deltas) == "Bumping R2 to 47k"
    assert events[-1]["type"] == "done" and events[-1]["finish_reason"] == "stop"
    assert captured["auth"] == f"Bearer {TOKEN}"
    assert captured["body"]["stream"] is True and captured["body"]["messages"][0]["content"] == "hi"
    assert "tools" not in captured["body"]
    await c.aclose()


async def test_stream_chat_assembles_tool_calls() -> None:
    def tc(index, id=None, name=None, args=""):
        fn = {}
        if name:
            fn["name"] = name
        fn["arguments"] = args
        d = {"index": index, "function": fn}
        if id:
            d["id"] = id
        return {"choices": [{"index": 0, "delta": {"tool_calls": [d]}, "finish_reason": None}]}

    body = _sse(
        tc(0, "call_1", "paste_to_active_window", '{"payload": ".param '),
        tc(0, args='R2=47k"}'),
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        "[DONE]",
    )
    c = _client(lambda r: httpx.Response(200, content=body))
    tools = [{"type": "function", "function": {"name": "paste_to_active_window", "parameters": {}}}]
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}], tools=tools))
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "paste_to_active_window"
    assert calls[0]["arguments"] == {"payload": ".param R2=47k"}
    assert calls[0]["id"] == "call_1"
    await c.aclose()


async def test_stream_chat_tool_call_with_invalid_json_yields_error_event() -> None:
    body = _sse(
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c", "function": {"name": "open_url", "arguments": '{"url": '}}]}}]},
        "[DONE]",
    )
    c = _client(lambda r: httpx.Response(200, content=body))
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    assert any(e["type"] == "error" and e["kind"] == "bad_tool_call" for e in events)
    await c.aclose()


@pytest.mark.parametrize("status,kind", [(502, "unavailable"), (503, "unavailable"), (401, "auth"), (500, "server")])
async def test_stream_chat_http_errors_become_error_events_not_exceptions(status: int, kind: str) -> None:
    c = _client(lambda r: httpx.Response(status, text="boom"))
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    assert len(events) == 1
    assert events[0]["type"] == "error" and events[0]["kind"] == kind and events[0]["status"] == status
    assert events[0]["retryable"] is (kind == "unavailable")
    assert TOKEN not in json.dumps(events[0])
    await c.aclose()


class _DropAfterFirstChunk(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield _sse(_delta("partial "))
        raise httpx.RemoteProtocolError("tunnel dropped mid-stream")

    async def aclose(self) -> None:
        pass


async def test_stream_chat_mid_stream_disconnect_keeps_partial_and_reports_error() -> None:
    c = _client(lambda r: httpx.Response(200, stream=_DropAfterFirstChunk()))
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    assert events[0] == {"type": "delta", "content": "partial "}
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "stream_interrupted"
    assert events[-1]["retryable"] is True
    await c.aclose()


async def test_stream_chat_connect_error_and_timeout_are_events() -> None:
    def boom(req):
        raise httpx.ConnectError("gone")

    def slow(req):
        raise httpx.ReadTimeout("slow")

    for handler, kind in ((boom, "unreachable"), (slow, "timeout")):
        c = _client(handler)
        events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
        assert [e["type"] for e in events] == ["error"] and events[0]["kind"] == kind
        await c.aclose()


async def test_stream_chat_skips_garbage_lines() -> None:
    body = b"event: ping\n\ndata: not-json\n\n" + _sse(_delta("ok"), "[DONE]")
    c = _client(lambda r: httpx.Response(200, content=body))
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    assert [e["content"] for e in events if e["type"] == "delta"] == ["ok"]
    await c.aclose()


async def test_abort_stops_stream_with_aborted_event() -> None:
    gate = asyncio.Event()

    class Hang(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse(_delta("first "))
            await gate.wait()  # never set: simulates stalled tunnel
            yield _sse("[DONE]")

        async def aclose(self) -> None:
            gate.set()

    c = _client(lambda r: httpx.Response(200, stream=Hang()))
    events: list[dict] = []

    async def run():
        async for e in c.stream_chat([{"role": "user", "content": "x"}]):
            events.append(e)
            if e["type"] == "delta":
                c.abort()

    await asyncio.wait_for(run(), 5)
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "aborted"
    await c.aclose()


# -------------------------------------------------------- session monitor ---


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _monitor(client, clock, **cb):
    s = ImaSettings(gateway_url=URL, gateway_token=TOKEN)
    return SessionMonitor(client, s, clock=clock, **cb)


async def test_monitor_idle_warning_after_20_minutes_fires_once_and_resets() -> None:
    clock = FakeClock()
    warned: list[int] = []
    m = _monitor(None, clock, on_idle_warning=lambda mins: warned.append(mins))
    m.begin_session()
    clock.t += 19 * 60 + 59
    assert m.check_idle() is False
    clock.t += 2
    assert m.check_idle() is True and warned == [20]
    clock.t += 600
    assert m.check_idle() is False and warned == [20]  # no nagging
    m.record_activity()
    clock.t += 21 * 60
    assert m.check_idle() is True and warned == [20, 20]


async def test_monitor_uptime_formatting() -> None:
    clock = FakeClock()
    m = _monitor(None, clock)
    m.begin_session()
    clock.t += 3600 + 5 * 60 + 9
    assert m.uptime_seconds() == 3909
    assert m.uptime_hhmm() == "01:05"


async def test_monitor_poll_reports_connection_state_transitions() -> None:
    clock = FakeClock()
    state = {"up": True}

    def handler(req):
        return httpx.Response(200, json=HEALTH) if state["up"] else httpx.Response(502, text="x")

    client = _client(handler)
    seen: list[tuple[bool, str | None]] = []
    m = _monitor(client, clock, on_health=lambda ok, h: seen.append((ok, h.gpu if h else None)))
    assert await m.poll_once() is True
    state["up"] = False
    assert await m.poll_once() is False
    assert seen == [(True, "NVIDIA L4"), (False, None)]
    assert m.connected is False
    await client.aclose()


async def test_monitor_start_stop_background_loop() -> None:
    clock = FakeClock()
    client = _client(lambda r: httpx.Response(200, json=HEALTH))
    polls: list[bool] = []
    s = ImaSettings(gateway_url=URL, gateway_token=TOKEN, health_poll_seconds=30)
    m = SessionMonitor(client, s, clock=clock, on_health=lambda ok, h: polls.append(ok), poll_interval_override=0.01)
    m.start()
    for _ in range(100):
        if len(polls) >= 2:
            break
        await asyncio.sleep(0.01)
    m.stop()
    await asyncio.sleep(0.02)
    assert len(polls) >= 2 and not m.running
    await client.aclose()


async def test_transcribe_500_surfaces_detail_without_leaking_token() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"detail": f"Transcription failed: bad av token={TOKEN}"},
        )

    c = _client(handler)
    with pytest.raises(GatewayUnavailableError) as exc:
        await c.transcribe(b"RIFFfakewav")
    msg = str(exc.value)
    assert "Unexpected gateway HTTP 500: Transcription failed: bad av" in msg
    assert "[REDACTED]" in msg
    assert TOKEN not in msg
    await c.aclose()


async def test_stream_chat_400_surfaces_detail_without_leaking_token() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": f'"auto" tool choice requires --enable-auto-tool-choice token={TOKEN}'
                }
            },
        )

    c = _client(handler)
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    assert len(events) == 1
    ev = events[0]
    assert ev["type"] == "error" and ev["kind"] == "client" and ev["status"] == 400
    assert 'Gateway returned HTTP 400: "auto" tool choice requires --enable-auto-tool-choice' in ev["message"]
    assert "[REDACTED]" in ev["message"]
    assert TOKEN not in json.dumps(ev)
    await c.aclose()


async def test_pinggy_header_and_stream_error_and_redirect_handling() -> None:
    seen_headers: list[dict[str, str]] = []

    def err_stream_handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(req.headers))
        body = _sse(
            _delta("half "),
            {"error": {"message": f"upstream dropped token={TOKEN}", "type": "bad_gateway"}},
            "[DONE]",
        )
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    c = _client(err_stream_handler)
    events = await _collect(c.stream_chat([{"role": "user", "content": "hi"}]))
    assert seen_headers[0].get("x-pinggy-no-screen") == "1"
    assert seen_headers[0].get("ngrok-skip-browser-warning") == "1"
    assert events[0] == {"type": "delta", "content": "half "}
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "gateway"
    assert "[REDACTED]" in events[-1]["message"]
    assert TOKEN not in events[-1]["message"]
    assert not any(e["type"] == "done" for e in events)
    await c.aclose()

    redir = _client(lambda r: httpx.Response(302, headers={"location": "https://other.example"}))
    revents = await _collect(redir.stream_chat([{"role": "user", "content": "hi"}]))
    assert revents[0]["type"] == "error" and revents[0]["kind"] == "redirect"
    await redir.aclose()


async def test_stream_chat_repeated_tool_name_chunk_not_duplicated() -> None:
    body = _sse(
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "open_url", "arguments": '{"url":'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "open_url", "arguments": '"https://example.com"}'}}]}}]},
        "[DONE]",
    )
    c = _client(lambda r: httpx.Response(200, content=body))
    events = await _collect(c.stream_chat([{"role": "user", "content": "x"}]))
    calls = [e for e in events if e["type"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "open_url"
    await c.aclose()


async def test_session_monitor_waits_for_health_and_survives_callback_error() -> None:
    clock = FakeClock()
    ok_calls = 0

    def flaky_cb(ok: bool, h) -> None:  # noqa: ANN001
        nonlocal ok_calls
        if ok:
            ok_calls += 1
            if ok_calls == 1:
                raise RuntimeError("transient ui error")

    client = _client(lambda r: httpx.Response(200, json=HEALTH))
    s = ImaSettings(gateway_url=URL, gateway_token=TOKEN, health_poll_seconds=30)
    m = SessionMonitor(None, s, clock=clock, on_health=flaky_cb, poll_interval_override=0.01)
    m.start()
    await asyncio.sleep(0.03)
    assert m.uptime_seconds() == 0  # offline: timer hasn't started burning
    m.set_client(client)
    for _ in range(50):
        if ok_calls >= 2:
            break
        await asyncio.sleep(0.01)
    m.stop()
    await asyncio.sleep(0.02)
    assert ok_calls >= 2
    assert m.connected is True
    await client.aclose()


async def test_session_monitor_records_actionable_diagnostics_for_530_and_401() -> None:
    clock = FakeClock()
    mode = {"status": 530}

    def handler(_req: httpx.Request) -> httpx.Response:
        if mode["status"] == 200:
            return httpx.Response(200, json=HEALTH)
        return httpx.Response(mode["status"], text="error")

    client = _client(handler)
    s = ImaSettings(gateway_url=URL, gateway_token=TOKEN, health_poll_seconds=30)
    m = SessionMonitor(client, s, clock=clock)

    assert await m.poll_once() is False
    assert m.last_error_code == 530
    assert "530" in m.last_error and "Ctrl+F9" in m.last_error

    mode["status"] = 401
    assert await m.poll_once() is False
    assert m.last_error_code == 401
    assert "Bearer token" in m.last_error

    mode["status"] = 200
    assert await m.poll_once() is True
    assert m.last_error == ""
    assert m.last_error_code is None
    await client.aclose()
