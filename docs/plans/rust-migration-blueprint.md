# IMA Rust Migration Blueprint (Windows 11)

**Status:** Architecture & Feasibility Blueprint  
**Target Codebase:** `D:\Project\IMA` (`ima/` desktop client, `colab/` GPU gateway, 333 collected `pytest` tests)  
**Host Toolchain Snapshot (Verified):** Windows 11 (`x86_64`), Node.js `v24.18.0` (`D:\nodejs\node.exe`, `npm 11.16.0`), `uv`, Python 3.11 `.venv`; **`rustc`, `cargo`, `rustup`, and MSVC `cl.exe`/`link.exe` are NOT currently installed**.

---

## 1. Executive Summary

IMA's split architecture (**thin Windows 11 desktop client** in `ima/` + **ephemeral Colab Pro GPU FastAPI server** in `colab/`) makes it an ideal candidate for an incremental, strangler-fig Rust migration on Windows 11—while keeping `colab/gateway_server.py` in Python where CUDA/PyTorch/`faster-whisper`/`vLLM` live.

However, migrating IMA is **not** a uniform one-click conversion:

1. **`rust-anything` is a behavioral parity harness, not an automatic transpiler.** It records ground-truth inputs/outputs from Python (`record --from-tests -- pytest`), scaffolds PyO3 glue (`bridge`), and enforces strict parity (`diff`, `gate`, `obligations`), while the engineer/agent writes `src/port.rs`.
2. **Local `npx` prebuilt binary is currently unavailable on Windows.** Running `npx -y rust-anything --help` and `npx -y rust-anything analyze .` on this host failed with exit code `1` because `rust-anything@5.3.1`'s optional dependency `rust-anything-win32-x64` returned HTTP `404 Not Found` on `registry.npmjs.org`. Using `rust-anything` here requires installing `rustup` + MSVC Build Tools and running `cargo install rust-anything`.
3. **Recommended migration strategy:**
   - **Phase 1 (`ima-core` via PyO3):** Port deterministic pure logic and SQLite+FTS5 first (`ActionPolicy`, `PrivacyGuard`, `filter_for_speech`, `SpringPhysics`, `VisualNoteCompressor`, `MemoryStore`, `ContextBuilder`, SSE/URL helpers), verified 1:1 against IMA's existing **333-test** `pytest` suite using `rust-anything` parity checks.
   - **Phase 2 (`ima-win32` + `ima-audio`):** Replace fragile/contended Windows boundaries (`mss` BitBlt, `taskkill /F /T`, `sounddevice` stream switching, `SAPI.SpVoice` COM, plaintext `gateway_token` in `settings.json`) with native `windows-rs` (`Windows.Graphics.Capture`, Win32 Job Objects, `RegisterHotKey`, DPAPI) and a unified `cpal` + `rubato` + `rodio` + ONNX audio pipeline.
   - **Phase 3 (Desktop UI):** Adopt **Hybrid `ima-py` (PyO3) + PySide6** as the pragmatic v1.x milestone (preserving `WindowDoesNotAcceptFocus`, `WA_ShowWithoutActivating`, `WDA_EXCLUDEFROMCAPTURE`, and rich HTML Markdown rendering), with **Slint** (`winit` + `windows-rs` HWND hooks) as the recommended pure-Rust v2 single-binary target.

---

## 2. Honest Evaluation of `rust-anything` for IMA

### 2.1 Local Host Verification Results (Read-Only Checks)

| Check | Command | Observed Result |
| :--- | :--- | :--- |
| Rust toolchain | `Get-Command rustc, cargo, rustup, cl, link` | All `NOT FOUND` on this Windows 11 host |
| `npx` CLI help | `npx -y rust-anything --help` | **Failed (exit 1):** `rust-anything: the binary package rust-anything-win32-x64 is not installed. It is an optional dependency, so it is skipped by --omit=optional or --no-optional; install rust-anything again without that flag, or run: cargo install rust-anything` |
| `npx` repo analysis | `npx -y rust-anything analyze .` | **Failed (exit 1):** Same missing `rust-anything-win32-x64` binary error |
| npm package metadata | `npm view rust-anything optionalDependencies --json` | Declares `"rust-anything-win32-x64": "5.3.1"` |
| Windows binary pkg | `npx -y rust-anything-win32-x64 --help` | **Failed (exit 1):** `npm error 404 Not Found - GET https://registry.npmjs.org/rust-anything-win32-x64` |
| Existing Python test suite | `.venv\Scripts\pytest.exe --collect-only -q` | **333 tests collected** (307 in `tests/` + 26 in `colab/test_gateway.py`) |

