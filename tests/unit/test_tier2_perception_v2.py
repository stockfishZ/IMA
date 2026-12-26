"""Tier 2 Grounded Perception v2 unit tests: compact state, salience, auto-rebind, OCR merge, Rust exports."""

from __future__ import annotations

import contextlib
import ctypes
import sys
from typing import Any

import pytest

import ima.vision.ui_elements as ui_mod
from ima.rust_bridge import rust_module
from ima.vision.ui_elements import (
    UIElement,
    UIElementTable,
    build_element_table,
    compute_relaxed_drift_px,
    merge_ocr_spans,
    redact_element_value,
    resolve_element,
)


# ------------------------------------------- compact_rect & prompt shorthand ---


def test_compact_rect_populated_in_python_and_rust_tables() -> None:
    win_rect = (100, 50, 1000, 500)
    py_table = build_element_table(
        [("Button", "Export", (600, 300, 100, 50))],
        window_rect=win_rect,
    )
    el = py_table.get("#1")
    assert el is not None
    assert el.compact_rect == (500, 500, 100, 100)

    rs_table = ui_mod._build_rust_table(
        [
            {
                "role": "Edit",
                "name": "Search",
                "left": 200,
                "top": 100,
                "right": 400,
                "bottom": 150,
                "is_static": False,
                "focused": True,
                "is_enabled": True,
                "checked": None,
                "value": "rust uia",
                "source": "rust_uia",
            }
        ],
        window_rect=win_rect,
        max_elements=10,
    )
    rs_el = rs_table.get("#1")
    assert rs_el is not None
    assert rs_el.compact_rect == (100, 100, 200, 100)
    assert rs_el.focused is True
    assert rs_el.is_enabled is True
    assert rs_el.value == "rust uia"


def test_format_for_prompt_ultra_compact_state_and_redaction() -> None:
    table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Plain", rect=(10, 10, 40, 20)),
            UIElement(
                id="#2",
                role="CheckBox",
                name="Dark Mode",
                rect=(10, 40, 100, 20),
                checked=True,
                focused=True,
            ),
            UIElement(
                id="#3",
                role="Button",
                name="Apply",
                rect=(10, 70, 60, 20),
                is_enabled=False,
                value="ignored-non-editable",
            ),
            UIElement(
                id="#4",
                role="Edit",
                name="Address",
                rect=(10, 100, 300, 24),
                value="https://example.com/" + "x" * 50,
                compact_rect=(10, 100, 300, 24),
            ),
            UIElement(
                id="#5",
                role="Edit",
                name="API Key",
                rect=(10, 130, 300, 24),
                value="sk-supersecret1234567890",
            ),
            UIElement(
                id="#6",
                role="Edit",
                name="Notes",
                rect=(10, 160, 300, 24),
                value="sk-leakedtoken9876543210",
            ),
        ]
    )

    out = table.format_for_prompt()
    lines = out.splitlines()
    assert lines[0] == "#1 [Button] Plain"
    assert lines[1] == "#2 [CheckBox] Dark Mode * [x]"
    assert lines[2] == "#3 [Button] Apply [dis]"
    assert "ignored-non-editable" not in lines[2]
    assert lines[3].startswith('#4 [Edit] Address val="https://example.com/')
    assert lines[3].endswith('…"')
    # Value capped <= 35 chars inside quotes
    val_quoted = lines[3].split('val="', 1)[1][:-1]
    assert len(val_quoted) <= 35
    # Sensitive field name omits value completely
    assert lines[4] == "#5 [Edit] API Key"
    # Secret-looking value in benign field is redacted
    assert lines[5] == '#6 [Edit] Notes val="[REDACTED]"'

    # Coords are optional to respect Token Guardrail #2
    assert "@(" not in out
    out_with_coords = table.format_for_prompt(include_coords=True)
    assert "@(160,112)" in out_with_coords

    # include_state=False drops all state tokens
    plain_only = table.format_for_prompt(include_state=False)
    assert plain_only.splitlines()[1] == "#2 [CheckBox] Dark Mode"
    assert plain_only.splitlines()[2] == "#3 [Button] Apply"


