"""Local offline TTS with instant barge-in.

Backend chain (first usable wins, failures fall through): ``kokoro-onnx`` ->
``piper-tts`` -> Windows SAPI -> silent no-op (headless CI / no audio device).

``stop()`` never blocks: it sets a per-utterance ``threading.Event`` that every
backend polls at <=20 ms granularity and fires a backend ``stop()`` hook (e.g.
``sounddevice.stop()``) so audio is cut well inside the 50 ms barge-in budget.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

log = logging.getLogger(__name__)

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


def _stream_pcm_chunks(chunks: Iterable[Any], sample_rate: int, stop_event: threading.Event) -> None:
    """Stream float32/int16 PCM chunks through ONE continuous sounddevice OutputStream (<20 ms barge-in)."""
    import numpy as np
    import sounddevice as sd

    if stop_event.is_set() or sample_rate <= 0:
        return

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
    _stream_pcm_chunks([samples], sample_rate, stop_event)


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


class GeminiTTSBackend:
    """Expressive, low-latency cloud TTS via Gemini ``streamGenerateContent`` raw PCM."""

    name = "gemini-tts"
    DEFAULT_SAMPLE_RATE = 24000

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-3.8-flash-lite-tts",
        voice: str = "Aoede",
        timeout_s: float = 20.0,
        client: Any | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        if not self._api_key:
            raise ValueError("GeminiTTSBackend requires a non-empty api_key")
        self._model = (model or "gemini-3.8-flash-lite-tts").strip()
        self._voice = (voice or "Aoede").strip()
        self._timeout_s = float(timeout_s)
        self._client = client
        self._client_lock = threading.Lock()

    def _get_client(self) -> Any:
        with self._client_lock:
            if self._client is None:
                import httpx

                self._client = httpx.Client(timeout=self._timeout_s)
            return self._client

    def stream_pcm(self, text: str, stop_event: threading.Event) -> Iterator[tuple[Any, int]]:
        """Stream decoded float32 PCM sub-chunks as SSE frames arrive."""
        import numpy as np

        if stop_event.is_set() or not (text or "").strip():
            return

        prosody = infer_speech_style(text)
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self._model}:streamGenerateContent?alt=sse"
        )
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": text,
                            "speech_metadata": {"style": prosody.gemini_style},
                        }
                    ],
                }
            ],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"voice": self._voice},
                },
            },
        }

        client = self._get_client()
        carry = b""
        sample_rate = self.DEFAULT_SAMPLE_RATE
        emitted_samples = 0

        with client.stream("POST", url, headers=headers, json=payload) as resp:
            if getattr(resp, "status_code", 0) != 200:
                body_preview = ""
                try:
                    raw = resp.read()
                    if isinstance(raw, (bytes, bytearray)):
                        body_preview = raw.decode("utf-8", errors="ignore")[:240]
                except Exception:
                    pass
                raise RuntimeError(
                    f"Gemini TTS HTTP {getattr(resp, 'status_code', '?')}: {body_preview}"
                )

            for raw_line in resp.iter_lines():
                if stop_event.is_set():
                    return
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="ignore") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                obj = json.loads(data_str)
                for cand in obj.get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        inline = part.get("inlineData")
                        if not inline or not inline.get("data"):
                            continue
                        sample_rate = _parse_pcm_sample_rate(
                            inline.get("mimeType"), default=sample_rate
                        )
                        raw_pcm = carry + base64.b64decode(inline["data"])
                        even_len = len(raw_pcm) & ~1
                        carry = raw_pcm[even_len:]
                        if even_len == 0:
                            continue
                        i16 = np.frombuffer(raw_pcm[:even_len], dtype="<i2")
                        f32 = (i16.astype(np.float32) / 32768.0).copy()
                        if f32.size > 0:
                            emitted_samples += f32.size
                            yield f32, sample_rate

        if emitted_samples == 0 and not stop_event.is_set():
            raise RuntimeError("Gemini TTS stream produced no audio samples")

    def synthesize_pcm(self, text: str, stop_event: threading.Event) -> tuple[Any, int] | None:
        import numpy as np

        if stop_event.is_set() or not (text or "").strip():
            return None
        chunks: list[Any] = []
        rate = self.DEFAULT_SAMPLE_RATE
        for samples, sr in self.stream_pcm(text, stop_event):
            if stop_event.is_set():
                return None
            rate = int(sr)
            chunks.append(samples)
        if not chunks or stop_event.is_set():
            return None
        if len(chunks) == 1:
            return chunks[0], rate
        return np.concatenate(chunks), rate

    def speak(self, text: str, stop_event: threading.Event) -> None:
        if stop_event.is_set() or not (text or "").strip():
            return

        gen = self.stream_pcm(text, stop_event)
        try:
            first_pair = next(gen, None)
        except StopIteration:
            return
        if first_pair is None or stop_event.is_set():
            return

        first_samples, first_rate = first_pair

        def _iter_same_rate() -> Iterator[Any]:
            yield first_samples
            for sub_samples, _sr in gen:
                if stop_event.is_set():
                    break
                yield sub_samples

        _stream_pcm_chunks(_iter_same_rate(), first_rate, stop_event)

    def stop(self) -> None:
        _sd_stop()


class EdgeNeuralBackend:
    """Natural neural voice via Microsoft Edge TTS + in-memory miniaudio decode."""

    name = "edge"

    def __init__(self, voice: str = "en-US-AvaMultilingualNeural", speed: float = 1.0) -> None:
        import edge_tts  # noqa: F401
        import miniaudio  # noqa: F401

        self._voice = (voice or "en-US-AvaMultilingualNeural").strip() or "en-US-AvaMultilingualNeural"
        self._speed = max(0.5, min(2.0, float(speed)))

    async def _synth_mp3(self, text: str, stop_event: threading.Event) -> bytes:
        import edge_tts

        prosody = infer_speech_style(text)
        rate = _edge_rate_str(self._speed, delta_pct=prosody.edge_rate_delta)
        try:
            sig = inspect.signature(edge_tts.Communicate)
            accepts_pitch = "pitch" in sig.parameters
        except (TypeError, ValueError):
            accepts_pitch = False
        if accepts_pitch:
            comm = edge_tts.Communicate(
                text,
                voice=self._voice,
                rate=rate,
                pitch=prosody.edge_pitch,
            )
        else:
            comm = edge_tts.Communicate(text, voice=self._voice, rate=rate)
        buf = bytearray()
        async for msg in comm.stream():
            if stop_event.is_set():
                return b""
            if msg.get("type") == "audio":
                buf.extend(msg.get("data") or b"")
        return bytes(buf)

    def synthesize_pcm(
        self,
        text: str,
        stop_event: threading.Event,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[Any, int] | None:
        import miniaudio
        import numpy as np

        if stop_event.is_set() or not text.strip():
            return None
        if loop is not None:
            mp3_bytes = loop.run_until_complete(self._synth_mp3(text, stop_event))
        else:
            mp3_bytes = asyncio.run(self._synth_mp3(text, stop_event))
        if stop_event.is_set() or not mp3_bytes:
            return None
        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=1,
            sample_rate=24000,
        )
        pcm = np.asarray(decoded.samples, dtype=np.float32)
        return pcm, int(decoded.sample_rate)

    def speak(self, text: str, stop_event: threading.Event) -> None:
        import numpy as np

        if stop_event.is_set() or not text.strip():
            return
        sentences = _split_sentences(text)
        if len(text) <= 90 or len(sentences) <= 1:
            synthesized = self.synthesize_pcm(text, stop_event)
            if stop_event.is_set() or synthesized is None:
                return
            pcm, rate = synthesized
            _stream_pcm_chunks([pcm], rate, stop_event)
            return

        # Pre-synthesize upcoming sentences concurrently while speaking sentence 1.
        q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=3)

        def _put(item: tuple[str, Any]) -> None:
            while not stop_event.is_set():
                try:
                    q.put(item, timeout=0.05)
                    return
                except queue.Full:
                    continue

        def _producer() -> None:
            loop = asyncio.new_event_loop()
            try:
                for idx, sent in enumerate(sentences):
                    if stop_event.is_set():
                        break
                    res = self.synthesize_pcm(sent, stop_event, loop=loop)
                    if stop_event.is_set() or res is None:
                        break
                    samples, rate = res
                    trimmed = _trim_pcm_silence(samples, rate)
                    if len(trimmed) == 0:
                        continue
                    if idx > 0:
                        gap_s = _inter_chunk_gap_seconds(sentences[idx - 1])
                        _put(("pcm", np.zeros(max(1, int(round(rate * gap_s))), dtype=np.float32), rate))
                    _put(("pcm", trimmed, rate))
            except Exception as exc:
                _put(("err", exc))
            finally:
                try:
                    loop.close()
                finally:
                    _put(("done", None))

        prod = threading.Thread(target=_producer, name="ima-edge-pre", daemon=True)
        prod.start()

        sample_rate = 24000
        first_item: Any = None
        while not stop_event.is_set():
            try:
                item = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if item[0] == "done":
                prod.join(timeout=1.0)
                return
            if item[0] == "err":
                prod.join(timeout=1.0)
                raise item[1]
            first_item = item[1]
            sample_rate = int(item[2])
            break

        def _iter_chunks():
            if first_item is not None:
                yield first_item
            while not stop_event.is_set():
                try:
                    item = q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if item[0] == "done":
                    break
                if item[0] == "err":
                    raise item[1]
                yield item[1]

        try:
            if not stop_event.is_set() and first_item is not None:
                _stream_pcm_chunks(_iter_chunks(), sample_rate, stop_event)
        finally:
            prod.join(timeout=1.0)

    def stop(self) -> None:
        _sd_stop()


_KOKORO_MOOD_BLEND: dict[str, tuple[str, float]] = {
    "excited": ("af_bella", 0.40),
    "empathetic": ("af_nicole", 0.45),
    "curious": ("af_sky", 0.35),
    "warning": ("af_sarah", 0.30),
    "warm": ("af_bella", 0.25),
}

_KOKORO_DASH_RE = re.compile(r"\s*(?:—|–|--)\s*")
_KOKORO_ELLIPSIS_RE = re.compile(r"\s*(?:\.{3}|…)\s*")
_KOKORO_MULTISPACE_RE = re.compile(r"\s{2,}")


def _prepare_kokoro_text(text: str) -> str:
    """Shape punctuation into clean breath cues for Kokoro's phonemizer."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    cleaned = _KOKORO_DASH_RE.sub(", ", cleaned)
    cleaned = _KOKORO_ELLIPSIS_RE.sub("... ", cleaned)
    cleaned = re.sub(r"([,.!?])\s*,+", r"\1", cleaned)
    cleaned = _KOKORO_MULTISPACE_RE.sub(" ", cleaned).strip()
    return cleaned.strip(" ,") if cleaned.strip(" ,") else cleaned


