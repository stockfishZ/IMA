"""16 kHz mono microphone capture with energy/RMS VAD endpointing.

# Adapted from walidboulanouar/freefall (MIT License)
"""

from __future__ import annotations

import io
import logging
import math
import threading
import wave
from typing import Callable, Iterator

import numpy as np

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
        return rs.rms_level_i16(np.ascontiguousarray(frame, dtype=np.int16).ravel().tolist())
    samples = frame.astype(np.float64) / 32768.0
    return float(np.sqrt(np.mean(samples * samples)))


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


class AudioRecorder:
    """Record one utterance and return it as normalized 16 kHz mono 16-bit WAV bytes."""

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        *,
        frame_ms: int = 30,
        energy_threshold: float = 0.008,
        silence_ms: int = 1350,
        no_speech_timeout_s: float = 8.0,
        pre_roll_ms: int = 420,
        noise_escape_enabled: bool = True,
        noise_escape_ms: int = 750,
        noise_escape_db: float = 10.0,
        noise_steady_db: float = 6.0,
        device: str | int | None = None,
        frame_source: FrameSource | None = None,
        on_rms: Callable[[float], None] | None = None,
        ignore_leading_ms: int = 0,
        adaptive_silence_ms: int | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.energy_threshold = energy_threshold
        self.silence_ms = silence_ms
        self.no_speech_timeout_s = no_speech_timeout_s
        self.pre_roll_ms = pre_roll_ms
        self.noise_escape_enabled = noise_escape_enabled
        self.noise_escape_ms = noise_escape_ms
        self.noise_escape_db = noise_escape_db
        self.noise_steady_db = noise_steady_db
        self.device = resolve_input_device(device) if device not in (None, "") else None
        self.on_rms = on_rms
        self.ignore_leading_ms = max(0, int(ignore_leading_ms))
        self.adaptive_silence_ms = adaptive_silence_ms
        self.last_error: str | None = None
        self._frame_source: FrameSource = frame_source or _sounddevice_frames(sample_rate, device=self.device)

    @property
    def frame_len(self) -> int:
        return int(self.sample_rate * self.frame_ms / 1000)

    def record_until_silence(self, max_seconds: float = 12.0, cancel_event: threading.Event | None = None) -> bytes:
        self.last_error = None
        frame_len = self.frame_len
        max_frames = max(1, int(max_seconds * 1000 / self.frame_ms))
        silence_frames_needed = max(1, int(self.silence_ms / self.frame_ms))
        no_speech_frames = max(1, int(self.no_speech_timeout_s * 1000 / self.frame_ms))
        pre_roll_frames = max(0, int(self.pre_roll_ms / self.frame_ms))
        ignore_leading_frames = (
            max(0, int(self.ignore_leading_ms / self.frame_ms)) if self.ignore_leading_ms > 0 else 0
        )
        adaptive_frames_needed = (
            max(1, int(self.adaptive_silence_ms / self.frame_ms))
            if self.adaptive_silence_ms is not None and self.adaptive_silence_ms > 0
            else None
        )
        adaptive_min_speech_frames = max(1, int(1800 / self.frame_ms))
        escape_frames_needed = (
            max(1, int(self.noise_escape_ms / self.frame_ms))
            if self.noise_escape_enabled and self.noise_escape_ms > 0
            else 0
        )
        on_rms = self.on_rms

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
        onset_pre_roll_len = 0
        min_speech_frames = min(2, max_frames)
        peak_db = -120.0
        steady_frames = 0
        steady_lo = 0.0
        steady_hi = 0.0

        try:
            for frame in self._frame_source(frame_len, cancel_event):
                if cancelled():
                    return b""
                level = rms_level(frame)
                if on_rms is not None:
                    try:
                        on_rms(max(0.0, min(1.0, float(level))))
                    except Exception:
                        pass
                db = 20.0 * math.log10(level) if level > 0.0 else -120.0
                start_thresh = max(self.energy_threshold, noise_floor * 2.4)
                sustain_thresh = max(self.energy_threshold * 0.65, noise_floor * 1.8)
                loud = level >= (sustain_thresh if speaking else start_thresh)

                if not speaking:
                    pre_seen += 1
                    if pre_seen <= ignore_leading_frames:
                        pre_roll.append(frame)
                        if len(pre_roll) > pre_roll_frames:
                            del pre_roll[: len(pre_roll) - pre_roll_frames]
                        if pre_seen >= no_speech_frames:
                            return b""
                        continue
                    if loud:
                        pending_speech.append(frame)
                        pending_dbs.append(db)
                        if len(pending_speech) >= min_speech_frames:
                            speaking = True
                            onset_pre_roll_len = len(pre_roll)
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
                        noise_floor = level if noise_floor == 0.0 else 0.9 * noise_floor + 0.1 * level
                        pre_roll.append(frame)
                        if len(pre_roll) > pre_roll_frames:
                            del pre_roll[: len(pre_roll) - pre_roll_frames]
                        if pre_seen >= no_speech_frames:
                            return b""
                    if speech_frames >= max_frames:
                        break
                else:
                    captured.append(frame)
                    speech_frames += 1
                    if loud:
                        active_speech_frames += 1
                        peak_db = max(peak_db, db)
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
                    else:
                        trailing_silence += 1
                        quiet_floor = max(noise_floor * 1.2, self.energy_threshold * 0.25)
                        if level <= quiet_floor:
                            clean_silence_frames += 1
                        else:
                            clean_silence_frames = 0

                    adaptive_stop = (
                        adaptive_frames_needed is not None
                        and active_speech_frames >= adaptive_min_speech_frames
                        and clean_silence_frames >= adaptive_frames_needed
                    )
                    escaped = escape_frames_needed > 0 and steady_frames >= escape_frames_needed
                    if trailing_silence >= silence_frames_needed or adaptive_stop or escaped or speech_frames >= max_frames:
                        break
        except Exception as exc:  # no mic / PortAudio failure -> degrade, never crash the caller
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Audio capture unavailable: %s", self.last_error)
            return b""

        if cancelled() or not captured:
            return b""
        lead_keep_frames = max(0, int(240 / self.frame_ms))
        if onset_pre_roll_len > lead_keep_frames:
            drop_lead = onset_pre_roll_len - lead_keep_frames
            if drop_lead < len(captured):
                del captured[:drop_lead]
        if trailing_silence > 0:
            tail_keep_frames = max(1, int(150 / self.frame_ms))
            drop_tail = trailing_silence - min(trailing_silence, tail_keep_frames)
            if 0 < drop_tail < len(captured):
                del captured[-drop_tail:]
        combined = normalize_pcm16(np.concatenate(captured))
        pcm = combined.astype("<i2", copy=False).tobytes()
        return pcm16_to_wav(pcm, self.sample_rate)
