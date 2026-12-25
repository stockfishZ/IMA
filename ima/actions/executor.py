"""Safe action executor (PSD 5.2):
- Re-evaluates ActionPolicy locally (never trusts caller/model state).
- TOCTOU HWND + process_name verification before Ctrl+V paste, with clipboard save/restore.
- Non-elevated bounded shell execution (15 s default timeout, 8 KB stdout+stderr cap, killable process tree).
- Every outcome is written to AuditLogger.
"""

from __future__ import annotations

import ctypes
import fnmatch
import functools
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol

from ima.actions.audit import AuditLogger
from ima.actions.desktop_tools import (
    focus_window_by_target,
    format_click_echo,
    grep_files_bounded,
    list_windows_text,
    patch_file_exact,
    read_clipboard_text,
    wait_seconds,
)
from ima.actions.policy import (
    ActionPolicy,
    _GUI_ACTIONS,
    _is_admin_console_exe,
    _is_sensitive_file_path,
    _is_terminal_window,
)
from ima.actions.shell_session import PersistentPowerShellSession
from ima.models import ActionProposal, ActionResult, ActionType, PermissionTier, WindowInfo
from ima.security.redact import redact_secrets
from ima.vision.capture import window_info_from_hwnd

DEFAULT_SHELL_TIMEOUT_SECONDS = 15
DEFAULT_SHELL_OUTPUT_CAP_BYTES = 8 * 1024
_ORIGINAL_POPEN = subprocess.Popen
DEFAULT_FILE_READ_CAP_BYTES = 16 * 1024
_MAX_DIR_ENTRIES = 120
_MAX_SEARCH_HITS = 60
_CLIPBOARD_RESTORE_DELAY_SECONDS = 0.15
_SKIP_SEARCH_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "AppData", "$RECYCLE.BIN"})
_APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "explorer": "explorer.exe",
    "mspaint": "mspaint.exe",
    "paint": "mspaint.exe",
    "code": "code",
    "vscode": "code",
    "vs code": "code",
    "ltspice": "XVIIx64.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "firefox": "firefox.exe",
    "brave": "brave.exe",
    "discord": "Discord.exe",
    "spotify": "Spotify.exe",
    "terminal": "wt.exe",
    "wt": "wt.exe",
    "windows terminal": "wt.exe",
}
_APP_PATHS_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
_SKIP_SHORTCUT_TOKENS = frozenset({"uninstall", "uninstaller", "setup", "updater", "help"})
_COMMON_INSTALL_PATHS: dict[str, tuple[str, ...]] = {
    "chrome": (r"Google\Chrome\Application\chrome.exe",),
    "google chrome": (r"Google\Chrome\Application\chrome.exe",),
    "edge": (r"Microsoft\Edge\Application\msedge.exe",),
    "msedge": (r"Microsoft\Edge\Application\msedge.exe",),
    "microsoft edge": (r"Microsoft\Edge\Application\msedge.exe",),
    "firefox": (r"Mozilla Firefox\firefox.exe",),
    "brave": (r"BraveSoftware\Brave-Browser\Application\brave.exe",),
    "code": (r"Programs\Microsoft VS Code\Code.exe", r"Microsoft VS Code\Code.exe"),
    "vscode": (r"Programs\Microsoft VS Code\Code.exe", r"Microsoft VS Code\Code.exe"),
    "vs code": (r"Programs\Microsoft VS Code\Code.exe", r"Microsoft VS Code\Code.exe"),
    "spotify": (r"Spotify\Spotify.exe", r"Microsoft\WindowsApps\Spotify.exe"),
}
_APP_INDEX_TTL_SECONDS = 300.0
_APP_INDEX_LOCK = threading.Lock()
_APP_INDEX_CACHE: dict[tuple[str, ...], tuple[float, list[tuple[str, str]]]] = {}
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


class ClipboardBusyError(RuntimeError):
    """Raised when the Windows clipboard remains locked after retries."""


class ClipboardBackend(Protocol):
    def snapshot(self) -> Any: ...
    def restore(self, snap: Any) -> None: ...
    def set_text(self, text: str) -> None: ...


class KeyboardBackend(Protocol):
    def send_ctrl_v(self) -> None: ...