**Takeaway:** `rust-anything` cannot be invoked via `npx` on Windows until `rust-anything-win32-x64` is published to npm. To run `rust-anything analyze`, `bridge`, `record`, `diff`, and `gate` locally on Windows 11, **Phase 0 (`rustup` + MSVC Build Tools + `cargo install rust-anything`) is a hard prerequisite**.

### 2.2 What `rust-anything` Does Well (and Its Hard Limits)

Per `rust-anything`'s specification (`SKILL.md`, `whole-app.md`, `languages/python.md`):

- **Strengths for Python → Rust:**
  - `analyze`: Maps dependency crate fit, flags `keep` units (UI/editor code) and `blocked` units, and orders ports into dependency waves.
  - `bridge --end-state <replace|bindings|scaffold>`: Generates PyO3 wrappers (keeping original caller APIs intact; supports `--allocator rusty_alloc` if avoiding C `mimalloc` builds, though Windows MSVC linker `link.exe` is still required).
  - `record <crate> --from-tests -- pytest` & `explore`: Captures live function calls from `pytest` plus edge-case and regex-trap probes (`Turkish i`, Kelvin sign, joiners, non-ASCII `\w`) and stateful class call sequences (up to 100 states / 10,000 scenarios).
  - `diff` & `gate`: Enforces exact N/N behavioral parity (including exception class matching via `Err("ValueError: ...")`), `rustfmt`, `clippy -D warnings`, `cargo test`, `unsafe` audits, zero `unwrap`/`expect`/`panic!` on error paths, and `<= 3x + 50` line-count discipline.
  - `shadow` / `enable` / `RUST_ANYTHING_UNIT_<NAME>=original`: Safe strangler-fig rollout with instant fallback to Python.
- **Concrete Limits for IMA:**
  - **Does not write Rust for you:** You still author `src/port.rs` and resolve semantic divergences (Python `//` floor division, `%` sign, round-half-to-even, `chars()` indexing, `indexmap` key order, lone UTF-16 surrogates).
  - **Cannot record OS/hardware/async I/O boundaries:** `record` cannot generate `numpy.ndarray` inputs, cannot exercise live Win32 `HWND`s, `mss` pixels, `sounddevice` streams, `RegisterHotKey` message loops, or `PySide6` event loops.
  - **Regex engine mismatch:** `ima/actions/policy.py` (`_deobfuscate` uses lookbehind `(?<=...)` / lookahead `(?=...)`) and `ima/audio/speech_filter.py` (`_BOLD_ITALIC` uses lookbehind `(?<!\w)` / `(?<=\S)` and backreferences `\1`/`\3`) rely on PCRE-style regex features unsupported by Rust's standard `regex` crate—these modules **must** use `fancy-regex` in Rust to pass `rust-anything diff`.

### 2.3 Module-by-Module Suitability Matrix for IMA

