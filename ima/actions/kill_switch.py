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
from collections.abc import Callable
from ctypes import wintypes

from ima.actions.audit import AuditLogger
from ima.models import PermissionTier

log = logging.getLogger(__name__)

VK_F12 = 0x7B
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_PM_NOREMOVE = 0x0000
_MOD_NOREPEAT = 0x4000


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
    ) -> None:
        self._on_kill = on_kill
        self._audit = audit
        self._session_id = session_id
        self._vk = hotkey_vk
        self._hotkey_id = hotkey_id

        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop_event = threading.Event()
        self._registered_event = threading.Event()
        self._registered_ok = False
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        t = self._thread
        return bool(t is not None and t.is_alive())

    @property
    def registered(self) -> bool:
        return self._registered_ok

    def trigger(self) -> None:
        """Execute kill callback safely and write a ``killed_f12`` audit entry."""
        try:
            self._on_kill()
        except Exception:
            log.exception("KillSwitch callback raised an exception")
        if self._audit is not None:
            try:
                self._audit.record(
                    self._audit.make_record(
                        session_id=self._session_id,
                        tier=PermissionTier.READ_ONLY,
                        action_type="kill_switch_f12",
                        decision="killed_f12",
                        payload="F12 hardware kill switch triggered",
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

    def _run_loop(self) -> None:
        if sys.platform != "win32":
            self._registered_event.set()
            self._stop_event.wait()
            return

        user32 = _user32_hotkey()
        kernel32 = _kernel32_hotkey()

        msg = wintypes.MSG()
        # Force message queue creation before publishing _thread_id or registering hotkey.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_NOREMOVE)
        self._thread_id = int(kernel32.GetCurrentThreadId())

        registered = bool(user32.RegisterHotKey(None, self._hotkey_id, _MOD_NOREPEAT, self._vk))
        if not registered:
            # Retry without MOD_NOREPEAT for environments that reject it
            registered = bool(user32.RegisterHotKey(None, self._hotkey_id, 0, self._vk))
        self._registered_ok = registered
        self._registered_event.set()

        if not registered:
            log.warning("RegisterHotKey(F12) failed (err=%s); waiting for stop", ctypes.get_last_error())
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
