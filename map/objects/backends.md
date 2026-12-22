---
type: object
universe: live
status: verified
verified_commit: 229250f
description: LLM/STT backend clients, session monitor, and Colab GPU gateway
---

# Backends & Gateway

Interchangeable model/STT clients under `ima/client/` and the standalone FastAPI gateway under `colab/`.

## Source citations

- OpenAI-compatible / Colab gateway client: `ima/client/gateway_client.py:101` (`validate_gateway_url`), `:127` (`GatewayClient`), `:352` (`health`), `:411` (`transcribe`), `:433` (`stream_chat`)
- Gemini client: `ima/client/gemini_client.py:36` (`_thinking_config_for_model`), `:103` (`_translate_tools`), `:209` (`_translate_messages`), `:299` (`GeminiClient`), `:491` (`health`), `:525` (`transcribe`), `:586` (`stream_chat`)
- OpenCode CLI client: `ima/client/opencode_client.py:32` (`normalize_opencode_model`), `:40` (`find_opencode_executable`), `:123` (`OpenCodeClient`), `:193` (`stream_chat`)
- Session health monitor: `ima/client/session_monitor.py:53` (`SessionMonitor`)
- Backend routing & switching: `ima/main.py:2041` (`_try_build_fallback_client`), `:2065` (`_build_backend_client`), `:5391` (`_switch_backend_client`), `:5546` (`update_gateway`), `:5664`–`:5725` (Drive sync)
- Standalone Colab server: `colab/gateway_server.py` (536 lines; separate HTTP/SSE boundary)

## If you change this

- **Hits:** `ima/config.py:54`, `:109`, `:169`–`:178`, `ima/ui/tray_settings.py:77`–`:171`, `ima/security/egress.py`, `ima/telemetry/clock.py:178`, `tests/unit/test_gemini_client.py`, `tests/unit/test_gateway_client.py`, `tests/unit/test_gateway_client_fast.py`, `tests/unit/test_fast_cloud_backend.py`, `tests/unit/test_opencode_client.py`, `colab/test_gateway.py`
- **Does not hit:** `ima/audio/chatterbox_worker.py`, `ima/actions/input_win32.py`
