"""Opt-in loopback-only Chromium DevTools Protocol (CDP) channel for fast DOM control.

Security invariants:
- Strictly loopback-only (`127.0.0.1`, `localhost`, `::1`); any non-loopback host or
  debugger WebSocket URL is hard-refused before any socket or HTTP call is opened.
- Direct loopback TCP/HTTP (never honors proxy environment variables).
- Enforces IMA's `PrivacyGuard` on active tab title/URL and navigation targets.
- Hard-blocks `javascript:`, `file://`, and sensitive browser internal URLs
  (`chrome://settings/passwords`, `chrome://password-manager`, `edge://settings/passwords`, etc.).
- Hard-blanks `<input type="password">` fields, cookies, `localStorage`, and `sessionStorage`,
  and refuses `browser_act` on password inputs.
- Zero external dependencies beyond Python stdlib (includes minimal RFC 6455 loopback WS).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import threading
import time
from collections.abc import Callable
from typing import Any, NamedTuple
from urllib.parse import quote, urlsplit

from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.security.redact import redact_secrets
from ima.vision.privacy_guard import PrivacyGuard

__all__ = [
    "DEFAULT_CDP_HOST",
    "DEFAULT_CDP_PORT",
    "ALLOWED_LOOPBACK_HOSTS",
    "CdpSecurityError",
    "CdpConnectionError",
    "CdpActionResult",
    "LoopbackWebSocket",
    "get_cdp_port",
    "validate_loopback_host",
    "validate_loopback_url",
    "is_blocked_browser_url",
    "clear_cdp_availability_cache",
    "is_cdp_available",
    "browser_tabs",
    "browser_navigate",
    "browser_read_dom",
    "browser_act",
]

DEFAULT_CDP_HOST = "127.0.0.1"
DEFAULT_CDP_PORT = 9222
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_SENSITIVE_BROWSER_URL_PREFIXES = (
    "chrome://settings/passwords",
    "chrome://password-manager",
    "edge://settings/passwords",
    "edge://wallet",
    "brave://settings/passwords",
    "brave://password-manager",
    "opera://settings/passwords",
    "chrome://flags",
    "chrome://extensions",
    "chrome://inspect",
    "edge://extensions",
    "edge://flags",
    "about:config",
    "about:logins",
)

_BLOCKED_SCHEMES = frozenset(
    {
        "javascript",
        "file",
        "data",
        "vbscript",
        "blob",
        "chrome-extension",
        "edge-extension",
        "moz-extension",
    }
)

_PASSWORD_SELECTOR_RE = re.compile(
    r"(?:type\s*=\s*['\"]?password['\"]?|\b(?:password|passwd|passcode|passphrase|cvv|otp|2fa)\b)",
    re.IGNORECASE,
)
_DOM_ID_RE = re.compile(r"^\[?(d\d+)\]?$", re.IGNORECASE)

_probe_lock = threading.Lock()
_probe_cache: dict[tuple[str, int], tuple[float, bool]] = {}

_dom_cache_lock = threading.Lock()
_dom_element_cache: dict[tuple[str, int, str], dict[str, dict[str, Any]]] = {}

_default_guard_lock = threading.Lock()
_default_privacy_guard: PrivacyGuard | None = None


class CdpSecurityError(ValueError):
    """Raised when a CDP operation violates loopback or security invariants."""


class CdpConnectionError(RuntimeError):
    """Raised when the local CDP endpoint cannot be reached or returns malformed data."""


class CdpActionResult(NamedTuple):
    """3-tuple result matching ``ima.actions.desktop_tools`` conventions with named attributes."""

    ok: bool
    output: str
    error: str | None = None


def _get_default_privacy_guard() -> PrivacyGuard:
    global _default_privacy_guard
    with _default_guard_lock:
        if _default_privacy_guard is None:
            _default_privacy_guard = PrivacyGuard(ImaSettings())
        return _default_privacy_guard


def get_cdp_port(port: int | None = None) -> int:
    """Resolve the CDP port from an explicit argument or ``IMA_CDP_PORT`` (default 9222)."""
    if port is not None:
        if isinstance(port, bool):
            raise ValueError(f"Invalid CDP port: {port!r}")
        p = int(port)
        if not (1 <= p <= 65535):
            raise ValueError(f"CDP port out of range (1..65535): {p}")
        return p
    raw_env = os.environ.get("IMA_CDP_PORT", "").strip()
    if raw_env:
        try:
            p = int(raw_env)
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
    return DEFAULT_CDP_PORT


def validate_loopback_host(host: str) -> str:
    """Validate that ``host`` is strictly loopback; raise ``CdpSecurityError`` otherwise."""
    if not isinstance(host, str):
        raise CdpSecurityError(f"CDP host must be a loopback string, got {host!r}")
    raw = host.strip().lower()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if raw in ALLOWED_LOOPBACK_HOSTS:
        return raw
    raise CdpSecurityError(
        f"CDP hard-refused non-loopback host {host!r}; only 127.0.0.1 / localhost / ::1 are permitted"
    )


def validate_loopback_url(
    url: str,
    *,
    allowed_schemes: frozenset[str] = frozenset({"http", "ws"}),
) -> str:
    """Validate that a CDP HTTP or WebSocket URL targets loopback only."""
    if not isinstance(url, str) or not url.strip():
        raise CdpSecurityError("CDP URL must be non-empty")
    raw = url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise CdpSecurityError(f"CDP hard-refused malformed URL: {url!r}")
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        raise CdpSecurityError(f"CDP hard-refused unsupported scheme {scheme!r} in {url!r}")
    if parsed.username or parsed.password:
        raise CdpSecurityError("CDP hard-refused URL containing credentials")
    if not parsed.hostname:
        raise CdpSecurityError(f"CDP hard-refused URL without host: {url!r}")
    validate_loopback_host(parsed.hostname)
    return raw


def is_blocked_browser_url(url: str, *, require_http: bool = False) -> str | None:
    """Return a block reason if ``url`` is dangerous or sensitive, else ``None``."""
    raw = (url or "").strip()
    if not raw:
        return "URL must not be empty"
    if "\\" in raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return "Malformed or unsafe URL"
    low = raw.lower()
    for prefix in _SENSITIVE_BROWSER_URL_PREFIXES:
        if low.startswith(prefix):
            return f"Blocked sensitive browser URL ({prefix})"
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme == "javascript":
        return "Blocked javascript: URL"
    if scheme == "file":
        return "Blocked file:// URL"
    if scheme in _BLOCKED_SCHEMES:
        return f"Blocked unsafe URL scheme ({scheme}:)"
    if require_http:
        if scheme not in ("http", "https") or not parsed.netloc:
            return f"Only http/https URLs with a valid host are allowed (got {scheme or 'none'!r})"
    return None


def _check_privacy(
    privacy_guard: PrivacyGuard | None,
    *,
    title: str = "",
    url: str = "",
    process_name: str = "chrome.exe",
) -> str | None:
    guard = privacy_guard if privacy_guard is not None else _get_default_privacy_guard()
    if guard.manual_shield:
        return "Privacy Shield is enabled"
    combined = " ".join(part for part in (title.strip(), url.strip()) if part) or "Browser"
    win = WindowInfo(hwnd=0, process_name=process_name, title=combined, rect=(0, 0, 0, 0))
    blocked, reason = guard.check_window(win)
    if blocked:
        return reason or "Blocked by PrivacyGuard"
    return None


def clear_cdp_availability_cache() -> None:
    """Clear the cached ``is_cdp_available`` probe state (primarily for tests)."""
    with _probe_lock:
        _probe_cache.clear()
    with _dom_cache_lock:
        _dom_element_cache.clear()


def _default_cdp_http(
    host: str,
    port: int,
    method: str,
    path: str,
    timeout_s: float,
) -> tuple[int, str]:
    clean_host = validate_loopback_host(host)
    conn = http.client.HTTPConnection(clean_host, int(port), timeout=max(0.02, float(timeout_s)))
    try:
        conn.request(method, path, headers={"Host": f"{clean_host}:{port}", "Connection": "close"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        return int(resp.status), body
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _default_probe(host: str, port: int, timeout_s: float) -> bool:
    try:
        status, body = _default_cdp_http(host, port, "GET", "/json/version", timeout_s)
        if status != 200 or not body.strip():
            return False
        parsed = json.loads(body)
        return isinstance(parsed, dict) and bool(
            parsed.get("Browser") or parsed.get("webSocketDebuggerUrl")
        )
    except Exception:
        return False


def is_cdp_available(
    port: int | None = None,
    timeout_s: float = 0.15,
    *,
    host: str = DEFAULT_CDP_HOST,
    force_refresh: bool = False,
    cache_ttl_s: float = 2.0,
    probe_fn: Callable[[str, int, float], bool] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Fast cached loopback probe for a running Chromium CDP debugging endpoint."""
    clean_host = validate_loopback_host(host)
    resolved_port = get_cdp_port(port)
    key = (clean_host, resolved_port)
    now = monotonic_fn()
    ttl = max(0.0, float(cache_ttl_s))

    if not force_refresh and ttl > 0.0:
        with _probe_lock:
            cached = _probe_cache.get(key)
            if cached is not None and (now - cached[0]) < ttl:
                return cached[1]

    fn = probe_fn if probe_fn is not None else _default_probe
    try:
        available = bool(fn(clean_host, resolved_port, max(0.02, float(timeout_s))))
    except CdpSecurityError:
        raise
    except Exception:
        available = False

    with _probe_lock:
        _probe_cache[key] = (monotonic_fn(), available)
    return available