class KokoroBackend:
    name = "kokoro"

    def __init__(self, model_path: Path, voices_path: Path, voice: str = "af_heart", speed: float = 1.0) -> None:
        from kokoro_onnx import Kokoro

        self._engine = Kokoro(str(model_path), str(voices_path))
        self._voice = (voice or "af_heart").strip() or "af_heart"
        self._speed = max(0.5, min(2.0, float(speed)))
        self._mood_vectors: dict[str, Any] = {}
        try:
            self._supports_pause_args = "clause_pause" in inspect.signature(self._engine.create).parameters
        except (TypeError, ValueError):
            self._supports_pause_args = False

    def _voice_for_mood(self, mood: str) -> Any:
        mood_vectors = getattr(self, "_mood_vectors", None)
        if mood_vectors is None:
            mood_vectors = {}
            self._mood_vectors = mood_vectors
        if mood in mood_vectors:
            return mood_vectors[mood]

        get_style = getattr(self._engine, "get_voice_style", None)
        blend_spec = _KOKORO_MOOD_BLEND.get(mood)
        if not callable(get_style) or blend_spec is None:
            mood_vectors[mood] = self._voice
            return self._voice

        secondary, weight = blend_spec
        try:
            base_vec = get_style(self._voice)
            if secondary == self._voice or weight <= 0.0:
                mood_vectors[mood] = base_vec
                return base_vec
            sec_vec = get_style(secondary)
            blended = (1.0 - weight) * base_vec + weight * sec_vec
            mood_vectors[mood] = blended
            return blended
        except Exception:
            mood_vectors[mood] = self._voice
            return self._voice

    @staticmethod
    def _pause_kwargs(prosody: SpeechProsody) -> dict[str, Any]:
        if prosody.mood in ("empathetic", "warning"):
            return {"trim": True, "sentence_pause": 0.26, "clause_pause": 0.14}
        if prosody.mood == "excited":
            return {"trim": True, "sentence_pause": 0.18, "clause_pause": 0.09}
        return {"trim": True, "sentence_pause": 0.22, "clause_pause": 0.12}

    def _create_samples(self, sentence: str) -> tuple[Any, int]:
        prosody = infer_speech_style(sentence)
        spoken_text = _prepare_kokoro_text(sentence) or sentence
        eff_speed = max(0.5, min(2.0, self._speed * prosody.kokoro_speed_mult))
        voice_arg = self._voice_for_mood(prosody.mood)
        extra = self._pause_kwargs(prosody) if getattr(self, "_supports_pause_args", False) else {}
        try:
            return self._engine.create(spoken_text, voice=voice_arg, speed=eff_speed, lang="en-us", **extra)
        except Exception as first_exc:
            fallback_voices: list[str] = ["af_heart"]
            try:
                available = list(self._engine.get_voices())
                if available:
                    fallback_voices.append(str(available[0]))
            except Exception:
                pass
            for candidate in fallback_voices:
                if candidate == self._voice:
                    continue
                try:
                    samples_rate = self._engine.create(spoken_text, voice=candidate, speed=eff_speed, lang="en-us", **extra)
                    log.warning("Kokoro voice %r unavailable (%s); fell back to %r", self._voice, first_exc, candidate)
                    self._voice = candidate
                    self._mood_vectors.clear()
                    return samples_rate
                except Exception:
                    continue
            raise

    def synthesize_pcm(self, text: str, stop_event: threading.Event) -> tuple[Any, int] | None:
        if stop_event.is_set() or not text.strip():
            return None
        return self._create_samples(text)

    def speak(self, text: str, stop_event: threading.Event) -> None:
        import numpy as np

        sentences = _split_sentences(text)
        if not sentences or stop_event.is_set():
            return
        if len(sentences) == 1:
            samples, rate = self._create_samples(sentences[0])
            _stream_pcm_chunks([samples], rate, stop_event)
            return

        # Pre-synthesize upcoming sentences while playing the active sentence so gaps stay natural (~110 ms)
        first_samples, rate = self._create_samples(sentences[0])
        if stop_event.is_set():
            return

        q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=3)
        q.put(("pcm", first_samples))

        def _producer() -> None:
            try:
                gap = np.zeros(max(1, int(round(rate * 0.11))), dtype=np.float32)
                for sent in sentences[1:]:
                    if stop_event.is_set():
                        break
                    s, _ = self._create_samples(sent)
                    if stop_event.is_set():
                        break
                    q.put(("pcm", gap))
                    q.put(("pcm", s))
            except Exception as exc:
                q.put(("err", exc))
            finally:
                q.put(("done", None))

        prod = threading.Thread(target=_producer, name="ima-kokoro-pre", daemon=True)
        prod.start()

        def _iter_chunks():
            while not stop_event.is_set():
                try:
                    kind, val = q.get(timeout=0.05)
                except queue.Empty:
                    continue
                if kind == "done":
                    break
                if kind == "err":
                    raise val
                yield val

        try:
            _stream_pcm_chunks(_iter_chunks(), rate, stop_event)
        finally:
            prod.join(timeout=1.0)

    def stop(self) -> None:
        _sd_stop()


