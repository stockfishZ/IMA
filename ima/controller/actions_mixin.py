"""Action execution, safety sheet coordination, and local/instant control mixin."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Sequence
from typing import Any

from ima.actions.instant import (
    InstantMatch,
    LocalControlCommand,
)
from ima.models import (
    ActionProposal,
    ActionResult,
    ActionType,
    AssistantMode,
    AssistantReply,
    CaptureResult,
    ImaState,
    MascotExpression,
    PermissionTier,
)
from ima.telemetry.clock import TurnClock
from ima.vision.guide_grammar import (
    AnnotationKind,
    GuideAnnotation,
)
from ima.controller.prompt_helpers import (
    _accepts_kwarg,
    _capture_window_rect,
    _coerce_int,
    _friendly_app_name,
    _parse_gui_action_json,
)

log = logging.getLogger("ima.main")


def _extract_screen_metrics(screen: Any) -> tuple[float, float, float, float, float, float, float] | None:
    """Return ``(phys_x, phys_y, phys_w, phys_h, log_x, log_y, dpr)`` for a QScreen or duck-typed screen."""
    try:
        dpr = max(0.25, float(screen.devicePixelRatio() or 1.0))
        geom = screen.geometry()
        lx = float(geom.x())
        ly = float(geom.y())
        lw = max(1.0, float(geom.width()))
        lh = max(1.0, float(geom.height()))
    except Exception:
        return None
    phys_rect = getattr(screen, "physical_rect", None)
    if callable(phys_rect):
        try:
            phys_rect = phys_rect()
        except Exception:
            phys_rect = None
    if isinstance(phys_rect, (tuple, list)) and len(phys_rect) == 4:
        px, py, pw, ph = (float(phys_rect[0]), float(phys_rect[1]), float(phys_rect[2]), float(phys_rect[3]))
        return (px, py, max(1.0, pw), max(1.0, ph), lx, ly, dpr)
    # In Qt 6 on Windows (QWindowsScreen), QScreen.geometry().topLeft() is anchored at
    # the monitor's native physical origin while width/height are scaled by 1/dpr.
    return (lx, ly, lw * dpr, lh * dpr, lx, ly, dpr)


def _qt_screens(screens: Sequence[Any] | None = None) -> list[Any]:
    if screens is not None:
        return list(screens)
    try:
        from PySide6.QtGui import QGuiApplication

        if QGuiApplication.instance() is not None:
            return list(QGuiApplication.screens())
    except Exception:
        pass
    return []


def physical_to_logical(
    px_x: float,
    px_y: float,
    *,
    screens: Sequence[Any] | None = None,
    fallback_dpr: float = 1.0,
) -> tuple[float, float]:
    """Convert physical virtual-desktop pixel coordinates to Qt logical DIPs per monitor."""
    fx, fy = float(px_x), float(px_y)
    cand_screens = _qt_screens(screens)
    best_metrics: tuple[float, float, float, float, float, float, float] | None = None
    best_dist_sq: float | None = None

    for screen in cand_screens:
        metrics = _extract_screen_metrics(screen)
        if metrics is None:
            continue
        px, py, pw, ph, lx, ly, dpr = metrics
        if px <= fx < px + pw and py <= fy < py + ph:
            return (lx + (fx - px) / dpr, ly + (fy - py) / dpr)
        dx = max(px - fx, 0.0, fx - (px + pw))
        dy = max(py - fy, 0.0, fy - (py + ph))
        dist_sq = dx * dx + dy * dy
        if best_dist_sq is None or dist_sq < best_dist_sq:
            best_dist_sq = dist_sq
            best_metrics = metrics

    if best_metrics is not None:
        px, py, _pw, _ph, lx, ly, dpr = best_metrics
        return (lx + (fx - px) / dpr, ly + (fy - py) / dpr)

    scale = max(0.25, float(fallback_dpr or 1.0))
    return (fx / scale, fy / scale)


def logical_to_physical(
    lx: float,
    ly: float,
    *,
    screens: Sequence[Any] | None = None,
    fallback_dpr: float = 1.0,
) -> tuple[float, float]:
    """Convert Qt logical DIP coordinates to physical virtual-desktop pixels per monitor."""
    flx, fly = float(lx), float(ly)
    cand_screens = _qt_screens(screens)
    best_metrics: tuple[float, float, float, float, float, float, float] | None = None
    best_dist_sq: float | None = None

    for screen in cand_screens:
        metrics = _extract_screen_metrics(screen)
        if metrics is None:
            continue
        px, py, pw, ph, gx, gy, dpr = metrics
        lw = pw / dpr
        lh = ph / dpr
        if gx <= flx < gx + lw and gy <= fly < gy + lh:
            return (px + (flx - gx) * dpr, py + (fly - gy) * dpr)
        dx = max(gx - flx, 0.0, flx - (gx + lw))
        dy = max(gy - fly, 0.0, fly - (gy + lh))
        dist_sq = dx * dx + dy * dy
        if best_dist_sq is None or dist_sq < best_dist_sq:
            best_dist_sq = dist_sq
            best_metrics = metrics

    if best_metrics is not None:
        px, py, _pw, _ph, gx, gy, dpr = best_metrics
        return (px + (flx - gx) * dpr, py + (fly - gy) * dpr)

    scale = max(0.25, float(fallback_dpr or 1.0))
    return (flx * scale, fly * scale)


class ActionsMixin:
    """Local controls, instant commands, safety gating, and Win32 execution mixin."""

    def _execute_local_control(
        self,
        cmd: LocalControlCommand,
        *,
        turn_clock: TurnClock,
    ) -> AssistantReply:
        """Execute an exact local control command immediately (<5 ms, zero capture or VLM)."""
        turn_clock.fast_path = True
        kind = cmd.kind
        prev_reply = self._last_reply
        with turn_clock.stage("dispatch"):
            if kind in ("stop", "cancel"):
                if "stop listening" in (cmd.matched_phrase or "").lower():
                    self._live_mic_active = False
                    if hasattr(self.hud, "set_live_mic_active"):
                        self.hud.set_live_mic_active(False)
                    if self._live_mic_wait_task is not None and not self._live_mic_wait_task.done():
                        self._live_mic_wait_task.cancel()
                    self._live_mic_wait_task = None
                self._record_cancel_event.set()
                self._turn_cancel_event.set()
                self._stop_tts()
                self.guide_overlay.clear()
                current_task = asyncio.current_task() if self._active_turn_task is not None else None
                if (
                    self._active_turn_task is not None
                    and not self._active_turn_task.done()
                    and self._active_turn_task is not current_task
                ):
                    self._active_turn_task.cancel()
                self._active_turn_task = None
                self._cancel_safety_waiter()
                self._pending_proposal = None
                self.safety_sheet.clear_proposal()
                if kind == "cancel":
                    self.hud.hide_animated()
                self._set_idle_or_offline()
                reply = AssistantReply(
                    text="Cancelled." if kind == "cancel" else "Stopped.",
                    spoken_text="",
                )
            elif kind == "work_mode":
                self.set_assistant_mode(AssistantMode.WORK)
                reply = AssistantReply(text="Work mode — I'll act quietly.", spoken_text="")
            elif kind == "buddy_mode":
                self.set_assistant_mode(AssistantMode.BUDDY)
                reply = AssistantReply(text="Buddy mode — chat & guide.", spoken_text="")
            elif kind == "live_mic_on":
                self.set_live_mic(True, start_turn=True)
                reply = AssistantReply(text="Live mic on — I'll keep listening.", spoken_text="")
            elif kind == "live_mic_off":
                self.set_live_mic(False)
                reply = AssistantReply(text="Done.", spoken_text="")
            elif kind == "clear_screen":
                self.guide_overlay.clear()
                reply = AssistantReply(text="Cleared screen annotations.", spoken_text="")
            elif kind == "mute":
                self.set_muted(True)
                reply = AssistantReply(text="Voice muted.", spoken_text="")
            elif kind == "unmute":
                self.set_muted(False)
                reply = AssistantReply(text="Voice unmuted.", spoken_text="")
            elif kind == "new_chat":
                self.start_new_session()
                reply = AssistantReply(text="Started a new chat session.", spoken_text="")
            elif kind == "show_history":
                self.open_history_drawer()
                reply = AssistantReply(text="Opened history.", spoken_text="")
            elif kind == "open_settings":
                if hasattr(self.tray, "open_settings_dialog"):
                    self.tray.open_settings_dialog()
                reply = AssistantReply(text="Opened settings.", spoken_text="")
            elif kind == "privacy_on":
                self.set_privacy_shield(True)
                reply = AssistantReply(text="Privacy Shield enabled.", spoken_text="")
            elif kind == "repeat_answer":
                if prev_reply is not None and prev_reply.spoken_text:
                    self.orb.set_state(ImaState.ANSWERING)
                    self.hud.show_reply(prev_reply, anchor_center=self.orb.center_point())
                    if self.tts.enabled:
                        turn_clock.mark_tts_start()
                        tts_gen = self._begin_tts_gen()

                        def _repeat_first_audio() -> None:
                            if turn_clock.tts_first_audio_t is None:
                                turn_clock.mark_tts_first_audio()
                            if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                                self._tts_speaking_signal.emit(True)

                        self._tts_task = self._schedule_coro(
                            self._run_speak_tts_tracked(
                                prev_reply.spoken_text,
                                _repeat_first_audio,
                                tts_gen,
                            )
                        )
                    reply = prev_reply
                else:
                    reply = AssistantReply(text="Nothing to repeat yet.", spoken_text="")
                    self.hud.show_reply(reply, anchor_center=self.orb.center_point())
            else:
                reply = AssistantReply(text=f"Unhandled control command: {kind}", spoken_text="")
        turn_clock.finish()
        self._record_telemetry(turn_clock)
        return reply

    async def _execute_instant_match(
        self,
        text_prompt: str,
        match: InstantMatch,
        *,
        capture: CaptureResult | None,
        turn_clock: TurnClock,
    ) -> AssistantReply:
        """Route a deterministic InstantCommandMatcher match strictly through ActionPolicy (zero VLM wait)."""
        turn_clock.fast_path = True
        target_win = (
            capture.window
            if capture is not None
            else (
                getattr(self, "_last_foreground_window", None)
                or (self._last_capture.window if self._last_capture is not None else None)
            )
        )
        proposal = match.to_proposal(target_window=target_win)

        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=False,
            app_name=target_win.process_name if target_win is not None else None,
            window_title=target_win.title if target_win is not None else None,
        )
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        with turn_clock.stage("dispatch"):
            decision = self.policy.evaluate(proposal)
            if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                self._pending_proposal = None
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=proposal.action_type.value,
                        decision="blocked_policy",
                        payload=proposal.payload,
                        target_app=proposal.target_window.process_name if proposal.target_window else None,
                        target_hwnd=proposal.target_window.hwnd if proposal.target_window else None,
                        result_status=decision.reason,
                    )
                )
                self.orb.set_state(ImaState.BLOCKED)
                refusal = AssistantReply(
                    text=f"Blocked by local safety policy: {decision.reason}",
                    spoken_text="",
                )
                self._last_reply = refusal
                self.hud.show_reply(refusal, anchor_center=self.orb.center_point())
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return refusal

            if not decision.requires_approval:
                res = await asyncio.to_thread(
                    self._exec_proposal_sync, proposal, True, self._turn_cancel_event
                )
                if res.ok:
                    out_text = res.output.strip() or match.spoken_ack
                    spoken_text = self._instant_spoken_followup(match, out_text)
                else:
                    out_text = res.error or f"Failed: {match.summary}"
                    spoken_text = ""
                reply = AssistantReply(text=out_text, spoken_text=spoken_text)
                self._last_reply = reply
                self.store.add_message(
                    self.session_id,
                    "assistant",
                    out_text,
                    spoken_summary=spoken_text,
                    app_name=target_win.process_name if target_win is not None else None,
                    window_title=target_win.title if target_win is not None else None,
                )
                self.orb.set_state(ImaState.ANSWERING)
                self.hud.show_reply(reply, anchor_center=self.orb.center_point())
                if self.tts.enabled and spoken_text:
                    turn_clock.mark_tts_start()
                    tts_gen = self._begin_tts_gen()

                    def _instant_first_audio() -> None:
                        if turn_clock.tts_first_audio_t is None:
                            turn_clock.mark_tts_first_audio()
                        if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                            self._tts_speaking_signal.emit(True)

                    self._tts_task = self._schedule_coro(
                        self._run_speak_tts_tracked(
                            spoken_text,
                            _instant_first_audio,
                            tts_gen,
                        )
                    )
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return reply

            # Tier 1/2: gate with SafetySheet immediately (zero VLM wait, never auto-executes)
            gated = proposal.model_copy(update={"tier": decision.tier, "requires_approval": True})
            reply = AssistantReply(text=match.summary, spoken_text="", proposal=gated)
            self._last_reply = reply
            self.store.add_message(
                self.session_id,
                "assistant",
                match.summary,
                spoken_summary="",
                app_name=target_win.process_name if target_win is not None else None,
                window_title=target_win.title if target_win is not None else None,
            )
            self._pending_proposal = gated
            self.orb.set_state(ImaState.SAFETY_GATE)
            self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())

        turn_clock.finish()
        self._record_telemetry(turn_clock)
        return reply

    async def _execute_instant_proposal(
        self,
        text_prompt: str,
        proposal: ActionProposal,
        *,
        capture: CaptureResult | None,
        turn_clock: TurnClock,
    ) -> AssistantReply:
        """Route a Direct UIA Button Binding proposal strictly through ActionPolicy (<50 ms, 0 LLM tokens)."""
        turn_clock.fast_path = True
        target_win = proposal.target_window or (capture.window if capture is not None else None)
        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=False,
            app_name=target_win.process_name if target_win is not None else None,
            window_title=target_win.title if target_win is not None else None,
        )
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        with turn_clock.stage("dispatch"):
            decision = self.policy.evaluate(proposal)
            if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                self._pending_proposal = None
                self.audit.record(
                    self.audit.make_record(
                        session_id=self.session_id,
                        tier=decision.tier,
                        action_type=proposal.action_type.value,
                        decision="blocked_policy",
                        payload=proposal.payload,
                        target_app=target_win.process_name if target_win is not None else None,
                        target_hwnd=target_win.hwnd if target_win is not None else None,
                        result_status=decision.reason,
                    )
                )
                self.orb.set_state(ImaState.BLOCKED)
                refusal = AssistantReply(
                    text=f"Blocked by local safety policy: {decision.reason}",
                    spoken_text="",
                )
                self._last_reply = refusal
                self.hud.show_reply(refusal, anchor_center=self.orb.center_point())
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return refusal

            if not decision.requires_approval:
                res = await asyncio.to_thread(
                    self._exec_proposal_sync, proposal, True, self._turn_cancel_event
                )
                out_text = (res.output.strip() or proposal.label) if res.ok else (res.error or f"Failed: {proposal.label}")
                reply = AssistantReply(text=out_text, spoken_text="")
                self._last_reply = reply
                self.store.add_message(
                    self.session_id,
                    "assistant",
                    out_text,
                    spoken_summary="",
                    app_name=target_win.process_name if target_win is not None else None,
                    window_title=target_win.title if target_win is not None else None,
                )
                if self.assistant_mode == AssistantMode.WORK and hasattr(self.hud, "show_work_step"):
                    self.hud.show_work_step(out_text if not res.ok else proposal.label, done=True, anchor_center=self.orb.center_point())
                    if not self._live_mic_active:
                        self._schedule_work_pill_hide(1600)
                    self._set_idle_or_offline()
                else:
                    self.orb.set_state(ImaState.ANSWERING)
                    self.hud.show_reply(reply, anchor_center=self.orb.center_point())
                turn_clock.finish()
                self._record_telemetry(turn_clock)
                return reply

            gated = proposal.model_copy(update={"tier": decision.tier, "requires_approval": True})
            reply = AssistantReply(text=proposal.label, spoken_text="", proposal=gated)
            self._last_reply = reply
            self.store.add_message(
                self.session_id,
                "assistant",
                proposal.label,
                spoken_summary="",
                app_name=target_win.process_name if target_win is not None else None,
                window_title=target_win.title if target_win is not None else None,
            )
            self._pending_proposal = gated
            self.orb.set_state(ImaState.SAFETY_GATE)
            self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())

        turn_clock.finish()
        self._record_telemetry(turn_clock)
        return reply

    @staticmethod
    def _instant_spoken_followup(match: InstantMatch, out_text: str) -> str:
        """Concise spoken follow-up for read-only instant actions (never read clipboard aloud)."""
        if match.action_type == ActionType.READ_CLIPBOARD:
            return "Clipboard is empty." if out_text.lower().startswith("clipboard is empty") else "Clipboard read."
        if match.action_type == ActionType.LIST_WINDOWS:
            return "No visible windows." if out_text.lower().startswith("no visible windows") else "Listing windows."
        if match.action_type == ActionType.WAIT:
            return "Done."
        if match.action_type == ActionType.GREP_FILES:
            return "Search complete."
        return match.spoken_ack

    def _exec_proposal_sync(
        self,
        proposal: ActionProposal,
        approved: bool,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        if abort_event is not None and _accepts_kwarg(self.executor.execute, "abort_event"):
            return self.executor.execute(
                proposal,
                approved,
                self.session_id,
                abort_event=abort_event,
            )
        return self.executor.execute(proposal, approved, self.session_id)

    def _point_hits_hud(self, px_x: int | None, px_y: int | None) -> bool:
        if px_x is None or px_y is None or not self.hud.isVisible():
            return False
        dpr = max(0.25, float(self.hud.devicePixelRatioF() or 1.0))
        lx, ly = physical_to_logical(px_x, px_y, fallback_dpr=dpr)
        return self.hud.frameGeometry().adjusted(-8, -8, 8, 8).contains(int(round(lx)), int(round(ly)))

    def _gui_proposal_hits_hud(self, proposal: ActionProposal) -> bool:
        if not self.hud.isVisible():
            return False
        data = _parse_gui_action_json(proposal)
        pts: list[tuple[int | None, int | None]] = [
            (_coerce_int(data.get("x")), _coerce_int(data.get("y")))
        ]
        if proposal.action_type == ActionType.DRAG:
            pts.append((_coerce_int(data.get("x2")), _coerce_int(data.get("y2"))))
        return any(self._point_hits_hud(px, py) for px, py in pts)

    def _show_uipi_guide_fallback(
        self,
        proposal: ActionProposal,
        cap: CaptureResult | None,
    ) -> str:
        """Draw a Guide highlight pointing at an elevated/UIPI-blocked control instead of retrying."""
        win = proposal.target_window or (cap.window if cap is not None else None)
        target_exe = _friendly_app_name(win)
        data = _parse_gui_action_json(proposal)
        raw_rect = data.get("rect")
        px_x = _coerce_int(data.get("x"))
        px_y = _coerce_int(data.get("y"))
        label_text = f"{target_exe} (elevated)"

        target_rect = _capture_window_rect(cap)
        dpi_scale = float(cap.dpi_scale) if cap is not None and cap.dpi_scale > 0 else None
        annotations: list[GuideAnnotation] = []
        fallback_scale = dpi_scale or 1.0

        if isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
            vals = [_coerce_int(v) for v in raw_rect]
            if all(v is not None for v in vals) and vals[2] > 0 and vals[3] > 0:  # type: ignore[operator]
                rx, ry, rw, rh = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])  # type: ignore[arg-type]
                lx1, ly1 = physical_to_logical(rx, ry, fallback_dpr=fallback_scale)
                lx2, ly2 = physical_to_logical(rx + rw, ry + rh, fallback_dpr=fallback_scale)
                annotations.append(
                    GuideAnnotation(
                        kind=AnnotationKind.BOX,
                        x=float(lx1),
                        y=float(ly1),
                        w=max(8.0, float(lx2 - lx1)),
                        h=max(8.0, float(ly2 - ly1)),
                        label=label_text,
                        color="#F59E0B",
                        space="screen",
                    )
                )
        elif px_x is not None and px_y is not None:
            lx, ly = physical_to_logical(px_x, px_y, fallback_dpr=fallback_scale)
            annotations.append(
                GuideAnnotation(
                    kind=AnnotationKind.POINT,
                    x=float(lx),
                    y=float(ly),
                    label=label_text,
                    color="#F59E0B",
                    space="screen",
                )
            )

        if annotations and hasattr(self.guide_overlay, "show_annotations"):
            self.guide_overlay.show_annotations(
                annotations,
                target_rect=(
                    (float(target_rect[0]), float(target_rect[1]), float(target_rect[2]), float(target_rect[3]))
                    if target_rect is not None
                    else None
                ),
                dpi_scale=dpi_scale,
            )
        return target_exe

    async def _wait_for_safety_decision(
        self,
        gated: ActionProposal,
        *,
        timeout_s: float | None = None,
    ) -> bool:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[bool] = loop.create_future()
        self._safety_waiter = waiter
        self._safety_waiter_proposal_id = gated.id
        self._pending_proposal = gated
        self.orb.set_state(ImaState.SAFETY_GATE)
        self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())
        try:
            if timeout_s is not None and timeout_s > 0:
                return bool(await asyncio.wait_for(waiter, timeout=timeout_s))
            return bool(await waiter)
        except asyncio.TimeoutError:
            if self._pending_proposal is not None and self._pending_proposal.id == gated.id:
                self._pending_proposal = None
            if hasattr(self.safety_sheet, "clear_proposal"):
                self.safety_sheet.clear_proposal()
            self._set_idle_or_offline()
            raise
        finally:
            if self._safety_waiter is waiter:
                self._safety_waiter = None
                self._safety_waiter_proposal_id = None

    def handle_action_request(
        self,
        proposal: ActionProposal,
        *,
        preserve_hud_text: bool = False,
    ) -> None:
        """Evaluate proposal deterministically; hard-block Tier 3, auto-run low-risk, or open SafetySheet."""
        decision = self.policy.evaluate(proposal)

        if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
            self._pending_proposal = None
            self.audit.record(
                self.audit.make_record(
                    session_id=self.session_id,
                    tier=decision.tier,
                    action_type=proposal.action_type.value,
                    decision="blocked_policy",
                    payload=proposal.payload,
                    target_app=proposal.target_window.process_name if proposal.target_window else None,
                    target_hwnd=proposal.target_window.hwnd if proposal.target_window else None,
                    result_status=decision.reason,
                )
            )
            self.orb.set_state(ImaState.BLOCKED)
            note = f"Blocked by local safety policy: {decision.reason}"
            if preserve_hud_text and self._last_reply is not None and self._last_reply.text.strip():
                refusal = self._last_reply.model_copy(
                    update={
                        "text": f"{self._last_reply.text.rstrip()}\n\n{note}",
                        "spoken_text": "",
                        "proposal": None,
                    }
                )
            else:
                refusal = AssistantReply(text=note, spoken_text="")
            self._last_reply = refusal
            self.hud.show_reply(refusal, anchor_center=self.orb.center_point())
            return

        if not decision.requires_approval:
            approved_prop = proposal.model_copy(
                update={"tier": decision.tier, "requires_approval": False}
            )
            task = self._schedule_coro(self._run_action_approved_async(approved_prop))
            if task is None:
                result = self.executor.execute(
                    approved_prop,
                    approved=True,
                    session_id=self.session_id,
                )
                self._apply_action_result(approved_prop, result)
            return

        # Enforce authoritative local tier and Ask-Every-Time approval
        gated = proposal.model_copy(
            update={"tier": decision.tier, "requires_approval": True}
        )
        self._pending_proposal = gated
        self.orb.set_state(ImaState.SAFETY_GATE)
        self.safety_sheet.prompt_proposal(gated, anchor_center=self.orb.center_point())

    def _apply_action_result(self, proposal: ActionProposal, result: ActionResult) -> None:
        if result.ok:
            in_work_pill = (
                self.settings.assistant_mode == "work"
                or getattr(self.hud, "_capsule_mode", None) == "working"
            )
            if in_work_pill and proposal.action_type not in (
                ActionType.RUN_SHELL_COMMAND,
                ActionType.WRITE_FILE,
            ):
                if self._live_mic_active:
                    if hasattr(self.guide_overlay, "hide_cursor"):
                        self.guide_overlay.hide_cursor()
                    self.hud.show_listening("", anchor_center=self.orb.center_point())
                    self.orb.set_state(ImaState.LISTENING)
                    if self._active_turn_task is None or self._active_turn_task.done():
                        self._schedule_live_mic_continue(self._turn_seq, delay_s=0.25)
                else:
                    if hasattr(self.hud, "show_work_step"):
                        label = (
                            "Opened"
                            if proposal.action_type in (ActionType.OPEN_URL, ActionType.OPEN_APP)
                            else "Done"
                        )
                        self.hud.show_work_step(label, done=True, anchor_center=self.orb.center_point())
                        self._schedule_work_pill_hide(1600)
                    self._set_idle_or_offline()
                self.orb.set_expression(MascotExpression.WINK)
                self._wink_timer.start()
                return
            self.orb.set_state(ImaState.ANSWERING)
            if proposal.action_type == ActionType.RUN_SHELL_COMMAND and result.output.strip():
                shell_reply = AssistantReply(
                    text=f"```\n{result.output.strip()}\n```",
                    spoken_text="",
                )
                self._last_reply = shell_reply
                self.hud.show_reply(shell_reply, anchor_center=self.orb.center_point())
            elif proposal.action_type in (ActionType.WRITE_FILE, ActionType.OPEN_APP) and result.output.strip():
                done_reply = AssistantReply(
                    text=result.output.strip(),
                    spoken_text="",
                )
                self._last_reply = done_reply
                self.hud.show_reply(done_reply, anchor_center=self.orb.center_point())
            elif proposal.action_type in (ActionType.OPEN_URL, ActionType.PASTE_TO_ACTIVE_WINDOW) or not result.output.strip():
                self._set_idle_or_offline()
            self.orb.set_expression(MascotExpression.WINK)
            self._wink_timer.start()
            if (
                self._live_mic_active
                and (self._active_turn_task is None or self._active_turn_task.done())
            ):
                self._schedule_live_mic_continue(self._turn_seq, delay_s=0.25)
        else:
            self.orb.set_state(ImaState.BLOCKED)
            err_msg = result.error or f"Action did not complete ({result.decision})."
            self.hud.show_reply(
                AssistantReply(text=err_msg, spoken_text=""),
                anchor_center=self.orb.center_point(),
            )

    async def _run_action_approved_async(self, proposal: ActionProposal) -> None:
        result = await asyncio.to_thread(
            self.executor.execute,
            proposal,
            True,
            self.session_id,
        )
        self._apply_action_result(proposal, result)

    def _on_safety_approved(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None
        if (
            self._safety_waiter is not None
            and not self._safety_waiter.done()
            and self._safety_waiter_proposal_id == proposal.id
        ):
            self._safety_waiter.set_result(True)
            return None

        task = self._schedule_coro(self._run_action_approved_async(proposal))
        if task is not None:
            return None

        result = self.executor.execute(proposal, approved=True, session_id=self.session_id)
        self._apply_action_result(proposal, result)
        return result

    def _on_safety_cancelled(self, proposal: ActionProposal) -> ActionResult | None:
        if self._pending_proposal is None or self._pending_proposal.id != proposal.id:
            return None
        self._pending_proposal = None
        if (
            self._safety_waiter is not None
            and not self._safety_waiter.done()
            and self._safety_waiter_proposal_id == proposal.id
        ):
            self._safety_waiter.set_result(False)
            return None

        result = self.executor.execute(proposal, approved=False, session_id=self.session_id)
        self._set_idle_or_offline()
        if (
            self._live_mic_active
            and (self._active_turn_task is None or self._active_turn_task.done())
        ):
            self._schedule_live_mic_continue(self._turn_seq, delay_s=0.25)
        return result
