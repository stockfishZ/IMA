# IMA — Screen-Aware Voice Sidekick for Builders & Engineers

**IMA** is a fast, privacy-first Windows 11 desktop AI companion built for engineering, hardware design, and coding workflows. Summon it with `"Hey IMA"` or `Alt+Space`, and it sees your **focused window** (LTspice, KiCad, VS Code, datasheets, terminals), points right to the exact button or schematic part on screen, thinks out loud in a calm conversational voice, and keeps code, netlists, and actions inside a crisp floating Antigravity-style HUD.

```text
Windows 11 Desktop (PySide6 Orb/HUD · Guide Overlay · Privacy Shield · 3-Layer Memory)
   ├──▶ Voice In:  Sherpa-ONNX ("Hey IMA" + Whisper INT8 STT) / Alt+Space (+ Fallbacks) · Instant Local Commands
   ├──▶ Brain:     Gemini Cloud  |  OpenCode CLI/Zen  |  OpenAI-Compatible (Groq / OpenRouter / Ollama)  |  Colab GPU
   └──▶ Voice Out: Chatterbox (Default) · Pocket TTS · Kokoro-82M (ONNX) · Edge TTS · Gemini TTS · SAPI
```

---

## Why IMA Feels Different

- **Pixel-Exact Guide Mode:** Ask *"Where is the component button?"* or *"Point out R1"* and IMA draws live screen callouts using Windows UIA/MSAA accessibility trees (`element_id`), tight normalized `box_2d` grounding, and 2× native `inspect_region` crop zoom.
- **Offline Whisper INT8 STT (v2):** Local `sherpa-onnx` Whisper transcription (`base.en` / `tiny.en`) runs in ~158–511 ms on CPU with zero API cost and falls back gracefully to pooled cloud STT when local model files are absent.
- **Multi-Backend Voice Stack:** Default `tts_provider` in `ima/config.py` is **`chatterbox`** (dedicated worker process), with live switching and auditioning from **Tray → Settings… → Preview** without restarting:
  - **Chatterbox (Default):** Expressive local TTS worker (`chatterbox_variant = "turbo"`, `chatterbox_device = "auto"`).
  - **Kyutai Pocket TTS (CPU):** Streaming generative speech (~170–315 ms first-audio latency on CPU, 0% GPU, 0 API quota).
  - **Kokoro-82M (CPU ONNX):** Pre-warmed at startup with per-sentence emotional voice blending and breath pacing.
  - **Edge TTS (Free Cloud):** Unlimited free cloud neural voice when you want 0% local CPU/GPU load.
  - **Gemini TTS (Opt-In):** Native expressive PCM audio when explicitly selected (`gemini` provider).
  - **Windows SAPI:** Offline system fallback.
  - **Instant `<20 ms` Barge-In:** Tap the orb, press `Esc`, or speak to cut audio mid-word.
- **Fast Local Escape Hatches & Control Commands:** Exact local control phrases (`stop`, `cancel`, `clear screen`, `mute`, `unmute`, `new chat`, `show history`, `open settings`, `privacy on`, `repeat answer`) plus direct action phrases (`copy ...`, `open <app/url>`, `list`, `read`, `find`) route through `ima/actions/instant.py` locally with zero LLM calls (`privacy_off` intentionally remains UI-only).
- **Flexible AI Backends (Cloud, Local, or Colab GPU):** Run with a direct Gemini API key (`gemini-3.5-flash-lite`), OpenCode CLI/Zen, any OpenAI-compatible server (Groq, OpenRouter, Ollama / `llama.cpp`), or your own Google Colab `L4`/`A100` gateway (`vLLM` + `faster-whisper`).
- **3-Layer Local Memory (`SQLite` + `FTS5`):**
  1. **Hot Window:** Last 8 text turns + raw images for only the latest 2 screenshots.
  2. **Visual Notes:** Older captures compress into ~60-token structured summaries while raw images stay archived locally.
  3. **Pinned Context + Full-Text Search:** Pin key schematics or docs across app switches and search prior sessions instantly.
