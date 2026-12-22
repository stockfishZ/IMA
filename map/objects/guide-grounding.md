---
type: object
universe: live
status: verified
verified_commit: 229250f
description: Guide Mode grammar, screen overlay, UIA extraction, and 2x crop refinement
---

# Guide Mode & Grounding

Annotation grammar, screen capture, UIA/MSAA element tree, 2x native-crop refinement, and Cloud Cursor/overlay drawing.

## Source citations

- Annotation grammar & schemas: `ima/ui/guide_grammar.py:90` (`AnnotationKind`), `:105` (`GuideAnnotation`), `:517` (`parse_annotation_dict`), `:732` (`parse_annotation_line`), `:952` (`parse_annotations`), `:1021` (`map_annotation_to_rect`), `:1141` (`resolve_element_annotations`)
- Screen overlay & cursor: `ima/ui/guide_overlay.py:56` (`_ClickRipple`), `:65` (`_load_cursor_svg_asset`), `:137` (`_cached_cursor_pixmaps`), `:192` (`GuideOverlay`)
- Crop & zoom refinement: `ima/vision/grounding_refine.py:66` (`RefineOutcome`), `:129` (`compute_refine_crop`), `:662` (`refine_box`), `:766` (`refine_annotation_items`), `:902` (`refine_annotation_payload`), `:948` (`refine_gui_target`)
- UI tree & background UIA actions: `ima/vision/ui_elements.py:175` (`UIElement`), `:185` (`UiaActionResult`), `:196` (`UIElementTable`), `:670` (`uia_press_element`), `:720` (`uia_set_value`), `:1015` (`extract_ui_elements`)
- Capture, diff gate & privacy: `ima/vision/capture.py:124` (`exclude_window_from_capture`), `:325` (`get_foreground_window`), `:426` (`extract_ui_for_capture`), `:444` (`ScreenCapturer`), `ima/vision/change_gate.py:37` (`ChangeGate`), `ima/vision/privacy_guard.py:41` (`PrivacyGuard`)
- Controller wiring: `ima/main.py:2840` (`_capture_screen_safe`), `:2943` (`_refine_model_call`), `:2978` (`_maybe_refine_annotate_payload`), `:3168` (`_maybe_refine_gui_proposal_detailed`), `:3260` (`_execute_annotate_screen`), `:3435` (`_execute_inspect_region`)

## Known traps

- `ima/ui/guide_grammar.py` (1,192 lines), `ima/ui/guide_overlay.py` (1,251 lines), `ima/vision/grounding_refine.py` (1,068 lines), and `ima/vision/ui_elements.py` (1,064 lines) are all >1,000 lines — read targeted ranges.
- `guide_grammar.py` is shared across `ima/ui/`, `ima/vision/`, and `ima/actions/policy.py` (creating the `ima/ui` ↔ `ima/vision` cycle).

## If you change this

- **Hits:** `ima/actions/policy.py:575`, `ima/actions/executor.py:750`, `tests/unit/test_grounding_refine.py`, `tests/ui/test_guide_overlay.py`, `tests/unit/test_ui_elements.py`, `tests/unit/test_change_gate.py`, `tests/unit/test_v2_1_hands_and_modes.py`
- **Does not hit:** `ima/audio/`, `ima/formatting.py`, `colab/gateway_server.py`
