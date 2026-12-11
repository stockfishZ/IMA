"""Audio pipeline: WAV encoding, RMS VAD recorder, wake-word fallbacks, barge-in TTS."""

from __future__ import annotations

import asyncio
import io
import struct
import threading
import time
import wave

import numpy as np
import pytest

from ima.audio import recorder as recorder_mod
from ima.audio import wake_word as wake_mod
from ima.audio.recorder import AudioRecorder, pcm16_to_wav, rms_level
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings

SR = 16000
FRAME = 480  # 30 ms @ 16 kHz


def _frame(amplitude: int) -> np.ndarray:
    t = np.arange(FRAME)
    return (amplitude * np.sin(2 * np.pi * 220 * t / SR)).astype(np.int16)


def _counting_source(frames: list[np.ndarray]):
    """Returns (source, consumed) where consumed[0] counts frames pulled by the recorder."""
    consumed = [0]

    def source(frame_len: int, cancel_event):
        assert frame_len == FRAME
        for f in frames:
            consumed[0] += 1
            yield f

    return source, consumed


# --------------------------------------------------------------------- WAV helpers


def test_pcm16_to_wav_builds_valid_16khz_mono_header():
    pcm = np.arange(100, dtype=np.int16).tobytes()
    wav_bytes = pcm16_to_wav(pcm, sample_rate=SR)
    assert wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE"
    assert struct.unpack("<I", wav_bytes[4:8])[0] == len(wav_bytes) - 8
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == SR
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == 100
        assert wf.readframes(100) == pcm


def test_rms_level_is_normalised_and_handles_silence():
    assert rms_level(np.zeros(FRAME, dtype=np.int16)) == 0.0
    assert rms_level(np.array([], dtype=np.int16)) == 0.0
    loud = rms_level(np.full(FRAME, 32767, dtype=np.int16))
    assert 0.99 <= loud <= 1.0
    assert rms_level(_frame(8000)) > rms_level(_frame(500))


# --------------------------------------------------------------------- recorder VAD


def test_recorder_endpoints_after_trailing_silence_and_returns_wav():
    frames = [_frame(0)] * 5 + [_frame(9000)] * 20 + [_frame(0)] * 200
    source, consumed = _counting_source(frames)
    rec = AudioRecorder(sample_rate=SR, silence_ms=600, frame_source=source)
    wav_bytes = rec.record_until_silence(max_seconds=12.0)

    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert (wf.getnchannels(), wf.getframerate(), wf.getsampwidth()) == (1, SR, 2)
        assert wf.getnframes() >= 20 * FRAME  # all speech frames captured
    # 5 lead + 20 speech + 20 trailing silence frames (600 ms / 30 ms) = 45 -> stopped early
    assert consumed[0] < 60


def test_recorder_respects_max_seconds_while_user_keeps_talking():
    frames = [_frame(9000)] * 1000
    source, consumed = _counting_source(frames)
    rec = AudioRecorder(sample_rate=SR, frame_source=source)
    wav_bytes = rec.record_until_silence(max_seconds=0.3)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnframes() <= int(0.3 * SR) + FRAME
    assert consumed[0] <= 12


def test_recorder_returns_empty_bytes_when_nobody_speaks():
    source, _ = _counting_source([_frame(0)] * 400)
    rec = AudioRecorder(sample_rate=SR, no_speech_timeout_s=0.3, frame_source=source)
    assert rec.record_until_silence(max_seconds=12.0) == b""


def test_recorder_cancel_event_aborts_immediately():
    cancel = threading.Event()
    cancel.set()
    source, consumed = _counting_source([_frame(9000)] * 100)
    rec = AudioRecorder(sample_rate=SR, frame_source=source)
    assert rec.record_until_silence(cancel_event=cancel) == b""
    assert consumed[0] <= 1


