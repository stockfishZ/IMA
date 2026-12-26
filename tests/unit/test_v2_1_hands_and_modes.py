"""Comprehensive unit and integration tests for IMA v2.1 hands, modes, and safety."""

from __future__ import annotations

import asyncio
import ctypes
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image
from PySide6.QtCore import Qt

from ima.actions.acting_lock import ActingLock, ActingLockBusyError
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor, _Win32Keyboard
from ima.actions.input_win32 import (
    IMA_EVENT_TAG,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    VK_CONTROL,
    VK_ESCAPE,
    VK_RETURN,
    VK_SHIFT,
    VK_TAB,
    SendInputError,
    Win32InputDriver,
    _INPUT,
    normalize_virtual_desktop,
    parse_hotkey_spec,
    utf16_key_units,
)
from ima.actions.policy import ActionPolicy
from ima.actions.takeover import TakeoverDetector
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.config import ImaSettings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionResult,
    ActionType,
    AssistantMode,
    AssistantReply,
    CaptureResult,
    GlassTheme,
    ImaState,
    PermissionTier,
    WindowInfo,
)
from ima.ui.guide_grammar import (
    AnnotationKind,
    parse_annotation_dict,
    parse_annotation_line,
)
from ima.ui.guide_overlay import (
    CURSOR_HOTSPOT_X,
    CURSOR_HOTSPOT_Y,
    GuideOverlay,
    _load_cursor_svg_asset,
)
from ima.vision.capture import ScreenCapturer
from ima.vision.change_gate import ChangeGate
from ima.vision.privacy_guard import PrivacyGuard


# ------------------------------------------------------------------- helpers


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
        "wake_chime_enabled": False,
        "agent_settle_ms": 0,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    base.update(overrides)
    return ImaSettings(**base)


def _make_win(hwnd: int = 4242, proc: str = "notepad.exe", title: str = "notes.txt") -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=proc, title=title, rect=(0, 0, 800, 600))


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


class _FakePointer:
    def __init__(self, *, raise_exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.raise_exc = raise_exc

    def _rec(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))
        if self.raise_exc is not None:
            raise self.raise_exc

    def move_to(self, x: int, y: int) -> None:
        self._rec("move_to", x, y)

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self._rec("click", x, y, button=button, clicks=clicks)

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event=None) -> None:  # noqa: ANN001
        self._rec("drag", x1, y1, x2, y2, button=button)

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self._rec("scroll", x, y, dx=dx, dy=dy)

    def type_text(self, text: str, *, abort_event=None) -> None:  # noqa: ANN001
        self._rec("type_text", text)

    def press_key(self, keys: str | list[str]) -> None:
        self._rec("press_key", keys)


class _FakeUia:
    def __init__(self, press_status: str = "uia_invoked", value_status: str = "uia_invoked") -> None:
        self.press_status = press_status
        self.value_status = value_status
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def press(self, hwnd: int | None, *, element_name: str = "", element_role: str = "", rect=None) -> str:  # noqa: ANN001
        self.calls.append(("press", {"hwnd": hwnd, "name": element_name, "role": element_role, "rect": rect}))
        return self.press_status

    def set_value(self, hwnd: int | None, value: str, *, element_name: str = "", element_role: str = "", rect=None) -> str:  # noqa: ANN001
        self.calls.append(
            ("set_value", {"hwnd": hwnd, "value": value, "name": element_name, "role": element_role, "rect": rect})
        )
        return self.value_status


class _ScriptedBackend:
    def __init__(self, rounds: list[list[dict[str, Any]]]) -> None:
        self._rounds = list(rounds)
        self.call_count = 0
        self.aborted = False

    async def stream_chat(self, messages, tools=None):  # noqa: ANN001
        idx = self.call_count
        self.call_count += 1
        events = self._rounds[idx] if idx < len(self._rounds) else [{"type": "delta", "content": "Done."}, {"type": "done"}]
        for ev in events:
            yield ev

    def abort(self) -> None:
        self.aborted = True

    async def aclose(self) -> None:
        pass


class _ScriptedRecorder:
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = list(payloads)
        self.calls = 0
        self.last_error = ""

    def record_until_silence(self, max_seconds: float = 12.0, cancel_event: threading.Event | None = None) -> bytes:
        idx = self.calls
        self.calls += 1
        if cancel_event is not None and cancel_event.is_set():
            return b""
        if idx < len(self._payloads):
            return self._payloads[idx]
        return b""


class _DummyTTSBackend:
    name = "dummy"

    def speak(self, text: str, stop_event: threading.Event) -> None:
        pass

    def stop(self) -> None:
        pass


def _make_executor(
    tmp_path: Path,
    *,
    pointer: Any = None,
    uia: Any = None,
    elevated_check_fn=None,  # noqa: ANN001
    window_at_point_fn=None,  # noqa: ANN001
    password_check_fn=None,  # noqa: ANN001
    own_window_fn=None,  # noqa: ANN001
    cursor_callback=None,  # noqa: ANN001
    policy_overrides: dict[str, Any] | None = None,
) -> tuple[ActionExecutor, MemoryStore, ActionPolicy]:
    settings = _make_settings(tmp_path)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy, **(policy_overrides or {}))
    win = _make_win()
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer or _FakePointer(),
        uia_backend=uia or _FakeUia(),
        elevated_check_fn=elevated_check_fn or (lambda _h: False),
        window_at_point_fn=window_at_point_fn or (lambda _x, _y: 4242),
        password_check_fn=password_check_fn or (lambda _x, _y: False),
        own_window_fn=own_window_fn or (lambda _h: False),
        cursor_callback=cursor_callback,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    return executor, store, policy


def _build_controller(
    qtbot,
    tmp_path: Path,
    *,
    gateway_client: Any,
    executor: ActionExecutor | None = None,
    recorder: Any = None,
    frame_color_box: dict[str, tuple[int, int, int]] | None = None,
    settings_overrides: dict[str, Any] | None = None,
) -> tuple[ImaController, MemoryStore]:
    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=settings.auto_approve_copy,
        auto_approve_allowlisted_apps=settings.auto_approve_allowlisted_apps,
        agent_tier1_auto=settings.agent_tier1_auto,
    )
    color_box = frame_color_box if frame_color_box is not None else {"color": (32, 64, 128)}
    win = _make_win()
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
        pointer_backend=_FakePointer(),
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 4242,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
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
        gateway_client=gateway_client,
        recorder=recorder,
        tts=tts,
        wake_word=wake,
        change_gate=ChangeGate(),
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, store


