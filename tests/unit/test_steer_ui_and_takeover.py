"""Unit and UI tests for Phase 1B: Work Pill Steering UI, TakeoverMonitor exemptions, and ActionExecutor abort hygiene."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt

import ima.actions.executor as executor_mod
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.input_win32 import (
    IMA_EVENT_TAG,
    VK_CONTROL,
    VK_ESCAPE,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_MENU,
    VK_SPACE,
    VK_TAB,
)
from ima.actions.policy import ActionPolicy
from ima.actions.takeover import (
    LLKHF_ALTDOWN,
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    TakeoverMonitor,
)
from ima.config import ImaSettings
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, GlassTheme, PermissionTier, WindowInfo
from ima.ui.hud_window import HudWindow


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


class _RecordingPointer:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def move_to(self, x: int, y: int) -> None:
        self.calls.append(("move_to", x, y))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.calls.append(("click", x, y, button, clicks))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event=None) -> None:  # noqa: ANN001
        self.calls.append(("drag", x1, y1, x2, y2, button))

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self.calls.append(("scroll", x, y, dx, dy))

    def type_text(self, text: str, *, abort_event=None, expected_hwnd: int | None = None) -> None:  # noqa: ANN001
        self.calls.append(("type_text", text, expected_hwnd))

    def press_key(self, keys: str | list[str]) -> None:
        self.calls.append(("press_key", keys))


class _FakeUia:
    def press(self, hwnd: int | None, *, element_name: str = "", element_role: str = "", rect=None) -> str:  # noqa: ANN001
        return "uia_invoked"

    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect=None,  # noqa: ANN001
    ) -> str:
        return "uia_invoked"


def _win(hwnd: int = 4242, proc: str = "notepad.exe", title: str = "notes.txt") -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=proc, title=title, rect=(0, 0, 800, 600))


def _prop(
    action: ActionType,
    payload: Any = "",
    *,
    working_dir: str | None = None,
    target: WindowInfo | None = None,
    pid: str = "p1",
) -> ActionProposal:
    raw = json.dumps(payload) if isinstance(payload, dict) else str(payload)
    return ActionProposal(
        id=pid,
        action_type=action,
        tier=PermissionTier.LOW_IMPACT,
        payload=raw,
        label=f"test {action.value}",
        target_window=target,
        working_dir=working_dir,
        requires_approval=False,
    )


def _make_exec(
    tmp_path: Path,
    *,
    abort_event: threading.Event | None = None,
    open_app_fn: Any = None,
    use_persistent_shell: bool = True,
) -> tuple[ActionExecutor, MemoryStore, _RecordingPointer]:
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
        security_tier="turbo",
    )
    store = MemoryStore(settings.db_path)
    store.create_session("steer-test", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings, security_tier="turbo")
    target = _win()
    ptr = _RecordingPointer()
    ex = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: target,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=ptr,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: target.hwnd,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        abort_event=abort_event,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
        open_app_fn=open_app_fn or (lambda _app: True),
        use_persistent_shell=use_persistent_shell,
    )
    return ex, store, ptr


# ------------------------------------------------ 1. Interactive Work Pill UI ---


def test_hud_work_pill_steering_controls_and_inline_prompt_submission(qtbot: Any) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    hud.show_work_step("Drafting reply in Mail…", anchor_center=QPoint(1000, 600))
    assert hud.isVisible()
    assert hud.capsule_mode == "working"
    assert hud.status_badge.text() == "Working"
    assert hud.steer_btn.isVisible()
    assert not hud.switch_to_chat_btn.isVisible()
    assert not hud.steer_container.isVisible()
    assert not hud.pill_mic_btn.isVisible()

    # Enabling live mic keeps pill_mic_btn visible in both working and thinking modes
    hud.set_live_mic_active(True)
    assert hud.pill_mic_btn.isVisible()

    hud.show_thinking("Thinking…", anchor_center=QPoint(1000, 600))
    assert hud.capsule_mode == "thinking"
    assert hud.pill_mic_btn.isVisible()
    assert hud.steer_btn.isVisible()
    assert not hud.switch_to_chat_btn.isVisible()

    # Back to working: clicking steer_btn opens inline input without leaving Work pill
    hud.show_work_step("Drafting reply in Mail…", anchor_center=QPoint(1000, 600))
    qtbot.mouseClick(hud.steer_btn, Qt.MouseButton.LeftButton)
    assert hud.steer_container.isVisible()
    assert hud.capsule_mode == "working"
    assert not hud.is_chat_mode()

    # Submitting steering text emits prompt_submitted, collapses inline input, preserves Work status
    submitted: list[str] = []
    hud.prompt_submitted.connect(submitted.append)
    hud.steer_input.setText("use work email instead")
    with qtbot.waitSignal(hud.prompt_submitted, timeout=1000) as sig:
        qtbot.mouseClick(hud.steer_send_btn, Qt.MouseButton.LeftButton)

    assert sig.args == ["use work email instead"]
    assert submitted == ["use work email instead"]
    assert hud.steer_input.text() == ""
    assert not hud.steer_container.isVisible()
    assert hud.capsule_mode == "working"
    assert hud.isVisible()

    # Escape collapses inline steer bar without dismissing the Work pill
    hud.open_steer_input()
    assert hud.steer_container.isVisible()
    qtbot.keyClick(hud.steer_input, Qt.Key.Key_Escape)
    assert not hud.steer_container.isVisible()
    assert hud.isVisible()
    assert hud.capsule_mode == "working"

    hud.hide_animated()


def test_hud_set_steer_listening_holding_and_restore(qtbot: Any) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    hud.show_work_step("Clicking Send button…", anchor_center=QPoint(1000, 600))
    assert hud.transcript_label.text() == "Clicking Send button…"
    assert hud.status_badge.text() == "Working"

    # Active-ear state (holding=False, active=True) shows subtle active mic on Work pill
    hud.set_steer_listening(True, holding=False)
    assert hud.steer_listening_active is True
    assert hud.steer_holding is False
    assert hud.pill_mic_btn.isVisible()
    assert hud.status_badge.text() == "Working"
    assert hud.transcript_label.text() == "Clicking Send button…"

    # Holding with live partial text shows crisp Listening feedback + partial transcript
    hud.set_steer_listening(True, partial="wrong email", holding=True)
    assert hud.steer_holding is True
    assert hud.capsule_mode == "working"
    assert hud.pill_mic_btn.isVisible()
    assert "Listening" in hud.status_badge.text()
    assert "wrong email" in hud.transcript_label.text()
    assert hud.transcript_label.isVisible()

    # Holding with empty partial still shows Listening… placeholder
    hud.set_steer_listening(True, partial="", holding=True)
    assert "Listening" in hud.transcript_label.text()

    # Releasing hold restores the normal Work step display while keeping active-ear mic state
    hud.set_steer_listening(True, holding=False)
    assert hud.steer_holding is False
    assert hud.steer_listening_active is True
    assert hud.status_badge.text() == "Working"
    assert hud.transcript_label.text() == "Clicking Send button…"
    assert hud.pill_mic_btn.isVisible()

    # Light theme refresh keeps active-ear pill clean
    hud.set_theme(GlassTheme.LIGHT)
    assert hud.pill_mic_btn.isVisible()
    assert hud.steer_btn.isVisible()

    # Disabling steer listening hides pill_mic_btn when live_mic_active is False
    hud.set_steer_listening(False)
    assert hud.steer_listening_active is False
    assert not hud.pill_mic_btn.isVisible()

    hud.hide_animated()


# ------------------------------ 2. TakeoverMonitor Own-Window & Hotkeys ---


@pytest.mark.parametrize("disable_rust", ["0", "1"])
def test_takeover_monitor_own_window_and_hotkey_exemptions(
    monkeypatch: pytest.MonkeyPatch, disable_rust: str
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", disable_rust)

    IMA_HWND = 1001
    TARGET_HWND = 2002
    state = {"hover_hwnd": IMA_HWND, "fg_hwnd": IMA_HWND}
    takeovers: list[str] = []
    kills: list[int] = []

    mon = TakeoverMonitor(
        on_kill=lambda: kills.append(1),
        on_takeover=takeovers.append,
        armed=True,
        motion_events=3,
        motion_window_s=0.5,
        motion_jitter_px=2,
        is_own_window=lambda hwnd: hwnd == IMA_HWND,
        window_at_point_fn=lambda _x, _y: state["hover_hwnd"],
        foreground_hwnd_fn=lambda: state["fg_hwnd"],
    )

    # 1. Own-window clicks and motion MUST NOT trigger takeover
    assert mon._process_mouse_button(50, 50, now=1.0) is None
    for i in range(5):
        assert mon._process_mouse_move(10 + i * 20, 20, now=1.0 + i * 0.02) is None
    assert takeovers == []

    # 2. Typing while IMA's own window has foreground focus MUST NOT trigger takeover
    for idx, ch in enumerate("wrong email"):
        vk = VK_SPACE if ch == " " else ord(ch.upper())
        assert mon._process_key_event(vk, is_down=True, now=2.0 + idx * 0.02) is None
        assert mon._process_key_event(vk, is_down=False, now=2.0 + idx * 0.02 + 0.01) is None
    assert takeovers == []

    # 3. Default wake hotkey Alt+Space MUST NOT trigger takeover even on a non-IMA app
    state["fg_hwnd"] = TARGET_HWND
    state["hover_hwnd"] = TARGET_HWND
    assert mon._process_key_event(VK_LMENU, is_down=True, now=3.0) is None
    assert mon._process_key_event(VK_SPACE, is_down=True, flags=LLKHF_ALTDOWN, now=3.02) is None
    assert mon._process_key_event(VK_SPACE, is_down=False, flags=LLKHF_ALTDOWN, now=3.05) is None
    assert mon._process_key_event(VK_LMENU, is_down=False, now=3.08) is None
    assert takeovers == []

    # 4. CRITICAL SAFETY INVARIANT: target-app clicks, motion, keys, and Alt+Tab fire IMMEDIATELY
    assert mon._process_mouse_button(400, 300, now=4.0) == "human_takeover_click"
    assert takeovers[-1] == "human_takeover_click"

    assert mon._process_key_event(ord("A"), is_down=True, now=4.1) == "human_takeover_key"
    assert mon._process_key_event(ord("A"), is_down=False, now=4.12) is None
    assert takeovers[-1] == "human_takeover_key"

    # Plain Space (without Alt) on target app triggers takeover
    assert mon._process_key_event(VK_SPACE, is_down=True, now=4.2) == "human_takeover_key"
    assert mon._process_key_event(VK_SPACE, is_down=False, now=4.22) is None
    assert takeovers[-1] == "human_takeover_key"

    # Alt+Tab on target app triggers takeover on Tab
    assert mon._process_key_event(VK_LMENU, is_down=True, now=4.3) is None
    assert mon._process_key_event(VK_TAB, is_down=True, flags=LLKHF_ALTDOWN, now=4.32) == "human_takeover_key"
    assert mon._process_key_event(VK_TAB, is_down=False, now=4.34) is None
    assert mon._process_key_event(VK_LMENU, is_down=False, now=4.36) is None
    assert takeovers[-1] == "human_takeover_key"

    # Target-app mouse motion triggers takeover
    assert mon._process_mouse_move(100, 100, now=5.00) is None
    assert mon._process_mouse_move(130, 100, now=5.02) is None
    assert mon._process_mouse_move(160, 100, now=5.04) == "human_takeover_motion"
    assert takeovers[-1] == "human_takeover_motion"

    # Tagged synthetic events are still ignored
    assert mon._process_mouse_button(400, 300, extra_info=IMA_EVENT_TAG, now=6.0) is None
    assert mon._process_key_event(ord("B"), is_down=True, extra_info=IMA_EVENT_TAG, now=6.0) is None

    # Escx2 kill switch still fires even if IMA window is focused
    state["fg_hwnd"] = IMA_HWND
    assert mon._process_key_event(VK_ESCAPE, is_down=True, now=7.0) is None
    assert mon._process_key_event(VK_ESCAPE, is_down=False, now=7.02) is None
    assert mon._process_key_event(VK_ESCAPE, is_down=True, now=7.10) == "kill_esc"
    assert kills == [1]


def test_takeover_monitor_custom_hotkeys_dynamic_checker_and_fail_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    takeovers: list[str] = []
    mon = TakeoverMonitor(
        on_takeover=takeovers.append,
        armed=True,
        ignored_hotkey_vks={(MOD_CONTROL | MOD_SHIFT, VK_SPACE), (VK_MENU, ord("I"))},
        window_at_point_fn=lambda _x, _y: 555,
        foreground_hwnd_fn=lambda: 555,
    )

    # Custom Ctrl+Shift+Space ignored
    assert mon._process_key_event(VK_LCONTROL, is_down=True, now=1.0) is None
    assert mon._process_key_event(VK_LSHIFT, is_down=True, now=1.01) is None
    assert mon._process_key_event(VK_SPACE, is_down=True, now=1.02) is None
    assert mon._process_key_event(VK_SPACE, is_down=False, now=1.04) is None
    assert mon._process_key_event(VK_LSHIFT, is_down=False, now=1.05) is None
    assert mon._process_key_event(VK_LCONTROL, is_down=False, now=1.06) is None

    # Custom (VK_MENU, 'I') normalized to Alt+I is ignored
    assert mon._process_key_event(VK_LMENU, is_down=True, now=1.2) is None
    assert mon._process_key_event(ord("I"), is_down=True, flags=LLKHF_ALTDOWN, now=1.22) is None
    assert mon._process_key_event(ord("I"), is_down=False, now=1.24) is None
    assert mon._process_key_event(VK_LMENU, is_down=False, now=1.26) is None
    assert takeovers == []

    # Dynamic set_own_window_checker exempts hwnd 555
    mon.set_own_window_checker(lambda hwnd: hwnd == 555)
    assert mon._process_mouse_button(10, 10, now=2.0) is None
    assert takeovers == []

    # Buggy checker raising an error fails SAFE (still fires takeover!)
    def _boom(_hwnd: int) -> bool:
        raise RuntimeError("checker error")

    mon.set_own_window_checker(_boom)
    assert mon._process_mouse_button(10, 10, now=2.1) == "human_takeover_click"
    assert takeovers == ["human_takeover_click"]


# ---------------------------- 3. ActionExecutor Abort-Event Hygiene ---


def test_executor_set_abort_event_aborts_shell_window_browser_and_gui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_init_ev = threading.Event()
    active_turn_ev = threading.Event()
    launched: list[str] = []
    win_ctrl_calls: list[Any] = []
    cdp_calls: list[str] = []

    monkeypatch.setattr(
        executor_mod,
        "window_control_action",
        lambda op, **kw: (win_ctrl_calls.append((op, kw)), (True, "ok", None))[1],
        raising=False,
    )
    for fn_name in ("browser_tabs", "browser_navigate", "browser_read_dom", "browser_act"):
        monkeypatch.setattr(
            executor_mod,
            fn_name,
            lambda *a, _n=fn_name, **kw: (cdp_calls.append(_n), (True, "ok", None))[1],
            raising=False,
        )

    ex, store, ptr = _make_exec(
        tmp_path,
        abort_event=stale_init_ev,
        open_app_fn=lambda app: (launched.append(app), True)[1],
    )
    try:
        # Rebind active turn abort event cleanly (stale_init_ev remains unset)
        ex.set_abort_event(active_turn_ev)
        active_turn_ev.set()

        proposals = [
            _prop(ActionType.RUN_SHELL_COMMAND, "Write-Output hi", working_dir=str(tmp_path), pid="p-shell"),
            _prop(ActionType.WINDOW_CONTROL, {"op": "minimize", "target": "notepad"}, pid="p-wc"),
            _prop(ActionType.BROWSER_TABS, {"action": "list"}, pid="p-btabs"),
            _prop(ActionType.BROWSER_NAVIGATE, {"url": "https://example.com"}, pid="p-bnav"),
            _prop(ActionType.BROWSER_READ_DOM, {}, pid="p-bdom"),
            _prop(ActionType.BROWSER_ACT, {"action": "click", "selector_or_id": "#btn"}, pid="p-bact"),
            _prop(ActionType.OPEN_APP, "notepad", pid="p-open"),
            _prop(ActionType.WAIT, {"seconds": 1.0}, pid="p-wait"),
            _prop(ActionType.CLICK, {"x": 100, "y": 100}, target=_win(), pid="p-click"),
            _prop(ActionType.TYPE_TEXT, {"text": "hello"}, target=_win(), pid="p-type"),
        ]
        for prop in proposals:
            res = ex.execute(prop, approved=True, session_id="s1")
            assert res.ok is False, f"{prop.action_type} should abort cleanly"
            assert res.decision == "killed", f"{prop.action_type} decision={res.decision}"
            assert "abort" in (res.error or "").lower()

        assert launched == []
        assert win_ctrl_calls == []
        assert cdp_calls == []
        assert ptr.calls == []

        # Clearing abort event with a fresh turn Event allows execution again
        fresh_ev = threading.Event()
        ex.set_abort_event(fresh_ev)
        res_ok = ex.execute(_prop(ActionType.CLICK, {"x": 50, "y": 60}, target=_win(), pid="p-ok"), approved=True, session_id="s1")
        assert res_ok.ok is True
        assert len(ptr.calls) == 1

        # Per-call abort_event also aborts even when bound abort_event is unset
        per_call_ev = threading.Event()
        per_call_ev.set()
        res_per_call = ex.execute(
            _prop(ActionType.WINDOW_CONTROL, {"op": "maximize", "target": "notepad"}, pid="p-wc2"),
            approved=True,
            session_id="s1",
            abort_event=per_call_ev,
        )
        assert res_per_call.ok is False
        assert res_per_call.decision == "killed"
        assert win_ctrl_calls == []
    finally:
        store.close()


def test_executor_set_abort_event_terminates_running_shell_mid_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    released = threading.Event()
    instances: list[Any] = []

    class _BlockingShellSession:
        def __init__(self, **_kwargs: Any) -> None:
            self.killed = False
            self.runs = 0
            instances.append(self)

        def run(self, command: str, *, working_dir: str | None = None, timeout_s: float = 15.0):
            self.runs += 1
            if self.runs == 1:
                started.set()
                released.wait(5.0)
                return (1, "partial", "", False)
            return (0, "next-turn-ok", "", False)

        def kill_active(self) -> None:
            self.killed = True
            released.set()

    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _BlockingShellSession)

    ex, store, _ = _make_exec(tmp_path, use_persistent_shell=True)
    try:
        turn1_ev = threading.Event()
        ex.set_abort_event(turn1_ev)

        box: dict[str, Any] = {}
        t = threading.Thread(
            target=lambda: box.__setitem__(
                "res",
                ex.execute(
                    _prop(ActionType.RUN_SHELL_COMMAND, "Start-Sleep 5", working_dir=str(tmp_path), pid="p-block"),
                    approved=True,
                    session_id="s1",
                ),
            ),
            daemon=True,
        )
        t.start()
        assert started.wait(3.0)
        turn1_ev.set()
        t.join(5.0)
        assert not t.is_alive()
        assert instances and instances[0].killed is True
        assert box["res"].ok is False
        assert box["res"].decision == "killed"

        # Binding a fresh turn Event allows the next shell command to run cleanly (not poisoned!)
        turn2_ev = threading.Event()
        ex.set_abort_event(turn2_ev)
        res2 = ex.execute(
            _prop(ActionType.RUN_SHELL_COMMAND, "Write-Output ok", working_dir=str(tmp_path), pid="p-next"),
            approved=True,
            session_id="s1",
        )
        assert res2.ok is True
        assert res2.output == "next-turn-ok"
    finally:
        store.close()


def test_executor_read_screen_text_dispatch_respects_policy_and_privacy_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ActionExecutor.execute() handles ActionType.READ_SCREEN_TEXT with Policy + PrivacyGuard + Audit."""
    import ima.vision.capture as cap_mod
    from ima.models import CaptureResult
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (100, 100), (20, 20, 20)).save(buf, "PNG")
    cap = CaptureResult(
        window=_win(),
        image_bytes=buf.getvalue(),
        mime_type="image/png",
        width=100,
        height=100,
    )
    monkeypatch.setattr(cap_mod, "ocr_image_bytes", lambda _b: "Status: READY")

    ex, store, _ = _make_exec(tmp_path)
    try:
        prop = _prop(ActionType.READ_SCREEN_TEXT, {"max_chars": 500}, target=_win(), pid="p-rst-1")
        res = ex.execute(prop, approved=True, session_id="s1", capture=cap)
        assert res.ok is True
        assert "Status: READY" in res.output

        # Enable Privacy Shield -> ActionPolicy blocks READ_SCREEN_TEXT before OCR runs
        ex._policy._privacy.set_manual_shield(True)
        res_blk = ex.execute(prop, approved=True, session_id="s1", capture=cap)
        assert res_blk.ok is False
        assert res_blk.decision == "blocked_policy"
        assert "READY" not in (res_blk.output or "")
    finally:
        store.close()


