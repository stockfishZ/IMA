"""Backend client routing, egress policy, and voice transcription mixin."""

from __future__ import annotations

import asyncio
import logging
import wave
from typing import Any
from urllib.parse import urlparse

from ima.client.gateway_client import (
    GatewayClient,
    GatewayConfigError,
    GatewayError,
    GatewayUnavailableError,
)
from ima.client.gemini_client import GeminiClient
from ima.client.opencode_client import OpenCodeClient
from ima.config import OPENAI_COMPATIBLE_HOSTS
from ima.security.egress import (
    EgressError,
    EgressPolicy,
)
from ima.security.redact import redact_secrets
from ima.controller.prompt_helpers import (
    _collect_runtime_secrets,
    _main_attr,
)
from ima.controller.tools import DEFAULT_STT_PROMPT

log = logging.getLogger("ima.main")


class BackendsMixin:
    """Egress policy, backend routing, fallback, and STT client methods."""

    def _build_egress_policy(self) -> EgressPolicy:
        return EgressPolicy.from_settings(
            self.settings,
            local_only=self.settings.local_only_privacy,
        )

    def _backend_signature(self) -> tuple[Any, ...]:
        return (
            self.settings.effective_backend_mode(),
            (self.settings.gateway_url or "").strip().rstrip("/"),
            self.settings.resolve_gateway_token(),
            (self.settings.fallback_gateway_url or "").strip().rstrip("/"),
            (self.settings.fallback_gateway_token or "").strip(),
            (self.settings.vlm_model or "").strip(),
            (self.settings.opencode_model or "").strip(),
            self.settings.resolve_gemini_api_key(),
            (self.settings.gemini_model or "").strip(),
            (self.settings.gemini_stt_model or "").strip(),
            (self.settings.openai_stt_model or "").strip(),
            bool(self.settings.local_only_privacy),
        )

    def _stt_signature(
        self,
        kind: str,
        *,
        url: str = "",
        key: str = "",
        model: str = "",
        stt_model: str = "",
    ) -> tuple[Any, ...]:
        return (
            kind,
            (url or "").strip().rstrip("/"),
            (key or "").strip(),
            (model or "").strip(),
            (stt_model or "").strip(),
            bool(self.settings.local_only_privacy),
        )

    def _close_stt_client_async(self) -> None:
        client = self._stt_client
        self._stt_client = None
        self._stt_client_signature = None
        if client is not None:
            self._schedule_coro(client.close())

    def _get_or_create_stt_client(
        self,
        kind: str,
        *,
        url: str = "",
        key: str = "",
        model: str = "",
        stt_model: str = "",
    ) -> GeminiClient | GatewayClient:
        sig = self._stt_signature(kind, url=url, key=key, model=model, stt_model=stt_model)
        if self._stt_client is not None and self._stt_client_signature == sig:
            return self._stt_client
        self._close_stt_client_async()
        policy = self._build_egress_policy()
        if kind == "gemini":
            client: GeminiClient | GatewayClient = _main_attr("GeminiClient", GeminiClient)(
                key,
                model=model,
                stt_model=stt_model,
                egress_policy=policy,
            )
        else:
            stt_settings = self.settings.model_copy(
                update={"gateway_url": url, "gateway_token": key}
            )
            client = GatewayClient(
                stt_settings,
                egress_policy=policy,
                api_mode="openai_compatible",
                stt_model=stt_model,
            )
        self._stt_client = client
        self._stt_client_signature = sig
        return client

    async def _try_local_stt(self, wav_bytes: bytes) -> tuple[bool, str]:
        """Attempt offline sherpa-onnx Whisper STT. Returns ``(handled, transcript)``."""
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        if provider not in ("auto", "local"):
            return False, ""
        if self.local_stt is None or not self.local_stt.available():
            if provider == "local":
                raise GatewayUnavailableError(
                    "Local Whisper STT model is not available",
                    kind="unavailable",
                    retryable=False,
                )
            return False, ""
        try:
            text = await asyncio.to_thread(self.local_stt.transcribe_wav_bytes, wav_bytes)
            return True, text
        except (wave.Error, ValueError, EOFError) as exc:
            if provider == "local":
                raise GatewayUnavailableError(
                    f"Local STT audio decode failed: {exc}",
                    kind="audio_error",
                    retryable=False,
                ) from exc
            log.debug("Local STT skipped invalid WAV in auto mode (%s); falling back to cloud STT", exc)
            return False, ""
        except Exception as exc:
            if provider == "local":
                raise GatewayUnavailableError(
                    f"Local STT failed: {exc}",
                    kind="unavailable",
                    retryable=False,
                ) from exc
            log.warning("Local STT failed in auto mode (%s); falling back to cloud STT", exc)
            return False, ""

    async def _transcribe_voice(self, wav_bytes: bytes, *, skip_local: bool = False) -> str:
        """Transcribe audio via local Whisper, dedicated STT endpoint, active client, or Gemini fallback."""
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        if not skip_local and provider in ("auto", "local"):
            handled, local_text = await self._try_local_stt(wav_bytes)
            if handled:
                return local_text
            if provider == "local":
                raise GatewayUnavailableError(
                    "Local Whisper STT model is not available",
                    kind="unavailable",
                    retryable=False,
                )

        if provider == "gemini":
            if self.settings.local_only_privacy:
                raise GatewayUnavailableError(
                    "Cloud Gemini STT blocked by local_only privacy",
                    kind="egress_blocked",
                    retryable=False,
                )
            gem_key = self.settings.resolve_gemini_api_key()
            if not gem_key:
                raise GatewayUnavailableError(
                    "Missing GEMINI_API_KEY for Gemini STT",
                    kind="unavailable",
                    retryable=False,
                )
            stt_client = self._get_or_create_stt_client(
                "gemini",
                key=gem_key,
                model=self.settings.gemini_model,
                stt_model=self.settings.gemini_stt_model,
            )
            return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)

        stt_url = (self.settings.stt_api_url or "").strip()
        if stt_url and provider in ("auto", "openai_compatible"):
            if self.settings.local_only_privacy:
                if provider == "openai_compatible":
                    raise GatewayUnavailableError(
                        "Cloud STT blocked by local_only privacy",
                        kind="egress_blocked",
                        retryable=False,
                    )
            else:
                stt_key = (self.settings.stt_api_key or "").strip()
                if not stt_key:
                    stt_host = (urlparse(stt_url).hostname or "").lower()
                    gw_host = (urlparse((self.settings.gateway_url or "").strip()).hostname or "").lower()
                    if stt_host and stt_host == gw_host:
                        stt_key = self.settings.resolve_gateway_token()
                if stt_key:
                    stt_client = self._get_or_create_stt_client(
                        "openai_compatible",
                        url=stt_url,
                        key=stt_key,
                        stt_model=self.settings.openai_stt_model,
                    )
                    return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
                if provider == "openai_compatible":
                    raise GatewayUnavailableError(
                        "Missing stt_api_key for configured stt_api_url",
                        kind="unavailable",
                        retryable=False,
                    )
        elif provider == "openai_compatible" and self.gateway_client is None:
            raise GatewayUnavailableError(
                "No STT endpoint configured",
                kind="unavailable",
                retryable=False,
            )

        assert self.gateway_client is not None
        try:
            return await self.gateway_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)
        except GatewayUnavailableError as exc:
            can_fallback_stt = (
                exc.kind == "http_error"
                and exc.status_code in (400, 404, 405, 501)
                and not isinstance(self.gateway_client, GeminiClient)
                and not self.settings.local_only_privacy
            )
            fallback_key = self.settings.resolve_gemini_api_key() if can_fallback_stt else ""
            if not fallback_key:
                raise
            log.info(
                "Active provider returned HTTP %s on /audio/transcriptions; falling back to Gemini STT",
                exc.status_code,
            )
            stt_client = self._get_or_create_stt_client(
                "gemini",
                key=fallback_key,
                model=self.settings.gemini_model,
                stt_model=self.settings.gemini_stt_model,
            )
            return await stt_client.transcribe(wav_bytes, prompt=DEFAULT_STT_PROMPT)

    def _try_build_fallback_client(self, policy: EgressPolicy) -> GatewayClient | None:
        fb_url = (self.settings.fallback_gateway_url or "").strip()
        fb_tok = (self.settings.fallback_gateway_token or "").strip()
        if not fb_url or not fb_tok:
            return None
        fb_host = (urlparse(fb_url).hostname or "").lower()
        fb_mode = "openai_compatible" if fb_host in OPENAI_COMPATIBLE_HOSTS else "colab"
        fb_settings = self.settings.model_copy(
            update={"gateway_url": fb_url, "gateway_token": fb_tok}
        )
        try:
            return GatewayClient(
                fb_settings,
                egress_policy=policy,
                api_mode=fb_mode,  # type: ignore[arg-type]
                stt_model=self.settings.openai_stt_model,
            )
        except (GatewayConfigError, EgressError) as exc:
            self._last_backend_error = redact_secrets(
                str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
            )
            log.warning("Fallback gateway configuration invalid or blocked: %s", self._last_backend_error)
            return None

    def _build_backend_client(self) -> GatewayClient | GeminiClient | OpenCodeClient | None:
        self._last_backend_error = ""
        self._using_fallback_backend = False
        self._fallback_reason = ""
        policy = self._build_egress_policy()
        mode = self.settings.effective_backend_mode()

        def _fallback(reason: str) -> GatewayClient | None:
            fb = self._try_build_fallback_client(policy)
            if fb is not None:
                self._using_fallback_backend = True
                self._fallback_reason = reason or f"Primary {mode} backend unavailable"
            return fb

        if mode == "opencode_cli":
            try:
                return OpenCodeClient(
                    model=self.settings.opencode_model,
                    egress_policy=policy,
                    verify_executable=True,
                )
            except (GatewayError, EgressError) as exc:
                self._last_backend_error = redact_secrets(
                    str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                )
                log.warning("OpenCode CLI configuration invalid or blocked: %s", self._last_backend_error)
                return _fallback(self._last_backend_error)

        if mode == "gemini":
            key = self.settings.resolve_gemini_api_key()
            if key:
                try:
                    return _main_attr("GeminiClient", GeminiClient)(
                        key,
                        model=self.settings.gemini_model,
                        stt_model=self.settings.gemini_stt_model,
                        egress_policy=policy,
                    )
                except (GatewayError, EgressError) as exc:
                    self._last_backend_error = redact_secrets(
                        str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                    )
                    log.warning("Gemini client configuration invalid or blocked: %s", self._last_backend_error)
            else:
                self._last_backend_error = "Missing GEMINI_API_KEY"
            return _fallback(self._last_backend_error)

        if (self.settings.gateway_url or "").strip() and self.settings.resolve_gateway_token():
            api_mode = "openai_compatible" if mode == "openai_compatible" else "colab"
            try:
                return GatewayClient(
                    self.settings,
                    egress_policy=policy,
                    api_mode=api_mode,  # type: ignore[arg-type]
                    stt_model=self.settings.openai_stt_model,
                )
            except (GatewayConfigError, EgressError) as exc:
                self._last_backend_error = redact_secrets(
                    str(exc), extra_secrets=_collect_runtime_secrets(self.settings)
                )
                log.warning("Gateway configuration invalid or blocked: %s", self._last_backend_error)
        else:
            self._last_backend_error = "Gateway not configured"
        return _fallback(self._last_backend_error)

    def _try_build_gateway_client(self) -> GatewayClient | GeminiClient | OpenCodeClient | None:
        return self._build_backend_client()