- **Buddy vs. Work Mode & Drive + Background UIA Hands (v2.1):**
  - **Buddy Mode** (default): conversational Q&A card, spoken voice replies, and Guide Mode screen callouts.
  - **Work Mode**: silent autonomous `see → act → verify` loop using background UIA-first actuation with pure-`ctypes` `SendInput` fallback (`ima/actions/input_win32.py`). Suppresses the chat card and TTS, displays compact top-center status pills (`Working` / `Done`), and halts after 3 identical no-op actions.
  - **Cloud Cursor (`design/assets/cursor_blob.svg`):** Branded `#2563EB` cursor glides across the target window with click bounce, expanding ripple, and theme-aware action pill.
  - **UIPI Elevation Fallback:** When Windows UIPI blocks input to an elevated target (e.g., Task Manager, admin consoles, or higher-integrity windows), IMA never retries blindly—it falls back to read-only amber `GuideOverlay` highlighting and shows `"<app> is elevated — pointing instead"`.
  - **Continuous Live Mic:** Tap the HUD mic button (or say `"stay listening"` / `"live voice"` / `"hands free"`) to stay in hands-free conversation across turns; stop anytime via the pill mic button, `"I'm done"`, `"stop listening"`, or human takeover.
  - **`Esc×2` Kill & Human Takeover Guard:** Low-level hooks (`ima/actions/takeover.py`) ignore IMA's `IMA_EVENT_TAG` events, abort immediately on double-tap `Esc` within 1 s, and pause/release inputs + cancel live mic the moment you move the mouse (`3` moves `>3 px` in `0.25 s`), click, or type.
- **Ask-Every-Time Safety (with v2 / v2.1 Low-Risk Auto-Approval):** Captures happen only on summon. In **v2.0.0**, `COPY_TO_CLIPBOARD` (`auto_approve_copy = True`) and allowlisted bare benign `OPEN_APP` targets (`auto_approve_allowlisted_apps = True`: `notepad`, `calc`/`calculator`, `explorer`, `mspaint`/`paint`, `code`/`vscode`) execute without blocking. In **v2.1.0**, Tier-1 GUI actions (`click`, `double_click`, `right_click`, `move_mouse`, `drag`, `scroll`, `ui_press`, safe navigation hotkeys) also auto-approve by default (`agent_tier1_auto = True`, opt-out available). `type_text`, `ui_set_value`, risky labels (`Send`, `Delete`, `Buy`, `Pay`, etc.), non-navigation hotkeys (`Alt+F4`, `Ctrl+V`, `Enter`), pasting text, shell commands, file writes, URLs, non-allowlisted apps, and terminal targets remain behind the Safety Sheet; admin consoles (`taskmgr.exe`, `regedit.exe`), elevated targets, password fields, and terminal Tier-3 strings stay hard-blocked. Privacy Shield blocks password managers, incognito windows, and `.env` titles, and fail-closed egress + secret redaction protect your credentials. Press `F12` (or its active fallback hotkey) or `Esc×2` anytime as an instant kill switch.

---

## Versions

