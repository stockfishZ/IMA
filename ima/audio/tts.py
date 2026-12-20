"""Local offline TTS with instant barge-in.

Backend chain (first usable wins, failures fall through): ``kokoro-onnx`` ->
``piper-tts`` -> Windows SAPI -> silent no-op (headless CI / no audio device).

``stop()`` never blocks: it sets a per-utterance ``threading.Event`` that every
backend polls at <=20 ms granularity and fires a backend ``stop()`` hook (e.g.
``sounddevice.stop()``) so audio is cut well inside the 50 ms barge-in budget.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import copy
import importlib.util
import inspect
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import weakref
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
        import edge_tts
        import miniaudio  # noqa: F401

        self._voice = (voice or "en-US-AvaMultilingualNeural").strip() or "en-US-AvaMultilingualNeural"
        self._speed = max(0.5, min(2.0, float(speed)))
        try:
            self._accepts_pitch = "pitch" in inspect.signature(edge_tts.Communicate).parameters
        except (TypeError, ValueError):
            self._accepts_pitch = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._loop_lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if (
                self._loop is not None
                and not self._loop.is_closed()
                and self._loop_thread is not None
                and self._loop_thread.is_alive()
            ):
                return self._loop
            ready = threading.Event()
            holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _loop_main() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:
                        pass
                    loop.close()

            t = threading.Thread(target=_loop_main, name="ima-edge-loop", daemon=True)
            t.start()
            ready.wait(timeout=2.0)
            loop = holder.get("loop")
            if loop is None:
                raise RuntimeError("Failed to start Edge TTS event loop")
            self._loop = loop
            self._loop_thread = t
            return loop

    def close(self) -> None:
        """Stop the persistent background asyncio loop cleanly."""
        with self._loop_lock:
            loop, thread = self._loop, self._loop_thread
            self._loop = None
            self._loop_thread = None
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _build_communicate(self, text: str) -> Any:
        import edge_tts

        prosody = infer_speech_style(text)
        rate = _edge_rate_str(self._speed, delta_pct=prosody.edge_rate_delta)
        if getattr(self, "_accepts_pitch", False):
            return edge_tts.Communicate(
                text,
                voice=self._voice,
                rate=rate,
                pitch=prosody.edge_pitch,
            )
        return edge_tts.Communicate(text, voice=self._voice, rate=rate)

    async def _synth_mp3(self, text: str, stop_event: threading.Event) -> bytes:
        comm = self._build_communicate(text)
        buf = bytearray()
        async for msg in comm.stream():
            if stop_event.is_set():
                return b""
            if msg.get("type") == "audio":
                buf.extend(msg.get("data") or b"")
        return bytes(buf)

    def _run_mp3_coro(self, text: str, stop_event: threading.Event) -> bytes:
        fut = asyncio.run_coroutine_threadsafe(self._synth_mp3(text, stop_event), self._ensure_loop())
        while not stop_event.is_set():
            try:
                return fut.result(timeout=0.05)
            except concurrent.futures.TimeoutError:
                continue
        fut.cancel()
        return b""

    def stream_pcm(self, text: str, stop_event: threading.Event) -> Iterator[tuple[Any, int]]:
        """Yield PCM chunks incrementally from Edge MP3 stream, falling back to buffered decode."""
        import miniaudio
        import numpy as np

        if stop_event.is_set() or not text.strip():
            return

        sample_rate = 24000
        can_stream = (
            hasattr(miniaudio, "stream_any")
            and hasattr(miniaudio, "StreamableSource")
            and hasattr(miniaudio, "FileFormat")
            and hasattr(miniaudio.SampleFormat, "SIGNED16")
            and hasattr(miniaudio.FileFormat, "MP3")
        )
        if not can_stream:
            res = self.synthesize_pcm(text, stop_event)
            if res is not None and not stop_event.is_set():
                yield res
            return

        byte_q: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
        stream_err: list[BaseException] = []

        async def _pump() -> None:
            try:
                comm = self._build_communicate(text)
                async for msg in comm.stream():
                    if stop_event.is_set():
                        return
                    if msg.get("type") == "audio":
                        chunk = msg.get("data") or b""
                        if chunk:
                            while not stop_event.is_set():
                                try:
                                    byte_q.put(bytes(chunk), timeout=0.05)
                                    break
                                except queue.Full:
                                    continue
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    stream_err.append(exc)
            finally:
                try:
                    byte_q.put_nowait(None)
                except queue.Full:
                    while not stop_event.is_set():
                        try:
                            byte_q.put(None, timeout=0.05)
                            break
                        except queue.Full:
                            continue

        class _QueuedByteSource(miniaudio.StreamableSource):  # type: ignore[misc]
            def __init__(self) -> None:
                self._buf = bytearray()
                self._eof = False
                self.capture: bytearray | None = bytearray()

            def disable_capture(self) -> None:
                self.capture = None

            def read(self, num_bytes: int) -> bytes:
                if num_bytes <= 0:
                    return b""
                while not self._buf:
                    if self._eof or stop_event.is_set():
                        return b""
                    try:
                        item = byte_q.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        self._eof = True
                        return b""
                    self._buf.extend(item)
                    if self.capture is not None:
                        self.capture.extend(item)
                out = bytes(self._buf[:num_bytes])
                del self._buf[:num_bytes]
                return out

            def drain_capture(self) -> bytes:
                data = bytearray(self.capture) if self.capture is not None else bytearray()
                if not self._eof:
                    while not stop_event.is_set():
                        try:
                            item = byte_q.get(timeout=0.05)
                        except queue.Empty:
                            continue
                        if item is None:
                            self._eof = True
                            break
                        data.extend(item)
                return bytes(data)

        source = _QueuedByteSource()
        fut = asyncio.run_coroutine_threadsafe(_pump(), self._ensure_loop())
        yielded_any = False
        fallback_needed = False
        try:
            gen = miniaudio.stream_any(
                source,
                source_format=miniaudio.FileFormat.MP3,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=sample_rate,
                frames_to_read=1024,
            )
            for pcm_arr in gen:
                if stop_event.is_set():
                    return
                arr = np.asarray(pcm_arr, dtype=np.int16).copy()
                if arr.size == 0:
                    continue
                if not yielded_any:
                    yielded_any = True
                    source.disable_capture()
                yield arr, sample_rate
        except Exception:
            if yielded_any or stop_event.is_set():
                raise
            fallback_needed = True
        finally:
            if not fallback_needed and not fut.done():
                fut.cancel()

        if stream_err and not stop_event.is_set():
            raise stream_err[0]
        if fallback_needed and not stop_event.is_set():
            mp3_bytes = source.drain_capture()
            if stream_err and not stop_event.is_set():
                raise stream_err[0]
            if not mp3_bytes:
                return
            decoded = miniaudio.decode(
                mp3_bytes,
                output_format=miniaudio.SampleFormat.FLOAT32,
                nchannels=1,
                sample_rate=sample_rate,
            )
            pcm = np.asarray(decoded.samples, dtype=np.float32)
            if pcm.size > 0:
                yield pcm, int(decoded.sample_rate)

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
            mp3_bytes = self._run_mp3_coro(text, stop_event)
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
            gen = self.stream_pcm(text, stop_event)
            first_pair = next(gen, None)
            if first_pair is None or stop_event.is_set():
                return
            first_samples, first_rate = first_pair

            def _iter_single() -> Iterator[Any]:
                yield first_samples
                for sub_samples, _sr in gen:
                    if stop_event.is_set():
                        break
                    yield sub_samples

            _stream_pcm_chunks(_iter_single(), first_rate, stop_event)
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
            try:
                for idx, sent in enumerate(sentences):
                    if stop_event.is_set():
                        break
                    res = self.synthesize_pcm(sent, stop_event)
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


_CHATTERBOX_PROSODY_DELTAS: dict[str, tuple[float, float]] = {
    "warning": (-0.08, 0.05),
    "empathetic": (-0.05, -0.02),
    "excited": (0.15, -0.05),
    "curious": (0.06, 0.0),
    "warm": (0.0, 0.0),
}


def _resolve_chatterbox_device(device: str) -> str:
    clean = (device or "auto").strip().lower() or "auto"
    if clean != "auto":
        return clean
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def _find_chatterbox_worker_python() -> Path | None:
    override = os.getenv("IMA_CHATTERBOX_PYTHON", "").strip()
    if override:
        cand = Path(override)
        if cand.is_file():
            return cand
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root / ".venv-chatterbox" / "Scripts" / "python.exe",
        repo_root / ".venv-chatterbox" / "bin" / "python",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _chatterbox_worker_script() -> Path:
    return Path(__file__).resolve().with_name("chatterbox_worker.py")


def _chatterbox_inprocess_available() -> bool:
    try:
        return importlib.util.find_spec("chatterbox") is not None
    except (ImportError, ValueError):
        return False


def _log_chatterbox_unavailable(exc: BaseException | None = None) -> None:
    detail = f" ({exc})" if exc is not None else ""
    log.warning(
        "Chatterbox TTS is unavailable%s. Install optional 'chatterbox-tts' to enable it "
        "(note: chatterbox-tts pins numpy<2 and torch==2.6.0, so a separate Python 3.11 venv is recommended).",
        detail,
    )


class ChatterboxBackend:
    """Optional local neural TTS via Resemble AI ``chatterbox-tts`` (standard or turbo)."""

    name = "chatterbox"
    DEFAULT_SAMPLE_RATE = 24000

    def __init__(
        self,
        *,
        variant: str = "standard",
        voice_prompt: str = "",
        device: str = "auto",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
        model: Any | None = None,
        worker_python: str | Path | None = None,
    ) -> None:
        self._variant = (variant or "standard").strip().lower() or "standard"
        self._voice_prompt = (voice_prompt or "").strip()
        self._device = (device or "auto").strip().lower() or "auto"
        self._exaggeration = float(exaggeration)
        self._cfg_weight = float(cfg_weight)
        self._model: Any | None = model
        self._worker_python_arg: Path | None = Path(worker_python) if worker_python is not None else None
        self._synth_lock = threading.RLock()
        self._default_conds: Any = None
        self._has_default_conds = False
        self._last_prompt_path: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._req_id = 0
        self._worker_sr = self.DEFAULT_SAMPLE_RATE
        self._worker_failed = False
        self._atexit_cb: Callable[[], None] | None = None
        if model is not None:
            self._snapshot_default_conds(model)

    def _use_worker(self) -> bool:
        if self._model is not None:
            return False
        if self._worker_python_arg is not None:
            return True
        return not _chatterbox_inprocess_available() and _find_chatterbox_worker_python() is not None

    def _register_atexit(self) -> None:
        if self._atexit_cb is not None:
            return
        ref = weakref.ref(self)

        def _cleanup() -> None:
            inst = ref()
            if inst is not None:
                inst.close()

        self._atexit_cb = _cleanup
        atexit.register(_cleanup)

    def _send_worker_cmd_locked(
        self,
        proc: subprocess.Popen[str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if proc.stdin is None or proc.stdout is None:
            raise BrokenPipeError("Chatterbox worker stdio pipes are closed")
        self._req_id += 1
        req_id = self._req_id
        msg = dict(payload)
        msg["id"] = req_id
        proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if line == "":
                raise BrokenPipeError("Chatterbox worker exited unexpectedly")
            stripped = line.strip()
            if not stripped:
                continue
            try:
                resp = json.loads(stripped)
            except ValueError:
                log.debug("chatterbox-worker non-JSON stdout ignored: %s", stripped[:200])
                continue
            if isinstance(resp, dict):
                resp_id = resp.get("id")
                if resp_id is None or resp_id == req_id:
                    return resp
                log.debug("chatterbox-worker stale reply id=%r (expected %r)", resp_id, req_id)

    def _ensure_worker_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_proc_locked()
        py = self._worker_python_arg if self._worker_python_arg is not None else _find_chatterbox_worker_python()
        if py is None or not Path(py).is_file():
            self._worker_failed = True
            raise RuntimeError(f"Chatterbox worker Python not found: {py!r}")
        script = _chatterbox_worker_script()
        if not script.is_file():
            self._worker_failed = True
            raise RuntimeError(f"Chatterbox worker script not found: {script}")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [str(py), str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        self._proc = proc
        self._register_atexit()

        stderr_pipe = proc.stderr
        if stderr_pipe is not None:
            def _drain_stderr() -> None:
                try:
                    for err_line in stderr_pipe:
                        text = err_line.rstrip()
                        if text:
                            log.debug("chatterbox-worker: %s", text)
                except Exception:
                    pass

            t = threading.Thread(target=_drain_stderr, name="ima-chatterbox-stderr", daemon=True)
            t.start()
            self._stderr_thread = t

        try:
            resp = self._send_worker_cmd_locked(
                proc,
                {"cmd": "init", "variant": self._variant, "device": self._device},
            )
            if not resp.get("ok"):
                raise RuntimeError(str(resp.get("error") or "Chatterbox worker init failed"))
            self._worker_sr = int(resp.get("sr", self.DEFAULT_SAMPLE_RATE) or self.DEFAULT_SAMPLE_RATE)
            self._worker_failed = False
            return proc
        except Exception:
            self._worker_failed = True
            self._close_proc_locked()
            raise

    def _close_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    self._req_id += 1
                    proc.stdin.write(
                        json.dumps({"id": self._req_id, "cmd": "shutdown"}, separators=(",", ":")) + "\n"
                    )
                    proc.stdin.flush()
                except Exception:
                    pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def close(self) -> None:
        """Shut down the persistent Chatterbox worker subprocess cleanly."""
        with self._synth_lock:
            cb = self._atexit_cb
            self._atexit_cb = None
            if cb is not None:
                try:
                    atexit.unregister(cb)
                except Exception:
                    pass
            self._close_proc_locked()

    def warmup(self) -> None:
        """Ensure the Chatterbox model or persistent worker is initialized and warmed up."""
        with self._synth_lock:
            if self._use_worker():
                self._ensure_worker_locked()
            else:
                self._ensure_model()

    def _snapshot_default_conds(self, model: Any) -> None:
        if not hasattr(model, "conds"):
            return
        raw_conds = getattr(model, "conds")
        if raw_conds is None:
            return
        try:
            self._default_conds = copy.deepcopy(raw_conds)
            self._has_default_conds = True
        except Exception:
            self._default_conds = None
            self._has_default_conds = False

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        resolved_device = _resolve_chatterbox_device(self._device)
        if self._variant == "turbo":
            from chatterbox.tts_turbo import ChatterboxTurboTTS

            cls: Any = ChatterboxTurboTTS
        else:
            from chatterbox.tts import ChatterboxTTS

            cls = ChatterboxTTS
        model = cls.from_pretrained(device=resolved_device)
        self._snapshot_default_conds(model)
        self._model = model
        return model

    def _resolve_prompt_path(self) -> str | None:
        raw = (self._voice_prompt or "").strip()
        if not raw:
            return None
        if Path(raw).is_file():
            return raw
        return None

    def _generation_params(self, text: str) -> tuple[float, float]:
        if self._variant == "turbo":
            return 0.0, 0.0
        prosody = infer_speech_style(text)
        exag_delta, cfg_delta = _CHATTERBOX_PROSODY_DELTAS.get(prosody.mood, (0.0, 0.0))
        exag = max(0.25, min(1.0, self._exaggeration + exag_delta))
        cfg = max(0.2, min(1.0, self._cfg_weight + cfg_delta))
        return exag, cfg

    def synthesize_pcm(
        self,
        text: str,
        stop_event: threading.Event | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[Any, int] | None:
        del loop
        cleaned = (text or "").strip()
        if not cleaned or (stop_event is not None and stop_event.is_set()):
            return None

        with self._synth_lock:
            if stop_event is not None and stop_event.is_set():
                return None
            if self._use_worker():
                import numpy as np

                try:
                    proc = self._ensure_worker_locked()
                    prompt_path = self._resolve_prompt_path()
                    exag, cfg = self._generation_params(cleaned)
                    resp = self._send_worker_cmd_locked(
                        proc,
                        {
                            "cmd": "synth",
                            "text": cleaned,
                            "audio_prompt_path": prompt_path,
                            "exaggeration": exag,
                            "cfg_weight": cfg,
                        },
                    )
                    if not resp.get("ok"):
                        log.warning("Chatterbox worker synth error: %s", resp.get("error"))
                        self._worker_failed = True
                        return None
                    if stop_event is not None and stop_event.is_set():
                        return None
                    raw_b64 = resp.get("pcm_b64") or ""
                    if not raw_b64:
                        return None
                    arr = np.frombuffer(base64.b64decode(raw_b64), dtype=np.float32).copy()
                    sr = int(resp.get("sr", self._worker_sr) or self._worker_sr)
                    self._worker_failed = False
                except (BrokenPipeError, OSError, ValueError, RuntimeError) as exc:
                    log.warning("Chatterbox worker failed (%s); closing worker for fallback.", exc)
                    self._worker_failed = True
                    self.close()
                    return None
                pcm = _trim_pcm_silence(_to_float32_mono(arr), sr)
                if pcm.size == 0 or (stop_event is not None and stop_event.is_set()):
                    return None
                return pcm, sr

            model = self._ensure_model()
            prompt_path = self._resolve_prompt_path()
            # Guard against upstream Chatterbox Issue #122 where audio_prompt_path mutates model.conds in place.
            if prompt_path is None and self._last_prompt_path is not None and self._has_default_conds:
                try:
                    model.conds = copy.deepcopy(self._default_conds)
                except Exception:
                    pass
            self._last_prompt_path = prompt_path

            exag, cfg = self._generation_params(cleaned)
            wav = model.generate(
                cleaned,
                audio_prompt_path=prompt_path,
                exaggeration=exag,
                cfg_weight=cfg,
            )

        if stop_event is not None and stop_event.is_set():
            return None

        if hasattr(wav, "detach"):
            wav = wav.detach()
        if hasattr(wav, "cpu"):
            wav = wav.cpu()
        if hasattr(wav, "numpy"):
            wav = wav.numpy()

        sr = int(getattr(model, "sr", self.DEFAULT_SAMPLE_RATE) or self.DEFAULT_SAMPLE_RATE)
        pcm = _trim_pcm_silence(_to_float32_mono(wav), sr)
        if pcm.size == 0 or (stop_event is not None and stop_event.is_set()):
            return None
        return pcm, sr

    def speak(self, text: str, stop_event: threading.Event | None = None) -> None:
        ev = stop_event if stop_event is not None else threading.Event()
        if ev.is_set() or not (text or "").strip():
            return
        result = self.synthesize_pcm(text, ev)
        if result is None:
            if not ev.is_set() and self._worker_failed:
                raise RuntimeError("Chatterbox worker failed")
            return
        if ev.is_set():
            return
        pcm, sr = result
        _play_pcm(pcm, sr, ev)

    def stop(self) -> None:
        _sd_stop()


def _chatterbox_factory(
    *,
    variant: str = "standard",
    voice_prompt: str = "",
    device: str = "auto",
    exaggeration: float = 0.5,
    cfg_weight: float = 0.5,
) -> TTSBackend | None:
    if _chatterbox_inprocess_available():
        try:
            if (variant or "standard").strip().lower() == "turbo":
                import chatterbox.tts_turbo  # noqa: F401
            else:
                import chatterbox.tts  # noqa: F401
        except Exception as exc:
            _log_chatterbox_unavailable(exc)
            return None
        return ChatterboxBackend(
            variant=variant,
            voice_prompt=voice_prompt,
            device=device,
            exaggeration=exaggeration,
            cfg_weight=cfg_weight,
        )
    worker_py = _find_chatterbox_worker_python()
    if worker_py is not None:
        return ChatterboxBackend(
            variant=variant,
            voice_prompt=voice_prompt,
            device=device,
            exaggeration=exaggeration,
            cfg_weight=cfg_weight,
            worker_python=worker_py,
        )
    _log_chatterbox_unavailable()
    return None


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

    def __init__(
        self,
        tts: "LocalTTS",
        event: threading.Event,
        *,
        active: bool = True,
        on_first_audio: Callable[[], None] | None = None,
    ) -> None:
        self._tts = tts
        self._event = event
        self._active = active
        self._on_first_audio = _wrap_first_audio(on_first_audio)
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
        chatterbox_variant: str = "standard",
        chatterbox_voice_prompt: str = "",
        chatterbox_device: str = "auto",
        chatterbox_exaggeration: float = 0.5,
        chatterbox_cfg_weight: float = 0.5,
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
        self._chatterbox_variant = (chatterbox_variant or "standard").strip().lower() or "standard"
        self._chatterbox_voice_prompt = (chatterbox_voice_prompt or "").strip()
        self._chatterbox_device = (chatterbox_device or "auto").strip().lower() or "auto"
        self._chatterbox_exaggeration = float(chatterbox_exaggeration)
        self._chatterbox_cfg_weight = float(chatterbox_cfg_weight)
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
        cb_variant = self._chatterbox_variant
        cb_prompt = self._chatterbox_voice_prompt
        cb_device = self._chatterbox_device
        cb_exag = self._chatterbox_exaggeration
        cb_cfg = self._chatterbox_cfg_weight

        chatterbox_fn: BackendFactory = lambda: _chatterbox_factory(
            variant=cb_variant,
            voice_prompt=cb_prompt,
            device=cb_device,
            exaggeration=cb_exag,
            cfg_weight=cb_cfg,
        )
        pocket_fn: BackendFactory = lambda: _pocket_factory(voice=pocket_voice)
        kokoro_fn: BackendFactory = lambda: _kokoro_factory(model_dir=model_dir, voice=voice, speed=speed)
        edge_fn: BackendFactory = lambda: _edge_factory(voice=edge_voice, speed=speed)
        gemini_fn: BackendFactory = lambda: _gemini_tts_factory(api_key=api_key, model=g_model, voice=g_voice)
        piper_fn: BackendFactory = lambda: _piper_factory(model_dir=model_dir)

        if provider_norm in ("edge", "gemini") and not cloud_ok:
            policy_state = (
                "blocked"
                if self._egress_policy is not None
                and hasattr(self._egress_policy, "can_use_cloud_tts")
                and not self._egress_policy.can_use_cloud_tts()
                else "allowed"
            )
            log.warning(
                "TTS provider %r requested but skipped because cloud TTS is disabled by privacy settings "
                "(allow_cloud_tts=%s, egress_policy=%s); falling back to local TTS.",
                provider_norm,
                self._allow_cloud_tts,
                policy_state,
            )

        chain: list[TTSBackend | BackendFactory] = []
        if provider_norm == "chatterbox":
            chain.extend([chatterbox_fn, pocket_fn, kokoro_fn])
            if cloud_ok:
                chain.append(edge_fn)
        elif provider_norm == "gemini" and cloud_ok and api_key:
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
        edge_voice: str | None = None,
        chatterbox_variant: str | None = None,
        chatterbox_voice_prompt: str | None = None,
        chatterbox_device: str | None = None,
        chatterbox_exaggeration: float | None = None,
        chatterbox_cfg_weight: float | None = None,
    ) -> None:
        """Update TTS provider or voice live and refresh the default backend chain."""
        changed = False
        close_old = False
        if provider is not None:
            norm_provider = provider.strip() or "auto"
            if norm_provider != self._provider:
                self._provider = norm_provider
                changed = True
                close_old = True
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
        if edge_voice is not None:
            norm_edge = edge_voice.strip()
            if norm_edge and norm_edge != self._edge_voice:
                self._edge_voice = norm_edge
                changed = True
        if chatterbox_variant is not None:
            norm_variant = chatterbox_variant.strip().lower() or "standard"
            if norm_variant != self._chatterbox_variant:
                self._chatterbox_variant = norm_variant
                changed = True
                close_old = True
        if chatterbox_voice_prompt is not None:
            norm_prompt = chatterbox_voice_prompt.strip()
            if norm_prompt != self._chatterbox_voice_prompt:
                self._chatterbox_voice_prompt = norm_prompt
                changed = True
        if chatterbox_device is not None:
            norm_device = chatterbox_device.strip().lower() or "auto"
            if norm_device != self._chatterbox_device:
                self._chatterbox_device = norm_device
                changed = True
                close_old = True
        if chatterbox_exaggeration is not None:
            norm_exag = float(chatterbox_exaggeration)
            if norm_exag != self._chatterbox_exaggeration:
                self._chatterbox_exaggeration = norm_exag
                changed = True
        if chatterbox_cfg_weight is not None:
            norm_cfg = float(chatterbox_cfg_weight)
            if norm_cfg != self._chatterbox_cfg_weight:
                self._chatterbox_cfg_weight = norm_cfg
                changed = True
        if changed:
            old_chain = list(self._chain) if close_old and not self._custom_backends else []
            self.stop()
            self._refresh_chain_if_default()
            for item in old_chain:
                close_fn = getattr(item, "close", None)
                if not callable(item) and callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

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
                    backend = resolved[1]
                    warmup_fn = getattr(backend, "warmup", None)
                    if callable(warmup_fn):
                        warmup_fn()
                    log.debug("Pre-warmed TTS backend: %s", backend.name)
            except Exception as exc:
                log.debug("TTS prewarm skipped/failed cleanly: %s", exc)

        threading.Thread(target=_warm, name="ima-tts-prewarm", daemon=True).start()

    def close(self) -> None:
        """Release any resolved backend resources (e.g. persistent GPU TTS workers)."""
        with self._lock:
            items = list(self._chain)
        for item in items:
            close_fn = getattr(item, "close", None)
            if not callable(item) and callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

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

    def open_stream(self, on_first_audio: Callable[[], None] | None = None) -> SpeechStream:
        """Open a progressive speech stream (cancelling any currently speaking utterance)."""
        if not self.enabled:
            ev = threading.Event()
            ev.set()
            return SpeechStream(self, ev, active=False, on_first_audio=on_first_audio)
        event = threading.Event()
        with self._lock:
            previous, hook = self._current_event, self._hook_if_speaking()
            self._current_event = event
            self._speaking += 1
        if previous is not None:
            previous.set()
            if hook:
                hook()
        return SpeechStream(self, event, active=True, on_first_audio=on_first_audio)

    async def speak(self, text: str, on_first_audio: Callable[[], None] | None = None) -> None:
        """Speak ``text`` (interrupting any current utterance); returns when done or stopped."""
        if not self.enabled or not text or not text.strip():
            return
        once_cb = _wrap_first_audio(on_first_audio)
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
            await asyncio.to_thread(self._speak_blocking, text.strip(), event, on_first_audio=once_cb)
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
                                        elif res is None and not event.is_set() and getattr(cur_backend, "_worker_failed", False):
                                            nxt_backend = self._next_backend(cur_idx + 1)
                                            if nxt_backend is None:
                                                return
                                            cur_idx, cur_backend = nxt_backend
                                            continue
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
                                    if stream._on_first_audio is not None:
                                        stream._on_first_audio()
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

                            try:
                                if stream._on_first_audio is not None:
                                    _stream_pcm_chunks(
                                        _iter_same_rate(),
                                        target_rate,
                                        event,
                                        on_first_audio=stream._on_first_audio,
                                    )
                                else:
                                    _stream_pcm_chunks(_iter_same_rate(), target_rate, event)
                            except Exception as exc:
                                log.warning("Audio output playback error: %s", exc)
                                return
                finally:
                    prod.join(timeout=1.0)
                return

            # Fallback for non-PCM backends (Piper, SAPI, test fakes)
            cur_idx, cur_backend = idx, backend
            chunk_text: str | None = first_chunk
            while chunk_text is not None and not event.is_set():
                while not event.is_set():
                    try:
                        if stream._on_first_audio is not None:
                            stream._on_first_audio()
                        cur_backend.speak(chunk_text, event)
                        break
                    except Exception:
                        log.exception("TTS backend %s failed; trying next", cur_backend.name)
                        nxt = self._next_backend(cur_idx + 1)
                        if nxt is None:
                            return
                        cur_idx, cur_backend = nxt
                chunk_text = self._poll_text_chunk(stream._text_queue, event)

    def _speak_blocking(
        self,
        text: str,
        event: threading.Event,
        *,
        on_first_audio: Callable[[], None] | None = None,
    ) -> None:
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
                uses_pcm_stream = (
                    callable(getattr(backend, "stream_pcm", None))
                    or callable(getattr(backend, "synthesize_pcm", None))
                    or isinstance(backend, PiperBackend)
                )
                prev_cb = getattr(_first_audio_tls, "callback", None)
                try:
                    if on_first_audio is not None:
                        if uses_pcm_stream:
                            _first_audio_tls.callback = on_first_audio
                        else:
                            on_first_audio()
                    backend.speak(text, event)
                    return
                except Exception:
                    log.exception("TTS backend %s failed; trying next", backend.name)
                finally:
                    if on_first_audio is not None and uses_pcm_stream:
                        if prev_cb is None:
                            if hasattr(_first_audio_tls, "callback"):
                                delattr(_first_audio_tls, "callback")
                        else:
                            _first_audio_tls.callback = prev_cb
            with self._lock:
                self._active_backend = None
                self._name = "none"
