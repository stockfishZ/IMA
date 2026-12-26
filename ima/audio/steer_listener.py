"""Work-Mode live steering listener ("Steer Ear") attached to a shared MicHub.

Subscribes to :class:`~ima.audio.mic_hub.MicHub`, uses :class:`RoomEar`
adaptive VAD with click rejection (``min_speech_ms >= 200ms``), immediately
fires ``on_voice_hold`` on confirmed speech onset so Work Mode pauses its next
GUI action mid-sentence, emits periodic partial transcripts when local STT
supports ``transcribe_pcm16``, and delivers cleaned steering text on silence
endpointing.
"""

from __future__ import annotations

from collections import deque
import logging
import sys
import threading
import time
from typing import Any, Callable

import numpy as np

from ima.audio.mic_hub import MicHub
from ima.audio.recorder import normalize_pcm16, pcm16_to_wav
from ima.audio.speech_endpoint import RoomEar, incomplete_pause_seconds
from ima.audio.stt import clean_whisper_text

log = logging.getLogger(__name__)


class _LoopbackRmsMonitor:
    """Best-effort desktop playback peak/RMS probe (gracefully no-ops when unavailable)."""

    def __init__(self, poll_interval_s: float = 0.05) -> None:
        self._poll_interval_s = max(0.02, float(poll_interval_s))
        self._rms: float = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._available: bool = False

    @property
    def rms(self) -> float:
        return self._rms

    @property
    def available(self) -> bool:
        return self._available

    def start(self) -> bool:
        if sys.platform != "win32" or self._thread is not None:
            return False
        # Probe optional Windows CoreAudio peak meter (pycaw) lazily; no-op if absent.
        try:
            from comtypes import CLSCTX_ALL  # type: ignore[import-not-found]
            from pycaw.pycaw import (  # type: ignore[import-not-found]
                AudioUtilities,
                IAudioMeterInformation,
            )
        except Exception:
            self._available = False
            return False

        self._stop.clear()
        self._available = True
        self._thread = threading.Thread(
            target=self._run_pycaw,
            args=(AudioUtilities, IAudioMeterInformation, CLSCTX_ALL),
            name="ima-loopback-guard",
            daemon=True,
        )
        self._thread.start()
        return True

    def _run_pycaw(self, audio_utils: Any, meter_cls: Any, clsctx_all: Any) -> None:
        meter: Any | None = None
        try:
            import comtypes  # type: ignore[import-not-found]

            comtypes.CoInitialize()
        except Exception:
            pass
        try:
            speakers = audio_utils.GetSpeakers()
            if speakers is None:
                self._available = False
                return
            iface = speakers.Activate(meter_cls._iid_, clsctx_all, None)
            meter = iface.QueryInterface(meter_cls)
            while not self._stop.is_set():
                try:
                    # GetPeakValue() returns peak [0, 1] (~3-4x higher than speech RMS);
                    # scale to approximate RMS so normal desktop video doesn't deafen steering.
                    peak = float(meter.GetPeakValue()) * 0.25
                    # Smooth fast attack / gentle release so threshold tracks playback energy.
                    if peak >= self._rms:
                        self._rms = max(0.0, min(1.0, peak))
                    else:
                        self._rms = max(0.0, self._rms * 0.7 + peak * 0.3)
                except Exception:
                    self._rms = 0.0
                    break
                self._stop.wait(self._poll_interval_s)
        except Exception as exc:
            log.debug("WASAPI loopback guard unavailable (no-op): %s", exc)
            self._available = False
        finally:
            self._rms = 0.0
            try:
                import comtypes  # type: ignore[import-not-found]

                comtypes.CoUninitialize()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._rms = 0.0


def _alnum_count(text: str) -> int:
    return sum(1 for ch in text if ch.isalnum())


