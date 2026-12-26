"""Unit tests for Tier 3 Wave 1 Lane 2: Loopback CDP, Window Control, Instant Router & Policy."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ima.actions.browser_cdp import (
    CdpSecurityError,
    LoopbackWebSocket,
    browser_act,
    browser_navigate,
    browser_read_dom,
    browser_tabs,
    clear_cdp_availability_cache,
    get_cdp_port,
    is_blocked_browser_url,
    is_cdp_available,
    validate_loopback_host,
    validate_loopback_url,
)
from ima.actions.desktop_tools import window_control_action
from ima.actions.instant import (
    InstantCommandMatcher,
    is_non_visual_instant_text,
    match_uia_button,
)
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.models import ActionProposal, ActionType, PermissionTier, WindowInfo
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import UIElement, UIElementTable


def _make_settings(tmp_path: Path) -> ImaSettings:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    return ImaSettings(
        project_root=root,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "ima.db",
        screenshots_dir=tmp_path / "data" / "shots",
        audit_jsonl_path=tmp_path / "data" / "logs" / "audit.jsonl",
        allowed_project_roots=[str(root)],
        allowed_read_roots=[str(root)],
    )


def _prop(
    action_type: ActionType,
    payload: str | dict[str, Any] = "",
    *,
    label: str = "Test action",
    window: WindowInfo | None = None,
) -> ActionProposal:
    raw = json.dumps(payload) if isinstance(payload, dict) else payload
    return ActionProposal(
        id="t3-prop-1",
        action_type=action_type,
        tier=PermissionTier.READ_ONLY,  # untrusted claim
        payload=raw,
        label=label,
        target_window=window,
        requires_approval=False,  # untrusted claim
    )


def _browser_win(title: str = "Docs - Google Chrome", proc: str = "chrome.exe") -> WindowInfo:
    return WindowInfo(hwnd=5050, process_name=proc, title=title, rect=(0, 0, 1920, 1080))


# ===================================================================== Models


def test_action_type_tier3_enum_values() -> None:
    assert ActionType.WINDOW_CONTROL.value == "window_control"
    assert ActionType.BROWSER_TABS.value == "browser_tabs"
    assert ActionType.BROWSER_NAVIGATE.value == "browser_navigate"
    assert ActionType.BROWSER_READ_DOM.value == "browser_read_dom"
    assert ActionType.BROWSER_ACT.value == "browser_act"


# ==================================================================== CDP API


def test_cdp_loopback_validation_and_port_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for ok_host in ("127.0.0.1", "localhost", "LOCALHOST", "::1", "[::1]"):
        assert validate_loopback_host(ok_host) in ("127.0.0.1", "localhost", "::1")

    for bad_host in ("0.0.0.0", "192.168.1.50", "10.0.0.1", "example.com", "127.0.0.1@evil.com", ""):
        with pytest.raises(CdpSecurityError):
            validate_loopback_host(bad_host)

    assert validate_loopback_url("ws://127.0.0.1:9222/devtools/page/1")
    assert validate_loopback_url("http://localhost:9222/json")
    for bad_url in (
        "ws://192.168.1.10:9222/devtools/page/1",
        "ws://evil.example:9222/devtools/page/1",
        "ws://user:pass@127.0.0.1:9222/devtools/page/1",
        "https://127.0.0.1:9222/json",
    ):
        with pytest.raises(CdpSecurityError):
            validate_loopback_url(bad_url)

    monkeypatch.delenv("IMA_CDP_PORT", raising=False)
    assert get_cdp_port() == 9222
    monkeypatch.setenv("IMA_CDP_PORT", "9333")
    assert get_cdp_port() == 9333
    assert get_cdp_port(9444) == 9444
    with pytest.raises(ValueError):
        get_cdp_port(70000)


def test_is_cdp_available_fast_cache_and_non_loopback_refusal() -> None:
    clear_cdp_availability_cache()
    calls: list[tuple[str, int, float]] = []
    clock = [100.0]

    def fake_probe(host: str, port: int, timeout_s: float) -> bool:
        calls.append((host, port, timeout_s))
        return True

    assert is_cdp_available(port=9222, timeout_s=0.15, probe_fn=fake_probe, monotonic_fn=lambda: clock[0]) is True
    assert len(calls) == 1

    # Within TTL -> cached hit, zero probe calls
    clock[0] = 100.5
    assert is_cdp_available(port=9222, timeout_s=0.15, probe_fn=fake_probe, monotonic_fn=lambda: clock[0]) is True
    assert len(calls) == 1

    # Past TTL -> re-probes
    clock[0] = 103.0
    assert is_cdp_available(port=9222, timeout_s=0.15, probe_fn=fake_probe, monotonic_fn=lambda: clock[0]) is True
    assert len(calls) == 2

    # Non-loopback host is hard-refused
    with pytest.raises(CdpSecurityError):
        is_cdp_available(port=9222, host="192.168.1.5", probe_fn=fake_probe)


def test_loopback_websocket_rfc6455_roundtrip() -> None:
    """Exercise LoopbackWebSocket over a real 127.0.0.1 ephemeral socket."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    received_reqs: list[dict[str, Any]] = []

    def _ws_server() -> None:
        conn, _ = srv.accept()
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            headers = data.decode("latin-1")
            key = ""
            for line in headers.split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            )
            conn.sendall(resp.encode("ascii"))

            # Read masked client frame
            b1, b2 = conn.recv(2)
            assert b1 == 0x81 and (b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", conn.recv(2))[0]
            mask = conn.recv(4)
            payload = bytearray()
            while len(payload) < length:
                payload.extend(conn.recv(length - len(payload)))
            unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            req = json.loads(unmasked.decode("utf-8"))
            received_reqs.append(req)

            # First send an unrelated CDP event, then the real reply
            for msg in (
                {"method": "Page.frameStartedLoading", "params": {}},
                {"id": req["id"], "result": {"frameId": "F1"}},
            ):
                raw = json.dumps(msg).encode("utf-8")
                frame = bytes([0x81, len(raw)]) + raw
                conn.sendall(frame)
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=_ws_server, daemon=True)
    t.start()
    with LoopbackWebSocket(f"ws://127.0.0.1:{port}/devtools/page/T1", timeout_s=2.0) as ws:
        out = ws.send_cdp("Page.navigate", {"url": "https://example.com"})
    t.join(timeout=2.0)
    assert out == {"frameId": "F1"}
    assert received_reqs[0]["method"] == "Page.navigate"

    with pytest.raises(CdpSecurityError):
        LoopbackWebSocket("ws://10.0.0.5:9222/devtools/page/1")


