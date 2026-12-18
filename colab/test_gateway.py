"""Smoke tests for the IMA Colab gateway (auth, /health, STT, SSE proxy)."""

from __future__ import annotations

import io
import json
import struct
import sys
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gateway_server import (  # noqa: E402
    FasterWhisperEngine,
    _decode_wav_to_float32_16k,
    create_app,
)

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


def test_decode_wav_16k_mono_48k_stereo_and_non_wav() -> None:
    buf16 = io.BytesIO()
    with wave.open(buf16, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<h", 16384) * 1600)
    arr16 = _decode_wav_to_float32_16k(buf16.getvalue())
    assert isinstance(arr16, np.ndarray)
    assert arr16.dtype == np.float32 and arr16.ndim == 1 and len(arr16) == 1600
    assert np.all(arr16 >= -1.0) and np.all(arr16 <= 1.0)
    assert np.allclose(arr16, 0.5, atol=1e-4)

    buf48 = io.BytesIO()
    with wave.open(buf48, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        # Left=+16384 (~0.5), Right=0 -> mono mean ~0.25, 4800 frames @ 48k -> 1600 @ 16k
        w.writeframes(struct.pack("<hh", 16384, 0) * 4800)
    arr48 = _decode_wav_to_float32_16k(buf48.getvalue())
    assert isinstance(arr48, np.ndarray)
    assert arr48.dtype == np.float32 and arr48.ndim == 1 and len(arr48) == 1600
    assert np.all(arr48 >= -1.0) and np.all(arr48 <= 1.0)
    assert np.allclose(arr48, 0.25, atol=1e-4)

    assert _decode_wav_to_float32_16k(b"not a wav") is None


def test_faster_whisper_engine_uses_decoded_ndarray_and_skips_empty_wav() -> None:
    seen: list[object] = []

    class FakeModel:
        def transcribe(self, audio_input, **_kwargs):
            seen.append(audio_input)
            seg = type("Seg", (), {"text": " decoded ok "})()
            return [seg], None

    engine = FasterWhisperEngine()
    engine._model = FakeModel()
    text = engine.transcribe(_wav_bytes(0.1, rate=16000), language="en", prompt="LTspice")
    assert text == "decoded ok"
    assert len(seen) == 1 and isinstance(seen[0], np.ndarray)

    class FailIfCalledModel:
        def transcribe(self, *_args, **_kwargs):
            raise AssertionError("Should not invoke model.transcribe on 0-frame WAV")

    empty_engine = FasterWhisperEngine()
    empty_engine._model = FailIfCalledModel()
    assert empty_engine.transcribe(_wav_bytes(0.0, rate=16000), language="en", prompt=None) == ""


@pytest.mark.parametrize("stream", [False, True])
def test_chat_retries_without_tools_when_vllm_lacks_auto_tool_choice(stream: bool) -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "tools" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'
                    }
                },
            )
        return _vlm_handler(request)

    app = create_app(
        TOKEN,
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(handler),
    )
    tools = [{"type": "function", "function": {"name": "paste_to_active_window", "parameters": {}}}]
    with TestClient(app) as c:
        if stream:
            with c.stream(
                "POST",
                "/v1/chat/completions",
                headers=AUTH,
                json={"messages": _MSG, "tools": tools, "tool_choice": "auto", "stream": True},
            ) as r:
                assert r.status_code == 200
                lines = [ln for ln in r.iter_lines() if ln.startswith("data: ")]
            assert lines[-1] == "data: [DONE]"
        else:
            r = c.post(
                "/v1/chat/completions",
                headers=AUTH,
                json={"messages": _MSG, "tools": tools, "tool_choice": "auto", "stream": False},
            )
            assert r.status_code == 200
            assert r.json()["choices"][0]["message"]["content"] == "Hello world"

    assert len(seen) == 2
    assert "tools" in seen[0] and "tool_choice" in seen[0]
    assert "tools" not in seen[1] and "tool_choice" not in seen[1]


