"""Async Google Gemini Cloud client implementing IMA's GatewayClient interface."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ima.client.gateway_client import (
    GatewayAuthError,
    GatewayBadResponseError,
    GatewayError,
    GatewayUnavailableError,
    _extract_error_detail,
)
from ima.models import GatewayHealth
from ima.security.egress import EgressError, EgressPolicy
from ima.security.redact import redact_secrets

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_PREWARM_MIN_INTERVAL_S = 20.0
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})


def _http2_available() -> bool:
    """Return True when the optional ``h2`` package is installed for HTTP/2 multiplexing."""
    try:
        return importlib.util.find_spec("h2") is not None
    except (ImportError, ValueError):
        return False
_RETRY_DELAYS = (0.35, 0.85)
_SUPPORTED_SCHEMA_TYPES = frozenset({"OBJECT", "STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY"})
_ALLOWED_SCHEMA_KEYS = frozenset(
    {"type", "description", "properties", "required", "items", "enum", "nullable", "format"}
)


_GEMINI_25_THINKING_BUDGETS: dict[str, int] = {
    "off": 0,
    "none": 0,
    "minimal": 0,
    "low": 512,
    "medium": 1024,
    "high": 2048,
    "max": 4096,
}

_GEMINI_TOOL_CHOICE_MODES: dict[str, str] = {
    "none": "NONE",
    "auto": "AUTO",
    "required": "ANY",
    "any": "ANY",
}


def _thinking_config_for_model(model: str, *, thinking_level: str | None = None) -> dict[str, Any] | None:
    """Return the model-appropriate thinkingConfig payload, or None to omit it."""
    m = model.strip().lower().removeprefix("models/")
    if m.startswith("gemini-2.5"):
        if thinking_level is not None and thinking_level.strip():
            level = thinking_level.strip().lower()
            return {"thinkingBudget": _GEMINI_25_THINKING_BUDGETS.get(level, 0)}
        return {"thinkingBudget": 512 if "pro" in m else 0}
    if m.startswith("gemini-3.8") or m.startswith("gemini-4") or "pro" in m:
        if thinking_level is not None and thinking_level.strip():
            lvl = thinking_level.strip().lower()
            return {"thinkingLevel": "high" if lvl == "max" else lvl}
        return {"thinkingLevel": "low"}
    if m.startswith("gemini-3"):
        if thinking_level is not None and thinking_level.strip():
            lvl = thinking_level.strip().lower()
            return {"thinkingLevel": "high" if lvl == "max" else lvl}
        return {"thinkingLevel": "minimal"}
    return None


def _sanitize_schema(schema: Any) -> dict[str, Any]:
    """Recursively convert an OpenAI JSON Schema dict into Gemini's Schema subset."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT"}

    out: dict[str, Any] = {}
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [str(t).strip() for t in raw_type if str(t).strip().lower() != "null"]
        if any(str(t).strip().lower() == "null" for t in raw_type):
            out["nullable"] = True
        raw_type = non_null[0] if non_null else "string"

    if isinstance(raw_type, str) and raw_type.strip():
        upper_type = raw_type.strip().upper()
        if upper_type in _SUPPORTED_SCHEMA_TYPES:
            out["type"] = upper_type
    elif "properties" in schema:
        out["type"] = "OBJECT"

    for key in _ALLOWED_SCHEMA_KEYS:
        if key == "type" or key not in schema:
            continue
        val = schema[key]
        if key == "properties":
            if isinstance(val, dict):
                out["properties"] = {
                    str(prop_name): _sanitize_schema(prop_schema)
                    for prop_name, prop_schema in val.items()
                }
        elif key == "items":
            if isinstance(val, list) and val:
                out["items"] = _sanitize_schema(val[0])
            elif isinstance(val, dict):
                out["items"] = _sanitize_schema(val)
        elif key == "required":
            if isinstance(val, list):
                out["required"] = [str(item) for item in val]
        elif key == "enum":
            if isinstance(val, list):
                out["enum"] = list(val)
        elif key == "description" and val is not None:
            out["description"] = str(val)
        elif key == "nullable":
            out["nullable"] = bool(val)
        elif key == "format" and val is not None:
            out["format"] = str(val)

    return out


