"""Persistent PowerShell session for stateful shell execution.

Shortcut: one local PowerShell process per session with no shell-level sandbox; caller policy owns safety.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable

from ima.security.redact import redact_secrets

DEFAULT_SHELL_TIMEOUT_SECONDS = 15.0
DEFAULT_SHELL_OUTPUT_CAP_BYTES = 8 * 1024
_SCAN_WINDOW = 1024
_ENCODING_INIT = (
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "[Console]::InputEncoding = [Console]::OutputEncoding; "
    "$OutputEncoding = [Console]::OutputEncoding; "
    "$env:GIT_TERMINAL_PROMPT = '0'; "
    "$env:GCM_INTERACTIVE = 'never'"
)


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


def _strip_sentinel(text: str, token: str) -> str:
    idx = text.find(token)
    if idx >= 0:
        text = text[:idx]
    return text.rstrip("\r\n")


class PersistentPowerShellSession:
    """A lazily-started, state-preserving PowerShell process."""

    def __init__(
        self,
        *,
        executable: str = "powershell.exe",
        startup_timeout_s: float = 10.0,
        output_cap_bytes: int = DEFAULT_SHELL_OUTPUT_CAP_BYTES,
        kill_tree_fn: Callable[[subprocess.Popen[bytes]], None] | None = None,
    ) -> None:
        self._executable = executable
        self._startup_timeout_s = startup_timeout_s
        self._output_cap_bytes = output_cap_bytes
        self._capture_limit = output_cap_bytes + 1
        self._kill_tree_fn = kill_tree_fn or _kill_process_tree
        self._run_lock = threading.Lock()
        self._cond = threading.Condition()
        self._proc: subprocess.Popen[bytes] | None = None
        self._generation = 0
        self._kill_gen = 0
        self._ack_kill_gen = 0
        self._in_flight = False
        self._out_buf = bytearray()
        self._err_buf = bytearray()
        self._out_scan = b""
        self._err_scan = b""
        self._out_code: int | None = None
        self._err_seen = False
        self._out_eof = False
        self._err_eof = False
        self._out_pat: re.Pattern[bytes] | None = None
        self._err_pat: re.Pattern[bytes] | None = None

    def run(
        self,
        command: str,
        *,
        working_dir: str | None = None,
        timeout_s: float = DEFAULT_SHELL_TIMEOUT_SECONDS,
    ) -> tuple[int, str, str, bool]:
        with self._run_lock:
            with self._cond:
                self._in_flight = True
                kill_gen = self._kill_gen
                self._ack_kill_gen = kill_gen
            try:
                try:
                    proc = self._ensure_started()
                except OSError as exc:
                    return 1, "", redact_secrets(f"Failed to start PowerShell session: {exc}"), False

                uid = uuid.uuid4().hex
                out_token = f"__IMA_DONE_{uid}__"
                err_token = f"__IMA_ERR_DONE_{uid}__"
                with self._cond:
                    if self._kill_gen != kill_gen:
                        self._ack_kill_gen = self._kill_gen
                        pre_aborted = True
                        gen = 0
                    else:
                        pre_aborted = False
                        gen = self._generation
                        self._out_buf = bytearray()
                        self._err_buf = bytearray()
                        self._out_scan = b""
                        self._err_scan = b""
                        self._out_code = None
                        self._err_seen = False
                        self._out_eof = False
                        self._err_eof = False
                        self._out_pat = re.compile(
                            rb"(?:^|[\r\n])" + re.escape(out_token.encode()) + rb":(-?\d+)\r?\n"
                        )
                        self._err_pat = re.compile(
                            rb"(?:^|[\r\n])" + re.escape(err_token.encode()) + rb"\r?\n"
                        )
                if pre_aborted:
                    self._abort_process(proc)
                    return 1, "", "", False

                line = self._build_wrapped_line(
                    command,
                    out_token,
                    err_token,
                    working_dir=working_dir,
                )
                try:
                    self._write_all(proc, (line + "\n").encode("utf-8"))
                except Exception as exc:
                    with self._cond:
                        if self._kill_gen != kill_gen:
                            self._ack_kill_gen = self._kill_gen
                    self._abort_process(proc)
                    return 1, "", redact_secrets(f"Failed to write to PowerShell session: {exc}"), False

                deadline = time.monotonic() + timeout_s
                timed_out = False
                aborted = False
                with self._cond:
                    while not self._command_finished():
                        if self._kill_gen != kill_gen:
                            self._ack_kill_gen = self._kill_gen
                            aborted = True
                            break
                        if self._proc is not proc or self._generation != gen:
                            aborted = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        self._cond.wait(timeout=min(remaining, 0.1))
                    out_raw = bytes(self._out_buf)
                    err_raw = bytes(self._err_buf)
                    out_code = self._out_code
                    completed = out_code is not None and self._err_seen
                    eof_before_sentinel = self._out_eof and out_code is None

                out_text = _strip_sentinel(_cap_bytes(out_raw, self._output_cap_bytes), out_token)
                err_text = _strip_sentinel(_cap_bytes(err_raw, self._output_cap_bytes), err_token)
                out_text = redact_secrets(out_text)
                err_text = redact_secrets(err_text)
                if timed_out:
                    self._abort_process(proc)
                    return 1, out_text, err_text, True
                if aborted:
                    self._abort_process(proc)
                    return 1, out_text, err_text, False
                if eof_before_sentinel:
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    return_code = proc.returncode if proc.returncode is not None else 0
                    self._abort_process(proc)
                    return int(return_code), out_text, err_text, False
                if not completed:
                    self._abort_process(proc)
                    return 1, out_text, err_text, False
                return int(out_code), out_text, err_text, False
            finally:
                with self._cond:
                    self._in_flight = False
                    self._ack_kill_gen = self._kill_gen

    def kill_active(self) -> None:
        with self._cond:
            proc = self._proc
            self._proc = None
            if self._in_flight:
                self._kill_gen += 1
            self._generation += 1
            self._cond.notify_all()
        if proc is None:
            return
        self._terminate(proc)
        self._close_pipes(proc)

    def close(self) -> None:
        with self._cond:
            proc = self._proc
            self._proc = None
            self._generation += 1
            self._cond.notify_all()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                self._write_all(proc, b"exit\n")
                proc.wait(timeout=min(self._startup_timeout_s, 2.0))
        except Exception:
            pass
        self._terminate(proc)
        self._close_pipes(proc)

    def _ensure_started(self) -> subprocess.Popen[bytes]:
        with self._cond:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                return proc
            if proc is not None:
                self._proc = None
                self._generation += 1
                self._close_pipes(proc)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = {
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0",
                "GCM_INTERACTIVE": "never",
                "PIP_NO_INPUT": "1",
            }
            proc = subprocess.Popen(
                [self._executable, "-NoProfile", "-NonInteractive", "-NoLogo", "-Command", "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                shell=False,
                env=env,
                creationflags=creationflags,
            )
            self._proc = proc
            self._generation += 1
            gen = self._generation
        for stream, is_stdout in ((proc.stdout, True), (proc.stderr, False)):
            threading.Thread(
                target=self._reader_loop,
                args=(stream, is_stdout, proc, gen),
                daemon=True,
                name="ima-shell-session-reader",
            ).start()
        try:
            self._write_all(proc, (_ENCODING_INIT + "\n").encode("ascii"))
        except Exception:
            with self._cond:
                if self._proc is proc:
                    self._proc = None
                    self._generation += 1
            self._terminate(proc)
            self._close_pipes(proc)
            raise OSError("Failed to initialize PowerShell session encoding")
        return proc

    def _reader_loop(self, stream: Any, is_stdout: bool, proc: subprocess.Popen[bytes], gen: int) -> None:
        try:
            fd = stream.fileno()
        except Exception:
            fd = -1
        try:
            while fd >= 0:
                try:
                    chunk = os.read(fd, 4096)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                with self._cond:
                    if gen != self._generation or self._proc is not proc:
                        return
                    if is_stdout:
                        self._append_capped(self._out_buf, chunk)
                        self._out_scan = (self._out_scan + chunk)[-_SCAN_WINDOW:]
                        if self._out_code is None and self._out_pat is not None:
                            match = self._out_pat.search(self._out_scan)
                            if match:
                                self._out_code = int(match.group(1))
                    else:
                        self._append_capped(self._err_buf, chunk)
                        self._err_scan = (self._err_scan + chunk)[-_SCAN_WINDOW:]
                        if not self._err_seen and self._err_pat is not None:
                            if self._err_pat.search(self._err_scan):
                                self._err_seen = True
                    self._cond.notify_all()
        finally:
            with self._cond:
                if gen == self._generation and self._proc is proc:
                    if is_stdout:
                        self._out_eof = True
                    else:
                        self._err_eof = True
                    self._cond.notify_all()

    def _append_capped(self, buf: bytearray, chunk: bytes) -> None:
        remaining = self._capture_limit - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])

    def _command_finished(self) -> bool:
        return (
            (self._out_code is not None and self._err_seen)
            or (self._out_eof and self._err_eof)
            or (self._out_eof and self._out_code is None)
        )

    def _abort_process(self, proc: subprocess.Popen[bytes]) -> None:
        with self._cond:
            if self._proc is not proc:
                return
            self._proc = None
            self._generation += 1
            self._cond.notify_all()
        self._terminate(proc)
        self._close_pipes(proc)

    def _terminate(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        try:
            self._kill_tree_fn(proc)
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def _write_all(proc: subprocess.Popen[bytes], data: bytes) -> None:
        if proc.stdin is None:
            raise OSError("stdin is closed")
        while data:
            written = proc.stdin.write(data)
            if not written:
                raise OSError("short write to PowerShell stdin")
            data = data[written:]
        try:
            proc.stdin.flush()
        except Exception:
            pass

    @staticmethod
    def _close_pipes(proc: subprocess.Popen[bytes]) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:
                pass

    @staticmethod
    def _build_wrapped_line(
        script: str,
        out_token: str,
        err_token: str,
        *,
        working_dir: str | None = None,
    ) -> str:
        encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
        push_prefix = ""
        if working_dir:
            wd_encoded = base64.b64encode(working_dir.encode("utf-8")).decode("ascii")
            push_prefix = (
                f"$__ima_wd=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{wd_encoded}'));"
                "Push-Location -LiteralPath $__ima_wd -ErrorAction Stop;"
                "Remove-Variable __ima_wd -ErrorAction SilentlyContinue;"
                "$__ima_pushed=$true;"
            )
        return (
            f"$__ima_c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}'));"
            "$global:LASTEXITCODE=0;$__ima_ok=$true;$__ima_pushed=$false;"
            "try{"
            f"{push_prefix}"
            f"$__ima_sb=[ScriptBlock]::Create($__ima_c + \"`n`$__ima_ok = `$?\");"
            "Remove-Variable __ima_c -ErrorAction SilentlyContinue;"
            ". $__ima_sb;"
            "}catch{[Console]::Error.WriteLine([string]$_);$__ima_ok=$false}"
            "finally{"
            "$__ima_saved_exit=$LASTEXITCODE;"
            "if($__ima_pushed){Pop-Location -ErrorAction SilentlyContinue};"
            "$global:LASTEXITCODE=$__ima_saved_exit;"
            "Remove-Variable __ima_c,__ima_wd,__ima_sb,__ima_pushed,__ima_saved_exit -ErrorAction SilentlyContinue"
            "};"
            "if(-not $__ima_ok){$__ima_exit=if($LASTEXITCODE -ne 0){[int]$LASTEXITCODE}else{1}}"
            "elseif($LASTEXITCODE -ne 0){$__ima_exit=[int]$LASTEXITCODE}else{$__ima_exit=0};"
            "[Console]::Out.WriteLine('');"
            f"[Console]::Out.WriteLine('{out_token}:' + $__ima_exit);"
            "[Console]::Error.WriteLine('');"
            f"[Console]::Error.WriteLine('{err_token}')"
        )