class PiperBackend:
    name = "piper"

    def __init__(self, model_path: Path) -> None:
        from piper import PiperVoice

        self._voice = PiperVoice.load(str(model_path))
        self._rate = int(self._voice.config.sample_rate)

    def speak(self, text: str, stop_event: threading.Event) -> None:
        import numpy as np

        voice = self._voice
        if hasattr(voice, "synthesize_stream_raw"):  # piper-tts 1.2.x
            for raw in voice.synthesize_stream_raw(text):
                if stop_event.is_set():
                    return
                _play_pcm(np.frombuffer(raw, dtype=np.int16), self._rate, stop_event)
            return
        for chunk in voice.synthesize(text):  # piper-tts >= 1.3
            if stop_event.is_set():
                return
            pcm = np.frombuffer(chunk.audio_int16_bytes, dtype=np.int16)
            _play_pcm(pcm, int(getattr(chunk, "sample_rate", self._rate)), stop_event)

    def stop(self) -> None:
        _sd_stop()


_FEMALE_SAPI_MARKERS = ("zira", "aria", "jenny", "hazel", "susan", "female")


def _pick_female_sapi_voice(voice_obj: Any) -> bool:
    """Select an English female SAPI5 voice when available."""
    try:
        tokens = voice_obj.GetVoices()
        count = int(getattr(tokens, "Count", len(tokens)))
    except Exception:
        return False
    for idx in range(count):
        try:
            token = tokens.Item(idx) if hasattr(tokens, "Item") else tokens[idx]
            desc = str(token.GetDescription()).lower()
        except Exception:
            continue
        if any(marker in desc for marker in _FEMALE_SAPI_MARKERS):
            try:
                voice_obj.Voice = token
                return True
            except Exception:
                return False
    return False