def test_redact_element_value_fail_closed_cases() -> None:
    assert redact_element_value("hunter2", "Search", is_password=True) == ""
    assert redact_element_value("123456", "Password") == ""
    assert redact_element_value("4111-2222-3333-4444", "Memo") == "[REDACTED]"
    assert redact_element_value("••••••••", "Box") == "[REDACTED]"
    assert redact_element_value("hello world", "Search") == "hello world"


# -------------------------------------------------------- salience ranking ---


def test_salience_ranking_prioritizes_focused_hint_and_viewport_over_tab_chrome() -> None:
    win = (0, 0, 1920, 1080)
    raw: list[tuple[Any, ...]] = []
    # 25 top-strip browser tabs + toolbar chrome (y=20..70 -> ny < 140)
    for i in range(20):
        raw.append(("TabItem", f"Tab {i + 1}", (10 + i * 80, 10, 75, 30), False, False, True))
    for i in range(10):
        raw.append(("Button", f"ToolbarIcon {i + 1}", (10 + i * 40, 50, 32, 32), False, False, True))
    # Main viewport interactive controls + focused box + prompt_hint match
    raw.append(("Text", "Footer static hint", (50, 1040, 200, 20), True, False, True))
    raw.append(("Edit", "Search query", (400, 420, 500, 36), False, True, True))
    raw.append(("Button", "Export CSV", (920, 420, 120, 36), False, False, True))
    raw.append(("Button", "Download Report", (400, 500, 160, 36), False, False, True))

    table = build_element_table(raw, window_rect=win)
    assert len(table) == 34

    rendered = table.format_for_prompt(max_items=6, prompt_hint="click Export CSV button")
    lines = rendered.splitlines()
    assert len(lines) == 6
    # Focused element and prompt_hint match MUST survive truncation at the very top
    assert any("Export CSV" in line for line in lines[:2])
    assert any("Search query" in line and "*" in line for line in lines[:2])
    assert any("Download Report" in line for line in lines)
    # Tab chrome should be truncated out ahead of viewport controls
    assert sum(1 for line in lines if "[TabItem]" in line) <= 3


# ---------------------------------- relaxed drift & unique auto-rebind ---


def test_resolve_element_unique_auto_rebind_and_ambiguous_rejection() -> None:
    win = (0, 0, 1920, 1080)
    # 5% of 1920 = 96px (> 24px floor)
    assert compute_relaxed_drift_px((100, 100, 80, 30), window_rect=win) == 96
    assert compute_relaxed_drift_px((100, 100, 80, 30)) == 24

    table = UIElementTable(
        [
            UIElement(id="#1", role="Button", name="Cancel", rect=(100, 100, 80, 30)),
            # Shifted +40px down and renumbered from #2 -> #5
            UIElement(id="#5", role="Button", name="Submit", rect=(200, 140, 90, 32)),
            # Duplicate ambiguous Delete buttons
            UIElement(id="#6", role="Button", name="Delete", rect=(300, 100, 70, 30)),
            UIElement(id="#7", role="Button", name="Delete", rect=(300, 150, 70, 30)),
        ],
        window_rect=win,
    )

    # Shifted #2 -> auto-rebinds to unique (Button, Submit) within 5% (96px)
    rebound = resolve_element(
        table,
        "#2",
        expected_name="Submit",
        expected_role="Button",
        prev_rect=(200, 100, 90, 32),
    )
    assert rebound is not None and rebound.id == "#5"

    # Too far (>96px drift) -> fails stale
    too_far = resolve_element(
        table,
        "#2",
        expected_name="Submit",
        expected_role="Button",
        prev_rect=(200, 300, 90, 32),
    )
    assert too_far is None

    # Ambiguous duplicate (Button, Delete) -> refuses to guess
    ambiguous = resolve_element(
        table,
        "#99",
        expected_name="Delete",
        expected_role="Button",
        prev_rect=(300, 105, 70, 30),
    )
    assert ambiguous is None


