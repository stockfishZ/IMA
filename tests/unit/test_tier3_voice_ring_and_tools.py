"""Unit tests for Tier 3 Lane 4: SharedMicRingBuffer, zero wake-clipping, window/CDP tool schemas & context hygiene."""

from __future__ import annotations

import io
import json
import sys
import threading
import time
import types
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from ima.audio import recorder as recorder_mod
from ima.audio import wake_word as wake_mod
from ima.audio.recorder import AudioRecorder, SharedMicRingBuffer, rms_level
from ima.audio.wake_word import OWW_FRAME_SAMPLES, SAMPLE_RATE, WakeWordListener
from ima.config import ImaSettings
from ima.controller.tools import (
    BROWSER_ACT_TOOL_NAME,
    BROWSER_CDP_TOOL_NAMES,
    BROWSER_CDP_TOOL_SCHEMAS,
    BROWSER_NAVIGATE_TOOL_NAME,
    BROWSER_READ_DOM_TOOL_NAME,
    BROWSER_TABS_TOOL_NAME,
    IMA_TOOLS,
    WINDOW_CONTROL_TOOL_NAME,
    WINDOW_CONTROL_TOOL_SCHEMA,
    get_tools_for_mode,
)
from ima.memory.context_builder import ContextBuilder, WORK_SYSTEM_PROMPT
from ima.memory.store import MemoryStore
from ima.models import AssistantMode, CaptureResult, WindowInfo

SR = 16000
FRAME = 480  # 30 ms @ 16 kHz


def _tone(amplitude: int, *, length: int = FRAME, freq: float = 220.0) -> np.ndarray:
    t = np.arange(length, dtype=np.float64)
    return (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype(np.int16)


class _FakeHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        self.callback = callback
        return True

    def stop(self) -> None:
        pass


# --------------------------------------------------- 1. SharedMicRingBuffer ---


def test_shared_mic_ring_buffer_python_deque_fallback_and_wraparound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    ring = SharedMicRingBuffer(capacity_samples=1600, sample_rate=SR)  # 100 ms ring
    assert ring.using_rust is False
    assert len(ring) == 0
    assert ring.snapshot_all().size == 0
    assert ring.snapshot_last_ms(50).size == 0

    chunk1 = np.arange(1000, dtype=np.int16)
    chunk2 = np.arange(1000, 2000, dtype=np.int16)
    ring.push(chunk1)
    assert len(ring) == 1000
    # Push bytes (including odd trailing byte safely truncated)
    ring.push_bytes(chunk2.astype("<i2").tobytes() + b"\x99")
    assert len(ring) == 1600

    snap = ring.snapshot_all()
    assert snap.dtype == np.int16
    assert np.array_equal(snap, np.arange(400, 2000, dtype=np.int16))

    # Last 25 ms @ 16 kHz = 400 samples
    last_25 = ring.snapshot_last_ms(25)
    assert last_25.size == 400
    assert np.array_equal(last_25, np.arange(1600, 2000, dtype=np.int16))

    # Drain returns trailing samples and clears ring
    drained = ring.drain_last_ms(50)
    assert drained.size == 800
    assert np.array_equal(drained, np.arange(1200, 2000, dtype=np.int16))
    assert len(ring) == 0


def test_shared_mic_ring_buffer_uses_rust_backend_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FakeRustRing:
        def __init__(self, capacity: int = 32000) -> None:
            self.capacity = capacity
            self.buf: list[int] = []

        def push_bytes(self, data: bytes) -> None:
            calls.append("push_bytes")
            arr = np.frombuffer(data, dtype="<i2")
            self.buf.extend(arr.tolist())
            if len(self.buf) > self.capacity:
                self.buf = self.buf[-self.capacity :]

        def snapshot_last_ms(self, ms: int) -> list[int]:
            calls.append(f"snapshot_last_ms:{ms}")
            n = min(len(self.buf), int(round(ms * SR / 1000.0)))
            return self.buf[-n:] if n > 0 else []

        def snapshot_all(self) -> list[int]:
            calls.append("snapshot_all")
            return list(self.buf)

        def clear(self) -> None:
            calls.append("clear")
            self.buf.clear()

        def len(self) -> int:
            return len(self.buf)

    fake_rs = types.SimpleNamespace(AudioRingBuffer=_FakeRustRing)
    monkeypatch.setattr(recorder_mod, "rust_module", lambda: fake_rs)

    ring = SharedMicRingBuffer(capacity_samples=32000, sample_rate=SR)
    assert ring.using_rust is True
    samples = np.arange(10, 490, dtype=np.int16)
    ring.push(samples)
    assert len(ring) == 480
    assert np.array_equal(ring.snapshot_last_ms(30), samples)
    assert np.array_equal(ring.snapshot_all(), samples)
    ring.clear()
    assert len(ring) == 0
    assert calls == ["push_bytes", "snapshot_last_ms:30", "snapshot_all", "clear"]


def test_shared_mic_ring_buffer_and_rms_level_live_rust_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMA_DISABLE_RUST", raising=False)
    rs = recorder_mod.rust_module()
    if rs is None or not hasattr(rs, "AudioRingBuffer") or not hasattr(rs, "rms_level_i16_bytes"):
        pytest.skip("_ima_rust Tier 3 audio exports not built")

    ring_rs = SharedMicRingBuffer(capacity_samples=1600, sample_rate=SR)
    assert ring_rs.using_rust is True
    samples = np.arange(-1000, 1000, dtype=np.int16)
    ring_rs.push(samples)
    assert len(ring_rs) == 1600
    assert np.array_equal(ring_rs.snapshot_all(), samples[-1600:])
    assert np.array_equal(ring_rs.snapshot_last_ms(25), samples[-400:])

    frame = _tone(9500)
    rs_rms = rms_level(frame)
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    py_rms = rms_level(frame)
    assert abs(rs_rms - py_rms) < 1e-5


def test_shared_mic_ring_buffer_thread_safe_concurrent_push_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    ring = SharedMicRingBuffer(capacity_samples=4800, sample_rate=SR)
    errors: list[Exception] = []

    def producer() -> None:
        try:
            for i in range(60):
                ring.push(np.full(FRAME, i, dtype=np.int16))
        except Exception as exc:
            errors.append(exc)

    def consumer() -> None:
        try:
            for _ in range(60):
                snap = ring.snapshot_last_ms(100)
                assert snap.dtype == np.int16
                assert snap.size <= 1600
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=producer)
    t2 = threading.Thread(target=consumer)
    t1.start()
    t2.start()
    t1.join(3.0)
    t2.join(3.0)
    assert errors == []
    assert len(ring) == 4800


