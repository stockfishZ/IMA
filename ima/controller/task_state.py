"""Compact rolling task-state ledger and names-first screenshot policy."""

from __future__ import annotations

import ntpath
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

TASK_STATE_HEADER = "[TASK STATE]"
DEFAULT_MAX_LEDGER_ENTRIES = 20
DEFAULT_RENDER_ENTRIES = 12
DEFAULT_MIN_UIA_CONTROLS = 4
DEFAULT_LEDGER_TTL_S = 600.0

_CONTINUATION_RE = re.compile(
    r"^\s*(?:please\s+)?(?:"
    r"continue|keep\s+going|resume|go\s+on|carry\s+on|finish\s+it|next\s+step"
    r")(?:\s+please|\s+from\s+there)?\s*[.!?]*\s*$",
    re.IGNORECASE,
)


def _collapse_line(text: str, max_len: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 1)].rstrip() + "…"


def _format_target_text(tool: str, args: dict[str, Any] | None = None, proposal: Any = None) -> str:
    """Build a short, human-readable target descriptor for a ledger row."""
    data = args if isinstance(args, dict) else {}
    raw_tool = str(tool or "").strip().lower()

    if raw_tool == "open_app":
        app = str(data.get("app") or getattr(proposal, "payload", "") or data.get("payload") or "").strip()
        return f'"{_collapse_line(app, 40)}"' if app else ""
    if raw_tool in ("read_file", "list_directory", "write_file", "patch_file"):
        path = str(data.get("path") or getattr(proposal, "working_dir", "") or getattr(proposal, "payload", "") or "").strip()
        name = ntpath.basename(path.rstrip("/\\")) or path
        return f'"{_collapse_line(name, 40)}"' if name else ""
    if raw_tool in ("search_files", "grep_files"):
        pat = str(data.get("pattern") or getattr(proposal, "payload", "") or "").strip()
        return f'"{_collapse_line(pat, 36)}"' if pat else ""
    if raw_tool == "focus_window":
        target = str(data.get("target") or getattr(proposal, "payload", "") or "").strip()
        return f'"{_collapse_line(target, 40)}"' if target else ""
    if raw_tool == "list_windows":
        mw = data.get("max_windows")
        return f"{mw} windows" if mw else "all"
    if raw_tool == "read_clipboard":
        return "clipboard"
    if raw_tool == "wait":
        sec = data.get("seconds")
        return f"{sec}s" if sec is not None else ""
    if raw_tool == "open_url":
        url = str(data.get("url") or getattr(proposal, "payload", "") or "").strip()
        return f'"{_collapse_line(url, 40)}"' if url else ""
    if raw_tool == "press_key":
        keys = data.get("keys", data.get("key", ""))
        if isinstance(keys, (list, tuple)):
            keys = "+".join(str(k) for k in keys)
        keys_str = str(keys or "").strip()
        return f'"{_collapse_line(keys_str, 28)}"' if keys_str else ""
    if raw_tool == "scroll":
        dy = data.get("dy", data.get("amount"))
        dx = data.get("dx")
        parts: list[str] = []
        if dy not in (None, 0):
            parts.append(f"dy={dy}")
        if dx not in (None, 0):
            parts.append(f"dx={dx}")
        return ",".join(parts) or "wheel"
    if raw_tool in ("type_text", "ui_set_value"):
        val = str(data.get("text") if "text" in data else data.get("value") or "")
        return f'"{_collapse_line(val, 28)}"' if val else ""
    if raw_tool == "inspect_region":
        box = data.get("box_2d")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            return f"[{', '.join(str(int(round(float(v)))) for v in box)}]"
        return "region"

    eid = str(data.get("element_id") or "").strip()
    label = str(data.get("element_name") or data.get("label") or getattr(proposal, "label", "") or "").strip()
    if eid and not eid.startswith("#"):
        eid = f"#{eid}"
    if eid and label:
        return f'{eid} "{_collapse_line(label, 32)}"'
    if eid:
        return eid
    if label:
        return f'"{_collapse_line(label, 36)}"'
    pt = data.get("point_2d")
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        try:
            return f"[{int(round(float(pt[0])))}, {int(round(float(pt[1])))}]"
        except (TypeError, ValueError):
            pass
    return ""


def is_continuation_prompt(text: str) -> bool:
    """Return True for short user utterances asking to resume a paused task."""
    return bool(_CONTINUATION_RE.match(text or ""))


_OVERLAY_ACTIONS = frozenset({"click", "double_click", "right_click", "ui_press"})
_OVERLAY_SUBSTRINGS = (
    "menu",
    "combobox",
    "combo box",
    "dropdown",
    "drop-down",
    "drop down",
    "expand",
    "options",
)
_OVERLAY_WORD_RE = re.compile(r"\b(?:tab(?:item|s)?|more)\b", re.IGNORECASE)


def action_may_open_overlay(
    action_name: str,
    target_role: str = "",
    target_name: str = "",
) -> bool:
    """Return True when an action is likely to open a popup, menu, dropdown, or tab overlay."""
    action = str(action_name or "").strip().lower()
    if action == "right_click":
        return True
    if action not in _OVERLAY_ACTIONS:
        return False
    combined = f"{str(target_role or '').strip()} {str(target_name or '').strip()}".lower()
    if any(tok in combined for tok in _OVERLAY_SUBSTRINGS):
        return True
    return bool(_OVERLAY_WORD_RE.search(combined))


