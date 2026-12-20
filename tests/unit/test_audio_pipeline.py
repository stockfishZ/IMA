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
    assert tts.backend_name in {"edge", "kokoro", "piper", "sapi", "none"} or tts.backend_name == "unresolved"
    tts.stop()


def test_recorder_rejects_single_frame_click_noise():
    frames = [_frame(0)] * 3 + [_frame(12000)] + [_frame(0)] * 20
    source, _ = _counting_source(frames)
    rec = AudioRecorder(sample_rate=SR, no_speech_timeout_s=0.5, frame_source=source)
    assert rec.record_until_silence(max_seconds=2.0) == b""


async def test_tts_cancelled_error_calls_backend_stop():
    backend = BlockingBackend()
    tts = LocalTTS(backends=[backend])
    task = asyncio.create_task(tts.speak("Long sentence to cancel."))
    await asyncio.get_running_loop().run_in_executor(None, backend.started.wait, 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.stopped_hooks >= 1


def test_default_wake_variants_cover_hey_ima_pronunciations():
    variants = [p for p, _b, _t in wake_mod._default_wake_variants("hey_ima")]
    assert "HEY IMA" in variants
    assert "HEY EMMA" in variants
    assert "HEY EEMA" in variants
    assert "HI IMA" in variants
    assert "OKAY IMA" in variants
    assert wake_mod._default_wake_variants("hey_jarvis") == [("HEY JARVIS", 0.0, 0.0)]


def test_wake_listener_uses_sherpa_kws_and_releases_mic_on_pause(tmp_path, monkeypatch):
    kws_dir = tmp_path / "models" / "kws" / "sherpa-onnx-kws-test"
    kws_dir.mkdir(parents=True)
    (kws_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    (kws_dir / "bpe.model").write_bytes(b"stub")

    created: dict[str, object] = {}

    class FakeSherpaDet:
        def __init__(self, model_dir, phrase, *, threshold, boost, cooldown_s, on_detect, sherpa_mod=None):  # noqa: ANN001
            self.on_detect = on_detect
            self.resets = 0
            created["model_dir"] = model_dir
            created["phrase"] = phrase
            created["threshold"] = threshold
            created["boost"] = boost
            created["det"] = self

        def reset(self):
            self.resets += 1

        def process(self, frame):  # noqa: ANN001
            if not created.get("fired"):
                created["fired"] = True
                self.on_detect()
                return "HEY_IMA"
            return None

    class FakeStream:
        def __enter__(self):
            created["in_stream"] = True
            return self

        def __exit__(self, *_args):
            created["in_stream"] = False

        def read(self, n):
            time.sleep(0.01)
            return np.zeros((n, 1), dtype=np.int16), False

    import types

    fake_sd = types.SimpleNamespace(InputStream=lambda **_kw: FakeStream())
    monkeypatch.setitem(__import__("sys").modules, "sounddevice", fake_sd)
    monkeypatch.setattr(wake_mod, "_load_sherpa_onnx", lambda: object())
    monkeypatch.setattr(wake_mod, "SherpaKwsDetector", FakeSherpaDet)

    events: list[str] = []
    listener = WakeWordListener(events.append, _settings(tmp_path), hotkey_backend=FakeHotkey())
    listener.start()
    try:
        deadline = time.monotonic() + 2.0
        while not events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events == ["wake_word"]
        assert listener.backend_name == "sherpa_kws"
        assert created["model_dir"] == kws_dir
        listener.pause(wait_timeout=1.0)
        assert listener._mic_released.is_set()
        assert listener.wake_word_active is False
    finally:
        listener.stop()


async def test_local_tts_wires_kokoro_voice_and_sapi_picks_female(tmp_path, monkeypatch):
    from ima.audio import tts as tts_mod

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "kokoro-v1.0.onnx").write_bytes(b"onnx")
    (models_dir / "voices-v1.0.bin").write_bytes(b"bin")

    seen: dict[str, object] = {}

    class FakeKokoroBackend:
        name = "kokoro"

        def __init__(self, model_path, voices_path, voice="af_heart", speed=1.0):  # noqa: ANN001
            seen["model_path"] = model_path
            seen["voices_path"] = voices_path
            seen["voice"] = voice
            seen["speed"] = speed

        def speak(self, text, stop_event):  # noqa: ANN001
            seen["spoken"] = text

        def stop(self):
            pass

    monkeypatch.setattr(tts_mod, "KokoroBackend", FakeKokoroBackend)
    tts = LocalTTS(voice="af_heart", speed=1.05, model_dir=models_dir, provider="kokoro")
    await tts.speak("Hey friend! Ready when you are.")
    assert tts.backend_name == "kokoro"
    assert seen["voice"] == "af_heart"
    assert seen["speed"] == 1.05
    assert seen["spoken"] == "Hey friend! Ready when you are."

    class FakeToken:
        def __init__(self, desc: str) -> None:
            self._desc = desc

        def GetDescription(self) -> str:
            return self._desc

    class FakeSpVoice:
        def __init__(self) -> None:
            self.Voice = None
            self._tokens = [
                FakeToken("Microsoft David Desktop - English (United States)"),
                FakeToken("Microsoft Zira Desktop - English (United States)"),
            ]

        def GetVoices(self):
            return self._tokens

    fake_voice = FakeSpVoice()
    assert tts_mod._pick_female_sapi_voice(fake_voice) is True
    assert "Zira" in fake_voice.Voice.GetDescription()


def test_normalize_pcm16_boosts_quiet_speech_and_leaves_silence_alone():
    quiet_speech = _frame(1600)  # ~0.049 peak
    boosted = recorder_mod.normalize_pcm16(quiet_speech)
    assert np.max(np.abs(boosted)) > np.max(np.abs(quiet_speech)) * 5

    near_silence = _frame(4)  # below min_peak
    unchanged = recorder_mod.normalize_pcm16(near_silence)
    assert np.array_equal(unchanged, near_silence)


def test_recorder_tolerates_one_second_mid_sentence_pause():
    # 1.0 s pause (34 frames @ 30ms) must NOT prematurely end recording with default silence_ms=1350
    frames = [_frame(600)] * 16 + [_frame(6000)] * 15 + [_frame(0)] * 34 + [_frame(6000)] * 15 + [_frame(0)] * 80
    source, _ = _counting_source(frames)
    rec = AudioRecorder(sample_rate=SR, frame_source=source)
    wav_bytes = rec.record_until_silence(max_seconds=12.0)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        # Must include both speech bursts (~14 + 15 + 34 + 15 frames > 60 frames)
        assert wf.getnframes() >= 65 * FRAME


def test_sherpa_detector_streaming_agc_boosts_quiet_frames():
    det = object.__new__(wake_mod.SherpaKwsDetector)
    det._running_peak = 0.25
    quiet = _frame(2000)
    f32 = quiet.astype(np.float32) / 32768.0
    out = det._apply_agc(f32)
    assert float(np.max(np.abs(out))) > float(np.max(np.abs(f32))) * 2

    floor = _frame(20)  # silence floor
    floor_f32 = floor.astype(np.float32) / 32768.0
    assert np.array_equal(det._apply_agc(floor_f32), floor_f32)


def test_edge_neural_backend_synthesizes_decodes_and_aborts_cleanly(monkeypatch):
    import sys
    import types
    from ima.audio import tts as tts_mod

    class FakeCommunicate:
        def __init__(self, text: str, voice: str, rate: str) -> None:
            self.text = text
            self.voice = voice
            self.rate = rate

        async def stream(self):
            yield {"type": "audio", "data": b"MP3CHUNK1"}
            yield {"type": "audio", "data": b"MP3CHUNK2"}

    class FakeDecoded:
        sample_rate = 24000
        samples = np.full(240, 0.25, dtype=np.float32)

    streamed: list[tuple[int, int]] = []
    monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=FakeCommunicate))
    monkeypatch.setitem(
        sys.modules,
        "miniaudio",
        types.SimpleNamespace(
            SampleFormat=types.SimpleNamespace(FLOAT32="f32"),
            decode=lambda data, **_kw: FakeDecoded() if data == b"MP3CHUNK1MP3CHUNK2" else None,
        ),
    )
    monkeypatch.setattr(
        tts_mod,
        "_stream_pcm_chunks",
        lambda chunks, sr, stop_ev: streamed.append((sum(len(c) for c in chunks), sr)),
    )

    backend = tts_mod.EdgeNeuralBackend(voice="en-US-AvaMultilingualNeural", speed=1.05)
    stop_ev = threading.Event()
    backend.speak("Hey! What're we tackling today?", stop_ev)
    assert streamed == [(240, 24000)]

    # Pre-set stop_event aborts before streaming
    streamed.clear()
    stop_ev.set()
    backend.speak("Should not play", stop_ev)
    assert streamed == []


