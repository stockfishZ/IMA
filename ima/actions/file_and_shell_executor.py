"""File, clipboard, shell, window-focus, and app-launch execution seam for ``ActionExecutor``."""

from __future__ import annotations

import fnmatch
import importlib
import inspect
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ima.actions.desktop_tools import (
    focus_window_by_target,
    grep_files_bounded,
    list_windows_text,
    patch_file_exact,
    read_clipboard_text,
    wait_seconds,
)
from ima.actions.gui_executor import (
    _AnySetEvent,
    _exec_attr,
    _fn_accepts_kwarg,
    _parse_action_json,
    _win_field,
)
from ima.actions.policy import (
    _is_admin_console_exe,
    _is_sensitive_file_path,
)
from ima.actions.shell_session import PersistentPowerShellSession
from ima.models import ActionProposal, ActionResult, PermissionTier
from ima.security.redact import redact_secrets

DEFAULT_FILE_READ_CAP_BYTES = 16 * 1024
_MAX_DIR_ENTRIES = 120
_MAX_SEARCH_HITS = 60
_CLIPBOARD_RESTORE_DELAY_SECONDS = 0.15
_WRITE_FILE_RETRY_ATTEMPTS = 3
_WRITE_FILE_RETRY_DELAY_S = 0.05
_OPEN_APP_DEFAULT_POLL_TIMEOUT_S = 2.5
_OPEN_APP_DEFAULT_POLL_INTERVAL_S = 0.08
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
_SHELL_UNBOUNDED_ROOT_SCAN_CAP_S = 8.0
_PS_RECURSIVE_LIST_RE = re.compile(
    r"\b(?:Get-ChildItem|gci|dir|ls)\b.*\s-Recurse\b",
    re.IGNORECASE | re.DOTALL,
)
_PS_DEPTH_FLAG_RE = re.compile(r"(?:^|\s)-Depth\b", re.IGNORECASE)
_PS_BROAD_ROOT_RE = re.compile(
    r"(?:[a-zA-Z]:\\(?:Users(?:\\[^\\/\s\"']+)?\\?)?|\$env:USERPROFILE|\$HOME|~[/\\]?)(?:\s|\"|'|$)",
    re.IGNORECASE,
)


def _shell_timeout_and_hint(command: str, configured_timeout: float) -> tuple[float, str | None]:
    """Detect unbounded recursive PowerShell scans lacking ``-Depth`` and cap broad root scans."""
    cmd = command or ""
    if _PS_RECURSIVE_LIST_RE.search(cmd) and not _PS_DEPTH_FLAG_RE.search(cmd):
        hint = (
            "Unbounded recursive scan without -Depth detected; "
            "add -Depth 3 or use search_files instead."
        )
        if _PS_BROAD_ROOT_RE.search(cmd):
            return min(float(configured_timeout), _SHELL_UNBOUNDED_ROOT_SCAN_CAP_S), hint
        return float(configured_timeout), hint
    return float(configured_timeout), None


def _unpack_tool_result(res: Any) -> tuple[bool, str, str | None, str | None]:
    """Normalize ``(ok, output, error)``, ``dict``, ``ActionResult``, or ``str`` tool outputs."""
    import json

    if isinstance(res, ActionResult):
        return bool(res.ok), str(res.output or ""), res.error, res.decision
    if isinstance(res, tuple):
        if len(res) == 3:
            ok, out, err = res
            return bool(ok), str(out or ""), (str(err) if err else None), None
        if len(res) == 2:
            ok, msg = res
            ok_b = bool(ok)
            return ok_b, (str(msg or "") if ok_b else ""), (None if ok_b else str(msg or "Action failed")), None
    if isinstance(res, dict):
        err_raw = res.get("error")
        ok_b = bool(res.get("ok", not err_raw))
        out_raw = res.get("output") or res.get("text") or res.get("message")
        if out_raw is None and ok_b:
            out_raw = json.dumps(res, ensure_ascii=False)
        decision_raw = res.get("decision")
        return (
            ok_b,
            str(out_raw or ""),
            (str(err_raw) if err_raw else None),
            (str(decision_raw) if decision_raw else None),
        )
    if isinstance(res, str):
        return True, res, None, None
    ok_attr = getattr(res, "ok", None)
    if isinstance(ok_attr, bool):
        out_attr = getattr(res, "output", "")
        err_attr = getattr(res, "error", None)
        dec_attr = getattr(res, "decision", None)
        return (
            ok_attr,
            str(out_attr or ""),
            (str(err_attr) if err_attr else None),
            (str(dec_attr) if dec_attr else None),
        )
    return bool(res), str(res or ""), None, None