def should_attach_screenshot(
    *,
    is_first_round: bool,
    window_changed: bool,
    ui_control_count: int,
    force_visual: bool = False,
    action_may_open_popup: bool = False,
    min_uia_controls: int = DEFAULT_MIN_UIA_CONTROLS,
) -> bool:
    """Names-first rule: send pixels when first round, window switched, popup likely, forced, or canvas UI."""
    if is_first_round or window_changed or force_visual or action_may_open_popup:
        return True
    return int(ui_control_count) < max(1, int(min_uia_controls))


class OscillationTracker:
    """Detect alternating no-change 2-cycles [A, B, A, B] on the same window handle."""

    def __init__(self, window_size: int = 6) -> None:
        self.window_size = max(4, int(window_size))
        self._history: deque[tuple[str, bool, int]] = deque(maxlen=self.window_size)

    def record(self, action_sig: str, screen_changed: bool, hwnd: int) -> None:
        """Record one executed action signature, change flag, and foreground hwnd."""
        self._history.append((_collapse_line(action_sig, 80), bool(screen_changed), int(hwnd)))

    def reset(self) -> None:
        """Clear recorded action history."""
        self._history.clear()

    def detect_cycle(self) -> tuple[str, str] | None:
        """Return (A, B) if the last 4 records form an alternating no-change cycle on one hwnd."""
        if len(self._history) < 4:
            return None
        (a1, c1, h1), (b1, c2, h2), (a2, c3, h3), (b2, c4, h4) = list(self._history)[-4:]
        if c1 or c2 or c3 or c4:
            return None
        if not (h1 == h2 == h3 == h4):
            return None
        if not a1 or not b1 or a1 == b1:
            return None
        if a1 == a2 and b1 == b2:
            return (a1, b1)
        return None


def format_action_target(tool: str, args: dict[str, Any] | None = None, proposal: Any = None) -> str:
    """Public helper returning a compact target string for ledger recording."""
    return _format_target_text(tool, args=args, proposal=proposal)


@dataclass(slots=True)
class TaskActionEntry:
    """Single recorded step in a turn's rolling task ledger."""

    step: int
    tool: str
    target: str
    outcome: str
    window_title: str = ""


@dataclass(slots=True)
class TaskStateLedger:
    """Bounded rolling ledger preserving task history across screenshot-pruned rounds."""

    goal: str
    entries: list[TaskActionEntry] = field(default_factory=list)
    active_window: str = ""
    paused_reason: str | None = None
    last_step: int = 0
    max_entries: int = DEFAULT_MAX_LEDGER_ENTRIES
    dropped_entries: int = 0
    updated_at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.goal = _collapse_line(self.goal, 120)
        self.active_window = _collapse_line(self.active_window, 80)
        self.max_entries = max(1, int(self.max_entries))

    def record(
        self,
        tool: str,
        target: str,
        outcome: str,
        window_title: str = "",
    ) -> TaskActionEntry:
        """Append one bounded action entry and update active window / step counter."""
        self.last_step += 1
        clean_win = _collapse_line(window_title, 80) if window_title else ""
        if clean_win:
            self.active_window = clean_win
        entry = TaskActionEntry(
            step=self.last_step,
            tool=_collapse_line(tool, 32),
            target=_collapse_line(target, 48),
            outcome=_collapse_line(outcome, 48),
            window_title=clean_win,
        )
        self.entries.append(entry)
        while len(self.entries) > self.max_entries:
            self.entries.pop(0)
            self.dropped_entries += 1
        self.updated_at = time.monotonic()
        return entry

    def is_fresh(self, ttl_s: float = DEFAULT_LEDGER_TTL_S, *, now: float | None = None) -> bool:
        """Return True if the ledger was updated within ``ttl_s`` seconds."""
        current = time.monotonic() if now is None else now
        return (current - self.updated_at) <= max(0.0, float(ttl_s))

    def render_prompt_block(self, max_entries: int = DEFAULT_RENDER_ENTRIES) -> str:
        """Render an ultra-compact (~80-150 token) prompt block without image payload."""
        limit = max(1, int(max_entries))
        shown = self.entries[-limit:]
        omitted = self.dropped_entries + max(0, len(self.entries) - len(shown))

        lines = [TASK_STATE_HEADER]
        lines.append(f"Goal: {self.goal or '(current task)'}")
        if self.active_window:
            lines.append(f"Window: {self.active_window}")
        if self.paused_reason:
            lines.append(f"Paused: {_collapse_line(self.paused_reason, 80)}")
        lines.append("Completed steps:")
        if omitted > 0:
            lines.append(f"(... {omitted} earlier step(s) omitted)")
        if not shown:
            lines.append("(none yet)")
        else:
            for entry in shown:
                call_txt = f"{entry.tool}({entry.target})" if entry.target else f"{entry.tool}()"
                lines.append(f"{entry.step}. {call_txt} -> {entry.outcome}")
        lines.append("Rule: Do not repeat steps marked ok unless the screen reverted.")
        return "\n".join(lines)