def test_kokoro_backend_pipelined_multi_sentence_streams_single_pass(monkeypatch):
    from pathlib import Path
    from ima.audio import tts as tts_mod

    seen_sentences: list[str] = []
    streamed_chunks: list[int] = []

    backend = object.__new__(tts_mod.KokoroBackend)
    backend._voice = "af_heart"
    backend._speed = 1.0
    backend._create_samples = lambda sent: (seen_sentences.append(sent) or np.ones(120, dtype=np.float32), 24000)

    def fake_stream(chunks, sr, stop_ev):
        for c in chunks:
            streamed_chunks.append(len(c))

    monkeypatch.setattr(tts_mod, "_stream_pcm_chunks", fake_stream)
    backend.speak("First sentence. Second sentence!", threading.Event())
    assert seen_sentences == ["First sentence.", "Second sentence!"]
    # chunk1 (120) + 110ms gap (2640) + chunk2 (120) streamed in a single _stream_pcm_chunks call
    assert len(streamed_chunks) == 3 and streamed_chunks[0] == 120 and streamed_chunks[2] == 120


def test_incremental_speech_chunker_splits_20_word_clause_and_unpunctuated_streams():
    from ima.audio.speech_filter import IncrementalSpeechChunker

    # 1. Punctuated 20-word answer streamed word-by-word: flushes right on the comma (>=6 words)
    chunker = IncrementalSpeechChunker()
    words_clause = (
        "Here is what I found in your config, "
        "the local server port looks fine so we can move straight to testing."
    ).split(" ")
    emitted: list[str] = []
    for idx, w in enumerate(words_clause):
        tok = w + (" " if idx < len(words_clause) - 1 else "")
        emitted.extend(chunker.feed(tok))
    # First chunk must have fired before the final word even arrived
    assert emitted == ["Here is what I found in your config,"]
    tail = chunker.finish()
    assert tail == ["the local server port looks fine so we can move straight to testing."]

    # 2. Unpunctuated 20-word answer streamed word-by-word: splits smoothly mid-stream without ending on stopword
    chunker2 = IncrementalSpeechChunker()
    words_plain = (
        "Okay I can help you inspect the entire workspace configuration right now "
        "to figure out why the audio feels slow"
    ).split(" ")
    emitted2: list[str] = []
    for idx, w in enumerate(words_plain):
        tok = w + (" " if idx < len(words_plain) - 1 else "")
        emitted2.extend(chunker2.feed(tok))
    assert len(emitted2) == 1
    first_words = emitted2[0].split()
    assert 10 <= len(first_words) <= 14
    assert first_words[-1].lower() not in {"the", "to", "a", "in", "of", "for", "why"}
    emitted2.extend(chunker2.finish())
    assert " ".join(emitted2) == " ".join(words_plain)


