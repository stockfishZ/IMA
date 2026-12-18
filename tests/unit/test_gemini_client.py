"""Unit tests for Google Gemini Cloud client (httpx.MockTransport)."""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

import ima.client.gemini_client as gemini_mod
from ima.client.gateway_client import (
    GatewayAuthError,
    GatewayBadResponseError,
    GatewayUnavailableError,
)
from ima.client.gemini_client import (
    GEMINI_BASE_URL,
    GeminiClient,
    _sanitize_schema,
    _thinking_config_for_model,
    _translate_messages,
    _translate_tools,
)
from ima.client.session_monitor import SessionMonitor
from ima.config import ImaSettings
from ima.models import GatewayHealth
from ima.security.egress import EgressError, EgressPolicy
from ima.ui.guide_grammar import ANNOTATE_SCREEN_TOOL_SCHEMA

API_KEY = "AIzaSyFakeGeminiTestKey1234567890abcdef"


def _sse(*events: dict | str) -> bytes:
    out = b""
    for ev in events:
        payload = ev if isinstance(ev, str) else json.dumps(ev)
        out += f"data: {payload}\n\n".encode("utf-8")
    return out


async def _collect(agen) -> list[dict]:
    return [ev async for ev in agen]


@pytest.fixture
def instant_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []

    async def fake_sleep(self: GeminiClient, delay: float) -> bool:
        sleeps.append(delay)
        return not self.is_aborted

    monkeypatch.setattr(GeminiClient, "_sleep_unless_aborted", fake_sleep)
    return sleeps


# --------------------------------------------------------- auth & config ---


def test_api_key_resolution_priority_and_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    with pytest.raises(GatewayAuthError, match="GEMINI_API_KEY"):
        GeminiClient("")

    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaSyGoogleFallbackKey12345678901234")
    c_google = GeminiClient()
    assert c_google.base_url == GEMINI_BASE_URL
    assert c_google.model == "gemini-3.5-flash-lite"
    assert c_google.stt_model == "gemini-3.5-flash-lite"
    assert c_google.is_aborted is False

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyGeminiPreferredKey1234567890123")
    c_gemini = GeminiClient()
    assert c_gemini._api_key == "AIzaSyGeminiPreferredKey1234567890123"

    c_explicit = GeminiClient(API_KEY)
    assert c_explicit._api_key == API_KEY


@pytest.mark.parametrize(
    ("model_name", "expected"),
    [
        ("gemini-3.5-flash-lite", {"thinkingLevel": "minimal"}),
        ("models/gemini-3.5-flash-lite", {"thinkingLevel": "minimal"}),
        ("gemini-3.1-flash-lite", {"thinkingLevel": "minimal"}),
        ("gemini-3.5-flash", {"thinkingLevel": "minimal"}),
        ("gemini-3.8-flash", {"thinkingLevel": "low"}),
        ("gemini-4-argon", {"thinkingLevel": "low"}),
        ("gemini-3.5-pro", {"thinkingLevel": "low"}),
        ("gemini-2.5-flash", {"thinkingBudget": 0}),
        ("gemini-2.5-flash-lite", {"thinkingBudget": 0}),
        ("gemini-2.0-flash", None),
        ("custom-unknown-model", None),
    ],
)
def test_thinking_config_for_model(model_name: str, expected: dict | None) -> None:
    assert _thinking_config_for_model(model_name) == expected


# ------------------------------------------------------- schema & translate ---


def test_sanitize_schema_uppercases_types_and_strips_unsupported_keys() -> None:
    raw = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "RootArgs",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "mode": {
                "type": "string",
                "default": "fast",
                "enum": ["fast", "deep"],
                "description": "Execution mode",
                "title": "Mode",
            },
            "counts": {
                "type": "array",
                "minItems": 1,
                "maxItems": 10,
                "items": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 99,
                    "default": 1,
                },
            },
            "ratio": {"type": "number", "description": "Scale"},
            "enabled": {"type": "boolean"},
            "note": {"type": ["string", "null"], "maxLength": 80},
        },
        "required": ["mode"],
    }
    clean = _sanitize_schema(raw)
    assert clean["type"] == "OBJECT"
    assert "$schema" not in clean and "title" not in clean and "additionalProperties" not in clean
    assert clean["required"] == ["mode"]
    assert clean["properties"]["mode"] == {
        "type": "STRING",
        "enum": ["fast", "deep"],
        "description": "Execution mode",
    }
    assert clean["properties"]["counts"] == {
        "type": "ARRAY",
        "items": {"type": "INTEGER"},
    }
    assert clean["properties"]["ratio"] == {"type": "NUMBER", "description": "Scale"}
    assert clean["properties"]["enabled"] == {"type": "BOOLEAN"}
    assert clean["properties"]["note"] == {"type": "STRING", "nullable": True}


