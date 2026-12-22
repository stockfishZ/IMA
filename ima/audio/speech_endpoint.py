"""Dynamic noise-floor VAD (RoomEar) and smart incomplete-sentence endpointing."""

from __future__ import annotations

import re
from collections import deque

_UNFINISHED_WORDS = frozenset(
    {
        "and",
        "then",
        "the",
        "a",
        "an",
        "to",
        "for",
        "of",
        "in",
        "on",
        "with",
        "my",
        "or",
        "um",
        "uh",
        "umm",
        "uhh",
        "so",
        "also",
        "called",
        "from",
        "at",
        "into",
        "because",
        "but",
        "that",
        "if",
        "when",
        "while",
        "which",
        "like",
        "just",
        "well",
        "maybe",
        "about",
        "next",
        "after",
        "before",
        "until",
    }
)

_NEEDS_OBJECT_WORDS = frozenset(
    {
        "open",
        "close",
        "search",
        "play",
        "type",
        "write",
        "click",
        "send",
        "find",
        "show",
        "make",
        "create",
        "set",
        "go",
        "switch",
        "scroll",
        "select",
        "launch",
        "start",
        "quit",
        "delete",
        "add",
        "put",
        "take",
        "copy",
        "paste",
        "read",
        "turn",
        "press",
        "use",
        "move",
        "drag",
        "tell",
        "ask",
        "email",
        "remind",
        "schedule",
        "summarize",
        "please",
        "could",
        "would",
        "where",
        "how",
        "why",
        "who",
        "up",
    }
)

_KNOWN_APPS = frozenset(
    {
        "chrome",
        "edge",
        "firefox",
        "brave",
        "discord",
        "spotify",
        "notepad",
        "calculator",
        "calc",
        "explorer",
        "code",
        "vscode",
        "terminal",
        "safari",
        "slack",
        "notion",
        "figma",
        "zoom",
        "whatsapp",
        "telegram",
        "youtube",
        "gmail",
        "settings",
        "ltspice",
        "kicad",
    }
)

_STOP_PHRASES = frozenset(
    {
        "stop",
        "stop now",
        "cancel",
        "never mind",
        "nevermind",
        "please stop",
    }
)

_WORD_RE = re.compile(r"[a-z0-9']+")
_TRAILING_INCOMPLETE_PUNCT = (",", "...", "…", "-")