def test_incremental_speech_chunker_skips_code_fences_and_preserves_decimals_and_markdown():
    from ima.audio.speech_filter import IncrementalSpeechChunker

    chunker = IncrementalSpeechChunker()
    deltas = [
        "Value is **33.",
        "9** Hz. ",
        "\n`",
        "``python\n",
        "x = 1 + 2\nprint('hidden code')\n",
        "``",
        "`\nDone ",
        "now!",
    ]
    out: list[str] = []
    for d in deltas:
        out.extend(chunker.feed(d))
    out.extend(chunker.finish())

    joined = " ".join(out)
    assert out[0] == "Value is 33.9 Hz."
    assert out[-1] == "Done now!"
    assert "hidden code" not in joined
    assert "python" not in joined
    assert "**" not in joined


def test_incremental_speech_chunker_holds_mid_formula_spans():
    from ima.audio.speech_filter import IncrementalSpeechChunker

    chunker = IncrementalSpeechChunker()
    deltas = [
        "Set ",
        "$R_1 = 10, ",
        "R_2 = 20\\,\\Omega$. ",
        "Next step.",
    ]
    emitted: list[str] = []
    for idx, d in enumerate(deltas):
        got = chunker.feed(d)
        if idx == 1:
            assert got == [], f"must not split mid-formula, got {got}"
        emitted.extend(got)
    emitted.extend(chunker.finish())
    assert emitted[0] == "Set R1 equals 10, R2 equals 20 ohms."
    assert emitted[-1] == "Next step."

    # Also verify \( ... \) and \[ ... \] are not skipped by backslash handling.
    chunker2 = IncrementalSpeechChunker()
    assert chunker2.feed(r"Try \(a = 1, ") == []
    assert chunker2.feed(r"b = 2\). ") == ["Try a equals 1, b equals 2."]
    assert chunker2.feed("$$\nV = IR\n") == []
    assert chunker2.feed("$$\nDone.") == []
    assert chunker2.finish() == ["V equals IR. Done."]


