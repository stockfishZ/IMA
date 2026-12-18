"""PySide6 UI tests for Ask-Every-Time SafetySheet and HWND mismatch abort behavior."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt

from ima.models import ActionProposal, ActionResult, ActionType, GlassTheme, PermissionTier, WindowInfo
from ima.ui.safety_sheet import SafetySheet


def _ltspice_proposal(hwnd: int = 12345) -> ActionProposal:
    return ActionProposal(
        id="prop-ltspice",
        action_type=ActionType.PASTE_TO_ACTIVE_WINDOW,
        tier=PermissionTier.STATE_CHANGING,
        payload=".param R2=47k",
        label="Paste into LTspice",
        target_window=WindowInfo(
            hwnd=hwnd,
            process_name="XVIIx64.exe",
            title="RC_Filter.asc",
            rect=(20, 20, 900, 620),
        ),
        requires_approval=True,
    )


def test_safety_sheet_displays_target_window_and_payload(qtbot) -> None:
    sheet = SafetySheet(theme=GlassTheme.DARK)
    qtbot.addWidget(sheet)

    proposal = _ltspice_proposal()
    sheet.prompt_proposal(proposal, anchor_center=QPoint(1400, 700))

    assert sheet.isVisible()
    assert sheet.title_label.text() == "Paste into LTspice?"
    assert "XVIIx64.exe" in sheet.target_label.text()
    assert "RC_Filter.asc" in sheet.target_label.text()
    assert sheet.payload_label.text() == ".param R2=47k"


def test_safety_sheet_enter_approves_once(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = _ltspice_proposal()

    approved_calls: list[ActionProposal] = []
    sheet.approved.connect(approved_calls.append)

    sheet.prompt_proposal(proposal)
    with qtbot.waitSignal(sheet.approved, timeout=1000):
        qtbot.keyClick(sheet, Qt.Key.Key_Return)

    assert not sheet.isVisible()
    assert approved_calls == [proposal]

    # Pressing Enter again after dismissal must not double-emit
    qtbot.keyClick(sheet, Qt.Key.Key_Return)
    assert len(approved_calls) == 1


def test_safety_sheet_escape_cancels_once(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = _ltspice_proposal()

    cancelled_calls: list[ActionProposal] = []
    sheet.cancelled.connect(cancelled_calls.append)

    sheet.prompt_proposal(proposal)
    with qtbot.waitSignal(sheet.cancelled, timeout=1000):
        qtbot.keyClick(sheet, Qt.Key.Key_Escape)

    assert not sheet.isVisible()
    assert cancelled_calls == [proposal]


def test_safety_sheet_buttons_and_footer_signals(qtbot) -> None:
    sheet = SafetySheet(theme=GlassTheme.LIGHT)
    qtbot.addWidget(sheet)
    proposal = _ltspice_proposal()

    sheet.prompt_proposal(proposal)
    with qtbot.waitSignal(sheet.privacy_toggled, timeout=1000) as priv_sig:
        qtbot.mouseClick(sheet.privacy_btn, Qt.MouseButton.LeftButton)
    assert priv_sig.args == [True]

    with qtbot.waitSignal(sheet.kill_requested, timeout=1000):
        qtbot.mouseClick(sheet.kill_btn, Qt.MouseButton.LeftButton)

    with qtbot.waitSignal(sheet.cancel_btn.clicked, timeout=1000):
        qtbot.mouseClick(sheet.cancel_btn, Qt.MouseButton.LeftButton)
    assert not sheet.isVisible()


def test_safety_sheet_hwnd_mismatch_aborts_paste_callback(qtbot) -> None:
    """Simulated TOCTOU: user approves after foreground window changed -> paste never runs."""
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = _ltspice_proposal(hwnd=12345)

    pasted: list[str] = []
    results: list[ActionResult] = []

    def mocked_foreground_hwnd() -> int:
        return 99999  # Different window took focus before Enter

    def on_approved(prop: ActionProposal) -> None:
        assert prop.target_window is not None
        if mocked_foreground_hwnd() != prop.target_window.hwnd:
            results.append(
                ActionResult(
                    ok=False,
                    decision="hwnd_mismatch",
                    error="Foreground HWND changed before paste",
                )
            )
            return
        pasted.append(prop.payload)
        results.append(ActionResult(ok=True, decision="approved", output="pasted"))

    sheet.approved.connect(on_approved)
    sheet.prompt_proposal(proposal)

    with qtbot.waitSignal(sheet.approved, timeout=1000):
        qtbot.mouseClick(sheet.approve_btn, Qt.MouseButton.LeftButton)

    assert pasted == []
    assert len(results) == 1
    assert results[0].ok is False
    assert results[0].decision == "hwnd_mismatch"


def test_safety_sheet_plain_text_prevents_html_spoofing(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = ActionProposal(
        id="spoof-1",
        action_type=ActionType.RUN_SHELL_COMMAND,
        tier=PermissionTier.STATE_CHANGING,
        payload="<b>git status</b><!-- && rm -rf / -->",
        label="Copy safe snippet",
        working_dir=r"D:\Project\IMA",
        requires_approval=True,
    )
    sheet.prompt_proposal(proposal)
    assert sheet.payload_label.textFormat() == Qt.TextFormat.PlainText
    assert sheet.title_label.textFormat() == Qt.TextFormat.PlainText
    assert "RUN SHELL COMMAND" in sheet.action_badge_label.text()
    assert "<!--" in sheet.payload_label.text()


def test_safety_sheet_focused_cancel_enter_and_close_event_cancel(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = _ltspice_proposal()

    approved: list[ActionProposal] = []
    cancelled: list[ActionProposal] = []
    sheet.approved.connect(approved.append)
    sheet.cancelled.connect(cancelled.append)

    sheet.prompt_proposal(proposal)
    sheet.cancel_btn.setFocus()
    qtbot.keyClick(sheet, Qt.Key.Key_Return)
    assert approved == []
    assert cancelled == [proposal]

    sheet.prompt_proposal(proposal)
    sheet.close()
    assert approved == []
    assert len(cancelled) == 2


def test_safety_sheet_large_payload_stays_bounded(qtbot) -> None:
    sheet = SafetySheet()
    qtbot.addWidget(sheet)
    proposal = ActionProposal(
        id="big-1",
        action_type=ActionType.COPY_TO_CLIPBOARD,
        tier=PermissionTier.LOW_IMPACT,
        payload="\n".join(f"line {i}" for i in range(200)),
        label="Copy large block",
        requires_approval=True,
    )
    sheet.prompt_proposal(proposal)
    assert sheet.height() < 500
    assert sheet.approve_btn.isVisible()
    assert sheet.cancel_btn.isVisible()


def test_studio_settings_removes_glass_wording_and_toggles_token_visibility(qtbot) -> None:
    from PySide6.QtWidgets import QLabel, QLineEdit
    from ima.config import ImaSettings
    from ima.ui.tray_settings import TrayController

    tray = TrayController(settings=ImaSettings(gateway_token="secret-256"))
    dlg = tray.settings_dialog
    qtbot.addWidget(dlg)
    try:
        assert "glass" not in dlg.windowTitle().lower()
        for lbl in dlg.findChildren(QLabel):
            assert "glass" not in lbl.text().lower()
        if tray._tray is not None:
            assert "glass" not in tray._tray.toolTip().lower()
        if tray._theme_action is not None:
            assert "glass" not in tray._theme_action.text().lower()

        assert dlg.token_input.echoMode() == QLineEdit.EchoMode.Password
        qtbot.mouseClick(dlg.token_toggle_btn, Qt.MouseButton.LeftButton)
        assert dlg.token_input.echoMode() == QLineEdit.EchoMode.Normal
        qtbot.mouseClick(dlg.token_toggle_btn, Qt.MouseButton.LeftButton)
        assert dlg.token_input.echoMode() == QLineEdit.EchoMode.Password
    finally:
        tray.cleanup()


def test_history_drawer_live_counts_and_escape(qtbot) -> None:
    from ima.models import PinRecord
    from ima.ui.history_drawer import HistoryDrawer

    drawer = HistoryDrawer(theme=GlassTheme.LIGHT)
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
        messages=[
            {"id": "m-1", "role": "assistant", "app_name": "LTspice", "content": "Cutoff 33.9 Hz"},
            {"id": "m-2", "role": "user", "app_name": "LTspice", "content": "Check R2"},
        ],
        pins=[pin],
        notes={},
    )
    assert drawer.filter_all_btn.text() == "All (3)"
    assert drawer.filter_pinned_btn.text() == "Pinned (1)"

    drawer.show()
    qtbot.mouseClick(drawer.filter_pinned_btn, Qt.MouseButton.LeftButton)
    assert drawer._list_layout.count() == 2  # 1 pin + stretch
    qtbot.mouseClick(drawer.filter_all_btn, Qt.MouseButton.LeftButton)
    assert drawer._list_layout.count() == 4  # 1 pin + 2 msgs + stretch

    with qtbot.waitSignal(drawer.closed, timeout=1000):
        qtbot.keyClick(drawer, Qt.Key.Key_Escape)
    assert not drawer.isVisible()