class SteerListener:
    """Lightweight Work-Mode voice steering listener subscribed to a shared :class:`MicHub`."""

    def __init__(
        self,
        mic_hub: MicHub,
        stt_engine: Any,
        *,
        on_voice_hold: Callable[[], None] | None = None,
        on_voice_release: Callable[[], None] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_steer_text: Callable[[str], None] | None = None,
        min_speech_ms: int = 200,
        silence_ms: int = 850,
        loopback_guard: bool = True,
        language: str = "en",
        min_start_thresh: float = 0.008,
        partial_interval_ms: int = 400,
        pre_roll_ms: int = 240,
        max_utterance_s: float = 15.0,
        loopback_gain: float = 0.65,
        loopback_rms_provider: Callable[[], float] | None = None,
        async_transcribe: bool | None = None,
        subscriber_name: str = "steer_listener",
    ) -> None:
        self._mic_hub = mic_hub
        self._stt_engine = stt_engine
        self._on_voice_hold = on_voice_hold
        self._on_voice_release = on_voice_release
        self._on_partial = on_partial
        self._on_steer_text = on_steer_text
        self.min_speech_ms = max(0, int(min_speech_ms))
        self.silence_ms = max(60, int(silence_ms))
        self.loopback_guard = bool(loopback_guard)
        self.language = str(language or "en")

        self._sample_rate = max(1, int(getattr(mic_hub, "sample_rate", 16000)))
        self._base_min_start_thresh = max(0.001, float(min_start_thresh))
        self._partial_interval_ms = max(100, int(partial_interval_ms))
        self._pre_roll_ms = max(0, int(pre_roll_ms))
        self._max_utterance_ms = max(1000.0, float(max_utterance_s) * 1000.0)
        self._loopback_gain = max(0.0, float(loopback_gain))
        self._loopback_rms_provider = loopback_rms_provider
        self._manual_loopback_rms: float = 0.0
        self._loopback_monitor: _LoopbackRmsMonitor | None = None
        self._async_transcribe = async_transcribe
        self._subscriber_name = str(subscriber_name or "steer_listener")

        self._lock = threading.RLock()
        self._ear = RoomEar(min_start_thresh=self._base_min_start_thresh)
        self._active: bool = False
        self._muted: bool = False
        self._holding: bool = False
        self._gen: int = 0

        self._pre_roll: deque[bytes] = deque()
        self._pre_roll_bytes: int = 0
        self._max_pre_roll_bytes: int = int(round(self._sample_rate * (self._pre_roll_ms / 1000.0))) * 2

        self._candidate_frames: list[bytes] = []
        self._candidate_voiced_ms: float = 0.0
        self._candidate_quiet_ms: float = 0.0
        self._speech_floor: float = 0.0

        self._utterance_frames: list[bytes] = []
        self._utterance_ms: float = 0.0
        self._trailing_silence_ms: float = 0.0
        self._last_partial_ms: float = 0.0
        self._last_partial_emitted: str = ""
        self._partial_in_flight: bool = False
        self._finalizing: bool = False

    # ------------------------------------------------------------------ properties

    @property
    def is_holding(self) -> bool:
        return self._holding

    @property
    def is_muted(self) -> bool:
        return self._muted

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def loopback_rms(self) -> float:
        return self._current_loopback_rms()

    @property
    def current_onset_threshold(self) -> float:
        with self._lock:
            self._apply_loopback_threshold_locked()
            return self._ear.threshold(voiced=False)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> bool:
        """Subscribe to the shared MicHub and begin passive Work-Mode steering."""
        with self._lock:
            if self._active:
                return True
            self._ear.reset()
            self._reset_capture_state_locked()
            self._holding = False
            self._finalizing = False
            self._gen += 1
            self._active = True

        self._mic_hub.subscribe(self._subscriber_name, self._on_audio_frame)

        if (
            self.loopback_guard
            and self._loopback_rms_provider is None
            and self._mic_hub.is_running
        ):
            mon = _LoopbackRmsMonitor()
            if mon.start():
                self._loopback_monitor = mon
        return True

    def stop(self) -> None:
        """Unsubscribe from MicHub, stop loopback guard, and clear any active hold."""
        release_needed = False
        mon: _LoopbackRmsMonitor | None = None
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._gen += 1
            if self._holding:
                self._holding = False
                release_needed = True
            self._finalizing = False
            self._reset_capture_state_locked()
            mon, self._loopback_monitor = self._loopback_monitor, None

        self._mic_hub.unsubscribe(self._subscriber_name)
        if mon is not None:
            mon.stop()
        if release_needed:
            self._safe_call(self._on_voice_release)

    def set_muted(self, muted: bool) -> None:
        """Mute or unmute steering capture (e.g. while IMA TTS is speaking)."""
        want_muted = bool(muted)
        release_needed = False
        with self._lock:
            self._muted = want_muted
            if want_muted:
                self._gen += 1
                prev_floor = self._speech_floor
                if self._holding:
                    self._holding = False
                    release_needed = True
                self._finalizing = False
                if self._ear.floor > max(prev_floor * 2.0, self._base_min_start_thresh * 3.0):
                    self._ear.reset()
                else:
                    self._ear.clear_voice_state()
                self._reset_capture_state_locked()
        if release_needed:
            self._safe_call(self._on_voice_release)

    def set_loopback_rms(self, rms: float) -> None:
        """Manually set current desktop loopback RMS (0.0-1.0) for guard testing/integration."""
        self._manual_loopback_rms = max(0.0, min(1.0, float(rms)))

    # ------------------------------------------------------------------ internals

    def _current_loopback_rms(self) -> float:
        if not self.loopback_guard:
            return 0.0
        level = self._manual_loopback_rms
        if self._loopback_rms_provider is not None:
            try:
                level = max(level, float(self._loopback_rms_provider()))
            except Exception:
                pass
        mon = self._loopback_monitor
        if mon is not None:
            level = max(level, float(mon.rms))
        return max(0.0, min(1.0, level))

    def _apply_loopback_threshold_locked(self) -> float:
        lb = self._current_loopback_rms()
        if self.loopback_guard and lb > 0.01:
            bumped = max(
                self._base_min_start_thresh,
                self._base_min_start_thresh + lb * self._loopback_gain,
            )
        else:
            bumped = self._base_min_start_thresh
        self._ear.min_start_thresh = bumped
        return bumped

    def _reset_capture_state_locked(self) -> None:
        self._pre_roll.clear()
        self._pre_roll_bytes = 0
        self._candidate_frames.clear()
        self._candidate_voiced_ms = 0.0
        self._candidate_quiet_ms = 0.0
        self._speech_floor = 0.0
        self._utterance_frames.clear()
        self._utterance_ms = 0.0
        self._trailing_silence_ms = 0.0
        self._last_partial_ms = 0.0
        self._last_partial_emitted = ""

    def _push_pre_roll_locked(self, pcm16_bytes: bytes) -> None:
        if self._max_pre_roll_bytes <= 0:
            return
        self._pre_roll.append(pcm16_bytes)
        self._pre_roll_bytes += len(pcm16_bytes)
        while self._pre_roll and self._pre_roll_bytes > self._max_pre_roll_bytes:
            old = self._pre_roll.popleft()
            self._pre_roll_bytes -= len(old)

    def _supports_partial_stt(self) -> bool:
        eng = self._stt_engine
        if eng is None:
            return False
        return callable(getattr(eng, "transcribe_partial", None)) or callable(
            getattr(eng, "transcribe_pcm16", None)
        )

    def _use_async_transcribe(self) -> bool:
        if self._async_transcribe is not None:
            return bool(self._async_transcribe)
        return bool(self._mic_hub.is_running)

    @staticmethod
    def _safe_call(fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            log.exception("SteerListener callback %r raised", getattr(fn, "__name__", fn))

    def _on_audio_frame(self, pcm16_bytes: bytes, rms: float) -> None:
        if not pcm16_bytes:
            return
        chunk_samples = len(pcm16_bytes) // 2
        if chunk_samples <= 0:
            return
        chunk_s = chunk_samples / float(self._sample_rate)
        chunk_ms = chunk_s * 1000.0
        level = max(0.0, float(rms))

        fire_hold = False
        partial_job: tuple[int, bytes] | None = None
        finalize_job: tuple[int, bytes] | None = None

        with self._lock:
            if not self._active or self._muted:
                return
            if self._finalizing:
                # Hold steady while an active async finalization completes.
                return

            self._apply_loopback_threshold_locked()

            if not self._holding:
                start_thresh = self._ear.threshold(voiced=False)
                # Use pre-speech floor if already in candidate speech so frame-0 speech
                # cannot poison RoomEar's floor before silence bins are observed.
                if self._candidate_frames:
                    sustain_thresh = max(
                        self._ear.min_sustain_thresh,
                        self._speech_floor * 1.6,
                        min(self._ear.loudest * 0.06, 0.015),
                    )
                    is_loud = level >= sustain_thresh
                else:
                    is_loud = level >= start_thresh

                event = self._ear.feed(level, chunk_s)

                if is_loud:
                    if not self._candidate_frames:
                        self._speech_floor = self._ear.floor
                    self._candidate_frames.append(pcm16_bytes)
                    self._candidate_voiced_ms += chunk_ms
                    self._candidate_quiet_ms = 0.0

                    if self._candidate_voiced_ms >= float(self.min_speech_ms) - 1e-6:
                        # Confirmed speech onset -> immediately hold Work Mode!
                        self._holding = True
                        self._utterance_frames = list(self._pre_roll) + list(self._candidate_frames)
                        self._utterance_ms = self._candidate_voiced_ms
                        self._trailing_silence_ms = 0.0
                        self._last_partial_ms = 0.0
                        self._last_partial_emitted = ""
                        self._candidate_frames.clear()
                        self._candidate_voiced_ms = 0.0
                        self._candidate_quiet_ms = 0.0
                        self._pre_roll.clear()
                        self._pre_roll_bytes = 0
                        fire_hold = True
                elif self._candidate_frames:
                    # Brief unvoiced dip before min_speech_ms confirmation.
                    self._candidate_frames.append(pcm16_bytes)
                    self._candidate_quiet_ms += chunk_ms
                    click_grace_ms = max(120.0, self._ear.offset_s * 1000.0)
                    if event == "ended" or self._candidate_quiet_ms >= click_grace_ms - 1e-6:
                        # Rejected < min_speech_ms transient/click!
                        for f in self._candidate_frames:
                            self._push_pre_roll_locked(f)
                        self._candidate_frames.clear()
                        self._candidate_voiced_ms = 0.0
                        self._candidate_quiet_ms = 0.0
                        self._speech_floor = 0.0
                        self._ear.clear_voice_state()
                else:
                    self._push_pre_roll_locked(pcm16_bytes)
            else:
                # Holding / capturing active steering utterance.
                sustain_thresh = max(
                    self._ear.min_sustain_thresh,
                    self._speech_floor * 1.6,
                    min(self._ear.loudest * 0.06, 0.015),
                )
                self._ear.feed(level, chunk_s)
                self._utterance_frames.append(pcm16_bytes)
                self._utterance_ms += chunk_ms

                if level >= sustain_thresh:
                    self._trailing_silence_ms = 0.0
                else:
                    self._trailing_silence_ms += chunk_ms

                effective_silence_ms = float(self.silence_ms)
                if self._last_partial_emitted and effective_silence_ms >= 500.0:
                    base_s = effective_silence_ms / 1000.0
                    smart_s = incomplete_pause_seconds(
                        self._last_partial_emitted,
                        base_silence_s=base_s,
                        unfinished_silence_s=max(base_s, 1.65),
                        object_silence_s=base_s,
                        short_app_silence_s=base_s,
                    )
                    effective_silence_ms = max(effective_silence_ms, smart_s * 1000.0)

                endpoint_reached = (
                    self._trailing_silence_ms >= effective_silence_ms - 1e-6
                    or self._utterance_ms >= self._max_utterance_ms
                )
                if endpoint_reached:
                    pcm_all = b"".join(self._utterance_frames)
                    gen = self._gen
                    prev_floor = self._speech_floor
                    self._finalizing = True
                    self._reset_capture_state_locked()
                    if self._ear.floor > max(prev_floor * 2.0, self._base_min_start_thresh * 3.0):
                        self._ear.reset()
                    else:
                        self._ear.clear_voice_state()
                    finalize_job = (gen, pcm_all)
                elif (
                    self._on_partial is not None
                    and self._supports_partial_stt()
                    and not self._partial_in_flight
                    and self._trailing_silence_ms <= chunk_ms
                    and (self._utterance_ms - self._last_partial_ms) >= float(self._partial_interval_ms) - 1e-6
                ):
                    self._partial_in_flight = True
                    self._last_partial_ms = self._utterance_ms
                    partial_job = (self._gen, b"".join(self._utterance_frames))

        if fire_hold:
            log.info("SteerListener: voice onset detected — pausing next action")
            self._safe_call(self._on_voice_hold)

        if partial_job is not None:
            gen, pcm_snapshot = partial_job
            if self._use_async_transcribe():
                t = threading.Thread(
                    target=self._run_partial,
                    args=(gen, pcm_snapshot),
                    name="ima-steer-partial",
                    daemon=True,
                )
                t.start()
            else:
                self._run_partial(gen, pcm_snapshot)

        if finalize_job is not None:
            gen, pcm_all = finalize_job
            if self._use_async_transcribe():
                t = threading.Thread(
                    target=self._run_finalize,
                    args=(gen, pcm_all),
                    name="ima-steer-stt",
                    daemon=True,
                )
                t.start()
            else:
                self._run_finalize(gen, pcm_all)

    def _transcribe_pcm_bytes(self, pcm_bytes: bytes, *, partial: bool = False) -> str:
        eng = self._stt_engine
        if eng is None or len(pcm_bytes) < 2:
            return ""
        samples = np.frombuffer(pcm_bytes, dtype="<i2").copy()
        if samples.size == 0:
            return ""
        normalized = normalize_pcm16(samples)

        if partial:
            fn_partial = getattr(eng, "transcribe_partial", None)
            if callable(fn_partial):
                try:
                    raw = fn_partial(normalized, self._sample_rate)
                except TypeError:
                    raw = fn_partial(normalized)
                return clean_whisper_text(str(raw or ""))

        fn_pcm = getattr(eng, "transcribe_pcm16", None)
        if callable(fn_pcm):
            try:
                raw = fn_pcm(normalized, self._sample_rate)
            except TypeError:
                raw = fn_pcm(normalized)
            return clean_whisper_text(str(raw or ""))

        if partial:
            return ""

        fn_wav = getattr(eng, "transcribe_wav_bytes", None)
        if callable(fn_wav):
            wav_bytes = pcm16_to_wav(normalized.astype("<i2", copy=False).tobytes(), self._sample_rate)
            raw = fn_wav(wav_bytes)
            return clean_whisper_text(str(raw or ""))

        return ""

    def _run_partial(self, gen: int, pcm_snapshot: bytes) -> None:
        emit_text: str | None = None
        try:
            cleaned = self._transcribe_pcm_bytes(pcm_snapshot, partial=True)
            with self._lock:
                if (
                    self._active
                    and not self._muted
                    and self._holding
                    and not self._finalizing
                    and self._gen == gen
                    and cleaned
                    and cleaned != self._last_partial_emitted
                ):
                    self._last_partial_emitted = cleaned
                    emit_text = cleaned
        except Exception as exc:
            log.debug("SteerListener partial STT failed: %s", exc)
        finally:
            with self._lock:
                self._partial_in_flight = False

        if emit_text:
            self._safe_call(self._on_partial, emit_text)

    def _run_finalize(self, gen: int, pcm_all: bytes) -> None:
        cleaned = ""
        try:
            cleaned = self._transcribe_pcm_bytes(pcm_all, partial=False)
        except Exception as exc:
            log.warning("SteerListener final STT failed: %s", exc)

        should_release = False
        should_emit = False
        with self._lock:
            self._finalizing = False
            if self._active and not self._muted and self._gen == gen:
                if self._holding:
                    self._holding = False
                    should_release = True
                if _alnum_count(cleaned) >= 2:
                    should_emit = True

        if should_emit:
            log.info("SteerListener: live steering utterance captured (%d chars): %r", len(cleaned), cleaned[:80])
            self._safe_call(self._on_steer_text, cleaned)
        elif should_release:
            log.info("SteerListener: voice hold released (no usable speech)")
        if should_release:
            self._safe_call(self._on_voice_release)


__all__ = ["SteerListener"]