async def test_speech_stream_pipelines_pcm_synthesis_and_trims_silence(monkeypatch):
    from ima.audio import tts as tts_mod

    # 1. Silence trimmer preserves short (<100 ms) buffers and strips long silence padding
    short_buf = np.zeros(240, dtype=np.float32)
    assert len(tts_mod._trim_pcm_silence(short_buf, 24000)) == 240

    padded = np.zeros(24000, dtype=np.float32)  # 1.0 s at 24 kHz
    padded[8000:12000] = 0.5  # 4000 active samples (~167 ms) surrounded by dead silence
    trimmed = tts_mod._trim_pcm_silence(padded, 24000)
    assert 4000 < len(trimmed) < 6000  # stripped >70% silence while keeping tiny fade margin

    # 2. Pipelined PCM SpeechStream synthesizes chunk 2 concurrently while chunk 1 is playing
    chunk2_synthesized = threading.Event()
    playback_proceed = threading.Event()
    synth_calls: list[str] = []
    stream_calls: list[int] = []

    class FakePcmBackend:
        name = "fake-pcm"

        def synthesize_pcm(self, text: str, stop_ev: threading.Event):
            synth_calls.append(text)
            if len(synth_calls) >= 2:
                chunk2_synthesized.set()
            return np.full(240, 0.3, dtype=np.float32), 24000

        def speak(self, text: str, stop_ev: threading.Event) -> None:
            raise AssertionError("PCM stream should use synthesize_pcm")

        def stop(self) -> None:
            playback_proceed.set()

    def fake_stream(chunks, sr, stop_ev):
        collected: list[int] = []
        for idx, c in enumerate(chunks):
            collected.append(len(c))
            if idx == 0:
                # Wait briefly while chunk 1 plays -> chunk 2 MUST finish pre-synthesis in parallel!
                assert chunk2_synthesized.wait(timeout=1.5)
                playback_proceed.set()
        stream_calls.append(len(collected))

    monkeypatch.setattr(tts_mod, "_stream_pcm_chunks", fake_stream)
    tts = LocalTTS(backends=[FakePcmBackend()])
    stream = tts.open_stream()
    wait_task = asyncio.create_task(stream.wait())
    stream.push("First chunk.")
    stream.push("Second chunk.")
    stream.finish()
    await wait_task

    assert synth_calls == ["First chunk.", "Second chunk."]
    # Single continuous _stream_pcm_chunks pass with chunk1 + gap + chunk2
    assert stream_calls == [3]


