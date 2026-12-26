"""Unit tests for Phase 1A: MicHub, SteerListener, and shared-hub WakeWordListener / AudioRecorder."""

from __future__ import annotations

import io
import sys
import threading
import time
import types
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from ima.audio import wake_word as wake_mod
from ima.audio.mic_hub import MicHub
from ima.audio.recorder import AudioRecorder, SharedMicRingBuffer, rms_level
from ima.audio.steer_listener import SteerListener
from ima.audio.wake_word import OWW_FRAME_SAMPLES, WakeWordListener
from ima.config import ImaSettings

SR = 16000
BLOCK = 512  # 32 ms @ 16 kHz


def _tone_pcm16(amplitude: int, *, samples: int = BLOCK, freq: float = 240.0) -> bytes:
    t = np.arange(samples, dtype=np.float64)
    arr = (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype("<i2")
    return arr.tobytes()


def _silence_pcm16(samples: int = BLOCK) -> bytes:
    return np.zeros(samples, dtype="<i2").tobytes()


class _FakeHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        self.callback = callback
        return True

    def stop(self) -> None:
        pass


# ---------------------------------------------------------------------- MicHub


def test_mic_hub_fanout_pre_roll_and_exception_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    assert hub.is_running is False
    assert hub.shared_ring.using_rust is False

    seen_a: list[tuple[int, float]] = []
    seen_b: list[tuple[int, float]] = []

    def sub_a(pcm: bytes, rms: float) -> None:
        seen_a.append((len(pcm), rms))

    def sub_boom(pcm: bytes, rms: float) -> None:
        raise RuntimeError("subscriber crashed")

    def sub_b(pcm: bytes, rms: float) -> None:
        seen_b.append((len(pcm), rms))

    hub.subscribe("a", sub_a)
    hub.subscribe("boom", sub_boom)
    hub.subscribe("b", sub_b)

    tone = _tone_pcm16(10000)
    # Odd trailing byte must be safely truncated.
    hub.feed_pcm16(tone + b"\x7f")
    hub.feed_pcm16(_silence_pcm16())

    assert len(seen_a) == 2
    assert len(seen_b) == 2
    assert seen_a[0][0] == BLOCK * 2
    assert seen_a[0][1] == pytest.approx(rms_level(np.frombuffer(tone, dtype="<i2")), abs=1e-5)
    assert seen_a[1] == (BLOCK * 2, 0.0)
    assert seen_b == seen_a

    # Pre-roll snapshot without clearing preserves ring contents.
    pre1 = hub.get_pre_roll_pcm16(clear=False)
    assert pre1 == tone + _silence_pcm16()
    pre2 = hub.get_pre_roll_pcm16(clear=True)
    assert pre2 == pre1
    assert hub.get_pre_roll_pcm16() == b""

    # Unsubscribe removes only the targeted subscriber.
    hub.unsubscribe("a")
    hub.feed_pcm16(tone)
    assert len(seen_a) == 2
    assert len(seen_b) == 3


def test_mic_hub_rust_ring_and_rms_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMA_DISABLE_RUST", raising=False)
    from ima.rust_bridge import rust_module

    rs = rust_module()
    if rs is None or not hasattr(rs, "AudioRingBuffer"):
        pytest.skip("_ima_rust not built in this environment")

    hub_rs = MicHub(sample_rate=SR, blocksize=BLOCK)
    assert hub_rs.shared_ring.using_rust is True
    got_rs: list[float] = []
    hub_rs.subscribe("rs", lambda _p, r: got_rs.append(r))
    tone = _tone_pcm16(8500)
    hub_rs.feed_pcm16(tone)
    assert hub_rs.get_pre_roll_pcm16(clear=False) == tone

    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub_py = MicHub(sample_rate=SR, blocksize=BLOCK)
    assert hub_py.shared_ring.using_rust is False
    got_py: list[float] = []
    hub_py.subscribe("py", lambda _p, r: got_py.append(r))
    hub_py.feed_pcm16(tone)
    assert hub_py.get_pre_roll_pcm16(clear=False) == tone
    assert got_rs[0] == pytest.approx(got_py[0], abs=1e-5)


def test_mic_hub_thread_safe_concurrent_feed_and_subscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    errors: list[BaseException] = []
    received = [0]
    count_lock = threading.Lock()

    def steady_sub(_pcm: bytes, _rms: float) -> None:
        with count_lock:
            received[0] += 1

    hub.subscribe("steady", steady_sub)
    chunk = _tone_pcm16(4000)

    def feeder() -> None:
        try:
            for _ in range(80):
                hub.feed_pcm16(chunk)
        except BaseException as exc:
            errors.append(exc)

    def churner() -> None:
        try:
            for i in range(80):
                name = f"tmp_{i % 5}"
                hub.subscribe(name, lambda _p, _r: None)
                _ = hub.get_pre_roll_pcm16(clear=False)
                hub.unsubscribe(name)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=feeder)
    t2 = threading.Thread(target=churner)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert errors == []
    assert received[0] == 80
    assert len(hub.get_pre_roll_pcm16()) > 0


