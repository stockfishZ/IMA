"""Compact rolling task-state ledger and names-first screenshot policy."""

from __future__ import annotations

import math
import ntpath
import re
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

TASK_STATE_HEADER = "[TASK STATE]"
DEFAULT_MAX_LEDGER_ENTRIES = 20
DEFAULT_RENDER_ENTRIES = 6
DEFAULT_MAX_PROMPT_TOKENS = 120
DEFAULT_MIN_UIA_CONTROLS = 8
DEFAULT_LEDGER_TTL_S = 600.0
DEFAULT_INTERRUPTED_REHYDRATE_MAX_AGE_S = 60.0
DEFAULT_COORD_QUANT_PX = 24
DEFAULT_ZERO_PROGRESS_LIMIT = 3

_COORD_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)")

_STEER_CORRECTION_RE = re.compile(
    r"\b(?:wrong|not\s+that|not\s+this|instead|meant|other\s+one|different|don't|dont|no\b)",
    re.IGNORECASE,
)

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


def should_rehydrate_interrupted_ledger(
    ledger: Any,
    elapsed_s: float,
    text_prompt: str,
    max_age_s: float = DEFAULT_INTERRUPTED_REHYDRATE_MAX_AGE_S,
) -> bool:
    """Return True when a follow-up prompt arrives shortly after an interrupted/taken-over turn.

    Within ``max_age_s`` (default 60 s), any non-empty prompt inherits the paused ``[TASK STATE]``
    block — not only literal ``"continue"`` / ``"resume"`` phrases — so cross-turn corrections
    like ``"no I meant the other email"`` preserve full context.
    """
    if not isinstance(ledger, TaskStateLedger):
        return False
    if not ledger.paused_reason:
        return False
    if not str(text_prompt or "").strip():
        return False
    age = max(0.0, float(elapsed_s))
    return age <= max(0.0, float(max_age_s))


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


def quantize_action_sig(action_sig: str, *, bucket_px: int = DEFAULT_COORD_QUANT_PX) -> str:
    """Bucket numeric coordinate pairs in ``action_sig`` so near-identical retries collapse."""
    clean = _collapse_line(action_sig, 96)
    step = max(1, int(bucket_px))

    def _bucket(match: re.Match[str]) -> str:
        try:
            a = int(round(float(match.group(1)) / step)) * step
            b = int(round(float(match.group(2)) / step)) * step
            return f"{a},{b}"
        except ValueError:
            return match.group(0)

    return _COORD_PAIR_RE.sub(_bucket, clean)


def _sig_template_and_coords(action_sig: str) -> tuple[str, tuple[tuple[float, float], ...]]:
    coords: list[tuple[float, float]] = []

    def _capture(match: re.Match[str]) -> str:
        coords.append((float(match.group(1)), float(match.group(2))))
        return "<XY>"

    template = _COORD_PAIR_RE.sub(_capture, action_sig)
    return template, tuple(coords)


def _sigs_close(a: str, b: str, *, tol_px: int) -> bool:
    if a == b:
        return True
    ta, ca = _sig_template_and_coords(a)
    tb, cb = _sig_template_and_coords(b)
    if ta != tb or len(ca) != len(cb) or not ca:
        return False
    return all(
        abs(ax - bx) <= tol_px and abs(ay - by) <= tol_px
        for (ax, ay), (bx, by) in zip(ca, cb)
    )


