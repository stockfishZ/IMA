"""Pure, testable desktop/file helper functions for the v3.1.1 tool loop.

All Win32/IO boundaries are injectable so unit tests run without touching the
real desktop, clipboard, or clock.
"""

from __future__ import annotations

import ctypes
import fnmatch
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
    "focus_window_by_target",
    "read_clipboard_text",
    "wait_seconds",
    "patch_file_exact",
    "grep_files_bounded",
    "resolve_row_target",
    "format_click_echo",
]

_SKIP_SEARCH_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", "AppData", "$RECYCLE.BIN"}
)
_SW_RESTORE = 9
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


def _focus_win32(hwnd: int) -> tuple[bool, str | None]:
    if sys.platform != "win32":
        return False, "Window focusing requires Windows"
    try:
        user32 = ctypes.windll.user32
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_RESTORE)
        if not user32.SetForegroundWindow(ctypes.c_void_p(hwnd)):
            return False, f"Windows denied bringing window {hwnd} to foreground"
        return True, None
    except Exception as exc:
        return False, f"Failed to focus window {hwnd}: {exc}"


def focus_window_by_target(
    target: str | int,
    *,
    windows_fn: Callable[..., Sequence[Any]] | None = None,
    focus_fn: Callable[[int], Any] | None = None,
) -> tuple[bool, str, str | None]:
    """Focus a window matched by hwnd, process/stem, title, or substring."""
    if isinstance(target, bool):
        target = ""
    raw = str(target).strip() if not isinstance(target, int) else str(target)
    if not raw or (isinstance(target, int) and target <= 0):
        return False, "", "Target window is empty"
    if windows_fn is None:
        from ima.vision.capture import list_windows_zorder

        windows_fn = list_windows_zorder
    try:
        windows = list(windows_fn(max_windows=64) or [])
    except Exception as exc:
        return False, "", f"Failed to list windows: {exc}"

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