def test_translate_tools_handles_annotate_screen_schema() -> None:
    translated = _translate_tools([ANNOTATE_SCREEN_TOOL_SCHEMA])
    assert translated is not None and len(translated) == 1
    decls = translated[0]["functionDeclarations"]
    assert len(decls) == 1
    decl = decls[0]
    assert decl["name"] == "annotate_screen"
    params = decl["parameters"]
    assert params["type"] == "OBJECT"
    assert "coordinate_space" not in params["properties"]
    ann_items = params["properties"]["annotations"]["items"]
    assert ann_items["type"] == "OBJECT"
    assert "maxItems" not in params["properties"]["annotations"]
    assert "minimum" not in ann_items["properties"]["step"]
    assert ann_items["properties"]["step"]["type"] == "INTEGER"
    assert ann_items["properties"]["box_2d"] == {
        "type": "ARRAY",
        "items": {"type": "INTEGER"},
        "description": ANNOTATE_SCREEN_TOOL_SCHEMA["function"]["parameters"]["properties"]["annotations"]["items"]["properties"]["box_2d"]["description"],
    }
    assert ann_items["properties"]["point_2d"]["type"] == "ARRAY"


def test_translate_messages_multimodal_tool_calls_and_function_responses() -> None:
    img_b64 = base64.b64encode(b"fake-webp-bytes").decode("ascii")
    messages = [
        {"role": "system", "content": "You are IMA."},
        {"role": "system", "content": "Be concise."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Inspect this schematic"},
                {"type": "image_url", "image_url": {"url": f"data:image/webp;base64,{img_b64}"}},
            ],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_read_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "D:/a.txt"}'},
                },
                {
                    "id": "call_list_2",
                    "type": "function",
                    "function": {"name": "list_directory", "arguments": {"path": "D:/"}},
                },
            ],
        },
        # Match ima/main.py: tool_call_id only (no explicit "name" key)
        {"role": "tool", "tool_call_id": "call_read_1", "content": "file body"},
        # Explicit name + empty id edge case
        {"role": "tool", "name": "list_directory", "tool_call_id": "", "content": "a.txt\nb.txt"},
    ]

    sys_inst, contents = _translate_messages(messages)
    assert sys_inst == {"parts": [{"text": "You are IMA.\n\nBe concise."}]}
    assert len(contents) == 3

    assert contents[0] == {
        "role": "user",
        "parts": [
            {"text": "Inspect this schematic"},
            {"inlineData": {"mimeType": "image/webp", "data": img_b64}},
        ],
    }
    assert contents[1] == {
        "role": "model",
        "parts": [
            {"functionCall": {"name": "read_file", "args": {"path": "D:/a.txt"}}},
            {"functionCall": {"name": "list_directory", "args": {"path": "D:/"}}},
        ],
    }
    assert contents[2] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "read_file",
                    "response": {"result": "file body"},
                    "id": "call_read_1",
                }
            },
            {
                "functionResponse": {
                    "name": "list_directory",
                    "response": {"result": "a.txt\nb.txt"},
                }
            },
        ],
    }


# --------------------------------------------------------------- health ---