def _audit_rows(store: MemoryStore, session_id: str = "default") -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT tier, action_type, decision, result_status FROM audit_log WHERE session_id = ? ORDER BY rowid",
        (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------ 1. input_win32


def test_input_struct_size_is_40_bytes() -> None:
    assert ctypes.sizeof(_INPUT) == 40


def test_normalize_virtual_desktop_negative_origin() -> None:
    assert normalize_virtual_desktop(-1920, -1080, -1920, -1080, 3840, 2160) == (0, 0)
    assert normalize_virtual_desktop(1919, 1079, -1920, -1080, 3840, 2160) == (65535, 65535)
    nx, ny = normalize_virtual_desktop(0, 0, -1920, -1080, 3840, 2160)
    assert 32700 <= nx <= 32850
    assert 32700 <= ny <= 32850
    # Out-of-bounds clamped to [0, 65535]
    assert normalize_virtual_desktop(-5000, 99999, -1920, -1080, 3840, 2160) == (0, 65535)


def test_parse_hotkey_spec_and_errors() -> None:
    assert parse_hotkey_spec("Ctrl+Shift+A") == [(VK_CONTROL, False), (VK_SHIFT, False), (ord("A"), False)]
    assert parse_hotkey_spec("Alt+F4") == [(0x12, False), (0x73, False)]
    assert parse_hotkey_spec(["win", "tab"]) == [(0x5B, True), (VK_TAB, False)]
    assert parse_hotkey_spec("Ctrl++") == [(VK_CONTROL, False), (0xBB, False)]

    for bad in ("", "   ", "Ctrl+", "Ctrl+NonExistentKey"):
        with pytest.raises(ValueError):
            parse_hotkey_spec(bad)


def test_utf16_key_units_surrogates_and_control_chars() -> None:
    units = utf16_key_units("a\r\n\tb\nc\rd😀")
    assert units == [
        ("a", None),
        ("\n", VK_RETURN),
        ("\t", VK_TAB),
        ("b", None),
        ("\n", VK_RETURN),
        ("c", None),
        ("\n", VK_RETURN),
        ("d", None),
        ("😀", None),
    ]


def test_send_input_error_uipi_flag() -> None:
    err_zero = SendInputError(sent=0, expected=2, last_error=5)
    assert err_zero.likely_uipi is True
    assert "UIPI" in str(err_zero)

    err_partial = SendInputError(sent=1, expected=2, last_error=0)
    assert err_partial.likely_uipi is False

    err_forced = SendInputError(sent=1, expected=2, last_error=5, likely_uipi=True)
    assert err_forced.likely_uipi is True


def test_driver_drag_abort_rollback_and_finally_release() -> None:
    sent_batches: list[list[_INPUT]] = []
    abort_ev = threading.Event()

    def fake_send(inputs: list[_INPUT]) -> int:
        sent_batches.append(list(inputs))
        if len(sent_batches) == 4:
            # Abort mid-drag after step 2
            abort_ev.set()
        return len(inputs)

    drv = Win32InputDriver(
        send_input_fn=fake_send,
        virtual_bounds_fn=lambda: (0, 0, 1000, 1000),
        sleep_fn=lambda _s: None,
    )
    ok = drv.drag(100, 200, 800, 600, steps=4, abort_event=abort_ev)
    assert ok is False
    # Expect: move(start), LEFTDOWN, move(step1), move(step2), move(rollback start), LEFTUP
    assert sent_batches[1][0].union.mi.dwFlags == MOUSEEVENTF_LEFTDOWN
    assert sent_batches[-1][0].union.mi.dwFlags == MOUSEEVENTF_LEFTUP
    rollback = sent_batches[-2][0].union.mi
    start = sent_batches[0][0].union.mi
    assert (rollback.dx, rollback.dy) == (start.dx, start.dy)

    # Exception mid-drag still releases button in finally
    sent_exc: list[list[_INPUT]] = []

    def flaky_send(inputs: list[_INPUT]) -> int:
        sent_exc.append(list(inputs))
        if len(sent_exc) == 3:
            raise RuntimeError("mid-drag boom")
        return len(inputs)

    drv2 = Win32InputDriver(
        send_input_fn=flaky_send,
        virtual_bounds_fn=lambda: (0, 0, 1000, 1000),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(RuntimeError, match="mid-drag boom"):
        drv2.drag(10, 20, 300, 400, steps=3)
    assert sent_exc[-1][0].union.mi.dwFlags == MOUSEEVENTF_LEFTUP


def test_driver_type_text_one_unit_per_call_abort_and_focus_drift() -> None:
    calls: list[list[_INPUT]] = []
    drv = Win32InputDriver(
        send_input_fn=lambda inp: (calls.append(list(inp)), len(inp))[1],
        sleep_fn=lambda _s: None,
    )
    sent = drv.type_text("A😀\n")
    assert sent == 3
    assert len(calls) == 3
    # Emoji surrogate pair: 2 down + 2 up = 4 events in ONE SendInput call
    emoji_ev = calls[1]
    assert len(emoji_ev) == 4
    assert emoji_ev[0].union.ki.dwFlags & KEYEVENTF_UNICODE
    assert emoji_ev[2].union.ki.dwFlags & KEYEVENTF_KEYUP
    # All stamped with IMA_EVENT_TAG
    assert all(ev.union.ki.dwExtraInfo == IMA_EVENT_TAG for batch in calls for ev in batch)
    assert calls[2][0].union.ki.wVk == VK_RETURN

    # Abort before second char
    abort_ev = threading.Event()
    abort_calls: list[list[_INPUT]] = []

    def abort_send(inp: list[_INPUT]) -> int:
        abort_calls.append(list(inp))
        abort_ev.set()
        return len(inp)

    drv_abort = Win32InputDriver(send_input_fn=abort_send, sleep_fn=lambda _s: None)
    assert drv_abort.type_text("Hello", abort_event=abort_ev) == 1
    assert len(abort_calls) == 1

    # Focus drift stops typing immediately
    fg_seq = iter([100, 100, 200])
    drift_calls: list[list[_INPUT]] = []
    drv_drift = Win32InputDriver(
        send_input_fn=lambda inp: (drift_calls.append(list(inp)), len(inp))[1],
        foreground_fn=lambda: next(fg_seq),
        sleep_fn=lambda _s: None,
    )
    assert drv_drift.type_text("abc", expected_hwnd=100) == 2
    assert len(drift_calls) == 2


def test_driver_press_hotkey_reverse_finally_release() -> None:
    events: list[tuple[int, bool]] = []

    def record_send(inputs: list[_INPUT]) -> int:
        for ev in inputs:
            ki = ev.union.ki
            events.append((int(ki.wVk), bool(ki.dwFlags & KEYEVENTF_KEYUP)))
        if inputs[0].union.ki.wVk == ord("C"):
            raise SendInputError(sent=0, expected=len(inputs), last_error=5, likely_uipi=True)
        return len(inputs)

    drv = Win32InputDriver(send_input_fn=record_send, sleep_fn=lambda _s: None)
    with pytest.raises(SendInputError) as exc_info:
        drv.press_hotkey("Ctrl+Shift+C")
    assert exc_info.value.likely_uipi is True
    # Modifiers pressed Ctrl -> Shift, then released Shift -> Ctrl in reverse order
    assert events == [
        (VK_CONTROL, False),
        (VK_SHIFT, False),
        (ord("C"), False),
        (ord("C"), True),
        (VK_SHIFT, True),
        (VK_CONTROL, True),
    ]


# ------------------------------------------------------------ 2. acting_lock


def test_acting_lock_acquire_contention_release_and_context_manager(tmp_path: Path) -> None:
    lock_path = tmp_path / "acting.lock"
    lock_a = ActingLock(lock_path)
    lock_b = ActingLock(lock_path)

    assert lock_a.acquire() is True
    assert lock_a.is_held is True
    assert lock_b.acquire() is False
    with pytest.raises(ActingLockBusyError):
        lock_b.try_acquire()

    lock_a.release()
    lock_a.release()  # idempotent
    assert lock_a.is_held is False

    with lock_b:
        assert lock_b.is_held is True
        assert lock_a.acquire() is False
    assert lock_b.is_held is False

    assert lock_a.acquire() is True
    lock_a.release()


# ------------------------------------------------------------ 3. takeover


def test_takeover_detector_esc_motion_tags_and_disarm() -> None:
    det = TakeoverDetector(esc_window_s=1.0, motion_events=3, motion_window_s=0.25, motion_jitter_px=3)

    # Tagged synthetic events are always ignored
    assert det.on_key_event(VK_ESCAPE, is_down=True, extra_info=IMA_EVENT_TAG, now=0.0) is None
    assert det.on_key_event(ord("A"), is_down=True, extra_info=IMA_EVENT_TAG, now=0.1) is None
    assert det.on_mouse_move(10, 10, extra_info=IMA_EVENT_TAG, now=0.1) is None
    assert det.on_mouse_button(extra_info=IMA_EVENT_TAG, now=0.1) is None

    # Esc auto-repeat while held must NOT fire kill_esc
    assert det.on_key_event(VK_ESCAPE, is_down=True, now=1.0) is None
    assert det.on_key_event(VK_ESCAPE, is_down=True, now=1.1) is None
    assert det.on_key_event(VK_ESCAPE, is_down=False, now=1.2) is None
    # Second tap within 1s fires kill_esc
    assert det.on_key_event(VK_ESCAPE, is_down=True, now=1.6) == "kill_esc"
    assert det.on_key_event(VK_ESCAPE, is_down=False, now=1.7) is None

    # Second tap outside 1s window does NOT fire
    assert det.on_key_event(VK_ESCAPE, is_down=True, now=3.0) is None
    assert det.on_key_event(VK_ESCAPE, is_down=False, now=3.1) is None
    assert det.on_key_event(VK_ESCAPE, is_down=True, now=4.5) is None
    assert det.on_key_event(VK_ESCAPE, is_down=False, now=4.6) is None

    # Jitter <= 3px ignored; 3 moves > 3px within 0.25s triggers takeover
    assert det.on_mouse_move(100, 100, now=5.00) is None
    assert det.on_mouse_move(102, 101, now=5.02) is None  # jitter
    assert det.on_mouse_move(103, 100, now=5.04) is None  # jitter
    assert det.on_mouse_move(120, 100, now=5.06) is None
    assert det.on_mouse_move(140, 100, now=5.12) == "human_takeover_motion"

    # Motion spread past window does not fire
    assert det.on_mouse_move(200, 100, now=6.00) is None
    assert det.on_mouse_move(220, 100, now=6.20) is None
    assert det.on_mouse_move(240, 100, now=6.40) is None

    # Untagged key & click trigger takeover
    assert det.on_key_event(ord("X"), is_down=True, now=7.0) == "human_takeover_key"
    assert det.on_mouse_button(now=7.1) == "human_takeover_click"

    # Reset and disarm clear state and suppress events
    det.reset()
    det.set_armed(False)
    assert det.armed is False
    assert det.on_key_event(ord("Y"), is_down=True, now=8.0) is None
    assert det.on_mouse_button(now=8.1) is None
    assert det.on_mouse_move(500, 500, now=8.2) is None


# ------------------------------------------------------------ 4. policy


def test_policy_gui_tiers_auto_opt_out_tier2_and_tier3(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    policy_auto = ActionPolicy(settings, agent_tier1_auto=True)
    policy_manual = ActionPolicy(settings, agent_tier1_auto=False)
    win = _make_win()

    # Tier-1 auto default
    click_prop = ActionProposal(
        id="p1",
        action_type=ActionType.CLICK,
        tier=PermissionTier.READ_ONLY,
        payload=json.dumps({"x": 100, "y": 100, "element_name": "Settings"}),
        label="Click Settings",
        target_window=win,
    )
    dec_auto = policy_auto.evaluate(click_prop)
    assert dec_auto.allowed is True
    assert dec_auto.tier == PermissionTier.LOW_IMPACT
    assert dec_auto.requires_approval is False

    # Opt-out
    dec_manual = policy_manual.evaluate(click_prop)
    assert dec_manual.allowed is True
    assert dec_manual.tier == PermissionTier.LOW_IMPACT
    assert dec_manual.requires_approval is True

    # Tier-2 actions
    for prop in (
        ActionProposal(
            id="t2-type",
            action_type=ActionType.TYPE_TEXT,
            tier=PermissionTier.READ_ONLY,
            payload=json.dumps({"text": "hello"}),
            label="Type text",
            target_window=win,
        ),
        ActionProposal(
            id="t2-set",
            action_type=ActionType.UI_SET_VALUE,
            tier=PermissionTier.READ_ONLY,
            payload=json.dumps({"value": "hello", "element_name": "Search"}),
            label="Set search",
            target_window=win,
        ),
        *[
            ActionProposal(
                id=f"t2-risky-{lbl}",
                action_type=ActionType.CLICK,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 10, "y": 10, "element_name": lbl}),
                label=f"Click {lbl}",
                target_window=win,
            )
            for lbl in ("Send", "Delete", "Buy", "Pay")
        ],
        *[
            ActionProposal(
                id=f"t2-key-{k}",
                action_type=ActionType.PRESS_KEY,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"keys": k}),
                label=f"Press {k}",
                target_window=win,
            )
            for k in ("Alt+F4", "Ctrl+V", "Enter")
        ],
        ActionProposal(
            id="t2-term",
            action_type=ActionType.CLICK,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"x": 10, "y": 10, "element_name": "Tab"}),
            label="Click tab",
            target_window=_make_win(proc="powershell.exe", title="Windows PowerShell"),
        ),
    ):
        d = policy_auto.evaluate(prop)
        assert d.allowed is True, prop.id
        assert d.tier == PermissionTier.STATE_CHANGING, prop.id
        assert d.requires_approval is True, prop.id

    # Tier-3 hard blocks
    for prop in (
        ActionProposal(
            id="t3-taskmgr",
            action_type=ActionType.CLICK,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"x": 10, "y": 10}),
            label="Click taskmgr",
            target_window=_make_win(proc="taskmgr.exe", title="Task Manager"),
        ),
        ActionProposal(
            id="t3-regedit",
            action_type=ActionType.CLICK,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"x": 10, "y": 10}),
            label="Click regedit",
            target_window=_make_win(proc="regedit.exe", title="Registry Editor"),
        ),
        ActionProposal(
            id="t3-elevated",
            action_type=ActionType.CLICK,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"x": 10, "y": 10, "target_elevated": True}),
            label="Click elevated",
            target_window=win,
        ),
        ActionProposal(
            id="t3-password",
            action_type=ActionType.TYPE_TEXT,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"text": "secret", "is_password": True}),
            label="Type password",
            target_window=win,
        ),
        ActionProposal(
            id="t3-term-shell",
            action_type=ActionType.TYPE_TEXT,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"text": r"reg add HKLM\Software\Bad /v X /d 1"}),
            label="Type shell",
            target_window=_make_win(proc="powershell.exe", title="PowerShell"),
        ),
    ):
        d = policy_auto.evaluate(prop)
        assert d.allowed is False, prop.id
        assert d.tier == PermissionTier.HARD_BLOCKED, prop.id
        assert d.requires_approval is False, prop.id