def test_locate_verified_element_auto_rebinds_unique_and_blocks_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_com_apartment", lambda: contextlib.nullcontext())
    monkeypatch.setattr(ui_mod, "_release_com", lambda _p: None)
    monkeypatch.setattr(ui_mod.ctypes, "WINFUNCTYPE", lambda *_a: (lambda fn: fn))

    # Build fake COM objects: point lookup misses (element shifted 30px), HWND scan finds unique (Button, Save).
    items_props = {
        0x3001: (False, 50000, "Other", (10, 10, 50, 20)),
        0x3002: (False, 50000, "Save", (100, 130, 80, 30)),  # shifted +30px within 5% of 1000px window (50px)
    }

    def fake_elem_from_point(_uia: Any, _pt: Any, el_ref: Any) -> int:
        el_ref._obj.value = 0
        return -1

    def fake_elem_from_hwnd(_uia: Any, _hwnd: Any, root_ref: Any) -> int:
        root_ref._obj.value = 0x2000
        return 0

    def fake_create_true(_uia: Any, cond_ref: Any) -> int:
        cond_ref._obj.value = 0x2100
        return 0

    def fake_find_all(_root: Any, _scope: int, _cond: Any, arr_ref: Any) -> int:
        arr_ref._obj.value = 0x2200
        return 0

    item_addrs = [0x3001, 0x3002]

    def fake_get_len(_arr: Any, total_ref: Any) -> int:
        total_ref._obj.value = len(item_addrs)
        return 0

    def fake_get_el(_arr: Any, idx: int, out_ref: Any) -> int:
        out_ref._obj.value = item_addrs[idx]
        return 0

    uia_slots: list[Any] = [None] * 25
    uia_slots[ui_mod._VT_UIA_ELEMENT_FROM_HANDLE] = fake_elem_from_hwnd
    uia_slots[ui_mod._VT_UIA_ELEMENT_FROM_POINT] = fake_elem_from_point
    uia_slots[ui_mod._VT_UIA_CREATE_TRUE_CONDITION] = fake_create_true

    root_slots: list[Any] = [None] * 10
    root_slots[ui_mod._VT_EL_FIND_ALL] = fake_find_all

    arr_slots: list[Any] = [None] * 6
    arr_slots[3] = fake_get_len
    arr_slots[4] = fake_get_el

    vtable_map = {0x1000: uia_slots, 0x2000: root_slots, 0x2200: arr_slots}
    monkeypatch.setattr(ui_mod, "_vtable", lambda ptr: vtable_map[ptr.value])
    monkeypatch.setattr(ui_mod, "_read_element_props", lambda item, _oa: items_props[item.value])

    el, err, rect = ui_mod._locate_verified_element(
        ctypes.c_void_p(0x1000),
        object(),
        (100, 100, 80, 30),
        hwnd=42,
        expected_name="Save",
        expected_role="Button",
        max_drift_px=4,
        window_rect=(0, 0, 1000, 800),
        deadline=ui_mod.time.monotonic() + 5.0,
    )
    assert err is None
    assert el is not None and el.value == 0x3002
    assert rect == (100, 130, 80, 30)

    # Ambiguous second "Save" button -> fails stale instead of guessing
    items_props[0x3003] = (False, 50000, "Save", (120, 130, 80, 30))
    item_addrs.append(0x3003)
    el2, err2, _rect2 = ui_mod._locate_verified_element(
        ctypes.c_void_p(0x1000),
        object(),
        (100, 100, 80, 30),
        hwnd=42,
        expected_name="Save",
        expected_role="Button",
        max_drift_px=4,
        window_rect=(0, 0, 1000, 800),
        deadline=ui_mod.time.monotonic() + 5.0,
    )
    assert el2 is None and err2 is not None and err2.stale is True

    # Password field within drift -> strictly fail-closed
    item_addrs[:] = [0x3004]
    items_props[0x3004] = (True, 50004, "", (100, 115, 80, 30))
    el3, err3, _rect3 = ui_mod._locate_verified_element(
        ctypes.c_void_p(0x1000),
        object(),
        (100, 100, 80, 30),
        hwnd=42,
        expected_name="Save",
        expected_role="Button",
        max_drift_px=4,
        window_rect=(0, 0, 1000, 800),
        deadline=ui_mod.time.monotonic() + 5.0,
    )
    assert el3 is None and err3 is not None and err3.blocked_password is True