def test_recorder_cancel_mid_recording_discards_audio():
    cancel = threading.Event()

    def source(frame_len, cancel_event):
        for i in range(1000):
            if i == 10:
                cancel.set()
            yield _frame(9000)

    rec = AudioRecorder(sample_rate=SR, frame_source=source)
    assert rec.record_until_silence(cancel_event=cancel) == b""


def test_recorder_without_microphone_degrades_to_empty_bytes(monkeypatch):
    def broken_source(frame_len, cancel_event):
        raise OSError("No default input device")
        yield  # pragma: no cover

    rec = AudioRecorder(sample_rate=SR, frame_source=broken_source)
    assert rec.record_until_silence() == b""
    assert "input device" in (rec.last_error or "")


def test_recorder_module_exposes_default_sample_rate():
    assert AudioRecorder().sample_rate == 16000
    assert recorder_mod.DEFAULT_SAMPLE_RATE == 16000


# --------------------------------------------------------------------- wake word


class FakeHotkey:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.started = 0
        self.stopped = 0
        self.callback = None

    def start(self, callback) -> bool:
        self.started += 1
        self.callback = callback
        return self.ok

    def stop(self) -> None:
        self.stopped += 1


def _settings(tmp_path, **kw) -> ImaSettings:
    return ImaSettings(data_dir=tmp_path, **kw)


def test_wake_listener_falls_back_cleanly_when_openwakeword_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: None)
    hotkey = FakeHotkey()
    events: list[str] = []
    listener = WakeWordListener(events.append, _settings(tmp_path), hotkey_backend=hotkey)

    listener.start()  # must not raise
    try:
        assert listener.wake_word_active is False
        assert listener.hotkey_active is True
        assert hotkey.started == 1
        hotkey.callback()  # simulated Alt+Space
        listener.trigger_hotkey()
        assert events == ["hotkey", "hotkey"]
    finally:
        listener.stop()
    assert hotkey.stopped == 1


def test_wake_listener_disabled_by_settings_still_allows_manual_trigger(tmp_path, monkeypatch):
    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: pytest.fail("must not load model"))
    hotkey = FakeHotkey()
    events: list[str] = []
    listener = WakeWordListener(events.append, _settings(tmp_path, wake_word_enabled=False), hotkey_backend=hotkey)
    listener.start()
    assert listener.wake_word_active is False
    listener.trigger_hotkey()
    assert events == ["hotkey"]
    listener.stop()


def test_wake_listener_survives_hotkey_registration_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: None)
    listener = WakeWordListener(lambda s: None, _settings(tmp_path), hotkey_backend=FakeHotkey(ok=False))
    listener.start()
    assert listener.hotkey_active is False
    listener.stop()
    listener.stop()  # idempotent


def test_wake_listener_callback_errors_do_not_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: None)

    def boom(source: str) -> None:
        raise RuntimeError("ui exploded")

    listener = WakeWordListener(boom, _settings(tmp_path), hotkey_backend=FakeHotkey())
    listener.start()
    listener.trigger_hotkey()  # swallowed + logged
    listener.stop()


def test_wake_listener_without_model_file_reports_inactive(tmp_path, monkeypatch):
    class FakeOWW:
        def Model(self, **kwargs):  # pragma: no cover - must not be reached
            raise AssertionError("no model file -> must not construct")

    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: FakeOWW())
    listener = WakeWordListener(lambda s: None, _settings(tmp_path), hotkey_backend=FakeHotkey())
    listener.start()
    assert listener.wake_word_active is False
    listener.stop()


def test_wake_detector_fires_once_per_cooldown_window():
    fired: list[str] = []
    det = wake_mod.WakeWordDetector(
        predict=lambda frame: {"hey_ima": 0.9},
        phrase="hey_ima",
        threshold=0.5,
        cooldown_s=1.0,
        on_detect=lambda: fired.append("wake_word"),
        clock=iter([0.0, 0.2, 0.9, 1.5]).__next__,
    )
    frame = np.zeros(1280, dtype=np.int16)
    for _ in range(4):
        det.process(frame)
    assert fired == ["wake_word", "wake_word"]  # t=0.0 and t=1.5 only


