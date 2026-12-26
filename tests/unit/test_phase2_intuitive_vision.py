"""Unit tests for Phase 2A: Intuitive Vision, SoM Overlay, Cursor/Window Context, Hybrid OCR, and read_screen_text."""

from __future__ import annotations

import base64
import io
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

import ima.vision.capture as capture_mod
import ima.vision.ui_elements as ui_mod
from ima.actions.desktop_tools import execute_read_screen_text
from ima.actions.policy import ActionPolicy
from ima.config import ImaSettings
from ima.controller.post_action_verify import (
    compute_uia_viewport_coverage,
    supplement_ocr_if_sparse,
)
from ima.controller.prompt_helpers import (
    _build_action_proposal,
    _format_capture_text_only_message,
    _format_capture_user_message,
    resolve_tool_alias,
)
from ima.controller.tools import READ_SCREEN_TEXT_TOOL_NAME, get_tools_for_mode
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, CaptureResult, PermissionTier, WindowInfo
from ima.vision.capture import ScreenCapturer, get_cursor_pos
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.som_overlay import encode_capture_for_vlm, encode_som_webp, render_som_overlay
from ima.vision.ui_elements import (
    MAX_PROMPT_ELEMENTS,
    MAX_STATIC_TEXT_ELEMENTS,
    MAX_UI_ELEMENTS,
    UIElement,
    UIElementTable,
    build_element_table,
)


def _make_settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    defaults: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "shots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    defaults.update(overrides)
    return ImaSettings(**defaults)