class RoomEar:
    """Adaptive rolling-floor voice detector with hysteresis and soft-ending hold."""

    def __init__(
        self,
        *,
        min_start_thresh: float = 0.006,
        min_sustain_thresh: float = 0.0025,
        onset_s: float = 0.039,
        offset_s: float = 0.119,
        bin_s: float = 0.05,
        min_floor_bins: int = 4,
        max_floor_bins: int = 60,
        loudest_decay_per_10ms: float = 0.998,
    ) -> None:
        self.min_start_thresh = max(0.0, float(min_start_thresh))
        self.min_sustain_thresh = max(0.0, float(min_sustain_thresh))
        self.onset_s = max(0.0, float(onset_s))
        self.offset_s = max(0.0, float(offset_s))
        self.bin_s = max(0.01, float(bin_s))
        self.min_floor_bins = max(1, int(min_floor_bins))
        self.max_floor_bins = max(self.min_floor_bins, int(max_floor_bins))
        self.loudest_decay_per_10ms = float(loudest_decay_per_10ms)

        self._recent: deque[float] = deque(maxlen=self.max_floor_bins)
        self.voiced: bool = False
        self.onset: float | None = None
        self.last_voice: float | None = None
        self.quiet: float = 0.0
        self.floor: float = 0.0
        self.loudest: float = 0.0

        self._bin_sum: float = 0.0
        self._bin_count: int = 0
        self._bin_elapsed: float = 0.0
        self._above_s: float = 0.0
        self._elapsed: float = 0.0

    def reset(self) -> None:
        """Reset all learned floor, peak, and speech-tracking state."""
        self._recent.clear()
        self.voiced = False
        self.onset = None
        self.last_voice = None
        self.quiet = 0.0
        self.floor = 0.0
        self.loudest = 0.0
        self._bin_sum = 0.0
        self._bin_count = 0
        self._bin_elapsed = 0.0
        self._above_s = 0.0
        self._elapsed = 0.0

    def clear_voice_state(self) -> None:
        """Drop transient onset/peak state (e.g. rejected click) while keeping learned floor."""
        self.voiced = False
        self.onset = None
        self.last_voice = None
        self.quiet = 0.0
        self.loudest = 0.0
        self._above_s = 0.0

    def threshold(self, *, voiced: bool | None = None) -> float:
        """Return the current hysteresis threshold for start or sustain mode."""
        active = self.voiced if voiced is None else voiced
        if active:
            return max(self.min_sustain_thresh, self.floor * 1.8, self.loudest * 0.10)
        return max(self.min_start_thresh, self.floor * 3.0)

    def feed(self, level: float, frame_s: float = 0.03) -> str | None:
        """Consume one frame RMS level and return ``'began'``, ``'ended'``, or ``None``."""
        lvl = max(0.0, float(level))
        dt = max(0.0, float(frame_s))
        self._elapsed += dt

        self._bin_sum += lvl
        self._bin_count += 1
        self._bin_elapsed += dt
        if self._bin_elapsed >= self.bin_s - 1e-9:
            self._recent.append(self._bin_sum / self._bin_count)
            self._bin_sum = 0.0
            self._bin_count = 0
            self._bin_elapsed = 0.0

        self.floor = min(self._recent) if len(self._recent) >= self.min_floor_bins else 0.0

        decay = self.loudest_decay_per_10ms ** (dt / 0.01) if dt > 0.0 else 1.0
        self.loudest = max(lvl, self.loudest * decay)
        line = self.threshold(voiced=self.voiced)

        if lvl >= line:
            self.quiet = 0.0
            if self.voiced:
                self.last_voice = self._elapsed
                return None
            self._above_s += dt
            if self._above_s >= self.onset_s - 1e-9:
                self.voiced = True
                self.onset = max(0.0, self._elapsed - self._above_s)
                self.last_voice = self._elapsed
                return "began"
            return None

        self._above_s = 0.0
        self.quiet += dt
        if self.voiced and self.quiet >= self.offset_s - 1e-9:
            self.voiced = False
            return "ended"
        return None


def _normalize_words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def incomplete_pause_seconds(
    text: str,
    *,
    base_silence_s: float = 1.2,
    unfinished_silence_s: float = 2.2,
    object_silence_s: float = 1.6,
    short_app_silence_s: float = 0.6,
) -> float:
    """Return adaptive trailing-silence wait duration based on partial transcript completeness."""
    raw = (text or "").strip()
    if not raw:
        return base_silence_s

    ends_incomplete_punct = raw.endswith(_TRAILING_INCOMPLETE_PUNCT)
    words = _normalize_words(raw)
    if not words:
        return max(base_silence_s, object_silence_s) if ends_incomplete_punct else base_silence_s

    last = words[-1]
    if last in _UNFINISHED_WORDS:
        return max(base_silence_s, unfinished_silence_s)
    if ends_incomplete_punct:
        return max(base_silence_s, object_silence_s)
    if last in _NEEDS_OBJECT_WORDS:
        return max(base_silence_s, object_silence_s)

    if len(words) == 2 and words[0] in ("open", "launch") and words[1] in _KNOWN_APPS:
        return min(base_silence_s, short_app_silence_s)
    if (
        len(words) == 3
        and words[0] in ("switch", "go")
        and words[1] == "to"
        and words[2] in _KNOWN_APPS
    ):
        return min(base_silence_s, short_app_silence_s)

    return base_silence_s


def is_stop_phrase(text: str) -> bool:
    """Return True for exact stop/cancel commands that should end listening immediately."""
    normalized = " ".join(_normalize_words(text))
    return normalized in _STOP_PHRASES


def is_too_short_click(voiced_duration_s: float, min_speech_s: float = 0.15) -> bool:
    """Return True when detected voiced audio is shorter than a real spoken word."""
    return float(voiced_duration_s) < float(min_speech_s)
