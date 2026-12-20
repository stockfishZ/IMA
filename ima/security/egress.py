# Adapted from walidboulanouar/freefall (MIT License)
"""Strict fail-closed egress policy for IMA gateway connections and cloud TTS."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

_LOOPBACK_NAMES = frozenset({"localhost"})


class EgressError(ValueError):
    """Raised when an outbound URL or capability violates the active EgressPolicy."""


def is_loopback_host(host: str | None) -> bool:
    """Return True only if ``host`` resolves syntactically to a loopback address."""
    if not host:
        return False
    clean = host.strip().lower()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if clean in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _normalize_allowed_entry(entry: str) -> str:
    raw = (entry or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urlparse(raw)
        return (parsed.hostname or "").lower()
    if raw.startswith("[") and "]" in raw:
        return raw[1 : raw.index("]")]
    # Strip trailing :port if a plain host:port was supplied (ignore wildcard patterns)
    if ":" in raw and raw.count(":") == 1 and not raw.startswith("*"):
        host_part, port_part = raw.split(":", 1)
        if port_part.isdigit():
            return host_part
    return raw


def _host_matches(host: str, pattern: str) -> bool:
    norm = _normalize_allowed_entry(pattern)
    if not norm:
        return False
    if norm == "*":
        return True
    if norm.startswith("*."):
        suffix = norm[1:]  # ".example.com"
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == norm


@dataclass(frozen=True)
class EgressPolicy:
    """Fail-closed outbound policy controlling gateway URLs and cloud TTS."""

    local_only: bool = True
    allow_cloud_tts: bool = False
    allowed_gateway_hosts: tuple[str, ...] = ()

    def can_use_cloud_tts(self) -> bool:
        """Return True only when ``local_only`` is False and ``allow_cloud_tts`` is True."""
        if self.local_only or not self.allow_cloud_tts:
            return False
        return True

    def check_gateway_url(self, url: str) -> str:
        """Validate and normalize ``url`` against TLS and egress allowlist rules.

        Returns the normalized URL without trailing slash if permitted; otherwise
        raises :class:`EgressError` (a ``ValueError`` subclass).
        """
        raw = (url or "").strip()
        if not raw or any(ch.isspace() for ch in raw):
            raise EgressError("Gateway URL is empty or contains whitespace")

        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme not in ("https", "http"):
            raise EgressError(f"Unsupported gateway scheme {scheme!r}; https required")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise EgressError("Gateway URL must not contain embedded credentials")

        host = (parsed.hostname or "").lower()
        if not host:
            raise EgressError("Gateway URL is missing a hostname")

        loopback = is_loopback_host(host)
        if scheme == "http" and not loopback:
            raise EgressError(f"Non-TLS http:// gateway URL is only allowed for loopback, got {host!r}")

        if loopback:
            return raw.rstrip("/")

        if self.local_only:
            raise EgressError(
                f"Egress blocked by local_only=True: remote gateway host {host!r} is not loopback"
            )

        if not self.allowed_gateway_hosts:
            raise EgressError(
                f"Egress blocked: remote host {host!r} is not permitted (allowed_gateway_hosts is empty)"
            )

        if any(_host_matches(host, entry) for entry in self.allowed_gateway_hosts):
            return raw.rstrip("/")

        raise EgressError(
            f"Egress blocked: host {host!r} is not in allowed_gateway_hosts {self.allowed_gateway_hosts!r}"
        )

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        local_only: bool | None = None,
        allow_cloud_tts: bool | None = None,
        allowed_gateway_hosts: tuple[str, ...] | None = None,
    ) -> "EgressPolicy":
        """Build an EgressPolicy from an ``ImaSettings``-like object (failing closed by default)."""
        resolved_local = (
            bool(local_only)
            if local_only is not None
            else bool(getattr(settings, "local_only", False))
        )
        if allow_cloud_tts is not None:
            resolved_cloud_tts = bool(allow_cloud_tts)
        elif hasattr(settings, "allow_cloud_tts"):
            resolved_cloud_tts = bool(getattr(settings, "allow_cloud_tts"))
        else:
            tts_provider = str(getattr(settings, "tts_provider", "local") or "local").strip().lower()
            resolved_cloud_tts = tts_provider not in ("local", "chatterbox") and not resolved_local

        if allowed_gateway_hosts is not None:
            hosts = tuple(allowed_gateway_hosts)
        elif hasattr(settings, "allowed_gateway_hosts"):
            hosts = tuple(getattr(settings, "allowed_gateway_hosts") or ())
        else:
            extracted: list[str] = []
            for attr in ("gateway_url", "fallback_gateway_url"):
                val = str(getattr(settings, attr, "") or "").strip()
                if val:
                    h = (urlparse(val).hostname or "").lower()
                    if h and h not in extracted:
                        extracted.append(h)

            if not resolved_local:
                stt_url = str(getattr(settings, "stt_api_url", "") or "").strip()
                if stt_url:
                    stt_host = (urlparse(stt_url).hostname or "").lower()
                    if stt_host and stt_host not in extracted:
                        extracted.append(stt_host)

                allow_gemini_host = False
                eff_fn = getattr(settings, "effective_backend_mode", None)
                if callable(eff_fn) and eff_fn() == "gemini":
                    allow_gemini_host = True
                elif str(getattr(settings, "backend_mode", "") or "").strip().lower() == "gemini":
                    allow_gemini_host = True
                else:
                    key_fn = getattr(settings, "resolve_gemini_api_key", None)
                    if callable(key_fn) and str(key_fn() or "").strip():
                        allow_gemini_host = True
                    elif str(getattr(settings, "gemini_api_key", "") or "").strip():
                        allow_gemini_host = True

                if allow_gemini_host and "generativelanguage.googleapis.com" not in extracted:
                    extracted.append("generativelanguage.googleapis.com")

            hosts = tuple(extracted)

        return cls(
            local_only=resolved_local,
            allow_cloud_tts=resolved_cloud_tts,
            allowed_gateway_hosts=hosts,
        )
