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

    # Surprised preserves hollow inner cutouts via evenodd multi-subpath 'M' segments
    surprised_d = defs.expressions[MascotExpression.SURPRISED][0][0]
    assert surprised_d.count("M") >= 4

    pix = render_mascot_pixmap(MascotExpression.HAPPY, size=96)
    assert not pix.isNull()
    assert pix.width() == 96
    img = pix.toImage()
    # Flat #8C3BF7 purple body fill present on head/cheek area away from white eyes
    sample = img.pixelColor(52, 56)
    assert sample.alpha() > 200
    assert sample == QColor("#8C3BF7") or (
        abs(sample.red() - 0x8C) <= 6
        and abs(sample.green() - 0x3B) <= 6
        and abs(sample.blue() - 0xF7) <= 6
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

    with qtbot.waitSignal(hud.copy_clicked, timeout=1000) as copy_sig:
        qtbot.mouseClick(hud.copy_btn, Qt.MouseButton.LeftButton)
    assert copy_sig.args == [".param R2=47k"]
    cb = QGuiApplication.clipboard()
    if cb is not None:
        assert cb.text() == ".param R2=47k"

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
