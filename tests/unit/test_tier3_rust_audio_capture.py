"""Tier 3 Wave 1 tests: Rust AudioRingBuffer, zero-copy rms_level_i16_bytes,
fast native GDI capture_region_bgra, and ScreenCapturer Rust->mss wiring."""

from __future__ import annotations

import struct
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

import ima.vision.capture as capture_mod
from ima.audio import recorder as py_rec
from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.rust_bridge import rust_module
from ima.vision.capture import CaptureError, PrivacyBlockedError, ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


def _rust_or_skip() -> Any:
    rs = rust_module()
    if rs is None or not hasattr(rs, "AudioRingBuffer"):
        pytest.skip("_ima_rust Tier 3 exports not built yet")
    return rs


# -------------------------------------------------------- AudioRingBuffer ---


def test_audio_ring_buffer_defaults_push_wraparound_and_ms() -> None:
    rs = _rust_or_skip()

    rb = rs.AudioRingBuffer()
    assert rb.capacity == 32000
    assert rb.sample_rate == 16000
    assert rb.len() == 0
    assert len(rb) == 0
    assert rb.snapshot_all() == []
    assert rb.snapshot_last_ms(500) == []

    # Push 100 ms (1600 samples) via samples, then 250 ms via bytes.
    chunk1 = list(range(1600))
    rb.push_samples(chunk1)
    assert rb.len() == 1600
    assert len(rb) == 1600
    assert rb.snapshot_last_ms(50) == list(range(800, 1600))

    chunk2 = np.arange(1600, 5600, dtype=np.int16)
    rb.push_bytes(chunk2.tobytes() + b"\x99")  # trailing odd byte ignored
    assert rb.len() == 5600
    assert rb.snapshot_last_ms(100) == list(range(4000, 5600))
    assert rb.snapshot_last_ms(0) == []
    assert rb.snapshot_all() == list(range(5600))

    raw_last = rb.snapshot_last_ms_bytes(10)
    assert len(raw_last) == 160 * 2
    assert np.frombuffer(raw_last, dtype=np.int16).tolist() == list(range(5440, 5600))

    rb.clear()
    assert rb.len() == 0
    assert rb.snapshot_all() == []
    assert rb.snapshot_all_bytes() == b""


def test_audio_ring_buffer_wraparound_and_oversized_push() -> None:
    rs = _rust_or_skip()

    rb = rs.AudioRingBuffer(capacity_samples=16, sample_rate=1000)
    rb.push_samples(list(range(10)))
    assert rb.snapshot_all() == list(range(10))

    # Wrap around cleanly with push_bytes
    more = struct.pack("<12h", *range(10, 22))
    rb.push_bytes(more)
    assert rb.len() == 16
    assert rb.snapshot_all() == list(range(6, 22))
    assert rb.snapshot_last_ms(5) == [17, 18, 19, 20, 21]
    assert rb.snapshot_last_ms(999) == list(range(6, 22))

    # Oversized push retains only newest tail
    rb.push_samples(list(range(100, 140)))
    assert rb.len() == 16
    assert rb.snapshot_all() == list(range(124, 140))

    oversized_bytes = struct.pack("<25h", *range(200, 225))
    rb.push_bytes(oversized_bytes)
    assert rb.len() == 16
    assert rb.snapshot_all() == list(range(209, 225))


def test_audio_ring_buffer_thread_safety() -> None:
    rs = _rust_or_skip()
    rb = rs.AudioRingBuffer(capacity_samples=4000, sample_rate=16000)
    errors: list[BaseException] = []

    def _writer() -> None:
        try:
            for i in range(100):
                pcm = np.full(160, i, dtype=np.int16).tobytes()
                rb.push_bytes(pcm)
        except BaseException as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(100):
                snap = rb.snapshot_last_ms(50)
                assert len(snap) <= 800
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_writer)
    t2 = threading.Thread(target=_reader)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert rb.len() == 4000


# --------------------------------------------------- rms_level_i16_bytes ---


