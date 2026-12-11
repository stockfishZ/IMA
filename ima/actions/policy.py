"""Deterministic 4-tier safety classifier & Tier-3 hard denylist (PSD 5.1-5.2).

Guardrails live strictly in local deterministic Python code:
- Model-supplied ``proposal.tier`` and ``proposal.requires_approval`` are NEVER trusted.
- Tier-3 checks run regardless of casing, quoting, caret/backtick obfuscation, or working directory.
- Terminal targets for ``paste_to_active_window`` are also screened against Tier-3 patterns.
"""

from __future__ import annotations

import ntpath
import os
import re
import shlex
from pathlib import Path
from urllib.parse import urlparse

from ima.config import ImaSettings
from ima.models import (
    ActionProposal,
    ActionType,
    PermissionTier,
    PolicyDecision,
    WindowInfo,
)
from ima.vision.privacy_guard import PrivacyGuard

MAX_PAYLOAD_CHARS = 65_536

_TERMINAL_PROCESSES = {
    "windowsterminal.exe",
    "wt.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "conhost.exe",
    "mintty.exe",
    "bash.exe",
    "wsl.exe",
    "alacritty.exe",
    "wezterm-gui.exe",
}
_TERMINAL_TITLE_KEYWORDS = ("powershell", "command prompt", "cmd.exe", "terminal", "bash", "wsl")

# Tier-3 patterns evaluated against normalized (de-obfuscated) command text.
_TIER3_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Windows system directory access",
        re.compile(
            r"(?:[a-z]:[\\/]+windows\b|[\\/]mnt[\\/][a-z][\\/]+windows\b"
            r"|%windir%|%systemroot%|\$env:windir|\$env:systemroot)",
            re.IGNORECASE,
        ),
    ),
    (
        "Windows registry modification",
        re.compile(
            r"(?:^|[;&|(\s])(?:reg(?:\.exe)?\s+(?:add|delete|import|restore|load|unload|save|copy)"
            r"|regedit(?:\.exe)?\b"
            r"|(?:set|new|remove|clear)-itemproperty\b[^;\n]*\bhk(?:lm|cu|cr|u|cc):?"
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
            r"|appData[\\/]local[\\/](?:google[\\/]chrome|microsoft[\\/]edge|braveSoftware|mozilla)[\\/].*(?:cookies|login\s+data)"
            r"|[\\/]user\s+data[\\/][^;\n]*[\\/](?:cookies|login\s+data)"
            r"|\.aws[\\/]credentials\b|\bcmdkey(?:\.exe)?\b)",
            re.IGNORECASE,
        ),
    ),
    (
        ".env secret file access",
        re.compile(r"(?:^|[\s\"'\\/])\.env(?:\.[a-z0-9_-]+)?(?=$|[\s\"'\\/;])", re.IGNORECASE),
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
            r"(?:-enc(?:odedcommand)?\b|\[convert\]::frombase64string\b)",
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
    r"(?:cmd(?:\.exe)?\s+/c|powershell(?:\.exe)?\s+(?:-\w+\s+)*-(?:command|c))\s+(.+)",
    re.IGNORECASE,
)


def _deobfuscate(cmd: str) -> str:
    """Strip common shell obfuscation (backticks, cmd carets, mid-word quotes) for matching."""
    text = (cmd or "").strip()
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
    norm = raw.replace("/", "\\").lower().strip()
    return (
        norm.startswith("c:\\windows")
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
            t.lower() in {"-r", "-rec", "-recurse", "/s", "-force"} and t.lower() != "-force"
            for t in tokens
        ) or any(t.lower().startswith("-rec") for t in tokens)
        if is_rec:
            paths = [
                t.strip("\"'")
                for t in tokens
                if not t.startswith("-") and not (t.startswith("/") and len(t) <= 3)
            ]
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


def _is_terminal_window(window: WindowInfo) -> bool:
    proc = ntpath.basename((window.process_name or "").replace("/", "\\")).lower()
    if proc in _TERMINAL_PROCESSES:
        return True
    title = (window.title or "").lower()
    return any(kw in title for kw in _TERMINAL_TITLE_KEYWORDS)


class ActionPolicy:
    """Deterministic 4-tier policy evaluator."""

    def __init__(self, settings: ImaSettings) -> None:
        self._settings = settings
        self._privacy = PrivacyGuard(settings)

    def _check_shell_tier3(self, command: str, working_dir: str | None) -> str | None:
        """Return block reason if ``command`` or ``working_dir`` triggers Tier-3 hard block."""
        if working_dir and _is_system_path(working_dir):
            return f"Working directory {working_dir!r} is a protected system/credential path"

        variants = [command or "", _deobfuscate(command or "")]
        # Unwrap nested `cmd /c "..."` or `powershell -Command "..."` payloads too
        for v in list(variants):
            m = _SHELL_WRAPPER.search(v)
            if m:
                inner = m.group(1).strip().strip("\"'")
                variants.append(inner)
                variants.append(_deobfuscate(inner))

        for variant in variants:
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
            if _is_terminal_window(proposal.target_window):
                tier3_reason = self._check_shell_tier3(proposal.payload, proposal.working_dir)
                if tier3_reason:
                    return PolicyDecision(
                        allowed=False,
                        tier=PermissionTier.HARD_BLOCKED,
                        requires_approval=False,
                        reason=f"Terminal paste blocked: {tier3_reason}",
                    )
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.STATE_CHANGING,
                requires_approval=True,
                reason="Paste to verified foreground window awaiting user approval",
            )

        if action == ActionType.OPEN_URL:
            url = (proposal.payload or "").strip()
            if not url or "\\" in url or any(ch.isspace() for ch in url):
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
            return PolicyDecision(
                allowed=True,
                tier=PermissionTier.LOW_IMPACT,
                requires_approval=True,
                reason="Clipboard copy awaiting user approval",
            )

        return PolicyDecision(
            allowed=False,
            tier=PermissionTier.HARD_BLOCKED,
            requires_approval=False,
            reason=f"Unsupported action type: {action}",
        )