def _translate_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Translate OpenAI-style function tool definitions into Gemini functionDeclarations."""
    if not tools:
        return None
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" or "function" in tool else tool
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        decl: dict[str, Any] = {"name": name}
        desc = fn.get("description")
        if isinstance(desc, str) and desc.strip():
            decl["description"] = desc
        params = fn.get("parameters")
        if isinstance(params, dict) and params:
            decl["parameters"] = _sanitize_schema(params)
        declarations.append(decl)
    if not declarations:
        return None
    return [{"functionDeclarations": declarations}]


def _content_to_text(content: Any) -> str:
    """Extract plain text from string, list-of-parts, or dict content."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(c for c in chunks if c)
    if isinstance(content, dict):
        return json.dumps(content)
    return str(content)


def _translate_part(part: Any) -> dict[str, Any] | None:
    """Translate a single OpenAI content item into a Gemini part dict."""
    if isinstance(part, str):
        return {"text": part} if part else None
    if not isinstance(part, dict):
        return None
    ptype = part.get("type")
    if ptype == "text":
        text = str(part.get("text") or "")
        return {"text": text} if text else None
    if ptype == "image_url":
        img = part.get("image_url")
        url = img.get("url") if isinstance(img, dict) else img
        if not isinstance(url, str):
            return None
        url = url.strip()
        if url.startswith("data:") and ";base64," in url:
            header, b64_data = url[5:].split(";base64,", 1)
            mime_type = header.split(";", 1)[0].strip() or "image/png"
            return {"inlineData": {"mimeType": mime_type, "data": b64_data}}
    return None


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    """Parse tool call arguments from dict or JSON string."""
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError:
            return {"raw": raw_args}
    return {}


def _extract_thought_signature(tc: dict[str, Any]) -> str | None:
    """Extract a Gemini thoughtSignature from direct or OpenAI extra_content fields."""
    sig = tc.get("thought_signature") or tc.get("thoughtSignature")
    if isinstance(sig, str) and sig:
        return sig
    extra = tc.get("extra_content")
    if isinstance(extra, dict):
        google = extra.get("google")
        if isinstance(google, dict):
            nested = google.get("thought_signature") or google.get("thoughtSignature")
            if isinstance(nested, str) and nested:
                return nested
    return None


def _is_synthetic_call_id(call_id: str) -> bool:
    return bool(re.fullmatch(r"call_\d+", call_id))