def test_mic_hub_start_stop_with_mocked_sounddevice_and_missing_hardware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    captured_cb: dict[str, Any] = {}
    lifecycle: list[str] = []

    class _FakeInputStream:
        def __init__(self, **kwargs: Any) -> None:
            captured_cb["kwargs"] = kwargs
            captured_cb["cb"] = kwargs["callback"]
            lifecycle.append("init")

        def start(self) -> None:
            lifecycle.append("start")

        def stop(self) -> None:
            lifecycle.append("stop")

        def close(self) -> None:
            lifecycle.append("close")

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(InputStream=_FakeInputStream))

    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    got: list[float] = []
    hub.subscribe("spy", lambda _p, r: got.append(r))

    assert hub.start() is True
    assert hub.is_running is True
    # Idempotent second start does not reopen PortAudio stream.
    assert hub.start() is True
    assert lifecycle == ["init", "start"]

    # Simulate PortAudio delivering an (N, 1) int16 numpy buffer to the stream callback.
    arr = np.frombuffer(_tone_pcm16(9000), dtype="<i2").reshape(-1, 1)
    captured_cb["cb"](arr, BLOCK, None, None)
    assert len(got) == 1 and got[0] > 0.15

    hub.stop()
    assert hub.is_running is False
    assert lifecycle == ["init", "start", "stop", "close"]
    hub.stop()  # idempotent

    # Broken/absent audio device degrades cleanly to False without raising.
    def _boom_stream(**_kw: Any) -> Any:
        raise OSError("No default input device")

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(InputStream=_boom_stream))
    hub2 = MicHub(sample_rate=SR, blocksize=BLOCK)
    assert hub2.start() is False
    assert hub2.is_running is False
    assert "input device" in (hub2.last_error or "")


# --------------------------------------------------------------- SteerListener


def test_steer_listener_onset_hold_latency_partials_and_full_utterance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)

    events: list[tuple[str, Any]] = []
    hold_ts: list[float] = []
    stt_calls: list[tuple[int, int]] = []

    class _FakeLocalSTT:
        def transcribe_pcm16(self, samples: np.ndarray, sample_rate: int = SR) -> str:
            assert isinstance(samples, np.ndarray)
            assert samples.dtype == np.int16
            stt_calls.append((int(samples.size), int(sample_rate)))
            # Partial during early speech vs final on full utterance
            if samples.size < int(0.8 * SR):
                return "wait wrong"
            return "wait wrong email, open the second one"

    listener = SteerListener(
        hub,
        _FakeLocalSTT(),
        on_voice_hold=lambda: (hold_ts.append(time.perf_counter()), events.append(("hold", None))),
        on_voice_release=lambda: events.append(("release", None)),
        on_partial=lambda text: events.append(("partial", text)),
        on_steer_text=lambda text: events.append(("steer", text)),
        min_speech_ms=200,
        silence_ms=500,
        loopback_guard=False,
    )
    assert listener.start() is True
    assert listener.is_holding is False

    # 256 ms quiet room baseline (8 x 32 ms)
    for _ in range(8):
        hub.feed_pcm16(_silence_pcm16())
    assert listener.is_holding is False
    assert events == []

    # Feed 6 voiced blocks (192 ms < 200 ms): must NOT hold yet
    loud = _tone_pcm16(10000)
    for _ in range(6):
        hub.feed_pcm16(loud)
    assert listener.is_holding is False
    assert events == []

    # 7th voiced block crosses 224 ms >= 200 ms -> immediate hold (<50ms)
    t_cross = time.perf_counter()
    hub.feed_pcm16(loud)
    assert listener.is_holding is True
    assert len(hold_ts) == 1
    assert (hold_ts[0] - t_cross) * 1000.0 < 50.0
    assert events[0] == ("hold", None)

    # Continue talking (~12 more blocks = 384 ms -> triggers periodic partial at >=350ms)
    for _ in range(12):
        hub.feed_pcm16(loud)
    assert listener.is_holding is True
    assert ("partial", "wait wrong") in events

    # Trailing silence >= 500 ms (16 x 32 ms = 512 ms) -> endpoint -> release -> steer_text
    for _ in range(16):
        hub.feed_pcm16(_silence_pcm16())

    assert listener.is_holding is False
    assert ("release", None) in events
    assert ("steer", "wait wrong email, open the second one") in events
    # Verify steer text is emitted BEFORE voice hold release (no unprotected (hold=False, pending=False) gap)
    rel_idx = events.index(("release", None))
    steer_idx = events.index(("steer", "wait wrong email, open the second one"))
    assert steer_idx < rel_idx
    assert len(stt_calls) >= 2
    listener.stop()