| IMA Module | Lines / Tests | `rust-anything` Leverage | Why / Migration Boundary |
| :--- | :--- | :--- | :--- |
| `ima/actions/policy.py` | 436 lines / **130 tests** (`test_policy_denylist.py`) | **Very High** | Pure deterministic 4-tier classifier, de-obfuscator, shell-wrapper unwrapper, path/root normalizer, URL validator. Requires `fancy-regex` and explicit `system_root: Option<&str>` (avoiding hidden `os.environ` reads). |
| `ima/vision/privacy_guard.py` | 75 lines / **30 tests** (`test_privacy_guard.py`) | **Very High** | Pure metadata denylist + NFKC + Unicode `Cf`/`Cc`/`Cs` stripping + casefold. Stateful `manual_shield` fits `explore`. |
| `ima/audio/speech_filter.py` | 128 lines / **24 tests** (`test_speech_filter.py`) | **Very High** | Pure Markdown/SPICE/URL/table stripper. Needs `fancy-regex` for lookbehinds + backreferences. |
| `ima/ui/spring_physics.py` | 176 lines / **9 tests** (`test_spring_physics.py`) | **Very High** | Pure damped harmonic math (`Spring1D`, `Spring2D`, `project_momentum`, `rubberband`, `clamp_to_work_area`, `snap_with_momentum`). Use `--float-tolerance 1e-9` for cross-libm parity. |
| `ima/memory/visual_notes.py` | 86 lines / covered in `test_memory_context.py` | **High** | Pure token estimator, regex component/IC extractor, summary truncator. Inject `created_at`/`note_id` or use `record --pin-clock`. |
| `ima/memory/store.py` & `context_builder.py` | 359 + 203 lines / **14 tests** (`test_memory_context.py`) | **High** | `_FTS_TOKEN` quoting, 3-layer prompt budgeting, SQLite+FTS5 CRUD (`rusqlite` bundled). Use temp DB / injected clock for deterministic `record`. |
| `ima/client/gateway_client.py` (pure parts) | 417 lines / **45 tests** (`test_gateway_client.py`) | **High (split)** | `validate_gateway_url`, `_extract_error_detail`, and SSE chunk/tool-call state machine are ideal for `rust-anything`. Async `httpx` transport moves natively to `reqwest` in Phase 2. |
| `ima/actions/audit.py` & `ima/main.py` helpers | 68 + 1104 lines (`_friendly_app_name`, `_extract_snippet`, `_build_action_proposal`) | **Medium–High** | Pure formatting/parsing helpers port cleanly; `ImaController` orchestration & `qasync` loop wait for Phase 2/3. |
| `ima/vision/capture.py` | 325 lines | **Low (Custom Harness)** | Win32 `GetForegroundWindow`, `DwmGetWindowAttribute`, `SetWindowDisplayAffinity`, UWP `ApplicationFrameHost.exe` child enumeration, `mss` pixel grab + Pillow WebP. |
| `ima/actions/executor.py` | 555 lines | **Low (Custom Harness)** | TOCTOU `SetForegroundWindow`, Win32 `OpenClipboard`/`SetClipboardData`, `SendInput` `Ctrl+V`, `subprocess.Popen` + `taskkill /F /T`, `IsUserAnAdmin`. |
| `ima/actions/kill_switch.py` & `ima/audio/wake_word.py` (`Win32HotkeyBackend`) | 180 + 311 lines | **Low (Custom Harness)** | Win32 `PeekMessageW`/`RegisterHotKey`/`GetMessageW`/`PostThreadMessageW` thread loops; `openWakeWord` ONNX + `sounddevice` (`ndarray`). |
| `ima/audio/recorder.py` & `ima/audio/tts.py` | 158 + 287 lines | **Low (Custom Harness)** | `sounddevice` audio streams, `numpy` PCM frames, `kokoro-onnx`/`piper-tts`/COM `SAPI.SpVoice` (`CoInitialize` STA thread). |
| `ima/ui/*` (`orb_window.py`, `hud_window.py`, `safety_sheet.py`, `history_drawer.py`, `tray_settings.py`, `mascot_assets.py`) | ~1,900 lines / **17 UI tests** | **None (`keep`)** | GUI layer—`rust-anything` explicitly marks UI frameworks as `keep`; migration is a framework choice (Phase 3), not a unit port. |
| `colab/gateway_server.py` | 366 lines / **26 tests** | **Keep in Python** | Runs on Google Colab Pro Linux GPU (`FastAPI` + `faster-whisper` + `vLLM`/`Ollama`). Zero gain from Rust. |

---

## 3. Phased Rust Migration Architecture (Windows 11)

### Phase 0: Toolchain Setup & Cargo Workspace Layout

#### 0.1 Prerequisites on Windows 11
Because `rustc`, `cargo`, `rustup`, and MSVC Build Tools are not yet installed on this machine (and `rust-anything` has no working `npx` Windows binary):

1. **Install MSVC Build Tools & Windows 11 SDK** (provides `cl.exe`, `link.exe`, `kernel32`/`user32`/`dwmapi` import libs needed by `x86_64-pc-windows-msvc`, `windows-rs`, and PyO3):
   ```powershell
   winget install Microsoft.VisualStudio.2022.BuildTools --override "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
   ```
2. **Install `rustup` & stable MSVC toolchain**:
   ```powershell
   winget install Rustlang.Rustup
   rustup default stable-x86_64-pc-windows-msvc
   rustup component add clippy rustfmt
   ```
3. **Install `rust-anything` & Python-Rust bridge tools** (in a fresh shell after PATH updates):
   ```powershell
   cargo install rust-anything
   rust-anything doctor
   .venv\Scripts\pip.exe install maturin
   ```