# ------------------------------------------------------------ 5. executor


def test_executor_win32_sendinput_short_write_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ima.actions.executor as exec_mod

    fake_user32 = MagicMock()
    fake_user32.SendInput.return_value = 0
    monkeypatch.setattr(exec_mod, "_user32_exec", lambda: fake_user32)
    monkeypatch.setattr(exec_mod.sys, "platform", "win32")
    kb = _Win32Keyboard()
    with pytest.raises(RuntimeError, match="SendInput sent 0/4"):
        kb.send_ctrl_v()

    # Pointer SendInputError (non-UIPI partial write) caught cleanly
    ptr = _FakePointer(raise_exc=SendInputError(sent=1, expected=2, last_error=0, likely_uipi=False))
    executor, store, _ = _make_executor(tmp_path, pointer=ptr)
    try:
        res = executor.execute(
            ActionProposal(
                id="short-write",
                action_type=ActionType.CLICK,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 50, "y": 60}),
                label="Click ok",
                target_window=_make_win(),
            ),
            approved=True,
        )
        assert res.ok is False
        assert res.decision == "input_failed"
        rows = _audit_rows(store)
        assert rows[-1]["result_status"] == "input_failed"
        assert rows[-1]["decision"] == "approved"
    finally:
        store.close()


def test_executor_uia_paths_guards_uipi_and_sqlite_audit_check(tmp_path: Path) -> None:
    win = _make_win()

    # 1. UIA-first uia_invoked (pointer not called)
    ptr, uia = _FakePointer(), _FakeUia(press_status="uia_invoked")
    ex, store, _ = _make_executor(tmp_path / "c1", pointer=ptr, uia=uia)
    try:
        res = ex.execute(
            ActionProposal(
                id="u1",
                action_type=ActionType.UI_PRESS,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 100, "y": 100, "rect": [80, 80, 40, 40], "element_name": "OK"}),
                label="Press OK",
                target_window=win,
            ),
            approved=True,
        )
        assert res.ok is True
        assert ptr.calls == []
        assert _audit_rows(store)[-1]["result_status"] == "uia_invoked"
    finally:
        store.close()

    # 2. unsupported_pattern falls back to SendInput click
    ptr, uia = _FakePointer(), _FakeUia(press_status="unsupported_pattern")
    ex, store, _ = _make_executor(tmp_path / "c2", pointer=ptr, uia=uia)
    try:
        res = ex.execute(
            ActionProposal(
                id="u2",
                action_type=ActionType.UI_PRESS,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 120, "y": 140, "rect": [100, 120, 40, 40], "element_name": "Tile"}),
                label="Press Tile",
                target_window=win,
            ),
            approved=True,
        )
        assert res.ok is True
        assert ptr.calls and ptr.calls[0][0] == "click"
        assert _audit_rows(store)[-1]["decision"] == "approved"
    finally:
        store.close()

    # 3. stale & blocked_password must NOT fall back to pointer click
    for status, expected_audit in (("stale", "cancelled"), ("blocked_password", "blocked_privacy")):
        ptr, uia = _FakePointer(), _FakeUia(press_status=status)
        ex, store, _ = _make_executor(tmp_path / f"c-{status}", pointer=ptr, uia=uia)
        try:
            res = ex.execute(
                ActionProposal(
                    id=f"u-{status}",
                    action_type=ActionType.UI_PRESS,
                    tier=PermissionTier.LOW_IMPACT,
                    payload=json.dumps({"x": 100, "y": 100, "rect": [80, 80, 40, 40], "element_name": "Btn"}),
                    label="Press Btn",
                    target_window=win,
                ),
                approved=True,
            )
            assert res.ok is False
            assert res.decision == status
            assert ptr.calls == []
            row = _audit_rows(store)[-1]
            assert row["decision"] == expected_audit
            assert row["result_status"] == status
        finally:
            store.close()

    # 4. blocked_uipi pre-flight check
    ex, store, _ = _make_executor(tmp_path / "c-uipi", elevated_check_fn=lambda _h: True)
    try:
        res = ex.execute(
            ActionProposal(
                id="g-uipi",
                action_type=ActionType.CLICK,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 100, "y": 100}),
                label="Click admin",
                target_window=win,
            ),
            approved=True,
        )
        assert res.ok is False and res.decision == "blocked_uipi"
        assert _audit_rows(store)[-1] == {
            "tier": int(PermissionTier.HARD_BLOCKED),
            "action_type": "click",
            "decision": "blocked_policy",
            "result_status": "blocked_uipi",
        }
    finally:
        store.close()

    # 5. blocked_self_hit check
    ex, store, _ = _make_executor(
        tmp_path / "c-self",
        window_at_point_fn=lambda _x, _y: 9999,
        own_window_fn=lambda h: h == 9999,
    )
    try:
        res = ex.execute(
            ActionProposal(
                id="g-self",
                action_type=ActionType.CLICK,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 100, "y": 100}),
                label="Click self",
                target_window=win,
            ),
            approved=True,
        )
        assert res.ok is False and res.decision == "blocked_self_hit"
        row = _audit_rows(store)[-1]
        assert row["decision"] == "cancelled"
        assert row["result_status"] == "blocked_self_hit"
    finally:
        store.close()

    # 6. SendInputError(likely_uipi=True) mapped to blocked_uipi + SQLite CHECK-safe audit
    ptr = _FakePointer(raise_exc=SendInputError(sent=0, expected=2, last_error=5, likely_uipi=True))
    ex, store, _ = _make_executor(tmp_path / "c-senduipi", pointer=ptr)
    try:
        res = ex.execute(
            ActionProposal(
                id="g-senduipi",
                action_type=ActionType.CLICK,
                tier=PermissionTier.LOW_IMPACT,
                payload=json.dumps({"x": 50, "y": 50}),
                label="Click blocked",
                target_window=win,
            ),
            approved=True,
        )
        assert res.ok is False and res.decision == "blocked_uipi"
        row = _audit_rows(store)[-1]
        assert row["decision"] == "blocked_policy"
        assert row["result_status"] == "blocked_uipi"
    finally:
        store.close()


