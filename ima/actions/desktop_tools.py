"""Pure, testable desktop/file helper functions for the v3.1.1 tool loop.

All Win32/IO boundaries are injectable so unit tests run without touching the
real desktop, clipboard, or clock.
"""

from __future__ import annotations

import ctypes
import fnmatch
import functools
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ima.actions.policy import _is_sensitive_file_path, _is_within_allowed_roots
from ima.security.redact import redact_secrets

__all__ = [
    "list_windows_text",
    "focus_window_hardened",
    "focus_window_by_target",
    "window_control_action",
    "read_clipboard_text",
    "execute_read_screen_text",
    "wait_seconds",
    "patch_file_exact",
    "grep_files_bounded",
    "resolve_row_target",
    "format_click_echo",
]

_SKIP_SEARCH_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", "AppData", "$RECYCLE.BIN"}
)
_SW_MAXIMIZE = 3
_SW_MINIMIZE = 6
_SW_RESTORE = 9
_WM_CLOSE = 0x0010
_SPI_GETWORKAREA = 0x0030
_MONITOR_DEFAULTTONEAREST = 2
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_WAIT_MIN_SECONDS = 0.1
_WAIT_MAX_SECONDS = 10.0
_WAIT_SLICE_SECONDS = 0.05
_ROW_ROLES = frozenset({"ListItem", "TreeItem", "DataItem"})
_CLICKABLE_ROLES = frozenset({"Hyperlink", "CheckBox", "Button"})
_GREP_SCAN_DEADLINE_SECONDS = 2.0
_GREP_LINE_SEARCH_CHARS = 4096


def _win_attr(win: Any, name: str, default: Any = None) -> Any:
    if isinstance(win, dict):
        return win.get(name, default)
    return getattr(win, name, default)


def list_windows_text(
    max_windows: int = 32,
    *,
    windows_fn: Callable[..., Sequence[Any]] | None = None,
) -> str:
    """Format visible top-level windows in Z-order as concise numbered lines."""
    cap = max(0, int(max_windows))
    if cap <= 0:
        return "No visible windows."
    if windows_fn is None:
        from ima.vision.capture import list_windows_zorder as windows_fn_default

        windows_fn = windows_fn_default
    try:
        windows = windows_fn(max_windows=cap)
    except Exception as exc:
        return f"Failed to list windows: {exc}"
    windows = list(windows or [])
    if not windows:
        return "No visible windows."
    lines: list[str] = []
    for idx, win in enumerate(windows[:cap]):
        hwnd = _win_attr(win, "hwnd", 0)
        proc = _win_attr(win, "process_name", "") or "unknown.exe"
        title = _win_attr(win, "title", "") or ""
        rect = _win_attr(win, "rect", (0, 0, 0, 0))
        try:
            left, top, right, bottom = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            x, y, w, h = left, top, right - left, bottom - top
        except (TypeError, ValueError, IndexError):
            x = y = w = h = 0
        lines.append(f'{idx}. [hwnd={int(hwnd)}] {proc} — "{title}" ({x},{y},{w},{h})')
    return "\n".join(lines)


_ASFW_ANY = 0xFFFFFFFF