class OscillationTracker:
    """Detect quantized 2/3-cycle oscillations and 3-step zero-progress streaks on one hwnd."""

    def __init__(
        self,
        window_size: int = 6,
        *,
        coord_bucket_px: int = DEFAULT_COORD_QUANT_PX,
        zero_progress_limit: int = DEFAULT_ZERO_PROGRESS_LIMIT,
    ) -> None:
        self.window_size = max(6, int(window_size))
        self.coord_bucket_px = max(1, int(coord_bucket_px))
        self.zero_progress_limit = max(2, int(zero_progress_limit))
        self._history: deque[tuple[str, bool, int]] = deque(maxlen=self.window_size)

    def record(self, action_sig: str, screen_changed: bool, hwnd: int) -> None:
        """Record one executed action signature, pixel/UI change flag, and foreground hwnd."""
        raw = _collapse_line(action_sig, 80)
        self._history.append((raw, bool(screen_changed), int(hwnd)))

    def reset(self) -> None:
        """Clear recorded action history."""
        self._history.clear()

    def detect_cycle(self) -> tuple[str, ...] | None:
        """Return (A, B) for a 2-cycle or (A, B, C) for a 3-cycle of no-change actions on one hwnd."""
        hist = list(self._history)
        tol = self.coord_bucket_px
        if len(hist) >= 4:
            (r1, c1, h1), (r2, c2, h2), (r3, c3, h3), (r4, c4, h4) = hist[-4:]
            if not (c1 or c2 or c3 or c4) and (h1 == h2 == h3 == h4):
                if (
                    r1
                    and r2
                    and not _sigs_close(r1, r2, tol_px=tol)
                    and _sigs_close(r1, r3, tol_px=tol)
                    and _sigs_close(r2, r4, tol_px=tol)
                ):
                    return (r1, r2)
        if len(hist) >= 6:
            (r1, c1, h1), (r2, c2, h2), (r3, c3, h3), (r4, c4, h4), (r5, c5, h5), (r6, c6, h6) = hist[-6:]
            if not (c1 or c2 or c3 or c4 or c5 or c6) and (h1 == h2 == h3 == h4 == h5 == h6):
                distinct = (
                    bool(r1 and r2 and r3)
                    and not _sigs_close(r1, r2, tol_px=tol)
                    and not _sigs_close(r2, r3, tol_px=tol)
                    and not _sigs_close(r1, r3, tol_px=tol)
                )
                if (
                    distinct
                    and _sigs_close(r1, r4, tol_px=tol)
                    and _sigs_close(r2, r5, tol_px=tol)
                    and _sigs_close(r3, r6, tol_px=tol)
                ):
                    return (r1, r2, r3)
        return None

    def zero_progress_streak(self) -> int:
        """Count trailing consecutive no-change steps on the latest hwnd."""
        if not self._history:
            return 0
        last_hwnd = self._history[-1][2]
        streak = 0
        for _raw, changed, hwnd in reversed(self._history):
            if changed or hwnd != last_hwnd:
                break
            streak += 1
        return streak

    def detect_zero_progress(self, limit: int | None = None) -> bool:
        """Return True when trailing no-change steps on one hwnd reach the circuit-breaker limit."""
        threshold = self.zero_progress_limit if limit is None else max(1, int(limit))
        return self.zero_progress_streak() >= threshold

    def check_circuit_breaker(self) -> tuple[str, str] | None:
        """Return ``(kind, reason)`` if oscillation or zero-progress circuit breaker tripped."""
        cycle = self.detect_cycle()
        if cycle is not None:
            return ("oscillation", f"Repeating {len(cycle)}-step no-change cycle: {' -> '.join(cycle)}")
        streak = self.zero_progress_streak()
        if streak >= self.zero_progress_limit:
            return ("zero_progress", f"{streak} consecutive actions with no screen/UI change")
        return None


def format_action_target(tool: str, args: dict[str, Any] | None = None, proposal: Any = None) -> str:
    """Public helper returning a compact target string for ledger recording."""
    return _format_target_text(tool, args=args, proposal=proposal)


