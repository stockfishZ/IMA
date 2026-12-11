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
import io
import json
import os
import secrets
import shutil
import subprocess
import time
from typing import Any, Callable, Protocol

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

STT_MODEL_NAME = "large-v3-turbo"
DEFAULT_CONTEXT_LIMIT = 32768
DEFAULT_VLM_BASE_URL = "http://127.0.0.1:8001/v1"
DEFAULT_VLM_MODEL = "Qwen/Qwen2.5-VL-7B-Instruct"


class STTEngine(Protocol):
    """Anything that turns WAV bytes into text (faster-whisper in production)."""

    model_name: str

    def transcribe(self, audio: bytes, language: str | None, prompt: str | None) -> str: ...


class FasterWhisperEngine:
    """Lazy ``faster-whisper large-v3-turbo`` wrapper (model loads on first use)."""

    def __init__(self, model_name: str = STT_MODEL_NAME, device: str = "cuda", compute_type: str = "float16") -> None:
        self.model_name = model_name
        self._device = device
        self._compute_type = compute_type
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            from faster_whisper import WhisperModel  # heavy import, Colab only

            self._model = WhisperModel(self.model_name, device=self._device, compute_type=self._compute_type)
        return self._model

    def transcribe(self, audio: bytes, language: str | None, prompt: str | None) -> str:
        model = self._load()
        segments, _info = model.transcribe(
            io.BytesIO(audio),
            language=language or None,
            initial_prompt=prompt or None,
            vad_filter=True,
            beam_size=1,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()


def default_gpu_info() -> dict[str, Any]:
    """Query ``nvidia-smi``; degrade gracefully when no GPU is present."""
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
            return {"gpu": name, "vram_free_mb": int(float(free))}
        except (subprocess.SubprocessError, OSError, ValueError, IndexError):
            pass
    return {"gpu": "none", "vram_free_mb": 0}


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
        audio = await file.read()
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
        try:
            body = await request.json()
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
                data = await upstream.aread()
                await upstream.aclose()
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
        except httpx.HTTPError as exc:
            return _bad_gateway(exc)
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
        )

    return app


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
