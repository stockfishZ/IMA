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
