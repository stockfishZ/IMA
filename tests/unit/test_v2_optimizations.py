"""Focused unit and integration tests for IMA v2 optimizations."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
import time
import types
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.instant import (
    InstantCommandMatcher,
    _LOCAL_CONTROL_PHRASES,
)
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy
from ima.audio import tts as tts_mod
from ima.audio.recorder import AudioRecorder
from ima.audio.stt import (
    LocalSherpaSTT,
    clean_whisper_text,
    decode_wav_to_float32,
    discover_local_stt_model,
)
from ima.audio.tts import EdgeNeuralBackend, LocalTTS, _stream_pcm_chunks, _wrap_first_audio
from ima.audio.wake_word import WakeWordListener, Win32HotkeyBackend, parse_hotkey
from ima.client.gateway_client import GatewayClient, GatewayUnavailableError
from ima.client.gemini_client import GeminiClient
from ima.client.opencode_client import OpenCodeClient
from ima.config import ImaSettings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionType,
    AssistantReply,
    GatewayHealth,
    ImaState,
    PermissionTier,
    WindowInfo,
)
from ima.telemetry.clock import summarize_telemetry
from ima.ui.safety_sheet import SafetySheet
from ima.vision import capture as capture_mod
from ima.vision.capture import ScreenCapturer, extract_ui_for_capture
from ima.vision.change_gate import ChangeGate
from ima.vision.grounding_refine import refine_annotation_items
from ima.vision.privacy_guard import PrivacyGuard


# ------------------------------------------------------------------- helpers


def _make_wav_bytes(samples: np.ndarray, sample_rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(np.asarray(samples, dtype="<i2").tobytes())
    return buf.getvalue()


def _make_settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    base: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "screenshots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "gateway_url": "https://colab.example.com",
        "gateway_token": "tok-256",
        "wake_word_enabled": False,
        "tts_enabled": False,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    base.update(overrides)
    return ImaSettings(**base)


def _sse_openai(chunks: list[dict[str, Any]]) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8")


class _NoopHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class _FakeClipboard:
    def __init__(self) -> None:
        self.text: str | None = "orig"

    def snapshot(self) -> str | None:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text

    def restore(self, snap: str | None) -> None:
        self.text = snap


class _FakeKeyboard:
    def send_ctrl_v(self) -> None:
        pass


class _DummyTTSBackend:
    name = "dummy"

    def __init__(self) -> None:
        self.spoken: list[str] = []

    def speak(self, text: str, stop_event: threading.Event) -> None:
        self.spoken.append(text)

    def stop(self) -> None:
        pass


def _build_controller(
    qtbot,
    tmp_path: Path,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    settings_overrides: dict[str, Any] | None = None,
    frame_color_box: dict[str, tuple[int, int, int]] | None = None,
    change_gate: ChangeGate | None = None,
    executor: ActionExecutor | None = None,
    gateway_client: Any = None,
) -> ImaController:
    overrides = dict(settings_overrides or {})
    settings = _make_settings(tmp_path, **overrides)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=settings.auto_approve_copy,
        auto_approve_allowlisted_apps=settings.auto_approve_allowlisted_apps,
    )
    color_box = frame_color_box if frame_color_box is not None else {"color": (30, 40, 80)}
    win = WindowInfo(hwnd=4242, process_name="XVIIx64.exe", title="Buck.asc", rect=(0, 0, 640, 480))
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (320, 240), color=color_box["color"]),
    )
    exec_obj = executor or ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    gw = gateway_client
    if gw is None and transport is not None and settings.gateway_url and settings.gateway_token:
        gw = GatewayClient(settings, transport=transport)
    wake = WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey())
    tts = LocalTTS(enabled=settings.tts_enabled, backends=[_DummyTTSBackend()])
    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=exec_obj,
        gateway_client=gw,
        tts=tts,
        wake_word=wake,
        change_gate=change_gate,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller


# ------------------------------------------------------------ 1. LocalSherpaSTT


def test_local_stt_discovery_prefers_base_and_int8(tmp_path: Path) -> None:
    tiny = tmp_path / "sherpa-onnx-whisper-tiny.en"
    tiny.mkdir()
    (tiny / "tiny.en-tokens.txt").write_text("", encoding="utf-8")
    (tiny / "tiny.en-encoder.onnx").write_bytes(b"fp")
    (tiny / "tiny.en-decoder.onnx").write_bytes(b"fp")

    base = tmp_path / "sherpa-onnx-whisper-base.en"
    base.mkdir()
    (base / "base.en-tokens.txt").write_text("", encoding="utf-8")
    (base / "base.en-encoder.onnx").write_bytes(b"fp")
    (base / "base.en-decoder.onnx").write_bytes(b"fp")
    (base / "base.en-encoder.int8.onnx").write_bytes(b"i8")
    (base / "base.en-decoder.int8.onnx").write_bytes(b"i8")

    picked = discover_local_stt_model(tmp_path, preferred="auto")
    assert picked is not None
    assert picked[0] == "base.en"
    assert picked[1].name == "base.en-encoder.int8.onnx"
    assert picked[2].name == "base.en-decoder.int8.onnx"

    picked_tiny = discover_local_stt_model(tmp_path, preferred="tiny.en")
    assert picked_tiny is not None
    assert picked_tiny[0] == "tiny.en"
    assert picked_tiny[1].name == "tiny.en-encoder.onnx"

    assert discover_local_stt_model(tmp_path / "missing") is None


def test_decode_wav_mono_stereo_and_resample() -> None:
    assert decode_wav_to_float32(b"")[0].size == 0

    mono_pcm = np.array([0, 16384, -16384, 32767], dtype="<i2")
    mono_out, sr = decode_wav_to_float32(_make_wav_bytes(mono_pcm, sample_rate=16000, channels=1))
    assert sr == 16000
    assert mono_out.dtype == np.float32
    assert mono_out.shape == (4,)
    assert abs(float(mono_out[1]) - 0.5) < 1e-3

    # Stereo L=16384, R=0 -> mean 0.25
    stereo_pcm = np.array([16384, 0, -16384, 0], dtype="<i2")
    stereo_out, sr = decode_wav_to_float32(_make_wav_bytes(stereo_pcm, sample_rate=16000, channels=2))
    assert sr == 16000
    assert stereo_out.shape == (2,)
    assert abs(float(stereo_out[0]) - 0.25) < 1e-3
    assert abs(float(stereo_out[1]) + 0.25) < 1e-3

    # Resample 8 kHz -> 16 kHz doubles frame count
    low_sr = np.zeros(800, dtype="<i2")
    resampled, out_sr = decode_wav_to_float32(_make_wav_bytes(low_sr, sample_rate=8000, channels=1), target_sr=16000)
    assert out_sr == 16000
    assert resampled.shape == (1600,)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  [BLANK_AUDIO]  ", ""),
        ("(blank audio)", ""),
        ("[silence]", ""),
        ("(Music)", ""),
        ("[No speech]", ""),
        ("   ", ""),
        ("Stop.", "Stop."),
        ("  Check R2 on my screen. ", "Check R2 on my screen."),
    ],
)
def test_clean_whisper_text(raw: str, expected: str) -> None:
    assert clean_whisper_text(raw) == expected


def test_local_stt_lazy_load_prewarm_configure_reload_and_mock_transcribe(tmp_path: Path) -> None:
    created: list[int] = []

    class _FakeStream:
        def __init__(self) -> None:
            self.result = types.SimpleNamespace(text="[BLANK_AUDIO]")
            self.samples: np.ndarray | None = None
            self.sr = 0

        def accept_waveform(self, sr: int, arr: np.ndarray) -> None:
            self.sr = sr
            self.samples = arr

    class _FakeRecognizer:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        def create_stream(self) -> _FakeStream:
            return _FakeStream()

        def decode_stream(self, stream: _FakeStream) -> None:
            assert stream.sr == 16000 and stream.samples is not None
            stream.result = types.SimpleNamespace(text=f"  Stop. #{self.idx}  ")

    def factory() -> _FakeRecognizer:
        created.append(len(created) + 1)
        return _FakeRecognizer(len(created))

    stt = LocalSherpaSTT(models_root=tmp_path, model_name="auto", num_threads=2, recognizer_factory=factory)
    assert stt.available() is True
    assert stt.loaded is False
    assert created == []

    assert stt.prewarm() is True
    assert stt.loaded is True
    assert created == [1]

    wav = _make_wav_bytes(np.full(1600, 1000, dtype="<i2"), sample_rate=16000)
    assert stt.transcribe_wav_bytes(wav) == "Stop. #1"
    assert created == [1]  # reused

    # No-op configure must NOT force reload
    stt.configure(model_name="auto", num_threads=2)
    assert stt.loaded is True

    # Changing model_name or num_threads unloads and reloads on next call
    stt.configure(model_name="tiny.en")
    assert stt.loaded is False
    assert stt.transcribe_wav_bytes(wav) == "Stop. #2"
    assert created == [1, 2]

    stt.configure(num_threads=3)
    assert stt.loaded is False
    assert stt.transcribe_wav_bytes(wav) == "Stop. #3"
    assert created == [1, 2, 3]


def test_local_stt_real_model_smoke_if_installed() -> None:
    stt_root = Path("data/models/stt")
    wav_path = Path("data/models/kws/sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01/test_wavs/0.wav")
    if not stt_root.is_dir() or discover_local_stt_model(stt_root) is None:
        pytest.skip("data/models/stt Whisper model not installed")
    if not wav_path.is_file():
        pytest.skip("KWS test wav 0.wav not found")

    stt = LocalSherpaSTT(models_root=stt_root, model_name="auto")
    text = stt.transcribe_wav_bytes(wav_path.read_bytes())
    assert isinstance(text, str)
    assert len(text.strip()) > 0


# -------------------------------------------- 2. match_control & offline path


def test_match_control_all_ten_kinds_negatives_and_last_match_preserved(tmp_path: Path) -> None:
    matcher = InstantCommandMatcher(default_root=tmp_path)
    expected_kinds = {
        "stop",
        "cancel",
        "clear_screen",
        "mute",
        "unmute",
        "new_chat",
        "show_history",
        "open_settings",
        "privacy_on",
        "repeat_answer",
        "work_mode",
        "buddy_mode",
        "live_mic_on",
        "live_mic_off",
    }
    assert set(_LOCAL_CONTROL_PHRASES.keys()) == expected_kinds
    assert "privacy_off" not in _LOCAL_CONTROL_PHRASES

    samples = {
        "stop": "Hey IMA, stop talking please!",
        "cancel": "nevermind",
        "clear_screen": "clear annotations",
        "mute": "mute voice",
        "unmute": "unmute",
        "new_chat": "new chat",
        "show_history": "show history",
        "open_settings": "open settings",
        "privacy_on": "privacy shield on",
        "repeat_answer": "say that again",
    }
    for kind, phrase in samples.items():
        cmd = matcher.match_control(phrase)
        assert cmd is not None and cmd.kind == kind, (kind, phrase)

    for neg in (
        "stop the server",
        "cancel my order",
        "open settings and enable dark mode",
        "privacy off",
        "privacy shield off",
        "disable privacy shield",
        "shield off",
        "mute the TV",
        "clear the desk",
        "what is history",
    ):
        assert matcher.match_control(neg) is None, neg

    # match_control must not overwrite _last_match for "again"
    (tmp_path / "sub").mkdir()
    first = matcher.match("list sub")
    assert first is not None
    assert matcher.match_control("stop") is not None
    assert matcher.match("again") == first


async def test_controller_offline_control_dispatch_fast_path(qtbot, tmp_path: Path) -> None:
    controller = _build_controller(
        qtbot,
        tmp_path,
        settings_overrides={"gateway_url": "", "gateway_token": "", "instant_commands_enabled": True},
    )
    try:
        assert controller.gateway_client is None
        # Warm up once, then verify pure in-memory control dispatches well under 5 ms
        warm = await controller.submit_prompt("stop", capture_screen=False)
        assert warm is not None and warm.text == "Stopped."

        t0 = time.perf_counter()
        res_clear = await controller.submit_prompt("clear screen", capture_screen=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res_clear is not None and "Cleared" in res_clear.text
        assert elapsed_ms < 5.0

        res_priv = await controller.submit_prompt("privacy on", capture_screen=False)
        assert res_priv is not None and "Privacy Shield enabled" in res_priv.text
        assert controller.privacy_guard.manual_shield is True

        res_mute = await controller.submit_prompt("mute", capture_screen=False)
        assert res_mute is not None and controller.tts.enabled is False

        res_unmute = await controller.submit_prompt("unmute", capture_screen=False)
        assert res_unmute is not None and controller.tts.enabled is True

        old_sid = controller.session_id
        res_new = await controller.submit_prompt("new chat", capture_screen=False)
        assert res_new is not None and controller.session_id != old_sid

        summary = summarize_telemetry(controller.settings.data_dir / "logs" / "telemetry.jsonl")
        assert summary["fast_path_count"] == 6
    finally:
        await controller.aclose()


# ------------------------------------ 3. Hotkeys, KillSwitch & SafetySheet UI


def test_parse_hotkey_valid_and_invalid() -> None:
    assert parse_hotkey("Alt+Space") == (0x0001, 0x20)
    assert parse_hotkey("Ctrl+Shift+Space") == (0x0002 | 0x0004, 0x20)
    assert parse_hotkey("ctrl+alt+f12") == (0x0002 | 0x0001, 0x7B)
    assert parse_hotkey("Pause") == (0, 0x13)
    assert parse_hotkey("k") == (0, ord("K"))

    for bad in ("", "Alt+", "Space+Alt", "Alt+Space+F1", "Hyper+Space", "Ctrl+Shift"):
        with pytest.raises(ValueError):
            parse_hotkey(bad)


def test_wake_hotkey_backend_and_listener_fallback_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registered_calls: list[tuple[int, int]] = []

    class _FakeUser32:
        def PeekMessageW(self, *args) -> int:
            return 0

        def RegisterHotKey(self, _hwnd, _hid, mods, vk) -> int:
            registered_calls.append((mods, vk))
            if len(registered_calls) == 1:
                ctypes.set_last_error(1409)
                return 0
            return 1

        def GetMessageW(self, *args) -> int:
            return 0

        def PostThreadMessageW(self, *args) -> int:
            return 1

        def UnregisterHotKey(self, *args) -> int:
            return 1

    class _FakeKernel32:
        def GetCurrentThreadId(self) -> int:
            return 12345

    import ctypes

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        Win32HotkeyBackend,
        "_configure_win32",
        staticmethod(lambda: (_FakeUser32(), _FakeKernel32())),
    )

    backend = Win32HotkeyBackend(hotkeys=("Alt+Space", "Ctrl+Shift+Space"))
    listener = WakeWordListener(lambda _s: None, _make_settings(tmp_path), hotkey_backend=backend)
    listener.start()
    try:
        assert listener.hotkey_active is True
        assert listener.active_hotkey == "Ctrl+Shift+Space"
        assert listener.used_fallback is True
        assert listener.failed_hotkeys == [("Alt+Space", 1409)]
        assert "Alt+Space" in listener.hotkey_warning
        assert "Ctrl+Shift+Space" in listener.hotkey_warning
    finally:
        listener.stop()


def test_kill_switch_fallback_hotkeys_and_on_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes
    import ima.actions.kill_switch as ks_mod

    attempts: list[tuple[int, int]] = []
    quit_ev = threading.Event()
    cb_events: list[tuple[bool, str]] = []

    class _FakeUser32:
        def PeekMessageW(self, *args) -> int:
            return 0

        def RegisterHotKey(self, _hwnd, _hid, mods, vk) -> int:
            attempts.append((mods, vk))
            if len(attempts) == 1:
                ctypes.set_last_error(1409)
                return 0
            return 1

        def GetMessageW(self, *args) -> int:
            quit_ev.wait(timeout=2.0)
            return 0

        def PostThreadMessageW(self, *args) -> int:
            quit_ev.set()
            return 1

        def UnregisterHotKey(self, *args) -> int:
            return 1

    class _FakeKernel32:
        def GetCurrentThreadId(self) -> int:
            return 54321

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ks_mod, "_user32_hotkey", lambda: _FakeUser32())
    monkeypatch.setattr(ks_mod, "_kernel32_hotkey", lambda: _FakeKernel32())

    ks = KillSwitch(
        lambda: None,
        fallback_hotkeys=((0x4000, 0x7B, "F12"), (0x4006, 0x7B, "Ctrl+Shift+F12")),
        on_registered=lambda ok, lbl: cb_events.append((ok, lbl)),
    )
    ks.start()
    try:
        assert ks.wait_registered(2.0)
        assert ks.registered is True
        assert ks.used_fallback is True
        assert ks.active_hotkey_label == "Ctrl+Shift+F12"
        assert ks.failed_hotkeys == [("F12", 1409)]
        assert cb_events == [(True, "Ctrl+Shift+F12")]
    finally:
        ks.stop()
    assert ks.registered is False


def test_safety_sheet_set_kill_hotkey_label(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)

    sheet.set_kill_hotkey_label("Ctrl+Shift+F12")
    assert sheet.kill_btn.text() == "Ctrl+Shift+F12 Kill"
    assert "Ctrl+Shift+F12" in sheet.kill_btn.toolTip()

    sheet.set_kill_hotkey_label("")
    assert sheet.kill_btn.text() == "Kill"
    assert "unavailable" in sheet.kill_btn.toolTip().lower()


# ---------------------------------------------------------- 4. AudioRecorder


def _tone_frame(amp: int, length: int = 480) -> np.ndarray:
    return np.full(length, amp, dtype=np.int16)


def test_recorder_on_rms_ignore_leading_adaptive_silence_and_trim() -> None:
    rms_seen: list[float] = []

    def source(frame_len: int, _cancel: threading.Event | None):
        # 5 frames (150 ms) of loud chime bleed that MUST be ignored
        for _ in range(5):
            yield _tone_frame(20000, frame_len)
        # 15 frames (450 ms) silence pre-roll (>240 ms lead keep)
        for _ in range(15):
            yield _tone_frame(0, frame_len)
        # 65 frames (1950 ms) speech (>1800 ms adaptive threshold)
        for _ in range(65):
            yield _tone_frame(6000, frame_len)
        # 25 frames (750 ms) clean silence -> adaptive_silence_ms=300 stops early
        for _ in range(25):
            yield _tone_frame(0, frame_len)

    def flaky_rms(val: float) -> None:
        rms_seen.append(val)
        if len(rms_seen) == 1:
            raise RuntimeError("observer error must be swallowed")

    rec = AudioRecorder(
        sample_rate=16000,
        frame_ms=30,
        energy_threshold=0.01,
        silence_ms=1500,
        adaptive_silence_ms=300,
        pre_roll_ms=450,
        ignore_leading_ms=150,
        noise_escape_enabled=False,
        frame_source=source,
        on_rms=flaky_rms,
    )
    wav_bytes = rec.record_until_silence(max_seconds=10.0)
    assert wav_bytes
    assert rms_seen and all(0.0 <= v <= 1.0 for v in rms_seen)

    samples, sr = decode_wav_to_float32(wav_bytes, target_sr=16000)
    assert sr == 16000
    duration_ms = (samples.size / sr) * 1000.0
    # Expected trimmed length: full 450 ms pre-roll + 1950 ms speech + ~240 ms tail = ~2640 ms
    # (preserves soft word endings; shorter than full 450 ms + 1950 ms + 750 ms = 3150 ms)
    assert 2100.0 <= duration_ms <= 2800.0


def test_recorder_ignore_leading_prevents_false_onset_when_only_bleed() -> None:
    def source(frame_len: int, _cancel: threading.Event | None):
        for _ in range(4):
            yield _tone_frame(20000, frame_len)
        for _ in range(10):
            yield _tone_frame(0, frame_len)

    rec = AudioRecorder(
        sample_rate=16000,
        frame_ms=30,
        ignore_leading_ms=150,
        no_speech_timeout_s=0.4,
        frame_source=source,
    )
    assert rec.record_until_silence(max_seconds=5.0) == b""


# ------------------------------------------- 5. LocalTTS & EdgeNeuralBackend


async def test_tts_on_first_audio_fires_once_for_direct_and_pcm_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # _wrap_first_audio fires once and swallows exceptions
    raw_calls = 0

    def flaky_cb() -> None:
        nonlocal raw_calls
        raw_calls += 1
        raise RuntimeError("boom")

    once = _wrap_first_audio(flaky_cb)
    assert once is not None
    once()
    once()
    assert raw_calls == 1

    # Mock sounddevice.OutputStream so _stream_pcm_chunks emits multiple blocks without hardware
    writes = 0

    class _FakeOutStream:
        def __init__(self, **kw) -> None:
            pass

        def start(self) -> None:
            pass

        def write(self, _data) -> None:
            nonlocal writes
            writes += 1

        def abort(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(OutputStream=_FakeOutStream))

    pcm_hits = 0

    def on_pcm_first() -> None:
        nonlocal pcm_hits
        pcm_hits += 1

    _stream_pcm_chunks(
        [np.ones(2000, dtype=np.float32) * 0.1, np.ones(2000, dtype=np.float32) * 0.1],
        16000,
        threading.Event(),
        on_first_audio=on_pcm_first,
    )
    assert writes >= 4
    assert pcm_hits == 1

    # LocalTTS.speak with non-streaming backend fires once
    speak_hits = 0
    tts = LocalTTS(enabled=True, backends=[_DummyTTSBackend()])

    def _inc() -> None:
        nonlocal speak_hits
        speak_hits += 1

    await tts.speak("First sentence. Second sentence.", on_first_audio=_inc)
    assert speak_hits == 1

    # LocalTTS.open_stream with multiple chunks fires once
    stream_hits = 0

    def _inc_stream() -> None:
        nonlocal stream_hits
        stream_hits += 1

    stream = tts.open_stream(on_first_audio=_inc_stream)
    stream.push("First chunk.")
    stream.push("Second chunk.")
    stream.finish()
    await stream.wait()
    assert stream_hits == 1


def test_edge_neural_backend_reuses_persistent_loop_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_edge = types.SimpleNamespace(Communicate=lambda text, voice="", rate="+0%": None)
    fake_mini = types.SimpleNamespace()
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge)
    monkeypatch.setitem(sys.modules, "miniaudio", fake_mini)

    backend = EdgeNeuralBackend(voice="en-US-AvaMultilingualNeural")
    loop1 = backend._ensure_loop()
    thread1 = backend._loop_thread
    loop2 = backend._ensure_loop()
    assert loop1 is loop2
    assert thread1 is backend._loop_thread
    assert loop1.is_running()

    backend.close()
    assert loop1.is_closed()
    assert thread1 is not None and not thread1.is_alive()

    loop3 = backend._ensure_loop()
    assert loop3 is not loop1 and loop3.is_running()
    backend.close()


# --------------------------- 6. Concurrent abort isolation & OpenCode health


async def test_abort_isolation_gemini_and_gateway_clients(tmp_path: Path) -> None:
    # --- GeminiClient ---
    gem_release = asyncio.Event()
    gem_started: list[asyncio.Event] = [asyncio.Event(), asyncio.Event()]
    gem_counter = 0

    class _GemStream(httpx.AsyncByteStream):
        def __init__(self, idx: int, hold: bool) -> None:
            self._idx = idx
            self._hold = hold

        async def __aiter__(self):
            payload = {"candidates": [{"content": {"parts": [{"text": f"g{self._idx}"}]}}]}
            yield f"data: {json.dumps(payload)}\n\n".encode("utf-8")
            if self._hold:
                gem_started[self._idx].set()
                await gem_release.wait()

        async def aclose(self) -> None:
            gem_release.set()

    def gem_handler(req: httpx.Request) -> httpx.Response:
        nonlocal gem_counter
        idx = gem_counter
        gem_counter += 1
        hold = idx < 2
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_GemStream(idx, hold))

    gem = GeminiClient("AIzaTestKey1234567890", transport=httpx.MockTransport(gem_handler))
    try:
        async def _drain_gem() -> list[dict[str, Any]]:
            return [ev async for ev in gem.stream_chat([{"role": "user", "content": "hi"}])]

        t0 = asyncio.create_task(_drain_gem())
        t1 = asyncio.create_task(_drain_gem())
        await asyncio.wait_for(asyncio.gather(gem_started[0].wait(), gem_started[1].wait()), timeout=2.0)

        gem.abort()
        r0, r1 = await asyncio.wait_for(asyncio.gather(t0, t1), timeout=2.0)
        assert any(e.get("kind") == "aborted" for e in r0)
        assert any(e.get("kind") == "aborted" for e in r1)

        # A fresh call started after abort() MUST succeed without inheriting stale abort state
        r2 = await asyncio.wait_for(_drain_gem(), timeout=2.0)
        assert any(e.get("type") == "delta" and e.get("content") == "g2" for e in r2)
        assert not any(e.get("kind") == "aborted" for e in r2)
    finally:
        await gem.aclose()

    # --- GatewayClient ---
    gw_release = asyncio.Event()
    gw_started: list[asyncio.Event] = [asyncio.Event(), asyncio.Event()]
    gw_counter = 0

    class _GwStream(httpx.AsyncByteStream):
        def __init__(self, idx: int, hold: bool) -> None:
            self._idx = idx
            self._hold = hold

        async def __aiter__(self):
            yield f'data: {json.dumps({"choices": [{"delta": {"content": f"w{self._idx}"}}]})}\n\n'.encode("utf-8")
            if self._hold:
                gw_started[self._idx].set()
                await gw_release.wait()
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            gw_release.set()

    def gw_handler(req: httpx.Request) -> httpx.Response:
        nonlocal gw_counter
        idx = gw_counter
        gw_counter += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_GwStream(idx, hold=(idx < 2)),
        )

    gw = GatewayClient(_make_settings(tmp_path), transport=httpx.MockTransport(gw_handler))
    try:
        async def _drain_gw() -> list[dict[str, Any]]:
            return [ev async for ev in gw.stream_chat([{"role": "user", "content": "hi"}])]

        t0 = asyncio.create_task(_drain_gw())
        t1 = asyncio.create_task(_drain_gw())
        await asyncio.wait_for(asyncio.gather(gw_started[0].wait(), gw_started[1].wait()), timeout=2.0)

        gw.abort()
        r0, r1 = await asyncio.wait_for(asyncio.gather(t0, t1), timeout=2.0)
        assert any(e.get("kind") == "aborted" for e in r0)
        assert any(e.get("kind") == "aborted" for e in r1)

        r2 = await asyncio.wait_for(_drain_gw(), timeout=2.0)
        assert any(e.get("type") == "delta" and e.get("content") == "w2" for e in r2)
        assert not any(e.get("kind") == "aborted" for e in r2)
    finally:
        await gw.aclose()


async def test_opencode_abort_isolation_and_health_verify_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exe = tmp_path / "opencode.cmd"
    fake_exe.write_text("@echo off\n", encoding="utf-8")

    oc_missing = OpenCodeClient(executable=str(tmp_path / "missing_opencode.cmd"))
    with pytest.raises(GatewayUnavailableError):
        await oc_missing.health(verify_executable=True)

    oc = OpenCodeClient(executable=str(fake_exe))
    h = await oc.health(verify_executable=True)
    assert h.status == "ok"

    # Concurrent stream_chat abort isolation via fake async subprocesses
    started = [asyncio.Event(), asyncio.Event()]
    counter = 0

    class _FakeStdout:
        def __init__(self, idx: int, hold: bool, release: asyncio.Event) -> None:
            self._idx = idx
            self._hold = hold
            self._release = release
            self._sent = False

        async def readline(self) -> bytes:
            if not self._sent:
                self._sent = True
                if self._hold:
                    started[self._idx].set()
                    await self._release.wait()
                return (json.dumps({"type": "text", "part": {"text": f"oc{self._idx}"}}) + "\n").encode("utf-8")
            return b""

    class _FakeStderr:
        async def read(self) -> bytes:
            return b""

    class _FakeProc:
        def __init__(self, idx: int, hold: bool) -> None:
            self.pid = 9000 + idx
            self.returncode: int | None = None
            self._release = asyncio.Event()
            self.stdout = _FakeStdout(idx, hold, self._release)
            self.stderr = _FakeStderr()

        def terminate(self) -> None:
            self.returncode = -15
            self._release.set()

        def kill(self) -> None:
            self.returncode = -9
            self._release.set()

        async def wait(self) -> int:
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    async def _fake_exec(*cmd, **kw):  # noqa: ANN002, ANN003
        nonlocal counter
        idx = counter
        counter += 1
        return _FakeProc(idx, hold=(idx < 2))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(OpenCodeClient, "_terminate_proc", staticmethod(lambda p: p.terminate() if p else None))

    async def _drain_oc() -> list[dict[str, Any]]:
        return [ev async for ev in oc.stream_chat([{"role": "user", "content": "hi"}])]

    t0 = asyncio.create_task(_drain_oc())
    t1 = asyncio.create_task(_drain_oc())
    await asyncio.wait_for(asyncio.gather(started[0].wait(), started[1].wait()), timeout=2.0)
    oc.abort()
    r0, r1 = await asyncio.wait_for(asyncio.gather(t0, t1), timeout=2.0)
    assert any(e.get("kind") == "aborted" for e in r0)
    assert any(e.get("kind") == "aborted" for e in r1)

    r2 = await asyncio.wait_for(_drain_oc(), timeout=2.0)
    assert any(e.get("type") == "delta" and e.get("content") == "oc2" for e in r2)
    await oc.aclose()


# -------------------------------------------- 7. capture.py & mss reuse guard


def test_capture_extract_ui_flag_and_lazy_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, Any]] = []
    monkeypatch.setattr(
        capture_mod,
        "extract_ui_elements",
        lambda hwnd, window_rect=None: calls.append((hwnd, window_rect)) or ["el1"],
    )
    settings = _make_settings(tmp_path)
    win = WindowInfo(hwnd=777, process_name="app.exe", title="App", rect=(0, 0, 320, 240))
    monkeypatch.setattr(capture_mod, "get_foreground_window", lambda: win)

    capturer = ScreenCapturer(
        settings,
        PrivacyGuard(settings),
        window_provider=capture_mod.get_foreground_window,
        grab_fn=lambda _rect: Image.new("RGB", (320, 240), color=(1, 2, 3)),
    )
    # Bypass Win32 post-capture GetForegroundWindow check
    monkeypatch.setattr(sys, "platform", "linux")
    cap = capturer.capture_foreground(save=False, extract_ui=False)
    assert cap.ui_elements is None
    assert calls == []

    lazy = extract_ui_for_capture(cap)
    assert lazy == ["el1"]
    assert calls == [(777, (0, 0, 320, 240))]


def test_capture_mss_reuse_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real-looking mss module type caches and reuses _tls.mss_ctx
    created = 0
    closed = 0
    fail_next = False

    class _FakeShot:
        size = (10, 10)
        bgra = b"\x00\x00\x00\xff" * 100

    class _FakeRealMSS:
        __module__ = "mss.windows"
        monitors = [{"left": 0, "top": 0, "width": 100, "height": 100}]

        def __init__(self) -> None:
            nonlocal created
            created += 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

        def grab(self, _region):
            if fail_next:
                raise RuntimeError("GDI reset")
            return _FakeShot()

        def close(self) -> None:
            nonlocal closed
            closed += 1

    fake_mod = types.ModuleType("mss")
    fake_mod.mss = _FakeRealMSS  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mss", fake_mod)
    capture_mod._tls.mss_ctx = None
    capture_mod._tls.mss_factory = None

    try:
        capture_mod._mss_grab_with_rect((0, 0, 10, 10))
        capture_mod._mss_grab_with_rect((0, 0, 10, 10))
        assert created == 1 and closed == 0

        fail_next = True
        with pytest.raises(capture_mod.CaptureError):
            capture_mod._mss_grab_with_rect((0, 0, 10, 10))
        assert closed == 1
        assert capture_mod._tls.mss_ctx is None

        # Non-real SimpleNamespace factory is never cached
        ns_entered = 0
        ns_exited = 0

        class _FakeTestMSS:
            monitors = [{"left": 0, "top": 0, "width": 100, "height": 100}]

            def __enter__(self):
                nonlocal ns_entered
                ns_entered += 1
                return self

            def __exit__(self, *args):
                nonlocal ns_exited
                ns_exited += 1
                return False

            def grab(self, _region):
                return _FakeShot()

        monkeypatch.setitem(sys.modules, "mss", types.SimpleNamespace(mss=_FakeTestMSS))
        capture_mod._mss_grab_with_rect((0, 0, 10, 10))
        capture_mod._mss_grab_with_rect((0, 0, 10, 10))
        assert ns_entered == 2 and ns_exited == 2
        assert capture_mod._tls.mss_ctx is None
    finally:
        capture_mod._tls.mss_ctx = None
        capture_mod._tls.mss_factory = None


# -------------------------------------------- 8. grounding_refine parallelism


async def test_grounding_refine_parallel_speedup_order_and_concurrency_cap() -> None:
    img = Image.new("RGB", (400, 400), color=(20, 20, 20))
    items = [
        {"type": "box", "box_2d": [100, 100, 200, 200], "label": "slow-0"},
        {"type": "box", "box_2d": [300, 300, 400, 400], "label": "mid-1"},
        {"type": "box", "box_2d": [500, 500, 600, 600], "label": "fast-2"},
    ]
    delays = {"slow-0": 0.14, "mid-1": 0.08, "fast-2": 0.02}

    async def _call(messages: list[dict[str, Any]]) -> str:
        text = messages[0]["content"][0]["text"]
        for name, d in delays.items():
            if name in text:
                await asyncio.sleep(d)
                break
        return '{"box_2d": [250, 250, 750, 750]}'

    t0 = time.perf_counter()
    out, outcomes = await refine_annotation_items(items, img, _call, timeout=2.0, max_concurrency=3)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.23
    assert [o.index for o in outcomes] == [0, 1, 2]
    assert [o.target for o in outcomes] == ["slow-0", "mid-1", "fast-2"]
    assert all(it["box_2d"] != orig["box_2d"] for it, orig in zip(out, items))

    # Strict max_concurrency=1
    active = 0
    peak = 0

    async def _tracked_call(_messages: list[dict[str, Any]]) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return '{"box_2d": [250, 250, 750, 750]}'

    _, outcomes_seq = await refine_annotation_items(items, img, _tracked_call, timeout=2.0, max_concurrency=1)
    assert peak == 1
    assert [o.index for o in outcomes_seq] == [0, 1, 2]


# -------------------------------------------- 9. ImaController optimizations


async def test_controller_change_gate_dedup_beyond_two_seconds(qtbot, tmp_path: Path) -> None:
    now = [100.0]
    seen_has_image: list[bool] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/chat/completions":
            body = json.loads(req.content.decode("utf-8"))
            last_msg = body["messages"][-1]
            content = last_msg.get("content")
            seen_has_image.append(
                isinstance(content, list)
                and any(p.get("type") == "image_url" for p in content)
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_openai([{"choices": [{"delta": {"content": "Got it."}}]}]),
            )
        return httpx.Response(404)

    gate = ChangeGate(heartbeat_s=None, clock_fn=lambda: now[0])
    controller = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        settings_overrides={"screen_heartbeat_s": 0.0},
        change_gate=gate,
    )
    try:
        await controller.submit_prompt("What is wrong with R2?", capture_screen=True)
        now[0] += 5.0  # > 2 s later, unchanged screen
        await controller.submit_prompt("And what about C1?", capture_screen=True)
        assert seen_has_image == [True, False]
        user_rows = [
            m for m in controller.store.get_messages(controller.session_id) if m["role"] == "user"
        ]
        assert [bool(m["has_image"]) for m in user_rows] == [True, False]
        telem_lines = [
            json.loads(line)
            for line in (controller.settings.data_dir / "logs" / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [row["screen_changed"] for row in telem_lines] == [True, False]
    finally:
        await controller.aclose()


async def test_controller_parallel_auto_read_tool_calls(qtbot, tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("alpha", encoding="utf-8")
    f2.write_text("beta", encoding="utf-8")

    rounds: list[list[dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/chat/completions":
            body = json.loads(req.content.decode("utf-8"))
            rounds.append(body["messages"])
            if len(rounds) == 1:
                sse = _sse_openai(
                    [
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "c0",
                                                "function": {"name": "read_file", "arguments": json.dumps({"path": str(f1)})},
                                            },
                                            {
                                                "index": 1,
                                                "id": "c1",
                                                "function": {"name": "read_file", "arguments": json.dumps({"path": str(f2)})},
                                            },
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ]
                )
            else:
                sse = _sse_openai([{"choices": [{"delta": {"content": "Both read."}}]}])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    controller = _build_controller(qtbot, tmp_path, transport=httpx.MockTransport(handler))
    lock = threading.Lock()
    active = 0
    peak = 0
    orig_exec = controller.executor.execute

    def _slow_exec(proposal, approved, session_id="default"):  # noqa: ANN001
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.12)
        try:
            return orig_exec(proposal, approved, session_id)
        finally:
            with lock:
                active -= 1

    controller.executor.execute = _slow_exec  # type: ignore[method-assign]
    try:
        t0 = time.perf_counter()
        reply = await controller.submit_prompt("Read a.txt and b.txt", capture_screen=False)
        elapsed = time.perf_counter() - t0
        assert reply is not None and reply.text == "Both read."
        assert peak == 2
        assert elapsed < 0.24
        tool_msgs = [m for m in rounds[1] if m.get("role") == "tool"]
        assert len(tool_msgs) == 2
        assert [m["tool_call_id"] for m in tool_msgs] == ["c0", "c1"]
        assert "alpha" in tool_msgs[0]["content"]
        assert "beta" in tool_msgs[1]["content"]
    finally:
        await controller.aclose()


async def test_controller_preserve_hud_text_on_tier3_refusal_and_fallback_diagnostic(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    controller = _build_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "gemini",
            "gemini_api_key": "",
            "fallback_gateway_url": "https://fallback.example.com",
            "fallback_gateway_token": "fb-tok-256",
        },
    )
    try:
        # Fallback backend honesty diagnostic stays visible even when connected
        assert controller._using_fallback_backend is True
        assert "Missing GEMINI_API_KEY" in controller._fallback_reason
        controller._on_health_update(
            True,
            GatewayHealth(
                status="ok",
                gpu="Fallback GPU",
                vram_free_mb=8000,
                vlm_model="qwen",
                stt_model="",
                context_limit=8192,
            ),
        )
        dlg = controller.tray.open_settings_dialog()
        diag = dlg.diagnostic_label.text()
        assert "Using fallback backend" in diag
        assert "Missing GEMINI_API_KEY" in diag
        assert dlg.diagnostic_label.isVisible()

        # 1-step SafetySheet Tier-3 refusal preserves prior HUD answer text
        controller._last_reply = AssistantReply(text="Here is the safe explanation.", spoken_text="")
        controller.hud.show_reply(controller._last_reply)
        tier3 = ActionProposal(
            id="t3-preserve",
            action_type=ActionType.RUN_SHELL_COMMAND,
            tier=PermissionTier.LOW_IMPACT,
            payload=r"reg add HKLM\Software\Evil /v X /d 1",
            label="Edit registry",
            working_dir=str(tmp_path),
            requires_approval=False,
        )
        controller.handle_action_request(tier3, preserve_hud_text=True)
        assert not controller.safety_sheet.isVisible()
        assert controller.orb.state == ImaState.BLOCKED
        hud_text = controller.hud.answer_label.text()
        assert "Here is the safe explanation." in hud_text
        assert "Blocked by local safety policy" in hud_text
    finally:
        await controller.aclose()