# ----------------------------------------------------------- merge_ocr_spans ---


def test_merge_ocr_spans_merges_only_when_uia_sparse_and_deduplicates() -> None:
    win = (0, 0, 1000, 600)
    sparse = build_element_table(
        [("Button", "Play", (100, 100, 80, 30))],
        window_rect=win,
    )
    spans = [
        {"text": "Play", "left": 102, "top": 102, "right": 178, "bottom": 128},  # dup of existing UIA
        {"text": "Start Round", "left": 400, "top": 280, "right": 560, "bottom": 320},
        ("Guess", (420, 500, 120, 40)),
        {"text": "Offscreen", "left": 1500, "top": 100, "right": 1600, "bottom": 130},
    ]

    merged = merge_ocr_spans(sparse, spans, window_rect=win)
    assert merged.source == "uia+ocr"
    assert len(merged) == 3
    assert [el.id for el in merged.elements] == ["#1", "#2", "#3"]
    assert merged.get("#2").role == "OCR"
    assert merged.get("#2").name == "Start Round"
    assert merged.get("#2").rect == (400, 280, 160, 40)
    assert merged.get("#2").compact_rect == (400, 467, 160, 67)
    assert merged.get("#3").role == "OCR" and merged.get("#3").name == "Guess"
    assert "#2 [OCR] Start Round" in merged.format_for_prompt()

    # Dense UIA (>=8 controls) skips OCR merge completely (Token Guardrail #2)
    dense = build_element_table(
        [(f"Button", f"Btn {i}", (10 + i * 50, 10, 40, 20)) for i in range(8)],
        window_rect=win,
    )
    unchanged = merge_ocr_spans(dense, spans, window_rect=win)
    assert unchanged is dense
    assert len(unchanged) == 8


# -------------------------------------------- pure-Python IMA_DISABLE_RUST=1 ---


def test_pure_python_fallback_preserved_when_rust_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMA_DISABLE_RUST", "1")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ui_mod, "_nudge_last", {})
    monkeypatch.setattr(ui_mod, "_uia_slow_until", {})
    monkeypatch.setattr(ui_mod, "_is_chromium_or_electron_window", lambda _h: False)

    def fake_msaa(_hwnd: int, _deadline: float, out: list[Any]) -> None:
        out.append(("Button", "PyFallback", (50, 50, 100, 40)))

    monkeypatch.setattr(ui_mod, "_extract_msaa_elements", fake_msaa)
    monkeypatch.setattr(ui_mod, "_extract_uia_elements", lambda *_a, **_k: None)

    table = ui_mod.extract_ui_elements(1234, window_rect=(0, 0, 1000, 500), timeout_ms=50.0)
    assert table.source == "uia"
    assert len(table) == 1
    el = table.get("#1")
    assert el is not None and el.name == "PyFallback"
    assert el.compact_rect == (50, 100, 100, 80)


def test_rust_ocr_export_when_native_module_is_available() -> None:
    rs = rust_module()
    if rs is None or not hasattr(rs, "ocr_image_bgra"):
        pytest.skip("_ima_rust not rebuilt with ocr_image_bgra yet")
    # Blank 16x16 BGRA buffer returns empty list cleanly
    blank = bytes([255] * (16 * 16 * 4))
    res = rs.ocr_image_bgra(blank, 16, 16)
    assert isinstance(res, list)
    assert res == []
    assert hasattr(rs, "send_text_batched")

    # Live WinRT OCR smoke check on a crisp rendered text image (tolerates headless/no-lang-pack CI)
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (320, 80), (255, 255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 28)
    except Exception:
        font = ImageFont.load_default()
    draw.text((20, 22), "Save Changes", fill=(0, 0, 0, 255), font=font)
    spans = rs.ocr_image_bgra(img.tobytes("raw", "BGRA"), img.width, img.height)
    assert isinstance(spans, list)
    if spans:
        assert any("save" in str(s.get("text", "")).lower() for s in spans)
        assert all(s["right"] > s["left"] and s["bottom"] > s["top"] for s in spans)
