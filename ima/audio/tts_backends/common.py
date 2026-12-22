"""Shared TTS protocols, text/PCM playback utilities, and prosody helpers."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

log = logging.getLogger("ima.audio.tts")


def _tts_attr(name: str, default: Any) -> Any:
    """Resolve ``name`` through ``ima.audio.tts`` so test monkeypatches apply."""
    mod = sys.modules.get("ima.audio.tts")
    return getattr(mod, name, default) if mod is not None else default


def _dispatch_stream_pcm_chunks(
    chunks: Iterable[Any],
    sample_rate: int,
    stop_event: threading.Event,
    on_first_audio: Callable[[], None] | None = None,
) -> None:
    fn = _tts_attr("_stream_pcm_chunks", _stream_pcm_chunks)
    if on_first_audio is not None:
        fn(chunks, sample_rate, stop_event, on_first_audio=on_first_audio)
    else:
        fn(chunks, sample_rate, stop_event)


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


class TTSBackend(Protocol):
    name: str

    def speak(self, text: str, stop_event: threading.Event) -> None: ...
    def stop(self) -> None: ...


BackendFactory = Callable[[], "TTSBackend | None"]


def _model_dir() -> Path:
    override = os.environ.get("IMA_TTS_MODEL_DIR")
    if override:
        return Path(override)
    from ima.config import ImaSettings

    return Path(ImaSettings().data_dir) / "models"


def _split_sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT.split(text.strip()) if s.strip()]


def _to_float32_mono(samples: Any) -> Any:
    import numpy as np

    arr = np.asarray(samples)
    if arr.size == 0:
        return np.zeros(0, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    if arr.dtype == np.int16 or np.issubdtype(arr.dtype, np.signedinteger):
        return (arr.astype(np.float32) / 32768.0).copy()
    return arr.astype(np.float32, copy=False)


_first_audio_tls = threading.local()


def _wrap_first_audio(cb: Callable[[], None] | None) -> Callable[[], None] | None:
    """Wrap ``on_first_audio`` so it fires at most once and never raises into playback."""
    if cb is None:
        return None
    lock = threading.Lock()
    fired = False

    def _once() -> None:
        nonlocal fired
        with lock:
            if fired:
                return
            fired = True
        try:
            cb()
        except Exception:
            log.debug("on_first_audio callback raised", exc_info=True)

    return _once


def _stream_pcm_chunks(
    chunks: Iterable[Any],
    sample_rate: int,
    stop_event: threading.Event,
    on_first_audio: Callable[[], None] | None = None,
) -> None:
    """Stream float32/int16 PCM chunks through ONE continuous sounddevice OutputStream (<20 ms barge-in)."""
    import numpy as np
    import sounddevice as sd

    if stop_event.is_set() or sample_rate <= 0:
        return

    first_audio_cb = on_first_audio if on_first_audio is not None else getattr(_first_audio_tls, "callback", None)
    first_audio_fired = False
    block_size = max(160, int(round(sample_rate * 0.02)))  # 20 ms blocks
    fade_samples = min(block_size, max(32, int(round(sample_rate * 0.004))))  # 4 ms anti-pop fade
    stream: Any = None
    first_chunk = True
    try:
        for raw_chunk in chunks:
            if stop_event.is_set():
                break
            arr = _to_float32_mono(raw_chunk)
            if arr.size == 0:
                continue
            if stream is None:
                stream = sd.OutputStream(
                    samplerate=int(sample_rate),
                    channels=1,
                    dtype="float32",
                    blocksize=block_size,
                )
                stream.start()
            if first_chunk and arr.size > fade_samples:
                arr = arr.copy()
                arr[:fade_samples] *= np.linspace(0.0, 1.0, fade_samples, dtype=np.float32)
            first_chunk = False
            arr = np.clip(arr, -1.0, 1.0)
            for pos in range(0, arr.size, block_size):
                if stop_event.is_set():
                    if stream is not None:
                        stream.abort()
                    return
                piece = np.ascontiguousarray(arr[pos : pos + block_size], dtype=np.float32).reshape(-1, 1)
                stream.write(piece)
                if not first_audio_fired:
                    first_audio_fired = True
                    if first_audio_cb is not None:
                        try:
                            first_audio_cb()
                        except Exception:
                            log.debug("on_first_audio callback raised", exc_info=True)
        if stream is not None:
            if stop_event.is_set():
                stream.abort()
            else:
                # Tiny 4 ms tail silence avoids DAC snap on stream close
                stream.write(np.zeros((fade_samples, 1), dtype=np.float32))
                stream.stop()
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _play_pcm(samples: Any, sample_rate: int, stop_event: threading.Event) -> None:
    """Play float32/int16 samples via sounddevice, aborting within <=20 ms of ``stop_event``."""
    if stop_event.is_set() or sample_rate <= 0 or len(samples) == 0:
        return
    _dispatch_stream_pcm_chunks([samples], sample_rate, stop_event)


def _trim_pcm_silence(
    samples: Any,
    sample_rate: int,
    *,
    threshold: float = 0.008,
    keep_lead_ms: float = 15.0,
    keep_trail_ms: float = 25.0,
) -> Any:
    """Trim excess leading/trailing silence from synthesized speech without clipping short buffers."""
    import numpy as np

    arr = _to_float32_mono(samples)
    if sample_rate <= 0 or arr.size < int(sample_rate * 0.1):
        return arr

    active = np.flatnonzero(np.abs(arr) > threshold)
    if active.size == 0:
        return arr

    lead_samples = max(0, int(round(sample_rate * keep_lead_ms / 1000.0)))
    trail_samples = max(0, int(round(sample_rate * keep_trail_ms / 1000.0)))
    start = max(0, int(active[0]) - lead_samples)
    end = min(arr.size, int(active[-1]) + 1 + trail_samples)
    if start == 0 and end == arr.size:
        return arr

    trimmed = arr[start:end].copy()
    fade = min(trimmed.size // 4, max(8, int(round(sample_rate * 0.003))))
    if fade > 0:
        if start > 0:
            trimmed[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
        if end < arr.size:
            trimmed[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
    return trimmed


def _inter_chunk_gap_seconds(prev_text: str) -> float:
    """Return natural conversational pause duration after ``prev_text``."""
    cleaned = (prev_text or "").strip().rstrip("\"'”’)]")
    if not cleaned:
        return 0.02
    if cleaned.endswith("...") or cleaned.endswith("…"):
        return 0.20
    last = cleaned[-1]
    if last in ".!?":
        return 0.15
    if last in "—–;:":
        return 0.10
    if last in ",-":
        return 0.06
    return 0.02


def _edge_rate_str(speed: float, *, delta_pct: int = 0) -> str:
    pct = max(-50, min(100, int(round((float(speed) - 1.0) * 100)) + int(delta_pct)))
    return f"{pct:+d}%"


@dataclass(frozen=True)
class SpeechProsody:
    """Lightweight emotional/prosodic styling derived from a spoken sentence."""

    mood: str
    gemini_style: str
    edge_rate_delta: int
    edge_pitch: str
    kokoro_speed_mult: float


_WARNING_RE = re.compile(
    r"\b(?:warning|watch out|danger|high voltage|caution|don't touch|do not|short circuit)\b",
    re.IGNORECASE,
)
_EMPATHETIC_RE = re.compile(
    r"\b(?:sorry|oof|ugh|unfortunately|bummer|never fun|tough|tricky|failed|broken|burned|shorted|apologize|frustrating)\b",
    re.IGNORECASE,
)
_EXCITED_RE = re.compile(
    r"\b(?:awesome|nice|nailed it|whoa|bingo|perfect|clean|works|great job|love it|boom|sweet)\b",
    re.IGNORECASE,
)


def infer_speech_style(text: str) -> SpeechProsody:
    """Infer natural emotional tone and pacing cues from sentence phrasing."""
    cleaned = (text or "").strip()
    if _WARNING_RE.search(cleaned):
        return SpeechProsody(
            mood="warning",
            gemini_style="clear, steady, attentive, and caring",
            edge_rate_delta=-2,
            edge_pitch="+0Hz",
            kokoro_speed_mult=0.95,
        )
    if _EMPATHETIC_RE.search(cleaned):
        return SpeechProsody(
            mood="empathetic",
            gemini_style="warm, gentle, empathetic, and reassuring",
            edge_rate_delta=-4,
            edge_pitch="-2Hz",
            kokoro_speed_mult=0.93,
        )
    if "!" in cleaned or _EXCITED_RE.search(cleaned):
        return SpeechProsody(
            mood="excited",
            gemini_style="warm, upbeat, genuinely excited, and natural",
            edge_rate_delta=6,
            edge_pitch="+4Hz",
            kokoro_speed_mult=1.03,
        )
    if cleaned.endswith("?"):
        return SpeechProsody(
            mood="curious",
            gemini_style="warm, curious, and conversational",
            edge_rate_delta=2,
            edge_pitch="+2Hz",
            kokoro_speed_mult=0.99,
        )
    return SpeechProsody(
        mood="warm",
        gemini_style="warm, natural, friendly, and expressive like a helpful human teammate",
        edge_rate_delta=2,
        edge_pitch="+1Hz",
        kokoro_speed_mult=0.98,
    )


def _parse_pcm_sample_rate(mime_type: str | None, default: int = 24000) -> int:
    if not mime_type:
        return default
    m = re.search(r"rate=(\d+)", mime_type)
    if m:
        try:
            rate = int(m.group(1))
            if rate > 0:
                return rate
        except ValueError:
            pass
    return default
