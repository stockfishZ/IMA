---
type: object
universe: live
status: verified
verified_commit: uncommitted
description: TTS backends, Chatterbox worker, local STT, wake word, and mic pipeline
---

# TTS & Audio Pipeline

Speech output (`ima/audio/tts.py` orchestrator + `ima/audio/tts_backends/` + `chatterbox_worker.py`), local Whisper STT (`stt.py`), wake word (`wake_word.py`), mic recording (`recorder.py`), and speech filtering (`speech_filter.py`).

## Source citations

- TTS orchestrator & facade: `ima/audio/tts.py:69`–`:163` (backend factories), `:167` (`SpeechStream`), `:234` (`LocalTTS`), `:299` (`_build_default_chain`), `:381` (`configure_voice`), `:518` (`open_stream`), `:535` (`speak`), `:646` (`_run_stream_blocking`)
- Backend modules:
  - `ima/audio/tts_backends/common.py:18` (`_tts_attr`), `:24` (`_dispatch_stream_pcm_chunks`), `:40` (`TTSBackend`), `:234` (`SpeechProsody`), `:258` (`infer_speech_style`)
  - `ima/audio/tts_backends/cloud.py:30` (`GeminiTTSBackend`), `:196` (`EdgeNeuralBackend`)
  - `ima/audio/tts_backends/local_light.py:52` (`KokoroBackend`), `:196` (`PiperBackend`), `:250` (`SapiBackend`), `:295` (`PocketTTSBackend`)
  - `ima/audio/tts_backends/chatterbox.py:53` (`_find_chatterbox_worker_python`), `:70` (`_chatterbox_worker_script`), `:90` (`ChatterboxBackend`)
- Chatterbox worker: `ima/audio/chatterbox_worker.py` (220 lines)
- Local STT: `ima/audio/stt.py:62` (`discover_local_stt_model`), `:105` (`decode_wav_to_float32`), `:145` (`clean_whisper_text`), `:158` (`LocalSherpaSTT`)
- Wake word, mic, shared hub, live steering & RoomEar VAD: `ima/audio/mic_hub.py` (`MicHub`, `subscriber_count`), `ima/audio/steer_listener.py` (`SteerListener`), `ima/audio/wake_word.py` (`WakeWordListener` w/ `mic_hub`, `shared_ring`, `get_pre_roll_pcm16`, `parse_hotkey`), `ima/audio/recorder.py` (`SharedMicRingBuffer`, `rms_level` via `_ima_rust.rms_level_i16_bytes`, `AudioRecorder` w/ `mic_hub`, `record_until_silence(..., pre_roll_pcm16=...)`), `rust/crates/ima-audio/src/ring_buffer.rs` (`AudioRingBuffer`, `rms_level_i16_bytes`), `ima/audio/speech_endpoint.py` (`RoomEar`, `incomplete_pause_seconds`, `is_stop_phrase`, `is_too_short_click`), `ima/audio/speech_filter.py`
- Defaults: `ima/config.py:172` (`stt_provider`), `:186` (`tts_provider="chatterbox"`)

## Known traps

- Keep monkeypatchable attributes (`_*_factory`, `KokoroBackend`, `_stream_pcm_chunks`, `_find_chatterbox_worker_python`, `_chatterbox_worker_script`, `importlib`) and logger `"ima.audio.tts"` on `ima/audio/tts.py`; submodules resolve via `_tts_attr()`.
- `openwakeword` (`pyproject.toml:34`, `ima/audio/wake_word.py:240-248`, `:597-612`) is a lazy fallback behind `sherpa_onnx` KWS despite stale docstrings.

## If you change this

- **Hits:** `ima/main.py`, `ima/controller/backends_mixin.py:82`, `:152`, `ima/controller/settings_mixin.py:273`, `:381`, `ima/controller/turn_loop_mixin.py`, `ima/ui/settings_dialog.py:137`, `tests/unit/test_live_steering_audio.py`, `tests/unit/test_live_steering_loop.py`, `tests/unit/test_phase1_2_e2e_qa.py`, `tests/unit/test_tier3_voice_ring_and_tools.py`, `tests/unit/test_tier3_rust_audio_capture.py`, `tests/unit/test_chatterbox_tts.py`, `tests/unit/test_edge_tts_fixes.py`, `tests/unit/test_audio_pipeline.py`, `tests/unit/test_speech_endpoint.py`, `tests/unit/test_recorder_vad_escape.py`, `tests/unit/test_speech_filter.py`, `tests/unit/test_egress.py`
- **Does not hit:** `ima/vision/`, `ima/actions/input_win32.py`, `colab/gateway_server.py`