async def test_speech_stream_instant_barge_in_and_backend_fallback():
    from ima.audio.tts import LocalTTS

    broken_calls: list[str] = []
    good_spoken: list[str] = []
    started = threading.Event()
    interrupted = threading.Event()

    class BrokenBackend:
        name = "broken"

        def synthesize_pcm(self, text: str, stop_ev: threading.Event):
            broken_calls.append(text)
            raise RuntimeError("transient network error")

        def speak(self, text: str, stop_ev: threading.Event) -> None:
            raise RuntimeError("broken")

        def stop(self) -> None:
            pass

    class SlowFallbackBackend:
        name = "fallback"

        def speak(self, text: str, stop_ev: threading.Event) -> None:
            good_spoken.append(text)
            started.set()
            if text == "Hold here.":
                if stop_ev.wait(5.0):
                    interrupted.set()

        def stop(self) -> None:
            pass

    tts = LocalTTS(backends=[BrokenBackend(), SlowFallbackBackend()])
    stream = tts.open_stream()
    task = asyncio.create_task(stream.wait())
    stream.push("First piece.")
    stream.push("Hold here.")
    stream.push("Never spoken after barge-in.")
    stream.finish()

    await asyncio.to_thread(started.wait, 1.5)
    tts.stop()
    await asyncio.wait_for(task, timeout=1.5)

    assert broken_calls == ["First piece."]
    assert "First piece." in good_spoken
    assert "Never spoken after barge-in." not in good_spoken
    assert tts.backend_name == "fallback"


def test_infer_speech_style_adapts_to_emotion_and_tone():
    from ima.audio.tts import infer_speech_style

    excited = infer_speech_style("Awesome! That boost converter looks super clean!")
    empathetic = infer_speech_style("Oof, sorry — that MOSFET shorted out.")
    curious = infer_speech_style("Want me to check the feedback divider next?")
    warning = infer_speech_style("Watch out — high voltage on that capacitor!")
    warm = infer_speech_style("Click the component button at the top.")

    assert excited.mood == "excited" and excited.edge_rate_delta > 0 and "excited" in excited.gemini_style
    assert empathetic.mood == "empathetic" and empathetic.edge_rate_delta < 0 and "empathetic" in empathetic.gemini_style
    assert curious.mood == "curious" and "curious" in curious.gemini_style
    assert warning.mood == "warning" and "steady" in warning.gemini_style
    assert warm.mood == "warm" and "warm" in warm.gemini_style


