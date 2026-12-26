"""Global Esc×2 kill switch and physical human-takeover detection.

- ``TakeoverDetector`` is a pure, deterministic state machine.
- ``TakeoverMonitor`` runs Win32 ``WH_KEYBOARD_LL`` and ``WH_MOUSE_LL`` hooks on a
  dedicated message-loop thread, dispatches callbacks off the hook thread so
  ``CallNextHookEx`` never blocks, and fails safe if ``GetMessageW`` returns -1.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from ima.rust_bridge import rust_module

from ima.actions.input_win32 import (
    GA_ROOT,
    IMA_EVENT_TAG,
    VK_CONTROL,
    VK_ESCAPE,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_LWIN,
    VK_MENU,
    VK_RCONTROL,
    VK_RMENU,
    VK_RSHIFT,
    VK_RWIN,
    VK_SHIFT,
    VK_SPACE,
)

logger = logging.getLogger(__name__)

# Win32 hook & message constants
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_XBUTTONDOWN = 0x020B
PM_NOREMOVE = 0x0000

_MOUSE_BUTTON_DOWN_MSGS = frozenset({
    WM_LBUTTONDOWN,
    WM_RBUTTONDOWN,
    WM_MBUTTONDOWN,
    WM_XBUTTONDOWN,
})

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

# Win32 RegisterHotKey modifier bitmask constants + LLKHF_ALTDOWN hook flag
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
_ALL_MOD_BITS = MOD_ALT | MOD_CONTROL | MOD_SHIFT | MOD_WIN
LLKHF_ALTDOWN = 0x0020

_MOD_VK_TO_BIT: dict[int, int] = {
    VK_MENU: MOD_ALT,
    VK_LMENU: MOD_ALT,
    VK_RMENU: MOD_ALT,
    VK_CONTROL: MOD_CONTROL,
    VK_LCONTROL: MOD_CONTROL,
    VK_RCONTROL: MOD_CONTROL,
    VK_SHIFT: MOD_SHIFT,
    VK_LSHIFT: MOD_SHIFT,
    VK_RSHIFT: MOD_SHIFT,
    VK_LWIN: MOD_WIN,
    VK_RWIN: MOD_WIN,
}

DEFAULT_IGNORED_HOTKEY_VKS: frozenset[tuple[int, int]] = frozenset({(MOD_ALT, VK_SPACE)})


def _normalize_mod_mask(raw_mod: int) -> int:
    """Normalize either a Win32 ``MOD_*`` bitmask or a modifier VK into a ``MOD_*`` mask."""
    val = int(raw_mod)
    if val in _MOD_VK_TO_BIT:
        return _MOD_VK_TO_BIT[val]
    return val & _ALL_MOD_BITS


def _normalize_ignored_hotkeys(
    chords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None,
) -> frozenset[tuple[int, int]]:
    if chords is None:
        return DEFAULT_IGNORED_HOTKEY_VKS
    normalized: set[tuple[int, int]] = set()
    for mod, vk in chords:
        normalized.add((_normalize_mod_mask(mod), int(vk)))
    return frozenset(normalized)


class TakeoverDetector:
    """Pure state machine detecting ``Esc×2`` kill switch and physical human input.

    Events tagged with ``dwExtraInfo == IMA_EVENT_TAG`` are always ignored.
    """

    def __init__(
        self,
        *,
        esc_window_s: float = 1.0,
        motion_events: int = 3,
        motion_window_s: float = 0.25,
        motion_jitter_px: int = 3,
        ignore_modifier_keys: bool = False,
        armed: bool = True,
    ) -> None:
        self._esc_window_s = max(0.05, float(esc_window_s))
        self._motion_events = max(1, int(motion_events))
        self._motion_window_s = max(0.01, float(motion_window_s))
        self._motion_jitter_px = max(0, int(motion_jitter_px))
        self._ignore_modifier_keys = bool(ignore_modifier_keys)
        self._armed = bool(armed)
        rs = rust_module()
        self._rs = (
            rs.TakeoverDetector(
                esc_window_s=self._esc_window_s,
                motion_events=self._motion_events,
                motion_window_s=self._motion_window_s,
                motion_jitter_px=self._motion_jitter_px,
                ignore_modifier_keys=self._ignore_modifier_keys,
                armed=self._armed,
            )
            if rs is not None
            else None
        )
        self._lock = threading.Lock()
        self._esc_down = False
        self._esc_times: deque[float] = deque()
        self._motion_times: deque[float] = deque()
        self._last_pos: tuple[int, int] | None = None
        self._held_keys: set[int] = set()

    @property
    def armed(self) -> bool:
        if self._rs is not None:
            return self._rs.armed
        with self._lock:
            return self._armed

    def reset(self) -> None:
        """Clear all transient key, Esc, and mouse-motion tracking state."""
        if self._rs is not None:
            self._rs.reset()
            return
        with self._lock:
            self._esc_down = False
            self._esc_times.clear()
            self._motion_times.clear()
            self._last_pos = None
            self._held_keys.clear()

    def set_armed(self, armed: bool) -> None:
        """Enable or disable detection, clearing transient state on change or disarm."""
        if self._rs is not None:
            self._rs.set_armed(bool(armed))
            return
        new_armed = bool(armed)
        with self._lock:
            changed = new_armed != self._armed
            self._armed = new_armed
            if changed or not new_armed:
                self._esc_down = False
                self._esc_times.clear()
                self._motion_times.clear()
                self._last_pos = None
                self._held_keys.clear()

    def on_key_event(
        self,
        vk: int,
        *,
        is_down: bool,
        extra_info: int = 0,
        now: float | None = None,
    ) -> str | None:
        """Feed a keyboard event.

        Returns ``"kill_esc"``, ``"human_takeover_key"``, or ``None``.
        """
        if int(extra_info) == IMA_EVENT_TAG:
            return None
        if self._rs is not None:
            return self._rs.on_key_event(int(vk), is_down=bool(is_down), extra_info=int(extra_info), now=now)
        ts = time.monotonic() if now is None else float(now)
        vk_int = int(vk)
        with self._lock:
            if not self._armed:
                return None

            if vk_int == VK_ESCAPE:
                if not is_down:
                    self._esc_down = False
                    return None
                if self._esc_down:
                    # Ignore auto-repeat while Escape is held down.
                    return None
                self._esc_down = True
                while self._esc_times and (ts - self._esc_times[0]) > self._esc_window_s:
                    self._esc_times.popleft()
                self._esc_times.append(ts)
                if len(self._esc_times) >= 2:
                    self._esc_times.clear()
                    return "kill_esc"
                return None

            if not is_down:
                self._held_keys.discard(vk_int)
                return None

            if vk_int in self._held_keys:
                return None
            self._held_keys.add(vk_int)
            if self._ignore_modifier_keys and vk_int in _MODIFIER_VKS:
                return None
            return "human_takeover_key"

    def on_mouse_move(
        self,
        x: int,
        y: int,
        *,
        extra_info: int = 0,
        now: float | None = None,
    ) -> str | None:
        """Feed a mouse-move event.

        Returns ``"human_takeover_motion"`` once ``motion_events`` non-jitter
        untagged moves occur within ``motion_window_s``, else ``None``.
        """
        if int(extra_info) == IMA_EVENT_TAG:
            return None
        if self._rs is not None:
            return self._rs.on_mouse_move(int(x), int(y), extra_info=int(extra_info), now=now)
        ts = time.monotonic() if now is None else float(now)
        px = int(x)
        py = int(y)
        jitter_sq = self._motion_jitter_px * self._motion_jitter_px
        with self._lock:
            if not self._armed:
                return None
            if self._last_pos is not None:
                dx = px - self._last_pos[0]
                dy = py - self._last_pos[1]
                if (dx * dx + dy * dy) <= jitter_sq:
                    return None
            self._last_pos = (px, py)
            while self._motion_times and (ts - self._motion_times[0]) > self._motion_window_s:
                self._motion_times.popleft()
            self._motion_times.append(ts)
            if len(self._motion_times) >= self._motion_events:
                self._motion_times.clear()
                return "human_takeover_motion"
            return None

    def on_mouse_button(
        self,
        *,
        extra_info: int = 0,
        now: float | None = None,
    ) -> str | None:
        """Feed a mouse button-down event. Returns ``"human_takeover_click"`` or ``None``."""
        del now
        if int(extra_info) == IMA_EVENT_TAG:
            return None
        if self._rs is not None:
            return self._rs.on_mouse_button(extra_info=int(extra_info))
        with self._lock:
            if not self._armed:
                return None
            return "human_takeover_click"


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


if sys.platform == "win32":
    _HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
else:
    _HOOKPROC = None


@functools.lru_cache(maxsize=1)
def _user32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    lib.SetWindowsHookExW.restype = wintypes.HHOOK
    lib.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    lib.UnhookWindowsHookEx.restype = wintypes.BOOL
    lib.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    lib.CallNextHookEx.restype = ctypes.c_ssize_t
    lib.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    lib.GetMessageW.restype = ctypes.c_int
    lib.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    lib.PeekMessageW.restype = wintypes.BOOL
    lib.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    lib.TranslateMessage.restype = wintypes.BOOL
    lib.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    lib.DispatchMessageW.restype = ctypes.c_ssize_t
    lib.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    lib.PostThreadMessageW.restype = wintypes.BOOL
    lib.WindowFromPoint.argtypes = [wintypes.POINT]
    lib.WindowFromPoint.restype = wintypes.HWND
    lib.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    lib.GetAncestor.restype = wintypes.HWND
    lib.GetForegroundWindow.argtypes = []
    lib.GetForegroundWindow.restype = wintypes.HWND
    lib.GetAsyncKeyState.argtypes = [ctypes.c_int]
    lib.GetAsyncKeyState.restype = ctypes.c_short
    return lib


def _default_window_root_at_point(x: int, y: int) -> int:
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


def _default_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(_user32().GetForegroundWindow() or 0)
    except Exception:
        return 0


def _os_modifier_mask() -> int:
    if sys.platform != "win32":
        return 0
    try:
        u32 = _user32()
        mask = 0
        if u32.GetAsyncKeyState(VK_MENU) & 0x8000:
            mask |= MOD_ALT
        if u32.GetAsyncKeyState(VK_CONTROL) & 0x8000:
            mask |= MOD_CONTROL
        if u32.GetAsyncKeyState(VK_SHIFT) & 0x8000:
            mask |= MOD_SHIFT
        if (u32.GetAsyncKeyState(VK_LWIN) & 0x8000) or (u32.GetAsyncKeyState(VK_RWIN) & 0x8000):
            mask |= MOD_WIN
        return mask
    except Exception:
        return 0


@functools.lru_cache(maxsize=1)
def _kernel32() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.GetCurrentThreadId.argtypes = []
    lib.GetCurrentThreadId.restype = wintypes.DWORD
    return lib


class TakeoverMonitor:
    """Background Win32 low-level hook monitor feeding ``TakeoverDetector``.

    Safe no-op returning ``False`` from ``start()`` on non-Windows platforms.
    """

    def __init__(
        self,
        on_kill: Callable[[], Any] | None = None,
        on_takeover: Callable[[str], Any] | None = None,
        *,
        detector: TakeoverDetector | None = None,
        armed: bool = True,
        esc_window_s: float = 1.0,
        motion_events: int = 3,
        motion_window_s: float = 0.25,
        motion_jitter_px: int = 3,
        ignore_modifier_keys: bool = False,
        is_own_window: Callable[[int], bool] | None = None,
        ignored_hotkey_vks: set[tuple[int, int]] | None = None,
        window_at_point_fn: Callable[[int, int], int | None] | None = None,
        foreground_hwnd_fn: Callable[[], int] | None = None,
    ) -> None:
        self._on_kill = on_kill
        self._on_takeover = on_takeover
        self._detector = (
            TakeoverDetector(
                esc_window_s=esc_window_s,
                motion_events=motion_events,
                motion_window_s=motion_window_s,
                motion_jitter_px=motion_jitter_px,
                ignore_modifier_keys=ignore_modifier_keys,
                armed=armed,
            )
            if detector is None
            else detector
        )
        self._lock = threading.Lock()
        self._is_own_window: Callable[[int], bool] | None = is_own_window
        self._ignored_hotkey_vks: frozenset[tuple[int, int]] = _normalize_ignored_hotkeys(ignored_hotkey_vks)
        self._ignored_hotkey_mod_union: int = 0
        for mod_mask, _vk in self._ignored_hotkey_vks:
            self._ignored_hotkey_mod_union |= mod_mask
        self._window_at_point_fn = window_at_point_fn
        self._foreground_hwnd_fn = foreground_hwnd_fn
        self._held_mod_vks: set[int] = set()
        self._suppressed_keys: set[int] = set()
        self._thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._dispatch_queue: queue.SimpleQueue[tuple[str, str] | None] = queue.SimpleQueue()
        self._thread_id = 0
        self._kb_hook: Any = None
        self._ms_hook: Any = None
        self._kb_proc: Any = None
        self._ms_proc: Any = None
        self._install_ok = False
        self._running = False
        self._last_reason: str | None = None

    @property
    def detector(self) -> TakeoverDetector:
        return self._detector

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def last_reason(self) -> str | None:
        with self._lock:
            return self._last_reason

    def set_own_window_checker(self, fn: Callable[[int], bool] | None) -> None:
        """Install or clear the callback identifying IMA's own HWNDs."""
        with self._lock:
            self._is_own_window = fn

    def set_armed(self, armed: bool) -> None:
        with self._lock:
            self._held_mod_vks.clear()
            self._suppressed_keys.clear()
        self._detector.set_armed(armed)

    def reset(self) -> None:
        with self._lock:
            self._held_mod_vks.clear()
            self._suppressed_keys.clear()
        self._detector.reset()

    def _check_own_window(self, hwnd: int) -> bool:
        if not hwnd:
            return False
        with self._lock:
            checker = self._is_own_window
        if checker is None:
            return False
        try:
            return bool(checker(int(hwnd)))
        except Exception:
            # Fail safe: treat unknown/erroring checks as non-IMA so takeover stays armed.
            return False

    def _window_root_at(self, x: int, y: int) -> int:
        fn = self._window_at_point_fn or _default_window_root_at_point
        try:
            return int(fn(int(x), int(y)) or 0)
        except Exception:
            return 0

    def _foreground_hwnd(self) -> int:
        fn = self._foreground_hwnd_fn or _default_foreground_hwnd
        try:
            return int(fn() or 0)
        except Exception:
            return 0

    def _dispatch_one(self, kind: str, reason: str) -> None:
        try:
            if kind == "kill":
                if self._on_kill is not None:
                    self._on_kill()
            elif self._on_takeover is not None:
                self._on_takeover(reason)
        except Exception:
            logger.exception("TakeoverMonitor callback failed for %s (%s)", kind, reason)

    def _enqueue_event(self, kind: str, reason: str) -> None:
        with self._lock:
            self._last_reason = reason
            dispatch_thread = self._dispatch_thread
        if dispatch_thread is not None and dispatch_thread.is_alive():
            self._dispatch_queue.put((kind, reason))
        else:
            self._dispatch_one(kind, reason)

    def _dispatch_loop(self) -> None:
        while True:
            item = self._dispatch_queue.get()
            if item is None:
                return
            kind, reason = item
            self._dispatch_one(kind, reason)

    def _handle_signal(self, signal: str | None) -> None:
        if signal is None:
            return
        if signal == "kill_esc" or signal == "hooks_lost":
            self._enqueue_event("kill", signal)
        else:
            self._enqueue_event("takeover", signal)

    def _process_key_event(
        self,
        vk: int,
        *,
        is_down: bool,
        extra_info: int = 0,
        flags: int = 0,
        now: float | None = None,
        query_os_mods: bool = False,
    ) -> str | None:
        """Filter own-window & wake-hotkey keyboard events before feeding ``TakeoverDetector``."""
        if int(extra_info) == IMA_EVENT_TAG:
            return None

        vk_int = int(vk)
        mod_bit = _MOD_VK_TO_BIT.get(vk_int)

        with self._lock:
            if mod_bit is not None:
                if is_down:
                    self._held_mod_vks.add(vk_int)
                else:
                    self._held_mod_vks.discard(vk_int)
            mod_mask = 0
            for held_vk in self._held_mod_vks:
                mod_mask |= _MOD_VK_TO_BIT.get(held_vk, 0)
        if int(flags) & LLKHF_ALTDOWN:
            mod_mask |= MOD_ALT
        if query_os_mods:
            mod_mask |= _os_modifier_mask()

        if mod_bit is not None:
            # Exempt modifier key presses that participate in a registered wake hotkey chord
            # (e.g. Alt before Alt+Space) so holding Alt does not prematurely trigger takeover.
            if (mod_bit & self._ignored_hotkey_mod_union) != 0:
                return None
        else:
            if (mod_mask, vk_int) in self._ignored_hotkey_vks:
                with self._lock:
                    if is_down:
                        self._suppressed_keys.add(vk_int)
                    else:
                        self._suppressed_keys.discard(vk_int)
                return None
            if not is_down:
                with self._lock:
                    was_suppressed = vk_int in self._suppressed_keys
                    self._suppressed_keys.discard(vk_int)
                if was_suppressed:
                    return None

        # Exempt typing while IMA's own window holds foreground focus (keep Escx2 kill switch active).
        if vk_int != VK_ESCAPE:
            fg_hwnd = self._foreground_hwnd()
            if fg_hwnd and self._check_own_window(fg_hwnd):
                with self._lock:
                    if is_down:
                        self._suppressed_keys.add(vk_int)
                    else:
                        self._suppressed_keys.discard(vk_int)
                return None

        sig = self._detector.on_key_event(
            vk_int,
            is_down=is_down,
            extra_info=int(extra_info),
            now=now,
        )
        self._handle_signal(sig)
        return sig

    def _process_mouse_move(
        self,
        x: int,
        y: int,
        *,
        extra_info: int = 0,
        now: float | None = None,
    ) -> str | None:
        """Filter mouse moves over IMA's own windows before feeding ``TakeoverDetector``."""
        if int(extra_info) == IMA_EVENT_TAG:
            return None
        hwnd = self._window_root_at(x, y)
        if hwnd and self._check_own_window(hwnd):
            return None
        sig = self._detector.on_mouse_move(
            int(x),
            int(y),
            extra_info=int(extra_info),
            now=now,
        )
        self._handle_signal(sig)
        return sig

    def _process_mouse_button(
        self,
        x: int,
        y: int,
        *,
        extra_info: int = 0,
        now: float | None = None,
    ) -> str | None:
        """Filter mouse clicks on IMA's own windows before feeding ``TakeoverDetector``."""
        if int(extra_info) == IMA_EVENT_TAG:
            return None
        hwnd = self._window_root_at(x, y)
        if hwnd and self._check_own_window(hwnd):
            return None
        sig = self._detector.on_mouse_button(extra_info=int(extra_info), now=now)
        self._handle_signal(sig)
        return sig

    def _thread_main(self, ready: threading.Event) -> None:
        u32 = _user32()
        k32 = _kernel32()
        tid = int(k32.GetCurrentThreadId())
        with self._lock:
            self._thread_id = tid

        msg = wintypes.MSG()
        # Ensure the thread has a Win32 message queue before start() returns.
        u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

        def _kb_callback(n_code: int, w_param: int, l_param: int) -> int:
            try:
                if n_code >= 0 and l_param:
                    is_down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    is_up = w_param in (WM_KEYUP, WM_SYSKEYUP)
                    if is_down or is_up:
                        kb = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                        self._process_key_event(
                            int(kb.vkCode),
                            is_down=is_down,
                            extra_info=int(kb.dwExtraInfo),
                            flags=int(kb.flags),
                            query_os_mods=True,
                        )
            except Exception:
                logger.debug("WH_KEYBOARD_LL handler error", exc_info=True)
            return int(u32.CallNextHookEx(self._kb_hook, n_code, w_param, l_param))

        def _ms_callback(n_code: int, w_param: int, l_param: int) -> int:
            try:
                if n_code >= 0 and l_param:
                    ms = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    extra = int(ms.dwExtraInfo)
                    px = int(ms.pt.x)
                    py = int(ms.pt.y)
                    if w_param == WM_MOUSEMOVE:
                        self._process_mouse_move(px, py, extra_info=extra)
                    elif w_param in _MOUSE_BUTTON_DOWN_MSGS:
                        self._process_mouse_button(px, py, extra_info=extra)
            except Exception:
                logger.debug("WH_MOUSE_LL handler error", exc_info=True)
            return int(u32.CallNextHookEx(self._ms_hook, n_code, w_param, l_param))

        # Keep strong references on self so GC cannot collect active hook trampolines.
        self._kb_proc = _HOOKPROC(_kb_callback)
        self._ms_proc = _HOOKPROC(_ms_callback)

        kb_hook = None
        ms_hook = None
        try:
            kb_hook = u32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc, None, 0)
            if not kb_hook:
                logger.warning("Failed to install WH_KEYBOARD_LL hook (err=%s)", ctypes.get_last_error())
                with self._lock:
                    self._install_ok = False
                ready.set()
                return
            self._kb_hook = kb_hook

            ms_hook = u32.SetWindowsHookExW(WH_MOUSE_LL, self._ms_proc, None, 0)
            if not ms_hook:
                logger.warning("Failed to install WH_MOUSE_LL hook (err=%s)", ctypes.get_last_error())
                with self._lock:
                    self._install_ok = False
                ready.set()
                return
            self._ms_hook = ms_hook

            with self._lock:
                self._install_ok = True
                self._running = True
            ready.set()

            while True:
                ret = int(u32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret == 0:
                    break
                if ret == -1:
                    logger.error("TakeoverMonitor GetMessageW returned -1; failing safe (hooks_lost)")
                    self._handle_signal("hooks_lost")
                    break
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if ms_hook:
                try:
                    u32.UnhookWindowsHookEx(ms_hook)
                except Exception:
                    pass
            if kb_hook:
                try:
                    u32.UnhookWindowsHookEx(kb_hook)
                except Exception:
                    pass
            with self._lock:
                self._ms_hook = None
                self._kb_hook = None
                self._ms_proc = None
                self._kb_proc = None
                self._thread_id = 0
                self._running = False

    def start(self) -> bool:
        """Start the background hook monitor. Returns ``False`` off-Windows or on failure."""
        if sys.platform != "win32":
            return False
        with self._lock:
            if self._running:
                return True
            self._install_ok = False
            self._dispatch_queue = queue.SimpleQueue()
            dispatch = threading.Thread(
                target=self._dispatch_loop,
                name="ima-takeover-dispatch",
                daemon=True,
            )
            self._dispatch_thread = dispatch
            dispatch.start()

            ready = threading.Event()
            hook_thread = threading.Thread(
                target=self._thread_main,
                args=(ready,),
                name="ima-takeover-hooks",
                daemon=True,
            )
            self._thread = hook_thread
            hook_thread.start()

        ready.wait(timeout=2.0)
        with self._lock:
            ok = self._install_ok
        if not ok:
            self.stop()
        return ok

    def stop(self) -> None:
        """Post ``WM_QUIT`` to the hook thread, unhook cleanly, and join threads."""
        with self._lock:
            tid = self._thread_id
            hook_thread = self._thread
            dispatch_thread = self._dispatch_thread
            self._thread = None
            self._dispatch_thread = None

        if sys.platform == "win32" and tid:
            try:
                _user32().PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        current = threading.current_thread()
        if hook_thread is not None and hook_thread is not current:
            hook_thread.join(timeout=2.0)

        self._dispatch_queue.put(None)
        if dispatch_thread is not None and dispatch_thread is not current:
            dispatch_thread.join(timeout=2.0)

        with self._lock:
            self._running = False


__all__ = [
    "DEFAULT_IGNORED_HOTKEY_VKS",
    "LLKHF_ALTDOWN",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_SHIFT",
    "MOD_WIN",
    "WH_KEYBOARD_LL",
    "WH_MOUSE_LL",
    "WM_QUIT",
    "TakeoverDetector",
    "TakeoverMonitor",
]
