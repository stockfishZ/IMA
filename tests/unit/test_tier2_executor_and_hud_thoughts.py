"""Tests for Lane E: executor split, Tier 1 reliability, Tier 2 speed/hardening, and HUD Work thoughts."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QPoint, Qt

import ima.actions.executor as executor_mod
import ima.vision.ui_elements as ui_mod
from ima.actions.audit import AuditLogger
from ima.actions.executor import (
    ActionExecutor,
    _DefaultPointerBackend,
    _Win32Clipboard,
    _Win32Keyboard,
)
from ima.actions.input_win32 import IMA_EVENT_TAG
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, GlassTheme, PermissionTier, WindowInfo
from ima.ui.hud_window import HudWindow


class _FakeClipboard:
    def __init__(self, text: str | None = "orig") -> None:
        self.text = text
        self.history: list[tuple[str, Any]] = []

    def snapshot(self) -> str | None:
        self.history.append(("snapshot", self.text))
        return self.text

    def set_text(self, text: str) -> None:
        self.history.append(("set_text", text))
        self.text = text

    def restore(self, snap: str | None) -> None:
        self.history.append(("restore", snap))
        self.text = snap


class _FakeKeyboard:
    def __init__(self) -> None:
        self.paste_count = 0

    def send_ctrl_v(self) -> None:
        self.paste_count += 1


class _RecordingPointer:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def move_to(self, x: int, y: int) -> None:
        self.events.append(("move_to", x, y))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.events.append(("click", x, y, button, clicks))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event=None) -> None:
        self.events.append(("drag", x1, y1, x2, y2, button))

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self.events.append(("scroll", x, y, dx, dy))

    def type_text(
        self,
        text: str,
        *,
        abort_event=None,
        expected_hwnd: int | None = None,
    ) -> None:
        self.events.append(("type_text", text, expected_hwnd))

    def press_key(self, keys: str | list[str]) -> None:
        self.events.append(("press_key", keys))


class _FakeUia:
    def __init__(self, *, press_status: str = "uia_invoked", set_status: str = "uia_invoked") -> None:
        self.press_status = press_status
        self.set_status = set_status
        self.calls: list[tuple[Any, ...]] = []

    def press(self, hwnd: int | None, *, element_name: str = "", element_role: str = "", rect=None) -> str:
        self.calls.append(("press", hwnd, element_name, element_role, rect))
        return self.press_status

    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect=None,
    ) -> str:
        self.calls.append(("set_value", hwnd, value, element_name, element_role, rect))
        return self.set_status


def _win(proc: str = "notepad.exe", title: str = "notes.txt", hwnd: int = 4242) -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=proc, title=title, rect=(0, 0, 800, 600))


def _prop(
    action: ActionType,
    payload: Any = "",
    *,
    working_dir: str | None = None,
    target: WindowInfo | None = None,
    label: str = "test",
    pid: str = "p1",
) -> ActionProposal:
    raw = json.dumps(payload) if isinstance(payload, dict) else str(payload)
    return ActionProposal(
        id=pid,
        action_type=action,
        tier=PermissionTier.LOW_IMPACT,
        payload=raw,
        label=label,
        target_window=target,
        working_dir=working_dir,
        requires_approval=False,
    )


def _make_exec(
    tmp_path: Path,
    *,
    pointer: Any = None,
    uia: Any = None,
    clipboard: Any = None,
    keyboard: Any = None,
    win: WindowInfo | None = None,
    **kwargs: Any,
) -> tuple[ActionExecutor, MemoryStore, _RecordingPointer, _FakeClipboard, _FakeKeyboard]:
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
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings, security_tier="turbo")
    target = win or _win()
    ptr = pointer or _RecordingPointer()
    clip = clipboard or _FakeClipboard()
    kb = keyboard or _FakeKeyboard()
    base: dict[str, Any] = {
        "verify_foreground_fn": lambda _t: target,
        "clipboard": clip,
        "keyboard": kb,
        "pointer_backend": ptr,
        "uia_backend": uia or _FakeUia(),
        "elevated_check_fn": lambda _h: False,
        "window_at_point_fn": lambda _x, _y: target.hwnd,
        "password_check_fn": lambda _x, _y: False,
        "own_window_fn": lambda _h: False,
        "window_pid_fn": lambda h: 100 if h == target.hwnd else 200,
        "window_owner_fn": lambda _h: 0,
        "window_info_fn": lambda h: _win("popup.exe", "Alert", hwnd=h),
        "sleep_fn": lambda _s: None,
        "is_elevated_fn": lambda: False,
    }
    base.update(kwargs)
    return ActionExecutor(policy, audit, **base), store, ptr, clip, kb


# ------------------------------------------------------------ Split & facade ---


def test_executor_facade_split_under_900_lines() -> None:
    root = Path(executor_mod.__file__).parent
    exec_lines = len((root / "executor.py").read_text(encoding="utf-8").splitlines())
    gui_lines = len((root / "gui_executor.py").read_text(encoding="utf-8").splitlines())
    fs_lines = len((root / "file_and_shell_executor.py").read_text(encoding="utf-8").splitlines())
    assert exec_lines <= 900, f"executor.py too large: {exec_lines} lines"
    assert gui_lines > 100 and fs_lines > 100


# ----------------------------------------------------------- Tier 1 fixes ---


def test_win32_keyboard_send_ctrl_v_stamps_ima_event_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_tags: list[int] = []

    class _FakeUser32:
        def SendInput(self, count: int, arr: Any, _size: int) -> int:
            for i in range(count):
                captured_tags.append(int(arr[i].union.ki.dwExtraInfo))
            return count

    monkeypatch.setattr(executor_mod, "_user32_exec", lambda: _FakeUser32())
    monkeypatch.setattr(executor_mod.sys, "platform", "win32")
    _Win32Keyboard().send_ctrl_v()
    assert len(captured_tags) == 4
    assert all(tag == IMA_EVENT_TAG for tag in captured_tags)


def test_win32_clipboard_restore_never_empties_non_text_clipboard() -> None:
    class _FakeCon:
        CF_UNICODETEXT = 13

    class _FakeWin32Clip:
        def __init__(self, *, has_text: bool, has_other: bool) -> None:
            self.has_text = has_text
            self.has_other = has_other
            self.text_val = "hello" if has_text else None
            self.empty_calls = 0
            self.set_calls: list[str] = []

        def OpenClipboard(self) -> None:
            pass

        def CloseClipboard(self) -> None:
            pass

        def IsClipboardFormatAvailable(self, fmt: int) -> bool:
            return fmt == _FakeCon.CF_UNICODETEXT and self.has_text

        def EnumClipboardFormats(self, prev: int) -> int:
            if prev == 0 and (self.has_text or self.has_other):
                return 2 if self.has_other else _FakeCon.CF_UNICODETEXT
            return 0

        def GetClipboardData(self, _fmt: int) -> str | None:
            return self.text_val

        def EmptyClipboard(self) -> None:
            self.empty_calls += 1
            self.has_text = False
            self.has_other = False
            self.text_val = None

        def SetClipboardData(self, _fmt: int, val: str) -> None:
            self.has_text = True
            self.text_val = val
            self.set_calls.append(val)

    # Case 1: Original clipboard contains an image/file (non-text). restore(None) must NOT call EmptyClipboard().
    mod_img = _FakeWin32Clip(has_text=False, has_other=True)
    cb = _Win32Clipboard(win32clipboard_mod=mod_img, win32con_mod=_FakeCon)
    snap = cb.snapshot()
    assert snap is None
    cb.restore(snap)
    assert mod_img.empty_calls == 0

    # Case 2: Original clipboard had plain text -> restored cleanly.
    mod_txt = _FakeWin32Clip(has_text=True, has_other=False)
    cb2 = _Win32Clipboard(win32clipboard_mod=mod_txt, win32con_mod=_FakeCon)
    snap2 = cb2.snapshot()
    assert snap2 == "hello"
    cb2.set_text("temp")
    cb2.restore(snap2)
    assert mod_txt.text_val == "hello"

    # Case 3: Truly empty clipboard -> restore(None) clears temporary text.
    mod_empty = _FakeWin32Clip(has_text=False, has_other=False)
    cb3 = _Win32Clipboard(win32clipboard_mod=mod_empty, win32con_mod=_FakeCon)
    snap3 = cb3.snapshot()
    assert snap3 is None
    cb3.set_text("temp")
    before_empty = mod_empty.empty_calls
    cb3.restore(snap3)
    assert mod_empty.empty_calls == before_empty + 1


def test_write_file_retries_sharing_violation_and_cleans_tmp_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    ex, store, *_ = _make_exec(tmp_path, sleep_fn=sleeps.append)
    target = tmp_path / "out.txt"
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError(13, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    res = ex.execute(_prop(ActionType.WRITE_FILE, "hello world", working_dir=str(target)), approved=True, session_id="s1")
    assert res.ok, res.error
    assert target.read_text(encoding="utf-8") == "hello world"
    assert attempts["n"] == 3
    assert sleeps == [0.05, 0.05]

    # Persistent failure cleans up .ima.tmp.* orphan.
    monkeypatch.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(PermissionError(13, "locked")))
    target2 = tmp_path / "locked.txt"
    res2 = ex.execute(
        _prop(ActionType.WRITE_FILE, "nope", working_dir=str(target2), pid="p2"),
        approved=True,
        session_id="s1",
    )
    assert res2.ok is False
    leftovers = list(tmp_path.glob("*.ima.tmp.*"))
    assert leftovers == []
    store.close()


# ----------------------------------------------------------- Tier 2 upgrades ---


def test_type_text_target_clear_first_expected_hwnd_and_uia_and_fast_clipboard(tmp_path: Path) -> None:
    win = _win("notepad.exe", "notes.txt", hwnd=4242)
    ex, store, ptr, clip, kb = _make_exec(tmp_path, win=win, fast_clipboard_type=True)

    # 1. Target coords + clear_first + short string -> clicks target, Ctrl+A, types with expected_hwnd.
    res = ex.execute(
        _prop(
            ActionType.TYPE_TEXT,
            {"text": "hi there", "x": 120, "y": 240, "clear_first": True},
            target=win,
        ),
        approved=True,
        session_id="s1",
    )
    assert res.ok, res.error
    assert ptr.events == [
        ("click", 120, 240, "left", 1),
        ("press_key", "Ctrl+A"),
        ("type_text", "hi there", 4242),
    ]

    # 2. Long string (>25 chars) in non-terminal GUI app -> atomic clipboard paste fast-path!
    ptr.events.clear()
    long_text = "This is a much longer paragraph exceeding twenty-five characters easily."
    res2 = ex.execute(
        _prop(ActionType.TYPE_TEXT, {"text": long_text}, target=win, pid="p2"),
        approved=True,
        session_id="s1",
    )
    assert res2.ok, res2.error
    assert kb.paste_count == 1
    assert clip.text == "orig"  # restored!
    assert ptr.events == []

    # 3. Long string in IDE window -> NEVER uses clipboard fast-path, types via pointer with expected_hwnd.
    ide_win = _win("code.exe", "main.py", hwnd=5555)
    ex_ide, store_ide, ptr_ide, _clip_ide, kb_ide = _make_exec(
        tmp_path / "ide", win=ide_win, fast_clipboard_type=True
    )
    res_ide = ex_ide.execute(
        _prop(ActionType.TYPE_TEXT, {"text": long_text}, target=ide_win, pid="p3"),
        approved=True,
        session_id="s1",
    )
    assert res_ide.ok, res_ide.error
    assert kb_ide.paste_count == 0
    assert ptr_ide.events == [("type_text", long_text, 5555)]

    # 4. TYPE_TEXT with prefer_uia + grounded rect/name uses uia_set_value first.
    uia = _FakeUia(set_status="uia_invoked")
    ex_uia, store_uia, ptr_uia, _, _ = _make_exec(tmp_path / "uia", win=win, uia=uia)
    res_uia = ex_uia.execute(
        _prop(
            ActionType.TYPE_TEXT,
            {
                "text": "fast value",
                "element_id": "#4",
                "element_name": "Search",
                "element_role": "Edit",
                "rect": [10, 10, 200, 30],
                "prefer_uia": True,
            },
            target=win,
            pid="p4",
        ),
        approved=True,
        session_id="s1",
    )
    assert res_uia.ok and "UIA" in res_uia.output
    assert ptr_uia.events == []
    assert uia.calls and uia.calls[0][0] == "set_value"

    store.close()
    store_ide.close()
    store_uia.close()


def test_default_pointer_backend_forwards_expected_hwnd() -> None:
    backend = _DefaultPointerBackend()
    fake_drv = MagicMock()
    backend._driver = fake_drv
    ev = threading.Event()
    backend.type_text("abc", abort_event=ev, expected_hwnd=777)
    fake_drv.type_text.assert_called_once_with("abc", abort_event=ev, expected_hwnd=777)


def test_pre_click_occlusion_blocks_foreign_window_allows_same_pid_and_owner(tmp_path: Path) -> None:
    win = _win("chrome.exe", "Docs", hwnd=4242)

    # Foreign obstructing window -> blocked with decision="occluded_by", zero click.
    ex, store, ptr, _, _ = _make_exec(
        tmp_path / "occ",
        win=win,
        window_at_point_fn=lambda _x, _y: 9001,
        window_pid_fn=lambda h: 100 if h == 4242 else 999,
        window_owner_fn=lambda _h: 0,
        window_info_fn=lambda h: _win("teams.exe", "Notification", hwnd=h),
    )
    res = ex.execute(_prop(ActionType.CLICK, {"x": 100, "y": 100}, target=win), approved=True, session_id="s1")
    assert res.ok is False
    assert res.decision == "occluded_by"
    assert "teams.exe" in (res.error or "")
    assert ptr.events == []

    # Same PID popup (e.g. dropdown menu) -> allowed!
    ex_same, store_same, ptr_same, _, _ = _make_exec(
        tmp_path / "same",
        win=win,
        window_at_point_fn=lambda _x, _y: 9002,
        window_pid_fn=lambda _h: 100,
    )
    res_same = ex_same.execute(
        _prop(ActionType.CLICK, {"x": 100, "y": 100}, target=win), approved=True, session_id="s1"
    )
    assert res_same.ok is True
    assert len(ptr_same.events) == 1

    # Owner-linked popup -> allowed!
    ex_own, store_own, ptr_own, _, _ = _make_exec(
        tmp_path / "own",
        win=win,
        window_at_point_fn=lambda _x, _y: 9003,
        window_pid_fn=lambda h: 100 if h == 4242 else 555,
        window_owner_fn=lambda h: 4242 if h == 9003 else 0,
    )
    res_own = ex_own.execute(
        _prop(ActionType.CLICK, {"x": 100, "y": 100}, target=win), approved=True, session_id="s1"
    )
    assert res_own.ok is True
    assert len(ptr_own.events) == 1

    store.close()
    store_same.close()
    store_own.close()


def test_focus_window_passes_prefetched_windows_single_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch_count = {"n": 0}
    wins = [_win("notepad.exe", "notes.txt", hwnd=77)]

    def fake_list_zorder(*, max_windows: int = 32) -> list[WindowInfo]:
        fetch_count["n"] += 1
        return wins

    received: dict[str, Any] = {}

    def fake_focus(target: Any, *, windows: Any = None) -> tuple[bool, str, str | None]:
        received["target"] = target
        received["windows"] = windows
        return True, "Focused [hwnd=77]", None

    monkeypatch.setattr("ima.vision.capture.list_windows_zorder", fake_list_zorder)
    monkeypatch.setattr(executor_mod, "focus_window_by_target", fake_focus)
    ex, store, *_ = _make_exec(tmp_path)
    res = ex.execute(_prop(ActionType.FOCUS_WINDOW, {"target": "notepad"}), approved=True, session_id="s1")
    assert res.ok, res.error
    assert fetch_count["n"] == 1
    assert received["target"] == "notepad"
    assert received["windows"] == wins
    store.close()


def test_open_app_bounded_hwnd_poll_exits_early_on_new_window(tmp_path: Path) -> None:
    poll_calls = {"n": 0}
    w_before = [_win("explorer.exe", "Desktop", hwnd=10)]
    w_after = [_win("notepad.exe", "Untitled - Notepad", hwnd=888), *w_before]

    def fake_windows(*, max_windows: int = 32) -> list[WindowInfo]:
        poll_calls["n"] += 1
        return w_before if poll_calls["n"] <= 2 else w_after

    ex, store, *_ = _make_exec(
        tmp_path,
        open_app_fn=lambda _app: True,
        list_windows_fn=fake_windows,
        open_app_poll_timeout_s=2.5,
        open_app_poll_interval_s=0.05,
    )
    res = ex.execute(_prop(ActionType.OPEN_APP, "notepad"), approved=True, session_id="s1")
    assert res.ok, res.error
    assert "hwnd=888" in res.output
    assert poll_calls["n"] == 3  # 1 before + 2 polls, exited immediately on new HWND
    store.close()


def test_ui_press_zero_delta_auto_retries_once_via_physical_click(tmp_path: Path) -> None:
    win = _win()
    # Zero delta -> retries once with physical click.
    ex_zero, store_zero, ptr_zero, _, _ = _make_exec(
        tmp_path / "zero",
        win=win,
        uia=_FakeUia(press_status="uia_invoked"),
        ui_delta_check_fn=lambda _h, _xy: ("same_state",),
    )
    res_zero = ex_zero.execute(
        _prop(
            ActionType.UI_PRESS,
            {"x": 50, "y": 60, "rect": [40, 50, 20, 20], "element_name": "Run"},
            target=win,
        ),
        approved=True,
        session_id="s1",
    )
    assert res_zero.ok and "physical click" in res_zero.output
    assert ptr_zero.events == [("click", 50, 60, "left", 1)]

    # Observable delta -> does NOT retry physical click.
    states = iter([("before",), ("after",)])
    ex_ok, store_ok, ptr_ok, _, _ = _make_exec(
        tmp_path / "ok",
        win=win,
        uia=_FakeUia(press_status="uia_invoked"),
        ui_delta_check_fn=lambda _h, _xy: next(states),
    )
    res_ok = ex_ok.execute(
        _prop(
            ActionType.UI_PRESS,
            {"x": 50, "y": 60, "rect": [40, 50, 20, 20], "element_name": "Run"},
            target=win,
        ),
        approved=True,
        session_id="s1",
    )
    assert res_ok.ok and "physical click" not in res_ok.output
    assert ptr_ok.events == []
    store_zero.close()
    store_ok.close()


def test_click_echo_skips_probe_when_grounded_by_uia_element_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probes: list[tuple[int, int, int]] = []
    monkeypatch.setattr(
        ui_mod,
        "probe_element_at_point",
        lambda x, y, hwnd=0: (probes.append((x, y, hwnd)), ("Button", "Probed", False))[1],
    )
    win = _win()
    ex, store, *_ = _make_exec(tmp_path, win=win)

    # Full UIA-grounded payload -> skips 150ms probe completely.
    res_uia = ex.execute(
        _prop(
            ActionType.CLICK,
            {
                "x": 100,
                "y": 120,
                "element_id": "#7",
                "element_role": "Button",
                "element_name": "Export",
                "rect": [80, 100, 40, 40],
            },
            target=win,
        ),
        approved=True,
        session_id="s1",
    )
    assert res_uia.ok
    assert res_uia.output == 'Clicked #7 [Button] "Export" at (100, 120) [left x1]'
    assert probes == []

    # Coordinate-only click -> still runs probe_element_at_point.
    res_coord = ex.execute(
        _prop(ActionType.CLICK, {"x": 200, "y": 220}, target=win, pid="p2"),
        approved=True,
        session_id="s1",
    )
    assert res_coord.ok
    assert probes == [(200, 220, 4242)]
    store.close()


def test_prewarm_shell_async_warms_session_in_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warmed = threading.Event()

    class _FakeWarmSession:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def _ensure_started(self) -> None:
            warmed.set()

        def kill_active(self) -> None:
            pass

    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _FakeWarmSession)
    ex, store, *_ = _make_exec(tmp_path)
    t = ex.prewarm_shell_async()
    assert t is not None
    assert warmed.wait(2.0)
    t.join(2.0)
    store.close()


# -------------------------------------------- Item 9: HUD live Work thoughts ---


def test_hud_work_thought_ticker_redacts_non_focus_stealing_and_clears(qtbot: Any) -> None:
    hud = HudWindow(theme=GlassTheme.DARK)
    qtbot.addWidget(hud)

    assert hud.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert hud.work_thought_label.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert hud.work_thought_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    # Redacts secrets before rendering and displays action label + thought cleanly.
    hud.set_work_thought(
        "Found API key sk-1234567890abcdefXYZ in dialog -> clicking Export next",
        action_label="Clicking Export…",
        anchor_center=QPoint(1000, 600),
    )
    assert hud.isVisible()
    assert hud.capsule_mode == "working"
    assert hud.transcript_label.text() == "Clicking Export…"
    assert hud.work_thought_label.isVisible()
    assert "sk-1234567890abcdefXYZ" not in hud.work_thought_text
    assert "[REDACTED]" in hud.work_thought_text

    # Append multiple lines and toggle expand/collapse cleanly.
    hud.set_work_thought("Checking export path in save dialog", append=True)
    hud.set_work_thought("Confirming filename matches project", append=True)
    assert hud.thought_expand_btn.isVisible()
    hud.set_work_thought_expanded(True)
    assert hud.work_thought_expanded is True
    hud.set_work_thought_expanded(False)
    assert hud.work_thought_expanded is False

    # Light theme refresh keeps pill intact.
    hud.set_theme(GlassTheme.LIGHT)
    assert hud.work_thought_label.isVisible()

    # Done clears and hides thought ticker cleanly.
    hud.show_work_step("Done", done=True)
    assert not hud.work_thought_label.isVisible()
    assert hud.work_thought_text == ""

    hud.hide_animated()
    assert not hud.isVisible()
