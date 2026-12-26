"""Unit and UI tests for the optional Resemble AI Chatterbox TTS backend."""

from __future__ import annotations

import logging
import threading
import types
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PySide6.QtCore import Qt

from ima.audio import tts as tts_mod
from ima.audio.tts import ChatterboxBackend, LocalTTS, _chatterbox_factory
from ima.config import ImaSettings
from ima.security.egress import EgressPolicy
from ima.ui.tray_settings import TrayController


class _FakeTensor:
    """Minimal torch.Tensor stand-in returning a [1, N] float32 array."""

    def __init__(self, data: np.ndarray) -> None:
        self._data = data.astype(np.float32)

    def detach(self) -> "_FakeTensor":
        return self

    def cpu(self) -> "_FakeTensor":
        return self

    def numpy(self) -> np.ndarray:
        return self._data


class _FakeChatterboxModel:
    def __init__(self, sr: int = 24000, *, conds: dict | None = None) -> None:
        self.sr = sr
        self.conds = {"speaker": "default"} if conds is None else conds
        self.calls: list[dict] = []
        self.on_generate = None

    def generate(
        self,
        text: str,
        *,
        audio_prompt_path: str | None = None,
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
    ) -> _FakeTensor:
        self.calls.append(
            {
                "text": text,
                "audio_prompt_path": audio_prompt_path,
                "exaggeration": exaggeration,
                "cfg_weight": cfg_weight,
            }
        )
        if audio_prompt_path is not None and isinstance(self.conds, dict):
            # Reproduce upstream Issue #122 in-place mutation.
            self.conds["speaker"] = f"cloned:{Path(audio_prompt_path).name}"
        if callable(self.on_generate):
            self.on_generate()
        t = np.linspace(0.0, 0.25, int(self.sr * 0.25), endpoint=False, dtype=np.float32)
        wave = (0.3 * np.sin(2.0 * np.pi * 440.0 * t)).reshape(1, -1)
        return _FakeTensor(wave)


def test_chatterbox_standard_synthesis_and_prosody() -> None:
    model = _FakeChatterboxModel(sr=24000)
    backend = ChatterboxBackend(
        variant="standard",
        device="cpu",
        exaggeration=0.5,
        cfg_weight=0.5,
        model=model,
    )
    assert backend.name == "chatterbox"

    res_excited = backend.synthesize_pcm("Awesome, that works!")
    assert res_excited is not None
    pcm, sr = res_excited
    assert sr == 24000
    assert pcm.ndim == 1
    assert pcm.dtype == np.float32
    assert pcm.size > 0
    assert 0.25 <= model.calls[0]["exaggeration"] <= 1.0
    assert 0.2 <= model.calls[0]["cfg_weight"] <= 1.0
    assert model.calls[0]["exaggeration"] > 0.5

    res_warn = backend.synthesize_pcm("Warning, high voltage on that rail.")
    assert res_warn is not None
    assert model.calls[1]["exaggeration"] < 0.5
    assert model.calls[1]["cfg_weight"] > 0.5


def test_chatterbox_turbo_passes_zero_exaggeration_and_cfg() -> None:
    model = _FakeChatterboxModel(sr=24000)
    backend = ChatterboxBackend(
        variant="turbo",
        device="cpu",
        exaggeration=0.9,
        cfg_weight=0.8,
        model=model,
    )
    res = backend.synthesize_pcm("Awesome, nailed it!")
    assert res is not None
    assert model.calls[0]["exaggeration"] == 0.0
    assert model.calls[0]["cfg_weight"] == 0.0


def test_chatterbox_voice_prompt_restores_default_conds_and_ignores_missing(tmp_path: Path) -> None:
    prompt_file = tmp_path / "ref.wav"
    prompt_file.write_bytes(b"RIFF0000WAVEfmt ")

    model = _FakeChatterboxModel(conds={"speaker": "builtin"})
    backend = ChatterboxBackend(voice_prompt=str(prompt_file), model=model)

    assert backend.synthesize_pcm("Hello with cloned voice.") is not None
    assert model.calls[-1]["audio_prompt_path"] == str(prompt_file)
    assert model.conds["speaker"] == "cloned:ref.wav"

    # Switching back to empty restores the saved default conds.
    backend._voice_prompt = ""
    assert backend.synthesize_pcm("Back to default voice.") is not None
    assert model.calls[-1]["audio_prompt_path"] is None
    assert model.conds["speaker"] == "builtin"

    # Non-existent prompt path safely falls back to None.
    backend._voice_prompt = str(tmp_path / "does_not_exist.wav")
    assert backend.synthesize_pcm("Missing prompt fallback.") is not None
    assert model.calls[-1]["audio_prompt_path"] is None


