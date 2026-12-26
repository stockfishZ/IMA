---
type: object
universe: live
status: verified
verified_commit: uncommitted
description: LLM/STT backend clients, session monitor, and Colab GPU gateway
---

# Backends & Gateway

Interchangeable model/STT clients under `ima/client/` and the standalone FastAPI gateway under `colab/`.

## Source citations

- OpenAI-compatible / Colab gateway client: `ima/client/gateway_client.py:108` (`validate_gateway_url`), `:134` (`GatewayClient`), `:370` (`health`), `:433` (`transcribe`), `:455` (`stream_chat`; skips Colab default `frequency_penalty=0.3` when `tools` is non-empty)
- Gemini client: `ima/client/gemini_client.py:54` (`_thinking_config_for_model`; supports explicit `thinking_level` budgets on `gemini-2.5-flash*`), `:126` (`_translate_tools`), `:232` (`_translate_messages`), `:322` (`GeminiClient`), `:514` (`health`), `:548` (`transcribe`), `:609` (`stream_chat`)
- Session health monitor: `ima/client/session_monitor.py:53` (`SessionMonitor`)
- Backend routing & switching: `ima/controller/backends_mixin.py:250` (`_try_build_fallback_client`), `:274` (`_build_backend_client`), `ima/controller/settings_mixin.py:251` (`_switch_backend_client`), `:414` (`update_gateway`), `:532`–`:592` (Drive sync)
- Standalone Colab server: `colab/gateway_server.py` (535 lines; separate HTTP/SSE boundary)

## If you change this

- **Hits:** `ima/config.py:54`, `:108`, `ima/ui/settings_presets.py`, `ima/security/egress.py`, `ima/telemetry/clock.py:178`, `tests/unit/test_gemini_client.py`, `tests/unit/test_gateway_client.py`, `tests/unit/test_gateway_client_fast.py`, `tests/unit/test_fast_cloud_backend.py`, `tests/unit/test_phase0_work_defaults.py`, `colab/test_gateway.py`
- **Does not hit:** `ima/audio/chatterbox_worker.py`, `ima/actions/input_win32.py`