class PointerBackend(Protocol):
    def move_to(self, x: int, y: int) -> None: ...
    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None: ...
    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
        abort_event: threading.Event | None = None,
    ) -> None: ...
    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None: ...
    def type_text(
        self,
        text: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> None: ...
    def press_key(self, keys: str | list[str]) -> None: ...


class UiaActionBackend(Protocol):
    def press(
        self,
        hwnd: int | None,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str: ...
    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str: ...


class _DefaultPointerBackend:
    """Lazy-importing Win32 pointer/keyboard adapter backed by ``ima.actions.input_win32``."""

    def __init__(self) -> None:
        self._driver: Any = None

    def _get_driver(self) -> Any:
        if self._driver is None:
            from ima.actions.input_win32 import Win32InputDriver

            self._driver = Win32InputDriver()
        return self._driver

    def move_to(self, x: int, y: int) -> None:
        self._get_driver().move_to(x, y)

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self._get_driver().click(x, y, button=button, clicks=clicks)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
        abort_event: threading.Event | None = None,
    ) -> None:
        self._get_driver().drag(x1, y1, x2, y2, button=button, abort_event=abort_event)

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self._get_driver().scroll(x, y, dx=dx, dy=dy)

    def type_text(
        self,
        text: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> None:
        self._get_driver().type_text(text, abort_event=abort_event)

    def press_key(self, keys: str | list[str]) -> None:
        self._get_driver().press_hotkey(keys)


class _DefaultUiaActionBackend:
    """Lazy-importing UIA action adapter backed by ``ima.vision.ui_elements``."""

    @staticmethod
    def _to_status(res: Any) -> str:
        if isinstance(res, str):
            return res
        if getattr(res, "ok", False):
            return "uia_invoked"
        if getattr(res, "blocked_password", False):
            return "blocked_password"
        if getattr(res, "stale", False):
            return "stale"
        return str(getattr(res, "error", "") or "input_failed")

    def press(
        self,
        hwnd: int | None,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str:
        from ima.vision import ui_elements

        if rect is None:
            return "unsupported_pattern"
        res = ui_elements.uia_press_element(
            rect,
            hwnd=int(hwnd or 0),
            expected_name=element_name,
            expected_role=element_role,
        )
        return self._to_status(res)

    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str:
        from ima.vision import ui_elements

        if rect is None:
            return "unsupported_pattern"
        res = ui_elements.uia_set_value(
            rect,
            value,
            hwnd=int(hwnd or 0),
            expected_name=element_name,
            expected_role=element_role,
        )
        return self._to_status(res)


def _default_is_uipi_blocked(hwnd: int) -> bool:
    try:
        from ima.actions.input_win32 import is_uipi_blocked
    except Exception:
        return False
    try:
        return bool(is_uipi_blocked(hwnd))
    except Exception:
        return False


def _default_window_root_at_point(x: int, y: int) -> int | None:
    try:
        from ima.actions.input_win32 import window_root_at_point
    except Exception:
        if sys.platform != "win32":
            return None
        try:
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            hwnd = user32.WindowFromPoint(wt.POINT(int(x), int(y)))
            if not hwnd:
                return None
            root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
            return int(root or hwnd)
        except Exception:
            return None
    try:
        hit = window_root_at_point(x, y)
        return int(hit) if hit else None
    except Exception:
        return None


def _default_password_check(x: int | None, y: int | None) -> bool:
    try:
        from ima.actions import input_win32
    except Exception:
        return False
    try:
        if x is not None and y is not None and bool(input_win32.is_password_element_at(x, y)):
            return True
        return bool(input_win32.is_focused_element_password())
    except Exception:
        return False


def _default_own_window(_hwnd: int) -> bool:
    return False


def _is_send_input_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "SendInputError":
        return True
    try:
        from ima.actions.input_win32 import SendInputError

        return isinstance(exc, SendInputError)
    except Exception:
        return False


def _parse_int_coord(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _parse_rect(raw: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    vals = [_parse_int_coord(v) for v in raw]
    if any(v is None for v in vals):
        return None
    left, top, width, height = vals  # type: ignore[misc]
    if width <= 0 or height <= 0:
        return None
    return (left, top, width, height)


def _parse_action_json(payload: str) -> dict[str, Any]:
    raw = (payload or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


class _AnySetEvent:
    """Minimal event union so waits abort on kill switch, turn cancel, or explicit abort."""

    def __init__(self, *events: Any) -> None:
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(bool(e.is_set()) for e in self._events)


def _win_field(win: Any, name: str, default: Any = "") -> Any:
    if isinstance(win, dict):
        return win.get(name, default)
    return getattr(win, name, default)


def _match_window_for_target(windows: Sequence[Any], target: str | int) -> Any | None:
    """Mirror desktop_tools.focus_window_by_target matching for pre-focus privacy checks."""
    if isinstance(target, bool):
        return None
    raw = str(target).strip() if not isinstance(target, int) else str(target)
    if not raw or (isinstance(target, int) and target <= 0):
        return None

    def _hwnd(w: Any) -> int:
        try:
            return int(_win_field(w, "hwnd", 0) or 0)
        except (TypeError, ValueError):
            return 0

    numeric: int | None = None
    if isinstance(target, int):
        numeric = target
    elif raw.lstrip("-").isdigit():
        numeric = int(raw)
    if numeric is not None:
        for w in windows:
            if _hwnd(w) == numeric:
                return w
    needle = raw.lower()
    for w in windows:
        proc = str(_win_field(w, "process_name", "") or "")
        if needle in {proc.lower(), Path(proc).stem.lower()}:
            return w
    for w in windows:
        if str(_win_field(w, "title", "") or "").lower() == needle:
            return w
    for w in windows:
        title = str(_win_field(w, "title", "") or "").lower()
        proc = str(_win_field(w, "process_name", "") or "").lower()
        if needle in title or needle in proc:
            return w
    return None


class _Win32Clipboard:
    """Best-effort Win32 text clipboard snapshot/restore."""

    @staticmethod
    def _open_with_retry(win32clipboard: Any, *, raise_on_fail: bool) -> bool:
        for attempt in range(5):
            try:
                win32clipboard.OpenClipboard()
                return True
            except Exception as exc:
                if attempt == 4:
                    if raise_on_fail:
                        raise ClipboardBusyError(f"Clipboard is busy: {exc}") from exc
                    return False
                time.sleep(0.02)
        return False

    def snapshot(self) -> str | None:
        if sys.platform != "win32":
            return None
        import win32clipboard
        import win32con

        if not self._open_with_retry(win32clipboard, raise_on_fail=False):
            return None
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            return None
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

    def set_text(self, text: str) -> None:
        if sys.platform != "win32":
            return
        import win32clipboard
        import win32con

        self._open_with_retry(win32clipboard, raise_on_fail=True)
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

    def restore(self, snap: Any) -> None:
        if sys.platform != "win32":
            return
        import win32clipboard
        import win32con

        if not self._open_with_retry(win32clipboard, raise_on_fail=False):
            return
        try:
            win32clipboard.EmptyClipboard()
            if snap is not None:
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, snap)
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("padding", ctypes.c_ubyte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


@functools.lru_cache(maxsize=1)
def _user32_exec() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.SendInput.restype = wintypes.UINT
    lib.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    return lib


@functools.lru_cache(maxsize=1)
def _shell32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("shell32")
    lib.IsUserAnAdmin.restype = wintypes.BOOL
    return lib


class _Win32Keyboard:
    """Synthesizes Ctrl+V via Win32 SendInput."""

    def send_ctrl_v(self) -> None:
        if sys.platform != "win32":
            return
        INPUT_KEYBOARD = 1
        VK_CONTROL = 0x11
        VK_V = 0x56
        KEYEVENTF_KEYUP = 0x0002
        events = (_INPUT * 4)(
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL))),
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_V))),
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_V, dwFlags=KEYEVENTF_KEYUP))),
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL, dwFlags=KEYEVENTF_KEYUP))),
        )
        sent = _user32_exec().SendInput(len(events), events, ctypes.sizeof(_INPUT))
        if sent != len(events):
            raise RuntimeError(
                f"SendInput sent {sent}/{len(events)} events (possible UIPI block)"
            )


def _default_is_elevated() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(_shell32().IsUserAnAdmin())
    except Exception:
        return False


def _default_verify_foreground(target: WindowInfo) -> WindowInfo | None:
    if sys.platform != "win32":
        return None
    import win32gui

    fg_hwnd = win32gui.GetForegroundWindow()
    if fg_hwnd != target.hwnd:
        # Try bringing target back ONLY if target HWND still exists and matches process
        info = window_info_from_hwnd(target.hwnd)
        if info is None:
            return None
        if ntpath.basename(info.process_name).lower() != ntpath.basename(target.process_name).lower():
            return info
        try:
            win32gui.SetForegroundWindow(target.hwnd)
        except Exception:
            pass
        for _ in range(10):
            fg_hwnd = win32gui.GetForegroundWindow()
            if fg_hwnd == target.hwnd:
                break
            time.sleep(0.015)
        return window_info_from_hwnd(fg_hwnd)
    return window_info_from_hwnd(fg_hwnd)


def _matches_target(actual: WindowInfo | None, target: WindowInfo) -> bool:
    if actual is None or actual.hwnd != target.hwnd:
        return False
    actual_proc = ntpath.basename((actual.process_name or "").replace("/", "\\")).lower()
    target_proc = ntpath.basename((target.process_name or "").replace("/", "\\")).lower()
    return actual_proc == target_proc


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _cap_bytes(data: bytes, cap: int) -> str:
    if len(data) <= cap:
        return data.decode("utf-8", errors="replace")
    label = f"{cap // 1024}KB" if cap % 1024 == 0 else f"{cap}B"
    marker = f"\n...[truncated at {label}]"
    head = data[: max(0, cap - len(marker.encode("utf-8")))]
    return head.decode("utf-8", errors="replace") + marker


def _read_bounded_stream(stream: Any, limit: int) -> bytes:
    """Read up to ``limit`` bytes from ``stream``, draining any remainder to prevent pipe deadlock."""
    if stream is None:
        return b""
    buf = bytearray()
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = limit - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
    except Exception:
        pass
    return bytes(buf)


def clear_app_index_cache() -> None:
    """Clear the cached Windows Start Menu ``.lnk`` shortcut index."""
    with _APP_INDEX_LOCK:
        _APP_INDEX_CACHE.clear()


def _normalize_app_stem(name: str) -> str:
    low = " ".join((name or "").strip().lower().split())
    return low[:-4] if low.endswith(".exe") else low


def _default_start_menu_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env_key in ("APPDATA", "PROGRAMDATA"):
        base = os.environ.get(env_key)
        if base:
            dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return dirs


def _default_install_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "APPDATA"):
        base = os.environ.get(env_key)
        if base:
            dirs.append(Path(base))
    return dirs


def _shortcut_tokens(text: str) -> list[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split((text or "").lower()) if tok]


