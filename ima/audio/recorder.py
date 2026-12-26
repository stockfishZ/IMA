"""16 kHz mono microphone capture with energy/RMS VAD endpointing.

# Adapted from walidboulanouar/freefall (MIT License)
"""

from __future__ import annotations

from collections import deque
import io
import logging
import math
import queue
import threading
import wave
from typing import Any, Callable, Iterator, Sequence

import numpy as np

from ima.audio.speech_endpoint import (
    RoomEar,
    incomplete_pause_seconds,
    is_stop_phrase,
    is_too_short_click,
)
from ima.rust_bridge import rust_module

log = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16000

FrameSource = Callable[[int, "threading.Event | None"], Iterator[np.ndarray]]


def pcm16_to_wav(pcm: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE, channels: int = 1) -> bytes:
    """Wrap raw little-endian int16 PCM in a canonical RIFF/WAVE container."""
    rs = rust_module()
    if rs is not None:
        return rs.pcm16_to_wav(pcm, int(sample_rate), int(channels))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def rms_level(frame: np.ndarray) -> float:
    """Root-mean-square energy of an int16 frame, normalised to 0.0-1.0."""
    if frame.size == 0:
        return 0.0
    rs = rust_module()
    if rs is not None:
        arr = np.ascontiguousarray(frame, dtype="<i2").ravel()
        fn_bytes = getattr(rs, "rms_level_i16_bytes", None)
        if fn_bytes is not None:
            return float(fn_bytes(arr.tobytes()))
        return float(rs.rms_level_i16(arr.tolist()))
    samples = frame.astype(np.float64) / 32768.0
    return float(np.sqrt(np.mean(samples * samples)))


