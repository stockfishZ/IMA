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

1. Init & wiring: `ima/main.py:115` (`ImaController`), `:135` (`__init__`), `:394` (`_connect_signals`), `:459` (`start`), `:574` (`stop`)
2. Voice input & STT: `ima/controller/backends_mixin.py:84` (`_get_or_create_stt_client`), `:119` (`_try_local_stt`), `:154` (`_transcribe_voice`), `ima/controller/turn_loop_mixin.py:75` (`handle_voice_turn`)
3. Local fast-paths: `ima/controller/actions_mixin.py:43` (`_execute_local_control`), `:149` (`_execute_instant_match`), `ima/actions/instant.py:472` (`match_local_control`), `:564` (`InstantCommandMatcher`)
4. Prompt execution & loop guards: `ima/controller/turn_loop_mixin.py` (`submit_prompt`, names-first UIA diff refresh, popup-click pixel refresh, stable final-round `tool_choice="none"`, adaptive `low`/`high`/`max` reasoning, oscillation 2-cycle detection, live DSML 1-shot repair, mid-loop checkpoint compaction)
5. Mode & live mic: `ima/main.py:883` (`set_assistant_mode`), `:963` (`set_live_mic`), `:1025` (`_await_and_relisten`), `:1242` (`_record_telemetry`)
6. Tool schemas & entrypoint: `ima/controller/tools.py:34` (`IMA_TOOLS`), `ima/main.py:1261` (`main`)

## Known traps

- Keep monkeypatchable attributes (`load_settings`, `SingleInstanceLock`, `exclude_window_from_capture`, `webbrowser`, `GeminiClient`, `_drive_sync_candidate_roots`) and logger `"ima.main"` accessible on `ima/main.py`; mixins resolve via `_main_attr()` in `ima/controller/prompt_helpers.py:40`.

## If you change this

- **Hits:** `tests/unit/test_phase1_loop.py`, `tests/unit/test_phase0_work_defaults.py`, `tests/unit/test_v2_1_hands_and_modes.py`, `tests/unit/test_app_controller.py`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_v2_optimizations.py`, `tests/unit/test_freefall_integration.py`
- **Does not hit:** `colab/gateway_server.py`, `ima/formatting.py` (unless changing HUD rendering)