def _est_tokens(text: str) -> int:
    return math.ceil(len(text) / 4) if text else 0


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
    """Bounded rolling ledger preserving plan, facts, negative memory, and steps across pruned rounds."""

    goal: str
    entries: list[TaskActionEntry] = field(default_factory=list)
    plan: list[tuple[str, bool]] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    active_window: str = ""
    paused_reason: str | None = None
    last_step: int = 0
    max_entries: int = DEFAULT_MAX_LEDGER_ENTRIES
    max_facts: int = 4
    max_avoid: int = 4
    max_plan: int = 4
    dropped_entries: int = 0
    updated_at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.goal = _collapse_line(self.goal, 96)
        self.active_window = _collapse_line(self.active_window, 64)
        self.max_entries = max(1, int(self.max_entries))

    def set_plan(self, subgoals: Sequence[str]) -> None:
        """Set bounded subgoal checklist items."""
        cleaned = [(_collapse_line(s, 36), False) for s in subgoals if _collapse_line(s, 36)]
        self.plan = cleaned[: self.max_plan]
        self.updated_at = time.monotonic()

    def mark_subgoal_done(self, index: int) -> None:
        """Mark a subgoal done by 0-based index."""
        if 0 <= index < len(self.plan):
            label, _ = self.plan[index]
            self.plan[index] = (label, True)
            self.updated_at = time.monotonic()

    def add_fact(self, fact: str) -> None:
        """Record a deduplicated sticky fact (path, error, clipboard snippet, discovered state)."""
        clean = _collapse_line(fact, 48)
        if not clean:
            return
        if clean in self.facts:
            self.facts.remove(clean)
        self.facts.append(clean)
        if len(self.facts) > self.max_facts:
            del self.facts[: len(self.facts) - self.max_facts]
        self.updated_at = time.monotonic()

    def add_avoid(self, item: str) -> None:
        """Record negative memory (failed target, missing region, blocked path) to prevent retries."""
        clean = _collapse_line(item, 48)
        if not clean:
            return
        if clean in self.avoid:
            self.avoid.remove(clean)
        self.avoid.append(clean)
        if len(self.avoid) > self.max_avoid:
            del self.avoid[: len(self.avoid) - self.max_avoid]
        self.updated_at = time.monotonic()

    def apply_live_steer(self, utterance: str) -> None:
        """Record a live user correction into goal/facts/avoid without losing prior completed context."""
        clean = _collapse_line(utterance, 96)
        if not clean:
            return
        self.paused_reason = None
        base_goal = self.goal.split(" -> ", 1)[0].strip() if self.goal else ""
        if base_goal:
            if len(base_goal) + len(clean) + 4 <= 96:
                self.goal = f"{base_goal} -> {clean}"
            else:
                self.goal = f"{_collapse_line(base_goal, 44)} -> {_collapse_line(clean, 48)}"
        else:
            self.goal = clean
        self.add_fact(f"Steer: {clean}")
        if _STEER_CORRECTION_RE.search(clean):
            if self.entries:
                last = self.entries[-1]
                prev_call = f"{last.tool}({last.target})" if last.target else last.tool
                self.add_avoid(f"Wrong target: {prev_call}")
            else:
                self.add_avoid("Previous target rejected by user")
        self.updated_at = time.monotonic()

    def record(
        self,
        tool: str,
        target: str,
        outcome: str,
        window_title: str = "",
    ) -> TaskActionEntry:
        """Append one bounded action entry and update active window / step counter."""
        self.last_step += 1
        clean_win = _collapse_line(window_title, 64) if window_title else ""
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

    def _render_lines(
        self,
        shown: list[TaskActionEntry],
        omitted: int,
        *,
        include_plan: bool = True,
        include_facts: bool = True,
        include_avoid: bool = True,
    ) -> str:
        lines = [TASK_STATE_HEADER]
        lines.append(f"Goal: {self.goal or '(current task)'}")
        if self.active_window:
            lines.append(f"Window: {self.active_window}")
        if include_plan and self.plan:
            plan_items: list[str] = []
            current_marked = False
            for text, done in self.plan:
                if done:
                    plan_items.append(f"[x]{text}")
                elif not current_marked:
                    plan_items.append(f"[>]{text}")
                    current_marked = True
                else:
                    plan_items.append(f"[ ]{text}")
            lines.append("Plan: " + " | ".join(plan_items))
        if include_facts and self.facts:
            lines.append("Facts: " + "; ".join(self.facts))
        if include_avoid and self.avoid:
            lines.append("Avoid: " + "; ".join(self.avoid))
        if self.paused_reason:
            lines.append(f"Paused: {_collapse_line(self.paused_reason, 72)}")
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

    def render_prompt_block(
        self,
        max_entries: int = DEFAULT_RENDER_ENTRIES,
        *,
        max_tokens: int | None = None,
    ) -> str:
        """Render a bounded <=120-token structured prompt block (Goal/Plan/Facts/Avoid/Steps)."""
        limit = max(1, int(max_entries))
        shown = list(self.entries[-limit:])
        total_omitted = self.dropped_entries + max(0, len(self.entries) - len(shown))
        # Honor explicit large max_entries callers unless max_tokens is explicitly given.
        token_cap = (
            max(32, int(max_tokens))
            if max_tokens is not None
            else (DEFAULT_MAX_PROMPT_TOKENS if limit <= DEFAULT_RENDER_ENTRIES else None)
        )
        rendered = self._render_lines(shown, total_omitted)
        if token_cap is None or _est_tokens(rendered) <= token_cap:
            return rendered

        # Trim oldest shown steps first to stay strictly under token_cap.
        while len(shown) > 1 and _est_tokens(rendered) > token_cap:
            shown.pop(0)
            total_omitted += 1
            rendered = self._render_lines(shown, total_omitted)
        if _est_tokens(rendered) <= token_cap:
            return rendered

        # Next trim facts/avoid/plan length proportionally while preserving the header & rule.
        facts_kept = list(self.facts)
        avoid_kept = list(self.avoid)
        while _est_tokens(rendered) > token_cap and (len(facts_kept) > 1 or len(avoid_kept) > 1):
            if len(facts_kept) >= len(avoid_kept) and len(facts_kept) > 1:
                facts_kept.pop(0)
            elif len(avoid_kept) > 1:
                avoid_kept.pop(0)
            saved_f, saved_a = self.facts, self.avoid
            self.facts, self.avoid = facts_kept, avoid_kept
            rendered = self._render_lines(shown, total_omitted)
            self.facts, self.avoid = saved_f, saved_a
        if _est_tokens(rendered) <= token_cap:
            return rendered

        char_cap = token_cap * 4
        return rendered[: max(1, char_cap - 1)].rstrip() + "…"
