"""Deterministic ~1 ms local command fast-path matcher (zero VLM calls).

# Adapted from walidboulanouar/freefall (MIT License)

Matches obvious desktop and workspace utterances locally:
- ``open <app>``           -> ``ActionType.OPEN_APP``
- ``open <url>``           -> ``ActionType.OPEN_URL``
- ``copy <text>``          -> ``ActionType.COPY_TO_CLIPBOARD``
- ``list <path>``          -> ``ActionType.LIST_DIRECTORY``
- ``read <file>``          -> ``ActionType.READ_FILE``
- ``find/search <pat>``    -> ``ActionType.SEARCH_FILES``
- ``list/show windows``     -> ``ActionType.LIST_WINDOWS``
- ``switch to/focus <win>`` -> ``ActionType.FOCUS_WINDOW``
- ``read/show clipboard``   -> ``ActionType.READ_CLIPBOARD``
- ``wait <N> seconds``      -> ``ActionType.WAIT``
- ``grep <pat> in <dir>``   -> ``ActionType.GREP_FILES``
- ``again`` / repeat       -> repeats the last instant match within 15 s

Every returned ``InstantMatch`` converts to an ``ActionProposal`` that MUST still
flow through IMA's ``ActionPolicy`` and ``SafetySheet`` (Tier-0 reads auto-run
only after policy verification; Tier-1/2 always require user approval). Ambiguous
or conversational utterances return ``None`` so they fall through to the VLM.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from ima.models import ActionProposal, ActionType, PermissionTier, WindowInfo

REPEAT_WINDOW_S = 15.0
MAX_UTTERANCE_CHARS = 512
MAX_OPEN_APP_CHARS = 60
MAX_OPEN_URL_CHARS = 2048
MAX_COPY_CHARS = 500
MAX_UIA_LABEL_CHARS = 80

_NON_VISUAL_INSTANT_ACTIONS = frozenset(
    {
        ActionType.OPEN_APP,
        ActionType.OPEN_URL,
        ActionType.COPY_TO_CLIPBOARD,
        ActionType.LIST_DIRECTORY,
        ActionType.READ_FILE,
        ActionType.SEARCH_FILES,
        ActionType.LIST_WINDOWS,
        ActionType.FOCUS_WINDOW,
        ActionType.READ_CLIPBOARD,
        ActionType.WAIT,
        ActionType.GREP_FILES,
        ActionType.PRESS_KEY,
        ActionType.SCROLL,
        ActionType.WINDOW_CONTROL,
    }
)

_UIA_BUTTON_CMD_RE = re.compile(
    r"^(?P<verb>click|press|hit)(?:\s+(?:on|the))?\s+(?P<target>.+?)(?P<btn>\s+button)?$",
    re.IGNORECASE,
)
_BARE_KEY_NAMES = frozenset(
    {"enter", "return", "escape", "esc", "space", "spacebar", "tab", "backspace"}
)
_PASSWORD_CONTROL_RE = re.compile(
    r"\b(?:password|passwd|passcode|passphrase|pin\s+code|one[- ]time(?:\s+code)?|2fa|otp|cvv|cvc|"
    r"secret(?:\s+key)?|api[_ ]?key|access\s+token|auth\s+token|private\s+key|credit\s+card|"
    r"card\s+number|security\s+code|ssn|social\s+security|totp|pwd)\b",
    re.IGNORECASE,
)
_UIA_NON_CLICKABLE_ROLES = frozenset({"text", "document", "pane", "group", "window", "scrollbar", "statusbar", "tooltip"})

# Expanded zero-LLM daily desktop/browser/edit/media phrase tables (sub-ms exact lookup).
_EXACT_HOTKEY_COMMANDS: dict[str, tuple[str, str, str]] = {
    # Tabs & Browser navigation
    "new tab": ("Ctrl+T", "Open new tab", "New tab."),
    "open new tab": ("Ctrl+T", "Open new tab", "New tab."),
    "open a new tab": ("Ctrl+T", "Open new tab", "New tab."),
    "close tab": ("Ctrl+W", "Close tab", "Closing tab."),
    "close this tab": ("Ctrl+W", "Close tab", "Closing tab."),
    "close the tab": ("Ctrl+W", "Close tab", "Closing tab."),
    "reopen tab": ("Ctrl+Shift+T", "Reopen closed tab", "Reopening tab."),
    "reopen closed tab": ("Ctrl+Shift+T", "Reopen closed tab", "Reopening tab."),
    "reopen last tab": ("Ctrl+Shift+T", "Reopen closed tab", "Reopening tab."),
    "restore tab": ("Ctrl+Shift+T", "Reopen closed tab", "Reopening tab."),
    "next tab": ("Ctrl+Tab", "Next tab", "Next tab."),
    "switch to next tab": ("Ctrl+Tab", "Next tab", "Next tab."),
    "previous tab": ("Ctrl+Shift+Tab", "Previous tab", "Previous tab."),
    "prev tab": ("Ctrl+Shift+Tab", "Previous tab", "Previous tab."),
    "last tab": ("Ctrl+Shift+Tab", "Previous tab", "Previous tab."),
    "switch to previous tab": ("Ctrl+Shift+Tab", "Previous tab", "Previous tab."),
    "go back": ("Alt+Left", "Go back", "Going back."),
    "navigate back": ("Alt+Left", "Go back", "Going back."),
    "browser back": ("Alt+Left", "Go back", "Going back."),
    "page back": ("Alt+Left", "Go back", "Going back."),
    "go forward": ("Alt+Right", "Go forward", "Going forward."),
    "navigate forward": ("Alt+Right", "Go forward", "Going forward."),
    "browser forward": ("Alt+Right", "Go forward", "Going forward."),
    "page forward": ("Alt+Right", "Go forward", "Going forward."),
    "refresh": ("Ctrl+R", "Refresh page", "Refreshing."),
    "refresh page": ("Ctrl+R", "Refresh page", "Refreshing."),
    "refresh the page": ("Ctrl+R", "Refresh page", "Refreshing."),
    "reload": ("Ctrl+R", "Reload page", "Reloading."),
    "reload page": ("Ctrl+R", "Reload page", "Reloading."),
    "reload the page": ("Ctrl+R", "Reload page", "Reloading."),
    "address bar": ("Ctrl+L", "Focus address bar", "Address bar."),
    "focus address bar": ("Ctrl+L", "Focus address bar", "Address bar."),
    "go to address bar": ("Ctrl+L", "Focus address bar", "Address bar."),
    "select address bar": ("Ctrl+L", "Focus address bar", "Address bar."),
    "url bar": ("Ctrl+L", "Focus address bar", "Address bar."),
    # Scroll to top / bottom
    "scroll to top": ("Ctrl+Home", "Scroll to top", "Scrolling to top."),
    "scroll top": ("Ctrl+Home", "Scroll to top", "Scrolling to top."),
    "go to top": ("Ctrl+Home", "Scroll to top", "Scrolling to top."),
    "scroll to bottom": ("Ctrl+End", "Scroll to bottom", "Scrolling to bottom."),
    "scroll bottom": ("Ctrl+End", "Scroll to bottom", "Scrolling to bottom."),
    "go to bottom": ("Ctrl+End", "Scroll to bottom", "Scrolling to bottom."),
    # Edit & zoom
    "undo": ("Ctrl+Z", "Undo", "Undoing."),
    "undo that": ("Ctrl+Z", "Undo", "Undoing."),
    "undo last": ("Ctrl+Z", "Undo", "Undoing."),
    "redo": ("Ctrl+Y", "Redo", "Redoing."),
    "redo that": ("Ctrl+Y", "Redo", "Redoing."),
    "zoom in": ("Ctrl+=", "Zoom in", "Zooming in."),
    "zoom out": ("Ctrl+-", "Zoom out", "Zooming out."),
    "reset zoom": ("Ctrl+0", "Reset zoom", "Resetting zoom."),
    "zoom reset": ("Ctrl+0", "Reset zoom", "Resetting zoom."),
    # Basic keys
    "press enter": ("Enter", "Press Enter", "Enter."),
    "hit enter": ("Enter", "Press Enter", "Enter."),
    "press return": ("Enter", "Press Enter", "Enter."),
    "press escape": ("Escape", "Press Escape", "Escape."),
    "hit escape": ("Escape", "Press Escape", "Escape."),
    "press esc": ("Escape", "Press Escape", "Escape."),
    "press space": ("Space", "Press Space", "Space."),
    "hit space": ("Space", "Press Space", "Space."),
    "press spacebar": ("Space", "Press Space", "Space."),
    "press tab": ("Tab", "Press Tab", "Tab."),
    "hit tab": ("Tab", "Press Tab", "Tab."),
    "press backspace": ("Backspace", "Press Backspace", "Backspace."),
    "hit backspace": ("Backspace", "Press Backspace", "Backspace."),
    # Media & volume
    "play": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "pause": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "play pause": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "play music": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "pause music": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "play video": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "pause video": ("media_play_pause", "Play / Pause media", "Toggling playback."),
    "volume up": ("volume_up", "Volume up", "Volume up."),
    "turn volume up": ("volume_up", "Volume up", "Volume up."),
    "turn up volume": ("volume_up", "Volume up", "Volume up."),
    "turn up the volume": ("volume_up", "Volume up", "Volume up."),
    "louder": ("volume_up", "Volume up", "Volume up."),
    "volume down": ("volume_down", "Volume down", "Volume down."),
    "turn volume down": ("volume_down", "Volume down", "Volume down."),
    "turn down volume": ("volume_down", "Volume down", "Volume down."),
    "turn down the volume": ("volume_down", "Volume down", "Volume down."),
    "quieter": ("volume_down", "Volume down", "Volume down."),
    "mute audio": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "mute volume": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "mute sound": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "mute system": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "unmute audio": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "unmute volume": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
    "toggle mute": ("volume_mute", "Toggle audio mute", "Toggling audio mute."),
}

_SCROLL_DIR_RE = re.compile(
    r"^scroll\s+(?P<dir>up|down)(?:\s+(?P<amount>\d+))?$",
    re.IGNORECASE,
)
_WIN_CTRL_SIMPLE_RE = re.compile(
    r"^(?P<op>minimize|maximize|restore|unmaximize)(?:\s+(?:this\s+|the\s+|active\s+)?window|\s+(?P<target>.+))?$",
    re.IGNORECASE,
)
_WIN_CTRL_SNAP_RE = re.compile(
    r"^snap(?:\s+(?:this\s+|the\s+|active\s+)?window|\s+(?P<target>.+?))?\s+(?P<side>left|right)$",
    re.IGNORECASE,
)
_WIN_CTRL_CLOSE_RE = re.compile(
    r"^close\s+(?:(?:this|the|active)\s+window|window|(?P<target>.+?)\s+window)$",
    re.IGNORECASE,
)

_POLITE_PREFIX_RE = re.compile(
    r"^(?:please\s+|hey\s+ima[,\s]+|ima[,\s]+|can\s+you\s+|could\s+you\s+|would\s+you\s+)+",
    re.IGNORECASE,
)
_POLITE_SUFFIX_RE = re.compile(r"\s+please[.!]*$", re.IGNORECASE)

# Conversational / multi-step connectors that indicate the VLM should handle it.
_TASKY_RE = re.compile(
    r"\b(?:and|then|into|onto|with|for|from|about|after|before|until|so|that|which|if|"
    r"why|how|what|when|where|who|explain|fix|debug|check|summarize|compare|because|while|unless)\b|[,;:!?]",
    re.IGNORECASE,
)
_OPEN_TASKY_RE = re.compile(
    r"\b(?:and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if|"
    r"why|how|what|when|where|who|explain|fix|debug|check|summarize|compare)\b|[,;:!?]",
    re.IGNORECASE,
)
_ARTICLE_RE = re.compile(r"^(?:a|an|the|my|some|this|that|new)\b", re.IGNORECASE)
_OPEN_NAME_RE = re.compile(r"^[\w .'&+~/-]+$")
_VAGUE_NOUNS = frozenset(
    {
        "it",
        "this",
        "that",
        "them",
        "those",
        "these",
        "here",
        "there",
        "up",
        "file",
        "files",
        "folder",
        "directory",
        "window",
        "tab",
        "new tab",
        "a new tab",
        "app",
        "application",
        "browser",
        "settings",
        "menu",
        "link",
        "url",
        "page",
        "screen",
        "out",
        "something",
        "anything",
        "everything",
        "answer",
        "solution",
        "bug",
        "bugs",
        "error",
        "errors",
        "way",
        "help",
    }
)
_UIA_VAGUE_PRONOUNS = frozenset(
    {
        "it",
        "this",
        "that",
        "them",
        "those",
        "these",
        "here",
        "there",
        "something",
        "anything",
        "everything",
        "button",
        "icon",
    }
)

_REPEAT_RE = re.compile(
    r"^(?:again|repeat(?:\s+(?:that|it|last\s+command))?|one\s+more\s+time|once\s+more|do\s+(?:it|that)\s+again)$",
    re.IGNORECASE,
)

# URL / domain detection (adapted from freefall/open_links.py).
_SCHEME_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*://|mailto:|javascript:|data:|file:)", re.IGNORECASE)
_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.IGNORECASE | re.ASCII)
_FILE_SUFFIXES = frozenset(
    {
        ".app",
        ".asc",
        ".bat",
        ".c",
        ".cfg",
        ".cpp",
        ".cs",
        ".csv",
        ".db",
        ".docx",
        ".exe",
        ".go",
        ".h",
        ".hpp",
        ".ini",
        ".java",
        ".jpg",
        ".jpeg",
        ".js",
        ".json",
        ".kicad_pcb",
        ".kicad_sch",
        ".log",
        ".md",
        ".pdf",
        ".png",
        ".ps1",
        ".py",
        ".rs",
        ".sh",
        ".sql",
        ".svg",
        ".toml",
        ".ts",
        ".tsx",
        ".txt",
        ".webp",
        ".xlsx",
        ".xml",
        ".yaml",
        ".yml",
        ".zip",
    }
)
_WEB_TLDS = frozenset(
    {
        "ai",
        "app",
        "ar",
        "au",
        "be",
        "biz",
        "br",
        "ca",
        "cc",
        "ch",
        "cloud",
        "club",
        "cn",
        "co",
        "com",
        "de",
        "dev",
        "edu",
        "es",
        "eu",
        "fr",
        "gg",
        "gov",
        "info",
        "in",
        "io",
        "it",
        "jp",
        "kr",
        "live",
        "me",
        "mil",
        "net",
        "news",
        "nl",
        "online",
        "org",
        "page",
        "pro",
        "ru",
        "se",
        "shop",
        "site",
        "tech",
        "tv",
        "uk",
        "us",
        "wiki",
        "xyz",
    }
)

_PATH_LIKE_EXT_RE = re.compile(r"\.[a-z0-9_]{1,10}$", re.IGNORECASE)
_WIN_ABS_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")

_LIST_RE = re.compile(
    r"^(?:list(?:\s+(?:the\s+)?(?:files\s+in|directory|folder|dir))?|ls|dir)\s+(.+)$",
    re.IGNORECASE,
)
_READ_RE = re.compile(
    r"^(?:read(?:\s+(?:the\s+)?file)?|cat)\s+(.+)$",
    re.IGNORECASE,
)
_READ_LINES_SUFFIX_RE = re.compile(
    r"^(.+?)\s+lines?\s+(\d+)\s*(?:to|-|:)\s*(\d+)$",
    re.IGNORECASE,
)
_READ_LINES_PREFIX_RE = re.compile(
    r"^lines?\s+(\d+)\s*(?:to|-|:)\s*(\d+)\s+of\s+(.+)$",
    re.IGNORECASE,
)
_SEARCH_RE = re.compile(
    r"^(?:find|search)(?:\s+files)?(?:\s+(?:for|matching))?\s+(.+)$",
    re.IGNORECASE,
)
_SEARCH_IN_DIR_RE = re.compile(
    r"^(.+?)\s+(?:in|under)\s+(.+)$",
    re.IGNORECASE,
)
_COPY_TO_CLIP_RE = re.compile(
    r"^copy\s+(.+?)\s+to\s+(?:the\s+|my\s+)?clipboard$",
    re.IGNORECASE,
)
_COPY_RE = re.compile(r"^copy\s+(.+)$", re.IGNORECASE)
_LIST_WINDOWS_RE = re.compile(
    r"^(?:(?:list|show)(?:\s+(?:the|all|my|open))*\s+windows|what\s+windows\s+are\s+open)\??$",
    re.IGNORECASE,
)
_FOCUS_WINDOW_RE = re.compile(
    r"^(?:switch\s+to|focus|go\s+to\s+window)\s+(.+)$",
    re.IGNORECASE,
)
_READ_CLIPBOARD_RE = re.compile(
    r"^(?:read(?:\s+(?:the|my))?\s+clipboard"
    r"|(?:show|show\s+me)(?:\s+(?:the|my))?\s+clipboard"
    r"|what(?:'s|\s+is)\s+(?:in|on)\s+(?:my|the)\s+clipboard)\??$",
    re.IGNORECASE,
)
_WAIT_RE = re.compile(
    r"^(?:wait|pause)(?:\s+for)?\s+(\d+(?:\.\d+)?)\s*seconds?\??$",
    re.IGNORECASE,
)
_GREP_RE = re.compile(r"^grep\s+(.+?)\s+in\s+(.+?)\??$", re.IGNORECASE)
MAX_GREP_PATTERN_CHARS = 120
_OPEN_CMD_RE = re.compile(
    r"^(?:(?P<verb>open|launch|start)(?:\s+up)?|(?P<phrasal>pull\s+up|bring\s+up))\s+(?P<rest>.+)$",
    re.IGNORECASE,
)
_START_NON_APP_TARGETS = frozenset(
    {"over", "again", "now", "back", "listening", "recording", "talking", "speaking"}
)

_LOCAL_CONTROL_PHRASES: dict[str, tuple[str, ...]] = {
    "stop": (
        "stop",
        "shut up",
        "quiet",
        "be quiet",
        "hush",
        "enough",
        "stop talking",
        "stop listening",
    ),
    "cancel": (
        "cancel",
        "nevermind",
        "never mind",
        "hide",
        "close",
        "dismiss",
        "go away",
        "close chat",
        "hide chat",
    ),
    "clear_screen": (
        "clear screen",
        "clear annotations",
        "clear overlay",
        "erase screen",
    ),
    "mute": (
        "mute",
        "mute voice",
        "mute yourself",
        "turn off voice",
        "silence mode",
    ),
    "unmute": (
        "unmute",
        "unmute voice",
        "turn on voice",
        "speak again",
        "voice on",
    ),
    "new_chat": (
        "new chat",
        "clear chat",
        "reset chat",
        "start over",
        "new session",
        "fresh chat",
    ),
    "show_history": (
        "show history",
        "open history",
        "history",
    ),
    "open_settings": (
        "open settings",
        "settings",
        "show settings",
    ),
    # Intentionally no privacy_off: disabling Privacy Shield must remain UI-only.
    "privacy_on": (
        "privacy on",
        "privacy shield on",
        "enable privacy shield",
        "shield on",
    ),
    "repeat_answer": (
        "say that again",
        "repeat that answer",
        "repeat what you said",
        "repeat your answer",
        "read that again",
    ),
    "work_mode": (
        "work mode",
        "agent mode",
        "do mode",
        "work buddy",
        "silent mode",
    ),
    "buddy_mode": (
        "buddy mode",
        "chat mode",
        "talk mode",
        "interactive mode",
        "guide mode",
    ),
    "live_mic_off": (
        "done",
        "done now",
        "you're done",
        "youre done",
        "i am done",
        "i'm done",
        "im done",
        "we are done",
        "we're done",
        "were done",
        "that is all",
        "that's all",
        "thats all",
        "that's it",
        "thats it",
        "all done",
        "finished",
        "okay done",
        "ok done",
        "thanks done",
        "thank you ima",
        "thanks ima",
        "done listening",
        "pause listening",
        "exit voice mode",
        "thanks i'm good",
        "goodbye ima",
        "bye ima",
    ),
    "live_mic_on": (
        "stay listening",
        "live voice",
        "continuous mode",
        "keep listening",
        "hands free",
    ),
}
_LOCAL_CONTROL_MAP: dict[str, str] = {
    phrase: kind
    for kind, phrases in _LOCAL_CONTROL_PHRASES.items()
    for phrase in phrases
}


def _normalize_utterance(text: str) -> tuple[str, str] | None:
    """Strip polite wrappers and trailing punctuation, returning ``(request, cleaned)``."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or "\n" in raw or "\r" in raw or len(raw) > MAX_UTTERANCE_CHARS:
        return None

    request = _POLITE_PREFIX_RE.sub("", raw).strip()
    if m_suf := _POLITE_SUFFIX_RE.search(request):
        request = request[: m_suf.start()].rstrip().removesuffix(",").strip()
    if not request:
        return None

    # Normalize curly quotes/apostrophes only on a cleaned probe for non-verbatim commands.
    cleaned = request.replace("\u2019", "'").rstrip(" .!").strip()
    if not cleaned:
        return None
    return request, cleaned


