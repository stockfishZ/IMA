"""Async httpx gateway client with TLS validation, Bearer auth, and SSE parsing (PSD 5.5, 6.2)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from ima.config import ImaSettings
from ima.models import GatewayHealth
from ima.security.egress import EgressError, EgressPolicy
from ima.security.redact import redact_secrets

_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PREWARM_MIN_INTERVAL_S = 20.0
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_RETRYABLE_EXCEPTIONS = (httpx.ConnectError, httpx.ReadTimeout, httpx.PoolTimeout)
_RETRY_BACKOFFS: tuple[float, ...] = (0.35, 0.85)
_HEALTH_TIMEOUT_S = 8.0
_DEFAULT_OPENAI_CONTEXT_LIMIT = 128000
_DEFAULT_COLAB_CONTEXT_LIMIT = 32768
_THINKING_TO_REASONING_EFFORT: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}
_FENCE_STRIP_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _http2_available() -> bool:
    """Return True when the optional ``h2`` package is installed for HTTP/2 multiplexing."""
    try:
        return importlib.util.find_spec("h2") is not None
    except (ImportError, ValueError):
        return False


def _is_deepseek_target(model: str, base_url: str) -> bool:
    """Return True when the configured model or endpoint targets DeepSeek."""
    return "deepseek" in (model or "").lower() or "deepseek" in (base_url or "").lower()


def _try_build_tool_call_obj(idx: int, entry: dict[str, str]) -> dict[str, Any] | None:
    """Assemble a completed mid-stream tool call dict without failing the stream."""
    name = (entry.get("name") or "").strip()
    if not name:
        return None
    raw_args = entry.get("arguments") or "{}"
    try:
        parsed_args = json.loads(raw_args)
    except ValueError:
        repaired = _repair_tool_args_json(raw_args)
        if repaired is None:
            return None
        parsed_args = repaired
    if not isinstance(parsed_args, dict):
        return None
    return {
        "id": entry.get("id") or f"call_{idx}",
        "name": name,
        "arguments": parsed_args,
    }


def _escape_invalid_backslashes_in_json(text: str) -> str:
    """Escape raw Windows path backslashes (including ``\\r/\\n/\\t/\\b/\\f`` in drive/UNC paths) in JSON strings."""
    out: list[str] = []
    in_str = False
    is_win_path_str = False
    i = 0
    n = len(text)
    valid_simple = frozenset('"\\/bfnrt')
    path_ambiguous = frozenset("bfnrt")
    hex_chars = frozenset("0123456789abcdefABCDEF")
    while i < n:
        ch = text[i]
        if not in_str:
            if ch == '"':
                in_str = True
                # Detect Windows drive ("C:\...") or UNC ("\\server\...") string literals
                rem = text[i + 1 : i + 5]
                is_win_path_str = (
                    (len(rem) >= 3 and rem[0].isalpha() and rem[1] == ":" and rem[2] == "\\")
                    or (len(rem) >= 2 and rem[0] == "\\" and rem[1] == "\\")
                )
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = False
            is_win_path_str = False
            out.append(ch)
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n:
                nxt = text[i + 1]
                if nxt == "\\":
                    out.append("\\\\")
                    i += 2
                    continue
                if is_win_path_str and nxt in path_ambiguous:
                    out.append("\\\\")
                    i += 1
                    continue
                if nxt in valid_simple:
                    out.append("\\")
                    out.append(nxt)
                    i += 2
                    continue
                if nxt == "u" and i + 5 < n and all(c in hex_chars for c in text[i + 2 : i + 6]):
                    out.append(text[i : i + 6])
                    i += 6
                    continue
                out.append("\\\\")
                i += 1
                continue
            out.append("\\\\")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _close_truncated_json(text: str) -> str:
    """Append missing closing quote/brackets/braces for truncated JSON tool arguments."""
    stack: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]") and stack and stack[-1] == ch:
            stack.pop()
    repaired = text
    if in_str:
        if repaired.endswith("\\") and not repaired.endswith("\\\\"):
            repaired = repaired[:-1]
        repaired += '"'
    repaired = _TRAILING_COMMA_RE.sub(r"\1", repaired)
    stripped_end = repaired.rstrip()
    if stripped_end.endswith(","):
        repaired = stripped_end[:-1]
    if stack:
        repaired += "".join(reversed(stack))
    return _TRAILING_COMMA_RE.sub(r"\1", repaired)


def _repair_tool_args_json(raw: str) -> dict[str, Any] | None:
    """Deterministically repair common malformed tool-call JSON (Windows ``\\``, trailing commas, missing ``}``)."""
    candidate = (raw or "").strip()
    if not candidate:
        return {}
    fence = _FENCE_STRIP_RE.match(candidate)
    if fence:
        candidate = fence.group(1).strip()

    attempts = [
        _TRAILING_COMMA_RE.sub(r"\1", candidate),
        _escape_invalid_backslashes_in_json(candidate),
    ]
    escaped_and_clean = _TRAILING_COMMA_RE.sub(r"\1", attempts[-1])
    attempts.append(escaped_and_clean)
    attempts.append(_close_truncated_json(escaped_and_clean))

    seen: set[str] = set()
    for text in attempts:
        if not text or text in seen:
            continue
        seen.add(text)
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_error_detail(body: bytes, secret: str = "") -> str:
    """Extract a compact, secret-safe single-line error detail from HTTP error bodies."""
    if not body:
        return ""
    raw_text = body.decode("utf-8", errors="replace").strip()
    if not raw_text:
        return ""
    msg = ""
    try:
        payload = json.loads(raw_text)
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        detail = payload.get("detail")
        err = payload.get("error")
        if isinstance(detail, str) and detail.strip():
            msg = detail
        elif detail is not None and detail != "":
            msg = str(detail)
        elif isinstance(err, dict) and err.get("message"):
            msg = str(err["message"])
        elif isinstance(err, str) and err.strip():
            msg = err
    elif not raw_text.lstrip().startswith("<"):
        msg = raw_text

    msg = " ".join(msg.split())
    if not msg:
        return ""
    msg = redact_secrets(msg, extra_secrets=(secret,) if secret else ())
    if len(msg) > 240:
        msg = msg[:237] + "..."
    return msg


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
        egress_policy: EgressPolicy | None = None,
        api_mode: Literal["colab", "openai_compatible"] = "colab",
        stt_model: str = "whisper-large-v3-turbo",
        health_cache_ttl_s: float = 45.0,
    ) -> None:
        if api_mode not in ("colab", "openai_compatible"):
            raise GatewayConfigError(
                f"Unsupported api_mode {api_mode!r}; expected 'colab' or 'openai_compatible'"
            )
        self._settings = settings
        self._api_mode: Literal["colab", "openai_compatible"] = api_mode
        self._stt_model = (stt_model or "whisper-large-v3-turbo").strip() or "whisper-large-v3-turbo"
        self._health_cache_ttl_s = max(0.0, float(health_cache_ttl_s))
        self._health_cache: GatewayHealth | None = None
        self._health_cache_at: float = 0.0

        self.base_url = validate_gateway_url(settings.gateway_url)
        resolver = getattr(settings, "resolve_gateway_token", None)
        token = (resolver() if callable(resolver) else (settings.gateway_token or "")).strip()
        if not token:
            raise GatewayConfigError("Gateway Bearer token must not be empty")
        self._token = token
        self._egress_policy: EgressPolicy | None = egress_policy
        self._enforce_egress()

        headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
        if self._api_mode == "colab":
            headers["X-Pinggy-No-Screen"] = "1"
            headers["ngrok-skip-browser-warning"] = "1"

        client_timeout = httpx.Timeout(connect=8.0, read=timeout, write=30.0, pool=8.0)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            follow_redirects=False,
            http2=_http2_available(),
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
            timeout=client_timeout,
            transport=transport,
        )
        self._last_request_t: float = 0.0
        self._abort_event = asyncio.Event()
        self._abort_epoch = 0
        self._abort_waiters: set[asyncio.Event] = set()
        self._active_responses: set[httpx.Response] = set()
        self._closing_tasks: set[asyncio.Task[Any]] = set()
        self._supports_stream_options: bool = True
        self._supports_reasoning_effort: bool = True
        self._supports_thinking: bool = True
        self._supports_tool_choice: bool = True
        self._last_stream_saw_reasoning: bool = False
        self._context_limit: int | None = None

    @property
    def _active_response(self) -> httpx.Response | None:
        return next(iter(self._active_responses), None)

    @property
    def api_mode(self) -> Literal["colab", "openai_compatible"]:
        return self._api_mode

    @property
    def stt_model(self) -> str:
        return self._stt_model

    @property
    def context_limit(self) -> int:
        if self._context_limit is not None:
            return self._context_limit
        if self._health_cache is not None and self._health_cache.context_limit > 0:
            return self._health_cache.context_limit
        return _DEFAULT_OPENAI_CONTEXT_LIMIT if self._api_mode == "openai_compatible" else _DEFAULT_COLAB_CONTEXT_LIMIT

    @property
    def egress_policy(self) -> EgressPolicy | None:
        return self._egress_policy

    def set_egress_policy(self, policy: EgressPolicy | None) -> None:
        """Update the active egress policy enforced before outbound gateway calls."""
        self._egress_policy = policy

    def _enforce_egress(self) -> None:
        if self._egress_policy is not None:
            self.base_url = self._egress_policy.check_gateway_url(self.base_url)

    def _endpoint_url(self, suffix: str) -> str:
        """Join ``suffix`` onto ``base_url`` while preserving any path prefix."""
        clean = suffix.lstrip("/")
        base = self.base_url.rstrip("/")
        return f"{base}/{clean}" if clean else base

    def _scrub(self, text: str) -> str:
        return redact_secrets(text, extra_secrets=(self._token,) if self._token else ())

    async def aclose(self) -> None:
        await self._client.aclose()

    async def prewarm(self, *, force: bool = False) -> None:
        """Warm the TCP/TLS socket with a zero-payload HEAD request obeying EgressPolicy."""
        try:
            self._enforce_egress()
        except EgressError:
            return
        now = time.monotonic()
        if not force and self._last_request_t > 0.0 and (now - self._last_request_t) < _PREWARM_MIN_INTERVAL_S:
            return
        url = self._endpoint_url("models" if self._api_mode == "openai_compatible" else "health")
        try:
            await self._client.head(url, timeout=3.0)
            self._last_request_t = time.monotonic()
        except (httpx.HTTPError, OSError, asyncio.TimeoutError):
            pass

    @staticmethod
    async def _close_response_safely(resp: httpx.Response) -> None:
        try:
            await resp.aclose()
        except Exception:
            pass

    def abort(self) -> None:
        """Abort any active SSE chat stream or pending retry backoff (e.g. from F12 KillSwitch)."""
        self._abort_epoch += 1
        self._abort_event.set()
        for waiter in tuple(self._abort_waiters):
            waiter.set()
        resps = tuple(self._active_responses)
        if resps:
            try:
                loop = asyncio.get_running_loop()
                for resp in resps:
                    task = loop.create_task(self._close_response_safely(resp))
                    self._closing_tasks.add(task)
                    task.add_done_callback(self._closing_tasks.discard)
            except RuntimeError:
                pass

    @staticmethod
    async def _sleep_backoff(delay: float, cancel_event: asyncio.Event) -> bool:
        """Sleep ``delay`` seconds unless ``cancel_event`` fires; return True if retry should proceed."""
        if cancel_event.is_set():
            return False
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=delay)
            return False
        except asyncio.TimeoutError:
            return not cancel_event.is_set()

    def _raise_for_status(self, resp: httpx.Response) -> None:
        code = resp.status_code
        if code in (401, 403):
            raise GatewayAuthError(f"Gateway rejected Bearer credentials (HTTP {code})")
        if code == 429:
            detail = _extract_error_detail(resp.content, self._token)
            raise GatewayUnavailableError(
                f"Gateway rate-limited (HTTP 429): {detail}" if detail else "Gateway rate-limited (HTTP 429)",
                kind="rate_limit",
                status_code=429,
                retryable=True,
            )
        if code in (502, 503, 504):
            raise GatewayUnavailableError(
                f"Gateway tunnel unavailable (HTTP {code})",
                kind="unavailable",
                status_code=code,
                retryable=True,
            )
        if code >= 300:
            detail = _extract_error_detail(resp.content, self._token)
            raise GatewayUnavailableError(
                f"Unexpected gateway HTTP {code}: {detail}" if detail else f"Unexpected gateway HTTP {code}",
                kind="http_error",
                status_code=code,
                retryable=code >= 500,
            )

    async def _request_with_retry(
        self,
        make_request: Callable[[], Awaitable[httpx.Response]],
        *,
        timeout_label: str,
        transport_label: str,
    ) -> httpx.Response:
        """Execute a unary gateway request with transient retry and abort support."""
        cancel_ev = asyncio.Event()
        start_epoch = self._abort_epoch
        self._abort_waiters.add(cancel_ev)
        try:
            for attempt in range(len(_RETRY_BACKOFFS) + 1):
                if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                    raise GatewayUnavailableError("Gateway request aborted", kind="aborted", retryable=False)
                try:
                    resp = await make_request()
                    self._last_request_t = time.monotonic()
                except _RETRYABLE_EXCEPTIONS as exc:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        raise GatewayUnavailableError("Gateway request aborted", kind="aborted", retryable=False) from exc
                    if attempt < len(_RETRY_BACKOFFS):
                        if await self._sleep_backoff(_RETRY_BACKOFFS[attempt], cancel_ev):
                            continue
                        raise GatewayUnavailableError("Gateway request aborted", kind="aborted", retryable=False) from exc
                    if isinstance(exc, httpx.ConnectError):
                        raise GatewayUnavailableError(
                            self._scrub(f"Gateway unreachable: {exc}"),
                            kind="unreachable",
                            retryable=True,
                        ) from exc
                    raise GatewayUnavailableError(
                        self._scrub(f"{timeout_label}: {exc}"),
                        kind="timeout",
                        retryable=True,
                    ) from exc
                except httpx.TimeoutException as exc:
                    raise GatewayUnavailableError(
                        self._scrub(f"{timeout_label}: {exc}"),
                        kind="timeout",
                        retryable=True,
                    ) from exc
                except httpx.HTTPError as exc:
                    raise GatewayUnavailableError(
                        self._scrub(f"{transport_label}: {exc}"),
                        kind="unreachable",
                        retryable=True,
                    ) from exc

                if resp.status_code in _RETRYABLE_STATUS_CODES:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        raise GatewayUnavailableError(
                            "Gateway request aborted",
                            kind="aborted",
                            status_code=resp.status_code,
                            retryable=False,
                        )
                    if attempt < len(_RETRY_BACKOFFS):
                        if await self._sleep_backoff(_RETRY_BACKOFFS[attempt], cancel_ev):
                            continue
                        raise GatewayUnavailableError(
                            "Gateway request aborted",
                            kind="aborted",
                            status_code=resp.status_code,
                            retryable=False,
                        )

                self._raise_for_status(resp)
                return resp
        finally:
            self._abort_waiters.discard(cancel_ev)
        raise GatewayUnavailableError("Gateway request failed after retries", kind="unavailable", retryable=True)

    async def health(self) -> GatewayHealth:
        """Fetch gateway health (cached ``GET <prefix>/models`` in ``openai_compatible`` mode)."""
        self._enforce_egress()
        if self._api_mode == "openai_compatible":
            now = time.monotonic()
            if (
                self._health_cache is not None
                and self._health_cache_ttl_s > 0.0
                and (now - self._health_cache_at) < self._health_cache_ttl_s
            ):
                return self._health_cache

            url = self._endpoint_url("models")
            resp = await self._request_with_retry(
                lambda: self._client.get(url, timeout=_HEALTH_TIMEOUT_S),
                timeout_label="Gateway health timed out",
                transport_label="Gateway transport error",
            )
            try:
                payload = resp.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise ValueError("missing 'data' list in /models response")
                model_ids = [
                    str(item["id"]).strip()
                    for item in payload["data"]
                    if isinstance(item, dict) and item.get("id")
                ]
                configured_vlm = (self._settings.vlm_model or "").strip()
                resolved_vlm = configured_vlm or (model_ids[0] if model_ids else "unknown")
                health_obj = GatewayHealth(
                    status="ok",
                    gpu="Cloud OpenAI-Compatible API",
                    vram_free_mb=0,
                    vlm_model=resolved_vlm,
                    stt_model=self._stt_model,
                    context_limit=_DEFAULT_OPENAI_CONTEXT_LIMIT,
                )
            except (ValueError, ValidationError, TypeError) as exc:
                raise GatewayBadResponseError(self._scrub(f"Invalid /models payload: {exc}")) from exc

            self._context_limit = health_obj.context_limit
            self._health_cache = health_obj
            self._health_cache_at = time.monotonic()
            return health_obj

        url = self._endpoint_url("health")
        resp = await self._request_with_retry(
            lambda: self._client.get(url, timeout=_HEALTH_TIMEOUT_S),
            timeout_label="Gateway health timed out",
            transport_label="Gateway transport error",
        )
        try:
            health_obj = GatewayHealth.model_validate(resp.json())
        except (ValueError, ValidationError) as exc:
            raise GatewayBadResponseError(self._scrub(f"Invalid /health payload: {exc}")) from exc
        if health_obj.context_limit > 0:
            self._context_limit = health_obj.context_limit
        return health_obj

    async def check_health(self) -> GatewayHealth:
        """Backward-compatible alias for :meth:`health`."""
        return await self.health()

    async def transcribe(self, wav_bytes: bytes, prompt: str = "", language: str = "en") -> str:
        self._enforce_egress()
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data: dict[str, str] = {"language": language, "prompt": prompt}
        if self._api_mode == "openai_compatible":
            data["model"] = self._stt_model
            url = self._endpoint_url("audio/transcriptions")
        else:
            url = self._endpoint_url("v1/audio/transcriptions")

        resp = await self._request_with_retry(
            lambda: self._client.post(url, files=files, data=data),
            timeout_label="Transcription timed out",
            transport_label="Transcription transport error",
        )
        try:
            payload = resp.json()
            text = payload["text"]
        except (ValueError, KeyError, TypeError) as exc:
            raise GatewayBadResponseError(self._scrub(f"Invalid {url} response: {exc}")) from exc
        return str(text).strip()

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = 0.75,
        frequency_penalty: float | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        thinking_level: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream OpenAI-compatible SSE chunks as structured events (never raises HTTP/network exceptions)."""
        self._enforce_egress()
        cancel_ev = asyncio.Event()
        start_epoch = self._abort_epoch
        self._abort_waiters.add(cancel_ev)
        effective_model = model or self._settings.vlm_model
        is_deepseek = _is_deepseek_target(effective_model, self.base_url)
        norm_thinking = (thinking_level or "").strip().lower()
        norm_reasoning = (reasoning_effort or "").strip().lower()
        body: dict[str, Any] = {
            "model": effective_model,
            "messages": messages,
            "stream": True,
        }
        if self._supports_stream_options:
            body["stream_options"] = {"include_usage": True}
        if tools is not None:
            body["tools"] = tools
        if self._supports_tool_choice and tool_choice is not None and bool(tools):
            if isinstance(tool_choice, str):
                cleaned_tool_choice = tool_choice.strip()
                if cleaned_tool_choice:
                    body["tool_choice"] = cleaned_tool_choice
            else:
                body["tool_choice"] = tool_choice
        if self._supports_reasoning_effort:
            eff_reasoning: str | None = None
            if norm_reasoning:
                eff_reasoning = norm_reasoning
            elif norm_thinking and self._api_mode != "colab":
                eff_reasoning = _THINKING_TO_REASONING_EFFORT.get(norm_thinking)
                if eff_reasoning is None and is_deepseek and norm_thinking in ("off", "none"):
                    eff_reasoning = "none"
            if eff_reasoning is not None:
                body["reasoning_effort"] = eff_reasoning
        if (
            self._supports_thinking
            and is_deepseek
            and (norm_thinking in ("off", "none") or norm_reasoning in ("off", "none"))
        ):
            body["thinking"] = {"type": "disabled"}
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        eff_freq_penalty = (
            0.3
            if (frequency_penalty is None and self._api_mode == "colab" and not tools)
            else frequency_penalty
        )
        if eff_freq_penalty is not None:
            body["frequency_penalty"] = eff_freq_penalty

        url = self._endpoint_url(
            "chat/completions" if self._api_mode == "openai_compatible" else "v1/chat/completions"
        )

        tool_acc: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None
        saw_reasoning = False

        retried_without_stream_options = False
        retried_without_reasoning_effort = False
        retried_without_thinking = False
        retried_without_tool_choice = False
        attempt = 0

        try:
            while attempt <= len(_RETRY_BACKOFFS):
                if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                    yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                    return

                tool_acc = {}
                ready_emitted: set[int] = set()
                finish_reason = None
                usage = None
                saw_reasoning = False
                self._last_stream_saw_reasoning = False
                first_event_seen = False
                retry_delay: float | None = None
                retry_without_optional_param = False

                try:
                    async with self._client.stream("POST", url, json=body) as resp:
                        self._last_request_t = time.monotonic()
                        self._active_responses.add(resp)
                        try:
                            if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                                return
                            code = resp.status_code
                            if code in (401, 403):
                                yield {
                                    "type": "error",
                                    "kind": "auth",
                                    "status": code,
                                    "retryable": False,
                                    "message": f"Gateway authentication failed (HTTP {code})",
                                }
                                return
                            if code in _RETRYABLE_STATUS_CODES:
                                if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                    yield {
                                        "type": "error",
                                        "kind": "aborted",
                                        "retryable": False,
                                        "message": "Stream aborted",
                                    }
                                    return
                                if attempt < len(_RETRY_BACKOFFS):
                                    retry_delay = _RETRY_BACKOFFS[attempt]
                                else:
                                    msg = (
                                        f"Gateway rate-limited (HTTP {code})"
                                        if code == 429
                                        else f"Gateway tunnel unavailable (HTTP {code})"
                                    )
                                    yield {
                                        "type": "error",
                                        "kind": "rate_limit" if code == 429 else "unavailable",
                                        "status": code,
                                        "retryable": True,
                                        "message": msg,
                                    }
                                    return
                            elif 300 <= code < 400:
                                yield {
                                    "type": "error",
                                    "kind": "redirect",
                                    "status": code,
                                    "retryable": True,
                                    "message": f"Gateway redirected unexpectedly (HTTP {code})",
                                }
                                return
                            elif code >= 400:
                                raw_err = await resp.aread()
                                detail = _extract_error_detail(raw_err, self._token)
                                raw_lower = raw_err.decode("utf-8", errors="replace").lower()
                                searchable_lower = (
                                    detail.lower()
                                    if raw_err.lstrip().startswith(b"<")
                                    else f"{detail.lower()} {raw_lower}"
                                )
                                if code == 400:
                                    if (
                                        not retried_without_stream_options
                                        and "stream_options" in body
                                        and "stream_options" in searchable_lower
                                    ):
                                        self._supports_stream_options = False
                                        body.pop("stream_options", None)
                                        retried_without_stream_options = True
                                        retry_without_optional_param = True
                                    if (
                                        not retried_without_reasoning_effort
                                        and "reasoning_effort" in body
                                        and "reasoning_effort" in searchable_lower
                                    ):
                                        self._supports_reasoning_effort = False
                                        body.pop("reasoning_effort", None)
                                        retried_without_reasoning_effort = True
                                        retry_without_optional_param = True
                                    if (
                                        not retried_without_thinking
                                        and "thinking" in body
                                        and "thinking" in searchable_lower
                                    ):
                                        self._supports_thinking = False
                                        body.pop("thinking", None)
                                        retried_without_thinking = True
                                        retry_without_optional_param = True
                                    if (
                                        not retried_without_tool_choice
                                        and "tool_choice" in body
                                        and "tool_choice" in searchable_lower
                                    ):
                                        self._supports_tool_choice = False
                                        body.pop("tool_choice", None)
                                        retried_without_tool_choice = True
                                        retry_without_optional_param = True
                                if not retry_without_optional_param:
                                    kind = "server" if code >= 500 else "client"
                                    yield {
                                        "type": "error",
                                        "kind": kind,
                                        "status": code,
                                        "retryable": False,
                                        "message": f"Gateway returned HTTP {code}: {detail}" if detail else f"Gateway returned HTTP {code}",
                                    }
                                    return
                            else:
                                lines_iter = resp.aiter_lines().__aiter__()
                                abort_task = asyncio.create_task(cancel_ev.wait())
                                next_line_task: asyncio.Task[str] | None = None
                                try:
                                    while True:
                                        if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                            yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                                            return

                                        next_line_task = asyncio.create_task(lines_iter.__anext__())
                                        done_set, _ = await asyncio.wait(
                                            {next_line_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
                                        )

                                        if abort_task in done_set or cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                            if next_line_task not in done_set:
                                                next_line_task.cancel()
                                                try:
                                                    await next_line_task
                                                except (asyncio.CancelledError, Exception):
                                                    pass
                                            elif not next_line_task.cancelled():
                                                try:
                                                    next_line_task.exception()
                                                except Exception:
                                                    pass
                                            next_line_task = None
                                            yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                                            return

                                        try:
                                            line = next_line_task.result()
                                        except StopAsyncIteration:
                                            next_line_task = None
                                            break
                                        next_line_task = None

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

                                        if isinstance(chunk, dict) and chunk.get("error"):
                                            raw_err = chunk["error"]
                                            err_msg = (
                                                str(raw_err.get("message") or raw_err)
                                                if isinstance(raw_err, dict)
                                                else str(raw_err)
                                            )
                                            err_msg = self._scrub(err_msg)
                                            yield {
                                                "type": "error",
                                                "kind": "gateway",
                                                "retryable": True,
                                                "message": f"Gateway stream error: {err_msg}",
                                            }
                                            return

                                        if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                                            usage = chunk["usage"]

                                        choices = chunk.get("choices") if isinstance(chunk, dict) else None
                                        if not choices:
                                            continue
                                        first_event_seen = True
                                        choice = choices[0]
                                        if choice.get("finish_reason"):
                                            finish_reason = choice["finish_reason"]

                                        delta = choice.get("delta") or {}
                                        if delta.get("reasoning_content") or delta.get("reasoning"):
                                            saw_reasoning = True
                                        content = delta.get("content")
                                        if content:
                                            yield {"type": "delta", "content": content}

                                        for tc in delta.get("tool_calls") or []:
                                            idx = int(tc.get("index", 0))
                                            if idx not in tool_acc:
                                                for prev_idx in sorted(tool_acc):
                                                    if prev_idx < idx and prev_idx not in ready_emitted:
                                                        ready_obj = _try_build_tool_call_obj(
                                                            prev_idx, tool_acc[prev_idx]
                                                        )
                                                        if ready_obj is not None:
                                                            ready_emitted.add(prev_idx)
                                                            yield {
                                                                "type": "tool_call_ready",
                                                                "tool_call": ready_obj,
                                                            }
                                            entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                                            if tc.get("id"):
                                                entry["id"] = tc["id"]
                                            fn = tc.get("function") or {}
                                            if fn.get("name"):
                                                name_part = str(fn["name"])
                                                if not entry["name"]:
                                                    entry["name"] = name_part
                                                elif name_part != entry["name"] and not entry["name"].endswith(name_part):
                                                    entry["name"] += name_part
                                            if fn.get("arguments"):
                                                entry["arguments"] += fn["arguments"]

                                        if choice.get("finish_reason") == "tool_calls":
                                            for prev_idx in sorted(tool_acc):
                                                if prev_idx not in ready_emitted:
                                                    ready_obj = _try_build_tool_call_obj(
                                                        prev_idx, tool_acc[prev_idx]
                                                    )
                                                    if ready_obj is not None:
                                                        ready_emitted.add(prev_idx)
                                                        yield {
                                                            "type": "tool_call_ready",
                                                            "tool_call": ready_obj,
                                                        }
                                finally:
                                    if next_line_task is not None and not next_line_task.done():
                                        next_line_task.cancel()
                                        try:
                                            await next_line_task
                                        except (asyncio.CancelledError, Exception):
                                            pass
                                    if not abort_task.done():
                                        abort_task.cancel()
                                        try:
                                            await abort_task
                                        except (asyncio.CancelledError, Exception):
                                            pass
                        finally:
                            self._active_responses.discard(resp)

                except _RETRYABLE_EXCEPTIONS as exc:
                    if not first_event_seen and (cancel_ev.is_set() or self._abort_epoch != start_epoch):
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    if not first_event_seen and attempt < len(_RETRY_BACKOFFS):
                        retry_delay = _RETRY_BACKOFFS[attempt]
                    elif isinstance(exc, httpx.ConnectError):
                        yield {
                            "type": "error",
                            "kind": "unreachable",
                            "retryable": True,
                            "message": self._scrub(f"Gateway unreachable: {exc}"),
                        }
                        return
                    else:
                        yield {
                            "type": "error",
                            "kind": "timeout",
                            "retryable": True,
                            "message": self._scrub(f"Gateway timed out: {exc}"),
                        }
                        return
                except httpx.TimeoutException as exc:
                    yield {"type": "error", "kind": "timeout", "retryable": True, "message": self._scrub(f"Gateway timed out: {exc}")}
                    return
                except (httpx.RemoteProtocolError, httpx.StreamError, httpx.ReadError) as exc:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                    else:
                        yield {
                            "type": "error",
                            "kind": "stream_interrupted",
                            "retryable": True,
                            "message": self._scrub(f"Stream interrupted: {exc}"),
                        }
                    return
                except httpx.HTTPError as exc:
                    yield {"type": "error", "kind": "unreachable", "retryable": True, "message": self._scrub(f"Transport error: {exc}")}
                    return

                if retry_without_optional_param:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    continue
                if retry_delay is not None:
                    if await self._sleep_backoff(retry_delay, cancel_ev) and not (
                        cancel_ev.is_set() or self._abort_epoch != start_epoch
                    ):
                        attempt += 1
                        continue
                    yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                    return
                break
        finally:
            self._abort_waiters.discard(cancel_ev)

        for idx in sorted(tool_acc):
            entry = tool_acc[idx]
            raw_args = entry["arguments"] or "{}"
            try:
                parsed_args = json.loads(raw_args)
            except ValueError as exc:
                repaired = _repair_tool_args_json(raw_args)
                if repaired is None:
                    yield {
                        "type": "error",
                        "kind": "bad_tool_call",
                        "retryable": False,
                        "message": f"Invalid JSON arguments for tool {entry['name']!r}: {exc}",
                    }
                    return
                parsed_args = repaired
            yield {
                "type": "tool_call",
                "id": entry["id"] or f"call_{idx}",
                "name": entry["name"],
                "arguments": parsed_args,
            }

        self._last_stream_saw_reasoning = saw_reasoning
        yield {
            "type": "done",
            "finish_reason": finish_reason or "stop",
            "usage": usage,
        }