def test_gemini_tts_backend_streams_pcm_with_odd_byte_carry_and_style():
    import base64
    import json
    from ima.audio.tts import GeminiTTSBackend

    pcm_i16 = np.array([16384, -16384, 8192, -8192], dtype="<i2").tobytes()
    # Split mid-sample (5 bytes + 3 bytes) to exercise carry buffer alignment
    part1_b64 = base64.b64encode(pcm_i16[:5]).decode("ascii")
    part2_b64 = base64.b64encode(pcm_i16[5:]).decode("ascii")

    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_lines(self):
            def _evt(b64_data: str) -> str:
                return "data: " + json.dumps(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/l16; rate=24000; channels=1",
                                                "data": b64_data,
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )

            yield _evt(part1_b64)
            yield ""
            yield _evt(part2_b64)

    class FakeClient:
        def stream(self, method: str, url: str, *, headers: dict, json: dict):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return FakeResponse()

    backend = GeminiTTSBackend(
        "test-gemini-key",
        model="gemini-3.8-flash-lite-tts",
        voice="Aoede",
        client=FakeClient(),
    )
    chunks = list(backend.stream_pcm("Whoa, nice work!", threading.Event()))

    assert captured["method"] == "POST"
    assert "gemini-3.8-flash-lite-tts:streamGenerateContent?alt=sse" in str(captured["url"])
    assert captured["headers"] == {
        "Content-Type": "application/json",
        "x-goog-api-key": "test-gemini-key",
    }
    payload = captured["json"]
    assert isinstance(payload, dict)
    assert "excited" in payload["contents"][0]["parts"][0]["speech_metadata"]["style"]
    assert payload["generationConfig"]["speechConfig"]["voiceConfig"]["voice"] == "Aoede"

    assert len(chunks) == 2
    combined = np.concatenate([c[0] for c in chunks])
    assert chunks[0][1] == 24000
    assert np.allclose(combined, np.array([0.5, -0.5, 0.25, -0.25], dtype=np.float32), atol=1e-4)


async def test_speech_stream_streams_subchunks_continuously_and_falls_back_on_error(monkeypatch):
    from ima.audio import tts as tts_mod

    chunk_lengths: list[int] = []
    fallback_spoken: list[str] = []

    class BrokenStreamBackend:
        name = "broken-stream"

        def stream_pcm(self, text: str, stop_ev: threading.Event):
            raise RuntimeError("transient 503")
            yield  # pragma: no cover

        def speak(self, text: str, stop_ev: threading.Event) -> None:
            raise RuntimeError("transient 503")

        def stop(self) -> None:
            pass

    class GoodStreamBackend:
        name = "good-stream"

        def stream_pcm(self, text: str, stop_ev: threading.Event):
            for _ in range(3):
                yield np.full(100, 0.2, dtype=np.float32), 24000

        def speak(self, text: str, stop_ev: threading.Event) -> None:
            fallback_spoken.append(text)

        def stop(self) -> None:
            pass

    monkeypatch.setattr(
        tts_mod,
        "_stream_pcm_chunks",
        lambda chunks, sr, stop_ev: chunk_lengths.extend(len(c) for c in chunks),
    )

    tts = LocalTTS(backends=[BrokenStreamBackend(), GoodStreamBackend()])
    stream = tts.open_stream()
    task = asyncio.create_task(stream.wait())
    stream.push("First sentence.")
    stream.push("Second sentence!")
    stream.finish()
    await asyncio.wait_for(task, timeout=1.5)

    assert tts.backend_name == "good-stream"
    assert fallback_spoken == []
    # Expect: [100, 100, 100] (no gaps mid-sentence), then 1 gap (~2280 samples @ 95ms), then [100, 100, 100]
    assert len(chunk_lengths) == 7
    assert chunk_lengths[:3] == [100, 100, 100]
    assert chunk_lengths[3] > 1000
    assert chunk_lengths[4:] == [100, 100, 100]