def test_chat_unrelated_400_is_not_retried() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "bad parameter"}})

    app = create_app(
        TOKEN,
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(handler),
    )
    tools = [{"type": "function", "function": {"name": "paste_to_active_window", "parameters": {}}}]
    with TestClient(app) as c:
        r = c.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={"messages": _MSG, "tools": tools, "stream": False},
        )
    assert r.status_code == 400
    assert len(seen) == 1


def test_faster_whisper_engine_serializes_concurrent_load() -> None:
    import threading
    import time

    loads = 0

    class SlowModel:
        def transcribe(self, audio_input, **_kwargs):  # noqa: ANN001
            time.sleep(0.02)
            return [type("Seg", (), {"text": "ok"})()], None

    engine = FasterWhisperEngine()

    def fake_load() -> object:
        nonlocal loads
        with engine._lock:
            if engine._model is None:
                time.sleep(0.03)
                loads += 1
                engine._model = SlowModel()
            return engine._model

    engine._load = fake_load  # type: ignore[method-assign]
    wav = _wav_bytes(0.05, rate=16000)
    threads = [threading.Thread(target=lambda: engine.transcribe(wav, "en", None)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)
    assert loads == 1


def test_oversized_audio_and_chat_bodies_return_413() -> None:
    app = create_app(
        TOKEN,
        stt_engine=FakeSTT(),
        gpu_info_fn=_gpu,
        vlm_transport=httpx.MockTransport(_vlm_handler),
        max_audio_bytes=32,
        max_chat_bytes=32,
    )
    with TestClient(app) as c:
        r_audio = c.post(
            "/v1/audio/transcriptions",
            headers=AUTH,
            files={"file": ("rec.wav", _wav_bytes(0.1), "audio/wav")},
        )
        assert r_audio.status_code == 413
        r_chat = c.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={"messages": [{"role": "user", "content": "x" * 100}]},
        )
        assert r_chat.status_code == 413


def test_notebook_embedded_gateway_server_matches_repo_and_supports_t4() -> None:
    nb_path = Path(__file__).resolve().parent / "ima_colab_gateway.ipynb"
    gw_path = Path(__file__).resolve().parent / "gateway_server.py"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    cells = {c["id"]: "".join(c["source"]) for c in nb["cells"]}

    c9 = cells["c9"]
    assert c9.startswith("%%writefile /content/gateway_server.py\n")
    embedded = c9.split("\n", 1)[1]
    assert embedded == gw_path.read_text(encoding="utf-8")

    # T4 profile must select AWQ + half dtype + enforce-eager and install qwen-vl-utils
    assert "Qwen/Qwen2.5-VL-7B-Instruct-AWQ" in cells["c5"]
    assert '"half"' in cells["c5"]
    assert "qwen-vl-utils" in cells["c7"]
    assert "nvidia-cublas-cu12" in cells["c7"]
    assert "nvidia-cudnn-cu12" in cells["c7"]
    assert "LD_LIBRARY_PATH" in cells["c13"]
    assert "--dtype" in cells["c11"]
    assert "--enforce-eager" in cells["c11"]
    assert "SYNC_TO_DRIVE = True" in cells["c3"] and "DRIVE_SYNC_PATH" in cells["c17"]
    assert "CACHE_TO_DRIVE = False" in cells["c3"] and "DRIVE_CACHE_DIR" in cells["c3"]
    assert "L4 24 GB · 7B AWQ Fast" in cells["c5"]
    assert "drive.mount" in cells["c5"]
    assert "uv" in cells["c7"] and "hf_transfer" in cells["c7"]
    assert "HF_HUB_ENABLE_HF_TRANSFER" in cells["c11"] and "VLLM_TORCH_COMPILE_LEVEL" in cells["c11"] and "disk_usage" in cells["c11"]


def test_notebook_all_code_cells_parse_without_errors_or_warnings() -> None:
    import ast
    import warnings

    nb_path = Path(__file__).resolve().parent / "ima_colab_gateway.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    code_cells = [c for c in nb["cells"] if c.get("cell_type") == "code"]
    assert len(code_cells) >= 8

    for idx, cell in enumerate(code_cells):
        cid = cell.get("id", f"cell_{idx}")
        src = "".join(cell.get("source", []))
        check_src = src.split("\n", 1)[1] if src.startswith("%%writefile") else src
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", SyntaxWarning)
            ast.parse(check_src)
            compile(check_src, f"colab_cell_{cid}", "exec")
        syntax_warns = [str(w.message) for w in caught if issubclass(w.category, SyntaxWarning)]
        assert not syntax_warns, f"Cell {cid} emitted SyntaxWarning: {syntax_warns}"


