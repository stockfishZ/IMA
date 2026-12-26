"""Voice and text turn orchestration mixin (slimmed facade <=950 lines)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from typing import Any

from ima.actions.browser_cdp import is_cdp_available
from ima.actions.instant import is_non_visual_instant_text, match_uia_button
from ima.audio.recorder import AudioRecorder, play_wake_chime
from ima.audio.speech_filter import IncrementalSpeechChunker
from ima.audio.tts import SpeechStream
from ima.client.gateway_client import GatewayError, GatewayUnavailableError
from ima.controller.post_action_verify import (
    DistressLadder,
    extract_pixel_changed,
    supplement_ocr_if_sparse,
)
from ima.controller.prompt_helpers import (
    _accepts_kwarg,
    _append_task_state_block,
    _client_model_name,
    _explicit_screen_look_request,
    _format_capture_user_message,
    _prune_loop_images_and_ui,
    _should_attach_screen,
    _should_extract_ui,
    compact_loop_messages,
    estimate_loop_tokens,
)
from ima.controller.steering import (
    SteeringMailbox,
    format_live_steering_message,
    get_cursor_pos_safe,
    should_refresh_voice_capture,
)
from ima.controller.task_state import (
    DEFAULT_LEDGER_TTL_S,
    OscillationTracker,
    TaskStateLedger,
    is_continuation_prompt,
    should_rehydrate_interrupted_ledger,
)
from ima.controller.tool_dispatch import (
    ToolDispatchMixin,
    TurnLoopState,
    _append_round_tool_messages,
    _capture_window_title,
    is_executable_salvaged_tool_call,
    salvage_leaked_tool_calls,
    strip_leaked_tool_markup,
)
from ima.controller.tools import MAX_TOOL_ROUNDS, _WORK_CAPTURE_MIN_MAX_EDGE, get_tools_for_mode
from ima.memory.context_builder import is_poisoned_tool_markup
from ima.models import ActionProposal, AssistantMode, AssistantReply, CaptureResult, ImaState
from ima.telemetry.clock import TurnClock
from ima.vision.capture import CaptureError, extract_ui_for_capture
from ima.vision.privacy_guard import PrivacyBlockedError

log = logging.getLogger("ima.main")

_DEFAULT_SAFETY_WAIT_TIMEOUT_S = 120.0
_STREAM_IDLE_TIMEOUT_S = 20.0
_STREAM_TOTAL_TIMEOUT_S = 60.0


def _accepts_explicit_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True only when ``kwarg`` is explicitly declared in ``fn``'s signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg in sig.parameters


def _extract_live_thought_line(text: str) -> str:
    """Return a clean single-line Work pill preview from streamed assistant text."""
    clean = " ".join(str(text or "").split())
    if not clean or is_poisoned_tool_markup(clean):
        return ""
    return clean if len(clean) <= 140 else clean[:139].rstrip() + "…"


class TurnLoopMixin(ToolDispatchMixin):
    """Voice and text prompt turn loop mixin."""

    def _maybe_prewarm_client(self) -> None:
        """Fire a non-blocking TLS/HTTP2 prewarm when allowed by privacy settings."""
        if getattr(self.settings, "local_only_privacy", False):
            return
        if getattr(self.privacy_guard, "manual_shield", False):
            return
        client = getattr(self, "gateway_client", None)
        prewarm = getattr(client, "prewarm", None) if client is not None else None
        if callable(prewarm):
            self._schedule_coro(self._run_prewarm_quietly(prewarm))

    @staticmethod
    async def _run_prewarm_quietly(prewarm_fn: Any) -> None:
        try:
            await prewarm_fn()
        except Exception as exc:
            log.debug("Client prewarm skipped: %s", exc)

    async def _cancel_task_quietly(self, task: asyncio.Task[Any] | None) -> None:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _transcribe_recorded_audio(
        self,
        wav_bytes: bytes,
        capture_task: asyncio.Task[tuple[CaptureResult | None, bool]] | None,
    ) -> tuple[str, CaptureResult | None, bool]:
        """Run partial-reuse -> local PCM16 -> local WAV -> cloud STT alongside capture."""
        provider = str(self.settings.stt_provider or "auto").strip().lower()
        can_local = (
            provider in ("auto", "local")
            and self.local_stt is not None
            and self.local_stt.available()
        )
        reused_partial = ""
        partial_matches_fn = getattr(self.recorder, "last_partial_matches_voiced", None)
        if callable(partial_matches_fn):
            try:
                if partial_matches_fn():
                    reused_partial = str(getattr(self.recorder, "last_partial_text", "") or "").strip()
            except Exception:
                reused_partial = ""

        async def _local_fast() -> tuple[bool, str]:
            pcm16 = getattr(self.recorder, "last_pcm16", None)
            sr = int(getattr(self.recorder, "sample_rate", 16000) or 16000)
            if pcm16 is not None and self.local_stt is not None and hasattr(self.local_stt, "transcribe_pcm16"):
                try:
                    txt = await asyncio.to_thread(self.local_stt.transcribe_pcm16, pcm16, sr)
                    if str(txt or "").strip():
                        return True, str(txt).strip()
                except Exception as exc:
                    log.debug("Local PCM16 STT fallback to WAV: %s", exc)
            return await self._try_local_stt(wav_bytes)

        capture: CaptureResult | None = None
        instant_enabled = bool(getattr(self.settings, "instant_commands_enabled", True))

        def _non_visual_instant(text: str) -> bool:
            return instant_enabled and is_non_visual_instant_text(
                text, matcher=getattr(self, "instant_matcher", None)
            )

        if reused_partial:
            if _non_visual_instant(reused_partial):
                await self._cancel_task_quietly(capture_task)
                return reused_partial, None, False
            if capture_task is not None:
                capture, blocked = await capture_task
                if blocked:
                    return "", None, True
            return reused_partial, capture, False

        stt_done = False
        transcript = ""
        if can_local:
            ok, txt = await _local_fast()
            if ok:
                stt_done, transcript = True, txt
                if _non_visual_instant(transcript):
                    await self._cancel_task_quietly(capture_task)
                    return transcript, None, False
            if capture_task is not None:
                capture, blocked = await capture_task
                if blocked:
                    return "", None, True
        else:
            transcript = await self._transcribe_voice(wav_bytes, skip_local=False)
            stt_done = True
            if _non_visual_instant(transcript):
                await self._cancel_task_quietly(capture_task)
                return transcript, None, False
            if capture_task is not None:
                capture, blocked = await capture_task
                if blocked:
                    return "", None, True

        if not stt_done:
            transcript = await self._transcribe_voice(wav_bytes, skip_local=can_local)
        return transcript, capture, False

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
        if hasattr(self, "_bind_turn_cancel"):
            self._bind_turn_cancel(turn_cancel)
        else:
            self._turn_cancel_event = turn_cancel
        self.orb.set_state(ImaState.LISTENING)
        need_ui = self.assistant_mode == AssistantMode.WORK
        save_cap = not need_ui

        capture: CaptureResult | None = None
        self._last_foreground_window = None
        capture_start_mono = time.monotonic()
        initial_cursor_pos = get_cursor_pos_safe()
        pre_checked = False
        if hasattr(self.capturer, "get_foreground_window"):
            try:
                win = await asyncio.to_thread(self.capturer.get_foreground_window)
                self._last_foreground_window = win
                blocked, reason = self.privacy_guard.check_window(win)
                if blocked:
                    self._disable_live_mic_quietly()
                    self._handle_privacy_block(PrivacyBlockedError(reason or "Privacy Shield blocked capture", win))
                    return None
                pre_checked = True
            except CaptureError as exc:
                log.warning("Pre-record foreground window check skipped: %s", exc)
        if not pre_checked:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=turn_clock, extract_ui=need_ui, check_change_gate=False, save=save_cap
            )
            if blocked:
                self._disable_live_mic_quietly()
                return None

        if self.gateway_client is None:
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect("not configured")
            return None

        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
        chime_active = self.settings.wake_chime_enabled and self.tts.enabled and isinstance(self.recorder, AudioRecorder)
        if isinstance(self.recorder, AudioRecorder):
            self.recorder.ignore_leading_ms = 140 if chime_active else 0
        if chime_active:
            play_wake_chime()

        capture_task: asyncio.Task[tuple[CaptureResult | None, bool]] | None = None
        if capture is None:
            capture_start_mono = time.monotonic()
            capture_task = asyncio.create_task(
                self._capture_screen_safe(
                    turn_clock=turn_clock, extract_ui=need_ui, check_change_gate=False, save=save_cap
                )
            )

        self.wake_word.pause()
        pre_roll_pcm16 = None
        if source == "wake_word" and hasattr(self.wake_word, "get_pre_roll_pcm16"):
            try:
                cand_roll = self.wake_word.get_pre_roll_pcm16(clear=True)
                if cand_roll is not None and len(cand_roll) > 0:
                    pre_roll_pcm16 = cand_roll
            except Exception as exc:
                log.debug("Wake pre-roll unavailable: %s", exc)
        if pre_roll_pcm16 is not None and isinstance(self.recorder, AudioRecorder):
            self.recorder.ignore_leading_ms = 0
        max_record_s = float(getattr(self.settings, "vad_max_record_seconds", 40.0) or 40.0)
        partial_stt_fn = partial_pcm_fn = None
        if getattr(self.settings, "vad_smart_endpoint_enabled", True) and self.local_stt is not None and hasattr(self.local_stt, "available"):
            try:
                if self.local_stt.available():
                    partial_stt_fn = getattr(self.local_stt, "transcribe_wav_bytes", None)
                    partial_pcm_fn = getattr(self.local_stt, "transcribe_pcm16", None)
            except Exception:
                partial_stt_fn = partial_pcm_fn = None
        try:
            def _run_record() -> bytes:
                kw: dict[str, Any] = {}
                if partial_stt_fn is not None and _accepts_kwarg(self.recorder.record_until_silence, "partial_stt_fn"):
                    kw["partial_stt_fn"] = partial_stt_fn
                if partial_pcm_fn is not None and _accepts_kwarg(self.recorder.record_until_silence, "partial_pcm_stt_fn"):
                    kw["partial_pcm_stt_fn"] = partial_pcm_fn
                if pre_roll_pcm16 is not None and _accepts_kwarg(self.recorder.record_until_silence, "pre_roll_pcm16"):
                    kw["pre_roll_pcm16"] = pre_roll_pcm16
                if kw:
                    try:
                        return self.recorder.record_until_silence(max_record_s, turn_cancel, **kw)
                    except TypeError:
                        pass
                return self.recorder.record_until_silence(max_record_s, turn_cancel)

            wav_bytes = await asyncio.to_thread(_run_record)
        except asyncio.CancelledError:
            turn_cancel.set()
            await self._cancel_task_quietly(capture_task)
            raise
        finally:
            if my_seq == self._turn_seq:
                self.wake_word.resume()
                self._reset_audio_level()

        if not wav_bytes:
            await self._cancel_task_quietly(capture_task)
            last_err = str(getattr(self.recorder, "last_error", "") or "").strip()
            if last_err:
                log.warning("Microphone unavailable: %s", last_err)
                self._disable_live_mic_quietly()
                if hasattr(self.tray, "show_warning_toast"):
                    self.tray.show_warning_toast("IMA · Microphone Warning", last_err)
                self.hud.hide_animated()
                self._set_idle_or_offline()
                return None
            if self._live_mic_active and not turn_cancel.is_set() and not self._stopped and my_seq == self._turn_seq:
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        # Phase 2B: End-of-speech capture freshness check (>1.5s elapsed, HWND changed, or cursor moved >80px)
        ref_cap = capture
        if ref_cap is None and capture_task is not None and capture_task.done() and not capture_task.cancelled():
            try:
                done_cap, _done_blk = capture_task.result()
                ref_cap = done_cap
            except Exception:
                ref_cap = None
        ref_mono = getattr(ref_cap, "captured_at_monotonic", None)
        elapsed_since_cap = max(
            0.0,
            time.monotonic() - (float(ref_mono) if isinstance(ref_mono, (int, float)) else capture_start_mono),
        )
        ref_hwnd = (
            getattr(getattr(ref_cap, "window", None), "hwnd", None)
            or getattr(self._last_foreground_window, "hwnd", None)
        )
        ref_cursor = getattr(ref_cap, "cursor_pos", None) or initial_cursor_pos
        curr_hwnd: int | None = None
        if hasattr(self.capturer, "get_foreground_window"):
            try:
                curr_win = await asyncio.to_thread(self.capturer.get_foreground_window)
                curr_hwnd = getattr(curr_win, "hwnd", None)
                blocked_now, reason_now = self.privacy_guard.check_window(curr_win)
                if blocked_now:
                    await self._cancel_task_quietly(capture_task)
                    self._disable_live_mic_quietly()
                    self._handle_privacy_block(PrivacyBlockedError(reason_now or "Privacy Shield blocked capture", curr_win))
                    return None
                self._last_foreground_window = curr_win
            except CaptureError as exc:
                log.debug("Post-speech foreground check skipped: %s", exc)
        curr_cursor = get_cursor_pos_safe()
        need_fresh_cap, refresh_reason = should_refresh_voice_capture(
            elapsed_s=elapsed_since_cap,
            initial_hwnd=ref_hwnd,
            current_hwnd=curr_hwnd,
            initial_cursor=ref_cursor,
            current_cursor=curr_cursor,
        )
        if need_fresh_cap:
            log.debug("Refreshing end-of-speech capture (%s)", refresh_reason)
            await self._cancel_task_quietly(capture_task)
            capture = None
            capture_task = asyncio.create_task(
                self._capture_screen_safe(
                    turn_clock=turn_clock, extract_ui=need_ui, check_change_gate=False, save=save_cap
                )
            )

        self.orb.set_state(ImaState.THINKING)
        self.hud.show_thinking("Transcribing…", anchor_center=self.orb.center_point())
        turn_clock.mark_stt_start()
        try:
            transcript, cap_from_task, blocked = await self._transcribe_recorded_audio(wav_bytes, capture_task)
            if cap_from_task is not None:
                capture = cap_from_task
            if blocked:
                turn_clock.mark_stt_done()
                self._disable_live_mic_quietly()
                return None
        except asyncio.CancelledError:
            await self._cancel_task_quietly(capture_task)
            raise
        except GatewayUnavailableError as exc:
            await self._cancel_task_quietly(capture_task)
            turn_clock.mark_stt_done()
            if self._live_mic_active and not turn_cancel.is_set() and not self._stopped and my_seq == self._turn_seq and self.gateway_client is not None:
                self._handle_turn_error(f"Voice transcription failed ({exc}) — still listening.")
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            if exc.kind in ("audio_error", "unavailable", "egress_blocked") or (
                exc.kind == "http_error" and exc.status_code is not None and exc.status_code not in (502, 503, 504)
            ):
                self._handle_turn_error(f"Voice transcription failed ({exc}). You can still type in the HUD or retry.")
            else:
                self._disable_live_mic_quietly()
                self._handle_gateway_disconnect(str(exc))
            return None
        except GatewayError as exc:
            await self._cancel_task_quietly(capture_task)
            turn_clock.mark_stt_done()
            if self._live_mic_active and not turn_cancel.is_set() and not self._stopped and my_seq == self._turn_seq and self.gateway_client is not None:
                self._handle_turn_error(f"STT error ({exc}) — still listening.")
                self._schedule_live_mic_continue(my_seq, delay_s=0.35)
                return None
            self._disable_live_mic_quietly()
            self._handle_gateway_disconnect(str(exc))
            return None
        turn_clock.mark_stt_done()

        if not transcript or not transcript.strip():
            if self._live_mic_active and not turn_cancel.is_set() and not self._stopped and my_seq == self._turn_seq:
                self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                self._schedule_live_mic_continue(my_seq, delay_s=0.15)
                return None
            self.hud.hide_animated()
            self._set_idle_or_offline()
            return None

        self.hud.show_thinking("Thinking…", detail=transcript, anchor_center=self.orb.center_point())
        reply = await self.submit_prompt(transcript, capture=capture, capture_screen=False, turn_clock=turn_clock)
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

    async def _stream_round_with_watchdog(
        self,
        messages: list[dict[str, Any]],
        stream_kwargs: dict[str, Any],
        *,
        clock: TurnClock,
        is_work_mode: bool,
        speech_chunker: IncrementalSpeechChunker,
        emit_speech_fn: Any,
        live_thoughts_enabled: bool,
        active_cap: CaptureResult | None = None,
        speculative_tasks: dict[str, tuple[ActionProposal | None, asyncio.Task[Any]]] | None = None,
        steering: SteeringMailbox | None = None,
        turn_cancel: threading.Event | None = None,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
        """Consume ``stream_chat`` under 20 s idle / 60 s total watchdog with Tier-0 mid-stream speculation."""
        idle_s = float(getattr(self, "_stream_idle_timeout_s", _STREAM_IDLE_TIMEOUT_S))
        total_s = float(getattr(self, "_stream_total_timeout_s", _STREAM_TOTAL_TIMEOUT_S))
        loop = asyncio.get_running_loop()
        total_deadline = loop.time() + max(0.05, total_s)

        round_text = ""
        round_tool_events: list[dict[str, Any]] = []
        started_stream_ui = False
        last_thought = ""

        async def _watch_interrupt() -> str:
            while True:
                if turn_cancel is not None and turn_cancel.is_set():
                    return "cancel"
                if steering is not None and steering.has_pending_steer():
                    return "steer"
                await asyncio.sleep(0.02)

        agen = self.gateway_client.stream_chat(messages, **stream_kwargs).__aiter__()
        watch_task: asyncio.Task[str] | None = (
            asyncio.create_task(_watch_interrupt()) if (steering is not None or turn_cancel is not None) else None
        )
        try:
            while True:
                if turn_cancel is not None and turn_cancel.is_set():
                    if self.gateway_client is not None:
                        self.gateway_client.abort()
                    await self._cancel_speculative_tasks(speculative_tasks)
                    return round_text, [], {"type": "error", "kind": "aborted", "message": "Turn cancelled"}
                if steering is not None and steering.has_pending_steer():
                    if self.gateway_client is not None:
                        self.gateway_client.abort()
                    await self._cancel_speculative_tasks(speculative_tasks)
                    return round_text, [], {"type": "preempted", "kind": "steer_preempt"}

                remaining = total_deadline - loop.time()
                if remaining <= 0.0:
                    raise asyncio.TimeoutError("total stream timeout")
                step_timeout = min(max(0.05, idle_s), remaining)
                if watch_task is None:
                    try:
                        event = await asyncio.wait_for(agen.__anext__(), timeout=step_timeout)
                    except StopAsyncIteration:
                        break
                else:
                    next_task: asyncio.Task[Any] = asyncio.create_task(agen.__anext__())
                    done, _pending = await asyncio.wait(
                        {next_task, watch_task},
                        timeout=step_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        next_task.cancel()
                        await asyncio.gather(next_task, return_exceptions=True)
                        raise asyncio.TimeoutError("idle stream timeout")
                    if watch_task in done and next_task not in done:
                        next_task.cancel()
                        await asyncio.gather(next_task, return_exceptions=True)
                        reason = watch_task.result()
                        if self.gateway_client is not None:
                            self.gateway_client.abort()
                        await self._cancel_speculative_tasks(speculative_tasks)
                        if reason == "steer" and (turn_cancel is None or not turn_cancel.is_set()):
                            return round_text, [], {"type": "preempted", "kind": "steer_preempt"}
                        return round_text, [], {"type": "error", "kind": "aborted", "message": "Turn cancelled"}
                    try:
                        event = next_task.result()
                    except StopAsyncIteration:
                        break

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
                    if is_work_mode:
                        if live_thoughts_enabled and hasattr(self.hud, "set_work_thought"):
                            preview = _extract_live_thought_line(round_text)
                            if preview and preview != last_thought:
                                last_thought = preview
                                self.hud.set_work_thought(preview, anchor_center=self.orb.center_point())
                    else:
                        if not started_stream_ui:
                            started_stream_ui = True
                            self.orb.set_state(ImaState.ANSWERING)
                            self.hud.show_reply(AssistantReply(text="", spoken_text=""), anchor_center=self.orb.center_point())
                        self.hud.stream_token(delta)
                        if self.tts.enabled:
                            emit_speech_fn(speech_chunker.feed(delta))
                elif ev_type == "tool_call_ready":
                    self._maybe_launch_speculative_tier0(
                        event.get("tool_call"),
                        active_cap=active_cap,
                        speculative_tasks=speculative_tasks,
                    )
                elif ev_type == "tool_call":
                    round_tool_events.append(event)
                elif ev_type == "error":
                    await self._cancel_speculative_tasks(speculative_tasks)
                    if (
                        str(event.get("kind") or "") == "aborted"
                        and steering is not None
                        and steering.has_pending_steer()
                        and (turn_cancel is None or not turn_cancel.is_set())
                    ):
                        return round_text, [], {"type": "preempted", "kind": "steer_preempt"}
                    return round_text, round_tool_events, event
                elif ev_type == "done":
                    clock.add_usage(event.get("usage"), model=_client_model_name(self.gateway_client))
                    break
        except asyncio.TimeoutError:
            if self.gateway_client is not None:
                self.gateway_client.abort()
            await self._cancel_speculative_tasks(speculative_tasks)
            return round_text, round_tool_events, {
                "type": "error",
                "kind": "stream_timeout",
                "message": "Model response timed out — please retry.",
            }
        except asyncio.CancelledError:
            await self._cancel_speculative_tasks(speculative_tasks)
            raise
        finally:
            if watch_task is not None:
                if not watch_task.done():
                    watch_task.cancel()
                await asyncio.gather(watch_task, return_exceptions=True)
            aclose = getattr(agen, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass
        return round_text, round_tool_events, None

    async def _consume_live_steering(
        self,
        *,
        messages: list[dict[str, Any]],
        state: TurnLoopState,
        clock: TurnClock,
        round_idx: int,
    ) -> str:
        """Drain pending live user steering, refresh screen, update ledger, and inject into live messages.

        Returns ``'none'``, ``'stop'``, or ``'steered'``.
        """
        steer_text = state.steering.drain_steers()
        if not steer_text:
            return "none"

        if self.settings.instant_commands_enabled:
            ctrl_cmd = self.instant_matcher.match_control(steer_text)
            if ctrl_cmd is not None and ctrl_cmd.kind in ("stop", "cancel", "mute", "live_mic_off"):
                state.ledger.paused_reason = f"Stopped by user ({ctrl_cmd.matched_phrase or ctrl_cmd.kind})"
                state.ledger.updated_at = time.monotonic()
                self._last_task_ledger = state.ledger
                self._last_task_ledger_at = time.monotonic()
                if ctrl_cmd.kind == "mute":
                    self.set_muted(True)
                    state.turn_cancel.set()
                    state.stop_loop_early = True
                    self._set_idle_or_offline()
                else:
                    state.turn_cancel.set()
                    state.stop_loop_early = True
                    self._execute_local_control(ctrl_cmd, turn_clock=clock)
                return "stop"

        self.orb.set_state(ImaState.THINKING)
        if hasattr(self.hud, "show_work_step") and (state.is_work_mode or state.use_agent_loop):
            self.hud.show_work_step("Adjusting plan…", anchor_center=self.orb.center_point())
        else:
            self.hud.show_thinking("Adjusting plan…", detail=steer_text, anchor_center=self.orb.center_point())
        set_steer_hud = getattr(self.hud, "set_steer_listening", None)
        if callable(set_steer_hud):
            set_steer_hud(True, "", False)

        fresh_cap, blocked = await self._capture_screen_safe(
            turn_clock=clock,
            extract_ui=True,
            check_change_gate=False,
            max_edge=(
                max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE)
                if (state.is_work_mode or state.use_agent_loop)
                else None
            ),
            save=False,
        )
        if blocked:
            state.ledger.paused_reason = "Blocked by Privacy Shield during steering"
            state.ledger.updated_at = time.monotonic()
            self._last_task_ledger = state.ledger
            self._last_task_ledger_at = time.monotonic()
            state.turn_cancel.set()
            state.stop_loop_early = True
            return "stop"

        if fresh_cap is not None:
            if fresh_cap.ui_elements is None:
                fresh_cap.ui_elements = await asyncio.to_thread(extract_ui_for_capture, fresh_cap)
            await asyncio.to_thread(supplement_ocr_if_sparse, fresh_cap)
            state.capture = fresh_cap
            state.effective_capture = fresh_cap
            self._last_capture = fresh_cap
            self._last_inspect_crop = None
            self._sync_refined_cache_window(fresh_cap)
            state.last_ui_table = getattr(fresh_cap, "ui_elements", None)
            win = getattr(fresh_cap, "window", None)
            state.last_ui_hwnd = int(win.hwnd) if win is not None else None
            win_title = _capture_window_title(fresh_cap)
            if win_title:
                state.ledger.active_window = win_title

        state.ledger.apply_live_steer(steer_text)
        state.osc_tracker.reset()
        state.no_change_streak = 0
        state.last_gui_sig = None
        state.zero_progress_warned = False
        state.recent_gui_clicks.clear()
        state.not_found_counts.clear()
        state.distress.record_progress(new_subgoal=True)
        state.steer_count += 1

        steer_block = format_live_steering_message(steer_text)
        if messages and messages[-1].get("role") == "user":
            messages.append({"role": "assistant", "content": "(paused for live user steering)"})
        if fresh_cap is not None:
            messages.append(
                _format_capture_user_message(
                    fresh_cap,
                    steer_block,
                    prompt_hint=steer_text,
                    som_overlay_enabled=bool(getattr(self.settings, "som_overlay_enabled", True)),
                )
            )
        else:
            messages.append({"role": "user", "content": [{"type": "text", "text": steer_block}]})
        _prune_loop_images_and_ui(messages)
        _append_task_state_block(messages, state.ledger.render_prompt_block())

        steer_win = (
            fresh_cap.window
            if fresh_cap is not None
            else (state.capture.window if state.capture is not None else None)
        )
        self.store.add_message(
            self.session_id,
            "user",
            steer_text,
            has_image=fresh_cap is not None,
            screenshot_path=fresh_cap.saved_path if fresh_cap is not None else None,
            app_name=steer_win.process_name if steer_win is not None else None,
            window_title=steer_win.title if steer_win is not None else None,
        )

        max_round_cap = max(int(self.settings.agent_max_steps) + 12, 48)
        if round_idx >= state.max_rounds - 3:
            state.max_rounds = min(max_round_cap, state.max_rounds + 4)
        return "steered"

    async def submit_prompt(
        self,
        prompt: str,
        *,
        capture: CaptureResult | None = None,
        capture_screen: bool = False,
        turn_clock: TurnClock | None = None,
    ) -> AssistantReply | None:
        """Send a transcribed or typed prompt through 3-layer memory, VLM loop, HUD, and TTS."""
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
                return await self._execute_instant_match(text_prompt, instant_match, capture=capture, turn_clock=clock)

        if self._maybe_auto_refresh_session():
            clock.session_id = self.session_id

        is_work_mode = self.assistant_mode == AssistantMode.WORK
        turn_cancel = threading.Event()
        if hasattr(self, "_bind_turn_cancel"):
            self._bind_turn_cancel(turn_cancel)
        else:
            self._turn_cancel_event = turn_cancel
        if hasattr(self.executor, "clear_kill"):
            self.executor.clear_kill()

        if capture is None and capture_screen:
            capture, blocked = await self._capture_screen_safe(
                turn_clock=clock, extract_ui=is_work_mode, check_change_gate=False
            )
            if blocked:
                return None

        if self.settings.instant_commands_enabled and capture is not None:
            if capture.ui_elements is None and _should_extract_ui(text_prompt):
                capture.ui_elements = await asyncio.to_thread(extract_ui_for_capture, capture)
            if getattr(capture, "ui_elements", None) is not None:
                uia_prop = match_uia_button(text_prompt, capture.ui_elements, window_info=capture.window)
                if uia_prop is not None:
                    return await self._execute_instant_proposal(
                        text_prompt, uia_prop, capture=capture, turn_clock=clock
                    )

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
                gate_input = capture.native_image if getattr(capture, "native_image", None) is not None else capture.image_bytes
                gate_res = self.change_gate.check(gate_input)
                pix_changed, _hb_due, mad = extract_pixel_changed(self.change_gate, gate_res)
                clock.screen_changed = pix_changed if pix_changed is not None else bool(gate_res[0])
                clock.extra["screen_mad"] = mad if mad is not None else gate_res[1]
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

        need_guide_ocr = bool(getattr(self.settings, "guide_overlay_enabled", True)) and (
            _should_extract_ui(text_prompt)
            or (effective_capture is not None and effective_capture.ui_elements is not None)
        )
        if effective_capture is not None and effective_capture.ui_elements is None and (is_work_mode or _should_extract_ui(text_prompt)):
            effective_capture.ui_elements = await asyncio.to_thread(extract_ui_for_capture, effective_capture)
        if effective_capture is not None and (is_work_mode or need_guide_ocr):
            await asyncio.to_thread(supplement_ocr_if_sparse, effective_capture)

        if _accepts_kwarg(self.context_builder.build_messages, "assistant_mode"):
            messages = self.context_builder.build_messages(
                self.session_id, text_prompt, effective_capture, include_screen_history=use_screen, assistant_mode=self.assistant_mode.value
            )
        else:
            messages = self.context_builder.build_messages(
                self.session_id, text_prompt, effective_capture, include_screen_history=use_screen
            )

        persist_win = effective_capture.window if effective_capture is not None else (capture.window if capture is not None and use_screen else None)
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

        speech_chunker = IncrementalSpeechChunker()
        speech_stream: SpeechStream | None = None
        streamed_any_speech = False
        completed_with_reply = empty_reply = hit_step_cap = dsml_aborted = False
        dsml_leak_count = 0

        raw_timeout = getattr(self, "_safety_wait_timeout_s", getattr(self.settings, "safety_wait_timeout_s", _DEFAULT_SAFETY_WAIT_TIMEOUT_S))
        try:
            safety_timeout_s: float | None = float(raw_timeout) if raw_timeout is not None else _DEFAULT_SAFETY_WAIT_TIMEOUT_S
        except (TypeError, ValueError):
            safety_timeout_s = _DEFAULT_SAFETY_WAIT_TIMEOUT_S

        initial_win_title = _capture_window_title(capture) or _capture_window_title(effective_capture)
        prev_ledger = getattr(self, "_last_task_ledger", None)
        prev_ledger_at = getattr(self, "_last_task_ledger_at", None)
        if isinstance(prev_ledger, TaskStateLedger):
            elapsed_since_ledger = (
                max(0.0, time.monotonic() - float(prev_ledger_at))
                if isinstance(prev_ledger_at, (int, float))
                else max(0.0, time.monotonic() - float(prev_ledger.updated_at))
            )
        else:
            elapsed_since_ledger = float("inf")
        rehydrate_interrupted = isinstance(prev_ledger, TaskStateLedger) and should_rehydrate_interrupted_ledger(
            prev_ledger, elapsed_since_ledger, text_prompt
        )
        rehydrate_continuation = (
            isinstance(prev_ledger, TaskStateLedger)
            and bool(prev_ledger.paused_reason)
            and prev_ledger.is_fresh(DEFAULT_LEDGER_TTL_S)
            and is_continuation_prompt(text_prompt)
        )
        if isinstance(prev_ledger, TaskStateLedger) and (rehydrate_interrupted or rehydrate_continuation):
            ledger = TaskStateLedger(
                goal=prev_ledger.goal or text_prompt,
                entries=list(prev_ledger.entries),
                plan=list(prev_ledger.plan),
                facts=list(prev_ledger.facts),
                avoid=list(prev_ledger.avoid),
                active_window=initial_win_title or prev_ledger.active_window,
                paused_reason=None,
                last_step=prev_ledger.last_step,
                max_entries=prev_ledger.max_entries,
                dropped_entries=prev_ledger.dropped_entries,
            )
            if not is_continuation_prompt(text_prompt):
                ledger.apply_live_steer(text_prompt)
            _append_task_state_block(messages, ledger.render_prompt_block())
        else:
            ledger = TaskStateLedger(goal=text_prompt, active_window=initial_win_title)

        initial_ui_win = getattr(effective_capture, "window", None) if effective_capture is not None else None
        escalation_model = str(getattr(self.settings, "escalation_model", "") or "").strip()
        steering = SteeringMailbox()
        state = TurnLoopState(
            is_work_mode=is_work_mode,
            use_agent_loop=is_work_mode,
            max_rounds=max(1, int(self.settings.agent_max_steps)) if is_work_mode else MAX_TOOL_ROUNDS,
            capture=capture,
            effective_capture=effective_capture,
            last_ui_table=getattr(effective_capture, "ui_elements", None) if effective_capture is not None else None,
            last_ui_hwnd=int(initial_ui_win.hwnd) if initial_ui_win is not None else None,
            ledger=ledger,
            osc_tracker=OscillationTracker(window_size=6),
            distress=DistressLadder(max_escalations_per_subgoal=2),
            turn_cancel=turn_cancel,
            safety_timeout_s=safety_timeout_s,
            steering=steering,
            has_escalation_model=bool(escalation_model),
        )

        try:
            cdp_ready = bool(await asyncio.to_thread(is_cdp_available))
        except Exception:
            cdp_ready = False
        base_tools = get_tools_for_mode(
            self.assistant_mode,
            include_guide=bool(self.settings.guide_overlay_enabled),
            include_browser_cdp=cdp_ready,
        )
        valid_tool_names = [str(t.get("function", {}).get("name") or "") for t in base_tools]
        live_thoughts_enabled = bool(getattr(self.settings, "work_live_thoughts", True))

        def _mark_first_audio() -> None:
            if clock.tts_first_audio_t is None:
                clock.mark_tts_first_audio()

        def _emit_speech(chunks: list[str]) -> None:
            nonlocal speech_stream, streamed_any_speech
            if not chunks or not self.tts.enabled or is_work_mode or state.clipboard_read_in_turn:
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
                self._tts_task = self._schedule_coro(self._run_speech_stream_tracked(speech_stream, tts_gen))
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
        prev_steering_mailbox = getattr(self, "_active_steering_mailbox", None)
        prev_turn_state = getattr(self, "_active_turn_state", None)
        self._active_turn_clock = clock
        self._active_steering_mailbox = steering
        self._active_turn_state = state
        steer_listener_started = False
        if is_work_mode and hasattr(self, "_start_steer_listener_if_enabled"):
            steer_listener_started = bool(self._start_steer_listener_if_enabled())
        interrupted_by_cancel = False
        try:
            round_idx = 0
            while round_idx < state.max_rounds:
                if turn_cancel.is_set():
                    return None
                if not await state.steering.wait_if_voice_held(turn_cancel):
                    return None
                if state.steering.has_pending_steer():
                    steer_outcome = await self._consume_live_steering(
                        messages=messages,
                        state=state,
                        clock=clock,
                        round_idx=round_idx,
                    )
                    if steer_outcome == "stop":
                        return None
                is_final_round = round_idx == state.max_rounds - 1
                supports_tc = _accepts_explicit_kwarg(self.gateway_client.stream_chat, "tool_choice") and bool(
                    getattr(self.gateway_client, "_supports_tool_choice", True)
                )
                round_tools = None if (is_final_round and base_tools and not supports_tc) else base_tools

                if round_idx > 0 and len(messages) > 4:
                    raw_ctx = getattr(self.gateway_client, "context_limit", 128000)
                    ctx_limit = int(raw_ctx) if isinstance(raw_ctx, (int, float)) and not isinstance(raw_ctx, bool) and raw_ctx > 0 else 128000
                    est_tokens = estimate_loop_tokens(messages, round_tools)
                    if est_tokens > min(int(ctx_limit * 0.60), 32_000):
                        compacted = compact_loop_messages(messages, state.ledger.render_prompt_block(), objective=text_prompt)
                        if estimate_loop_tokens(compacted, round_tools) < est_tokens:
                            messages = compacted
                            state.last_ui_table = None

                if round_idx == 0:
                    clock.mark_request_sent()

                stream_kwargs: dict[str, Any] = {"tools": round_tools}
                if is_final_round and supports_tc and base_tools:
                    stream_kwargs["tool_choice"] = "none"
                if is_work_mode:
                    if _accepts_kwarg(self.gateway_client.stream_chat, "temperature"):
                        stream_kwargs["temperature"] = 0.0
                    if _accepts_kwarg(self.gateway_client.stream_chat, "max_tokens"):
                        stream_kwargs["max_tokens"] = 2048
                if (is_work_mode or state.use_agent_loop) and _accepts_kwarg(self.gateway_client.stream_chat, "thinking_level"):
                    stream_kwargs["thinking_level"] = state.distress.next_thinking_level
                if escalation_model and state.distress.consume_escalation_model() and _accepts_kwarg(self.gateway_client.stream_chat, "model"):
                    stream_kwargs["model"] = escalation_model
                if not is_work_mode and not state.use_agent_loop and getattr(self.gateway_client, "api_mode", None) == "colab" and _accepts_kwarg(self.gateway_client.stream_chat, "frequency_penalty"):
                    stream_kwargs["frequency_penalty"] = 0.3

                round_speculative: dict[str, tuple[ActionProposal | None, asyncio.Task[Any]]] | None = (
                    None if is_final_round else {}
                )
                round_cap = state.effective_capture or state.capture or self._last_capture
                round_text, round_tool_events, err_event = await self._stream_round_with_watchdog(
                    messages,
                    stream_kwargs,
                    clock=clock,
                    is_work_mode=is_work_mode,
                    speech_chunker=speech_chunker,
                    emit_speech_fn=_emit_speech,
                    live_thoughts_enabled=live_thoughts_enabled,
                    active_cap=round_cap,
                    speculative_tasks=round_speculative,
                    steering=state.steering,
                    turn_cancel=turn_cancel,
                )
                if err_event is not None:
                    await self._cancel_speculative_tasks(round_speculative)
                    _abort_speech_stream()
                    kind = str(err_event.get("kind") or "")
                    if kind == "steer_preempt" or (
                        kind == "aborted" and state.steering.has_pending_steer() and not turn_cancel.is_set()
                    ):
                        steer_outcome = await self._consume_live_steering(
                            messages=messages,
                            state=state,
                            clock=clock,
                            round_idx=round_idx,
                        )
                        if steer_outcome == "stop":
                            return None
                        continue
                    if kind == "aborted":
                        turn_cancel.set()
                        return None
                    if kind in ("client", "server", "bad_tool_call", "stream_timeout") or self._live_mic_active:
                        msg = str(err_event.get("message") or kind or "request error")
                        if self._live_mic_active and kind not in ("client", "server", "bad_tool_call", "stream_timeout"):
                            msg = f"{msg} — still listening."
                        self._handle_turn_error(msg)
                        return None
                    self._handle_gateway_disconnect(str(err_event.get("message") or kind or "gateway error"))
                    return None

                if is_final_round and supports_tc and round_tool_events:
                    log.warning("Ignoring %d stray tool call(s) emitted on final tool_choice='none' round", len(round_tool_events))
                    round_tool_events = []

                if not round_tool_events and is_poisoned_tool_markup(round_text):
                    salvaged = (
                        [
                            ev
                            for ev in salvage_leaked_tool_calls(round_text)
                            if is_executable_salvaged_tool_call(ev, valid_tool_names)
                        ]
                        if not is_final_round
                        else []
                    )
                    if salvaged:
                        log.info(
                            "Salvaged %d leaked tool call(s) on round %d; executing directly",
                            len(salvaged),
                            round_idx,
                        )
                        round_text = strip_leaked_tool_markup(round_text)
                        round_tool_events = salvaged
                    elif not is_work_mode and not state.use_agent_loop:
                        _abort_speech_stream()
                        cleaned = strip_leaked_tool_markup(round_text)
                        if cleaned:
                            round_text = cleaned
                        else:
                            dsml_leak_count += 1
                            if dsml_leak_count == 1 and round_idx < state.max_rounds - 1:
                                if messages and messages[-1].get("role") == "user":
                                    messages.append({"role": "assistant", "content": "(malformed tool markup omitted)"})
                                messages.append({"role": "user", "content": "Format error: reply in plain English with no tool markup."})
                                round_idx += 1
                                continue
                            state.full_text, empty_reply, dsml_aborted = "", True, True
                            break
                    else:
                        dsml_leak_count += 1
                        if dsml_leak_count == 1 and round_idx < state.max_rounds - 1:
                            log.warning("Detected leaked tool markup on round %d; issuing 1-shot repair retry", round_idx)
                            state.distress.record_distress("leaked tool markup", has_escalation_model=state.has_escalation_model)
                            if messages and messages[-1].get("role") == "user":
                                messages.append({"role": "assistant", "content": "(malformed tool markup omitted)"})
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
                        log.warning("Detected repeated/final leaked tool markup on round %d; aborting turn cleanly", round_idx)
                        state.full_text, empty_reply, dsml_aborted = "", True, True
                        break

                if not round_tool_events:
                    await self._cancel_speculative_tasks(round_speculative)
                    if state.steering.has_pending_steer() and not turn_cancel.is_set():
                        steer_outcome = await self._consume_live_steering(
                            messages=messages,
                            state=state,
                            clock=clock,
                            round_idx=round_idx,
                        )
                        if steer_outcome == "stop":
                            return None
                        continue
                    state.full_text = round_text
                    if not state.full_text.strip() and (is_work_mode or bool(state.ledger.entries)):
                        empty_reply = True
                        if is_final_round and bool(state.ledger.entries):
                            hit_step_cap = True
                    else:
                        completed_with_reply = True
                    break

                pairs, results, zooms, followups, repeated_deferred = await self._dispatch_tool_round(
                    round_tool_events=round_tool_events,
                    messages=messages,
                    text_prompt=text_prompt,
                    clock=clock,
                    state=state,
                    valid_tool_names=valid_tool_names,
                    speculative_tasks=round_speculative,
                )
                if state.stop_loop_early or turn_cancel.is_set():
                    if turn_cancel.is_set():
                        return None
                    break
                if state.steering.has_pending_steer():
                    if results:
                        if not is_work_mode and self.tts.enabled:
                            _emit_speech(speech_chunker.finish())
                        speech_chunker = IncrementalSpeechChunker()
                        zoom_start = _append_round_tool_messages(
                            messages,
                            round_text=round_text,
                            auto_read_pairs=pairs,
                            auto_read_results=results,
                            zoom_images=zooms,
                            followup_user_msgs=followups,
                        )
                        _prune_loop_images_and_ui(messages, keep_zoom_from_idx=zoom_start)
                    steer_outcome = await self._consume_live_steering(
                        messages=messages,
                        state=state,
                        clock=clock,
                        round_idx=round_idx,
                    )
                    if steer_outcome == "stop":
                        return None
                    if results:
                        round_idx += 1
                    continue
                if repeated_deferred:
                    break
                if results:
                    if not is_work_mode and self.tts.enabled:
                        _emit_speech(speech_chunker.finish())
                    speech_chunker = IncrementalSpeechChunker()
                    zoom_start = _append_round_tool_messages(
                        messages,
                        round_text=round_text,
                        auto_read_pairs=pairs,
                        auto_read_results=results,
                        zoom_images=zooms,
                        followup_user_msgs=followups,
                    )
                    _prune_loop_images_and_ui(messages, keep_zoom_from_idx=zoom_start)
                    if state.ledger.entries:
                        _append_task_state_block(messages, state.ledger.render_prompt_block())
                    round_idx += 1
                    continue

                state.full_text = round_text
                if not state.full_text.strip() and (is_work_mode or bool(state.ledger.entries)):
                    empty_reply = True
                else:
                    completed_with_reply = True
                break

            if not completed_with_reply and not state.stop_loop_early and not turn_cancel.is_set() and round_idx >= state.max_rounds:
                hit_step_cap = True
        except asyncio.CancelledError:
            interrupted_by_cancel = True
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
            self._handle_turn_error(f"{exc} — still listening." if self._live_mic_active else str(exc))
            return None
        finally:
            if steer_listener_started and hasattr(self, "_stop_steer_listener"):
                self._stop_steer_listener()
            self._active_turn_clock = prev_active_clock
            self._active_steering_mailbox = prev_steering_mailbox
            self._active_turn_state = prev_turn_state
            if not completed_with_reply:
                if not state.ledger.paused_reason:
                    if turn_cancel.is_set():
                        state.ledger.paused_reason = "Interrupted by user"
                    elif interrupted_by_cancel:
                        state.ledger.paused_reason = "Cancelled"
                if state.ledger.paused_reason:
                    state.ledger.updated_at = time.monotonic()
                    self._last_task_ledger = state.ledger
                    self._last_task_ledger_at = time.monotonic()
            if state.takeover_armed:
                self._set_takeover_armed(False)
            if state.holding_acting_lock:
                self._acting_lock.release()
            self._cancel_safety_waiter()

        pause_msg = ""
        if dsml_aborted:
            pause_msg = "Paused — model emitted malformed tool markup"
            state.ledger.paused_reason = pause_msg
            state.full_text = ""
        elif hit_step_cap:
            shown_steps = state.ledger.last_step or state.max_rounds
            state.ledger.paused_reason = f"Reached step limit ({state.max_rounds}/{state.max_rounds})"
            pause_msg = f"Paused at step {shown_steps}/{state.max_rounds} — say 'continue'"
            if not state.full_text.strip():
                state.full_text = pause_msg
        elif empty_reply:
            state.ledger.paused_reason = "Model returned no further action"
            pause_msg = "Paused — no further action — say 'continue'"
            if not state.full_text.strip():
                state.full_text = pause_msg

        return self._finalize_and_emit_reply(
            state=state,
            user_msg_id=user_msg_id,
            clock=clock,
            pause_msg=pause_msg,
            dsml_aborted=dsml_aborted,
            completed_with_reply=completed_with_reply,
            speech_chunker=speech_chunker,
            speech_stream=speech_stream,
            streamed_any_speech=streamed_any_speech,
            emit_speech_fn=_emit_speech,
            mark_first_audio_fn=_mark_first_audio,
        )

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
