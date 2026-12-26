---
type: object
universe: live
status: verified
verified_commit: uncommitted
description: Guide Mode grammar, screen overlay, UIA extraction, and 2x crop refinement
---

# Guide Mode & Grounding

Annotation grammar (`ima/vision/guide_grammar.py`), screen capture, UIA/MSAA element tree, 2x native-crop refinement, and Cloud Cursor/overlay drawing.

## Source citations

- Annotation grammar & schemas (pure stdlib, lives in `ima/vision/`): `ima/vision/guide_grammar.py:90` (`AnnotationKind`), `:105` (`GuideAnnotation`), `:452` (`parse_annotation_dict`), `:667` (`parse_annotation_line`), `:887` (`parse_annotations`), `:956` (`map_annotation_to_rect`), `:1076` (`resolve_element_annotations`)
- Compatibility shim: `ima/ui/guide_grammar.py` (21 lines, pure re-export — do not add logic or new imports)
- Screen overlay & cursor: `ima/ui/guide_overlay.py:56` (`_ClickRipple`), `:65` (`_load_cursor_svg_asset`), `:137` (`_cached_cursor_pixmaps`), `:192` (`GuideOverlay`)
- Crop & zoom refinement: `ima/vision/grounding_refine.py` (`RefineOutcome`, `_REFINEABLE_ACTIONS` w/o `scroll`/`move_mouse`, `is_cad_eda_process` CAD/EDA prompt gating, `compute_refine_crop`, `refine_box`, `refine_annotation_items`, `refine_annotation_payload`, `refine_gui_target`)
- Set-of-Mark (SoM) overlay & VLM encoding: `ima/vision/som_overlay.py` (`encode_capture_for_vlm`, `render_som_overlay`), controlled by `ImaSettings.som_overlay_enabled`
- UI tree, salience, OCR merge & background UIA actions: `ima/vision/ui_elements.py` (`MAX_PROMPT_ELEMENTS`, `MAX_STATIC_TEXT_ELEMENTS`, `UIElement` w/ `is_static`, `focused`, `is_enabled`, `checked`, `value`, `compact_rect`, `source`; `UIElementTable.format_for_prompt` w/ `prompt_hint`, `include_coords`, compact state shorthand & salience ranking; `diff_ui_tables`; `resolve_element` w/ `compute_relaxed_drift_px` auto-rebind; `merge_ocr_spans`; `probe_element_at_point`; `uia_press_element`; `uia_set_value`; `extract_ui_elements`)
- Native Rust perception & WinRT OCR: `rust/crates/ima-win32/src/perception.rs` (`list_windows_zorder`, `nudge_accessibility`, persistent COM STA `UIA_WORKER` + `OrCondition` `extract_ui_snapshot` w/ `merge_bounded_ui_items` / `MAX_STATIC_TEXT_ITEMS=30`, live WinRT `ocr_image_bgra`), exported via `rust/crates/ima-py/src/lib.rs` (`extract_ui_snapshot` defaults `max_items=250, include_static_text=true`)
- Capture, dual-scale diff gate & privacy: `ima/vision/capture.py` (`exclude_window_from_capture`, `list_windows_zorder`, `nudge_accessibility`, `ocr_image_spans`, `ocr_image_bytes`, `get_cursor_pos`, `get_foreground_window`, `extract_ui_for_capture`, `ScreenCapturer` parallel UIA+capture + cursor/other_windows), `ima/vision/change_gate.py` (`ChangeGate`, `ChangeGateResult` splitting `pixel_changed` vs `heartbeat_due`, `compute_roi_mad`), `ima/vision/privacy_guard.py:48` (`PrivacyGuard`)
- Controller wiring: `ima/main.py` (`_ensure_non_guide_capture_excluded`, `_capture_screen_safe`), `ima/controller/grounding_mixin.py` (`_refine_model_call` `thinking_level="off"` / `max_tokens=96` / `2.5s`, verified 0-VLM cache hit, `crop_id` registry, `_maybe_refine_annotate_payload`, `_maybe_refine_gui_proposal_detailed`, `_execute_annotate_screen`, `_execute_inspect_region`), `ima/controller/post_action_verify.py` (`supplement_ocr_if_sparse`, `verify_post_gui_action`)

## Known traps

- The former `ima/ui` ↔ `ima/vision` cycle is **resolved** by moving `guide_grammar.py` into `ima/vision/`. Keep all new imports pointing to `ima.vision.guide_grammar`.
- `guide_grammar.py` (1,127), `guide_overlay.py` (1,251), `grounding_refine.py` (1,160+), and `ui_elements.py` (1,620+) are >1,000 lines — read targeted ranges.

## If you change this

- **Hits:** `ima/actions/policy.py`, `ima/actions/executor.py`, `rust/crates/ima-win32/src/perception.rs`, `tests/unit/test_phase2_intuitive_vision.py`, `tests/unit/test_phase1_2_e2e_qa.py`, `tests/unit/test_tier2_perception_v2.py`, `tests/unit/test_phase2_perception.py`, `tests/unit/test_grounding_refine.py`, `tests/ui/test_guide_overlay.py`, `tests/unit/test_ui_elements.py`, `tests/unit/test_change_gate.py`, `tests/unit/test_v2_1_hands_and_modes.py`
- **Does not hit:** `ima/audio/`, `ima/formatting.py`, `colab/gateway_server.py`
