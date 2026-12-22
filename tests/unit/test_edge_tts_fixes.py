"""Unit tests for Edge Neural TTS privacy, configuration, and UI fixes."""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace

from PySide6.QtCore import Qt

from ima.audio.tts import LocalTTS
from ima.config import ImaSettings
from ima.main import ImaController
from ima.security.egress import EgressPolicy
from ima.ui.tray_settings import TrayController, _NoWheelComboBox


def test_build_default_chain_warns_when_edge_skipped_by_privacy(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="ima.audio.tts"):
        tts = LocalTTS(
            provider="edge",
            allow_cloud_tts=False,
        )
    assert tts._chain is not None
    assert any(
        "edge" in rec.message.lower() and "cloud tts" in rec.message.lower()
        for rec in caplog.records
    )


def test_build_default_chain_warns_when_gemini_skipped_by_privacy(caplog) -> None:
    policy = EgressPolicy(local_only=True, allow_cloud_tts=False)
    with caplog.at_level(logging.WARNING, logger="ima.audio.tts"):
        LocalTTS(
            provider="gemini",
            allow_cloud_tts=True,
            egress_policy=policy,
        )
    assert any(
        "gemini" in rec.message.lower() and "cloud tts" in rec.message.lower()
        for rec in caplog.records
    )


def test_configure_voice_updates_edge_voice_and_stays_backward_compatible() -> None:
    tts = LocalTTS(provider="edge", allow_cloud_tts=True)
    # Old 3-arg keyword call still works unchanged.
    tts.configure_voice(provider="pocket", pocket_voice="javert", voice="af_bella")
    assert tts._provider == "pocket"
    assert tts._pocket_voice == "javert"
    assert tts._voice == "af_bella"

    # New edge_voice param updates _edge_voice when non-empty.
    tts.configure_voice(edge_voice="en-US-EmmaMultilingualNeural")
    assert tts._edge_voice == "en-US-EmmaMultilingualNeural"

    # Empty/whitespace edge_voice leaves existing value intact.
    tts.configure_voice(edge_voice="   ")
    assert tts._edge_voice == "en-US-EmmaMultilingualNeural"


def test_settings_dialog_switching_local_to_edge_shows_picker_and_enables_cloud_tts(qtbot) -> None:
    settings = ImaSettings(
        tts_provider="local",
        allow_cloud_tts=False,
        local_only_privacy=False,
        edge_tts_voice="en-US-AvaMultilingualNeural",
    )
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        if hasattr(dlg, "_switch_tab"):
            dlg._switch_tab(1)
        assert isinstance(dlg.edge_voice_combo, _NoWheelComboBox)
        assert not dlg.edge_voice_combo.isVisible()
        assert dlg.pocket_voice_combo.isVisible()

        edge_idx = dlg.tts_provider_combo.findData("edge")
        assert edge_idx >= 0
        dlg.tts_provider_combo.setCurrentIndex(edge_idx)
        qtbot.wait(10)

        assert dlg.edge_voice_combo.isVisible()
        assert not dlg.pocket_voice_combo.isVisible()

        emma_idx = dlg.edge_voice_combo.findData("en-US-EmmaMultilingualNeural")
        assert emma_idx >= 0
        dlg.edge_voice_combo.setCurrentIndex(emma_idx)

        with qtbot.waitSignal(tray.voice_preview_requested, timeout=1000) as preview_sig:
            qtbot.mouseClick(dlg.preview_voice_btn, Qt.MouseButton.LeftButton)
        assert preview_sig.args == ["edge", "en-US-EmmaMultilingualNeural"]

        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        assert settings.tts_provider == "edge"
        assert settings.edge_tts_voice == "en-US-EmmaMultilingualNeural"
        assert settings.allow_cloud_tts is True
    finally:
        tray.cleanup()


def test_settings_dialog_custom_edge_voice_is_loaded(qtbot) -> None:
    settings = ImaSettings(
        tts_provider="edge",
        edge_tts_voice="id-ID-GadisNeural",
        local_only_privacy=False,
        allow_cloud_tts=True,
    )
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        if hasattr(dlg, "_switch_tab"):
            dlg._switch_tab(1)
        assert dlg.edge_voice_combo.isVisible()
        assert dlg.edge_voice_combo.currentData() == "id-ID-GadisNeural"
    finally:
        tray.cleanup()


def test_settings_dialog_local_only_keeps_allow_cloud_tts_false_when_selecting_edge(qtbot) -> None:
    settings = ImaSettings(
        tts_provider="local",
        allow_cloud_tts=False,
        local_only_privacy=True,
    )
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        edge_idx = dlg.tts_provider_combo.findData("edge")
        assert edge_idx >= 0
        dlg.tts_provider_combo.setCurrentIndex(edge_idx)

        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        assert settings.tts_provider == "edge"
        assert settings.local_only_privacy is True
        assert settings.allow_cloud_tts is False
    finally:
        tray.cleanup()


def test_preview_voice_is_single_definition_and_enables_cloud_preview_when_not_local_only() -> None:
    src = "\n".join(
        inspect.getsource(cls)
        for cls in ImaController.__mro__
        if cls is not object and cls.__module__.startswith("ima.")
    )
    assert src.count("def preview_voice(") == 1

    calls: list[tuple[str, object]] = []

    fake_tts = SimpleNamespace(
        set_allow_cloud_tts=lambda allow: calls.append(("allow", allow)),
        set_egress_policy=lambda pol: calls.append(("policy", pol.can_use_cloud_tts())),
        configure_voice=lambda **kw: calls.append(("configure", kw)),
        speak=lambda text: text,
    )
    scheduled: list[object] = []
    settings = ImaSettings(
        tts_provider="local",
        allow_cloud_tts=False,
        local_only_privacy=False,
        edge_tts_voice="en-US-AvaMultilingualNeural",
    )
    app = SimpleNamespace(
        settings=settings,
        tts=fake_tts,
        _egress_policy=EgressPolicy.from_settings(settings, local_only=False),
        _schedule_coro=lambda item: scheduled.append(item),
    )
    ImaController.preview_voice(app, "edge", "en-US-EmmaMultilingualNeural")

    assert ("allow", True) in calls
    assert ("policy", True) in calls
    assert ("configure", {"provider": "edge", "edge_voice": "en-US-EmmaMultilingualNeural"}) in calls
    assert len(scheduled) == 1

    # With local_only_privacy=True, preview must NOT enable cloud TTS.
    calls.clear()
    scheduled.clear()
    strict_settings = ImaSettings(
        tts_provider="local",
        allow_cloud_tts=False,
        local_only_privacy=True,
    )
    strict_app = SimpleNamespace(
        settings=strict_settings,
        tts=fake_tts,
        _egress_policy=EgressPolicy.from_settings(strict_settings, local_only=True),
        _schedule_coro=lambda item: scheduled.append(item),
    )
    ImaController.preview_voice(strict_app, "edge", "en-US-EmmaMultilingualNeural")
    assert ("allow", False) in calls
    assert ("policy", False) in calls
