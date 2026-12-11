"""16 kHz mono microphone capture with energy/RMS VAD endpointing."""

from __future__ import annotations

import io
import logging
import threading
import wave
from typing import Callable, Iterator

import numpy as np

log = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16000

FrameSource = Callable[[int, "threading.Event | None"], Iterator[np.ndarray]]


def pcm16_to_wav(pcm: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE, channels: int = 1) -> bytes:
    """Wrap raw little-endian int16 PCM in a canonical RIFF/WAVE container."""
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
    samples = frame.astype(np.float64) / 32768.0
    return float(np.sqrt(np.mean(samples * samples)))


def _sounddevice_frames(sample_rate: int) -> FrameSource:
    """Default frame source: blocking reads from the default input device."""

    def source(frame_len: int, cancel_event: threading.Event | None) -> Iterator[np.ndarray]:
        import sounddevice as sd  # imported lazily: absent/broken PortAudio must not break import

        with sd.InputStream(samplerate=sample_rate, channels=1, dtype="int16", blocksize=frame_len) as stream:
            while not (cancel_event is not None and cancel_event.is_set()):
                data, _overflowed = stream.read(frame_len)
                yield np.ascontiguousarray(data[:, 0])

    return source


class AudioRecorder:
    """Record one utterance and return it as 16 kHz mono 16-bit WAV bytes.

    Endpointing: capture starts at the first frame whose RMS exceeds an adaptive
    threshold (``max(energy_threshold, noise_floor * 3)``) and ends after
    ``silence_ms`` of trailing quiet, ``max_seconds``, or cancellation.

    ``record_until_silence`` returns ``b""`` when cancelled, when no speech began
    within ``no_speech_timeout_s``, or when no microphone is usable
    (see :attr:`last_error`). It is blocking: call it from a worker thread.
    """

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        *,
        frame_ms: int = 30,
        energy_threshold: float = 0.015,
        silence_ms: int = 800,
        no_speech_timeout_s: float = 6.0,
        pre_roll_ms: int = 150,
        frame_source: FrameSource | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.energy_threshold = energy_threshold
        self.silence_ms = silence_ms
        self.no_speech_timeout_s = no_speech_timeout_s
        self.pre_roll_ms = pre_roll_ms
        self.last_error: str | None = None
        self._frame_source: FrameSource = frame_source or _sounddevice_frames(sample_rate)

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

        def cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        if cancelled():
            return b""

        pre_roll: list[np.ndarray] = []
        captured: list[np.ndarray] = []
        noise_floor = 0.0
        speaking = False
        trailing_silence = 0
        seen = 0

        try:
            for frame in self._frame_source(frame_len, cancel_event):
                if cancelled():
                    return b""
                seen += 1
                level = rms_level(frame)
                threshold = max(self.energy_threshold, noise_floor * 3.0)
                loud = level >= threshold

                if not speaking:
                    if loud:
                        speaking = True
                        captured.extend(pre_roll)
                        captured.append(frame)
                        trailing_silence = 0
                    else:
                        noise_floor = level if noise_floor == 0.0 else 0.9 * noise_floor + 0.1 * level
                        pre_roll.append(frame)
                        if len(pre_roll) > pre_roll_frames:
                            pre_roll.pop(0)
                        if seen >= no_speech_frames:
                            return b""
                else:
                    captured.append(frame)
                    trailing_silence = 0 if loud else trailing_silence + 1
                    if trailing_silence >= silence_frames_needed:
                        break

                if seen >= max_frames:
                    break
        except Exception as exc:  # no mic / PortAudio failure -> degrade, never crash the caller
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Audio capture unavailable: %s", self.last_error)
            return b""

        if cancelled() or not captured:
            return b""
        pcm = np.concatenate(captured).astype("<i2", copy=False).tobytes()
        return pcm16_to_wav(pcm, self.sample_rate)
