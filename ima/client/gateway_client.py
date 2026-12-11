"""Async httpx gateway client with TLS validation, Bearer auth, and SSE parsing (PSD 5.5, 6.2)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from ima.config import ImaSettings
from ima.models import GatewayHealth

_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class GatewayError(Exception):
    """Base error raised by non-streaming gateway operations."""


class GatewayConfigError(GatewayError):
    """Invalid gateway URL (e.g. non-TLS remote URL) or missing Bearer token."""


class GatewayAuthError(GatewayError):
    """HTTP 401/403 authentication or authorization failure."""


class GatewayUnavailableError(GatewayError):
    """Tunnel/gateway unreachable, timed out, or returned 502/503/504."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unavailable",
        status_code: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable


class GatewayBadResponseError(GatewayError):
    """Malformed JSON or schema mismatch from gateway."""

    def __init__(self, message: str, *, kind: str = "bad_response") -> None:
        super().__init__(message)
        self.kind = kind


def validate_gateway_url(url: str) -> str:
    """Validate and normalize gateway base URL.

    Requires ``https://`` everywhere except explicit loopback (``127.0.0.1``,
    ``localhost``, ``::1``). Rejects embedded credentials or malformed hosts.
    """
    raw = (url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise GatewayConfigError("Gateway URL is empty or contains whitespace")

    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise GatewayConfigError(f"Unsupported gateway scheme {scheme!r}; https required")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise GatewayConfigError("Gateway URL must not contain embedded credentials")

    host = (parsed.hostname or "").lower()
    if not host:
        raise GatewayConfigError("Gateway URL is missing a hostname")
    if scheme == "http" and host not in _LOCAL_HTTP_HOSTS:
        raise GatewayConfigError(f"Non-TLS http:// gateway URL is only allowed for loopback, got {host!r}")

    return raw.rstrip("/")


class GatewayClient:
    """Async OpenAI-compatible + whisper gateway client."""

    def __init__(
        self,
        settings: ImaSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._settings = settings
        self.base_url = validate_gateway_url(settings.gateway_url)
        token = (settings.gateway_token or "").strip()
        if not token:
            raise GatewayConfigError("Gateway Bearer token must not be empty")
        self._token = token
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
        )
        self._abort_event = asyncio.Event()
        self._active_response: httpx.Response | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    def abort(self) -> None:
        """Abort any active SSE chat stream (e.g. from F12 KillSwitch)."""
        self._abort_event.set()
        resp = self._active_response
        if resp is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(resp.aclose())
            except RuntimeError:
                pass

    def _raise_for_status(self, resp: httpx.Response) -> None:
        code = resp.status_code
        if code in (401, 403):
            raise GatewayAuthError(f"Gateway rejected Bearer credentials (HTTP {code})")
        if code in (502, 503, 504):
            raise GatewayUnavailableError(
                f"Gateway tunnel unavailable (HTTP {code})",
                kind="unavailable",
                status_code=code,
                retryable=True,
            )
        if code >= 300:
            raise GatewayUnavailableError(
                f"Unexpected gateway HTTP {code}",
                kind="http_error",
                status_code=code,
                retryable=code >= 500,
            )

    async def check_health(self) -> GatewayHealth:
        try:
            resp = await self._client.get("/health")
        except httpx.ConnectError as exc:
            raise GatewayUnavailableError(f"Gateway unreachable: {exc}", kind="unreachable", retryable=True) from exc
        except httpx.TimeoutException as exc:
            raise GatewayUnavailableError(f"Gateway health timed out: {exc}", kind="timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise GatewayUnavailableError(f"Gateway transport error: {exc}", kind="unreachable", retryable=True) from exc

        self._raise_for_status(resp)
        try:
            return GatewayHealth.model_validate(resp.json())
        except (ValueError, ValidationError) as exc:
            raise GatewayBadResponseError(f"Invalid /health payload: {exc}") from exc

    async def transcribe(self, wav_bytes: bytes, prompt: str = "", language: str = "en") -> str:
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data = {"language": language, "prompt": prompt}
        try:
            resp = await self._client.post("/v1/audio/transcriptions", files=files, data=data)
        except httpx.ConnectError as exc:
            raise GatewayUnavailableError(f"Gateway unreachable: {exc}", kind="unreachable", retryable=True) from exc
        except httpx.TimeoutException as exc:
            raise GatewayUnavailableError(f"Transcription timed out: {exc}", kind="timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise GatewayUnavailableError(f"Transcription transport error: {exc}", kind="unreachable", retryable=True) from exc

        self._raise_for_status(resp)
        try:
            payload = resp.json()
            text = payload["text"]
        except (ValueError, KeyError, TypeError) as exc:
            raise GatewayBadResponseError(f"Invalid /v1/audio/transcriptions response: {exc}") from exc
        return str(text).strip()

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream OpenAI-compatible SSE chunks as structured events (never raises HTTP/network exceptions)."""
        self._abort_event = asyncio.Event()
        body: dict[str, Any] = {
            "model": model or self._settings.vlm_model,
            "messages": messages,
            "stream": True,
        }
        if tools is not None:
            body["tools"] = tools
        if max_tokens is not None:
            body["max_tokens"] = max_tokens

        tool_acc: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None

        try:
            async with self._client.stream("POST", "/v1/chat/completions", json=body) as resp:
                self._active_response = resp
                code = resp.status_code
                if code in (401, 403):
                    yield {"type": "error", "kind": "auth", "status": code, "retryable": False,
                           "message": f"Gateway authentication failed (HTTP {code})"}
                    return
                if code in (502, 503, 504):
                    yield {"type": "error", "kind": "unavailable", "status": code, "retryable": True,
                           "message": f"Gateway tunnel unavailable (HTTP {code})"}
                    return
                if code >= 400:
                    kind = "server" if code >= 500 else "client"
                    yield {"type": "error", "kind": kind, "status": code, "retryable": False,
                           "message": f"Gateway returned HTTP {code}"}
                    return

                lines_iter = resp.aiter_lines().__aiter__()
                while True:
                    if self._abort_event.is_set():
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return

                    next_line_task = asyncio.create_task(lines_iter.__anext__())
                    abort_task = asyncio.create_task(self._abort_event.wait())
                    done_set, pending = await asyncio.wait(
                        {next_line_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for p in pending:
                        p.cancel()
                        try:
                            await p
                        except (asyncio.CancelledError, Exception):
                            pass

                    if abort_task in done_set and self._abort_event.is_set():
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return

                    try:
                        line = next_line_task.result()
                    except StopAsyncIteration:
                        break

                    line = line.strip()
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue

                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break

                    try:
                        chunk = json.loads(data_str)
                    except ValueError:
                        continue

                    if isinstance(chunk, dict) and chunk.get("usage"):
                        usage = chunk["usage"]

                    choices = chunk.get("choices") if isinstance(chunk, dict) else None
                    if not choices:
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]

                    delta = choice.get("delta") or {}
                    content = delta.get("content")
                    if content:
                        yield {"type": "delta", "content": content}

                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["arguments"] += fn["arguments"]

        except httpx.ConnectError as exc:
            yield {"type": "error", "kind": "unreachable", "retryable": True, "message": f"Gateway unreachable: {exc}"}
            return
        except httpx.TimeoutException as exc:
            yield {"type": "error", "kind": "timeout", "retryable": True, "message": f"Gateway timed out: {exc}"}
            return
        except (httpx.RemoteProtocolError, httpx.StreamError, httpx.ReadError) as exc:
            if self._abort_event.is_set():
                yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
            else:
                yield {"type": "error", "kind": "stream_interrupted", "retryable": True,
                       "message": f"Stream interrupted: {exc}"}
            return
        except httpx.HTTPError as exc:
            yield {"type": "error", "kind": "unreachable", "retryable": True, "message": f"Transport error: {exc}"}
            return
        finally:
            self._active_response = None

        for idx in sorted(tool_acc):
            entry = tool_acc[idx]
            try:
                parsed_args = json.loads(entry["arguments"] or "{}")
            except ValueError as exc:
                yield {
                    "type": "error",
                    "kind": "bad_tool_call",
                    "retryable": False,
                    "message": f"Invalid JSON arguments for tool {entry['name']!r}: {exc}",
                }
                return
            yield {
                "type": "tool_call",
                "id": entry["id"] or f"call_{idx}",
                "name": entry["name"],
                "arguments": parsed_args,
            }

        yield {"type": "done", "finish_reason": finish_reason or "stop", "usage": usage}