class SharedMicRingBuffer:
    """Thread-safe rolling PCM16 mic ring buffer (Rust-backed with pure-Python deque fallback)."""

    def __init__(
        self,
        capacity_samples: int = DEFAULT_SAMPLE_RATE * 2,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.capacity_samples = max(1, int(capacity_samples))
        self._lock = threading.Lock()
        self._chunks: deque[np.ndarray] = deque()
        self._total_samples: int = 0
        self._rust: Any | None = None
        rs = rust_module()
        if rs is not None and hasattr(rs, "AudioRingBuffer"):
            try:
                self._rust = rs.AudioRingBuffer(self.capacity_samples, self.sample_rate)
            except TypeError:
                try:
                    self._rust = rs.AudioRingBuffer(self.capacity_samples)
                except TypeError:
                    try:
                        self._rust = rs.AudioRingBuffer()
                    except Exception:
                        self._rust = None
            except Exception:
                self._rust = None

    @property
    def using_rust(self) -> bool:
        return self._rust is not None

    @staticmethod
    def _coerce_rust_pcm(raw: Any) -> np.ndarray:
        if raw is None:
            return np.empty(0, dtype=np.int16)
        if isinstance(raw, (bytes, bytearray, memoryview)):
            buf = bytes(raw)
            even = (len(buf) // 2) * 2
            if even <= 0:
                return np.empty(0, dtype=np.int16)
            return np.frombuffer(buf[:even], dtype="<i2").copy()
        return np.ascontiguousarray(raw, dtype=np.int16).ravel()

    def push_bytes(self, pcm_bytes: bytes | bytearray | memoryview) -> None:
        raw = bytes(pcm_bytes)
        even = (len(raw) // 2) * 2
        if even <= 0:
            return
        if even != len(raw):
            raw = raw[:even]
        if self._rust is not None:
            fn = getattr(self._rust, "push_bytes", None)
            if fn is not None:
                fn(raw)
                return
            arr = np.frombuffer(raw, dtype="<i2")
            self._rust.push_samples(arr.tolist())
            return
        arr = np.frombuffer(raw, dtype="<i2").copy()
        self._push_py_array(arr)

    def push_samples(self, samples: np.ndarray | Sequence[int]) -> None:
        arr = np.ascontiguousarray(samples, dtype="<i2").ravel()
        if arr.size == 0:
            return
        if self._rust is not None:
            fn_bytes = getattr(self._rust, "push_bytes", None)
            if fn_bytes is not None:
                fn_bytes(arr.tobytes())
                return
            self._rust.push_samples(arr.tolist())
            return
        self._push_py_array(arr.copy())

    def push(self, frame: np.ndarray | bytes | bytearray | memoryview) -> None:
        if isinstance(frame, (bytes, bytearray, memoryview)):
            self.push_bytes(frame)
            return
        self.push_samples(frame)

    def _push_py_array(self, arr: np.ndarray) -> None:
        if arr.size == 0:
            return
        if arr.size > self.capacity_samples:
            arr = arr[-self.capacity_samples :].copy()
        with self._lock:
            self._chunks.append(arr)
            self._total_samples += int(arr.size)
            excess = self._total_samples - self.capacity_samples
            while excess > 0 and self._chunks:
                head = self._chunks[0]
                if head.size <= excess:
                    self._chunks.popleft()
                    self._total_samples -= int(head.size)
                    excess -= int(head.size)
                else:
                    self._chunks[0] = head[excess:]
                    self._total_samples -= excess
                    excess = 0

    def snapshot_all(self) -> np.ndarray:
        if self._rust is not None:
            fn_bytes = getattr(self._rust, "snapshot_all_bytes", None)
            if callable(fn_bytes):
                return self._coerce_rust_pcm(fn_bytes())
            return self._coerce_rust_pcm(self._rust.snapshot_all())
        with self._lock:
            if not self._chunks:
                return np.empty(0, dtype=np.int16)
            if len(self._chunks) == 1:
                return self._chunks[0].copy()
            return np.concatenate(list(self._chunks))

    def snapshot_last_ms(self, ms: int) -> np.ndarray:
        ms_int = int(ms)
        if ms_int <= 0:
            return np.empty(0, dtype=np.int16)
        want = min(self.capacity_samples, max(1, int(round(ms_int * self.sample_rate / 1000.0))))
        if self._rust is not None:
            fn_bytes = getattr(self._rust, "snapshot_last_ms_bytes", None)
            if callable(fn_bytes):
                try:
                    return self._coerce_rust_pcm(fn_bytes(ms_int))
                except TypeError:
                    pass
            if hasattr(self._rust, "snapshot_last_ms"):
                try:
                    return self._coerce_rust_pcm(self._rust.snapshot_last_ms(ms_int))
                except TypeError:
                    pass
            all_pcm = self.snapshot_all()
            if all_pcm.size <= want:
                return all_pcm
            return all_pcm[-want:].copy()
        all_pcm = self.snapshot_all()
        if all_pcm.size <= want:
            return all_pcm
        return all_pcm[-want:].copy()

    def drain_last_ms(self, ms: int) -> np.ndarray:
        if self._rust is not None:
            out = self.snapshot_last_ms(ms)
            self.clear()
            return out
        ms_int = int(ms)
        if ms_int <= 0:
            self.clear()
            return np.empty(0, dtype=np.int16)
        want = min(self.capacity_samples, max(1, int(round(ms_int * self.sample_rate / 1000.0))))
        with self._lock:
            if not self._chunks:
                return np.empty(0, dtype=np.int16)
            combined = self._chunks[0].copy() if len(self._chunks) == 1 else np.concatenate(list(self._chunks))
            self._chunks.clear()
            self._total_samples = 0
        if combined.size <= want:
            return combined
        return combined[-want:].copy()

    def clear(self) -> None:
        if self._rust is not None:
            self._rust.clear()
            return
        with self._lock:
            self._chunks.clear()
            self._total_samples = 0

    def __len__(self) -> int:
        if self._rust is not None:
            fn = getattr(self._rust, "len", None)
            if callable(fn):
                return int(fn())
            return len(self._rust)
        with self._lock:
            return self._total_samples


def rms_dbfs(frame: np.ndarray) -> float:
    """Root-mean-square energy of an int16 frame in dBFS (-120.0 floor)."""
    rs = rust_module()
    if rs is not None:
        if frame.size == 0:
            return -120.0
        return rs.rms_dbfs_i16(np.ascontiguousarray(frame, dtype=np.int16).ravel().tolist())
    level = rms_level(frame)
    if level <= 0.0:
        return -120.0
    return 20.0 * math.log10(level)


def resolve_input_device(preferred: str | int | None = "") -> int | None:
    """Resolve an optional input device name/index, preferring Windows WASAPI when matching by name."""
    if isinstance(preferred, int) and not isinstance(preferred, bool):
        return preferred
    query = (str(preferred) if preferred is not None else "").strip().lower()
    if not query:
        return None
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return None

    best_idx: int | None = None
    best_rank = 99
    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        name = str(dev.get("name", ""))
        if query not in name.lower():
            continue
        api_name = ""
        try:
            api_idx = int(dev.get("hostapi", -1))
            if 0 <= api_idx < len(hostapis):
                api_name = str(hostapis[api_idx].get("name", "")).lower()
        except Exception:
            pass
        rank = 0 if "wasapi" in api_name else (1 if "directsound" in api_name else 2)
        if rank < best_rank:
            best_rank = rank
            best_idx = idx
    return best_idx


def normalize_pcm16(
    samples: np.ndarray,
    *,
    target_peak: float = 0.85,
    max_gain: float = 12.0,
    min_peak: float = 0.0015,
) -> np.ndarray:
    """Apply bounded peak normalization so quiet laptop microphones transcribe cleanly."""
    if samples.size == 0:
        return samples
    rs = rust_module()
    if rs is not None:
        out = rs.normalize_pcm16_i16(
            np.ascontiguousarray(samples, dtype=np.int16).ravel().tolist(),
            float(target_peak),
            float(max_gain),
            float(min_peak),
        )
        return np.asarray(out, dtype=np.int16).reshape(samples.shape)
    arr = samples.astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(arr)))
    if peak < min_peak or peak >= target_peak:
        return samples
    gain = min(float(max_gain), float(target_peak) / peak)
    boosted = np.clip(arr * gain, -1.0, 1.0)
    return (boosted * 32767.0).astype(np.int16)


def play_wake_chime(duration_ms: int = 75) -> None:
    """Play a brief, non-blocking ascending two-tone activation chime when sounddevice is usable."""
    try:
        import sounddevice as sd

        sr = 24000
        total_s = max(0.03, float(duration_ms) / 1000.0)
        dur1 = max(1, int(round(sr * (total_s * 0.42))))
        dur2 = max(1, int(round(sr * (total_s * 0.58))))
        t1 = np.arange(dur1, dtype=np.float32) / sr
        t2 = np.arange(dur2, dtype=np.float32) / sr
        env1 = np.sin(np.pi * np.arange(dur1, dtype=np.float32) / max(1, dur1 - 1))
        env2 = np.sin(np.pi * np.arange(dur2, dtype=np.float32) / max(1, dur2 - 1))
        tone1 = 0.14 * env1 * np.sin(2.0 * np.pi * 587.33 * t1)
        tone2 = 0.16 * env2 * np.sin(2.0 * np.pi * 880.00 * t2)
        chime = np.concatenate([tone1, tone2]).astype(np.float32)
        sd.play(chime, sr, blocking=False)
    except Exception:
        pass


def _sounddevice_frames(sample_rate: int, device: int | None = None) -> FrameSource:
    """Default frame source: blocking reads from the configured or default input device."""

    def source(frame_len: int, cancel_event: threading.Event | None) -> Iterator[np.ndarray]:
        import sounddevice as sd  # imported lazily: absent/broken PortAudio must not break import

        kwargs: dict[str, object] = {
            "samplerate": sample_rate,
            "channels": 1,
            "dtype": "int16",
            "blocksize": frame_len,
        }
        if device is not None:
            kwargs["device"] = device
        with sd.InputStream(**kwargs) as stream:  # type: ignore[arg-type]
            while not (cancel_event is not None and cancel_event.is_set()):
                data, _overflowed = stream.read(frame_len)
                yield np.ascontiguousarray(data[:, 0])

    return source


def _mic_hub_frames(mic_hub: Any) -> FrameSource:
    """Frame source subscribing to a shared MicHub without opening a second PortAudio stream."""

    def source(frame_len: int, cancel_event: threading.Event | None) -> Iterator[np.ndarray]:
        frame_q: queue.Queue[bytes] = queue.Queue(maxsize=256)
        sub_name = f"audio_recorder_{id(frame_q)}"

        def _on_frame(pcm_bytes: bytes, _rms: float) -> None:
            if cancel_event is not None and cancel_event.is_set():
                return
            try:
                frame_q.put_nowait(pcm_bytes)
            except queue.Full:
                try:
                    frame_q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    frame_q.put_nowait(pcm_bytes)
                except queue.Full:
                    pass

        mic_hub.subscribe(sub_name, _on_frame)
        buf = bytearray()
        frame_bytes = max(2, int(frame_len) * 2)
        try:
            while not (cancel_event is not None and cancel_event.is_set()):
                try:
                    chunk = frame_q.get(timeout=0.05)
                except queue.Empty:
                    continue
                buf.extend(chunk)
                while len(buf) >= frame_bytes:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    raw = bytes(buf[:frame_bytes])
                    del buf[:frame_bytes]
                    yield np.frombuffer(raw, dtype="<i2").copy()
        finally:
            mic_hub.unsubscribe(sub_name)

    return source


class AudioRecorder:
    """Record one utterance and return it as normalized 16 kHz mono 16-bit WAV bytes."""

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        *,
        frame_ms: int = 30,
        energy_threshold: float = 0.006,
        silence_ms: int = 1350,
        no_speech_timeout_s: float = 8.0,
        pre_roll_ms: int = 500,
        tail_keep_ms: int = 250,
        noise_escape_enabled: bool = True,
        noise_escape_ms: int = 750,
        noise_escape_db: float = 10.0,
        noise_steady_db: float = 6.0,
        device: str | int | None = None,
        frame_source: FrameSource | None = None,
        on_rms: Callable[[float], None] | None = None,
        on_partial: Callable[[str], None] | None = None,
        ignore_leading_ms: int = 0,
        adaptive_silence_ms: int | None = None,
        use_room_ear: bool = True,
        smart_endpoint_enabled: bool = True,
        unfinished_silence_ms: int = 2200,
        object_silence_ms: int = 1600,
        short_app_silence_ms: int = 600,
        min_speech_ms: int = 150,
        partial_check_ms: int = 350,
        mid_speech_peek_ms: int = 0,
        shared_ring: SharedMicRingBuffer | None = None,
        mic_hub: Any | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.energy_threshold = energy_threshold
        self.silence_ms = silence_ms
        self.no_speech_timeout_s = no_speech_timeout_s
        self.pre_roll_ms = pre_roll_ms
        self.tail_keep_ms = tail_keep_ms
        self.noise_escape_enabled = noise_escape_enabled
        self.noise_escape_ms = noise_escape_ms
        self.noise_escape_db = noise_escape_db
        self.noise_steady_db = noise_steady_db
        self.device = resolve_input_device(device) if device not in (None, "") else None
        self.on_rms = on_rms
        self.on_partial = on_partial
        self.ignore_leading_ms = max(0, int(ignore_leading_ms))
        self.adaptive_silence_ms = adaptive_silence_ms
        self.use_room_ear = bool(use_room_ear)
        self.smart_endpoint_enabled = bool(smart_endpoint_enabled)
        self.unfinished_silence_ms = max(0, int(unfinished_silence_ms))
        self.object_silence_ms = max(0, int(object_silence_ms))
        self.short_app_silence_ms = max(0, int(short_app_silence_ms))
        self.min_speech_ms = max(0, int(min_speech_ms))
        self.partial_check_ms = max(0, int(partial_check_ms))
        self.mid_speech_peek_ms = max(0, int(mid_speech_peek_ms))
        self.last_partial_text: str = ""
        self.last_partial_pause_gen: int = -1
        self.last_partial_voiced_frames: int = 0
        self.last_pause_gen: int = 0
        self.last_voiced_frames: int = 0
        self.last_pcm16: np.ndarray | None = None
        self.last_error: str | None = None
        self.shared_ring: SharedMicRingBuffer | None = shared_ring
        self.mic_hub: Any | None = mic_hub
        if frame_source is not None:
            self._frame_source: FrameSource = frame_source
        elif mic_hub is not None:
            self._frame_source = _mic_hub_frames(mic_hub)
        else:
            self._frame_source = _sounddevice_frames(sample_rate, device=self.device)

    def last_partial_matches_voiced(self) -> bool:
        """Return True when ``last_partial_text`` already covers all voiced frames of the finished utterance."""
        return (
            bool((self.last_partial_text or "").strip())
            and self.last_voiced_frames > 0
            and self.last_partial_pause_gen == self.last_pause_gen
            and self.last_partial_voiced_frames == self.last_voiced_frames
        )

    @property
    def frame_len(self) -> int:
        return int(self.sample_rate * self.frame_ms / 1000)

    def record_until_silence(
        self,
        max_seconds: float = 40.0,
        cancel_event: threading.Event | None = None,
        *,
        partial_stt_fn: Callable[[bytes], str] | None = None,
        partial_pcm_stt_fn: Callable[[np.ndarray, int], str] | None = None,
        pre_roll_pcm16: np.ndarray | bytes | bytearray | memoryview | None = None,
        shared_ring: SharedMicRingBuffer | None = None,
        pre_roll_ring_ms: int | None = None,
    ) -> bytes:
        self.last_error = None
        self.last_partial_text = ""
        self.last_partial_pause_gen = -1
        self.last_partial_voiced_frames = 0
        self.last_pause_gen = 0
        self.last_voiced_frames = 0
        self.last_pcm16 = None
        frame_len = self.frame_len
        frame_s = self.frame_ms / 1000.0
        max_frames = max(1, int(max_seconds * 1000 / self.frame_ms))
        effective_base_s = max(frame_s, self.silence_ms / 1000.0)
        no_speech_frames = max(1, int(self.no_speech_timeout_s * 1000 / self.frame_ms))
        pre_roll_frames = max(0, int(self.pre_roll_ms / self.frame_ms))

        supplied_pre_roll = self._resolve_pre_roll_pcm16(
            pre_roll_pcm16=pre_roll_pcm16,
            shared_ring=shared_ring if shared_ring is not None else self.shared_ring,
            pre_roll_ring_ms=pre_roll_ring_ms,
        )
        has_supplied_pre_roll = supplied_pre_roll.size > 0
        ignore_leading_frames = (
            0
            if has_supplied_pre_roll
            else (max(0, int(self.ignore_leading_ms / self.frame_ms)) if self.ignore_leading_ms > 0 else 0)
        )
        adaptive_frames_needed = (
            max(1, int(self.adaptive_silence_ms / self.frame_ms))
            if self.adaptive_silence_ms is not None and self.adaptive_silence_ms > 0
            else None
        )
        adaptive_min_speech_frames = max(1, int(450 / self.frame_ms))
        escape_frames_needed = (
            max(1, int(self.noise_escape_ms / self.frame_ms))
            if self.noise_escape_enabled and self.noise_escape_ms > 0
            else 0
        )
        peak_decay_db = 0.25 * (self.frame_ms / 30.0)
        min_speech_s = self.min_speech_ms / 1000.0
        click_check_s = max(0.35, self.partial_check_ms / 1000.0) if self.partial_check_ms > 0 else 0.35
        partial_check_s = self.partial_check_ms / 1000.0
        mid_peek_s = self.mid_speech_peek_ms / 1000.0
        mid_peek_reset_frames = max(1, int(math.ceil(mid_peek_s / frame_s))) if mid_peek_s > 0 else 1
        on_rms = self.on_rms
        on_partial = self.on_partial
        use_room_ear = self.use_room_ear
        ear = RoomEar(min_start_thresh=self.energy_threshold) if use_room_ear else None
        has_partial_stt = partial_pcm_stt_fn is not None or partial_stt_fn is not None
        smart_enabled = self.smart_endpoint_enabled and has_partial_stt
        mid_peek_enabled = mid_peek_s > 0 and has_partial_stt and on_partial is not None

        def cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        if cancelled():
            return b""

        pre_roll: list[np.ndarray] = []
        pending_speech: list[np.ndarray] = []
        pending_dbs: list[float] = []
        captured: list[np.ndarray] = []
        noise_floor = 0.0
        speaking = False
        trailing_silence = 0
        clean_silence_frames = 0
        pre_seen = 0
        speech_frames = 0
        active_speech_frames = 0
        min_speech_frames = min(2, max_frames)
        peak_db = -120.0
        steady_frames = 0
        steady_lo = 0.0
        steady_hi = 0.0

        state_lock = threading.Lock()
        pause_gen = 0
        talk_gen = 0
        spawn_seq = 0
        latest_emitted_seq = 0
        partial_started_for_gen = -1
        partial_in_flight = False
        recording_done = False
        last_mid_peek_frame = -mid_peek_reset_frames
        dynamic_silence_s = effective_base_s
        stop_on_partial = False

        def _spawn_partial_check(
            gen_id: int,
            frames_copy: list[np.ndarray],
            *,
            is_mid_speech: bool,
            seq_id: int,
            talk_gen_id: int,
            voiced_frames_snapshot: int,
        ) -> None:
            nonlocal partial_in_flight
            assert partial_pcm_stt_fn is not None or partial_stt_fn is not None

            def _worker() -> None:
                nonlocal dynamic_silence_s, stop_on_partial, partial_in_flight, latest_emitted_seq
                emit_text: str | None = None
                try:
                    if cancelled():
                        return
                    with state_lock:
                        if recording_done or talk_gen_id != talk_gen:
                            return
                        if not is_mid_speech and gen_id != pause_gen:
                            return
                    combined_part = normalize_pcm16(np.concatenate(frames_copy))
                    if partial_pcm_stt_fn is not None:
                        text = partial_pcm_stt_fn(combined_part, self.sample_rate)
                    else:
                        assert partial_stt_fn is not None
                        pcm_part = combined_part.astype("<i2", copy=False).tobytes()
                        wav_part = pcm16_to_wav(pcm_part, self.sample_rate)
                        text = partial_stt_fn(wav_part)
                    if not isinstance(text, str):
                        text = "" if text is None else str(text)
                    clean = text.strip()
                    if is_mid_speech:
                        if not cancelled() and clean:
                            with state_lock:
                                if (
                                    not recording_done
                                    and talk_gen_id == talk_gen
                                    and seq_id > latest_emitted_seq
                                ):
                                    latest_emitted_seq = seq_id
                                    self.last_partial_text = clean
                                    self.last_partial_pause_gen = gen_id
                                    self.last_partial_voiced_frames = voiced_frames_snapshot
                                    emit_text = clean
                    elif is_stop_phrase(text):
                        with state_lock:
                            if not recording_done and talk_gen_id == talk_gen and gen_id == pause_gen:
                                self.last_partial_text = text
                                self.last_partial_pause_gen = gen_id
                                self.last_partial_voiced_frames = voiced_frames_snapshot
                                stop_on_partial = True
                                if not cancelled() and clean and seq_id > latest_emitted_seq:
                                    latest_emitted_seq = seq_id
                                    emit_text = clean
                    else:
                        next_silence_s = incomplete_pause_seconds(
                            text,
                            base_silence_s=effective_base_s,
                            unfinished_silence_s=self.unfinished_silence_ms / 1000.0,
                            object_silence_s=self.object_silence_ms / 1000.0,
                            short_app_silence_s=self.short_app_silence_ms / 1000.0,
                        )
                        with state_lock:
                            if not recording_done and talk_gen_id == talk_gen and gen_id == pause_gen:
                                self.last_partial_text = text
                                self.last_partial_pause_gen = gen_id
                                self.last_partial_voiced_frames = voiced_frames_snapshot
                                dynamic_silence_s = next_silence_s
                                if not cancelled() and clean and seq_id > latest_emitted_seq:
                                    latest_emitted_seq = seq_id
                                    emit_text = clean
                except Exception as exc:
                    log.debug("Partial STT endpoint check failed: %s", exc)
                finally:
                    with state_lock:
                        partial_in_flight = False
                if emit_text and on_partial is not None and not cancelled():
                    with state_lock:
                        still_active = not recording_done and talk_gen_id == talk_gen
                    if still_active:
                        try:
                            on_partial(emit_text)
                        except Exception:
                            pass

            try:
                thread = threading.Thread(target=_worker, name="ima-partial-stt", daemon=True)
                thread.start()
            except Exception as exc:
                with state_lock:
                    partial_in_flight = False
                log.debug("Failed to start partial STT thread: %s", exc)

        def _iter_frames() -> Iterator[tuple[np.ndarray, bool]]:
            if has_supplied_pre_roll:
                total = int(supplied_pre_roll.size)
                offset = 0
                while offset < total:
                    end = min(total, offset + frame_len)
                    yield np.ascontiguousarray(supplied_pre_roll[offset:end], dtype=np.int16), True
                    offset = end
            for live_frame in self._frame_source(frame_len, cancel_event):
                yield live_frame, False

        try:
            for frame, is_pre_roll_frame in _iter_frames():
                if cancelled():
                    return b""
                level = rms_level(frame)
                if on_rms is not None:
                    try:
                        on_rms(max(0.0, min(1.0, float(level))))
                    except Exception:
                        pass
                db = 20.0 * math.log10(level) if level > 0.0 else -120.0
                chunk_s = max(1, int(frame.size)) / float(self.sample_rate)

                if not speaking:
                    if not is_pre_roll_frame:
                        pre_seen += 1
                    if not is_pre_roll_frame and pre_seen <= ignore_leading_frames:
                        pre_roll.append(frame)
                        if pre_roll_frames and len(pre_roll) > pre_roll_frames:
                            del pre_roll[: len(pre_roll) - pre_roll_frames]
                        elif pre_roll_frames == 0:
                            pre_roll.clear()
                        if pre_seen >= no_speech_frames:
                            return b""
                        continue

                    if ear is not None:
                        start_thresh = ear.threshold(voiced=False)
                        loud = level >= start_thresh
                        event = ear.feed(level, chunk_s)
                        current_floor = ear.floor
                        onset_ready = event == "began" or (max_frames == 1 and loud)
                    else:
                        start_thresh = max(self.energy_threshold, noise_floor * 2.4)
                        loud = level >= start_thresh
                        current_floor = noise_floor
                        onset_ready = len(pending_speech) + (1 if loud else 0) >= min_speech_frames

                    if loud:
                        pending_speech.append(frame)
                        pending_dbs.append(db)
                        if onset_ready:
                            speaking = True
                            captured.extend(pre_roll)
                            captured.extend(pending_speech)
                            speech_frames = len(pending_speech)
                            active_speech_frames = len(pending_speech)
                            peak_db = max(pending_dbs)
                            pending_speech.clear()
                            pending_dbs.clear()
                            trailing_silence = 0
                            clean_silence_frames = 0
                            steady_frames = 0
                    else:
                        if pending_speech:
                            pre_roll.extend(pending_speech)
                            pending_speech.clear()
                            pending_dbs.clear()
                        if ear is None:
                            noise_floor = level if noise_floor == 0.0 else 0.9 * noise_floor + 0.1 * level
                        pre_roll.append(frame)
                        if pre_roll_frames and len(pre_roll) > pre_roll_frames:
                            del pre_roll[: len(pre_roll) - pre_roll_frames]
                        elif pre_roll_frames == 0:
                            pre_roll.clear()
                        if not is_pre_roll_frame and pre_seen >= no_speech_frames:
                            return b""
                    if speech_frames >= max_frames:
                        break
                else:
                    if ear is not None:
                        sustain_thresh = ear.threshold(voiced=True)
                        loud = level >= sustain_thresh
                        ear.feed(level, chunk_s)
                        current_floor = ear.floor
                    else:
                        sustain_thresh = max(self.energy_threshold * 0.65, noise_floor * 1.8)
                        loud = level >= sustain_thresh
                        current_floor = noise_floor

                    captured.append(frame)
                    speech_frames += 1
                    if loud:
                        active_speech_frames += 1
                        peak_db = max(db, peak_db - peak_decay_db)
                        if trailing_silence > 0:
                            with state_lock:
                                pause_gen += 1
                                dynamic_silence_s = effective_base_s
                                stop_on_partial = False
                        trailing_silence = 0
                        clean_silence_frames = 0
                        if db > peak_db - self.noise_escape_db:
                            steady_frames = 0
                        else:
                            lo = min(steady_lo, db) if steady_frames else db
                            hi = max(steady_hi, db) if steady_frames else db
                            if steady_frames and (hi - lo) <= self.noise_steady_db:
                                steady_lo, steady_hi = lo, hi
                                steady_frames += 1
                            else:
                                steady_lo = steady_hi = db
                                steady_frames = 1
                        if (
                            mid_peek_enabled
                            and len(captured) >= 15
                            and (speech_frames - last_mid_peek_frame) * frame_s >= mid_peek_s - 1e-9
                        ):
                            do_mid_spawn = False
                            with state_lock:
                                if not partial_in_flight:
                                    partial_in_flight = True
                                    last_mid_peek_frame = speech_frames
                                    spawn_seq += 1
                                    my_seq = spawn_seq
                                    my_talk_gen = talk_gen
                                    my_pause_gen = pause_gen
                                    do_mid_spawn = True
                            if do_mid_spawn:
                                _spawn_partial_check(
                                    my_pause_gen,
                                    list(captured),
                                    is_mid_speech=True,
                                    seq_id=my_seq,
                                    talk_gen_id=my_talk_gen,
                                    voiced_frames_snapshot=active_speech_frames,
                                )
                    else:
                        steady_frames = 0
                        trailing_silence += 1
                        quiet_floor = max(current_floor * 1.2, self.energy_threshold * 0.25)
                        if level <= quiet_floor:
                            clean_silence_frames += 1
                        else:
                            clean_silence_frames = 0

                        quiet_s = trailing_silence * frame_s
                        voiced_s = active_speech_frames * frame_s
                        if quiet_s >= click_check_s - 1e-9 and is_too_short_click(voiced_s, min_speech_s):
                            pre_seen += speech_frames
                            if pre_roll_frames > 0:
                                pre_roll = captured[-pre_roll_frames:]
                            else:
                                pre_roll = []
                            captured.clear()
                            pending_speech.clear()
                            pending_dbs.clear()
                            speaking = False
                            speech_frames = 0
                            active_speech_frames = 0
                            trailing_silence = 0
                            clean_silence_frames = 0
                            steady_frames = 0
                            peak_db = -120.0
                            if ear is not None:
                                ear.clear_voice_state()
                            with state_lock:
                                pause_gen += 1
                                talk_gen += 1
                                dynamic_silence_s = effective_base_s
                                stop_on_partial = False
                            last_mid_peek_frame = -mid_peek_reset_frames
                            if pre_seen >= no_speech_frames:
                                return b""
                            continue

                        if smart_enabled and quiet_s >= partial_check_s - 1e-9:
                            gen_to_run = -1
                            my_seq = -1
                            my_talk_gen = -1
                            with state_lock:
                                if partial_started_for_gen != pause_gen and not partial_in_flight:
                                    partial_in_flight = True
                                    partial_started_for_gen = pause_gen
                                    gen_to_run = pause_gen
                                    spawn_seq += 1
                                    my_seq = spawn_seq
                                    my_talk_gen = talk_gen
                            if gen_to_run >= 0:
                                _spawn_partial_check(
                                    gen_to_run,
                                    list(captured),
                                    is_mid_speech=False,
                                    seq_id=my_seq,
                                    talk_gen_id=my_talk_gen,
                                    voiced_frames_snapshot=active_speech_frames,
                                )

                    with state_lock:
                        cur_dynamic_silence_s = dynamic_silence_s
                        cur_stop_on_partial = stop_on_partial

                    quiet_s = trailing_silence * frame_s
                    effective_silence_stop_s = cur_dynamic_silence_s
                    silence_stop = quiet_s >= effective_silence_stop_s - 1e-9
                    adaptive_stop = (
                        adaptive_frames_needed is not None
                        and active_speech_frames >= adaptive_min_speech_frames
                        and clean_silence_frames >= adaptive_frames_needed
                        and cur_dynamic_silence_s <= effective_base_s + 1e-9
                    )
                    escaped = escape_frames_needed > 0 and steady_frames >= escape_frames_needed
                    if cur_stop_on_partial or silence_stop or adaptive_stop or escaped or speech_frames >= max_frames:
                        break
        except Exception as exc:  # no mic / PortAudio failure -> degrade, never crash the caller
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Audio capture unavailable: %s", self.last_error)
            return b""
        finally:
            with state_lock:
                self.last_pause_gen = pause_gen
                self.last_voiced_frames = active_speech_frames
                recording_done = True

        if cancelled() or not captured:
            return b""
        if trailing_silence > 0 and self.tail_keep_ms >= 0:
            tail_keep_frames = max(1, int(self.tail_keep_ms / self.frame_ms))
            drop_tail = trailing_silence - min(trailing_silence, tail_keep_frames)
            if 0 < drop_tail < len(captured):
                del captured[-drop_tail:]
        combined = normalize_pcm16(np.concatenate(captured))
        self.last_pcm16 = combined
        pcm = combined.astype("<i2", copy=False).tobytes()
        return pcm16_to_wav(pcm, self.sample_rate)

    def _resolve_pre_roll_pcm16(
        self,
        *,
        pre_roll_pcm16: np.ndarray | bytes | bytearray | memoryview | None,
        shared_ring: SharedMicRingBuffer | None,
        pre_roll_ring_ms: int | None,
    ) -> np.ndarray:
        if pre_roll_pcm16 is not None:
            if isinstance(pre_roll_pcm16, (bytes, bytearray, memoryview)):
                raw = bytes(pre_roll_pcm16)
                even = (len(raw) // 2) * 2
                if even <= 0:
                    return np.empty(0, dtype=np.int16)
                return np.frombuffer(raw[:even], dtype="<i2").copy()
            return np.ascontiguousarray(pre_roll_pcm16, dtype=np.int16).ravel()
        if shared_ring is not None:
            ring_ms = self.pre_roll_ms if pre_roll_ring_ms is None else max(0, int(pre_roll_ring_ms))
            if ring_ms > 0 and len(shared_ring) > 0:
                return shared_ring.snapshot_last_ms(ring_ms)
        return np.empty(0, dtype=np.int16)
