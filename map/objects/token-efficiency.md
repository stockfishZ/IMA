---
type: object
universe: live
status: verified
verified_commit: uncommitted
description: Prefix stability, loop pruning, unchanged-screen skip, and usage telemetry
---

# Token Efficiency & Telemetry

Prompt caching stability, stale loop image/UI pruning, unchanged-screen skips, and token usage accounting.

## Source citations

- Prefix stability: `ima/memory/context_builder.py` (`ContextBuilder`, `build_messages`, `is_poisoned_tool_markup`, Work `(app_name, window_title)` isolation, `build_static_system`, `build_dynamic_context`, `build_current_user`)
- Loop pruning, compaction & diffs: `ima/controller/prompt_helpers.py` (`_ZOOM_CROP_PREFIX`, `_is_zoom_crop_user_msg`, `_is_full_image_user_msg`, `_strip_ui_controls_block`, `_prune_loop_images_and_ui`, `UI_CONTROLS_DIFF_HEADER`, `estimate_loop_tokens`, `compact_loop_messages`)
- Unchanged-screen skip & loop guards: `ima/controller/task_state.py` (`should_attach_screenshot`, `action_may_open_overlay`, `OscillationTracker`), `ima/controller/turn_loop_mixin.py` (stable final-round `tool_choice="none"`, adaptive `low`/`high`/`max` reasoning capped at 2 escalations, live DSML 1-shot repair, mid-loop checkpoint compaction)
- Compact tool schemas: `ima/controller/tools.py` (27 tools, 10,196 compact JSON bytes — 45.0% smaller than original 21 tools at 18,543 B)
- Secret-redaction cache: `ima/security/redact.py` (`proxy_passwords` cached on `*_PROXY` env tuple + 30s TTL, `_reset_proxy_cache`)
- Usage telemetry: `ima/telemetry/clock.py:70` (`TurnClock`), `:178` (`add_usage` — OpenAI & Gemini token/cache/reasoning fields), `:261` (`clocks`), `:306` (`to_dict`), `:349` (`TelemetryLogger`), `:424` (`summarize_telemetry`)
- Config knobs: `ima/config.py:232` (`work_history_turns`), `:233` (`session_idle_reset_minutes`), `:234` (`session_max_turns`)

## If you change this

- **Hits:** `ima/client/gateway_client.py`, `ima/client/gemini_client.py`, `ima/controller/turn_loop_mixin.py`, `ima/vision/ui_elements.py` (`diff_ui_tables`), `tests/unit/test_phase1_loop.py`, `tests/unit/test_phase1_helpers.py`, `tests/unit/test_phase1_client_knobs.py`, `tests/unit/test_tool_schemas.py`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_memory_context.py`, `tests/unit/test_telemetry_clock.py`
- **Does not hit:** `ima/audio/`, `ima/actions/input_win32.py`, `ima/ui/win_dwm.py`
