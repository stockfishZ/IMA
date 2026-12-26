"""Foreground window capture (mss + Win32) with pre-capture privacy enforcement.

Latency budget (PSD 7.2): foreground query + privacy check + capture + WebP resize < 80 ms.
The privacy guard runs on window metadata only; ``grab_fn`` (the only code that reads screen
pixels) is never invoked when the window is blocked.
"""

from __future__ import annotations

import ctypes
import functools
import io
import ntpath
import os
import sys
import threading
import time
import types
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

from PIL import Image

from ima.config import ImaSettings
from ima.models import CaptureResult, WindowInfo
from ima.rust_bridge import rust_module
from ima.vision.privacy_guard import PrivacyBlockedError, PrivacyGuard
from ima.vision.ui_elements import extract_ui_elements

__all__ = [
    "CaptureError",
    "PrivacyBlockedError",
    "ScreenCapturer",
    "exclude_window_from_capture",
    "extract_ui_for_capture",
    "get_cursor_pos",
    "get_foreground_window",
    "list_windows_zorder",
    "nudge_accessibility",
    "ocr_image_bytes",
    "ocr_image_spans",
    "screenshot_path_for",
    "window_info_from_hwnd",
    "MAX_EDGE",
    "WEBP_QUALITY",
]

_tls = threading.local()

MAX_EDGE = 1440
WEBP_QUALITY = 85
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_WS_EX_NOACTIVATE = 0x08000000
_WDA_NONE = 0x00000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GW_HWNDNEXT = 2
_MIN_CAPTURE_WIDTH = 120
_MIN_CAPTURE_HEIGHT = 80
_IGNORED_WINDOW_CLASSES = frozenset(
    {
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "toplevelwindowforoverflowxamlisland",
        "progman",
        "workerw",
        "tasklistthumbnailwnd",
        "shell_inputswitchtopwindow",
        "xaml_windowedpopupclass",
    }
)
_IGNORED_SHELL_PROCESSES = frozenset(
    {
        "textinputhost.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "searchhost.exe",
        "searchapp.exe",
        "systemsettingsbroker.exe",
    }
)


class CaptureError(RuntimeError):
    """Capture failed for a non-privacy reason (no window, zero-sized rect, ...)."""


# ------------------------------------------------------------------ Win32 ---


@functools.lru_cache(maxsize=1)
def _kernel32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.CloseHandle.restype = wintypes.BOOL
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.QueryFullProcessImageNameW.restype = wintypes.BOOL
    lib.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    return lib


@functools.lru_cache(maxsize=1)
def _dwmapi() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("dwmapi")
    lib.DwmGetWindowAttribute.restype = ctypes.c_long
    lib.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    return lib


@functools.lru_cache(maxsize=1)
def _user32_capture() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.SetWindowDisplayAffinity.restype = wintypes.BOOL
    lib.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    lib.GetCursorPos.restype = wintypes.BOOL
    lib.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    return lib


def get_cursor_pos() -> tuple[int, int] | None:
    """Return physical screen cursor coordinates ``(x, y)`` in <1 ms, or ``None`` if unavailable."""
    if sys.platform != "win32":
        return None
    try:
        pt = wintypes.POINT()
        if _user32_capture().GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


def exclude_window_from_capture(hwnd: int, excluded: bool = True) -> bool:
    """Include or exclude ``hwnd`` from desktop capture (Windows 10 2004+ WDA_EXCLUDEFROMCAPTURE)."""
    if sys.platform != "win32" or not hwnd:
        return False
    affinity = _WDA_EXCLUDEFROMCAPTURE if excluded else _WDA_NONE
    try:
        return bool(_user32_capture().SetWindowDisplayAffinity(wintypes.HWND(int(hwnd)), wintypes.DWORD(affinity)))
    except Exception:
        return False