# ------------------------------------------- 2. Zero-copy rms_level_i16_bytes ---


def test_rms_level_prefers_zero_copy_bytes_rust_helper_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = _tone(10000)
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    py_rms = rms_level(frame)
    assert 0.20 < py_rms < 0.24

    seen: list[tuple[str, int]] = []

    class _FastRust:
        def rms_level_i16_bytes(self, pcm_bytes: bytes) -> float:
            seen.append(("bytes", len(pcm_bytes)))
            arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float64) / 32768.0
            return float(np.sqrt(np.mean(arr * arr)))

        def rms_level_i16(self, _samples: list[int]) -> float:
            raise AssertionError("Must use rms_level_i16_bytes without .tolist() allocation")

    monkeypatch.delenv("IMA_DISABLE_RUST", raising=False)
    monkeypatch.setattr(recorder_mod, "rust_module", lambda: _FastRust())
    fast_rms = rms_level(frame)
    assert seen == [("bytes", FRAME * 2)]
    assert abs(fast_rms - py_rms) < 1e-6

    # Legacy Rust module without rms_level_i16_bytes still falls back cleanly to rms_level_i16
    legacy_calls = [0]

    class _LegacyRust:
        def rms_level_i16(self, samples: list[int]) -> float:
            legacy_calls[0] += 1
            arr = np.asarray(samples, dtype=np.float64) / 32768.0
            return float(np.sqrt(np.mean(arr * arr)))

    monkeypatch.setattr(recorder_mod, "rust_module", lambda: _LegacyRust())
    legacy_rms = rms_level(frame)
    assert legacy_calls[0] == 1
    assert abs(legacy_rms - py_rms) < 1e-6


# ---------------------- 3. WakeWordListener -> AudioRecorder zero wake clipping ---