def _translate_messages(
    messages: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Translate OpenAI chat messages into Gemini (systemInstruction, contents)."""
    system_texts: list[str] = []
    contents: list[dict[str, Any]] = []
    tool_id_to_name: dict[str, str] = {}

    def append_turn(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")

        if role == "system":
            text = _content_to_text(content).strip()
            if text:
                system_texts.append(text)
            continue

        if role == "tool":
            call_id = str(msg.get("tool_call_id") or msg.get("id") or "").strip()
            fn_name = str(msg.get("name") or tool_id_to_name.get(call_id) or "tool").strip()
            result_text = _content_to_text(content)
            fn_resp: dict[str, Any] = {
                "name": fn_name,
                "response": {"result": result_text},
            }
            if call_id and not _is_synthetic_call_id(call_id):
                fn_resp["id"] = call_id
            append_turn("user", [{"functionResponse": fn_resp}])
            continue

        gemini_role = "model" if role == "assistant" else "user"
        parts: list[dict[str, Any]] = []

        if isinstance(content, str):
            if content:
                parts.append({"text": content})
        elif isinstance(content, list):
            for item in content:
                translated = _translate_part(item)
                if translated is not None:
                    parts.append(translated)

        if gemini_role == "model":
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or tc.get("name") or "").strip()
                if not fn_name:
                    continue
                tc_id = str(tc.get("id") or "").strip()
                if tc_id:
                    tool_id_to_name[tc_id] = fn_name
                raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
                fc_obj: dict[str, Any] = {"name": fn_name, "args": _parse_tool_args(raw_args)}
                part_obj: dict[str, Any] = {"functionCall": fc_obj}
                thought_sig = _extract_thought_signature(tc)
                if thought_sig is not None:
                    part_obj["thoughtSignature"] = thought_sig
                parts.append(part_obj)

        append_turn(gemini_role, parts)

    system_instruction = (
        {"parts": [{"text": "\n\n".join(system_texts)}]}
        if system_texts
        else None
    )
    return system_instruction, contents


def _strip_wrapping_quotes(text: str) -> str:
    """Trim whitespace and balanced surrounding quotes from STT transcripts."""
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


class GeminiClient:
    """Async Google Gemini Cloud client matching IMA's GatewayClient interface."""

    def __init__(
        self,
        api_key: str = "",
        *,
        model: str = "gemini-3.5-flash-lite",
        stt_model: str = "gemini-3.5-flash-lite",
        timeout: float = 90.0,
        health_cache_ttl_s: float = 45.0,
        egress_policy: EgressPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        resolved_key = (
            (api_key or "").strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not resolved_key:
            raise GatewayAuthError("Missing GEMINI_API_KEY")

        self._api_key = resolved_key
        self._base_url = GEMINI_BASE_URL
        self._model = (model or "gemini-3.5-flash-lite").strip()
        self._stt_model = (stt_model or "gemini-3.5-flash-lite").strip()
        self._timeout = float(timeout)
        self._health_cache_ttl_s = float(health_cache_ttl_s)
        self._egress_policy: EgressPolicy | None = egress_policy
        self._enforce_egress()

        self._client = httpx.AsyncClient(
            headers={"x-goog-api-key": self._api_key},
            follow_redirects=False,
            http2=_http2_available(),
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=60.0),
            timeout=httpx.Timeout(connect=8.0, read=self._timeout, write=30.0, pool=8.0),
            transport=transport,
        )
        self._last_request_t: float = 0.0
        self._health_cache: tuple[float, GatewayHealth] | None = None
        self._abort_event = asyncio.Event()
        self._abort_epoch = 0
        self._abort_waiters: set[asyncio.Event] = set()
        self._active_responses: set[httpx.Response] = set()
        self._closing_tasks: set[asyncio.Task[Any]] = set()
        self._last_stream_saw_reasoning: bool = False

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def is_aborted(self) -> bool:
        return self._abort_event.is_set()

    @property
    def model(self) -> str:
        return self._model

    @property
    def stt_model(self) -> str:
        return self._stt_model

    @property
    def egress_policy(self) -> EgressPolicy | None:
        return self._egress_policy

    def set_egress_policy(self, policy: EgressPolicy | None) -> None:
        """Update the active egress policy enforced before outbound Gemini API calls."""
        self._egress_policy = policy

    def _enforce_egress(self) -> None:
        if self._egress_policy is not None:
            self._base_url = self._egress_policy.check_gateway_url(self._base_url)

    def _endpoint_url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    def _scrub(self, text: str) -> str:
        return redact_secrets(text, extra_secrets=(self._api_key,) if self._api_key else ())

    @staticmethod
    async def _close_response_safely(resp: httpx.Response) -> None:
        try:
            await resp.aclose()
        except Exception:
            pass

    def abort(self) -> None:
        """Abort any active SSE chat stream (e.g. from F12 KillSwitch)."""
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

    async def close(self) -> None:
        """Close the underlying httpx AsyncClient."""
        await self._client.aclose()

    async def aclose(self) -> None:
        """GatewayClient-compatible alias for close()."""
        await self.close()

    async def prewarm(self, *, force: bool = False) -> None:
        """Warm the TCP/TLS socket with a zero-payload HEAD request obeying EgressPolicy."""
        try:
            self._enforce_egress()
        except EgressError:
            return
        now = time.monotonic()
        if not force and self._last_request_t > 0.0 and (now - self._last_request_t) < _PREWARM_MIN_INTERVAL_S:
            return
        url = self._endpoint_url(f"models/{self._model}")
        try:
            await self._client.head(url, timeout=3.0)
            self._last_request_t = time.monotonic()
        except (httpx.HTTPError, OSError, asyncio.TimeoutError):
            pass

    async def _sleep_unless_aborted(self, delay: float) -> bool:
        """Sleep for ``delay`` seconds, returning False early if abort() was triggered."""
        cancel_ev = asyncio.Event()
        start_epoch = self._abort_epoch
        self._abort_waiters.add(cancel_ev)
        try:
            if self._abort_epoch != start_epoch:
                return False
            try:
                await asyncio.wait_for(cancel_ev.wait(), timeout=delay)
                return False
            except asyncio.TimeoutError:
                return self._abort_epoch == start_epoch and not cancel_ev.is_set()
        finally:
            self._abort_waiters.discard(cancel_ev)

    def _raise_for_status(self, resp: httpx.Response) -> None:
        code = resp.status_code
        if code in (401, 403):
            raise GatewayAuthError(f"Gemini rejected API key credentials (HTTP {code})")
        if code in _RETRYABLE_STATUS_CODES:
            detail = _extract_error_detail(resp.content, self._api_key)
            msg = f"Gemini temporarily unavailable (HTTP {code}): {detail}" if detail else f"Gemini temporarily unavailable (HTTP {code})"
            raise GatewayUnavailableError(
                msg,
                kind="unavailable",
                status_code=code,
                retryable=True,
            )
        if 300 <= code < 400:
            raise GatewayUnavailableError(
                f"Unexpected Gemini redirect (HTTP {code})",
                kind="redirect",
                status_code=code,
                retryable=True,
            )
        if code >= 400:
            detail = _extract_error_detail(resp.content, self._api_key)
            raise GatewayUnavailableError(
                f"Unexpected Gemini HTTP {code}: {detail}" if detail else f"Unexpected Gemini HTTP {code}",
                kind="http_error",
                status_code=code,
                retryable=code >= 500,
            )

    async def _request_with_retries(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = self._endpoint_url(path)
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                resp = await self._client.request(method, url, **kwargs)
                self._last_request_t = time.monotonic()
            except httpx.ConnectError as exc:
                if attempt < len(_RETRY_DELAYS) and await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]):
                    continue
                raise GatewayUnavailableError(
                    self._scrub(f"Gemini unreachable: {exc}"),
                    kind="unreachable",
                    retryable=True,
                ) from exc
            except httpx.TimeoutException as exc:
                if attempt < len(_RETRY_DELAYS) and await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]):
                    continue
                raise GatewayUnavailableError(
                    self._scrub(f"Gemini request timed out: {exc}"),
                    kind="timeout",
                    retryable=True,
                ) from exc
            except httpx.HTTPError as exc:
                if attempt < len(_RETRY_DELAYS) and await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]):
                    continue
                raise GatewayUnavailableError(
                    self._scrub(f"Gemini transport error: {exc}"),
                    kind="unreachable",
                    retryable=True,
                ) from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < len(_RETRY_DELAYS):
                if await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]):
                    continue
            return resp

        raise GatewayUnavailableError("Gemini request failed after retries", kind="unavailable", retryable=True)

    async def health(self) -> GatewayHealth:
        """Verify Gemini API access and return cached GatewayHealth metadata."""
        self._enforce_egress()
        now = time.monotonic()
        if self._health_cache is not None and self._health_cache_ttl_s > 0:
            cached_at, cached_health = self._health_cache
            if (now - cached_at) < self._health_cache_ttl_s:
                return cached_health

        resp = await self._request_with_retries("GET", f"models/{self._model}", timeout=8.0)
        self._raise_for_status(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise GatewayBadResponseError(self._scrub(f"Invalid Gemini /models payload: {exc}")) from exc
        if not isinstance(payload, dict):
            raise GatewayBadResponseError("Invalid Gemini /models payload: expected JSON object")

        health = GatewayHealth(
            status="ok",
            gpu="Google Gemini Cloud",
            vram_free_mb=0,
            vlm_model=self._model,
            stt_model=self._stt_model,
            context_limit=1_000_000,
        )
        if self._health_cache_ttl_s > 0:
            self._health_cache = (time.monotonic(), health)
        return health

    async def check_health(self) -> GatewayHealth:
        """GatewayClient/SessionMonitor-compatible alias for health()."""
        return await self.health()

    async def transcribe(self, wav_bytes: bytes, language: str = "en", prompt: str = "") -> str:
        """Transcribe WAV audio via Gemini generateContent using the configured STT model."""
        self._enforce_egress()
        lang_hint = (language or "en").strip() or "en"
        instruction = (
            f"Transcribe the spoken audio verbatim in {lang_hint}. "
            "Output only the exact spoken words with no commentary, timestamps, or surrounding quotes."
        )
        if prompt and prompt.strip():
            instruction += f" Context/vocabulary hints: {prompt.strip()}"

        generation_config: dict[str, Any] = {"temperature": 0.0}
        thinking_cfg = _thinking_config_for_model(self._stt_model)
        if thinking_cfg is not None:
            generation_config["thinkingConfig"] = thinking_cfg

        body = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": instruction},
                        {
                            "inlineData": {
                                "mimeType": "audio/wav",
                                "data": base64.b64encode(wav_bytes).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": generation_config,
        }

        resp = await self._request_with_retries(
            "POST",
            f"models/{self._stt_model}:generateContent",
            json=body,
            timeout=20.0,
        )
        self._raise_for_status(resp)

        try:
            payload = resp.json()
        except ValueError as exc:
            raise GatewayBadResponseError(self._scrub(f"Invalid Gemini transcription payload: {exc}")) from exc
        if not isinstance(payload, dict) or ("candidates" not in payload and "promptFeedback" not in payload):
            raise GatewayBadResponseError("Invalid Gemini transcription response structure")

        candidates = payload.get("candidates") or []
        if not isinstance(candidates, list) or not candidates:
            return ""
        content = (candidates[0] or {}).get("content") or {}
        parts = content.get("parts") or []
        text_chunks = [
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and part.get("thought") is not True and part.get("text")
        ]
        return _strip_wrapping_quotes("".join(text_chunks))

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = 0.3,
        max_tokens: int | None = 1024,
        thinking_level: str | None = None,
        tool_choice: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream Gemini SSE chunks translated into GatewayClient-compatible dict events."""
        self._enforce_egress()
        cancel_ev = asyncio.Event()
        start_epoch = self._abort_epoch
        self._abort_waiters.add(cancel_ev)

        effective_model = (model or self._model).strip()
        system_instruction, contents = _translate_messages(messages)
        translated_tools = _translate_tools(tools)

        effective_temp = 0.3 if temperature is None else float(temperature)
        generation_config: dict[str, Any] = {
            "temperature": effective_temp,
            "maxOutputTokens": max_tokens or 1024,
        }
        thinking_cfg = _thinking_config_for_model(effective_model, thinking_level=thinking_level)
        if thinking_cfg is not None:
            generation_config["thinkingConfig"] = thinking_cfg

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_instruction is not None:
            body["systemInstruction"] = system_instruction
        if translated_tools is not None:
            body["tools"] = translated_tools
            if tool_choice is not None:
                gemini_mode = _GEMINI_TOOL_CHOICE_MODES.get(tool_choice.strip().lower())
                if gemini_mode is not None:
                    body["toolConfig"] = {"functionCallingConfig": {"mode": gemini_mode}}

        url = self._endpoint_url(f"models/{effective_model}:streamGenerateContent?alt=sse")
        emitted_any = False
        tool_idx = 0
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None

        try:
            for attempt in range(len(_RETRY_DELAYS) + 1):
                usage = None
                saw_reasoning = False
                self._last_stream_saw_reasoning = False
                if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                    yield {
                        "type": "error",
                        "kind": "aborted",
                        "retryable": False,
                        "message": "Stream aborted",
                    }
                    return
                try:
                    async with self._client.stream("POST", url, json=body) as resp:
                        self._last_request_t = time.monotonic()
                        self._active_responses.add(resp)
                        try:
                            if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                yield {
                                    "type": "error",
                                    "kind": "aborted",
                                    "retryable": False,
                                    "message": "Stream aborted",
                                }
                                return
                            code = resp.status_code

                            if code in _RETRYABLE_STATUS_CODES and not emitted_any and attempt < len(_RETRY_DELAYS):
                                if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                    yield {
                                        "type": "error",
                                        "kind": "aborted",
                                        "retryable": False,
                                        "message": "Stream aborted",
                                    }
                                    return
                                if await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]) and not (
                                    cancel_ev.is_set() or self._abort_epoch != start_epoch
                                ):
                                    continue
                                yield {
                                    "type": "error",
                                    "kind": "aborted",
                                    "retryable": False,
                                    "message": "Stream aborted",
                                }
                                return

                            if code in (401, 403):
                                yield {
                                    "type": "error",
                                    "kind": "auth",
                                    "status": code,
                                    "retryable": False,
                                    "message": f"Gemini authentication failed (HTTP {code})",
                                }
                                return
                            if code in _RETRYABLE_STATUS_CODES:
                                raw_err = await resp.aread()
                                detail = _extract_error_detail(raw_err, self._api_key)
                                msg = (
                                    f"Gemini temporarily unavailable (HTTP {code}): {detail}"
                                    if detail
                                    else f"Gemini temporarily unavailable (HTTP {code})"
                                )
                                yield {
                                    "type": "error",
                                    "kind": "unavailable",
                                    "status": code,
                                    "retryable": True,
                                    "message": msg,
                                }
                                return
                            if 300 <= code < 400:
                                yield {
                                    "type": "error",
                                    "kind": "redirect",
                                    "status": code,
                                    "retryable": True,
                                    "message": f"Gemini redirected unexpectedly (HTTP {code})",
                                }
                                return
                            if code >= 400:
                                raw_err = await resp.aread()
                                detail = _extract_error_detail(raw_err, self._api_key)
                                kind = "server" if code >= 500 else "client"
                                yield {
                                    "type": "error",
                                    "kind": kind,
                                    "status": code,
                                    "retryable": False,
                                    "message": f"Gemini returned HTTP {code}: {detail}" if detail else f"Gemini returned HTTP {code}",
                                }
                                return

                            lines_iter = resp.aiter_lines().__aiter__()
                            abort_task = asyncio.create_task(cancel_ev.wait())
                            next_line_task: asyncio.Task[str] | None = None
                            try:
                                while True:
                                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                                        yield {
                                            "type": "error",
                                            "kind": "aborted",
                                            "retryable": False,
                                            "message": "Stream aborted",
                                        }
                                        return

                                    next_line_task = asyncio.create_task(lines_iter.__anext__())
                                    done_set, _ = await asyncio.wait(
                                        {next_line_task, abort_task},
                                        return_when=asyncio.FIRST_COMPLETED,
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
                                        yield {
                                            "type": "error",
                                            "kind": "aborted",
                                            "retryable": False,
                                            "message": "Stream aborted",
                                        }
                                        return

                                    try:
                                        line = next_line_task.result()
                                    except StopAsyncIteration:
                                        next_line_task = None
                                        break
                                    next_line_task = None

                                    stripped = line.strip()
                                    if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                                        continue

                                    data_str = stripped[5:].strip()
                                    if data_str == "[DONE]":
                                        break

                                    try:
                                        chunk = json.loads(data_str)
                                    except ValueError:
                                        continue

                                    if not isinstance(chunk, dict):
                                        continue

                                    if chunk.get("error"):
                                        raw_err = chunk["error"]
                                        err_msg = (
                                            str(raw_err.get("message") or raw_err)
                                            if isinstance(raw_err, dict)
                                            else str(raw_err)
                                        )
                                        yield {
                                            "type": "error",
                                            "kind": "gateway",
                                            "retryable": True,
                                            "message": f"Gemini stream error: {self._scrub(err_msg)}",
                                        }
                                        return

                                    if isinstance(chunk.get("usageMetadata"), dict) and chunk["usageMetadata"]:
                                        usage = chunk["usageMetadata"]

                                    candidates = chunk.get("candidates")
                                    if not isinstance(candidates, list) or not candidates:
                                        continue
                                    candidate = candidates[0]
                                    if not isinstance(candidate, dict):
                                        continue

                                    raw_finish = candidate.get("finishReason")
                                    if isinstance(raw_finish, str) and raw_finish.strip():
                                        finish_reason = "stop" if raw_finish.upper() == "STOP" else raw_finish.lower()

                                    content_obj = candidate.get("content") or {}
                                    parts = content_obj.get("parts") or []
                                    for part in parts:
                                        if not isinstance(part, dict):
                                            continue
                                        if part.get("thought") is True:
                                            saw_reasoning = True
                                            continue
                                        text_val = part.get("text")
                                        if isinstance(text_val, str) and text_val:
                                            emitted_any = True
                                            yield {"type": "delta", "content": text_val}
                                        fc = part.get("functionCall")
                                        if isinstance(fc, dict):
                                            fn_name = str(fc.get("name") or "").strip()
                                            raw_args = fc.get("args")
                                            if raw_args is None:
                                                parsed_args: dict[str, Any] = {}
                                            elif isinstance(raw_args, dict):
                                                parsed_args = raw_args
                                            elif isinstance(raw_args, str):
                                                try:
                                                    loaded = json.loads(raw_args or "{}")
                                                    if not isinstance(loaded, dict):
                                                        loaded = {"value": loaded}
                                                    parsed_args = loaded
                                                except ValueError as exc:
                                                    yield {
                                                        "type": "error",
                                                        "kind": "bad_tool_call",
                                                        "retryable": False,
                                                        "message": self._scrub(
                                                            f"Invalid JSON arguments for tool {fn_name!r}: {exc}"
                                                        ),
                                                    }
                                                    return
                                            else:
                                                parsed_args = {"value": raw_args}

                                            raw_id = fc.get("id")
                                            call_id = str(raw_id) if raw_id else f"call_{tool_idx}"
                                            tool_idx += 1
                                            thought_sig = part.get("thoughtSignature") or part.get("thought_signature")
                                            emitted_any = True
                                            tc_event: dict[str, Any] = {
                                                "type": "tool_call",
                                                "id": call_id,
                                                "name": fn_name,
                                                "arguments": parsed_args,
                                            }
                                            if isinstance(thought_sig, str) and thought_sig:
                                                tc_event["thought_signature"] = thought_sig
                                            yield tc_event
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

                            self._last_stream_saw_reasoning = saw_reasoning
                            yield {
                                "type": "done",
                                "finish_reason": finish_reason or "stop",
                                "usage": usage,
                            }
                            return
                        finally:
                            self._active_responses.discard(resp)

                except httpx.ConnectError as exc:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    if not emitted_any and attempt < len(_RETRY_DELAYS):
                        if await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]) and not (
                            cancel_ev.is_set() or self._abort_epoch != start_epoch
                        ):
                            continue
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    yield {
                        "type": "error",
                        "kind": "unreachable",
                        "retryable": True,
                        "message": self._scrub(f"Gemini unreachable: {exc}"),
                    }
                    return
                except httpx.TimeoutException as exc:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    if not emitted_any and attempt < len(_RETRY_DELAYS):
                        if await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]) and not (
                            cancel_ev.is_set() or self._abort_epoch != start_epoch
                        ):
                            continue
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    yield {
                        "type": "error",
                        "kind": "timeout",
                        "retryable": True,
                        "message": self._scrub(f"Gemini timed out: {exc}"),
                    }
                    return
                except (httpx.RemoteProtocolError, httpx.StreamError, httpx.ReadError) as exc:
                    if cancel_ev.is_set() or self._abort_epoch != start_epoch:
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    if not emitted_any and attempt < len(_RETRY_DELAYS):
                        if await self._sleep_unless_aborted(_RETRY_DELAYS[attempt]) and not (
                            cancel_ev.is_set() or self._abort_epoch != start_epoch
                        ):
                            continue
                        yield {"type": "error", "kind": "aborted", "retryable": False, "message": "Stream aborted"}
                        return
                    yield {
                        "type": "error",
                        "kind": "stream_interrupted",
                        "retryable": True,
                        "message": self._scrub(f"Stream interrupted: {exc}"),
                    }
                    return
                except httpx.HTTPError as exc:
                    yield {
                        "type": "error",
                        "kind": "unreachable",
                        "retryable": True,
                        "message": self._scrub(f"Transport error: {exc}"),
                    }
                    return
        finally:
            self._abort_waiters.discard(cancel_ev)