def test_chatterbox_stop_event_and_empty_text_return_none() -> None:
    model = _FakeChatterboxModel()
    backend = ChatterboxBackend(model=model)

    assert backend.synthesize_pcm("   ") is None
    assert model.calls == []

    stop_before = threading.Event()
    stop_before.set()
    assert backend.synthesize_pcm("Hello", stop_before) is None
    assert model.calls == []

    stop_during = threading.Event()
    model.on_generate = stop_during.set
    assert backend.synthesize_pcm("Hello", stop_during) is None
    assert len(model.calls) == 1


def test_chatterbox_factory_missing_package_logs_warning_and_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        patch("ima.audio.tts.importlib.util.find_spec", return_value=None),
        patch("ima.audio.tts._find_chatterbox_worker_python", return_value=None),
    ):
        with caplog.at_level(logging.WARNING, logger=tts_mod.__name__):
            result = _chatterbox_factory()
    assert result is None
    assert "chatterbox-tts" in caplog.text
    assert "numpy<2" in caplog.text
    assert "torch==2.6.0" in caplog.text


def test_chatterbox_factory_detects_worker_python_without_inprocess_package(tmp_path: Path) -> None:
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    with (
        patch("ima.audio.tts.importlib.util.find_spec", return_value=None),
        patch("ima.audio.tts._find_chatterbox_worker_python", return_value=fake_py),
    ):
        backend = _chatterbox_factory(variant="turbo", device="auto")
    assert isinstance(backend, ChatterboxBackend)
    assert backend._use_worker() is True
    assert backend._worker_python_arg == fake_py


def test_local_tts_chatterbox_chain_privacy_and_fallback() -> None:
    calls: list[str] = []

    class _StubBackend:
        def __init__(self, name: str) -> None:
            self.name = name

        def speak(self, text: str, stop_event: threading.Event) -> None:
            calls.append(self.name)

        def stop(self) -> None:
            pass

    def _trace(label: str, ret=None):
        def _fn(**kwargs):
            calls.append(label)
            return ret

        return _fn

    with (
        patch("ima.audio.tts._chatterbox_factory", _trace("chatterbox", None)),
        patch("ima.audio.tts._pocket_factory", _trace("pocket", None)),
        patch("ima.audio.tts._kokoro_factory", _trace("kokoro", None)),
        patch("ima.audio.tts._edge_factory", _trace("edge", None)),
        patch("ima.audio.tts._gemini_tts_factory", _trace("gemini", None)),
        patch("ima.audio.tts._piper_factory", _trace("piper", None)),
        patch("ima.audio.tts._sapi_factory", lambda: (calls.append("sapi") or _StubBackend("sapi"))),
    ):
        # provider="chatterbox" with allow_cloud_tts=False keeps chatterbox, drops edge/gemini, falls back cleanly.
        tts_local = LocalTTS(provider="chatterbox", allow_cloud_tts=False)
        resolved = tts_local._next_backend(0)
        assert resolved is not None and resolved[1].name == "sapi"
        assert calls == ["chatterbox", "pocket", "kokoro", "piper", "sapi"]

        # provider="chatterbox" with allow_cloud_tts=True includes edge after local neural backends.
        calls.clear()
        tts_cloud = LocalTTS(provider="chatterbox", allow_cloud_tts=True)
        resolved = tts_cloud._next_backend(0)
        assert resolved is not None and resolved[1].name == "sapi"
        assert calls == ["chatterbox", "pocket", "kokoro", "edge", "piper", "sapi"]

        # provider="auto" must NOT insert chatterbox.
        calls.clear()
        tts_auto = LocalTTS(provider="auto", allow_cloud_tts=True)
        resolved = tts_auto._next_backend(0)
        assert resolved is not None and resolved[1].name == "sapi"
        assert "chatterbox" not in calls
        assert calls == ["pocket", "kokoro", "edge", "piper", "sapi"]