def test_wake_listener_ring_buffer_active_only_when_enabled_and_feeds_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    disabled_listener = WakeWordListener(
        lambda _s: None,
        ImaSettings(data_dir=tmp_path, wake_word_enabled=False),
        hotkey_backend=_FakeHotkey(),
    )
    assert disabled_listener.shared_ring is None
    assert disabled_listener.get_pre_roll_pcm16().size == 0

    kws_dir = tmp_path / "models" / "kws" / "sherpa-onnx-kws-test"
    kws_dir.mkdir(parents=True)
    (kws_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    (kws_dir / "bpe.model").write_bytes(b"stub")

    post_wake_sent = threading.Event()
    frame_counter = [0]

    class _FakeSherpaDet:
        def __init__(self, _dir, _phrase, *, on_detect, **_kw) -> None:  # noqa: ANN001
            self._on_detect = on_detect
            self._fired = False

        def reset(self) -> None:
            pass

        def process(self, _frame: np.ndarray) -> str | None:
            if not self._fired and frame_counter[0] >= 2:
                self._fired = True
                self._on_detect()
                return "HEY_IMA"
            return None

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self, n: int):
            frame_counter[0] += 1
            idx = frame_counter[0]
            if idx <= 2:
                buf = _tone(4000, length=n)
            else:
                buf = _tone(11000, length=n)
                if idx >= 4:
                    post_wake_sent.set()
            time.sleep(0.005)
            return buf.reshape(-1, 1), False

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(InputStream=lambda **_kw: _FakeStream()))
    monkeypatch.setattr(wake_mod, "_load_sherpa_onnx", lambda: object())
    monkeypatch.setattr(wake_mod, "SherpaKwsDetector", _FakeSherpaDet)

    events: list[str] = []
    listener = WakeWordListener(
        events.append,
        ImaSettings(data_dir=tmp_path, wake_word_enabled=True),
        hotkey_backend=_FakeHotkey(),
    )
    assert listener.shared_ring is not None
    assert listener.shared_ring.capacity_samples == SAMPLE_RATE * 2
    listener.start()
    try:
        assert post_wake_sent.wait(timeout=2.0)
        listener.pause(wait_timeout=1.0)
        assert events == ["wake_word"]
        assert len(listener.shared_ring) >= OWW_FRAME_SAMPLES * 3
        pre_roll = listener.get_pre_roll_pcm16()
        assert pre_roll.dtype == np.int16
        assert pre_roll.size >= OWW_FRAME_SAMPLES * 2
    finally:
        listener.stop()
    assert len(listener.shared_ring) == 0


def test_recorder_prepends_pre_roll_and_drops_140ms_chime_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    # 1280 samples (80 ms, non-multiple of 480) of speech spoken right during wake handoff
    pre_roll_speech = _tone(10000, length=1280)
    ring = SharedMicRingBuffer(capacity_samples=SR * 2, sample_rate=SR)
    ring.push(pre_roll_speech)

    # Live stream starts with 140ms (5 frames) of continued speech, then silence
    live_frames = [_tone(9500)] * 5 + [_tone(0)] * 40

    def source(frame_len: int, _cancel):
        assert frame_len == FRAME
        yield from live_frames

    # With pre_roll from shared_ring, ignore_leading_ms=140 MUST be dropped so zero speech is lost!
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=600,
        ignore_leading_ms=140,
        noise_escape_enabled=False,
        use_room_ear=False,
        frame_source=source,
    )
    wav_bytes = rec.record_until_silence(max_seconds=4.0, shared_ring=ring, pre_roll_ring_ms=200)
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        # Must contain all 1280 pre-roll samples + all 5 live speech frames (2400) + tail
        assert wf.getnframes() >= 1280 + 5 * FRAME

    # Direct pre_roll_pcm16 parameter also works when the ENTIRE short command happened pre-roll!
    def silent_live_source(frame_len: int, _cancel):
        for _ in range(40):
            yield _tone(0, length=frame_len)

    rec_pre_only = AudioRecorder(
        sample_rate=SR,
        silence_ms=450,
        ignore_leading_ms=140,
        noise_escape_enabled=False,
        use_room_ear=False,
        frame_source=silent_live_source,
    )
    wav_pre = rec_pre_only.record_until_silence(
        max_seconds=4.0,
        pre_roll_pcm16=_tone(10000, length=FRAME * 6),  # 180 ms speech purely in pre-roll
    )
    assert wav_pre[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_pre), "rb") as wf:
        assert wf.getnframes() >= FRAME * 6

    # Without pre-roll, ignore_leading_ms=140 STILL skips leading chime frames cleanly
    rec_no_pre = AudioRecorder(
        sample_rate=SR,
        silence_ms=600,
        no_speech_timeout_s=0.4,
        ignore_leading_ms=140,
        noise_escape_enabled=False,
        use_room_ear=False,
        frame_source=lambda fl, _c: iter([_tone(9500, length=fl)] * 4 + [_tone(0, length=fl)] * 30),
    )
    # All 4 loud frames (120 ms) fall inside the 140 ms chime window -> ignored as silence
    assert rec_no_pre.record_until_silence(max_seconds=2.0) == b""


