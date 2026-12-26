"""Unit tests for Windows UIA/MSAA element table extraction and pixel-exact Guide resolution."""

from __future__ import annotations

import ctypes
import sys

import pytest

from ima.ui.guide_grammar import (
    AnnotationKind,
    GuideAnnotation,
    parse_annotations,
    resolve_element_annotations,
)
from ima.vision.ui_elements import (
    UIElement,
    UIElementTable,
    build_element_table,
    extract_ui_elements,
    sanitize_element_name,
)


def test_sanitize_element_name_strips_invisible_format_and_control_chars() -> None:
    raw = "Se\u200bnd\u202e\n\t Now"
    assert sanitize_element_name(raw) == "Send Now"
    assert sanitize_element_name("   \x00\x07  ") == ""


def test_build_element_table_dedup_overlap_and_lookup() -> None:
    table = build_element_table(
        [
            ("Button", "Inductor", (832, 59, 39, 39)),
            ("Button", "Component", (910, 59, 39, 39)),
            ("Button", "Component", (911, 59, 39, 39)),  # duplicate within 4px bucket
            ("Button", "OffWindow", (3000, 59, 39, 39)),
            ("Button", "", (100, 59, 39, 39)),
            ("Button", "ZeroRect", (100, 59, 0, 39)),
        ],
        window_rect=(0, 0, 1920, 1020),
    )
    assert len(table) == 2
    el1 = table.get("#1")
    el2 = table.get("2")
    assert el1 is not None and (el1.id, el1.role, el1.name, el1.rect) == ("#1", "Button", "Inductor", (832, 59, 39, 39))
    assert el1.compact_rect is not None
    assert el2 is not None and (el2.id, el2.role, el2.name, el2.rect) == ("#2", "Button", "Component", (910, 59, 39, 39))
    assert el2.compact_rect is not None
    assert table.find_by_name("component") == el2
    assert table.format_for_prompt() == "#1 [Button] Inductor\n#2 [Button] Component"


def test_resolve_element_annotations_maps_exact_dip_coordinates() -> None:
    table = UIElementTable(
        [
            UIElement(id="#24", role="Button", name="Component", rect=(910, 59, 39, 39)),
        ]
    )
    parsed = parse_annotations(
        {
            "annotations": [
                {"type": "box", "element_id": "#24", "label": "Component (F2)"},
                {"type": "point", "element_id": "24"},
                {"type": "circle", "element_id": "#24"},
                {"type": "arrow", "element_id": "#24"},
                {"type": "box", "element_id": "#999", "label": "Missing"},
            ]
        }
    )
    assert len(parsed) == 5

    resolved = resolve_element_annotations(parsed, table, dpi_scale=1.25)
    # Missing element_id-only annotation is dropped instead of drawing at (0, 0)
    assert len(resolved) == 4

    bx, pt, circ, ar = resolved
    assert bx.space == "screen"
    assert abs(bx.x - 910 / 1.25) < 1e-6
    assert abs(bx.y - 59 / 1.25) < 1e-6
    assert abs(bx.w - 39 / 1.25) < 1e-6
    assert abs(bx.h - 39 / 1.25) < 1e-6

    assert abs(pt.x - (910 + 19.5) / 1.25) < 1e-6
    assert abs(pt.y - (59 + 19.5) / 1.25) < 1e-6
    assert circ.kind == AnnotationKind.CIRCLE and circ.r >= 14.0
    assert abs(ar.x2 - pt.x) < 1e-6 and abs(ar.y2 - pt.y) < 1e-6

    # Non-element annotations remain untouched for normal rect mapping
    plain = GuideAnnotation(kind=AnnotationKind.BOX, x=100, y=200, w=50, h=50, space="norm1000")
    assert resolve_element_annotations([plain], table, dpi_scale=1.25) == [plain]


def test_extract_ui_elements_safe_on_invalid_or_desktop_hwnd() -> None:
    assert len(extract_ui_elements(0)) == 0
    if sys.platform == "win32":
        desktop_hwnd = int(ctypes.windll.user32.GetDesktopWindow())
        table = extract_ui_elements(desktop_hwnd, timeout_ms=50.0)
        assert isinstance(table, UIElementTable)