class SapiBackend:
    """Windows built-in SAPI5 voice. COM objects are thread-bound, so the voice is
    created, polled and purged on the same worker thread that speaks."""

    name = "sapi"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("SAPI requires Windows")
        import pythoncom  # noqa: F401
        import win32com.client  # noqa: F401

    def speak(self, text: str, stop_event: threading.Event) -> None:
        import pythoncom
        import win32com.client

        hr = pythoncom.CoInitialize()
        should_uninit = hr in (0, 1)  # S_OK or S_FALSE; skip on RPC_E_CHANGED_MODE
        voice = None
        try:
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            _pick_female_sapi_voice(voice)
            voice.Speak(text, 1)  # SVSFlagsAsync
            while not voice.WaitUntilDone(20):
                if stop_event.is_set():
                    voice.Speak("", 3)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak
                    return
        finally:
            voice = None
            if should_uninit:
                pythoncom.CoUninitialize()

    def stop(self) -> None:
        pass  # purge happens on the speaking thread within one 20 ms poll


def _sd_stop() -> None:
    try:
        import sounddevice as sd

        sd.stop()
    except Exception:
        pass


class PocketTTSBackend:
    """Generative, low-latency streaming CPU TTS via Kyutai ``pocket-tts``."""

    name = "pocket-tts"
    DEFAULT_SAMPLE_RATE = 24000

    def __init__(self, voice: str = "alba", *, model: Any | None = None) -> None:
        if model is None:
            from pocket_tts import TTSModel

            self._model = TTSModel.load_model()
        else:
            self._model = model
        self._voice = (voice or "alba").strip() or "alba"
        self._sample_rate = int(getattr(self._model, "sample_rate", self.DEFAULT_SAMPLE_RATE) or self.DEFAULT_SAMPLE_RATE)
        self._synth_lock = threading.Lock()
        try:
            self._voice_state = self._model.get_state_for_audio_prompt(self._voice)
        except Exception as exc:
            if self._voice == "alba":
                raise
            log.warning("Pocket TTS voice %r unavailable (%s); falling back to 'alba'", self._voice, exc)
            self._voice = "alba"
            self._voice_state = self._model.get_state_for_audio_prompt("alba")

    def stream_pcm(self, text: str, stop_event: threading.Event) -> Iterator[tuple[Any, int]]:
        """Yield float32 PCM chunks directly from ``generate_audio_stream``."""
        import numpy as np

        cleaned = (text or "").strip()
        if stop_event.is_set() or not cleaned:
            return

        with self._synth_lock:
            for chunk in self._model.generate_audio_stream(self._voice_state, cleaned):
                if stop_event.is_set():
                    return
                raw = chunk.detach().cpu().numpy() if hasattr(chunk, "detach") else np.asarray(chunk)
                arr = _to_float32_mono(raw)
                if arr.size > 0:
                    yield arr, self._sample_rate

    def synthesize_pcm(self, text: str, stop_event: threading.Event) -> tuple[Any, int] | None:
        import numpy as np

        if stop_event.is_set() or not (text or "").strip():
            return None
        chunks: list[Any] = []
        for samples, _sr in self.stream_pcm(text, stop_event):
            if stop_event.is_set():
                return None
            chunks.append(samples)
        if not chunks or stop_event.is_set():
            return None
        if len(chunks) == 1:
            return chunks[0], self._sample_rate
        return np.concatenate(chunks), self._sample_rate

    def speak(self, text: str, stop_event: threading.Event) -> None:
        if stop_event.is_set() or not (text or "").strip():
            return
        gen = self.stream_pcm(text, stop_event)
        first_pair = next(gen, None)
        if first_pair is None or stop_event.is_set():
            return
        first_samples, first_rate = first_pair

        def _iter_same_rate() -> Iterator[Any]:
            yield first_samples
            for sub_samples, _sr in gen:
                if stop_event.is_set():
                    break
                yield sub_samples

        _stream_pcm_chunks(_iter_same_rate(), first_rate, stop_event)

    def stop(self) -> None:
        _sd_stop()