def _png_bytes(size: tuple[int, int] = (400, 300), color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _extract_user_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _extract_image_data_uri(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, list):
        for p in content:
            if isinstance(p, dict) and p.get("type") == "image_url":
                return str(p["image_url"]["url"])
    return ""


# --------------------------- 1. UIA caps, static text, find_element_at_point ---


def test_uia_caps_and_bounded_static_text_never_crowds_interactive() -> None:
    assert MAX_UI_ELEMENTS == 250
    assert MAX_PROMPT_ELEMENTS == 140
    assert MAX_STATIC_TEXT_ELEMENTS == 30

    win = (0, 0, 1920, 1080)
    # 50 static labels followed by 150 interactive buttons -> interactive MUST NOT be crowded out,
    # and static text MUST be capped at 30.
    raw: list[tuple[Any, ...]] = []
    for i in range(50):
        raw.append(("Text", f"Static {i}", (20, 100 + i * 15, 200, 14), True, False, True))
    for i in range(150):
        raw.append(("Button", f"Btn {i}", (300 + (i % 10) * 90, 100 + (i // 10) * 40, 80, 30), False, False, True))

    table = build_element_table(raw, window_rect=win)
    interactive = [el for el in table.elements if not el.is_static]
    statics = [el for el in table.elements if el.is_static]
    assert len(interactive) == 150
    assert len(statics) == MAX_STATIC_TEXT_ELEMENTS
    assert len(table) == 180

    # Verify table accepts up to 250 interactive controls and format_for_prompt defaults to 140
    many_raw = [("Button", f"Action {i}", (10 + (i % 20) * 80, 200 + (i // 20) * 35, 70, 28)) for i in range(260)]
    big_table = build_element_table(many_raw, window_rect=win)
    assert len(big_table) == 250
    assert len(big_table.format_for_prompt().splitlines()) == 140


def test_find_element_at_point_picks_smallest_containing_box() -> None:
    table = UIElementTable(
        [
            UIElement(id="#1", role="ListItem", name="Row", rect=(100, 100, 500, 80)),
            UIElement(id="#2", role="Button", name="Open", rect=(450, 115, 60, 40)),
            UIElement(id="#3", role="Hyperlink", name="Inner Icon", rect=(465, 125, 20, 20)),
            UIElement(id="#4", role="Button", name="Zero", rect=(465, 125, 0, 20)),
        ]
    )
    # Point inside all three -> picks smallest (#3)
    assert table.find_element_at_point(470, 130) == table.get("#3")
    # Point inside #1 and #2 only -> picks #2
    assert table.find_element_at_point(455, 120) == table.get("#2")
    # Point inside #1 only -> picks #1
    assert table.find_element_at_point(150, 140) == table.get("#1")
    # Exclusive right/bottom boundary
    assert table.find_element_at_point(600, 140) is None
    assert table.find_element_at_point(50, 50) is None


# ----------------------------- 2. Set-of-Marks (SoM) overlay & immutability ---


def test_render_som_overlay_does_not_mutate_native_image_and_draws_marks_and_cursor() -> None:
    native = Image.new("RGB", (640, 400), (245, 245, 245))
    before_bytes = native.tobytes()

    table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Save", rect=(100, 50, 80, 30)),
            UIElement(id="#2", role="Edit", name="Search", rect=(105, 52, 80, 30)),  # overlapping box -> collision avoid
            UIElement(id="#3", role="Hyperlink", name="Docs", rect=(300, 200, 90, 24)),
        ],
        window_rect=(0, 0, 640, 400),
    )

    annotated = render_som_overlay(native, table, cursor_pos=(340, 210), max_marks=140)
    assert annotated is not native
    assert native.tobytes() == before_bytes  # native_image strictly untouched
    assert annotated.size == native.size
    assert annotated.tobytes() != before_bytes  # badges & cursor actually drawn

    # Cursor outside window rect still renders cleanly without error
    annotated_outside = render_som_overlay(native, table, cursor_pos=(9999, 9999))
    assert annotated_outside.tobytes() != annotated.tobytes()  # reticle omitted outside window

    webp_bytes = encode_som_webp(native, table, cursor_pos=(340, 210), quality=85)
    assert len(webp_bytes) > 100
    assert native.tobytes() == before_bytes
    with Image.open(io.BytesIO(webp_bytes)) as decoded:
        assert decoded.size == (640, 400)


def test_som_overlay_respects_toggle_and_live_prompt_hint_and_coords(tmp_path: Path) -> None:
    settings_on = _make_settings(tmp_path / "on")
    store = MemoryStore(settings_on.db_path)
    try:
        sid = store.create_session("som-test")
        win_rect = (100, 50, 800, 600)
        # 150 elements so prompt_hint ranking is clearly observable
        raw = [
            ("TabItem", f"Tab {i}", (110 + (i % 15) * 45, 60, 40, 24), False, False, True)
            for i in range(145)
        ]
        raw.append(("Button", "Deploy Production", (400, 400, 140, 36), False, False, True))
        table = build_element_table(raw, window_rect=win_rect)

        native = Image.new("RGB", (800, 600), (235, 235, 235))
        raw_png = _png_bytes((800, 600), (235, 235, 235))
        cap = CaptureResult(
            window=WindowInfo(hwnd=77, process_name="chrome.exe", title="Dashboard", rect=(100, 50, 900, 650)),
            image_bytes=raw_png,
            mime_type="image/png",
            width=800,
            height=600,
            window_rect=win_rect,
            ui_elements=table,
            native_image=native,
            cursor_pos=(450, 415),
            cursor_element_summary="#146 [Button] Deploy Production",
            other_windows=["code.exe: main.py", "notepad.exe: notes.txt"],
            captured_at_monotonic=123.45,
        )

        # Default (som_overlay_enabled not set on settings -> defaults to True via getattr)
        builder_on = ContextBuilder(store, settings_on)
        msgs_on = builder_on.build_messages(sid, "Click Deploy Production now", cap, assistant_mode="work")
        user_txt = _extract_user_text(msgs_on[-1])
        # Active window rect, Cursor line, Other windows line, prompt_hint match, AND @(x,y) coords present!
        assert "[rect=100,50,800x600]" in user_txt
        assert "Cursor: (450,415)" in user_txt
        assert "Deploy Production" in user_txt
        assert "Other windows: code.exe: main.py, notepad.exe: notes.txt" in user_txt
        assert "@(" in user_txt  # include_coords=True wired!
        # SoM image differs from raw_png, while capture.image_bytes & native_image remain untouched
        uri_on = _extract_image_data_uri(msgs_on[-1])
        assert base64.b64encode(raw_png).decode("ascii") not in uri_on
        assert cap.image_bytes == raw_png
        assert cap.native_image is native

        # Explicitly disabling som_overlay_enabled sends raw image bytes
        class _SettingsOff:
            def __getattr__(self, name: str) -> Any:
                if name == "som_overlay_enabled":
                    return False
                return getattr(settings_on, name)

        builder_off = ContextBuilder(store, _SettingsOff())  # type: ignore[arg-type]
        msgs_off = builder_off.build_messages(sid, "Click Deploy Production now", cap, assistant_mode="work")
        uri_off = _extract_image_data_uri(msgs_off[-1])
        assert base64.b64encode(raw_png).decode("ascii") in uri_off

        # Live prompt_helpers call sites also pass prompt_hint + include_coords=True + SoM
        msg_vis = _format_capture_user_message(cap, "Clicked Deploy Production")
        vis_txt = _extract_user_text(msg_vis)
        assert "@(" in vis_txt
        assert "Cursor: (450,415)" in vis_txt
        assert base64.b64encode(raw_png).decode("ascii") not in _extract_image_data_uri(msg_vis)

        msg_txt = _format_capture_text_only_message(cap, "Clicked Deploy Production")
        assert "@(" in _extract_user_text(msg_txt)
    finally:
        store.close()


# --------------------- 3. Cursor awareness & PrivacyGuard other_windows ---


def test_get_cursor_pos_platform_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pos = get_cursor_pos()
        assert pos is None or (isinstance(pos, tuple) and len(pos) == 2 and all(isinstance(v, int) for v in pos))
    monkeypatch.setattr(capture_mod.sys, "platform", "linux")
    assert get_cursor_pos() is None


def test_capture_foreground_populates_cursor_summary_monotonic_and_privacy_filtered_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(tmp_path)
    guard = PrivacyGuard(settings)
    active_win = WindowInfo(hwnd=100, process_name="chrome.exe", title="Docs", rect=(100, 100, 900, 700))

    other_zorder = [
        active_win,  # active window itself -> excluded
        WindowInfo(hwnd=101, process_name="1password.exe", title="Vault", rect=(0, 0, 500, 500)),  # blocked process
        WindowInfo(hwnd=102, process_name="chrome.exe", title="Bank - InPrivate", rect=(0, 0, 500, 500)),  # blocked title
        WindowInfo(hwnd=103, process_name="Code.exe", title="app.py - VS Code", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=104, process_name="notepad.exe", title="todo.txt", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=105, process_name="explorer.exe", title="Downloads", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=106, process_name="slack.exe", title="Engineering", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=107, process_name="spotify.exe", title="Liked Songs", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=108, process_name="discord.exe", title="General", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=109, process_name="calc.exe", title="Calculator", rect=(0, 0, 500, 500)),  # 7th -> trimmed to 6
    ]

    capturer = ScreenCapturer(
        settings,
        guard,
        window_provider=lambda: active_win,
        grab_fn=lambda _rect: Image.new("RGB", (800, 600), (20, 30, 40)),
        other_windows_provider=lambda **_kw: other_zorder,
        cursor_pos_provider=lambda: (250, 220),
    )

    before_t = time.monotonic()
    cap = capturer.capture_foreground(save=False, extract_ui=False)
    after_t = time.monotonic()

    assert before_t <= cap.captured_at_monotonic <= after_t
    assert cap.cursor_pos == (250, 220)
    assert len(cap.other_windows) == 6
    joined = "\n".join(cap.other_windows).lower()
    assert "1password" not in joined
    assert "inprivate" not in joined
    assert "docs" not in joined
    assert "code.exe" in joined
    assert "calc.exe" not in joined  # capped at top 6


def test_capture_foreground_cursor_element_summary_from_uia(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings(tmp_path)
    guard = PrivacyGuard(settings)
    active_win = WindowInfo(hwnd=200, process_name="app.exe", title="Demo", rect=(0, 0, 800, 600))

    fake_table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Submit Form", rect=(100, 100, 120, 40)),
        ],
        window_rect=(0, 0, 800, 600),
    )
    monkeypatch.setattr(capture_mod, "extract_ui_elements", lambda *_a, **_k: fake_table)
    monkeypatch.setattr(capture_mod, "get_foreground_window", lambda: active_win)
    monkeypatch.setattr(capture_mod, "list_windows_zorder", lambda **_kw: [])
    monkeypatch.setattr(capture_mod, "_fast_grab_with_rect", lambda _r: (Image.new("RGB", (800, 600), (1, 2, 3)), (0, 0, 800, 600)))
    # Bypass live win32gui check when foreground window matches
    monkeypatch.setattr(capture_mod.sys, "platform", "linux")

    capturer = ScreenCapturer(
        settings,
        guard,
        window_provider=capture_mod.get_foreground_window,
        cursor_pos_provider=lambda: (150, 120),
    )
    cap = capturer.capture_foreground(save=False, extract_ui=True)
    assert cap.cursor_pos == (150, 120)
    assert cap.cursor_element_summary == "#1 [Button] Submit Form"


# ----------------- 4. Hybrid WinRT OCR coverage & read_screen_text Tier-0 ---


def test_hybrid_ocr_triggers_when_toolbar_dense_but_viewport_uncovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win_rect = (0, 0, 1000, 800)
    # 12 toolbar buttons in top 50px strip -> >=8 UIA controls, but only ~6% viewport coverage (<50%)
    toolbar_els = [
        UIElement(id=f"#{i + 1}", role="Button", name=f"Tool {i}", rect=(i * 80, 10, 70, 35))
        for i in range(12)
    ]
    table = UIElementTable(toolbar_els, window_rect=win_rect)
    cov = compute_uia_viewport_coverage(table, win_rect)
    assert cov < 0.10

    ocr_spans = [
        {"text": "Invoice Total: $420.00", "left": 200, "top": 350, "right": 520, "bottom": 385},
        {"text": "Download PDF", "left": 200, "top": 420, "right": 360, "bottom": 455},
    ]
    monkeypatch.setattr("ima.controller.post_action_verify.ocr_image_spans", lambda _b: ocr_spans)

    cap = CaptureResult(
        window=WindowInfo(hwnd=9, process_name="chrome.exe", title="PDF Viewer", rect=(0, 0, 1000, 800)),
        image_bytes=b"fake-bytes",
        mime_type="image/webp",
        width=1000,
        height=800,
        window_rect=win_rect,
        ui_elements=table,
    )
    added = supplement_ocr_if_sparse(cap, sparse_threshold=8)
    assert added == 2
    assert len(cap.ui_elements) == 14
    assert any(el.role == "OCR" and "Invoice Total" in el.name for el in cap.ui_elements)

    # When UIA covers >50% of viewport AND has >=8 controls, OCR is NOT invoked
    called = {"n": 0}
    monkeypatch.setattr(
        "ima.controller.post_action_verify.ocr_image_spans",
        lambda _b: called.__setitem__("n", called["n"] + 1) or ocr_spans,
    )
    dense_covered = UIElementTable(
        [UIElement(id=f"#{i + 1}", role="ListItem", name=f"Row {i}", rect=(0, i * 80, 1000, 75)) for i in range(10)],
        window_rect=win_rect,
    )
    assert compute_uia_viewport_coverage(dense_covered, win_rect) > 0.85
    cap_covered = CaptureResult(
        window=cap.window,
        image_bytes=b"fake-bytes",
        mime_type="image/webp",
        width=1000,
        height=800,
        window_rect=win_rect,
        ui_elements=dense_covered,
    )
    assert supplement_ocr_if_sparse(cap_covered, sparse_threshold=8) == 0
    assert called["n"] == 0


@pytest.mark.parametrize("tier", ["strict", "balanced", "turbo"])
def test_read_screen_text_tool_schema_policy_and_executor(tmp_path: Path, tier: str) -> None:
    assert ActionType.READ_SCREEN_TEXT.value == "read_screen_text"
    assert resolve_tool_alias("ocr") == "read_screen_text"
    assert resolve_tool_alias("read_screen") == "read_screen_text"

    # Included in Work, Buddy, and Guide read-only modes
    for mode in ("work", "buddy", "guide"):
        names = {t["function"]["name"] for t in get_tools_for_mode(mode)}
        assert READ_SCREEN_TEXT_TOOL_NAME in names

    settings = _make_settings(tmp_path)
    guard = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=guard, security_tier=tier)
    safe_win = WindowInfo(hwnd=1, process_name="chrome.exe", title="Article", rect=(0, 0, 800, 600))
    blocked_win = WindowInfo(hwnd=2, process_name="1password.exe", title="Vault", rect=(0, 0, 800, 600))

    cap = CaptureResult(
        window=safe_win,
        image_bytes=_png_bytes(),
        mime_type="image/png",
        width=400,
        height=300,
    )
    prop = _build_action_proposal(
        {"id": "t1", "name": "read_screen_text", "arguments": {"max_chars": 1000}},
        cap,
    )
    assert prop is not None
    assert prop.action_type == ActionType.READ_SCREEN_TEXT
    assert prop.requires_approval is False

    # Auto-allowed as READ_ONLY across ALL tiers (including strict!)
    dec = policy.evaluate(prop)
    assert dec.allowed is True
    assert dec.tier == PermissionTier.READ_ONLY
    assert dec.requires_approval is False

    # Hard-blocked on privacy-blocked window
    blocked_prop = ActionProposal(
        id="t2",
        action_type=ActionType.READ_SCREEN_TEXT,
        tier=PermissionTier.READ_ONLY,
        payload="{}",
        label="Read screen text",
        target_window=blocked_win,
        requires_approval=False,
    )
    dec_blocked = policy.evaluate(blocked_prop)
    assert dec_blocked.allowed is False
    assert dec_blocked.tier == PermissionTier.HARD_BLOCKED

    # Hard-blocked when manual Privacy Shield is on
    guard.set_manual_shield(True)
    assert policy.evaluate(prop).allowed is False


def test_execute_read_screen_text_redacts_truncates_and_enforces_privacy(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    guard = PrivacyGuard(settings)
    safe_win = WindowInfo(hwnd=1, process_name="chrome.exe", title="Docs", rect=(0, 0, 800, 600))
    blocked_win = WindowInfo(hwnd=2, process_name="1password.exe", title="Vault", rect=(0, 0, 800, 600))

    cap = CaptureResult(
        window=safe_win,
        image_bytes=_png_bytes(),
        mime_type="image/png",
        width=400,
        height=300,
    )
    res = execute_read_screen_text(
        cap,
        max_chars=4000,
        privacy_guard=guard,
        ocr_fn=lambda _b: "Line 1: Hello World\nLine 2: key sk-secret1234567890abcdef\nLine 3: End",
    )
    assert res["ok"] is True
    assert res["error"] is None
    assert res["line_count"] == 3
    assert "Hello World" in res["text"]
    assert "sk-secret1234567890abcdef" not in res["text"]
    assert "[REDACTED]" in res["text"]

    # Truncation respected
    short_res = execute_read_screen_text(
        cap,
        max_chars=25,
        privacy_guard=guard,
        ocr_fn=lambda _b: "A" * 100,
    )
    assert short_res["ok"] is True
    assert short_res["text"].endswith("... (truncated)")

    # Privacy-blocked window rejected
    blocked_cap = CaptureResult(
        window=blocked_win,
        image_bytes=_png_bytes(),
        mime_type="image/png",
        width=400,
        height=300,
    )
    res_blocked = execute_read_screen_text(
        blocked_cap,
        privacy_guard=guard,
        ocr_fn=lambda _b: "SHOULD NOT RUN",
    )
    assert res_blocked["ok"] is False
    assert res_blocked["text"] == ""
    assert res_blocked["error"]

    # Manual Privacy Shield rejected
    guard.set_manual_shield(True)
    res_shield = execute_read_screen_text(cap, privacy_guard=guard, ocr_fn=lambda _b: "NO")
    assert res_shield["ok"] is False
    assert "Privacy Shield" in (res_shield["error"] or "")


def test_pure_python_disable_rust_fallback_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_uia_slow_until", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)

    def fake_msaa(_hwnd: int, _deadline: float, out: list[Any]) -> None:
        out.append(("Button", "Save", (10, 10, 80, 30)))

    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", fake_msaa)
    monkeypatch.setattr(ui_mod, "_extract_uia_elements", lambda *_a, **_k: None)

    table = ui_mod.extract_ui_elements(555, window_rect=(0, 0, 800, 600), timeout_ms=50.0)
    assert len(table) == 1
    assert table.find_element_at_point(20, 20) == table.get("#1")

    img = Image.new("RGB", (800, 600), (255, 255, 255))
    cap = CaptureResult(
        window=WindowInfo(hwnd=555, process_name="app.exe", title="App", rect=(0, 0, 800, 600)),
        image_bytes=_png_bytes((800, 600)),
        mime_type="image/png",
        width=800,
        height=600,
        window_rect=(0, 0, 800, 600),
        ui_elements=table,
        native_image=img,
    )
    out_bytes, mime = encode_capture_for_vlm(cap, som_overlay_enabled=True)
    assert out_bytes and mime in ("image/webp", "image/png")