def test_followup_capture_threads_som_overlay_and_cursor_other_windows_parity() -> None:
    """Follow-up capture messages honor som_overlay_enabled=False and include Cursor @(nx,ny) + Other windows."""
    import base64
    import io
    from PIL import Image
    from ima.controller.post_action_verify import verify_post_gui_action
    from ima.controller.prompt_helpers import _format_capture_user_message
    from ima.models import CaptureResult
    from ima.vision.ui_elements import UIElement, UIElementTable

    win = _win(hwnd=777, proc="outlook.exe", title="Inbox")
    win_rect = (0, 0, 800, 600)
    buf = io.BytesIO()
    img = Image.new("RGB", (800, 600), (40, 50, 60))
    img.save(buf, "WEBP")
    raw_webp = buf.getvalue()
    table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Reply", rect=(100, 100, 80, 30), compact_rect=(125, 167, 100, 50)),
        ],
        window_rect=win_rect,
    )
    cap = CaptureResult(
        window=win,
        image_bytes=raw_webp,
        mime_type="image/webp",
        width=800,
        height=600,
        window_rect=win_rect,
        ui_elements=table,
        native_image=img,
        cursor_pos=(140, 115),
        cursor_element_summary="#1 [Button] Reply",
        other_windows=["code.exe: main.py", "notepad.exe: notes.txt"],
    )

    msg = _format_capture_user_message(cap, "Clicked Reply", prompt_hint="Reply", som_overlay_enabled=False)
    txt = msg["content"][0]["text"]
    assert "Cursor: (140,115) @(175,192) over #1 [Button] Reply" in txt
    assert "Other windows: code.exe: main.py, notepad.exe: notes.txt" in txt
    sent_bytes = base64.b64decode(msg["content"][1]["image_url"]["url"].split(",", 1)[1])
    assert sent_bytes == raw_webp

    ver = verify_post_gui_action(
        exec_prop=_prop(ActionType.CLICK, {"x": 140, "y": 115, "element_name": "Reply"}, target=win),
        exec_data={"x": 140, "y": 115, "element_name": "Reply", "element_role": "Button"},
        out_txt='Clicked "Reply"',
        prev_cap=cap,
        new_cap=cap,
        prev_ui_table=table,
        last_ui_hwnd=win.hwnd,
        pixel_changed=True,
        global_mad=5.0,
        has_prior_screen=True,
        force_visual=True,
        prompt_hint="Reply",
        som_overlay_enabled=False,
    )
    assert ver.followup_message is not None
    ver_bytes = base64.b64decode(ver.followup_message["content"][1]["image_url"]["url"].split(",", 1)[1])
    assert ver_bytes == raw_webp