def _pocket_factory(*, voice: str = "alba") -> TTSBackend | None:
    return PocketTTSBackend(voice=voice)


def _gemini_tts_factory(
    *,
    api_key: str,
    model: str = "gemini-3.8-flash-lite-tts",
    voice: str = "Aoede",
) -> TTSBackend | None:
    cleaned = (api_key or "").strip()
    if not cleaned:
        return None
    return GeminiTTSBackend(cleaned, model=model, voice=voice)


def _edge_factory(*, voice: str = "en-US-AvaMultilingualNeural", speed: float = 1.0) -> TTSBackend | None:
    return EdgeNeuralBackend(voice=voice, speed=speed)


def _kokoro_factory(
    *,
    model_dir: Path | None = None,
    voice: str = "af_heart",
    speed: float = 1.0,
) -> TTSBackend | None:
    root = model_dir if model_dir is not None else _model_dir()
    if not root.is_dir():
        return None
    preferred_model = root / "kokoro-v1.0.onnx"
    if preferred_model.is_file():
        model_path = preferred_model
    else:
        models = sorted(root.glob("kokoro*.onnx"))
        if not models:
            return None
        model_path = models[-1]

    preferred_voices = root / "voices-v1.0.bin"
    if preferred_voices.is_file():
        voices_path = preferred_voices
    else:
        voices = sorted([*root.glob("voices*.bin"), *root.glob("voices*.json")])
        if not voices:
            return None
        voices_path = voices[-1]

    return KokoroBackend(model_path, voices_path, voice=voice, speed=speed)


def _piper_factory(*, model_dir: Path | None = None) -> TTSBackend | None:
    root = (model_dir if model_dir is not None else _model_dir()) / "piper"
    models = sorted(root.glob("*.onnx")) if root.is_dir() else []
    return PiperBackend(models[0]) if models else None


def _sapi_factory() -> TTSBackend | None:
    return SapiBackend()


class SpeechStream:
    """Real-time progressive speech handle bound to a single ``LocalTTS`` utterance."""

    def __init__(self, tts: "LocalTTS", event: threading.Event, *, active: bool = True) -> None:
        self._tts = tts
        self._event = event
        self._active = active
        self._text_queue: queue.Queue[str | None] = queue.Queue()
        self._closed = not active
        self._state_lock = threading.Lock()
        self._waited = False

    def push(self, text: str) -> None:
        """Enqueue a clean prose chunk for immediate pipelined synthesis and playback."""
        cleaned = (text or "").strip()
        if not self._active or not cleaned or self._event.is_set():
            return
        with self._state_lock:
            if self._closed:
                return
        self._text_queue.put(cleaned)

    def finish(self) -> None:
        """Signal that no more text chunks will be pushed; playback drains cleanly."""
        if not self._active:
            return
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._text_queue.put(None)

    def abort(self) -> None:
        """Immediately stop active audio playback and discard queued text."""
        if not self._active:
            return
        with self._state_lock:
            self._closed = True
        self._event.set()
        self._tts._stop_event_if_current(self._event)
        self._text_queue.put(None)

    async def wait(self) -> None:
        """Await stream completion or barge-in cancellation."""
        if not self._active:
            return
        try:
            await asyncio.to_thread(self._tts._run_stream_blocking, self)
        except asyncio.CancelledError:
            self.abort()
            raise
        finally:
            with self._state_lock:
                already_waited = self._waited
                self._waited = True
            if not already_waited:
                self._tts._finish_utterance(self._event)


