"""Unit and UI tests for Strict / Balanced / Turbo security tier presets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy, _TURBO_SAFE_EDIT_KEYS
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import (
    SECURITY_TIER_PRESETS,
    ImaSettings,
    apply_security_tier_to_settings,
    load_settings,
    normalize_security_tier,
)
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, PermissionTier, WindowInfo
from ima.ui.tray_settings import SECURITY_TIER_HINTS, TrayController, _NoWheelComboBox
from ima.vision.capture import ScreenCapturer
from ima.vision.change_gate import ChangeGate
from ima.vision.privacy_guard import PrivacyGuard


def _make_settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    defaults: dict[str, Any] = {
        "project_root": root,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "screenshots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "allowed_project_roots": [str(root)],
        "allowed_read_roots": [str(root)],
        "tts_enabled": False,
        "wake_word_enabled": False,
    }
    defaults.update(overrides)
    return ImaSettings(**defaults)


def _ltspice_win() -> WindowInfo:
    return WindowInfo(
        hwnd=4242,
        title="Draft1.asc - LTspice",
        process_name="XVIIx64.exe",
        rect=(0, 0, 1920, 1080),
    )


def _terminal_win(proc: str = "powershell.exe", title: str = "Windows PowerShell") -> WindowInfo:
    return WindowInfo(hwnd=7777, title=title, process_name=proc, rect=(0, 0, 1280, 720))


def _prop(
    action_type: ActionType,
    payload: str | dict[str, Any] = "",
    *,
    label: str = "Test action",
    window: WindowInfo | None = None,
    working_dir: str | None = None,
) -> ActionProposal:
    raw = json.dumps(payload) if isinstance(payload, dict) else payload
    return ActionProposal(
        id="prop-1",
        action_type=action_type,
        payload=raw,
        tier=PermissionTier.READ_ONLY,  # deliberately untrusted model claim
        label=label,
        target_window=window,
        working_dir=working_dir,
        requires_approval=False,  # deliberately untrusted model claim
    )


class _DummyPointer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def move_to(self, x: int, y: int) -> None:
        self.calls.append(("move_to", (x, y)))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.calls.append(("click", (x, y, button, clicks)))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event: Any = None) -> None:
        self.calls.append(("drag", (x1, y1, x2, y2, button)))

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self.calls.append(("scroll", (x, y, dx, dy)))

    def type_text(self, text: str, *, abort_event: Any = None) -> None:
        self.calls.append(("type_text", text))

    def press_key(self, keys: str | list[str]) -> None:
        self.calls.append(("press_key", keys))


class _DummyUia:
    def press(self, hwnd: int | None, *, element_name: str = "", element_role: str = "", rect: Any = None) -> str:
        return "uia_invoked"

    def set_value(
        self, hwnd: int | None, value: str, *, element_name: str = "", element_role: str = "", rect: Any = None
    ) -> str:
        return "uia_invoked"


class _DummyClipboard:
    def snapshot(self) -> str:
        return ""

    def restore(self, snap: Any) -> None:
        return None

    def set_text(self, text: str) -> None:
        return None


class _DummyKeyboard:
    def send_ctrl_v(self) -> None:
        return None


class _NoopHotkey:
    def register(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    def unregister(self) -> None:
        return None


class _DummyTTSBackend:
    name = "dummy"

    def available(self) -> bool:
        return False

    def synthesize(self, text: str, voice: str, speed: float) -> tuple[bytes, int]:
        return b"", 24000


def _build_controller(qtbot, tmp_path: Path, **overrides: Any) -> tuple[ImaController, MemoryStore]:
    settings = _make_settings(tmp_path, **overrides)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    win = _ltspice_win()
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (320, 240), color=(20, 30, 40)),
    )
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=settings.auto_approve_copy,
        auto_approve_allowlisted_apps=settings.auto_approve_allowlisted_apps,
        agent_tier1_auto=settings.agent_tier1_auto,
        security_tier=settings.security_tier,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_DummyClipboard(),
        keyboard=_DummyKeyboard(),
        pointer_backend=_DummyPointer(),
        uia_backend=_DummyUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: win.hwnd,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=None,
        tts=LocalTTS(enabled=False, backends=[_DummyTTSBackend()]),
        wake_word=WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
        change_gate=ChangeGate(),
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, store


def test_config_presets_and_normalization(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.security_tier == "balanced"
    assert SECURITY_TIER_PRESETS["strict"] == {
        "agent_tier1_auto": False,
        "auto_approve_copy": False,
        "auto_approve_allowlisted_apps": False,
    }
    assert SECURITY_TIER_PRESETS["balanced"] == {
        "agent_tier1_auto": True,
        "auto_approve_copy": True,
        "auto_approve_allowlisted_apps": True,
    }
    assert SECURITY_TIER_PRESETS["turbo"] == {
        "agent_tier1_auto": True,
        "auto_approve_copy": True,
        "auto_approve_allowlisted_apps": True,
    }

    assert apply_security_tier_to_settings(settings, "STRICT") == "strict"
    assert settings.security_tier == "strict"
    assert settings.agent_tier1_auto is False
    assert settings.auto_approve_copy is False
    assert settings.auto_approve_allowlisted_apps is False

    assert apply_security_tier_to_settings(settings, "turbo") == "turbo"
    assert settings.security_tier == "turbo"
    assert settings.agent_tier1_auto is True
    assert settings.auto_approve_copy is True
    assert settings.auto_approve_allowlisted_apps is True

    assert normalize_security_tier("unknown-tier") == "balanced"
    assert apply_security_tier_to_settings(settings, "bogus") == "balanced"
    assert settings.security_tier == "balanced"


def test_strict_tier_requires_approval_for_all_tier1_copy_app_type_and_keys(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    win = _ltspice_win()
    # Even when individual auto flags are True, strict tier MUST gate everything.
    policy = ActionPolicy(
        settings,
        security_tier="strict",
        agent_tier1_auto=True,
        auto_approve_copy=True,
        auto_approve_allowlisted_apps=True,
    )
    proposals = [
        _prop(ActionType.CLICK, {"x": 100, "y": 100, "label": "C1"}, window=win),
        _prop(ActionType.SCROLL, {"x": 100, "y": 100, "dy": -3}, window=win),
        _prop(ActionType.MOVE_MOUSE, {"x": 100, "y": 100}, window=win),
        _prop(ActionType.DRAG, {"x1": 10, "y1": 10, "x2": 50, "y2": 50}, window=win),
        _prop(ActionType.UI_PRESS, {"element_name": "Run"}, window=win),
        _prop(ActionType.COPY_TO_CLIPBOARD, "200u"),
        _prop(ActionType.OPEN_APP, "notepad"),
        _prop(ActionType.TYPE_TEXT, {"text": "200u", "label": "Capacitance"}, window=win),
        _prop(ActionType.UI_SET_VALUE, {"value": "200u", "element_name": "Value"}, window=win),
        _prop(ActionType.PRESS_KEY, {"keys": "tab"}, window=win),
        _prop(ActionType.PRESS_KEY, {"keys": "esc"}, window=win),
        _prop(ActionType.PRESS_KEY, {"keys": "ctrl+f"}, window=win),
        _prop(ActionType.PRESS_KEY, {"keys": "enter"}, window=win),
    ]
    for prop in proposals:
        decision = policy.evaluate(prop)
        assert decision.allowed is True, prop
        assert decision.requires_approval is True, prop


def test_balanced_tier_matches_default_v2_1_behavior(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    win = _ltspice_win()
    policy = ActionPolicy(settings)  # default security_tier='balanced'

    assert policy.evaluate(_prop(ActionType.CLICK, {"x": 50, "y": 50, "label": "C1"}, window=win)).requires_approval is False
    assert policy.evaluate(_prop(ActionType.COPY_TO_CLIPBOARD, ".tran 10m")).requires_approval is False
    assert policy.evaluate(_prop(ActionType.OPEN_APP, "notepad")).requires_approval is False
    assert policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": "ctrl+f"}, window=win)).requires_approval is False

    assert policy.evaluate(_prop(ActionType.TYPE_TEXT, {"text": "200u"}, window=win)).requires_approval is True
    assert policy.evaluate(_prop(ActionType.UI_SET_VALUE, {"value": "200u"}, window=win)).requires_approval is True
    assert policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": "enter"}, window=win)).requires_approval is True
    assert policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": "ctrl+s"}, window=win)).requires_approval is True
    assert policy.evaluate(_prop(ActionType.CLICK, {"x": 50, "y": 50, "element_name": "Send"}, window=win)).requires_approval is True


def test_turbo_auto_types_and_safe_edit_keys_in_ltspice(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    win = _ltspice_win()
    policy = ActionPolicy(settings, security_tier="turbo")

    type_decision = policy.evaluate(
        _prop(ActionType.TYPE_TEXT, {"text": "200u", "label": "Capacitance"}, label="Enter 200u", window=win)
    )
    assert type_decision.allowed is True
    assert type_decision.requires_approval is False
    assert "Turbo mode: auto-typing into non-terminal, non-password field" in type_decision.reason

    set_val_decision = policy.evaluate(
        _prop(ActionType.UI_SET_VALUE, {"value": "200u", "element_name": "Value"}, label="Set Value", window=win)
    )
    assert set_val_decision.allowed is True
    assert set_val_decision.requires_approval is False
    assert "Turbo mode: auto-typing into non-terminal, non-password field" in set_val_decision.reason

    for key in sorted(_TURBO_SAFE_EDIT_KEYS):
        key_decision = policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": key}, label="Edit value", window=win))
        assert key_decision.allowed is True, key
        assert key_decision.requires_approval is False, key

    # Modifier alias normalization (Control+s -> ctrl+s)
    assert policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": "Control+S"}, window=win)).requires_approval is False
    assert policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": "enter"}, window=win)).requires_approval is False


@pytest.mark.parametrize(
    "combo",
    [
        "Alt+F4",
        "Ctrl+W",
        "Ctrl+Q",
        "Ctrl+Return",
        "Ctrl+V",
        "Delete",
        "Shift+Delete",
        "Win+R",
        "Win+D",
    ],
)
def test_turbo_still_gates_dangerous_hotkeys(tmp_path: Path, combo: str) -> None:
    settings = _make_settings(tmp_path)
    policy = ActionPolicy(settings, security_tier="turbo")
    decision = policy.evaluate(_prop(ActionType.PRESS_KEY, {"keys": combo}, window=_ltspice_win()))
    assert decision.allowed is True
    assert decision.requires_approval is True


@pytest.mark.parametrize(
    "risky_label",
    ["Send", "Submit", "Buy", "Pay", "Delete", "Remove", "Uninstall", "Sign in", "Confirm", "Apply"],
)
def test_turbo_still_gates_risky_control_labels(tmp_path: Path, risky_label: str) -> None:
    settings = _make_settings(tmp_path)
    win = _ltspice_win()
    policy = ActionPolicy(settings, security_tier="turbo")

    click_d = policy.evaluate(
        _prop(ActionType.CLICK, {"x": 20, "y": 20, "element_name": risky_label}, label=risky_label, window=win)
    )
    assert click_d.allowed is True and click_d.requires_approval is True

    type_d = policy.evaluate(
        _prop(ActionType.TYPE_TEXT, {"text": "abc", "element_name": risky_label}, label=risky_label, window=win)
    )
    assert type_d.allowed is True and type_d.requires_approval is True

    key_d = policy.evaluate(
        _prop(ActionType.PRESS_KEY, {"keys": "enter", "element_name": risky_label}, label=risky_label, window=win)
    )
    assert key_d.allowed is True and key_d.requires_approval is True


def test_turbo_still_gates_terminals_and_non_gui_actions(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    term = _terminal_win()
    ltspice = _ltspice_win()
    policy = ActionPolicy(settings, security_tier="turbo")
    root = str(settings.allowed_project_roots[0])

    # Terminal GUI actions remain gated
    for prop in (
        _prop(ActionType.TYPE_TEXT, {"text": "dir"}, window=term),
        _prop(ActionType.PRESS_KEY, {"keys": "enter"}, window=term),
        _prop(ActionType.CLICK, {"x": 100, "y": 100}, window=term),
    ):
        dec = policy.evaluate(prop)
        assert dec.allowed is True and dec.requires_approval is True, prop

    # High-impact / non-allowlisted actions remain gated in turbo
    for prop in (
        _prop(ActionType.PASTE_TO_ACTIVE_WINDOW, "200u", window=ltspice),
        _prop(ActionType.WRITE_FILE, "content", working_dir=str(Path(root) / "note.txt")),
        _prop(ActionType.RUN_SHELL_COMMAND, "Get-Date", working_dir=root),
        _prop(ActionType.OPEN_URL, "https://example.com"),
        _prop(ActionType.OPEN_APP, "custom_app_not_allowlisted"),
    ):
        dec = policy.evaluate(prop)
        assert dec.allowed is True and dec.requires_approval is True, prop


@pytest.mark.parametrize("tier", ["strict", "balanced", "turbo"])
def test_tier3_hard_blocks_hold_across_all_tiers(tmp_path: Path, tier: str) -> None:
    settings = _make_settings(tmp_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy, security_tier=tier)
    ltspice = _ltspice_win()

    # Admin console exe
    admin_win = WindowInfo(hwnd=1, title="Task Manager", process_name="taskmgr.exe", rect=(0, 0, 800, 600))
    assert policy.evaluate(_prop(ActionType.CLICK, {"x": 10, "y": 10}, window=admin_win)).allowed is False

    # UIPI elevated target
    assert policy.evaluate(
        _prop(ActionType.TYPE_TEXT, {"text": "200u", "target_elevated": True}, window=ltspice)
    ).allowed is False

    # Password / secret targets
    for payload in (
        {"text": "abc", "is_password": True},
        {"text": "abc", "element_role": "PasswordEdit"},
        {"text": "abc", "element_name": "Password"},
        {"text": "abc", "label": "Enter verification code"},
    ):
        dec = policy.evaluate(_prop(ActionType.TYPE_TEXT, payload, window=ltspice))
        assert dec.allowed is False and dec.tier == PermissionTier.HARD_BLOCKED, (tier, payload)

    # Privacy-blocked window
    pw_win = WindowInfo(hwnd=2, title="Vault", process_name="1password.exe", rect=(0, 0, 800, 600))
    assert policy.evaluate(_prop(ActionType.TYPE_TEXT, {"text": "abc"}, window=pw_win)).allowed is False

    # Terminal Tier-3 shell strings
    term = _terminal_win()
    for bad_cmd in (
        "reg delete HKLM\\Software\\Foo /f",
        "rm -rf /",
        "powershell -EncodedCommand ZWNobyBoaQ==",
    ):
        dec = policy.evaluate(_prop(ActionType.TYPE_TEXT, {"text": bad_cmd}, window=term))
        assert dec.allowed is False and dec.tier == PermissionTier.HARD_BLOCKED, (tier, bad_cmd)

    # Manual Privacy Shield
    privacy.set_manual_shield(True)
    assert policy.evaluate(_prop(ActionType.TYPE_TEXT, {"text": "200u"}, window=ltspice)).allowed is False


def test_executor_blocks_password_field_in_turbo_mode(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    try:
        audit = AuditLogger(store, settings.audit_jsonl_path)
        policy = ActionPolicy(settings, security_tier="turbo")
        pointer = _DummyPointer()
        win = _ltspice_win()
        executor = ActionExecutor(
            policy,
            audit,
            verify_foreground_fn=lambda _t: win,
            pointer_backend=pointer,
            uia_backend=_DummyUia(),
            elevated_check_fn=lambda _h: False,
            window_at_point_fn=lambda _x, _y: win.hwnd,
            password_check_fn=lambda _x, _y: True,
            own_window_fn=lambda _h: False,
        )
        res = executor.execute(
            _prop(ActionType.TYPE_TEXT, {"text": "secret", "x": 100, "y": 100}, window=win),
            approved=False,
        )
        assert res.ok is False
        assert res.decision == "blocked_password"
        assert pointer.calls == []
    finally:
        store.close()


def test_settings_dialog_security_tier_selector_hint_save_and_layout(qtbot, tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        qtbot.wait(20)
        assert isinstance(dlg.security_tier_combo, _NoWheelComboBox)
        assert dlg.security_tier_combo.currentData() == "balanced"
        assert dlg.security_tier_hint.text() == SECURITY_TIER_HINTS["balanced"]
        assert dlg.height() <= 620

        # Ensure no horizontal clipping
        vp_w = dlg._scroll_area.viewport().width()
        right_edge = dlg.security_tier_combo.mapTo(
            dlg._scroll_body, QPoint(dlg.security_tier_combo.width(), 0)
        ).x()
        assert right_edge <= vp_w

        # Scroll wheel must not mutate selection
        before = dlg.security_tier_combo.currentIndex()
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
        dlg.security_tier_combo.wheelEvent(ev)
        assert not ev.isAccepted()
        assert dlg.security_tier_combo.currentIndex() == before

        # Dynamic hint update across all options + no "glass" copy
        for tier_id in ("strict", "turbo", "balanced"):
            idx = dlg.security_tier_combo.findData(tier_id)
            assert idx >= 0
            dlg.security_tier_combo.setCurrentIndex(idx)
            assert dlg.security_tier_hint.text() == SECURITY_TIER_HINTS[tier_id]
            assert "glass" not in dlg.security_tier_hint.text().lower()
            assert "glass" not in dlg.security_tier_combo.itemText(idx).lower()
            assert dlg.height() <= 620

        # Save applies preset
        dlg.security_tier_combo.setCurrentIndex(dlg.security_tier_combo.findData("strict"))
        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert settings.security_tier == "strict"
        assert settings.agent_tier1_auto is False
        assert settings.auto_approve_copy is False
        assert settings.auto_approve_allowlisted_apps is False
    finally:
        tray.cleanup()


def test_tray_security_tier_submenu_and_signal(qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable", lambda: True)
    settings = _make_settings(tmp_path)
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        assert tray._security_tier_menu is not None
        assert set(tray._security_tier_actions.keys()) == {"strict", "balanced", "turbo"}
        assert tray._security_tier_actions["balanced"].isChecked()

        emitted: list[str] = []
        tray.security_tier_changed.connect(emitted.append)

        tray._security_tier_actions["turbo"].trigger()
        assert emitted == ["turbo"]
        assert tray._security_tier_actions["turbo"].isChecked()
        assert not tray._security_tier_actions["balanced"].isChecked()

        # Syncing silently does not re-emit
        tray.set_security_tier("strict")
        assert emitted == ["turbo"]
        assert tray._security_tier_actions["strict"].isChecked()
    finally:
        tray.cleanup()


def test_controller_set_security_tier_and_apply_settings_live_update(qtbot, tmp_path: Path) -> None:
    controller, store = _build_controller(qtbot, tmp_path)
    win = _ltspice_win()
    type_prop = _prop(ActionType.TYPE_TEXT, {"text": "200u", "label": "Capacitance"}, window=win)
    click_prop = _prop(ActionType.CLICK, {"x": 50, "y": 50, "label": "C1"}, window=win)
    try:
        # Default balanced
        assert controller.policy.evaluate(click_prop).requires_approval is False
        assert controller.policy.evaluate(type_prop).requires_approval is True

        # Switch to turbo via controller
        controller.set_security_tier("turbo")
        assert controller.settings.security_tier == "turbo"
        assert controller.policy._security_tier == "turbo"
        assert controller.policy.evaluate(type_prop).requires_approval is False
        assert controller.tray.settings_dialog.security_tier_combo.currentData() == "turbo"
        persisted = load_settings(controller._settings_path)
        assert persisted.security_tier == "turbo"

        # Switch to strict via controller
        controller.set_security_tier("strict")
        assert controller.settings.security_tier == "strict"
        assert controller.policy._agent_tier1_auto is False
        assert controller.policy._auto_approve_copy is False
        assert controller.policy._auto_approve_allowlisted_apps is False
        assert controller.policy.evaluate(click_prop).requires_approval is True
        assert controller.policy.evaluate(type_prop).requires_approval is True

        # Switch via apply_settings()
        apply_security_tier_to_settings(controller.settings, "balanced")
        controller.apply_settings()
        assert controller.policy._security_tier == "balanced"
        assert controller.policy._agent_tier1_auto is True
        assert controller.policy.evaluate(click_prop).requires_approval is False
        assert controller.policy.evaluate(type_prop).requires_approval is True
    finally:
        controller.tray.cleanup()
        store.close()


@pytest.mark.asyncio
async def test_turbo_mode_clears_stale_kill_after_takeover(qtbot, tmp_path: Path) -> None:
    """Regression: stale executor._killed_event must not kill the next Work turn or emit Done."""
    from ima.models import ActionResult, AssistantMode, CaptureResult

    class _FakeGateway:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, messages, tools=None):  # noqa: ANN001
            self.calls += 1
            if self.calls == 1:
                yield {
                    "type": "tool_call",
                    "id": "tc1",
                    "name": "right_click",
                    "arguments": {"x": 120, "y": 240, "label": "C2 capacitor body"},
                }
                yield {"type": "done"}
            else:
                yield {"type": "delta", "content": "Changed C2."}
                yield {"type": "done"}

        def abort(self) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class _FakePointer:
        def __init__(self) -> None:
            self.clicks: list[tuple[int, int, str]] = []

        def click(self, x: int, y: int, button: str = "left", clicks: int = 1, abort_event=None) -> bool:
            self.clicks.append((x, y, button))
            return True

    controller, store = _build_controller(qtbot, tmp_path)
    pointer = _FakePointer()
    controller.executor = ActionExecutor(
        policy=controller.policy,
        audit=controller.audit,
        pointer_backend=pointer,
        elevated_check_fn=lambda _hwnd: False,
        window_at_point_fn=lambda _x, _y: 4242,
        own_window_fn=lambda _hwnd: False,
    )
    controller.gateway_client = _FakeGateway()
    controller.settings.guide_refine_enabled = False
    controller.set_assistant_mode(AssistantMode.WORK)
    controller.set_security_tier("turbo")

    win = _ltspice_win()
    cap = CaptureResult(
        image_bytes=b"",
        width=1920,
        height=1020,
        window=win,
        window_rect=(0, 0, 1920, 1020),
        capture_ts=0.0,
    )

    try:
        # Simulate prior human takeover leaving executor._killed_event set.
        controller.executor.kill_active()
        assert controller.executor._killed_event.is_set()

        reply = await controller.submit_prompt("change C2 value to 100u", capture=cap, capture_screen=False)
        assert reply is not None
        assert not controller.executor._killed_event.is_set()
        assert pointer.clicks == [(120, 240, "right")]

        # If a GUI action legitimately returns killed mid-turn (even with turn_cancel unset),
        # submit_prompt must return None and never flash "Done" or persist an empty reply.
        work_steps: list[tuple[str, bool]] = []
        orig_show = controller.hud.show_work_step
        controller.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (
            work_steps.append((text, done)),
            orig_show(text, done=done, anchor_center=anchor_center),
        )[1]
        controller.gateway_client = _FakeGateway()
        controller._exec_proposal_sync = lambda _p, _a, _e=None: ActionResult(
            ok=False, decision="killed", error="Aborted by kill switch or user takeover"
        )
        msgs_before = store.conn.execute("SELECT COUNT(*) FROM messages WHERE role='assistant'").fetchone()[0]
        killed_reply = await controller.submit_prompt("change C1 value to 200u", capture=cap, capture_screen=False)
        msgs_after = store.conn.execute("SELECT COUNT(*) FROM messages WHERE role='assistant'").fetchone()[0]
        assert killed_reply is None
        assert msgs_after == msgs_before
        assert not any(text == "Done" and done for text, done in work_steps)
    finally:
        controller.tray.cleanup()
        store.close()
