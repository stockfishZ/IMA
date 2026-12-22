"""Unit tests for AudioRecorder VAD noise-escape (steady fan-hum early endpointing)."""

from __future__ import annotations

import io
import wave

import numpy as np

from ima.audio.recorder import AudioRecorder

SR = 16000
FRAME = 480  # 30 ms @ 16 kHz


def _tone(amplitude: int, *, freq: float = 220.0) -> np.ndarray:
    t = np.arange(FRAME, dtype=np.float64)
    return (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype(np.int16)


def _counting_source(frames: list[np.ndarray]):
    consumed = [0]

    def source(frame_len: int, cancel_event):  # noqa: ANN001, ARG001
        assert frame_len == FRAME
        for frame in frames:
            consumed[0] += 1
            yield frame

    return source, consumed


def test_noise_escape_closes_early_on_steady_fan_hum_after_speech():
    # Speech at amp=10000 (~-13.3 dBFS), followed by steady fan hum at amp=600 (~-37.7 dBFS).
    # Note: amp=600 has RMS ~0.013 > sustain_thresh (0.0052), so without noise-escape
    # trailing_silence stays 0 and the recorder would run all the way to max_seconds.
    speech = [_tone(10000)] * 15  # 450 ms speech
    fan_hum = [_tone(600 if i % 2 == 0 else 650) for i in range(200)]  # > 10 dB quieter, <= 6 dB steady band
    frames = [_tone(0)] * 3 + speech + fan_hum

    source, consumed = _counting_source(frames)
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1350,
        noise_escape_enabled=True,
        use_room_ear=False,
        frame_source=source,
    )
    assert rec.noise_escape_enabled is True
    assert rec.noise_escape_ms == 750

    wav_bytes = rec.record_until_silence(max_seconds=6.0)
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnframes() >= len(speech) * FRAME

    # 3 lead + 15 speech + 25 fan-hum frames (750 ms / 30 ms) = 43 frames (well below 200+ frames / 6s)
    assert consumed[0] <= 46


def test_noise_escape_disabled_does_not_close_early_on_fan_hum():
    speech = [_tone(10000)] * 15
    fan_hum = [_tone(600)] * 100  # 3.0 s of hum above sustain_thresh
    frames = [_tone(0)] * 3 + speech + fan_hum

    source, consumed = _counting_source(frames)
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1350,
        noise_escape_enabled=False,
        use_room_ear=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=3.0)
    assert wav_bytes[:4] == b"RIFF"
    # Without noise-escape, steady hum keeps utterance open up to max_seconds (100 frames)
    assert consumed[0] >= 95


def test_noise_escape_does_not_cut_off_real_speech_after_short_pause():
    # Speech -> 450 ms steady low hum (15 frames < 25 frame escape window) -> resumed speech -> silence
    speech_part1 = [_tone(10000)] * 15
    short_hum_pause = [_tone(600)] * 15  # 450 ms (< 750 ms)
    speech_part2 = [_tone(9500)] * 15
    trailing_silence = [_tone(0)] * 80

    frames = [_tone(0)] * 3 + speech_part1 + short_hum_pause + speech_part2 + trailing_silence
    source, consumed = _counting_source(frames)
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1350,
        noise_escape_enabled=True,
        use_room_ear=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=12.0)

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        # Both speech bursts + pause + trailing silence included
        assert wf.getnframes() >= (3 + 15 + 15 + 15) * FRAME
    # Ended via normal trailing silence (~3 + 15 + 15 + 15 + 45 = 93 frames)
    assert 85 <= consumed[0] <= 100


def test_noise_escape_ignores_dynamic_quiet_speech_exceeding_steady_band():
    # Quiet speech syllables varying by > 6 dB (amp 450 vs amp 1200 -> ~8.5 dB swing) must NOT trigger escape.
    loud_start = [_tone(12000)] * 10
    quiet_varying = [_tone(450 if (i // 3) % 2 == 0 else 1200) for i in range(40)]
    trailing_silence = [_tone(0)] * 60

    frames = [_tone(0)] * 3 + loud_start + quiet_varying + trailing_silence
    source, consumed = _counting_source(frames)
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1350,
        noise_escape_enabled=True,
        use_room_ear=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=12.0)

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        # Must include all 40 varying quiet speech frames before trailing silence ends it
        assert wf.getnframes() >= (10 + 40) * FRAME
    assert consumed[0] >= 3 + 10 + 40 + 40


def test_normal_silence_endpoints_at_silence_ms_without_noise_escape_interference():
    speech = [_tone(9000)] * 20
    silence = [_tone(0)] * 120
    frames = [_tone(0)] * 4 + speech + silence

    source, consumed = _counting_source(frames)
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=1350,
        noise_escape_enabled=True,
        use_room_ear=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=12.0)

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnframes() >= 20 * FRAME
    # 4 lead + 20 speech + 45 silence frames (1350 ms / 30 ms) = 69 frames
    assert 65 <= consumed[0] <= 72