| Version | Branch / Tag | Summary |
| :--- | :--- | :--- |
| **`v2.1.0`** | [`v2.1`](https://github.com/stockfishZ/IMA/tree/v2.1) | Drive + Background UIA hands, Cloud Cursor (`#2563EB`), Buddy/Work modes, Tier-1 GUI auto default, UIPI GuideOverlay fallback, `Esc×2` + human takeover guard, `ActingLock`, and continuous live mic (`669 passed in 68.36s`; 1 isolated-pass timing jitter on full suite). |
| **`v2.0.0`** | [`v2`](https://github.com/stockfishZ/IMA/tree/v2) · [`v2.0.0`](https://github.com/stockfishZ/IMA/releases/tag/v2.0.0) | Offline `sherpa-onnx` Whisper INT8 STT, hotkey collision fallbacks, instant local control commands, low-risk auto-approval, parallel `grounding_refine`, and real TTS telemetry (`647 passed in 60.69s`). |
| **`v1.1.0`** | [`main`](https://github.com/stockfishZ/IMA/tree/main) · [`v1.1.0`](https://github.com/stockfishZ/IMA/releases/tag/v1.1.0) (`706cd17`) | Snapshot adding Chatterbox TTS worker, OpenCode CLI/Zen backend, grounding refinement, and reworked settings dialog (`617 passed`). |
| **`v1.0.0`** | [`v1.0.0`](https://github.com/stockfishZ/IMA/releases/tag/v1.0.0) (`c2ea03f`) | Baseline IMA v1 (Guide Mode grounding, multi-backend voice/cloud stack, Antigravity UI). |

See [`CHANGELOG.md`](CHANGELOG.md) for full release notes.

---

## v2.0.0 Verified Benchmarks

Measured on Windows (12 logical CPUs, `sherpa-onnx 2.0.4` INT8, 4 threads). Baseline figures come from `data/logs/telemetry.jsonl` (`n=50` turns / `n=7` voice turns).

| Metric | Baseline (v1.x) | v2.0.0 | Improvement |
| :--- | :--- | :--- | :--- |
| **STT (`3 s` / `5 s` / `6.6 s`)** | `9,078 ms` p50 (max `21,516 ms`) | `base.en` INT8: **`260` / `473` / `511 ms`**<br/>`tiny.en` INT8: **`158` / `262` / `328 ms`** | **94.4–97.1% faster** (`base.en`)<br/>**96.4–98.3% faster** (`tiny.en`) |
| **Screen capture** (`extract_ui=False`, reused `mss`, `BILINEAR`, no copy) | `287.7 ms` (`extract_ui=True`) | **`63.3 ms`** (runs concurrently with recording/STT) | **78.0% faster** |
| **Local voice control command** (`stop`, `mute`, `new chat`, etc.) | `30,109 ms` observed p50 (`17,312 ms` post-record) | **`260 ms`** (`base.en`) / **`158 ms`** (`tiny.en`) | **99.1–99.5% faster** |
| **Voice auto-approved action** (`copy ...`, `open notepad`) | `30,109 ms` (+ manual SafetySheet click) | **`260 ms`** (`base.en`) / **`158 ms`** (`tiny.en`) | **99.1–99.5% faster** to dispatch |
| **Local voice pipeline** (`capture + STT`, 3 s clip) | `9,312 ms` | **`260 ms`** (`base.en`) / **`158 ms`** (`tiny.en`) | **97.2–98.3% faster** |
| **Cloud Q&A full voice turn** (LLM `transport + inference = 8,000 ms` p50 constant) | `17,312 ms` modelled (`30,109 ms` observed) | **`8,260 ms`** (`base.en`) / **`8,158 ms`** (`tiny.en`) | **52.3–52.9% faster** modelled<br/>(**72.6–72.9%** vs observed) |
| **`ChangeGate` dedup** (10 unchanged frames, 5 s apart) | `90%` re-uploads | **`0%`** | `PIL.Image` vs WebP decode: `15.1 ms` → **`1.3 ms`** (**91.4% faster**) |
| **Parallel `grounding_refine`** (3 items × 250 ms mock VLM) | `905.1 ms` | **`308.6 ms`** | **65.9% faster** (`2.93×`) |
| **VAD endpointing & WAV trim** | `1,350 ms` | **`690 ms`** adaptive / **`900 ms`** normal | **48.9% / 33.3% faster**; WAV size **36.5–51.7% smaller** |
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

Run the test suite anytime:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests colab/test_gateway.py
```

### 2. Optional: Offline Whisper INT8 STT (`sherpa-onnx`)

`data/models/stt/` is gitignored so large model binaries stay out of the repo. To enable local offline transcription (`stt_provider = "auto"`, search order `base.en` → `tiny.en`), download and extract either archive from the official [`k2-fsa/sherpa-onnx` releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) into `data/models/stt/`:

- **`base.en` (recommended default):**
  `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-whisper-base.en.tar.bz2`
- **`tiny.en` (lowest latency):**
  `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-whisper-tiny.en.tar.bz2`

When no local model is present under `data/models/stt/`, IMA falls back gracefully to pooled cloud STT (Gemini / OpenAI-compatible / Colab gateway).

### 3. Configure Backend & Voice

Right-click the **IMA** icon in the Windows system tray and open **Settings…**:

- **AI Backend:** Choose **Auto**, **Gemini Cloud**, **OpenCode CLI**, **OpenAI-Compatible** (Groq, OpenRouter, local Ollama), or **Colab Gateway**.
- **Voice Engine:** `chatterbox` is the default `tts_provider` in `ima/config.py`. You can also switch between **Pocket TTS (CPU)**, **Kokoro (CPU)**, **Edge TTS (Free Cloud)**, **Gemini TTS**, or **Local Only**, and click **Preview** to audition voices live.

### 4. Optional: Colab Pro GPU Gateway

If you prefer self-hosting a Vision-Language Model + `faster-whisper` on Colab instead of a cloud API key:

1. Open [`colab/ima_colab_gateway.ipynb`](colab/ima_colab_gateway.ipynb) in Google Colab (**L4** or **A100** GPU).
2. Run all cells — the gateway prints a Cloudflare/ngrok Tunnel URL and a fresh 256-bit Bearer token (plus optional Google Drive auto-sync).
3. Paste them in **Settings…** or let IMA auto-sync from Google Drive.

---

## Controls & Shortcuts

| Action / Shortcut | What it does |
| :--- | :--- |
| `"Hey IMA"` or `Alt+Space` *(fallbacks: `Ctrl+Shift+Space`, `Ctrl+Alt+Space`)* | Summon IMA, capture the focused window (after Privacy Shield), and listen |
| Click orb (idle / speaking) | Summon IMA, or immediately interrupt speech (`<20 ms` barge-in) |
| `Enter` / `Esc` | Approve or cancel the active Safety Sheet action |
| `F12` *(fallbacks: `Ctrl+Shift+F12`, `Ctrl+Alt+Pause`; `KillSwitch` also tries `Ctrl+Alt+F12`)* or `Esc×2` | Global Kill Switch — aborts speech, streaming generation, pending actions, and active GUI input |
| HUD `Buddy`/`Work` pill / Tray menu | Switch between Buddy Mode (chat & guide) and Work Mode (silent autonomous doer) |
| HUD mic button / pill mic button | Start or stop continuous live mic hands-free voice mode |
| Pin icon (HUD) | Pin the current screen note across app switches |
| Tray → **Settings…** | Live backend, Drive sync, voice engine/voice preview, theme, hotkey status, and privacy controls |

#### Local Voice Control Commands (Zero LLM Calls)

| Group | Example phrases |
| :--- | :--- |
| `stop` | `"stop"`, `"shut up"`, `"quiet"`, `"be quiet"`, `"hush"`, `"enough"`, `"stop talking"`, `"stop listening"` |
| `cancel` | `"cancel"`, `"nevermind"`, `"hide"`, `"close"`, `"dismiss"`, `"go away"`, `"close chat"`, `"hide chat"` |
| `clear_screen` | `"clear screen"`, `"clear annotations"`, `"clear overlay"`, `"erase screen"` |
| `mute` / `unmute` | `"mute"`, `"mute voice"`, `"turn off voice"` / `"unmute"`, `"turn on voice"`, `"voice on"` |
| `new_chat` | `"new chat"`, `"clear chat"`, `"reset chat"`, `"start over"`, `"new session"`, `"fresh chat"` |
| `show_history` | `"show history"`, `"open history"`, `"history"` |
| `open_settings` | `"open settings"`, `"settings"`, `"show settings"` |
| `privacy_on` | `"privacy on"`, `"privacy shield on"`, `"enable privacy shield"`, `"shield on"` *(disabling stays UI-only)* |
| `repeat_answer` | `"say that again"`, `"repeat that answer"`, `"repeat what you said"`, `"read that again"` |
| `work_mode` / `buddy_mode` | `"work mode"`, `"agent mode"`, `"do mode"`, `"work buddy"`, `"silent mode"` / `"buddy mode"`, `"chat mode"`, `"talk mode"`, `"interactive mode"`, `"guide mode"` |
| `live_mic_on` / `live_mic_off` | `"stay listening"`, `"live voice"`, `"continuous mode"`, `"keep listening"`, `"hands free"` / `"i'm done"`, `"that's all"`, `"all done"`, `"done listening"`, `"exit voice mode"`, `"goodbye ima"` |

*(Also supported locally: `copy <text>` and allowlisted benign `open <app>` auto-execute under v2 policy; `open <url>`, `list`, `read`, `find`, and `again` route through `ActionPolicy`.)*

If a primary global hotkey is already occupied by another app, IMA automatically registers the next fallback, shows the active wake/kill hotkeys in the tray menu/tooltip, updates the `SafetySheet` kill button label, and raises a warning toast.

---

## Roadmap

- **DeepSeek API Compatibility:** First-class DeepSeek provider preset and routing cleanly integrated into **Settings…**.
- **Optional Local GPU Presets:** One-click Ollama / `llama-server` presets (`Qwen3-VL-4B` / `Qwen2.5-VL-7B`) for running fully offline on 6 GB+ laptop GPUs.

---

## Acknowledgments & Open-Source Inspiration

IMA builds upon and integrates several outstanding open-source projects — huge respect to their authors and maintainers:

- **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** *(MIT License)* — Inspired and provided the foundation for IMA's Guide Mode screen annotation overlay & grammar, ~1 ms instant local command fast-path, VAD background-noise escape, secret redaction & fail-closed egress policy, single-instance lock, turn latency telemetry clock, and visual change gating.
- **[kyutai-labs/pocket-tts](https://github.com/kyutai-labs/pocket-tts)** — Real-time, CPU-friendly generative streaming TTS option.
- **[hexgrad/kokoro](https://github.com/hexgrad/kokoro)** & **[thewh1teagle/kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx)** *(Apache 2.0 / MIT)* — Ultra-lightweight 82M local neural voice model powering IMA's offline ONNX fallback.
- **[rany2/edge-tts](https://github.com/rany2/edge-tts)** — Zero-CPU free cloud neural voice option.
- **[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)** — Local offline keyword spotting for `"Hey IMA"` and Whisper INT8 speech-to-text.
- **[SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper)** & **[vllm-project/vllm](https://github.com/vllm-project/vllm)** — Fast speech-to-text and Vision-Language serving on the Colab GPU gateway.

---

## Project Layout

```text
ima/        Desktop app (ui, audio, vision, memory, actions, security, telemetry, client)
colab/      FastAPI GPU gateway (gateway_server.py, ima_colab_gateway.ipynb, tests)
tests/      Unit and PySide6 UI test suite
design/     App icon and design assets
docs/       Design specs and architecture notes
data/       Local runtime store (SQLite, logs, models — gitignored)
```
