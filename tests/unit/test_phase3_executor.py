"""Phase 3 executor wiring: new desktop/file actions, verified click echo, persistent shell."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import ima.actions.executor as executor_mod
import ima.vision.ui_elements as ui_mod
from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.controller.prompt_helpers import _build_action_proposal
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, CaptureResult, PermissionTier, WindowInfo
from ima.vision.ui_elements import UIElement, UIElementTable


class _FakeClipboard:
    def __init__(self, text: str | None = "orig") -> None:
        self.text = text

    def snapshot(self) -> str | None:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text

    def restore(self, snap: str | None) -> None:
        self.text = snap


class _FakePointer:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int, str, int]] = []

    def move_to(self, x: int, y: int) -> None:
        pass

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.clicks.append((x, y, button, clicks))

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", abort_event=None) -> None:
        pass

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        pass

    def type_text(self, text: str, *, abort_event=None) -> None:
        pass

    def press_key(self, keys: str | list[str]) -> None:
        pass


def _make_win(proc: str = "notepad.exe", title: str = "notes.txt", hwnd: int = 4242) -> WindowInfo:
    return WindowInfo(hwnd=hwnd, process_name=proc, title=title, rect=(0, 0, 800, 600))


def _proposal(
    action: ActionType,
    payload: str = "",
    *,
    working_dir: str | None = None,
    target: WindowInfo | None = None,
    label: str = "test",
    pid: str = "p1",
) -> ActionProposal:
    return ActionProposal(
        id=pid,
        action_type=action,
        tier=PermissionTier.LOW_IMPACT,
        payload=payload,
        label=label,
        target_window=target,
        working_dir=working_dir,
        requires_approval=False,
    )


def _make_executor(
    tmp_path: Path,
    *,
    clipboard: _FakeClipboard | None = None,
    pointer: _FakePointer | None = None,
    **kwargs: Any,
) -> tuple[ActionExecutor, MemoryStore, ImaSettings]:
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "shots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
    )
    store = MemoryStore(settings.db_path)
    store.create_session("t", session_id="s1")
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)
    win = _make_win()
    base: dict[str, Any] = {
        "verify_foreground_fn": lambda _t: win,
        "clipboard": clipboard or _FakeClipboard(),
        "pointer_backend": pointer or _FakePointer(),
        "elevated_check_fn": lambda _h: False,
        "window_at_point_fn": lambda _x, _y: 4242,
        "password_check_fn": lambda _x, _y: False,
        "own_window_fn": lambda _h: False,
        "sleep_fn": lambda _s: None,
        "is_elevated_fn": lambda: False,
    }
    base.update(kwargs)
    executor = ActionExecutor(policy, audit, **base)
    return executor, store, settings


def _audit_rows(store: MemoryStore, session_id: str = "s1") -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT action_type, decision, result_status FROM audit_log WHERE session_id = ? ORDER BY rowid",
        (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------- 6 actions ---


def test_list_windows_dispatch_and_max_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex, store, _ = _make_executor(tmp_path)
    seen: list[int] = []

    def fake_list(max_windows: int = 32) -> str:
        seen.append(max_windows)
        return '0. [hwnd=1] notepad.exe — "notes.txt" (0,0,800,600)'

    monkeypatch.setattr(executor_mod, "list_windows_text", fake_list)
    prop = _proposal(ActionType.LIST_WINDOWS, json.dumps({"max_windows": 5}))
    res = ex.execute(prop, approved=True, session_id="s1")
    assert res.ok and res.decision == "auto_read"
    assert seen == [5]
    assert "notepad.exe" in res.output
    row = _audit_rows(store)[-1]
    assert row == {"action_type": "list_windows", "decision": "auto_read", "result_status": "ok"}
    store.close()


def test_focus_window_success_privacy_and_admin_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex, store, _ = _make_executor(tmp_path)
    windows: list[WindowInfo] = [_make_win("notepad.exe", "notes.txt", hwnd=77)]
    monkeypatch.setattr("ima.vision.capture.list_windows_zorder", lambda *, max_windows=32: windows)
    focused: list[Any] = []

    def fake_focus(target: Any) -> tuple[bool, str, str | None]:
        focused.append(target)
        return True, f'Focused [hwnd=77] notepad.exe — "{target}"', None

    monkeypatch.setattr(executor_mod, "focus_window_by_target", fake_focus)
    res = ex.execute(
        _proposal(ActionType.FOCUS_WINDOW, json.dumps({"target": "notepad"})),
        approved=True,
        session_id="s1",
    )
    assert res.ok and "Focused" in res.output
    assert focused == ["notepad"]
    assert _audit_rows(store)[-1]["decision"] == "approved"

    # Privacy-blocked window is refused before focusing.
    windows[:] = [_make_win("1password.exe", "Vault", hwnd=88)]
    focused.clear()
    res_pw = ex.execute(
        _proposal(ActionType.FOCUS_WINDOW, json.dumps({"target": "1password"})),
        approved=True,
        session_id="s1",
    )
    assert res_pw.ok is False and res_pw.decision == "blocked_privacy"
    assert focused == []
    assert _audit_rows(store)[-1]["decision"] == "blocked_privacy"

    # Admin console is blocked by policy/executor.
    windows[:] = [_make_win("taskmgr.exe", "Task Manager", hwnd=99)]
    focused.clear()
    res_admin = ex.execute(
        _proposal(ActionType.FOCUS_WINDOW, json.dumps({"target": "Task Manager"})),
        approved=True,
        session_id="s1",
    )
    assert res_admin.ok is False and res_admin.decision == "blocked_policy"
    assert focused == []
    store.close()


def test_read_clipboard_dispatch_redacts_and_truncates(tmp_path: Path) -> None:
    clip = _FakeClipboard("token is sk-1234567890abcdefXYZ")
    ex, store, _ = _make_executor(tmp_path, clipboard=clip)
    res = ex.execute(
        _proposal(ActionType.READ_CLIPBOARD, ""), approved=True, session_id="s1"
    )
    assert res.ok and res.decision == "auto_read"
    assert "sk-1234567890abcdefXYZ" not in res.output
    assert "[REDACTED]" in res.output
    row = _audit_rows(store)[-1]
    assert row == {"action_type": "read_clipboard", "decision": "auto_read", "result_status": "ok"}

    clip.text = "x" * 5000
    res2 = ex.execute(_proposal(ActionType.READ_CLIPBOARD, "", pid="p2"), approved=True, session_id="s1")
    assert res2.ok and "... (truncated)" in res2.output
    assert len(res2.output) < 4200
    store.close()


def test_wait_dispatch_and_kill_active_cancels(tmp_path: Path) -> None:
    ex, store, _ = _make_executor(tmp_path)
    res = ex.execute(
        _proposal(ActionType.WAIT, json.dumps({"seconds": 0.1})), approved=True, session_id="s1"
    )
    assert res.ok and res.output == "Waited 0.10s"
    assert _audit_rows(store)[-1]["decision"] == "approved"

    second = tmp_path / "second"
    second.mkdir()
    ex2, _store2, _ = _make_executor(
        second, sleep_fn=lambda s: time.sleep(0.005)
    )
    box: dict[str, Any] = {}

    def worker() -> None:
        box["res"] = ex2.execute(
            _proposal(ActionType.WAIT, json.dumps({"seconds": 10.0})),
            approved=True,
            session_id="s1",
        )

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    time.sleep(0.05)
    ex2.kill_active()
    t.join(5)
    assert not t.is_alive()
    assert box["res"].ok is False and box["res"].decision == "killed"
    store.close()


def test_patch_file_dispatch(tmp_path: Path) -> None:
    ex, store, _ = _make_executor(tmp_path)
    target = tmp_path / "code.py"
    target.write_text("value = 'old'\n", encoding="utf-8")
    prop = _proposal(
        ActionType.PATCH_FILE,
        json.dumps({"old_text": "'old'", "new_text": "'new'", "replace_all": False}),
        working_dir=str(target),
    )
    res = ex.execute(prop, approved=True, session_id="s1")
    assert res.ok, res.error
    assert target.read_text(encoding="utf-8") == "value = 'new'\n"
    row = _audit_rows(store)[-1]
    assert row == {"action_type": "patch_file", "decision": "approved", "result_status": "ok"}

    # Executor-side tool safeguard: ambiguous/non-matching old_text fails cleanly.
    res_miss = ex.execute(
        _proposal(
            ActionType.PATCH_FILE,
            json.dumps({"old_text": "absent", "new_text": "x"}),
            working_dir=str(target),
            pid="p2",
        ),
        approved=True,
        session_id="s1",
    )
    assert res_miss.ok is False and res_miss.error
    store.close()


def test_grep_files_dispatch_and_redaction(tmp_path: Path) -> None:
    ex, store, _ = _make_executor(tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text(
        "needle first\nkey sk-1234567890abcdefXYZ needle\n", encoding="utf-8"
    )
    prop = _proposal(
        ActionType.GREP_FILES,
        json.dumps({"pattern": "needle", "glob": "*.txt", "case_sensitive": False}),
        working_dir=str(tmp_path),
    )
    res = ex.execute(prop, approved=True, session_id="s1")
    assert res.ok, res.error
    assert "src/a.txt:1: needle first" in res.output
    assert "sk-1234567890abcdefXYZ" not in res.output
    assert _audit_rows(store)[-1] == {
        "action_type": "grep_files",
        "decision": "auto_read",
        "result_status": "ok",
    }
    store.close()


# ------------------------------------------------------- verified click echo ---


def test_click_echo_verified_mismatch_password_and_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = _FakePointer()
    ex, _store, _ = _make_executor(tmp_path, pointer=pointer)
    win = _make_win()

    def prop(payload: dict[str, Any], pid: str = "p1") -> ActionProposal:
        return _proposal(ActionType.CLICK, json.dumps(payload), target=win, label="click", pid=pid)

    # Normal verified echo.
    calls: list[tuple[int, int, int]] = []

    def probe_ok(x: int, y: int, hwnd: int = 0) -> tuple[str, str, bool]:
        calls.append((x, y, hwnd))
        return ("Button", "Save", False)

    monkeypatch.setattr(ui_mod, "probe_element_at_point", probe_ok)
    res = ex.execute(
        prop({"x": 100, "y": 200, "element_name": "Save", "element_id": "#3"}),
        approved=True,
        session_id="s1",
    )
    assert res.ok, res.error
    assert res.output == 'Clicked #3 [Button] "Save" at (100, 200) [left x1]'
    assert calls == [(100, 200, 4242)]
    assert pointer.clicks == [(100, 200, "left", 1)]

    # Mismatch note.
    monkeypatch.setattr(
        ui_mod, "probe_element_at_point", lambda x, y, hwnd=0: ("Button", "Cancel", False)
    )
    res_mis = ex.execute(
        prop({"x": 100, "y": 200, "element_name": "Save"}, pid="p2"),
        approved=True,
        session_id="s1",
    )
    assert res_mis.ok
    assert '(expected "Save", actual "Cancel")' in res_mis.output

    # Password field: never echo probed name.
    monkeypatch.setattr(
        ui_mod, "probe_element_at_point", lambda x, y, hwnd=0: ("Edit", "hunter2", True)
    )
    res_pw = ex.execute(
        prop({"x": 100, "y": 200, "element_name": "Field"}, pid="p3"),
        approved=True,
        session_id="s1",
    )
    assert res_pw.ok
    assert "hunter2" not in res_pw.output
    assert "[Password]" in res_pw.output

    # Probe failure is fail-safe: click echo still succeeds without element info.
    monkeypatch.setattr(ui_mod, "probe_element_at_point", lambda x, y, hwnd=0: None)
    res_none = ex.execute(
        prop({"x": 100, "y": 200}, pid="p4"),
        approved=True,
        session_id="s1",
    )
    assert res_none.ok
    assert res_none.output == "Clicked at (100, 200) [left x1]"

    def boom(x: int, y: int, hwnd: int = 0) -> Any:
        raise RuntimeError("uia down")

    monkeypatch.setattr(ui_mod, "probe_element_at_point", boom)
    res_boom = ex.execute(
        prop({"x": 100, "y": 200}, pid="p5"),
        approved=True,
        session_id="s1",
    )
    assert res_boom.ok
    assert res_boom.output == "Clicked at (100, 200) [left x1]"


# ------------------------------------------------------ persistent shell ---


class _FakeSession:
    instances: list["_FakeSession"] = []

    def __init__(self, *, output_cap_bytes: int = 8192, **_kwargs: Any) -> None:
        self.output_cap_bytes = output_cap_bytes
        self.runs: list[tuple[str, str | None, float]] = []
        self.killed = False
        self.result: tuple[int, str, str, bool] = (0, "", "", False)
        _FakeSession.instances.append(self)

    def run(
        self,
        command: str,
        *,
        working_dir: str | None = None,
        timeout_s: float = 15.0,
    ) -> tuple[int, str, str, bool]:
        self.runs.append((command, working_dir, timeout_s))
        return self.result

    def kill_active(self) -> None:
        self.killed = True


def test_persistent_shell_delegates_and_redacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeSession.instances.clear()
    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _FakeSession)
    ex, store, _ = _make_executor(tmp_path, shell_timeout_seconds=3.5)
    assert ex._shell_session is None  # lazy instantiation

    prop = _proposal(
        ActionType.RUN_SHELL_COMMAND,
        "Write-Output hi",
        working_dir=str(tmp_path),
    )
    # First execute: fake returns raw secret; executor must still scrub it.
    ex._get_shell_session().result = (
        0,
        "hello sk-1234567890abcdefXYZ",
        "warn-line",
        False,
    )
    res = ex.execute(prop, approved=True, session_id="s1")
    assert res.ok, res.error
    assert len(_FakeSession.instances) == 1
    session = _FakeSession.instances[0]
    assert session.output_cap_bytes == 8 * 1024
    assert session.runs == [("Write-Output hi", str(tmp_path), 3.5)]
    assert "hello" in res.output and "warn-line" in res.output
    assert "sk-1234567890abcdefXYZ" not in res.output
    assert "[REDACTED]" in res.output

    # Timeout mapping.
    session.result = (1, "partial", "", True)
    res_t = ex.execute(
        _proposal(ActionType.RUN_SHELL_COMMAND, "Start-Sleep 30", working_dir=str(tmp_path), pid="p2"),
        approved=True,
        session_id="s1",
    )
    assert res_t.ok is False and res_t.decision == "timeout"
    assert "partial" in res_t.output

    # Non-zero exit mapping.
    session.result = (7, "", "", False)
    res_e = ex.execute(
        _proposal(ActionType.RUN_SHELL_COMMAND, "cmd /c exit 7", working_dir=str(tmp_path), pid="p3"),
        approved=True,
        session_id="s1",
    )
    assert res_e.ok is False and "status 7" in (res_e.error or "")
    assert _audit_rows(store)[-1]["result_status"] == "exit_7"
    store.close()


def test_persistent_shell_kill_active_delegates_and_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    released = threading.Event()
    instances: list["_BlockingSession"] = []

    class _BlockingSession(_FakeSession):
        def __init__(self, *, output_cap_bytes: int = 8192, **_kwargs: Any) -> None:
            super().__init__(output_cap_bytes=output_cap_bytes, **_kwargs)
            instances.append(self)

        def run(self, command: str, *, working_dir: str | None = None, timeout_s: float = 15.0):
            self.runs.append((command, working_dir, timeout_s))
            started.set()
            released.wait(5)
            return (1, "", "", False)

        def kill_active(self) -> None:
            self.killed = True
            released.set()

    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _BlockingSession)
    ex, _store, _ = _make_executor(tmp_path)
    box: dict[str, Any] = {}

    def worker() -> None:
        box["res"] = ex.execute(
            _proposal(
                ActionType.RUN_SHELL_COMMAND,
                "Start-Sleep 30",
                working_dir=str(tmp_path),
            ),
            approved=True,
            session_id="s1",
        )

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert started.wait(3)
    ex.kill_active()
    t.join(5)
    assert not t.is_alive()
    assert instances and instances[0].killed is True
    assert box["res"].ok is False and box["res"].decision == "killed"


def test_shell_refused_when_elevated_without_starting_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeSession.instances.clear()
    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _FakeSession)
    ex, _store, _ = _make_executor(tmp_path, is_elevated_fn=lambda: True)
    res = ex.execute(
        _proposal(ActionType.RUN_SHELL_COMMAND, "Write-Output hi", working_dir=str(tmp_path)),
        approved=True,
        session_id="s1",
    )
    assert res.ok is False and res.decision == "blocked_policy"
    assert "elevated" in (res.error or "").lower()
    assert _FakeSession.instances == []
    assert ex._shell_session is None


def test_shell_falls_back_to_cold_subprocess_when_popen_monkeypatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    calls: list[list[str]] = []

    class _FakeProc:
        returncode = 0

        def __init__(self) -> None:
            self.stdout = io.BytesIO(b"cold sk-1234567890abcdefXYZ")

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def poll(self) -> int:
            return 0

    def fake_popen(args: list[str], **_kwargs: Any) -> _FakeProc:
        calls.append(list(args))
        return _FakeProc()

    _FakeSession.instances.clear()
    monkeypatch.setattr(executor_mod, "PersistentPowerShellSession", _FakeSession)
    monkeypatch.setattr(executor_mod.subprocess, "Popen", fake_popen)
    ex, store, _ = _make_executor(tmp_path)
    res = ex.execute(
        _proposal(ActionType.RUN_SHELL_COMMAND, "Write-Output hi", working_dir=str(tmp_path)),
        approved=True,
        session_id="s1",
    )
    assert res.ok, res.error
    assert _FakeSession.instances == [] and ex._shell_session is None
    assert calls and calls[0][-1] == "Write-Output hi"
    assert "[REDACTED]" in res.output and "sk-1234567890abcdefXYZ" not in res.output
    store.close()


# --------------------------------------------------- adversarial review fixes ---


def test_list_windows_blocked_when_manual_privacy_shield_on(tmp_path: Path) -> None:
    ex, store, _ = _make_executor(tmp_path)
    ex._policy._privacy.set_manual_shield(True)
    res = ex.execute(
        _proposal(ActionType.LIST_WINDOWS, json.dumps({"max_windows": 5})),
        approved=True,
        session_id="s1",
    )
    assert res.ok is False and res.decision == "blocked_policy"
    assert "Privacy Shield" in (res.error or "")
    assert _audit_rows(store)[-1]["decision"] == "blocked_policy"
    store.close()


def test_focus_window_refuses_elevated_uipi_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows: list[WindowInfo] = [_make_win("app.exe", "Elevated App", hwnd=123)]
    monkeypatch.setattr("ima.vision.capture.list_windows_zorder", lambda *, max_windows=32: windows)
    focused: list[Any] = []

    def fake_focus(target: Any) -> tuple[bool, str, str | None]:
        focused.append(target)
        return True, "Focused", None

    monkeypatch.setattr(executor_mod, "focus_window_by_target", fake_focus)
    ex, store, _ = _make_executor(tmp_path, elevated_check_fn=lambda h: h == 123)
    res = ex.execute(
        _proposal(ActionType.FOCUS_WINDOW, json.dumps({"target": "Elevated App"})),
        approved=True,
        session_id="s1",
    )
    assert res.ok is False and res.decision == "blocked_uipi"
    assert focused == []
    row = _audit_rows(store)[-1]
    assert row["decision"] == "blocked_policy"
    assert row["result_status"] == "blocked_uipi"
    store.close()


def test_build_gui_payload_row_resolution_updates_policy_metadata(tmp_path: Path) -> None:
    ex, store, _ = _make_executor(tmp_path)
    win = _make_win()
    table = UIElementTable(
        [
            UIElement(id="#1", role="ListItem", name="Saved logins", rect=(10, 10, 300, 40)),
            UIElement(id="#2", role="Button", name="Reveal password", rect=(280, 12, 24, 24)),
        ]
    )
    cap = CaptureResult(
        window=win,
        image_bytes=b"",
        width=800,
        height=600,
        window_rect=(0, 0, 800, 600),
        ui_elements=table,
    )
    prop = _build_action_proposal(
        {
            "id": "tc1",
            "name": "click",
            "arguments": {
                "element_id": "#1",
                "element_name": "Saved logins",
                "element_role": "ListItem",
            },
        },
        cap,
    )
    assert prop is not None
    data = json.loads(prop.payload)
    assert data["element_id"] == "#2"
    assert data["element_name"] == "Reveal password"
    assert data["element_role"] == "Button"
    assert data["rect"] == [280, 12, 24, 24]
    assert (data["x"], data["y"]) == (292, 24)
    decision = ex._policy.evaluate(prop)
    assert decision.allowed is False and decision.tier == PermissionTier.HARD_BLOCKED
    assert "password" in decision.reason.lower()
    store.close()


def test_patch_file_replace_all_string_false_is_false(tmp_path: Path) -> None:
    cap = CaptureResult(
        window=_make_win(),
        image_bytes=b"",
        width=800,
        height=600,
        window_rect=(0, 0, 800, 600),
    )

    def build(value: Any) -> dict[str, Any]:
        prop = _build_action_proposal(
            {
                "id": "tc1",
                "name": "patch_file",
                "arguments": {
                    "path": str(tmp_path / "a.txt"),
                    "old_text": "old",
                    "new_text": "new",
                    "replace_all": value,
                },
            },
            cap,
        )
        assert prop is not None
        return json.loads(prop.payload)

    assert build("false")["replace_all"] is False
    assert build(False)["replace_all"] is False
    assert build("true")["replace_all"] is True
    assert build(True)["replace_all"] is True


async def test_read_clipboard_turn_suppresses_tts(
    qtbot: Any, tmp_path: Path
) -> None:
    from PIL import Image

    from ima.audio.tts import LocalTTS
    from ima.audio.wake_word import WakeWordListener
    from ima.config import ImaSettings
    from ima.main import ImaController
    from ima.vision.capture import ScreenCapturer
    from ima.vision.change_gate import ChangeGate
    from ima.vision.privacy_guard import PrivacyGuard

    class _NoopHotkey:
        def register(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        def unregister(self) -> None:
            return None

    class _ClipGateway:
        model = "clip-test"

        def __init__(self) -> None:
            self._round = 0

        async def stream_chat(self, messages: Any, tools: Any = None, **kwargs: Any):
            if self._round == 0:
                self._round += 1
                yield {"type": "tool_call", "id": "tc1", "name": "read_clipboard", "arguments": {}}
                yield {"type": "done"}
            else:
                yield {"type": "delta", "content": "Clipboard says: CLIPBOARD_SUPER_SECRET_VALUE"}
                yield {"type": "done"}

        def abort(self) -> None:
            pass

        async def aclose(self) -> None:
            pass

    settings = ImaSettings(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "ima.db",
        screenshots_dir=tmp_path / "data" / "shots",
        audit_jsonl_path=tmp_path / "data" / "logs" / "audit.jsonl",
        allowed_project_roots=[str(tmp_path)],
        allowed_read_roots=[str(tmp_path)],
        tts_enabled=True,
        wake_word_enabled=False,
        instant_commands_enabled=False,
        guide_refine_enabled=False,
        agent_settle_ms=0,
        telemetry_enabled=False,
    )
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    win = _make_win()
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win,
        grab_fn=lambda _rect: Image.new("RGB", (320, 240)),
    )
    policy = ActionPolicy(settings, privacy_guard=privacy)
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win,
        clipboard=_FakeClipboard("CLIPBOARD_SUPER_SECRET_VALUE"),
        pointer_backend=_FakePointer(),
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
        gateway_client=_ClipGateway(),
        tts=LocalTTS(enabled=True, backends=[]),
        wake_word=WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
        change_gate=ChangeGate(),
    )
    for widget in (
        controller.orb,
        controller.hud,
        controller.safety_sheet,
        controller.history_drawer,
        controller.tray.settings_dialog,
        controller.guide_overlay,
    ):
        qtbot.addWidget(widget)

    tts_calls: list[str] = []

    class _DummyStream:
        def push(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def finish(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def abort(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    controller._begin_tts_gen = lambda: (tts_calls.append("begin"), 1)[1]
    controller._open_tts_stream = lambda *_a, **_k: (tts_calls.append("open"), _DummyStream())[1]
    controller._run_speak_tts_tracked = lambda *_a, **_k: (tts_calls.append("speak"), None)[1]
    controller._run_speech_stream_tracked = lambda *_a, **_k: (tts_calls.append("stream"), None)[1]

    def fake_schedule(coro: Any = None) -> None:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None

    controller._schedule_coro = fake_schedule

    try:
        reply = await controller.submit_prompt("can you check my clipboard contents")
        assert reply is not None
        assert "CLIPBOARD_SUPER_SECRET_VALUE" in reply.text
        assert reply.spoken_text == "I checked your clipboard."
        assert tts_calls == []
    finally:
        await controller.aclose()
        controller.tray.cleanup()
        store.close()
