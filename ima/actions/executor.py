"""Safe action executor facade (PSD 5.2):
- Re-evaluates ActionPolicy locally (never trusts caller/model state).
- TOCTOU HWND + process_name verification before Ctrl+V paste, with non-text-safe clipboard save/restore.
- Non-elevated bounded shell execution (15 s default timeout, 8 KB stdout+stderr cap, killable process tree).
- Every outcome is written to AuditLogger.
"""

from __future__ import annotations

import ctypes
import functools
import ntpath
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from ctypes import wintypes
from typing import Any, Protocol

from ima.actions.audit import AuditLogger
from ima.actions.desktop_tools import (
    execute_read_screen_text,
    focus_window_by_target,
    format_click_echo,
    grep_files_bounded,
    list_windows_text,
    patch_file_exact,
    read_clipboard_text,
    wait_seconds,
)
from ima.actions.file_and_shell_executor import (
    DEFAULT_FILE_READ_CAP_BYTES,
    FileAndShellExecutorMixin,
    _APP_ALIASES,
    _APP_INDEX_CACHE,
    _APP_INDEX_LOCK,
    _APP_INDEX_TTL_SECONDS,
    _APP_PATHS_SUBKEY,
    _CLIPBOARD_RESTORE_DELAY_SECONDS,
    _COMMON_INSTALL_PATHS,
    _MAX_DIR_ENTRIES,
    _MAX_SEARCH_HITS,
    _OPEN_APP_DEFAULT_POLL_INTERVAL_S,
    _OPEN_APP_DEFAULT_POLL_TIMEOUT_S,
    _SKIP_SEARCH_DIRS,
    _SKIP_SHORTCUT_TOKENS,
    _cap_bytes,
    _default_open_app,
    _kill_process_tree,
    _lookup_app_paths,
    _lookup_common_install_dirs,
    _lookup_start_menu_shortcut,
    _match_window_for_target,
    _read_bounded_stream,
    clear_app_index_cache,
    resolve_windows_app,
)
from ima.actions.gui_executor import (
    GuiExecutorMixin,
    _AnySetEvent,
    _DefaultPointerBackend,
    _DefaultUiaActionBackend,
    _default_is_uipi_blocked,
    _default_own_window,
    _default_password_check,
    _default_window_info,
    _default_window_owner,
    _default_window_pid,
    _default_window_root_at_point,
    _is_send_input_error,
    _matches_target,
    _parse_action_json,
    _parse_int_coord,
    _parse_rect,
    _win_field,
)
from ima.actions.input_win32 import IMA_EVENT_TAG
from ima.actions.policy import (
    ActionPolicy,
    _GUI_ACTIONS,
)
from ima.actions.shell_session import PersistentPowerShellSession
from ima.models import ActionProposal, ActionResult, ActionType, PermissionTier, WindowInfo
from ima.vision.capture import window_info_from_hwnd

DEFAULT_SHELL_TIMEOUT_SECONDS = 15
DEFAULT_SHELL_OUTPUT_CAP_BYTES = 8 * 1024
_ORIGINAL_POPEN = subprocess.Popen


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


class _Win32Clipboard:
    """Best-effort Win32 text clipboard snapshot/restore without wiping non-text data."""

    def __init__(self, *, win32clipboard_mod: Any = None, win32con_mod: Any = None) -> None:
        self._win32clipboard_mod = win32clipboard_mod
        self._win32con_mod = win32con_mod
        self._snapshot_had_non_text = False

    def _mods(self) -> tuple[Any, Any]:
        if self._win32clipboard_mod is not None and self._win32con_mod is not None:
            return (self._win32clipboard_mod, self._win32con_mod)
        import win32clipboard
        import win32con

        return (win32clipboard, win32con)

    @staticmethod
    def _has_non_text_formats(win32clipboard: Any, win32con: Any) -> bool:
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return False
            enum_fn = getattr(win32clipboard, "EnumClipboardFormats", None)
            if callable(enum_fn):
                return bool(enum_fn(0))
        except Exception:
            pass
        return False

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
        if sys.platform != "win32" and self._win32clipboard_mod is None:
            return None
        win32clipboard, win32con = self._mods()

        if not self._open_with_retry(win32clipboard, raise_on_fail=False):
            return None
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                self._snapshot_had_non_text = False
                return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            self._snapshot_had_non_text = self._has_non_text_formats(win32clipboard, win32con)
            return None
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

    def set_text(self, text: str) -> None:
        if sys.platform != "win32" and self._win32clipboard_mod is None:
            return
        win32clipboard, win32con = self._mods()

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
        if sys.platform != "win32" and self._win32clipboard_mod is None:
            return
        win32clipboard, win32con = self._mods()

        # Never wipe clipboard when non-text data (images/files) was originally present.
        if snap is None and self._snapshot_had_non_text:
            self._snapshot_had_non_text = False
            return

        if not self._open_with_retry(win32clipboard, raise_on_fail=False):
            return
        try:
            if snap is None:
                if self._has_non_text_formats(win32clipboard, win32con):
                    return
                win32clipboard.EmptyClipboard()
                return
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, snap)
        finally:
            self._snapshot_had_non_text = False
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
    """Synthesizes Ctrl+V via Win32 SendInput stamped with ``IMA_EVENT_TAG``."""

    def send_ctrl_v(self) -> None:
        if sys.platform != "win32":
            return
        INPUT_KEYBOARD = 1
        VK_CONTROL = 0x11
        VK_V = 0x56
        KEYEVENTF_KEYUP = 0x0002
        events = (_INPUT * 4)(
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL, dwExtraInfo=IMA_EVENT_TAG))),
            _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_V, dwExtraInfo=IMA_EVENT_TAG))),
            _INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_V, dwFlags=KEYEVENTF_KEYUP, dwExtraInfo=IMA_EVENT_TAG)),
            ),
            _INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL, dwFlags=KEYEVENTF_KEYUP, dwExtraInfo=IMA_EVENT_TAG)),
            ),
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


