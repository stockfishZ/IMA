"""Local OpenCode CLI backend using the user's installed ``opencode`` (zero API key required)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ima.client.gateway_client import (
    GatewayError,
    GatewayUnavailableError,
)
from ima.models import GatewayHealth
from ima.security.egress import EgressError, EgressPolicy

log = logging.getLogger(__name__)

_DEFAULT_MODEL = "opencode/deepseek-v4.1-flash-free"
_DEFAULT_CONTEXT_LIMIT = 128000
_MAX_PROMPT_CHARS = 12000


def normalize_opencode_model(model: str) -> str:
    """Ensure model IDs carry a provider prefix (defaulting to ``opencode/``)."""
    clean = (model or "").strip() or _DEFAULT_MODEL
    if "/" not in clean:
        return f"opencode/{clean}"
    return clean


def find_opencode_executable() -> str | None:
    """Locate ``opencode.cmd`` (preferred on Windows) or ``opencode`` on PATH."""
    return shutil.which("opencode.cmd") or shutil.which("opencode")


def _extract_image_data_url(data_url: str) -> tuple[bytes, str] | None:
    """Decode a ``data:image/<fmt>;base64,...`` URI into ``(raw_bytes, suffix)``."""
    raw = (data_url or "").strip()
    if not raw.startswith("data:image/") or ";base64," not in raw:
        return None
    header, b64_part = raw.split(";base64,", 1)
    mime = header[5:].lower().strip()
    suffix = ".png"
    if "jpeg" in mime or "jpg" in mime:
        suffix = ".jpg"
    elif "webp" in mime:
        suffix = ".webp"
    try:
        return base64.b64decode(b64_part), suffix
    except Exception:
        return None


def _build_prompt_and_image(messages: list[dict[str, Any]]) -> tuple[str, tuple[bytes, str] | None]:
    """Flatten OpenAI-style messages into a concise CLI prompt + optional latest screenshot."""
    system_parts: list[str] = []
    turns: list[str] = []
    latest_image: tuple[bytes, str] | None = None

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        text_chunks: list[str] = []

        if isinstance(content, str):
            if content.strip():
                text_chunks.append(content.strip())
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").lower()
                if ptype == "text":
                    txt = str(part.get("text") or "").strip()
                    if txt:
                        text_chunks.append(txt)
                elif ptype == "image_url":
                    img_obj = part.get("image_url")
                    url = img_obj.get("url", "") if isinstance(img_obj, dict) else ""
                    decoded = _extract_image_data_url(str(url))
                    if decoded is not None:
                        latest_image = decoded

        joined = "\n".join(text_chunks).strip()
        if not joined:
            continue
        if role == "system":
            system_parts.append(joined)
        elif role == "assistant":
            turns.append(f"Assistant: {joined}")
        else:
            turns.append(f"User: {joined}")

    # Keep prompt compact for Windows CreateProcess limits and fast responses.
    recent_turns = turns[-8:]
    blocks: list[str] = []
    if system_parts:
        blocks.append("Instructions:\n" + "\n\n".join(system_parts))
    if len(recent_turns) == 1 and recent_turns[0].startswith("User: "):
        blocks.append(recent_turns[0][6:])
    elif recent_turns:
        blocks.append("\n\n".join(recent_turns))

    prompt = "\n\n".join(blocks).strip()
    if len(prompt) > _MAX_PROMPT_CHARS:
        prompt = prompt[-_MAX_PROMPT_CHARS:]
    if not prompt:
        prompt = "Hello."
    return prompt, latest_image


class OpenCodeClient:
    """IMA backend delegating to the locally installed ``opencode`` CLI (zero API key needed)."""

    api_mode = "opencode_cli"

    def __init__(
        self,
        model: str = _DEFAULT_MODEL,
        *,
        egress_policy: EgressPolicy | None = None,
        executable: str | None = None,
        timeout_s: float = 60.0,
        verify_executable: bool = False,
    ) -> None:
        self._model = normalize_opencode_model(model)
        self._egress_policy = egress_policy
        self._executable = executable if executable is not None else find_opencode_executable()
        self._timeout_s = max(5.0, float(timeout_s))
        self._verify_executable = bool(verify_executable)
        self._active_procs: set[asyncio.subprocess.Process] = set()
        self._abort_epoch = 0

    @property
    def model(self) -> str:
        return self._model

    def set_egress_policy(self, policy: EgressPolicy | None) -> None:
        self._egress_policy = policy

    def _enforce_egress(self) -> None:
        if self._egress_policy is not None and self._egress_policy.local_only:
            raise EgressError("OpenCode CLI routes to cloud models and is blocked by local_only=True")

    async def health(self, *, verify_executable: bool | None = None) -> GatewayHealth:
        self._enforce_egress()
        if not self._executable:
            raise GatewayUnavailableError(
                "OpenCode CLI not found on PATH — install OpenCode or switch AI Backend",
                kind="unreachable",
                retryable=False,
            )
        should_verify = self._verify_executable if verify_executable is None else verify_executable
        if should_verify:
            exe_path = Path(self._executable)
            if not (exe_path.is_file() or shutil.which(self._executable)):
                raise GatewayUnavailableError(
                    f"OpenCode CLI executable not found: {self._executable}",
                    kind="unreachable",
                    retryable=False,
                )
        return GatewayHealth(
            status="ok",
            gpu="OpenCode CLI (Free)",
            vram_free_mb=0,
            vlm_model=self._model,
            stt_model="",
            context_limit=_DEFAULT_CONTEXT_LIMIT,
        )

    async def check_health(self, *, verify_executable: bool | None = None) -> GatewayHealth:
        return await self.health(verify_executable=verify_executable)

    async def transcribe(self, wav_bytes: bytes, prompt: str = "", language: str = "en") -> str:
        raise GatewayUnavailableError(
            "OpenCode CLI does not provide /audio/transcriptions",
            kind="http_error",
            status_code=404,
            retryable=False,
        )

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> AsyncIterator[dict[str, Any]]:
        start_epoch = self._abort_epoch
        try:
            self._enforce_egress()
        except EgressError as exc:
            yield {"type": "error", "kind": "egress_blocked", "retryable": False, "message": str(exc)}
            return

        if not self._executable:
            yield {
                "type": "error",
                "kind": "unreachable",
                "retryable": False,
                "message": "OpenCode CLI not found on PATH",
            }
            return

        prompt, image_payload = _build_prompt_and_image(messages)
        tmp_img: Path | None = None
        proc: asyncio.subprocess.Process | None = None
        usage: dict[str, Any] = {}
        emitted_text = False

        try:
            cmd = [
                self._executable,
                "run",
                "--standalone",
                "--archived",
                "--format",
                "json",
                "--model",
                self._model,
            ]
            if image_payload is not None:
                raw_img, suffix = image_payload
                tmp_img = Path(tempfile.gettempdir()) / f"ima_oc_{uuid.uuid4().hex}{suffix}"
                tmp_img.write_bytes(raw_img)
                cmd.extend(["--file", str(tmp_img)])
            cmd.append(prompt)

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
            )
            self._active_procs.add(proc)
            if self._abort_epoch != start_epoch:
                self._terminate_proc(proc)
                yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                return

            assert proc.stdout is not None
            deadline = asyncio.get_running_loop().time() + self._timeout_s

            while True:
                if self._abort_epoch != start_epoch:
                    yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    self._terminate_proc(proc)
                    yield {
                        "type": "error",
                        "kind": "timeout",
                        "retryable": True,
                        "message": f"OpenCode timed out after {int(self._timeout_s)}s",
                    }
                    return
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    self._terminate_proc(proc)
                    yield {
                        "type": "error",
                        "kind": "timeout",
                        "retryable": True,
                        "message": f"OpenCode timed out after {int(self._timeout_s)}s",
                    }
                    return
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev_type = obj.get("type")
                if ev_type == "text":
                    part = obj.get("part")
                    text = str(part.get("text") or "") if isinstance(part, dict) else ""
                    if text:
                        emitted_text = True
                        yield {"type": "delta", "content": text}
                elif ev_type == "step_finish":
                    part = obj.get("part")
                    if isinstance(part, dict) and isinstance(part.get("tokens"), dict):
                        usage = dict(part["tokens"])
                elif ev_type == "error":
                    err_obj = obj.get("error")
                    err_msg = (
                        str(err_obj.get("message") or err_obj)
                        if isinstance(err_obj, dict)
                        else str(err_obj or "OpenCode error")
                    )
                    yield {"type": "error", "kind": "http_error", "retryable": False, "message": err_msg[:240]}
                    return

            stderr_bytes = await proc.stderr.read() if proc.stderr is not None else b""
            rc = await proc.wait()
            if self._abort_epoch != start_epoch:
                yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                return
            if rc != 0 and not emitted_text:
                err_txt = stderr_bytes.decode("utf-8", errors="replace").strip()
                err_preview = " ".join(err_txt.split())[:240] or f"OpenCode exited with code {rc}"
                yield {"type": "error", "kind": "http_error", "retryable": False, "message": err_preview}
                return

            yield {"type": "done", "finish_reason": "stop", "usage": usage}
        except asyncio.CancelledError:
            self._terminate_proc(proc)
            raise
        except (OSError, GatewayError) as exc:
            if self._abort_epoch != start_epoch:
                yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                return
            yield {"type": "error", "kind": "unreachable", "retryable": True, "message": str(exc)[:240]}
        finally:
            if proc is not None:
                self._active_procs.discard(proc)
            if proc is not None and proc.returncode is None:
                self._terminate_proc(proc)
            if tmp_img is not None:
                try:
                    tmp_img.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _terminate_proc(proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        if sys.platform == "win32":
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                try:
                    res = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=3.0,
                        check=False,
                    )
                    if res.returncode == 0:
                        return
                except Exception:
                    pass
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def abort(self) -> None:
        self._abort_epoch += 1
        for proc in tuple(self._active_procs):
            self._terminate_proc(proc)

    async def aclose(self) -> None:
        self.abort()

    async def close(self) -> None:
        self.abort()
