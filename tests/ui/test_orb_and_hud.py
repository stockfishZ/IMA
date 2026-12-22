"""PySide6 UI tests for Mascot assets, OrbWindow, HudWindow, HistoryDrawer, and TrayController."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import QLabel

from ima.config import ImaSettings
from ima.models import (
    ActionProposal,
    ActionType,
    AssistantReply,
    GlassTheme,
    ImaState,
    MascotExpression,
    PermissionTier,
    PinRecord,
    VisualNote,
    WindowInfo,
)
from ima.ui.history_drawer import HistoryDrawer
from ima.ui.hud_window import HudWindow
from ima.ui.mascot_assets import load_mascot_defs, render_mascot_pixmap, screen_work_area
from ima.ui.orb_window import OrbWindow
from ima.ui.tray_settings import TrayController


def _sample_proposal() -> ActionProposal:
    return ActionProposal(
        id="prop-1",
        action_type=ActionType.PASTE_TO_ACTIVE_WINDOW,
        tier=PermissionTier.STATE_CHANGING,
        payload=".param R2=47k",
        label="Paste into LTspice",
        target_window=WindowInfo(
            hwnd=4242,
            process_name="XVIIx64.exe",
            title="RC_Filter.asc",
            rect=(40, 40, 840, 640),
        ),
        requires_approval=True,
    )


def test_mascot_defs_loads_all_12_expressions_and_renders_flat_purple(qtbot) -> None:
    defs = load_mascot_defs()
    assert len(defs.expressions) == 12
    for expr in MascotExpression:
        assert expr in defs.expressions

    # Surprised preserves twin pure-white eye cutouts via multi-subpath 'M' segments
    surprised_d = defs.expressions[MascotExpression.SURPRISED][0][0]
    assert surprised_d.count("M") >= 2

    pix = render_mascot_pixmap(MascotExpression.HAPPY, size=96)
    assert not pix.isNull()
    assert pix.width() == 96
    img = pix.toImage()
    # Flat Antigravity Cobalt (#2563EB) body fill present on head/crown area away from white eyes
    sample = img.pixelColor(44, 34)
    assert sample.alpha() > 200
    assert sample == QColor("#2563EB") or (
        abs(sample.red() - 0x25) <= 6
        and abs(sample.green() - 0x63) <= 6
        and abs(sample.blue() - 0xEB) <= 6
    )


def test_orb_window_state_transitions_and_gpu_pip(qtbot) -> None:
    settings = ImaSettings(gateway_url="")
    orb = OrbWindow(settings=settings)
    qtbot.addWidget(orb)

    assert orb.expression == MascotExpression.TIRED
    assert not orb.gpu_connected

    seen_states: list[ImaState] = []
    orb.state_changed.connect(seen_states.append)

    orb.set_gpu_connected(True)
    assert orb.state == ImaState.IDLE
    assert orb.expression == MascotExpression.NEUTRAL

    orb.set_state(ImaState.LISTENING)
    assert orb.expression == MascotExpression.EXCITED

    orb.set_state(ImaState.ANSWERING)
    assert orb.expression == MascotExpression.HAPPY

    orb.set_state(ImaState.SAFETY_GATE)
    assert orb.expression == MascotExpression.WORRIED

    orb.set_state(ImaState.BLOCKED)
    assert orb.expression == MascotExpression.SAD

    assert seen_states == [
        ImaState.IDLE,
        ImaState.LISTENING,
        ImaState.ANSWERING,
        ImaState.SAFETY_GATE,
        ImaState.BLOCKED,
    ]


def test_orb_window_click_and_spring_clamp(qtbot) -> None:
    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)
    orb.show()

    with qtbot.waitSignal(orb.clicked, timeout=1000):
        qtbot.mouseClick(orb, Qt.MouseButton.LeftButton)

    work_area = screen_work_area(orb.center_point())
    orb._pos_spring.set_value(work_area[2] + 300.0, work_area[3] + 300.0, snap_target=True)
    orb.move(int(work_area[2] + 300), int(work_area[3] + 300))
    orb.move_with_spring(work_area[2] + 500.0, work_area[3] + 500.0)
    qtbot.waitUntil(lambda: orb.y() + orb.height() <= work_area[3], timeout=1500)
    assert orb.x() + orb.width() <= work_area[2]
    assert orb.y() + orb.height() <= work_area[3]


def test_orb_window_drag_and_release_emits_drag_finished(qtbot) -> None:
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)
    orb.show()

    start_global = QPointF(orb.x() + 68.0, orb.y() + 68.0)
    local_pt = QPointF(68.0, 68.0)
    press_ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        local_pt,
        start_global,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    orb.mousePressEvent(press_ev)

    move_ev = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        local_pt,
        start_global + QPointF(-80.0, -40.0),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    orb.mouseMoveEvent(move_ev)

    with qtbot.waitSignal(orb.drag_finished, timeout=1000) as drag_sig:
        release_ev = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            local_pt,
            start_global + QPointF(-80.0, -40.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        orb.mouseReleaseEvent(release_ev)

    snap_pt = drag_sig.args[0]
    work_area = screen_work_area(snap_pt)
    assert snap_pt.y() + orb.height() <= work_area[3]


def test_hud_window_minimal_3_layer_qa_bubble_and_signals(qtbot) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    proposal = _sample_proposal()
    reply = AssistantReply(
        text="Bumping R2 to **47k** drops the cutoff from **159 Hz** → **33.9 Hz**.",
        spoken_text="Bumping R2 to 47k drops the cutoff from 159 hertz to 33.9 hertz.",
        snippet=".param R2=47k",
        proposal=proposal,
    )
    hud.show_reply(reply, anchor_center=QPoint(1600, 720))

    # Minimal speech bubble must contain ZERO telemetry clutter
    all_texts = " ".join(lbl.text() for lbl in hud.findChildren(QLabel))
    for forbidden in ("3-Layer", "Colab Pro", "Speaking summary"):
        assert forbidden not in all_texts

    assert hud.snippet_label.text() == ".param R2=47k"
    assert hud.action_btn.text() == "Paste into LTspice"

    with qtbot.waitSignal(hud.mute_toggled, timeout=1000) as mute_sig:
        qtbot.mouseClick(hud.mute_btn, Qt.MouseButton.LeftButton)
    assert mute_sig.args == [True]

    with qtbot.waitSignal(hud.pin_toggled, timeout=1000) as pin_sig:
        qtbot.mouseClick(hud.pin_btn, Qt.MouseButton.LeftButton)
    assert pin_sig.args == [True]

    cb = QGuiApplication.clipboard()
    prior_clip = cb.text() if cb is not None else None
    try:
        with qtbot.waitSignal(hud.copy_clicked, timeout=1000) as copy_sig:
            qtbot.mouseClick(hud.copy_btn, Qt.MouseButton.LeftButton)
        assert copy_sig.args == [".param R2=47k"]
        if cb is not None:
            assert cb.text() == ".param R2=47k"
    finally:
        if cb is not None and prior_clip is not None:
            cb.setText(prior_clip)

    with qtbot.waitSignal(hud.action_requested, timeout=1000) as act_sig:
        qtbot.mouseClick(hud.action_btn, Qt.MouseButton.LeftButton)
    assert act_sig.args == [proposal]

    with qtbot.waitSignal(hud.closed, timeout=1000):
        qtbot.mouseClick(hud.close_btn, Qt.MouseButton.LeftButton)
    assert not hud.isVisible()


def test_hud_window_listening_streaming_and_light_theme(qtbot) -> None:
    hud = HudWindow(theme=GlassTheme.LIGHT)
    qtbot.addWidget(hud)

    hud.show_listening("Hey IMA — what if I bump R2 to 47k?")
    assert hud.isVisible()
    assert "R2 to 47k" in hud.transcript_label.text()

    hud.show_reply(AssistantReply(text="Cutoff ", spoken_text="Cutoff"), anchor_center=QPoint(800, 500))
    hud.stream_token("is **33.9 Hz**.")
    assert "33.9 Hz" in hud.answer_label.text()

    hud.set_theme(GlassTheme.DARK)
    hud.hide_animated()
    assert not hud.isVisible()


def test_history_drawer_and_tray_controller(qtbot) -> None:
    drawer = HistoryDrawer(theme=GlassTheme.DARK)
    qtbot.addWidget(drawer)

    note = VisualNote(
        id="vn-1",
        message_id="m-1",
        session_id="s-1",
        app_name="LTspice",
        window_title="RC_Filter.asc",
        entities={"R2": "47k", "C1": "100nF"},
        summary="RC low-pass filter, R2=47k, C1=100nF, fc=33.9Hz.",
        screenshot_path="data/screenshots/rc.webp",
        created_at=1000,
    )
    pin = PinRecord(
        id="pin-1",
        session_id="s-1",
        visual_note_id="vn-1",
        label="LTspice · RC_Filter.asc",
        active=True,
        created_at=1000,
    )
    drawer.set_items(
        messages=[{"id": "m-1", "role": "assistant", "app_name": "LTspice", "content": "Cutoff 33.9 Hz"}],
        pins=[pin],
        notes={"vn-1": note},
    )

    search_queries: list[str] = []
    drawer.search_requested.connect(search_queries.append)
    with qtbot.waitSignal(
        drawer.search_requested,
        check_params_cb=lambda q: q == "47k",
        timeout=1000,
    ):
        qtbot.keyClicks(drawer.search_input, "47k")
    assert search_queries[-1] == "47k"

    tray = TrayController(settings=ImaSettings())
    qtbot.addWidget(tray.settings_dialog)
    try:
        with qtbot.waitSignal(tray.theme_changed, timeout=1000) as theme_sig:
            tray.toggle_theme()
        assert theme_sig.args == [GlassTheme.LIGHT]

        dlg = tray.open_settings_dialog()
        dlg.url_input.setText("https://ima-gpu.trycloudflare.com")
        dlg.token_input.setText("secret-token-256")
        tray.update_uptime(3720)
        assert "01:02" in dlg.ccu_label.text()

        with qtbot.waitSignal(tray.gateway_updated, timeout=1000) as gw_sig:
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert gw_sig.args == ["https://ima-gpu.trycloudflare.com", "secret-token-256"]
    finally:
        tray.cleanup()


def test_orb_does_not_accept_focus_and_hud_scrolls_long_replies(qtbot) -> None:
    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)
    assert bool(orb.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert orb.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)
    long_text = " ".join(f"word{i}" for i in range(400))
    hud.show_reply(AssistantReply(text=long_text, spoken_text=""), anchor_center=QPoint(800, 500))
    assert hud.height() <= 520
    work_area = screen_work_area(QPoint(800, 500))
    assert hud.y() + hud.height() <= work_area[3]


def test_settings_dialog_preserves_connected_status_on_theme_toggle(qtbot) -> None:
    tray = TrayController(settings=ImaSettings())
    qtbot.addWidget(tray.settings_dialog)
    try:
        tray.set_connected(True, "NVIDIA L4")
        assert "Connected" in tray.settings_dialog.status_label.text()
        tray.toggle_theme()
        assert "Connected" in tray.settings_dialog.status_label.text()
        ss = tray.settings_dialog.status_label.styleSheet().upper()
        assert any(c in ss for c in ("38BDF8", "0284C7", "2563EB"))
    finally:
        tray.cleanup()


def test_settings_dialog_voice_picker_and_tray_settings_label(qtbot) -> None:
    settings = ImaSettings()
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        if tray._menu is not None:
            action_texts = [a.text() for a in tray._menu.actions()]
            assert "Settings…" in action_texts
            assert "Connect Colab / Settings…" not in action_texts

        dlg = tray.open_settings_dialog()
        assert dlg.tts_provider_combo.count() >= 5
        assert not dlg.pocket_voice_combo.isEditable()
        assert dlg.pocket_voice_combo.findData("javert") >= 0
        assert dlg.preview_voice_btn.text() == "Preview"

        p_idx = dlg.tts_provider_combo.findData("pocket")
        assert p_idx >= 0
        dlg.tts_provider_combo.setCurrentIndex(p_idx)
        v_idx = dlg.pocket_voice_combo.findData("javert")
        assert v_idx >= 0
        dlg.pocket_voice_combo.setCurrentIndex(v_idx)

        with qtbot.waitSignal(tray.voice_preview_requested, timeout=1000) as preview_sig:
            qtbot.mouseClick(dlg.preview_voice_btn, Qt.MouseButton.LeftButton)
        assert preview_sig.args == ["pocket", "javert"]

        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert settings.tts_provider == "pocket"
        assert settings.pocket_tts_voice == "javert"
    finally:
        tray.cleanup()


def test_settings_dialog_opencode_zen_preset_fills_endpoint_and_free_vision_model(qtbot) -> None:
    settings = ImaSettings()
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        assert dlg.vlm_model_combo.findText("deepseek-v4.1-flash-free") >= 0
        assert dlg.vlm_model_combo.findText("nemotron-3.5-super-vl-free") >= 0
        assert dlg.vlm_model_combo.findText("mimo-v2.6-flash-free") >= 0

        qtbot.mouseClick(dlg.opencode_preset_btn, Qt.MouseButton.LeftButton)
        assert dlg.backend_mode_combo.currentData() == "opencode_cli"
        assert dlg.opencode_model_combo.currentText() == "opencode/deepseek-v4.1-flash-free"
        assert dlg._opencode_group.isVisible()
        assert not dlg._gateway_group.isVisible()
        assert not dlg._colab_group.isVisible()

        dlg.opencode_model_combo.setCurrentText("opencode/nemotron-3.5-super-vl-free")
        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert settings.backend_mode == "opencode_cli"
        assert settings.opencode_model == "opencode/nemotron-3.5-super-vl-free"
    finally:
        tray.cleanup()


def test_settings_dialog_clamps_to_screen_and_auto_fixes_stale_colab_url(qtbot) -> None:
    settings = ImaSettings(
        backend_mode="openai_compatible",
        gateway_url="https://old-tunnel.trycloudflare.com",
        vlm_model="Qwen/Qwen2.5-VL-7B-Instruct",
    )
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        dlg.set_diagnostic("Line " * 120)
        assert dlg.height() <= 620
        assert dlg.close_btn.isVisible()
        assert dlg.save_btn.isVisible()
        assert dlg.header_close_btn.isVisible()

        # Selecting an OpenCode free vision model replaces stale trycloudflare URL
        dlg.url_input.setText("https://old-tunnel.trycloudflare.com")
        dlg.vlm_model_combo.setCurrentText("deepseek-v4.1-flash-free")
        assert dlg.url_input.text() == "https://opencode.ai/zen/v1"
        assert dlg.backend_mode_combo.currentData() == "openai_compatible"
        assert not dlg._colab_group.isVisible()

        # Top-right header X button closes cleanly
        qtbot.mouseClick(dlg.header_close_btn, Qt.MouseButton.LeftButton)
        assert not dlg.isVisible()
    finally:
        tray.cleanup()


def test_settings_dialog_blocks_wheel_on_dropdowns_and_prevents_clipping(qtbot) -> None:
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from ima.ui.tray_settings import _NoWheelComboBox

    settings = ImaSettings(backend_mode="openai_compatible", gateway_url="https://opencode.ai/zen/v1")
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        qtbot.wait(20)

        # Clean single-ampersand/concise Voice label (no literal &&)
        assert dlg._voice_caption.text() == "Voice"
        assert "&&" not in dlg._voice_caption.text()

        # All 4 dropdowns ignore scroll wheel events so scrolling the panel never mutates options
        combos = (
            dlg.backend_mode_combo,
            dlg.vlm_model_combo,
            dlg.tts_provider_combo,
            dlg.pocket_voice_combo,
        )
        for combo in combos:
            assert isinstance(combo, _NoWheelComboBox)
            before = combo.currentIndex()
            ev = QWheelEvent(
                QPointF(10, 10),
                QPointF(10, 10),
                QPoint(0, 0),
                QPoint(0, -120),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            combo.wheelEvent(ev)
            assert not ev.isAccepted()
            assert combo.currentIndex() == before

        # Right-side controls must fit cleanly inside the scroll viewport width (no clipping)
        vp_w = dlg._scroll_area.viewport().width()
        for btn in (dlg.opencode_preset_btn, dlg.preview_voice_btn, dlg.light_btn, dlg.token_toggle_btn):
            if btn.isVisible():
                right_edge = btn.mapTo(dlg._scroll_body, QPoint(btn.width(), 0)).x()
                assert right_edge <= vp_w, f"{btn.text() or btn.toolTip()} clipped: {right_edge} > {vp_w}"
    finally:
        tray.cleanup()


def test_settings_dialog_openai_provider_presets_simplify_api_key_flow(qtbot) -> None:
    from ima.ui.tray_settings import _NoWheelComboBox

    settings = ImaSettings()
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        assert isinstance(dlg.provider_preset_combo, _NoWheelComboBox)

        # Switch to API Key (openai_compatible) mode
        oc_idx = dlg.backend_mode_combo.findData("openai_compatible")
        assert oc_idx >= 0
        dlg.backend_mode_combo.setCurrentIndex(oc_idx)
        assert dlg.provider_preset_combo.isVisible()
        assert not dlg._colab_group.isVisible()

        # DeepSeek preset hides raw URL & redundant Zen button, shows text-only hint, auto-fills URL + model
        ds_idx = dlg.provider_preset_combo.findData("deepseek")
        assert ds_idx >= 0
        dlg.provider_preset_combo.setCurrentIndex(ds_idx)
        assert not dlg.url_input.isVisible()
        assert not dlg._url_caption.isVisible()
        assert not dlg.opencode_preset_btn.isVisible()
        assert dlg._token_caption.text() == "DeepSeek API Key"
        assert dlg.token_input.placeholderText() == "sk-..."
        assert dlg.provider_hint_label.isVisible()
        assert "text-only" in dlg.provider_hint_label.text().lower()
        assert dlg.url_input.text() == "https://api.deepseek.com/v1"
        assert dlg.vlm_model_combo.currentText() == "deepseek-flash"
        assert dlg.height() <= 620
        assert "glass" not in dlg.provider_hint_label.text().lower()

        # Save persists DeepSeek URL, model, and emits API key even while url_input is hidden
        dlg.token_input.setText("sk-test-deepseek")
        with qtbot.waitSignal(tray.gateway_updated, timeout=1000) as gw_sig:
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert settings.backend_mode == "openai_compatible"
        assert settings.gateway_url == "https://api.deepseek.com/v1"
        assert settings.vlm_model == "deepseek-flash"
        assert gw_sig.args == ["https://api.deepseek.com/v1", "sk-test-deepseek"]

        # Re-open and verify DeepSeek preset auto-detected from saved URL
        dlg = tray.open_settings_dialog()
        assert dlg.provider_preset_combo.currentData() == "deepseek"
        assert not dlg.url_input.isVisible()

        # Custom URL / Ollama / Local brings back the API URL field & hides hint
        custom_idx = dlg.provider_preset_combo.findData("custom")
        assert custom_idx >= 0
        dlg.provider_preset_combo.setCurrentIndex(custom_idx)
        assert dlg.url_input.isVisible()
        assert dlg._url_caption.isVisible()
        assert dlg.opencode_preset_btn.isVisible()
        assert not dlg.provider_hint_label.isVisible()
        assert dlg._token_caption.text() == "API Key"
        assert dlg.height() <= 620

        # Colab mode hides provider presets and uses "Colab Bearer Token"
        colab_idx = dlg.backend_mode_combo.findData("colab")
        assert colab_idx >= 0
        dlg.backend_mode_combo.setCurrentIndex(colab_idx)
        assert not dlg.provider_preset_combo.isVisible()
        assert dlg._token_caption.text() == "Colab Bearer Token"
        assert dlg.url_input.isVisible()
        assert dlg.height() <= 620
    finally:
        tray.cleanup()


def test_hud_renders_fenced_code_inline_code_and_followup_prompt(qtbot) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)
    assert hud.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    reply = AssistantReply(
        text="Set `R2` to **47k**:\n\n```spice\n.param R2=47k\n.ac dec 20 1 100k\n```",
        spoken_text="Set R2 to 47k.",
        snippet=".param R2=47k",
    )
    hud.show_reply(reply, anchor_center=QPoint(1200, 600))

    rendered = hud.answer_label.text()
    assert "```" not in rendered
    assert "`" not in rendered
    assert ".param R2=47k" in rendered
    assert 360 <= hud.width() <= 520

    submitted: list[str] = []
    hud.prompt_submitted.connect(submitted.append)
    hud.followup_input.setText("What about C1=220nF?")
    with qtbot.waitSignal(hud.prompt_submitted, timeout=1000) as sig:
        qtbot.mouseClick(hud.followup_send_btn, Qt.MouseButton.LeftButton)
    assert sig.args == ["What about C1=220nF?"]
    assert submitted == ["What about C1=220nF?"]
    assert hud.followup_input.text() == ""


def test_history_drawer_filter_pills_and_escape_close(qtbot) -> None:
    drawer = HistoryDrawer(theme=GlassTheme.DARK)
    qtbot.addWidget(drawer)

    pin = PinRecord(
        id="pin-1",
        session_id="s-1",
        visual_note_id="vn-1",
        label="LTspice · RC_Filter.asc",
        active=True,
        created_at=1000,
    )
    drawer.set_items(
        messages=[{"id": "m-1", "role": "assistant", "app_name": "LTspice", "content": "Cutoff 33.9 Hz"}],
        pins=[pin],
        notes={},
    )
    drawer.show()

    # All mode shows both pin card and message card
    assert drawer._list_layout.count() == 3  # 2 cards + 1 trailing stretch

    qtbot.mouseClick(drawer.filter_pinned_btn, Qt.MouseButton.LeftButton)
    assert drawer._filter_mode == "pinned"
    assert drawer._list_layout.count() == 2  # 1 pin card + 1 trailing stretch

    qtbot.mouseClick(drawer.filter_all_btn, Qt.MouseButton.LeftButton)
    assert drawer._filter_mode == "all"
    assert drawer._list_layout.count() == 3

    with qtbot.waitSignal(drawer.closed, timeout=1000):
        qtbot.keyClick(drawer, Qt.Key.Key_Escape)
    assert not drawer.isVisible()


def test_orb_hover_lift_and_state_aware_halos(qtbot) -> None:
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent
    from ima.ui.mascot_assets import CORAL_PUNCH, ELECTRIC_CYAN, SUNSHINE_GOLD

    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)

    orb.enterEvent(QEnterEvent(QPointF(68.0, 68.0), QPointF(68.0, 68.0), QPointF(68.0, 68.0)))
    assert orb._hovered is True
    assert orb._scale_spring.target > 1.0

    orb.leaveEvent(QEvent(QEvent.Type.Leave))
    assert orb._hovered is False
    assert orb._scale_spring.target == 1.0

    orb.set_state(ImaState.LISTENING)
    assert orb._ring_color().rgb() & 0xFFFFFF == QColor(CORAL_PUNCH).rgb() & 0xFFFFFF

    orb.set_state(ImaState.THINKING)
    assert orb._ring_color().rgb() & 0xFFFFFF == QColor(ELECTRIC_CYAN).rgb() & 0xFFFFFF

    orb.set_state(ImaState.SAFETY_GATE)
    assert orb._ring_color().rgb() & 0xFFFFFF == QColor(SUNSHINE_GOLD).rgb() & 0xFFFFFF


def test_refined_porcelain_and_obsidian_palettes(qtbot) -> None:
    from ima.ui.mascot_assets import get_palette

    light = get_palette(GlassTheme.LIGHT)
    dark = get_palette(GlassTheme.DARK)

    assert light.card_bg == QColor("#FFFFFF")
    assert dark.card_bg == QColor("#18191C")
    assert light.cyan_ink == "#0284C7"
    assert dark.cyan_ink == "#38BDF8"


def test_orb_fluid_animations_and_discoverability_tooltip(qtbot) -> None:
    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)
    orb.set_reduced_motion(False)

    assert "Click to chat" in orb.toolTip()
    assert "Double-click to talk" in orb.toolTip()
    assert "Right-click" in orb.toolTip()

    y0 = orb.y()
    phase0 = orb._breath_phase
    angle0 = orb._orbit_angle
    orb._last_anim_tick -= 0.016
    orb._on_breath_tick()
    assert orb._breath_phase != phase0
    assert orb._orbit_angle != angle0
    assert orb.y() == y0  # Zero vertical bobbing

    # Emotion transition cross-fades cleanly
    orb.set_expression(MascotExpression.HAPPY)
    assert orb._expr_blend == 0.0
    assert orb._prev_pixmap is not None
    orb._last_anim_tick -= 0.05
    orb._on_breath_tick()
    assert 0.0 < orb._expr_blend <= 1.0

    # Periodic natural blink renders cleanly
    orb._trigger_blink()
    assert orb._is_blinking is True
    assert not orb.grab().isNull()
    orb._on_blink_end()
    assert orb._is_blinking is False

    for st in (
        ImaState.IDLE,
        ImaState.THINKING,
        ImaState.ANSWERING,
        ImaState.LISTENING,
        ImaState.SAFETY_GATE,
    ):
        orb.set_state(st)
        pix = orb.grab()
        assert not pix.isNull()


def test_orb_double_click_and_hud_open_chat_mic_button(qtbot) -> None:
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)

    single_clicks: list[int] = []
    orb.clicked.connect(lambda: single_clicks.append(1))

    local_pt = QPointF(68.0, 68.0)
    with qtbot.waitSignal(orb.double_clicked, timeout=1000):
        orb.mouseDoubleClickEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonDblClick,
                local_pt,
                local_pt,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
    orb.mouseReleaseEvent(
        QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            local_pt,
            local_pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert single_clicks == []

    hud = HudWindow(theme=GlassTheme.LIGHT)
    qtbot.addWidget(hud)
    hud.open_chat(anchor_center=QPoint(1000, 600))
    assert hud.is_chat_mode()
    assert hud.mic_btn.isVisible()

    with qtbot.waitSignal(hud.voice_requested, timeout=1000):
        qtbot.mouseClick(hud.mic_btn, Qt.MouseButton.LeftButton)

    hud.show_listening("Listening…", anchor_center=QPoint(1000, 600))
    assert not hud.is_chat_mode()
    with qtbot.waitSignal(hud.chat_requested, timeout=1000):
        qtbot.mouseClick(hud.switch_to_chat_btn, Qt.MouseButton.LeftButton)


def test_hud_voice_button_clear_muted_state_and_reveal(qtbot) -> None:
    hud = HudWindow(theme=GlassTheme.LIGHT)
    qtbot.addWidget(hud)
    hud.set_reduced_motion(False)

    assert "Voice On" in hud.mute_btn.toolTip()
    hud.mute_btn.set_muted(True)
    assert "Voice Muted" in hud.mute_btn.toolTip()
    assert not hud.mute_btn.grab().isNull()

    hud.mute_btn.set_muted(False)
    assert "Voice On" in hud.mute_btn.toolTip()
    assert not hud.mute_btn.grab().isNull()

    hud.show_reply(AssistantReply(text="Refined HUD preview.", spoken_text=""), anchor_center=QPoint(1000, 600))
    assert hud.isVisible()
    hud.hide_animated()
    assert not hud.isVisible()


def test_hud_distinguishes_listening_and_thinking_capsule_states(qtbot) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    # Sound toggle lives in the top-left Q&A header; no mini mascot or "IMA" brand label
    assert hud.mute_btn.parent() is hud._qa_page
    assert not hasattr(hud, "_qa_mascot")
    assert not hasattr(hud, "_brand_label")
    assert not hasattr(hud, "_listen_mascot")

    hud.show_listening("Listening…", anchor_center=QPoint(1000, 600))
    assert hud.capsule_mode == "listening"
    assert hud.status_badge.text() == "Listening"
    assert hud.switch_to_chat_btn.isVisible()
    assert hud.transcript_label.text() == "Speak now…"

    hud.show_thinking("Thinking…", anchor_center=QPoint(1000, 600))
    assert hud.capsule_mode == "thinking"
    assert hud.status_badge.text() == "Thinking"
    assert not hud.switch_to_chat_btn.isVisible()
    assert hud.transcript_label.text() == ""

    hud.show_thinking("Transcribing…", anchor_center=QPoint(1000, 600))
    assert hud.capsule_mode == "thinking"
    assert hud.status_badge.text() == "Thinking"
    assert hud.transcript_label.text() == "Transcribing…"

    hud.show_thinking("Thinking…", detail="Where is my R1 resistor?", anchor_center=QPoint(1000, 600))
    assert hud.capsule_mode == "thinking"
    assert hud.status_badge.text() == "Thinking"
    assert "Where is my R1 resistor?" in hud.transcript_label.text()

    hud.hide_animated()
    assert not hud.isVisible()


def test_hud_renders_latex_math_rich_markdown_safety_and_streaming(qtbot, monkeypatch) -> None:
    from PySide6.QtGui import QDesktopServices

    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    # Exact screenshot regression case
    screenshot_text = r"Right there on the right rail — the load resistor is locked in at $48\,\Omega$."
    hud.show_reply(AssistantReply(text=screenshot_text, spoken_text=""), anchor_center=QPoint(1000, 600))
    rendered = hud.answer_label.text()
    assert "48 Ω" in rendered
    assert "$" not in rendered
    assert "\\" not in rendered
    assert r"\Omega" not in rendered

    # Currency false-positive guards + escaped dollar
    currency_text = r"Budget is $5 and $10 (costs $19.99 or $29.99, escaped \$48)."
    hud.show_reply(AssistantReply(text=currency_text, spoken_text=""), anchor_center=QPoint(1000, 600))
    currency_html = hud.answer_label.text()
    assert "$5 and $10" in currency_html
    assert "$19.99 or $29.99" in currency_html
    assert "$48" in currency_html
    assert r"\$" not in currency_html

    # Rich LaTeX math forms (inline + display)
    latex_text = (
        r"Cutoff $f_c = \frac{1}{2\pi R_1 C_1}$, root $\sqrt{2}$, "
        r"divider $R_1 = 10\,\text{k}\Omega$, temp $25^\circ\text{C}$, "
        r"inline \(x^2 + y^2\), display \[I = V/R\], "
        "$$V_{out} = V_{in} \\cdot \\frac{R_2}{R_1 + R_2}$$"
    )
    hud.show_reply(AssistantReply(text=latex_text, spoken_text=""), anchor_center=QPoint(1000, 600))
    latex_html = hud.answer_label.text()
    for unwanted in ("$$", r"\frac", r"\sqrt", r"\text", r"\Omega", r"\(", r"\["):
        assert unwanted not in latex_html
    assert "√2" in latex_html
    assert "25°C" in latex_html
    assert "10 kΩ" in latex_html
    assert "<sub>out</sub>" in latex_html
    assert "<sup>2</sup>" in latex_html
    assert hud.width() >= 504  # widens for $$ display math

    # Rich Markdown, security (links/images/HTML), tilde fence indentation, and C ptr->next
    rich_md = (
        "# Heading\n\n"
        "**bold** *italic* ***both*** ~~strike~~ `inline code` ptr->next\n\n"
        "- item one\n"
        "  - nested item\n"
        "- [x] done task\n"
        "- [ ] open task\n\n"
        "1. first\n2. second\n\n"
        "> Quoted note\n\n"
        "| Part | Val |\n| :--- | ---: |\n| R1 | 48 Ω |\n\n"
        "---\n\n"
        "~~~python\ndef f():\n    return 1\n~~~\n\n"
        "[ok](https://example.com) [bad](javascript:alert(1)) "
        "[local](file:///C:/foo) ![pic](https://example.com/x.png) "
        "<script>alert(1)</script>"
    )
    hud.show_reply(AssistantReply(text=rich_md, spoken_text=""), anchor_center=QPoint(1000, 600))
    rich_html = hud.answer_label.text()
    assert "<h1" in rich_html and "Heading" in rich_html
    assert "<b " in rich_html and "bold" in rich_html
    assert "<i>" in rich_html and "italic" in rich_html
    assert "<s>" in rich_html and "strike" in rich_html
    assert "<code " in rich_html and "inline code" in rich_html
    assert "ptr-&gt;next" in rich_html
    assert "<ul " in rich_html and "nested item" in rich_html
    assert "☑" in rich_html and "☐" in rich_html
    assert "<ol " in rich_html and "first" in rich_html
    assert "Quoted note" in rich_html
    assert "<th " in rich_html and "48 Ω" in rich_html
    assert "<hr " in rich_html
    assert "python" in rich_html and "&nbsp;&nbsp;&nbsp;&nbsp;return 1" in rich_html
    assert 'href="https://example.com"' in rich_html
    assert "javascript:" not in rich_html
    assert "file:///" not in rich_html
    assert "<img" not in rich_html and "[pic]" in rich_html
    assert "<script>" not in rich_html and "&lt;script&gt;" in rich_html

    # Link click handler only allows http/https
    opened_urls: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened_urls.append(url.toString()) or True)
    hud._on_link_activated("https://example.com/docs")
    hud._on_link_activated("javascript:alert(1)")
    hud._on_link_activated("file:///C:/Windows/System32/calc.exe")
    assert opened_urls == ["https://example.com/docs"]

    # Streaming partial tokens never flash unclosed markup
    for partial in (r"Load is $48\,\Om", "Check **bold", "Run `code", "~~~py\nprint(1)", "$$V_{out} ="):
        hud._stream_buffer = ""
        hud.stream_token(partial)
        p_html = hud.answer_label.text()
        assert "IMAMATH" not in p_html
        assert "$$" not in p_html
        assert "**" not in p_html
        assert "`" not in p_html
        assert "~~~" not in p_html
        assert r"\Om" not in p_html


def test_history_drawer_uses_plain_text_and_formats_latex_preview(qtbot) -> None:
    drawer = HistoryDrawer(theme=GlassTheme.DARK)
    qtbot.addWidget(drawer)

    pin = PinRecord(
        id="pin-1",
        session_id="s-1",
        visual_note_id="vn-1",
        label="<b>Unsafe Pin</b>",
        active=True,
        created_at=1000,
    )
    note = VisualNote(
        id="vn-1",
        message_id="m-1",
        session_id="s-1",
        app_name="LTspice",
        window_title="RC.asc",
        entities={},
        summary="<i>Raw note</i>",
        screenshot_path="",
        created_at=1000,
    )
    drawer.set_items(
        messages=[
            {
                "id": "m-1",
                "role": "assistant",
                "app_name": "LTspice",
                "content": r"Locked in **bold** at $48\,\Omega$ and <b>hi</b>.",
            }
        ],
        pins=[pin],
        notes={"vn-1": note},
    )

    labels = drawer.findChildren(QLabel)
    plain_texts = {lbl.text(): lbl.textFormat() for lbl in labels}
    assert plain_texts["<b>Unsafe Pin</b>"] == Qt.TextFormat.PlainText
    assert plain_texts["<i>Raw note</i>"] == Qt.TextFormat.PlainText
    preview_label = next(lbl for lbl in labels if "48 Ω" in lbl.text())
    assert preview_label.textFormat() == Qt.TextFormat.PlainText
    assert "bold" in preview_label.text()
    assert "**" not in preview_label.text()
    assert "$" not in preview_label.text()
    assert r"\Omega" not in preview_label.text()
    assert "<b>hi</b>" in preview_label.text()


def test_orb_default_spawn_is_top_right(qtbot) -> None:
    orb = OrbWindow(settings=ImaSettings(gateway_url="https://example.trycloudflare.com"))
    qtbot.addWidget(orb)
    work_area = screen_work_area()
    expected_x = int(round(work_area[2] - orb.ORB_CANVAS_SIZE - orb.EDGE_MARGIN))
    expected_y = int(round(work_area[1] + orb.EDGE_MARGIN))
    assert orb.x() == expected_x
    assert orb.y() == expected_y


def test_hud_show_listening_live_updates_plain_text_and_no_flicker(qtbot, monkeypatch) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    hud.show_listening("", anchor_center=QPoint(1000, 600))
    assert hud.isVisible()
    assert hud.capsule_mode == "listening"
    assert hud.transcript_label.textFormat() == Qt.TextFormat.PlainText
    assert hud.transcript_label.text() == "Speak now…"
    assert hud.transcript_label.toolTip() == ""

    style_calls = [0]
    reveal_calls = [0]
    orig_style = hud._refresh_capsule_style
    orig_reveal = hud._reveal

    def _spy_style(*args, **kwargs):
        style_calls[0] += 1
        return orig_style(*args, **kwargs)

    def _spy_reveal(*args, **kwargs):
        reveal_calls[0] += 1
        return orig_reveal(*args, **kwargs)

    monkeypatch.setattr(hud, "_refresh_capsule_style", _spy_style)
    monkeypatch.setattr(hud, "_reveal", _spy_reveal)

    w0 = hud.width()
    hud.show_listening("<b>hello</b>")
    assert hud.transcript_label.text() == "<b>hello</b>"
    assert hud.transcript_label.toolTip() == "<b>hello</b>"
    assert style_calls[0] == 0
    assert reveal_calls[0] == 0

    w1 = hud.width()
    assert w0 <= w1 <= 468
    hud.show_listening("<b>hello</b> world, this is a longer live utterance")
    w2 = hud.width()
    assert w1 <= w2 <= 468
    assert hud.height() >= 44
    assert style_calls[0] == 0
    assert reveal_calls[0] == 0

    hud.show_listening("hi")
    assert hud.transcript_label.text() == "hi"
    assert hud.transcript_label.toolTip() == "hi"
    assert hud.width() >= w2
    assert style_calls[0] == 0
    assert reveal_calls[0] == 0

