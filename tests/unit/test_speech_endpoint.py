"""Unit tests for OsmoDive RoomEar VAD, smart incomplete endpointing, and recorder integration."""

from __future__ import annotations

import io
import threading
import time
import wave

import numpy as np
import pytest

from ima.audio.recorder import AudioRecorder
from ima.audio.speech_endpoint import (
    RoomEar,
    incomplete_pause_seconds,
    is_stop_phrase,
    is_too_short_click,
)
from ima.config import ImaSettings

SR = 16000
FRAME = 480  # 30 ms @ 16 kHz


def _tone(amplitude: int, *, freq: float = 220.0, length: int = FRAME) -> np.ndarray:
    t = np.arange(length, dtype=np.float64)
    return (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype(np.int16)


def _wav_duration_ms(wav_bytes: bytes) -> float:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return (wf.getnframes() / wf.getframerate()) * 1000.0


# ------------------------------------------------------------------ config defaults


def test_config_vad_defaults_match_osmodive_spec(tmp_path) -> None:
    s = ImaSettings(data_dir=tmp_path)
    assert s.vad_noise_escape_enabled is False
    assert s.vad_silence_ms == 1200
    assert s.vad_adaptive_silence_ms == 1000
    assert s.vad_smart_endpoint_enabled is True
    assert s.vad_unfinished_silence_ms == 2200
    assert s.vad_max_record_seconds == 40.0


# ------------------------------------------------------------------ RoomEar


def test_room_ear_learns_floor_after_four_50ms_bins_and_adapts_to_fan_jump() -> None:
    ear = RoomEar()
    # 10 ms frames: 5 frames = 50 ms average bin; 3 bins (15 frames) -> floor still 0.0
    for _ in range(15):
        assert ear.feed(0.005, frame_s=0.01) is None
    assert ear.floor == 0.0

    # 4th bin completes at frame 20 -> floor snaps to 0.005
    for _ in range(5):
        assert ear.feed(0.005, frame_s=0.01) is None
    assert ear.floor == pytest.approx(0.005, abs=1e-9)
    assert ear.threshold(voiced=False) == pytest.approx(0.015, abs=1e-9)

    # Fan jumps to 0.02; floor stays at 0.005 until all 60 old bins roll out (~3.0 s)
    for _ in range(290):
        ear.feed(0.02, frame_s=0.01)
    assert ear.floor == pytest.approx(0.005, abs=1e-9)

    for _ in range(10):
        ear.feed(0.02, frame_s=0.01)
    assert ear.floor == pytest.approx(0.02, abs=1e-9)
    assert ear.threshold(voiced=False) == pytest.approx(0.06, abs=1e-9)


def test_room_ear_onset_offset_edges_and_soft_consonant_hysteresis() -> None:
    ear = RoomEar()
    # 30 ms frames: 1 frame above threshold (0.03s < 0.039s) must NOT begin
    assert ear.feed(0.08, frame_s=0.03) is None
    assert ear.voiced is False

    # 2nd consecutive frame (0.06s >= 0.039s) begins
    assert ear.feed(0.08, frame_s=0.03) == "began"
    assert ear.voiced is True
    assert ear.onset is not None
    assert ear.onset == pytest.approx(0.0, abs=1e-6)
    loud_peak = ear.loudest

    # Soft trailing consonant ('s'/'f'/'th') well below start_thresh (0.006)
    # stays voiced while >= max(0.0025, floor*1.8, loudest*0.10)
    ear2 = RoomEar()
    # Learn quiet room baseline (0.0005) over 4x 50ms bins (8x 30ms frames)
    for _ in range(8):
        assert ear2.feed(0.0005, frame_s=0.03) is None
    assert ear2.floor == pytest.approx(0.0005, abs=1e-9)
    assert ear2.feed(0.04, frame_s=0.03) is None
    assert ear2.feed(0.04, frame_s=0.03) == "began"
    soft_s = 0.0045  # below 0.006 start line, above 0.04 * 0.10 = 0.004
    for _ in range(10):
        assert ear2.feed(soft_s, frame_s=0.03) is None
    assert ear2.voiced is True
    assert ear2.loudest < 0.04  # decaying peak

    # True silence ends after 4x 30ms frames (0.12s >= 0.119s)
    assert ear.feed(0.0, frame_s=0.03) is None
    assert ear.feed(0.0, frame_s=0.03) is None
    assert ear.feed(0.0, frame_s=0.03) is None
    assert ear.feed(0.0, frame_s=0.03) == "ended"
    assert ear.voiced is False
    assert ear.loudest < loud_peak

    ear.reset()
    assert ear.voiced is False
    assert ear.onset is None
    assert ear.last_voice is None
    assert ear.quiet == 0.0
    assert ear.floor == 0.0
    assert ear.loudest == 0.0


def test_room_ear_decay_matches_10ms_and_30ms_frame_rates() -> None:
    ear_10 = RoomEar()
    ear_30 = RoomEar()
    ear_10.feed(0.5, frame_s=0.01)
    ear_30.feed(0.5, frame_s=0.03)
    # Bring both to the exact same elapsed time (0.30s after peak)
    for _ in range(30):
        ear_10.feed(0.0, frame_s=0.01)
    for _ in range(10):
        ear_30.feed(0.0, frame_s=0.03)
    assert ear_10.loudest == pytest.approx(ear_30.loudest, rel=1e-6)


# ------------------------------------------------------------------ incomplete pause + helpers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 1.2),
        ("   ", 1.2),
        ("open Chrome and", 2.2),
        ("uhh wait um", 2.2),
        ("copy this to", 2.2),
        ("I want to check the", 2.2),
        ("search cats,", 1.6),
        ("open my project...", 1.6),
        ("wait a second…", 1.6),
        ("tell me-", 1.6),
        ("open", 1.6),
        ("please", 1.6),
        ("open Chrome", 0.6),
        ("Launch VSCode", 0.6),
        ("switch to spotify", 0.6),
        ("go to settings", 0.6),
        ("what is the weather", 1.2),
        ("open something unusual", 1.2),
        ("open Chrome,", 1.6),
        ("open Chrome and", 2.2),
    ],
)
def test_incomplete_pause_seconds_cases(text: str, expected: float) -> None:
    assert incomplete_pause_seconds(text) == pytest.approx(expected)


