# Adapted from walidboulanouar/freefall (MIT License)
"""Linear-time credential and high-entropy secret scrubber for logs and errors."""

from __future__ import annotations

import os
import re
import threading
import time
import urllib.request
from collections.abc import Iterable
from urllib.parse import unquote, urlsplit

MARK = "[REDACTED]"
MAX_SCAN = 64 * 1024

_SECRET_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET")
_KNOWN_SECRET_ENVS = frozenset(
    {
        "IMA_GATEWAY_TOKEN",
        "IMA_FALLBACK_GATEWAY_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "HF_TOKEN",
        "HUGGINGFACE_HUB_TOKEN",
        "GROQ_API_KEY",
        "DASHSCOPE_API_KEY",
    }
)
_MIN_ENV_SECRET_LEN = 8
_MIN_EXTRA_SECRET_LEN = 4

_extra_envs: set[str] = set()

_AUTH_SCHEMES = (
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA"
    r"|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"
)
_URL_TOKEN = re.compile(r"[^\s\"'<>]+")


def _scrub_url_credentials(match: re.Match[str]) -> str:
    """Scrub user:password@ in URLs in linear time via find/rfind."""
    token = match.group(0)
    start = token.find("://")
    if start < 0:
        return token
    at = token.rfind("@")
    if at < start + 3:
        return token
    return token[:start] + "://" + MARK + token[at:]


