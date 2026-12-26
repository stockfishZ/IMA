"""Unit tests for Tier 1 Lane A: audio endpointing, zero-copy STT, TTS zero-poll, HTTP/2 prewarm, JSON repair & RAM capture."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image

from ima.audio import tts as tts_mod
from ima.audio.recorder import AudioRecorder
from ima.audio.stt import LocalSherpaSTT
from ima.audio.tts import ChatterboxBackend, LocalTTS
from ima.client import gateway_client as gw_mod
from ima.client import gemini_client as gemini_mod
from ima.client.gateway_client import GatewayClient, _repair_tool_args_json
from ima.client.gemini_client import GeminiClient
from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.security.egress import EgressPolicy
from ima.vision import capture as capture_mod
from ima.vision.capture import ScreenCapturer, _desktop_fallback_window, ocr_image_bytes, ocr_image_spans
from ima.vision.privacy_guard import PrivacyGuard

SR = 16000
FRAME = 480  # 30 ms @ 16 kHz


def _tone(amplitude: int, *, freq: float = 220.0) -> np.ndarray:
    t = np.arange(FRAME, dtype=np.float64)
    return (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype(np.int16)


def _sse(*events: dict | str) -> bytes:
    out = b""
    for ev in events:
        payload = ev if isinstance(ev, str) else json.dumps(ev)
        out += f"data: {payload}\n\n".encode("utf-8")
    return out


async def _collect(agen) -> list[dict]:
    return [ev async for ev in agen]


# --------------------------------------------------------------- Config defaults


def test_config_tier1_defaults_and_privacy_sync(tmp_path: Path) -> None:
    s = ImaSettings(data_dir=tmp_path)
    assert s.vad_silence_ms == 700
    assert s.tts_provider == "auto"
    assert s.escalation_model == ""
    assert s.work_live_thoughts is True
    assert s.allow_cloud_tts is True

    # Privacy defaults preserved for local_only / local / chatterbox
    assert ImaSettings(data_dir=tmp_path, local_only_privacy=True).allow_cloud_tts is False
    assert ImaSettings(data_dir=tmp_path, tts_provider="local").allow_cloud_tts is False
    assert ImaSettings(data_dir=tmp_path, tts_provider="chatterbox").allow_cloud_tts is False


# --------------------------------------------------------------- Recorder & STT


def test_recorder_partial_reuse_matches_voiced_and_captures_last_pcm16() -> None:
    partial_done = threading.Event()
    pcm_calls: list[tuple[int, int]] = []

    def partial_pcm_stt(pcm16: np.ndarray, sr: int) -> str:
        pcm_calls.append((int(pcm16.size), sr))
        partial_done.set()
        return "open chrome"

    def source(frame_len: int, _cancel):
        assert frame_len == FRAME
        for _ in range(4):
            yield _tone(0)
        for _ in range(12):
            yield _tone(9000)
        for i in range(40):
            yield _tone(0)
            if i == 14:
                partial_done.wait(timeout=2.0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=700,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    assert rec.mid_speech_peek_ms == 0  # disabled by default to prevent Whisper lock pile-up
    wav_bytes = rec.record_until_silence(max_seconds=5.0, partial_pcm_stt_fn=partial_pcm_stt)
    assert wav_bytes[:4] == b"RIFF"
    assert len(pcm_calls) == 1 and pcm_calls[0][1] == SR
    assert rec.last_partial_text == "open chrome"
    assert rec.last_partial_matches_voiced() is True
    assert rec.last_pcm16 is not None and rec.last_pcm16.dtype == np.int16 and rec.last_pcm16.size > 0


def test_recorder_partial_reuse_rejects_stale_partial_when_speech_resumes() -> None:
    partial1_done = threading.Event()
    call_count = [0]

    def partial_stt(_wav: bytes) -> str:
        call_count[0] += 1
        if call_count[0] == 1:
            partial1_done.set()
            return "open chrome and"
        # Second pause partial intentionally stalls beyond recording end
        time.sleep(0.4)
        return "open chrome and search"

    def source(frame_len: int, _cancel):
        for _ in range(4):
            yield _tone(0)
        for _ in range(10):
            yield _tone(9000)
        for i in range(16):
            yield _tone(0)
            if i == 14:
                partial1_done.wait(timeout=2.0)
        # Resume speech -> invalidates pause 1
        for _ in range(10):
            yield _tone(9000)
        # Short final silence finishes before slow partial #2 returns
        for _ in range(28):
            yield _tone(0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=700,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=5.0, partial_stt_fn=partial_stt)
    assert wav_bytes[:4] == b"RIFF"
    assert rec.last_partial_matches_voiced() is False


def test_recorder_removes_inflight_450ms_penalty_and_lowers_adaptive_min_speech() -> None:
    started = threading.Event()
    release = threading.Event()
    consumed = [0]

    def slow_partial(_wav: bytes) -> str:
        started.set()
        release.wait(timeout=2.0)
        return "click submit"

    def source(frame_len: int, _cancel):
        for _ in range(4):
            consumed[0] += 1
            yield _tone(0)
        # 18 frames = 540 ms speech (>= new 450 ms adaptive min, < old 1800 ms)
        for _ in range(18):
            consumed[0] += 1
            yield _tone(9000)
        for i in range(60):
            consumed[0] += 1
            yield _tone(0)
            if i == 12:
                started.wait(timeout=1.0)

    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=700,
        adaptive_silence_ms=540,
        noise_escape_enabled=False,
        smart_endpoint_enabled=True,
        frame_source=source,
    )
    try:
        wav_bytes = rec.record_until_silence(max_seconds=5.0, partial_stt_fn=slow_partial)
    finally:
        release.set()

    assert wav_bytes[:4] == b"RIFF"
    # With 450ms adaptive min and NO +450ms inflight penalty, stops right at ~540ms silence (4+18+18=40 frames)
    # rather than waiting 700+450=1150ms (4+18+39=61 frames)!
    assert consumed[0] <= 46


def test_local_stt_transcribe_pcm16_direct_fast_path() -> None:
    seen: list[tuple[int, np.dtype, int]] = []

    class _FakeStream:
        def __init__(self) -> None:
            self.result = types.SimpleNamespace(text="  click submit  ")

        def accept_waveform(self, sr: int, arr: np.ndarray) -> None:
            seen.append((sr, arr.dtype, int(arr.size)))

    class _FakeRecognizer:
        def create_stream(self) -> _FakeStream:
            return _FakeStream()

        def decode_stream(self, stream: _FakeStream) -> None:
            pass

    stt = LocalSherpaSTT(recognizer_factory=lambda: _FakeRecognizer())
    pcm = _tone(10000)
    assert stt.transcribe_pcm16(pcm, sample_rate=16000) == "click submit"
    assert stt.transcribe_pcm16(pcm16=pcm, sample_rate=16000) == "click submit"
    assert stt.transcribe_pcm16(samples=pcm, sample_rate=16000) == "click submit"
    assert seen == [(16000, np.dtype(np.float32), FRAME)] * 3


# --------------------------------------------------------------- TTS zero-poll & no double trim


async def test_tts_stream_skips_duplicate_trim_and_wakes_immediately_on_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trim_calls = [0]
    orig_trim = tts_mod._trim_pcm_silence

    def _counting_trim(samples, sr):  # noqa: ANN001
        trim_calls[0] += 1
        return orig_trim(samples, sr)

    monkeypatch.setattr(tts_mod, "_trim_pcm_silence", _counting_trim)

    class _AlreadyTrimmedBackend:
        name = "chatterbox-fake"
        _trims_silence = True

        def synthesize_pcm(self, text: str, stop_event: threading.Event):
            return np.full(240, 0.2, dtype=np.float32), 24000

        def speak(self, text: str, stop_event: threading.Event) -> None:
            pass

        def stop(self) -> None:
            pass

    played: list[int] = []
    monkeypatch.setattr(
        tts_mod,
        "_stream_pcm_chunks",
        lambda chunks, sr, stop_ev: played.extend(len(c) for c in chunks),
    )

    assert getattr(ChatterboxBackend, "_trims_silence", False) is True
    tts = LocalTTS(backends=[_AlreadyTrimmedBackend()])
    stream = tts.open_stream()
    task = asyncio.create_task(stream.wait())
    stream.push("Hello world.")
    stream.finish()
    await asyncio.wait_for(task, timeout=1.5)

    assert played == [240]
    assert trim_calls[0] == 0  # skipped duplicate trim in LocalTTS!

    # Sentinel-woken stop() releases idle waiting stream well under 50 ms
    idle_stream = tts.open_stream()
    wait_task = asyncio.create_task(idle_stream.wait())
    await asyncio.sleep(0.01)
    t0 = time.perf_counter()
    tts.stop()
    await asyncio.wait_for(wait_task, timeout=0.5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 100.0


# --------------------------------------------------------------- HTTP/2, prewarm & JSON repair


async def test_gemini_and_gateway_http2_autodetect_and_prewarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Auto-detect gracefully handles absent h2 without raising
    monkeypatch.setattr(gemini_mod, "_http2_available", lambda: False)
    monkeypatch.setattr(gw_mod, "_http2_available", lambda: False)

    gem_hits: list[tuple[str, str, bytes]] = []
    gw_hits: list[tuple[str, str, bytes]] = []

    def gem_handler(req: httpx.Request) -> httpx.Response:
        gem_hits.append((req.method, str(req.url), req.content))
        return httpx.Response(200)

    def gw_handler(req: httpx.Request) -> httpx.Response:
        gw_hits.append((req.method, str(req.url), req.content))
        return httpx.Response(200)

    gem = GeminiClient("AIzaSyFakeKey1234567890abcdefgh", transport=httpx.MockTransport(gem_handler))
    gw = GatewayClient(
        ImaSettings(gateway_url="https://api.groq.com/openai/v1", gateway_token="gsk_" + "x" * 32),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(gw_handler),
    )
    try:
        await gem.prewarm()
        assert len(gem_hits) == 1
        assert gem_hits[0][0] == "HEAD" and gem_hits[0][2] == b""
        # Throttled second call within 20s is a no-op
        await gem.prewarm()
        assert len(gem_hits) == 1
        # Force bypasses throttle
        await gem.prewarm(force=True)
        assert len(gem_hits) == 2

        # EgressPolicy local_only blocks prewarm cleanly (zero network requests)
        gem.set_egress_policy(EgressPolicy(local_only=True))
        await gem.prewarm(force=True)
        assert len(gem_hits) == 2

        await gw.prewarm()
        assert len(gw_hits) == 1
        assert gw_hits[0][0] == "HEAD" and gw_hits[0][1].endswith("/models") and gw_hits[0][2] == b""
        gw.set_egress_policy(EgressPolicy(local_only=True))
        await gw.prewarm(force=True)
        assert len(gw_hits) == 1
    finally:
        await gem.aclose()
        await gw.aclose()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r'{"path": "D:\Project\IMA\README.md"}', {"path": r"D:\Project\IMA\README.md"}),
        ('{"x": 100, "y": 200,}', {"x": 100, "y": 200}),
        ('{"url": "https://example.com"', {"url": "https://example.com"}),
        ('```json\n{"keys": "ctrl+l",}\n```', {"keys": "ctrl+l"}),
        ('{"items": [1, 2,', {"items": [1, 2]}),
    ],
)
def test_repair_tool_args_json_heals_common_model_slips(raw: str, expected: dict[str, Any]) -> None:
    assert _repair_tool_args_json(raw) == expected


def test_repair_tool_args_json_still_rejects_empty_value_truncation() -> None:
    assert _repair_tool_args_json('{"url": ') is None


async def test_gateway_stream_chat_repairs_malformed_tool_args_inline() -> None:
    body = _sse(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_win",
                                "function": {
                                    "name": "read_file",
                                    "arguments": r'{"path": "D:\Project\IMA\README.md",',
                                },
                            }
                        ]
                    },
                }
            ]
        },
        "[DONE]",
    )
    gw = GatewayClient(
        ImaSettings(gateway_url="https://api.groq.com/openai/v1", gateway_token="gsk_" + "x" * 32),
        api_mode="openai_compatible",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=body)),
    )
    try:
        events = await _collect(gw.stream_chat([{"role": "user", "content": "read readme"}]))
        tcs = [e for e in events if e["type"] == "tool_call"]
        assert len(tcs) == 1
        assert tcs[0]["arguments"] == {"path": r"D:\Project\IMA\README.md"}
    finally:
        await gw.aclose()


# --------------------------------------------------------------- Capture RAM, Virtual Desktop & OCR


def test_screen_capturer_capture_save_false_writes_zero_files(tmp_path: Path) -> None:
    settings = ImaSettings(data_dir=tmp_path, screenshots_dir=tmp_path / "shots")
    guard = PrivacyGuard(settings)
    win = WindowInfo(hwnd=1234, process_name="notepad.exe", title="Untitled", rect=(0, 0, 640, 480))
    capturer = ScreenCapturer(
        settings,
        guard,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=(30, 40, 50)),
    )

    ram_cap = capturer.capture(save=False)
    assert ram_cap.saved_path is None
    assert ram_cap.image_bytes
    assert not settings.screenshots_dir.exists()

    disk_cap = capturer.capture(save=True)
    assert disk_cap.saved_path is not None and Path(disk_cap.saved_path).is_file()


def test_desktop_fallback_window_uses_virtual_screen_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows-only Win32 metrics check")

    metrics = {76: -1920, 77: 0, 78: 3840, 79: 1080, 0: 1920, 1: 1080}
    fake_user32 = types.SimpleNamespace(GetSystemMetrics=lambda idx: metrics[idx])
    monkeypatch.setattr(capture_mod.ctypes, "windll", types.SimpleNamespace(user32=fake_user32))

    win = _desktop_fallback_window()
    assert win is not None
    assert win.rect == (-1920, 0, 1920, 1080)


def test_ocr_image_spans_and_bytes_handle_absent_and_structured_rust_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (4, 2), (255, 255, 255)).save(buf, "PNG")
    png = buf.getvalue()

    monkeypatch.setattr(capture_mod, "rust_module", lambda: None)
    assert ocr_image_spans(png) == []
    assert ocr_image_bytes(png) == ""

    spans = [{"text": "Submit", "rect": [10, 20, 50, 16]}, {"text": "Cancel", "rect": [70, 20, 50, 16]}]

    class _SpanRust:
        def ocr_image_bgra(self, data: bytes, width: int, height: int):  # noqa: ANN001
            assert (width, height) == (4, 2)
            return spans

    monkeypatch.setattr(capture_mod, "rust_module", lambda: _SpanRust())
    assert ocr_image_spans(png) == spans
    assert ocr_image_bytes(png) == "Submit\nCancel"