def test_is_stop_phrase_and_too_short_click() -> None:
    for phrase in ("stop", "Stop!", "stop now", "cancel.", "never mind", "nevermind", "Please, stop!"):
        assert is_stop_phrase(phrase) is True
    for phrase in ("stop the music", "don't stop", "can you cancel my alarm", ""):
        assert is_stop_phrase(phrase) is False

    assert is_too_short_click(0.0) is True
    assert is_too_short_click(0.149) is True
    assert is_too_short_click(0.15) is False
    assert is_too_short_click(0.45) is False


# ------------------------------------------------------------------ AudioRecorder integration


def test_recorder_keeps_recording_across_mid_sentence_pause_and_stitches_second_half() -> None:
    partial_done = threading.Event()
    calls: list[int] = []

    def partial_stt(wav_bytes: bytes) -> str:
        calls.append(len(wav_bytes))
        partial_done.set()
        return "open Chrome and"

    def source(frame_len: int, _cancel):
        assert frame_len == FRAME
        # 5 frames silence, 10 frames speech part 1, 50 frames pause (1.5s > 1.2s base, < 2.2s unfinished),
        # 10 frames speech part 2, 60 frames trailing silence (1.8s > 1.2s reset base)
        for _ in range(5):
            yield _tone(0)
        for _ in range(10):
            yield _tone(9000)
        for i in range(50):
            yield _tone(0)
            if i == 15:
                # Ensure background partial STT finishes before hitting 1.2s base pause
                partial_done.wait(timeout=2.0)
        for _ in range(10):
            yield _tone(8500)
        for _ in range(60):
            yield _tone(0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        unfinished_silence_ms=2200,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0, partial_stt_fn=partial_stt)
    assert wav_bytes[:4] == b"RIFF"
    assert len(calls) >= 2  # checked pause 1 (unfinished) and pause 2 (after speech resumed)
    # 5 lead + 10 speech1 + 50 pause + 10 speech2 + ~8 tail_keep (240ms) = ~83 frames (~2490ms)
    duration_ms = _wav_duration_ms(wav_bytes)
    assert duration_ms >= 2300.0


def test_recorder_stops_immediately_on_stop_partial_phrase() -> None:
    partial_done = threading.Event()
    consumed = [0]

    def partial_stt(_wav_bytes: bytes) -> str:
        partial_done.set()
        return "stop"

    def source(frame_len: int, _cancel):
        for _ in range(5):
            consumed[0] += 1
            yield _tone(0)
        for _ in range(10):
            consumed[0] += 1
            yield _tone(9000)
        for i in range(100):
            consumed[0] += 1
            yield _tone(0)
            if i == 12:
                partial_done.wait(timeout=2.0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=2000,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0, partial_stt_fn=partial_stt)
    assert wav_bytes[:4] == b"RIFF"
    # Stopped right after partial returned (~5 + 10 + 14 = 29 frames, far below 5 + 10 + 67 = 82)
    assert consumed[0] < 40