_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Authorization: Bearer <token>, Basic <token>
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{4,}", re.I), r"\1 " + MARK),
    # Authorization: <scheme> <token>
    (re.compile(r"(authorization\"?\s*[:=]\s*\"?" + _AUTH_SCHEMES + r"\s+)[^\s\"',;&}]{4,}", re.I), r"\1" + MARK),
    # Authorization: unknown scheme / raw token
    (
        re.compile(
            r"(authorization\"?\s*[:=]\s*\"?)"
            r"(?!\s*(?:(?:Bearer|Basic)|" + _AUTH_SCHEMES + r")\b)[^\r\n\"']+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Signed URL / API query parameters (?key=, &token=, &sig=, &X-Amz-Signature=, &access_token=, etc.)
    (
        re.compile(
            r"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|token|secret|sig|signature"
            r"|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|x-goog-credential)=)"
            r"[^&\s\"'<>]+",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Header/JSON key=value secret fields
    (
        re.compile(
            r"((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token|authorization)\"?\s*[:=]\s*\"?)"
            r"(?!Bearer\b|Basic\b|" + _AUTH_SCHEMES + r"\b)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # AWS SigV4 Signature= and Azure connection string secrets
    (
        re.compile(
            r"(\b(?:signature|accountkey|sharedaccesskey|sharedaccesssignature)\"?\s*=\s*\"?)[^\s\"',;&}]{6,}",
            re.I,
        ),
        r"\1" + MARK,
    ),
    # Common provider key prefixes
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), MARK),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{8,}"), MARK),
    (re.compile(r"\bvck_[A-Za-z0-9_\-]{16,}"), MARK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), MARK),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{20,})"), MARK),
    (re.compile(r"\bhf_[A-Za-z0-9]{16,}"), MARK),
    # JWTs (header.payload.signature)
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"), MARK),
]

# High-entropy key-like token runs (including **** masked echoes and base64 secrets)
_KEYISH_RUN = re.compile(r"(?<![A-Za-z0-9_\-*+/=])[A-Za-z0-9_\-*+/=]{12,}(?![A-Za-z0-9_\-*+/=])")
_LONG_PIECE = 16
_BASE64_MIN = 20

_SUPPORT_ID = re.compile(r"(?:req_|gen-)[A-Za-z0-9]", re.I)
_SUPPORT_KEY_PREFIX = re.compile(
    r"^(?:request[_-]?id|cf[_-]?ray|trace[_-]?id|trace|correlation[_-]?id)$",
    re.I,
)
_ID_LABEL = re.compile(
    r"\b(?:request[\s_-]?id|cf[\s_-]?ray|trace[\s_-]?id|trace|correlation[\s_-]?id)"
    r"[\"']?\s*(?:[:=]|is)?\s*[\"'`(]?\s*$",
    re.I,
)


def remember_env(name: str) -> None:
    """Register an additional environment variable name whose value should be redacted."""
    if name:
        _extra_envs.add(name)


def _secret_env_names() -> set[str]:
    names = set(_KNOWN_SECRET_ENVS) | _extra_envs
    names |= {k for k in os.environ if k.upper().endswith(_SECRET_SUFFIXES)}
    return names


def configured_secrets() -> list[str]:
    """Return values of configured secret env vars, longest first."""
    values = {os.environ.get(n, "") for n in _secret_env_names()}
    return sorted((v for v in values if len(v) >= _MIN_ENV_SECRET_LEN), key=len, reverse=True)


_PROXY_CACHE_TTL_S = 30.0
_proxy_cache_lock = threading.Lock()
_proxy_cache_key: tuple[tuple[str, str], ...] | None = None
_proxy_cache_expires_at: float = 0.0
_proxy_cache_values: tuple[str, ...] = ()


def _reset_proxy_cache() -> None:
    """Clear the cached proxy password list."""
    global _proxy_cache_key, _proxy_cache_expires_at, _proxy_cache_values
    with _proxy_cache_lock:
        _proxy_cache_key = None
        _proxy_cache_expires_at = 0.0
        _proxy_cache_values = ()


def proxy_passwords() -> list[str]:
    """Return raw and unquoted passwords from active proxy settings (cached by env + TTL)."""
    global _proxy_cache_key, _proxy_cache_expires_at, _proxy_cache_values
    env_key = tuple(sorted((k, v) for k, v in os.environ.items() if k.upper().endswith("_PROXY")))
    now = time.monotonic()
    with _proxy_cache_lock:
        if _proxy_cache_key == env_key and now < _proxy_cache_expires_at:
            return list(_proxy_cache_values)
        try:
            proxies = urllib.request.getproxies()
        except Exception:
            _proxy_cache_key = env_key
            _proxy_cache_expires_at = now + _PROXY_CACHE_TTL_S
            _proxy_cache_values = ()
            return []
        out: set[str] = set()
        for url in proxies.values():
            try:
                password = urlsplit(url if "://" in url else f"//{url}").password
            except ValueError:
                continue
            if password:
                out |= {password, unquote(password)}
        values = tuple(sorted(out))
        _proxy_cache_key = env_key
        _proxy_cache_expires_at = now + _PROXY_CACHE_TTL_S
        _proxy_cache_values = values
        return list(values)


def _looks_random(piece: str) -> bool:
    if len(piece) < _LONG_PIECE:
        return False
    digits = sum(c.isdigit() for c in piece)
    letters = sum(c.isalpha() for c in piece)
    return digits >= 2 and letters >= 2 and len(set(piece)) >= 10


def _looks_base64(run: str) -> bool:
    compact = "".join(c for c in run if c.isalnum())
    if len(compact) < _BASE64_MIN or not _looks_random(compact):
        return False
    kinds = ["d" if c.isdigit() else "u" if c.isupper() else "l" for c in compact]
    switches = sum(a != b for a, b in zip(kinds, kinds[1:]))
    return switches >= 0.3 * len(compact)


def _is_support_id(match: re.Match[str]) -> bool:
    run = match.group(0)
    if _SUPPORT_ID.match(run):
        return True
    if "=" in run:
        key_prefix = run.partition("=")[0]
        if _SUPPORT_KEY_PREFIX.match(key_prefix):
            return True
    before = match.string[max(0, match.start() - 40) : match.start()]
    return bool(_ID_LABEL.search(before))


def _scrub_keyish(match: re.Match[str]) -> str:
    run = match.group(0)
    if run == MARK:
        return run
    if _is_support_id(match):
        return run
    if "****" in run and re.search(r"[A-Za-z0-9]", run):
        return MARK
    if any(_looks_random(p) for p in re.split(r"[-_*+/=]", run)):
        return MARK
    if any(c in run for c in "+/=") and _looks_base64(run):
        return MARK
    return run


def scrub_long_tokens(text: str) -> str:
    """Scrub high-entropy token runs while preserving support/trace IDs, paths, and words."""
    if not text:
        return text
    return _KEYISH_RUN.sub(_scrub_keyish, text[:MAX_SCAN])


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub credentials, auth headers, signed URLs, userinfo, configured secrets, and high-entropy runs."""
    if not text:
        return text
    text = text[:MAX_SCAN]

    extra_values = {
        v for v in extra_secrets if isinstance(v, str) and len(v) >= _MIN_EXTRA_SECRET_LEN
    }
    env_and_proxy = {
        v
        for v in (*configured_secrets(), *proxy_passwords())
        if len(v) >= _MIN_ENV_SECRET_LEN
    }
    values = sorted(extra_values | env_and_proxy, key=len, reverse=True)
    for value in values:
        if value in text:
            text = text.replace(value, MARK)

    if "://" in text:
        text = _URL_TOKEN.sub(_scrub_url_credentials, text)

    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)

    return scrub_long_tokens(text)