# ------------------------------------------------------------ 6. guide_grammar


def test_guide_grammar_preserves_negative_multimonitor_pixel_coords() -> None:
    pt = parse_annotation_dict({"type": "point", "x": -1200, "y": -300, "label": "Left mon"}, space="pixels")
    assert pt is not None
    assert (pt.x, pt.y) == (-1200.0, -300.0)

    box = parse_annotation_dict({"type": "box", "x": -1500, "y": -200, "w": 300, "h": 150}, space="pixels")
    assert box is not None
    assert (box.x, box.y, box.w, box.h) == (-1500.0, -200.0, 300.0, 150.0)

    arrow = parse_annotation_line("arrow -800 -100 -400 -50", space="pixels")
    assert arrow is not None
    assert arrow.kind == AnnotationKind.ARROW
    assert (arrow.x1, arrow.y1, arrow.x2, arrow.y2) == (-800.0, -100.0, -400.0, -50.0)

    circ = parse_annotation_dict({"type": "circle", "x": -500, "y": -50, "r": 24}, space="pixels")
    assert circ is not None and (circ.x, circ.y, circ.r) == (-500.0, -50.0, 24.0)


# ------------------------------------------------------------ 7. GuideOverlay


def test_guide_overlay_cloud_cursor_theme_and_idle_timer_stop(qtbot) -> None:
    svg_path = Path(__file__).resolve().parents[2] / "design" / "assets" / "cursor_blob.svg"
    loaded = _load_cursor_svg_asset(str(svg_path.resolve()))
    assert loaded is not None
    raw_bytes, hx, hy = loaded
    assert abs(hx - CURSOR_HOTSPOT_X) < 0.01
    assert abs(hy - CURSOR_HOTSPOT_Y) < 0.01
    assert b"#2563EB" in raw_bytes

    overlay = GuideOverlay(theme=GlassTheme.DARK)
    overlay._reduced_motion = False  # noqa: SLF001
    qtbot.addWidget(overlay)

    overlay.move_cursor(200, 200, clicking=False, label="Clicking OK")
    assert overlay._cursor_visible is True  # noqa: SLF001
    assert overlay._cursor_label == "Clicking OK"  # noqa: SLF001

    overlay.move_cursor_physical(400, 300, clicking=True, label="Clicking Apply")
    assert overlay._anim_timer.isActive() is True  # noqa: SLF001

    overlay.show_click_ripple(260, 220)
    assert len(overlay._ripples) >= 1  # noqa: SLF001

    overlay.set_theme(GlassTheme.LIGHT)
    assert overlay.theme == GlassTheme.LIGHT
    overlay.set_theme(GlassTheme.DARK)
    assert overlay.theme == GlassTheme.DARK

    # Advance animation past glide + ripple + fade durations so timer stops cleanly
    overlay.hide_cursor()
    qtbot.waitUntil(lambda: not overlay._anim_timer.isActive(), timeout=2000)
    assert overlay._cursor_visible is False  # noqa: SLF001
    overlay.clear()


# ------------------------------------------------------------ 8. ImaController


async def test_controller_mode_switches_ui_tray_and_voice(qtbot, tmp_path: Path) -> None:
    backend = _ScriptedBackend([])
    controller, store = _build_controller(qtbot, tmp_path, gateway_client=backend)
    try:
        assert controller.assistant_mode == AssistantMode.BUDDY

        # UI toggle
        controller.hud.mode_btn.click()
        assert controller.assistant_mode == AssistantMode.WORK
        assert controller.hud.assistant_mode == "work"
        assert controller.hud.mode_btn.text() == "Work"

        # Tray toggle signal
        controller.tray.mode_toggle_requested.emit("buddy")
        assert controller.assistant_mode == AssistantMode.BUDDY
        assert controller.hud.mode_btn.text() == "Buddy"

        # Local voice/text commands
        r_work = await controller.submit_prompt("work mode")
        assert r_work is not None and controller.assistant_mode == AssistantMode.WORK
        r_buddy = await controller.submit_prompt("buddy mode")
        assert r_buddy is not None and controller.assistant_mode == AssistantMode.BUDDY
    finally:
        await controller.aclose()
        store.close()


async def test_controller_work_mode_loop_cursor_noop_halt_and_uipi_fallback(qtbot, tmp_path: Path) -> None:
    cursor_events: list[tuple[int, int, bool, str]] = []
    # 3 identical click rounds with unchanged frame color -> stops after 3 identical no-ops
    same_click = [
        {
            "type": "tool_call",
            "id": "tc-1",
            "name": "click",
            "arguments": {"x": 200, "y": 150, "element_name": "Startup apps"},
        },
        {"type": "done"},
    ]
    backend = _ScriptedBackend([same_click, same_click, same_click, same_click])
    executor, store, _ = _make_executor(
        tmp_path / "noop",
        cursor_callback=lambda x, y, clicking, lbl: cursor_events.append((x, y, clicking, lbl)),
    )
    work_steps: list[tuple[str, bool]] = []
    controller, ctrl_store = _build_controller(
        qtbot,
        tmp_path / "noop_ctrl",
        gateway_client=backend,
        executor=executor,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 6},
    )
    orig_show_work_step = controller.hud.show_work_step

    def spy_show_work_step(text: str, *, done: bool = False, anchor_center=None) -> None:  # noqa: ANN001
        work_steps.append((text, done))
        orig_show_work_step(text, done=done, anchor_center=anchor_center)

    controller.hud.show_work_step = spy_show_work_step  # type: ignore[method-assign]
    try:
        reply = await controller.submit_prompt("turn on startup apps", capture_screen=True)
        assert reply is not None
        assert "didn't change" in reply.text
        assert controller.hud.is_chat_mode() is False
        assert any("Clicking Startup apps" in s[0] for s in work_steps)
        assert any("didn't change" in s[0] and s[1] is True for s in work_steps)
        assert cursor_events and cursor_events[0][:2] == (200, 150)
        assert backend.call_count == 3
    finally:
        await controller.aclose()
        ctrl_store.close()
        store.close()

    # UIPI fallback highlights on GuideOverlay instead of retrying
    uipi_backend = _ScriptedBackend([same_click, same_click])
    uipi_exec, uipi_store, _ = _make_executor(
        tmp_path / "uipi",
        elevated_check_fn=lambda _h: True,
    )
    uipi_ctrl, uipi_ctrl_store = _build_controller(
        qtbot,
        tmp_path / "uipi_ctrl",
        gateway_client=uipi_backend,
        executor=uipi_exec,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 5},
    )
    try:
        reply = await uipi_ctrl.submit_prompt("click elevated button", capture_screen=True)
        assert reply is not None
        assert "elevated" in reply.text.lower()
        assert "pointing instead" in reply.text.lower()
        assert uipi_backend.call_count == 1
        assert len(uipi_ctrl.guide_overlay.annotations) >= 1
        assert "elevated" in uipi_ctrl.guide_overlay.annotations[0].label.lower()
    finally:
        await uipi_ctrl.aclose()
        uipi_ctrl_store.close()
        uipi_store.close()


