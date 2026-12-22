---
type: object
universe: live
status: verified
verified_commit: 229250f
description: Prefix stability, loop pruning, unchanged-screen skip, and usage telemetry
---

# Token Efficiency & Telemetry

Prompt caching stability, stale loop image/UI pruning, unchanged-screen skips, and token usage accounting (added in `229250f`).

## Source citations

- Prefix stability: `ima/memory/context_builder.py:103` (`ContextBuilder`), `:168` (`build_messages`), `:225`–`:230`/`:257`–`:258` (Work mode skips notes & trims history), `:271` (`build_static_system`), `:283` (`build_dynamic_context`), `:310` (`build_current_user`)
- Loop pruning (in `main.py`): `ima/main.py:1024` (`_is_zoom_crop_user_msg`), `:1041` (`_is_full_image_user_msg`), `:1052` (`_strip_ui_controls_block`), `:1078` (`_prune_loop_images_and_ui`)
- Unchanged-screen skip: `ima/main.py:4756`–`:4787` (appends text-only note instead of resending image inside `submit_prompt`)
- Usage telemetry: `ima/telemetry/clock.py:70` (`TurnClock`), `:178` (`add_usage` — OpenAI & Gemini token/cache/reasoning fields), `:261` (`clocks`), `:306` (`to_dict`), `:349` (`TelemetryLogger`), `:424` (`summarize_telemetry`)
- Config knobs: `ima/config.py:232` (`work_history_turns`), `:233` (`session_idle_reset_minutes`), `:234` (`session_max_turns`)

## If you change this

- **Hits:** `ima/client/gateway_client.py:433`, `ima/client/gemini_client.py:586`, `ima/main.py:4078`–`:5033`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_memory_context.py`, `tests/unit/test_telemetry_clock.py`
- **Does not hit:** `ima/audio/`, `ima/actions/input_win32.py`, `ima/ui/win_dwm.py`
