---
type: object
universe: live
status: verified
verified_commit: 229250f
description: TTS backends, Chatterbox worker, local STT, wake word, and mic pipeline
---

# TTS & Audio Pipeline

Speech output (`ima/audio/tts.py`, `chatterbox_worker.py`), local Whisper STT (`stt.py`), wake word (`wake_word.py`), mic recording (`recorder.py`), and speech filtering (`speech_filter.py`).

## Source citations

- TTS protocol & backends: `ima/audio/tts.py:40` (`TTSBackend`), `:316` (`GeminiTTSBackend`), `:482` (`EdgeNeuralBackend`), `:887` (`KokoroBackend`), `:1031` (`PiperBackend`), `:1085` (`SapiBackend`), `:1130` (`PocketTTSBackend`), `:1272` (`ChatterboxBackend`)
- TTS orchestration: `ima/audio/tts.py:1724` (`SpeechStream`), `:1791` (`LocalTTS`), `:1856` (`_build_default_chain`), `:1938` (`configure_voice`), `:2075` (`open_stream`), `:2092` (`speak`), `:2203` (`_run_stream_blocking`)
- Chatterbox worker: `ima/audio/chatterbox_worker.py` (220 lines)
- Local STT: `ima/audio/stt.py:60` (`discover_local_stt_model`), `:103` (`decode_wav_to_float32`), `:139` (`clean_whisper_text`), `:149` (`LocalSherpaSTT`)
- Wake word & mic: `ima/audio/wake_word.py` (700 lines), `ima/audio/recorder.py` (347 lines), `ima/audio/speech_filter.py` (518 lines)
- Defaults: `ima/config.py:175` (`stt_provider`), `:189` (`tts_provider="chatterbox"`)

## Known traps

- `ima/audio/tts.py` is 2,450 lines — read only the cited backend class or `LocalTTS` range.
- `openwakeword` (`pyproject.toml:29`, `ima/audio/wake_word.py:240-248`, `:597-612`) is a lazy fallback behind `sherpa_onnx` KWS despite stale docstrings.
- `pyproject.toml:28-32` omits `sherpa-onnx`, `edge-tts`, `pocket-tts`, and `chatterbox` from `[voice]` extras.

## If you change this

- **Hits:** `ima/main.py:1873`, `:1943`, `:5413`, `:5513`, `ima/ui/tray_settings.py:251`, `tests/unit/test_chatterbox_tts.py`, `tests/unit/test_edge_tts_fixes.py`, `tests/unit/test_audio_pipeline.py`, `tests/unit/test_recorder_vad_escape.py`, `tests/unit/test_speech_filter.py`, `tests/unit/test_egress.py`
- **Does not hit:** `ima/vision/`, `ima/actions/input_win32.py`, `colab/gateway_server.py`