async def test_controller_takeover_signal_pauses_and_cancels_live_mic(qtbot, tmp_path: Path) -> None:
    backend = _ScriptedBackend([])
    controller, store = _build_controller(qtbot, tmp_path, gateway_client=backend)
    try:
        controller.set_live_mic(True, start_turn=False)
        assert controller.hud.live_mic_active is True

        controller._takeover_signal.emit("human_takeover_motion")  # noqa: SLF001
        qtbot.waitUntil(lambda: controller.hud.live_mic_active is False, timeout=1000)
        assert controller._live_mic_active is False  # noqa: SLF001
        assert "Paused" in controller.hud.transcript_label.text()
        assert controller.orb.state == ImaState.IDLE
    finally:
        await controller.aclose()
        store.close()


async def test_controller_continuous_live_mic_loops_and_stops(qtbot, tmp_path: Path) -> None:
    backend = _ScriptedBackend([
        [{"type": "delta", "content": "Answer one."}, {"type": "done"}],
        [{"type": "delta", "content": "Answer two."}, {"type": "done"}],
    ])
    recorder = _ScriptedRecorder([b"wav1", b"wav2", b"wav3"])
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        recorder=recorder,
    )
    transcripts = iter(["what is ohm's law", "i'm done"])

    async def fake_transcribe(_wav: bytes, *, skip_local: bool = False) -> str:
        return next(transcripts)

    controller._transcribe_voice = fake_transcribe  # type: ignore[method-assign]  # noqa: SLF001
    try:
        controller.set_live_mic(True, start_turn=False)
        await controller.handle_voice_turn(source="live_mic")
        assert controller.hud.live_mic_active is True

        # Auto-loop launches second turn, which transcribes "i'm done" and stops live mic
        deadline = time.monotonic() + 3.0
        while not (recorder.calls >= 2 and not controller.hud.live_mic_active):
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Continuous live mic loop did not stop (calls={recorder.calls}, active={controller.hud.live_mic_active})"
                )
            await asyncio.sleep(0.02)
        assert controller._live_mic_active is False  # noqa: SLF001

        # Clicking hud.pill_mic_btn also stops live mic immediately
        controller.set_live_mic(True, start_turn=False)
        assert controller.hud.live_mic_active is True
        controller.hud.pill_mic_btn.click()
        assert controller.hud.live_mic_active is False
        assert controller._live_mic_active is False  # noqa: SLF001
    finally:
        await controller.aclose()
        store.close()


# ------------------------------------ 9. Work Mode click accuracy & live mic


def _invert_window_box_to_crop_box(
    target_norm: tuple[float, float, float, float],
    crop_rect: tuple[int, int, int, int],
    image_size: tuple[int, int],
) -> list[int]:
    w, h = float(image_size[0]), float(image_size[1])
    x0, y0, x1, y1 = crop_rect
    cw, ch = float(x1 - x0), float(y1 - y0)
    ty0, tx0, ty1, tx1 = target_norm
    return [
        round((ty0 / 1000.0 * h - y0) / ch * 1000.0),
        round((tx0 / 1000.0 * w - x0) / cw * 1000.0),
        round((ty1 / 1000.0 * h - y0) / ch * 1000.0),
        round((tx1 / 1000.0 * w - x0) / cw * 1000.0),
    ]


class _RefineAwareBackend:
    """Scripted backend that separates normal tool rounds from tool-less refine calls."""

    def __init__(self, rounds: list[list[dict[str, Any]]], refine_reply_fn) -> None:  # noqa: ANN001
        self._rounds = list(rounds)
        self._refine_reply_fn = refine_reply_fn
        self.round_calls = 0
        self.refine_calls = 0
        self.seen_tools: list[list[str] | None] = []
        self.seen_messages: list[list[dict[str, Any]]] = []
        self.refine_prompts: list[str] = []
        self.aborted = False

    async def stream_chat(self, messages, tools=None):  # noqa: ANN001
        if tools is None and len(messages) == 1 and isinstance(messages[0].get("content"), list):
            first_txt = str(messages[0]["content"][0].get("text") or "")
            if "cropped, zoomed screenshot" in first_txt or "FULL window screenshot" in first_txt:
                self.refine_calls += 1
                self.refine_prompts.append(first_txt)
                reply = self._refine_reply_fn(first_txt)
                yield {"type": "delta", "content": reply}
                yield {"type": "done"}
                return
        idx = self.round_calls
        self.round_calls += 1
        self.seen_messages.append(list(messages))
        self.seen_tools.append(
            [str(t.get("function", {}).get("name") or "") for t in tools] if tools is not None else None
        )
        events = (
            self._rounds[idx]
            if idx < len(self._rounds)
            else [{"type": "delta", "content": "Done."}, {"type": "done"}]
        )
        for ev in events:
            yield ev

    def abort(self) -> None:
        self.aborted = True

    async def aclose(self) -> None:
        pass


async def test_work_mode_refines_raw_point_click_to_exact_c2_center(qtbot, tmp_path: Path) -> None:
    from ima.vision.grounding_refine import box_around_point, compute_refine_crop

    win = WindowInfo(hwnd=5150, process_name="ltspice.exe", title="Draft1.asc", rect=(0, 0, 1920, 1020))
    orig_pt = [385, 617]  # raw miss (~(1185, 393))
    seed_box = box_around_point(orig_pt, half=28.0)
    assert seed_box is not None
    crop_rect = compute_refine_crop(seed_box, (1920, 1020))
    refined_norm = (355.0, 634.0, 383.0, 641.0)
    crop_reply = json.dumps({"box_2d": _invert_window_box_to_crop_box(refined_norm, crop_rect, (1920, 1020))})

    backend = _RefineAwareBackend(
        rounds=[
            [
                {
                    "type": "tool_call",
                    "id": "tc-c2",
                    "name": "click",
                    "arguments": {"point_2d": orig_pt, "label": "C2 capacitor body"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Clicked C2."}, {"type": "done"}],
        ],
        refine_reply_fn=lambda _txt: crop_reply,
    )
    pointer = _FakePointer()
    settings = _make_settings(tmp_path, assistant_mode="work", guide_refine_enabled=True, agent_max_steps=4)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy, agent_tier1_auto=True)
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (1920, 1020), color=(240, 240, 240)),
        max_edge=1280,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 5150,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    wake = WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey())
    tts = LocalTTS(enabled=False, backends=[_DummyTTSBackend()])
    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=backend,
        tts=tts,
        wake_word=wake,
        change_gate=ChangeGate(),
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    try:
        cap = capturer.capture_foreground(save=False, max_edge=1920)
        assert cap.width == 1920 and cap.height == 1020
        reply = await controller.submit_prompt("click C2", capture=cap)
        assert reply is not None
        assert backend.refine_calls == 1
        assert pointer.calls and pointer.calls[0][0] == "click"
        click_xy = pointer.calls[0][1]
        assert click_xy == (1224, 376)
        assert click_xy != (1185, 393)
    finally:
        await controller.aclose()
        store.close()