class LoopbackWebSocket:
    """Minimal stdlib RFC 6455 WebSocket client strictly restricted to loopback URLs."""

    def __init__(self, ws_url: str, *, timeout_s: float = 3.0) -> None:
        self.url = validate_loopback_url(ws_url, allowed_schemes=frozenset({"ws"}))
        self.timeout_s = max(0.05, float(timeout_s))
        self._sock: socket.socket | None = None
        self._next_id = 0

    def connect(self) -> None:
        parsed = urlsplit(self.url)
        host = validate_loopback_host(parsed.hostname or "")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=self.timeout_s)
        sock.settimeout(self.timeout_s)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            sock.sendall(req.encode("ascii"))
            header_buf = bytearray()
            while b"\r\n\r\n" not in header_buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CdpConnectionError("CDP WebSocket closed during handshake")
                header_buf.extend(chunk)
                if len(header_buf) > 65_536:
                    raise CdpConnectionError("CDP WebSocket handshake headers too large")
            raw_headers = header_buf.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
            lines = raw_headers.split("\r\n")
            if not lines or "101" not in lines[0]:
                raise CdpConnectionError(f"CDP WebSocket handshake failed: {lines[0] if lines else 'empty'}")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + _WS_MAGIC_GUID).encode("ascii")).digest()
            ).decode("ascii")
            actual_accept = headers.get("sec-websocket-accept", "")
            if actual_accept and actual_accept != expected_accept:
                raise CdpConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch")
            self._sock = sock
            self._leftover = bytes(header_buf.split(b"\r\n\r\n", 1)[1])
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def __enter__(self) -> LoopbackWebSocket:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        if getattr(self, "_leftover", b""):
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise CdpConnectionError("CDP WebSocket closed unexpectedly")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise CdpConnectionError("CDP WebSocket closed by peer")
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def send_cdp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        msg_id = self._next_id
        self.send_text(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + self.timeout_s
        while True:
            if time.monotonic() > deadline:
                raise CdpConnectionError(f"CDP command {method!r} timed out")
            raw = self.recv_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == msg_id:
                if "error" in msg:
                    err = msg["error"]
                    err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise CdpConnectionError(f"CDP error for {method}: {err_msg}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {}


def _cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any],
    *,
    timeout_s: float = 3.0,
    cdp_call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    validated = validate_loopback_url(ws_url, allowed_schemes=frozenset({"ws"}))
    if cdp_call_fn is not None:
        return cdp_call_fn(validated, method, params)
    with LoopbackWebSocket(validated, timeout_s=timeout_s) as ws:
        return ws.send_cdp(method, params)


def _http_call(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    timeout_s: float = 1.5,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
) -> tuple[int, str]:
    clean_host = validate_loopback_host(host)
    if http_fn is not None:
        return http_fn(method, path, timeout_s)
    return _default_cdp_http(clean_host, port, method, path, timeout_s)


def _fetch_page_tabs(
    host: str,
    port: int,
    *,
    timeout_s: float = 1.5,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
) -> list[dict[str, Any]]:
    status, body = _http_call(host, port, "GET", "/json", timeout_s=timeout_s, http_fn=http_fn)
    if status != 200:
        raise CdpConnectionError(f"CDP /json returned HTTP {status}")
    parsed = json.loads(body)
    if not isinstance(parsed, list):
        raise CdpConnectionError("CDP /json did not return a JSON list")
    return [t for t in parsed if isinstance(t, dict) and str(t.get("type") or "page") == "page"]


def _resolve_tab(tabs: list[dict[str, Any]], tab_id: str | int | None = None) -> dict[str, Any] | None:
    if not tabs:
        return None
    if tab_id is None or str(tab_id).strip() == "":
        return tabs[0]
    raw = str(tab_id).strip()
    for tab in tabs:
        if str(tab.get("id") or "") == raw:
            return tab
    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(tabs):
            return tabs[idx]
    needle = raw.lower()
    for tab in tabs:
        title = str(tab.get("title") or "").lower()
        url = str(tab.get("url") or "").lower()
        if needle in title or needle in url:
            return tab
    return None


def browser_tabs(
    action: str = "list",
    tab_id: str | int | None = None,
    url: str | None = None,
    port: int | None = None,
    *,
    host: str = DEFAULT_CDP_HOST,
    timeout_s: float = 1.5,
    privacy_guard: PrivacyGuard | None = None,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
) -> CdpActionResult:
    """List, create, switch, or close Chromium tabs via loopback CDP HTTP endpoints."""
    try:
        clean_host = validate_loopback_host(host)
        resolved_port = get_cdp_port(port)
    except (CdpSecurityError, ValueError) as exc:
        return CdpActionResult(False, "", str(exc))

    guard = privacy_guard if privacy_guard is not None else _get_default_privacy_guard()
    if guard.manual_shield:
        return CdpActionResult(False, "", "Privacy Shield is enabled")

    op = (action or "list").strip().lower()
    if op == "activate":
        op = "switch"
    if op not in ("list", "new", "switch", "close"):
        return CdpActionResult(False, "", f"Unsupported browser_tabs action: {action!r}")

    try:
        if op == "list":
            tabs = _fetch_page_tabs(clean_host, resolved_port, timeout_s=timeout_s, http_fn=http_fn)
            if not tabs:
                return CdpActionResult(True, "No open browser tabs.", None)
            lines: list[str] = []
            for idx, tab in enumerate(tabs, start=1):
                tid = str(tab.get("id") or "")
                title = str(tab.get("title") or "").strip()
                turl = str(tab.get("url") or "").strip()
                priv_reason = _check_privacy(guard, title=title, url=turl)
                url_block = is_blocked_browser_url(turl, require_http=False)
                if priv_reason or url_block:
                    lines.append(f'[{idx}] id={tid} "[privacy-masked]"')
                else:
                    lines.append(f'[{idx}] id={tid} "{redact_secrets(title)}" {redact_secrets(turl)}')
            return CdpActionResult(True, "\n".join(lines), None)

        if op == "new":
            path = "/json/new"
            if url:
                url_clean = str(url).strip()
                block = is_blocked_browser_url(url_clean, require_http=True)
                if block:
                    return CdpActionResult(False, "", block)
                priv = _check_privacy(guard, url=url_clean)
                if priv:
                    return CdpActionResult(False, "", priv)
                path = f"/json/new?{quote(url_clean, safe=':/?&=%#+-_.~')}"
            status, body = _http_call(
                clean_host, resolved_port, "PUT", path, timeout_s=timeout_s, http_fn=http_fn
            )
            if status == 405:
                status, body = _http_call(
                    clean_host, resolved_port, "GET", path, timeout_s=timeout_s, http_fn=http_fn
                )
            if status != 200:
                return CdpActionResult(False, "", f"CDP /json/new failed with HTTP {status}")
            created = json.loads(body) if body.strip() else {}
            new_id = str(created.get("id") or "") if isinstance(created, dict) else ""
            new_url = str(created.get("url") or url or "about:blank") if isinstance(created, dict) else (url or "")
            return CdpActionResult(True, f"Opened tab id={new_id} ({new_url})", None)

        if tab_id is None or str(tab_id).strip() == "":
            return CdpActionResult(False, "", f"browser_tabs({op!r}) requires tab_id")

        tabs = _fetch_page_tabs(clean_host, resolved_port, timeout_s=timeout_s, http_fn=http_fn)
        target = _resolve_tab(tabs, tab_id)
        if target is None:
            return CdpActionResult(False, "", f"No browser tab matching {tab_id!r}")
        resolved_id = str(target.get("id") or "")
        if not resolved_id:
            return CdpActionResult(False, "", f"Matched tab {tab_id!r} has no valid id")

        if op == "switch":
            priv = _check_privacy(
                guard,
                title=str(target.get("title") or ""),
                url=str(target.get("url") or ""),
            )
            if priv:
                return CdpActionResult(False, "", priv)
            status, _ = _http_call(
                clean_host,
                resolved_port,
                "GET",
                f"/json/activate/{quote(resolved_id, safe='')}",
                timeout_s=timeout_s,
                http_fn=http_fn,
            )
            if status != 200:
                return CdpActionResult(False, "", f"CDP /json/activate failed with HTTP {status}")
            return CdpActionResult(
                True,
                f'Switched to tab id={resolved_id} "{target.get("title", "")}"',
                None,
            )

        # op == "close"
        status, _ = _http_call(
            clean_host,
            resolved_port,
            "GET",
            f"/json/close/{quote(resolved_id, safe='')}",
            timeout_s=timeout_s,
            http_fn=http_fn,
        )
        if status != 200:
            return CdpActionResult(False, "", f"CDP /json/close failed with HTTP {status}")
        return CdpActionResult(True, f"Closed tab id={resolved_id}", None)
    except (CdpSecurityError, CdpConnectionError, OSError, ValueError) as exc:
        return CdpActionResult(False, "", f"CDP browser_tabs failed: {exc}")


def browser_navigate(
    url: str,
    tab_id: str | int | None = None,
    port: int | None = None,
    *,
    host: str = DEFAULT_CDP_HOST,
    timeout_s: float = 3.0,
    privacy_guard: PrivacyGuard | None = None,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
    cdp_call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> CdpActionResult:
    """Navigate a Chromium tab to a validated http/https URL via loopback CDP."""
    try:
        clean_host = validate_loopback_host(host)
        resolved_port = get_cdp_port(port)
    except (CdpSecurityError, ValueError) as exc:
        return CdpActionResult(False, "", str(exc))

    clean_url = (url or "").strip()
    block = is_blocked_browser_url(clean_url, require_http=True)
    if block:
        return CdpActionResult(False, "", block)

    guard = privacy_guard if privacy_guard is not None else _get_default_privacy_guard()
    priv = _check_privacy(guard, url=clean_url)
    if priv:
        return CdpActionResult(False, "", priv)

    try:
        tabs = _fetch_page_tabs(clean_host, resolved_port, timeout_s=timeout_s, http_fn=http_fn)
        target = _resolve_tab(tabs, tab_id)
        if target is None:
            return CdpActionResult(False, "", "No open browser tab available for navigation")
        tab_priv = _check_privacy(
            guard,
            title=str(target.get("title") or ""),
            url=str(target.get("url") or ""),
        )
        if tab_priv:
            return CdpActionResult(False, "", tab_priv)
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return CdpActionResult(False, "", "Target tab has no webSocketDebuggerUrl")
        res = _cdp_call(
            ws_url,
            "Page.navigate",
            {"url": clean_url},
            timeout_s=timeout_s,
            cdp_call_fn=cdp_call_fn,
        )
        if isinstance(res, dict) and res.get("errorText"):
            return CdpActionResult(False, "", f"Navigation failed: {res['errorText']}")
        tid = str(target.get("id") or "")
        return CdpActionResult(True, f"Navigated tab id={tid} to {clean_url}", None)
    except (CdpSecurityError, CdpConnectionError, OSError, ValueError) as exc:
        return CdpActionResult(False, "", f"CDP browser_navigate failed: {exc}")


def _build_read_dom_js(max_elements: int, max_text_chars: int) -> str:
    cap_el = max(1, min(200, int(max_elements)))
    cap_txt = max(0, min(8000, int(max_text_chars)))
    return f"""(() => {{
  const MAX_EL = {cap_el};
  const MAX_TXT = {cap_txt};
  const SEL = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="checkbox"],[role="radio"],[role="menuitem"],[role="textbox"],[role="combobox"],[contenteditable="true"]';
  const PW_RE = /password|passwd|passcode|passphrase|cvv|otp|2fa|secret|token|api[_-]?key/i;
  const nodes = Array.from(document.querySelectorAll(SEL));
  const elements = [];
  let idx = 0;
  for (const el of nodes) {{
    if (elements.length >= MAX_EL) break;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') continue;
    const rect = el.getBoundingClientRect();
    if (!rect || (rect.width <= 0 && rect.height <= 0)) continue;
    const tag = (el.tagName || '').toLowerCase();
    const itype = tag === 'input' ? ((el.getAttribute('type') || 'text').toLowerCase()) : '';
    const autoAttr = (el.getAttribute('autocomplete') || '').toLowerCase();
    const labelRaw = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('title') ||
      (el.labels && el.labels[0] ? el.labels[0].innerText : '') ||
      el.innerText ||
      el.getAttribute('name') ||
      ''
    ).replace(/\\s+/g, ' ').trim().slice(0, 80);
    const isPassword = (
      (tag === 'input' && itype === 'password') ||
      autoAttr.includes('password') ||
      autoAttr.includes('cc-') ||
      PW_RE.test(el.getAttribute('name') || '') ||
      PW_RE.test(el.getAttribute('id') || '') ||
      PW_RE.test(labelRaw)
    );
    idx += 1;
    const domId = 'd' + idx;
    el.setAttribute('data-ima-id', domId);
    if (isPassword) {{
      el.setAttribute('data-ima-password', '1');
      elements.push({{
        id: domId,
        tag: tag,
        type: 'password',
        label: '[REDACTED]',
        value: '',
        is_password: true,
        disabled: Boolean(el.disabled),
      }});
      continue;
    }}
    let val = '';
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {{
      val = String(el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
    }}
    elements.push({{
      id: domId,
      tag: tag,
      type: itype,
      label: labelRaw,
      value: val,
      is_password: false,
      disabled: Boolean(el.disabled),
    }});
  }}
  let text = '';
  if (MAX_TXT > 0 && document.body) {{
    text = String(document.body.innerText || '').replace(/[ \\t]+/g, ' ').replace(/\\n{{3,}}/g, '\\n\\n').trim().slice(0, MAX_TXT);
  }}
  return {{
    title: String(document.title || ''),
    url: String(window.location ? window.location.href : ''),
    elements: elements,
    text: text,
  }};
}})()"""


def _sanitize_dom_output(
    payload: dict[str, Any],
    *,
    max_elements: int,
    max_text_chars: int,
) -> tuple[str, dict[str, dict[str, Any]]]:
    title = redact_secrets(str(payload.get("title") or "").strip())
    url = redact_secrets(str(payload.get("url") or "").strip())
    raw_elements = payload.get("elements")
    elements_list = raw_elements if isinstance(raw_elements, list) else []

    el_lines: list[str] = []
    el_index: dict[str, dict[str, Any]] = {}
    cap_el = max(1, int(max_elements))

    for item in elements_list[:cap_el]:
        if not isinstance(item, dict):
            continue
        did = str(item.get("id") or "").strip()
        if not did:
            continue
        tag = str(item.get("tag") or "el").strip().lower()
        itype = str(item.get("type") or "").strip().lower()
        label = str(item.get("label") or "").strip()
        is_pw = bool(item.get("is_password")) or (tag == "input" and itype == "password") or bool(
            _PASSWORD_SELECTOR_RE.search(label)
        )
        el_index[did.lower()] = {
            "id": did,
            "tag": tag,
            "type": "password" if is_pw else itype,
            "label": "[REDACTED]" if is_pw else label,
            "is_password": is_pw,
        }
        if is_pw:
            el_lines.append(f'[{did}] input[password] "[REDACTED]"')
            continue
        kind = f"{tag}[{itype}]" if (tag == "input" and itype) else tag
        safe_label = redact_secrets(label).replace('"', "'")
        line = f'[{did}] {kind} "{safe_label}"'
        raw_val = str(item.get("value") or "").strip()
        if raw_val:
            safe_val = redact_secrets(raw_val).replace('"', "'")[:40]
            line += f' val="{safe_val}"'
        if item.get("disabled"):
            line += " [dis]"
        el_lines.append(line)

    raw_text = str(payload.get("text") or "")
    # Never echo cookies / localStorage / sessionStorage keys if an injected mock returned them
    clean_text = redact_secrets(raw_text).strip()
    if max_text_chars >= 0 and len(clean_text) > max_text_chars:
        clean_text = clean_text[:max_text_chars].rstrip() + "..."

    parts = [f'Page: "{title}" ({url})']
    if el_lines:
        parts.append("Elements:\n" + "\n".join(el_lines))
    else:
        parts.append("Elements: (none)")
    if clean_text:
        parts.append("Text:\n" + clean_text)
    return "\n".join(parts), el_index


def browser_read_dom(
    tab_id: str | int | None = None,
    max_elements: int = 60,
    max_text_chars: int = 2400,
    port: int | None = None,
    *,
    host: str = DEFAULT_CDP_HOST,
    timeout_s: float = 3.0,
    privacy_guard: PrivacyGuard | None = None,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
    cdp_call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> CdpActionResult:
    """Read compact interactive DOM controls and visible page text from a loopback Chromium tab."""
    try:
        clean_host = validate_loopback_host(host)
        resolved_port = get_cdp_port(port)
    except (CdpSecurityError, ValueError) as exc:
        return CdpActionResult(False, "", str(exc))

    guard = privacy_guard if privacy_guard is not None else _get_default_privacy_guard()
    if guard.manual_shield:
        return CdpActionResult(False, "", "Privacy Shield is enabled")

    try:
        tabs = _fetch_page_tabs(clean_host, resolved_port, timeout_s=timeout_s, http_fn=http_fn)
        target = _resolve_tab(tabs, tab_id)
        if target is None:
            return CdpActionResult(False, "", "No open browser tab available")
        tab_title = str(target.get("title") or "")
        tab_url = str(target.get("url") or "")
        url_block = is_blocked_browser_url(tab_url, require_http=False)
        if url_block:
            return CdpActionResult(False, "", url_block)
        priv = _check_privacy(guard, title=tab_title, url=tab_url)
        if priv:
            return CdpActionResult(False, "", priv)
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return CdpActionResult(False, "", "Target tab has no webSocketDebuggerUrl")

        js = _build_read_dom_js(max_elements, max_text_chars)
        res = _cdp_call(
            ws_url,
            "Runtime.evaluate",
            {"expression": js, "returnByValue": True, "awaitPromise": False},
            timeout_s=timeout_s,
            cdp_call_fn=cdp_call_fn,
        )
        if isinstance(res, dict) and res.get("exceptionDetails"):
            return CdpActionResult(False, "", f"DOM evaluation error: {res['exceptionDetails']}")
        val = res.get("result", {}).get("value") if isinstance(res, dict) else None
        if not isinstance(val, dict):
            return CdpActionResult(False, "", "Unexpected DOM snapshot response")

        # Re-check live URL/title returned by the page against PrivacyGuard too.
        live_url = str(val.get("url") or tab_url)
        live_title = str(val.get("title") or tab_title)
        live_url_block = is_blocked_browser_url(live_url, require_http=False)
        if live_url_block:
            return CdpActionResult(False, "", live_url_block)
        live_priv = _check_privacy(guard, title=live_title, url=live_url)
        if live_priv:
            return CdpActionResult(False, "", live_priv)

        # Explicitly strip any cookie/storage keys if a caller/mock ever injected them.
        sanitized_payload = {
            "title": live_title,
            "url": live_url,
            "elements": val.get("elements", []),
            "text": val.get("text", ""),
        }
        rendered, el_index = _sanitize_dom_output(
            sanitized_payload,
            max_elements=max_elements,
            max_text_chars=max_text_chars,
        )
        tid = str(target.get("id") or "")
        with _dom_cache_lock:
            _dom_element_cache[(clean_host, resolved_port, tid)] = el_index
        return CdpActionResult(True, rendered, None)
    except (CdpSecurityError, CdpConnectionError, OSError, ValueError) as exc:
        return CdpActionResult(False, "", f"CDP browser_read_dom failed: {exc}")


def _build_act_js(action: str, selector_or_id: str, value: str) -> str:
    dom_match = _DOM_ID_RE.match(selector_or_id.strip())
    is_dom_id = dom_match is not None
    sel_val = dom_match.group(1).lower() if dom_match is not None else selector_or_id.strip()
    return f"""(() => {{
  const ACT = {json.dumps(action)};
  const IS_ID = {json.dumps(is_dom_id)};
  const TARGET = {json.dumps(sel_val)};
  const VAL = {json.dumps(value)};
  const PW_RE = /password|passwd|passcode|passphrase|cvv|otp|2fa/i;

  if (ACT === 'scroll') {{
    const low = TARGET.toLowerCase();
    const px = Number.isFinite(Number(VAL)) && VAL !== '' ? Number(VAL) : 450;
    if (!TARGET || low === 'down') {{
      window.scrollBy(0, Math.abs(px));
      return {{ ok: true, msg: 'Scrolled down ' + Math.abs(px) + 'px' }};
    }}
    if (low === 'up') {{
      window.scrollBy(0, -Math.abs(px));
      return {{ ok: true, msg: 'Scrolled up ' + Math.abs(px) + 'px' }};
    }}
    if (low === 'top') {{
      window.scrollTo(0, 0);
      return {{ ok: true, msg: 'Scrolled to top' }};
    }}
    if (low === 'bottom') {{
      window.scrollTo(0, document.body ? document.body.scrollHeight : 999999);
      return {{ ok: true, msg: 'Scrolled to bottom' }};
    }}
    const scEl = IS_ID ? document.querySelector('[data-ima-id="' + TARGET + '"]') : document.querySelector(TARGET);
    if (!scEl) return {{ ok: false, error: 'Scroll target not found: ' + TARGET }};
    scEl.scrollIntoView({{ block: 'center' }});
    return {{ ok: true, msg: 'Scrolled target into view: ' + TARGET }};
  }}

  const el = IS_ID ? document.querySelector('[data-ima-id="' + TARGET + '"]') : document.querySelector(TARGET);
  if (!el) return {{ ok: false, error: 'Element not found: ' + TARGET }};

  const tag = (el.tagName || '').toLowerCase();
  const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
  const autoAttr = (el.getAttribute('autocomplete') || '').toLowerCase();
  const isPw = (
    (tag === 'input' && itype === 'password') ||
    el.getAttribute('data-ima-password') === '1' ||
    autoAttr.includes('password') ||
    (tag === 'input' && (PW_RE.test(el.getAttribute('name') || '') || PW_RE.test(el.getAttribute('id') || '') || PW_RE.test(el.getAttribute('aria-label') || '')))
  );
  if (isPw) {{
    return {{ ok: false, blocked_password: true, error: 'Refused to interact with <input type="password">' }};
  }}

  el.scrollIntoView({{ block: 'center' }});
  if (ACT === 'click') {{
    el.click();
    return {{ ok: true, msg: 'Clicked ' + TARGET }};
  }}
  if (ACT === 'fill') {{
    el.focus();
    const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) {{
      desc.set.call(el, VAL);
    }} else {{
      el.value = VAL;
    }}
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    return {{ ok: true, msg: 'Filled ' + TARGET }};
  }}
  if (ACT === 'select') {{
    if (tag !== 'select') return {{ ok: false, error: 'Target is not a <select> element' }};
    let matched = false;
    for (const opt of Array.from(el.options || [])) {{
      if (opt.value === VAL || (opt.textContent || '').trim().toLowerCase() === VAL.trim().toLowerCase()) {{
        el.value = opt.value;
        matched = true;
        break;
      }}
    }}
    if (!matched) return {{ ok: false, error: 'Option not found: ' + VAL }};
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    return {{ ok: true, msg: 'Selected ' + VAL + ' in ' + TARGET }};
  }}
  if (ACT === 'submit') {{
    if (tag === 'form') {{
      if (typeof el.requestSubmit === 'function') el.requestSubmit();
      else el.submit();
      return {{ ok: true, msg: 'Submitted form ' + TARGET }};
    }}
    if (el.form) {{
      if (typeof el.form.requestSubmit === 'function') el.form.requestSubmit();
      else el.form.submit();
      return {{ ok: true, msg: 'Submitted form via ' + TARGET }};
    }}
    el.click();
    return {{ ok: true, msg: 'Submitted via click on ' + TARGET }};
  }}
  return {{ ok: false, error: 'Unsupported action: ' + ACT }};
}})()"""


def browser_act(
    action: str,
    selector_or_id: str,
    value: str = "",
    tab_id: str | int | None = None,
    port: int | None = None,
    *,
    host: str = DEFAULT_CDP_HOST,
    timeout_s: float = 3.0,
    privacy_guard: PrivacyGuard | None = None,
    http_fn: Callable[[str, str, float], tuple[int, str]] | None = None,
    cdp_call_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> CdpActionResult:
    """Execute a DOM action (click, fill, select, submit, scroll) via loopback CDP."""
    try:
        clean_host = validate_loopback_host(host)
        resolved_port = get_cdp_port(port)
    except (CdpSecurityError, ValueError) as exc:
        return CdpActionResult(False, "", str(exc))

    op = (action or "").strip().lower()
    if op not in ("click", "fill", "select", "submit", "scroll"):
        return CdpActionResult(False, "", f"Unsupported browser_act action: {action!r}")

    target_sel = (selector_or_id or "").strip()
    if op != "scroll" and not target_sel:
        return CdpActionResult(False, "", f"browser_act({op!r}) requires selector_or_id")

    if op != "scroll" and _PASSWORD_SELECTOR_RE.search(target_sel):
        return CdpActionResult(False, "", 'Refused browser_act on password input target')

    guard = privacy_guard if privacy_guard is not None else _get_default_privacy_guard()
    if guard.manual_shield:
        return CdpActionResult(False, "", "Privacy Shield is enabled")

    try:
        tabs = _fetch_page_tabs(clean_host, resolved_port, timeout_s=timeout_s, http_fn=http_fn)
        target = _resolve_tab(tabs, tab_id)
        if target is None:
            return CdpActionResult(False, "", "No open browser tab available")
        tab_title = str(target.get("title") or "")
        tab_url = str(target.get("url") or "")
        url_block = is_blocked_browser_url(tab_url, require_http=False)
        if url_block:
            return CdpActionResult(False, "", url_block)
        priv = _check_privacy(guard, title=tab_title, url=tab_url)
        if priv:
            return CdpActionResult(False, "", priv)

        tid = str(target.get("id") or "")
        dom_match = _DOM_ID_RE.match(target_sel)
        if dom_match is not None and op != "scroll":
            dom_key = dom_match.group(1).lower()
            with _dom_cache_lock:
                cached_el = _dom_element_cache.get((clean_host, resolved_port, tid), {}).get(dom_key)
            if cached_el and cached_el.get("is_password"):
                return CdpActionResult(
                    False,
                    "",
                    f'Refused browser_act on password input [{dom_key}]',
                )

        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return CdpActionResult(False, "", "Target tab has no webSocketDebuggerUrl")

        js = _build_act_js(op, target_sel, str(value or ""))
        res = _cdp_call(
            ws_url,
            "Runtime.evaluate",
            {"expression": js, "returnByValue": True, "awaitPromise": False},
            timeout_s=timeout_s,
            cdp_call_fn=cdp_call_fn,
        )
        if isinstance(res, dict) and res.get("exceptionDetails"):
            return CdpActionResult(False, "", f"DOM action error: {res['exceptionDetails']}")
        val = res.get("result", {}).get("value") if isinstance(res, dict) else None
        if not isinstance(val, dict):
            return CdpActionResult(False, "", "Unexpected DOM action response")
        if val.get("blocked_password"):
            return CdpActionResult(
                False,
                "",
                str(val.get("error") or 'Refused to interact with <input type="password">'),
            )
        if not val.get("ok"):
            return CdpActionResult(False, "", str(val.get("error") or "DOM action failed"))
        return CdpActionResult(True, str(val.get("msg") or f"Executed {op} on {target_sel}"), None)
    except (CdpSecurityError, CdpConnectionError, OSError, ValueError) as exc:
        return CdpActionResult(False, "", f"CDP browser_act failed: {exc}")
