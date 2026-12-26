# IMA — Privacy-First Voice Computer Operator for Windows 11

**IMA** is a fast, privacy-first **Windows 11 voice computer operator** built to give you hands-free desktop control on Windows without giving up local privacy or control. Summon IMA with `"Hey IMA"` or `Alt+Space` and tell it what you need: let **Work Mode** handle multi-step tasks across your open apps, use **Guide Mode** to point right at buttons or visual elements on screen without touching your mouse, or chat naturally in **Buddy Mode** with a floating glass pill and orb.

```text
Windows 11 Desktop (PySide6 Orb/Pill/HUD · Guide Overlay · Rust Core · Privacy Shield · 3-Layer Memory)
   ├──▶ Voice In:  Sherpa-ONNX ("Hey IMA" + Whisper INT8) · RoomEar Smart Pause · Instant Local Router
   ├──▶ Brain:     Gemini Cloud  |  OpenAI-Compatible (DeepSeek / OpenAI / Groq / OpenRouter / Ollama)  |  Colab GPU (Optional)
   ├──▶ Hands:     Rust UIA/Z-Order Perception · Win32 Input · Window Switch · File/Clipboard/PowerShell Tools
   └──▶ Voice Out: Chatterbox (Default) · Pocket TTS · Kokoro-82M · Edge TTS · Gemini TTS · SAPI
```

---

## Core Capabilities

- **Work Mode (Autonomous Windows Operator):** Tell IMA what to get done and it runs a quiet, multi-step `see → act → verify` loop (up to 35 steps) using a floating status pill, screen-edge aura, and branded Cloud Cursor (`#2563EB`).
  - **Map-First Native Rust Perception:** Reads Windows UI Automation (UIA) trees and window Z-order natively in Rust (`ima-win32`), nudges Chromium/Electron apps to expose controls, sends compact UIA diffs between steps, and skips redundant screenshots when controls are already grounded.
  - **Full Desktop & Fast-Path Tools:** Switches windows (`list_windows`, `focus_window`), reads/copies/pastes clipboard, clicks/types/scrolls via background UIA or Win32 `SendInput`, verifies click echoes, and has built-in shortcuts under the hood for files (`read_file`, `patch_file`, `grep_files`, `write_file`) and a stateful persistent PowerShell session (`run_shell_command`).
  - **Smart Context & Self-Rescue:** Tracks rolling `[TASK STATE]`, detects repeated no-op loops, escalates reasoning effort when stuck, compacts long loops cleanly, and uses a 32k-token initial prompt budget on cloud models (8k on small Colab models).
- **Guide Mode (Non-Destructive Visual Teaching):** Ask *"Where is the export button?"* or *"Point out R1"* and IMA draws live glowing arrows and callouts right on your screen without taking over your mouse — using pixel-exact Windows UIA `#id` grounding plus 2× zoomed crop refinement for dense canvases, diagrams, or schematics (such as LTspice, KiCad, browsers, or spreadsheets).
- **Buddy Mode & Natural Live Voice:** Conversational 1–3 sentence voice replies paired with a clean Q&A card for details, live partial speech transcript pill, **RoomEar** dynamic ambient-noise VAD with incomplete-sentence pause extension, continuous hands-free mic (`"stay listening"`), and instant `<20 ms` barge-in.
- **3-Tier Safety & Privacy (`Strict` / `Balanced` / `Turbo`):**
  - **Strict:** Asks for approval before every non-read action.
  - **Balanced (Default):** Auto-approves low-risk reading, navigation clicks, copying, and allowlisted benign apps; pauses with an inline Safety Sheet before typing, pressing `Enter`, opening URLs, writing files, or running shell commands.
  - **Turbo:** Smooth hands-free operator mode — auto-runs everyday clicks, typing, app/window switching, URLs, and workspace file/shell steps while keeping hard blocks on password fields, admin/elevated windows, privacy-shielded apps, and destructive Tier-3 commands.
  - **Privacy Shield, UIPI Fallback & Instant Takeover:** Hides IMA from screenshots, skips password managers/incognito windows/`.env` titles, redacts secrets, falls back to amber Guide highlights on elevated admin windows, aborts instantly on `F12` or `Esc×2`, and pauses the moment you physically move the mouse or type.