async def test_work_mode_skips_refine_for_element_id_zoom_relative_and_empty_canvas(
    qtbot,
    tmp_path: Path,
) -> None:
    from ima.vision.ui_elements import UIElement, UIElementTable

    win = WindowInfo(hwnd=6160, process_name="ltspice.exe", title="Draft2.asc", rect=(0, 0, 1000, 1000))
    table = UIElementTable(
        elements=[UIElement(id="#29", role="Button", name="Run", rect=(100, 20, 60, 30))],
    )
    backend = _RefineAwareBackend(
        rounds=[
            [
                {
                    "type": "tool_call",
                    "id": "tc-inspect",
                    "name": "inspect_region",
                    "arguments": {"box_2d": [100, 200, 500, 600], "reason": "Zoom on C2"},
                },
                {"type": "done"},
            ],
            [
                {
                    "type": "tool_call",
                    "id": "tc-eid",
                    "name": "click",
                    "arguments": {"element_id": "#29", "point_2d": [35, 130], "label": "Run button"},
                },
                {
                    "type": "tool_call",
                    "id": "tc-zoom",
                    "name": "click",
                    "arguments": {"point_2d": [500, 500], "zoom_relative": True, "label": "C2 capacitor body"},
                },
                {
                    "type": "tool_call",
                    "id": "tc-empty",
                    "name": "click",
                    "arguments": {"point_2d": [800, 800], "label": "empty canvas"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Done."}, {"type": "done"}],
        ],
        refine_reply_fn=lambda _txt: '{"box_2d":[400,400,600,600]}',
    )
    pointer = _FakePointer()
    settings = _make_settings(tmp_path, assistant_mode="work", guide_refine_enabled=True, agent_max_steps=4)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy, agent_tier1_auto=True)
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (1000, 1000), color=(255, 255, 255)),
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 6160,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    controller, ctrl_store = _build_controller(
        qtbot,
        tmp_path / "skip_ctrl",
        gateway_client=backend,
        executor=executor,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": True, "agent_max_steps": 4},
    )
    try:
        cap = capturer.capture_foreground(save=False)
        cap.ui_elements = table
        reply = await controller.submit_prompt("test skips", capture=cap)
        assert reply is not None
        assert backend.refine_calls == 0
        clicks = [c[1] for c in pointer.calls if c[0] == "click"]
        assert clicks[0] == (130, 35)
        assert clicks[1] == (400, 300)  # crop [40,140,560,660] center
        assert clicks[2] == (800, 800)
    finally:
        await controller.aclose()
        ctrl_store.close()
        store.close()


def test_build_gui_payload_zoom_relative_maps_exact_physical_px() -> None:
    from ima.main import _build_gui_payload

    win = WindowInfo(hwnd=77, process_name="ltspice.exe", title="Zoom.asc", rect=(100, 50, 2020, 1070))
    cap = CaptureResult(
        window=win,
        image_bytes=b"",
        mime_type="image/webp",
        width=1920,
        height=1020,
        window_rect=(100, 50, 1920, 1020),
        dpi_scale=1.0,
    )
    crop = ((400, 200, 1200, 600), (1920, 1020))  # cw=800, ch=400
    payload_str, _ = _build_gui_payload(
        ActionType.CLICK,
        {"point_2d": [500, 250], "zoom_relative": True, "label": "C2"},
        cap,
        inspect_crop=crop,
    )
    data = json.loads(payload_str)
    # native (400 + 200, 200 + 200) = (600, 400) + window origin (100, 50) = (700, 450)
    assert (data["x"], data["y"]) == (700, 450)

    drag_str, _ = _build_gui_payload(
        ActionType.DRAG,
        {"point_2d": [0, 0], "to_point_2d": [1000, 1000], "zoom_relative": True, "label": "Wire"},
        cap,
        inspect_crop=crop,
    )
    drag = json.loads(drag_str)
    assert (drag["x1"], drag["y1"]) == (500, 250)
    assert (drag["x2"], drag["y2"]) == (1300, 650)


async def test_inspect_region_available_when_guide_overlay_disabled_in_work_mode(qtbot, tmp_path: Path) -> None:
    backend = _RefineAwareBackend(rounds=[], refine_reply_fn=lambda _t: '{"box_2d":null}')
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        settings_overrides={"assistant_mode": "work", "guide_overlay_enabled": False},
    )
    try:
        reply = await controller.submit_prompt("inspect the capacitor", capture_screen=True)
        assert reply is not None
        assert backend.seen_tools and backend.seen_tools[0] is not None
        assert "inspect_region" in backend.seen_tools[0]
        assert "annotate_screen" not in backend.seen_tools[0]
    finally:
        await controller.aclose()
        store.close()


async def test_cached_turn1_refined_target_seeds_turn2_gui_refine(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import ima.vision.grounding_refine as gr_mod

    win = WindowInfo(hwnd=8181, process_name="ltspice.exe", title="Cache.asc", rect=(0, 0, 1920, 1020))
    seen_seed_boxes: list[tuple[float, float, float, float]] = []
    orig_compute_crop = gr_mod.compute_refine_crop

    def spy_compute_crop(box, image_size, **kwargs):  # noqa: ANN001
        seen_seed_boxes.append(tuple(float(v) for v in box))
        return orig_compute_crop(box, image_size, **kwargs)

    monkeypatch.setattr(gr_mod, "compute_refine_crop", spy_compute_crop)

    backend = _RefineAwareBackend(
        rounds=[
            [
                {
                    "type": "tool_call",
                    "id": "tc-c2-click",
                    "name": "right_click",
                    "arguments": {"point_2d": [420, 610], "label": "C2"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Opened C2."}, {"type": "done"}],
        ],
        refine_reply_fn=lambda _txt: '{"box_2d":[400,400,600,600]}',
    )
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": True, "agent_max_steps": 4},
    )
    try:
        cap = CaptureResult(
            window=win,
            image_bytes=b"",
            mime_type="image/webp",
            width=1920,
            height=1020,
            window_rect=(0, 0, 1920, 1020),
            dpi_scale=1.0,
            native_image=Image.new("RGB", (1920, 1020), color=(240, 240, 240)),
        )
        # Turn 1 cached refined annotation for C2
        controller._record_refined_target(cap, "C2", (355.0, 634.0, 383.0, 641.0))  # noqa: SLF001

        with caplog.at_level("INFO", logger="ima.main"):
            reply = await controller.submit_prompt("change that C2 value", capture=cap)
        assert reply is not None
        # Tier 1 Item 3: verified refine cache hit fast-returns with 0 VLM calls
        assert seen_seed_boxes == []
        assert any("Fast-returned verified cached refine hit" in rec.message for rec in caplog.records)

        # Changing hwnd clears cache
        other_cap = cap.model_copy(update={"window": _make_win(hwnd=9999)})
        assert controller._lookup_cached_refined_target(other_cap, "C2", "change C2") is None  # noqa: SLF001
        assert controller._last_refined_targets == []  # noqa: SLF001

        # start_new_session clears cache
        controller._record_refined_target(cap, "C2", (355.0, 634.0, 383.0, 641.0))  # noqa: SLF001
        controller.start_new_session()
        assert controller._last_refined_targets == []  # noqa: SLF001
    finally:
        await controller.aclose()
        store.close()


async def test_work_mode_requests_high_res_capture_max_edge(qtbot, tmp_path: Path) -> None:
    seen_max_edges: list[int | None] = []
    win = _make_win(hwnd=2025)

    class _SpyCapturer:
        def get_foreground_window(self) -> WindowInfo:
            return win

        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            seen_max_edges.append(max_edge)
            img = Image.new("RGB", (640, 360), color=(20, 40, 60))
            return CaptureResult(
                window=win,
                image_bytes=b"",
                mime_type="image/webp",
                width=640,
                height=360,
                window_rect=(0, 0, 640, 360),
                dpi_scale=1.0,
                native_image=img,
            )

    backend = _ScriptedBackend([[{"type": "delta", "content": "ok"}, {"type": "done"}]])
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        settings_overrides={"assistant_mode": "work", "capture_max_edge": 1280},
    )
    controller.capturer = _SpyCapturer()  # type: ignore[assignment]
    try:
        await controller.submit_prompt("look at schematic", capture_screen=True)
        assert seen_max_edges and seen_max_edges[0] is not None and seen_max_edges[0] >= 1280

        # ScreenCapturer itself respects per-call max_edge override
        settings = _make_settings(tmp_path / "cap", capture_max_edge=1280)
        sc = ScreenCapturer(
            settings,
            PrivacyGuard(settings),
            window_provider=lambda: WindowInfo(hwnd=1, process_name="ltspice.exe", title="X", rect=(0, 0, 1920, 1020)),
            grab_fn=lambda _r: Image.new("RGB", (1920, 1020), color=(10, 20, 30)),
            max_edge=1280,
        )
        res_default = sc.capture_foreground(save=False, extract_ui=False)
        res_work = sc.capture_foreground(save=False, extract_ui=False, max_edge=1920)
        assert res_default.width == 1280
        assert res_work.width == 1920 and res_work.height == 1020
    finally:
        await controller.aclose()
        store.close()


async def test_live_mic_never_shows_done_until_user_says_done(qtbot, tmp_path: Path) -> None:
    from ima.actions.instant import InstantCommandMatcher

    matcher = InstantCommandMatcher()
    for phrase in (
        "done",
        "done now",
        "you're done",
        "i am done",
        "we are done",
        "that is all",
        "finished",
        "okay done",
        "ok done",
        "thanks done",
        "thank you ima",
        "thanks ima",
    ):
        cmd = matcher.match_control(phrase)
        assert cmd is not None and cmd.kind == "live_mic_off", phrase

    backend = _ScriptedBackend([
        [{"type": "delta", "content": "Finished clicking."}, {"type": "done"}],
    ])
    # Turn 1: real task wav -> Turn 2: empty WAV (silence timeout) -> Turn 3: blank transcript -> Turn 4: "okay done"
    recorder = _ScriptedRecorder([b"wav1", b"", b"wav3", b"wav4"])
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        recorder=recorder,
        settings_overrides={"assistant_mode": "work"},
    )
    transcripts = iter(["click ok", "", "okay done"])

    async def fake_transcribe(_wav: bytes, *, skip_local: bool = False) -> str:
        return next(transcripts)

    controller._transcribe_voice = fake_transcribe  # type: ignore[method-assign]  # noqa: SLF001
    work_steps: list[tuple[str, bool]] = []
    orig_show_work_step = controller.hud.show_work_step

    def spy_show_work_step(text: str, *, done: bool = False, anchor_center=None) -> None:  # noqa: ANN001
        work_steps.append((text, done))
        orig_show_work_step(text, done=done, anchor_center=anchor_center)

    controller.hud.show_work_step = spy_show_work_step  # type: ignore[method-assign]
    try:
        controller.set_live_mic(True, start_turn=False)
        await controller.handle_voice_turn(source="live_mic")
        assert controller._live_mic_active is True  # noqa: SLF001
        assert not any(t.lower() == "done" and d for t, d in work_steps)

        # Let the continuous loop run through silence (b""), blank transcript (""), and finally "okay done"
        deadline = time.monotonic() + 4.0
        while not (recorder.calls >= 4 and not controller.hud.live_mic_active):
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Live mic did not continue through silence and stop on 'okay done' "
                    f"(calls={recorder.calls}, active={controller.hud.live_mic_active}, steps={work_steps})"
                )
            await asyncio.sleep(0.02)

        assert controller._live_mic_active is False  # noqa: SLF001
        done_events = [(t, d) for t, d in work_steps if t.lower() == "done" and d]
        assert len(done_events) == 1
    finally:
        await controller.aclose()
        store.close()