#### 0.2 Target Cargo Workspace Layout

```text
D:\Project\IMA\
├── colab/                         # STAYS PYTHON (Colab Pro GPU FastAPI + faster-whisper + vLLM)
├── design/                        # Shared SVG & brand tokens (embedded via include_bytes! in Rust)
├── ima/                           # Existing Python client (strangler-fig host during Phases 1–2)
└── rust/
    ├── Cargo.toml                 # Workspace root (resolver = "2")
    ├── MAP.md / DECISIONS.md      # rust-anything whole-app tracking (if using whole-app flow)
    └── crates/
        ├── ima-core/              # Pure cross-platform logic, SQLite+FTS5, policy, privacy, SSE parser
        ├── ima-win32/             # windows-rs: WGC capture, Job Objects, RegisterHotKey, SendInput, DPAPI
        ├── ima-audio/             # cpal + rubato + rodio + ort (openWakeWord) + sherpa-onnx / WinRT TTS
        ├── ima-py/                # Optional transitional PyO3 + maturin bridge for PySide6 & pytest
        └── ima-ui/                # Phase 3 native UI (Slint binary or Tauri v2 host)
```

---

### Phase 1: Pure Logic & SQLite Parity (`ima-core` + `ima-py`)

**Goal:** Move 100% of security-critical policy, privacy, memory, speech-filtering, and math logic into `ima-core` without breaking any of the **333 Python `pytest` tests** or `data/ima.db` compatibility.

#### 1.1 Crate Architecture (`crates/ima-core`)
- **Models & Config (`models.rs`, `config.rs`):** Mirror `ima/models.py` (`ImaState`, `MascotExpression`, `GlassTheme`, `PermissionTier`, `ActionType`, `ActionProposal`, `PolicyDecision`, `ActionResult`, `VisualNote`, `PinRecord`, `AuditRecord`, `GatewayHealth`, `AssistantReply`, `WindowInfo`) and `ImaSettings` (`serde` + `IMA_*` env overlay + atomic temp-file rename persistence).
- **Deterministic Guardrails (`policy.rs`, `privacy_guard.rs`):**
  - Port `ActionPolicy` (`_deobfuscate`, 4-level `_SHELL_WRAPPER` unwrapping, 9 `_TIER3_PATTERNS`, `_check_recursive_delete`, `_normalize_win_path` UNC/wildcard/env rejection, `_is_within_allowed_roots`, `_is_terminal_window`, `MAX_PAYLOAD_CHARS = 65_536`).
  - Use **`fancy-regex`** for `_deobfuscate` (`(?<=[A-Za-z0-9_-])["\'](?=[A-Za-z0-9_-])`, `[`^](?=[A-Za-z0-9_.-])`) and **`unicode-normalization`** (`nfkc()`) + category filtering (`Cf`, `Cc`, `Cs`) + casefolding for `PrivacyGuard`.
- **Dual-Channel Speech & Visual Notes (`speech_filter.py`, `visual_notes.py`):**
  - Port `filter_for_speech` using `fancy-regex` for `_BOLD_ITALIC` (`(?<!\w)` / `\1` / `\3`) and `_SPICE_DIRECTIVE` / `_FENCE_OPEN`.
  - Port `VisualNoteCompressor` (`SUMMARY_TOKEN_BUDGET = 60`, `MAX_ENTITIES = 12`, `_REFDES`, `_IC` regexes).
- **Spring Physics (`spring.rs`):**
  - Port `Spring1D`, `Spring2D`, `project_momentum`, `rubberband`, `clamp_to_work_area`, `snap_with_momentum` with identical sub-stepping (`max_sub_step = 0.004`, `dt <= 0.032`).
- **SQLite + FTS5 + 3-Layer Context (`store.rs`, `context_builder.rs`, `audit.rs`):**
  - Use **`rusqlite`** (`features = ["bundled"]`—compiles SQLite 3 with **FTS5 + `unicode61`** statically, eliminating system DLL drift).
  - Execute exact DDL from `ima/memory/store.py` (`sessions`, `messages`, `visual_notes`, `pins`, `audit_log`, `messages_fts`, `PRAGMA journal_mode = WAL`, `synchronous = NORMAL`, `busy_timeout = 5000`, `foreign_keys = ON`) so existing `D:\Project\IMA\data\ima.db` files migrate with **zero schema changes**.
  - Port `_FTS_TOKEN` quoting and `bm25(messages_fts)` ranking verbatim, plus `ContextBuilder` (`hot_image_limit`, `hot_text_turns`, `max_prompt_tokens`, `max_pins`, `image_token_cost`).
- **Gateway Contract & SSE Parser (`gateway.rs`):**
  - Port `validate_gateway_url` (HTTPS enforcement + loopback-only `http://`), `_extract_error_detail` (with `[REDACTED]` bearer token scrubbing), and the streaming SSE `data:` / `[DONE]` / `tool_call` index accumulator.

