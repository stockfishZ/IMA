"""Unit & offscreen PySide6 smoke tests for Guide Mode grammar and overlay."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt

from ima.ui.guide_grammar import (
    ANNOTATE_SCREEN_TOOL_SCHEMA,
    GUIDE_COLORS,
    MAX_ANNOTATIONS,
    MAX_LABEL_LENGTH,
    AnnotationKind,
    GuideAnnotation,
    map_annotation_to_rect,
    parse_annotation_line,
    parse_annotations,
    rect_from_window_bounds,
)
from ima.ui.guide_overlay import GuideOverlay


def test_parse_messy_llm_lines_bullets_fences_and_aliases() -> None:
    messy = """
    Here is what to click next:
    - `point 250, 400 “Click Apply” cyan @apply_btn keep`
    1. box(100, 120, 300, 80, "Settings Panel") gold width=4
    2) ink highlight 50 60 200 40 #FF5E7E
    * circle 500 500 60 "Target" purple
    • arrow 200, 300, 600, 450 "Drag here" straight
    > step 1 180 220 "Open File"
    label 700 800 Run Simulation coral
    rect 10 20 30 40
    Step 1: Open the menu first.
    Point to the toolbar on the left.
    Clear the previous results carefully.
    ```
    erase @apply_btn
    clear
    ```
    """
    anns = parse_annotations(messy)
    kinds = [a.kind for a in anns]
    assert kinds == [
        AnnotationKind.POINT,
        AnnotationKind.BOX,
        AnnotationKind.HIGHLIGHT,
        AnnotationKind.CIRCLE,
        AnnotationKind.ARROW,
        AnnotationKind.STEP,
        AnnotationKind.LABEL,
        AnnotationKind.BOX,
        AnnotationKind.ERASE,
        AnnotationKind.CLEAR,
    ]

    pt = anns[0]
    assert (pt.x, pt.y) == (250.0, 400.0)
    assert pt.label == "Click Apply"
    assert pt.color == GUIDE_COLORS["cyan"]
    assert pt.id == "apply_btn"
    assert pt.keep is True

    bx = anns[1]
    assert (bx.x, bx.y, bx.w, bx.h) == (100.0, 120.0, 300.0, 80.0)
    assert bx.label == "Settings Panel"
    assert bx.color == GUIDE_COLORS["gold"]
    assert bx.width == 4

    ar = anns[4]
    assert (ar.x1, ar.y1, ar.x2, ar.y2) == (200.0, 300.0, 600.0, 450.0)
    assert ar.straight is True

    st = anns[5]
    assert st.step == 1
    assert (st.x, st.y) == (180.0, 220.0)
    assert st.label == "Open File"

    lbl = anns[6]
    assert lbl.label == "Run Simulation"
    assert lbl.color == GUIDE_COLORS["coral"]

    assert anns[8].kind == AnnotationKind.ERASE and anns[8].id == "apply_btn"
    assert anns[9].kind == AnnotationKind.CLEAR


def test_parse_json_and_tool_schema_payload() -> None:
    assert ANNOTATE_SCREEN_TOOL_SCHEMA["function"]["name"] == "annotate_screen"
    schema_types = ANNOTATE_SCREEN_TOOL_SCHEMA["function"]["parameters"]["properties"]["annotations"]["items"]["properties"]["type"]["enum"]
    assert set(schema_types) == {k.value for k in AnnotationKind}

    payload = {
        "coordinate_space": "norm1000",
        "annotations": [
            {"type": "step", "step": 2, "x": 120, "y": 240, "label": "Click Run", "color": "purple"},
            {"type": "arrow", "x1": 120, "y1": 240, "x2": 480, "y2": 520, "straight": True},
            {"type": "erase", "id": "old_box"},
        ],
    }
    anns = parse_annotations(payload)
    assert len(anns) == 3
    assert anns[0].kind == AnnotationKind.STEP and anns[0].step == 2
    assert anns[1].kind == AnnotationKind.ARROW and anns[1].straight is True
    assert anns[2].kind == AnnotationKind.ERASE and anns[2].id == "old_box"

    fenced_json = """
    Sure, follow this:
    ```json
    {"annotations": [{"type": "circle", "x": 400, "y": 300, "r": 50, "label": "Here"}]}
    ```
    """
    fenced = parse_annotations(fenced_json)
    assert len(fenced) == 1
    assert fenced[0].kind == AnnotationKind.CIRCLE
    assert fenced[0].r == 50.0


def test_clamping_secret_filter_link_stripping_and_shape_cap() -> None:
    # Out-of-bounds norm1000 clamping
    ann_box = parse_annotation_line("box -40 995 1500 50 width=99")
    assert ann_box is not None
    assert ann_box.x == 0.0
    assert ann_box.y == 995.0
    assert ann_box.w == 1000.0
    assert ann_box.h == 5.0
    assert ann_box.width == 24

    ann_step = parse_annotation_line("step 500 1200 -50")
    assert ann_step is not None
    assert ann_step.step == 99
    assert (ann_step.x, ann_step.y) == (1000.0, 0.0)

    # Low alpha hex raised to MIN_ALPHA (0x40)
    ann_pt = parse_annotation_line("point 100 100 #11223305")
    assert ann_pt is not None
    assert ann_pt.color == "#11223340"

    # Secret solicitation rejected
    assert parse_annotation_line('label 100 200 "Enter your password here"') is None
    assert parse_annotation_line('point 100 200 "Type your 2FA code"') is None

    # Markdown links stripped & long labels capped
    long_link = f'label 100 200 "[Click Docs](https://example.com) {"x" * 200}"'
    ann_lbl = parse_annotation_line(long_link)
    assert ann_lbl is not None
    assert "https://example.com" not in ann_lbl.label
    assert ann_lbl.label.startswith("Click Docs ")
    assert len(ann_lbl.label) == MAX_LABEL_LENGTH

    # Max shape cap (24 drawable annotations)
    many_lines = "\n".join(f"point {i * 20} {i * 20}" for i in range(40))
    capped = parse_annotations(many_lines)
    assert len(capped) == MAX_ANNOTATIONS

    # Clear resets the cap window for subsequent shapes
    reset_lines = "\n".join(f"point {i * 10} 10" for i in range(30)) + "\nclear\npoint 500 500"
    with_clear = parse_annotations(reset_lines)
    assert len(with_clear) == MAX_ANNOTATIONS + 2  # 24 + clear + 1


def test_norm1000_and_pixel_mapping_with_dpi_scale() -> None:
    # Target window rect (left=300, top=150, width=1500, height=900) at 150% DPI (1.5)
    target_rect = (300, 150, 1500, 900)
    box = GuideAnnotation(
        kind=AnnotationKind.BOX,
        x=100,
        y=200,
        w=500,
        h=400,
        space="norm1000",
    )
    mapped = map_annotation_to_rect(box, target_rect, dpi_scale=1.5)
    assert mapped.space == "screen"
    # Physical: x = 300 + 0.1*1500 = 450 -> /1.5 = 300 DIP
    # Physical: y = 150 + 0.2*900  = 330 -> /1.5 = 220 DIP
    # Physical: w = 0.5*1500 = 750 -> /1.5 = 500 DIP
    # Physical: h = 0.4*900  = 360 -> /1.5 = 240 DIP
    assert mapped.x == 300.0
    assert mapped.y == 220.0
    assert mapped.w == 500.0
    assert mapped.h == 240.0

    # Circle radius scales by mean side (1500 + 900)/2 = 1200 -> 10% = 120px / 1.5 = 80 DIP
    circ = GuideAnnotation(kind=AnnotationKind.CIRCLE, x=500, y=500, r=100, space="norm1000")
    mapped_circ = map_annotation_to_rect(circ, target_rect, dpi_scale=1.5)
    assert mapped_circ.x == (300 + 750) / 1.5
    assert mapped_circ.y == (150 + 450) / 1.5
    assert mapped_circ.r == 80.0

    # Resized screenshot pixel coordinates scaled back to target_rect
    px_pt = GuideAnnotation(kind=AnnotationKind.POINT, x=720, y=432, space="pixels")
    mapped_px = map_annotation_to_rect(
        px_pt,
        rect_from_window_bounds((300, 150, 1800, 1050)),
        dpi_scale=1.5,
        source_size=(1440, 864),
    )
    assert mapped_px.x == (300 + 750) / 1.5
    assert mapped_px.y == (150 + 450) / 1.5


def test_guide_overlay_click_through_flags_and_capture_exclusion(qtbot, monkeypatch) -> None:
    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        "ima.ui.guide_overlay.exclude_window_from_capture",
        lambda hwnd, excluded=True: calls.append((hwnd, excluded)) or True,
    )

    overlay = GuideOverlay(auto_clear_ms=5000)
    qtbot.addWidget(overlay)

    flags = overlay.windowFlags()
    assert bool(flags & Qt.WindowType.WindowTransparentForInput)
    assert bool(flags & Qt.WindowType.FramelessWindowHint)
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert bool(flags & Qt.WindowType.Tool)
    assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    overlay.show_annotations(
        """
        point 200 200 "Click here" @pt1
        box 300 200 250 120 "Target Box" @bx1
        highlight 100 400 300 80 "Active Row"
        circle 600 300 60 "Inspect"
        arrow 200 200 600 300 "Flow"
        step 1 120 120 "First Step"
        label 400 520 "Read-only guide"
        """,
        target_rect=(0, 0, 800, 600),
        dpi_scale=1.0,
    )

    assert overlay.isVisible()
    assert len(overlay.annotations) == 7
    assert overlay.auto_clear_active is True
    assert any(excluded is True for _, excluded in calls)

    # Trigger paintEvent offscreen via grab() to verify crisp rendering path runs cleanly
    pix = overlay.grab()
    assert not pix.isNull()
    assert pix.width() >= 800
    assert pix.height() >= 600

    overlay.clear()
    assert not overlay.isVisible()
    assert overlay.annotations == []
    assert overlay.auto_clear_active is False


def test_guide_overlay_erase_replace_keep_and_auto_clear(qtbot) -> None:
    overlay = GuideOverlay(auto_clear_ms=120)
    qtbot.addWidget(overlay)

    overlay.show_annotations(
        [
            {"type": "box", "x": 100, "y": 100, "w": 200, "h": 100, "id": "b1", "label": "Old"},
            {"type": "point", "x": 500, "y": 500, "id": "pinned", "keep": True, "label": "Pinned"},
        ],
        target_rect=(0, 0, 1000, 1000),
        dpi_scale=1.0,
        auto_clear_ms=0,
    )
    assert len(overlay.annotations) == 2

    # Replace @b1 in-place via add_annotations
    overlay.add_annotations(
        'box 150 150 250 120 "Updated" @b1',
        target_rect=(0, 0, 1000, 1000),
        dpi_scale=1.0,
        auto_clear_ms=0,
    )
    assert len(overlay.annotations) == 2
    b1 = [a for a in overlay.annotations if a.id == "b1"][0]
    assert b1.label == "Updated"
    assert (b1.x, b1.y) == (150.0, 150.0)

    # Erase by rect removes overlapping b1 without touching @pinned
    removed = overlay.erase(rect=(140, 140, 50, 50))
    assert removed == 1
    assert [a.id for a in overlay.annotations] == ["pinned"]

    # Erase by @id removes @pinned and hides overlay
    assert overlay.erase("pinned") == 1
    assert overlay.annotations == []
    assert not overlay.isVisible()

    # Auto-clear removes ephemeral mark while preserving keep=True mark
    overlay.show_annotations(
        [
            {"type": "circle", "x": 300, "y": 300, "r": 50, "id": "ephemeral"},
            {"type": "step", "step": 1, "x": 600, "y": 600, "id": "kept", "keep": True},
        ],
        target_rect=(0, 0, 1000, 1000),
        dpi_scale=1.0,
        auto_clear_ms=60,
    )
    qtbot.waitUntil(lambda: len(overlay.annotations) == 1, timeout=1500)
    assert overlay.annotations[0].id == "kept"
    assert overlay.isVisible()

    # Cancel auto-clear keeps ephemeral marks alive
    overlay.show_annotations(
        "point 400 400 @temp",
        target_rect=(0, 0, 1000, 1000),
        dpi_scale=1.0,
        auto_clear_ms=80,
    )
    overlay.cancel_auto_clear()
    assert overlay.auto_clear_active is False
    qtbot.wait(120)
    assert len(overlay.annotations) == 1

    with qtbot.waitSignal(overlay.cleared, timeout=1000):
        overlay.clear()
    assert not overlay.isVisible()


def test_parse_gemini_box_2d_and_point_2d_across_all_primitives() -> None:
    payload = {
        "annotations": [
            {"type": "box", "box_2d": [390, 663, 449, 695], "label": "R1"},
            {"type": "highlight", "box_2d": [492, 652, 436, 612], "label": "C1 (swapped)"},
            {"type": "circle", "box_2d": [290, 415, 325, 455], "label": "L1"},
            {"type": "point", "box_2d": [390, 663, 449, 695], "label": "Center"},
            {"type": "step", "step": 2, "point_2d": [420, 680], "label": "Check"},
            {"type": "label", "point_2d": [150, 250], "label": "Note"},
            {"type": "arrow", "box_2d": [390, 663, 449, 695], "label": "Look"},
        ]
    }
    anns = parse_annotations(payload)
    assert len(anns) == 7

    bx, hl, circ, pt, st, lbl, ar = anns
    assert (bx.x, bx.y, bx.w, bx.h) == (663.0, 390.0, 32.0, 59.0)
    assert (hl.x, hl.y, hl.w, hl.h) == (612.0, 436.0, 40.0, 56.0)
    assert (circ.x, circ.y) == (435.0, 307.5)
    assert circ.r == 24.0
    assert (pt.x, pt.y) == (679.0, 419.5)
    assert (st.step, st.x, st.y) == (2, 680.0, 420.0)
    assert (lbl.x, lbl.y, lbl.label) == (250.0, 150.0, "Note")
    assert (ar.x2, ar.y2) == (679.0, 419.5)
    assert ar.x1 < ar.x2 and ar.y1 < ar.y2

    mapped = map_annotation_to_rect(bx, (0, 0, 1920, 1020), dpi_scale=1.25)
    assert abs(mapped.x - (0.663 * 1920 / 1.25)) < 1e-6
    assert abs(mapped.y - (0.390 * 1020 / 1.25)) < 1e-6
    assert abs(mapped.w - (0.032 * 1920 / 1.25)) < 1e-6
    assert abs(mapped.h - (0.059 * 1020 / 1.25)) < 1e-6


def test_guide_overlay_renders_resolved_element_id_at_exact_rect(qtbot) -> None:
    from ima.ui.guide_grammar import resolve_element_annotations
    from ima.vision.ui_elements import UIElement, UIElementTable

    table = UIElementTable([UIElement(id="#24", role="Button", name="Component", rect=(910, 59, 39, 39))])
    parsed = parse_annotations({"annotations": [{"type": "box", "element_id": "#24", "label": "Component (F2)"}]})
    resolved = resolve_element_annotations(parsed, table, dpi_scale=1.25)

    overlay = GuideOverlay(auto_clear_ms=0)
    qtbot.addWidget(overlay)
    shown = overlay.show_annotations(resolved, target_rect=(0, 0, 1920, 1020), dpi_scale=1.25)
    assert len(shown) == 1
    assert abs(shown[0].x - 728.0) < 1e-6
    assert abs(shown[0].y - 47.2) < 1e-6
    assert abs(shown[0].w - 31.2) < 1e-6
    assert abs(shown[0].h - 31.2) < 1e-6
    overlay.clear()