async def test_refine_gui_target_full_window_relocate_snaps_off_target_c1() -> None:
    from ima.vision.grounding_refine import refine_gui_target

    img = Image.new("RGB", (1920, 1020), color=(240, 240, 240))
    prompts: list[str] = []
    # Tight -> null, Wide -> null, Full-window -> exact C1 box centered at (1137, 410)
    replies = iter([
        '{"box_2d": null}',
        '{"box_2d": null}',
        '{"box_2d": [392, 582, 412, 602]}',
    ])

    async def fake_model_call(messages):  # noqa: ANN001
        prompts.append(str(messages[0]["content"][0]["text"]))
        return next(replies)

    # Initial guess at (664, 410) is ~473 px left of true C1 (1137, 410)
    orig_args = {"point_2d": [402, 346], "label": "C1"}
    updated, outcome = await refine_gui_target(
        "right_click",
        orig_args,
        img,
        fake_model_call,
        timeout=5.0,
        context="change C1 value",
    )
    assert len(prompts) == 3  # tight, wide, ONE full-window pass
    assert "FULL window screenshot" in prompts[2]
    assert "C1" in prompts[2]
    assert outcome is not None
    assert outcome.not_found is False
    assert outcome.retried_wide is True
    assert outcome.full_window_attempted is True
    assert outcome.stage == "full_window"
    py, px = updated["point_2d"]
    assert abs(round(px / 1000.0 * 1920) - 1137) <= 1
    assert abs(round(py / 1000.0 * 1020) - 410) <= 1