#### 1.2 Verification via `rust-anything` + `pytest`
1. Bridge each pure module incrementally via `rust-anything bridge D:\Project\IMA <unit> --end-state scaffold` (or unified `ima-py` PyO3 crate via `maturin develop`).
2. Record real behavior from the existing suite:
   ```powershell
   rust-anything record rust/<unit>-rs --from-tests -- .venv\Scripts\pytest.exe tests/unit/test_policy_denylist.py
   ```
3. Run `rust-anything diff` (must reach **N/N** parity across all 130 policy tests, 30 privacy tests, 24 speech-filter tests, 14 memory/context tests, 9 spring tests, and SSE/URL tests), `rust-anything bench`, and `rust-anything gate`.
4. Validate end-to-end with `rust-anything enable` / `RUST_ANYTHING_UNIT_<NAME>` shadow switches before cutting over.

---

### Phase 2: Native Windows Engine (`ima-win32` + `ima-audio`)

**Goal:** Eliminate Python `ctypes`/`pywin32`/`mss`/`sounddevice`/`comtypes` fragility and latency overhead using native Windows 11 APIs and lock-free audio pipelines.

#### 2.1 `ima-win32` (`windows` crate / `windows-rs`)
- **Per-HWND Screen Capture (`Windows.Graphics.Capture` + DWM fallback):**
  - Replace `mss` desktop-rectangle `BitBlt` (which captures overlapping popups and fails on some GPU-composited surfaces) with **`Windows.Graphics.Capture` (`IGraphicsCaptureItemInterop::CreateForWindow`)** backed by a shared Direct3D11 device (`windows::Graphics::Capture` + `Direct3D11CaptureFramePool`).
  - Keep `PrivacyGuard::check_window` strictly *before* creating a capture item, plus post-capture `GetForegroundWindow()` TOCTOU check.
  - Retain `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` + `EnumChildWindows` UWP `ApplicationFrameHost.exe` PID resolution + `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` for IMA's own windows.
  - Resize (`Lanczos3`, max edge `1440 px`) and encode WebP/PNG in Rust (`image` + `webp` crates) in `< 35 ms` target (well under the `80 ms` PSD budget).
- **Process Containment via Win32 Job Objects:**
  - Replace `subprocess.Popen` + `taskkill /F /T /PID` in `ima/actions/executor.py` with **`CreateJobObjectW` + `SetInformationJobObject(JobObjectExtendedLimitInformation)` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) + `AssignProcessToJobObject`**.
  - `F12` Kill Switch calls `TerminateJobObject(job_handle, 1)` atomically—eliminating PID-reuse races and guaranteeing every grandchild spawned by `powershell.exe -NoProfile -NonInteractive` terminates within `< 5 ms`.
  - Keep `OpenProcessToken` / `GetTokenInformation(TokenElevation)` check refusing shell execution when running elevated.
- **TOCTOU Paste & Global Hotkeys:**
  - Port `_Win32Clipboard` (`OpenClipboard` retry + `CF_UNICODETEXT` snapshot/restore), `_Win32Keyboard` (`SendInput` `KEYEVENTF_KEYUP` Ctrl+V), and `RegisterHotKey` (`F12` + `Alt+Space`) on dedicated lightweight Win32 `GetMessageW` threads communicating over lock-free `crossbeam-channel` / `tokio::sync::watch` signals.
- **Secrets at Rest (Windows DPAPI):**
  - Today `ima/config.py` stores `gateway_token` and `fallback_gateway_token` in plaintext inside `data/settings.json`.
  - In `ima-win32`, encrypt bearer tokens using **`CryptProtectData` (`CRYPTPROTECT_UI_FORBIDDEN`, CurrentUser scope)** stored as DPAPI-sealed blobs (or Windows Credential Manager `CredWriteW`/`CredReadW`), keeping `IMA_GATEWAY_TOKEN` env var override for headless/CI testing.