class LocalTTS:
    """Speak already-filtered prose; ``stop()`` is the instant barge-in switch."""

    def __init__(
        self,
        enabled: bool = True,
        backends: Sequence[TTSBackend | BackendFactory] | None = None,
        *,
        voice: str = "af_heart",
        pocket_voice: str = "alba",
        edge_voice: str = "en-US-AvaMultilingualNeural",
        speed: float = 1.0,
        model_dir: Path | None = None,
        provider: str = "auto",
        allow_cloud_tts: bool = True,
        egress_policy: Any | None = None,
        gemini_api_key: str = "",
        gemini_tts_model: str = "gemini-3.8-flash-lite-tts",
        gemini_tts_voice: str = "Aoede",
    ) -> None:
        self.enabled = enabled
        self._voice = voice
        self._pocket_voice = pocket_voice
        self._edge_voice = edge_voice
        self._speed = speed
        self._model_dir = model_dir
        self._provider = provider
        self._allow_cloud_tts = bool(allow_cloud_tts)
        self._egress_policy = egress_policy
        self._gemini_api_key = (gemini_api_key or "").strip()
        self._gemini_tts_model = (gemini_tts_model or "gemini-3.8-flash-lite-tts").strip()
        self._gemini_tts_voice = (gemini_tts_voice or "Aoede").strip()
        self._custom_backends = backends is not None
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._current_event: threading.Event | None = None
        self._active_backend: TTSBackend | None = None
        self._speaking = 0
        self._dead: set[int] = set()
        self._prewarm_started = False
        self._name = "unresolved"
        if backends is not None:
            self._chain: list[TTSBackend | BackendFactory] = list(backends)
        else:
            self._chain = self._build_default_chain()

    def _cloud_tts_permitted(self) -> bool:
        if (self._provider or "auto").strip().lower() == "local":
            return False
        if not self._allow_cloud_tts:
            return False
        if self._egress_policy is not None and hasattr(self._egress_policy, "can_use_cloud_tts"):
            return bool(self._egress_policy.can_use_cloud_tts())
        return True

    def _build_default_chain(self) -> list[TTSBackend | BackendFactory]:
        provider_norm = (self._provider or "auto").strip().lower()
        cloud_ok = self._cloud_tts_permitted()

        voice = self._voice
        pocket_voice = self._pocket_voice
        speed = self._speed
        model_dir = self._model_dir
        edge_voice = self._edge_voice
        api_key = self._gemini_api_key
        g_model = self._gemini_tts_model
        g_voice = self._gemini_tts_voice

        pocket_fn: BackendFactory = lambda: _pocket_factory(voice=pocket_voice)
        kokoro_fn: BackendFactory = lambda: _kokoro_factory(model_dir=model_dir, voice=voice, speed=speed)
        edge_fn: BackendFactory = lambda: _edge_factory(voice=edge_voice, speed=speed)
        gemini_fn: BackendFactory = lambda: _gemini_tts_factory(api_key=api_key, model=g_model, voice=g_voice)
        piper_fn: BackendFactory = lambda: _piper_factory(model_dir=model_dir)

        chain: list[TTSBackend | BackendFactory] = []
        if provider_norm == "gemini" and cloud_ok and api_key:
            chain.extend([gemini_fn, pocket_fn, kokoro_fn, edge_fn])
        elif provider_norm == "edge" and cloud_ok:
            chain.extend([edge_fn, pocket_fn, kokoro_fn])
        elif provider_norm == "kokoro":
            chain.extend([kokoro_fn, pocket_fn])
            if cloud_ok:
                chain.append(edge_fn)
        elif provider_norm == "local" or not cloud_ok:
            chain.extend([pocket_fn, kokoro_fn])
        else:
            # Default ("auto" / "pocket"): expressive streaming CPU Pocket TTS first
            # (0 GPU, 0 API quota), falling back to Kokoro -> Edge -> Piper -> SAPI.
            chain.extend([pocket_fn, kokoro_fn])
            if cloud_ok:
                chain.append(edge_fn)

        chain.extend([piper_fn, _sapi_factory])
        return chain

    def set_allow_cloud_tts(self, allow: bool) -> None:
        """Enable or disable cloud TTS backend dynamically when using the default chain."""
        self._allow_cloud_tts = bool(allow)
        self._refresh_chain_if_default()

    def set_egress_policy(self, policy: Any | None) -> None:
        """Apply an updated EgressPolicy dynamically when using the default chain."""
        self._egress_policy = policy
        self._refresh_chain_if_default()

    def configure_voice(
        self,
        *,
        provider: str | None = None,
        pocket_voice: str | None = None,
        voice: str | None = None,
    ) -> None:
        """Update TTS provider or voice live and refresh the default backend chain."""
        changed = False
        if provider is not None:
            norm_provider = provider.strip() or "auto"
            if norm_provider != self._provider:
                self._provider = norm_provider
                changed = True
        if pocket_voice is not None:
            norm_pocket = pocket_voice.strip() or "alba"
            if norm_pocket != self._pocket_voice:
                self._pocket_voice = norm_pocket
                changed = True
        if voice is not None:
            norm_voice = voice.strip() or "af_heart"
            if norm_voice != self._voice:
                self._voice = norm_voice
                changed = True
        if changed:
            self.stop()
            self._refresh_chain_if_default()

    def _refresh_chain_if_default(self) -> None:
        if self._custom_backends:
            return
        if not self._cloud_tts_permitted():
            self.stop()
        with self._lock:
            self._chain = self._build_default_chain()
            self._dead.clear()
            self._active_backend = None
            self._prewarm_started = False
            self._name = "unresolved"

    def prewarm(self) -> None:
        """Warm up the primary TTS backend in the background so first speech starts fast."""
        if not self.enabled or self._custom_backends:
            return
        with self._lock:
            if self._prewarm_started:
                return
            self._prewarm_started = True

        def _warm() -> None:
            try:
                resolved = self._next_backend(0)
                if resolved is not None:
                    log.debug("Pre-warmed TTS backend: %s", resolved[1].name)
            except Exception as exc:
                log.debug("TTS prewarm skipped/failed cleanly: %s", exc)

        threading.Thread(target=_warm, name="ima-tts-prewarm", daemon=True).start()

    # ------------------------------------------------------------------ public
    @property
    def backend_name(self) -> str:
        return self._name

    @property
    def is_speaking(self) -> bool:
        return self._speaking > 0

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.stop()

    def open_stream(self) -> SpeechStream:
        """Open a progressive speech stream (cancelling any currently speaking utterance)."""
        if not self.enabled:
            ev = threading.Event()
            ev.set()
            return SpeechStream(self, ev, active=False)
        event = threading.Event()
        with self._lock:
            previous, hook = self._current_event, self._hook_if_speaking()
            self._current_event = event
            self._speaking += 1
        if previous is not None:
            previous.set()
            if hook:
                hook()
        return SpeechStream(self, event, active=True)

    async def speak(self, text: str) -> None:
        """Speak ``text`` (interrupting any current utterance); returns when done or stopped."""
        if not self.enabled or not text or not text.strip():
            return
        event = threading.Event()
        with self._lock:
            previous, hook = self._current_event, self._hook_if_speaking()
            self._current_event = event
            self._speaking += 1
        if previous is not None:
            previous.set()
            if hook:
                hook()
        try:
            await asyncio.to_thread(self._speak_blocking, text.strip(), event)
        except asyncio.CancelledError:
            event.set()
            with self._lock:
                hook = self._active_backend.stop if self._active_backend is not None else None
            if hook is not None:
                hook()
            raise
        finally:
            self._finish_utterance(event)

    def stop(self) -> None:
        """Instant barge-in (Esc / orb tap / F12 / 'Hey IMA'). Safe from any thread."""
        with self._lock:
            event, hook = self._current_event, self._hook_if_speaking()
        if event is not None:
            event.set()
            if hook:
                hook()

    # ------------------------------------------------------------------ internals
    def _finish_utterance(self, event: threading.Event) -> None:
        with self._lock:
            self._speaking = max(0, self._speaking - 1)
            if self._current_event is event:
                self._current_event = None

    def _stop_event_if_current(self, event: threading.Event) -> None:
        with self._lock:
            hook = self._active_backend.stop if self._active_backend is not None and self._current_event is event else None
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    def _hook_if_speaking(self) -> Callable[[], None] | None:
        backend = self._active_backend
        return backend.stop if backend is not None and self._speaking > 0 else None

    def _next_backend(self, start_index: int = 0) -> tuple[int, TTSBackend] | None:
        for index in range(start_index, len(self._chain)):
            with self._lock:
                if index in self._dead:
                    continue
                backend = self._resolve(index)
                if backend is None:
                    self._dead.add(index)
                    continue
                self._active_backend = backend
                self._name = backend.name
                return index, backend
        with self._lock:
            self._active_backend = None
            self._name = "none"
        return None

    def _resolve(self, index: int) -> TTSBackend | None:
        item = self._chain[index]
        if hasattr(item, "speak"):
            return item  # type: ignore[return-value]
        try:
            backend = item()  # type: ignore[operator]
        except Exception as exc:
            log.info("TTS backend factory %r unavailable: %s", getattr(item, "__name__", item), exc)
            return None
        if backend is not None:
            self._chain[index] = backend  # cache the loaded engine
        return backend

    @staticmethod
    def _poll_text_chunk(q: queue.Queue[str | None], event: threading.Event) -> str | None:
        while not event.is_set():
            try:
                return q.get(timeout=0.05)
            except queue.Empty:
                continue
        return None

    @staticmethod
    def _synthesize_with_backend(
        backend: TTSBackend,
        text: str,
        event: threading.Event,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[Any, int] | None:
        synth = getattr(backend, "synthesize_pcm")
        try:
            sig = inspect.signature(synth)
            accepts_loop = "loop" in sig.parameters
        except (TypeError, ValueError):
            accepts_loop = False
        if accepts_loop:
            return synth(text, event, loop=loop)
        return synth(text, event)

    def _run_stream_blocking(self, stream: SpeechStream) -> None:
        import numpy as np

        event = stream._event
        with self._play_lock:
            first_chunk = self._poll_text_chunk(stream._text_queue, event)
            if first_chunk is None or event.is_set():
                return

            first_resolved = self._next_backend(0)
            if first_resolved is None:
                return
            idx, backend = first_resolved

            has_stream_pcm = callable(getattr(backend, "stream_pcm", None))
            has_synth_pcm = callable(getattr(backend, "synthesize_pcm", None))
            if has_stream_pcm or has_synth_pcm:
                pcm_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=16)

                def _put_pcm(item: tuple[Any, ...], *, ignore_event: bool = False) -> bool:
                    while ignore_event or not event.is_set():
                        try:
                            pcm_queue.put(item, timeout=0.05)
                            return True
                        except queue.Full:
                            if ignore_event and event.is_set():
                                return False
                            continue
                    return False

                def _producer() -> None:
                    loop = asyncio.new_event_loop()
                    cur_idx, cur_backend = idx, backend
                    pending_text: str | None = first_chunk
                    try:
                        while not event.is_set():
                            if pending_text is not None:
                                chunk_text = pending_text
                                pending_text = None
                            else:
                                nxt_chunk = self._poll_text_chunk(stream._text_queue, event)
                                if nxt_chunk is None or event.is_set():
                                    break
                                chunk_text = nxt_chunk

                            while not event.is_set():
                                if callable(getattr(cur_backend, "stream_pcm", None)):
                                    yielded_any = False
                                    try:
                                        for sub_samples, rate in cur_backend.stream_pcm(chunk_text, event):
                                            if event.is_set():
                                                break
                                            arr = _to_float32_mono(sub_samples)
                                            if arr.size == 0:
                                                continue
                                            is_first = not yielded_any
                                            yielded_any = True
                                            _put_pcm(("pcm_sub", arr, int(rate), chunk_text, is_first))
                                        break
                                    except Exception:
                                        if yielded_any:
                                            log.exception(
                                                "TTS backend %s failed mid-sentence; continuing to next backend",
                                                cur_backend.name,
                                            )
                                            nxt_backend = self._next_backend(cur_idx + 1)
                                            if nxt_backend is not None:
                                                cur_idx, cur_backend = nxt_backend
                                            break
                                        log.exception("TTS backend %s failed during stream; trying next", cur_backend.name)
                                        nxt_backend = self._next_backend(cur_idx + 1)
                                        if nxt_backend is None:
                                            return
                                        cur_idx, cur_backend = nxt_backend
                                elif callable(getattr(cur_backend, "synthesize_pcm", None)):
                                    try:
                                        res = self._synthesize_with_backend(cur_backend, chunk_text, event, loop)
                                        if res is not None and not event.is_set():
                                            samples, rate = res
                                            trimmed = _trim_pcm_silence(samples, int(rate))
                                            if len(trimmed) > 0:
                                                _put_pcm(("pcm", trimmed, int(rate), chunk_text))
                                        break
                                    except Exception:
                                        log.exception("TTS backend %s failed during stream; trying next", cur_backend.name)
                                        nxt_backend = self._next_backend(cur_idx + 1)
                                        if nxt_backend is None:
                                            return
                                        cur_idx, cur_backend = nxt_backend
                                else:
                                    _put_pcm(("direct", cur_idx, cur_backend, chunk_text))
                                    break
                    finally:
                        try:
                            loop.close()
                        finally:
                            _put_pcm(("done",), ignore_event=True)

                prod = threading.Thread(target=_producer, name="ima-tts-stream-pre", daemon=True)
                prod.start()

                pending_item: tuple[Any, ...] | None = None
                try:
                    while not event.is_set():
                        if pending_item is not None:
                            item = pending_item
                            pending_item = None
                        else:
                            try:
                                item = pcm_queue.get(timeout=0.05)
                            except queue.Empty:
                                if not prod.is_alive() and pcm_queue.empty():
                                    break
                                continue

                        kind = item[0]
                        if kind == "done":
                            break
                        if kind == "direct":
                            d_idx, d_backend, d_text = int(item[1]), item[2], str(item[3])
                            while not event.is_set():
                                try:
                                    d_backend.speak(d_text, event)
                                    break
                                except Exception:
                                    log.exception("TTS backend %s failed; trying next", d_backend.name)
                                    nxt = self._next_backend(d_idx + 1)
                                    if nxt is None:
                                        break
                                    d_idx, d_backend = nxt
                            continue

                        if kind in ("pcm", "pcm_sub"):
                            target_rate = int(item[2])
                            first_pcm = item[1]
                            first_text = str(item[3])

                            def _iter_same_rate():
                                nonlocal pending_item
                                yield first_pcm
                                last_text = first_text
                                while not event.is_set():
                                    try:
                                        nxt_item = pcm_queue.get(timeout=0.05)
                                    except queue.Empty:
                                        if not prod.is_alive() and pcm_queue.empty():
                                            break
                                        continue
                                    nxt_kind = nxt_item[0]
                                    if nxt_kind not in ("pcm", "pcm_sub") or int(nxt_item[2]) != target_rate:
                                        pending_item = nxt_item
                                        break
                                    needs_gap = nxt_kind == "pcm" or (nxt_kind == "pcm_sub" and bool(nxt_item[4]))
                                    if needs_gap:
                                        gap_s = _inter_chunk_gap_seconds(last_text)
                                        yield np.zeros(max(1, int(round(target_rate * gap_s))), dtype=np.float32)
                                        last_text = str(nxt_item[3])
                                    yield nxt_item[1]

                            _stream_pcm_chunks(_iter_same_rate(), target_rate, event)
                finally:
                    prod.join(timeout=1.0)
                return

            # Fallback for non-PCM backends (Piper, SAPI, test fakes)
            cur_idx, cur_backend = idx, backend
            chunk_text: str | None = first_chunk
            while chunk_text is not None and not event.is_set():
                while not event.is_set():
                    try:
                        cur_backend.speak(chunk_text, event)
                        break
                    except Exception:
                        log.exception("TTS backend %s failed; trying next", cur_backend.name)
                        nxt = self._next_backend(cur_idx + 1)
                        if nxt is None:
                            return
                        cur_idx, cur_backend = nxt
                chunk_text = self._poll_text_chunk(stream._text_queue, event)

    def _speak_blocking(self, text: str, event: threading.Event) -> None:
        with self._play_lock:
            for index in range(len(self._chain)):
                if event.is_set():
                    return
                with self._lock:
                    if index in self._dead:
                        continue
                    backend = self._resolve(index)
                    if backend is None:
                        self._dead.add(index)
                        continue
                    self._active_backend = backend
                    self._name = backend.name
                try:
                    backend.speak(text, event)
                    return
                except Exception:
                    log.exception("TTS backend %s failed; trying next", backend.name)
            with self._lock:
                self._active_backend = None
                self._name = "none"