def test_recorder_quiet_pre_roll_does_not_exhaust_no_speech_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    # 500 ms of quiet pre-roll + live speech arriving at 150 ms must NOT trip a 300 ms no_speech_timeout
    quiet_pre = np.zeros(SR // 2, dtype=np.int16)
    live = [_tone(0)] * 5 + [_tone(9500)] * 10 + [_tone(0)] * 35
    rec = AudioRecorder(
        sample_rate=SR,
        silence_ms=450,
        no_speech_timeout_s=0.3,
        noise_escape_enabled=False,
        use_room_ear=False,
        frame_source=lambda _fl, _c: iter(live),
    )
    wav = rec.record_until_silence(max_seconds=4.0, pre_roll_pcm16=quiet_pre)
    assert wav[:4] == b"RIFF"


# ------------------------------- 4. Window Control & Opt-in CDP Tool Schemas ---


def test_window_control_and_cdp_tool_schemas_and_kv_cache_freezing() -> None:
    # Core IMA_TOOLS catalog untouched so test_tool_schemas.py byte-budget & 28-count remain exact
    assert len(IMA_TOOLS) == 28
    assert len(json.dumps(IMA_TOOLS, separators=(",", ":"))) <= 11500

    # window_control schema contract
    wc_fn = WINDOW_CONTROL_TOOL_SCHEMA["function"]
    assert wc_fn["name"] == WINDOW_CONTROL_TOOL_NAME == "window_control"
    assert wc_fn["parameters"]["required"] == ["op"]
    assert wc_fn["parameters"]["properties"]["op"]["enum"] == [
        "minimize",
        "maximize",
        "restore",
        "snap_left",
        "snap_right",
        "close",
    ]
    assert "target" in wc_fn["parameters"]["properties"]

    # 4 compact opt-in CDP browser tools
    cdp_by_name = {t["function"]["name"]: t["function"] for t in BROWSER_CDP_TOOL_SCHEMAS}
    assert set(cdp_by_name) == {
        BROWSER_TABS_TOOL_NAME,
        BROWSER_NAVIGATE_TOOL_NAME,
        BROWSER_READ_DOM_TOOL_NAME,
        BROWSER_ACT_TOOL_NAME,
    } == BROWSER_CDP_TOOL_NAMES
    assert cdp_by_name[BROWSER_TABS_TOOL_NAME]["parameters"]["properties"]["action"]["enum"] == [
        "list",
        "new",
        "switch",
        "close",
    ]
    assert cdp_by_name[BROWSER_NAVIGATE_TOOL_NAME]["parameters"]["required"] == ["url"]
    assert "max_elements" in cdp_by_name[BROWSER_READ_DOM_TOOL_NAME]["parameters"]["properties"]
    assert cdp_by_name[BROWSER_ACT_TOOL_NAME]["parameters"]["required"] == ["action", "selector_or_id"]
    assert cdp_by_name[BROWSER_ACT_TOOL_NAME]["parameters"]["properties"]["action"]["enum"] == [
        "click",
        "fill",
        "select",
        "submit",
        "scroll",
    ]
    cdp_bytes = len(json.dumps(list(BROWSER_CDP_TOOL_SCHEMAS), separators=(",", ":")))
    assert cdp_bytes <= 1200, f"CDP schemas too large: {cdp_bytes} bytes"

    # Default include_browser_cdp=False excludes CDP tools (KV-Cache Guardrail #1)
    work_default = get_tools_for_mode("work")
    work_enum = get_tools_for_mode(AssistantMode.WORK, include_guide=False, include_browser_cdp=False)
    assert json.dumps(work_default, separators=(",", ":")) == json.dumps(work_enum, separators=(",", ":"))
    work_default_names = {t["function"]["name"] for t in work_default}
    assert WINDOW_CONTROL_TOOL_NAME in work_default_names
    assert BROWSER_CDP_TOOL_NAMES.isdisjoint(work_default_names)

    # include_browser_cdp=True adds all 4 frozen CDP tools deterministically
    work_cdp_a = get_tools_for_mode("work", include_browser_cdp=True)
    work_cdp_b = get_tools_for_mode(AssistantMode.WORK, include_browser_cdp=True)
    assert json.dumps(work_cdp_a, separators=(",", ":")) == json.dumps(work_cdp_b, separators=(",", ":"))
    work_cdp_names = {t["function"]["name"] for t in work_cdp_a}
    assert BROWSER_CDP_TOOL_NAMES <= work_cdp_names
    assert WINDOW_CONTROL_TOOL_NAME in work_cdp_names

    # Buddy mode default vs CDP opt-in
    buddy_default = get_tools_for_mode("buddy")
    buddy_default_names = {t["function"]["name"] for t in buddy_default}
    assert WINDOW_CONTROL_TOOL_NAME in buddy_default_names
    assert BROWSER_CDP_TOOL_NAMES.isdisjoint(buddy_default_names)

    buddy_cdp = get_tools_for_mode("buddy", include_browser_cdp=True)
    assert BROWSER_CDP_TOOL_NAMES <= {t["function"]["name"] for t in buddy_cdp}

    # Guide mode stays non-destructive
    guide_default_names = {t["function"]["name"] for t in get_tools_for_mode("guide")}
    assert WINDOW_CONTROL_TOOL_NAME not in guide_default_names
    assert BROWSER_CDP_TOOL_NAMES.isdisjoint(guide_default_names)

    guide_cdp_names = {t["function"]["name"] for t in get_tools_for_mode("guide", include_browser_cdp=True)}
    assert {BROWSER_TABS_TOOL_NAME, BROWSER_READ_DOM_TOOL_NAME} <= guide_cdp_names
    assert BROWSER_ACT_TOOL_NAME not in guide_cdp_names
    assert BROWSER_NAVIGATE_TOOL_NAME not in guide_cdp_names


# ------------------------------ 5. ContextBuilder Enum hygiene & Work prompt ---


def _make_capture(tmp_path: Path, process_name: str, title: str, name: str) -> CaptureResult:
    p = tmp_path / name
    Image.new("RGB", (64, 48), (20, 30, 40)).save(p, format="PNG")
    return CaptureResult(
        window=WindowInfo(hwnd=1, process_name=process_name, title=title, rect=(0, 0, 64, 48)),
        image_bytes=p.read_bytes(),
        mime_type="image/png",
        width=64,
        height=48,
        saved_path=str(p),
    )


def test_context_builder_accepts_assistant_mode_enum_and_keeps_work_prompt_lean(
    tmp_path: Path,
) -> None:
    assert "window_control" in WORK_SYSTEM_PROMPT
    assert "press_key" in WORK_SYSTEM_PROMPT
    assert "[0,0,1000,1000]" in WORK_SYSTEM_PROMPT
    assert len(WORK_SYSTEM_PROMPT) < 1800

    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )
    store = MemoryStore(settings.db_path)
    try:
        sid = store.create_session("enum-hygiene")
        builder = ContextBuilder(store, settings)
        cap_chrome = _make_capture(tmp_path, "chrome.exe", "GitHub - Google Chrome", "c.png")
        cap_code = _make_capture(tmp_path, "Code.exe", "main.py - VS Code", "v.png")

        msgs_enum_work = builder.build_messages(sid, "Open PR", cap_chrome, assistant_mode=AssistantMode.WORK)
        msgs_str_work = builder.build_messages(sid, "Open PR", cap_chrome, assistant_mode="work")
        msgs_code_work = builder.build_messages(sid, "Edit file", cap_code, assistant_mode=AssistantMode.WORK)

        # Raw AssistantMode.WORK produces identical static Work system prompt as "work"
        assert msgs_enum_work[0]["content"] == msgs_str_work[0]["content"]
        assert msgs_enum_work[0]["content"] == msgs_code_work[0]["content"]
        assert len(msgs_enum_work[0]["content"]) < 1800
        assert "Spoken cadence" not in msgs_enum_work[0]["content"]
        assert "window_control" in msgs_enum_work[0]["content"]
        assert "[0,0,1000,1000]" in msgs_enum_work[0]["content"]

        # Playbook is still injected dynamically in user turn when AssistantMode.WORK enum is passed
        user_text = "\n".join(
            str(p.get("text") or "")
            for p in msgs_enum_work[-1]["content"]
            if isinstance(p, dict) and p.get("type") == "text"
        )
        assert "Playbook (Browser)" in user_text

        # Raw AssistantMode.BUDDY stays on Buddy system prompt
        msgs_buddy_enum = builder.build_messages(sid, "Hey", cap_chrome, assistant_mode=AssistantMode.BUDDY)
        msgs_buddy_str = builder.build_messages(sid, "Hey", cap_chrome, assistant_mode="buddy")
        assert msgs_buddy_enum[0]["content"] == msgs_buddy_str[0]["content"]
        assert "Spoken cadence" in msgs_buddy_enum[0]["content"]
    finally:
        store.close()