def test_steer_listener_rejects_short_click_under_200ms_and_empty_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)

    holds: list[int] = []
    releases: list[int] = []
    steers: list[str] = []
    stt_calls: list[int] = []

    class _NoiseSTT:
        def transcribe_pcm16(self, samples: np.ndarray, sample_rate: int = SR) -> str:
            stt_calls.append(int(samples.size))
            return "[BLANK_AUDIO]"

    listener = SteerListener(
        hub,
        _NoiseSTT(),
        on_voice_hold=lambda: holds.append(1),
        on_voice_release=lambda: releases.append(1),
        on_partial=lambda _t: None,
        on_steer_text=steers.append,
        min_speech_ms=200,
        silence_ms=500,
        loopback_guard=False,
    )
    listener.start()

    # Baseline silence
    for _ in range(8):
        hub.feed_pcm16(_silence_pcm16())

    # 1. Short click: 4 blocks = 128 ms (< 200 ms), followed by 640 ms silence
    for _ in range(4):
        hub.feed_pcm16(_tone_pcm16(12000))
    for _ in range(20):
        hub.feed_pcm16(_silence_pcm16())

    assert listener.is_holding is False
    assert holds == []
    assert releases == []
    assert steers == []
    assert stt_calls == []  # Short click never even invokes STT!

    # 2. Longer non-speech noise (>= 200 ms) where STT returns "[BLANK_AUDIO]" -> holds, then releases WITHOUT steer
    for _ in range(8):  # 256 ms
        hub.feed_pcm16(_tone_pcm16(11000))
    assert listener.is_holding is True
    assert len(holds) == 1

    for _ in range(18):  # 576 ms silence
        hub.feed_pcm16(_silence_pcm16())

    assert listener.is_holding is False
    assert len(holds) == 1
    assert len(releases) == 1
    assert steers == []
    assert len(stt_calls) >= 1
    listener.stop()


def test_steer_listener_rejects_single_alnum_char_and_supports_wav_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)

    wav_seen: list[bytes] = []
    responses = iter(["a", "stop that"])
    holds: list[int] = []
    releases: list[int] = []
    steers: list[str] = []

    class _WavOnlySTT:
        def transcribe_wav_bytes(self, wav_bytes: bytes) -> str:
            wav_seen.append(wav_bytes)
            return next(responses)

    listener = SteerListener(
        hub,
        _WavOnlySTT(),
        on_voice_hold=lambda: holds.append(1),
        on_voice_release=lambda: releases.append(1),
        on_partial=lambda _t: pytest.fail("WAV-only STT should not emit partials"),
        on_steer_text=steers.append,
        min_speech_ms=200,
        silence_ms=400,
        loopback_guard=False,
    )
    listener.start()

    # Utterance 1 -> "a" (< 2 alnum chars) -> release only, no steer
    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(9000))
    for _ in range(15):
        hub.feed_pcm16(_silence_pcm16())
    assert len(holds) == 1 and len(releases) == 1
    assert steers == []
    assert len(wav_seen) == 1 and wav_seen[0][:4] == b"RIFF"

    # Utterance 2 -> "stop that" -> release + steer
    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(9000))
    for _ in range(15):
        hub.feed_pcm16(_silence_pcm16())
    assert len(holds) == 2 and len(releases) == 2
    assert steers == ["stop that"]
    listener.stop()


def test_steer_listener_set_muted_gating_and_release_on_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    holds: list[int] = []
    releases: list[int] = []
    steers: list[str] = []

    class _SimpleSTT:
        def transcribe_pcm16(self, _s: np.ndarray, _sr: int = SR) -> str:
            return "change the subject"

    listener = SteerListener(
        hub,
        _SimpleSTT(),
        on_voice_hold=lambda: holds.append(1),
        on_voice_release=lambda: releases.append(1),
        on_partial=lambda _t: None,
        on_steer_text=steers.append,
        min_speech_ms=200,
        silence_ms=400,
        loopback_guard=False,
    )
    listener.start()

    # While muted (e.g. TTS speaking), loud audio is completely ignored.
    listener.set_muted(True)
    for _ in range(12):
        hub.feed_pcm16(_tone_pcm16(14000))
    for _ in range(16):
        hub.feed_pcm16(_silence_pcm16())
    assert listener.is_holding is False
    assert holds == [] and releases == [] and steers == []

    # Unmute -> speech triggers hold -> mute mid-hold releases cleanly without firing steer
    listener.set_muted(False)
    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(10000))
    assert listener.is_holding is True
    assert len(holds) == 1

    listener.set_muted(True)
    assert listener.is_holding is False
    assert len(releases) == 1
    assert steers == []

    # Unmute again -> full utterance works normally
    listener.set_muted(False)
    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(10000))
    for _ in range(15):
        hub.feed_pcm16(_silence_pcm16())
    assert steers == ["change the subject"]
    listener.stop()


