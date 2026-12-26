---
type: process
universe: live
status: verified
verified_commit: uncommitted
description: End-to-end voice/text turn loop across ima/controller/ and ImaController
consumes: [../objects/contracts.md, ../objects/tts-audio.md, ../objects/backends.md, ../objects/guide-grounding.md, ../objects/token-efficiency.md]
produces: []
---

# Turn Loop

Voice or HUD text input → local control / instant match → capture & context build → backend stream → grounding / hands / TTS → live mic relisten.

## Steps (source citations)

1. Init & wiring: `ima/main.py` (`ImaController`, `__init__` wiring shared `MicHub` / `wake_word.shared_ring` -> `AudioRecorder` / `SteerListener`, `_connect_signals`, `start` w/ permanent WDA + Work shell prewarm, `stop`, `_start_steer_listener_if_enabled`, `_stop_steer_listener`, `steer_active_turn`, `_on_hud_steer_mic_toggled`, `_ensure_non_guide_capture_excluded`, `_capture_screen_safe`), `rust/crates/ima-win32/src/capture_fast.rs` (`capture_region_bgra` wired in `ima/vision/capture.py`)
2. Voice input, end-of-speech refresh & live steering: `ima/controller/backends_mixin.py:82` (`_get_or_create_stt_client`), `:117` (`_try_local_stt`), `:152` (`_transcribe_voice`), `ima/controller/steering.py` (`SteeringMailbox`, `format_live_steering_message`, `should_refresh_voice_capture`), `ima/controller/turn_loop_mixin.py` (`_transcribe_recorded_audio` w/ partial reuse, PCM16 fast-path & `is_non_visual_instant_text` capture cancel, `handle_voice_turn` w/ `wake_word.get_pre_roll_pcm16` + end-of-speech capture refresh, `_consume_live_steering`)
3. Local fast-paths & Direct UIA Binding: `ima/controller/actions_mixin.py` (`_execute_local_control`, `_execute_instant_match`, `_execute_instant_proposal`), `ima/actions/instant.py` (`match_local_control`, `InstantCommandMatcher`, `match_uia_button`, `is_non_visual_instant_text`)
4. Prompt execution & loop guards: `ima/controller/turn_loop_mixin.py` (`submit_prompt` w/ once-per-turn `is_cdp_available` tool freeze, Direct UIA binding, cross-turn interrupted `TaskStateLedger` recovery, multi-model leaked-tool salvage before DSML repair, `_stream_round_with_watchdog` 20s/60s + mid-stream steer preemption + `tool_call_ready` Tier-0 speculation), `ima/controller/tool_dispatch.py` (`ToolDispatchMixin`: `salvage_leaked_tool_calls`, `is_speculative_tier0_eligible`, `execute_read_screen_text_tool` w/ policy+privacy_guard+audit, Pass 2 concurrent reads + `search_memory` + `read_screen_text` + `browser_tabs(list)`/`browser_read_dom` + speculative reuse, Pass 3.5 inline Work power tools incl. `window_control` + `browser_*`, Pass 4 safe GUI micro-batching `can_micro_batch_next` + `SteeringMailbox` hold/settle gates), `ima/controller/grounding_mixin.py` (`_refine_model_call` `thinking_level="off"` + 256→768 reasoning retry, `_prepare_inspect_region` >=80% fullscreen guard), `ima/controller/post_action_verify.py` (`DistressLadder`, `verify_post_gui_action` w/ `som_overlay_enabled` & `prompt_hint`, `supplement_ocr_if_sparse`, `compute_uia_viewport_coverage`)
5. Mode & live mic: `ima/main.py` (`set_assistant_mode` w/ Work shell prewarm, `set_live_mic`, `_on_wake_qt` w/ client prewarm + `continuous_listening` auto-live-mic, `_run_hud_prompt_turn`, `_await_and_relisten`, `_record_telemetry`)
6. Tool schemas & entrypoint: `ima/controller/tools.py` (`IMA_TOOLS`, `WINDOW_CONTROL_TOOL_SCHEMA`, `BROWSER_CDP_TOOL_SCHEMAS`, `get_tools_for_mode(..., include_browser_cdp=...)` frozen cache, `SEARCH_MEMORY_TOOL_SCHEMA`), `ima/main.py` (`main`)

## Known traps

- Keep monkeypatchable attributes (`load_settings`, `SingleInstanceLock`, `exclude_window_from_capture`, `webbrowser`, `GeminiClient`, `_drive_sync_candidate_roots`) and logger `"ima.main"` accessible on `ima/main.py`; mixins resolve via `_main_attr()` in `ima/controller/prompt_helpers.py:45`.

## If you change this

- **Hits:** `tests/unit/test_phase1_2_e2e_qa.py`, `tests/unit/test_live_steering_loop.py`, `tests/unit/test_phase2_intuitive_vision.py`, `tests/unit/test_steer_ui_and_takeover.py`, `tests/unit/test_tier3_integration.py`, `tests/unit/test_tier3_any_model_guarantee.py`, `tests/unit/test_tier3_browser_cdp_and_instant.py`, `tests/unit/test_tier3_voice_ring_and_tools.py`, `tests/unit/test_tier2_turn_loop_integration.py`, `tests/unit/test_tier1_2_cognitive_harness.py`, `tests/unit/test_phase1_loop.py`, `tests/unit/test_phase0_work_defaults.py`, `tests/unit/test_v2_1_hands_and_modes.py`, `tests/unit/test_app_controller.py`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_task_state_and_loop.py`, `tests/unit/test_v2_optimizations.py`, `tests/unit/test_freefall_integration.py`
- **Does not hit:** `colab/gateway_server.py`, `ima/formatting.py` (unless changing HUD rendering)