async def test_health_sends_header_caches_result_and_works_with_session_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[httpx.Request] = []
    clock = {"t": 100.0}
    monkeypatch.setattr(gemini_mod.time, "monotonic", lambda: clock["t"])

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"name": "models/gemini-3.5-flash-lite", "inputTokenLimit": 1048576})

    client = GeminiClient(API_KEY, health_cache_ttl_s=45.0, transport=httpx.MockTransport(handler))
    try:
        h1 = await client.health()
        clock["t"] += 20.0
        h2 = await client.check_health()
        assert len(calls) == 1
        assert h1 == h2
        assert isinstance(h1, GatewayHealth)
        assert h1.status == "ok"
        assert h1.gpu == "Google Gemini Cloud"
        assert h1.vram_free_mb == 0
        assert h1.vlm_model == "gemini-3.5-flash-lite"
        assert h1.stt_model == "gemini-3.5-flash-lite"
        assert h1.context_limit == 1_000_000

        req = calls[0]
        assert str(req.url) == f"{GEMINI_BASE_URL}/models/gemini-3.5-flash-lite"
        assert "key=" not in str(req.url)
        assert req.headers["x-goog-api-key"] == API_KEY

        # Verify SessionMonitor integration
        monitor = SessionMonitor(client, ImaSettings())
        assert await monitor.poll_once() is True
        assert monitor.connected is True
        assert len(calls) == 1

        # Expire cache -> triggers fresh request
        clock["t"] += 30.0
        await client.health()
        assert len(calls) == 2
    finally:
        await client.close()


@pytest.mark.parametrize("status", [401, 403])
async def test_health_auth_failure_maps_to_gateway_auth_error_without_leak(status: int) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": f"API key not valid: {API_KEY}"}})

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GatewayAuthError) as exc:
            await client.health()
        assert API_KEY not in str(exc.value)
    finally:
        await client.aclose()


async def test_health_malformed_json_raises_bad_response() -> None:
    client = GeminiClient(
        API_KEY,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"not-json")),
    )
    try:
        with pytest.raises(GatewayBadResponseError):
            await client.health()
    finally:
        await client.close()


async def test_health_retries_on_503_then_succeeds(instant_retry_sleep: list[float]) -> None:
    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"error": {"message": f"overloaded {API_KEY}"}})
        return httpx.Response(200, json={"name": "models/gemini-2.5-flash"})

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        h = await client.health()
        assert h.status == "ok"
        assert attempts == 3
        assert instant_retry_sleep == [0.35, 0.85]
    finally:
        await client.close()


async def test_health_exhausted_503_scrubs_api_key(instant_retry_sleep: list[float]) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": f"backend down for {API_KEY}"}})

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GatewayUnavailableError) as exc:
            await client.health()
        assert exc.value.status_code == 503
        assert exc.value.retryable is True
        assert API_KEY not in str(exc.value)
        assert "[REDACTED]" in str(exc.value)
        assert instant_retry_sleep == [0.35, 0.85]
    finally:
        await client.close()


# ----------------------------------------------------------- transcribe ---


async def test_transcribe_sends_inline_wav_hints_and_strips_quotes() -> None:
    captured: dict = {}
    wav = b"RIFF\x00\x00\x00\x00WAVEfmt "

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["key"] = req.headers.get("x-goog-api-key")
        captured["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "thinking about audio"},
                                {"text": '  "Set R2 to 47k ohms." \n'},
                            ]
                        }
                    }
                ]
            },
        )

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        text = await client.transcribe(wav, language="id", prompt="LTspice, DigiKey")
        assert text == "Set R2 to 47k ohms."
        assert captured["url"] == f"{GEMINI_BASE_URL}/models/gemini-3.5-flash-lite:generateContent"
        assert captured["key"] == API_KEY
        body = captured["body"]
        assert body["generationConfig"] == {"temperature": 0.0, "thinkingConfig": {"thinkingLevel": "minimal"}}
        parts = body["contents"][0]["parts"]
        assert "id" in parts[0]["text"] and "LTspice, DigiKey" in parts[0]["text"]
        assert parts[1] == {
            "inlineData": {
                "mimeType": "audio/wav",
                "data": base64.b64encode(wav).decode("ascii"),
            }
        }
    finally:
        await client.close()


async def test_transcribe_thinking_config_varies_by_stt_model() -> None:
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(req.content)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "hello"}]}}]})

    c_pro = GeminiClient(API_KEY, stt_model="gemini-3.5-pro", transport=httpx.MockTransport(handler))
    try:
        assert await c_pro.transcribe(b"RIFFdata") == "hello"
        assert captured["body"]["generationConfig"] == {
            "temperature": 0.0,
            "thinkingConfig": {"thinkingLevel": "low"},
        }
    finally:
        await c_pro.close()

    c_unknown = GeminiClient(API_KEY, stt_model="gemini-2.0-flash", transport=httpx.MockTransport(handler))
    try:
        assert await c_unknown.transcribe(b"RIFFdata") == "hello"
        assert captured["body"]["generationConfig"] == {"temperature": 0.0}
    finally:
        await c_unknown.close()


