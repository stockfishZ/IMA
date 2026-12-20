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
import ntpath
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol

from ima.actions.audit import AuditLogger
from ima.actions.policy import ActionPolicy, _is_sensitive_file_path, _is_terminal_window
from ima.models import ActionProposal, ActionResult, ActionType, PermissionTier, WindowInfo
from ima.vision.capture import window_info_from_hwnd

DEFAULT_SHELL_TIMEOUT_SECONDS = 15
DEFAULT_SHELL_OUTPUT_CAP_BYTES = 8 * 1024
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
    "ltspice": "XVIIx64.exe",
}


class ClipboardBusyError(RuntimeError):
    """Raised when the Windows clipboard remains locked after retries."""


class ClipboardBackend(Protocol):
    def snapshot(self) -> Any: ...
    def restore(self, snap: Any) -> None: ...
    def set_text(self, text: str) -> None: ...


class KeyboardBackend(Protocol):
    def send_ctrl_v(self) -> None: ...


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
        _user32_exec().SendInput(4, events, ctypes.sizeof(_INPUT))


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


def _default_open_app(target: str) -> bool:
    """Safely launch a known desktop app or file without shell interpolation."""
    clean = (target or "").strip().strip("\"'")
    if not clean:
        return False
    low = clean.lower()
    mapped = _APP_ALIASES.get(low[:-4] if low.endswith(".exe") else low)
    if mapped:
        exe = shutil.which(mapped) or mapped
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen([exe], stdin=subprocess.DEVNULL, creationflags=creationflags)
            return True
        except OSError:
            pass
    p = Path(clean)
    if p.exists() and sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(str(p))  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    found = shutil.which(clean)
    if found:
        try:
            subprocess.Popen([found], stdin=subprocess.DEVNULL)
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
        sleep_fn: Callable[[float], None] | None = None,
        is_elevated_fn: Callable[[], bool] | None = None,
        open_url_fn: Callable[[str], bool] | None = None,
        open_app_fn: Callable[[str], bool] | None = None,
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
        self._open_app = open_app_fn or _default_open_app
        self.shell_timeout_seconds = shell_timeout_seconds
        self.shell_output_cap_bytes = shell_output_cap_bytes
        self._proc_lock = threading.Lock()
        self._clipboard_lock = threading.Lock()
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

        return ActionResult(ok=False, decision="blocked_policy", error=f"Unknown action: {action}")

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

        self._killed_event.clear()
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
            err = f"Failed to start shell command: {exc}"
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
            if self._killed_event.is_set():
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
                capped = _cap_bytes(out_box[0], self.shell_output_cap_bytes)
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