def test_local_tts_respects_privacy_gate_for_gemini_and_edge(tmp_path, monkeypatch):
    from ima.audio import tts as tts_mod

    tts_no_cloud = LocalTTS(allow_cloud_tts=False, gemini_api_key="secret-key")
    assert tts_no_cloud._cloud_tts_permitted() is False
    assert len(tts_no_cloud._chain) == 4  # pocket-tts, kokoro, piper, sapi only

    tts_local_only = LocalTTS(provider="local", gemini_api_key="secret-key")
    assert tts_local_only._cloud_tts_permitted() is False
    assert len(tts_local_only._chain) == 4

    # Default "auto" MUST NOT use Gemini TTS quota even if a key is set;
    # Pocket TTS is #1, Kokoro #2, free Edge TTS #3.
    order: list[str] = []
    monkeypatch.setattr(tts_mod, "_pocket_factory", lambda **_kw: order.append("pocket") or None)
    monkeypatch.setattr(tts_mod, "_kokoro_factory", lambda **_kw: order.append("kokoro") or None)
    monkeypatch.setattr(tts_mod, "_edge_factory", lambda **_kw: order.append("edge") or None)
    monkeypatch.setattr(tts_mod, "_gemini_tts_factory", lambda **_kw: order.append("gemini") or None)
    monkeypatch.setattr(tts_mod, "_piper_factory", lambda **_kw: order.append("piper") or None)
    monkeypatch.setattr(tts_mod, "_sapi_factory", lambda: order.append("sapi") or None)

    tts_auto = LocalTTS(allow_cloud_tts=True, provider="auto", gemini_api_key="secret-key", model_dir=tmp_path)
    assert tts_auto._cloud_tts_permitted() is True
    assert len(tts_auto._chain) == 5  # pocket, kokoro, edge, piper, sapi
    tts_auto._next_backend(0)
    assert order == ["pocket", "kokoro", "edge", "piper", "sapi"]

    # Explicit provider="gemini" opts into Gemini TTS ahead of Pocket/Kokoro/Edge.
    order.clear()
    tts_gemini = LocalTTS(allow_cloud_tts=True, provider="gemini", gemini_api_key="secret-key", model_dir=tmp_path)
    assert len(tts_gemini._chain) == 6  # gemini, pocket, kokoro, edge, piper, sapi
    tts_gemini._next_backend(0)
    assert order == ["gemini", "pocket", "kokoro", "edge", "piper", "sapi"]


def test_kokoro_backend_blends_voice_styles_by_mood():
    from ima.audio import tts as tts_mod

    style_vectors = {
        "af_heart": np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32),
        "af_bella": np.array([0.0, 1.0, 0.0, 0.0, 0.0], dtype=np.float32),
        "af_nicole": np.array([0.0, 0.0, 1.0, 0.0, 0.0], dtype=np.float32),
        "af_sky": np.array([0.0, 0.0, 0.0, 1.0, 0.0], dtype=np.float32),
        "af_sarah": np.array([0.0, 0.0, 0.0, 0.0, 1.0], dtype=np.float32),
    }
    calls: list[dict[str, object]] = []

    class FakeEngine:
        def get_voice_style(self, name: str):
            return style_vectors[name]

        def create(self, text: str, voice, speed: float = 1.0, lang: str = "en-us", **extra):
            calls.append({"text": text, "voice": voice, "speed": speed, "extra": extra})
            return np.zeros(240, dtype=np.float32), 24000

    backend = object.__new__(tts_mod.KokoroBackend)
    backend._engine = FakeEngine()
    backend._voice = "af_heart"
    backend._speed = 1.0
    backend._mood_vectors = {}
    backend._supports_pause_args = True

    excited_vec = backend._voice_for_mood("excited")
    empathetic_vec = backend._voice_for_mood("empathetic")
    curious_vec = backend._voice_for_mood("curious")
    warning_vec = backend._voice_for_mood("warning")
    warm_vec = backend._voice_for_mood("warm")

    assert np.allclose(excited_vec, np.array([0.60, 0.40, 0.0, 0.0, 0.0], dtype=np.float32))
    assert np.allclose(empathetic_vec, np.array([0.55, 0.0, 0.45, 0.0, 0.0], dtype=np.float32))
    assert np.allclose(curious_vec, np.array([0.65, 0.0, 0.0, 0.35, 0.0], dtype=np.float32))
    assert np.allclose(warning_vec, np.array([0.70, 0.0, 0.0, 0.0, 0.30], dtype=np.float32))
    assert np.allclose(warm_vec, np.array([0.75, 0.25, 0.0, 0.0, 0.0], dtype=np.float32))

    backend._create_samples("Awesome! Everything works!")
    backend._create_samples("Oof — sorry that failed.")
    assert calls[0]["speed"] > 1.0 and np.allclose(calls[0]["voice"], excited_vec)
    assert calls[1]["speed"] < 1.0 and np.allclose(calls[1]["voice"], empathetic_vec)
    assert calls[1]["text"] == "Oof, sorry that failed."
    assert calls[1]["extra"]["clause_pause"] > calls[0]["extra"]["clause_pause"]