def _build_start_menu_index(dirs: Sequence[Path | str]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for raw_dir in dirs:
        root = Path(raw_dir)
        try:
            if not root.is_dir():
                continue
            for dirpath, _dirnames, filenames in os.walk(root):
                for fname in filenames:
                    if not fname.lower().endswith(".lnk"):
                        continue
                    stem_low = fname[:-4].strip().lower()
                    if any(tok in _SKIP_SHORTCUT_TOKENS for tok in _shortcut_tokens(stem_low)):
                        continue
                    entries.append((stem_low, str(Path(dirpath) / fname)))
        except OSError:
            continue
    return entries


def _get_start_menu_index(dirs: Sequence[Path | str], *, use_cache: bool = True) -> list[tuple[str, str]]:
    if not dirs:
        return []
    key = tuple(os.path.normcase(os.path.normpath(str(d))) for d in dirs)
    now = time.monotonic()
    if use_cache:
        with _APP_INDEX_LOCK:
            cached = _APP_INDEX_CACHE.get(key)
            if cached is not None and (now - cached[0]) < _APP_INDEX_TTL_SECONDS:
                return cached[1]
    entries = _build_start_menu_index(dirs)
    if use_cache:
        with _APP_INDEX_LOCK:
            _APP_INDEX_CACHE[key] = (now, entries)
    return entries


def _lookup_app_paths(candidates: Sequence[str]) -> str | None:
    """Look up executable paths under HKCU/HKLM Windows ``App Paths`` registry keys."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None

    key_names: list[str] = []
    stems: set[str] = set()
    for cand in candidates:
        c = (cand or "").strip()
        if not c:
            continue
        low = c.lower()
        stems.add(_normalize_app_stem(low))
        for variant in (c, f"{c}.exe") if not low.endswith(".exe") else (c,):
            if variant not in key_names and "\\" not in variant and "/" not in variant:
                key_names.append(variant)

    def _read_default_path(subkey: Any) -> str | None:
        try:
            raw_val, _ = winreg.QueryValueEx(subkey, "")
        except OSError:
            return None
        if not isinstance(raw_val, str):
            return None
        expanded = os.path.expandvars(raw_val.strip().strip("\"'"))
        if not expanded:
            return None
        try:
            return expanded if Path(expanded).is_file() else None
        except OSError:
            return None

    hives = (
        getattr(winreg, "HKEY_CURRENT_USER", None),
        getattr(winreg, "HKEY_LOCAL_MACHINE", None),
    )
    for hive in hives:
        if hive is None:
            continue
        # Pass 1: direct subkey lookup.
        for key_name in key_names:
            try:
                with winreg.OpenKey(hive, f"{_APP_PATHS_SUBKEY}\\{key_name}") as sub:
                    found = _read_default_path(sub)
                    if found:
                        return found
            except OSError:
                continue
        # Pass 2: case-insensitive subkey/stem match under App Paths.
        try:
            with winreg.OpenKey(hive, _APP_PATHS_SUBKEY) as root_key:
                idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root_key, idx)
                    except OSError:
                        break
                    idx += 1
                    sub_low = sub_name.lower()
                    if sub_low in {k.lower() for k in key_names} or _normalize_app_stem(sub_low) in stems:
                        try:
                            with winreg.OpenKey(root_key, sub_name) as sub:
                                found = _read_default_path(sub)
                                if found:
                                    return found
                        except OSError:
                            continue
        except OSError:
            continue
    return None


def _lookup_start_menu_shortcut(
    queries: Sequence[str],
    *,
    start_menu_dirs: Sequence[Path | str] | None = None,
    use_cache: bool = True,
) -> str | None:
    dirs = _default_start_menu_dirs() if start_menu_dirs is None else list(start_menu_dirs)
    entries = _get_start_menu_index(dirs, use_cache=use_cache)
    if not entries:
        return None

    for raw_query in queries:
        q_low = _normalize_app_stem(raw_query)
        if not q_low:
            continue
        # 1. Exact stem match.
        exact = [path for stem, path in entries if stem == q_low]
        if exact:
            exact.sort(key=lambda p: (len(p), p.lower()))
            return exact[0]
        # 2. All query tokens match full shortcut tokens (prefer shortest clean name).
        q_tokens = _shortcut_tokens(q_low)
        if q_tokens:
            word_hits: list[tuple[int, int, str, str]] = []
            q_tok_set = set(q_tokens)
            for stem, path in entries:
                stem_tok_set = set(_shortcut_tokens(stem))
                if q_tok_set.issubset(stem_tok_set):
                    word_hits.append((len(stem), len(path), path.lower(), path))
            if word_hits:
                word_hits.sort()
                return word_hits[0][3]
        # 3. Substring match for >=3-char queries (prefer shortest clean name).
        if len(q_low) >= 3:
            sub_hits = [
                (len(stem), len(path), path.lower(), path)
                for stem, path in entries
                if q_low in stem
            ]
            if sub_hits:
                sub_hits.sort()
                return sub_hits[0][3]
    return None


def _lookup_common_install_dirs(
    candidates: Sequence[str],
    *,
    install_dirs: Sequence[Path | str] | None = None,
) -> str | None:
    dirs = _default_install_dirs() if install_dirs is None else list(install_dirs)
    if not dirs:
        return None
    seen_rel: set[str] = set()
    rel_paths: list[str] = []
    for cand in candidates:
        stem = _normalize_app_stem(cand)
        for rel in _COMMON_INSTALL_PATHS.get(stem, ()):
            rel_key = rel.lower()
            if rel_key not in seen_rel:
                seen_rel.add(rel_key)
                rel_paths.append(rel)
    for base in dirs:
        base_path = Path(base)
        for rel in rel_paths:
            full = base_path / Path(rel.replace("\\", os.sep))
            try:
                if full.is_file():
                    return str(full)
            except OSError:
                continue
    return None


def resolve_windows_app(
    name: str,
    *,
    app_paths_lookup: Callable[[Sequence[str]], str | None] | None = None,
    start_menu_dirs: Sequence[Path | str] | None = None,
    install_dirs: Sequence[Path | str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    use_cache: bool = True,
) -> str | None:
    """Resolve an app name or path using aliases, filesystem, App Paths, Start Menu, install dirs, and PATH."""
    clean = (name or "").strip().strip("\"'")
    if not clean:
        return None

    # 1. Alias mapping (keeps display name too so Start Menu shortcuts match naturally).
    stem = _normalize_app_stem(clean)
    mapped = _APP_ALIASES.get(stem)
    exec_candidates: list[str] = []
    if mapped:
        exec_candidates.append(mapped)
    if clean.lower() not in {c.lower() for c in exec_candidates}:
        exec_candidates.append(clean)

    # 2. Existing direct file path (avoid treating a cwd folder with the same bare name as an app).
    p = Path(clean)
    has_sep = "\\" in clean or "/" in clean or (len(clean) >= 2 and clean[1] == ":")
    try:
        if p.is_file() or (has_sep and p.exists()):
            return str(p)
    except OSError:
        pass

    # 3. Windows App Paths registry (HKCU then HKLM).
    lookup_reg = _lookup_app_paths if app_paths_lookup is None else app_paths_lookup
    reg_hit = lookup_reg(exec_candidates)
    if reg_hit:
        return reg_hit

    # 4. Cached Start Menu .lnk shortcut index (query display name before alias exe).
    shortcut_queries: list[str] = [clean]
    if mapped and _normalize_app_stem(mapped) != stem:
        shortcut_queries.append(mapped)
    lnk_hit = _lookup_start_menu_shortcut(
        shortcut_queries,
        start_menu_dirs=start_menu_dirs,
        use_cache=use_cache,
    )
    if lnk_hit:
        return lnk_hit

    # 5. Common Windows install directories.
    install_hit = _lookup_common_install_dirs(exec_candidates, install_dirs=install_dirs)
    if install_hit:
        return install_hit

    # 6. PATH lookup fallback.
    which = shutil.which if which_fn is None else which_fn
    for cand in exec_candidates:
        found = which(cand)
        if found:
            return found
    return None


def _default_open_app(target: str) -> bool:
    """Safely launch a known desktop app or file without shell interpolation."""
    clean = (target or "").strip().strip("\"'")
    if not clean:
        return False
    resolved = resolve_windows_app(clean)
    if not resolved:
        return False
    low_res = resolved.lower()
    res_path = Path(resolved)
    use_startfile = low_res.endswith(".lnk")
    if not use_startfile and not low_res.endswith((".exe", ".com", ".bat", ".cmd")):
        try:
            use_startfile = res_path.exists()
        except OSError:
            use_startfile = False
    if use_startfile:
        if sys.platform == "win32" and hasattr(os, "startfile"):
            try:
                os.startfile(resolved)  # type: ignore[attr-defined]
                return True
            except OSError:
                return False
        return False

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen([resolved], stdin=subprocess.DEVNULL, creationflags=creationflags)
        return True
    except OSError as exc:
        if (
            (isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 1920))
            and sys.platform == "win32"
            and hasattr(os, "startfile")
        ):
            try:
                os.startfile(resolved)  # type: ignore[attr-defined]
                return True
            except OSError:
                return False
        return False


class ActionExecutor:
    """Executes policy-approved proposals with TOCTOU guards and bounded resources."""

    def __init__(
        self,
        policy: ActionPolicy,
        audit: AuditLogger,
        *,
        verify_foreground_fn: Callable[[WindowInfo], WindowInfo | None] | None = None,
        clipboard: ClipboardBackend | None = None,
        keyboard: KeyboardBackend | None = None,
        pointer_backend: PointerBackend | None = None,
        uia_backend: UiaActionBackend | None = None,
        elevated_check_fn: Callable[[int], bool] | None = None,
        window_at_point_fn: Callable[[int, int], int | None] | None = None,
        password_check_fn: Callable[[int | None, int | None], bool] | None = None,
        own_window_fn: Callable[[int], bool] | None = None,
        cursor_callback: Callable[[int, int, bool, str], None] | None = None,
        abort_event: threading.Event | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        is_elevated_fn: Callable[[], bool] | None = None,
        open_url_fn: Callable[[str], bool] | None = None,
        open_app_fn: Callable[[str], bool] | None = None,
        shell_timeout_seconds: float = DEFAULT_SHELL_TIMEOUT_SECONDS,
        shell_output_cap_bytes: int = DEFAULT_SHELL_OUTPUT_CAP_BYTES,
        use_persistent_shell: bool = True,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._verify_fg = verify_foreground_fn or _default_verify_foreground
        self._clipboard = clipboard or _Win32Clipboard()
        self._keyboard = keyboard or _Win32Keyboard()
        self._pointer = pointer_backend or _DefaultPointerBackend()
        self._uia = uia_backend or _DefaultUiaActionBackend()
        self._elevated_check = elevated_check_fn or _default_is_uipi_blocked
        self._window_at_point = window_at_point_fn or _default_window_root_at_point
        self._password_check = password_check_fn or _default_password_check
        self._own_window = own_window_fn or _default_own_window
        self._cursor_callback = cursor_callback
        self._abort_event = abort_event
        self._sleep = sleep_fn or time.sleep
        self._is_elevated = is_elevated_fn or _default_is_elevated
        self._open_url = open_url_fn or webbrowser.open
        self._open_app = open_app_fn or _default_open_app
        self.shell_timeout_seconds = shell_timeout_seconds
        self.shell_output_cap_bytes = shell_output_cap_bytes
        self._use_persistent_shell = bool(use_persistent_shell)
        self._proc_lock = threading.Lock()
        self._clipboard_lock = threading.Lock()
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._shell_session: PersistentPowerShellSession | None = None
        self._killed_event = threading.Event()
        self._kill_gen = 0

    def kill_active(self) -> None:
        """Immediately terminate any active shell child process tree (called by F12 kill switch)."""
        self._killed_event.set()
        with self._proc_lock:
            self._kill_gen += 1
            proc = self._active_proc
            session = self._shell_session
        if proc is not None:
            _kill_process_tree(proc)
        if session is not None:
            try:
                session.kill_active()
            except Exception:
                pass

    def clear_kill(self) -> None:
        """Reset sticky kill state before starting a new turn."""
        self._killed_event.clear()

    def _audit_entry(
        self,
        proposal: ActionProposal,
        *,
        session_id: str,
        tier: PermissionTier,
        decision: str,
        result_status: str,
    ) -> None:
        self._audit.record(
            self._audit.make_record(
                session_id=session_id,
                tier=tier,
                action_type=proposal.action_type.value,
                decision=decision,
                payload=proposal.payload,
                target_app=proposal.target_window.process_name if proposal.target_window else None,
                target_hwnd=proposal.target_window.hwnd if proposal.target_window else None,
                result_status=result_status,
            )
        )

    def execute(
        self,
        proposal: ActionProposal,
        approved: bool,
        session_id: str = "default",
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        decision = self._policy.evaluate(proposal)
        if not decision.allowed:
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=decision.tier,
                decision="blocked_policy",
                result_status=decision.reason,
            )
            return ActionResult(ok=False, decision="blocked_policy", error=decision.reason)

        if decision.requires_approval and not approved:
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=decision.tier,
                decision="cancelled",
                result_status="user_cancelled",
            )
            return ActionResult(ok=False, decision="cancelled")

        action = proposal.action_type
        if action == ActionType.READ_FILE:
            return self._execute_read_file(proposal, decision.tier, session_id)
        if action == ActionType.LIST_DIRECTORY:
            return self._execute_list_directory(proposal, decision.tier, session_id)
        if action == ActionType.SEARCH_FILES:
            return self._execute_search_files(proposal, decision.tier, session_id)
        if action == ActionType.WRITE_FILE:
            return self._execute_write_file(proposal, decision.tier, session_id)
        if action == ActionType.OPEN_APP:
            return self._execute_open_app(proposal, decision.tier, session_id)
        if action == ActionType.PASTE_TO_ACTIVE_WINDOW:
            return self._execute_paste(proposal, decision.tier, session_id)
        if action == ActionType.COPY_TO_CLIPBOARD:
            try:
                with self._clipboard_lock:
                    self._clipboard.set_text(proposal.payload)
            except ClipboardBusyError as exc:
                self._audit_entry(
                    proposal, session_id=session_id, tier=decision.tier, decision="cancelled", result_status="clipboard_busy"
                )
                return ActionResult(ok=False, decision="cancelled", error=str(exc))
            self._audit_entry(
                proposal, session_id=session_id, tier=decision.tier, decision="approved", result_status="ok"
            )
            return ActionResult(ok=True, decision="approved", output="Copied to clipboard")
        if action == ActionType.OPEN_URL:
            try:
                opened = bool(self._open_url(proposal.payload))
                err_msg = None if opened else "Failed to open URL"
            except Exception as exc:
                opened = False
                err_msg = f"Failed to open URL: {exc}"
            status = "ok" if opened else "open_failed"
            self._audit_entry(
                proposal, session_id=session_id, tier=decision.tier, decision="approved", result_status=status
            )
            return ActionResult(
                ok=opened,
                decision="approved",
                output=proposal.payload if opened else "",
                error=err_msg,
            )
        if action == ActionType.RUN_SHELL_COMMAND:
            return self._execute_shell(proposal, decision.tier, session_id)
        if action == ActionType.LIST_WINDOWS:
            return self._execute_list_windows(proposal, decision.tier, session_id)
        if action == ActionType.FOCUS_WINDOW:
            return self._execute_focus_window(proposal, decision.tier, session_id)
        if action == ActionType.READ_CLIPBOARD:
            return self._execute_read_clipboard(proposal, decision.tier, session_id)
        if action == ActionType.WAIT:
            return self._execute_wait(proposal, decision.tier, session_id, abort_event=abort_event)
        if action == ActionType.PATCH_FILE:
            return self._execute_patch_file(proposal, decision.tier, session_id)
        if action == ActionType.GREP_FILES:
            return self._execute_grep_files(proposal, decision.tier, session_id)
        if action in _GUI_ACTIONS:
            return self._execute_gui(proposal, decision.tier, session_id, abort_event=abort_event)

        return ActionResult(ok=False, decision="blocked_policy", error=f"Unknown action: {action}")

    def _emit_cursor(self, x: int | None, y: int | None, clicking: bool, label: str) -> None:
        if self._cursor_callback is None or x is None or y is None:
            return
        try:
            self._cursor_callback(int(x), int(y), bool(clicking), label)
        except Exception:
            pass

    def _resolve_gui_window(self, proposal: ActionProposal) -> WindowInfo | None:
        target = proposal.target_window
        if target is not None:
            if self._verify_fg is not _default_verify_foreground:
                actual = self._verify_fg(target)
                return actual if actual is not None else target
            if sys.platform == "win32" and target.hwnd:
                info = window_info_from_hwnd(target.hwnd)
                if info is not None:
                    return info
            return target
        if sys.platform == "win32":
            try:
                import win32gui

                fg_hwnd = win32gui.GetForegroundWindow()
                if fg_hwnd:
                    return window_info_from_hwnd(fg_hwnd)
            except Exception:
                return None
        return None

    def _execute_gui(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        action = proposal.action_type
        data = _parse_action_json(proposal.payload)
        rect = _parse_rect(data.get("rect"))
        x = _parse_int_coord(data.get("x", data.get("x1")))
        y = _parse_int_coord(data.get("y", data.get("y1")))
        if (x is None or y is None) and rect is not None:
            x = rect[0] + rect[2] // 2
            y = rect[1] + rect[3] // 2
        x2 = _parse_int_coord(data.get("x2", data.get("end_x")))
        y2 = _parse_int_coord(data.get("y2", data.get("end_y")))
        dx = _parse_int_coord(data.get("dx")) or 0
        dy = _parse_int_coord(data.get("dy", data.get("amount"))) or 0
        raw_button = str(data.get("button") or ("right" if action == ActionType.RIGHT_CLICK else "left")).lower()
        button = raw_button if raw_button in ("left", "right", "middle") else "left"
        clicks_default = 2 if action == ActionType.DOUBLE_CLICK else 1
        clicks = max(1, _parse_int_coord(data.get("clicks")) or clicks_default)
        element_name = str(data.get("element_name") or "")
        if not element_name and not data and action == ActionType.UI_PRESS:
            element_name = (proposal.payload or "").strip()
        element_role = str(data.get("element_role") or "")
        element_id = str(data.get("element_id") or "")
        prefer_uia = bool(data.get("prefer_uia", False))
        if "text" in data:
            text_val = str(data.get("text") or "")
        elif data:
            text_val = str(data.get("value") or "")
        else:
            text_val = proposal.payload or ""
        keys_val = data.get("keys", data.get("key", "")) if data else (proposal.payload or "")
        label = element_name or str(data.get("label") or proposal.label or action.value)

        eff_abort = abort_event if abort_event is not None else self._abort_event
        if eff_abort is not None and eff_abort.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch or user takeover")
        pass_abort = eff_abort if eff_abort is not None else self._killed_event

        # 2. Target window PrivacyGuard check
        active_win = self._resolve_gui_window(proposal)
        if active_win is not None:
            blocked, privacy_reason = self._policy._privacy.check_window(active_win)
            if blocked:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status=privacy_reason or "privacy_blocked",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_privacy",
                    error=privacy_reason or "Target window is privacy-blocked",
                )
        hwnd = active_win.hwnd if active_win is not None else (
            proposal.target_window.hwnd if proposal.target_window is not None else None
        )

        # 3. UIPI / elevated target check
        if hwnd and self._elevated_check(hwnd):
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision="blocked_policy",
                result_status="blocked_uipi",
            )
            return ActionResult(
                ok=False,
                decision="blocked_uipi",
                error=f"Target window hwnd={hwnd} is elevated / UIPI-blocked",
            )

        # 4. Self-hit check on target point(s) (+ UIPI check on resolved hit window)
        points_to_check: list[tuple[int, int]] = []
        if x is not None and y is not None:
            points_to_check.append((x, y))
        if action == ActionType.DRAG and x2 is not None and y2 is not None:
            points_to_check.append((x2, y2))
        for px, py in points_to_check:
            hit_hwnd = self._window_at_point(px, py)
            if not hit_hwnd:
                continue
            if self._own_window(hit_hwnd):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=tier,
                    decision="cancelled",
                    result_status="blocked_self_hit",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_self_hit",
                    error="Action refused: target point hits IMA's own window",
                )
            if hit_hwnd != hwnd and self._elevated_check(hit_hwnd):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status="blocked_uipi",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_uipi",
                    error=f"Target window hwnd={hit_hwnd} at ({px}, {py}) is elevated / UIPI-blocked",
                )

        # 5. Password field guard for text entry / UIA set value
        if action in (ActionType.TYPE_TEXT, ActionType.UI_SET_VALUE):
            is_pw = self._password_check(x, y)
            if is_pw:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status="blocked_password",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_password",
                    error="Refused to enter text into a password field",
                )

        cursor_emitted = False

        # 6. UIA-first execution for UI_PRESS / UI_SET_VALUE (and CLICK when prefer_uia=True)
        try_uia = action in (ActionType.UI_PRESS, ActionType.UI_SET_VALUE) or (
            action == ActionType.CLICK and prefer_uia and rect is not None and bool(element_name)
        )
        if try_uia:
            self._emit_cursor(x, y, True, label)
            cursor_emitted = x is not None and y is not None
            try:
                if action == ActionType.UI_SET_VALUE:
                    uia_status = self._uia.set_value(
                        hwnd,
                        text_val,
                        element_name=element_name,
                        element_role=element_role,
                        rect=rect,
                    )
                else:
                    uia_status = self._uia.press(
                        hwnd,
                        element_name=element_name,
                        element_role=element_role,
                        rect=rect,
                    )
            except Exception as exc:
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="approved", result_status="input_failed"
                )
                return ActionResult(ok=False, decision="input_failed", error=f"UIA action failed: {exc}")

            status_norm = str(uia_status or "").strip().lower()
            if status_norm in ("ok", "uia_invoked"):
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="approved", result_status="uia_invoked"
                )
                return ActionResult(ok=True, decision="approved", output=f"UIA {action.value}: {label}")
            if status_norm == "blocked_password":
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status="blocked_password",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_password",
                    error="UIA refused to interact with a password field",
                )
            if status_norm == "stale":
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="stale"
                )
                return ActionResult(
                    ok=False,
                    decision="stale",
                    error=f"Target UI element {label!r} is stale or no longer present",
                )
            if status_norm != "unsupported_pattern" or action == ActionType.UI_SET_VALUE or x is None or y is None:
                res_status = status_norm or "input_failed"
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="cancelled", result_status=res_status
                )
                return ActionResult(
                    ok=False,
                    decision=res_status,
                    error=f"UIA action {action.value} returned {res_status!r}",
                )
            # Fall through gracefully to Drive SendInput click for unsupported_pattern on UI_PRESS / CLICK

        if pass_abort.is_set() or self._killed_event.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch or user takeover")

        # 7. Drive SendInput execution
        try:
            if action == ActionType.MOVE_MOUSE:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "move_mouse requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, False, label)
                self._pointer.move_to(x, y)
                output = f"Moved mouse to ({x}, {y})"
            elif action in (ActionType.CLICK, ActionType.UI_PRESS):
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, f"{action.value} requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                click_count = 1 if action == ActionType.UI_PRESS else clicks
                self._pointer.click(x, y, button=button, clicks=click_count)
                output = self._click_echo(
                    x,
                    y,
                    button=button,
                    clicks=click_count,
                    element_id=element_id,
                    expected_name=element_name,
                    hwnd=hwnd,
                )
            elif action == ActionType.DOUBLE_CLICK:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "double_click requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.click(x, y, button=button, clicks=2)
                output = f"Double-clicked ({x}, {y}) [{button}]"
            elif action == ActionType.RIGHT_CLICK:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "right_click requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.click(x, y, button="right", clicks=1)
                output = f"Right-clicked ({x}, {y})"
            elif action == ActionType.DRAG:
                if x is None or y is None or x2 is None or y2 is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "drag requires x, y, x2, and y2")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.drag(x, y, x2, y2, button=button, abort_event=pass_abort)
                if pass_abort.is_set() or self._killed_event.is_set():
                    self._audit_entry(
                        proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                    )
                    return ActionResult(ok=False, decision="killed", error="Drag aborted by kill switch or user takeover")
                self._emit_cursor(x2, y2, False, label)
                output = f"Dragged ({x}, {y}) -> ({x2}, {y2})"
            elif action == ActionType.SCROLL:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "scroll requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, False, label)
                self._pointer.scroll(x, y, dx=dx, dy=dy)
                output = f"Scrolled at ({x}, {y}) dx={dx} dy={dy}"
            elif action == ActionType.TYPE_TEXT:
                if not text_val:
                    return self._gui_invalid_payload(proposal, tier, session_id, "type_text requires non-empty text")
                if not cursor_emitted and x is not None and y is not None:
                    self._emit_cursor(x, y, False, label)
                self._pointer.type_text(text_val, abort_event=pass_abort)
                if pass_abort.is_set() or self._killed_event.is_set():
                    self._audit_entry(
                        proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                    )
                    return ActionResult(
                        ok=False, decision="killed", error="Typing aborted by kill switch or user takeover"
                    )
                output = f"Typed {len(text_val)} characters"
            elif action == ActionType.PRESS_KEY:
                if not keys_val:
                    return self._gui_invalid_payload(proposal, tier, session_id, "press_key requires keys")
                self._pointer.press_key(keys_val)
                output = f"Pressed key {keys_val!r}"
            else:
                return ActionResult(ok=False, decision="blocked_policy", error=f"Unsupported GUI action: {action}")
        except Exception as exc:
            if _is_send_input_error(exc) and bool(getattr(exc, "likely_uipi", False)):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status="blocked_uipi",
                )
                return ActionResult(ok=False, decision="blocked_uipi", error=str(exc))
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="input_failed"
            )
            return ActionResult(ok=False, decision="input_failed", error=str(exc))

        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=output)

    def _click_echo(
        self,
        x: int,
        y: int,
        *,
        button: str,
        clicks: int,
        element_id: str,
        expected_name: str,
        hwnd: int | None,
    ) -> str:
        actual_role = ""
        actual_name = ""
        probe = None
        try:
            from ima.vision import ui_elements

            probe_fn = getattr(ui_elements, "probe_element_at_point", None)
            if probe_fn is not None:
                box: list[Any] = [None]

                def _probe() -> None:
                    try:
                        box[0] = probe_fn(int(x), int(y), int(hwnd or 0))
                    except Exception:
                        pass

                t = threading.Thread(target=_probe, daemon=True)
                t.start()
                t.join(0.15)  # best-effort: never stall click feedback on slow UIA
                probe = box[0] if not t.is_alive() else None
        except Exception:
            probe = None
        if isinstance(probe, (tuple, list)) and len(probe) >= 3:
            role, name, is_pw = probe[0], probe[1], bool(probe[2])
            if is_pw:
                actual_role = "Password"
                actual_name = ""
            else:
                actual_role = str(role or "")
                actual_name = str(name or "")
        return format_click_echo(
            int(x),
            int(y),
            button=button,
            clicks=clicks,
            element_id=element_id,
            expected_name=expected_name,
            actual_role=actual_role,
            actual_name=actual_name,
        )

    def _gui_invalid_payload(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str, reason: str
    ) -> ActionResult:
        self._audit_entry(
            proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
        )
        return ActionResult(ok=False, decision="invalid_payload", error=reason)

    def _verify_safe_actual_window(
        self, proposal: ActionProposal, actual: WindowInfo | None, tier: PermissionTier, session_id: str
    ) -> ActionResult | None:
        target = proposal.target_window
        assert target is not None
        if not _matches_target(actual, target):
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=tier,
                decision="cancelled",
                result_status="hwnd_mismatch",
            )
            return ActionResult(
                ok=False,
                decision="hwnd_mismatch",
                error=f"Target window changed or closed (expected hwnd={target.hwnd}, {target.process_name})",
            )
        assert actual is not None
        blocked, privacy_reason = self._policy._privacy.check_window(actual)
        if blocked:
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision="blocked_privacy",
                result_status=privacy_reason or "privacy_blocked",
            )
            return ActionResult(
                ok=False,
                decision="blocked_privacy",
                error=privacy_reason or "Target window switched to privacy-blocked view",
            )
        if _is_terminal_window(actual):
            tier3_reason = self._policy._check_shell_tier3(proposal.payload, proposal.working_dir)
            if tier3_reason:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status=tier3_reason,
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_policy",
                    error=f"Terminal paste blocked: {tier3_reason}",
                )
        return None

    def _execute_paste(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = proposal.target_window
        assert target is not None
        actual = self._verify_fg(target)
        err = self._verify_safe_actual_window(proposal, actual, tier, session_id)
        if err is not None:
            return err

        clipboard_error: str | None = None
        window_err: ActionResult | None = None
        with self._clipboard_lock:
            prior_clip = self._clipboard.snapshot()
            try:
                self._clipboard.set_text(proposal.payload)
                # Re-verify foreground window immediately before synthesizing Ctrl+V
                actual_before_key = self._verify_fg(target)
                window_err = self._verify_safe_actual_window(proposal, actual_before_key, tier, session_id)
                if window_err is None:
                    self._keyboard.send_ctrl_v()
                    self._sleep(_CLIPBOARD_RESTORE_DELAY_SECONDS)
            except ClipboardBusyError as exc:
                clipboard_error = str(exc)
            finally:
                self._clipboard.restore(prior_clip)

        if window_err is not None:
            return window_err
        if clipboard_error is not None:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="clipboard_busy"
            )
            return ActionResult(ok=False, decision="cancelled", error=clipboard_error)

        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=f"Pasted to {target.process_name}")

    def _execute_shell(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        if self._is_elevated():
            reason = "Shell execution refused while process is running elevated/Admin"
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision="blocked_policy",
                result_status=reason,
            )
            return ActionResult(ok=False, decision="blocked_policy", error=reason)

        with self._proc_lock:
            kill_gen = self._kill_gen
        if self._killed_event.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="killed"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch")
        if proposal.working_dir and not Path(proposal.working_dir).is_dir():
            err = redact_secrets(
                f"Failed to start shell command: working directory does not exist: {proposal.working_dir}"
            )
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="spawn_failed"
            )
            return ActionResult(ok=False, decision="approved", error=err)
        # Tests monkeypatch subprocess.Popen to observe the cold spawn path.
        if self._use_persistent_shell and subprocess.Popen is _ORIGINAL_POPEN:
            return self._execute_shell_persistent(proposal, tier, session_id)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", proposal.payload]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=proposal.working_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                creationflags=creationflags,
            )
        except OSError as exc:
            err = redact_secrets(f"Failed to start shell command: {exc}")
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="spawn_failed"
            )
            return ActionResult(ok=False, decision="approved", error=err)

        out_box: list[bytes] = [b""]
        reader = threading.Thread(
            target=lambda: out_box.__setitem__(0, _read_bounded_stream(proc.stdout, self.shell_output_cap_bytes + 1)),
            daemon=True,
        )
        reader.start()

        with self._proc_lock:
            self._active_proc = proc
            killed_pending = self._killed_event.is_set() or self._kill_gen != kill_gen
        if killed_pending:
            _kill_process_tree(proc)

        try:
            try:
                proc.wait(timeout=self.shell_timeout_seconds)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                reader.join(timeout=1.0)
                capped = redact_secrets(_cap_bytes(out_box[0], self.shell_output_cap_bytes))
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="approved", result_status="timeout"
                )
                return ActionResult(
                    ok=False,
                    decision="timeout",
                    output=capped,
                    error=f"Command timed out after {self.shell_timeout_seconds}s",
                )
            reader.join(timeout=2.0)
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None

        raw_out = out_box[0]

        capped = redact_secrets(_cap_bytes(raw_out or b"", self.shell_output_cap_bytes))
        if self._killed_event.is_set() or self._kill_gen != kill_gen:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="killed"
            )
            return ActionResult(ok=False, decision="killed", output=capped, error="Aborted by kill switch")

        ok = proc.returncode == 0
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="approved",
            result_status="ok" if ok else f"exit_{proc.returncode}",
        )
        return ActionResult(
            ok=ok,
            decision="approved",
            output=capped,
            error=None if ok else redact_secrets(f"Command exited with status {proc.returncode}"),
        )

    def _get_shell_session(self) -> PersistentPowerShellSession:
        session = self._shell_session
        if session is None:
            with self._proc_lock:
                if self._shell_session is None:
                    self._shell_session = PersistentPowerShellSession(
                        output_cap_bytes=self.shell_output_cap_bytes
                    )
                session = self._shell_session
        return session

    def _execute_shell_persistent(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        with self._proc_lock:
            kill_gen = self._kill_gen
        if self._killed_event.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="killed"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch")
        session = self._get_shell_session()
        try:
            rc, out_text, err_text, timed_out = session.run(
                proposal.payload,
                working_dir=proposal.working_dir,
                timeout_s=self.shell_timeout_seconds,
            )
        except Exception as exc:
            err = redact_secrets(f"Failed to start shell command: {exc}")
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="spawn_failed"
            )
            return ActionResult(ok=False, decision="approved", error=err)

        combined = out_text or ""
        if err_text:
            combined = f"{combined}\n{err_text}" if combined else err_text
        combined = redact_secrets(combined)
        capped = _cap_bytes(combined.encode("utf-8"), self.shell_output_cap_bytes)

        if timed_out:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="timeout"
            )
            return ActionResult(
                ok=False,
                decision="timeout",
                output=capped,
                error=f"Command timed out after {self.shell_timeout_seconds}s",
            )
        if self._killed_event.is_set() or self._kill_gen != kill_gen:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="killed"
            )
            return ActionResult(
                ok=False, decision="killed", output=capped, error="Aborted by kill switch"
            )

        ok = rc == 0
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="approved",
            result_status="ok" if ok else f"exit_{rc}",
        )
        return ActionResult(
            ok=ok,
            decision="approved",
            output=capped,
            error=None if ok else redact_secrets(f"Command exited with status {rc}"),
        )

    def _execute_list_windows(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        raw_max = data.get("max_windows")
        if raw_max is None:
            raw_max = (proposal.payload or "").strip()
        max_windows = 32
        if raw_max not in (None, ""):
            try:
                max_windows = int(raw_max)
            except (TypeError, ValueError):
                max_windows = 32
        try:
            output = redact_secrets(list_windows_text(max_windows=max_windows))
        except Exception as exc:
            err = redact_secrets(f"Failed to list windows: {exc}")
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="list_failed"
            )
            return ActionResult(ok=False, decision="auto_read", error=err)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="ok")
        return ActionResult(ok=True, decision="auto_read", output=output)

    def _execute_focus_window(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        target: Any = ""
        if data:
            for key in ("target", "hwnd", "process_name", "title", "window"):
                val = data.get(key)
                if val not in (None, ""):
                    target = val
                    break
        else:
            target = (proposal.payload or "").strip()

        pre = self._focus_precheck(target)
        if pre is not None:
            decision, reason = pre
            audit_decision = "blocked_policy" if decision == "blocked_uipi" else decision
            audit_status = "blocked_uipi" if decision == "blocked_uipi" else (reason or decision)
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision=audit_decision,
                result_status=audit_status,
            )
            return ActionResult(ok=False, decision=decision, error=redact_secrets(reason or decision))

        try:
            ok, output, error = focus_window_by_target(target)
        except Exception as exc:
            ok, output, error = False, "", f"Failed to focus window: {exc}"
        if error:
            error = redact_secrets(error)
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="approved",
            result_status="ok" if ok else "focus_failed",
        )
        return ActionResult(
            ok=bool(ok), decision="approved", output=redact_secrets(output or ""), error=error
        )

    def _focus_precheck(self, target: Any) -> tuple[str, str] | None:
        if isinstance(target, bool):
            return None
        if isinstance(target, int):
            pass
        elif not str(target).strip():
            return None
        try:
            from ima.vision.capture import list_windows_zorder

            windows = list(list_windows_zorder(max_windows=64) or [])
        except Exception:
            return None
        match = _match_window_for_target(windows, target)
        if match is None:
            return None
        blocked, reason = self._policy._privacy.check_window(match)
        if blocked:
            return "blocked_privacy", reason or "Target window is privacy-blocked"
        proc = str(_win_field(match, "process_name", "") or "")
        if _is_admin_console_exe(proc):
            return "blocked_policy", f"Tier-3 hard block (admin console {proc!r})"
        hwnd = _win_field(match, "hwnd", 0)
        try:
            hwnd_int = int(hwnd or 0)
        except (TypeError, ValueError):
            hwnd_int = 0
        if hwnd_int and self._elevated_check(hwnd_int):
            return "blocked_uipi", f"Target window hwnd={hwnd_int} is elevated / UIPI-blocked"
        return None

    def _execute_read_clipboard(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        with self._clipboard_lock:
            ok, output, error = read_clipboard_text(self._clipboard.snapshot)
        if error:
            error = redact_secrets(error)
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="auto_read",
            result_status="ok" if ok else "clipboard_error",
        )
        return ActionResult(
            ok=ok, decision="auto_read", output=redact_secrets(output or ""), error=error
        )

    def _execute_wait(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        raw = data.get("seconds", data.get("duration")) if data else (proposal.payload or "").strip()
        cancel = _AnySetEvent(abort_event, self._abort_event, self._killed_event)
        ok, output, error = wait_seconds(raw, cancel_event=cancel, sleep_fn=self._sleep)
        if not ok:
            if cancel.is_set():
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                )
                return ActionResult(
                    ok=False, decision="killed", error="Wait aborted by kill switch or user takeover"
                )
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(ok=False, decision="invalid_payload", error=error)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=output)

    def _execute_patch_file(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        raw_path = proposal.working_dir or data.get("path") or ""
        if not str(raw_path).strip():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(ok=False, decision="invalid_payload", error="patch_file requires path")
        old_text = data.get("old_text")
        new_text = data.get("new_text", "")
        raw_replace_all = data.get("replace_all", False)
        replace_all = raw_replace_all is True or (
            isinstance(raw_replace_all, str)
            and raw_replace_all.strip().lower() in ("true", "1", "yes")
        )
        ok, output, error = patch_file_exact(
            Path(str(raw_path)),
            "" if old_text is None else str(old_text),
            "" if new_text is None else str(new_text),
            allowed_roots=list(self._policy._settings.allowed_project_roots),
            replace_all=replace_all,
        )
        if error:
            error = redact_secrets(error)
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="approved",
            result_status="ok" if ok else "patch_failed",
        )
        return ActionResult(
            ok=ok, decision="approved", output=redact_secrets(output or ""), error=error
        )

    def _execute_grep_files(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        if data:
            root_raw = proposal.working_dir or data.get("root_dir") or data.get("path") or ""
            pattern = data.get("pattern")
            if pattern is None:
                pattern = (proposal.payload or "").strip()
        else:
            root_raw = proposal.working_dir or ""
            pattern = (proposal.payload or "").strip()
        if not str(root_raw).strip() or not str(pattern or "").strip():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(ok=False, decision="invalid_payload", error="grep_files requires root_dir and pattern")

        kwargs: dict[str, Any] = {}
        if data:
            glob_pat = data.get("glob_pattern", data.get("glob"))
            if glob_pat:
                kwargs["glob_pattern"] = str(glob_pat)
            for key in ("max_matches", "max_bytes_per_file"):
                if data.get(key) is not None:
                    try:
                        kwargs[key] = int(data[key])
                    except (TypeError, ValueError):
                        pass
            if "case_sensitive" in data:
                kwargs["case_sensitive"] = bool(data.get("case_sensitive"))
            if "literal" in data:
                kwargs["literal"] = bool(data.get("literal"))
        settings = self._policy._settings
        allowed_roots = [
            *getattr(settings, "allowed_project_roots", []),
            *getattr(settings, "allowed_read_roots", []),
        ]
        ok, output, error = grep_files_bounded(
            Path(str(root_raw)),
            str(pattern),
            allowed_roots=allowed_roots,
            **kwargs,
        )
        if error:
            error = redact_secrets(error)
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision="auto_read",
            result_status="ok" if ok else "grep_failed",
        )
        return ActionResult(
            ok=ok, decision="auto_read", output=redact_secrets(output or ""), error=error
        )

    def _execute_read_file(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = Path(proposal.payload.strip().strip("\"'")).resolve(strict=False)
        if not target.is_file():
            err = f"File not found: {target}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="not_found")
            return ActionResult(ok=False, decision="auto_read", error=err)
        try:
            with target.open("rb") as f:
                sample = f.read(4096)
            if b"\x00" in sample:
                err = f"Binary file cannot be displayed as text: {target.name}"
                self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="binary_skipped")
                return ActionResult(ok=False, decision="auto_read", error=err)
            raw_text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            err = f"Failed to read {target}: {exc}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="read_error")
            return ActionResult(ok=False, decision="auto_read", error=err)

        line_range = (proposal.working_dir or "").strip()
        if line_range and ":" in line_range:
            left, _, right = line_range.partition(":")
            try:
                lines = raw_text.splitlines()
                start = max(1, int(left)) if left.strip() else 1
                end = min(len(lines), int(right)) if right.strip() else len(lines)
                sliced = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
                out_text = "\n".join(sliced)
            except ValueError:
                out_text = raw_text
        else:
            out_text = raw_text

        capped = _cap_bytes(out_text.encode("utf-8"), DEFAULT_FILE_READ_CAP_BYTES)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="ok")
        return ActionResult(ok=True, decision="auto_read", output=capped)

    def _execute_list_directory(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = Path(proposal.payload.strip().strip("\"'")).resolve(strict=False)
        if not target.is_dir():
            err = f"Directory not found: {target}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="not_found")
            return ActionResult(ok=False, decision="auto_read", error=err)
        try:
            items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            err = f"Failed to list {target}: {exc}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="list_error")
            return ActionResult(ok=False, decision="auto_read", error=err)

        lines: list[str] = []
        for entry in items:
            low = entry.name.lower()
            if low == ".ssh" or low == ".env" or low.startswith(".env.") or _is_sensitive_file_path(entry):
                continue
            if entry.is_dir():
                lines.append(f"{entry.name}/")
            else:
                try:
                    sz = entry.stat().st_size
                    lines.append(f"{entry.name} ({sz} B)")
                except OSError:
                    lines.append(entry.name)
            if len(lines) >= _MAX_DIR_ENTRIES:
                lines.append(f"...(showing first {_MAX_DIR_ENTRIES} entries)")
                break

        out = "\n".join(lines) if lines else "(empty directory)"
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="ok")
        return ActionResult(ok=True, decision="auto_read", output=out)

    def _execute_search_files(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        root = Path((proposal.working_dir or "").strip().strip("\"'")).resolve(strict=False)
        if not root.is_dir():
            err = f"Search root not found: {root}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="not_found")
            return ActionResult(ok=False, decision="auto_read", error=err)

        pattern = (proposal.payload or "*").strip()
        pat_low = pattern.lower()
        is_glob = any(ch in pattern for ch in "*?[]")
        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SKIP_SEARCH_DIRS and not _is_sensitive_file_path(Path(dirpath) / d)
            )
            for fname in sorted(filenames):
                cand = Path(dirpath) / fname
                if _is_sensitive_file_path(cand):
                    continue
                rel = os.path.relpath(cand, root)
                if is_glob:
                    matched = fnmatch.fnmatch(fname.lower(), pat_low) or fnmatch.fnmatch(rel.lower(), pat_low)
                else:
                    matched = pat_low in rel.lower()
                if matched:
                    hits.append(str(cand))
                    if len(hits) >= _MAX_SEARCH_HITS:
                        break
            if len(hits) >= _MAX_SEARCH_HITS:
                break

        out = "\n".join(hits) if hits else f"No files matching {pattern!r} under {root}"
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="ok")
        return ActionResult(ok=True, decision="auto_read", output=out)

    def _execute_write_file(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = Path((proposal.working_dir or "").strip().strip("\"'")).resolve(strict=False)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = (proposal.payload or "").encode("utf-8")
            tmp = target.with_name(f".{target.name}.ima.tmp.{os.getpid()}")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        except OSError as exc:
            err = f"Failed to write {target}: {exc}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="write_error")
            return ActionResult(ok=False, decision="approved", error=err)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=f"Wrote {len(data)} bytes to {target}")

    def _execute_open_app(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = (proposal.payload or "").strip()
        try:
            opened = bool(self._open_app(target))
            err_msg = None if opened else f"Could not find or launch {target!r}"
        except Exception as exc:
            opened = False
            err_msg = f"Failed to launch {target!r}: {exc}"
        status = "ok" if opened else "open_failed"
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status=status)
        return ActionResult(
            ok=opened,
            decision="approved",
            output=f"Opened {target}" if opened else "",
            error=err_msg,
        )
