# Changelog

All notable changes to **IMA** are documented in this file.

## [2.0.0] - 2026-12-20

Branch: `v2` · Tag: `v2.0.0` · Tests: `647 passed in 60.69s` (up from `617 passed` on `v1.1.0`)

### Added
- **Offline `sherpa-onnx` Whisper INT8 STT (`ima/audio/stt.py`):** Lazy, thread-safe local speech-to-text supporting `base.en` and `tiny.en` INT8 ONNX models under `data/models/stt/` (`stt_provider = "auto"`, `local_stt_model = "auto"`), with blank-audio hallucination filtering, configurable thread count, and graceful fallback to pooled cloud STT when local model files are absent.
- **Global Hotkey Collision Fallbacks (`ima/audio/wake_word.py`, `ima/actions/kill_switch.py`):**
  - Wake hotkeys try `Alt+Space` -> `Ctrl+Shift+Space` -> `Ctrl+Alt+Space`.
  - Kill-switch hotkeys try `F12` -> `Ctrl+Shift+F12` -> `Ctrl+Alt+Pause` (with `KillSwitch` defaults also trying `Ctrl+Alt+F12` before `Ctrl+Alt+Pause`).
  - Dynamic hotkey status in the system tray menu/tooltip, warning toast on fallback or failure, and dynamic kill button label on `SafetySheet`.
- **Instant Local Control Commands (`ima/actions/instant.py`):** Zero-LLM local routing for `stop`, `cancel`, `clear_screen`, `mute`, `unmute`, `new_chat`, `show_history`, `open_settings`, `privacy_on`, and `repeat_answer`. Disabling Privacy Shield (`privacy_off`) intentionally remains UI-only.
- **v2 Optimization Regression Suite (`tests/unit/test_v2_optimizations.py`):** Covers offline STT discovery/filtering, hotkey fallback registration, low-risk auto-approval, and parallel/latency paths.

### Changed
- **Low-Risk Auto-Approval Policy (`ima/actions/policy.py`, `ima/config.py`):** `COPY_TO_CLIPBOARD` (`auto_approve_copy = True`) and allowlisted bare benign `OPEN_APP` targets (`auto_approve_allowlisted_apps = True`: `notepad`, `calc`/`calculator`, `explorer`, `mspaint`/`paint`, `code`/`vscode`) execute without blocking on the Safety Sheet. `OPEN_URL`, non-allowlisted `OPEN_APP`, `PASTE_TO_ACTIVE_WINDOW`, `WRITE_FILE`, and `RUN_SHELL_COMMAND` remain behind Ask-Every-Time approval; all Tier-3 hard blocks stay enforced.
- **Capture, ChangeGate & Endpointing (`ima/vision/capture.py`, `ima/audio/recorder.py`, `ima/main.py`):** Reused `mss` capturer, `BILINEAR` resize, skipped redundant image copy and `extract_ui` work when unnecessary, concurrent capture during recording/STT, `PIL.Image` `ChangeGate` dedup, faster adaptive/normal VAD endpointing (`700 ms` / `900 ms` configured; `690 ms` / `900 ms` measured), and shorter wake chime (`130 ms` -> `75 ms`).
- **Parallel Tool & Grounding Execution (`ima/vision/grounding_refine.py`, `ima/main.py`):** Concurrent `asyncio.gather` refinement bounded by semaphore in `grounding_refine`.
- **Client Pooling & Real TTS Telemetry (`ima/client/gateway_client.py`, `ima/client/gemini_client.py`, `ima/client/opencode_client.py`, `ima/audio/tts.py`, `ima/security/egress.py`):** Pooled STT/client reuse, egress host allowance for configured `stt_api_url`, and real first-audio TTS telemetry hooks across streaming backends (including `EdgeNeuralBackend` and `LocalTTS`).
- **Clipboard Thread Safety (`ima/actions/executor.py`):** Serialized clipboard snapshot/set/restore operations with `_clipboard_lock`.
- **Version & Docs:** Bumped package version from `0.1.0` to `2.0.0` in `pyproject.toml` and `ima/__init__.py`; updated `README.md` (Versions, verified benchmarks, offline STT setup, `chatterbox` default TTS note) and `PSD.md` (targeted v2 deltas).

