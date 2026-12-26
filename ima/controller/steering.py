"""3-level live steering mailbox and end-of-speech capture refresh helpers."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from typing import Any

LIVE_STEERING_HEADER = "[LIVE USER STEERING — UPDATE PLAN IMMEDIATELY]"
VOICE_CAPTURE_REFRESH_ELAPSED_S = 1.5
VOICE_CAPTURE_REFRESH_CURSOR_PX = 80.0


def format_live_steering_message(steer_text: str) -> str:
    """Format a live user correction block instructing the model to re-plan on the fresh screen."""
    clean = " ".join(str(steer_text or "").split())
    return (
        f"{LIVE_STEERING_HEADER}\n"
        f'The user interrupted while you were acting and said: "{clean}"\n'
        "Instructions:\n"
        "- Immediately update your plan to follow the user's correction.\n"
        "- Abandon any wrong target, item, or flow (for example a wrong email, tab, file, or button) "
        "and redirect immediately to what the user meant.\n"
        "- Treat the freshly captured screenshot and UI controls attached here as the current screen state."
    )


def get_cursor_pos_safe() -> tuple[int, int] | None:
    """Best-effort query of current cursor position via ima.vision.capture.get_cursor_pos."""
    try:
        from ima.vision import capture as capture_mod

        fn = getattr(capture_mod, "get_cursor_pos", None)
        if callable(fn):
            pos = fn()
            if isinstance(pos, (tuple, list)) and len(pos) == 2:
                return (int(pos[0]), int(pos[1]))
    except Exception:
        pass
    return None


def should_refresh_voice_capture(
    *,
    elapsed_s: float,
    initial_hwnd: int | None,
    current_hwnd: int | None,
    initial_cursor: tuple[int, int] | None,
    current_cursor: tuple[int, int] | None,
    max_elapsed_s: float = VOICE_CAPTURE_REFRESH_ELAPSED_S,
    max_cursor_px: float = VOICE_CAPTURE_REFRESH_CURSOR_PX,
) -> tuple[bool, str]:
    """Return ``(should_refresh, reason)`` for Phase 2B end-of-speech capture freshness."""
    if float(elapsed_s) > float(max_elapsed_s):
        return True, f"elapsed={elapsed_s:.2f}s"
    if (
        initial_hwnd is not None
        and current_hwnd is not None
        and int(initial_hwnd) != 0
        and int(current_hwnd) != 0
        and int(initial_hwnd) != int(current_hwnd)
    ):
        return True, f"hwnd_changed={initial_hwnd}->{current_hwnd}"
    if initial_cursor is not None and current_cursor is not None:
        dist = math.hypot(
            float(current_cursor[0]) - float(initial_cursor[0]),
            float(current_cursor[1]) - float(initial_cursor[1]),
        )
        if dist > float(max_cursor_px):
            return True, f"cursor_moved={dist:.0f}px"
    return False, ""


class SteeringMailbox:
    """Thread-safe 3-level interrupt mailbox shared between audio/UI threads and the active turn loop.

    Levels:
    - Level 1 (``voice_hold_event``): set immediately on speech onset so the next Win32 click pauses (<50 ms).
    - Level 2 (``steer_interrupt_event`` + queue): set when a completed steering utterance or HUD text arrives.
    - Level 3 (``turn_cancel``): external hard-cancel event (F12, physical takeover, or spoken "stop").
    """

    def __init__(self) -> None:
        self.voice_hold_event = threading.Event()
        self.steer_interrupt_event = threading.Event()
        self._lock = threading.Lock()
        self._pending: deque[str] = deque()
        self._voice_hold_since: float | None = None

    def set_voice_hold(self, holding: bool) -> None:
        """Set or release the immediate voice-hold pause gate (thread-safe)."""
        with self._lock:
            if holding:
                if not self.voice_hold_event.is_set():
                    self._voice_hold_since = time.monotonic()
                self.voice_hold_event.set()
            else:
                self.voice_hold_event.clear()
                self._voice_hold_since = None

    def is_voice_held(self) -> bool:
        """Return True while the user is actively speaking a steering utterance."""
        return self.voice_hold_event.is_set()

    def enqueue_steer(self, text: str) -> bool:
        """Enqueue a completed steering correction and signal steer_interrupt_event (thread-safe)."""
        clean = " ".join(str(text or "").split())
        if not clean:
            return False
        with self._lock:
            self._pending.append(clean)
            self.steer_interrupt_event.set()
            self.voice_hold_event.clear()
            self._voice_hold_since = None
        return True

    def has_pending_steer(self) -> bool:
        """Return True when one or more steering messages are queued (thread-safe)."""
        with self._lock:
            return bool(self._pending)

    def drain_steers(self) -> str:
        """Atomically pop and join all pending steering utterances, clearing steer_interrupt_event."""
        with self._lock:
            if not self._pending:
                self.steer_interrupt_event.clear()
                return ""
            items = list(self._pending)
            self._pending.clear()
            self.steer_interrupt_event.clear()
            self.voice_hold_event.clear()
            self._voice_hold_since = None
        return "\n".join(items)

    def clear(self) -> None:
        """Clear all queued steers and reset both events."""
        with self._lock:
            self._pending.clear()
            self.voice_hold_event.clear()
            self.steer_interrupt_event.clear()
            self._voice_hold_since = None

    async def wait_if_voice_held(
        self,
        turn_cancel: threading.Event,
        max_wait_s: float = 15.0,
        *,
        poll_interval_s: float = 0.015,
    ) -> bool:
        """Pause cleanly while ``voice_hold_event`` is set.

        Returns ``True`` if the hold resolved to a steer, released, or timed out cleanly;
        returns ``False`` if ``turn_cancel`` was set (hard cancel).
        """
        if turn_cancel.is_set():
            return False
        if not self.voice_hold_event.is_set() or self.has_pending_steer():
            return True
        deadline = time.monotonic() + max(0.05, float(max_wait_s))
        step = max(0.005, min(0.05, float(poll_interval_s)))
        while self.voice_hold_event.is_set():
            if turn_cancel.is_set():
                return False
            if self.has_pending_steer():
                self.set_voice_hold(False)
                return True
            if time.monotonic() >= deadline:
                self.set_voice_hold(False)
                return True
            await asyncio.sleep(step)
        return not turn_cancel.is_set()

    async def wait_settle(
        self,
        settle_s: float,
        turn_cancel: threading.Event,
        *,
        max_voice_wait_s: float = 15.0,
        poll_interval_s: float = 0.02,
    ) -> str:
        """Interruptible settle wait honoring hard cancel, pending steer, and voice hold.

        Returns ``'cancelled'``, ``'steer'``, or ``'ok'``.
        """
        if turn_cancel.is_set():
            return "cancelled"
        if self.has_pending_steer():
            return "steer"
        if self.voice_hold_event.is_set():
            if not await self.wait_if_voice_held(turn_cancel, max_wait_s=max_voice_wait_s):
                return "cancelled"
            if self.has_pending_steer():
                return "steer"

        duration = max(0.0, float(settle_s))
        if duration <= 0.0:
            return "ok"

        deadline = time.monotonic() + duration
        step = max(0.005, min(0.025, float(poll_interval_s)))
        while True:
            if turn_cancel.is_set():
                return "cancelled"
            if self.has_pending_steer():
                return "steer"
            if self.voice_hold_event.is_set():
                if not await self.wait_if_voice_held(turn_cancel, max_wait_s=max_voice_wait_s):
                    return "cancelled"
                if self.has_pending_steer():
                    return "steer"
                # Voice hold released without steer — resume cleanly without extra delay.
                return "ok"
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return "ok"
            await asyncio.sleep(min(step, remaining))


def is_steering_mailbox(obj: Any) -> bool:
    """Duck-type guard helper for SteeringMailbox instances."""
    return isinstance(obj, SteeringMailbox)