def test_rms_level_i16_bytes_zero_copy_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    rs = _rust_or_skip()

    assert rs.rms_level_i16_bytes(b"") == 0.0
    assert rs.rms_level_i16_bytes(b"\xab") == 0.0

    samples = np.array([1000, -1000, 16384, -16384, 0, 32767, -32768, 42], dtype=np.int16)
    pcm = samples.tobytes()

    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    py_val = py_rec.rms_level(samples)
    rs_list_val = rs.rms_level_i16(samples.tolist())
    rs_bytes_val = rs.rms_level_i16_bytes(pcm)

    assert rs_bytes_val == pytest.approx(py_val, abs=1e-6)
    assert rs_bytes_val == pytest.approx(rs_list_val, abs=1e-6)
    # Trailing odd byte must be ignored
    assert rs.rms_level_i16_bytes(pcm + b"\x7f") == pytest.approx(rs_bytes_val, abs=1e-7)


# --------------------------------------------------- capture_region_bgra ---


@pytest.mark.skipif(sys.platform != "win32", reason="Windows GDI capture test")
def test_capture_region_bgra_live_windows() -> None:
    rs = _rust_or_skip()

    t0 = time.perf_counter()
    raw = rs.capture_region_bgra(0, 0, 128, 96)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert isinstance(raw, bytes)
    assert len(raw) == 128 * 96 * 4
    img = Image.frombuffer("RGB", (128, 96), raw, "raw", "BGRX", 0, 1)
    assert img.size == (128, 96)
    assert elapsed_ms < 500.0  # sanity bound; typical GDI grab is 1-15 ms

    with pytest.raises(RuntimeError):
        rs.capture_region_bgra(0, 0, 0, 96)
    with pytest.raises(RuntimeError):
        rs.capture_region_bgra(0, 0, 128, -4)


# ----------------------------------------- ScreenCapturer Rust + fallback ---


def _win(proc: str, title: str, rect: tuple[int, int, int, int] = (10, 20, 110, 100)) -> WindowInfo:
    return WindowInfo(hwnd=4242, process_name=proc, title=title, rect=rect)


def _make_fake_mss(calls: list[dict[str, int]], *, bgra_pixel: bytes = b"\x10\x20\x30\xff") -> Any:
    class _FakeShot:
        def __init__(self, w: int, h: int) -> None:
            self.size = (w, h)
            self.bgra = bgra_pixel * (w * h)

    class _FakeMSS:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

        def __enter__(self) -> _FakeMSS:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def grab(self, region: dict[str, int]) -> _FakeShot:
            calls.append(dict(region))
            return _FakeShot(region["width"], region["height"])

    return types.SimpleNamespace(mss=lambda: _FakeMSS())


def test_screen_capturer_privacy_guard_runs_before_rust_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_calls: list[tuple[int, int, int, int]] = []
    mss_calls: list[dict[str, int]] = []

    class _SpyRust:
        def capture_region_bgra(self, left: int, top: int, width: int, height: int) -> bytes:
            rust_calls.append((left, top, width, height))
            return b"\x00\x00\xff\xff" * (width * height)

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _SpyRust())
    monkeypatch.setitem(sys.modules, "mss", _make_fake_mss(mss_calls))

    settings = ImaSettings(project_root=tmp_path, data_dir=tmp_path / "data")
    guard = PrivacyGuard(settings)
    cap = ScreenCapturer(
        settings, guard, window_provider=lambda: _win("Bitwarden.exe", "Bitwarden Vault")
    )
    with pytest.raises(PrivacyBlockedError):
        cap.capture_foreground(save=False, extract_ui=False)
    assert rust_calls == []
    assert mss_calls == []

    # Manual shield also blocks before pixel capture
    cap_ok = ScreenCapturer(settings, guard, window_provider=lambda: _win("notepad.exe", "Notes"))
    guard.set_manual_shield(True)
    with pytest.raises(PrivacyBlockedError):
        cap_ok.capture_foreground(save=False, extract_ui=False)
    assert rust_calls == []
    assert mss_calls == []


