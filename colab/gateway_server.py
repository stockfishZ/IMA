"""IMA Colab GPU gateway: authenticated FastAPI front for vLLM/Ollama + faster-whisper.

Endpoints (all require ``Authorization: Bearer <token>``):

* ``GET  /health``                    -> GatewayHealth-shaped JSON
* ``POST /v1/audio/transcriptions``   -> multipart WAV -> ``{"text", "duration_ms"}``
* ``POST /v1/chat/completions``       -> OpenAI-compatible proxy (JSON or SSE)

Run inside Colab (see ``ima_colab_gateway.ipynb``)::

    IMA_GATEWAY_TOKEN=... python gateway_server.py --port 8000
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import glob
import io
import json
import logging
import os
import secrets
import shutil
import site
import subprocess
import sys
import threading
import time
import wave
from typing import Any, Callable, Protocol

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger(__name__)

STT_MODEL_NAME = "large-v3-turbo"
DEFAULT_CONTEXT_LIMIT = 32768
DEFAULT_VLM_BASE_URL = "http://127.0.0.1:8001/v1"
DEFAULT_VLM_MODEL = "Qwen/Qwen2.5-VL-7B-Instruct"


class STTEngine(Protocol):
    """Anything that turns WAV bytes into text (faster-whisper in production)."""

    model_name: str

    def transcribe(self, audio: bytes, language: str | None, prompt: str | None) -> str: ...


def _decode_wav_to_float32_16k(audio: bytes) -> Any:
    """Decode PCM WAV bytes to 16 kHz mono float32 ndarray so PyAV/av.open is bypassed.

    Returns ``None`` if ``audio`` is not a standard PCM WAV container.
    """
    import numpy as np

    try:
        with wave.open(io.BytesIO(audio), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            frames = wf.readframes(nframes)
    except (wave.Error, EOFError):
        return None

    if channels < 1 or framerate <= 0:
        return None
    if nframes == 0 or not frames:
        return np.zeros(0, dtype=np.float32)

    frame_bytes = sampwidth * channels
    usable = len(frames) - (len(frames) % frame_bytes)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    frames = frames[:usable]

    if sampwidth == 1:
        samples = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 4:
        samples = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        return None

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1, dtype=np.float32)

    if framerate != 16000 and samples.size > 0:
        target_len = max(1, int(round(samples.size * 16000 / framerate)))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)

    return np.ascontiguousarray(samples, dtype=np.float32)


_CUDA_LIBS_PRELOADED = False
_CUDA_ERROR_MARKERS = (
    "cublas",
    "cudnn",
    "cuda",
    "out of memory",
    "cannot be loaded",
    "shared object file",
    "ctranslate2",
)


def _is_cuda_runtime_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _CUDA_ERROR_MARKERS)


def _preload_nvidia_cuda_libs() -> list[str]:
    """Ensure pip-installed ``nvidia/*/lib`` shared libraries are discoverable and loaded on Linux."""
    global _CUDA_LIBS_PRELOADED
    if not sys.platform.startswith("linux") or _CUDA_LIBS_PRELOADED:
        return []
    _CUDA_LIBS_PRELOADED = True

    roots: list[str] = []
    try:
        roots.extend(site.getsitepackages())
    except AttributeError:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            roots.append(user_site)
    except AttributeError:
        pass

    lib_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for root in roots:
        for path in sorted(glob.glob(os.path.join(root, "nvidia", "*", "lib"))):
            if os.path.isdir(path) and path not in seen_dirs:
                seen_dirs.add(path)
                lib_dirs.append(path)

    if lib_dirs:
        existing = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]
        merged = lib_dirs + [p for p in existing if p not in seen_dirs]
        os.environ["LD_LIBRARY_PATH"] = ":".join(merged)

        rtld_global = getattr(ctypes, "RTLD_GLOBAL", 0)
        preferred = ("libcublasLt.so.12", "libcublas.so.12", "libcudnn.so.9", "libcudnn_ops.so.9", "libcudnn_cnn.so.9")
        loaded_paths: set[str] = set()
        for lib_dir in lib_dirs:
            for name in preferred:
                candidate = os.path.join(lib_dir, name)
                if os.path.isfile(candidate) and candidate not in loaded_paths:
                    loaded_paths.add(candidate)
                    try:
                        ctypes.CDLL(candidate, mode=rtld_global)
                    except OSError:
                        pass
            for pattern in ("libcublas*.so*", "libcudnn*.so*"):
                for candidate in sorted(glob.glob(os.path.join(lib_dir, pattern))):
                    if os.path.isfile(candidate) and candidate not in loaded_paths:
                        loaded_paths.add(candidate)
                        try:
                            ctypes.CDLL(candidate, mode=rtld_global)
                        except OSError:
                            pass
    return lib_dirs


def _create_whisper_model(model_name: str, device: str, compute_type: str) -> Any:
    from faster_whisper import WhisperModel  # heavy import, Colab only

    return WhisperModel(model_name, device=device, compute_type=compute_type)


class FasterWhisperEngine:
    """``faster-whisper large-v3-turbo`` wrapper (preloaded at startup or loaded on demand)."""

    def __init__(self, model_name: str = STT_MODEL_NAME, device: str = "cuda", compute_type: str = "float16") -> None:
        self.model_name = model_name
        self._device = os.environ.get("IMA_STT_DEVICE", device)
        self._compute_type = os.environ.get("IMA_STT_COMPUTE_TYPE", compute_type)
        self._active_device = self._device
        self._model: Any = None
        self._lock = threading.RLock()

    def _load(self) -> Any:
        with self._lock:
            if self._model is None:
                if self._device == "cuda":
                    _preload_nvidia_cuda_libs()
                candidates: list[tuple[str, str]] = [(self._device, self._compute_type)]
                if self._device == "cuda":
                    for fb in (("cuda", "int8_float16"), ("cpu", "int8")):
                        if fb not in candidates:
                            candidates.append(fb)
                last_exc: Exception | None = None
                for dev, ctype in candidates:
                    try:
                        self._model = _create_whisper_model(self.model_name, dev, ctype)
                        self._active_device = dev
                        break
                    except Exception as exc:
                        last_exc = exc
                        logger.warning(
                            "faster-whisper load failed on %s/%s (%s); trying fallback",
                            dev,
                            ctype,
                            exc,
                        )
                if self._model is None and last_exc is not None:
                    raise last_exc
            return self._model

    def preload(self) -> None:
        """Eagerly load the whisper model (safe for daemon startup threads)."""
        try:
            self._load()
        except Exception as exc:  # pragma: no cover - defensive guard for background startup
            logger.warning("faster-whisper background preload failed (%s); will retry on demand", exc)

    @staticmethod
    def _normalize_audio_f32(audio_input: Any) -> Any:
        try:
            import numpy as np
        except ImportError:
            return audio_input
        if not isinstance(audio_input, np.ndarray) or audio_input.size == 0:
            return audio_input
        peak = float(np.max(np.abs(audio_input)))
        if 0.002 <= peak < 0.85:
            gain = min(10.0, 0.85 / peak)
            return np.clip(audio_input * gain, -1.0, 1.0).astype(np.float32, copy=False)
        return audio_input

    @staticmethod
    def _run_transcribe(model: Any, audio_input: Any, language: str | None, prompt: str | None) -> str:
        prepared = FasterWhisperEngine._normalize_audio_f32(audio_input)
        segments, _info = model.transcribe(
            prepared,
            language=language or None,
            initial_prompt=prompt or None,
            vad_filter=True,
            beam_size=1,
            condition_on_previous_text=False,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()

    def transcribe(self, audio: bytes, language: str | None, prompt: str | None) -> str:
        decoded = _decode_wav_to_float32_16k(audio)
        if decoded is not None:
            if len(decoded) == 0:
                return ""
            audio_input: Any = decoded
        else:
            audio_input = io.BytesIO(audio)
        with self._lock:
            model = self._load()
            try:
                return self._run_transcribe(model, audio_input, language, prompt)
            except Exception as exc:
                if self._active_device == "cuda" and _is_cuda_runtime_error(exc):
                    logger.warning("faster-whisper CUDA inference failed (%s); falling back to cpu/int8", exc)
                    self._model = _create_whisper_model(self.model_name, "cpu", "int8")
                    self._active_device = "cpu"
                    if isinstance(audio_input, io.BytesIO):
                        audio_input.seek(0)
                    return self._run_transcribe(self._model, audio_input, language, prompt)
                raise


GPU_INFO_CACHE_TTL_S = 15.0
_GPU_INFO_LOCK = threading.Lock()
_GPU_INFO_CACHE: dict[str, Any] | None = None
_GPU_INFO_CACHED_AT: float = 0.0


def default_gpu_info() -> dict[str, Any]:
    """Query ``nvidia-smi`` (cached for 15s); degrade gracefully when no GPU is present."""
    global _GPU_INFO_CACHE, _GPU_INFO_CACHED_AT
    with _GPU_INFO_LOCK:
        now = time.monotonic()
        if _GPU_INFO_CACHE is not None and (now - _GPU_INFO_CACHED_AT) < GPU_INFO_CACHE_TTL_S:
            return dict(_GPU_INFO_CACHE)

        info: dict[str, Any] = {"gpu": "none", "vram_free_mb": 0}
        exe = shutil.which("nvidia-smi")
        if exe:
            try:
                out = subprocess.run(
                    [exe, "--query-gpu=name,memory.free", "--format=csv,noheader,nounits"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout.strip().splitlines()[0]
                name, free = (p.strip() for p in out.split(",", 1))
                info = {"gpu": name, "vram_free_mb": int(float(free))}
            except (subprocess.SubprocessError, OSError, ValueError, IndexError):
                pass

        _GPU_INFO_CACHE = dict(info)
        _GPU_INFO_CACHED_AT = time.monotonic()
        return dict(info)


def _should_skip_stt_preload() -> bool:
    return os.environ.get("IMA_SKIP_STT_PRELOAD", "").strip().lower() in {"1", "true", "yes", "on"}


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Missing or invalid bearer token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def create_app(
    token: str,
    vlm_base_url: str = DEFAULT_VLM_BASE_URL,
    vlm_model: str = DEFAULT_VLM_MODEL,
    stt_engine: STTEngine | None = None,
    gpu_info_fn: Callable[[], dict[str, Any]] | None = None,
    *,
    context_limit: int = DEFAULT_CONTEXT_LIMIT,
    vlm_transport: httpx.AsyncBaseTransport | None = None,
    vlm_timeout: float = 300.0,
    max_audio_bytes: int = 25 * 1024 * 1024,
    max_chat_bytes: int = 25 * 1024 * 1024,
) -> FastAPI:
    """Build the gateway app. ``vlm_transport`` lets tests mock the backend."""
    if not token:
        raise ValueError("A non-empty gateway token is required")
    token_bytes = token.encode("utf-8")
    engine: STTEngine = stt_engine or FasterWhisperEngine()
    gpu_info = gpu_info_fn or default_gpu_info
    base_url = vlm_base_url.rstrip("/")
    client = httpx.AsyncClient(
        transport=vlm_transport,
        timeout=httpx.Timeout(vlm_timeout, connect=10.0),
    )

    async def lifespan(_app: FastAPI):
        if stt_engine is None and not _should_skip_stt_preload() and hasattr(engine, "preload"):
            threading.Thread(
                target=engine.preload,
                name="ima-stt-preload",
                daemon=True,
            ).start()
        yield
        await client.aclose()

    app = FastAPI(title="IMA Colab Gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def require_token(request: Request) -> None:
        header = request.headers.get("authorization", "")
        scheme, _, supplied = header.partition(" ")
        # Always run compare_digest so timing does not leak scheme validity.
        ok = secrets.compare_digest(supplied.encode("utf-8"), token_bytes)
        if scheme.lower() != "bearer" or not ok:
            raise _unauthorized()

    auth = [Depends(require_token)]

    @app.get("/health", dependencies=auth)
    async def health() -> dict[str, Any]:
        info = await run_in_threadpool(gpu_info)
        return {
            "status": "ok",
            "gpu": str(info.get("gpu", "unknown")),
            "vram_free_mb": int(info.get("vram_free_mb", 0)),
            "vlm_model": vlm_model,
            "stt_model": getattr(engine, "model_name", STT_MODEL_NAME),
            "context_limit": context_limit,
        }

    @app.post("/v1/audio/transcriptions", dependencies=auth)
    async def transcriptions(
        file: UploadFile = File(...),
        language: str | None = Form("en"),
        prompt: str | None = Form(None),
    ) -> dict[str, Any]:
        chunks: list[bytes] = []
        total = 0
        while True:
            part = await file.read(1024 * 1024)
            if not part:
                break
            total += len(part)
            if total > max_audio_bytes:
                raise HTTPException(status_code=413, detail=f"Audio upload exceeds {max_audio_bytes} byte limit")
            chunks.append(part)
        audio = b"".join(chunks)
        if not audio:
            raise HTTPException(status_code=400, detail="Empty audio upload")
        started = time.perf_counter()
        try:
            text = await run_in_threadpool(engine.transcribe, audio, language, prompt)
        except Exception as exc:  # noqa: BLE001 - surface STT failures as 500 JSON
            raise HTTPException(status_code=500, detail=f"Transcription failed: {exc}") from exc
        return {"text": text, "duration_ms": int((time.perf_counter() - started) * 1000)}

    @app.post("/v1/chat/completions", dependencies=auth)
    async def chat_completions(request: Request) -> Response:
        raw_body = await request.body()
        if len(raw_body) > max_chat_bytes:
            raise HTTPException(status_code=413, detail=f"Request body exceeds {max_chat_bytes} byte limit")
        try:
            body = json.loads(raw_body)
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc

        body.setdefault("model", vlm_model)
        if not body.get("model"):
            body["model"] = vlm_model
        url = f"{base_url}/chat/completions"

        if body.get("stream"):
            upstream_req = client.build_request("POST", url, json=body)
            try:
                upstream = await client.send(upstream_req, stream=True)
            except httpx.HTTPError as exc:
                return _bad_gateway(exc)
            if upstream.status_code >= 400:
                try:
                    data = await upstream.aread()
                except httpx.HTTPError as exc:
                    return _bad_gateway(exc)
                finally:
                    await upstream.aclose()
                if "tools" in body and _is_auto_tool_choice_error(upstream.status_code, data):
                    retry_body = {k: v for k, v in body.items() if k not in ("tools", "tool_choice")}
                    try:
                        upstream = await client.send(client.build_request("POST", url, json=retry_body), stream=True)
                    except httpx.HTTPError as exc:
                        return _bad_gateway(exc)
                    if upstream.status_code >= 400:
                        try:
                            retry_data = await upstream.aread()
                        except httpx.HTTPError as exc:
                            return _bad_gateway(exc)
                        finally:
                            await upstream.aclose()
                        return Response(
                            retry_data,
                            status_code=upstream.status_code,
                            media_type=upstream.headers.get("content-type", "application/json"),
                        )
                else:
                    return Response(
                        data,
                        status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"),
                    )

            async def relay():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                except (httpx.HTTPError, asyncio.CancelledError) as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    err = {"error": {"message": f"upstream stream dropped: {exc}", "type": "bad_gateway"}}
                    yield f"data: {json.dumps(err)}\n\ndata: [DONE]\n\n".encode()
                finally:
                    await upstream.aclose()

            return StreamingResponse(
                relay(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        try:
            upstream = await client.post(url, json=body)
            if "tools" in body and _is_auto_tool_choice_error(upstream.status_code, upstream.content):
                retry_body = {k: v for k, v in body.items() if k not in ("tools", "tool_choice")}
                upstream = await client.post(url, json=retry_body)
        except httpx.HTTPError as exc:
            return _bad_gateway(exc)
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )

    return app


def _is_auto_tool_choice_error(status_code: int, payload: bytes) -> bool:
    return status_code == 400 and b"--enable-auto-tool-choice" in payload


def _bad_gateway(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={"error": {"message": f"VLM backend unreachable: {exc!r}", "type": "bad_gateway"}},
    )


def main() -> None:  # pragma: no cover - exercised in Colab
    parser = argparse.ArgumentParser(description="IMA Colab GPU gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--vlm-base-url", default=os.environ.get("IMA_VLM_BASE_URL", DEFAULT_VLM_BASE_URL))
    parser.add_argument("--vlm-model", default=os.environ.get("IMA_VLM_MODEL", DEFAULT_VLM_MODEL))
    parser.add_argument("--context-limit", type=int, default=int(os.environ.get("IMA_CONTEXT_LIMIT", DEFAULT_CONTEXT_LIMIT)))
    args = parser.parse_args()

    token = os.environ.get("IMA_GATEWAY_TOKEN")
    if not token:
        raise SystemExit("IMA_GATEWAY_TOKEN environment variable is required")

    import uvicorn

    app = create_app(
        token,
        vlm_base_url=args.vlm_base_url,
        vlm_model=args.vlm_model,
        context_limit=args.context_limit,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()