- **Fast Native Rust Engine (`rust/` → `_ima_rust`):** Powers UIA/Z-order perception, Win32 input/takeover/acting-lock, privacy shield, policy checks, change gating, and audio/STT/speech-filter hot paths — with an automatic pure-Python fallback (`IMA_DISABLE_RUST=1`).
- **Offline Voice Stack & Zero-LLM Instant Commands:** Offline `"Hey IMA"` wake word + Whisper INT8 STT (`sherpa-onnx`, ~158–511 ms on CPU), live-switchable TTS engines (`Chatterbox`, `Pocket TTS`, `Kokoro-82M`, `Edge TTS`, `Gemini TTS`, `SAPI`), and instant local routing for everyday commands (`stop`, `mute`, `work mode`, `buddy mode`, `open <app>`, `switch to <window>`, `copy ...`, `read`, `find`, etc.) with zero cloud wait.
- **Flexible AI Backends & 3-Layer Local Memory:** Connect directly with a Gemini API key or any OpenAI-compatible provider (DeepSeek, OpenAI, Groq, OpenRouter, local Ollama / `llama.cpp`) — or optionally self-host on a Google Colab GPU. Local `SQLite` + `FTS5` memory keeps recent turns, compressed visual notes, and cross-app pinned screens.

---

## Versions

