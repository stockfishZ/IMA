# Changelog

All notable changes to **IMA** are documented in this file.

## [3.1.1] - 2026-12-26

Branch: `v3.1.1` (forked from `origin/main` `fdbda54`) · Rust tests: `43 passed` (`ima-audio` 10, `ima-core` 12, `ima-win32` 21) · Python tests: `1,124 passed, 1 skipped` (`IMA_DISABLE_RUST=1` fallback: `217 passed`)

### Added
- **Tier 3 Native Speed, Instant Controls & Direct Browser Channel:**
  - **Opt-In Loopback Chromium CDP (`ima/actions/browser_cdp.py`):** Loopback-only (`127.0.0.1:9222`) `browser_tabs`, `browser_navigate`, `browser_read_dom`, and `browser_act` with `PrivacyGuard` URL/title checks, password/cookie/storage hard-blanking, `SafetySheet` gating, and automatic UIA/vision fallback when closed.
  - **Expanded Zero-AI Instant Router & Direct UIA Button Binding (`ima/actions/instant.py`, `ima/actions/desktop_tools.py`):** `<50 ms` local routing for browser tabs, navigation, scroll, edit/zoom/media hotkeys, `window_control` (minimize/maximize/restore/snap/close), and unambiguous 1-match `"click <button>"` UIA binding (skipping screenshot capture on non-visual commands).
  - **Rust `AudioRingBuffer` & Native BGRA Capture (`rust/crates/ima-audio/src/ring_buffer.rs`, `rust/crates/ima-win32/src/capture_fast.rs`):** 2-second lock-free wake pre-roll ring buffer + zero-copy `rms_level_i16_bytes` (`~2 µs/call`), plus GIL-released Win32 BGRA capture (`~7–22 ms`) with automatic `mss` fallback.
  - **Mid-Stream Speculative Tier-0 Dispatch (`ima/client/gateway_client.py`, `ima/controller/tool_dispatch.py`):** Launches strictly Tier-0 read-only tool calls while SSE streaming finishes (`tool_call_ready`).
- **Tier 2 Grounded Perception v2, Inline Power Tools, Working Memory & Live Work Thoughts:**
  - **Persistent Rust UIA STA Worker + Local WinRT OCR (`rust/crates/ima-win32/src/perception.rs`, `ima/vision/ui_elements.py`):** Cached server-side `OrCondition` filtering (`~69 ms` warm), compact control state (`*` focused, `[x]` checked, `[dis]` disabled, redacted `val`), salience ranking, `(role, name)` stale-`#id` auto-rebind, and local `~4 ms` `Windows.Media.Ocr` (`ocr_image_bgra`) auto-merged when native UIA finds `<8` controls.
  - **Inline Power Tools, Safe Micro-Batching & Fast Text Entry (`ima/controller/tool_dispatch.py`, `ima/actions/gui_executor.py`, `ima/actions/input_win32.py`):** Promoted shell/file/URL/clipboard tools to inline Work-loop execution, added safe target-less `click → type → Enter` micro-batching, atomic `type_text` target+clear+batched `SendInput` (`132–148×` faster), and per-app Playbooks injected strictly in dynamic user context (100% KV-cache invariant).
  - **Structured Working Memory & 3-Rung Self-Correction (`ima/controller/task_state.py`, `ima/controller/post_action_verify.py`):** Bounded `<=120`-token `TaskStateLedger` v2 (`Plan` + `Sticky Facts` + `Avoid`), read-only FTS5 `search_memory`, 3/4-step zero-progress & oscillation circuit breakers, `<=60`-token `[OBSERVATION]` with `200×200 px` local ROI MAD, and 3-rung distress ladder.
  - **Live Text "Think-Out-Loud" Work Feed (`ima/ui/hud_window.py`):** Silent, click-through, non-focus-stealing redacted thought ticker inside the floating Work pill (zero TTS).