async def test_refine_gui_target_all_null_skips_execute_and_sends_not_executed(
    qtbot,
    tmp_path: Path,
) -> None:
    from ima.vision.grounding_refine import refine_gui_target

    img = Image.new("RGB", (1920, 1020), color=(240, 240, 240))
    call_count = 0

    async def always_null(_messages):  # noqa: ANN001
        nonlocal call_count
        call_count += 1
        return '{"box_2d": null}'

    raw_args = {"point_2d": [400, 350], "label": "C1"}
    updated, outcome = await refine_gui_target("right_click", raw_args, img, always_null, timeout=5.0)
    assert call_count == 3
    assert updated is raw_args
    assert outcome is not None
    assert outcome.not_found is True
    assert outcome.full_window_attempted is True
    assert outcome.crop_rect is not None

    # End-to-end through ImaController: 0 pointer clicks & explicit NOT EXECUTED tool message
    win = WindowInfo(hwnd=7070, process_name="ltspice.exe", title="NullGuard.asc", rect=(0, 0, 1920, 1020))
    backend = _RefineAwareBackend(
        rounds=[
            [
                {
                    "type": "tool_call",
                    "id": "tc-c1-miss",
                    "name": "right_click",
                    "arguments": {"point_2d": [400, 350], "label": "C1"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Could not find C1."}, {"type": "done"}],
        ],
        refine_reply_fn=lambda _txt: '{"box_2d": null}',
    )
    pointer = _FakePointer()
    settings = _make_settings(tmp_path, assistant_mode="work", guide_refine_enabled=True, agent_max_steps=4)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy, agent_tier1_auto=True)
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 7070,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    controller, ctrl_store = _build_controller(
        qtbot,
        tmp_path / "nf_ctrl",
        gateway_client=backend,
        executor=executor,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": True, "agent_max_steps": 4},
    )
    work_steps: list[tuple[str, bool]] = []
    orig_step = controller.hud.show_work_step
    controller.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        work_steps.append((text, done)),
        orig_step(text, done=done, anchor_center=anchor_center),
    )[-1]
    try:
        cap = CaptureResult(
            window=win,
            image_bytes=b"",
            mime_type="image/webp",
            width=1920,
            height=1020,
            window_rect=(0, 0, 1920, 1020),
            dpi_scale=1.0,
            native_image=img,
        )
        reply = await controller.submit_prompt("right click C1", capture=cap)
        assert reply is not None
        assert pointer.calls == []  # 0 clicks on empty space!
        assert backend.refine_calls == 3  # tight, wide, full-window
        assert len(backend.seen_messages) >= 2
        tool_msgs = [m for m in backend.seen_messages[1] if m.get("role") == "tool"]
        assert tool_msgs
        assert "NOT EXECUTED" in tool_msgs[0]["content"]
        assert "C1" in tool_msgs[0]["content"]
        assert "not found" in tool_msgs[0]["content"].lower()
        assert any("Couldn't find C1" in text for text, _ in work_steps)
    finally:
        await controller.aclose()
        ctrl_store.close()
        store.close()


async def test_spatial_repeat_guard_halts_after_3_misses_and_2_not_found_aborts(
    qtbot,
    tmp_path: Path,
) -> None:
    # Part A: 3 right-clicks within 80 px with interleaved Esc and changing screen pixels (context menu)
    win = WindowInfo(hwnd=8080, process_name="ltspice.exe", title="LoopGuard.asc", rect=(0, 0, 1000, 1000))
    frame_idx = 0

    class _ChangingCapturer:
        def get_foreground_window(self) -> WindowInfo:
            return win

        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            nonlocal frame_idx
            frame_idx += 1
            color = ((frame_idx * 70) % 255, (frame_idx * 30) % 255, (frame_idx * 110) % 255)
            return CaptureResult(
                window=win,
                image_bytes=b"",
                mime_type="image/webp",
                width=1000,
                height=1000,
                window_rect=(0, 0, 1000, 1000),
                dpi_scale=1.0,
                native_image=Image.new("RGB", (1000, 1000), color=color),
            )

    backend_a = _ScriptedBackend([
        [{"type": "tool_call", "id": "c1", "name": "right_click", "arguments": {"point_2d": [500, 500], "label": "C1"}}, {"type": "done"}],
        [{"type": "tool_call", "id": "e1", "name": "press_key", "arguments": {"keys": "Esc"}}, {"type": "done"}],
        [{"type": "tool_call", "id": "c2", "name": "right_click", "arguments": {"point_2d": [515, 495], "label": "C1 capacitor body"}}, {"type": "done"}],
        [{"type": "tool_call", "id": "e2", "name": "press_key", "arguments": {"keys": "Esc"}}, {"type": "done"}],
        [{"type": "tool_call", "id": "c3", "name": "right_click", "arguments": {"point_2d": [485, 510], "label": "C1"}}, {"type": "done"}],
        [{"type": "delta", "content": "Should never reach round 6"}, {"type": "done"}],
    ])
    pointer_a = _FakePointer()
    settings_a = _make_settings(tmp_path / "spa", assistant_mode="work", guide_refine_enabled=False, agent_max_steps=10)
    settings_a.ensure_data_dirs()
    store_a = MemoryStore(settings_a.db_path)
    audit_a = AuditLogger(store_a, settings_a.audit_jsonl_path)
    privacy_a = PrivacyGuard(settings_a)
    policy_a = ActionPolicy(settings_a, privacy_guard=privacy_a, agent_tier1_auto=True)
    exec_a = ActionExecutor(
        policy_a,
        audit_a,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer_a,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 8080,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    ctrl_a, cstore_a = _build_controller(
        qtbot,
        tmp_path / "spa_ctrl",
        gateway_client=backend_a,
        executor=exec_a,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": False, "agent_max_steps": 10},
    )
    ctrl_a.capturer = _ChangingCapturer()  # type: ignore[assignment]
    steps_a: list[tuple[str, bool]] = []
    orig_step_a = ctrl_a.hud.show_work_step
    ctrl_a.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        steps_a.append((text, done)),
        orig_step_a(text, done=done, anchor_center=anchor_center),
    )[-1]
    try:
        cap0 = ctrl_a.capturer.capture_foreground(save=False)
        reply_a = await ctrl_a.submit_prompt("edit C1", capture=cap0)
        assert reply_a is not None
        assert reply_a.text == "Couldn't locate C1"
        assert any(t == "Couldn't locate C1" and d for t, d in steps_a)
        assert backend_a.call_count == 5
    finally:
        await ctrl_a.aclose()
        cstore_a.close()
        store_a.close()

    # Part B: 2 explicit not_found aborts for the same target halt cleanly with 0 clicks
    backend_b = _RefineAwareBackend(
        rounds=[
            [{"type": "tool_call", "id": "nf1", "name": "right_click", "arguments": {"point_2d": [200, 200], "label": "C1"}}, {"type": "done"}],
            [{"type": "tool_call", "id": "nf2", "name": "right_click", "arguments": {"point_2d": [800, 800], "label": "C1 capacitor"}}, {"type": "done"}],
            [{"type": "delta", "content": "Should never reach round 3"}, {"type": "done"}],
        ],
        refine_reply_fn=lambda _txt: '{"box_2d": null}',
    )
    pointer_b = _FakePointer()
    settings_b = _make_settings(tmp_path / "spb", assistant_mode="work", guide_refine_enabled=True, agent_max_steps=6)
    settings_b.ensure_data_dirs()
    store_b = MemoryStore(settings_b.db_path)
    audit_b = AuditLogger(store_b, settings_b.audit_jsonl_path)
    privacy_b = PrivacyGuard(settings_b)
    policy_b = ActionPolicy(settings_b, privacy_guard=privacy_b, agent_tier1_auto=True)
    exec_b = ActionExecutor(
        policy_b,
        audit_b,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=pointer_b,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: 8080,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    ctrl_b, cstore_b = _build_controller(
        qtbot,
        tmp_path / "spb_ctrl",
        gateway_client=backend_b,
        executor=exec_b,
        settings_overrides={"assistant_mode": "work", "guide_refine_enabled": True, "agent_max_steps": 6},
    )
    steps_b: list[tuple[str, bool]] = []
    orig_step_b = ctrl_b.hud.show_work_step
    ctrl_b.hud.show_work_step = lambda text, *, done=False, anchor_center=None: (  # type: ignore[method-assign]
        steps_b.append((text, done)),
        orig_step_b(text, done=done, anchor_center=anchor_center),
    )[-1]
    try:
        cap_b = CaptureResult(
            window=win,
            image_bytes=b"",
            mime_type="image/webp",
            width=1000,
            height=1000,
            window_rect=(0, 0, 1000, 1000),
            dpi_scale=1.0,
            native_image=Image.new("RGB", (1000, 1000), color=(240, 240, 240)),
        )
        reply_b = await ctrl_b.submit_prompt("edit C1", capture=cap_b)
        assert reply_b is not None
        assert pointer_b.calls == []
        assert reply_b.text == "Couldn't locate C1 capacitor"
        assert any(t == "Couldn't locate C1 capacitor" and d for t, d in steps_b)
        assert backend_b.round_calls == 2
    finally:
        await ctrl_b.aclose()
        cstore_b.close()
        store_b.close()


async def test_auto_refresh_session_and_window_resize_cache_clear(qtbot, tmp_path: Path) -> None:
    backend = _ScriptedBackend([
        [{"type": "delta", "content": "fresh1"}, {"type": "done"}],
        [{"type": "delta", "content": "fresh2"}, {"type": "done"}],
    ])
    controller, store = _build_controller(
        qtbot,
        tmp_path,
        gateway_client=backend,
        settings_overrides={"session_idle_reset_minutes": 10.0, "session_max_turns": 20},
    )
    try:
        # Subcase A: >= 20 completed turns triggers auto-refresh while preserving old session
        old_turns_sid = controller.session_id
        now_ts = int(time.time())
        for i in range(20):
            store.add_message(old_turns_sid, "user", f"u{i}", created_at=now_ts)
            store.add_message(old_turns_sid, "assistant", f"a{i}", created_at=now_ts)
        await controller.submit_prompt("new task after 20 turns")
        assert controller.session_id != old_turns_sid
        assert len(store.get_messages(old_turns_sid)) == 40  # preserved in SQLite

        # Subcase B: idle >= 10 minutes triggers auto-refresh while preserving old session
        old_idle_sid = controller.start_new_session()
        stale_ts = int(time.time()) - 11 * 60
        store.add_message(old_idle_sid, "user", "old question", created_at=stale_ts)
        store.add_message(old_idle_sid, "assistant", "old answer", created_at=stale_ts)
        await controller.submit_prompt("hello again after break")
        assert controller.session_id != old_idle_sid
        assert len(store.get_messages(old_idle_sid)) == 2  # preserved in SQLite

        # Subcase C: window resize > 10% clears _last_refined_targets and _last_inspect_crop
        cap_base = CaptureResult(
            window=WindowInfo(hwnd=500, process_name="ltspice.exe", title="X.asc", rect=(0, 0, 1000, 800)),
            image_bytes=b"",
            mime_type="image/webp",
            width=1000,
            height=800,
            window_rect=(0, 0, 1000, 800),
            dpi_scale=1.0,
            native_image=Image.new("RGB", (1000, 800), color=(255, 255, 255)),
        )
        controller._record_refined_target(cap_base, "C1", (300.0, 300.0, 350.0, 350.0))  # noqa: SLF001
        controller._last_inspect_crop = ((100, 100, 500, 500), (1000, 800))  # noqa: SLF001

        # 5% resize stays cached
        cap_small_shift = cap_base.model_copy(
            update={
                "window": WindowInfo(hwnd=500, process_name="ltspice.exe", title="X.asc", rect=(0, 0, 1050, 800)),
                "width": 1050,
                "window_rect": (0, 0, 1050, 800),
                "native_image": Image.new("RGB", (1050, 800), color=(255, 255, 255)),
            }
        )
        assert controller._lookup_cached_refined_target(cap_small_shift, "C1", "edit C1") is not None  # noqa: SLF001

        # >10% resize (split-pane -> full-window) clears cache & inspect crop immediately
        cap_resized = cap_base.model_copy(
            update={
                "window": WindowInfo(hwnd=500, process_name="ltspice.exe", title="X.asc", rect=(0, 0, 1920, 800)),
                "width": 1920,
                "window_rect": (0, 0, 1920, 800),
                "native_image": Image.new("RGB", (1920, 800), color=(255, 255, 255)),
            }
        )
        assert controller._lookup_cached_refined_target(cap_resized, "C1", "edit C1") is None  # noqa: SLF001
        assert controller._last_refined_targets == []  # noqa: SLF001
        assert controller._last_inspect_crop is None  # noqa: SLF001
    finally:
        await controller.aclose()
        store.close()