class ActionExecutor(GuiExecutorMixin, FileAndShellExecutorMixin):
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
        window_pid_fn: Callable[[int], int] | None = None,
        window_owner_fn: Callable[[int], int] | None = None,
        window_info_fn: Callable[[int], WindowInfo | None] | None = None,
        ui_delta_check_fn: Callable[[int | None, tuple[int, int] | None], Any] | None = None,
        foreground_hwnd_fn: Callable[[], int] | None = None,
        focus_hwnd_fn: Callable[[int], bool] | None = None,
        list_windows_fn: Callable[..., Sequence[Any]] | None = None,
        open_app_poll_timeout_s: float = _OPEN_APP_DEFAULT_POLL_TIMEOUT_S,
        open_app_poll_interval_s: float = _OPEN_APP_DEFAULT_POLL_INTERVAL_S,
        fast_clipboard_type: bool | None = None,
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
        self._window_pid = window_pid_fn or _default_window_pid
        self._window_owner = window_owner_fn or _default_window_owner
        self._window_info = window_info_fn or _default_window_info
        self._ui_delta_check = ui_delta_check_fn
        self._foreground_hwnd_fn = foreground_hwnd_fn
        self._focus_hwnd_fn = focus_hwnd_fn
        self._list_windows_fn = list_windows_fn
        self._open_app_poll_timeout_s = max(0.0, float(open_app_poll_timeout_s))
        self._open_app_poll_interval_s = max(0.005, float(open_app_poll_interval_s))
        self._fast_clipboard_type = fast_clipboard_type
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

    def set_abort_event(self, event: threading.Event | None) -> None:
        """Bind or clear the active turn's abort event for subsequent tool executions."""
        self._abort_event = event

    def _active_abort_event(self, abort_event: threading.Event | None = None) -> _AnySetEvent:
        return _AnySetEvent(abort_event, self._abort_event, self._killed_event)

    def _aborted_result(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        output: str = "",
    ) -> ActionResult:
        self._audit_entry(
            proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
        )
        return ActionResult(
            ok=False,
            decision="killed",
            output=output,
            error="Aborted by kill switch or user takeover",
        )

    def _terminate_active_shell_process(self) -> None:
        with self._proc_lock:
            proc = self._active_proc
            session = self._shell_session
        if proc is not None:
            _kill_process_tree(proc)
        if session is not None:
            try:
                session.kill_active()
            except Exception:
                pass

    def _execute_shell_with_abort(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        cancel = self._active_abort_event(abort_event)
        if cancel.is_set():
            return self._aborted_result(proposal, tier, session_id)

        watched = [ev for ev in (abort_event, self._abort_event) if ev is not None]
        done = threading.Event()
        aborted_mid_run = threading.Event()
        watcher: threading.Thread | None = None
        if watched:
            def _watch_abort() -> None:
                while not done.is_set():
                    if any(bool(ev.is_set()) for ev in watched):
                        aborted_mid_run.set()
                        self._terminate_active_shell_process()
                        return
                    done.wait(0.025)

            watcher = threading.Thread(
                target=_watch_abort,
                name="ima-shell-abort-watch",
                daemon=True,
            )
            watcher.start()

        try:
            res = self._execute_shell(proposal, tier, session_id)
        finally:
            done.set()
            if watcher is not None:
                watcher.join(timeout=0.5)

        if aborted_mid_run.is_set() or any(bool(ev.is_set()) for ev in watched):
            if res.decision == "killed":
                return res
            return self._aborted_result(proposal, tier, session_id, output=res.output)
        return res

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

    def _execute_read_screen_text(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        capture: Any = None,
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        raw_max = data.get("max_chars")
        try:
            max_chars = max(200, min(16000, int(raw_max))) if raw_max is not None else 4000
        except (TypeError, ValueError):
            max_chars = 4000
        privacy_guard = getattr(self._policy, "_privacy", None)
        res = execute_read_screen_text(
            capture,
            max_chars=max_chars,
            privacy_guard=privacy_guard,
        )
        ok = bool(res.get("ok"))
        err = res.get("error")
        if ok:
            text = str(res.get("text") or "").strip() or "No readable text found on the current screen."
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=tier,
                decision="auto_read",
                result_status="ok",
            )
            return ActionResult(ok=True, decision="auto_read", output=text)
        err_msg = str(err or "Failed to read screen text")
        is_privacy = "privacy" in err_msg.lower()
        dec = "blocked_policy" if is_privacy else "approved"
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=PermissionTier.HARD_BLOCKED if is_privacy else tier,
            decision=dec,
            result_status=err_msg,
        )
        return ActionResult(ok=False, decision=dec, error=err_msg)

    def execute(
        self,
        proposal: ActionProposal,
        approved: bool,
        session_id: str = "default",
        *,
        abort_event: threading.Event | None = None,
        capture: Any = None,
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
        cancel = self._active_abort_event(abort_event)
        if action == ActionType.READ_FILE:
            return self._execute_read_file(proposal, decision.tier, session_id)
        if action == ActionType.LIST_DIRECTORY:
            return self._execute_list_directory(proposal, decision.tier, session_id)
        if action == ActionType.SEARCH_FILES:
            return self._execute_search_files(proposal, decision.tier, session_id)
        if action == ActionType.WRITE_FILE:
            return self._execute_write_file(proposal, decision.tier, session_id)
        if action == ActionType.OPEN_APP:
            if cancel.is_set():
                return self._aborted_result(proposal, decision.tier, session_id)
            return self._execute_open_app(proposal, decision.tier, session_id, abort_event=abort_event)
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
            return self._execute_shell_with_abort(
                proposal, decision.tier, session_id, abort_event=abort_event
            )
        if action == ActionType.LIST_WINDOWS:
            return self._execute_list_windows(proposal, decision.tier, session_id)
        if action == ActionType.FOCUS_WINDOW:
            return self._execute_focus_window(proposal, decision.tier, session_id)
        if action == ActionType.READ_CLIPBOARD:
            return self._execute_read_clipboard(proposal, decision.tier, session_id)
        if action == ActionType.READ_SCREEN_TEXT:
            return self._execute_read_screen_text(proposal, decision.tier, session_id, capture=capture)
        if action == ActionType.WAIT:
            return self._execute_wait(proposal, decision.tier, session_id, abort_event=abort_event)
        if action == ActionType.PATCH_FILE:
            return self._execute_patch_file(proposal, decision.tier, session_id)
        if action == ActionType.GREP_FILES:
            return self._execute_grep_files(proposal, decision.tier, session_id)
        action_val = action.value if hasattr(action, "value") else str(action)
        if action_val == "window_control":
            if cancel.is_set():
                return self._aborted_result(proposal, decision.tier, session_id)
            res = self._execute_window_control(proposal, decision.tier, session_id)
            if cancel.is_set() and res.decision != "killed":
                return self._aborted_result(proposal, decision.tier, session_id, output=res.output)
            return res
        if action_val in ("browser_tabs", "browser_navigate", "browser_read_dom", "browser_act"):
            if cancel.is_set():
                return self._aborted_result(proposal, decision.tier, session_id)
            if action_val == "browser_tabs":
                res = self._execute_browser_tabs(proposal, decision.tier, session_id)
            elif action_val == "browser_navigate":
                res = self._execute_browser_navigate(proposal, decision.tier, session_id)
            elif action_val == "browser_read_dom":
                res = self._execute_browser_read_dom(proposal, decision.tier, session_id)
            else:
                res = self._execute_browser_act(proposal, decision.tier, session_id)
            if cancel.is_set() and res.decision != "killed":
                return self._aborted_result(proposal, decision.tier, session_id, output=res.output)
            return res
        if action in _GUI_ACTIONS:
            if cancel.is_set():
                return self._aborted_result(proposal, decision.tier, session_id)
            return self._execute_gui(proposal, decision.tier, session_id, abort_event=abort_event)

        return ActionResult(ok=False, decision="blocked_policy", error=f"Unknown action: {action}")


__all__ = [
    "ActionExecutor",
    "ClipboardBackend",
    "ClipboardBusyError",
    "DEFAULT_FILE_READ_CAP_BYTES",
    "DEFAULT_SHELL_OUTPUT_CAP_BYTES",
    "DEFAULT_SHELL_TIMEOUT_SECONDS",
    "KeyboardBackend",
    "PointerBackend",
    "UiaActionBackend",
    "clear_app_index_cache",
    "resolve_windows_app",
]