def _unquote(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "\u201c" and s[-1] == "\u201d":
        return s[1:-1]
    return None


def _strip_quotes(s: str) -> str:
    q = _unquote(s)
    return q if q is not None else s.strip()


def _looks_like_url(raw: str) -> str | None:
    """Return normalized http/https URL if ``raw`` is an explicit URL or clear web domain."""
    cand = raw.strip()
    if not cand or any(ch.isspace() or ord(ch) < 32 for ch in cand) or "\\" in cand:
        return None
    if _WIN_ABS_PATH_RE.match(cand):
        return None
    if _SCHEME_RE.match(cand):
        parsed = urlsplit(cand)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return cand
        return None

    # Dictated URLs often end with a trailing sentence period ("open github.com.").
    if cand.endswith(".") and not any(ch in cand for ch in "/#?"):
        cand = cand[:-1]
    if not cand:
        return None

    host_part = re.split(r"[/#?]", cand, maxsplit=1)[0]
    domain, _, port = host_part.partition(":")
    if port and not port.isdecimal():
        return None
    low_domain = domain.lower()
    if any(low_domain.endswith(ext) for ext in _FILE_SUFFIXES):
        return None
    if low_domain == "localhost" and port:
        return f"http://{cand}"
    tld = low_domain.rpartition(".")[2]
    if tld in _WEB_TLDS and _DOMAIN_RE.fullmatch(domain):
        return f"https://{cand}"
    return None


def _looks_like_path(raw: str, *, allow_bare_dir: bool = False) -> bool:
    s = _strip_quotes(raw)
    if not s or len(s) > 260:
        return False
    if s.lower() in _VAGUE_NOUNS:
        return False
    if _WIN_ABS_PATH_RE.match(s) or "/" in s or "\\" in s or s in (".", ".."):
        return True
    if allow_bare_dir and len(s.split()) == 1 and _OPEN_NAME_RE.match(s) and not _ARTICLE_RE.match(s):
        return True
    if not allow_bare_dir and _PATH_LIKE_EXT_RE.search(s):
        return True
    return False


def _resolve_path_str(raw: str, default_root: Path | None) -> str:
    clean = _strip_quotes(raw)
    p = Path(clean)
    if not p.is_absolute() and default_root is not None:
        return str((default_root / p).resolve(strict=False))
    return clean


@dataclass(frozen=True)
class LocalControlCommand:
    """Exact local control utterance matched without invoking the VLM."""

    kind: str
    raw_text: str
    matched_phrase: str


def match_local_control(text: str) -> LocalControlCommand | None:
    """Return a ``LocalControlCommand`` for exact control phrases, else ``None``."""
    parts = _normalize_utterance(text)
    if parts is None:
        return None
    _, cleaned = parts
    phrase = " ".join(cleaned.lower().split())
    kind = _LOCAL_CONTROL_MAP.get(phrase)
    if kind is None:
        return None
    return LocalControlCommand(kind=kind, raw_text=text, matched_phrase=phrase)


@dataclass(frozen=True)
class InstantMatch:
    """Structured deterministic match ready for ActionPolicy + SafetySheet."""

    action_type: ActionType
    args: dict[str, Any]
    summary: str
    spoken_ack: str

    def to_proposal(
        self,
        target_window: WindowInfo | None = None,
        *,
        proposal_id: str | None = None,
    ) -> ActionProposal:
        """Convert this match into an IMA ``ActionProposal`` for policy evaluation."""
        pid = proposal_id or uuid.uuid4().hex
        if self.action_type == ActionType.READ_FILE:
            return ActionProposal(
                id=pid,
                action_type=ActionType.READ_FILE,
                tier=PermissionTier.READ_ONLY,
                payload=str(self.args.get("path") or ""),
                label=self.summary,
                working_dir=self.args.get("line_range"),
                requires_approval=False,
            )
        if self.action_type == ActionType.LIST_DIRECTORY:
            return ActionProposal(
                id=pid,
                action_type=ActionType.LIST_DIRECTORY,
                tier=PermissionTier.READ_ONLY,
                payload=str(self.args.get("path") or ""),
                label=self.summary,
                requires_approval=False,
            )
        if self.action_type == ActionType.SEARCH_FILES:
            return ActionProposal(
                id=pid,
                action_type=ActionType.SEARCH_FILES,
                tier=PermissionTier.READ_ONLY,
                payload=str(self.args.get("pattern") or "*"),
                label=self.summary,
                working_dir=self.args.get("root_dir"),
                requires_approval=False,
            )
        if self.action_type == ActionType.OPEN_APP:
            return ActionProposal(
                id=pid,
                action_type=ActionType.OPEN_APP,
                tier=PermissionTier.LOW_IMPACT,
                payload=str(self.args.get("app") or ""),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.OPEN_URL:
            return ActionProposal(
                id=pid,
                action_type=ActionType.OPEN_URL,
                tier=PermissionTier.LOW_IMPACT,
                payload=str(self.args.get("url") or ""),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.COPY_TO_CLIPBOARD:
            return ActionProposal(
                id=pid,
                action_type=ActionType.COPY_TO_CLIPBOARD,
                tier=PermissionTier.LOW_IMPACT,
                payload=str(self.args.get("payload") or ""),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.LIST_WINDOWS:
            return ActionProposal(
                id=pid,
                action_type=ActionType.LIST_WINDOWS,
                tier=PermissionTier.READ_ONLY,
                payload="",
                label=self.summary,
                requires_approval=False,
            )
        if self.action_type == ActionType.READ_CLIPBOARD:
            return ActionProposal(
                id=pid,
                action_type=ActionType.READ_CLIPBOARD,
                tier=PermissionTier.READ_ONLY,
                payload="",
                label=self.summary,
                requires_approval=False,
            )
        if self.action_type == ActionType.FOCUS_WINDOW:
            return ActionProposal(
                id=pid,
                action_type=ActionType.FOCUS_WINDOW,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"target": str(self.args.get("target") or "")}),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.WAIT:
            return ActionProposal(
                id=pid,
                action_type=ActionType.WAIT,
                tier=PermissionTier.READ_ONLY,
                payload=json.dumps({"seconds": self.args.get("seconds")}),
                label=self.summary,
                requires_approval=False,
            )
        if self.action_type == ActionType.GREP_FILES:
            root_dir = self.args.get("root_dir")
            return ActionProposal(
                id=pid,
                action_type=ActionType.GREP_FILES,
                tier=PermissionTier.READ_ONLY,
                payload=json.dumps({"pattern": str(self.args.get("pattern") or "")}),
                label=self.summary,
                working_dir=str(root_dir) if root_dir is not None else None,
                requires_approval=False,
            )
        if self.action_type == ActionType.PRESS_KEY:
            return ActionProposal(
                id=pid,
                action_type=ActionType.PRESS_KEY,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"keys": str(self.args.get("keys") or "")}),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.SCROLL:
            scroll_payload: dict[str, Any] = {
                "dx": int(self.args.get("dx", 0)),
                "dy": int(self.args.get("dy", 0)),
                "direction": str(self.args.get("direction") or ("up" if int(self.args.get("dy", 0)) > 0 else "down")),
            }
            if target_window is not None and target_window.rect and len(target_window.rect) == 4:
                left, top, right, bottom = (int(v) for v in target_window.rect)
                if right > left and bottom > top:
                    scroll_payload["x"] = (left + right) // 2
                    scroll_payload["y"] = (top + bottom) // 2
            return ActionProposal(
                id=pid,
                action_type=ActionType.SCROLL,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps(scroll_payload),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.WINDOW_CONTROL:
            op = str(self.args.get("op") or "").strip().lower()
            wc_payload: dict[str, Any] = {"op": op}
            if self.args.get("target"):
                wc_payload["target"] = str(self.args["target"])
            if self.args.get("hwnd") is not None:
                wc_payload["hwnd"] = int(self.args["hwnd"])
            return ActionProposal(
                id=pid,
                action_type=ActionType.WINDOW_CONTROL,
                tier=PermissionTier.STATE_CHANGING if op == "close" else PermissionTier.LOW_IMPACT,
                payload=json.dumps(wc_payload),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        if self.action_type == ActionType.UI_PRESS:
            return ActionProposal(
                id=pid,
                action_type=ActionType.UI_PRESS,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps(dict(self.args)),
                label=self.summary,
                target_window=target_window,
                requires_approval=True,
            )
        raise ValueError(f"Unsupported instant action type: {self.action_type!r}")


class InstantCommandMatcher:
    """Deterministic ~1 ms local matcher for obvious desktop/workspace commands."""

    def __init__(
        self,
        *,
        default_root: str | Path | None = None,
        repeat_window_s: float = REPEAT_WINDOW_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._default_root = Path(default_root).resolve(strict=False) if default_root else None
        self.repeat_window_s = float(repeat_window_s)
        self._clock = clock or time.monotonic
        self._last_match: tuple[float, InstantMatch] | None = None

    def reset_repeat(self) -> None:
        """Clear any remembered repeat command."""
        self._last_match = None

    def _remember(self, match_obj: InstantMatch) -> InstantMatch:
        self._last_match = (self._clock(), match_obj)
        return match_obj

    def match_control(self, text: str) -> LocalControlCommand | None:
        """Match exact local control commands without mutating ``_last_match``."""
        return match_local_control(text)

    def match(self, text: str) -> InstantMatch | None:
        """Return an ``InstantMatch`` for clear local commands, else ``None`` for VLM."""
        parts = _normalize_utterance(text)
        if parts is None:
            return None
        request, cleaned = parts

        # 1. Repeat ("again", "one more time", "repeat") within repeat_window_s.
        if _REPEAT_RE.match(cleaned):
            if self._last_match is None:
                return None
            last_ts, last_cmd = self._last_match
            if 0.0 <= (self._clock() - last_ts) <= self.repeat_window_s:
                return self._remember(last_cmd)
            return None

        # 1b. Zero-LLM daily hotkeys (tabs, browser nav, edit, zoom, keys, media).
        phrase_low = " ".join(cleaned.lower().split())
        if hk_entry := _EXACT_HOTKEY_COMMANDS.get(phrase_low):
            keys, summary, ack = hk_entry
            return self._remember(
                InstantMatch(
                    action_type=ActionType.PRESS_KEY,
                    args={"keys": keys},
                    summary=summary,
                    spoken_ack=ack,
                )
            )

        # 1c. Scroll up / down
        if m_scroll := _SCROLL_DIR_RE.match(phrase_low):
            direction = m_scroll.group("dir").lower()
            raw_amt = m_scroll.group("amount")
            notches = max(1, min(20, int(raw_amt))) if raw_amt else 5
            dy = notches if direction == "up" else -notches
            return self._remember(
                InstantMatch(
                    action_type=ActionType.SCROLL,
                    args={"direction": direction, "dx": 0, "dy": dy},
                    summary=f"Scroll {direction}",
                    spoken_ack=f"Scrolling {direction}.",
                )
            )

        # 1d. Window control (minimize / maximize / restore / snap left|right / close window)
        if wc_match := self._match_window_control(cleaned):
            return self._remember(wc_match)

        # 2. open/launch/start [up] | pull up | bring up <url|app> (keep trailing dot before check for URLs).
        if m_open := _OPEN_CMD_RE.fullmatch(request):
            verb = (m_open.group("verb") or "").lower()
            matched = self._match_open(
                m_open.group("rest").strip(),
                is_launch=verb == "launch",
                is_start=verb == "start",
            )
            if matched is not None:
                return self._remember(matched)
            return None

        # 3. copy <text>
        if m_clip := _COPY_TO_CLIP_RE.match(cleaned):
            matched = self._match_copy(m_clip.group(1).strip(), explicit_clipboard=True)
            return self._remember(matched) if matched is not None else None
        if m_copy := _COPY_RE.match(cleaned):
            matched = self._match_copy(m_copy.group(1).strip(), explicit_clipboard=False)
            return self._remember(matched) if matched is not None else None

        # 4. Phase-3 read-only / window / wait fast paths (must precede list/read).
        if _LIST_WINDOWS_RE.match(cleaned):
            return self._remember(
                InstantMatch(
                    action_type=ActionType.LIST_WINDOWS,
                    args={},
                    summary="List open windows",
                    spoken_ack="Listing windows.",
                )
            )
        if _READ_CLIPBOARD_RE.match(cleaned):
            return self._remember(
                InstantMatch(
                    action_type=ActionType.READ_CLIPBOARD,
                    args={},
                    summary="Read clipboard",
                    spoken_ack="Reading clipboard.",
                )
            )
        if m_focus := _FOCUS_WINDOW_RE.match(cleaned):
            matched = self._match_focus(m_focus.group(1).strip())
            return self._remember(matched) if matched is not None else None
        if m_wait := _WAIT_RE.match(cleaned):
            matched = self._match_wait(m_wait.group(1))
            return self._remember(matched) if matched is not None else None
        if m_grep := _GREP_RE.match(cleaned):
            matched = self._match_grep(m_grep.group(1).strip(), m_grep.group(2).strip())
            return self._remember(matched) if matched is not None else None

        # 5. list <path>
        if m_list := _LIST_RE.match(cleaned):
            matched = self._match_list(m_list.group(1).strip())
            return self._remember(matched) if matched is not None else None

        # 5. read <file> [lines X to Y]
        if m_read := _READ_RE.match(cleaned):
            matched = self._match_read(m_read.group(1).strip())
            return self._remember(matched) if matched is not None else None

        # 6. find/search <pattern> [in <dir>]
        if m_search := _SEARCH_RE.match(cleaned):
            matched = self._match_search(m_search.group(1).strip())
            return self._remember(matched) if matched is not None else None

        return None

    def _match_open(self, rest: str, *, is_launch: bool = False, is_start: bool = False) -> InstantMatch | None:
        if not rest:
            return None
        quoted = _unquote(rest)
        candidate = quoted if quoted is not None else rest

        # Try URL first when not explicitly `launch`
        if not is_launch and (quoted is not None or not any(ch.isspace() for ch in candidate)):
            url = _looks_like_url(candidate)
            if url is not None and len(url) <= MAX_OPEN_URL_CHARS:
                host = urlsplit(url).netloc or url
                return InstantMatch(
                    action_type=ActionType.OPEN_URL,
                    args={"url": url},
                    summary=f"Open {host}",
                    spoken_ack=f"Opening {host}.",
                )

        # Otherwise treat as open <app> (only when clean and unambiguous).
        clean = candidate.rstrip(" .!").strip()
        clean = re.sub(r"^(?:the|my)\s+", "", clean, flags=re.IGNORECASE).strip()
        clean = re.sub(r"\s+(?:app|application)$", "", clean, flags=re.IGNORECASE).strip()
        if not clean or len(clean) > MAX_OPEN_APP_CHARS:
            return None
        if clean.lower() in _VAGUE_NOUNS:
            return None
        if is_start and clean.lower() in _START_NON_APP_TARGETS:
            return None
        if _ARTICLE_RE.match(clean):
            return None
        if quoted is None:
            if (
                len(clean.split()) > 4
                or _OPEN_TASKY_RE.search(clean)
                or not _OPEN_NAME_RE.match(clean)
                or clean.lower().startswith("file ")
            ):
                return None
        return InstantMatch(
            action_type=ActionType.OPEN_APP,
            args={"app": clean},
            summary=f"Open {clean}",
            spoken_ack=f"Opening {clean}.",
        )

    def _match_copy(self, rest: str, *, explicit_clipboard: bool) -> InstantMatch | None:
        if not rest:
            return None
        quoted = _unquote(rest)
        if quoted is not None:
            body = quoted
        else:
            body = rest
            low = body.lower()
            if low in _VAGUE_NOUNS:
                return None
            if not explicit_clipboard and _ARTICLE_RE.match(body):
                return None
            if _TASKY_RE.search(body):
                return None
            if explicit_clipboard and _ARTICLE_RE.match(body) and len(body.split()) <= 3:
                return None
        if not body or len(body) > MAX_COPY_CHARS or "\n" in body or not body.isprintable():
            return None
        preview = body if len(body) <= 32 else f"{body[:29]}..."
        return InstantMatch(
            action_type=ActionType.COPY_TO_CLIPBOARD,
            args={"payload": body},
            summary=f"Copy {preview}",
            spoken_ack="Copied to clipboard.",
        )

    def _match_list(self, rest: str) -> InstantMatch | None:
        if not rest:
            return None
        quoted = _unquote(rest)
        has_sep = bool(_WIN_ABS_PATH_RE.match(_strip_quotes(rest)) or "/" in rest or "\\" in rest)
        if quoted is None and not has_sep and _TASKY_RE.search(rest):
            return None
        if quoted is None and has_sep and re.search(r"[,;!?]|\b(?:and|then)\b", rest, re.IGNORECASE):
            return None
        if not _looks_like_path(rest, allow_bare_dir=self._default_root is not None):
            return None
        if quoted is None and rest.lower() in _VAGUE_NOUNS:
            return None
        resolved = _resolve_path_str(rest, self._default_root)
        name = Path(resolved).name or resolved
        return InstantMatch(
            action_type=ActionType.LIST_DIRECTORY,
            args={"path": resolved},
            summary=f"List {name}",
            spoken_ack=f"Listing {name}.",
        )

    def _match_read(self, rest: str) -> InstantMatch | None:
        if not rest:
            return None
        line_range: str | None = None
        target = rest
        if m_pref := _READ_LINES_PREFIX_RE.match(rest):
            line_range = f"{m_pref.group(1)}:{m_pref.group(2)}"
            target = m_pref.group(3).strip()
        elif m_suf := _READ_LINES_SUFFIX_RE.match(rest):
            target = m_suf.group(1).strip()
            line_range = f"{m_suf.group(2)}:{m_suf.group(3)}"

        quoted = _unquote(target)
        has_win_drive = bool(_WIN_ABS_PATH_RE.match(_strip_quotes(target)))
        if quoted is None:
            if target.lower() in _VAGUE_NOUNS or _ARTICLE_RE.match(target):
                return None
            if has_win_drive:
                if re.search(r"[,;!?]|\b(?:and|then)\b", target, re.IGNORECASE):
                    return None
            elif _TASKY_RE.search(target):
                return None
            if len(target.split()) > 2:
                return None
        if not _looks_like_path(target, allow_bare_dir=False):
            return None

        resolved = _resolve_path_str(target, self._default_root)
        args: dict[str, Any] = {"path": resolved}
        if line_range is not None:
            args["line_range"] = line_range
        name = Path(resolved).name or resolved
        return InstantMatch(
            action_type=ActionType.READ_FILE,
            args=args,
            summary=f"Read {name}",
            spoken_ack=f"Reading {name}.",
        )

    def _match_search(self, rest: str) -> InstantMatch | None:
        if not rest:
            return None
        root_dir: str | None = str(self._default_root) if self._default_root is not None else None
        pattern_raw = rest

        if m_in := _SEARCH_IN_DIR_RE.match(rest):
            cand_pat = m_in.group(1).strip()
            cand_dir = m_in.group(2).strip()
            clean_dir = _strip_quotes(cand_dir)
            explicit_dir = _looks_like_path(cand_dir, allow_bare_dir=False)
            bare_subdir = (
                self._default_root is not None
                and _looks_like_path(cand_dir, allow_bare_dir=True)
                and (self._default_root / clean_dir).is_dir()
            )
            if explicit_dir or bare_subdir:
                pattern_raw = cand_pat
                root_dir = _resolve_path_str(cand_dir, self._default_root)
            else:
                return None

        if root_dir is None:
            return None

        quoted = _unquote(pattern_raw)
        if quoted is not None:
            pattern = quoted.strip()
        else:
            pattern = pattern_raw.strip()
            if not pattern or pattern.lower() in _VAGUE_NOUNS:
                return None
            if _ARTICLE_RE.match(pattern) or _TASKY_RE.search(pattern):
                return None
            if len(pattern.split()) > 2 or len(pattern) > 80:
                return None

        if not pattern:
            return None
        return InstantMatch(
            action_type=ActionType.SEARCH_FILES,
            args={"root_dir": root_dir, "pattern": pattern},
            summary=f"Search {pattern}",
            spoken_ack=f"Searching for {pattern}.",
        )

    def _match_focus(self, rest: str) -> InstantMatch | None:
        if not rest:
            return None
        quoted = _unquote(rest)
        target = quoted if quoted is not None else rest
        if quoted is None:
            if _TASKY_RE.search(target) or _OPEN_TASKY_RE.search(target):
                return None
            target = re.sub(r"^(?:the|my)\s+", "", target, flags=re.IGNORECASE).strip()
            if not target or _ARTICLE_RE.match(target):
                return None
        target = target.rstrip(" .!?").strip()
        if not target or len(target) > MAX_OPEN_APP_CHARS or target.lower() in _VAGUE_NOUNS:
            return None
        return InstantMatch(
            action_type=ActionType.FOCUS_WINDOW,
            args={"target": target},
            summary=f"Focus {target}",
            spoken_ack=f"Focusing {target}.",
        )

    def _match_wait(self, raw_seconds: str) -> InstantMatch | None:
        try:
            seconds = float(raw_seconds)
        except ValueError:
            return None
        if not (0.1 <= seconds <= 10.0):
            return None
        secs_text = f"{seconds:g}"
        return InstantMatch(
            action_type=ActionType.WAIT,
            args={"seconds": seconds},
            summary=f"Wait {secs_text}s",
            spoken_ack=f"Waiting {secs_text} seconds.",
        )

    def _match_grep(self, pattern_raw: str, dir_raw: str) -> InstantMatch | None:
        clean_dir = _strip_quotes(dir_raw)
        explicit_dir = _looks_like_path(dir_raw, allow_bare_dir=False)
        bare_subdir = (
            self._default_root is not None
            and _looks_like_path(dir_raw, allow_bare_dir=True)
            and (self._default_root / clean_dir).is_dir()
        )
        if not (explicit_dir or bare_subdir):
            return None
        quoted = _unquote(pattern_raw)
        if quoted is not None:
            pattern = quoted.strip()
        else:
            pattern = pattern_raw.strip()
            if not pattern or pattern.lower() in _VAGUE_NOUNS:
                return None
            if _ARTICLE_RE.match(pattern) or _TASKY_RE.search(pattern):
                return None
        if not pattern or len(pattern) > MAX_GREP_PATTERN_CHARS:
            return None
        root_dir = _resolve_path_str(dir_raw, self._default_root)
        return InstantMatch(
            action_type=ActionType.GREP_FILES,
            args={"root_dir": root_dir, "pattern": pattern},
            summary=f"Grep {pattern}",
            spoken_ack=f"Searching for {pattern}.",
        )

    def _clean_window_target(self, raw_target: str | None) -> str | None:
        if not raw_target:
            return None
        quoted = _unquote(raw_target)
        target = quoted if quoted is not None else raw_target.strip()
        if quoted is None:
            if _TASKY_RE.search(target) or _OPEN_TASKY_RE.search(target):
                return ""
            target = re.sub(r"^(?:the|my|this|active)\s+", "", target, flags=re.IGNORECASE).strip()
            target = re.sub(r"\s+window$", "", target, flags=re.IGNORECASE).strip()
            if not target or _ARTICLE_RE.match(target) or len(target.split()) > 3:
                return ""
        target = target.rstrip(" .!?").strip()
        if not target or len(target) > MAX_OPEN_APP_CHARS or target.lower() in _VAGUE_NOUNS:
            return ""
        return target

    def _match_window_control(self, cleaned: str) -> InstantMatch | None:
        if m_snap := _WIN_CTRL_SNAP_RE.match(cleaned):
            side = m_snap.group("side").lower()
            op = f"snap_{side}"
            raw_target = m_snap.group("target")
            target = self._clean_window_target(raw_target)
            if raw_target and not target:
                return None
            args: dict[str, Any] = {"op": op}
            if target:
                args["target"] = target
            label = f"Snap {target} {side}" if target else f"Snap window {side}"
            return InstantMatch(
                action_type=ActionType.WINDOW_CONTROL,
                args=args,
                summary=label,
                spoken_ack=f"Snapping {side}.",
            )

        if m_close := _WIN_CTRL_CLOSE_RE.match(cleaned):
            raw_target = m_close.group("target")
            target = self._clean_window_target(raw_target)
            if raw_target and not target:
                return None
            args = {"op": "close"}
            if target:
                args["target"] = target
            label = f"Close {target} window" if target else "Close window"
            return InstantMatch(
                action_type=ActionType.WINDOW_CONTROL,
                args=args,
                summary=label,
                spoken_ack="Closing window.",
            )

        if m_simple := _WIN_CTRL_SIMPLE_RE.match(cleaned):
            raw_op = m_simple.group("op").lower()
            op = "restore" if raw_op == "unmaximize" else raw_op
            raw_target = m_simple.group("target")
            if raw_op == "restore" and not raw_target and cleaned.strip().lower() == "restore":
                return None
            target = self._clean_window_target(raw_target)
            if raw_target and not target:
                return None
            args = {"op": op}
            if target:
                args["target"] = target
            verb = op.capitalize()
            label = f"{verb} {target}" if target else f"{verb} window"
            return InstantMatch(
                action_type=ActionType.WINDOW_CONTROL,
                args=args,
                summary=label,
                spoken_ack=f"{verb[:-1]}ing window." if verb.endswith("e") else f"{verb}ing window.",
            )

        return None


def _iter_ui_elements(ui_table: Any) -> list[Any]:
    if ui_table is None:
        return []
    elements = getattr(ui_table, "elements", None)
    if elements is not None:
        return list(elements)
    if isinstance(ui_table, (list, tuple)):
        return list(ui_table)
    try:
        return list(ui_table)
    except TypeError:
        return []


def _valid_element_rect(el: Any) -> tuple[int, int, int, int] | None:
    rect = getattr(el, "rect", None)
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    try:
        left, top, width, height = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return (left, top, width, height)


def _is_eligible_uia_target(el: Any) -> tuple[bool, str, tuple[int, int, int, int] | None]:
    name = " ".join(str(getattr(el, "name", "") or "").split()).strip()
    if not name:
        return False, "", None
    role = str(getattr(el, "role", "") or "").strip()
    role_low = role.lower()
    if getattr(el, "is_enabled", True) is False:
        return False, "", None
    if getattr(el, "is_offscreen", False) is True or getattr(el, "visible", True) is False:
        return False, "", None
    if getattr(el, "is_static", False) is True and role_low in _UIA_NON_CLICKABLE_ROLES:
        return False, "", None
    if role_low in _UIA_NON_CLICKABLE_ROLES:
        return False, "", None
    if (
        bool(getattr(el, "is_password", False))
        or "password" in role_low
        or bool(_PASSWORD_CONTROL_RE.search(name))
    ):
        return False, "", None
    rect = _valid_element_rect(el)
    if rect is None:
        return False, "", None
    return True, name, rect


def match_uia_button(
    text: str,
    ui_table: Any,
    *,
    window_info: Any = None,
) -> ActionProposal | None:
    """Bind ``click/press/hit <label>`` directly to a single unambiguous visible non-password UIA control.

    Returns an ``ActionProposal(action_type=ActionType.UI_PRESS)`` when exactly 1 eligible
    control matches ``<label>`` (exact match checked first, then substring); returns ``None``
    when 0 or >=2 controls match so ambiguous utterances fall through to the VLM.
    """
    if ui_table is None:
        return None
    parts = _normalize_utterance(text)
    if parts is None:
        return None
    _, cleaned = parts
    m = _UIA_BUTTON_CMD_RE.match(cleaned)
    if m is None:
        return None

    verb = m.group("verb").lower()
    raw_target = (m.group("target") or "").strip()
    explicit_button = bool(m.group("btn"))
    quoted = _unquote(raw_target)
    query = (quoted if quoted is not None else raw_target).strip()
    if not query or len(query) > MAX_UIA_LABEL_CHARS:
        return None
    query_norm = " ".join(query.lower().split())
    if not query_norm:
        return None
    if verb in ("press", "hit") and not explicit_button and query_norm in _BARE_KEY_NAMES:
        return None
    if quoted is None:
        if query_norm in _UIA_VAGUE_PRONOUNS or _TASKY_RE.search(query):
            return None
        if len(query_norm.split()) > 6:
            return None

    eligible: list[tuple[Any, str, str, tuple[int, int, int, int]]] = []
    for el in _iter_ui_elements(ui_table):
        ok, clean_name, rect = _is_eligible_uia_target(el)
        if not ok or rect is None:
            continue
        eligible.append((el, clean_name, clean_name.lower(), rect))

    if not eligible:
        return None

    exact = [item for item in eligible if item[2] == query_norm]
    if len(exact) == 1:
        chosen = exact[0]
    elif len(exact) >= 2:
        return None
    else:
        wb_re = re.compile(rf"(?<!\w){re.escape(query_norm)}(?!\w)", re.IGNORECASE)
        partial = [item for item in eligible if wb_re.search(item[2])]
        if len(partial) != 1:
            return None
        chosen = partial[0]

    el, clean_name, _, rect = chosen
    left, top, width, height = rect
    cx = left + width // 2
    cy = top + height // 2
    role = str(getattr(el, "role", "") or "Button").strip() or "Button"
    el_id = str(getattr(el, "id", "") or "").strip()
    payload = {
        "element_id": el_id,
        "element_name": clean_name,
        "element_role": role,
        "rect": [left, top, width, height],
        "x": cx,
        "y": cy,
        "prefer_uia": True,
    }
    return ActionProposal(
        id=uuid.uuid4().hex,
        action_type=ActionType.UI_PRESS,
        tier=PermissionTier.LOW_IMPACT,
        payload=json.dumps(payload),
        label=f'Press "{clean_name}"',
        target_window=window_info if isinstance(window_info, WindowInfo) else None,
        requires_approval=True,
    )


_DEFAULT_PROBE_MATCHER = InstantCommandMatcher()


def is_non_visual_instant_text(
    text: str,
    *,
    matcher: InstantCommandMatcher | None = None,
) -> bool:
    """Return ``True`` if ``text`` resolves to a local control or non-visual instant command.

    Used by ``handle_voice_turn`` to skip or cancel unnecessary screenshot captures.
    Does not mutate ``matcher`` repeat history.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    if match_local_control(text) is not None:
        return True
    probe = matcher if matcher is not None else _DEFAULT_PROBE_MATCHER
    saved_last = probe._last_match
    try:
        matched = probe.match(text)
    finally:
        probe._last_match = saved_last
    return matched is not None and matched.action_type in _NON_VISUAL_INSTANT_ACTIONS