def test_screen_capturer_uses_rust_primary_and_skips_mss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_calls: list[tuple[int, int, int, int]] = []
    mss_calls: list[dict[str, int]] = []

    # BGRA = (B=10, G=20, R=200, A=255) -> RGB must decode as (200, 20, 10)
    class _FakeRust:
        def capture_region_bgra(self, left: int, top: int, width: int, height: int) -> bytes:
            rust_calls.append((left, top, width, height))
            return bytes([10, 20, 200, 255]) * (width * height)

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _FakeRust())
    monkeypatch.setattr(capture_mod, "_virtual_desktop_bounds", lambda: (0, 0, 1920, 1080))
    monkeypatch.setitem(sys.modules, "mss", _make_fake_mss(mss_calls))

    settings = ImaSettings(project_root=tmp_path, data_dir=tmp_path / "data")
    guard = PrivacyGuard(settings)
    cap = ScreenCapturer(
        settings,
        guard,
        window_provider=lambda: _win("notepad.exe", "Draft", rect=(-8, 10, 92, 70)),
    )
    res = cap.capture_foreground(save=False, extract_ui=False)

    assert rust_calls == [(0, 10, 92, 60)]
    assert mss_calls == []
    assert res.window_rect == (0, 10, 92, 60)
    assert (res.width, res.height) == (92, 60)
    assert res.native_image is not None
    assert res.native_image.getpixel((0, 0)) == (200, 20, 10)


def test_screen_capturer_falls_back_to_mss_on_disable_missing_or_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = ImaSettings(project_root=tmp_path, data_dir=tmp_path / "data")
    guard = PrivacyGuard(settings)
    monkeypatch.setattr(capture_mod, "_virtual_desktop_bounds", lambda: (0, 0, 1920, 1080))

    # 1. IMA_DISABLE_RUST=1 -> rust_module() returns None -> mss fallback
    mss_calls: list[dict[str, int]] = []
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    monkeypatch.setitem(sys.modules, "mss", _make_fake_mss(mss_calls))
    cap = ScreenCapturer(settings, guard, window_provider=lambda: _win("notepad.exe", "Notes"))
    res = cap.capture_foreground(save=False, extract_ui=False)
    assert len(mss_calls) == 1
    assert res.window_rect == (10, 20, 100, 80)

    # 2. Rust module lacks capture_region_bgra -> mss fallback
    monkeypatch.delenv("IMA_DISABLE_RUST", raising=False)
    mss_calls.clear()
    monkeypatch.setattr(capture_mod, "rust_module", lambda: object())
    res = cap.capture_foreground(save=False, extract_ui=False)
    assert len(mss_calls) == 1
    assert res.window_rect == (10, 20, 100, 80)

    # 3. Rust capture_region_bgra raises error -> mss fallback
    class _BoomRust:
        def capture_region_bgra(self, *_args: int) -> bytes:
            raise RuntimeError("BitBlt failed")

    mss_calls.clear()
    monkeypatch.setattr(capture_mod, "rust_module", lambda: _BoomRust())
    res = cap.capture_foreground(save=False, extract_ui=False)
    assert len(mss_calls) == 1
    assert res.window_rect == (10, 20, 100, 80)

    # 4. Rust capture_region_bgra returns truncated buffer -> mss fallback
    class _TruncatedRust:
        def capture_region_bgra(self, *_args: int) -> bytes:
            return b"\x00" * 16

    mss_calls.clear()
    monkeypatch.setattr(capture_mod, "rust_module", lambda: _TruncatedRust())
    res = cap.capture_foreground(save=False, extract_ui=False)
    assert len(mss_calls) == 1
    assert res.window_rect == (10, 20, 100, 80)


def test_screen_capturer_rust_rejects_offscreen_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeRust:
        def capture_region_bgra(self, *_args: int) -> bytes:
            raise AssertionError("should not be called for offscreen rect")

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _FakeRust())
    monkeypatch.setattr(capture_mod, "_virtual_desktop_bounds", lambda: (0, 0, 1920, 1080))

    settings = ImaSettings(project_root=tmp_path, data_dir=tmp_path / "data")
    guard = PrivacyGuard(settings)
    cap = ScreenCapturer(
        settings,
        guard,
        window_provider=lambda: _win("notepad.exe", "Offscreen", rect=(2500, 10, 2800, 200)),
    )
    with pytest.raises(CaptureError, match="outside desktop capture bounds"):
        cap.capture_foreground(save=False, extract_ui=False)
