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

- Prefix stability, lean Work prompt & Per-App Playbooks: `ima/memory/context_builder.py` (`ContextBuilder`, `WORK_SYSTEM_PROMPT`, `get_app_playbook` injected strictly in dynamic user turn, `build_static_system`, `build_dynamic_context`, `is_poisoned_tool_markup`), `ima/memory/visual_notes.py` (generalized EE + path/URL/error/app `extract_entities`)
- Loop pruning, compaction, aliasing & `<=60`-token observation: `ima/controller/prompt_helpers.py` (`_ZOOM_CROP_PREFIX`, `UI_CONTROLS_DIFF_HEADER`, `_prune_loop_images_and_ui`, `estimate_loop_tokens`, `compact_loop_messages`, `resolve_tool_alias`, `format_tool_validation_error`, `format_observation_block`)
- Bounded `<=120`-token working memory & circuit breakers: `ima/controller/task_state.py` (`TaskStateLedger` w/ `Plan`/`Facts`/`Avoid`, `OscillationTracker` w/ quantized 2/3-cycles & 3-step zero-progress `check_circuit_breaker`, `action_may_open_overlay`, `should_attach_screenshot`), `ima/controller/turn_loop_mixin.py` + `ima/controller/tool_dispatch.py` + `ima/controller/post_action_verify.py` (`DistressLadder` Step-1 `"off"` + 3-rung escalation, safe GUI micro-batching)
- Frozen mode-scoped tool schemas: `ima/controller/tools.py` (`IMA_TOOLS` 28 tools / 11,253 B, `get_tools_for_mode` frozen KV-cache subsets, `SEARCH_MEMORY_TOOL_SCHEMA`, `_WORK_CAPTURE_MIN_MAX_EDGE = 1280`)
- Secret-redaction cache: `ima/security/redact.py:151` (`_reset_proxy_cache`), `:160` (`proxy_passwords` cached on `*_PROXY` env tuple + 30s TTL)
- Usage telemetry: `ima/telemetry/clock.py:70` (`TurnClock`), `:178` (`add_usage` — OpenAI & Gemini token/cache/reasoning fields), `:261` (`clocks`), `:306` (`to_dict`), `:349` (`TelemetryLogger`), `:424` (`summarize_telemetry`)
- Config knobs: `ima/config.py` (`work_history_turns`, `session_idle_reset_minutes`, `session_max_turns`, `escalation_model`, `work_live_thoughts`)

## If you change this

- **Hits:** `ima/client/gateway_client.py`, `ima/client/gemini_client.py`, `ima/controller/turn_loop_mixin.py`, `ima/controller/tool_dispatch.py`, `ima/controller/post_action_verify.py`, `ima/vision/ui_elements.py` (`diff_ui_tables`), `tests/unit/test_tier1_2_cognitive_harness.py`, `tests/unit/test_tier2_turn_loop_integration.py`, `tests/unit/test_phase1_loop.py`, `tests/unit/test_phase1_helpers.py`, `tests/unit/test_phase1_client_knobs.py`, `tests/unit/test_tool_schemas.py`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_memory_context.py`, `tests/unit/test_telemetry_clock.py`
- **Does not hit:** `ima/audio/`, `ima/actions/input_win32.py`, `ima/ui/win_dwm.py`
