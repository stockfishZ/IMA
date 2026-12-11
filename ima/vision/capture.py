"""Foreground window capture (mss + Win32) with pre-capture privacy enforcement.

Latency budget (PSD 7.2): foreground query + privacy check + capture + WebP resize < 80 ms.
The privacy guard runs on window metadata only; ``grab_fn`` (the only code that reads screen
pixels) is never invoked when the window is blocked.
"""

from __future__ import annotations

import ctypes
import io
import ntpath
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from PIL import Image

from ima.config import ImaSettings
from ima.models import CaptureResult, WindowInfo
from ima.vision.privacy_guard import PrivacyBlockedError, PrivacyGuard

__all__ = [
    "CaptureError",
    "PrivacyBlockedError",
    "ScreenCapturer",
    "get_foreground_window",
    "window_info_from_hwnd",
    "MAX_EDGE",
]

MAX_EDGE = 1440
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DWMWA_EXTENDED_FRAME_BOUNDS = 9


class CaptureError(RuntimeError):
    """Capture failed for a non-privacy reason (no window, zero-sized rect, ...)."""


# ------------------------------------------------------------------ Win32 ---


def _process_name_for_pid(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ntpath.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def window_info_from_hwnd(hwnd: int) -> WindowInfo | None:
    """Snapshot ``hwnd`` as :class:`WindowInfo`; ``None`` if the window no longer exists."""
    if sys.platform != "win32" or not hwnd:
        return None
    import win32gui  # local import keeps module importable on non-Windows CI
    import win32process

    if not win32gui.IsWindow(hwnd):
        return None
    try:
        title = win32gui.GetWindowText(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception:  # window vanished between calls
        return None
    rect = _window_rect(hwnd)
    return WindowInfo(hwnd=int(hwnd), process_name=_process_name_for_pid(pid) or "unknown.exe", title=title, rect=rect)


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Physical-pixel rect, preferring DWM extended frame bounds (excludes invisible Win11 borders)."""
    rect = wintypes.RECT()
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), wintypes.DWORD(_DWMWA_EXTENDED_FRAME_BOUNDS), ctypes.byref(rect), ctypes.sizeof(rect)
        )
        if hr == 0:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    import win32gui

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    return (left, top, right, bottom)


def get_foreground_window() -> WindowInfo:
    """Return the current foreground window or raise :class:`CaptureError`."""
    if sys.platform != "win32":
        raise CaptureError("Foreground window capture requires Windows")
    import win32gui

    hwnd = win32gui.GetForegroundWindow()
    info = window_info_from_hwnd(hwnd)
    if info is None:
        raise CaptureError("No foreground window")
    return info


def _mss_grab(rect: tuple[int, int, int, int]) -> Image.Image:
    import mss

    left, top, right, bottom = rect
    with mss.mss() as sct:  # mss handles are thread-affine: open per call
        shot = sct.grab({"left": left, "top": top, "width": right - left, "height": bottom - top})
    return Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX", 0, 1)


# ---------------------------------------------------------------- capturer ---


class ScreenCapturer:
    """Capture the foreground window after the privacy guard clears it."""

    def __init__(
        self,
        settings: ImaSettings,
        privacy_guard: PrivacyGuard,
        *,
        window_provider: Callable[[], WindowInfo] | None = None,
        grab_fn: Callable[[tuple[int, int, int, int]], Image.Image] | None = None,
    ) -> None:
        self._settings = settings
        self._guard = privacy_guard
        self._window_provider = window_provider or get_foreground_window
        self._grab = grab_fn or _mss_grab

    def get_foreground_window(self) -> WindowInfo:
        return self._window_provider()

    def capture_foreground(self, save: bool = True) -> CaptureResult:
        window = self._window_provider()
        blocked, reason = self._guard.check_window(window)  # metadata only - no pixels yet
        if blocked:
            raise PrivacyBlockedError(reason or "Privacy Shield blocked capture", window)

        left, top, right, bottom = window.rect
        if right - left <= 0 or bottom - top <= 0 or left <= -30000:  # minimized windows park at -32000
            raise CaptureError(f"Window {window.process_name} has no visible area to capture")

        image = self._grab(window.rect).convert("RGB")
        image = self._resize(image)
        data, mime = self._encode(image)

        saved_path: str | None = None
        if save:
            self._settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
            ext = "webp" if mime == "image/webp" else "png"
            path = self._settings.screenshots_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{window.hwnd}.{ext}"
            path.write_bytes(data)
            saved_path = str(path)

        return CaptureResult(
            window=window,
            image_bytes=data,
            mime_type=mime,
            width=image.width,
            height=image.height,
            saved_path=saved_path,
        )

    @staticmethod
    def _resize(image: Image.Image) -> Image.Image:
        longest = max(image.size)
        if longest <= MAX_EDGE:
            return image
        scale = MAX_EDGE / longest
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        return image.resize(size, Image.Resampling.LANCZOS)

    @staticmethod
    def _encode(image: Image.Image) -> tuple[bytes, str]:
        buf = io.BytesIO()
        try:
            image.save(buf, "WEBP", quality=85, method=4)
            return buf.getvalue(), "image/webp"
        except (OSError, KeyError, ValueError):  # Pillow built without WebP
            buf = io.BytesIO()
            image.save(buf, "PNG", optimize=False)
            return buf.getvalue(), "image/png"


def screenshot_path_for(settings: ImaSettings, name: str) -> Path:
    """Helper for other modules that need a path inside the screenshots dir."""
    return settings.screenshots_dir / name