def test_kokoro_text_conditioning_and_natural_breath_gaps():
    from ima.audio import tts as tts_mod

    assert tts_mod._prepare_kokoro_text("Right up top — or just tap F2.") == "Right up top, or just tap F2."
    assert tts_mod._prepare_kokoro_text("Hold on--let's check R1.") == "Hold on, let's check R1."
    assert tts_mod._prepare_kokoro_text("Wait…let me zoom in.") == "Wait... let me zoom in."

    gap_ellipsis = tts_mod._inter_chunk_gap_seconds("Hold on...")
    gap_sentence = tts_mod._inter_chunk_gap_seconds("All set.")
    gap_dash = tts_mod._inter_chunk_gap_seconds("Right up top —")
    gap_comma = tts_mod._inter_chunk_gap_seconds("So first,")
    gap_mid = tts_mod._inter_chunk_gap_seconds("running")
    assert gap_ellipsis > gap_sentence > gap_dash > gap_comma > gap_mid


def test_pocket_tts_backend_streams_chunks_and_respects_barge_in():
    from ima.audio.tts import PocketTTSBackend

    pulled: list[int] = []

    class FakeTensorLike:
        def __init__(self, arr: np.ndarray) -> None:
            self._arr = arr

        def detach(self):
            return self

        def cpu(self):
            return self

        def numpy(self) -> np.ndarray:
            return self._arr

    class FakePocketModel:
        sample_rate = 24000

        def get_state_for_audio_prompt(self, voice: str):
            return {"voice": voice}

        def generate_audio_stream(self, state, text: str):
            assert state == {"voice": "alba"}
            assert text == "Right up top — or just tap F2."
            for i in range(3):
                pulled.append(i)
                yield FakeTensorLike(np.full(160, 0.25 * (i + 1), dtype=np.float32))

    backend = PocketTTSBackend(voice="alba", model=FakePocketModel())
    chunks = list(backend.stream_pcm("Right up top — or just tap F2.", threading.Event()))
    assert len(chunks) == 3
    assert all(sr == 24000 and c.dtype == np.float32 and c.size == 160 for c, sr in chunks)
    assert pulled == [0, 1, 2]

    # Setting stop_event mid-stream aborts before pulling later chunks
    pulled.clear()
    stop_ev = threading.Event()
    got_before_stop: list[int] = []
    for c, _sr in backend.stream_pcm("Right up top — or just tap F2.", stop_ev):
        got_before_stop.append(c.size)
        stop_ev.set()
    assert got_before_stop == [160]
    assert pulled == [0, 1]  # loop saw stop_ev at chunk 1 and returned before chunk 2


def test_local_tts_prewarm_resolves_first_backend_in_background(monkeypatch):
    from ima.audio import tts as tts_mod

    resolved_ev = threading.Event()
    calls = [0]

    class FakeWarmed:
        name = "pocket-tts"

        def speak(self, text: str, stop_event: threading.Event) -> None:
            pass

        def stop(self) -> None:
            pass

    def fake_pocket(**_kw):
        calls[0] += 1
        resolved_ev.set()
        return FakeWarmed()

    monkeypatch.setattr(tts_mod, "_pocket_factory", fake_pocket)
    tts = LocalTTS(provider="local")
    tts.prewarm()
    assert resolved_ev.wait(timeout=2.0)
    # Give _next_backend a moment to store _name after factory returns
    deadline = time.monotonic() + 1.0
    while tts.backend_name != "pocket-tts" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tts.backend_name == "pocket-tts"
    tts.prewarm()  # idempotent: does not run factory twice
    time.sleep(0.05)
    assert calls[0] == 1
