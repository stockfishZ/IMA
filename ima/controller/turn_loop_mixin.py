"""Voice and text turn orchestration mixin."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import threading
import time
from typing import Any

from ima.actions.policy import _GUI_ACTIONS
from ima.audio.recorder import (
    AudioRecorder,
    play_wake_chime,
)
from ima.audio.speech_filter import (
    IncrementalSpeechChunker,
    filter_for_speech,
)
from ima.audio.tts import SpeechStream
from ima.client.gateway_client import (
    GatewayError,
    GatewayUnavailableError,
)
from ima.models import (
    ActionProposal,
    ActionType,
    AssistantMode,
    AssistantReply,
    CaptureResult,
    ImaState,
    PermissionTier,
)
from ima.memory.context_builder import is_poisoned_tool_markup
from ima.telemetry.clock import TurnClock
from ima.vision.capture import (
    CaptureError,
    extract_ui_for_capture,
)
from ima.vision.privacy_guard import PrivacyBlockedError
from ima.vision.ui_elements import diff_ui_tables
from ima.controller.prompt_helpers import (
    _accepts_kwarg,
    _append_task_state_block,
    _build_action_proposal,
    _client_model_name,
    _coerce_int,
    _explicit_screen_look_request,
    _extract_snippet,
    _format_capture_text_only_message,
    _format_capture_user_message,
    _format_work_step_label,
    _gui_action_signature,
    _gui_not_found_key,
    _gui_target_key,
    _is_full_image_user_msg,
    _parse_gui_action_json,
    _prune_loop_images_and_ui,
    _should_attach_screen,
    _should_extract_ui,
    compact_loop_messages,
    estimate_loop_tokens,
)
from ima.controller.task_state import (
    DEFAULT_LEDGER_TTL_S,
    OscillationTracker,
    TaskStateLedger,
    action_may_open_overlay,
    format_action_target,
    is_continuation_prompt,
    should_attach_screenshot,
)
from ima.controller.tools import (
    IMA_TOOLS,
    MAX_TOOL_ROUNDS,
    _NOT_FOUND_ABORT_LIMIT,
    _SPATIAL_GUARD_ACTIONS,
    _SPATIAL_MISS_LIMIT,
    _SPATIAL_MISS_RADIUS_PX,
    _WORK_CAPTURE_MIN_MAX_EDGE,
)

log = logging.getLogger("ima.main")


def _accepts_explicit_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True only when ``kwarg`` is explicitly declared in ``fn``'s signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg in sig.parameters

_DEFAULT_SAFETY_WAIT_TIMEOUT_S = 120.0


def _capture_window_title(capture: CaptureResult | None) -> str:
    win = getattr(capture, "window", None)
    return str(getattr(win, "title", "") or "") if win is not None else ""


def _short_tool_outcome(out_txt: str, *, default_ok: str = "ok") -> str:
    clean = " ".join(str(out_txt or "").split())
    low = clean.lower()
    if low.startswith(("blocked", "error", "failed", "invalid", "not executed")):
        return clean[:48]
    return default_ok


class TurnLoopMixin:
    """Voice and text prompt turn loop mixin."""

    async def handle_voice_turn(
        self,
        source: str = "wake_word",
        wait_for_prev: asyncio.Task[Any] | None = None,
    ) -> AssistantReply | None:
        """Full voice summon pipeline: PrivacyGuard -> Capture -> Record -> STT -> VLM -> Dual-Channel Output."""
        self._turn_seq += 1
        my_seq = self._turn_seq
        if wait_for_prev is not None and not wait_for_prev.done():
            try:
                await asyncio.wait_for(asyncio.shield(wait_for_prev), timeout=0.5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        self._stop_tts()
        self._work_pill_hide_timer.stop()
        self.guide_overlay.clear()
        self.session_monitor.record_activity()
        turn_clock = TurnClock(session_id=self.session_id)
        turn_cancel = threading.Event()
        self._record_cancel_event = turn_cancel
        self._turn_cancel_event = turn_cancel
        self.orb.set_state(ImaState.LISTENING)
        need_ui = self.assistant_mode == AssistantMode.WORK

        # Fast metadata-only privacy check before opening the microphone
        capture: CaptureResult | None = None
        pre_checked_privacy = False
        if hasattr(self.capturer, "get_foreground_window"):
            try:
                win = await asyncio.to_thread(self.capturer.get_foreground_window)
                blocked, reason = self.privacy_guard.check_window(win)
                if blocked:
                    self._disable_live_mic_quietly()
                    self._handle_privacy_block(
                        PrivacyBlockedError(reason or "Privacy Shield blocked capture", win)
                    )
                    return None
                pre_checked_privacy = True
            except CaptureError as exc:
                log.warning("Pre-record foreground window check skipped: %s", exc)
        if not pre_checked_privacy:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=turn_clock,
                extract_ui=need_ui,
                check_change_gate=False,
            )
            if blocked:
                self._disable_live_mic_quietly()
                return None

        if self.gateway_client is None:
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect("not configured")
            return None

        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
        chime_active = (
            self.settings.wake_chime_enabled
            and self.tts.enabled
            and isinstance(self.recorder, AudioRecorder)
        )
        if isinstance(self.recorder, AudioRecorder):
            self.recorder.ignore_leading_ms = 140 if chime_active else 0
        if chime_active:
            play_wake_chime()

        capture_task: asyncio.Task[tuple[CaptureResult | None, bool]] | None = None
        if capture is None:
            capture_task = asyncio.create_task(
                self._capture_screen_safe(
                    turn_clock=turn_clock,
                    extract_ui=need_ui,
                    check_change_gate=False,
                )
            )

        self.wake_word.pause()
        max_record_s = float(getattr(self.settings, "vad_max_record_seconds", 40.0) or 40.0)
        partial_stt_fn = None
        if (
            getattr(self.settings, "vad_smart_endpoint_enabled", True)
            and self.local_stt is not None
            and hasattr(self.local_stt, "available")
            and hasattr(self.local_stt, "transcribe_wav_bytes")
        ):
            try:
                if self.local_stt.available():
                    partial_stt_fn = self.local_stt.transcribe_wav_bytes
            except Exception:
                partial_stt_fn = None
        try:
            def _run_record() -> bytes:
                if partial_stt_fn is not None:
                    try:
                        return self.recorder.record_until_silence(
                            max_record_s,
                            turn_cancel,
                            partial_stt_fn=partial_stt_fn,
                        )
                    except TypeError:
                        pass
                return self.recorder.record_until_silence(
                    max_record_s,
                    turn_cancel,
                )

            wav_bytes = await asyncio.to_thread(_run_record)
        except asyncio.CancelledError:
            turn_cancel.set()
            if capture_task is not None:
                if not capture_task.done():
                    capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            raise
        finally:
            if my_seq == self._turn_seq:
                self.wake_word.resume()
                self._reset_audio_level()

        if not wav_bytes:
            if capture_task is not None:
                if not capture_task.done():
                    capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            last_err = str(getattr(self.recorder, "last_error", "") or "").strip()
            if last_err:
                log.warning("Microphone unavailable: %s", last_err)
                self._disable_live_mic_quietly()
                if hasattr(self.tray, "show_warning_toast"):
                    self.tray.show_warning_toast("IMA · Microphone Warning", last_err)
                self.hud.hide_animated()
                self._set_idle_or_offline()
                return None
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
            ):
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.orb.set_state(ImaState.THINKING)
        self.hud.show_thinking("Transcribing…", anchor_center=self.orb.center_point())
        turn_clock.mark_stt_start()

        transcript = ""
        stt_done_locally = False
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        can_run_local_stt = (
            provider in ("auto", "local")
            and self.local_stt is not None
            and self.local_stt.available()
        )
        try:
            if capture_task is not None and can_run_local_stt:
                (local_ok, local_text), (capture, blocked) = await asyncio.gather(
                    self._try_local_stt(wav_bytes),
                    capture_task,
                )
                if blocked:
                    turn_clock.mark_stt_done()
                    self._disable_live_mic_quietly()
                    return None
                if local_ok:
                    stt_done_locally = True
                    transcript = local_text
            elif capture_task is not None:
                capture, blocked = await capture_task
                if blocked:
                    turn_clock.mark_stt_done()
                    self._disable_live_mic_quietly()
                    return None
            elif can_run_local_stt:
                local_ok, local_text = await self._try_local_stt(wav_bytes)
                if local_ok:
                    stt_done_locally = True
                    transcript = local_text

            if not stt_done_locally:
                transcript = await self._transcribe_voice(wav_bytes, skip_local=can_run_local_stt)
        except asyncio.CancelledError:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            raise
        except GatewayUnavailableError as exc:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            turn_clock.mark_stt_done()
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
                and self.gateway_client is not None
            ):
                self._handle_turn_error(
                    f"Voice transcription failed ({exc}) — still listening."
                )
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            if exc.kind in ("audio_error", "unavailable", "egress_blocked") or (
                exc.kind == "http_error"
                and exc.status_code is not None
                and exc.status_code not in (502, 503, 504)
            ):
                self._handle_turn_error(
                    f"Voice transcription failed ({exc}). You can still type in the HUD or retry."
                )
            else:
                self._disable_live_mic_quietly()
                self._handle_gateway_disconnect(str(exc))
            return None
        except GatewayError as exc:
            if capture_task is not None and not capture_task.done():
                capture_task.cancel()
                await asyncio.gather(capture_task, return_exceptions=True)
            turn_clock.mark_stt_done()
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
                and self.gateway_client is not None
            ):
                self._handle_turn_error(f"STT error ({exc}) — still listening.")
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect(str(exc))
            return None
        turn_clock.mark_stt_done()

        if not transcript or not transcript.strip():
            if (
                self._live_mic_active
                and not turn_cancel.is_set()
                and not self._stopped
                and my_seq == self._turn_seq
            ):
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.hud.show_thinking("Thinking…", detail=transcript, anchor_center=self.orb.center_point())
        reply = await self.submit_prompt(
            transcript,
            capture=capture,
            capture_screen=False,
            turn_clock=turn_clock,
        )
        if self.orb.state == ImaState.BLOCKED and self._live_mic_active:
            self._disable_live_mic_quietly()
        elif (
            self._live_mic_active
            and not turn_cancel.is_set()
            and not self._turn_cancel_event.is_set()
            and not self._stopped
            and my_seq == self._turn_seq
            and self._pending_proposal is None
            and self.gateway_client is not None
        ):
            self._schedule_live_mic_continue(my_seq, delay_s=0.20 if reply is not None else 0.35)
        return reply

    async def submit_prompt(
        self,
        prompt: str,
        *,
        capture: CaptureResult | None = None,
        capture_screen: bool = False,
        turn_clock: TurnClock | None = None,
    ) -> AssistantReply | None:
        """Send a transcribed or typed prompt through 3-layer memory, Colab VLM stream, HUD, and TTS."""
        text_prompt = (prompt or "").strip()
        if not text_prompt:
            return None

        clock = turn_clock or TurnClock(session_id=self.session_id)
        self.session_monitor.record_activity()

        if self.settings.instant_commands_enabled:
            ctrl_cmd = self.instant_matcher.match_control(text_prompt)
            if ctrl_cmd is not None:
                return self._execute_local_control(ctrl_cmd, turn_clock=clock)

        self._work_pill_hide_timer.stop()
        self._stop_tts()
        self.guide_overlay.clear()
        self._last_inspect_crop = None

        if self.settings.instant_commands_enabled:
            instant_match = self.instant_matcher.match(text_prompt)
            if instant_match is not None:
                return await self._execute_instant_match(
                    text_prompt,
                    instant_match,
                    capture=capture,
                    turn_clock=clock,
                )

        if self._maybe_auto_refresh_session():
            clock.session_id = self.session_id

        is_work_mode = self.assistant_mode == AssistantMode.WORK
        turn_cancel = threading.Event()
        self._turn_cancel_event = turn_cancel
        if hasattr(self.executor, "clear_kill"):
            self.executor.clear_kill()

        if capture is None and capture_screen:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=clock,
                extract_ui=is_work_mode,
                check_change_gate=False,
            )
            if blocked:
                return None

        if self.gateway_client is None:
            self._handle_gateway_disconnect("not configured")
            return None

        self.orb.set_state(ImaState.THINKING)
        if is_work_mode:
            if hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step("Looking…", anchor_center=self.orb.center_point())
            else:
                self.hud.show_thinking("Working…", anchor_center=self.orb.center_point())
        elif not (self.hud.isVisible() and self.hud.capsule_mode == "thinking"):
            self.hud.show_thinking("Thinking…", detail=text_prompt, anchor_center=self.orb.center_point())

        use_screen = True if is_work_mode else _should_attach_screen(text_prompt)
        if use_screen and capture is not None and clock.screen_changed is None:
            try:
                gate_input = (
                    capture.native_image
                    if getattr(capture, "native_image", None) is not None
                    else capture.image_bytes
                )
                changed, mad = self.change_gate.check(gate_input)
                clock.screen_changed = changed
                clock.extra["screen_mad"] = mad
            except Exception as exc:
                log.debug("ChangeGate check skipped: %s", exc)

        effective_capture = capture if use_screen else None
        if capture is not None:
            self._sync_refined_cache_window(capture)
        dedup_omitted = False
        if (
            not is_work_mode
            and effective_capture is not None
            and clock.screen_changed is False
            and not _explicit_screen_look_request(text_prompt)
            and self._prev_user_turn_attached_same_window(effective_capture)
        ):
            effective_capture = None
            dedup_omitted = True

        if (
            effective_capture is not None
            and effective_capture.ui_elements is None
            and (is_work_mode or _should_extract_ui(text_prompt))
        ):
            effective_capture.ui_elements = await asyncio.to_thread(
                extract_ui_for_capture,
                effective_capture,
            )

        # Build 3-layer prompt BEFORE persisting the current turn (ContextBuilder contract)
        if _accepts_kwarg(self.context_builder.build_messages, "assistant_mode"):
            messages = self.context_builder.build_messages(
                self.session_id,
                text_prompt,
                effective_capture,
                include_screen_history=use_screen,
                assistant_mode=self.assistant_mode.value,
            )
        else:
            messages = self.context_builder.build_messages(
                self.session_id,
                text_prompt,
                effective_capture,
                include_screen_history=use_screen,
            )

        # Persist user message immediately so local SQLite history is never lost on mid-stream disconnect
        persist_win = (
            effective_capture.window
            if effective_capture is not None
            else (capture.window if capture is not None and use_screen else None)
        )
        user_msg_id = self.store.add_message(
            self.session_id,
            "user",
            text_prompt,
            has_image=effective_capture is not None,
            screenshot_path=effective_capture.saved_path if effective_capture is not None else None,
            app_name=persist_win.process_name if persist_win is not None else None,
            window_title=persist_win.title if persist_win is not None else None,
        )
        if not dedup_omitted:
            self._last_capture = effective_capture
        self._last_user_message_id = user_msg_id
        self._last_visual_note_id = None
        self.hud.set_pinned(False)

        full_text = ""
        proposal: ActionProposal | None = None
        speech_chunker = IncrementalSpeechChunker()
        speech_stream: SpeechStream | None = None
        streamed_any_speech = False
        use_agent_loop = is_work_mode
        max_rounds = max(1, int(self.settings.agent_max_steps)) if use_agent_loop else MAX_TOOL_ROUNDS
        holding_acting_lock = False
        takeover_armed = False
        last_gui_sig: tuple[Any, ...] | None = None
        no_change_streak = 0
        recent_gui_clicks: list[tuple[str, int, int, int]] = []
        not_found_counts: dict[str, int] = {}
        work_notice_shown = False
        clipboard_read_in_turn = False
        completed_with_reply = False
        empty_reply = False
        hit_step_cap = False
        dsml_aborted = False
        dsml_leak_count = 0
        stop_loop_early = False
        deferred_warned_names: set[str] = set()
        osc_tracker = OscillationTracker(window_size=6)
        osc_warned_once = False
        _MAX_ESCALATIONS = 2
        distress_streak = 0
        escalations_used = 0
        next_thinking_level = "low"

        def _record_progress() -> None:
            nonlocal distress_streak, next_thinking_level, osc_warned_once
            distress_streak = 0
            next_thinking_level = "low"
            osc_warned_once = False
            osc_tracker.reset()

        def _record_distress() -> None:
            nonlocal distress_streak, escalations_used, next_thinking_level
            distress_streak += 1
            if escalations_used < _MAX_ESCALATIONS:
                next_thinking_level = "high" if distress_streak == 1 else "max"
                escalations_used += 1
            else:
                next_thinking_level = "low"

        initial_ui_win = (
            getattr(effective_capture, "window", None)
            if effective_capture is not None
            else None
        )
        last_ui_table: Any = (
            getattr(effective_capture, "ui_elements", None)
            if effective_capture is not None
            else None
        )
        last_ui_hwnd: int | None = (
            int(initial_ui_win.hwnd) if initial_ui_win is not None else None
        )
        base_tools = (
            IMA_TOOLS
            if self.settings.guide_overlay_enabled
            else [
                t
                for t in IMA_TOOLS
                if t.get("function", {}).get("name") != ActionType.ANNOTATE_SCREEN.value
            ]
        )

        raw_safety_timeout = getattr(
            self,
            "_safety_wait_timeout_s",
            getattr(self.settings, "safety_wait_timeout_s", _DEFAULT_SAFETY_WAIT_TIMEOUT_S),
        )
        try:
            safety_timeout_s: float | None = (
                float(raw_safety_timeout) if raw_safety_timeout is not None else _DEFAULT_SAFETY_WAIT_TIMEOUT_S
            )
        except (TypeError, ValueError):
            safety_timeout_s = _DEFAULT_SAFETY_WAIT_TIMEOUT_S

        initial_win_title = _capture_window_title(capture) or _capture_window_title(effective_capture)
        prev_ledger = getattr(self, "_last_task_ledger", None)
        resuming_ledger = (
            isinstance(prev_ledger, TaskStateLedger)
            and bool(prev_ledger.paused_reason)
            and prev_ledger.is_fresh(DEFAULT_LEDGER_TTL_S)
            and is_continuation_prompt(text_prompt)
        )
        if resuming_ledger:
            ledger = TaskStateLedger(
                goal=prev_ledger.goal or text_prompt,
                entries=list(prev_ledger.entries),
                active_window=initial_win_title or prev_ledger.active_window,
                paused_reason=None,
                last_step=prev_ledger.last_step,
                max_entries=prev_ledger.max_entries,
                dropped_entries=prev_ledger.dropped_entries,
            )
            _append_task_state_block(messages, ledger.render_prompt_block())
        else:
            ledger = TaskStateLedger(goal=text_prompt, active_window=initial_win_title)

        def _mark_first_audio() -> None:
            if clock.tts_first_audio_t is None:
                clock.mark_tts_first_audio()

        def _emit_speech(chunks: list[str]) -> None:
            nonlocal speech_stream, streamed_any_speech
            if not chunks or not self.tts.enabled or is_work_mode or clipboard_read_in_turn:
                return
            if speech_stream is None:
                if clock.tts_start_t is None:
                    clock.mark_tts_start()
                tts_gen = self._begin_tts_gen()

                def _stream_first_audio() -> None:
                    _mark_first_audio()
                    if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                        self._tts_speaking_signal.emit(True)

                speech_stream = self._open_tts_stream(_stream_first_audio)
                self._tts_task = self._schedule_coro(
                    self._run_speech_stream_tracked(speech_stream, tts_gen)
                )
            for chunk in chunks:
                if not self.tts.enabled:
                    break
                speech_stream.push(chunk)
                streamed_any_speech = True

        def _abort_speech_stream() -> None:
            nonlocal speech_stream, speech_chunker
            if speech_stream is not None:
                speech_stream.abort()
                speech_stream = None
            speech_chunker = IncrementalSpeechChunker()
            self._stop_tts()

        prev_active_clock = self._active_turn_clock
        self._active_turn_clock = clock
        try:
            round_idx = 0
            while round_idx < max_rounds:
                if turn_cancel.is_set():
                    return None
                round_text = ""
                round_tool_events: list[dict[str, Any]] = []
                started_stream_ui = False
                is_final_round_no_tools = round_idx == max_rounds - 1
                supports_tool_choice = (
                    _accepts_explicit_kwarg(self.gateway_client.stream_chat, "tool_choice")
                    and bool(getattr(self.gateway_client, "_supports_tool_choice", True))
                )
                if is_final_round_no_tools and base_tools and not supports_tool_choice:
                    round_tools = None
                else:
                    round_tools = base_tools

                if round_idx > 0 and len(messages) > 4:
                    raw_ctx = getattr(self.gateway_client, "context_limit", 128000)
                    ctx_limit = (
                        int(raw_ctx)
                        if isinstance(raw_ctx, (int, float))
                        and not isinstance(raw_ctx, bool)
                        and raw_ctx > 0
                        else 128000
                    )
                    compact_trigger = min(int(ctx_limit * 0.60), 32_000)
                    est_tokens = estimate_loop_tokens(messages, round_tools)
                    if est_tokens > compact_trigger:
                        compacted = compact_loop_messages(
                            messages,
                            ledger.render_prompt_block(),
                            objective=text_prompt,
                        )
                        if estimate_loop_tokens(compacted, round_tools) < est_tokens:
                            log.info(
                                "Compacted mid-loop context at round %d (est_tokens=%d > trigger=%d, msgs %d -> %d)",
                                round_idx,
                                est_tokens,
                                compact_trigger,
                                len(messages),
                                len(compacted),
                            )
                            messages = compacted
                            last_ui_table = None

                if round_idx == 0:
                    clock.mark_request_sent()

                stream_kwargs: dict[str, Any] = {"tools": round_tools}
                if is_final_round_no_tools and supports_tool_choice and base_tools:
                    stream_kwargs["tool_choice"] = "none"
                if is_work_mode:
                    if _accepts_kwarg(self.gateway_client.stream_chat, "temperature"):
                        stream_kwargs["temperature"] = 0.0
                    if _accepts_kwarg(self.gateway_client.stream_chat, "max_tokens"):
                        stream_kwargs["max_tokens"] = 2048
                if (is_work_mode or use_agent_loop) and _accepts_kwarg(
                    self.gateway_client.stream_chat, "thinking_level"
                ):
                    stream_kwargs["thinking_level"] = next_thinking_level
                if (
                    not is_work_mode
                    and not use_agent_loop
                    and getattr(self.gateway_client, "api_mode", None) == "colab"
                    and _accepts_kwarg(self.gateway_client.stream_chat, "frequency_penalty")
                ):
                    stream_kwargs["frequency_penalty"] = 0.3

                async for event in self.gateway_client.stream_chat(messages, **stream_kwargs):
                    if clock.headers_t is None:
                        clock.mark_headers_received()
                    ev_type = event.get("type")
                    if ev_type == "delta":
                        delta = str(event.get("content") or "")
                        if not delta:
                            continue
                        if clock.first_token_t is None:
                            clock.mark_first_token()
                        round_text += delta
                        if not is_work_mode:
                            if not started_stream_ui:
                                started_stream_ui = True
                                self.orb.set_state(ImaState.ANSWERING)
                                self.hud.show_reply(
                                    AssistantReply(text="", spoken_text=""),
                                    anchor_center=self.orb.center_point(),
                                )
                            self.hud.stream_token(delta)
                            if self.tts.enabled:
                                _emit_speech(speech_chunker.feed(delta))

                    elif ev_type == "tool_call":
                        round_tool_events.append(event)

                    elif ev_type == "error":
                        _abort_speech_stream()
                        kind = str(event.get("kind") or "")
                        if kind == "aborted":
                            turn_cancel.set()
                            return None
                        if kind in ("client", "server", "bad_tool_call") or self._live_mic_active:
                            msg = str(event.get("message") or kind or "request error")
                            if self._live_mic_active and kind not in ("client", "server", "bad_tool_call"):
                                msg = f"{msg} — still listening."
                            self._handle_turn_error(msg)
                            return None
                        self._handle_gateway_disconnect(str(event.get("message") or kind or "gateway error"))
                        return None

                    elif ev_type == "done":
                        clock.add_usage(event.get("usage"), model=_client_model_name(self.gateway_client))
                        break

                if is_final_round_no_tools and supports_tool_choice and round_tool_events:
                    log.warning(
                        "Ignoring %d stray tool call(s) emitted on final tool_choice='none' round",
                        len(round_tool_events),
                    )
                    round_tool_events = []

                if (
                    not round_tool_events
                    and (is_work_mode or use_agent_loop)
                    and is_poisoned_tool_markup(round_text)
                ):
                    dsml_leak_count += 1
                    if not is_work_mode:
                        _abort_speech_stream()
                    if dsml_leak_count == 1 and round_idx < max_rounds - 1:
                        log.warning(
                            "Detected leaked tool markup on round %d; issuing 1-shot repair retry",
                            round_idx,
                        )
                        _record_distress()
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Format error: raw tool markup leaked as plain text. "
                                    "Call a tool through the API tool interface, or reply in plain English with no markup."
                                ),
                            }
                        )
                        round_idx += 1
                        continue
                    log.warning(
                        "Detected repeated/final leaked tool markup on round %d; aborting turn cleanly",
                        round_idx,
                    )
                    full_text = ""
                    empty_reply = True
                    dsml_aborted = True
                    break

                if not round_tool_events:
                    full_text = round_text
                    if not full_text.strip() and (is_work_mode or bool(ledger.entries)):
                        empty_reply = True
                        if is_final_round_no_tools and bool(ledger.entries):
                            hit_step_cap = True
                    else:
                        completed_with_reply = True
                    break

                auto_read_pairs: list[tuple[dict[str, Any], ActionProposal]] = []
                auto_read_results: list[tuple[dict[str, Any], ActionProposal, str]] = []
                open_app_planned: list[tuple[dict[str, Any], ActionProposal]] = []
                gui_planned: list[tuple[dict[str, Any], ActionProposal]] = []
                deferred_non_gui: list[tuple[dict[str, Any], ActionProposal]] = []
                zoom_images: list[tuple[str, list[int]]] = []
                followup_user_msgs: list[dict[str, Any]] = []
                clock.mark_dispatch_start()
                active_cap = effective_capture or capture or self._last_capture

                # Pass 1: sync partition and deterministic policy checks on Qt thread
                planned: list[tuple[int, str, dict[str, Any], ActionProposal, Any]] = []
                coro_indices: list[int] = []
                coros: list[Any] = []
                io_labels: list[str] = []
                has_inspect = False
                has_read = False
                for idx, raw_ev in enumerate(round_tool_events):
                    prop = _build_action_proposal(
                        raw_ev,
                        active_cap,
                        inspect_crop=self._last_inspect_crop,
                    )
                    if prop is None:
                        continue
                    if prop.action_type == ActionType.ANNOTATE_SCREEN:
                        planned.append((idx, "annotate", raw_ev, prop, None))
                        coro_indices.append(idx)
                        coros.append(
                            self._maybe_refine_annotate_payload(
                                prop,
                                active_cap,
                                context=text_prompt,
                            )
                        )
                    elif prop.action_type == ActionType.INSPECT_REGION:
                        decision = self.policy.evaluate(prop)
                        if not decision.allowed or decision.requires_approval:
                            if decision.tier == PermissionTier.HARD_BLOCKED:
                                self.audit.record(
                                    self.audit.make_record(
                                        session_id=self.session_id,
                                        tier=decision.tier,
                                        action_type=prop.action_type.value,
                                        decision="blocked_policy",
                                        payload=prop.payload,
                                        target_app=(
                                            prop.target_window.process_name
                                            if prop.target_window
                                            else None
                                        ),
                                        target_hwnd=(
                                            prop.target_window.hwnd
                                            if prop.target_window
                                            else None
                                        ),
                                        result_status=decision.reason,
                                    )
                                )
                            planned.append(
                                (
                                    idx,
                                    "blocked_read",
                                    raw_ev,
                                    prop,
                                    f"Blocked by local safety policy: {decision.reason}",
                                )
                            )
                        else:
                            has_inspect = True
                            io_labels.append("Inspecting region…")
                            planned.append((idx, "inspect", raw_ev, prop, decision))
                            coro_indices.append(idx)
                            coros.append(
                                asyncio.to_thread(
                                    self._prepare_inspect_region,
                                    prop,
                                    active_cap,
                                )
                            )
                    elif prop.action_type in (
                        ActionType.READ_FILE,
                        ActionType.LIST_DIRECTORY,
                        ActionType.SEARCH_FILES,
                        ActionType.GREP_FILES,
                        ActionType.LIST_WINDOWS,
                        ActionType.READ_CLIPBOARD,
                        ActionType.WAIT,
                    ):
                        decision = self.policy.evaluate(prop)
                        if decision.allowed and not decision.requires_approval:
                            if prop.action_type == ActionType.READ_CLIPBOARD:
                                clipboard_read_in_turn = True
                            has_read = True
                            io_labels.append(f"{prop.label}…")
                            planned.append((idx, "read", raw_ev, prop, decision))
                            coro_indices.append(idx)
                            coros.append(
                                asyncio.to_thread(
                                    self.executor.execute,
                                    prop,
                                    True,
                                    self.session_id,
                                )
                            )
                        else:
                            if decision.tier == PermissionTier.HARD_BLOCKED:
                                self.audit.record(
                                    self.audit.make_record(
                                        session_id=self.session_id,
                                        tier=decision.tier,
                                        action_type=prop.action_type.value,
                                        decision="blocked_policy",
                                        payload=prop.payload,
                                        result_status=decision.reason,
                                    )
                                )
                            planned.append(
                                (
                                    idx,
                                    "blocked_read",
                                    raw_ev,
                                    prop,
                                    f"Blocked by local safety policy: {decision.reason}",
                                )
                            )
                    elif prop.action_type == ActionType.OPEN_APP:
                        open_app_planned.append((raw_ev, prop))
                    elif prop.action_type in _GUI_ACTIONS:
                        use_agent_loop = True
                        max_rounds = max(max_rounds, max(1, int(self.settings.agent_max_steps)))
                        gui_planned.append((raw_ev, prop))
                    elif proposal is None:
                        proposal = prop
                    else:
                        log.warning(
                            "Deferring extra non-read action proposal %s (%s) in same tool round",
                            prop.id,
                            prop.action_type.value,
                        )
                        deferred_non_gui.append((raw_ev, prop))

                # Pass 2: run all auto-read / refine / inspect work concurrently
                if has_inspect or has_read:
                    status_text = (
                        io_labels[0]
                        if len(io_labels) == 1
                        else f"Running {len(io_labels)} read tools…"
                    )
                    self.orb.set_state(ImaState.THINKING)
                    if is_work_mode and hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step(status_text, anchor_center=self.orb.center_point())
                    else:
                        self.hud.show_thinking(status_text, anchor_center=self.orb.center_point())

                batch_map: dict[int, Any] = {}
                if coros:
                    gathered = await asyncio.gather(*coros)
                    batch_map = dict(zip(coro_indices, gathered))

                # Pass 3: apply results synchronously in original index order on Qt thread
                for idx, kind, raw_ev, prop, meta in planned:
                    auto_read_pairs.append((raw_ev, prop))
                    target_desc = format_action_target(
                        prop.action_type.value,
                        raw_ev.get("arguments"),
                        prop,
                    )
                    if kind == "annotate":
                        refined_prop = batch_map[idx]
                        out_txt = self._execute_annotate_screen(refined_prop, active_cap)
                        ledger.record(
                            prop.action_type.value,
                            target_desc,
                            _short_tool_outcome(out_txt),
                            _capture_window_title(active_cap),
                        )
                    elif kind == "inspect":
                        out_txt, zoom_info, crop_meta, audit_payload = batch_map[idx]
                        if crop_meta is not None:
                            self._last_inspect_crop = crop_meta
                        if zoom_info is not None:
                            zoom_images.append(zoom_info)
                        if audit_payload is not None:
                            self.audit.record(
                                self.audit.make_record(
                                    session_id=self.session_id,
                                    tier=meta.tier,
                                    action_type=prop.action_type.value,
                                    decision="auto_read",
                                    payload=audit_payload,
                                    target_app=active_cap.window.process_name if active_cap is not None else None,
                                    target_hwnd=active_cap.window.hwnd if active_cap is not None else None,
                                    result_status="ok",
                                )
                            )
                        ledger.record(
                            prop.action_type.value,
                            target_desc,
                            "ok" if zoom_info is not None else _short_tool_outcome(out_txt),
                            _capture_window_title(active_cap),
                        )
                    elif kind == "read":
                        res = batch_map[idx]
                        out_txt = res.output if res.ok else (res.error or "Failed to read target")
                        if res.ok:
                            _record_progress()
                        ledger.record(
                            prop.action_type.value,
                            target_desc,
                            "ok" if res.ok else f"error: {res.error or 'failed'}",
                            _capture_window_title(active_cap),
                        )
                    else:
                        out_txt = str(meta)
                        ledger.record(
                            prop.action_type.value,
                            target_desc,
                            "blocked",
                            _capture_window_title(active_cap),
                        )
                    auto_read_results.append((raw_ev, prop, out_txt))

                # Pass 3.5: execute open_app inline with full policy/SafetySheet gating and foreground refresh
                stop_loop_early = False
                open_app_switched_window = False
                for raw_ev, prop in open_app_planned:
                    if turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    app_target = format_action_target(
                        ActionType.OPEN_APP.value,
                        raw_ev.get("arguments"),
                        prop,
                    )
                    decision = self.policy.evaluate(prop)
                    if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                        auto_read_pairs.append((raw_ev, prop))
                        self.audit.record(
                            self.audit.make_record(
                                session_id=self.session_id,
                                tier=decision.tier,
                                action_type=prop.action_type.value,
                                decision="blocked_policy",
                                payload=prop.payload,
                                target_app=prop.target_window.process_name if prop.target_window else None,
                                target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                                result_status=decision.reason,
                            )
                        )
                        out_txt = f"Blocked by local safety policy: {decision.reason}"
                        ledger.record(
                            ActionType.OPEN_APP.value,
                            app_target,
                            f"blocked: {decision.reason}",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    exec_prop = prop
                    if decision.requires_approval:
                        if takeover_armed:
                            self._set_takeover_armed(False)
                            takeover_armed = False
                        gated = prop.model_copy(
                            update={"tier": decision.tier, "requires_approval": True}
                        )
                        try:
                            if _accepts_kwarg(self._wait_for_safety_decision, "timeout_s"):
                                approved = await self._wait_for_safety_decision(
                                    gated,
                                    timeout_s=safety_timeout_s,
                                )
                            else:
                                approved = await self._wait_for_safety_decision(gated)
                        except asyncio.TimeoutError:
                            await asyncio.to_thread(
                                self._exec_proposal_sync,
                                gated,
                                False,
                                turn_cancel,
                            )
                            auto_read_pairs.append((raw_ev, prop))
                            notice = "Approval timed out — action not executed"
                            ledger.record(
                                ActionType.OPEN_APP.value,
                                app_target,
                                "approval timed out",
                                _capture_window_title(active_cap),
                            )
                            ledger.paused_reason = "Approval timed out"
                            auto_read_results.append((raw_ev, prop, notice))
                            if is_work_mode and hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    notice,
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(4500)
                                work_notice_shown = True
                            full_text = notice
                            stop_loop_early = True
                            break
                        if not approved:
                            await asyncio.to_thread(
                                self._exec_proposal_sync,
                                gated,
                                False,
                                turn_cancel,
                            )
                            auto_read_pairs.append((raw_ev, prop))
                            ledger.record(
                                ActionType.OPEN_APP.value,
                                app_target,
                                "declined",
                                _capture_window_title(active_cap),
                            )
                            auto_read_results.append(
                                (raw_ev, prop, "User declined this action on SafetySheet.")
                            )
                            continue
                        exec_prop = gated

                    auto_read_pairs.append((raw_ev, prop))
                    step_label = f"Opening {prop.payload.strip() or 'app'}…"
                    self.orb.set_state(ImaState.THINKING)
                    if is_work_mode and hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())
                    else:
                        self.hud.show_thinking(step_label, anchor_center=self.orb.center_point())

                    prev_win = active_cap.window if active_cap is not None else None
                    prev_hwnd = int(prev_win.hwnd) if prev_win is not None else 0
                    res = await asyncio.to_thread(
                        self._exec_proposal_sync,
                        exec_prop,
                        True,
                        turn_cancel,
                    )
                    if turn_cancel.is_set() or res.decision == "killed":
                        turn_cancel.set()
                        stop_loop_early = True
                        break
                    if not res.ok:
                        out_txt = res.error or f"Failed to open {prop.payload or 'app'} ({res.decision})."
                        ledger.record(
                            ActionType.OPEN_APP.value,
                            app_target,
                            f"error: {out_txt}",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    use_agent_loop = True
                    max_rounds = max(max_rounds, max(1, int(self.settings.agent_max_steps)))
                    _record_progress()
                    out_txt = res.output.strip() or f"Opened {prop.payload or 'app'}."
                    settle_s = max(0.0, float(self.settings.agent_settle_ms) / 1000.0)
                    if settle_s > 0.0:
                        cancelled_during_settle = await asyncio.to_thread(turn_cancel.wait, settle_s)
                        if cancelled_during_settle or turn_cancel.is_set():
                            stop_loop_early = True
                            break

                    clock.screen_changed = None
                    new_cap, blocked = await self._capture_screen_safe(
                        turn_clock=clock,
                        extract_ui=True,
                        check_change_gate=True,
                        max_edge=max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE),
                        save=False,
                    )
                    if blocked or turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    if new_cap is not None:
                        post_win = getattr(new_cap, "window", None)
                        post_hwnd = int(getattr(post_win, "hwnd", 0) or 0) if post_win is not None else 0
                        if post_hwnd != prev_hwnd:
                            open_app_switched_window = True
                        capture = new_cap
                        effective_capture = new_cap
                        active_cap = new_cap
                        self._last_capture = new_cap
                        self._last_inspect_crop = None
                        self._sync_refined_cache_window(new_cap)
                        new_win_oa = getattr(new_cap, "window", None)
                        last_ui_table = getattr(new_cap, "ui_elements", None)
                        last_ui_hwnd = (
                            int(new_win_oa.hwnd) if new_win_oa is not None else None
                        )
                        followup_user_msgs.append(_format_capture_user_message(new_cap, out_txt))
                        ledger.record(
                            ActionType.OPEN_APP.value,
                            app_target,
                            "ok",
                            _capture_window_title(new_cap),
                        )
                    else:
                        ledger.record(
                            ActionType.OPEN_APP.value,
                            app_target,
                            "ok",
                            _capture_window_title(active_cap),
                        )
                    auto_read_results.append((raw_ev, prop, out_txt))

                # Pass 4: execute GUI actions sequentially with ActingLock, TakeoverMonitor, UIPI fallback, verify
                for raw_ev, prop in gui_planned:
                    if stop_loop_early:
                        break
                    if turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    gui_target = format_action_target(
                        prop.action_type.value,
                        raw_ev.get("arguments"),
                        prop,
                    )
                    if open_app_switched_window:
                        auto_read_pairs.append((raw_ev, prop))
                        out_txt = (
                            "Deferred: active window changed after open_app; "
                            "inspect the refreshed screenshot before acting."
                        )
                        ledger.record(
                            prop.action_type.value,
                            gui_target,
                            "deferred (window changed)",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue
                    pre_decision = self.policy.evaluate(prop)
                    if not pre_decision.allowed or pre_decision.tier == PermissionTier.HARD_BLOCKED:
                        auto_read_pairs.append((raw_ev, prop))
                        self.audit.record(
                            self.audit.make_record(
                                session_id=self.session_id,
                                tier=pre_decision.tier,
                                action_type=prop.action_type.value,
                                decision="blocked_policy",
                                payload=prop.payload,
                                target_app=prop.target_window.process_name if prop.target_window else None,
                                target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                                result_status=pre_decision.reason,
                            )
                        )
                        out_txt = f"Blocked by local safety policy: {pre_decision.reason}"
                        ledger.record(
                            prop.action_type.value,
                            gui_target,
                            f"blocked: {pre_decision.reason}",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    _gs_args = raw_ev.get("arguments")
                    _gs_eid = _gs_args.get("element_id") if isinstance(_gs_args, dict) else None
                    _gs_ui = getattr(active_cap, "ui_elements", None)
                    _gs_source = (
                        (getattr(_gs_ui, "source", None) or "uia")
                        if str(_gs_eid or "").strip() and _gs_ui is not None and _gs_ui.get(_gs_eid) is not None
                        else None
                    )
                    prop, refine_outcome = await self._maybe_refine_gui_proposal_detailed(
                        raw_ev, prop, active_cap, context=text_prompt, grounding_source=_gs_source
                    )
                    if turn_cancel.is_set():
                        stop_loop_early = True
                        break
                    auto_read_pairs.append((raw_ev, prop))
                    if refine_outcome is not None and refine_outcome.not_found:
                        raw_args_nf = raw_ev.get("arguments")
                        raw_label_nf = (
                            str(raw_args_nf.get("label") or "").strip()
                            if isinstance(raw_args_nf, dict)
                            else ""
                        )
                        target_label = (refine_outcome.target or raw_label_nf or prop.label or "target").strip()
                        crop_desc = (
                            list(refine_outcome.crop_rect)
                            if refine_outcome.crop_rect is not None
                            else "unknown"
                        )
                        out_txt = (
                            f"NOT EXECUTED: Target '{target_label}' was not found inside crop {crop_desc} "
                            "or on the full screenshot. Re-scan carefully from the full image — do not retry near that empty region."
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        ledger.record(
                            prop.action_type.value,
                            gui_target,
                            "not found",
                            _capture_window_title(active_cap),
                        )
                        nf_key = _gui_not_found_key(raw_ev, prop, target_label)
                        not_found_counts[nf_key] = not_found_counts.get(nf_key, 0) + 1
                        _record_distress()
                        if not_found_counts[nf_key] >= _NOT_FOUND_ABORT_LIMIT:
                            notice = f"Couldn't locate {target_label}"
                            ledger.paused_reason = notice
                            if hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    notice,
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(2500)
                            work_notice_shown = True
                            full_text = notice
                            stop_loop_early = True
                            break
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                f"Couldn't find {target_label} — re-scanning…",
                                anchor_center=self.orb.center_point(),
                            )
                        continue
                    decision = self.policy.evaluate(prop)
                    if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                        self.audit.record(
                            self.audit.make_record(
                                session_id=self.session_id,
                                tier=decision.tier,
                                action_type=prop.action_type.value,
                                decision="blocked_policy",
                                payload=prop.payload,
                                target_app=prop.target_window.process_name if prop.target_window else None,
                                target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                                result_status=decision.reason,
                            )
                        )
                        out_txt = f"Blocked by local safety policy: {decision.reason}"
                        ledger.record(
                            prop.action_type.value,
                            gui_target,
                            f"blocked: {decision.reason}",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    exec_prop = prop
                    if decision.requires_approval:
                        if takeover_armed:
                            self._set_takeover_armed(False)
                            takeover_armed = False
                        gated = prop.model_copy(
                            update={"tier": decision.tier, "requires_approval": True}
                        )
                        try:
                            if _accepts_kwarg(self._wait_for_safety_decision, "timeout_s"):
                                approved = await self._wait_for_safety_decision(
                                    gated,
                                    timeout_s=safety_timeout_s,
                                )
                            else:
                                approved = await self._wait_for_safety_decision(gated)
                        except asyncio.TimeoutError:
                            await asyncio.to_thread(
                                self._exec_proposal_sync,
                                gated,
                                False,
                                turn_cancel,
                            )
                            notice = "Approval timed out — action not executed"
                            ledger.record(
                                prop.action_type.value,
                                gui_target,
                                "approval timed out",
                                _capture_window_title(active_cap),
                            )
                            ledger.paused_reason = "Approval timed out"
                            auto_read_results.append((raw_ev, prop, notice))
                            if is_work_mode and hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    notice,
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(4500)
                                work_notice_shown = True
                            full_text = notice
                            stop_loop_early = True
                            break
                        if not approved:
                            await asyncio.to_thread(
                                self._exec_proposal_sync,
                                gated,
                                False,
                                turn_cancel,
                            )
                            ledger.record(
                                prop.action_type.value,
                                gui_target,
                                "declined",
                                _capture_window_title(active_cap),
                            )
                            auto_read_results.append(
                                (raw_ev, prop, "User declined this action on SafetySheet.")
                            )
                            continue
                        exec_prop = gated

                    if not holding_acting_lock:
                        if not self._acting_lock.acquire():
                            ledger.record(
                                prop.action_type.value,
                                gui_target,
                                "acting lock busy",
                                _capture_window_title(active_cap),
                            )
                            ledger.paused_reason = "Another agent is using the mouse"
                            if hasattr(self.hud, "show_work_step"):
                                self.hud.show_work_step(
                                    "Another agent is using the mouse",
                                    done=True,
                                    anchor_center=self.orb.center_point(),
                                )
                                if not self._live_mic_active:
                                    self._schedule_work_pill_hide(2500)
                            work_notice_shown = True
                            auto_read_results.append(
                                (raw_ev, prop, "Acting lock is busy — another agent is controlling input.")
                            )
                            stop_loop_early = True
                            break
                        holding_acting_lock = True

                    self._ensure_takeover_armed()
                    takeover_armed = True
                    step_label = _format_work_step_label(exec_prop)
                    prev_win = active_cap.window if active_cap is not None else None
                    prev_hwnd = int(prev_win.hwnd) if prev_win is not None else 0
                    prev_title = str(prev_win.title or "") if prev_win is not None else ""
                    exec_data = _parse_gui_action_json(exec_prop)
                    is_spatial_click = (
                        exec_prop.action_type in _SPATIAL_GUARD_ACTIONS
                        and not str(exec_data.get("element_id") or "").strip()
                    )
                    click_x = _coerce_int(exec_data.get("x"))
                    click_y = _coerce_int(exec_data.get("y"))
                    self.orb.set_state(ImaState.THINKING)
                    if hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

                    hid_hud_for_click = self._gui_proposal_hits_hud(exec_prop)
                    if hid_hud_for_click:
                        self.hud.hide()
                        await asyncio.sleep(0.03)
                    try:
                        res = await asyncio.to_thread(
                            self._exec_proposal_sync,
                            exec_prop,
                            True,
                            turn_cancel,
                        )
                    finally:
                        if hid_hud_for_click and not turn_cancel.is_set() and hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

                    if turn_cancel.is_set() or res.decision == "killed":
                        turn_cancel.set()
                        stop_loop_early = True
                        break

                    if res.decision == "blocked_uipi":
                        target_exe = self._show_uipi_guide_fallback(exec_prop, active_cap)
                        msg = (
                            f"{target_exe} is elevated — pointing instead"
                        )
                        ledger.record(
                            exec_prop.action_type.value,
                            gui_target,
                            "blocked (UIPI)",
                            _capture_window_title(active_cap),
                        )
                        ledger.paused_reason = msg
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                msg,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(3000)
                        work_notice_shown = True
                        auto_read_results.append(
                            (
                                raw_ev,
                                prop,
                                f"Blocked by Windows UIPI: {target_exe} is elevated; pointed at the target on screen instead.",
                            )
                        )
                        full_text = msg
                        stop_loop_early = True
                        break

                    if not res.ok:
                        out_txt = res.error or f"Action failed ({res.decision})."
                        ledger.record(
                            exec_prop.action_type.value,
                            gui_target,
                            f"error: {out_txt}",
                            _capture_window_title(active_cap),
                        )
                        auto_read_results.append((raw_ev, prop, out_txt))
                        continue

                    out_txt = res.output.strip() or f"Completed {exec_prop.action_type.value}."
                    settle_s = max(0.0, float(self.settings.agent_settle_ms) / 1000.0)
                    if settle_s > 0.0:
                        cancelled_during_settle = await asyncio.to_thread(turn_cancel.wait, settle_s)
                        if cancelled_during_settle or turn_cancel.is_set():
                            stop_loop_early = True
                            break

                    clock.screen_changed = None
                    new_cap, blocked = await self._capture_screen_safe(
                        turn_clock=clock,
                        extract_ui=True,
                        check_change_gate=True,
                        max_edge=(
                            max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE)
                            if (is_work_mode or use_agent_loop)
                            else None
                        ),
                        save=False,
                    )
                    if blocked or turn_cancel.is_set():
                        stop_loop_early = True
                        break

                    sig = _gui_action_signature(exec_prop)
                    screen_changed = clock.screen_changed
                    if sig == last_gui_sig and screen_changed is False:
                        no_change_streak += 1
                    else:
                        last_gui_sig = sig
                        no_change_streak = 1 if screen_changed is False else 0

                    ui_changed = False
                    if new_cap is not None:
                        cap_prev_win = getattr(active_cap, "window", None)
                        cap_prev_hwnd = getattr(cap_prev_win, "hwnd", None)
                        cap_prev_title = getattr(cap_prev_win, "title", None)
                        cap_new_win = getattr(new_cap, "window", None)
                        cap_new_hwnd = getattr(cap_new_win, "hwnd", None)
                        cap_new_title = getattr(cap_new_win, "title", None)
                        window_changed = (cap_prev_hwnd is not None and cap_new_hwnd != cap_prev_hwnd) or (
                            cap_prev_title is not None and cap_new_title != cap_prev_title
                        )
                        has_prior_screen = any(_is_full_image_user_msg(m) for m in messages) or any(
                            _is_full_image_user_msg(m) for m in followup_user_msgs
                        )
                        curr_hwnd = int(cap_new_hwnd) if cap_new_hwnd is not None else None
                        prev_ui_for_diff = (
                            last_ui_table
                            if (
                                not window_changed
                                and curr_hwnd is not None
                                and last_ui_hwnd == curr_hwnd
                            )
                            else None
                        )

                        capture = new_cap
                        effective_capture = new_cap
                        active_cap = new_cap
                        self._last_capture = new_cap
                        self._last_inspect_crop = None
                        self._sync_refined_cache_window(new_cap)
                        ui_elements = getattr(new_cap, "ui_elements", None)
                        ui_control_count = len(ui_elements) if ui_elements is not None else 0

                        if ui_elements is not None and prev_ui_for_diff is not None:
                            curr_ui_len = len(ui_elements)
                            prev_ui_len = len(prev_ui_for_diff)
                            if curr_ui_len == 0 and prev_ui_len == 0:
                                ui_changed = False
                            else:
                                diff_preview, is_diff_preview = diff_ui_tables(
                                    prev_ui_for_diff, ui_elements
                                )
                                if is_diff_preview:
                                    ui_changed = diff_preview != "No UI control changes (IDs unchanged)."
                                else:
                                    curr_keys = [
                                        (str(getattr(el, "role", "")), str(getattr(el, "name", "")))
                                        for el in ui_elements
                                    ]
                                    prev_keys = [
                                        (str(getattr(el, "role", "")), str(getattr(el, "name", "")))
                                        for el in prev_ui_for_diff
                                    ]
                                    ui_changed = curr_keys != prev_keys
                        elif window_changed and ui_elements is not None and len(ui_elements) > 0:
                            ui_changed = True

                        exec_target_role = str(exec_data.get("element_role") or "")
                        exec_target_name = str(
                            exec_data.get("element_name")
                            or exec_data.get("label")
                            or exec_prop.label
                            or ""
                        )
                        action_may_open_popup = action_may_open_overlay(
                            exec_prop.action_type.value,
                            target_role=exec_target_role,
                            target_name=exec_target_name,
                        ) or (screen_changed is True and not ui_changed)

                        if screen_changed is False and has_prior_screen and not window_changed:
                            refresh_note = out_txt
                            if exec_prop.action_type == ActionType.UI_PRESS and not ui_changed:
                                refresh_note = (
                                    f"{out_txt}\n"
                                    "NOTE: UIA Invoke reported success but nothing changed on screen. "
                                    "Some Win32 toolbars (e.g., LTspice Run/Pause) ignore UIA Invoke — "
                                    "retry with a physical click (x/y or point_2d) instead of ui_press."
                                )
                            followup_user_msgs.append(
                                _format_capture_text_only_message(
                                    new_cap,
                                    refresh_note,
                                    unchanged=True,
                                    prev_ui_elements=prev_ui_for_diff,
                                )
                            )
                        elif should_attach_screenshot(
                            is_first_round=not has_prior_screen,
                            window_changed=window_changed,
                            ui_control_count=ui_control_count,
                            force_visual=(exec_prop.action_type == ActionType.SCROLL),
                            action_may_open_popup=action_may_open_popup,
                        ):
                            followup_user_msgs.append(_format_capture_user_message(new_cap, out_txt))
                        else:
                            followup_user_msgs.append(
                                _format_capture_text_only_message(
                                    new_cap,
                                    out_txt,
                                    unchanged=False,
                                    prev_ui_elements=prev_ui_for_diff,
                                )
                            )
                        last_ui_table = ui_elements
                        last_ui_hwnd = curr_hwnd

                    if screen_changed is False:
                        gui_outcome = "ok (no visual change)"
                    elif screen_changed is True:
                        gui_outcome = "ok (changed)"
                    else:
                        gui_outcome = "ok"
                    ledger.record(
                        exec_prop.action_type.value,
                        gui_target,
                        gui_outcome,
                        _capture_window_title(new_cap or active_cap),
                    )

                    post_win = new_cap.window if new_cap is not None else prev_win
                    post_hwnd = int(post_win.hwnd) if post_win is not None else prev_hwnd
                    post_title = str(post_win.title or "") if post_win is not None else prev_title
                    opened_new_window = (post_hwnd != prev_hwnd) or (post_title != prev_title)

                    step_distressed = False
                    if screen_changed is True or ui_changed:
                        _record_progress()
                    elif no_change_streak >= 1:
                        step_distressed = True

                    osc_sig = "|".join(
                        str(part)
                        for part in (
                            exec_prop.action_type.value,
                            exec_data.get("element_id") or "",
                            exec_data.get("point_2d") or "",
                            exec_data.get("box_2d") or "",
                            exec_data.get("to_point_2d") or "",
                            exec_data.get("to_x") if "to_x" in exec_data else "",
                            exec_data.get("to_y") if "to_y" in exec_data else "",
                            f"{click_x},{click_y}"
                            if click_x is not None or click_y is not None
                            else "",
                            exec_data.get("dx") or 0,
                            exec_data.get("dy") or 0,
                            exec_data.get("keys") or "",
                            exec_data.get("text")
                            if "text" in exec_data
                            else exec_data.get("value") or "",
                            exec_data.get("element_name") or exec_data.get("label") or "",
                        )
                    )
                    osc_tracker.record(osc_sig, screen_changed is True or ui_changed, post_hwnd)
                    osc_cycle = osc_tracker.detect_cycle()
                    osc_abort = False
                    if osc_cycle is not None:
                        if not osc_warned_once:
                            osc_warned_once = True
                            step_distressed = True
                            followup_user_msgs.append(
                                {
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": (
                                                "Loop detected: alternating between two no-effect actions. "
                                                "Choose a different strategy or pause."
                                            ),
                                        }
                                    ],
                                }
                            )
                        else:
                            osc_abort = True

                    if step_distressed:
                        _record_distress()

                    spatial_miss_limit_hit = False
                    spatial_miss_label = ""
                    if is_spatial_click and click_x is not None and click_y is not None and not opened_new_window:
                        target_key = _gui_target_key(raw_ev, exec_prop)
                        recent_gui_clicks.append((target_key, click_x, click_y, post_hwnd))
                        region_misses = sum(
                            1
                            for k, px, py, ph in recent_gui_clicks
                            if k == target_key
                            and ph == post_hwnd
                            and math.hypot(click_x - px, click_y - py) <= _SPATIAL_MISS_RADIUS_PX
                        )
                        if region_misses >= _SPATIAL_MISS_LIMIT:
                            spatial_miss_limit_hit = True
                            raw_args_sp = raw_ev.get("arguments")
                            raw_label_sp = (
                                str(raw_args_sp.get("label") or "").strip()
                                if isinstance(raw_args_sp, dict)
                                else ""
                            )
                            spatial_miss_label = raw_label_sp or exec_prop.label or "target"

                    auto_read_results.append((raw_ev, prop, out_txt))
                    if osc_abort:
                        notice = "Paused — repeating two actions with no screen change"
                        ledger.paused_reason = notice
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                notice,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(2500)
                        work_notice_shown = True
                        full_text = notice
                        stop_loop_early = True
                        break
                    if no_change_streak >= 3:
                        notice = "Stopped — screen didn't change"
                        ledger.paused_reason = notice
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                notice,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(2500)
                        work_notice_shown = True
                        full_text = notice
                        stop_loop_early = True
                        break
                    if spatial_miss_limit_hit:
                        notice = f"Couldn't locate {spatial_miss_label}"
                        ledger.paused_reason = notice
                        if hasattr(self.hud, "show_work_step"):
                            self.hud.show_work_step(
                                notice,
                                done=True,
                                anchor_center=self.orb.center_point(),
                            )
                            if not self._live_mic_active:
                                self._schedule_work_pill_hide(2500)
                        work_notice_shown = True
                        full_text = notice
                        stop_loop_early = True
                        break

                clock.mark_dispatch_done()

                if stop_loop_early or turn_cancel.is_set():
                    if turn_cancel.is_set():
                        return None
                    break

                repeated_deferred = False
                queued_name = proposal.action_type.value if proposal is not None else "earlier action"
                for raw_ev, prop in deferred_non_gui:
                    prop_name = str(raw_ev.get("name") or prop.action_type.value)
                    if prop_name in deferred_warned_names:
                        repeated_deferred = True
                    deferred_warned_names.add(prop_name)
                    deferred_target = format_action_target(
                        prop_name,
                        raw_ev.get("arguments"),
                        prop,
                    )
                    deferred_msg = (
                        f"Not executed: '{queued_name}' is already queued for after this turn "
                        f"(limit: 1 non-GUI action per turn). Do NOT retry '{prop_name}' now — "
                        f"reply briefly to finish so '{queued_name}' can run."
                    )
                    auto_read_pairs.append((raw_ev, prop))
                    auto_read_results.append((raw_ev, prop, deferred_msg))
                    ledger.record(
                        prop_name,
                        deferred_target,
                        "deferred (one per round)",
                        _capture_window_title(active_cap),
                    )
                if repeated_deferred:
                    log.info(
                        "Stopping loop early after repeated deferred non-GUI proposal retry (queued=%s)",
                        queued_name,
                    )
                    break

                if auto_read_results:
                    if not is_work_mode and self.tts.enabled:
                        _emit_speech(speech_chunker.finish())
                    speech_chunker = IncrementalSpeechChunker()

                    def _format_assistant_tool_call(raw_ev: dict[str, Any], prop: ActionProposal) -> dict[str, Any]:
                        tc_entry: dict[str, Any] = {
                            "id": str(raw_ev.get("id") or prop.id),
                            "type": "function",
                            "function": {
                                "name": str(raw_ev.get("name") or prop.action_type.value),
                                "arguments": json.dumps(raw_ev.get("arguments") or {}),
                            },
                        }
                        thought_sig = raw_ev.get("thought_signature")
                        if isinstance(thought_sig, str) and thought_sig:
                            tc_entry["extra_content"] = {"google": {"thought_signature": thought_sig}}
                        return tc_entry

                    messages.append(
                        {
                            "role": "assistant",
                            "content": round_text or "",
                            "tool_calls": [
                                _format_assistant_tool_call(raw_ev, prop)
                                for raw_ev, prop in auto_read_pairs
                            ],
                        }
                    )
                    for raw_ev, prop, tool_out in auto_read_results:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(raw_ev.get("id") or prop.id),
                                "content": tool_out,
                            }
                        )
                    round_zoom_start_idx: int | None = len(messages) if zoom_images else None
                    for zoom_uri, box_norm in zoom_images:
                        messages.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            f"Zoomed native crop covering full-window box_2d={box_norm} (0-1000). "
                                            "If the control is in Visible UI controls, pass its element_id to annotate_screen "
                                            "or click/ui_press; otherwise pass zoom_relative: true with box_2d/point_2d "
                                            "relative to this crop (0=top/left, 1000=bottom/right), or full-window box_2d "
                                            "inside this region."
                                        ),
                                    },
                                    {"type": "image_url", "image_url": {"url": zoom_uri}},
                                ],
                            }
                        )
                    for user_msg in followup_user_msgs:
                        messages.append(user_msg)
                    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=round_zoom_start_idx)
                    if ledger.entries:
                        _append_task_state_block(messages, ledger.render_prompt_block())
                    round_idx += 1
                    continue

                full_text = round_text
                if not full_text.strip() and (is_work_mode or bool(ledger.entries)):
                    empty_reply = True
                else:
                    completed_with_reply = True
                break

            if (
                not completed_with_reply
                and not stop_loop_early
                and not turn_cancel.is_set()
                and round_idx >= max_rounds
            ):
                hit_step_cap = True
        except asyncio.CancelledError:
            _abort_speech_stream()
            raise
        except GatewayError as exc:
            _abort_speech_stream()
            if self._live_mic_active and not turn_cancel.is_set() and self.gateway_client is not None:
                self._handle_turn_error(f"{exc} — still listening.")
            else:
                self._handle_gateway_disconnect(str(exc))
            return None
        except Exception as exc:
            _abort_speech_stream()
            log.exception("Unexpected error during chat stream")
            if self._live_mic_active and not turn_cancel.is_set() and self.gateway_client is not None:
                self._handle_turn_error(f"{exc} — still listening.")
            else:
                self._handle_gateway_disconnect(str(exc))
            return None
        finally:
            self._active_turn_clock = prev_active_clock
            if takeover_armed:
                self._set_takeover_armed(False)
            if holding_acting_lock:
                self._acting_lock.release()
            self._cancel_safety_waiter()

        pause_msg = ""
        if dsml_aborted:
            pause_msg = "Paused — model emitted malformed tool markup"
            ledger.paused_reason = pause_msg
            full_text = ""
        elif hit_step_cap:
            shown_steps = ledger.last_step or max_rounds
            ledger.paused_reason = f"Reached step limit ({max_rounds}/{max_rounds})"
            pause_msg = f"Paused at step {shown_steps}/{max_rounds} — say 'continue'"
            if not full_text.strip():
                full_text = pause_msg
        elif empty_reply:
            ledger.paused_reason = "Model returned no further action"
            pause_msg = "Paused — no further action — say 'continue'"
            if not full_text.strip():
                full_text = pause_msg

        if ledger.paused_reason:
            self._last_task_ledger = ledger
        elif completed_with_reply:
            self._last_task_ledger = None

        if is_work_mode:
            spoken_text = ""
        elif clipboard_read_in_turn:
            spoken_text = "I checked your clipboard."
        else:
            spoken_text = filter_for_speech(full_text)
        snippet = _extract_snippet(full_text, proposal)
        visual_entities = self.compressor.extract_entities(full_text)
        visual_summary = self.compressor.summarize(full_text) if capture is not None else None

        reply = AssistantReply(
            text=full_text,
            spoken_text=spoken_text,
            snippet=snippet,
            proposal=proposal,
            visual_note_summary=visual_summary,
            visual_entities=visual_entities,
        )
        self._last_reply = reply

        # Persist Layer-2 visual note from VLM analysis when a screen capture accompanied this turn
        if effective_capture is not None and user_msg_id and not dsml_aborted:
            note_screenshot_path = effective_capture.saved_path or ""
            if not note_screenshot_path and effective_capture.image_bytes:
                try:
                    self.settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
                    ext = "webp" if effective_capture.mime_type == "image/webp" else "png"
                    final_path = (
                        self.settings.screenshots_dir
                        / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{effective_capture.window.hwnd}.{ext}"
                    )
                    final_path.write_bytes(effective_capture.image_bytes)
                    note_screenshot_path = str(final_path)
                except OSError:
                    log.warning("Failed to persist final Work-mode screenshot for visual note", exc_info=True)
            note = self.compressor.build_note_record(
                message_id=user_msg_id,
                session_id=self.session_id,
                app_name=effective_capture.window.process_name,
                window_title=effective_capture.window.title,
                screenshot_path=note_screenshot_path,
                text=full_text,
                summary=visual_summary,
                entities=visual_entities,
            )
            saved_note = self.store.upsert_visual_note(note)
            self._last_visual_note_id = saved_note.id

        # Persist assistant turn to SQLite FTS5 (never persist aborted malformed tool markup)
        if not dsml_aborted:
            self.store.add_message(
                self.session_id,
                "assistant",
                full_text,
                spoken_summary=spoken_text,
                app_name=effective_capture.window.process_name if effective_capture is not None else None,
                window_title=effective_capture.window.title if effective_capture is not None else None,
            )

        if is_work_mode:
            if pause_msg and not work_notice_shown and not turn_cancel.is_set() and proposal is None:
                if hasattr(self.hud, "show_work_step"):
                    self.hud.show_work_step(
                        pause_msg,
                        done=True,
                        anchor_center=self.orb.center_point(),
                    )
                    if not self._live_mic_active:
                        self._schedule_work_pill_hide(4500)
                work_notice_shown = True
                self._set_idle_or_offline()
            elif not work_notice_shown and not turn_cancel.is_set() and proposal is None:
                if self._live_mic_active:
                    if hasattr(self.guide_overlay, "hide_cursor"):
                        self.guide_overlay.hide_cursor()
                    if hasattr(self.hud, "show_listening"):
                        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                else:
                    if hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step("Done", done=True, anchor_center=self.orb.center_point())
                    self._schedule_work_pill_hide(1600)
                self._set_idle_or_offline()
            elif proposal is not None:
                self.handle_action_request(proposal, preserve_hud_text=False)
            elif hasattr(self.guide_overlay, "hide_cursor"):
                self.guide_overlay.hide_cursor()
                self._set_idle_or_offline()
            clock.finish()
            self._record_telemetry(clock)
            return reply

        # Render final 3-layer Q&A HUD + Dual-Channel Local TTS (Buddy mode)
        self.orb.set_state(ImaState.ANSWERING)
        if not work_notice_shown:
            self.hud.show_reply(reply, anchor_center=self.orb.center_point())
        if hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if proposal is not None:
            self.handle_action_request(proposal, preserve_hud_text=True)

        if self.tts.enabled:
            _emit_speech(speech_chunker.finish())
        if speech_stream is not None:
            speech_stream.finish()
        elif (
            self.tts.enabled
            and spoken_text
            and not streamed_any_speech
            and not clipboard_read_in_turn
        ):
            if clock.tts_start_t is None:
                clock.mark_tts_start()
            tts_gen = self._begin_tts_gen()

            def _speak_first_audio() -> None:
                _mark_first_audio()
                if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                    self._tts_speaking_signal.emit(True)

            self._tts_task = self._schedule_coro(
                self._run_speak_tts_tracked(spoken_text, _speak_first_audio, tts_gen)
            )

        clock.finish()
        self._record_telemetry(clock)
        return reply

    def _prev_user_turn_attached_same_window(self, capture: CaptureResult) -> bool:
        """Return True if the immediately preceding hot user turn attached a screenshot for the same window."""
        if self.settings.hot_image_limit < 1:
            return False
        recent = self.store.get_recent_messages(self.session_id, max(2, self.settings.hot_text_turns))
        for msg in reversed(recent):
            if msg.get("role") != "user":
                continue
            return (
                bool(msg.get("has_image"))
                and (msg.get("app_name") or "") == (capture.window.process_name or "")
                and (msg.get("window_title") or "") == (capture.window.title or "")
            )
        return False