### Verified Benchmarks (Windows, 12 logical CPUs, `sherpa-onnx 2.0.4` INT8, 4 threads)
Baseline from `data/logs/telemetry.jsonl` (`n=50` turns, `n=7` voice turns):
- STT (`3 s` / `5 s` / `6.6 s`): `9,078 ms` p50 (max `21,516 ms`) -> `base.en` INT8 `260 ms` / `473 ms` / `511 ms` (**94.4-97.1% faster**), `tiny.en` INT8 `158 ms` / `262 ms` / `328 ms` (**96.4-98.3% faster**).
- Screen capture (`extract_ui=False`): `287.7 ms` (`extract_ui=True`) -> `63.3 ms` (**78.0% faster**).
- Local voice control command: `30,109 ms` observed p50 (`17,312 ms` post-record) -> `260 ms` (`base.en`) / `158 ms` (`tiny.en`) (**99.1-99.5% faster**).
- Voice auto-approved action: `30,109 ms` (+ manual SafetySheet click) -> `260 ms` / `158 ms` (**99.1-99.5% faster** to dispatch).
- Local voice pipeline (`capture + STT`, 3 s clip): `9,312 ms` -> `260 ms` / `158 ms` (**97.2-98.3% faster**).
- Cloud Q&A full voice turn (external LLM held at `8,000 ms` p50): `17,312 ms` modelled (`30,109 ms` observed) -> `8,260 ms` (`base.en`) / `8,158 ms` (`tiny.en`) (**52.3-52.9% faster modelled; 72.6-72.9% vs observed**).
- `ChangeGate` dedup (10 unchanged frames, 5 s apart): `90%` re-uploads -> `0%`; `PIL.Image` check vs WebP decode: `15.1 ms` -> `1.3 ms` (**91.4% faster**).
- Parallel `grounding_refine` (3 items x 250 ms mock VLM): `905.1 ms` -> `308.6 ms` (**65.9% faster**, 2.93x).
- VAD endpointing & WAV trim: `1,350 ms` -> `690 ms` adaptive / `900 ms` normal (**48.9% / 33.3% faster**); WAV size **36.5-51.7% smaller**.
- Wake chime: `130 ms` -> `75 ms` (**42.3% faster**).

---

## [1.1.0] - 2026-12-20

Branch: `main` · Commit: `706cd17` · Tag: `v1.1.0` · Tests: `617 passed`

### Added
- **Chatterbox TTS Worker (`ima/audio/chatterbox_worker.py`, `ima/audio/tts.py`):** Dedicated worker process and default `tts_provider = "chatterbox"` configuration in `ima/config.py`.
- **OpenCode CLI / Zen Backend (`ima/client/opencode_client.py`):** OpenCode CLI backend and `auth.json` key resolution.
- **Grounding Refinement (`ima/vision/grounding_refine.py`):** Iterative region refinement for Guide Mode callouts.
- **Reworked Settings Dialog (`ima/ui/tray_settings.py`):** Expanded provider, voice, and diagnostic controls.

### Fixed & Tested
- Edge TTS fixes and unit suites (`test_chatterbox_tts.py`, `test_edge_tts_fixes.py`, `test_fast_cloud_backend.py`, `test_grounding_refine.py`, `test_opencode_client.py`).

---

## [1.0.0] - 2026-12-19

Commit: `c2ea03f` · Tag: `v1.0.0`

### Added
- Baseline IMA v1 desktop companion with Guide Mode grounding, multi-backend voice and cloud stack, Antigravity-style Liquid Glass UI, 3-layer SQLite/FTS5 memory, Privacy Shield, Ask-Every-Time Safety Sheet, Tier-3 denylist, and Google Colab Pro GPU gateway.
