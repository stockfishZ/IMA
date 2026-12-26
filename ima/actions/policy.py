"""Deterministic 4-tier safety classifier & Tier-3 hard denylist (PSD 5.1-5.2).

Guardrails live strictly in local deterministic Python code:
- Model-supplied ``proposal.tier`` and ``proposal.requires_approval`` are NEVER trusted.
- Tier-3 checks run regardless of casing, quoting, caret/backtick obfuscation, or working directory.
- Terminal targets for ``paste_to_active_window`` are also screened against Tier-3 patterns.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ima.config import ImaSettings
from ima.models import (
    ActionProposal,
    ActionType,
    PermissionTier,
    PolicyDecision,
    WindowInfo,
)
from ima.vision.guide_grammar import asks_for_secret, parse_annotations
from ima.vision.privacy_guard import PrivacyGuard
from ima.rust_bridge import rust_module

MAX_PAYLOAD_CHARS = 65_536

SAFE_AUTO_OPEN_APPS = frozenset(
    {
        "notepad",
        "calc",
        "calculator",
        "explorer",
        "mspaint",
        "paint",
        "code",
        "vscode",
    }
)
_OPEN_APP_META_CHARS = frozenset("&|;`$><\n\r")
_AUTO_OPEN_DISALLOWED_CHARS = frozenset("/\\:\"'%*?")


def _is_safe_auto_open_app(raw_app: str) -> bool:
    """Return True iff ``raw_app`` is a bare allowlisted app name (optional ``.exe``)."""
    rs = rust_module()
    if rs is not None:
        return rs.policy_is_safe_auto_open_app(raw_app or "")
    s = (raw_app or "").strip()
    if not s:
        return False
    if any(ch in _OPEN_APP_META_CHARS or ch in _AUTO_OPEN_DISALLOWED_CHARS or ch.isspace() for ch in s):
        return False
    low = s.lower()
    stem = low[:-4] if low.endswith(".exe") else low
    return stem in SAFE_AUTO_OPEN_APPS

_TERMINAL_PROCESSES = {
    "windowsterminal.exe",
    "wt.exe",
    "powershell.exe",
    "pwsh.exe",
    "powershell_ise.exe",
    "cmd.exe",
    "conhost.exe",
    "conemu64.exe",
    "mintty.exe",
    "bash.exe",
    "git-bash.exe",
    "sh.exe",
    "wsl.exe",
    "alacritty.exe",
    "wezterm-gui.exe",
    "putty.exe",
    "hyper.exe",
    "tabby.exe",
    "python.exe",
}
_IDE_PROCESSES = frozenset({"code.exe", "cursor.exe"})
_BROWSER_PROCESSES = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "arc.exe",
        "opera.exe",
        "vivaldi.exe",
    }
)
_TERMINAL_TITLE_KEYWORDS = (
    "powershell",
    "pwsh",
    "command prompt",
    "cmd.exe",
    "terminal",
    "bash",
    "wsl",
    "console",
    "xterm",
    "shell",
)
_TERMINAL_TITLE_RE = re.compile(
    r"(?:powershell|pwsh|command\s+prompt|cmd\.exe|terminal|bash|wsl|console|xterm|\bshell\b)",
    re.IGNORECASE,
)
_BROWSER_TERMINAL_TITLE_RE = re.compile(
    r"(?:cloud\s+shell|codespaces|jupyter(?:lab)?\s+terminal|web\s+terminal|gitpod|xterm)",
    re.IGNORECASE,
)

# Tier-3 patterns evaluated against normalized (de-obfuscated) command text.
_TIER3_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Windows system directory access",
        re.compile(
            r"(?:[a-z]:[\\/]+windows\b|\\\\\.[\\/]+[a-z]:[\\/]+windows\b|[\\/]mnt[\\/][a-z][\\/]+windows\b"
            r"|%windir%|%systemroot%|\$env:windir|\$env:systemroot|\[environment\]::systemdirectory\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Windows registry modification",
        re.compile(
            r"(?:^|[;&|(\s])(?:reg(?:\.exe)?\s+(?:add|delete|import|restore|load|unload|save|copy)"
            r"|regedit(?:\.exe)?\b"
            r"|(?:set|new|remove|clear|get)-itemproperty\b[^;\n]*\bhk(?:lm|cu|cr|u|cc):?"
            r"|(?:set|new|remove|clear)-item\b[^;\n]*\bhk(?:lm|cu|cr|u|cc):\\"
            r"|\bregistry::hkey_"
            r"|\[microsoft\.win32\.registry\]"
            r"|\bhk(?:lm|cu|cr|u|cc):\\)",
            re.IGNORECASE,
        ),
    ),
    (
        "Disk/partition/boot administration tool",
        re.compile(
            r"(?:^|[;&|(\s])(?:diskpart|bcdedit|format-volume|clear-disk|initialize-disk"
            r"|vssadmin\s+delete\s+shadows|cipher\s+/w:|format(?:\.com|\.exe)?\s+[a-z]:)",
            re.IGNORECASE,
        ),
    ),
    (
        "SSH keys or credential store access",
        re.compile(
            r"(?:[\\/~\s\"']\.ssh(?:[\\/]|$)|\bid_rsa\b|\bid_ed25519\b"
            r"|appData[\\/]local[\\/](?:google[\\/]chrome|microsoft[\\/]edge|braveSoftware|mozilla)[\\/].*(?:cookies|login\s+data|logins\.json|key4\.db)"
            r"|[\\/]user\s+data[\\/][^;\n]*[\\/](?:cookies|login\s+data)"
            r"|\.aws[\\/]credentials\b|\bcmdkey(?:\.exe)?\b"
            r"|(?:^|[;&|(\s])(?:get-childitem|gci|dir|ls)\s+env:(?:[\\/a-z0-9_*?]+)?(?=$|[\s;|&)])"
            r"|\$env:localappdata\b|\bdpapi\b)",
            re.IGNORECASE,
        ),
    ),
    (
        ".env secret file access",
        re.compile(r"(?:^|[\s\"'\\/])\.env(?:\.[a-z0-9_*-]+)?(?=$|[\s\"'\\/;])", re.IGNORECASE),
    ),
    (
        "Privilege elevation attempt",
        re.compile(
            r"(?:^|[;&|(\s])(?:runas(?:\.exe)?|sudo)\b|-verb\s+runas\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Encoded or obfuscated payload execution",
        re.compile(
            r"(?:-(?:ec|enc|enco|encodedcommand)\b|(?:powershell|pwsh)(?:\.exe)?\b[^;\n]*\s-e(?:n)?\b|\[convert\]::frombase64string\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Download-and-execute / pipe-to-shell",
        re.compile(
            r"(?:\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b[^|\n]*\|\s*(?:sh|bash|zsh|pwsh|powershell|cmd|iex|invoke-expression)\b"
            r"|\b(?:iex|invoke-expression)\b[^\n;]*(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring|downloaddata|net\.webclient)"
            r"|\bcertutil(?:\.exe)?\b[^;\n]*-urlcache\b"
            r"|\bbitsadmin(?:\.exe)?\b[^;\n]*/transfer\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Programmatic recursive directory delete or mirror",
        re.compile(
            r"(?:\[system\.io\.directory\]::delete\b|\bshutil\.rmtree\b|\brobocopy(?:\.exe)?\b[^;\n]*/mir\b)",
            re.IGNORECASE,
        ),
    ),
)

_RECURSIVE_DELETE_PS = re.compile(
    r"(?:^|[;&|(\s])(?:remove-item|ri|del|erase|rd|rmdir)\b(?P<rest>[^;&|\n]*)",
    re.IGNORECASE,
)
_RECURSIVE_DELETE_RM = re.compile(
    r"(?:^|[;&|(\s])rm\b(?P<rest>[^;&|\n]*)",
    re.IGNORECASE,
)
_SHELL_WRAPPER = re.compile(
    r"(?:cmd(?:\.exe)?\s+/c|(?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*-(?:command|c)|(?:bash|sh|wsl)(?:\.exe)?\s+-c|python(?:\.exe)?\s+-c)\s+(.+)",
    re.IGNORECASE,
)


def _deobfuscate(cmd: str) -> str:
    """Strip common shell obfuscation (backticks, cmd carets, mid-word quotes) for matching."""
    rs = rust_module()
    if rs is not None:
        return rs.policy_deobfuscate(cmd or "")
    text = (cmd or "").strip()
    text = text.replace('""', "").replace("''", "")
    # Collapse inline quote-splitting like r"e"g or r'e'g inside tokens
    text = re.sub(r'(?<=[A-Za-z0-9_-])["\'](?=[A-Za-z0-9_-])', "", text)
    # Remove cmd carets and PowerShell backtick escapes before letters
    text = re.sub(r"[`^](?=[A-Za-z0-9_.-])", "", text)
    text = re.sub(r"\s+", " ", text)
    return text


def _normalize_win_path(raw: str, base_dir: str | None = None) -> Path | None:
    """Resolve a path strictly without trusting relative/.. traversal or env variables."""
    s = raw.strip().strip("\"'")
    if not s:
        return None
    if "*" in s or "?" in s or "%" in s or "$" in s or "~" in s:
        return None
    # Strip extended-length prefix \\?\
    if s.startswith("\\\\?\\"):
        s = s[4:]
    if s.startswith("\\\\"):  # UNC path
        return None
    try:
        p = Path(s)
        if not p.is_absolute():
            if not base_dir:
                return None
            p = Path(base_dir) / p
        return p.resolve(strict=False)
    except (OSError, ValueError):
        return None


def _is_within_allowed_roots(path: Path, allowed_roots: list[str]) -> bool:
    for root_raw in allowed_roots:
        try:
            root = Path(root_raw).resolve(strict=False)
        except (OSError, ValueError):
            continue
        try:
            if path.is_relative_to(root):
                return True
        except ValueError:
            continue
    return False


def _is_system_path(raw: str) -> bool:
    norm = os.path.normpath(raw.replace("/", "\\").strip()).lower()
    sys_root = os.path.normpath(os.environ.get("SystemRoot", r"C:\Windows")).lower()
    return (
        norm.startswith("c:\\windows")
        or norm.startswith(sys_root)
        or "\\windows\\system32" in norm
        or norm.startswith("\\\\?\\c:\\windows")
        or "\\.ssh" in norm
        or norm.endswith("\\.ssh")
    )


def _tokenize_args(rest: str) -> list[str]:
    try:
        return shlex.split(rest, posix=False)
    except ValueError:
        return rest.split()


def _check_recursive_delete(norm_cmd: str, working_dir: str | None, allowed_roots: list[str]) -> str | None:
    """Return a block reason if ``norm_cmd`` performs a recursive delete outside ``allowed_roots``."""
    candidates: list[tuple[bool, list[str]]] = []

    for m in _RECURSIVE_DELETE_PS.finditer(norm_cmd):
        tokens = _tokenize_args(m.group("rest"))
        is_rec = any(
            t.lower() in {"-r", "/s"} or t.lower().startswith("-re")
            for t in tokens
        )
        if is_rec:
            paths: list[str] = []
            for t in tokens:
                low = t.lower()
                if low.startswith("-path:") or low.startswith("-literalpath:"):
                    paths.append(t.split(":", 1)[1].strip("\"'"))
                elif not t.startswith("-") and not (t.startswith("/") and len(t) <= 3):
                    paths.append(t.strip("\"'"))
            candidates.append((True, paths))

    for m in _RECURSIVE_DELETE_RM.finditer(norm_cmd):
        tokens = _tokenize_args(m.group("rest"))
        is_rec = any(
            t.lower() in {"-r", "-rf", "-fr", "--recursive"} or (t.startswith("-") and not t.startswith("--") and "r" in t.lower())
            for t in tokens
        )
        if is_rec:
            paths = [t.strip("\"'") for t in tokens if not t.startswith("-")]
            candidates.append((True, paths))

    for _, paths in candidates:
        if not paths:
            return "Recursive delete without explicit safe target is hard-blocked"
        for target in paths:
            resolved = _normalize_win_path(target, working_dir)
            if resolved is None:
                return f"Recursive delete target {target!r} cannot be safely resolved inside allowed project roots"
            if not _is_within_allowed_roots(resolved, allowed_roots):
                return f"Recursive delete outside allowed project roots is hard-blocked: {resolved}"
            # Never allow deleting an entire allowed root itself
            for root_raw in allowed_roots:
                if resolved == Path(root_raw).resolve(strict=False):
                    return f"Recursive delete of project root {resolved} is hard-blocked"
    return None


_BLOCKED_APP_NAMES = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "regedit",
        "regedit.exe",
        "reg",
        "reg.exe",
        "diskpart",
        "diskpart.exe",
        "bcdedit",
        "bcdedit.exe",
        "format",
        "format.com",
        "runas",
        "runas.exe",
        "mshta",
        "mshta.exe",
        "wscript",
        "wscript.exe",
        "cscript",
        "cscript.exe",
        "certutil",
        "certutil.exe",
        "bitsadmin",
        "bitsadmin.exe",
    }
)


def _is_sensitive_file_path(path: Path) -> str | None:
    """Return a block reason if ``path`` points into OS/credential/secret files, else ``None``."""
    raw = str(path)
    if _is_system_path(raw):
        return "Protected Windows system or SSH directory"
    norm = raw.replace("\\", "/").lower()
    if (
        ":/program files/" in norm
        or norm.endswith(":/program files")
        or ":/program files (x86)/" in norm
        or "/programdata/" in norm
    ):
        return "Protected program directory"
    if ("/appdata/" in norm or norm.endswith("/appdata")) and "/appdata/local/temp/" not in norm:
        return "Protected application data directory"
    if "/.aws/" in norm or norm.endswith("/.aws") or "/.gnupg/" in norm or norm.endswith("/.gnupg"):
        return "Protected credential directory"
    if "/$recycle.bin/" in norm or norm.endswith("/$recycle.bin"):
        return "Protected system recycle bin"
    if "/user data/" in norm and any(
        tok in norm for tok in ("cookies", "login data", "logins.json", "key4.db")
    ):
        return "Browser credential store"

    name = path.name.lower()
    if name == ".env" or name.startswith(".env."):
        return ".env secret file"
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return "SSH private key file"
    if name.endswith((".kdbx", ".pem", ".key", ".pfx", ".p12")):
        return "Protected key or password vault file"
    if (
        name == "secrets"
        or name.startswith("secrets.")
        or "credentials" in name
        or "passwords" in name
    ):
        return "Protected credential or secret file"
    return None


def _proc_name(window: WindowInfo | None) -> str:
    if window is None:
        return ""
    return ntpath.basename((window.process_name or "").replace("/", "\\")).lower()


def _title_indicates_terminal(title: str) -> bool:
    return bool(title and _TERMINAL_TITLE_RE.search(title))


def _is_terminal_window(window: WindowInfo) -> bool:
    proc = _proc_name(window)
    if proc in _TERMINAL_PROCESSES:
        return True
    if proc in _BROWSER_PROCESSES:
        return bool(_BROWSER_TERMINAL_TITLE_RE.search(window.title or ""))
    return _title_indicates_terminal(window.title or "")


ADMIN_CONSOLE_EXES = frozenset(
    {
        "taskmgr.exe",
        "regedit.exe",
        "regedt32.exe",
        "mmc.exe",
        "diskpart.exe",
        "secpol.msc",
        "gpedit.msc",
        "consent.exe",
        "credentialuibroker.exe",
    }
)

_RISKY_CONTROL_RE = re.compile(
    r"\b(?:"
    r"send|submit|buy|pay|purchase|checkout|order|transfer|"
    r"delete|remove|uninstall|format|erase|destroy|wipe|"
    r"sign\s*in|log\s*in|authorize|grant|allow|revoke|"
    r"apply|reset|confirm|publish|deploy|post|reply\s*all"
    r")\b",
    re.IGNORECASE,
)

# Benign read-only search/navigation labels that happen to start with "submit"/"apply"/"confirm".
_BENIGN_SEARCH_LABEL_RE = re.compile(
    r"^\s*(?:submit|confirm|apply|send)\s+(?:the\s+)?(?:(?:google|web|youtube|browser|page)\s+)?(?:search|query|url|address|location|filter|lookup)(?:\s+(?:bar|box|query|field|input))?\s*$",
    re.IGNORECASE,
)

_PASSWORD_FIELD_RE = re.compile(
    r"\b(?:password|passcode|passphrase|pin\s+code|one[- ]time\s+code|2fa|otp|cvv|secret\s+key)\b",
    re.IGNORECASE,
)

_SAFE_NAV_HOTKEYS = frozenset(
    {
        "tab",
        "shift+tab",
        "esc",
        "escape",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pgup",
        "pageup",
        "pgdn",
        "pagedown",
        "ctrl+f",
        "ctrl+tab",
        "ctrl+shift+tab",
        "ctrl+home",
        "ctrl+end",
        "ctrl+=",
        "ctrl+-",
        "ctrl+0",
        "media_play_pause",
        "volume_up",
        "volume_down",
        "volume_mute",
    }
)

_TURBO_SAFE_EDIT_KEYS = frozenset(
    {
        "enter",
        "return",
        "space",
        "backspace",
        "ctrl+a",
        "ctrl+c",
        "ctrl+z",
        "ctrl+y",
        "ctrl+s",
        "ctrl+x",
    }
)

_TURBO_SAFE_DESKTOP_KEYS = frozenset(
    {
        "ctrl+v",
        "ctrl+l",
        "ctrl+t",
        "ctrl+w",
        "ctrl+r",
        "ctrl+n",
        "ctrl+shift+t",
        "ctrl+p",
        "ctrl+k",
        "ctrl+shift+p",
        "alt+tab",
        "alt+left",
        "alt+right",
        "f5",
    }
)

_TURBO_GATED_APP_EXTENSIONS = frozenset(
    {
        ".bat",
        ".cmd",
        ".ps1",
        ".psm1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".reg",
        ".msi",
        ".msp",
        ".scr",
        ".pif",
        ".com",
        ".msc",
    }
)

_BROWSER_ACTIONS = frozenset(
    {
        ActionType.BROWSER_TABS,
        ActionType.BROWSER_NAVIGATE,
        ActionType.BROWSER_READ_DOM,
        ActionType.BROWSER_ACT,
    }
)

_WINDOW_CONTROL_TIER1_OPS = frozenset(
    {"minimize", "min", "maximize", "max", "restore", "unmaximize", "snap_left", "snapleft", "left", "snap_right", "snapright", "right"}
)

_SENSITIVE_BROWSER_URL_PREFIXES = (
    "chrome://settings/passwords",
    "chrome://password-manager",
    "edge://settings/passwords",
    "edge://wallet",
    "brave://settings/passwords",
    "brave://password-manager",
    "opera://settings/passwords",
    "chrome://flags",
    "chrome://extensions",
    "chrome://inspect",
    "edge://extensions",
    "edge://flags",
    "about:config",
    "about:logins",
)

_BLOCKED_BROWSER_SCHEMES = frozenset(
    {"javascript", "file", "data", "vbscript", "blob", "chrome-extension", "edge-extension"}
)

_LOOPBACK_CDP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_BROWSER_PASSWORD_SELECTOR_RE = re.compile(
    r"(?:type\s*=\s*['\"]?password['\"]?|\b(?:password|passwd|passcode|passphrase|cvv|otp|2fa)\b)",
    re.IGNORECASE,
)
_GUI_ACTIONS = frozenset(
    {
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.MOVE_MOUSE,
        ActionType.DRAG,
        ActionType.SCROLL,
        ActionType.TYPE_TEXT,
        ActionType.PRESS_KEY,
        ActionType.UI_PRESS,
        ActionType.UI_SET_VALUE,
        ActionType.FOCUS_WINDOW,
    }
)

_MODIFIER_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctl": "ctrl",
    "option": "alt",
    "windows": "win",
    "meta": "win",
    "super": "win",
    "cmd": "win",
}
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "win")


def _parse_gui_payload(payload: str) -> dict[str, Any]:
    raw = (payload or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _is_admin_console_exe(process_name: str | None) -> bool:
    if not process_name:
        return False
    rs = rust_module()
    if rs is not None:
        return rs.policy_is_admin_console_exe(process_name)
    base = ntpath.basename(process_name.replace("/", "\\")).strip().lower()
    if not base:
        return False
    if base in ADMIN_CONSOLE_EXES:
        return True
    if "." not in base and f"{base}.exe" in ADMIN_CONSOLE_EXES:
        return True
    return False


def _is_risky_control_label(text: str) -> bool:
    if not text:
        return False
    if _BENIGN_SEARCH_LABEL_RE.match(text):
        return False
    rs = rust_module()
    fn = getattr(rs, "policy_is_risky_control_label", None) if rs is not None else None
    if fn is not None:
        return bool(fn(text))
    return bool(_RISKY_CONTROL_RE.search(text))


def _is_password_field_label(text: str) -> bool:
    if not text:
        return False
    rs = rust_module()
    fn = getattr(rs, "policy_is_password_field_label", None) if rs is not None else None
    if fn is not None:
        return bool(fn(text))
    return bool(_PASSWORD_FIELD_RE.search(text))


def _is_terminal_target(window: WindowInfo | None, target_title: str = "") -> bool:
    proc = _proc_name(window)
    if proc in _TERMINAL_PROCESSES:
        return True
    win_title = window.title if window is not None else ""
    if proc in _BROWSER_PROCESSES:
        if _BROWSER_TERMINAL_TITLE_RE.search(win_title or ""):
            return True
        if target_title and target_title != win_title and _title_indicates_terminal(target_title):
            return True
        return False
    if _title_indicates_terminal(win_title or ""):
        return True
    return _title_indicates_terminal(target_title or "")


def _normalize_hotkey(raw: Any) -> str:
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip().lower() for item in raw if str(item).strip()]
    elif isinstance(raw, str):
        parts = [tok.strip().lower() for tok in raw.split("+") if tok.strip()]
    else:
        return ""
    if not parts:
        return ""
    rs = rust_module()
    fn = getattr(rs, "policy_normalize_hotkey_parts", None) if rs is not None else None
    if fn is not None:
        return str(fn(parts))
    mods: set[str] = set()
    keys: list[str] = []
    for part in parts:
        canon = _MODIFIER_ALIASES.get(part, part)
        if canon in _MODIFIER_ORDER:
            mods.add(canon)
        else:
            keys.append(canon)
    ordered = [m for m in _MODIFIER_ORDER if m in mods] + keys
    return "+".join(ordered)


class ActionPolicy:
    """Deterministic 4-tier policy evaluator."""

    def __init__(
        self,
        settings: ImaSettings,
        *,
        privacy_guard: PrivacyGuard | None = None,
        auto_approve_copy: bool = True,
        auto_approve_allowlisted_apps: bool = True,
        agent_tier1_auto: bool = True,
        security_tier: str = "balanced",
    ) -> None:
        self._settings = settings
        self._privacy = privacy_guard if privacy_guard is not None else PrivacyGuard(settings)
        self._auto_approve_copy = bool(auto_approve_copy)
        self._auto_approve_allowlisted_apps = bool(auto_approve_allowlisted_apps)
        self._agent_tier1_auto = bool(agent_tier1_auto)
        norm_tier = str(security_tier or "balanced").strip().lower()
        self._security_tier = norm_tier if norm_tier in ("strict", "balanced", "turbo") else "balanced"

    def _check_shell_tier3(self, command: str, working_dir: str | None) -> str | None:
        """Return block reason if ``command`` or ``working_dir`` triggers Tier-3 hard block."""
        if working_dir and _is_system_path(working_dir):
            return f"Working directory {working_dir!r} is a protected system/credential path"

        variants: list[str] = [command or "", _deobfuscate(command or "")]
        seen = set(variants)
        # Iteratively unwrap nested shell invocations (cmd /c, powershell -c, bash -c, python -c).
        for _ in range(4):
            added = False
            for v in list(variants):
                m = _SHELL_WRAPPER.search(v)
                if m:
                    inner = m.group(1).strip().strip("\"'")
                    for cand in (inner, _deobfuscate(inner)):
                        if cand not in seen:
                            seen.add(cand)
                            variants.append(cand)
                            added = True
            if not added:
                break

        rs = rust_module()
        match_tier3 = getattr(rs, "policy_match_tier3", None) if rs is not None else None
        for variant in variants:
            if match_tier3 is not None:
                label = match_tier3(variant)
                if label:
                    return f"Tier-3 hard block ({label})"
            else:
                for label, pattern in _TIER3_PATTERNS:
                    if pattern.search(variant):
                        return f"Tier-3 hard block ({label})"
            del_reason = _check_recursive_delete(variant, working_dir, self._settings.allowed_project_roots)
            if del_reason:
                return f"Tier-3 hard block ({del_reason})"
        return None

    def evaluate(self, proposal: ActionProposal) -> PolicyDecision:
        if len(proposal.payload or "") > MAX_PAYLOAD_CHARS:
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason=f"Payload exceeds maximum length ({MAX_PAYLOAD_CHARS} chars)",
            )

        action = proposal.action_type

        if action == ActionType.LIST_WINDOWS:
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only visible window list",
            )

        if action == ActionType.WAIT:
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=False,
                reason="Short bounded wait",
            )

        if action == ActionType.READ_CLIPBOARD:
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only clipboard read",
            )

        if action == ActionType.READ_SCREEN_TEXT:
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            if proposal.target_window is not None:
                blocked, privacy_reason = self._privacy.check_window(proposal.target_window)
                if blocked:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=privacy_reason or "Target window is privacy-blocked",
                    )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only local screen OCR text extraction",
            )

        if action in (
            ActionType.READ_FILE,
            ActionType.LIST_DIRECTORY,
            ActionType.SEARCH_FILES,
            ActionType.GREP_FILES,
        ):
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            raw_target = (
                proposal.working_dir
                if action in (ActionType.SEARCH_FILES, ActionType.GREP_FILES)
                else proposal.payload
            )
            resolved = _normalize_win_path(raw_target or "")
            if resolved is None:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.READ_ONLY,
                    requires_approval=False,
                    reason=f"Invalid or unresolvable path: {raw_target!r}",
                )
            sens = _is_sensitive_file_path(resolved)
            if sens:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Tier-3 hard block ({sens})",
                )
            read_roots = [
                *self._settings.allowed_project_roots,
                *getattr(self._settings, "allowed_read_roots", []),
            ]
            if not _is_within_allowed_roots(resolved, read_roots):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.READ_ONLY,
                    requires_approval=False,
                    reason=f"Path {resolved} is outside allowed_read_roots",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Bounded read-only workspace inspection",
            )

        if action in (ActionType.WRITE_FILE, ActionType.PATCH_FILE):
            resolved = _normalize_win_path(proposal.working_dir or "")
            if resolved is None:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason=f"{action.value} requires an explicit absolute or valid file path",
                )
            sens = _is_sensitive_file_path(resolved)
            if sens:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Tier-3 hard block ({sens})",
                )
            if not _is_within_allowed_roots(resolved, self._settings.allowed_project_roots):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason=f"Write target {resolved} is outside allowed_project_roots",
                )
            if self._security_tier == "turbo":
                if self._privacy.manual_shield:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason="Privacy Shield is enabled",
                    )
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved file write inside allowed project roots",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="File write awaiting user approval",
            )

        if action == ActionType.OPEN_APP:
            app = (proposal.payload or "").strip()
            if not app or any(ch in app for ch in "&|;`$><\n\r"):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Malformed or unsafe application target",
                )
            clean_app = app.strip("\"'")
            base = ntpath.basename(clean_app.replace("/", "\\")).lower()
            stem = base[:-4] if base.endswith(".exe") else base
            if base in _BLOCKED_APP_NAMES or stem in _BLOCKED_APP_NAMES:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Tier-3 hard block (blocked system tool {base!r})",
                )
            if self._security_tier == "turbo":
                if self._privacy.manual_shield:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason="Privacy Shield is enabled",
                    )
                first_tok = ntpath.basename(clean_app.replace("/", "\\").split()[0]).lower()
                first_stem = first_tok[:-4] if first_tok.endswith(".exe") else first_tok
                if first_tok in _BLOCKED_APP_NAMES or first_stem in _BLOCKED_APP_NAMES:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Tier-3 hard block (blocked system tool {first_tok!r})",
                    )
                if _is_admin_console_exe(clean_app) or _is_admin_console_exe(first_tok):
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Tier-3 hard block (admin console {app!r})",
                    )
            is_path_app = ":" in clean_app or "\\" in clean_app or "/" in clean_app
            resolved_app: Path | None = None
            if is_path_app:
                resolved_app = _normalize_win_path(clean_app)
                if resolved_app is None:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.LOW_IMPACT,
                        requires_approval=False,
                        reason=f"Invalid application or file path {app!r}",
                    )
                sens = _is_sensitive_file_path(resolved_app)
                if sens:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Tier-3 hard block ({sens})",
                    )
            if self._security_tier == "turbo" and self._auto_approve_allowlisted_apps:
                if is_path_app:
                    assert resolved_app is not None
                    if resolved_app.suffix.lower() in (".exe", ".lnk"):
                        return PolicyDecision(
                            allowed=True,
                            tier=PermissionTier.LOW_IMPACT,
                            requires_approval=False,
                            reason="Turbo mode: auto-approved non-blocked application path",
                        )
                else:
                    ext = Path(clean_app).suffix.lower()
                    if ext not in _TURBO_GATED_APP_EXTENSIONS:
                        return PolicyDecision(
                            allowed=True,
                            tier=PermissionTier.LOW_IMPACT,
                            requires_approval=False,
                            reason="Turbo mode: auto-approved non-blocked application launch",
                        )
            if (
                self._security_tier != "strict"
                and self._auto_approve_allowlisted_apps
                and _is_safe_auto_open_app(app)
            ):
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Auto-approved allowlisted benign app (v2 low-risk policy)",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=True,
                reason="Launch application or file awaiting user approval",
            )

        if action == ActionType.RUN_SHELL_COMMAND:
            cmd = (proposal.payload or "").strip()
            if not cmd:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Empty shell command",
                )
            tier3_reason = self._check_shell_tier3(cmd, proposal.working_dir)
            if tier3_reason:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=tier3_reason,
                )
            if not proposal.working_dir or not proposal.working_dir.strip():
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Shell commands require an explicit working_dir inside an allowlisted project root",
                )
            resolved_cwd = _normalize_win_path(proposal.working_dir)
            if resolved_cwd is None or not _is_within_allowed_roots(resolved_cwd, self._settings.allowed_project_roots):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason=f"Working directory {proposal.working_dir!r} is outside allowed_project_roots",
                )
            if self._security_tier == "turbo":
                if self._privacy.manual_shield:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason="Privacy Shield is enabled",
                    )
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved non-Tier-3 shell command inside allowed project roots",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Bounded non-elevated shell command awaiting user approval",
            )

        if action == ActionType.PASTE_TO_ACTIVE_WINDOW:
            if proposal.target_window is None:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Paste requires an explicit target_window snapshot",
                )
            blocked, privacy_reason = self._privacy.check_window(proposal.target_window)
            if blocked:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=privacy_reason or "Target window is privacy-blocked",
                )
            paste_proc = _proc_name(proposal.target_window)
            is_ide_paste = paste_proc in _IDE_PROCESSES
            if _is_terminal_window(proposal.target_window) or is_ide_paste or _title_indicates_terminal(proposal.target_window.title or ""):
                tier3_reason = self._check_shell_tier3(proposal.payload, proposal.working_dir)
                if tier3_reason:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Terminal paste blocked: {tier3_reason}",
                    )
            if is_ide_paste:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="Paste into IDE awaiting user approval (may target integrated terminal)",
                )
            if self._security_tier == "turbo":
                if _is_admin_console_exe(proposal.target_window.process_name):
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Tier-3 hard block (admin console {proposal.target_window.process_name!r})",
                    )
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved paste to verified foreground window",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Paste to verified foreground window awaiting user approval",
            )

        if action == ActionType.OPEN_URL:
            url = (proposal.payload or "").strip()
            if not url or "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Malformed or unsafe URL",
                )
            parsed = urlparse(url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason=f"Only http/https URLs with a valid host are allowed (got {parsed.scheme!r})",
                )
            if self._security_tier == "turbo":
                if self._privacy.manual_shield:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason="Privacy Shield is enabled",
                    )
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved http/https URL open",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=True,
                reason="External URL open awaiting user approval",
            )

        if action == ActionType.COPY_TO_CLIPBOARD:
            if not (proposal.payload or ""):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Empty clipboard payload",
                )
            if self._security_tier == "turbo" and self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            if self._security_tier != "strict" and self._auto_approve_copy:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Auto-approved clipboard copy (v2 low-risk policy)",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=True,
                reason="Clipboard copy awaiting user approval",
            )

        if action == ActionType.INSPECT_REGION:
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            if proposal.target_window is not None:
                blocked, privacy_reason = self._privacy.check_window(proposal.target_window)
                if blocked:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=privacy_reason or "Target window is privacy-blocked",
                    )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only screen region zoom",
            )

        if action == ActionType.ANNOTATE_SCREEN:
            if self._privacy.manual_shield:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason="Privacy Shield is enabled",
                )
            if proposal.target_window is not None:
                blocked, privacy_reason = self._privacy.check_window(proposal.target_window)
                if blocked:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=privacy_reason or "Target window is privacy-blocked",
                    )
            raw_payload = (proposal.payload or "").strip()
            if not raw_payload or not parse_annotations(raw_payload):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.READ_ONLY,
                    requires_approval=False,
                    reason="Empty or invalid annotation payload",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only Guide Mode screen annotation",
            )

        if action == ActionType.WINDOW_CONTROL:
            return self._evaluate_window_control(proposal)

        if action in _BROWSER_ACTIONS:
            return self._evaluate_browser_cdp(proposal)

        if action in _GUI_ACTIONS:
            return self._evaluate_gui(proposal)

        return PolicyDecision(
            allowed=False,
            tier=PermissionTier.HARD_BLOCKED,
            requires_approval=False,
            reason=f"Unsupported action type: {action}",
        )

    def _evaluate_window_control(self, proposal: ActionProposal) -> PolicyDecision:
        if self._privacy.manual_shield:
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Privacy Shield is enabled",
            )
        data = _parse_gui_payload(proposal.payload)
        target_window = proposal.target_window
        if target_window is not None:
            blocked, privacy_reason = self._privacy.check_window(target_window)
            if blocked:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=privacy_reason or "Target window is privacy-blocked",
                )
            if _is_admin_console_exe(target_window.process_name):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Tier-3 hard block (admin console {target_window.process_name!r})",
                )
        raw_target = str(data.get("target") or data.get("process_name") or "").strip()
        if raw_target and _is_admin_console_exe(raw_target):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason=f"Tier-3 hard block (admin console {raw_target!r})",
            )
        if bool(data.get("target_elevated")):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Tier-3 hard block (elevated/UIPI target window)",
            )

        raw_op = str(data.get("op") or data.get("action") or ("" if data else (proposal.payload or ""))).strip().lower()
        norm_op = re.sub(r"[\s-]+", "_", raw_op)
        if norm_op in _WINDOW_CONTROL_TIER1_OPS:
            auto = self._security_tier != "strict" and self._agent_tier1_auto
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=not auto,
                reason=(
                    f"Auto-approved Tier-1 window control ({norm_op})"
                    if auto
                    else f"Window control ({norm_op}) awaiting user approval"
                ),
            )
        if norm_op == "close":
            is_risky = _is_risky_control_label(proposal.label or "") or _is_risky_control_label(raw_target)
            is_term = (
                (target_window is not None and _is_terminal_window(target_window))
                or _title_indicates_terminal(raw_target)
                or ntpath.basename(raw_target.replace("/", "\\")).lower() in _TERMINAL_PROCESSES
            )
            if is_risky or is_term:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="Closing risky or terminal window awaiting user approval",
                )
            if self._security_tier == "turbo":
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved non-risky window close",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Closing window awaiting user approval",
            )
        return PolicyDecision(
            allowed=False,
            tier=PermissionTier.LOW_IMPACT,
            requires_approval=False,
            reason=f"Unsupported window_control operation: {raw_op!r}",
        )

    def _check_browser_url_policy(self, url: str, *, require_http: bool = False) -> str | None:
        raw = (url or "").strip()
        if not raw:
            return "Empty browser URL" if require_http else None
        if "\\" in raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
            return "Malformed or unsafe browser URL"
        low = raw.lower()
        for prefix in _SENSITIVE_BROWSER_URL_PREFIXES:
            if low.startswith(prefix):
                return f"Tier-3 hard block (sensitive browser URL {prefix})"
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme in _BLOCKED_BROWSER_SCHEMES:
            return f"Tier-3 hard block (blocked URL scheme {scheme}:)"
        if require_http and (scheme not in ("http", "https") or not parsed.netloc):
            return f"Only http/https URLs with a valid host are allowed (got {scheme or 'none'!r})"
        return None

    def _check_browser_privacy(self, proposal: ActionProposal, data: dict[str, Any]) -> str | None:
        if self._privacy.manual_shield:
            return "Privacy Shield is enabled"
        if proposal.target_window is not None:
            blocked, reason = self._privacy.check_window(proposal.target_window)
            if blocked:
                return reason or "Target browser window is privacy-blocked"
        tab_title = str(data.get("tab_title") or data.get("title") or "").strip()
        tab_url = str(data.get("tab_url") or data.get("url") or "").strip()
        if not tab_url and not data and proposal.action_type == ActionType.BROWSER_NAVIGATE:
            tab_url = (proposal.payload or "").strip()
        combined = " ".join(part for part in (tab_title, tab_url) if part)
        if combined:
            syn_win = WindowInfo(hwnd=0, process_name="chrome.exe", title=combined, rect=(0, 0, 0, 0))
            blocked, reason = self._privacy.check_window(syn_win)
            if blocked:
                return reason or "Browser tab/URL is privacy-blocked"
        return None

    def _evaluate_browser_cdp(self, proposal: ActionProposal) -> PolicyDecision:
        action = proposal.action_type
        data = _parse_gui_payload(proposal.payload)

        # Enforce loopback-only CDP host if specified in payload
        raw_host = str(data.get("host") or "").strip().lower().strip("[]")
        if raw_host and raw_host not in _LOOPBACK_CDP_HOSTS:
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason=f"Tier-3 hard block (non-loopback CDP host {raw_host!r})",
            )

        priv_reason = self._check_browser_privacy(proposal, data)
        if priv_reason:
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason=priv_reason,
            )

        # Check active tab URL if provided
        tab_url = str(data.get("tab_url") or "").strip()
        if tab_url:
            url_err = self._check_browser_url_policy(tab_url, require_http=False)
            if url_err:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=url_err,
                )

        if action == ActionType.BROWSER_READ_DOM:
            page_url = str(data.get("url") or "").strip()
            if page_url:
                url_err = self._check_browser_url_policy(page_url, require_http=False)
                if url_err:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=url_err,
                    )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.READ_ONLY,
                requires_approval=False,
                reason="Read-only browser DOM inspection (auto_read)",
            )

        if action == ActionType.BROWSER_TABS:
            op = str(data.get("action") or data.get("op") or "list").strip().lower()
            if op == "activate":
                op = "switch"
            if op == "list":
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.READ_ONLY,
                    requires_approval=False,
                    reason="Read-only browser tab listing (auto_read)",
                )
            if op in ("new", "switch"):
                new_url = str(data.get("url") or "").strip()
                if op == "new" and new_url:
                    url_err = self._check_browser_url_policy(new_url, require_http=True)
                    if url_err:
                        return PolicyDecision(
                            allowed=False,
                            tier=PermissionTier.HARD_BLOCKED,
                            requires_approval=False,
                            reason=url_err,
                        )
                auto = self._security_tier != "strict" and self._agent_tier1_auto
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=not auto,
                    reason=(
                        f"Auto-approved Tier-1 browser_tabs({op})"
                        if auto
                        else f"browser_tabs({op}) awaiting user approval"
                    ),
                )
            if op == "close":
                candidates = (str(data.get("tab_title") or ""), str(data.get("label") or ""), proposal.label or "")
                if any(c and _is_risky_control_label(c) for c in candidates):
                    return PolicyDecision(
                        allowed=True,
                        tier=PermissionTier.STATE_CHANGING,
                        requires_approval=True,
                        reason="Closing risky browser tab awaiting user approval",
                    )
                if self._security_tier == "turbo":
                    return PolicyDecision(
                        allowed=True,
                        tier=PermissionTier.STATE_CHANGING,
                        requires_approval=False,
                        reason="Turbo mode: auto-approved browser_tabs(close)",
                    )
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="browser_tabs(close) awaiting user approval",
                )
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=False,
                reason=f"Unsupported browser_tabs action: {op!r}",
            )

        if action == ActionType.BROWSER_NAVIGATE:
            nav_url = str(data.get("url") or ("" if data else (proposal.payload or ""))).strip()
            url_err = self._check_browser_url_policy(nav_url, require_http=True)
            if url_err:
                is_hard = url_err.startswith("Tier-3")
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED if is_hard else PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason=url_err,
                )
            if _is_risky_control_label(proposal.label or "") or _is_risky_control_label(str(data.get("label") or "")):
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="Risky browser navigation awaiting user approval",
                )
            if self._security_tier == "turbo":
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason="Turbo mode: auto-approved browser navigation",
                )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=True,
                reason="Browser navigation awaiting user approval",
            )

        # ActionType.BROWSER_ACT
        act_op = str(data.get("action") or data.get("op") or "").strip().lower()
        if act_op not in ("click", "fill", "select", "submit", "scroll"):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=False,
                reason=f"Unsupported browser_act action: {act_op!r}",
            )

        selector = str(data.get("selector_or_id") or data.get("selector") or "").strip()
        element_name = str(data.get("element_name") or data.get("target_label") or "").strip()
        element_role = str(data.get("element_role") or data.get("input_type") or "").strip()
        field_label = str(data.get("field_name") or data.get("label") or "").strip()
        proposal_label = str(proposal.label or "").strip()

        if (
            bool(data.get("is_password"))
            or "password" in element_role.lower()
            or (act_op != "scroll" and bool(_BROWSER_PASSWORD_SELECTOR_RE.search(selector)))
            or any(
                text and _is_password_field_label(text)
                for text in (element_name, field_label)
            )
            or any(
                text and asks_for_secret(text)
                for text in (element_name, field_label, proposal_label)
            )
        ):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Tier-3 hard block (password or secret browser input target)",
            )

        risky_candidates = (element_name, field_label, proposal_label, selector)
        if act_op == "submit" or any(c and _is_risky_control_label(c) for c in risky_candidates):
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Risky browser DOM action awaiting user approval via SafetySheet",
            )

        if act_op in ("click", "scroll"):
            auto = self._security_tier != "strict" and self._agent_tier1_auto
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=not auto,
                reason=(
                    f"Auto-approved Tier-1 browser_act({act_op})"
                    if auto
                    else f"browser_act({act_op}) awaiting user approval"
                ),
            )

        # fill / select
        if self._security_tier == "turbo":
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=False,
                reason=f"Turbo mode: auto-approved non-password browser_act({act_op})",
            )
        return PolicyDecision(
            allowed=True,
            tier=PermissionTier.STATE_CHANGING,
            requires_approval=True,
            reason=f"browser_act({act_op}) awaiting user approval",
        )

    def _evaluate_gui(self, proposal: ActionProposal) -> PolicyDecision:
        action = proposal.action_type
        if self._privacy.manual_shield:
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Privacy Shield is enabled",
            )

        data = _parse_gui_payload(proposal.payload)
        target_window = proposal.target_window
        target_title = str(
            getattr(proposal, "target_title", None)
            or data.get("target_title")
            or (target_window.title if target_window is not None else "")
        )

        if target_window is not None:
            blocked, privacy_reason = self._privacy.check_window(target_window)
            if blocked:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=privacy_reason or "Target window is privacy-blocked",
                )
            if _is_admin_console_exe(target_window.process_name):
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Tier-3 hard block (admin console {target_window.process_name!r})",
                )

        proc_override = str(data.get("process_name") or data.get("target_process") or "")
        if action == ActionType.FOCUS_WINDOW and not proc_override:
            proc_override = str(data.get("target") or "")
        if _is_admin_console_exe(proc_override):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason=f"Tier-3 hard block (admin console {proc_override!r})",
            )

        if bool(data.get("target_elevated")):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Tier-3 hard block (elevated/UIPI target window)",
            )

        element_name = str(data.get("element_name") or "")
        element_role = str(data.get("element_role") or "")
        field_label = str(data.get("field_name") or data.get("label") or "")
        proposal_label = str(proposal.label or "")
        if (
            bool(data.get("is_password"))
            or "password" in element_role.lower()
            or any(
                text and _is_password_field_label(text)
                for text in (element_name, field_label)
            )
            or any(
                text and asks_for_secret(text)
                for text in (element_name, field_label, proposal_label)
            )
        ):
            return PolicyDecision(
                allowed=False,
                tier=PermissionTier.HARD_BLOCKED,
                requires_approval=False,
                reason="Tier-3 hard block (password or secret input target)",
            )

        if action == ActionType.FOCUS_WINDOW:
            raw_focus = str(data.get("target") or data.get("target_title") or "").strip()
            base_focus = ntpath.basename(raw_focus.replace("/", "\\")).lower()
            stem_focus = base_focus[:-4] if base_focus.endswith(".exe") else base_focus
            focus_is_terminal = (
                _title_indicates_terminal(raw_focus)
                or base_focus in _TERMINAL_PROCESSES
                or f"{stem_focus}.exe" in _TERMINAL_PROCESSES
            )
            if focus_is_terminal:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="Focus terminal window awaiting user approval",
                )
            focus_auto = self._security_tier != "strict" and self._agent_tier1_auto
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=not focus_auto,
                reason=(
                    "Auto-approved Tier-1 focus window"
                    if focus_auto
                    else "Focus window awaiting user approval"
                ),
            )

        is_terminal = _is_terminal_target(target_window, target_title)
        is_ide = _proc_name(target_window) in _IDE_PROCESSES
        if (is_terminal or is_ide) and action in (ActionType.TYPE_TEXT, ActionType.UI_SET_VALUE):
            if "text" in data:
                raw_text = str(data.get("text") or "")
            elif data:
                raw_text = str(data.get("value") or "")
            else:
                raw_text = proposal.payload or ""
            tier3_reason = self._check_shell_tier3(raw_text, proposal.working_dir)
            if tier3_reason:
                return PolicyDecision(
                    allowed=False,
                    tier=PermissionTier.HARD_BLOCKED,
                    requires_approval=False,
                    reason=f"Terminal input blocked: {tier3_reason}",
                )

        if is_terminal:
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="GUI action targeting terminal window awaiting user approval",
            )

        if action in (ActionType.TYPE_TEXT, ActionType.UI_SET_VALUE):
            if is_ide:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="Text entry inside IDE awaiting user approval (may target integrated terminal)",
                )
            if self._security_tier == "turbo":
                candidates = (element_name, field_label, proposal_label)
                if not any(text and _is_risky_control_label(text) for text in candidates):
                    return PolicyDecision(
                        allowed=True,
                        tier=PermissionTier.LOW_IMPACT,
                        requires_approval=False,
                        reason="Turbo mode: auto-typing into non-terminal, non-password field",
                    )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Text entry awaiting user approval",
            )

        if action == ActionType.PRESS_KEY:
            raw_keys = data.get("keys", data.get("key", "")) if data else (proposal.payload or "")
            combo = _normalize_hotkey(raw_keys)
            if self._security_tier == "strict":
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason=f"Strict mode: hotkey {combo or raw_keys!r} awaiting user approval",
                )
            if self._security_tier == "turbo" and (
                combo in _TURBO_SAFE_EDIT_KEYS or combo in _TURBO_SAFE_DESKTOP_KEYS
            ):
                candidates = (element_name, field_label, proposal_label)
                if any(text and _is_risky_control_label(text) for text in candidates):
                    return PolicyDecision(
                        allowed=True,
                        tier=PermissionTier.STATE_CHANGING,
                        requires_approval=True,
                        reason=f"Hotkey {combo or raw_keys!r} on sensitive control awaiting user approval",
                    )
                key_kind = "safe edit" if combo in _TURBO_SAFE_EDIT_KEYS else "desktop/browser"
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.LOW_IMPACT,
                    requires_approval=False,
                    reason=f"Turbo mode: auto-approved {key_kind} key {combo!r}",
                )
            if combo not in _SAFE_NAV_HOTKEYS:
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason=f"Hotkey {combo or raw_keys!r} awaiting user approval",
                )

        if action in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK, ActionType.UI_PRESS):
            candidates = (element_name, field_label, proposal_label)
            if not data and proposal.payload:
                candidates = (*candidates, proposal.payload)
            if any(text and _is_risky_control_label(text) for text in candidates):
                return PolicyDecision(
                    allowed=True,
                    tier=PermissionTier.STATE_CHANGING,
                    requires_approval=True,
                    reason="GUI click/press on sensitive or state-changing control awaiting user approval",
                )

        tier1_auto = self._security_tier != "strict" and self._agent_tier1_auto
        return PolicyDecision(
            allowed=True,
            tier=PermissionTier.LOW_IMPACT,
            requires_approval=not tier1_auto,
            reason=(
                "Auto-approved Tier-1 GUI action"
                if tier1_auto
                else "Tier-1 GUI action awaiting user approval"
            ),
        )