def _call_with_accepted_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only keyword arguments accepted by its signature."""
    filtered = {k: v for k, v in kwargs.items() if v is not None and _fn_accepts_kwarg(fn, k)}
    return fn(*args, **filtered)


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
        for key_name in key_names:
            try:
                with winreg.OpenKey(hive, f"{_APP_PATHS_SUBKEY}\\{key_name}") as sub:
                    found = _read_default_path(sub)
                    if found:
                        return found
            except OSError:
                continue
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
        exact = [path for stem, path in entries if stem == q_low]
        if exact:
            exact.sort(key=lambda p: (len(p), p.lower()))
            return exact[0]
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

    stem = _normalize_app_stem(clean)
    mapped = _APP_ALIASES.get(stem)
    exec_candidates: list[str] = []
    if mapped:
        exec_candidates.append(mapped)
    if clean.lower() not in {c.lower() for c in exec_candidates}:
        exec_candidates.append(clean)

    p = Path(clean)
    has_sep = "\\" in clean or "/" in clean or (len(clean) >= 2 and clean[1] == ":")
    try:
        if p.is_file() or (has_sep and p.exists()):
            return str(p)
    except OSError:
        pass

    lookup_reg = _lookup_app_paths if app_paths_lookup is None else app_paths_lookup
    reg_hit = lookup_reg(exec_candidates)
    if reg_hit:
        return reg_hit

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

    install_hit = _lookup_common_install_dirs(exec_candidates, install_dirs=install_dirs)
    if install_hit:
        return install_hit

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
    resolve_fn = _exec_attr("resolve_windows_app", resolve_windows_app)
    resolved = resolve_fn(clean)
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

    subproc_mod = _exec_attr("subprocess", subprocess)
    creationflags = getattr(subproc_mod, "CREATE_NO_WINDOW", 0)
    try:
        subproc_mod.Popen([resolved], stdin=subproc_mod.DEVNULL, creationflags=creationflags)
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


def _is_transient_write_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in (5, 32, 33)


class FileAndShellExecutorMixin:
    """File, clipboard, PowerShell, window, wait, and app-launch mixin for ``ActionExecutor``."""

    def prewarm_shell_async(self) -> threading.Thread | None:
        """Warm the persistent PowerShell process on a background daemon thread."""
        if not self._use_persistent_shell or self._killed_event.is_set():
            return None
        try:
            if self._is_elevated():
                return None
        except Exception:
            return None

        def _warm() -> None:
            try:
                session = self._get_shell_session()
                ensure = getattr(session, "_ensure_started", None)
                if callable(ensure):
                    ensure()
            except Exception:
                pass

        t = threading.Thread(target=_warm, daemon=True, name="ima-shell-prewarm")
        t.start()
        return t

    def _execute_paste(self, proposal: ActionProposal, tier: PermissionTier, session_id: str) -> ActionResult:
        clipboard_busy_cls = _exec_attr("ClipboardBusyError", RuntimeError)
        target = proposal.target_window
        assert target is not None
        actual = self._verify_fg(target)
        err = self._verify_safe_actual_window(proposal, actual, tier, session_id)
        if err is not None:
            return err

        clipboard_error: str | None = None
        window_err: ActionResult | None = None
        restore_delay = float(_exec_attr("_CLIPBOARD_RESTORE_DELAY_SECONDS", _CLIPBOARD_RESTORE_DELAY_SECONDS))
        with self._clipboard_lock:
            prior_clip = self._clipboard.snapshot()
            try:
                self._clipboard.set_text(proposal.payload)
                actual_before_key = self._verify_fg(target)
                window_err = self._verify_safe_actual_window(proposal, actual_before_key, tier, session_id)
                if window_err is None:
                    self._keyboard.send_ctrl_v()
                    self._sleep(restore_delay)
            except clipboard_busy_cls as exc:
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

        subproc_mod = _exec_attr("subprocess", subprocess)
        orig_popen = _exec_attr("_ORIGINAL_POPEN", subprocess.Popen)
        # Tests monkeypatch subprocess.Popen to observe the cold spawn path.
        if self._use_persistent_shell and subproc_mod.Popen is orig_popen:
            return self._execute_shell_persistent(proposal, tier, session_id)

        creationflags = getattr(subproc_mod, "CREATE_NO_WINDOW", 0)
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", proposal.payload]
        try:
            proc = subproc_mod.Popen(
                cmd,
                cwd=proposal.working_dir,
                stdin=subproc_mod.DEVNULL,
                stdout=subproc_mod.PIPE,
                stderr=subproc_mod.STDOUT,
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

        eff_timeout, timeout_hint = _shell_timeout_and_hint(proposal.payload, self.shell_timeout_seconds)
        try:
            try:
                proc.wait(timeout=eff_timeout)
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
                timeout_err = f"Command timed out after {eff_timeout}s"
                if timeout_hint:
                    timeout_err = f"{timeout_err}. {timeout_hint}"
                return ActionResult(
                    ok=False,
                    decision="timeout",
                    output=capped,
                    error=timeout_err,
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
            session_cls = _exec_attr("PersistentPowerShellSession", PersistentPowerShellSession)
            with self._proc_lock:
                if self._shell_session is None:
                    self._shell_session = session_cls(output_cap_bytes=self.shell_output_cap_bytes)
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
        eff_timeout, timeout_hint = _shell_timeout_and_hint(proposal.payload, self.shell_timeout_seconds)
        try:
            rc, out_text, err_text, timed_out = session.run(
                proposal.payload,
                working_dir=proposal.working_dir,
                timeout_s=eff_timeout,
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
            timeout_err = f"Command timed out after {eff_timeout}s"
            if timeout_hint:
                timeout_err = f"{timeout_err}. {timeout_hint}"
            return ActionResult(
                ok=False,
                decision="timeout",
                output=capped,
                error=timeout_err,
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
        list_fn = _exec_attr("list_windows_text", list_windows_text)
        try:
            output = redact_secrets(list_fn(max_windows=max_windows))
        except Exception as exc:
            err = redact_secrets(f"Failed to list windows: {exc}")
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="list_failed"
            )
            return ActionResult(ok=False, decision="auto_read", error=err)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="auto_read", result_status="ok")
        return ActionResult(ok=True, decision="auto_read", output=output)

    def _fetch_zorder_windows(self, max_windows: int = 64) -> list[Any] | None:
        if self._list_windows_fn is not None:
            try:
                return list(self._list_windows_fn(max_windows=max_windows) or [])
            except TypeError:
                return list(self._list_windows_fn() or [])
            except Exception:
                return None
        try:
            from ima.vision.capture import list_windows_zorder

            return list(list_windows_zorder(max_windows=max_windows) or [])
        except Exception:
            return None

    def _focus_precheck(
        self, target: Any, *, prefetched_windows: Sequence[Any] | None = None
    ) -> tuple[str, str] | None:
        if isinstance(target, bool):
            return None
        if isinstance(target, int):
            pass
        elif not str(target).strip():
            return None
        windows = list(prefetched_windows) if prefetched_windows is not None else self._fetch_zorder_windows(64)
        if not windows:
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

        prefetched = self._fetch_zorder_windows(64)
        pre = self._focus_precheck(target, prefetched_windows=prefetched)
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

        focus_fn = _exec_attr("focus_window_by_target", focus_window_by_target)
        try:
            call_kwargs: dict[str, Any] = {}
            if prefetched is not None:
                if _fn_accepts_kwarg(focus_fn, "windows"):
                    call_kwargs["windows"] = prefetched
                elif _fn_accepts_kwarg(focus_fn, "windows_fn"):
                    call_kwargs["windows_fn"] = lambda max_windows=64: prefetched[:max_windows]
            if focus_fn is focus_window_by_target and _fn_accepts_kwarg(focus_fn, "focus_fn"):
                from ima.actions import desktop_tools as dt_mod

                hardened = getattr(dt_mod, "focus_window_hardened", None)
                if callable(hardened):
                    call_kwargs["focus_fn"] = hardened
            ok, output, error = focus_fn(target, **call_kwargs)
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
        data = (proposal.payload or "").encode("utf-8")
        tmp = target.with_name(f".{target.name}.ima.tmp.{os.getpid()}")
        last_exc: OSError | None = None
        for attempt in range(_WRITE_FILE_RETRY_ATTEMPTS):
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(data)
                os.replace(tmp, target)
                last_exc = None
                break
            except OSError as exc:
                last_exc = exc
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt + 1 < _WRITE_FILE_RETRY_ATTEMPTS and _is_transient_write_error(exc):
                    self._sleep(_WRITE_FILE_RETRY_DELAY_S)
                    continue
                break
        if last_exc is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            err = f"Failed to write {target}: {last_exc}"
            self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="write_error")
            return ActionResult(ok=False, decision="approved", error=err)
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=f"Wrote {len(data)} bytes to {target}")

    def _execute_open_app(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        target = (proposal.payload or "").strip()
        should_poll = (
            self._open_app_poll_timeout_s > 0.0
            and (self._list_windows_fn is not None or self._open_app is _default_open_app)
        )
        before_hwnds: set[int] = set()
        if should_poll:
            before = self._fetch_zorder_windows(32) or []
            before_hwnds = {int(_win_field(w, "hwnd", 0) or 0) for w in before if _win_field(w, "hwnd", 0)}

        try:
            opened = bool(self._open_app(target))
            err_msg = None if opened else f"Could not find or launch {target!r}"
        except Exception as exc:
            opened = False
            err_msg = f"Failed to launch {target!r}: {exc}"

        new_win_note = ""
        if opened and should_poll:
            cancel = _AnySetEvent(abort_event, self._abort_event, self._killed_event)
            deadline = time.monotonic() + float(self._open_app_poll_timeout_s)
            interval = max(0.01, float(self._open_app_poll_interval_s))
            max_iters = max(1, int(self._open_app_poll_timeout_s / interval) + 1)
            for _ in range(max_iters):
                if cancel.is_set():
                    break
                after = self._fetch_zorder_windows(32) or []
                appeared = [
                    w for w in after
                    if int(_win_field(w, "hwnd", 0) or 0) not in before_hwnds
                    and int(_win_field(w, "hwnd", 0) or 0) > 0
                ]
                if appeared:
                    win0 = appeared[0]
                    nhwnd = int(_win_field(win0, "hwnd", 0) or 0)
                    ntitle = str(_win_field(win0, "title", "") or "")
                    new_win_note = f' (hwnd={nhwnd} "{ntitle}")' if ntitle else f" (hwnd={nhwnd})"
                    break
                if time.monotonic() >= deadline:
                    break
                self._sleep(interval)

        status = "ok" if opened else "open_failed"
        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status=status)
        return ActionResult(
            ok=opened,
            decision="approved",
            output=f"Opened {target}{new_win_note}" if opened else "",
            error=err_msg,
        )

    def _execute_window_control(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        op = str(data.get("op") or data.get("operation") or data.get("action") or "").strip().lower()
        if not op and not data:
            op = (proposal.payload or "").strip().lower()
        if not op:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(ok=False, decision="invalid_payload", error="window_control requires op")

        target_raw = data.get("target") or data.get("window") or data.get("process_name") or data.get("title")
        target = str(target_raw).strip() if target_raw not in (None, "") else None
        raw_hwnd = data.get("hwnd")
        hwnd: int | None = None
        if raw_hwnd not in (None, "") and not isinstance(raw_hwnd, bool):
            try:
                hwnd = int(raw_hwnd)
            except (TypeError, ValueError):
                hwnd = None
        if hwnd is None and target is None and proposal.target_window is not None:
            hwnd = int(proposal.target_window.hwnd)

        precheck_target: Any = target if target is not None else hwnd
        if precheck_target is not None:
            pre = self._focus_precheck(precheck_target)
            if pre is not None:
                decision_code, reason = pre
                audit_decision = "blocked_policy" if decision_code == "blocked_uipi" else decision_code
                audit_status = "blocked_uipi" if decision_code == "blocked_uipi" else (reason or decision_code)
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision=audit_decision,
                    result_status=audit_status,
                )
                return ActionResult(ok=False, decision=decision_code, error=redact_secrets(reason or decision_code))

        from ima.actions import desktop_tools as dt_mod

        fn = _exec_attr("window_control_action", getattr(dt_mod, "window_control_action", None))
        if not callable(fn):
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="unavailable"
            )
            return ActionResult(
                ok=False,
                decision="approved",
                error="window_control_action is not available in ima.actions.desktop_tools",
            )
        try:
            raw_res = _call_with_accepted_kwargs(fn, op, target=target, hwnd=hwnd)
            ok, output, error, explicit_dec = _unpack_tool_result(raw_res)
        except Exception as exc:
            ok, output, error, explicit_dec = False, "", f"window_control failed: {exc}", None
        res_decision = explicit_dec or "approved"
        audit_decision = (
            res_decision
            if res_decision in ("auto_read", "approved", "cancelled", "blocked_policy", "blocked_privacy", "killed_f12")
            else "approved"
        )
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=tier,
            decision=audit_decision,
            result_status="ok" if ok else "window_control_failed",
        )
        return ActionResult(
            ok=ok,
            decision=res_decision,
            output=redact_secrets(output),
            error=redact_secrets(error) if error else None,
        )

    def _run_browser_cdp_call(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        fn_name: str,
        default_decision: str,
        pos_args: tuple[Any, ...] = (),
        kw_args: dict[str, Any] | None = None,
    ) -> ActionResult:
        try:
            cdp_mod = importlib.import_module("ima.actions.browser_cdp")
        except ImportError as exc:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision=default_decision, result_status="cdp_unavailable"
            )
            return ActionResult(
                ok=False,
                decision=default_decision,
                error=redact_secrets(f"Browser CDP module unavailable: {exc}"),
            )
        fn = _exec_attr(fn_name, getattr(cdp_mod, fn_name, None))
        if not callable(fn):
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision=default_decision, result_status="cdp_unavailable"
            )
            return ActionResult(
                ok=False,
                decision=default_decision,
                error=f"Browser CDP handler {fn_name!r} is not available",
            )
        try:
            raw_res = _call_with_accepted_kwargs(fn, *pos_args, **(kw_args or {}))
            ok, output, error, explicit_dec = _unpack_tool_result(raw_res)
        except Exception as exc:
            ok, output, error, explicit_dec = False, "", f"{fn_name} failed: {exc}", None

        res_decision = explicit_dec or default_decision
        if not ok and error and explicit_dec is None:
            low_err = error.lower()
            if "privacy" in low_err or "blocked_privacy" in low_err:
                res_decision = "blocked_privacy"
            elif "password" in low_err or "blocked_password" in low_err:
                res_decision = "blocked_password"
        audit_tier = (
            PermissionTier.HARD_BLOCKED
            if res_decision in ("blocked_privacy", "blocked_password", "blocked_policy")
            else tier
        )
        if res_decision == "blocked_password":
            audit_decision = "blocked_privacy"
            audit_status = "blocked_password"
        elif res_decision in ("auto_read", "approved", "cancelled", "blocked_policy", "blocked_privacy", "killed_f12"):
            audit_decision = res_decision
            audit_status = "ok" if ok else f"{fn_name}_failed"
        else:
            audit_decision = default_decision
            audit_status = "ok" if ok else res_decision
        self._audit_entry(
            proposal,
            session_id=session_id,
            tier=audit_tier,
            decision=audit_decision,
            result_status=audit_status,
        )
        return ActionResult(
            ok=ok,
            decision=res_decision,
            output=redact_secrets(output),
            error=redact_secrets(error) if error else None,
        )

    @staticmethod
    def _parse_optional_port(data: dict[str, Any]) -> int | None:
        raw_port = data.get("port")
        if raw_port in (None, "") or isinstance(raw_port, bool):
            return None
        try:
            return int(raw_port)
        except (TypeError, ValueError):
            return None

    def _execute_browser_tabs(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        action = str(data.get("action") or data.get("op") or "").strip().lower()
        if not action:
            action = (proposal.payload or "").strip().lower() if not data else "list"
        if not action:
            action = "list"
        default_decision = "auto_read" if action == "list" else "approved"
        kw: dict[str, Any] = {
            "action": action,
            "tab_id": data.get("tab_id"),
            "url": data.get("url"),
            "port": self._parse_optional_port(data),
        }
        return self._run_browser_cdp_call(
            proposal,
            tier,
            session_id,
            fn_name="browser_tabs",
            default_decision=default_decision,
            kw_args=kw,
        )

    def _execute_browser_navigate(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        url = str(data.get("url") or "").strip() if data else (proposal.payload or "").strip()
        if not url:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(ok=False, decision="invalid_payload", error="browser_navigate requires url")
        kw: dict[str, Any] = {
            "tab_id": data.get("tab_id"),
            "port": self._parse_optional_port(data),
        }
        return self._run_browser_cdp_call(
            proposal,
            tier,
            session_id,
            fn_name="browser_navigate",
            default_decision="approved",
            pos_args=(url,),
            kw_args=kw,
        )

    def _execute_browser_read_dom(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        kw: dict[str, Any] = {
            "tab_id": data.get("tab_id"),
            "port": self._parse_optional_port(data),
        }
        for key in ("max_elements", "max_text_chars"):
            if data.get(key) is not None and not isinstance(data.get(key), bool):
                try:
                    kw[key] = int(data[key])
                except (TypeError, ValueError):
                    pass
        return self._run_browser_cdp_call(
            proposal,
            tier,
            session_id,
            fn_name="browser_read_dom",
            default_decision="auto_read",
            kw_args=kw,
        )

    def _execute_browser_act(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str
    ) -> ActionResult:
        data = _parse_action_json(proposal.payload)
        act = str(data.get("action") or data.get("op") or "").strip().lower()
        selector_or_id = str(
            data.get("selector_or_id")
            or data.get("selector")
            or data.get("element_id")
            or data.get("target")
            or ""
        ).strip()
        if not act or not selector_or_id:
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
            )
            return ActionResult(
                ok=False,
                decision="invalid_payload",
                error="browser_act requires action and selector_or_id",
            )
        kw: dict[str, Any] = {
            "value": str(data.get("value") or ""),
            "tab_id": data.get("tab_id"),
            "port": self._parse_optional_port(data),
        }
        return self._run_browser_cdp_call(
            proposal,
            tier,
            session_id,
            fn_name="browser_act",
            default_decision="approved",
            pos_args=(act, selector_or_id),
            kw_args=kw,
        )
