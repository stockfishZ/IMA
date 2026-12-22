"""Parity tests verifying Wave 2 (`ima-win32`) & Wave 3 (`ima-audio`) match pure Python 1:1."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from ima.actions import input_win32 as py_input
from ima.actions import takeover as py_takeover
from ima.audio import recorder as py_rec
from ima.audio import speech_filter as py_sf
from ima.audio import stt as py_stt
from ima.rust_bridge import rust_module

RUST = rust_module()
pytestmark = pytest.mark.skipif(RUST is None, reason="_ima_rust native extension is not built yet")


def test_input_win32_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    for x, y, vx, vy, vw, vh in [
        (-1920, 0, -1920, 0, 3840, 1080),
        (1919, 1079, -1920, 0, 3840, 1080),
        (0, 540, -1920, 0, 3840, 1080),
    ]:
        assert RUST.normalize_virtual_desktop(x, y, vx, vy, vw, vh) == py_input.normalize_virtual_desktop(
            x, y, vx, vy, vw, vh
        )
    for spec in ["Ctrl+Shift+A", "Alt+F4", "Ctrl++", "win+tab"]:
        assert RUST.parse_hotkey_spec_str(spec) == py_input.parse_hotkey_spec(spec)
    assert RUST.utf16_key_units("a\r\n\tb\nc\rd😀") == py_input.utf16_key_units("a\r\n\tb\nc\rd😀")
    assert RUST.IMA_EVENT_TAG == py_input.IMA_EVENT_TAG


def test_takeover_detector_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    p = py_takeover.TakeoverDetector(esc_window_s=1.0, motion_events=3, motion_window_s=0.25, motion_jitter_px=3)
    r = RUST.TakeoverDetector(esc_window_s=1.0, motion_events=3, motion_window_s=0.25, motion_jitter_px=3)
    seq = [
        ("key", 0x41, True, py_input.IMA_EVENT_TAG, 0.0),
        ("key", 0x1B, True, 0, 0.0),
        ("key", 0x1B, True, 0, 0.1),
        ("key", 0x1B, False, 0, 0.2),
        ("key", 0x1B, True, 0, 0.5),
        ("move", 10, 10, 0, 1.0),
        ("move", 12, 12, 0, 1.05),
        ("move", 20, 10, 0, 1.1),
        ("move", 30, 10, 0, 1.15),
        ("btn", 0, 1.2),
    ]
    for ev in seq:
        if ev[0] == "key":
            _, vk, down, tag, now = ev
            assert r.on_key_event(vk, is_down=down, extra_info=tag, now=now) == p.on_key_event(
                vk, is_down=down, extra_info=tag, now=now
            )
        elif ev[0] == "move":
            _, x, y, tag, now = ev
            assert r.on_mouse_move(x, y, extra_info=tag, now=now) == p.on_mouse_move(
                x, y, extra_info=tag, now=now
            )
        else:
            _, tag, _now = ev
            assert r.on_mouse_button(extra_info=tag) == p.on_mouse_button(extra_info=tag)


def test_acting_lock_rust_contention(tmp_path: Path) -> None:
    p = tmp_path / "acting.lock"
    a = RUST.ActingLock(str(p))
    b = RUST.ActingLock(str(p))
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()


def test_change_gate_gray_parity() -> None:
    g = RUST.GrayChangeGate(threshold=1.5, heartbeat_s=2.0)
    f1 = bytes([100] * 64)
    f2 = bytes([105] * 64)
    assert g.check_gray(f1, 0.0) == (True, 255.0)
    assert g.check_gray(f1, 0.5) == (False, 0.0)
    assert g.check_gray(f1, 2.0) == (True, 0.0)
    assert g.check_gray(f2, 2.2) == (True, 5.0)


def test_audio_recorder_and_stt_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    samples = np.array([1000, -1000, 500, -250, 0], dtype=np.int16)
    pcm = samples.tobytes()
    assert RUST.pcm16_to_wav(pcm, 16000, 1) == py_rec.pcm16_to_wav(pcm, 16000, 1)
    assert RUST.rms_level_i16(samples.tolist()) == pytest.approx(py_rec.rms_level(samples), abs=1e-9)
    assert RUST.rms_dbfs_i16(samples.tolist()) == pytest.approx(py_rec.rms_dbfs(samples), abs=1e-9)
    assert RUST.normalize_pcm16_i16(samples.tolist()) == py_rec.normalize_pcm16(samples).tolist()

    for txt in ["[BLANK_AUDIO]", "(blank audio)", "[silence]", "(Music)", "  Check R2.  "]:
        assert RUST.clean_whisper_text(txt) == py_stt.clean_whisper_text(txt)

    wav = RUST.pcm16_to_wav((np.full((400, 2), 8000, dtype=np.int16)).tobytes(), 8000, 2)
    py_arr, py_sr = py_stt.decode_wav_to_float32(wav, 16000)
    rs_arr, rs_sr = RUST.decode_wav_to_float32(wav, 16000)
    assert rs_sr == py_sr == 16000
    assert len(rs_arr) == len(py_arr)
    assert np.allclose(rs_arr, py_arr, atol=1e-4)


def test_speech_filter_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    samples = [
        "Intro text.\n```python\nprint(1)\n```\n.tran 1m\nSee **R2** at https://example.com.",
        "# Heading\n- bullet one\n- bullet two\nA -> B",
        "Check `R2=10k` and [docs](https://a.com/b).",
    ]
    for md in samples:
        assert RUST.filter_for_speech_core(md) == py_sf.filter_for_speech(md)

    prefixes = [
        "Here is `code",
        "Here is `code` done.",
        "See **bold",
        "See **bold** word.",
        "Open [link](https://",
        "Open [link](https://a.com).",
        "Value $$x + y",
        "Price is $5 and ok.",
    ]
    for pref in prefixes:
        assert RUST.is_safe_split_prefix(pref) == py_sf._is_safe_split_prefix(pref)