- **Tier 1 Speed, Reliability & Any-Model Resilience:**
  - Eliminated double post-VAD Whisper runs (`last_partial_matches_voiced()` + `transcribe_pcm16`), lowered `vad_silence_ms` to `700 ms`, defaulted `tts_provider="auto"`, enabled HTTP/2 (`h2`) + wake TLS `prewarm()`, RAM-only hot capture (`save=False`), Step-1 `thinking_level="off"` (DeepSeek `thinking: {"type": "disabled"}` + Gemini `thinkingBudget: 0`), refine reasoning-starvation auto-retry (`256 → 768`), deterministic JSON tool-arg repair (incl. Windows `\` paths), and live salvage/execution of DeepSeek `<｜DSML｜invoke>`, Qwen `<tool_call>`, and Anthropic `<invoke>` leaks.
  - Fixed 6 critical reliability bugs: `ChangeGate` 2 s heartbeat decoupled from `pixel_changed`, automatic `focus_window_hardened` before keyboard/pointer actions (fixing unfocused `Ctrl+T`), `IMA_EVENT_TAG` on `send_ctrl_v`, non-text clipboard protection, idle-`F12` shell isolation + `release_all_inputs()`, virtual-desktop bounds validation, per-monitor `QScreen` DPI mapping, and strict Anthropic message-role alternation.
- **Phase 3 Desktop & Power-Channel Tools (`ima/actions/desktop_tools.py`, `ima/actions/shell_session.py`, `ima/controller/tools.py`):** Added `list_windows`, `focus_window`, `read_clipboard`, `wait`, `patch_file`, and `grep_files`, a stateful `PersistentPowerShellSession`, verified click echo, slow-UIA backoff guard, and instant `switch to` / `focus` / `wait` / `grep` local routing.
- **Phase 2 Native Rust UIA & Z-Order Perception (`rust/crates/ima-win32/src/perception.rs`):** Added native Rust Z-order window listing, Chromium/Electron accessibility nudging, high-coverage UIA snapshots, and refine-skip when UIA grounding is already exact.
- **Phase 1 Token & Loop Efficiency:** Compacted tool schemas, added KV-cache prefix guards, UIA delta diffs (`diff_ui_tables`), adaptive reasoning escalation, mid-loop compaction (`128k` context budget), oscillation tracking, and cached proxy-password redaction.
- **v3.1 Voice & Floating Glass UX (on `main` `fdbda54`):** Floating obsidian/frosted pill & HUD, 2-pane Settings with Geist fonts, screen-edge focus aura (`ima/ui/skydive_aura.py`), RoomEar dynamic ambient-noise VAD + incomplete-sentence endpointing (`ima/audio/speech_endpoint.py`), live partial voice transcript pill, `Strict` / `Balanced` / `Turbo` security tiers, rolling `[TASK STATE]` ledger, Windows app discovery, and cross-window Work history isolation.

### Changed
- **Monolith Refactors:** Split `ima/actions/executor.py` (`2,189 → 565` lines) into `gui_executor.py` + `file_and_shell_executor.py`, and split `ima/controller/turn_loop_mixin.py` (`2,144 → 955` lines) into `tool_dispatch.py` + `post_action_verify.py`, preserving all facade exports and loggers.
- **Refocused Product Identity & Agent Docs:** Realigned `README.md`, `pyproject.toml`, `ima/__init__.py`, `ima/main.py`, `AGENTS.md`, `PSD.md` banner, and `map/` around IMA's core positioning as a **privacy-first Windows 11 voice computer operator** (autonomous Work Mode + visual Guide Mode), removing stale v1 Colab-first, EE-only, and Antigravity-styling directives.
- **Prompt, Token Cap & Tray Cleanup:** Updated `_SAFETY_CLAUSE` and default system prompts in `ima/memory/context_builder.py` (mode-scoped frozen tool lists, lean Work Mode static prompt, app-neutral grounding); lifted `ContextBuilder`'s default initial prompt budget from `8,000` to `32,000` for cloud backends (keeping `8,000` for Colab); made tray status labels and `"Launch Colab Notebook"` visibility backend-aware; updated `OrbWindow` initial check for configured Gemini keys; removed competitor brand copy from Settings.
- **Phase 0 Cleanup:** Removed broken `opencode_client.py` (385 lines), raised `agent_max_steps` from `15` to `35`, tightened policy defaults, and wired remaining Rust exports.

---

## [3.0.0] - 2026-12-22

Branch: `main` (promoted from `v3`) · Tag: `v3.0.0` · Rust tests: `22 passed` (`ima-core` 12, `ima-win32` 5, `ima-audio` 5) · Python tests: `734 passed, 1 skipped` (`USING_RUST = True`)

### Added
- **Rust Background Engine Workspace (`rust/` → `_ima_rust` via PyO3 + `maturin`):**
  - **Wave 1 (`ima-core`):** `spring_physics.rs`, `privacy_guard.rs` (NFKC + `Cf`/`Cc`/`Cs` strip + full Unicode casefold), `visual_notes.rs`, `policy_core.rs` (`fancy-regex` Tier-3 denylist + de-obfuscation), and `memory_store.rs` (bundled SQLite + WAL + FTS5).
  - **Wave 2 (`ima-win32`):** `acting_lock.rs` (Win32 `LockFileEx`/`UnlockFileEx`), `takeover.rs` (`TakeoverDetector` state machine), `input_win32.rs` (`normalize_virtual_desktop`, `parse_hotkey_spec`, `utf16_key_units`, compile-time 40-byte `INPUT` check), and `change_gate.rs` (grayscale MAD + heartbeat).
  - **Wave 3 (`ima-audio`):** `recorder.rs` (`pcm16_to_wav`, `rms_level`, `rms_dbfs`, `normalize_pcm16`), `stt.rs` (`clean_whisper_text`, `decode_wav_to_float32` mono/stereo/resampling), and `speech_filter.rs` (`filter_for_speech_core` with exact HTML tag allowlist + `is_safe_split_prefix`).
- **Safe Python Bridge & Parity Tests:** Added `ima/rust_bridge.py` (`IMA_DISABLE_RUST=1` kill switch + instant pure-Python fallback) and `tests/unit/test_rust_wave1_parity.py` + `tests/unit/test_rust_wave2_3_parity.py`.

### Changed
- **Live Strangler-Fig Wiring:** Wired `_ima_rust` into `ima/vision/privacy_guard.py`, `ima/ui/spring_physics.py`, `ima/memory/visual_notes.py`, `ima/actions/policy.py`, `ima/actions/acting_lock.py`, `ima/actions/takeover.py`, `ima/actions/input_win32.py`, `ima/audio/recorder.py`, `ima/audio/stt.py`, and `ima/audio/speech_filter.py`.
- **Promoted `v3` to `main`:** Fast-forwarded `main` from historical `v1.1.0` (`706cd17`) to `v3.0.0` (preserving `v1.1.0` via its existing tag). Updated `AGENTS.md` and `map/` to track `main`.

---

## [2.1.1] - 2026-12-22

Branch: `v2.1.1` · Tests: `721 passed, 1 skipped` (723 total; 1 pre-existing Windows timer jitter: `test_controller_offline_control_dispatch_fast_path` `7.78 ms` / `5.30 ms` vs `5.0 ms` budget)

### Added
- **Agent-Friendly ICM System Map & Architecture Guide (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `map/`):** Citation-only system map (`objects/`, `processes/`, `effects/CONTEXT.md`), mandatory `v2.1.1` ground-truth branch check, end-of-task `.md` sync rule, stdlib `_tools/{index.py,links.py}`, and binding [map/architecture.md](map/architecture.md) rules for layering, file-size guardrails, and compatibility shims.
- **Modular `ima/controller/` Package:** Extracted `tools.py`, `prompt_helpers.py`, `backends_mixin.py`, `grounding_mixin.py`, `actions_mixin.py`, `settings_mixin.py`, and `turn_loop_mixin.py` out of `ima/main.py`.
- **Modular `ima/audio/tts_backends/` Package:** Extracted `common.py`, `cloud.py` (`GeminiTTSBackend`, `EdgeNeuralBackend`), `local_light.py` (`KokoroBackend`, `PiperBackend`, `SapiBackend`, `PocketTTSBackend`), and `chatterbox.py` (`ChatterboxBackend`).
- **Modular Settings & Tray UI:** Split `ima/ui/tray_settings.py` into `settings_presets.py`, `settings_dialog.py`, and `tray_controller.py`.
- **Token Efficiency & Usage Telemetry (carried from `229250f`):** Loop image/UI pruning, static/dynamic prefix stability in `ContextBuilder`, unchanged-screen skip in `submit_prompt`, and OpenAI/Gemini token/cache/reasoning accounting in `TurnClock.add_usage`.

### Changed
- **Broke `ima/ui ↔ ima/vision` Cycle:** Moved `guide_grammar.py` from `ima/ui/` to `ima/vision/guide_grammar.py`; updated `ima/actions/policy.py`, `ima/vision/grounding_refine.py`, `ima/ui/guide_overlay.py`, and `ima/main.py`.
- **Backwards-Compatible Facades & Shims:** Slimmed `ima/main.py` (`5,784 → 1,313` lines) and `ima/audio/tts.py` (`2,450 → 893` lines) while preserving all existing imports, monkeypatch hooks (`_main_attr`, `_tts_attr`), and logger names (`ima.main`, `ima.audio.tts`). Kept pure re-export shims at `ima/ui/guide_grammar.py` and `ima/ui/tray_settings.py`.
- **Version & Doc Sync:** Bumped version to `2.1.1` in `pyproject.toml` and `ima/__init__.py`; updated `pyproject.toml` (`readme = "README.md"`, `[voice]` extras matching `sherpa-onnx`, `edge-tts`, `pocket-tts`, `kokoro-onnx`, `piper-tts`, and `openwakeword` fallback); removed completed DeepSeek item from `README.md` Roadmap; added status notice banner to `PSD.md`.

---

## [2.1.0] - 2026-12-20

Branch: `v2.1` · Tests: `669 passed in 68.36s` (670 total; 1 Windows NTFS/timer jitter: `test_controller_offline_control_dispatch_fast_path` `7.40 ms` vs `5.0 ms` under full-suite load, passed in isolation)

### Added
- **Drive + Background UIA Hands (`ima/actions/input_win32.py`, `ima/vision/ui_elements.py`, `ima/actions/executor.py`):**
  - Pure-`ctypes` Win32 `SendInput` driver (`Win32InputDriver`) with 40-byte `_INPUT` structs, `IMA_EVENT_TAG` stamping (`0x494D4131`), negative-origin multi-monitor virtual-desktop normalization, surrogate-pair-safe UTF-16 typing (1 unit per call with abort and focus-drift stops), drag abort rollback + `finally` button release, reverse hotkey release, and `SendInputError(likely_uipi=...)`.
  - Background UIA-first execution for `ui_press`, `ui_set_value`, and `click(prefer_uia=True)`, falling back to `SendInput` only on `unsupported_pattern` (never on `stale` or `blocked_password`).
  - Pre-flight guards blocking elevated/UIPI targets (`blocked_uipi`), IMA's own windows (`blocked_self_hit`), password fields (`blocked_password`), and privacy-blocked windows (`blocked_privacy`), with SQLite `audit_log` CHECK-safe decision recording.
- **Cross-Process `ActingLock` (`ima/actions/acting_lock.py`):** Non-blocking `msvcrt.locking` / `fcntl.flock` exclusive file lock preventing concurrent agent input collisions.
- **Human Takeover Guard & `Esc×2` Kill Switch (`ima/actions/takeover.py`):** `TakeoverDetector` and background `WH_KEYBOARD_LL` / `WH_MOUSE_LL` `TakeoverMonitor` ignoring `IMA_EVENT_TAG` events, detecting double-tap `Esc` within 1 s (auto-repeat safe), debouncing physical mouse motion (3 moves > 3 px in 0.25 s), pausing immediately on physical key/click input, disarming during SafetySheet prompts, releasing stuck inputs, and cancelling continuous live mic.
- **Cloud Cursor (`design/assets/cursor_blob.svg`, `ima/ui/guide_overlay.py`):** Branded `#2563EB` vector cursor asset (`data-hotspot-x="14.48"`, `data-hotspot-y="15.55"`), smooth glide animation, click bounce + expanding ripple, theme-aware action pill (`Dark` / `Light`), physical-to-logical mapping, and idle animation timer shutdown.
- **Buddy vs. Work Modes (`ima/models.py`, `ima/config.py`, `ima/ui/hud_window.py`, `ima/ui/tray_settings.py`, `ima/memory/context_builder.py`, `ima/main.py`):**
  - `AssistantMode.BUDDY` (conversational chat + screen guide) and `AssistantMode.WORK` (silent autonomous `see -> act -> verify` loop suppressing Q&A card and TTS, showing compact top-center status pills, halting after 3 identical no-op actions, and highlighting elevated UIPI targets via `GuideOverlay` instead of retrying).
  - Mode switches via HUD `Buddy`/`Work` pill button, system tray menu, and local voice/text commands (`work_mode`, `buddy_mode`).
- **Continuous Live Mic (`ima/ui/hud_window.py`, `ima/actions/instant.py`, `ima/main.py`):** Glowing cobalt mic button, pill-level `pill_mic_btn` stop control, automatic re-listen looping after TTS/turn completion, and zero-LLM control phrases (`live_mic_on`, `live_mic_off` including `"I'm done"`).
- **v2.1 Test Suite (`tests/unit/test_v2_1_hands_and_modes.py`):** Comprehensive coverage of `input_win32`, `acting_lock`, `takeover`, GUI `policy` tiers, `executor` guards/SQLite CHECK audit rows, negative multi-monitor `guide_grammar` pixel coords, `GuideOverlay` Cloud Cursor, and `ImaController` mode/loop/UIPI/takeover/live-mic flows.

### Changed
- **Tier-1 GUI Auto-Approval Default (`ima/actions/policy.py`, `ima/config.py`):** Low-impact GUI actions (`click`, `double_click`, `right_click`, `move_mouse`, `drag`, `scroll`, `ui_press`, safe navigation hotkeys) auto-approve by default (`agent_tier1_auto = True`, opt-out available). `type_text`, `ui_set_value`, risky button labels (`Send`, `Delete`, `Buy`, `Pay`, etc.), non-navigation hotkeys (`Alt+F4`, `Ctrl+V`, `Enter`), and terminal windows remain Tier-2 behind the Safety Sheet; admin consoles (`taskmgr.exe`, `regedit.exe`), elevated targets, password fields, and terminal Tier-3 strings stay hard-blocked.
- **Multi-Monitor Negative Coordinates (`ima/ui/guide_grammar.py`):** Preserves negative virtual-desktop coordinates in `space="pixels"` parsing (bounded to `±16384`).
- **Local Control Commands (`ima/actions/instant.py`, `tests/unit/test_v2_optimizations.py`):** Expanded zero-LLM local control phrases from 10 to 14 kinds (`work_mode`, `buddy_mode`, `live_mic_on`, `live_mic_off`).
- **Version & Docs:** Bumped version to `2.1.0` in `pyproject.toml` and `ima/__init__.py`; updated `README.md`, `PSD.md`, and `CHANGELOG.md`.

---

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