async def test_transcribe_auth_error_maps_to_gateway_auth_error() -> None:
    client = GeminiClient(
        API_KEY,
        transport=httpx.MockTransport(lambda _r: httpx.Response(403, json={"error": {"message": API_KEY}})),
    )
    try:
        with pytest.raises(GatewayAuthError) as exc:
            await client.transcribe(b"RIFFdata")
        assert API_KEY not in str(exc.value)
    finally:
        await client.close()


# ----------------------------------------------------------- stream_chat ---


async def test_stream_chat_parses_sse_skips_thought_and_emits_tool_calls() -> None:
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["key"] = req.headers.get("x-goog-api-key")
        captured["body"] = json.loads(req.content)
        sse_body = (
            b": keep-alive\n\ndata: not-json\n\n"
            + _sse(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "secret reasoning step"},
                                    {"text": "Checking "},
                                ]
                            }
                        }
                    ]
                },
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "that file now."},
                                    {
                                        "functionCall": {
                                            "id": "fc_99",
                                            "name": "read_file",
                                            "args": {"path": "D:/Project/IMA/README.md"},
                                        }
                                    },
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"totalTokenCount": 42},
                },
            )
        )
        return httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})

    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"path": {"type": "string", "default": ""}},
                    "required": ["path"],
                },
            },
        }
    ]
    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        events = await _collect(
            client.stream_chat(
                [{"role": "system", "content": "Sys"}, {"role": "user", "content": "Read README"}],
                tools=tools,
                temperature=0.25,
                max_tokens=512,
            )
        )
        assert captured["url"] == f"{GEMINI_BASE_URL}/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse"
        assert captured["key"] == API_KEY
        assert captured["body"]["generationConfig"] == {
            "temperature": 0.25,
            "maxOutputTokens": 512,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        }
        assert captured["body"]["tools"][0]["functionDeclarations"][0]["parameters"] == {
            "type": "OBJECT",
            "properties": {"path": {"type": "STRING"}},
            "required": ["path"],
        }

        assert [e for e in events if e["type"] == "delta"] == [
            {"type": "delta", "content": "Checking "},
            {"type": "delta", "content": "that file now."},
        ]
        tool_calls = [e for e in events if e["type"] == "tool_call"]
        assert tool_calls == [
            {
                "type": "tool_call",
                "id": "fc_99",
                "name": "read_file",
                "arguments": {"path": "D:/Project/IMA/README.md"},
            }
        ]
        assert events[-1] == {
            "type": "done",
            "finish_reason": "stop",
            "usage": {"totalTokenCount": 42},
        }
    finally:
        await client.close()