def test_notebook_cells_execute_end_to_end_with_mocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import glob
    import importlib.util
    import shutil
    import site
    import subprocess
    import sys
    import types
    from types import SimpleNamespace
    import urllib.request

    nb_path = Path(__file__).resolve().parent / "ima_colab_gateway.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    cells = {c["id"]: "".join(c["source"]) for c in nb["cells"]}

    content_root = tmp_path.as_posix()
    drive_root = tmp_path / "drive" / "MyDrive"
    site_dir = tmp_path / "site"
    cublas_dir = site_dir / "nvidia" / "cublas" / "lib"
    cublas_dir.mkdir(parents=True, exist_ok=True)
    cublas_so = cublas_dir / "libcublas.so.12"
    cublas_so.write_bytes(b"fake-so")

    installed_packages = False
    uv_should_fail = False
    run_calls: list[list[str]] = []
    popen_calls: list[list[str]] = []

    class FakeProc:
        def __init__(self, cmd: list[str]) -> None:
            self.cmd = cmd
            self._alive = True

        def poll(self):  # noqa: ANN201
            return None if self._alive else 0

        def terminate(self) -> None:
            self._alive = False

        def kill(self) -> None:
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002
            self._alive = False
            return 0

    def fake_run(cmd: list[str], **_kwargs):  # noqa: ANN201
        nonlocal installed_packages
        run_calls.append(list(cmd))
        exe_name = str(cmd[0])
        if exe_name == "nvidia-smi":
            query = cmd[1]
            if "name" in query:
                return SimpleNamespace(returncode=0, stdout="Tesla T4\n", stderr="")
            if "memory.total" in query:
                return SimpleNamespace(returncode=0, stdout="15360\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="7.5\n", stderr="")
        if exe_name == "/usr/bin/uv" and uv_should_fail:
            return SimpleNamespace(returncode=1, stdout="uv out", stderr="uv failed")
        if "pip" in cmd:
            installed_packages = True
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        if exe_name == "wget":
            out_idx = cmd.index("-O") + 1
            Path(cmd[out_idx]).write_text("fake-cloudflared", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_popen(cmd: list[str], **kwargs):  # noqa: ANN201
        popen_calls.append(list(cmd))
        stdout_f = kwargs.get("stdout")
        if any("cloudflared" in str(part) for part in cmd) and stdout_f is not None:
            stdout_f.write("2026-12-16 INF +-----------------------------------+\n")
            stdout_f.write("2026-12-16 INF |  https://test-unit.trycloudflare.com |\n")
            stdout_f.flush()
        return FakeProc(cmd)

    def fake_urlopen(req_or_url, timeout: float = 5):  # noqa: ANN001, ARG001
        url = req_or_url.full_url if hasattr(req_or_url, "full_url") else str(req_or_url)
        if url.endswith("/v1/models"):
            payload = {"data": [{"id": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ"}]}
        elif url.endswith("/health"):
            payload = {
                "status": "ok",
                "gpu": "Tesla T4",
                "vram_free_mb": 12000,
                "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
                "stt_model": "large-v3-turbo",
                "context_limit": 8192,
            }
        else:
            raise AssertionError(f"Unexpected URL probed: {url}")
        return SimpleNamespace(read=lambda: json.dumps(payload).encode("utf-8"))

    orig_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):  # noqa: ANN201
        if name in {"vllm", "qwen_vl_utils", "faster_whisper", "hf_transfer", "pyngrok", "uvicorn", "fastapi", "httpx"}:
            return object() if installed_packages else None
        return orig_find_spec(name, package)

    fake_google = types.ModuleType("google")
    fake_colab = types.ModuleType("google.colab")
    fake_drive = types.SimpleNamespace(mount=lambda _mnt: drive_root.mkdir(parents=True, exist_ok=True))
    fake_userdata = types.SimpleNamespace(get=lambda _k: "")
    fake_runtime = types.SimpleNamespace(unassign=lambda: None)
    fake_colab.drive = fake_drive  # type: ignore[attr-defined]
    fake_colab.userdata = fake_userdata  # type: ignore[attr-defined]
    fake_colab.runtime = fake_runtime  # type: ignore[attr-defined]
    fake_google.colab = fake_colab  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.colab", fake_colab)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(site_dir)])
    monkeypatch.setattr(site, "getusersitepackages", lambda: "")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=20 * 1024**3, used=0, free=20 * 1024**3))

    def _exec_cell(cid: str, ns: dict) -> None:
        src = cells[cid].replace("/content", content_root)
        if src.startswith("%%writefile"):
            src = src.split("\n", 1)[1]
        exec(compile(src, f"cell_{cid}", "exec"), ns)

    ns: dict = {}
    # Write gateway_server.py target manually because c9 uses %%writefile
    (tmp_path / "gateway_server.py").write_text(cells["c9"].split("\n", 1)[1], encoding="utf-8")

    _exec_cell("c3", ns)
    _exec_cell("c5", ns)
    assert ns["VLM_MODEL"] == "Qwen/Qwen2.5-VL-7B-Instruct-AWQ"
    assert ns["DRIVE_MOUNTED"] is True

    # 1. Cold uv install with --link-mode=copy
    _exec_cell("c7", ns)
    uv_cmds = [c for c in run_calls if c[0] == "/usr/bin/uv"]
    assert uv_cmds and "--link-mode=copy" in uv_cmds[0]

    # 2. If uv fails, pip fallback succeeds cleanly (catches literal \n bug!)
    installed_packages = False
    uv_should_fail = True
    _exec_cell("c7", ns)
    assert any(c[:4] == [sys.executable, "-m", "pip", "install"] for c in run_calls)

    # 3. Warm re-run skips reinstall completely
    before_count = len(run_calls)
    _exec_cell("c7", ns)
    assert len(run_calls) == before_count

    # 4. Run vLLM (c11), then warm reuse, then Gateway (c13), Tunnel (c15), Health/Sync (c17), Shutdown skip (c19)
    ns["os"].environ["HF_HOME"] = f"{content_root}/drive/MyDrive/IMA/cache/hf"
    _exec_cell("c11", ns)
    assert ns["os"].environ.get("HF_HUB_ENABLE_HF_TRANSFER") == "1"
    # With CACHE_TO_DRIVE = False by default, stale Drive HF_HOME must be cleared
    assert not str(ns["os"].environ.get("HF_HOME", "")).startswith(f"{content_root}/drive")
    vllm_popens = len(popen_calls)
    _exec_cell("c11", ns)
    assert len(popen_calls) == vllm_popens  # warm server reused!

    _exec_cell("c13", ns)
    assert len(ns["IMA_GATEWAY_TOKEN"]) >= 32

    # Verify c13 works cleanly in an isolated namespace without leaked imports from c11!
    isolated_c13_ns = {
        k: ns[k]
        for k in ("FIXED_TOKEN", "_secret", "GATEWAY_PORT", "VLLM_PORT", "VLM_MODEL", "CONTEXT_LEN")
    }
    _exec_cell("c13", isolated_c13_ns)
    assert len(isolated_c13_ns["IMA_GATEWAY_TOKEN"]) >= 32

    _exec_cell("c15", ns)
    assert ns["TUNNEL_URL"] == "https://test-unit.trycloudflare.com"
    assert (tmp_path / "cloudflared").is_file()

    _exec_cell("c17", ns)
    c17_out = capsys.readouterr().out
    assert ns["health"]["status"] == "ok"
    assert r"G:\My Drive\IMA\gateway_endpoint.json" in c17_out
    sync_written = json.loads((drive_root / "IMA" / "gateway_endpoint.json").read_text(encoding="utf-8"))
    assert sync_written["gateway_url"] == "https://test-unit.trycloudflare.com"
    assert sync_written["gateway_token"] == ns["IMA_GATEWAY_TOKEN"]
    assert sync_written["vlm_model"] == "Qwen/Qwen2.5-VL-7B-Instruct-AWQ"

    _exec_cell("c19", ns)
    assert ns["CONFIRM_SHUTDOWN"] is False

    # 5. Verify L4 GPU profile chooses 7B AWQ + half dtype WITHOUT enforce-eager or VLLM_TORCH_COMPILE_LEVEL=0
    l4_ns: dict = {}
    _exec_cell("c3", l4_ns)

    def l4_run(cmd: list[str], **kwargs):  # noqa: ANN201
        if str(cmd[0]) == "nvidia-smi":
            q = cmd[1]
            if "name" in q:
                return SimpleNamespace(returncode=0, stdout="NVIDIA L4\n", stderr="")
            if "memory.total" in q:
                return SimpleNamespace(returncode=0, stdout="23034\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="8.9\n", stderr="")
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", l4_run)
    _exec_cell("c5", l4_ns)
    assert l4_ns["VLM_MODEL"] == "Qwen/Qwen2.5-VL-7B-Instruct-AWQ"
    assert l4_ns["VLLM_DTYPE"] == "half"
    assert l4_ns["ENFORCE_EAGER"] is False
    assert l4_ns["CONTEXT_LEN"] == 16384

    # Verify L4 c11 enables CUDA graphs & torch compile (no --enforce-eager, no VLLM_TORCH_COMPILE_LEVEL=0)
    monkeypatch.delenv("VLLM_TORCH_COMPILE_LEVEL", raising=False)
    popen_before_l4 = len(popen_calls)
    _exec_cell("c11", l4_ns)
    assert len(popen_calls) == popen_before_l4 + 1
    assert "--enforce-eager" not in popen_calls[-1]
    assert "VLLM_TORCH_COMPILE_LEVEL" not in l4_ns["_hf_env"]

    # T4 keeps --enforce-eager and VLLM_TORCH_COMPILE_LEVEL=0
    assert ns["ENFORCE_EAGER"] is True
    assert "--enforce-eager" in popen_calls[0]
    assert ns["_hf_env"].get("VLLM_TORCH_COMPILE_LEVEL") == "0"


def test_faster_whisper_engine_falls_back_on_cuda_oom(monkeypatch: pytest.MonkeyPatch) -> None:
    import gateway_server

    attempts: list[tuple[str, str]] = []

    class FakeModel:
        def transcribe(self, audio_input, **_kwargs):  # noqa: ANN001
            return [type("Seg", (), {"text": "fallback ok"})()], None

    def fake_create(model_name: str, device: str, compute_type: str):
        attempts.append((device, compute_type))
        if len(attempts) < 3:
            raise RuntimeError("CUDA out of memory")
        return FakeModel()

    monkeypatch.setattr(gateway_server, "_create_whisper_model", fake_create)
    engine = FasterWhisperEngine(device="cuda", compute_type="float16")
    out = engine.transcribe(_wav_bytes(0.05, rate=16000), language="en", prompt=None)
    assert out == "fallback ok"
    assert attempts == [("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")]


def test_faster_whisper_engine_falls_back_to_cpu_on_lazy_libcublas_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gateway_server

    attempts: list[tuple[str, str]] = []

    class LazyCUBLASFailureModel:
        def transcribe(self, audio_input, **_kwargs):  # noqa: ANN001
            def _bad_gen():
                if False:
                    yield None
                raise RuntimeError("Library libcublas.so.12 is not found or cannot be loaded")

            return _bad_gen(), None

    class CpuModel:
        def transcribe(self, audio_input, **_kwargs):  # noqa: ANN001
            return [type("Seg", (), {"text": "cpu fallback ok"})()], None

    def fake_create(model_name: str, device: str, compute_type: str):
        attempts.append((device, compute_type))
        if device == "cuda":
            return LazyCUBLASFailureModel()
        return CpuModel()

    monkeypatch.setattr(gateway_server, "_create_whisper_model", fake_create)
    engine = FasterWhisperEngine(device="cuda", compute_type="float16")

    first = engine.transcribe(_wav_bytes(0.05, rate=16000), language="en", prompt=None)
    assert first == "cpu fallback ok"
    assert attempts == [("cuda", "float16"), ("cpu", "int8")]
    assert engine._active_device == "cpu"

    # Subsequent transcriptions stay directly on CPU without retrying CUDA.
    second = engine.transcribe(_wav_bytes(0.05, rate=16000), language="en", prompt=None)
    assert second == "cpu fallback ok"
    assert attempts == [("cuda", "float16"), ("cpu", "int8")]


def test_faster_whisper_uses_beam1_vad_filter_and_normalizes_quiet_audio() -> None:
    seen: list[dict] = []

    class InspectModel:
        def transcribe(self, audio_input, **kwargs):  # noqa: ANN001
            seen.append({"peak": float(np.max(np.abs(audio_input))), **kwargs})
            return [type("Seg", (), {"text": "Scale of one to ten"})()], None

    # Build a quiet 16 kHz sine WAV (amplitude ~2000 / 32768 ~= 0.061)
    buf = io.BytesIO()
    t = np.arange(1600)
    quiet = (2000.0 * np.sin(2.0 * np.pi * 220.0 * t / 16000.0)).astype("<i2")
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(quiet.tobytes())

    engine = FasterWhisperEngine()
    engine._model = InspectModel()
    text = engine.transcribe(buf.getvalue(), language="en", prompt="IMA")
    assert text == "Scale of one to ten"
    assert seen[0]["beam_size"] == 1
    assert seen[0]["vad_filter"] is True
    assert seen[0]["condition_on_previous_text"] is False
    assert seen[0]["peak"] > 0.5


def test_create_app_preloads_stt_in_daemon_thread_and_respects_skip_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import gateway_server

    loaded = threading.Event()
    calls: list[tuple[str, str, str]] = []

    class DummyWhisper:
        def transcribe(self, *_args, **_kwargs):  # noqa: ANN001
            return [], None

    def fake_create(model_name: str, device: str, compute_type: str):
        calls.append((model_name, device, compute_type))
        loaded.set()
        return DummyWhisper()

    monkeypatch.setattr(gateway_server, "_create_whisper_model", fake_create)
    monkeypatch.delenv("IMA_SKIP_STT_PRELOAD", raising=False)
    monkeypatch.setenv("IMA_STT_DEVICE", "cpu")
    monkeypatch.setenv("IMA_STT_COMPUTE_TYPE", "int8")

    app = create_app(TOKEN, gpu_info_fn=_gpu)
    with TestClient(app):
        assert loaded.wait(timeout=3.0), "STT preload daemon thread did not invoke _create_whisper_model"
    assert calls == [(gateway_server.STT_MODEL_NAME, "cpu", "int8")]

    calls.clear()
    monkeypatch.setenv("IMA_SKIP_STT_PRELOAD", "1")
    app_skipped = create_app(TOKEN, gpu_info_fn=_gpu)
    with TestClient(app_skipped):
        pass
    assert calls == []


def test_default_gpu_info_caches_nvidia_smi_for_15_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gateway_server
    from types import SimpleNamespace

    now = [100.0]
    smi_calls = 0

    def fake_run(cmd, **_kwargs):  # noqa: ANN001
        nonlocal smi_calls
        smi_calls += 1
        return SimpleNamespace(stdout=f"NVIDIA L4, {20000 - smi_calls}\n")

    monkeypatch.setattr(gateway_server.shutil, "which", lambda _name: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(gateway_server.subprocess, "run", fake_run)
    monkeypatch.setattr(gateway_server.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gateway_server, "_GPU_INFO_CACHE", None)
    monkeypatch.setattr(gateway_server, "_GPU_INFO_CACHED_AT", 0.0)

    first = gateway_server.default_gpu_info()
    assert first == {"gpu": "NVIDIA L4", "vram_free_mb": 19999}
    assert smi_calls == 1

    now[0] += 10.0
    second = gateway_server.default_gpu_info()
    assert second == {"gpu": "NVIDIA L4", "vram_free_mb": 19999}
    assert smi_calls == 1

    now[0] += 6.0  # 16s elapsed >= 15s TTL
    third = gateway_server.default_gpu_info()
    assert third == {"gpu": "NVIDIA L4", "vram_free_mb": 19998}
    assert smi_calls == 2
