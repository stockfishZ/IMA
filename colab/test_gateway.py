"""Smoke tests for the IMA Colab gateway (auth, /health, STT, SSE proxy)."""

from __future__ import annotations

import io
import json
import struct
import sys
import wave
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gateway_server import create_app  # noqa: E402

TOKEN = "test-token-" + "x" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeSTT:
    """Injectable stand-in for faster-whisper."""

    model_name = "large-v3-turbo"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def transcribe(self, audio: bytes, language: str | None, prompt: str | None) -> str:
        self.calls.append({"size": len(audio), "language": language, "prompt": prompt})
        return "bump R2 to forty seven k"


def _wav_bytes(seconds: float = 0.1, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(rate * seconds))
    return buf.getvalue()


def _gpu() -> dict:
    return {"gpu": "NVIDIA L4", "vram_free_mb": 6420}


def _vlm_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    assert request.url.path == "/v1/chat/completions"
    if body.get("stream"):
        chunks = [
            {"choices": [{"delta": {"content": "Hello"}}]},
            {"choices": [{"delta": {"content": " world"}}]},
        ]
        payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        raw = payload.encode()

        class _Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                # Split mid-event to prove the relay is byte-transparent.
                yield raw[:20]
                yield raw[20:]

        return httpx.Response(
            200,
            stream=_Stream(),
            headers={"content-type": "text/event-stream"},
        )
    return httpx.Response(
        200,
        json={
            "id": "x",
            "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": "Hello world"}}],
        },
    )


@pytest.fixture()
def stt() -> FakeSTT:
    return FakeSTT()


@pytest.fixture()
def client(stt: FakeSTT):
    app = create_app(
        TOKEN,
        vlm_base_url="http://vlm.test/v1",
        vlm_model="Qwen/Qwen2.5-VL-7B-Instruct",
        stt_engine=stt,
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(_vlm_handler),
    )
    with TestClient(app) as c:
        yield c


# --- auth -----------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/health"),
        ("post", "/v1/audio/transcriptions"),
        ("post", "/v1/chat/completions"),
    ],
)
def test_missing_token_is_401(client: TestClient, method: str, path: str) -> None:
    r = getattr(client, method)(path)
    assert r.status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        "Bearer wrong-token",
        "Basic " + TOKEN,
        TOKEN,
        "Bearer ",
        "Bearer " + TOKEN + "x",
    ],
)
def test_bad_token_is_401(client: TestClient, header: str) -> None:
    r = client.get("/health", headers={"Authorization": header})
    assert r.status_code == 401


def test_token_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    import gateway_server

    seen: list[tuple] = []
    real = gateway_server.secrets.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(gateway_server.secrets, "compare_digest", spy)
    app = create_app(TOKEN, gpu_info_fn=_gpu, stt_engine=FakeSTT())
    with TestClient(app) as c:
        c.get("/health", headers=AUTH)
    assert seen, "secrets.compare_digest must be used for Bearer auth"


# --- health ---------------------------------------------------------------


def test_health_matches_gateway_health_schema(client: TestClient) -> None:
    from ima.models import GatewayHealth

    r = client.get("/health", headers=AUTH)
    assert r.status_code == 200
    h = GatewayHealth(**r.json())
    assert h.status == "ok"
    assert h.gpu == "NVIDIA L4"
    assert h.vram_free_mb == 6420
    assert h.vlm_model == "Qwen/Qwen2.5-VL-7B-Instruct"
    assert h.stt_model == "large-v3-turbo"
    assert h.context_limit > 0


# --- transcription --------------------------------------------------------


def test_transcription_returns_text_and_duration(client: TestClient, stt: FakeSTT) -> None:
    r = client.post(
        "/v1/audio/transcriptions",
        headers=AUTH,
        files={"file": ("rec.wav", _wav_bytes(), "audio/wav")},
        data={"language": "en", "prompt": "LTspice, MOSFET"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["text"] == "bump R2 to forty seven k"
    assert isinstance(body["duration_ms"], int) and body["duration_ms"] >= 0
    assert stt.calls[0]["language"] == "en"
    assert stt.calls[0]["prompt"] == "LTspice, MOSFET"
    assert stt.calls[0]["size"] > 44


def test_transcription_without_file_is_422(client: TestClient) -> None:
    r = client.post("/v1/audio/transcriptions", headers=AUTH, data={"language": "en"})
    assert r.status_code == 422


def test_transcription_empty_file_is_400(client: TestClient) -> None:
    r = client.post(
        "/v1/audio/transcriptions",
        headers=AUTH,
        files={"file": ("rec.wav", b"", "audio/wav")},
    )
    assert r.status_code == 400


# --- chat proxy -----------------------------------------------------------

_MSG = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is R2?"},
            {"type": "image_url", "image_url": {"url": "data:image/webp;base64,AAAA"}},
        ],
    }
]


def test_chat_json_proxy(client: TestClient) -> None:
    r = client.post(
        "/v1/chat/completions",
        headers=AUTH,
        json={"model": "ignored", "messages": _MSG, "max_tokens": 32},
    )
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "Hello world"


def test_chat_streaming_sse_proxy(client: TestClient) -> None:
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=AUTH,
        json={"model": "m", "messages": _MSG, "stream": True},
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [ln for ln in r.iter_lines() if ln.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    deltas = [
        json.loads(ln[6:])["choices"][0]["delta"]["content"] for ln in lines[:-1]
    ]
    assert "".join(deltas) == "Hello world"


def test_chat_defaults_model_when_missing() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": []})

    app = create_app(
        TOKEN,
        vlm_model="my/model",
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers=AUTH, json={"messages": _MSG})
    assert r.status_code == 200
    assert captured["model"] == "my/model"


def test_chat_upstream_error_status_is_propagated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "loading"})

    app = create_app(
        TOKEN,
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as c:
        for stream in (False, True):
            r = c.post(
                "/v1/chat/completions",
                headers=AUTH,
                json={"messages": _MSG, "stream": stream},
            )
            assert r.status_code == 503


def test_chat_backend_down_is_502() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    app = create_app(
        TOKEN,
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as c:
        for stream in (False, True):
            r = c.post(
                "/v1/chat/completions",
                headers=AUTH,
                json={"messages": _MSG, "stream": stream},
            )
            assert r.status_code == 502


def test_chat_invalid_json_is_400(client: TestClient) -> None:
    r = client.post(
        "/v1/chat/completions",
        headers={**AUTH, "content-type": "application/json"},
        content=b"{not json",
    )
    assert r.status_code == 400