def test_configure_voice_backward_compat_and_chatterbox_kwargs() -> None:
    tts = LocalTTS(provider="auto", pocket_voice="alba", voice="af_heart")
    # Existing 3-arg call keeps working unchanged.
    tts.configure_voice(provider="pocket", pocket_voice="javert", voice="af_bella")
    assert tts._provider == "pocket"
    assert tts._pocket_voice == "javert"
    assert tts._voice == "af_bella"
    assert tts._chatterbox_variant == "standard"

    tts.configure_voice(
        provider="chatterbox",
        chatterbox_variant="turbo",
        chatterbox_voice_prompt="C:/tmp/ref.wav",
        chatterbox_device="cuda",
        chatterbox_exaggeration=0.7,
        chatterbox_cfg_weight=0.4,
    )
    assert tts._provider == "chatterbox"
    assert tts._pocket_voice == "javert"  # preserved when omitted
    assert tts._voice == "af_bella"  # preserved when omitted
    assert tts._chatterbox_variant == "turbo"
    assert tts._chatterbox_voice_prompt == "C:/tmp/ref.wav"
    assert tts._chatterbox_device == "cuda"
    assert tts._chatterbox_exaggeration == 0.7
    assert tts._chatterbox_cfg_weight == 0.4


def test_settings_defaults_env_and_egress_treat_chatterbox_as_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults = ImaSettings()
    assert defaults.tts_provider == "auto"
    assert defaults.chatterbox_variant == "turbo"
    assert defaults.chatterbox_voice_prompt == ""
    assert defaults.chatterbox_device == "auto"
    assert defaults.chatterbox_exaggeration == 0.5
    assert defaults.chatterbox_cfg_weight == 0.5
    assert defaults.allow_cloud_tts is True

    cb_defaults = ImaSettings(tts_provider="chatterbox")
    assert cb_defaults.allow_cloud_tts is False

    monkeypatch.setenv("IMA_CHATTERBOX_VARIANT", "standard")
    monkeypatch.setenv("IMA_CHATTERBOX_VOICE_PROMPT", "D:/voices/me.wav")
    monkeypatch.setenv("IMA_CHATTERBOX_DEVICE", "cpu")
    monkeypatch.setenv("IMA_CHATTERBOX_EXAGGERATION", "0.65")
    monkeypatch.setenv("IMA_CHATTERBOX_CFG_WEIGHT", "0.35")
    env_settings = ImaSettings(tts_provider="chatterbox")
    assert env_settings.chatterbox_variant == "standard"
    assert env_settings.chatterbox_voice_prompt == "D:/voices/me.wav"
    assert env_settings.chatterbox_device == "cpu"
    assert env_settings.chatterbox_exaggeration == pytest.approx(0.65)
    assert env_settings.chatterbox_cfg_weight == pytest.approx(0.35)
    assert env_settings.allow_cloud_tts is False

    private_settings = ImaSettings(tts_provider="chatterbox", local_only_privacy=True)
    assert private_settings.allow_cloud_tts is False
    assert EgressPolicy.from_settings(private_settings).can_use_cloud_tts() is False

    minimal_ns = types.SimpleNamespace(tts_provider="chatterbox", local_only=False)
    assert EgressPolicy.from_settings(minimal_ns).can_use_cloud_tts() is False


def test_settings_dialog_chatterbox_controls_visibility_and_save(qtbot, tmp_path: Path) -> None:
    settings = ImaSettings()
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        cb_idx = dlg.tts_provider_combo.findData("chatterbox")
        assert cb_idx >= 0
        # Hidden by default under streaming local "auto" default; selecting Chatterbox reveals controls.
        assert dlg._chatterbox_group.isHidden()
        dlg.tts_provider_combo.setCurrentIndex(cb_idx)
        assert not dlg._chatterbox_group.isHidden()
        assert dlg.chatterbox_variant_combo.currentData() == "turbo"

        std_idx = dlg.chatterbox_variant_combo.findData("standard")
        assert std_idx >= 0
        dlg.chatterbox_variant_combo.setCurrentIndex(std_idx)

        ref_path = str(tmp_path / "sample.wav")
        dlg.chatterbox_prompt_input.setText(ref_path)

        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        assert settings.tts_provider == "chatterbox"
        assert settings.chatterbox_variant == "standard"
        assert settings.chatterbox_voice_prompt == ref_path

        # Switching away hides Chatterbox controls.
        auto_idx = dlg.tts_provider_combo.findData("auto")
        dlg.tts_provider_combo.setCurrentIndex(auto_idx)
        assert dlg._chatterbox_group.isHidden()

        # Switching back restores visibility.
        dlg.tts_provider_combo.setCurrentIndex(cb_idx)
        assert not dlg._chatterbox_group.isHidden()
    finally:
        tray.cleanup()