def _process_name_for_pid(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ntpath.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _resolve_uwp_process(hwnd: int, host_pid: int) -> str:
    """Resolve the real UWP executable behind ``ApplicationFrameHost.exe``."""
    import win32gui
    import win32process

    found: list[str] = []

    def _cb(child_hwnd: int, _param: object) -> bool:
        try:
            _, child_pid = win32process.GetWindowThreadProcessId(child_hwnd)
            if child_pid and child_pid != host_pid:
                name = _process_name_for_pid(child_pid)
                if name:
                    found.append(name)
                    return False
        except Exception:
            pass
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _cb, None)
    except Exception:
        pass
    return found[0] if found else ""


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
    proc_name = _process_name_for_pid(pid)
    if proc_name.lower() == "applicationframehost.exe":
        proc_name = _resolve_uwp_process(hwnd, pid) or proc_name
    rect = _window_rect(hwnd)
    return WindowInfo(hwnd=int(hwnd), process_name=proc_name or "unknown.exe", title=title, rect=rect)


def _dpi_scale_for_hwnd(hwnd: int) -> float:
    """Return display DPI scale factor for ``hwnd`` (thread-safe Win32 query with 1.0 fallback)."""
    if sys.platform != "win32" or not hwnd:
        return 1.0
    try:
        fn = getattr(ctypes.windll.user32, "GetDpiForWindow", None)
        if fn is not None:
            dpi = int(fn(wintypes.HWND(int(hwnd))))
            if dpi > 0:
                return max(0.25, dpi / 96.0)
    except Exception:
        pass
    return 1.0


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Physical-pixel rect, preferring DWM extended frame bounds (excludes invisible Win11 borders)."""
    rect = wintypes.RECT()
    try:
        hr = _dwmapi().DwmGetWindowAttribute(
            wintypes.HWND(hwnd), wintypes.DWORD(_DWMWA_EXTENDED_FRAME_BOUNDS), ctypes.byref(rect), ctypes.sizeof(rect)
        )
        if hr == 0:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    import win32gui

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    return (left, top, right, bottom)


def _is_window_cloaked(hwnd: int) -> bool:
    """Return True if DWM cloaks ``hwnd`` (e.g. hidden Windows 11 UWP or virtual-desktop windows)."""
    cloaked = wintypes.DWORD(0)
    try:
        hr = _dwmapi().DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(_DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _is_capturable_window_meta(
    class_name: str,
    process_name: str,
    title: str,
    rect: tuple[int, int, int, int],
    *,
    ex_style: int = 0,
    cloaked: bool = False,
) -> bool:
    """Filter out taskbar/tray/shell chrome and cloaked overlays while keeping real & sensitive windows."""
    if cloaked:
        return False
    if class_name.strip().lower() in _IGNORED_WINDOW_CLASSES:
        return False
    proc_low = ntpath.basename((process_name or "").replace("/", "\\")).lower()
    if proc_low in _IGNORED_SHELL_PROCESSES:
        return False
    if proc_low == "explorer.exe" and not (title or "").strip():
        return False
    if bool(ex_style & (_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE)) and not bool(ex_style & _WS_EX_APPWINDOW):
        return False
    left, top, right, bottom = rect
    if left <= -30000 or top <= -30000:
        return False
    if (right - left) < _MIN_CAPTURE_WIDTH or (bottom - top) < _MIN_CAPTURE_HEIGHT:
        return False
    return True


def _coerce_window_info(item: Any) -> WindowInfo | None:
    if isinstance(item, WindowInfo):
        return item
    if isinstance(item, dict):
        raw_hwnd = item.get("hwnd")
        proc = item.get("process_name") or item.get("process") or ""
        title = item.get("title") or ""
        rect = item.get("rect")
        if rect is None and all(k in item for k in ("left", "top", "right", "bottom")):
            rect = (item["left"], item["top"], item["right"], item["bottom"])
    elif isinstance(item, (list, tuple)):
        if len(item) == 4:
            raw_hwnd, proc, title, rect = item
        elif len(item) == 7:
            raw_hwnd, proc, title, left, top, right, bottom = item
            rect = (left, top, right, bottom)
        else:
            return None
    else:
        raw_hwnd = getattr(item, "hwnd", None)
        proc = getattr(item, "process_name", "")
        title = getattr(item, "title", "")
        rect = getattr(item, "rect", None)
    if raw_hwnd is None or rect is None:
        return None
    try:
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            rect_tuple = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        else:
            return None
        return WindowInfo(
            hwnd=int(raw_hwnd),
            process_name=str(proc or "unknown.exe"),
            title=str(title or ""),
            rect=rect_tuple,
        )
    except (TypeError, ValueError):
        return None


def list_windows_zorder(*, max_windows: int = 32) -> list[WindowInfo]:
    """Return visible non-cloaked top-level windows top-to-bottom, bounded by ``max_windows``."""
    cap = max(0, int(max_windows))
    if cap <= 0:
        return []

    rs = rust_module()
    fn = getattr(rs, "list_windows_zorder", None) if rs is not None else None
    if callable(fn):
        try:
            raw = fn(max_windows=cap)
            if raw is not None:
                out: list[WindowInfo] = []
                seen: set[int] = set()
                for item in raw:
                    info = _coerce_window_info(item)
                    if info is None or info.hwnd in seen:
                        continue
                    if info.process_name.lower() == "applicationframehost.exe":
                        resolved = window_info_from_hwnd(info.hwnd)
                        if resolved is None:
                            continue
                        info = resolved
                    seen.add(info.hwnd)
                    out.append(info)
                    if len(out) >= cap:
                        break
                return out
        except Exception:
            pass

    if sys.platform != "win32":
        return []
    import win32gui
    import win32process

    own_pid = os.getpid()
    out = []
    seen = set()
    try:
        hwnd = win32gui.GetTopWindow(0)
    except Exception:
        return []
    while hwnd and hwnd not in seen and len(out) < cap:
        seen.add(hwnd)
        try:
            if (
                win32gui.IsWindowVisible(hwnd)
                and not win32gui.IsIconic(hwnd)
                and not _is_window_cloaked(hwnd)
            ):
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid and pid != own_pid:
                    info = window_info_from_hwnd(hwnd)
                    if info is not None and info.hwnd not in {w.hwnd for w in out}:
                        out.append(info)
        except Exception:
            pass
        try:
            hwnd = win32gui.GetWindow(hwnd, _GW_HWNDNEXT)
        except Exception:
            break
    return out


_DEFAULT_LIST_WINDOWS_ZORDER = list_windows_zorder


def nudge_accessibility(hwnd: int, *, timeout_ms: int = 100) -> bool:
    """Send WM_GETOBJECT(OBJID_CLIENT) to wake a Chromium/Electron UIA tree (bounded wait)."""
    try:
        target = int(hwnd)
    except (TypeError, ValueError):
        return False
    if target <= 0:
        return False

    rs = rust_module()
    fn = getattr(rs, "nudge_accessibility", None) if rs is not None else None
    if callable(fn):
        try:
            return bool(fn(target, timeout_ms=int(timeout_ms)))
        except Exception:
            pass
    if sys.platform != "win32":
        return False
    try:
        result = ctypes.c_size_t()
        ok = ctypes.windll.user32.SendMessageTimeoutW(
            ctypes.c_void_p(target),
            ctypes.c_uint(0x003D),
            ctypes.c_void_p(0),
            ctypes.c_ssize_t(-4),
            ctypes.c_uint(0x0002),
            ctypes.c_uint(max(10, int(timeout_ms))),  # 0 = wait forever
            ctypes.byref(result),
        )
        return bool(ok)
    except Exception:
        return False


def _call_rust_ocr(image_bytes: bytes) -> Any:
    if not image_bytes:
        return None
    rs = rust_module()
    fn = getattr(rs, "ocr_image_bgra", None) if rs is not None else None
    if not callable(fn):
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            rgba = img.convert("RGBA")
            width, height = int(rgba.width), int(rgba.height)
            bgra = rgba.tobytes("raw", "BGRA")
        try:
            return fn(bgra, width, height)
        except TypeError:
            try:
                return fn(bgra, width=width, height=height)
            except TypeError:
                return fn(bgra)
    except Exception:
        return None


def ocr_image_spans(image_bytes: bytes) -> list[Any]:
    """Optional native WinRT OCR returning structured spans, or ``[]`` when unavailable."""
    raw = _call_rust_ocr(image_bytes)
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    return []


def ocr_image_bytes(image_bytes: bytes) -> str:
    """Optional native OCR over encoded screenshot bytes (returns ``""`` when unavailable)."""
    raw = _call_rust_ocr(image_bytes)
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                txt = str(item.get("text") or "").strip()
            elif isinstance(item, (list, tuple)) and item:
                txt = str(item[0] or "").strip()
            else:
                txt = str(item or "").strip()
            if txt:
                parts.append(txt)
        return "\n".join(parts)
    return str(raw or "")


def _desktop_fallback_window() -> WindowInfo | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw <= 0 or vh <= 0:
            vx, vy = 0, 0
            vw = int(user32.GetSystemMetrics(0))
            vh = int(user32.GetSystemMetrics(1))
    except Exception:
        return None
    if vw <= 0 or vh <= 0:
        return None
    return WindowInfo(hwnd=0, process_name="Desktop", title="Desktop", rect=(vx, vy, vx + vw, vy + vh))


def _candidate_if_capturable(hwnd: int, own_pid: int) -> WindowInfo | None:
    if not hwnd:
        return None
    import win32gui
    import win32process

    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception:
        return None
    if not pid or pid == own_pid:
        return None
    try:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return None
        if _is_window_cloaked(hwnd):
            return None
        class_name = win32gui.GetClassName(hwnd)
        ex_style = int(win32gui.GetWindowLong(hwnd, _GWL_EXSTYLE))
    except Exception:
        return None
    info = window_info_from_hwnd(hwnd)
    if info is None:
        return None
    if not _is_capturable_window_meta(
        class_name,
        info.process_name,
        info.title,
        info.rect,
        ex_style=ex_style,
        cloaked=False,
    ):
        return None
    return info


def get_foreground_window() -> WindowInfo:
    """Return the active desktop application window (skipping IMA & Windows shell chrome)."""
    if sys.platform != "win32":
        raise CaptureError("Foreground window capture requires Windows")
    import win32gui

    own_pid = os.getpid()
    fg = win32gui.GetForegroundWindow()
    fg_info = _candidate_if_capturable(fg, own_pid)
    if fg_info is not None:
        return fg_info

    hwnd = win32gui.GetTopWindow(0)
    seen: set[int] = set()
    while hwnd and hwnd not in seen:
        seen.add(hwnd)
        candidate = _candidate_if_capturable(hwnd, own_pid)
        if candidate is not None:
            return candidate
        hwnd = win32gui.GetWindow(hwnd, _GW_HWNDNEXT)

    desktop = _desktop_fallback_window()
    if desktop is not None:
        return desktop

    info = window_info_from_hwnd(fg)
    if info is None:
        raise CaptureError("No foreground window")
    return info


def _close_mss_quietly(handle: Any) -> None:
    close_fn = getattr(handle, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _is_real_mss_factory(mss_mod: Any, factory: Any) -> bool:
    return isinstance(mss_mod, types.ModuleType) and getattr(factory, "__module__", "").startswith("mss")


def _grab_with_sct(sct: Any, rect: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    left, top, right, bottom = rect
    vdesk = sct.monitors[0]
    v_left = int(vdesk["left"])
    v_top = int(vdesk["top"])
    v_right = v_left + int(vdesk["width"])
    v_bottom = v_top + int(vdesk["height"])
    c_left = max(left, v_left)
    c_top = max(top, v_top)
    c_right = min(right, v_right)
    c_bottom = min(bottom, v_bottom)
    if c_right - c_left <= 0 or c_bottom - c_top <= 0:
        raise CaptureError("Window lies completely outside desktop capture bounds")
    cw = c_right - c_left
    ch = c_bottom - c_top
    shot = sct.grab({"left": c_left, "top": c_top, "width": cw, "height": ch})
    img = Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX", 0, 1)
    return img, (c_left, c_top, cw, ch)


def _mss_grab_with_rect(rect: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    import mss

    factory = mss.mss
    use_cached = _is_real_mss_factory(mss, factory)
    try:
        if use_cached:
            sct = getattr(_tls, "mss_ctx", None)
            if sct is None or getattr(_tls, "mss_factory", None) is not factory:
                if sct is not None:
                    _close_mss_quietly(sct)
                    _tls.mss_ctx = None
                    _tls.mss_factory = None
                sct = factory()
                _tls.mss_ctx = sct
                _tls.mss_factory = factory
            return _grab_with_sct(sct, rect)

        prev = getattr(_tls, "mss_ctx", None)
        if prev is not None:
            _close_mss_quietly(prev)
            _tls.mss_ctx = None
            _tls.mss_factory = None
        with factory() as sct:
            return _grab_with_sct(sct, rect)
    except CaptureError:
        raise
    except Exception as exc:
        if use_cached:
            stale = getattr(_tls, "mss_ctx", None)
            if stale is not None:
                _close_mss_quietly(stale)
                _tls.mss_ctx = None
                _tls.mss_factory = None
        raise CaptureError(f"Screen grab failed: {exc}") from exc


def extract_ui_for_capture(capture: CaptureResult) -> list[Any] | None:
    """Lazily extract UI automation elements for a previously captured window."""
    if not capture.window or not capture.window.hwnd:
        return None
    try:
        return extract_ui_elements(
            capture.window.hwnd,
            window_rect=capture.window_rect,
            include_static_text=True,
        )
    except Exception:
        return None


def _virtual_desktop_bounds() -> tuple[int, int, int, int] | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw <= 0 or vh <= 0:
            vx, vy = 0, 0
            vw = int(user32.GetSystemMetrics(0))
            vh = int(user32.GetSystemMetrics(1))
    except Exception:
        return None
    if vw <= 0 or vh <= 0:
        return None
    return (vx, vy, vx + vw, vy + vh)


def _should_defer_to_injected_mss(rs: Any) -> bool:
    if not isinstance(rs, types.ModuleType):
        return False
    mss_mod = sys.modules.get("mss")
    if mss_mod is None:
        return False
    return not _is_real_mss_factory(mss_mod, getattr(mss_mod, "mss", None))


def _rust_grab_with_rect(
    rect: tuple[int, int, int, int],
) -> tuple[Image.Image, tuple[int, int, int, int]] | None:
    rs = rust_module()
    if rs is None or _should_defer_to_injected_mss(rs):
        return None
    fn = getattr(rs, "capture_region_bgra", None)
    if not callable(fn):
        return None

    left, top, right, bottom = rect
    bounds = _virtual_desktop_bounds()
    if bounds is not None:
        v_left, v_top, v_right, v_bottom = bounds
        c_left = max(int(left), v_left)
        c_top = max(int(top), v_top)
        c_right = min(int(right), v_right)
        c_bottom = min(int(bottom), v_bottom)
    else:
        c_left, c_top, c_right, c_bottom = int(left), int(top), int(right), int(bottom)

    cw = c_right - c_left
    ch = c_bottom - c_top
    if cw <= 0 or ch <= 0:
        raise CaptureError("Window lies completely outside desktop capture bounds")

    try:
        raw = fn(c_left, c_top, cw, ch)
        expected_len = cw * ch * 4
        if not isinstance(raw, (bytes, bytearray, memoryview)) or len(raw) != expected_len:
            return None
        img = Image.frombuffer("RGB", (cw, ch), raw, "raw", "BGRX", 0, 1)
        return img, (c_left, c_top, cw, ch)
    except Exception:
        return None


def _fast_grab_with_rect(rect: tuple[int, int, int, int]) -> tuple[Image.Image, tuple[int, int, int, int]]:
    rust_res = _rust_grab_with_rect(rect)
    if rust_res is not None:
        return rust_res
    return _mss_grab_with_rect(rect)


def _mss_grab(rect: tuple[int, int, int, int]) -> Image.Image:
    image, _ = _mss_grab_with_rect(rect)
    return image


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
        other_windows_provider: Callable[..., list[WindowInfo]] | None = None,
        cursor_pos_provider: Callable[[], tuple[int, int] | None] | None = None,
        max_edge: int = MAX_EDGE,
        webp_quality: int = WEBP_QUALITY,
    ) -> None:
        self._settings = settings
        self._guard = privacy_guard
        self._window_provider = window_provider or get_foreground_window
        self._grab = grab_fn or _mss_grab
        self._other_windows_provider = other_windows_provider
        self._cursor_pos_provider = cursor_pos_provider
        self._max_edge = MAX_EDGE
        self._webp_quality = WEBP_QUALITY
        self.set_capture_profile(max_edge, webp_quality)

    def _collect_other_windows(self, active_hwnd: int, *, limit: int = 6) -> list[str]:
        """Collect compact top-N non-active Z-order windows filtered through PrivacyGuard."""
        if self._guard.manual_shield or limit <= 0:
            return []
        provider = self._other_windows_provider
        if provider is None:
            if (
                self._window_provider is not get_foreground_window
                and list_windows_zorder is _DEFAULT_LIST_WINDOWS_ZORDER
            ):
                return []
            provider = list_windows_zorder
        try:
            raw = provider(max_windows=limit + 10)
        except TypeError:
            try:
                raw = provider()
            except Exception:
                return []
        except Exception:
            return []

        summaries: list[str] = []
        seen: set[tuple[str, str]] = set()
        for item in raw or ():
            info = _coerce_window_info(item)
            if info is None or info.hwnd == active_hwnd:
                continue
            blocked, _reason = self._guard.check_window(info)
            if blocked:
                continue
            proc = ntpath.basename((info.process_name or "").replace("/", "\\")).strip() or "app"
            title = " ".join((info.title or "").split())
            if len(title) > 36:
                title = title[:35].rstrip() + "…"
            key = (proc.lower(), title.lower())
            if key in seen:
                continue
            seen.add(key)
            summaries.append(f"{proc}: {title}" if title else proc)
            if len(summaries) >= limit:
                break
        return summaries

    def set_capture_profile(self, max_edge: int, webp_quality: int | None = None) -> None:
        """Update longest-edge resize target and optionally WebP encoding quality."""
        if int(max_edge) <= 0:
            raise ValueError(f"max_edge must be > 0, got {max_edge!r}")
        self._max_edge = int(max_edge)
        if webp_quality is not None:
            self._webp_quality = max(1, min(100, int(webp_quality)))

    def get_foreground_window(self) -> WindowInfo:
        return self._window_provider()

    def capture(
        self,
        *,
        save: bool = True,
        extract_ui: bool = True,
        max_edge: int | None = None,
    ) -> CaptureResult:
        """Capture the foreground window (set ``save=False`` for zero-disk-I/O hot loops)."""
        return self.capture_foreground(save=save, extract_ui=extract_ui, max_edge=max_edge)

    def capture_foreground(
        self,
        save: bool = True,
        extract_ui: bool = True,
        max_edge: int | None = None,
    ) -> CaptureResult:
        window = self._window_provider()
        blocked, reason = self._guard.check_window(window)  # metadata only - no pixels yet
        if blocked:
            raise PrivacyBlockedError(reason or "Privacy Shield blocked capture", window)

        left, top, right, bottom = window.rect
        if right - left <= 0 or bottom - top <= 0 or left <= -30000 or top <= -30000:  # minimized windows park at -32000
            raise CaptureError(f"Window {window.process_name} has no visible area to capture")

        approx_rect = (
            int(left),
            int(top),
            max(1, int(right) - int(left)),
            max(1, int(bottom) - int(top)),
        )
        ui_holder: list[Any] = [None]
        ui_thread: threading.Thread | None = None
        should_extract_ui = bool(extract_ui and self._window_provider is get_foreground_window and window.hwnd)
        if should_extract_ui:
            def _run_ui() -> None:
                try:
                    ui_holder[0] = extract_ui_elements(
                        window.hwnd,
                        window_rect=approx_rect,
                        include_static_text=True,
                    )
                except Exception:
                    ui_holder[0] = None

            ui_thread = threading.Thread(target=_run_ui, name="ima-capture-uia", daemon=True)
            ui_thread.start()

        try:
            if self._grab is _mss_grab:
                image, window_rect = _fast_grab_with_rect(window.rect)
            else:
                image = self._grab(window.rect)
                window_rect = approx_rect
            if self._window_provider is get_foreground_window:
                same_fg = False
                if sys.platform == "win32" and window.hwnd:
                    try:
                        import win32gui

                        same_fg = int(win32gui.GetForegroundWindow()) == int(window.hwnd)
                    except Exception:
                        same_fg = False
                if not same_fg:
                    try:
                        post_window = get_foreground_window()
                    except CaptureError:
                        post_window = None
                    if post_window is not None:
                        post_blocked, post_reason = self._guard.check_window(post_window)
                        if post_blocked:
                            raise PrivacyBlockedError(post_reason or "Privacy Shield blocked capture", post_window)
                        if post_window.hwnd != window.hwnd:
                            raise CaptureError("Foreground window changed during capture")

            if image.mode != "RGB":
                image = image.convert("RGB")
            native_image = image
            image = self._resize(image, max_edge=max_edge)
            data, mime = self._encode(image)

            saved_path: str | None = None
            if save:
                self._settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
                ext = "webp" if mime == "image/webp" else "png"
                path = self._settings.screenshots_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{window.hwnd}.{ext}"
                path.write_bytes(data)
                saved_path = str(path)

            dpi_scale = _dpi_scale_for_hwnd(window.hwnd)
        finally:
            if ui_thread is not None:
                ui_thread.join(timeout=1.5)

        ui_elements = ui_holder[0] if should_extract_ui else None
        captured_at_monotonic = time.monotonic()

        cursor_pos: tuple[int, int] | None = None
        try:
            pos_fn = self._cursor_pos_provider or get_cursor_pos
            raw_pos = pos_fn()
            if isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 2:
                cursor_pos = (int(raw_pos[0]), int(raw_pos[1]))
        except Exception:
            cursor_pos = None

        cursor_element_summary = ""
        if cursor_pos is not None and window_rect is not None and ui_elements is not None:
            wx, wy, ww, wh = window_rect
            cx, cy = cursor_pos
            if wx <= cx < wx + ww and wy <= cy < wy + wh:
                finder = getattr(ui_elements, "find_element_at_point", None)
                if callable(finder):
                    try:
                        hit = finder(cx, cy)
                        if hit is not None:
                            hit_name = str(getattr(hit, "name", "") or "").strip()[:36]
                            hit_role = str(getattr(hit, "role", "") or "").strip()
                            hit_id = str(getattr(hit, "id", "") or "").strip()
                            parts = [p for p in (hit_id, f"[{hit_role}]" if hit_role else "", hit_name) if p]
                            cursor_element_summary = " ".join(parts)
                    except Exception:
                        cursor_element_summary = ""

        other_windows = self._collect_other_windows(window.hwnd, limit=6)

        return CaptureResult(
            window=window,
            image_bytes=data,
            mime_type=mime,
            width=image.width,
            height=image.height,
            saved_path=saved_path,
            window_rect=window_rect,
            dpi_scale=dpi_scale,
            ui_elements=ui_elements,
            native_image=native_image,
            cursor_pos=cursor_pos,
            cursor_element_summary=cursor_element_summary,
            other_windows=other_windows,
            captured_at_monotonic=captured_at_monotonic,
        )

    def _resize(self, image: Image.Image, *, max_edge: int | None = None) -> Image.Image:
        target_edge = (
            self._max_edge
            if max_edge is None or int(max_edge) <= 0
            else int(max_edge)
        )
        longest = max(image.size)
        if longest <= target_edge:
            return image
        scale = target_edge / longest
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        return image.resize(size, Image.Resampling.BILINEAR)

    def _encode(self, image: Image.Image) -> tuple[bytes, str]:
        buf = io.BytesIO()
        try:
            image.save(buf, "WEBP", quality=self._webp_quality, method=1)
            return buf.getvalue(), "image/webp"
        except (OSError, KeyError, ValueError):  # Pillow built without WebP
            buf = io.BytesIO()
            image.save(buf, "PNG", optimize=False)
            return buf.getvalue(), "image/png"


def screenshot_path_for(settings: ImaSettings, name: str) -> Path:
    """Helper for other modules that need a path inside the screenshots dir."""
    clean = Path(name).name
    if not clean or clean in (".", "..") or clean != name:
        raise ValueError(f"Invalid screenshot filename: {name!r}")
    return settings.screenshots_dir / clean