async def test_stream_chat_thinking_config_for_pro_and_unknown_models() -> None:
    captured: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["body"] = json.loads(req.content)
        return httpx.Response(200, content=_sse({"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}))

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        events = await _collect(
            client.stream_chat([{"role": "user", "content": "hi"}], model="gemini-3.5-pro")
        )
        assert captured["url"] == f"{GEMINI_BASE_URL}/models/gemini-3.5-pro:streamGenerateContent?alt=sse"
        assert captured["body"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
        assert events[0] == {"type": "delta", "content": "ok"}

        await _collect(client.stream_chat([{"role": "user", "content": "hi"}], model="gemini-2.0-flash"))
        assert "thinkingConfig" not in captured["body"]["generationConfig"]
    finally:
        await client.close()


async def test_stream_chat_retries_on_503_before_first_event(instant_retry_sleep: list[float]) -> None:
    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": {"message": "try again"}})
        if attempts == 2:
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        return httpx.Response(
            200,
            content=_sse({"candidates": [{"content": {"parts": [{"text": "recovered"}]}, "finishReason": "STOP"}]}),
        )

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        events = await _collect(client.stream_chat([{"role": "user", "content": "hi"}]))
        assert attempts == 3
        assert instant_retry_sleep == [0.35, 0.85]
        assert [e for e in events if e["type"] == "delta"] == [{"type": "delta", "content": "recovered"}]
        assert events[-1]["type"] == "done"
    finally:
        await client.close()


async def test_stream_chat_does_not_retry_after_first_token_emitted(instant_retry_sleep: list[float]) -> None:
    class DropMidStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse({"candidates": [{"content": {"parts": [{"text": "partial "}]}}]})
            raise httpx.RemoteProtocolError(f"socket closed key={API_KEY}")

        async def aclose(self) -> None:
            pass

    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, stream=DropMidStream())

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        events = await _collect(client.stream_chat([{"role": "user", "content": "hi"}]))
        assert attempts == 1
        assert instant_retry_sleep == []
        assert events[0] == {"type": "delta", "content": "partial "}
        assert events[-1]["type"] == "error"
        assert events[-1]["kind"] == "stream_interrupted"
        assert API_KEY not in events[-1]["message"]
        assert "[REDACTED]" in events[-1]["message"]
    finally:
        await client.close()


async def test_stream_chat_http_errors_and_connect_errors_scrub_secrets(
    instant_retry_sleep: list[float],
) -> None:
    for status, expected_kind in ((401, "auth"), (403, "auth"), (400, "client"), (500, "server")):
        client = GeminiClient(
            API_KEY,
            transport=httpx.MockTransport(
                lambda _r, s=status: httpx.Response(s, json={"error": {"message": f"failed for {API_KEY}"}})
            ),
        )
        try:
            events = await _collect(client.stream_chat([{"role": "user", "content": "x"}]))
            assert len(events) == 1
            ev = events[0]
            assert ev["type"] == "error"
            assert ev["kind"] == expected_kind
            assert ev["status"] == status
            assert API_KEY not in json.dumps(ev)
        finally:
            await client.close()

    def boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"connect failed with {API_KEY}")

    c_conn = GeminiClient(API_KEY, transport=httpx.MockTransport(boom))
    try:
        events = await _collect(c_conn.stream_chat([{"role": "user", "content": "x"}]))
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["kind"] == "unreachable"
        assert API_KEY not in events[0]["message"]
        assert "[REDACTED]" in events[0]["message"]
    finally:
        await c_conn.close()


async def test_abort_stops_active_stream_cleanly() -> None:
    gate = asyncio.Event()

    class HangStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse({"candidates": [{"content": {"parts": [{"text": "first "}]}}]})
            await gate.wait()
            yield _sse({"candidates": [{"content": {"parts": [{"text": "never"}]}, "finishReason": "STOP"}]})

        async def aclose(self) -> None:
            gate.set()

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=HangStream())))
    events: list[dict] = []
    try:
        async def run() -> None:
            async for ev in client.stream_chat([{"role": "user", "content": "x"}]):
                events.append(ev)
                if ev["type"] == "delta":
                    client.abort()

        await asyncio.wait_for(run(), timeout=5.0)
        assert client.is_aborted is True
        assert events[0] == {"type": "delta", "content": "first "}
        assert events[-1]["type"] == "error" and events[-1]["kind"] == "aborted"
    finally:
        await client.close()


# ------------------------------------------------------- egress policy ---


async def test_egress_policy_enforcement() -> None:
    with pytest.raises(EgressError):
        GeminiClient(API_KEY, egress_policy=EgressPolicy(local_only=True))

    with pytest.raises(EgressError):
        GeminiClient(
            API_KEY,
            egress_policy=EgressPolicy(local_only=False, allowed_gateway_hosts=("other.example.com",)),
        )

    hits = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={"name": "models/gemini-2.5-flash"})

    allowed_policy = EgressPolicy(
        local_only=False,
        allowed_gateway_hosts=("generativelanguage.googleapis.com",),
    )
    client = GeminiClient(API_KEY, egress_policy=allowed_policy, transport=httpx.MockTransport(handler))
    try:
        health = await client.health()
        assert health.status == "ok" and hits == 1

        # Switching to local_only=True must block even cached health(), transcribe(), and stream_chat()
        client.set_egress_policy(EgressPolicy(local_only=True))
        with pytest.raises(EgressError):
            await client.health()
        with pytest.raises(EgressError):
            await client.transcribe(b"RIFF")
        with pytest.raises(EgressError):
            await _collect(client.stream_chat([{"role": "user", "content": "hi"}]))
        assert hits == 1
    finally:
        await client.close()


