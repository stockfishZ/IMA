"""Local offline TTS with instant barge-in.

Backend chain (first usable wins, failures fall through): ``kokoro-onnx`` ->
``piper-tts`` -> Windows SAPI -> silent no-op (headless CI / no audio device).

``stop()`` never blocks: it sets a per-utterance ``threading.Event`` that every
backend polls at <=20 ms granularity and fires a backend ``stop()`` hook (e.g.
``sounddevice.stop()``) so audio is cut well inside the 50 ms barge-in budget.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import threading
import time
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


def _play_pcm(samples: Any, sample_rate: int, stop_event: threading.Event) -> None:
    """Play float32/int16 samples via sounddevice, aborting within ~10 ms of ``stop_event``."""
    import sounddevice as sd

    if stop_event.is_set():
        return
    sd.play(samples, sample_rate)
    deadline = time.monotonic() + len(samples) / float(sample_rate) + 0.25
    while time.monotonic() < deadline:
        if stop_event.wait(0.01):
            sd.stop()
            return
    sd.wait()


class KokoroBackend:
    name = "kokoro"

    def __init__(self, model_path: Path, voices_path: Path, voice: str = "af_heart") -> None:
        from kokoro_onnx import Kokoro

        self._engine = Kokoro(str(model_path), str(voices_path))
        self._voice = voice

    def speak(self, text: str, stop_event: threading.Event) -> None:
        for sentence in _split_sentences(text):
            if stop_event.is_set():
                return
            samples, rate = self._engine.create(sentence, voice=self._voice, speed=1.0, lang="en-us")
            _play_pcm(samples, rate, stop_event)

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

        pythoncom.CoInitialize()
        try:
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            voice.Speak(text, 1)  # SVSFlagsAsync
            while not voice.WaitUntilDone(20):
                if stop_event.is_set():
                    voice.Speak("", 3)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak
                    return
        finally:
            pythoncom.CoUninitialize()

    def stop(self) -> None:
        pass  # purge happens on the speaking thread within one 20 ms poll


def _sd_stop() -> None:
    try:
        import sounddevice as sd

        sd.stop()
    except Exception:
        pass


def _kokoro_factory() -> TTSBackend | None:
    root = _model_dir()
    models = sorted(root.glob("kokoro*.onnx")) if root.is_dir() else []
    voices = sorted([*root.glob("voices*.bin"), *root.glob("voices*.json")]) if root.is_dir() else []
    if not models or not voices:
        return None
    return KokoroBackend(models[-1], voices[-1])


def _piper_factory() -> TTSBackend | None:
    root = _model_dir() / "piper"
    models = sorted(root.glob("*.onnx")) if root.is_dir() else []
    return PiperBackend(models[0]) if models else None


def _sapi_factory() -> TTSBackend | None:
    return SapiBackend()


class LocalTTS:
    """Speak already-filtered prose; ``stop()`` is the instant barge-in switch."""

    def __init__(self, enabled: bool = True, backends: Sequence[TTSBackend | BackendFactory] | None = None) -> None:
        self.enabled = enabled
        self._chain: list[TTSBackend | BackendFactory] = (
            list(backends) if backends is not None else [_kokoro_factory, _piper_factory, _sapi_factory]
        )
        self._lock = threading.Lock()
        self._current_event: threading.Event | None = None
        self._active_backend: TTSBackend | None = None
        self._speaking = 0
        self._dead: set[int] = set()
        self._name = "unresolved"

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
            raise
        finally:
            with self._lock:
                self._speaking -= 1
                if self._current_event is event:
                    self._current_event = None

    def stop(self) -> None:
        """Instant barge-in (Esc / orb tap / F12 / 'Hey IMA'). Safe from any thread."""
        with self._lock:
            event, hook = self._current_event, self._hook_if_speaking()
        if event is not None:
            event.set()
            if hook:
                hook()

    # ------------------------------------------------------------------ internals
    def _hook_if_speaking(self) -> Callable[[], None] | None:
        backend = self._active_backend
        return backend.stop if backend is not None and self._speaking > 0 else None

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

    def _speak_blocking(self, text: str, event: threading.Event) -> None:
        for index in range(len(self._chain)):
            if event.is_set():
                return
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
                self._dead.add(index)
        self._active_backend = None
        self._name = "none"