#### 2.2 `ima-audio` (Unified Audio & Local Speech)
- **Eliminate Mic Stream Contention:**
  - Currently `WakeWordListener` (`ima/audio/wake_word.py`) and `AudioRecorder` (`ima/audio/recorder.py`) compete for the microphone (`pause()`/`unpause()` closes and reopens `sounddevice.InputStream`, risking dropped syllables right after `"Hey IMA"`).
  - Replace with a **single always-open `cpal` input stream** writing to a lock-free SPSC ring buffer (`ringbuf`), resampled via **`rubato`** from native device rate (e.g., 48 kHz) to 16 kHz mono:
    - Idle mode feeds 80 ms (`1280`-sample) frames to **`ort` (ONNX Runtime)** running `hey_ima.onnx`.
    - Triggered mode reads from the *same* ring buffer (retaining `150 ms` pre-roll with zero hardware reopen latency!), runs adaptive RMS/energy VAD (`800 ms` trailing silence, `6 s` no-speech timeout, `12 s` max), and encodes canonical 16-bit PCM WAV via `hound`.
- **Local TTS & `< 50 ms` Barge-In:**
  - Play synthesized audio via **`rodio`** (`Sink`) backed by `cpal` output, gated by an `Arc<AtomicBool>` stop flag checked every audio buffer callback (`< 10 ms` barge-in, zero COM thread affinity issues).
  - Backend chain: **`sherpa-onnx` / `ort`** (Kokoro / Piper ONNX models in `data/models/`) → **WinRT `Windows::Media::SpeechSynthesis::SpeechSynthesizer`** (async stream into `rodio`, replacing legacy COM `SAPI.SpVoice`) → silent no-op in headless CI.

#### 2.3 Async Transport (`ima-core` + `tokio` + `reqwest`)
- Replace `httpx.AsyncClient` + `qasync` with **`tokio`** + **`reqwest`** (`rustls-tls`, `multipart`, `stream`) + **`SessionMonitor`** (`tokio::time::interval(30s)`). Cancellation via `tokio_util::sync::CancellationToken` integrates directly with the `F12` Kill Switch.

---

### Phase 3: Desktop UI Comparison & Recommendation

`ima/ui/` consists of 5 coordinated translucent windows/surfaces (`OrbWindow` 136×136 always-on-top `WindowDoesNotAcceptFocus` with 12 SVG expressions + spring physics; `HudWindow` streaming Markdown Q&A + listening capsule + copy/CTA bar; `SafetySheet` modal Ask-Every-Time card with `PlainText` injection-safe labels; `HistoryDrawer` FTS5 search + pin list; `TrayController` + `SettingsDialog`), all excluded from capture via `WDA_EXCLUDEFROMCAPTURE`.

#### 3.1 Option Comparison Matrix

| Criterion | **Option A: Hybrid `ima-py` (PyO3) + PySide6** | **Option B: Slint (`slint` + `winit` + `windows-rs`)** | **Option C: Tauri v2 (Rust + WebView2)** |
| :--- | :--- | :--- | :--- |
| **Runtime Footprint (RAM / Disk)** | ~140–200 MB RAM; requires Python `.venv` + PySide6 (~180 MB) | **~20–35 MB RAM; single ~15–25 MB `.exe`** | ~130–250 MB RAM across WebView2 multi-window; ~12 MB `.exe` (uses OS WebView2) |
| **Windows 11 Glass & Per-Pixel Alpha** | Already working (`WA_TranslucentBackground`, custom `QPainter` glass + specular rim) | Native layered transparent `winit` windows + Skia/FemtoVG renderer; requires `windows-rs` HWND hooks | CSS `backdrop-filter` / Windows DWM Acrylic, but multi-window transparent popup shadow/click-through has WebView2 quirks |
| **Non-Stealing Focus (`WS_EX_NOACTIVATE`)** | Built-in (`WindowDoesNotAcceptFocus` + `WA_ShowWithoutActivating`) | Supported via `winit` Windows attributes + `SetWindowLongPtrW(GWL_EXSTYLE)` | Hard with WebView2 child HWNDs (focus stealing on click/show is a common EdgeWebView2 issue) |
| **`WDA_EXCLUDEFROMCAPTURE`** | Already enforced on all 4 floating surfaces | Trivial via `raw-window-handle` → `SetWindowDisplayAffinity` | Possible on top-level `WebviewWindow` HWND, must verify child WebView2 surfaces |
| **Rich Markdown & Code Rendering** | Mature (`QLabel` RichText + HTML code blocks + `PlainText` safety isolation) | **Weakness:** `.slint` has no native HTML/Markdown rich-text engine; requires custom paragraph/code-block layout | **Strength:** Full HTML/CSS/DOM rendering (`design/ima-desktop-prototype.html` maps directly) |
| **Mascot SVG + 60fps Spring Physics** | `QSvgRenderer` + `QTimer(16ms)` works, slight Python/Qt bridge overhead | **Strength:** 60/120fps native Rust spring loop + compiled vector paths (`resvg`/Slint `Path`) | CSS/RAF animations; IPC bridge overhead for high-frequency orb drag/snap |
| **Migration Effort & Risk** | **Lowest** — ships Phases 1–2 with zero UI rewrite | **Medium–High** — must build Markdown/scroll/tray/popup surfaces in `.slint` | **Medium** — reintroduces a JS/TS frontend build alongside Rust |