def test_steer_listener_loopback_guard_bumps_onset_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    loopback_level = [0.0]
    holds: list[int] = []
    releases: list[int] = []
    steers: list[str] = []

    class _STT:
        def transcribe_pcm16(self, _s: np.ndarray, _sr: int = SR) -> str:
            return "pause right there"

    listener = SteerListener(
        hub,
        _STT(),
        on_voice_hold=lambda: holds.append(1),
        on_voice_release=lambda: releases.append(1),
        on_partial=lambda _t: None,
        on_steer_text=steers.append,
        min_speech_ms=200,
        silence_ms=400,
        loopback_guard=True,
        loopback_rms_provider=lambda: loopback_level[0],
    )
    listener.start()

    quiet_thresh = listener.current_onset_threshold
    assert quiet_thresh == pytest.approx(0.008, abs=1e-6)

    # Loud desktop playback (0.25 RMS) bumps onset threshold well above moderate speaker bleed (~0.06 RMS)
    loopback_level[0] = 0.25
    bumped_thresh = listener.current_onset_threshold
    assert bumped_thresh > quiet_thresh + 0.10

    # Moderate speaker bleed (~amp 3000 -> RMS ~0.065) must NOT trigger voice hold while loopback is loud
    bleed = _tone_pcm16(3000)
    for _ in range(12):
        hub.feed_pcm16(bleed)
    assert listener.is_holding is False
    assert holds == []

    # Near-field direct user speech (~amp 14000 -> RMS ~0.30 > bumped_thresh) STILL triggers voice hold!
    user_voice = _tone_pcm16(14000)
    for _ in range(8):
        hub.feed_pcm16(user_voice)
    assert listener.is_holding is True
    assert len(holds) == 1

    for _ in range(15):
        hub.feed_pcm16(_silence_pcm16())
    assert listener.is_holding is False
    assert steers == ["pause right there"]

    # When desktop playback stops, onset threshold drops back to baseline
    loopback_level[0] = 0.0
    assert listener.current_onset_threshold == pytest.approx(quiet_thresh, abs=1e-6)
    listener.stop()


def test_steer_listener_async_transcribe_non_blocking_and_stop_releases_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    done = threading.Event()
    steers: list[str] = []
    releases: list[int] = []

    class _SlowSTT:
        def transcribe_pcm16(self, _s: np.ndarray, _sr: int = SR) -> str:
            time.sleep(0.03)
            return "use dark mode"

    listener = SteerListener(
        hub,
        _SlowSTT(),
        on_voice_hold=lambda: None,
        on_voice_release=lambda: releases.append(1),
        on_partial=lambda _t: None,
        on_steer_text=lambda t: (steers.append(t), done.set()),
        min_speech_ms=200,
        silence_ms=400,
        loopback_guard=False,
        async_transcribe=True,
    )
    listener.start()

    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(10000))
    t0 = time.perf_counter()
    for _ in range(15):
        hub.feed_pcm16(_silence_pcm16())
    feed_ms = (time.perf_counter() - t0) * 1000.0
    # Async finalize must not block feed_pcm16
    assert feed_ms < 25.0
    assert done.wait(timeout=2.0)
    assert steers == ["use dark mode"]
    assert len(releases) == 1

    # Calling stop() while holding cleanly invokes on_voice_release
    for _ in range(8):
        hub.feed_pcm16(_tone_pcm16(10000))
    assert listener.is_holding is True
    listener.stop()
    assert listener.is_holding is False
    assert len(releases) == 2


# --------------------------- WakeWordListener & AudioRecorder with MicHub


