"""Safe action executor (PSD 5.2):
- Re-evaluates ActionPolicy locally (never trusts caller/model state).
- TOCTOU HWND + process_name verification before Ctrl+V paste, with clipboard save/restore.
- Non-elevated bounded shell execution (15 s default timeout, 8 KB stdout+stderr cap, killable process tree).
- Every outcome is written to AuditLogger.
"""

from __future__ import annotations

import ctypes
import ntpath
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from typing import Any, Protocol

from ima.actions.audit import AuditLogger
from ima.actions.policy import ActionPolicy
from ima.models import ActionProposal, ActionResult, ActionType, PermissionTier, WindowInfo
from ima.vision.capture import window_info_from_hwnd

DEFAULT_SHELL_TIMEOUT_SECONDS = 15
DEFAULT_SHELL_OUTPUT_CAP_BYTES = 8 * 1024
_CLIPBOARD_RESTORE_DELAY_SECONDS = 0.15


class ClipboardBackend(Protocol):
    def snapshot(self) -> Any: ...
    def restore(self, snap: Any) -> None: ...
    def set_text(self, text: str) -> None: ...


class KeyboardBackend(Protocol):
    def send_ctrl_v(self) -> None: ...


class _Win32Clipboard:
    """Best-effort Win32 text clipboard snapshot/restore."""

    def snapshot(self) -> str | None:
        if sys.platform != "win32":
            return None
        import win32clipboard
        import win32con

        try:
            win32clipboard.OpenClipboard()
        except Exception:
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

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()

    def restore(self, snap: Any) -> None:
        if sys.platform != "win32":
            return
        import win32clipboard
        import win32con

        try:
            win32clipboard.OpenClipboard()
        except Exception:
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


class _Win32Keyboard:
    """Synthesizes Ctrl+V via Win32 SendInput."""

    def send_ctrl_v(self) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        VK_CONTROL = 0x11
        VK_V = 0x56
        KEYEVENTF_KEYUP = 0x0002
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        user32.keybd_event(VK_V, 0, 0, 0)
        user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def _default_is_elevated() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.WinDLL("shell32").IsUserAnAdmin())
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
        fg_hwnd = win32gui.GetForegroundWindow()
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
    marker = "\n...[truncated at 8KB]"
    head = data[: max(0, cap - len(marker.encode("utf-8")))]
    return head.decode("utf-8", errors="replace") + marker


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
        sleep_fn: Callable[[float], None] | None = None,
        is_elevated_fn: Callable[[], bool] | None = None,
        open_url_fn: Callable[[str], bool] | None = None,
        shell_timeout_seconds: float = DEFAULT_SHELL_TIMEOUT_SECONDS,
        shell_output_cap_bytes: int = DEFAULT_SHELL_OUTPUT_CAP_BYTES,
    ) -> None:
        self._policy = policy
        self._audit = audit
        self._verify_fg = verify_foreground_fn or _default_verify_foreground
        self._clipboard = clipboard or _Win32Clipboard()
        self._keyboard = keyboard or _Win32Keyboard()
        self._sleep = sleep_fn or time.sleep
        self._is_elevated = is_elevated_fn or _default_is_elevated
        self._open_url = open_url_fn or webbrowser.open
        self.shell_timeout_seconds = shell_timeout_seconds
        self.shell_output_cap_bytes = shell_output_cap_bytes
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._killed_event = threading.Event()

    def kill_active(self) -> None:
        """Immediately terminate any active shell child process tree (called by F12 kill switch)."""
        self._killed_event.set()
        with self._proc_lock:
            proc = self._active_proc
        if proc is not None:
            _kill_process_tree(proc)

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

    def execute(self, proposal: ActionProposal, approved: bool, session_id: str = "default") -> ActionResult:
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
        if action == ActionType.PASTE_TO_ACTIVE_WINDOW:
            return self._execute_paste(proposal, decision.tier, session_id)
        if action == ActionType.COPY_TO_CLIPBOARD:
            self._clipboard.set_text(proposal.payload)
            self._audit_entry(
                proposal, session_id=session_id, tier=decision.tier, decision="approved", result_status="ok"
            )
            return ActionResult(ok=True, decision="approved", output="Copied to clipboard")
        if action == ActionType.OPEN_URL:
            opened = bool(self._open_url(proposal.payload))
            status = "ok" if opened else "open_failed"
            self._audit_entry(
                proposal, session_id=session_id, tier=decision.tier, decision="approved", result_status=status
            )
            return ActionResult(
                ok=opened,
                decision="approved",
                output=proposal.payload if opened else "",
                error=None if opened else "Failed to open URL",
            )
        if action == ActionType.RUN_SHELL_COMMAND:
            return self._execute_shell(proposal, decision.tier, session_id)

        return ActionResult(ok=False, decision="blocked_policy", error=f"Unknown action: {action}")

    def _execute_paste(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        target = proposal.target_window
        assert target is not None
        actual = self._verify_fg(target)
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

        prior_clip = self._clipboard.snapshot()
        try:
            self._clipboard.set_text(proposal.payload)
            # Re-verify foreground window immediately before synthesizing Ctrl+V
            actual_before_key = self._verify_fg(target)
            if not _matches_target(actual_before_key, target):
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
                    error="Target window changed before keypress synthesis",
                )
            self._keyboard.send_ctrl_v()
            self._sleep(_CLIPBOARD_RESTORE_DELAY_SECONDS)
        finally:
            self._clipboard.restore(prior_clip)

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

        self._killed_event.clear()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", proposal.payload]
        proc = subprocess.Popen(
            cmd,
            cwd=proposal.working_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            creationflags=creationflags,
        )
        with self._proc_lock:
            self._active_proc = proc

        try:
            try:
                raw_out, _ = proc.communicate(timeout=self.shell_timeout_seconds)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                try:
                    raw_out, _ = proc.communicate(timeout=2)
                except Exception:
                    raw_out = b""
                capped = _cap_bytes(raw_out or b"", self.shell_output_cap_bytes)
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="approved", result_status="timeout"
                )
                return ActionResult(
                    ok=False,
                    decision="timeout",
                    output=capped,
                    error=f"Command timed out after {self.shell_timeout_seconds}s",
                )
        finally:
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None

        capped = _cap_bytes(raw_out or b"", self.shell_output_cap_bytes)
        if self._killed_event.is_set():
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
            error=None if ok else f"Command exited with status {proc.returncode}",
        )