def test_recorder_rejects_short_click_under_150ms_and_keeps_listening() -> None:
    frames = (
        [_tone(0)] * 5
        + [_tone(12000)] * 4  # 120 ms click (< 150 ms)
        + [_tone(0)] * 15  # 450 ms quiet (>= 350 ms) -> resets back to listening
        + [_tone(9000)] * 10  # real speech (300 ms)
        + [_tone(0)] * 60
    )

    def source(frame_len: int, _cancel):
        for f in frames:
            yield f

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0)
    assert wav_bytes[:4] == b"RIFF"
    # Real speech burst is 300ms + up to 500ms pre-roll + 240ms tail (~1040ms), NOT starting at the click (~1600ms+)
    duration_ms = _wav_duration_ms(wav_bytes)
    assert duration_ms < 1200.0

    # Pure short click followed by silence returns empty bytes
    click_only = [_tone(0)] * 5 + [_tone(12000)] * 3 + [_tone(0)] * 40
    rec2 = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        no_speech_timeout_s=1.0,
        noise_escape_enabled=False,
        frame_source=lambda _n, _c: iter(click_only),
    )
    assert rec2.record_until_silence(max_seconds=5.0) == b""


def test_recorder_partial_stt_exception_falls_back_cleanly() -> None:
    done = threading.Event()

    def broken_partial(_wav_bytes: bytes) -> str:
        done.set()
        raise RuntimeError("stt boom")

    def source(frame_len: int, _cancel):
        for _ in range(5):
            yield _tone(0)
        for _ in range(10):
            yield _tone(9000)
        for i in range(80):
            yield _tone(0)
            if i == 12:
                done.wait(timeout=2.0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=600,
        noise_escape_enabled=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=5.0, partial_stt_fn=broken_partial)
    assert wav_bytes[:4] == b"RIFF"
    assert rec.last_error is None


def test_recorder_noise_escape_peak_decay_and_steady_reset_preserve_quiet_speech() -> None:
    # Brief loud chime/syllable (amp=20000), then quiet steady speech (amp=4000, ~14 dB below peak)
    # interspersed with brief pauses; with decaying peak_db and steady_frames reset in the quiet branch,
    # it must NOT prematurely escape and clip quiet speech!
    frames = (
        [_tone(0)] * 4
        + [_tone(20000)] * 6
        + [_tone(4000)] * 15  # 450ms steady quiet speech (< 750ms escape)
        + [_tone(0)] * 6  # brief pause resets steady_frames
        + [_tone(4000)] * 15  # another 450ms (cumulative 900ms > 750ms!)
        + [_tone(0)] * 6
        + [_tone(4000)] * 30  # by now peak_db has decayed so diff <= 10 dB
        + [_tone(0)] * 60
    )
    consumed = [0]

    def source(frame_len: int, _cancel):
        for f in frames:
            consumed[0] += 1
            yield f

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=True,
        noise_escape_ms=750,
        noise_escape_db=10.0,
        noise_steady_db=6.0,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0)
    assert wav_bytes[:4] == b"RIFF"
    # Must capture all 3 quiet segments (4 + 6 + 15 + 6 + 15 + 6 + 30 = 82 frames)
    assert consumed[0] >= 82


def test_recorder_preserves_full_500ms_pre_roll_and_250ms_tail_keep() -> None:
    # 20 frames (600ms) silence -> pre_roll_ms=500 keeps 16 frames (480ms)
    # 10 frames (300ms) speech
    # 50 frames (1500ms) silence -> silence_ms=1200 stops at 40 frames; tail_keep_ms=250 keeps 8 frames (240ms)
    frames = [_tone(0)] * 20 + [_tone(9000)] * 10 + [_tone(0)] * 50
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=False,
        frame_source=lambda _n, _c: iter(frames),
    )
    assert rec.pre_roll_ms == 500
    assert rec.tail_keep_ms == 250

    wav_bytes = rec.record_until_silence(max_seconds=10.0)
    duration_ms = _wav_duration_ms(wav_bytes)
    # 16*30 (480ms pre-roll) + 10*30 (300ms speech) + 8*30 (240ms tail) = 1020ms
    assert duration_ms == pytest.approx(1020.0, abs=30.0)