def test_wake_word_listener_consumes_shared_mic_hub_without_portaudio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")

    # Fail loudly if anything tries to open a raw sounddevice.InputStream!
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        types.SimpleNamespace(
            InputStream=lambda **_kw: pytest.fail("WakeWordListener must not open InputStream with mic_hub")
        ),
    )

    kws_dir = tmp_path / "models" / "kws" / "sherpa-onnx-kws-test"
    kws_dir.mkdir(parents=True)
    (kws_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    (kws_dir / "bpe.model").write_bytes(b"stub")

    detected_ev = threading.Event()
    processed_chunks: list[int] = []
    resets = [0]

    class _FakeSherpaDet:
        def __init__(self, _dir, _phrase, *, on_detect, **_kw) -> None:  # noqa: ANN001
            self._on_detect = on_detect
            self._fired = False

        def reset(self) -> None:
            resets[0] += 1

        def process(self, frame: np.ndarray) -> str | None:
            processed_chunks.append(int(frame.size))
            if not self._fired and len(processed_chunks) >= 2:
                self._fired = True
                self._on_detect()
                detected_ev.set()
                return "HEY_IMA"
            return None

    monkeypatch.setattr(wake_mod, "_load_sherpa_onnx", lambda: object())
    monkeypatch.setattr(wake_mod, "SherpaKwsDetector", _FakeSherpaDet)

    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    events: list[str] = []
    listener = WakeWordListener(
        events.append,
        ImaSettings(data_dir=tmp_path, wake_word_enabled=True),
        hotkey_backend=_FakeHotkey(),
        mic_hub=hub,
    )
    assert listener.shared_ring is hub.shared_ring

    listener.start()
    try:
        assert listener.wake_word_active is True
        # Feed 8 x 512 = 4096 samples -> re-chunked cleanly into 3 x 1280 OWW/Sherpa frames!
        for _ in range(8):
            hub.feed_pcm16(_tone_pcm16(8000))
        assert detected_ev.wait(timeout=2.0)
        assert events == ["wake_word"]
        assert all(sz == OWW_FRAME_SAMPLES for sz in processed_chunks)

        # Pause/resume are instant without PortAudio contention
        t0 = time.perf_counter()
        listener.pause()
        assert (time.perf_counter() - t0) * 1000.0 < 50.0
        assert listener.wake_word_active is False

        pre_roll = listener.get_pre_roll_pcm16()
        assert pre_roll.dtype == np.int16 and pre_roll.size > 0

        listener.resume()
        assert listener.wake_word_active is True
        for _ in range(3):
            hub.feed_pcm16(_tone_pcm16(4000))
        deadline = time.monotonic() + 1.5
        while resets[0] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert resets[0] >= 1
    finally:
        listener.stop()

    # Stopping WakeWordListener does NOT wipe MicHub's shared ring buffer.
    assert len(hub.shared_ring) > 0


def test_audio_recorder_consumes_shared_mic_hub_and_coexists_with_steer_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        types.SimpleNamespace(
            InputStream=lambda **_kw: pytest.fail("AudioRecorder must not open InputStream with mic_hub")
        ),
    )

    hub = MicHub(sample_rate=SR, blocksize=BLOCK)

    # Also attach a muted/active SteerListener on the same MicHub to verify multi-subscriber coexistence
    steer_holds: list[int] = []
    steer = SteerListener(
        hub,
        None,
        on_voice_hold=lambda: steer_holds.append(1),
        on_voice_release=lambda: None,
        on_partial=lambda _t: None,
        on_steer_text=lambda _t: None,
        min_speech_ms=200,
        silence_ms=500,
        loopback_guard=False,
    )
    steer.start()

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=450,
        noise_escape_enabled=False,
        use_room_ear=False,
        mic_hub=hub,
    )
    result: dict[str, bytes] = {}

    def _run_rec() -> None:
        result["wav"] = rec.record_until_silence(max_seconds=4.0)

    rec_thread = threading.Thread(target=_run_rec, daemon=True)
    rec_thread.start()
    # Brief yield so AudioRecorder subscribes before frames arrive
    time.sleep(0.03)

    # Feed 512-sample blocks (32ms) -> AudioRecorder re-chunks cleanly to 480-sample (30ms) frames!
    for _ in range(4):
        hub.feed_pcm16(_silence_pcm16())
    for _ in range(12):  # 384 ms speech
        hub.feed_pcm16(_tone_pcm16(9500))
    for _ in range(25):  # 800 ms trailing silence
        hub.feed_pcm16(_silence_pcm16())

    rec_thread.join(timeout=3.0)
    assert not rec_thread.is_alive()

    wav_bytes = result.get("wav", b"")
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert (wf.getnchannels(), wf.getframerate(), wf.getsampwidth()) == (1, SR, 2)
        assert wf.getnframes() >= int(0.35 * SR)

    # SteerListener simultaneously received the same speech from the shared hub!
    assert len(steer_holds) == 1
    steer.stop()