def test_wake_detector_ignores_low_scores():
    fired: list[str] = []
    det = wake_mod.WakeWordDetector(
        predict=lambda frame: {"hey_ima": 0.1},
        phrase="hey_ima",
        threshold=0.5,
        cooldown_s=1.0,
        on_detect=lambda: fired.append("x"),
    )
    det.process(np.zeros(1280, dtype=np.int16))
    assert fired == []


# --------------------------------------------------------------------- local TTS


class BlockingBackend:
    """Pretends to speak until stop_event is set (like a real audio device)."""

    name = "fake"

    def __init__(self):
        self.spoken: list[str] = []
        self.started = threading.Event()
        self.stopped_hooks = 0

    def speak(self, text: str, stop_event: threading.Event) -> None:
        self.spoken.append(text)
        self.started.set()
        stop_event.wait(timeout=5.0)

    def stop(self) -> None:
        self.stopped_hooks += 1


async def test_tts_speak_delegates_to_first_backend():
    backend = BlockingBackend()
    tts = LocalTTS(backends=[backend])

    task = asyncio.create_task(tts.speak("Bumping R2 to 47k."))
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)
    assert tts.is_speaking is True
    tts.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert backend.spoken == ["Bumping R2 to 47k."]
    assert tts.backend_name == "fake"
    assert tts.is_speaking is False


async def test_tts_stop_barge_in_is_under_50ms():
    backend = BlockingBackend()
    tts = LocalTTS(backends=[backend])
    task = asyncio.create_task(tts.speak("A long answer that will be interrupted."))
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)

    t0 = time.perf_counter()
    tts.stop()
    stop_ms = (time.perf_counter() - t0) * 1000
    assert stop_ms < 50
    assert backend.stopped_hooks == 1

    await asyncio.wait_for(task, timeout=0.5)  # worker released promptly too


async def test_tts_new_speak_interrupts_previous_utterance():
    backend = BlockingBackend()
    tts = LocalTTS(backends=[backend])
    first = asyncio.create_task(tts.speak("first"))
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)
    backend.started.clear()

    second = asyncio.create_task(tts.speak("second"))
    await asyncio.wait_for(first, timeout=1.0)  # first was barged-in by second
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)
    tts.stop()
    await asyncio.wait_for(second, timeout=1.0)
    assert backend.spoken == ["first", "second"]


async def test_tts_disabled_or_blank_text_is_a_noop():
    backend = BlockingBackend()
    await LocalTTS(enabled=False, backends=[backend]).speak("hello")
    await LocalTTS(enabled=True, backends=[backend]).speak("   ")
    assert backend.spoken == []


async def test_tts_headless_with_no_backend_is_clean_noop():
    tts = LocalTTS(backends=[])
    await tts.speak("nobody can hear this")
    assert tts.backend_name == "none"
    tts.stop()  # must not raise


async def test_tts_skips_backend_that_fails_and_uses_next():
    class Broken:
        name = "broken"

        def speak(self, text, stop_event):
            raise RuntimeError("model missing")

        def stop(self):
            pass

    good = BlockingBackend()
    tts = LocalTTS(backends=[Broken(), good])
    task = asyncio.create_task(tts.speak("hi"))
    await asyncio.get_running_loop().run_in_executor(None, good.started.wait, 2.0)
    tts.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert good.spoken == ["hi"]
    assert tts.backend_name == "fake"


async def test_tts_set_enabled_false_stops_current_speech():
    backend = BlockingBackend()
    tts = LocalTTS(backends=[backend])
    task = asyncio.create_task(tts.speak("hello there"))
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)
    tts.set_enabled(False)
    await asyncio.wait_for(task, timeout=1.0)
    assert tts.enabled is False


def test_tts_default_backend_chain_never_raises_without_optional_packages():
    tts = LocalTTS()
    assert tts.backend_name in {"kokoro", "piper", "sapi", "none"} or tts.backend_name == "unresolved"
    tts.stop()