def _write_fake_worker(tmp_path: Path, *, crash_on_synth: bool = False, delay_s: float = 0.0) -> Path:
    script = tmp_path / "fake_chatterbox_worker.py"
    script.write_text(
        f"""
import base64
import json
import sys
import time
import numpy as np

proto_out = sys.stdout
sys.stdout = sys.stderr

def send(obj):
    proto_out.write(json.dumps(obj) + "\\n")
    proto_out.flush()

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    cmd = req.get("cmd")
    rid = req.get("id")
    # Emit noisy stderr output on every command to verify pipe draining & isolation.
    sys.stderr.write("noisy library warning: " + ("x" * 2048) + "\\n")
    sys.stderr.flush()
    if cmd == "init":
        send({{"id": rid, "ok": True, "sr": 24000, "device": "cpu", "variant": req.get("variant")}})
    elif cmd == "synth":
        if {crash_on_synth!r}:
            sys.exit(2)
        if {delay_s!r} > 0:
            time.sleep({delay_s!r})
        t = np.linspace(0.0, 0.25, 6000, endpoint=False, dtype=np.float32)
        wave = (0.25 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        send({{"id": rid, "ok": True, "sr": 24000, "n": int(wave.size), "pcm_b64": base64.b64encode(wave.tobytes()).decode("ascii")}})
    elif cmd == "shutdown":
        send({{"id": rid, "ok": True}})
        sys.exit(0)
    else:
        send({{"id": rid, "ok": False, "error": f"unknown {{cmd}}"}})
""",
        encoding="utf-8",
    )
    return script


def test_chatterbox_worker_protocol_stderr_noise_and_close(tmp_path: Path) -> None:
    import sys

    fake_script = _write_fake_worker(tmp_path)
    backend = ChatterboxBackend(variant="turbo", device="auto", worker_python=sys.executable)
    try:
        with patch("ima.audio.tts._chatterbox_worker_script", return_value=fake_script):
            backend.warmup()
            assert backend._proc is not None and backend._proc.poll() is None

            res1 = backend.synthesize_pcm("First utterance over worker pipe.")
            assert res1 is not None
            pcm1, sr1 = res1
            assert sr1 == 24000
            assert pcm1.dtype == np.float32
            assert pcm1.ndim == 1
            assert pcm1.size > 0
            pid = backend._proc.pid

            # Second utterance reuses the same warm worker PID.
            res2 = backend.synthesize_pcm("Second utterance reuses worker.")
            assert res2 is not None
            assert backend._proc is not None and backend._proc.pid == pid
    finally:
        backend.close()

    assert backend._proc is None


def test_chatterbox_worker_stop_event_keeps_worker_warm(tmp_path: Path) -> None:
    import sys

    fake_script = _write_fake_worker(tmp_path, delay_s=0.15)
    backend = ChatterboxBackend(variant="turbo", device="cpu", worker_python=sys.executable)
    try:
        with patch("ima.audio.tts._chatterbox_worker_script", return_value=fake_script):
            backend.warmup()
            assert backend._proc is not None
            pid = backend._proc.pid

            # stop_event already set before synth: skipped without killing worker.
            stop_before = threading.Event()
            stop_before.set()
            assert backend.synthesize_pcm("Skip me", stop_before) is None
            assert backend._proc is not None and backend._proc.poll() is None and backend._proc.pid == pid

            # stop_event set during synth: discards PCM without killing worker.
            stop_during = threading.Event()
            timer = threading.Timer(0.03, stop_during.set)
            timer.start()
            try:
                assert backend.synthesize_pcm("Interrupt me", stop_during) is None
            finally:
                timer.cancel()
            assert backend._proc is not None and backend._proc.poll() is None and backend._proc.pid == pid

            # Worker still serves the next utterance cleanly.
            res = backend.synthesize_pcm("Still alive!")
            assert res is not None and res[0].size > 0
    finally:
        backend.close()


def test_chatterbox_worker_crash_returns_none_and_local_tts_falls_back(tmp_path: Path) -> None:
    import asyncio
    import sys

    fake_script = _write_fake_worker(tmp_path, crash_on_synth=True)
    spoken: list[str] = []

    class _FallbackBackend:
        name = "fallback"

        def speak(self, text: str, stop_event: threading.Event) -> None:
            spoken.append(text)

        def stop(self) -> None:
            pass

    backend = ChatterboxBackend(variant="turbo", device="cpu", worker_python=sys.executable)
    with patch("ima.audio.tts._chatterbox_worker_script", return_value=fake_script):
        assert backend.synthesize_pcm("This crashes worker.") is None
        assert backend._proc is None
        assert backend._worker_failed is True

        tts = LocalTTS(backends=[backend, _FallbackBackend()])
        asyncio.run(tts.speak("Should fall back cleanly."))
        assert spoken == ["Should fall back cleanly."]
        assert tts.backend_name == "fallback"