# ---------------------------------------------- thoughtSignature preservation ---


def test_translate_messages_preserves_thought_signatures_and_parallel_order() -> None:
    messages = [
        {"role": "user", "content": "Point to R2 and read config"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_0",
                    "type": "function",
                    "thought_signature": "sig-parallel-first",
                    "function": {"name": "annotate_screen", "arguments": '{"annotations": []}'},
                },
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "D:/a.txt"}'},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "Drew 1 annotation."},
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "srv_call_9",
                    "type": "function",
                    "extra_content": {"google": {"thought_signature": "sig-from-extra-content"}},
                    "function": {"name": "list_directory", "arguments": '{"path": "D:/"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "srv_call_9", "content": "README.md"},
    ]

    _sys, contents = _translate_messages(messages)
    assert contents[1] == {
        "role": "model",
        "parts": [
            {
                "functionCall": {"name": "annotate_screen", "args": {"annotations": []}},
                "thoughtSignature": "sig-parallel-first",
            },
            {
                "functionCall": {"name": "read_file", "args": {"path": "D:/a.txt"}},
            },
        ],
    }
    # Synthetic call_0 / call_1 IDs are omitted from functionResponse, while server ID srv_call_9 is preserved
    assert contents[2] == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "annotate_screen", "response": {"result": "Drew 1 annotation."}}},
            {"functionResponse": {"name": "read_file", "response": {"result": "ok"}}},
        ],
    }
    assert contents[3] == {
        "role": "model",
        "parts": [
            {
                "functionCall": {"name": "list_directory", "args": {"path": "D:/"}},
                "thoughtSignature": "sig-from-extra-content",
            }
        ],
    }
    assert contents[4] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "list_directory",
                    "response": {"result": "README.md"},
                    "id": "srv_call_9",
                }
            }
        ],
    }


async def test_stream_chat_emits_and_forwards_thought_signature_round_trip() -> None:
    bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(
                200,
                content=_sse(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "annotate_screen",
                                                "args": {"annotations": [{"kind": "point", "x": 500, "y": 500}]},
                                            },
                                            "thoughtSignature": "sig-round1-abc",
                                        }
                                    ]
                                },
                                "finishReason": "STOP",
                            }
                        ]
                    }
                ),
            )
        return httpx.Response(
            200,
            content=_sse(
                {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "Pointed to the center."}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            ),
        )

    client = GeminiClient(API_KEY, transport=httpx.MockTransport(handler))
    try:
        r1_events = await _collect(
            client.stream_chat(
                [{"role": "user", "content": "Point to the center"}],
                tools=[ANNOTATE_SCREEN_TOOL_SCHEMA],
            )
        )
        tc_events = [e for e in r1_events if e["type"] == "tool_call"]
        assert tc_events == [
            {
                "type": "tool_call",
                "id": "call_0",
                "name": "annotate_screen",
                "arguments": {"annotations": [{"kind": "point", "x": 500, "y": 500}]},
                "thought_signature": "sig-round1-abc",
            }
        ]

        r2_events = await _collect(
            client.stream_chat(
                [
                    {"role": "user", "content": "Point to the center"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": tc_events[0]["id"],
                                "type": "function",
                                "extra_content": {
                                    "google": {"thought_signature": tc_events[0]["thought_signature"]}
                                },
                                "function": {
                                    "name": "annotate_screen",
                                    "arguments": json.dumps(tc_events[0]["arguments"]),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": tc_events[0]["id"],
                        "content": "Drew 1 guide annotation(s).",
                    },
                ],
                tools=[ANNOTATE_SCREEN_TOOL_SCHEMA],
            )
        )
        assert [e for e in r2_events if e["type"] == "delta"] == [
            {"type": "delta", "content": "Pointed to the center."}
        ]
        assert bodies[1]["contents"][1] == {
            "role": "model",
            "parts": [
                {
                    "functionCall": {
                        "name": "annotate_screen",
                        "args": {"annotations": [{"kind": "point", "x": 500, "y": 500}]},
                    },
                    "thoughtSignature": "sig-round1-abc",
                }
            ],
        }
        assert bodies[1]["contents"][2] == {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "annotate_screen",
                        "response": {"result": "Drew 1 guide annotation(s)."},
                    }
                }
            ],
        }
    finally:
        await client.close()