#### 3.2 Concrete Recommendation

1. **Near-Term Production Milestone (Recommended for Phases 1–2): Option A — Hybrid `ima-py` (PyO3) + Redesigned `PySide6`**
   - Keep `ima/ui/*` in Python/`PySide6` while `ima-core`, `ima-win32`, and `ima-audio` run in compiled Rust behind `ima-py`.
   - Preserves every hard-won Windows 11 safety/focus invariant (`WindowDoesNotAcceptFocus`, `SafetySheet` `PlainText` anti-HTML-injection, `WDA_EXCLUDEFROMCAPTURE`, `QSystemTrayIcon`, `pytest-qt` suite) and delivers immediate speed, safety, DPAPI secrets, Job Object termination, WGC capture, and unified `cpal` audio without blocking on a full GUI rewrite.
2. **Pure-Rust Single-Binary End-State (v2 Goal): Option B — Slint**
   - Once Phase 1–2 Rust crates are battle-tested, replace `PySide6` with **Slint** (`i-slint-backend-winit` + `windows-rs` HWND extension trait for `WS_EX_NOACTIVATE`, `WDA_EXCLUDEFROMCAPTURE`, and `tray-icon`), using `pulldown-cmark` to render structured Q&A spans into Slint `ListView`/text blocks.
   - Avoid **Tauri v2** for an always-resident floating companion orb/HUD unless rich interactive web canvases become a v2 requirement, because running 4+ transparent WebView2 instances carries unnecessary RAM and focus-management friction.
3. **Permanent Python Boundary: `colab/gateway_server.py`**
   - **Do NOT migrate `colab/gateway_server.py` to Rust.** It is a 366-line FastAPI shim co-located with PyTorch/CUDA, `faster-whisper large-v3-turbo`, and `vLLM`/`Ollama` inside Google Colab Pro. The OpenAI-compatible HTTP/SSE + Bearer auth boundary already decouples client and server cleanly.

---

## 4. Verification & Cutover Checklist

- **Phase 0 Exit Gate:** `rustc --version`, `cargo --version`, `cl.exe` available; `rust-anything doctor` green.
- **Phase 1 Exit Gate:** `rust-anything gate` passes on every `ima-core` unit (`ActionPolicy`, `PrivacyGuard`, `speech_filter`, `SpringPhysics`, `VisualNoteCompressor`, `MemoryStore`, `ContextBuilder`, SSE parser); all **333 existing `pytest` tests** pass with Rust backends active.
- **Phase 2 Exit Gate:** Custom Windows integration harness verifies: (a) `PrivacyGuard` aborts *before* `WGC` session creation, (b) `WDA_EXCLUDEFROMCAPTURE` hides IMA windows from captures, (c) `F12` Kill Switch terminates a multi-process PowerShell Job Object + active `rodio` audio + `reqwest` SSE stream in `< 50 ms`, (d) `cpal` ring buffer transitions wake-word → utterance capture with zero lost pre-roll audio, and (e) `gateway_token` is DPAPI-encrypted on disk.
- **Phase 3 Exit Gate:** Side-by-side parity check of `OrbWindow`, `HudWindow`, `SafetySheet` (`PlainText` payload safety, `Enter`/`Esc`), `HistoryDrawer` (FTS5 search + pins), and `SettingsDialog` before retiring `ima/` Python runtime.