def focus_window_hardened(
    hwnd: int,
    timeout_ms: int = 150,
    *,
    user32: Any = None,
    kernel32: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Bring ``hwnd`` to foreground with ``SW_RESTORE``, ``AttachThreadInput`` fallback, and verification poll."""
    try:
        target = int(hwnd or 0)
    except (TypeError, ValueError):
        return False
    if target <= 0:
        return False
    if user32 is None:
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
    if kernel32 is None and sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32

    is_mock = user32 is not getattr(ctypes, "windll", None) and (
        sys.platform != "win32" or user32 is not ctypes.windll.user32
    )
    h_arg: Any = target if is_mock else ctypes.c_void_p(target)

    def _fg() -> int:
        try:
            return int(user32.GetForegroundWindow() or 0)
        except Exception:
            return 0

    if _fg() == target:
        return True

    deadline = monotonic_fn() + max(0.01, float(timeout_ms) / 1000.0)
    try:
        if user32.IsIconic(h_arg):
            user32.ShowWindow(h_arg, _SW_RESTORE)
    except Exception:
        pass

    # Attempt 1: direct SetForegroundWindow + BringWindowToTop
    try:
        user32.SetForegroundWindow(h_arg)
    except Exception:
        pass
    try:
        if hasattr(user32, "BringWindowToTop"):
            user32.BringWindowToTop(h_arg)
    except Exception:
        pass

    quick_deadline = min(deadline, monotonic_fn() + 0.04)
    while True:
        if _fg() == target:
            return True
        if monotonic_fn() >= quick_deadline:
            break
        sleep_fn(0.01)

    # Attempt 2: Win11 foreground-lock fallback via AttachThreadInput
    attached_pairs: list[tuple[int, int]] = []
    try:
        cur_tid = int(kernel32.GetCurrentThreadId()) if kernel32 is not None else 0
        fg_hwnd = _fg()
        fg_tid = 0
        target_tid = 0
        if hasattr(user32, "GetWindowThreadProcessId"):
            if fg_hwnd:
                fg_arg: Any = fg_hwnd if is_mock else ctypes.c_void_p(fg_hwnd)
                fg_tid = int(user32.GetWindowThreadProcessId(fg_arg, None) or 0)
            target_tid = int(user32.GetWindowThreadProcessId(h_arg, None) or 0)
        if hasattr(user32, "AttachThreadInput") and cur_tid:
            for other_tid in (fg_tid, target_tid):
                if other_tid and other_tid != cur_tid and (cur_tid, other_tid) not in attached_pairs:
                    if user32.AttachThreadInput(cur_tid, other_tid, True):
                        attached_pairs.append((cur_tid, other_tid))
        if hasattr(user32, "AllowSetForegroundWindow"):
            try:
                user32.AllowSetForegroundWindow(_ASFW_ANY)
            except Exception:
                pass
        if hasattr(user32, "BringWindowToTop"):
            try:
                user32.BringWindowToTop(h_arg)
            except Exception:
                pass
        try:
            user32.SetForegroundWindow(h_arg)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if hasattr(user32, "AttachThreadInput"):
            for tid_a, tid_b in reversed(attached_pairs):
                try:
                    user32.AttachThreadInput(tid_a, tid_b, False)
                except Exception:
                    pass

    while True:
        if _fg() == target:
            return True
        if monotonic_fn() >= deadline:
            return False
        sleep_fn(0.01)


def _focus_win32(hwnd: int) -> tuple[bool, str | None]:
    if sys.platform != "win32":
        return False, "Window focusing requires Windows"
    try:
        if not focus_window_hardened(hwnd):
            return False, f"Windows denied bringing window {hwnd} to foreground"
        return True, None
    except Exception as exc:
        return False, f"Failed to focus window {hwnd}: {exc}"


def focus_window_by_target(
    target: str | int,
    *,
    windows: Sequence[Any] | None = None,
    windows_fn: Callable[..., Sequence[Any]] | None = None,
    focus_fn: Callable[[int], Any] | None = None,
) -> tuple[bool, str, str | None]:
    """Focus a window matched by hwnd, process/stem, title, or substring."""
    if isinstance(target, bool):
        target = ""
    raw = str(target).strip() if not isinstance(target, int) else str(target)
    if not raw or (isinstance(target, int) and target <= 0):
        return False, "", "Target window is empty"
    if windows is not None:
        win_list = list(windows)
    else:
        if windows_fn is None:
            from ima.vision.capture import list_windows_zorder

            windows_fn = list_windows_zorder
        try:
            win_list = list(windows_fn(max_windows=64) or [])
        except Exception as exc:
            return False, "", f"Failed to list windows: {exc}"
    windows = win_list

    def _hwnd(w: Any) -> int:
        try:
            return int(_win_attr(w, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            return 0

    match: Any | None = None
    numeric: int | None = None
    if isinstance(target, int) and not isinstance(target, bool):
        numeric = target
    elif raw.lstrip("-").isdigit():
        numeric = int(raw)
    if numeric is not None:
        match = next((w for w in windows if _hwnd(w) == numeric), None)

    if match is None:
        needle = raw.lower()
        for w in windows:
            proc = str(_win_attr(w, "process_name", "") or "")
            stem = Path(proc).stem
            if needle in {proc.lower(), stem.lower()}:
                match = w
                break
    if match is None:
        needle = raw.lower()
        for w in windows:
            if str(_win_attr(w, "title", "") or "").lower() == needle:
                match = w
                break
    if match is None:
        needle = raw.lower()
        for w in windows:
            title = str(_win_attr(w, "title", "") or "").lower()
            proc = str(_win_attr(w, "process_name", "") or "").lower()
            if needle in title or needle in proc:
                match = w
                break
    if match is None:
        return False, "", f"No visible window matching {raw!r}"

    hwnd = _hwnd(match)
    if hwnd <= 0:
        return False, "", f"Matched window {raw!r} has no valid hwnd"
    if focus_fn is not None:
        try:
            result = focus_fn(hwnd)
        except Exception as exc:
            return False, "", f"Failed to focus window {hwnd}: {exc}"
        if result is False:
            return False, "", f"Windows denied bringing window {hwnd} to foreground"
    else:
        ok, err = _focus_win32(hwnd)
        if not ok:
            return False, "", err
    proc = str(_win_attr(match, "process_name", "") or "unknown.exe")
    title = str(_win_attr(match, "title", "") or "")
    return True, f'Focused [hwnd={hwnd}] {proc} — "{title}"', None


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("rcMonitor", _WinRect),
        ("rcWork", _WinRect),
        ("dwFlags", ctypes.c_uint),
    ]


_WINDOW_CONTROL_ALIASES: dict[str, str] = {
    "min": "minimize",
    "minimize": "minimize",
    "max": "maximize",
    "maximize": "maximize",
    "restore": "restore",
    "unmaximize": "restore",
    "snap_left": "snap_left",
    "snapleft": "snap_left",
    "left": "snap_left",
    "snap_right": "snap_right",
    "snapright": "snap_right",
    "right": "snap_right",
    "close": "close",
}


def _resolve_work_area(hwnd: int, *, user32: Any, is_mock: bool) -> tuple[int, int, int, int] | None:
    """Return ``(left, top, right, bottom)`` monitor work area via MonitorInfo or ``SPI_GETWORKAREA``."""
    h_arg: Any = hwnd if is_mock else ctypes.c_void_p(hwnd)
    if hasattr(user32, "MonitorFromWindow") and hasattr(user32, "GetMonitorInfoW"):
        try:
            hmon = user32.MonitorFromWindow(h_arg, _MONITOR_DEFAULTTONEAREST)
            if hmon:
                info = _MonitorInfo()
                info.cbSize = ctypes.sizeof(_MonitorInfo)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                    r = info.rcWork
                    if r.right > r.left and r.bottom > r.top:
                        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:
            pass
    if hasattr(user32, "SystemParametersInfoW"):
        try:
            rect = _WinRect()
            if user32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
    return None


def _match_window_in_list(target: str | int, windows: Sequence[Any]) -> Any | None:
    raw = str(target).strip() if not isinstance(target, int) else str(target)
    if not raw:
        return None

    def _hwnd(w: Any) -> int:
        try:
            return int(_win_attr(w, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            return 0

    numeric: int | None = None
    if isinstance(target, int) and not isinstance(target, bool):
        numeric = target
    elif raw.lstrip("-").isdigit():
        numeric = int(raw)
    if numeric is not None:
        found = next((w for w in windows if _hwnd(w) == numeric), None)
        if found is not None:
            return found

    needle = raw.lower()
    for w in windows:
        proc = str(_win_attr(w, "process_name", "") or "")
        stem = Path(proc).stem
        if needle in {proc.lower(), stem.lower()}:
            return w
    for w in windows:
        if str(_win_attr(w, "title", "") or "").lower() == needle:
            return w
    for w in windows:
        title = str(_win_attr(w, "title", "") or "").lower()
        proc = str(_win_attr(w, "process_name", "") or "").lower()
        if needle in title or needle in proc:
            return w
    return None


def window_control_action(
    op: str,
    target: str | None = None,
    *,
    hwnd: int | None = None,
    windows: Sequence[Any] | None = None,
    windows_fn: Callable[..., Sequence[Any]] | None = None,
    foreground_fn: Callable[[], int] | None = None,
    work_area_fn: Callable[[int], tuple[int, int, int, int]] | None = None,
    user32: Any = None,
) -> tuple[bool, str, str | None]:
    """Minimize, maximize, restore, snap left/right, or close a desktop window via Win32."""
    norm_raw = re.sub(r"[\s-]+", "_", str(op or "").strip().lower())
    norm_op = _WINDOW_CONTROL_ALIASES.get(norm_raw)
    if norm_op is None:
        return False, "", f"Unsupported window_control operation: {op!r}"

    if user32 is None:
        if sys.platform != "win32":
            return False, "", "Window control requires Windows"
        user32 = ctypes.windll.user32

    is_mock = sys.platform != "win32" or user32 is not ctypes.windll.user32

    resolved_hwnd = 0
    matched_desc = ""
    if hwnd is not None and not isinstance(hwnd, bool):
        try:
            resolved_hwnd = int(hwnd)
        except (TypeError, ValueError):
            return False, "", f"Invalid window hwnd: {hwnd!r}"
    elif target is not None and str(target).strip():
        if windows is not None:
            win_list = list(windows)
        else:
            if windows_fn is None:
                from ima.vision.capture import list_windows_zorder

                windows_fn = list_windows_zorder
            try:
                win_list = list(windows_fn(max_windows=64) or [])
            except Exception as exc:
                return False, "", f"Failed to list windows: {exc}"
        match = _match_window_in_list(str(target).strip(), win_list)
        if match is None:
            return False, "", f"No visible window matching {target!r}"
        try:
            resolved_hwnd = int(_win_attr(match, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            resolved_hwnd = 0
        proc = str(_win_attr(match, "process_name", "") or "")
        title = str(_win_attr(match, "title", "") or "")
        if proc or title:
            matched_desc = f' {proc} — "{title}"'
    else:
        try:
            if foreground_fn is not None:
                resolved_hwnd = int(foreground_fn() or 0)
            else:
                resolved_hwnd = int(user32.GetForegroundWindow() or 0)
        except Exception as exc:
            return False, "", f"Failed to resolve foreground window: {exc}"

    if resolved_hwnd <= 0:
        return False, "", "No valid target window found"

    h_arg: Any = resolved_hwnd if is_mock else ctypes.c_void_p(resolved_hwnd)

    try:
        if norm_op == "minimize":
            user32.ShowWindow(h_arg, _SW_MINIMIZE)
            return True, f"Minimized [hwnd={resolved_hwnd}]{matched_desc}", None
        if norm_op == "maximize":
            user32.ShowWindow(h_arg, _SW_MAXIMIZE)
            return True, f"Maximized [hwnd={resolved_hwnd}]{matched_desc}", None
        if norm_op == "restore":
            user32.ShowWindow(h_arg, _SW_RESTORE)
            return True, f"Restored [hwnd={resolved_hwnd}]{matched_desc}", None
        if norm_op in ("snap_left", "snap_right"):
            if work_area_fn is not None:
                work = work_area_fn(resolved_hwnd)
            else:
                work = _resolve_work_area(resolved_hwnd, user32=user32, is_mock=is_mock)
            if work is None or len(work) != 4:
                return False, "", "Failed to determine monitor work area"
            left, top, right, bottom = (int(work[0]), int(work[1]), int(work[2]), int(work[3]))
            total_w = right - left
            total_h = bottom - top
            if total_w <= 0 or total_h <= 0:
                return False, "", f"Invalid monitor work area: {work!r}"
            half_w = total_w // 2
            if norm_op == "snap_left":
                x, y, w, h = left, top, half_w, total_h
                label = "Snapped left"
            else:
                x, y, w, h = left + half_w, top, total_w - half_w, total_h
                label = "Snapped right"
            user32.ShowWindow(h_arg, _SW_RESTORE)
            ok_pos = user32.SetWindowPos(
                h_arg,
                0 if is_mock else ctypes.c_void_p(0),
                x,
                y,
                w,
                h,
                _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
            )
            if ok_pos is False or ok_pos == 0:
                return False, "", f"SetWindowPos failed for hwnd={resolved_hwnd}"
            return True, f"{label} [hwnd={resolved_hwnd}]{matched_desc} ({x},{y},{w},{h})", None
        # norm_op == "close"
        if hasattr(user32, "PostMessageW"):
            ok_msg = user32.PostMessageW(h_arg, _WM_CLOSE, 0, 0)
        elif hasattr(user32, "SendMessageW"):
            ok_msg = user32.SendMessageW(h_arg, _WM_CLOSE, 0, 0)
        else:
            return False, "", "Win32 user32 backend lacks PostMessageW/SendMessageW"
        if ok_msg is False or ok_msg == 0:
            return False, "", f"Failed to post WM_CLOSE to hwnd={resolved_hwnd}"
        return True, f"Sent close request to [hwnd={resolved_hwnd}]{matched_desc}", None
    except Exception as exc:
        return False, "", f"window_control({norm_op}) failed for hwnd={resolved_hwnd}: {exc}"


def read_clipboard_text(
    read_fn: Callable[[], Any],
    *,
    max_chars: int = 4096,
) -> tuple[bool, str, str | None]:
    """Read clipboard text through ``read_fn``, redact secrets, and bound length."""
    try:
        text = read_fn()
    except Exception as exc:
        return False, "", f"Failed to read clipboard: {exc}"
    if text is None or not str(text):
        return True, "Clipboard is empty.", None
    redacted = redact_secrets(str(text))
    limit = max(1, int(max_chars))
    if len(redacted) > limit:
        redacted = redacted[:limit].rstrip() + "\n... (truncated)"
    return True, redacted, None


@functools.lru_cache(maxsize=1)
def _default_privacy_guard() -> Any:
    from ima.config import ImaSettings
    from ima.vision.privacy_guard import PrivacyGuard

    return PrivacyGuard(ImaSettings())


def execute_read_screen_text(
    capture: Any,
    *,
    max_chars: int = 4000,
    privacy_guard: Any = None,
    ocr_fn: Callable[[bytes], str] | None = None,
) -> dict[str, Any]:
    """Extract readable screen text from ``capture`` via local WinRT OCR (respecting PrivacyGuard)."""
    if capture is None:
        return {"ok": False, "text": "", "line_count": 0, "error": "No active screen capture available"}

    guard = privacy_guard if privacy_guard is not None else _default_privacy_guard()
    if getattr(guard, "manual_shield", False):
        return {"ok": False, "text": "", "line_count": 0, "error": "Privacy Shield is enabled"}

    win = getattr(capture, "window", None)
    if win is not None:
        try:
            blocked, reason = guard.check_window(win)
        except Exception as exc:
            return {"ok": False, "text": "", "line_count": 0, "error": f"Privacy check failed: {exc}"}
        if blocked:
            return {
                "ok": False,
                "text": "",
                "line_count": 0,
                "error": reason or "Target window is privacy-blocked",
            }

    image_bytes = getattr(capture, "image_bytes", None)
    if not image_bytes:
        return {"ok": False, "text": "", "line_count": 0, "error": "Capture contains no image bytes"}

    if ocr_fn is None:
        from ima.vision.capture import ocr_image_bytes

        ocr_fn = ocr_image_bytes

    try:
        raw_text = ocr_fn(image_bytes)
    except Exception as exc:
        return {"ok": False, "text": "", "line_count": 0, "error": f"OCR failed: {exc}"}

    cleaned = redact_secrets(str(raw_text or "")).replace("\r\n", "\n").strip()
    limit = max(1, int(max_chars))
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip() + "\n... (truncated)"
    line_count = sum(1 for ln in cleaned.splitlines() if ln.strip()) if cleaned else 0
    return {"ok": True, "text": cleaned, "line_count": line_count, "error": None}


def wait_seconds(
    seconds: float,
    *,
    cancel_event: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str, str | None]:
    """Sleep bounded to [0.1, 10.0] seconds in 0.05 s slices, honouring cancellation."""
    try:
        sec = float(seconds)
    except (TypeError, ValueError):
        return False, "", f"Invalid wait duration: {seconds!r}"
    if sec != sec:  # NaN
        return False, "", f"Invalid wait duration: {seconds!r}"
    sec = max(_WAIT_MIN_SECONDS, min(_WAIT_MAX_SECONDS, sec))
    remaining = sec
    while remaining > 1e-9:
        if cancel_event is not None and cancel_event.is_set():
            return False, "", "Wait cancelled"
        chunk = min(_WAIT_SLICE_SECONDS, remaining)
        try:
            sleep_fn(chunk)
        except Exception as exc:
            return False, "", f"Wait failed: {exc}"
        remaining -= chunk
    if cancel_event is not None and cancel_event.is_set():
        return False, "", "Wait cancelled"
    return True, f"Waited {sec:.2f}s", None


def patch_file_exact(
    path: Path,
    old_text: str,
    new_text: str,
    *,
    allowed_roots: Sequence[str | Path],
    replace_all: bool = False,
) -> tuple[bool, str, str | None]:
    """Replace exact ``old_text`` in an allowed, non-sensitive file atomically."""
    if not old_text:
        return False, "", "old_text must not be empty"
    try:
        resolved = Path(path).resolve(strict=False)
    except (OSError, ValueError) as exc:
        return False, "", f"Invalid path: {exc}"
    if not _is_within_allowed_roots(resolved, list(allowed_roots)):
        return False, "", f"Path is outside allowed roots: {resolved}"
    sens = _is_sensitive_file_path(resolved)
    if sens:
        return False, "", f"Blocked sensitive path ({sens}): {resolved}"
    if not resolved.is_file():
        return False, "", f"File not found: {resolved}"
    try:
        raw = resolved.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, "", f"Failed to read {resolved}: {exc}"
    count = text.count(old_text)
    if count == 0:
        return False, "", f"old_text not found in {resolved}"
    if count > 1 and not replace_all:
        return False, "", (
            f"old_text matched {count} times in {resolved}; pass replace_all=True to replace all"
        )
    updated = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
    tmp = resolved.with_name(f".{resolved.name}.ima.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(updated.encode("utf-8"))
        os.replace(tmp, resolved)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False, "", f"Failed to write {resolved}: {exc}"
    replaced = count if replace_all else 1
    return True, f"Patched {resolved}: replaced {replaced} occurrence(s)", None


def grep_files_bounded(
    root_dir: Path,
    pattern: str,
    *,
    allowed_roots: Sequence[str | Path],
    glob_pattern: str | None = None,
    max_matches: int = 50,
    max_bytes_per_file: int = 262_144,
    case_sensitive: bool = False,
    literal: bool = False,
) -> tuple[bool, str, str | None]:
    """Grep files under ``root_dir`` with containment, skip, size, and secret safeguards."""
    try:
        root = Path(root_dir).resolve(strict=False)
    except (OSError, ValueError) as exc:
        return False, "", f"Invalid root: {exc}"
    if not _is_within_allowed_roots(root, list(allowed_roots)):
        return False, "", f"Root is outside allowed roots: {root}"
    if not root.is_dir():
        return False, "", f"Search root not found: {root}"
    if not pattern:
        return False, "", "Search pattern must not be empty"
    try:
        flags = 0 if case_sensitive else re.IGNORECASE
        regex = re.compile(re.escape(pattern) if literal else pattern, flags)
    except re.error as exc:
        return False, "", f"Invalid regex pattern: {exc}"

    cap = max(1, int(max_matches))
    byte_cap = max(1, int(max_bytes_per_file))
    glob_low = glob_pattern.lower() if glob_pattern else None
    lines: list[str] = []
    truncated = False
    deadline = time.monotonic() + _GREP_SCAN_DEADLINE_SECONDS
    allowed = list(allowed_roots)

    def _skip_dir(name: str, parent: Path) -> bool:
        low = name.lower()
        if name in _SKIP_SEARCH_DIRS or low in _SKIP_SEARCH_DIRS:
            return True
        cand_dir = parent / name
        if cand_dir.is_symlink():
            return True
        if _is_sensitive_file_path(cand_dir):
            return True
        return False

    stop = False
    for dirpath, dirnames, filenames in os.walk(root):
        if time.monotonic() >= deadline:
            truncated = True
            break
        dirnames[:] = sorted(d for d in dirnames if not _skip_dir(d, Path(dirpath)))
        for fname in sorted(filenames):
            if truncated or time.monotonic() >= deadline:
                truncated = True
                stop = True
                break
            cand = Path(dirpath) / fname
            if cand.is_symlink() or _is_sensitive_file_path(cand):
                continue
            try:
                resolved = cand.resolve(strict=False)
            except (OSError, ValueError):
                continue
            if not _is_within_allowed_roots(resolved, [root]) or not _is_within_allowed_roots(
                resolved, allowed
            ):
                continue
            rel = os.path.relpath(cand, root).replace("\\", "/")
            if glob_low and not (
                fnmatch.fnmatch(fname.lower(), glob_low) or fnmatch.fnmatch(rel.lower(), glob_low)
            ):
                continue
            try:
                if cand.stat().st_size > byte_cap:
                    continue
                raw = cand.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:1024]:
                continue
            text = raw.decode("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if time.monotonic() >= deadline:
                    truncated = True
                    stop = True
                    break
                line = line[:_GREP_LINE_SEARCH_CHARS]
                if not regex.search(line):
                    continue
                if len(lines) >= cap:
                    truncated = True
                    stop = True
                    break
                safe = redact_secrets(line)
                if len(safe) > 160:
                    safe = safe[:160]
                lines.append(f"{rel}:{lineno}: {safe}")
        if stop:
            break

    if not lines:
        if truncated:
            return True, f"No matches before scan limit for {pattern!r} under {root}", None
        return True, f"No matches for {pattern!r} under {root}", None
    out = "\n".join(lines)
    if truncated:
        out += "\n(truncated)"
    return True, out, None


def _rect_parts(rect: Any) -> tuple[int, int, int, int] | None:
    try:
        x, y, w, h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    except (TypeError, ValueError, IndexError):
        return None
    if w <= 0 or h <= 0:
        return None
    return x, y, w, h


def resolve_row_target(elements: Sequence[Any], el: Any) -> Any:
    """Resolve a row/list/text element to its smallest contained clickable child."""
    role = str(getattr(el, "role", "") or "")
    if role.lower() not in {r.lower() for r in _ROW_ROLES}:
        return el
    row = _rect_parts(getattr(el, "rect", None))
    if row is None:
        return el
    rx, ry, rw, rh = row
    row_area = rw * rh
    best: Any | None = None
    best_area: int | None = None
    for cand in elements:
        if cand is el:
            continue
        c_role = str(getattr(cand, "role", "") or "")
        if c_role.lower() not in {r.lower() for r in _CLICKABLE_ROLES}:
            continue
        crect = _rect_parts(getattr(cand, "rect", None))
        if crect is None:
            continue
        cx, cy, cw, ch = crect
        if not (cx >= rx and cy >= ry and cx + cw <= rx + rw and cy + ch <= ry + rh):
            continue
        area = cw * ch
        if area >= row_area:
            continue
        if best_area is None or area < best_area:
            best = cand
            best_area = area
    return best if best is not None else el


def format_click_echo(
    x: int,
    y: int,
    *,
    button: str = "left",
    clicks: int = 1,
    element_id: str = "",
    expected_name: str = "",
    actual_role: str = "",
    actual_name: str = "",
) -> str:
    """Format a compact click confirmation line for the model and telemetry."""
    parts = ["Clicked"]
    eid = str(element_id or "").strip()
    if eid:
        parts.append(eid if eid.startswith("#") else f"#{eid}")
    role = str(actual_role or "").strip()
    if role:
        parts.append(f"[{role}]")
    name = str(actual_name or "").strip()
    if name:
        parts.append(f'"{name}"')
    parts.append(f"at ({int(x)}, {int(y)})")
    parts.append(f"[{button or 'left'} x{max(1, int(clicks))}]")
    echo = " ".join(parts)
    expected = str(expected_name or "").strip()
    if expected and name and expected.lower() != name.lower():
        echo += f' (expected "{expected}", actual "{name}")'
    return echo
