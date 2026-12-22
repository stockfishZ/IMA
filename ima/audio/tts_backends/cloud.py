"""Cloud TTS backends: Gemini streaming PCM and Microsoft Edge Neural TTS."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import inspect
import json
import logging
import queue
import threading
from collections.abc import Iterator
from typing import Any

from ima.audio.tts_backends.common import (
    _dispatch_stream_pcm_chunks as _stream_pcm_chunks,
    _edge_rate_str,
    _inter_chunk_gap_seconds,
    _parse_pcm_sample_rate,
    _split_sentences,
    _trim_pcm_silence,
    infer_speech_style,
)
from ima.audio.tts_backends.local_light import _sd_stop

log = logging.getLogger("ima.audio.tts")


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
