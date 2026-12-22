---
type: process
universe: live
status: verified
verified_commit: 229250f
description: End-to-end voice/text turn loop inside ImaController
consumes: [../objects/contracts.md, ../objects/tts-audio.md, ../objects/backends.md, ../objects/guide-grounding.md, ../objects/token-efficiency.md]
produces: []
---

# Turn Loop

Voice or HUD text input → local control / instant match → capture & context build → backend stream → grounding / hands / TTS → live mic relisten.

## Steps (source citations)

1. Init & wiring: `ima/main.py:1511` (`ImaController.__init__`), `:1772` (`_connect_signals`), `:2146` (`start`), `:2261` (`stop`)
2. Voice input & STT: `ima/main.py:1873` (`_get_or_create_stt_client`), `:1908` (`_try_local_stt`), `:1943` (`_transcribe_voice`), `:3705` (`handle_voice_turn`)
3. Local fast-paths: `ima/main.py:3486` (`_execute_local_control`), `:3592` (`_execute_instant_match`), `ima/actions/instant.py:472` (`match_local_control`), `:564` (`InstantCommandMatcher`)
4. Prompt execution & unchanged-skip: `ima/main.py:4078`–`:5033` (`submit_prompt`; unchanged-screen skip at `:4756`–`:4787`)
5. Mode & live mic: `ima/main.py:2574` (`set_assistant_mode`), `:2654` (`set_live_mic`), `:2716` (`_await_and_relisten`)
6. Entrypoint: `ima/main.py:5732` (`main`)

## Known traps

- `ima/main.py` is 5,784 lines. Never load it whole — read only the cited step range.
- `submit_prompt` alone spans lines `4078`–`5033`.

## If you change this

- **Hits:** `tests/unit/test_v2_1_hands_and_modes.py`, `tests/unit/test_app_controller.py`, `tests/unit/test_token_efficiency.py`, `tests/unit/test_v2_optimizations.py`, `tests/unit/test_freefall_integration.py`
- **Does not hit:** `colab/gateway_server.py`, `ima/formatting.py` (unless changing HUD rendering)
