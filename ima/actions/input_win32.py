"""Pure-ctypes Win32 actuation driver and pre-flight safety helpers.

Zero third-party dependencies. All synthetic mouse and keyboard events are tagged
with ``IMA_EVENT_TAG`` in ``dwExtraInfo`` so ``takeover.py`` can distinguish IMA
input from physical user input.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from ctypes import wintypes

logger = logging.getLogger(__name__)

# ASCII "IMA1" stamped into dwExtraInfo on every synthetic event.
IMA_EVENT_TAG = 0x494D4131

# SendInput types
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

# Mouse event flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

# Keyboard event flags
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

WHEEL_DELTA = 120

# System metrics for virtual desktop bounds
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Window / process / token constants
GA_ROOT = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenElevation = 20
TokenIntegrityLevel = 25
ERROR_ACCESS_DENIED = 5

# Common virtual-key codes
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

_MODIFIER_VKS = frozenset({
    VK_SHIFT,
    VK_CONTROL,
    VK_MENU,
    VK_LWIN,
    VK_RWIN,
    VK_LSHIFT,
    VK_RSHIFT,
    VK_LCONTROL,
    VK_RCONTROL,
    VK_LMENU,
    VK_RMENU,
})

_MOUSE_BUTTON_FLAGS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

_NAMED_KEYS: dict[str, tuple[int, bool]] = {
    # Modifiers
    "ctrl": (VK_CONTROL, False),
    "control": (VK_CONTROL, False),
    "lctrl": (VK_LCONTROL, False),
    "rctrl": (VK_RCONTROL, True),
    "alt": (VK_MENU, False),
    "menu": (VK_MENU, False),
    "lalt": (VK_LMENU, False),
    "ralt": (VK_RMENU, True),
    "shift": (VK_SHIFT, False),
    "lshift": (VK_LSHIFT, False),
    "rshift": (VK_RSHIFT, False),
    "win": (VK_LWIN, True),
    "super": (VK_LWIN, True),
    "lwin": (VK_LWIN, True),
    "rwin": (VK_RWIN, True),
    # Editing / control
    "enter": (VK_RETURN, False),
    "return": (VK_RETURN, False),
    "tab": (VK_TAB, False),
    "esc": (VK_ESCAPE, False),
    "escape": (VK_ESCAPE, False),
    "space": (VK_SPACE, False),
    "spacebar": (VK_SPACE, False),
    "backspace": (VK_BACK, False),
    "bs": (VK_BACK, False),
    "delete": (0x2E, True),
    "del": (0x2E, True),
    "insert": (0x2D, True),
    "ins": (0x2D, True),
    "capslock": (0x14, False),
    "caps": (0x14, False),
    "printscreen": (0x2C, True),
    "prtsc": (0x2C, True),
    "apps": (0x5D, True),
    "contextmenu": (0x5D, True),
    # Navigation
    "up": (0x26, True),
    "down": (0x28, True),
    "left": (0x25, True),
    "right": (0x27, True),
    "home": (0x24, True),
    "end": (0x23, True),
    "pgup": (0x21, True),
    "pageup": (0x21, True),
    "page_up": (0x21, True),
    "pgdn": (0x22, True),
    "pagedown": (0x22, True),
    "page_down": (0x22, True),
    # Function keys F1-F12
    **{f"f{i}": (0x6F + i, False) for i in range(1, 13)},
    # Letters A-Z
    **{chr(c): (c - 32, False) for c in range(ord("a"), ord("z") + 1)},
    # Digits 0-9
    **{str(d): (ord(str(d)), False) for d in range(10)},
    # Basic punctuation (US OEM VKs)
    ";": (0xBA, False),
    "semicolon": (0xBA, False),
    "=": (0xBB, False),
    "+": (0xBB, False),
    "equal": (0xBB, False),
    "equals": (0xBB, False),
    "plus": (0xBB, False),
    ",": (0xBC, False),
    "comma": (0xBC, False),
    "-": (0xBD, False),
    "minus": (0xBD, False),
    "dash": (0xBD, False),
    ".": (0xBE, False),
    "period": (0xBE, False),
    "dot": (0xBE, False),
    "/": (0xBF, False),
    "slash": (0xBF, False),
    "`": (0xC0, False),
    "grave": (0xC0, False),
    "backtick": (0xC0, False),
    "tilde": (0xC0, False),
    "[": (0xDB, False),
    "lbracket": (0xDB, False),
    "\\": (0xDC, False),
    "backslash": (0xDC, False),
    "]": (0xDD, False),
    "rbracket": (0xDD, False),
    "'": (0xDE, False),
    "quote": (0xDE, False),
    "apostrophe": (0xDE, False),
}

# COM / UIAutomation constants
_COINIT_APARTMENTTHREADED = 0x2
_S_OK = 0
_S_FALSE = 1
_CLSCTX_INPROC_SERVER = 0x1
_UIA_ELEMENT_FROM_POINT_VT = 7
_UIA_GET_FOCUSED_ELEMENT_VT = 8
_UIA_ELEMENT_CURRENT_IS_PASSWORD_VT = 35
_IUNKNOWN_RELEASE_VT = 2


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
        ("padding", ctypes.c_ubyte * 32),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class _TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", _SID_AND_ATTRIBUTES)]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, value: str) -> _GUID:
        cleaned = value.strip().strip("{}")
        parts = cleaned.split("-")
        if len(parts) != 5:
            raise ValueError(f"Invalid GUID: {value!r}")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        tail = bytes.fromhex(parts[3] + parts[4])
        return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*tail))


_CLSID_CUIAUTOMATION = _GUID.from_string("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
_IID_IUIAUTOMATION = _GUID.from_string("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")


class SendInputError(RuntimeError):
    """Raised when ``SendInput`` writes fewer events than requested."""

    def __init__(
        self,
        sent: int,
        expected: int,
        last_error: int = 0,
        *,
        likely_uipi: bool | None = None,
        message: str | None = None,
    ) -> None:
        self.sent = int(sent)
        self.expected = int(expected)
        self.last_error = int(last_error)
        self.likely_uipi = (self.sent == 0) if likely_uipi is None else bool(likely_uipi)
        if message is None:
            note = " (likely UIPI / integrity block)" if self.likely_uipi else ""
            message = (
                f"SendInput short write: sent {self.sent}/{self.expected} "
                f"(last_error={self.last_error}){note}"
            )
        super().__init__(message)


from ima.rust_bridge import rust_module

def normalize_virtual_desktop(x: int, y: int, vx: int, vy: int, vw: int, vh: int) -> tuple[int, int]:
    """Map physical virtual-screen coordinates (including negative origins) to 0..65535."""
    rs = rust_module()
    if rs is not None:
        return rs.normalize_virtual_desktop(int(x), int(y), int(vx), int(vy), int(vw), int(vh))
    nx = round((x - vx) * 65535 / max(1, vw - 1))
    ny = round((y - vy) * 65535 / max(1, vh - 1))
    return (max(0, min(65535, int(nx))), max(0, min(65535, int(ny))))


def _split_hotkey_string(spec: str) -> list[str]:
    raw = spec.strip()
    if not raw:
        raise ValueError("Hotkey specification must not be empty")
    tokens: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "+":
            tokens.append("+")
            i += 1
            while i < n and raw[i].isspace():
                i += 1
            if i < n and raw[i] == "+":
                i += 1
                while i < n and raw[i].isspace():
                    i += 1
                if i == n:
                    raise ValueError(f"Trailing '+' in hotkey spec: {spec!r}")
            continue
        j = raw.find("+", i)
        if j == -1:
            part = raw[i:].strip()
            if part:
                tokens.append(part)
            break
        part = raw[i:j].strip()
        if not part:
            raise ValueError(f"Invalid hotkey spec: {spec!r}")
        tokens.append(part)
        i = j + 1
        while i < n and raw[i].isspace():
            i += 1
        if i == n:
            raise ValueError(f"Trailing '+' in hotkey spec: {spec!r}")
    return tokens


def parse_hotkey_spec(spec: str | Sequence[str]) -> list[tuple[int, bool]]:
    """Parse a human-readable hotkey spec into ``(vk, is_extended)`` pairs.

    Raises ``ValueError`` if empty or if any key token is unknown.
    """
    rs = rust_module()
    if rs is not None:
        if isinstance(spec, str):
            return rs.parse_hotkey_spec_str(spec)
        if isinstance(spec, Sequence):
            return rs.parse_hotkey_tokens([str(item) for item in spec])
        raise ValueError(f"Unsupported hotkey spec type: {type(spec).__name__}")
    if isinstance(spec, str):
        tokens = _split_hotkey_string(spec)
    elif isinstance(spec, Sequence):
        tokens = [str(item).strip() for item in spec]
    else:
        raise ValueError(f"Unsupported hotkey spec type: {type(spec).__name__}")

    if not tokens:
        raise ValueError("Hotkey specification must not be empty")

    result: list[tuple[int, bool]] = []
    for token in tokens:
        if not token:
            raise ValueError(f"Empty key token in hotkey spec: {spec!r}")
        entry = _NAMED_KEYS.get(token.lower())
        if entry is None:
            raise ValueError(f"Unknown hotkey token: {token!r}")
        result.append(entry)
    return result


def utf16_key_units(text: str) -> list[tuple[str, int | None]]:
    """Convert text into per-``SendInput`` typing units.

    Returns ``(chunk, vk_override)`` tuples where:
    - ``\\r\\n``, ``\\n``, and ``\\r`` become ``("\\n", VK_RETURN)``
    - ``\\t`` becomes ``("\\t", VK_TAB)``
    - BMP characters become ``(char, None)`` (single UTF-16LE code unit)
    - Non-BMP characters (e.g. emoji) remain intact as ``(char, None)`` so the
      caller emits their UTF-16LE surrogate pair together in one ``SendInput`` call.
    """
    rs = rust_module()
    if rs is not None:
        return rs.utf16_key_units(text)
    units: list[tuple[str, int | None]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\r":
            units.append(("\n", VK_RETURN))
            if i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
        elif ch == "\n":
            units.append(("\n", VK_RETURN))
            i += 1
        elif ch == "\t":
            units.append(("\t", VK_TAB))
            i += 1
        else:
            units.append((ch, None))
            i += 1
    return units


def _dword_from_signed(value: int) -> int:
    return ctypes.c_ulong(int(value)).value


def _mouse_event(
    *,
    dx: int = 0,
    dy: int = 0,
    mouse_data: int = 0,
    flags: int = 0,
) -> _INPUT:
    return _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=_MOUSEINPUT(
                dx=int(dx),
                dy=int(dy),
                mouseData=_dword_from_signed(mouse_data),
                dwFlags=int(flags),
                time=0,
                dwExtraInfo=IMA_EVENT_TAG,
            )
        ),
    )


def _key_event(*, vk: int, extended: bool = False, keyup: bool = False) -> _INPUT:
    flags = 0
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if keyup:
        flags |= KEYEVENTF_KEYUP
    return _INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=_KEYBDINPUT(
                wVk=int(vk),
                wScan=0,
                dwFlags=flags,
                time=0,
                dwExtraInfo=IMA_EVENT_TAG,
            )
        ),
    )


def _unicode_event(code_unit: int, *, keyup: bool = False) -> _INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if keyup else 0)
    return _INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=_KEYBDINPUT(
                wVk=0,
                wScan=int(code_unit),
                dwFlags=flags,
                time=0,
                dwExtraInfo=IMA_EVENT_TAG,
            )
        ),
    )


@functools.lru_cache(maxsize=1)
def _user32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    lib.SendInput.restype = wintypes.UINT
    lib.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    lib.GetCursorPos.restype = wintypes.BOOL
    lib.GetSystemMetrics.argtypes = [ctypes.c_int]
    lib.GetSystemMetrics.restype = ctypes.c_int
    lib.GetForegroundWindow.argtypes = []
    lib.GetForegroundWindow.restype = wintypes.HWND
    lib.WindowFromPoint.argtypes = [wintypes.POINT]
    lib.WindowFromPoint.restype = wintypes.HWND
    lib.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    lib.GetAncestor.restype = wintypes.HWND
    lib.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    lib.GetWindowThreadProcessId.restype = wintypes.DWORD
    return lib


@functools.lru_cache(maxsize=1)
def _kernel32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.GetCurrentProcess.argtypes = []
    lib.GetCurrentProcess.restype = wintypes.HANDLE
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.CloseHandle.restype = wintypes.BOOL
    lib.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    lib.GetProcessTimes.restype = wintypes.BOOL
    return lib


@functools.lru_cache(maxsize=1)
def _advapi32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("advapi32", use_last_error=True)
    lib.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    lib.OpenProcessToken.restype = wintypes.BOOL
    lib.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    lib.GetTokenInformation.restype = wintypes.BOOL
    lib.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    lib.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    lib.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    lib.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    return lib


@functools.lru_cache(maxsize=1)
def _ole32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("ole32")
    lib.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    lib.CoInitializeEx.restype = ctypes.c_long
    lib.CoUninitialize.argtypes = []
    lib.CoUninitialize.restype = None
    lib.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.CoCreateInstance.restype = ctypes.c_long
    return lib


def _default_send_input(inputs: list[_INPUT]) -> int:
    if sys.platform != "win32":
        raise NotImplementedError("Win32 SendInput requires Windows or an injected send_input_fn")
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(_user32().SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _default_get_last_error() -> int:
    if sys.platform != "win32":
        return 0
    return int(ctypes.get_last_error())


def get_cursor_pos() -> tuple[int, int] | None:
    """Return current physical cursor position ``(x, y)``, or ``None`` if unavailable."""
    if sys.platform != "win32":
        return None
    try:
        pt = wintypes.POINT()
        if not _user32().GetCursorPos(ctypes.byref(pt)):
            return None
        return (int(pt.x), int(pt.y))
    except Exception:
        return None


def get_virtual_desktop_bounds() -> tuple[int, int, int, int]:
    """Return ``(vx, vy, vw, vh)`` virtual desktop bounds, or ``(0, 0, 0, 0)`` off-Win32."""
    if sys.platform != "win32":
        return (0, 0, 0, 0)
    try:
        u32 = _user32()
        vx = int(u32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(u32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(u32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = int(u32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if vw <= 0 or vh <= 0:
            return (0, 0, 0, 0)
        return (vx, vy, vw, vh)
    except Exception:
        return (0, 0, 0, 0)


def get_foreground_hwnd() -> int:
    """Return foreground window HWND, or ``0`` if unavailable."""
    if sys.platform != "win32":
        return 0
    try:
        return int(_user32().GetForegroundWindow() or 0)
    except Exception:
        return 0


def window_root_at_point(x: int, y: int) -> int:
    """Return top-level root HWND at physical point ``(x, y)``, or ``0``."""
    if sys.platform != "win32":
        return 0
    try:
        u32 = _user32()
        hwnd = u32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
        if not hwnd:
            return 0
        root = u32.GetAncestor(hwnd, GA_ROOT)
        return int(root or hwnd or 0)
    except Exception:
        return 0


def get_window_pid(hwnd: int) -> int:
    """Return owning process ID for ``hwnd``, or ``0`` if unavailable."""
    if sys.platform != "win32" or not hwnd:
        return 0
    try:
        pid = wintypes.DWORD(0)
        _user32().GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def get_process_start_time(pid: int) -> int | None:
    """Return process creation FILETIME (64-bit integer) for PID-reuse defense."""
    if sys.platform != "win32" or pid <= 0:
        return None
    k32 = _kernel32()
    handle = None
    try:
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        ok = k32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        )
        if not ok:
            return None
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    except Exception:
        return None
    finally:
        if handle:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass


def get_process_binding(hwnd: int) -> tuple[int, int] | None:
    """Return ``(pid, start_time_filetime)`` for ``hwnd``, or ``None``."""
    pid = get_window_pid(hwnd)
    if pid <= 0:
        return None
    start_time = get_process_start_time(pid)
    if start_time is None:
        return None
    return (pid, start_time)


def _read_process_token_info(handle: wintypes.HANDLE) -> tuple[bool | None, int | None, bool]:
    """Return ``(is_elevated, integrity_rid, access_denied)`` for a process handle."""
    adv = _advapi32()
    k32 = _kernel32()
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
        err = ctypes.get_last_error()
        return (None, None, err == ERROR_ACCESS_DENIED)
    try:
        elevated: bool | None = None
        elev = _TOKEN_ELEVATION()
        ret_len = wintypes.DWORD(0)
        if adv.GetTokenInformation(
            token,
            TokenElevation,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        ):
            elevated = bool(elev.TokenIsElevated)

        rid: int | None = None
        needed = wintypes.DWORD(0)
        adv.GetTokenInformation(token, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
        if needed.value > 0:
            buf = (ctypes.c_ubyte * needed.value)()
            if adv.GetTokenInformation(
                token,
                TokenIntegrityLevel,
                buf,
                needed.value,
                ctypes.byref(needed),
            ):
                label = ctypes.cast(buf, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
                sid = label.Label.Sid
                if sid:
                    count_ptr = adv.GetSidSubAuthorityCount(sid)
                    if count_ptr and count_ptr.contents.value > 0:
                        sub_ptr = adv.GetSidSubAuthority(sid, int(count_ptr.contents.value) - 1)
                        if sub_ptr:
                            rid = int(sub_ptr.contents.value)
        return (elevated, rid, False)
    finally:
        try:
            k32.CloseHandle(token)
        except Exception:
            pass


def _check_window_elevation(hwnd: int) -> tuple[bool | None, bool]:
    """Return ``(target_higher_than_self, access_denied)``."""
    if sys.platform != "win32" or not hwnd:
        return (None, False)
    pid = get_window_pid(hwnd)
    if pid <= 0:
        return (None, False)
    if pid == os.getpid():
        return (False, False)
    k32 = _kernel32()
    handle = None
    try:
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return (None, err == ERROR_ACCESS_DENIED)
        t_elev, t_rid, t_denied = _read_process_token_info(handle)
        if t_denied:
            return (None, True)
        c_elev, c_rid, _ = _read_process_token_info(k32.GetCurrentProcess())
        if t_rid is not None and c_rid is not None:
            return (t_rid > c_rid, False)
        if t_elev is not None and c_elev is not None:
            return (bool(t_elev and not c_elev), False)
        if t_elev is not None:
            return (bool(t_elev), False)
        return (None, False)
    except Exception:
        return (None, False)
    finally:
        if handle:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass


def is_window_elevated(hwnd: int) -> bool | None:
    """Return whether ``hwnd`` runs at higher integrity / elevated relative to IMA.

    Returns ``False`` if same/lower integrity or both elevated, and ``None`` on
    access denied, invalid window, or non-Windows platforms.
    """
    elevated, _ = _check_window_elevation(hwnd)
    return elevated


def is_uipi_blocked(hwnd: int) -> bool:
    """Return ``True`` when ``hwnd`` appears higher-integrity or access-denied."""
    elevated, access_denied = _check_window_elevation(hwnd)
    return bool(elevated is True or access_denied)


def is_own_window(hwnd: int) -> bool:
    """Return ``True`` when ``hwnd`` belongs to the current process."""
    if not hwnd:
        return False
    return get_window_pid(hwnd) == os.getpid()


def _com_vmethod(obj_ptr: int, index: int, restype: type, *argtypes: type):
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_addr = vtable_ptr[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(obj_ptr: int) -> None:
    if not obj_ptr:
        return
    try:
        release = _com_vmethod(obj_ptr, _IUNKNOWN_RELEASE_VT, ctypes.c_ulong)
        release(obj_ptr)
    except Exception:
        pass


def _uia_element_is_password(element_ptr: int) -> bool:
    if not element_ptr:
        return False
    val = wintypes.BOOL(0)
    get_is_pw = _com_vmethod(
        element_ptr,
        _UIA_ELEMENT_CURRENT_IS_PASSWORD_VT,
        ctypes.c_long,
        ctypes.POINTER(wintypes.BOOL),
    )
    hr = get_is_pw(element_ptr, ctypes.byref(val))
    return hr >= 0 and bool(val.value)


def _with_uia(query_fn: Callable[[int], int]) -> bool:
    if sys.platform != "win32":
        return False
    ole = _ole32()
    did_init = False
    uia_ptr = 0
    elem_ptr = 0
    try:
        hr = ole.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        if hr in (_S_OK, _S_FALSE):
            did_init = True
        elif hr != ctypes.c_long(0x80010106).value:  # RPC_E_CHANGED_MODE
            return False

        uia_out = ctypes.c_void_p(0)
        hr = ole.CoCreateInstance(
            ctypes.byref(_CLSID_CUIAUTOMATION),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(_IID_IUIAUTOMATION),
            ctypes.byref(uia_out),
        )
        if hr < 0 or not uia_out.value:
            return False
        uia_ptr = int(uia_out.value)
        elem_ptr = query_fn(uia_ptr)
        if not elem_ptr:
            return False
        return _uia_element_is_password(elem_ptr)
    except Exception:
        return False
    finally:
        _com_release(elem_ptr)
        _com_release(uia_ptr)
        if did_init:
            try:
                ole.CoUninitialize()
            except Exception:
                pass


def is_password_element_at(x: int, y: int) -> bool:
    """Return ``True`` if the UI Automation element at ``(x, y)`` is a password field."""

    def _query(uia_ptr: int) -> int:
        elem_out = ctypes.c_void_p(0)
        from_point = _com_vmethod(
            uia_ptr,
            _UIA_ELEMENT_FROM_POINT_VT,
            ctypes.c_long,
            wintypes.POINT,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = from_point(uia_ptr, wintypes.POINT(int(x), int(y)), ctypes.byref(elem_out))
        return int(elem_out.value or 0) if hr >= 0 else 0

    return _with_uia(_query)


def is_focused_element_password() -> bool:
    """Return ``True`` if the currently focused UI Automation element is a password field."""

    def _query(uia_ptr: int) -> int:
        elem_out = ctypes.c_void_p(0)
        get_focused = _com_vmethod(
            uia_ptr,
            _UIA_GET_FOCUSED_ELEMENT_VT,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = get_focused(uia_ptr, ctypes.byref(elem_out))
        return int(elem_out.value or 0) if hr >= 0 else 0

    return _with_uia(_query)


def _is_aborted(abort_event: threading.Event | object | None) -> bool:
    if abort_event is None:
        return False
    is_set = getattr(abort_event, "is_set", None)
    return bool(is_set()) if callable(is_set) else False


class Win32InputDriver:
    """Win32 ``SendInput`` driver with UIPI checks, abort rollback, and DI seams."""

    def __init__(
        self,
        *,
        send_input_fn: Callable[[list[_INPUT]], int] | None = None,
        cursor_pos_fn: Callable[[], tuple[int, int] | None] | None = None,
        virtual_bounds_fn: Callable[[], tuple[int, int, int, int]] | None = None,
        foreground_fn: Callable[[], int] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        get_last_error_fn: Callable[[], int] | None = None,
    ) -> None:
        using_default_send = send_input_fn is None
        self._send_input_fn = _default_send_input if using_default_send else send_input_fn
        self._cursor_pos_fn = get_cursor_pos if cursor_pos_fn is None else cursor_pos_fn
        self._virtual_bounds_fn = (
            get_virtual_desktop_bounds if virtual_bounds_fn is None else virtual_bounds_fn
        )
        self._foreground_fn = get_foreground_hwnd if foreground_fn is None else foreground_fn
        self._sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        if get_last_error_fn is not None:
            self._get_last_error_fn = get_last_error_fn
        elif using_default_send:
            self._get_last_error_fn = _default_get_last_error
        else:
            self._get_last_error_fn = lambda: 0

    def _send(self, inputs: list[_INPUT]) -> None:
        if not inputs:
            return
        expected = len(inputs)
        sent = int(self._send_input_fn(inputs))
        if sent != expected:
            err = int(self._get_last_error_fn())
            raise SendInputError(sent=sent, expected=expected, last_error=err, likely_uipi=(sent == 0))

    def move_to(self, x: int, y: int) -> None:
        """Move the cursor to physical virtual-desktop coordinates ``(x, y)``."""
        vx, vy, vw, vh = self._virtual_bounds_fn()
        if vw <= 0 or vh <= 0:
            raise SendInputError(
                sent=0,
                expected=1,
                last_error=int(self._get_last_error_fn()),
                likely_uipi=False,
                message=f"Invalid virtual desktop bounds: ({vx}, {vy}, {vw}, {vh})",
            )
        nx, ny = normalize_virtual_desktop(x, y, vx, vy, vw, vh)
        self._send([
            _mouse_event(
                dx=nx,
                dy=ny,
                flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            )
        ])

    def click(
        self,
        x: int,
        y: int,
        button: str = "left",
        clicks: int = 1,
        abort_event: object | None = None,
    ) -> bool:
        """Move to ``(x, y)`` and perform 1–3 clicks. Returns ``False`` if aborted."""
        key = button.lower()
        if key not in _MOUSE_BUTTON_FLAGS:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        if not (1 <= clicks <= 3):
            raise ValueError(f"clicks must be between 1 and 3, got {clicks}")
        if _is_aborted(abort_event):
            return False

        down_flag, up_flag = _MOUSE_BUTTON_FLAGS[key]
        self.move_to(x, y)
        for i in range(clicks):
            if _is_aborted(abort_event):
                return False
            try:
                self._send([_mouse_event(flags=down_flag), _mouse_event(flags=up_flag)])
            except SendInputError as exc:
                if exc.sent == 1:
                    try:
                        self._send([_mouse_event(flags=up_flag)])
                    except Exception:
                        pass
                raise
            if i + 1 < clicks:
                self._sleep_fn(0.05)
        return True

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
        steps: int | None = None,
        step_delay_s: float = 0.006,
        abort_event: object | None = None,
    ) -> bool:
        """Drag from ``(x1, y1)`` to ``(x2, y2)`` using distance-scaled smooth steps.

        On abort, moves back to ``(x1, y1)`` before releasing the button so
        mouse-up never clicks an unintended target. Always releases in ``finally``.
        """
        key = button.lower()
        if key not in _MOUSE_BUTTON_FLAGS:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        if steps is None:
            dist = math.hypot(x2 - x1, y2 - y1)
            step_count = max(3, min(6, int(round(dist / 160.0)) + 3))
        else:
            step_count = max(1, int(steps))
        delay = max(0.0, float(step_delay_s))
        if _is_aborted(abort_event):
            return False

        down_flag, up_flag = _MOUSE_BUTTON_FLAGS[key]
        self.move_to(x1, y1)
        pressed = False
        active_exc: BaseException | None = None
        try:
            self._send([_mouse_event(flags=down_flag)])
            pressed = True
            self._sleep_fn(0.02)
            for step in range(1, step_count + 1):
                if _is_aborted(abort_event):
                    self.move_to(x1, y1)
                    return False
                t = step / step_count
                xi = round(x1 + (x2 - x1) * t)
                yi = round(y1 + (y2 - y1) * t)
                self.move_to(xi, yi)
                if step < step_count and delay > 0.0:
                    self._sleep_fn(delay)
            if _is_aborted(abort_event):
                self.move_to(x1, y1)
                return False
            return True
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            if pressed:
                try:
                    self._send([_mouse_event(flags=up_flag)])
                except BaseException:
                    if active_exc is None:
                        raise

    def scroll(self, x: int, y: int, dx: int = 0, dy: int = 0) -> None:
        """Move to ``(x, y)`` and scroll by ``(dx, dy)`` wheel ticks (``WHEEL_DELTA=120``)."""
        self.move_to(x, y)
        events: list[_INPUT] = []
        if dy != 0:
            events.append(_mouse_event(mouse_data=int(dy) * WHEEL_DELTA, flags=MOUSEEVENTF_WHEEL))
        if dx != 0:
            events.append(_mouse_event(mouse_data=int(dx) * WHEEL_DELTA, flags=MOUSEEVENTF_HWHEEL))
        if events:
            self._send(events)

    def type_text(
        self,
        text: str,
        *,
        abort_event: object | None = None,
        gap_s: float = 0.002,
        max_chars: int = 1000,
        expected_hwnd: int | None = None,
        chunk_size: int | None = None,
    ) -> int:
        """Type text using batched ``SendInput`` chunks stamped with ``IMA_EVENT_TAG``.

        Stops immediately before any batch on ``abort_event`` or foreground HWND drift.
        For strings of 8+ units (or whenever ``chunk_size`` is set), batches up to
        24 units per ``SendInput`` call with a <=2 ms inter-chunk yield.
        Returns the number of typing units successfully sent.
        """
        if max_chars < 0:
            raise ValueError(f"max_chars must be non-negative, got {max_chars}")
        if max_chars == 0 or not text:
            return 0
        gap = max(0.0, float(gap_s))
        units = utf16_key_units(text[: max_chars * 2])[:max_chars]
        if chunk_size is not None:
            eff_chunk = max(1, min(32, int(chunk_size)))
        else:
            eff_chunk = 24 if len(units) >= 8 else 1

        batches: list[list[tuple[str, int | None]]] = []
        if eff_chunk == 1:
            batches = [[u] for u in units]
        else:
            cur: list[tuple[str, int | None]] = []
            for unit in units:
                _, vk = unit
                if vk is not None:
                    if cur:
                        batches.append(cur)
                        cur = []
                    batches.append([unit])
                else:
                    cur.append(unit)
                    if len(cur) >= eff_chunk:
                        batches.append(cur)
                        cur = []
            if cur:
                batches.append(cur)

        sent_units = 0
        for b_idx, batch in enumerate(batches):
            if _is_aborted(abort_event):
                break
            if expected_hwnd is not None and expected_hwnd != 0:
                if self._foreground_fn() != expected_hwnd:
                    break
            events: list[_INPUT] = []
            for chunk, vk in batch:
                if vk is not None:
                    events.extend((_key_event(vk=vk), _key_event(vk=vk, keyup=True)))
                else:
                    raw = chunk.encode("utf-16-le")
                    code_units = [
                        int.from_bytes(raw[i : i + 2], "little")
                        for i in range(0, len(raw), 2)
                    ]
                    events.extend(_unicode_event(cu) for cu in code_units)
                    events.extend(_unicode_event(cu, keyup=True) for cu in code_units)
            self._send(events)
            sent_units += len(batch)
            if gap > 0.0 and b_idx + 1 < len(batches):
                self._sleep_fn(gap)
        return sent_units

    def press_hotkey(self, keys: str | Sequence[str], *, abort_event: object | None = None) -> bool:
        """Press modifiers down in order, tap main key(s), release modifiers in reverse."""
        parsed = parse_hotkey_spec(keys)
        modifiers = [item for item in parsed if item[0] in _MODIFIER_VKS]
        mains = [item for item in parsed if item[0] not in _MODIFIER_VKS]

        held: list[tuple[int, bool]] = []
        active_exc: BaseException | None = None
        try:
            for vk, ext in modifiers:
                if _is_aborted(abort_event):
                    return False
                self._send([_key_event(vk=vk, extended=ext)])
                held.append((vk, ext))
            for vk, ext in mains:
                if _is_aborted(abort_event):
                    return False
                self._send([_key_event(vk=vk, extended=ext), _key_event(vk=vk, extended=ext, keyup=True)])
            return True
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            first_rel_exc: BaseException | None = None
            for vk, ext in reversed(held):
                try:
                    self._send([_key_event(vk=vk, extended=ext, keyup=True)])
                except BaseException as rel_exc:
                    if first_rel_exc is None:
                        first_rel_exc = rel_exc
            if active_exc is None and first_rel_exc is not None:
                raise first_rel_exc

    def release_all_inputs(self) -> None:
        """Best-effort release for stuck modifier keys and mouse buttons."""
        events = [
            _key_event(vk=VK_CONTROL, keyup=True),
            _key_event(vk=VK_LCONTROL, keyup=True),
            _key_event(vk=VK_RCONTROL, extended=True, keyup=True),
            _key_event(vk=VK_MENU, keyup=True),
            _key_event(vk=VK_LMENU, keyup=True),
            _key_event(vk=VK_RMENU, extended=True, keyup=True),
            _key_event(vk=VK_SHIFT, keyup=True),
            _key_event(vk=VK_LSHIFT, keyup=True),
            _key_event(vk=VK_RSHIFT, keyup=True),
            _key_event(vk=VK_LWIN, extended=True, keyup=True),
            _key_event(vk=VK_RWIN, extended=True, keyup=True),
            _mouse_event(flags=MOUSEEVENTF_LEFTUP),
            _mouse_event(flags=MOUSEEVENTF_RIGHTUP),
            _mouse_event(flags=MOUSEEVENTF_MIDDLEUP),
        ]
        try:
            self._send(events)
        except Exception:
            logger.debug("Best-effort release_all_inputs failed", exc_info=True)


__all__ = [
    "IMA_EVENT_TAG",
    "INPUT_MOUSE",
    "INPUT_KEYBOARD",
    "INPUT_HARDWARE",
    "MOUSEEVENTF_MOVE",
    "MOUSEEVENTF_LEFTDOWN",
    "MOUSEEVENTF_LEFTUP",
    "MOUSEEVENTF_RIGHTDOWN",
    "MOUSEEVENTF_RIGHTUP",
    "MOUSEEVENTF_MIDDLEDOWN",
    "MOUSEEVENTF_MIDDLEUP",
    "MOUSEEVENTF_WHEEL",
    "MOUSEEVENTF_HWHEEL",
    "MOUSEEVENTF_VIRTUALDESK",
    "MOUSEEVENTF_ABSOLUTE",
    "KEYEVENTF_EXTENDEDKEY",
    "KEYEVENTF_KEYUP",
    "KEYEVENTF_UNICODE",
    "KEYEVENTF_SCANCODE",
    "WHEEL_DELTA",
    "_MOUSEINPUT",
    "_KEYBDINPUT",
    "_HARDWAREINPUT",
    "_INPUT_UNION",
    "_INPUT",
    "SendInputError",
    "Win32InputDriver",
    "normalize_virtual_desktop",
    "parse_hotkey_spec",
    "utf16_key_units",
    "get_cursor_pos",
    "get_virtual_desktop_bounds",
    "get_foreground_hwnd",
    "window_root_at_point",
    "get_window_pid",
    "get_process_start_time",
    "get_process_binding",
    "is_window_elevated",
    "is_uipi_blocked",
    "is_own_window",
    "is_password_element_at",
    "is_focused_element_password",
]