| Version | Branch / Tag | Summary |
| :--- | :--- | :--- |
| **`v3.1.1`** | `v3.1.1` | Skydive-class operator upgrades (Phases 0–3): dropped broken OpenCode backend, compact 27-tool schemas, KV-cache guards, UIA diffs, adaptive reasoning, Rust UIA/Z-order perception + Chromium/Electron nudge, `list_windows` / `focus_window` / `read_clipboard` / `wait` / `patch_file` / `grep_files`, persistent PowerShell session, click echo verification, and refocused positioning. |
| **`v3.1.0`** | `main` (`fdbda54`) | Redesigned floating glass pill/HUD, 2-pane Settings with Geist fonts, screen-edge focus aura, RoomEar dynamic VAD + smart pause detection, live partial voice transcript, `Strict` / `Balanced` / `Turbo` security tiers, rolling `[TASK STATE]` ledger, and cross-window Work history isolation. |
| **`v3.0.0`** | `v3.0.0` | Native Rust background engine (`ima-core`, `ima-win32`, `ima-audio`, `ima-py` → `_ima_rust`) with pure-Python fallbacks; promoted `v3` to `main`. |
| **`v2.1.1`** | [`v2.1.1`](https://github.com/stockfishZ/IMA/tree/v2.1.1) | Modularized `ima/controller/`, `ima/audio/tts_backends/`, and settings/tray UI; added token-efficiency loop pruning and `map/` architecture guide. |
| **`v2.1.0`** | [`v2.1`](https://github.com/stockfishZ/IMA/tree/v2.1) | Win32 + Background UIA hands, Cloud Cursor (`#2563EB`), Buddy/Work modes, UIPI Guide fallback, `Esc×2` + human takeover guard, `ActingLock`, and continuous live mic. |
| **`v2.0.0`** | [`v2.0.0`](https://github.com/stockfishZ/IMA/releases/tag/v2.0.0) | Offline `sherpa-onnx` Whisper INT8 STT, hotkey collision fallbacks, instant local commands, parallel grounding refinement, and real TTS telemetry. |
| **`v1.1.0`** | [`v1.1.0`](https://github.com/stockfishZ/IMA/releases/tag/v1.1.0) | Chatterbox TTS worker, grounding refinement, and reworked settings dialog. |
| **`v1.0.0`** | [`v1.0.0`](https://github.com/stockfishZ/IMA/releases/tag/v1.0.0) | Initial Windows 11 companion baseline (Guide Mode grounding, voice/cloud stack, Colab gateway). |

See [`CHANGELOG.md`](CHANGELOG.md) for full release notes.

---

## Verified Local Pipeline Benchmarks

Measured on Windows (12 logical CPUs, `sherpa-onnx 2.0.4` INT8, 4 threads; baseline from `v1.x` telemetry):

| Metric | Baseline (v1.x) | Local Pipeline (v2+) | Improvement |
| :--- | :--- | :--- | :--- |
| **STT (`3 s` / `5 s` / `6.6 s`)** | `9,078 ms` p50 | `base.en` INT8: **`260` / `473` / `511 ms`**<br/>`tiny.en` INT8: **`158` / `262` / `328 ms`** | **94.4–98.3% faster** |
| **Screen capture** (reused `mss`, concurrent with STT) | `287.7 ms` | **`63.3 ms`** | **78.0% faster** |
| **Instant local voice command** (`stop`, `mute`, `open`, `focus`, etc.) | `30,109 ms` observed p50 | **`158–260 ms`** | **99.1–99.5% faster** |
| **`ChangeGate` dedup** (10 unchanged frames) | `90%` re-uploads | **`0%`** (`1.3 ms` check) | **91.4% faster** |
| **Parallel `grounding_refine`** (3 items × 250 ms mock VLM) | `905.1 ms` | **`308.6 ms`** | **65.9% faster** (`2.93×`) |
| **Wake chime** | `130 ms` | **`75 ms`** | **42.3% faster** |

---

## Quickstart (Windows 11)

### 1. Install & Launch

```powershell
git clone https://github.com/stockfishZ/IMA.git
cd IMA
uv venv .venv --python 3.11
uv pip install -e ".[dev]"
uv pip install torch --index-url https://download.pytorch.org/whl/cpu
uv pip install pocket-tts "tokenizers<1.0"
.\.venv\Scripts\ima.exe
```

Run the test suites anytime:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests colab/test_gateway.py
cd rust; cargo test -p ima-core -p ima-win32 -p ima-audio
```

### 2. Optional: Offline Whisper INT8 STT (`sherpa-onnx`)

`data/models/stt/` is gitignored so large model binaries stay out of the repo. To enable local offline speech recognition (`stt_provider = "auto"`, search order `base.en` → `tiny.en`), download and extract either archive from [`k2-fsa/sherpa-onnx` releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) into `data/models/stt/`:

- **`base.en` (recommended):** `sherpa-onnx-whisper-base.en.tar.bz2`
- **`tiny.en` (lowest latency):** `sherpa-onnx-whisper-tiny.en.tar.bz2`

When no local model is present, IMA falls back to pooled cloud STT automatically.

### 3. Configure Backend, Safety Tier & Voice

Right-click the **IMA** icon in the Windows system tray and open **Settings…**:

- **AI Backend:** Choose **Gemini Cloud**, **OpenAI-Compatible** (DeepSeek, OpenAI, Groq, OpenRouter, local Ollama), **Auto**, or **Colab GPU Tunnel (Advanced)**.
- **Safety Tier:** Switch between **Strict**, **Balanced**, and **Turbo** from Settings or directly from the tray menu.
- **Voice Engine:** `chatterbox` is the default `tts_provider`. Switch live between **Chatterbox**, **Pocket TTS (CPU)**, **Kokoro (CPU)**, **Edge TTS (Free Cloud)**, **Gemini TTS**, or **SAPI**, and click **Preview** to audition voices.

### 4. Optional: Self-Hosted Colab GPU Gateway

If you prefer self-hosting a Vision-Language Model + `faster-whisper` on Google Colab instead of using a direct cloud API key, open [`colab/ima_colab_gateway.ipynb`](colab/ima_colab_gateway.ipynb) on an **L4** or **A100** runtime, select **Colab GPU Tunnel (Advanced)** in Settings, and paste the Tunnel URL + Bearer token (or enable Google Drive auto-sync).

---

## Controls & Shortcuts

| Action / Shortcut | What it does |
| :--- | :--- |
| `"Hey IMA"` or `Alt+Space` *(fallbacks: `Ctrl+Shift+Space`, `Ctrl+Alt+Space`)* | Summon IMA, inspect the active desktop context (after Privacy Shield), and listen |
| Click orb (idle / speaking) | Summon IMA, or immediately interrupt speech (`<20 ms` barge-in) |
| `Enter` / `Esc` | Approve or cancel the active Safety Sheet prompt |
| `F12` *(fallbacks: `Ctrl+Shift+F12`, `Ctrl+Alt+Pause`)* or `Esc×2` | Global Kill Switch — immediately aborts speech, generation, pending actions, and active GUI input |
| HUD `Buddy`/`Work` pill / Tray menu | Switch between Buddy Mode (chat & guide) and Work Mode (autonomous desktop operator) |
| Tray → **Security Tier** | Live-switch between **Strict**, **Balanced**, and **Turbo** |
| HUD mic button / pill mic button | Start or stop continuous hands-free voice mode |
| Pin icon (HUD) | Pin the current screen note across app switches |

#### Local Voice Control Commands (Zero LLM Calls)

| Group | Example phrases |
| :--- | :--- |
| `stop` | `"stop"`, `"shut up"`, `"quiet"`, `"be quiet"`, `"hush"`, `"enough"`, `"stop talking"`, `"stop listening"` |
| `cancel` | `"cancel"`, `"nevermind"`, `"hide"`, `"close"`, `"dismiss"`, `"go away"`, `"close chat"`, `"hide chat"` |
| `clear_screen` | `"clear screen"`, `"clear annotations"`, `"clear overlay"`, `"erase screen"` |
| `mute` / `unmute` | `"mute"`, `"mute voice"` / `"unmute"`, `"voice on"` |
| `new_chat` | `"new chat"`, `"clear chat"`, `"reset chat"`, `"start over"`, `"fresh chat"` |
| `show_history` / `open_settings` | `"show history"`, `"open settings"`, `"settings"` |
| `privacy_on` | `"privacy on"`, `"privacy shield on"`, `"shield on"` *(disabling stays UI-only)* |
| `repeat_answer` | `"say that again"`, `"repeat that answer"`, `"read that again"` |
| `work_mode` / `buddy_mode` | `"work mode"`, `"agent mode"`, `"do mode"` / `"buddy mode"`, `"chat mode"`, `"guide mode"` |
| `live_mic_on` / `live_mic_off` | `"stay listening"`, `"live voice"`, `"hands free"` / `"i'm done"`, `"done listening"`, `"goodbye ima"` |

*(Also routed locally without an LLM call: `copy <text>`, `open <app/url>`, `switch to <window>` / `focus <window>`, `wait`, `list`, `read`, `find`, `grep`, and `again` — all enforced through `ActionPolicy`.)*

---

## Roadmap

- **Streaming & Head-Start Latency:** Pre-scan UIA trees while speaking and overlap multi-step execution so first-action latency approaches real-time voice speed.
- **Deeper Browser & App Channels:** Cleaner multi-tab browser interaction and smooth continuous scrolling.
- **Optional Local GPU Presets:** One-click Ollama / `llama-server` presets (`Qwen3-VL` / `Qwen2.5-VL`) for fully offline operation on 6 GB+ laptop GPUs.

---

## Acknowledgments & Open-Source Inspiration

IMA builds upon and draws inspiration from great open-source projects:

- **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** *(MIT License)* — Inspired IMA's Guide Mode annotation overlay & grammar, instant local command fast-path, VAD noise escape, secret redaction & fail-closed egress policy, single-instance lock, telemetry clock, and visual change gating.
- **[kyutai-labs/pocket-tts](https://github.com/kyutai-labs/pocket-tts)** — Real-time CPU generative streaming TTS option.
- **[hexgrad/kokoro](https://github.com/hexgrad/kokoro)** & **[thewh1teagle/kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx)** *(Apache 2.0 / MIT)* — Lightweight 82M local neural voice model.
- **[rany2/edge-tts](https://github.com/rany2/edge-tts)** — Zero-CPU free cloud neural voice option.
- **[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)** — Local offline `"Hey IMA"` keyword spotting and Whisper INT8 speech-to-text.
- **[SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper)** & **[vllm-project/vllm](https://github.com/vllm-project/vllm)** — Optional self-hosted Colab GPU gateway stack.

---

## Project Layout

```text
ima/        Windows 11 desktop operator (ui, controller, audio, vision, memory, actions, security, telemetry, client)
rust/       Native Rust background engine (ima-core, ima-win32, ima-audio, ima-py -> _ima_rust)
colab/      Optional self-hosted FastAPI GPU gateway (gateway_server.py, ima_colab_gateway.ipynb, tests)
tests/      Unit and PySide6 UI test suites
map/        Citation-only system map & architecture guide (start at AGENTS.md)
design/     App icons, mascot/cursor SVGs, and Geist fonts
docs/       Historical plans and comparative notes
data/       Local runtime store (SQLite, logs, models — gitignored)
```
