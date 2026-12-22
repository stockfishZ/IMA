"""Pre-capture privacy blackout (PSD 5.3).

``PrivacyGuard.check_window`` returns ``(blocked, reason)``: ``blocked is True`` means the
capture MUST be aborted before any pixel is read. Matching is case-insensitive and robust
against trivial evasion (Unicode compatibility forms, zero-width/format characters,
missing ``.exe`` suffix, full executable paths).
"""

from __future__ import annotations

import ntpath
import threading
import unicodedata

from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.rust_bridge import rust_module


class PrivacyBlockedError(Exception):
    """Raised by the capturer when the privacy guard blocks a foreground window."""

    def __init__(self, reason: str, window: WindowInfo | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.window = window


def _fold(text: str) -> str:
    """NFKC-normalise, drop invisible/format/control chars, casefold."""
    rs = rust_module()
    if rs is not None:
        return rs.privacy_fold(text or "")
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Cc", "Cs"))
    return text.casefold().strip()


def _exe_stem(process_name: str) -> str:
    """Lower-cased executable base name without ``.exe`` (handles full paths and ``/`` separators)."""
    rs = rust_module()
    if rs is not None:
        return rs.privacy_exe_stem(process_name or "")
    name = ntpath.basename(_fold(process_name).replace("/", "\\"))
    return name[:-4] if name.endswith(".exe") else name


class PrivacyGuard:
    """Denylist + manual Privacy Shield evaluated before any screen pixel is read."""

    def __init__(self, settings: ImaSettings) -> None:
        rs = rust_module()
        self._rs = (
            rs.PrivacyGuard(
                [p for p in settings.privacy_blocked_processes if p],
                [k for k in settings.privacy_blocked_title_keywords if k],
            )
            if rs is not None
            else None
        )
        self._processes = {_exe_stem(p) for p in settings.privacy_blocked_processes if p}
        self._keywords = tuple(k for k in (_fold(k) for k in settings.privacy_blocked_title_keywords) if k)
        self._shield = False
        self._lock = threading.Lock()

    @property
    def manual_shield(self) -> bool:
        if self._rs is not None:
            return self._rs.manual_shield
        with self._lock:
            return self._shield

    def set_manual_shield(self, enabled: bool) -> None:
        if self._rs is not None:
            self._rs.set_manual_shield(bool(enabled))
        with self._lock:
            self._shield = bool(enabled)

    def check_window(self, window: WindowInfo) -> tuple[bool, str | None]:
        """Return ``(blocked, reason)`` for ``window``."""
        if self._rs is not None:
            return self._rs.check_window(window.process_name, window.title)
        app = ntpath.basename(window.process_name.replace("/", "\\")) or "unknown app"
        with self._lock:
            shield = self._shield
        if shield:
            return True, f"Privacy Shield is on - capture blocked for {app}"
        stem = _exe_stem(window.process_name)
        if not stem or stem == "unknown":
            return True, f"Privacy Shield blocked capture for {app} (unidentified process)"
        if stem in self._processes:
            return True, f"Privacy Shield blocked capture for {app}"
        title = _fold(window.title)
        for keyword in self._keywords:
            if keyword in title:
                return True, f"Privacy Shield blocked capture for {app} (sensitive window title)"
        return False, None
