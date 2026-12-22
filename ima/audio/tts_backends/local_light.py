"""Lightweight local TTS backends: Kokoro, Piper, Windows SAPI, and Pocket TTS."""

from __future__ import annotations

import inspect
import logging
import queue
import re
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ima.audio.tts_backends.common import (
    SpeechProsody,
    _dispatch_stream_pcm_chunks as _stream_pcm_chunks,
    _play_pcm,
    _split_sentences,
    _to_float32_mono,
    infer_speech_style,
)

log = logging.getLogger("ima.audio.tts")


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
