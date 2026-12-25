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

- Annotation grammar & schemas (pure stdlib, lives in `ima/vision/`): `ima/vision/guide_grammar.py:90` (`AnnotationKind`), `:105` (`GuideAnnotation`), `:517` (`parse_annotation_dict`), `:732` (`parse_annotation_line`), `:952` (`parse_annotations`), `:1021` (`map_annotation_to_rect`), `:1141` (`resolve_element_annotations`)
- Compatibility shim: `ima/ui/guide_grammar.py` (21 lines, pure re-export — do not add logic or new imports)
- Screen overlay & cursor: `ima/ui/guide_overlay.py:56` (`_ClickRipple`), `:65` (`_load_cursor_svg_asset`), `:137` (`_cached_cursor_pixmaps`), `:192` (`GuideOverlay`)
- Crop & zoom refinement: `ima/vision/grounding_refine.py:66` (`RefineOutcome`), `:129` (`compute_refine_crop`), `:662` (`refine_box`), `:766` (`refine_annotation_items`), `:902` (`refine_annotation_payload`), `:948` (`refine_gui_target`)
- UI tree, delta diffs & background UIA actions: `ima/vision/ui_elements.py:174` (`UIElement` w/ `is_static`, `focused`, `compact_rect`, `source`), `UIElementTable`, `diff_ui_tables`, `probe_element_at_point` (fail-closed password blanking), `uia_press_element`, `uia_set_value`, `extract_ui_elements` (Rust `extract_ui_snapshot` fast path w/ Chromium/Electron nudge cooldown, 1.2 s / 60 s slow-UIA backoff & empty-result Python MSAA+UIA fallback)
- Native Rust perception: `rust/crates/ima-win32/src/perception.rs` (`list_windows_zorder`, `nudge_accessibility`, `extract_ui_snapshot` w/ `IUIAutomation2::put_TransactionTimeout(1200)`, `CacheRequest` & fail-closed `IsPassword`), exported via `rust/crates/ima-py/src/lib.rs`
- Capture, diff gate & privacy: `ima/vision/capture.py:124` (`exclude_window_from_capture`), `list_windows_zorder`, `nudge_accessibility`, `ocr_image_bytes` (future WinRT hook stub), `:325` (`get_foreground_window`), `extract_ui_for_capture`, `ScreenCapturer`, `ima/vision/change_gate.py:37` (`ChangeGate`), `ima/vision/privacy_guard.py:41` (`PrivacyGuard`)
- Controller wiring: `ima/main.py:1147` (`_capture_screen_safe`), `ima/controller/grounding_mixin.py:59` (`_refine_model_call`), `:94` (`_maybe_refine_annotate_payload`), `:284` (`_maybe_refine_gui_proposal_detailed`), `:376` (`_execute_annotate_screen`), `:551` (`_execute_inspect_region`)

## Known traps

- The former `ima/ui` ↔ `ima/vision` cycle is **resolved** by moving `guide_grammar.py` into `ima/vision/`. Keep all new imports pointing to `ima.vision.guide_grammar`.
- `guide_grammar.py` (1,192), `guide_overlay.py` (1,251), `grounding_refine.py` (1,068), and `ui_elements.py` (1,064) are >1,000 lines — read targeted ranges.

## If you change this

- **Hits:** `ima/actions/policy.py`, `ima/actions/executor.py`, `rust/crates/ima-win32/src/perception.rs`, `tests/unit/test_phase2_perception.py`, `tests/unit/test_grounding_refine.py`, `tests/ui/test_guide_overlay.py`, `tests/unit/test_ui_elements.py`, `tests/unit/test_change_gate.py`, `tests/unit/test_v2_1_hands_and_modes.py`
- **Does not hit:** `ima/audio/`, `ima/formatting.py`, `colab/gateway_server.py`