def test_recorder_ignores_stale_partial_result_after_speech_resumes() -> None:
    release_stale = threading.Event()
    stale_started = threading.Event()
    stale_finished = threading.Event()
    call_idx = [0]

    def partial_stt(_wav_bytes: bytes) -> str:
        call_idx[0] += 1
        idx = call_idx[0]
        if idx == 1:
            stale_started.set()
            release_stale.wait(timeout=2.0)
            stale_finished.set()
            return "stop"  # stale result from pause 1 must NOT abort pause 2
        return "what is the weather"

    def source(frame_len: int, _cancel):
        for _ in range(4):
            yield _tone(0)
        for _ in range(8):
            yield _tone(9000)
        # Pause 1: trigger partial check #1, then immediately resume speech before it finishes
        for i in range(13):
            yield _tone(0)
            if i == 12:
                stale_started.wait(timeout=2.0)
        # Resume speech -> increments pause_gen, invalidating call #1
        for _ in range(10):
            yield _tone(9000)
        # Release stale "stop" while speaking and let it finish before pause 2 ends
        release_stale.set()
        stale_finished.wait(timeout=2.0)
        for _ in range(50):
            yield _tone(0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0, partial_stt_fn=partial_stt)
    assert wav_bytes[:4] == b"RIFF"
    # Must include pause 1 + resumed speech + tail (not aborted by stale "stop")
    assert _wav_duration_ms(wav_bytes) >= 1200.0
    assert rec.last_partial_text != "stop"


def test_recorder_on_partial_fires_mid_speech_and_during_pauses() -> None:
    partials: list[str] = []
    partial_events = [threading.Event() for _ in range(3)]
    stt_calls = [0]
    responses = ["stop", "open chrome", "open chrome now"]

    def partial_stt(_wav_bytes: bytes) -> str:
        idx = stt_calls[0]
        stt_calls[0] += 1
        text = responses[min(idx, len(responses) - 1)]
        if idx < len(partial_events):
            partial_events[idx].set()
        return text

    def on_partial(text: str) -> None:
        partials.append(text)

    def source(frame_len: int, _cancel):
        for _ in range(5):
            yield _tone(0)
        # 50 frames of continuous speech (1.5s):
        # - mid-speech #1 triggers once len(captured) >= 15 (speech_frame ~10), returns "stop" (must NOT abort!)
        # - mid-speech #2 triggers ~20 frames (600ms) later
        for i in range(50):
            yield _tone(9000)
            if i == 11:
                partial_events[0].wait(timeout=2.0)
                time.sleep(0.02)
            elif i == 32:
                partial_events[1].wait(timeout=2.0)
                time.sleep(0.02)
        # Pause triggers pause-peek #3
        for i in range(45):
            yield _tone(0)
            if i == 15:
                partial_events[2].wait(timeout=2.0)
                time.sleep(0.02)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        mid_speech_peek_ms=600,
        on_partial=on_partial,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0, partial_stt_fn=partial_stt)
    assert wav_bytes[:4] == b"RIFF"
    # Mid-speech "stop" must NOT abort early; pause peek still completes the utterance.
    assert _wav_duration_ms(wav_bytes) >= 1700.0
    assert stt_calls[0] >= 3
    assert "stop" in partials
    assert "open chrome" in partials
    assert "open chrome now" in partials


def test_recorder_on_partial_throttles_to_single_inflight_thread_and_ignores_exceptions() -> None:
    lock = threading.Lock()
    active = [0]
    max_active = [0]
    first_started = threading.Event()
    release_first = threading.Event()
    first_done = threading.Event()
    callback_calls: list[str] = []

    def slow_partial(_wav_bytes: bytes) -> str:
        with lock:
            active[0] += 1
            max_active[0] = max(max_active[0], active[0])
        try:
            first_started.set()
            release_first.wait(timeout=2.0)
            return "live words"
        finally:
            with lock:
                active[0] -= 1
            first_done.set()

    def boom_on_partial(text: str) -> None:
        callback_calls.append(text)
        raise RuntimeError("ui callback boom")

    def source(frame_len: int, _cancel):
        for _ in range(5):
            yield _tone(0)
        # Keep speaking past multiple 600ms intervals while the 1st STT thread is blocked
        for i in range(60):
            yield _tone(9000)
            if i == 11:
                first_started.wait(timeout=2.0)
        # Still blocked into the pause; must NOT pile up a second overlapping thread
        for i in range(45):
            yield _tone(0)
            if i == 14:
                release_first.set()
                first_done.wait(timeout=2.0)
                time.sleep(0.02)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1200,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        mid_speech_peek_ms=600,
        on_partial=boom_on_partial,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0, partial_stt_fn=slow_partial)
    assert wav_bytes[:4] == b"RIFF"
    assert rec.last_error is None
    assert max_active[0] == 1
    assert callback_calls
    assert callback_calls[0] == "live words"


