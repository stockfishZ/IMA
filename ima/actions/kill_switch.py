"""Global F12 hardware kill switch (PSD 5.4).

Uses Win32 ``RegisterHotKey`` on a dedicated lightweight message-pump thread so pressing
``F12`` works from any focused window and aborts in-flight HTTP streams, shell
subprocesses, TTS playback, and pending Safety Gate prompts without blocking.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import sys
import threading
from collections.abc import Callable, Sequence
from ctypes import wintypes

from ima.actions.audit import AuditLogger
from ima.models import PermissionTier
from ima.rust_bridge import rust_module

log = logging.getLogger(__name__)

VK_F12 = 0x7B
VK_PAUSE = 0x13
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_PM_NOREMOVE = 0x0000
_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000

_DEFAULT_F12_CANDIDATES: tuple[tuple[int, int, str], ...] = (
    (_MOD_NOREPEAT, VK_F12, "F12"),
    (0, VK_F12, "F12"),
    (_MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT, VK_F12, "Ctrl+Shift+F12"),
    (_MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, VK_F12, "Ctrl+Alt+F12"),
    (_MOD_CONTROL | _MOD_ALT | _MOD_NOREPEAT, VK_PAUSE, "Ctrl+Alt+Pause"),
)


def _format_vk_label(vk: int) -> str:
    rs = rust_module()
    fn = getattr(rs, "format_vk_label", None) if rs is not None else None
    if fn is not None and 0 <= vk <= 0xFFFFFFFF:
        return str(fn(int(vk)))
    if vk == VK_F12:
        return "F12"
    if vk == VK_PAUSE:
        return "Pause"
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if (0x30 <= vk <= 0x39) or (0x41 <= vk <= 0x5A):
        return chr(vk)
    return f"VK_0x{vk:02X}"


@functools.lru_cache(maxsize=1)
def _user32_hotkey() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.PeekMessageW.restype = wintypes.BOOL
    lib.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
    ]
    lib.GetMessageW.restype = wintypes.BOOL
    lib.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
    ]
    lib.PostThreadMessageW.restype = wintypes.BOOL
    lib.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    lib.RegisterHotKey.restype = wintypes.BOOL
    lib.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    lib.UnregisterHotKey.restype = wintypes.BOOL
    lib.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    return lib


@functools.lru_cache(maxsize=1)
def _kernel32_hotkey() -> ctypes.WinDLL:
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.GetCurrentThreadId.restype = wintypes.DWORD
    return lib


class KillSwitch:
    """Global F12 kill switch with optional AuditLogger integration."""

    def __init__(
        self,
        on_kill: Callable[[], None],
        *,
        audit: AuditLogger | None = None,
        session_id: str = "default",
        hotkey_vk: int = VK_F12,
        hotkey_id: int = 0x1A2B,
        fallback_hotkeys: Sequence[tuple[int, int, str]] | None = None,
        on_registered: Callable[[bool, str], None] | None = None,
    ) -> None:
        self._on_kill = on_kill
        self._audit = audit
        self._session_id = session_id
        self._vk = hotkey_vk
        self._hotkey_id = hotkey_id
        self._on_registered = on_registered

        if fallback_hotkeys is not None:
            self._candidates: tuple[tuple[int, int, str], ...] = tuple(fallback_hotkeys)
        elif hotkey_vk == VK_F12:
            self._candidates = _DEFAULT_F12_CANDIDATES
        else:
            custom_label = _format_vk_label(hotkey_vk)
            self._candidates = (
                (_MOD_NOREPEAT, hotkey_vk, custom_label),
                (0, hotkey_vk, custom_label),
            )
        self._primary_label = self._candidates[0][2] if self._candidates else _format_vk_label(hotkey_vk)

        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop_event = threading.Event()
        self._registered_event = threading.Event()
        self._registered_ok = False
        self._active_hotkey_label = ""
        self._used_fallback = False
        self._failed_hotkeys: list[tuple[str, int]] = []
        self._last_error = ""
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        t = self._thread
        return bool(t is not None and t.is_alive())

    @property
    def registered(self) -> bool:
        with self._lock:
            return self._registered_ok

    @property
    def active_hotkey_label(self) -> str:
        with self._lock:
            return self._active_hotkey_label

    @property
    def used_fallback(self) -> bool:
        with self._lock:
            return self._used_fallback

    @property
    def failed_hotkeys(self) -> list[tuple[str, int]]:
        with self._lock:
            return list(self._failed_hotkeys)

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def _notify_registered(self, registered: bool, active_label: str) -> None:
        if self._on_registered is None:
            return
        try:
            self._on_registered(registered, active_label)
        except Exception:
            log.exception("KillSwitch on_registered callback raised an exception")

    def trigger(self) -> None:
        """Execute kill callback safely and write a ``killed_f12`` audit entry."""
        try:
            self._on_kill()
        except Exception:
            log.exception("KillSwitch callback raised an exception")
        if self._audit is not None:
            label = self.active_hotkey_label or self._primary_label
            try:
                self._audit.record(
                    self._audit.make_record(
                        session_id=self._session_id,
                        tier=PermissionTier.READ_ONLY,
                        action_type="kill_switch_f12",
                        decision="killed_f12",
                        payload=f"{label} hardware kill switch triggered",
                        result_status="killed",
                    )
                )
            except Exception:
                log.exception("KillSwitch failed to write audit record")

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._stop_event.clear()
            self._registered_event.clear()
            self._registered_ok = False
            self._active_hotkey_label = ""
            self._used_fallback = False
            self._failed_hotkeys = []
            self._last_error = ""
            self._thread_id = None
            self._thread = threading.Thread(target=self._run_loop, name="ima-kill-switch", daemon=True)
            self._thread.start()

    def wait_registered(self, timeout: float = 2.0) -> bool:
        return self._registered_event.wait(timeout)

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            tid = self._thread_id
            thread = self._thread
        if sys.platform == "win32" and tid is not None:
            try:
                _user32_hotkey().PostThreadMessageW(wintypes.DWORD(tid), _WM_QUIT, 0, 0)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None
            self._thread_id = None
            self._registered_ok = False
            self._active_hotkey_label = ""
            self._used_fallback = False

    def _run_loop(self) -> None:
        if sys.platform != "win32":
            with self._lock:
                self._registered_ok = False
                self._active_hotkey_label = ""
                self._used_fallback = False
                self._last_error = "Global hotkey registration requires Windows"
            self._registered_event.set()
            self._notify_registered(False, "")
            self._stop_event.wait()
            return

        user32 = _user32_hotkey()
        kernel32 = _kernel32_hotkey()

        msg = wintypes.MSG()
        # Force message queue creation before publishing _thread_id or registering hotkey.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_NOREMOVE)
        self._thread_id = int(kernel32.GetCurrentThreadId())

        registered = False
        active_label = ""
        failed: list[tuple[str, int]] = []
        for modifiers, vk, label in self._candidates:
            ctypes.set_last_error(0)
            if bool(user32.RegisterHotKey(None, self._hotkey_id, modifiers, vk)):
                registered = True
                active_label = label
                break
            err = int(ctypes.get_last_error())
            failed.append((label, err))

        used_fallback = bool(registered and active_label != self._primary_label)
        failed_summary = ", ".join(f"{lbl} (err={err})" for lbl, err in failed)
        if registered:
            last_error = ""
            if failed:
                log.warning("RegisterHotKey fallback active: %s (failed: %s)", active_label, failed_summary)
        elif failed:
            last_error = f"Failed to register global kill hotkey: {failed_summary}"
            log.warning("RegisterHotKey failed for all kill hotkeys (%s); waiting for stop", failed_summary)
        else:
            last_error = "No kill hotkeys configured"
            log.warning("RegisterHotKey skipped: %s; waiting for stop", last_error)

        with self._lock:
            self._registered_ok = registered
            self._active_hotkey_label = active_label
            self._used_fallback = used_fallback
            self._failed_hotkeys = failed
            self._last_error = last_error
        self._registered_event.set()
        self._notify_registered(registered, active_label)

        if not registered:
            self._stop_event.wait()
            return

        try:
            while not self._stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:  # 0 == WM_QUIT, -1 == error
                    break
                if msg.message == _WM_HOTKEY and msg.wParam == self._hotkey_id:
                    self.trigger()
        finally:
            try:
                user32.UnregisterHotKey(None, self._hotkey_id)
            except Exception:
                pass