def test_browser_tabs_list_new_switch_close_and_privacy(tmp_path: Path) -> None:
    guard = PrivacyGuard(_make_settings(tmp_path))
    tabs_payload = [
        {"id": "T1", "type": "page", "title": "GitHub", "url": "https://github.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1"},
        {"id": "T2", "type": "page", "title": "InPrivate Banking", "url": "https://bank.example", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T2"},
        {"id": "BG1", "type": "background_page", "title": "Extension", "url": "chrome-extension://abc"},
    ]
    seen_calls: list[tuple[str, str]] = []

    def fake_http(method: str, path: str, _timeout: float) -> tuple[int, str]:
        seen_calls.append((method, path))
        if path == "/json":
            return 200, json.dumps(tabs_payload)
        if path.startswith("/json/new"):
            if method == "PUT":
                return 405, ""  # exercise GET fallback
            return 200, json.dumps({"id": "T3", "url": "https://example.com"})
        if path == "/json/activate/T1":
            return 200, "Target activated"
        if path == "/json/close/T1":
            return 200, "Target is closing"
        return 404, "not found"

    # list masks private tabs and skips background_page
    res_list = browser_tabs("list", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_list.ok is True
    assert "GitHub" in res_list.output
    assert "[privacy-masked]" in res_list.output
    assert "InPrivate" not in res_list.output
    assert "Extension" not in res_list.output

    # new with PUT->GET fallback
    res_new = browser_tabs("new", url="https://example.com", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_new.ok is True and "T3" in res_new.output
    assert ("PUT", "/json/new?https://example.com") in seen_calls
    assert ("GET", "/json/new?https://example.com") in seen_calls

    # new blocks unsafe URL
    res_bad = browser_tabs("new", url="javascript:alert(1)", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_bad.ok is False and "javascript" in (res_bad.error or "").lower()

    # switch to normal tab succeeds, switch to private tab blocked
    res_sw = browser_tabs("switch", tab_id="T1", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_sw.ok is True and "T1" in res_sw.output
    res_sw_priv = browser_tabs("switch", tab_id="T2", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_sw_priv.ok is False

    # close tab
    res_cl = browser_tabs("close", tab_id="T1", port=9222, privacy_guard=guard, http_fn=fake_http)
    assert res_cl.ok is True and "Closed tab id=T1" in res_cl.output

    # non-loopback host hard-refused
    res_ext = browser_tabs("list", host="192.168.1.99", privacy_guard=guard, http_fn=fake_http)
    assert res_ext.ok is False and "loopback" in (res_ext.error or "").lower()


def test_browser_navigate_blocks_unsafe_urls_and_privacy(tmp_path: Path) -> None:
    guard = PrivacyGuard(_make_settings(tmp_path))
    tabs = [
        {
            "id": "T1",
            "type": "page",
            "title": "Docs",
            "url": "https://docs.python.org",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1",
        }
    ]
    cdp_calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_http(_m: str, path: str, _t: float) -> tuple[int, str]:
        return (200, json.dumps(tabs)) if path == "/json" else (404, "")

    def fake_cdp(ws_url: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        cdp_calls.append((ws_url, method, params))
        return {"frameId": "F1"}

    for blocked_url in (
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "chrome://settings/passwords",
        "chrome://password-manager/passwords",
        "edge://settings/passwords",
        "data:text/html,<h1>x</h1>",
        "https://my-online-banking.example/login",
    ):
        res = browser_navigate(blocked_url, privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_cdp)
        assert res.ok is False, blocked_url
        assert is_blocked_browser_url(blocked_url, require_http=True) or "banking" in blocked_url

    assert cdp_calls == []

    # Valid https navigation succeeds
    ok_res = browser_navigate("https://example.com/docs", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_cdp)
    assert ok_res.ok is True
    assert cdp_calls == [("ws://127.0.0.1:9222/devtools/page/T1", "Page.navigate", {"url": "https://example.com/docs"})]

    # Rogue non-loopback webSocketDebuggerUrl refused
    evil_tabs = [{**tabs[0], "webSocketDebuggerUrl": "ws://evil.com:9222/devtools/page/T1"}]
    evil_res = browser_navigate(
        "https://example.com",
        privacy_guard=guard,
        http_fn=lambda _m, _p, _t: (200, json.dumps(evil_tabs)),
        cdp_call_fn=fake_cdp,
    )
    assert evil_res.ok is False and "loopback" in (evil_res.error or "").lower()


def test_browser_read_dom_and_act_password_and_privacy_guards(tmp_path: Path) -> None:
    clear_cdp_availability_cache()
    guard = PrivacyGuard(_make_settings(tmp_path))
    tabs = [
        {
            "id": "T1",
            "type": "page",
            "title": "Example App",
            "url": "https://example.com",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1",
        },
        {
            "id": "T_PRIV",
            "type": "page",
            "title": "Incognito - Private Browsing",
            "url": "https://example.com/private",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T_PRIV",
        },
    ]
    eval_scripts: list[str] = []

    def fake_http(_m: str, path: str, _t: float) -> tuple[int, str]:
        return (200, json.dumps(tabs)) if path == "/json" else (404, "")

    def fake_dom_cdp(_ws: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "Runtime.evaluate"
        eval_scripts.append(params["expression"])
        return {
            "result": {
                "value": {
                    "title": "Example App",
                    "url": "https://example.com",
                    "cookies": "session=LEAKED",
                    "localStorage": {"tok": "LEAKED"},
                    "elements": [
                        {"id": "d1", "tag": "button", "type": "", "label": "New Tab", "value": "", "is_password": False},
                        {"id": "d2", "tag": "input", "type": "text", "label": "Search", "value": "ima", "is_password": False},
                        {"id": "d3", "tag": "input", "type": "password", "label": "Password", "value": "hunter2", "is_password": True},
                    ],
                    "text": "Welcome to Example App. Token sk-secret123456789012345",
                }
            }
        }

    # Privacy-blocked tab refused BEFORE any JS evaluation
    priv_res = browser_read_dom(tab_id="T_PRIV", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_dom_cdp)
    assert priv_res.ok is False
    assert eval_scripts == []

    # Normal tab extracts compact DOM, hard-blanks password & ignores cookies/storage
    dom_res = browser_read_dom(tab_id="T1", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_dom_cdp)
    assert dom_res.ok is True
    assert '[d1] button "New Tab"' in dom_res.output
    assert '[d2] input[text] "Search" val="ima"' in dom_res.output
    assert '[d3] input[password] "[REDACTED]"' in dom_res.output
    assert "hunter2" not in dom_res.output
    assert "LEAKED" not in dom_res.output
    assert "sk-secret123456789012345" not in dom_res.output
    # Verify our generated JS never accesses document.cookie, localStorage, or sessionStorage
    assert "document.cookie" not in eval_scripts[0]
    assert "localStorage" not in eval_scripts[0]
    assert "sessionStorage" not in eval_scripts[0]

    # browser_act refuses cached password id [d3] AND password CSS selectors without touching CDP!
    act_calls: list[dict[str, Any]] = []

    def fake_act_cdp(_ws: str, _method: str, params: dict[str, Any]) -> dict[str, Any]:
        act_calls.append(params)
        return {"result": {"value": {"ok": True, "msg": "Clicked d1"}}}

    pw_res_id = browser_act("fill", "d3", value="abc", tab_id="T1", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_act_cdp)
    assert pw_res_id.ok is False and "password" in (pw_res_id.error or "").lower()

    pw_res_sel = browser_act("fill", 'input[type="password"]', value="abc", tab_id="T1", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_act_cdp)
    assert pw_res_sel.ok is False and "password" in (pw_res_sel.error or "").lower()
    assert act_calls == []

    # Live DOM password refusal also respected
    live_pw = browser_act(
        "fill",
        "#mystery",
        value="abc",
        tab_id="T1",
        privacy_guard=guard,
        http_fn=fake_http,
        cdp_call_fn=lambda _w, _m, _p: {"result": {"value": {"ok": False, "blocked_password": True, "error": "password blocked"}}},
    )
    assert live_pw.ok is False and "password" in (live_pw.error or "").lower()

    # Normal click succeeds
    ok_act = browser_act("click", "[d1]", tab_id="T1", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_act_cdp)
    assert ok_act.ok is True and "Clicked d1" in ok_act.output

    # Privacy-blocked tab refused on browser_act
    priv_act = browser_act("click", "d1", tab_id="T_PRIV", privacy_guard=guard, http_fn=fake_http, cdp_call_fn=fake_act_cdp)
    assert priv_act.ok is False


# ============================================================ Window Control


class _FakeUser32:
    def __init__(self, fg_hwnd: int = 100) -> None:
        self.fg_hwnd = fg_hwnd
        self.calls: list[tuple[Any, ...]] = []

    def GetForegroundWindow(self) -> int:
        return self.fg_hwnd

    def ShowWindow(self, hwnd: int, cmd: int) -> int:
        self.calls.append(("ShowWindow", hwnd, cmd))
        return 1

    def SetWindowPos(self, hwnd: int, after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
        self.calls.append(("SetWindowPos", hwnd, x, y, w, h, flags))
        return 1

    def PostMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        self.calls.append(("PostMessageW", hwnd, msg, wparam, lparam))
        return 1


def test_window_control_action_ops_and_snapping() -> None:
    u32 = _FakeUser32(fg_hwnd=200)
    wins = [
        WindowInfo(hwnd=101, process_name="chrome.exe", title="Docs - Chrome", rect=(0, 0, 800, 600)),
        WindowInfo(hwnd=200, process_name="notepad.exe", title="notes.txt", rect=(0, 0, 800, 600)),
    ]

    ok, out, err = window_control_action("minimize", user32=u32)
    assert ok and err is None and "hwnd=200" in out
    assert u32.calls[-1] == ("ShowWindow", 200, 6)

    ok, out, _ = window_control_action("maximize", target="chrome", windows=wins, user32=u32)
    assert ok and "hwnd=101" in out
    assert u32.calls[-1] == ("ShowWindow", 101, 3)

    ok, _, _ = window_control_action("restore", hwnd=101, user32=u32)
    assert ok and u32.calls[-1] == ("ShowWindow", 101, 9)

    # snap_left and snap_right split the work area cleanly
    ok, out_l, _ = window_control_action(
        "snap_left", hwnd=101, work_area_fn=lambda _h: (0, 0, 1920, 1040), user32=u32
    )
    assert ok and "(0,0,960,1040)" in out_l
    assert u32.calls[-2] == ("ShowWindow", 101, 9)
    assert u32.calls[-1][:6] == ("SetWindowPos", 101, 0, 0, 960, 1040)

    ok, out_r, _ = window_control_action(
        "snap_right", hwnd=101, work_area_fn=lambda _h: (100, 20, 2020, 1060), user32=u32
    )
    assert ok and "(1060,20,960,1040)" in out_r
    assert u32.calls[-1][:6] == ("SetWindowPos", 101, 1060, 20, 960, 1040)

    # close sends WM_CLOSE (0x0010)
    ok, out_c, _ = window_control_action("close", hwnd=200, user32=u32)
    assert ok and "close" in out_c.lower()
    assert u32.calls[-1] == ("PostMessageW", 200, 0x0010, 0, 0)

    # Invalid op and missing target rejected cleanly
    bad_op, _, err_op = window_control_action("explode", hwnd=200, user32=u32)
    assert not bad_op and err_op
    bad_t, _, err_t = window_control_action("minimize", target="nonexistent", windows=wins, user32=u32)
    assert not bad_t and "No visible window" in (err_t or "")


# ============================================================ Instant Router


@pytest.mark.parametrize(
    ("utterance", "expected_action", "expected_key_or_op"),
    [
        # Tabs & browser nav
        ("new tab", ActionType.PRESS_KEY, "Ctrl+T"),
        ("open a new tab", ActionType.PRESS_KEY, "Ctrl+T"),
        ("close tab", ActionType.PRESS_KEY, "Ctrl+W"),
        ("reopen tab", ActionType.PRESS_KEY, "Ctrl+Shift+T"),
        ("next tab", ActionType.PRESS_KEY, "Ctrl+Tab"),
        ("previous tab", ActionType.PRESS_KEY, "Ctrl+Shift+Tab"),
        ("go back", ActionType.PRESS_KEY, "Alt+Left"),
        ("go forward", ActionType.PRESS_KEY, "Alt+Right"),
        ("refresh", ActionType.PRESS_KEY, "Ctrl+R"),
        ("reload", ActionType.PRESS_KEY, "Ctrl+R"),
        ("address bar", ActionType.PRESS_KEY, "Ctrl+L"),
        # Scroll, edit, zoom, keys
        ("scroll to top", ActionType.PRESS_KEY, "Ctrl+Home"),
        ("scroll to bottom", ActionType.PRESS_KEY, "Ctrl+End"),
        ("undo", ActionType.PRESS_KEY, "Ctrl+Z"),
        ("redo", ActionType.PRESS_KEY, "Ctrl+Y"),
        ("zoom in", ActionType.PRESS_KEY, "Ctrl+="),
        ("zoom out", ActionType.PRESS_KEY, "Ctrl+-"),
        ("reset zoom", ActionType.PRESS_KEY, "Ctrl+0"),
        ("press enter", ActionType.PRESS_KEY, "Enter"),
        ("press escape", ActionType.PRESS_KEY, "Escape"),
        ("press space", ActionType.PRESS_KEY, "Space"),
        ("press tab", ActionType.PRESS_KEY, "Tab"),
        ("press backspace", ActionType.PRESS_KEY, "Backspace"),
        # Media
        ("play", ActionType.PRESS_KEY, "media_play_pause"),
        ("pause", ActionType.PRESS_KEY, "media_play_pause"),
        ("volume up", ActionType.PRESS_KEY, "volume_up"),
        ("volume down", ActionType.PRESS_KEY, "volume_down"),
        ("mute audio", ActionType.PRESS_KEY, "volume_mute"),
        # Window control
        ("minimize", ActionType.WINDOW_CONTROL, "minimize"),
        ("minimize window", ActionType.WINDOW_CONTROL, "minimize"),
        ("maximize", ActionType.WINDOW_CONTROL, "maximize"),
        ("restore window", ActionType.WINDOW_CONTROL, "restore"),
        ("snap left", ActionType.WINDOW_CONTROL, "snap_left"),
        ("snap right", ActionType.WINDOW_CONTROL, "snap_right"),
        ("close window", ActionType.WINDOW_CONTROL, "close"),
    ],
)
def test_expanded_zero_llm_instant_commands(
    utterance: str,
    expected_action: ActionType,
    expected_key_or_op: str,
) -> None:
    matcher = InstantCommandMatcher()
    m = matcher.match(utterance)
    assert m is not None, utterance
    assert m.action_type == expected_action
    prop = m.to_proposal(_browser_win())
    payload = json.loads(prop.payload)
    if expected_action == ActionType.PRESS_KEY:
        assert m.args["keys"] == expected_key_or_op
        assert payload["keys"] == expected_key_or_op
    else:
        assert m.args["op"] == expected_key_or_op
        assert payload["op"] == expected_key_or_op


def test_instant_scroll_and_targeted_window_control() -> None:
    matcher = InstantCommandMatcher()
    win = _browser_win()

    m_up = matcher.match("scroll up")
    assert m_up is not None and m_up.action_type == ActionType.SCROLL and m_up.args["dy"] > 0
    p_up = json.loads(m_up.to_proposal(win).payload)
    assert p_up["x"] == 960 and p_up["y"] == 540 and p_up["dy"] > 0

    m_down = matcher.match("please scroll down 8")
    assert m_down is not None and m_down.action_type == ActionType.SCROLL and m_down.args["dy"] == -8

    m_min = matcher.match("minimize chrome")
    assert m_min is not None and m_min.action_type == ActionType.WINDOW_CONTROL
    assert m_min.args == {"op": "minimize", "target": "chrome"}

    m_snap = matcher.match("snap notepad left")
    assert m_snap is not None and m_snap.action_type == ActionType.WINDOW_CONTROL
    assert m_snap.args == {"op": "snap_left", "target": "notepad"}

    # Ambiguous / conversational phrases still fall through to VLM
    for conv in ("minimize the error and fix it", "close the tab and open settings", "scroll down until you see pricing"):
        assert matcher.match(conv) is None, conv


def test_match_uia_button_unambiguous_ambiguous_and_password() -> None:
    win = _browser_win()
    table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Save", rect=(100, 200, 80, 30)),
            UIElement(id="#2", role="Button", name="Save As", rect=(200, 200, 90, 30)),
            UIElement(id="#3", role="Button", name="Cancel", rect=(300, 200, 80, 30)),
            UIElement(id="#4", role="Button", name="Cancel", rect=(400, 200, 80, 30)),
            UIElement(id="#5", role="Button", name="Export PDF", rect=(500, 200, 100, 30)),
            UIElement(id="#6", role="Edit", name="Password", rect=(100, 300, 200, 30)),
            UIElement(id="#7", role="Button", name="DisabledBtn", rect=(100, 350, 80, 30), is_enabled=False),
            UIElement(id="#8", role="Text", name="StaticLabel", rect=(100, 400, 80, 20), is_static=True),
            UIElement(id="#9", role="Button", name="HiddenBtn", rect=(100, 450, 0, 0)),
        ]
    )

    # 1. Exact match ("Save" beats substring overlap with "Save As")
    prop = match_uia_button("click Save", table, window_info=win)
    assert prop is not None
    assert prop.action_type == ActionType.UI_PRESS
    assert prop.target_window == win
    data = json.loads(prop.payload)
    assert data["element_id"] == "#1"
    assert data["element_name"] == "Save"
    assert data["x"] == 140 and data["y"] == 215
    assert data["prefer_uia"] is True

    # 2. Unique substring match
    prop_sub = match_uia_button("hit PDF", table, window_info=win)
    assert prop_sub is not None
    assert json.loads(prop_sub.payload)["element_id"] == "#5"

    # 3. Ambiguous >=2 exact matches -> returns None (fall through to VLM)
    assert match_uia_button("click Cancel", table, window_info=win) is None

    # 4. 0 matches -> returns None
    assert match_uia_button("click Nonexistent", table, window_info=win) is None

    # 5. Password, disabled, static, zero-size -> never matched
    assert match_uia_button("click Password", table, window_info=win) is None
    assert match_uia_button("click DisabledBtn", table, window_info=win) is None
    assert match_uia_button("click StaticLabel", table, window_info=win) is None
    assert match_uia_button("click HiddenBtn", table, window_info=win) is None

    # 6. Bare keyboard key via "press enter" does not hijack keyboard shortcut
    assert match_uia_button("press enter", table, window_info=win) is None

    # 7. Multi-step conversational utterance falls through
    assert match_uia_button("click Save and close the window", table, window_info=win) is None


def test_is_non_visual_instant_text_and_zero_side_effects() -> None:
    matcher = InstantCommandMatcher()
    assert matcher._last_match is None

    for text in (
        "new tab",
        "scroll down",
        "snap left",
        "minimize window",
        "volume up",
        "mute audio",
        "open notepad",
        "list windows",
        "stop",
        "work mode",
    ):
        assert is_non_visual_instant_text(text, matcher=matcher) is True, text
    assert matcher._last_match is None

    for visual_or_vlm in (
        "click Save",
        "press Submit",
        "what is on my screen?",
        "explain why this circuit oscillates",
        "",
    ):
        assert is_non_visual_instant_text(visual_or_vlm, matcher=matcher) is False, visual_or_vlm


def test_expanded_instant_latency_stays_sub_millisecond() -> None:
    matcher = InstantCommandMatcher()
    samples = ["new tab", "scroll down", "snap left", "close window", "volume up", "undo", "what is on screen"]
    t0 = time.perf_counter()
    for _ in range(100):
        for s in samples:
            matcher.match(s)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert (elapsed_ms / (100 * len(samples))) < 1.0


# ============================================================ Policy Matrix


def test_policy_window_control_tiers(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    win = _browser_win()
    strict = ActionPolicy(settings, security_tier="strict")
    balanced = ActionPolicy(settings, security_tier="balanced")
    turbo = ActionPolicy(settings, security_tier="turbo")

    for op in ("minimize", "maximize", "restore", "snap_left", "snap_right"):
        p = _prop(ActionType.WINDOW_CONTROL, {"op": op}, label=f"{op} window", window=win)
        d_s = strict.evaluate(p)
        d_b = balanced.evaluate(p)
        d_t = turbo.evaluate(p)
        assert d_s.allowed and d_s.tier == PermissionTier.LOW_IMPACT and d_s.requires_approval is True
        assert d_b.allowed and d_b.tier == PermissionTier.LOW_IMPACT and d_b.requires_approval is False
        assert d_t.allowed and d_t.tier == PermissionTier.LOW_IMPACT and d_t.requires_approval is False

    # close -> Tier 2: ask in Strict & Balanced, auto in Turbo unless risky/admin/terminal
    p_close = _prop(ActionType.WINDOW_CONTROL, {"op": "close"}, label="Close window", window=win)
    assert strict.evaluate(p_close).requires_approval is True
    assert balanced.evaluate(p_close).tier == PermissionTier.STATE_CHANGING
    assert balanced.evaluate(p_close).requires_approval is True
    assert turbo.evaluate(p_close).tier == PermissionTier.STATE_CHANGING
    assert turbo.evaluate(p_close).requires_approval is False

    # Risky or terminal close stays gated even in Turbo
    p_risky = _prop(ActionType.WINDOW_CONTROL, {"op": "close"}, label="Close and Delete", window=win)
    assert turbo.evaluate(p_risky).requires_approval is True
    term_win = WindowInfo(hwnd=9, process_name="powershell.exe", title="PowerShell", rect=(0, 0, 800, 600))
    assert turbo.evaluate(_prop(ActionType.WINDOW_CONTROL, {"op": "close"}, window=term_win)).requires_approval is True

    # Admin console hard-blocked
    admin_win = WindowInfo(hwnd=8, process_name="taskmgr.exe", title="Task Manager", rect=(0, 0, 800, 600))
    d_admin = turbo.evaluate(_prop(ActionType.WINDOW_CONTROL, {"op": "close"}, window=admin_win))
    assert d_admin.allowed is False and d_admin.tier == PermissionTier.HARD_BLOCKED


def test_policy_browser_cdp_tiers_privacy_and_risky_gates(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    privacy = PrivacyGuard(settings)
    win = _browser_win()
    strict = ActionPolicy(settings, privacy_guard=privacy, security_tier="strict")
    balanced = ActionPolicy(settings, privacy_guard=privacy, security_tier="balanced")
    turbo = ActionPolicy(settings, privacy_guard=privacy, security_tier="turbo")

    # Tier 0 auto_read: BROWSER_TABS(list) & BROWSER_READ_DOM
    for p in (
        _prop(ActionType.BROWSER_TABS, {"action": "list"}, window=win),
        _prop(ActionType.BROWSER_READ_DOM, {"tab_id": "T1", "tab_url": "https://docs.python.org"}, window=win),
    ):
        for pol in (strict, balanced, turbo):
            d = pol.evaluate(p)
            assert d.allowed is True and d.tier == PermissionTier.READ_ONLY and d.requires_approval is False

    # BROWSER_TABS(new / switch) -> Tier 1 (auto Balanced/Turbo, ask Strict)
    for op in ("new", "switch"):
        p = _prop(ActionType.BROWSER_TABS, {"action": op, "tab_id": "T1"}, window=win)
        assert strict.evaluate(p).requires_approval is True
        assert balanced.evaluate(p).tier == PermissionTier.LOW_IMPACT
        assert balanced.evaluate(p).requires_approval is False
        assert turbo.evaluate(p).requires_approval is False

    # BROWSER_TABS(close) -> Tier 2 (ask Strict/Balanced, auto Turbo unless risky)
    p_close = _prop(ActionType.BROWSER_TABS, {"action": "close", "tab_id": "T1"}, label="Close tab", window=win)
    assert strict.evaluate(p_close).requires_approval is True
    assert balanced.evaluate(p_close).requires_approval is True
    assert turbo.evaluate(p_close).requires_approval is False

    # BROWSER_NAVIGATE -> blocks unsafe/sensitive URLs; ask Strict/Balanced, auto Turbo
    for bad_url in ("javascript:alert(1)", "file:///C:/Windows/win.ini", "chrome://settings/passwords"):
        d = turbo.evaluate(_prop(ActionType.BROWSER_NAVIGATE, {"url": bad_url}, window=win))
        assert d.allowed is False and d.tier == PermissionTier.HARD_BLOCKED, bad_url

    p_nav = _prop(ActionType.BROWSER_NAVIGATE, {"url": "https://example.com"}, window=win)
    assert balanced.evaluate(p_nav).requires_approval is True
    assert turbo.evaluate(p_nav).requires_approval is False

    # BROWSER_ACT -> hard-blocks password inputs across all tiers
    for pw_payload in (
        {"action": "fill", "selector_or_id": 'input[type="password"]', "value": "x"},
        {"action": "fill", "selector_or_id": "d3", "is_password": True, "value": "x"},
        {"action": "fill", "selector_or_id": "d3", "element_name": "Password", "value": "x"},
    ):
        d = turbo.evaluate(_prop(ActionType.BROWSER_ACT, pw_payload, window=win))
        assert d.allowed is False and d.tier == PermissionTier.HARD_BLOCKED

    # BROWSER_ACT -> gates risky labels & submit action via SafetySheet EVEN IN TURBO
    for risky_lbl in ("Send", "Delete", "Pay", "Buy", "Checkout", "Confirm", "Submit"):
        d = turbo.evaluate(
            _prop(
                ActionType.BROWSER_ACT,
                {"action": "click", "selector_or_id": "d1", "element_name": risky_lbl},
                label=risky_lbl,
                window=win,
            )
        )
        assert d.allowed is True and d.tier == PermissionTier.STATE_CHANGING and d.requires_approval is True, risky_lbl

    d_sub = turbo.evaluate(
        _prop(ActionType.BROWSER_ACT, {"action": "submit", "selector_or_id": "form#order"}, label="Order", window=win)
    )
    assert d_sub.allowed is True and d_sub.requires_approval is True

    # Non-risky click/scroll -> Tier 1 (auto Balanced/Turbo, ask Strict)
    p_click = _prop(ActionType.BROWSER_ACT, {"action": "click", "selector_or_id": "d1", "element_name": "Next"}, window=win)
    assert strict.evaluate(p_click).requires_approval is True
    assert balanced.evaluate(p_click).requires_approval is False
    assert turbo.evaluate(p_click).requires_approval is False

    # Non-risky fill -> Tier 2 (ask Strict/Balanced, auto Turbo)
    p_fill = _prop(ActionType.BROWSER_ACT, {"action": "fill", "selector_or_id": "d2", "element_name": "Search", "value": "python"}, window=win)
    assert balanced.evaluate(p_fill).requires_approval is True
    assert turbo.evaluate(p_fill).requires_approval is False

    # Non-loopback host in payload hard-blocked
    d_host = turbo.evaluate(_prop(ActionType.BROWSER_READ_DOM, {"host": "10.0.0.5"}, window=win))
    assert d_host.allowed is False and d_host.tier == PermissionTier.HARD_BLOCKED

    # Privacy-blocked tab URL/title hard-blocked
    d_priv_tab = turbo.evaluate(
        _prop(ActionType.BROWSER_READ_DOM, {"tab_title": "Incognito Window", "tab_url": "https://example.com"}, window=win)
    )
    assert d_priv_tab.allowed is False and d_priv_tab.tier == PermissionTier.HARD_BLOCKED

    # Manual Privacy Shield hard-blocks all browser CDP actions
    privacy.set_manual_shield(True)
    for act_type, payload in (
        (ActionType.BROWSER_TABS, {"action": "list"}),
        (ActionType.BROWSER_READ_DOM, {}),
        (ActionType.BROWSER_NAVIGATE, {"url": "https://example.com"}),
        (ActionType.BROWSER_ACT, {"action": "click", "selector_or_id": "d1"}),
    ):
        d = turbo.evaluate(_prop(act_type, payload, window=win))
        assert d.allowed is False and d.tier == PermissionTier.HARD_BLOCKED
