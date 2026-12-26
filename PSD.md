# IMA — Product & System Design Specification (`PSD.md`)

> **Status notice (`v3.1.1`):** Strictly historical v1.0 baseline (with partial v2.0/v2.1 inline notes). **Do NOT treat v1.0 pillars here (Colab-first architecture, Apple Liquid Glass / purple magnifying glass, Ask-Every-Time-only rules, EE-only scope, or Antigravity styling/workflows) as active requirements.** Current positioning, live code, and architecture rules live in [AGENTS.md](AGENTS.md), [README.md](README.md), and [map/architecture.md](map/architecture.md).

**Version:** 1.0 (v2.0.0 & v2.1.0 deltas noted inline)  
**Status:** Ready for Spec Review  
**Platform:** Windows 11 Desktop Client (`PySide6`) + Google AI Pro Colab GPU Gateway  
**Project Root:** `D:\Project\IMA`

---

## 1. Product Vision & Core Principles

**IMA** is a private, screen-aware desktop AI companion for Windows 11 built around electrical engineering and coding workflows—helping you inspect live schematics (e.g., LTspice), cross-check datasheets and component purchases across apps (e.g., DigiKey, Mouser, browser tabs), and paste directives or run commands inside your focused window without ever breaking flow to screenshot and upload manually.

### Core Product Pillars

1. **Thin Laptop Client + Online Google AI Pro GPU Brain:**
   - All heavy Vision-Language Model (VLM) and speech-transcription compute runs on your Google AI Pro Colab GPU (**200 Colab Compute Units/month**), keeping your laptop quiet, cool, and lightweight.
   - The client talks to a standard **OpenAI-compatible HTTP/SSE contract**, making Colab L4, Colab A100, standard vs. abliterated Hugging Face checkpoints, or a fallback endpoint a single-line configuration swap.
2. **Ask-Every-Time Deterministic Local Safety Gate:**
   - **Read on summon** (active-window capture + privacy check) happens automatically when you call IMA.
   - **Write / Act** (pasting text into a window, running a shell command, opening a URL, or launching non-allowlisted apps) blocks behind a crisp approval sheet showing the exact target window and payload until you explicitly press `Enter` (Approve) or `Esc` (Cancel). Guardrails live in deterministic local Python code—never in model self-policing. In **v2.0.0**, low-risk `COPY_TO_CLIPBOARD` and allowlisted bare benign `OPEN_APP` targets auto-approve by default (configurable in `config.py`), while exact local control commands execute without invoking the LLM.
3. **Apple Liquid Glass Restraint (`$apple-design`):**
   - A sculpted purple magnifying-glass mascot orb floats gracefully above the Windows taskbar and reacts to voice, tap, or drag with real damped-spring physics.
   - The Screen Q&A speech bubble displays **only what IMA is saying** plus a single-row copy/paste action bar—zero telemetry badges, dashboard clutter, or multi-color "pill soup."
4. **Dual-Channel Output ("Speak the summary, keep the full text"):**
   - IMA speaks a concise conversational answer out loud (automatically skipping raw code blocks, SPICE netlists, URLs, and Markdown tables) while streaming the full Markdown response into the floating HUD and persisting it to local SQLite behind the orb.
   - One-click Mute silences speech cleanly; `Esc`, tapping the orb, or saying `"Hey IMA"` interrupts playback immediately (barge-in).

---

## 2. System Architecture (Option 1: Pure Python `PySide6` + Unified Colab GPU Gateway)

IMA splits cleanly into a **lightweight Windows client** (UI, wake word, privacy guard, 3-layer local SQLite memory, deterministic action policy, local TTS) and an **ephemeral GPU gateway** running inside your Google Colab Pro session over an authenticated HTTPS tunnel.

```mermaid
flowchart LR
    subgraph Laptop["Windows 11 Laptop (D:\\Project\\IMA\\ima)"]
        Wake["Wake Word Engine<br/>(openWakeWord ONNX + Mic)"] --> AudioRec["Audio Recorder<br/>(VAD + WAV)"]
        Orb["Floating Mascot Orb & HUD<br/>(PySide6 Liquid Glass + Spring Physics)"] --> Vision["Screen Capture & Privacy Guard<br/>(mss + Win32 Window Filter)"]
        AudioRec --> LocalSTT["Offline STT (v2)<br/>(sherpa-onnx Whisper INT8, cloud fallback)"]
        LocalSTT --> Mem["3-Layer Memory Engine<br/>(SQLite + FTS5 + Visual Notes)"]
        AudioRec --> Mem
        Vision --> Mem
        Mem --> GwClient["Gateway Client<br/>(httpx Async + SSE + Bearer Auth)"]
        GwClient --> Output["Dual-Channel Output<br/>(Markdown HUD + Speech Filter + Local TTS)"]
        GwClient --> Policy["Deterministic Policy & Executor<br/>(4-Tier Check + HWND Verify + F12 Kill)"]
        Policy --> SafetyUI["Ask-Every-Time Safety Sheet<br/>(Enter Approve / Esc Cancel)"]
    end

    subgraph Colab["Google AI Pro Colab GPU (200 CCUs/mo)"]
        Tunnel["HTTPS Tunnel<br/>(cloudflared / ngrok + Bearer Auth)"] --> FastAPI["FastAPI Gateway<br/>(/health, /v1/chat/completions, /v1/audio/transcriptions)"]
        FastAPI --> VLM["Open-Weight VLM Server<br/>(vLLM / Ollama: Qwen-VL / Gemma)"]
        FastAPI --> Whisper["Speech-to-Text<br/>(faster-whisper large-v3-turbo)"]
    end

    GwClient <-->|"HTTPS JSON / SSE + Bearer Token"| Tunnel
```

### Repository & Module Layout

```text
D:\Project\IMA\
├── PSD.md                              # Product & System Design Specification (this document)
├── pyproject.toml                      # Python 3.11+ project metadata & dependencies
├── .gitignore                          # Excludes data/, .env, __pycache__/, *.db, logs/
├── design/                             # Approved visual design assets & prototypes (locked reference)
│   ├── assets/
│   │   ├── mascot-expressions.jpg
│   │   ├── desktop-wallpaper.png
│   │   └── color-palette.jpg
│   ├── figma-svg/
│   │   ├── 01-desktop-idle.svg
│   │   ├── 02-listening-wakeword.svg
│   │   ├── 03-ltspice-screen-qa.svg
│   │   ├── 04-safety-approval-gate.svg
│   │   └── 05-tokens-and-expressions.svg
│   ├── ima-desktop-prototype.html
│   └── ima-figma-boards.svg
├── ima/
│   ├── __init__.py
│   ├── main.py                         # Async PySide6 + qasync entrypoint, lifecycle, DI wiring
│   ├── config.py                       # Pydantic settings (gateway URL, token, GPU profile, hotkeys, glass theme)
│   ├── ui/
│   │   ├── __init__.py
│   │   ├── mascot_assets.py            # Canonical traced 120x120 silhouette + 12 SVG expressions + expression mapper
│   │   ├── spring_physics.py           # Critically damped & flick spring integrator + exponential momentum projection
│   │   ├── orb_window.py               # Frameless transparent always-on-top mascot orb (drag, tap, aura, micro-pip)
│   │   ├── hud_window.py               # Liquid Glass speech HUD (minimal Q&A, voice toggle, pin, snippet, CTA)
│   │   ├── safety_sheet.py             # Ask-Every-Time modal approval card (Enter/Esc, target HWND + payload)
│   │   ├── history_drawer.py           # Transcript re-read, session list, FTS5 search, pin manager behind orb
│   │   └── tray_settings.py            # System tray icon, Dark/Light glass toggle, Colab URL/token & CCU timer UI
│   ├── audio/
│   │   ├── __init__.py
│   │   ├── wake_word.py                # Always-on low-CPU openWakeWord detector + global hotkey fallback
│   │   ├── recorder.py                 # sounddevice 16kHz mono capture with energy/Silero VAD endpointing
│   │   ├── stt.py                      # v2: offline sherpa-onnx Whisper INT8 STT (cloud STT fallback)
│   │   ├── speech_filter.py            # Strips code blocks, URLs, tables, and Markdown noise before TTS
│   │   └── tts.py                      # Local offline TTS playback (kokoro-onnx primary, piper-tts fallback, barge-in)
│   ├── vision/
│   │   ├── __init__.py
│   │   ├── capture.py                  # Foreground window / manual region capture via mss + Win32 GetWindowRect
│   │   └── privacy_guard.py            # Pre-capture window title/process denylist + Privacy Shield blackout toggle
│   ├── memory/
│   │   ├── __init__.py
│   │   ├── store.py                    # SQLite connection, schema migrations, FTS5 indexing, session/pin CRUD
│   │   ├── visual_notes.py             # Compresses expired raw screenshots into ~60-token structured Visual Notes
│   │   └── context_builder.py          # Assembles token-budgeted 3-layer prompt (pins + notes + last 1-2 raw images)
│   ├── actions/
│   │   ├── __init__.py
│   │   ├── policy.py                   # Deterministic 4-tier classifier & Tier-3 hard denylist validator
│   │   ├── instant.py                  # v2: ~1 ms local command & control-phrase fast-path router
│   │   ├── executor.py                 # Safe execution (HWND-verified paste with clipboard restore, scoped shell, URL open)
│   │   ├── kill_switch.py              # Global F12 hardware kill switch aborting in-flight actions/TTS/requests
│   │   └── audit.py                    # Append-only audit writer to SQLite audit_log and data/logs/audit.jsonl
│   └── client/
│       ├── __init__.py
│       ├── gateway_client.py           # httpx async client for /health, streaming SSE chat, and audio transcription
│       └── session_monitor.py          # Periodic /health ping, CCU session uptime timer, 20-min idle warning
├── colab/
│   ├── ima_colab_gateway.ipynb         # Turnkey Colab Pro notebook (auto-detects A100/L4, starts vLLM/Ollama + tunnel)
│   ├── gateway_server.py               # FastAPI server wrapping VLM proxy + faster-whisper large-v3-turbo + Bearer auth
│   └── test_gateway.py                 # Auth, health, transcription schema, and SSE proxy smoke tests
├── tests/
│   ├── unit/
│   │   ├── test_spring_physics.py
│   │   ├── test_privacy_guard.py
│   │   ├── test_policy_denylist.py
│   │   ├── test_speech_filter.py
│   │   ├── test_memory_context.py
│   │   └── test_gateway_client.py
│   └── ui/
│       ├── test_orb_and_hud.py
│       └── test_safety_sheet.py
└── data/                               # Gitignored local runtime store
    ├── ima.db
    ├── screenshots/
    └── logs/audit.jsonl
```

### Core Laptop Dependencies (`Python 3.11+`)

| Layer | Libraries | Role |
| :--- | :--- | :--- |
| **Desktop UI & Async Loop** | `PySide6`, `qasync`, `pywin32`, `keyboard` | Translucent top-most windows, DWM Acrylic/blur-behind on Windows 11, Win32 foreground HWND queries, global hotkeys (`Alt+Space`, `F12`) |
| **Audio & Local Speech** | `openwakeword`, `sherpa-onnx`, `sounddevice`, `numpy`, `kokoro-onnx` (fallback `piper-tts`) | ~1% CPU wake-word spotting (`"Hey IMA"`), offline Whisper INT8 STT (`base.en` / `tiny.en`, cloud fallback), 16 kHz mono mic recording, crisp local TTS with instant stop |
| **Screen Vision** | `mss`, `Pillow` | Sub-25 ms active-window capture, Lanczos resize (max 1440 px longest edge) to WebP/PNG |
| **Network & Validation** | `httpx`, `pydantic` | Async SSE streaming over TLS, strict tool-call schema validation |
| **Persistence** | `sqlite3` (stdlib with FTS5) | Zero-dependency local 3-layer memory, pins, transcript search, and audit log |

---

## 3. Visual Design System & Prototype Contract

All UI implementation must match the approved visual prototypes in [ima-desktop-prototype.html](file:///D:/Project/IMA/design/ima-desktop-prototype.html), [ima-figma-boards.svg](file:///D:/Project/IMA/design/ima-figma-boards.svg), and [mascot-expressions.jpg](file:///D:/Project/IMA/design/assets/mascot-expressions.jpg).

### 3.1 Brand Color Palette & Restraint Rule

Apply strict **90% serene Liquid Glass neutral / 10% surgical brand accent**: never stack multiple saturated badges on a single surface.

| Token | Hex | Role |
| :--- | :--- | :--- |
| **Mascot Purple** | `#8C3BF7` | Hero mascot body fill (`flat` solid fill—never darkened with fake grip sleeves) & primary action pills |
| **Sunshine Gold** | `#FFC82C` | Active screen pin icon, Safety Gate shield indicator, selected brand-kit ring |
| **Electric Cyan** | `#00D2D3` | Colab GPU connected micro-pip, Listening halo/waveform, active schematic focus lens, transition arrows |
| **Coral Punch** | `#FF5E7E` | Live microphone recording dot, Cancel button tint, Kill Switch (`F12`), Privacy Shield warning |
| **Midnight Navy** | `#1E134A` | Dark Liquid Glass base (`rgba(20, 13, 48, 0.68)`), Light-mode primary typography (`#1E134A`) |
| **Lavender Cream** | `#F4F0FF` | Light Liquid Glass base (`rgba(244, 240, 255, 0.76)`), Dark-mode primary typography (`#F4F0FF`), specular glass rims |

### 3.2 Mascot Silhouette & Runtime Expression Map

- **Canonical Geometry:** `120×120` traced vector silhouette (`#imaSilhouette`) with bulbous head, smooth concave neck transition, plump 45° pill handle, solid `#8C3BF7` fill, and whisper-light top-left inner rim (`rgba(255,255,255,0.16)`).
- **Expressions (`fill="#FFFFFF"`, `fill-rule="evenodd"`):** Uses the 12 exact traced eye cutouts (`neutral`, `happy`, `sad`, `surprised`, `angry`, `confused`, `excited`, `tired`, `wink`, `worried`, `mischievous`, `laughing`), preserving hollow inner cutouts on `surprised`.

| Runtime State | Mascot Expression | Orb Micro-Pip & Aura |
| :--- | :--- | :--- |
| **Idle (Colab Connected)** | `neutral` | Soft Electric Cyan breathing micro-pip (`#00D2D3`), ambient halo `0.55` opacity |
| **Idle (Colab Offline)** | `tired` | Muted Lavender micro-pip (40% opacity), single-click opens Colab connect settings |
| **Listening (`"Hey IMA"`)** | `excited` ↔ `surprised` | Purple-to-Cyan ambient edge halo + Coral live mic dot (`#FF5E7E`) |
| **Uploading / Analyzing Screen** | `confused` | Gentle cyan pulse |
| **Answering (`Screen Q&A`)** | `happy` | Calm cyan pip + Liquid Glass speech HUD anchored beside orb |
| **Safety Gate (`Ask Every Time`)** | `worried` | Sunshine Gold micro-pip (`#FFC82C`) |
| **Action Applied / Clipboard Copied** | `happy` (briefly `wink`) | Confirmation toast pulse |
| **Blocked by Policy / Error** | `sad` or `angry` | Coral micro-pip (`#FF5E7E`) with non-blocking error toast |

### 3.3 `$apple-design` Motion & Surface Physics

- **Spring Parameters (`ima/ui/spring_physics.py`):**
  - Default UI transitions & repositioning: `damping = 1.0` (critically damped, zero overshoot), `response = 0.35 s`.
  - Flick / drag release with momentum (`|v| > 160 px/s`): `damping = 0.8`, `response = 0.35 s`.
  - Pointer-down press feedback: instant `scale(0.94)` (`response = 0.18 s`).
- **Direct 1:1 Drag & Momentum Edge Snap:**
  - Tracks grab offset (`pointer - presentation_pos`), never snapping to orb center on grab.
  - Uses Apple's exponential projection `projected = current + (v / 1000) * 0.998 / (1 - 0.998)` to choose the nearest safe left/right screen edge while keeping `y` strictly clamped above the Windows taskbar (`work_area.bottom - orb_height - margin`).
  - Progressive boundary rubber-banding (`(overshoot * dim * 0.55) / (dim + 0.55 * |overshoot|)`) when pulled past screen edges.
  - **Interruptibility:** Re-targeting or grabbing mid-flight always initializes the next spring from the live presentation position and velocity.
- **Anchored Emergence:** Every HUD card sets its `transform-origin` dynamically toward the orb center so cards emerge out of and collapse back into IMA symmetrically.
- **Accessibility:** Respects Windows **Reduce transparency** and **Show animations** settings (`prefers-reduced-motion` falls back to 160 ms cross-fades; `prefers-reduced-transparency` raises glass opacity to 96%–98%).

### 3.4 Minimal Screen Q&A Speech Bubble Contract

Per user refinement, the Screen Q&A HUD (`hud_window.py`) holds **strictly three lightweight layers**:
1. **Whisper-minimal top icon strip (no divider rule):** Left = 3-bar animated voice-wave mute toggle button; Right = Pin screen icon toggle (turns Sunshine Gold when active) + Close (`×`) button. *(Zero telemetry pills like `"3-Layer"`, `"Colab Pro"`, or `"Speaking summary"` text banners inside the Q&A bubble.)*
2. **Editorial spoken/readable answer:** Crisp conversational prose in System UI (`Segoe UI Variable`) with tabular numerals and inline bolding on key circuit/code values.
3. **Single-row action bar:** Compact inset monospace snippet chip (e.g., `.param R2=47k` with 1-click Copy icon) paired beside one calm `#8C3BF7` primary pill (`Paste into LTspice →` or dynamic tool label). Full conversation history, search, and session pins live one tap away inside `history_drawer.py` behind the orb.

---

## 4. 3-Layer Local Memory Engine & Context Management

### Why Raw 500k–1M Token Histories Break Single-GPU Inference

While top open-weight VLMs advertise 32k–128k+ context windows, **GPU VRAM KV-cache** is the true ceiling:
- A single crisp 1440 px desktop screenshot consumes roughly **1,200–2,500 visual tokens** plus KV-cache memory.
- On a **Colab L4 (24 GB)**, reliable multi-turn visual headroom is **16k–32k tokens**. On an **A100 (80 GB)**, it is **32k–128k tokens**.
- Keeping dozens of raw screenshots in the active prompt would exhaust VRAM (OOM) and spike time-to-first-token to >10 seconds.

### 3-Layer Architecture (`ima/memory/`)

To support effortless cross-app workflows (e.g., inspecting an LTspice buck converter, then browsing DigiKey 20 minutes later and asking *"is this capacitor series good for that schematic?"*) inside a crisp **~3k–8k token prompt**, IMA manages memory locally on your laptop:

| Layer | Lifetime & Storage | What Gets Sent to Colab VLM | Token Budget |
| :--- | :--- | :--- | :--- |
| **Layer 1: Hot Window** | Last `N` turns of the active session (default `8` text turns) + **raw image bytes for ONLY the latest `1–2` visual turns** | Exact user/assistant messages + latest foreground screenshot(s) (`<= 1440 px`, WebP/PNG) | ~2,500–5,500 tokens |
| **Layer 2: Visual-to-Text Compression** | Triggered automatically whenever a screenshot ages past the `2`-image hot limit | Compact **Visual Note** (`~60` tokens) generated by the VLM summarizing app, window title, component values/part numbers, and conclusions; raw image stays archived in `data/screenshots/` for manual re-attach | ~60 tokens per past screen |
| **Layer 3: Pinned Screens & Persistent SQLite FTS5** | User clicks the **Pin** icon (or says *"remember this schematic"*); survives app switches and Colab restarts indefinitely in `data/ima.db` | Pinned screen card(s) injected at the top of the system prompt (`[PINNED: LTspice · Buck_5V.asc | LM2596, L1=33uH, Cout=220uF/35V...]`) + top FTS5 recall hits on demand | ~120–350 tokens |

### Concrete SQLite Schema (`D:\Project\IMA\data\ima.db`)

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content         TEXT NOT NULL,
    spoken_summary  TEXT,
    has_image       INTEGER NOT NULL DEFAULT 0,
    screenshot_path TEXT,
    app_name        TEXT,
    window_title    TEXT,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS visual_notes (
    id              TEXT PRIMARY KEY,
    message_id      TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    app_name        TEXT NOT NULL,
    window_title    TEXT NOT NULL,
    entities_json   TEXT NOT NULL,   -- e.g. {"R2":"10k","C1":"100nF","ic":"LM2596"}
    summary         TEXT NOT NULL,   -- <= 60-token compact description
    screenshot_path TEXT NOT NULL,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pins (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    visual_note_id  TEXT NOT NULL REFERENCES visual_notes(id) ON DELETE CASCADE,
    label           TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    tier            INTEGER NOT NULL CHECK (tier BETWEEN 0 AND 3),
    action_type     TEXT NOT NULL,
    target_app      TEXT,
    target_hwnd     INTEGER,
    payload_preview TEXT NOT NULL,
    decision        TEXT NOT NULL CHECK (decision IN ('auto_read', 'approved', 'cancelled', 'blocked_policy', 'blocked_privacy', 'killed_f12')),
    result_status   TEXT,
    created_at      INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    session_id UNINDEXED,
    content,
    tokenize = 'unicode61'
);
```

---

## 5. Safety, Privacy & Ask-Every-Time Control Specification

Because IMA can see arbitrary on-screen text (including untrusted web pages and PDFs) and run an uncensored/abliterated open-weight checkpoint, **the VLM never executes anything directly**. All side effects must pass deterministic local validation in `ima/actions/policy.py` and explicit human approval in `ima/ui/safety_sheet.py`.

### 5.1 4-Tier Permission Model

| Tier | Scope | Examples | Local Gate Behavior |
| :--- | :--- | :--- | :--- |
| **Tier 0** | Read-only capture & local display (only on explicit user summon) | Capture foreground window (post-privacy check), render answer HUD, search local SQLite memory | Automatic on wake word / orb click; logged to `audit_log` |
| **Tier 1** | Low-impact desktop handoff | `open_url`, `focus_window`, non-allowlisted `open_app`; v2 auto-approved: `copy_to_clipboard` (`auto_approve_copy=True`) and allowlisted benign `open_app` (`auto_approve_allowlisted_apps=True`: `notepad`, `calc`/`calculator`, `explorer`, `mspaint`/`paint`, `code`/`vscode`) | `copy_to_clipboard` and allowlisted bare benign `open_app` auto-approve under v2 policy; `open_url`, `focus_window`, and non-allowlisted `open_app` require **Ask-Every-Time Safety Sheet** (`Enter` Approve / `Esc` Cancel) |
| **Tier 2** | State-changing / active app injection | `paste_to_active_window` (into LTspice, VS Code, browser), `run_shell_command` (non-elevated, explicit cwd, 15 s timeout) | **Ask-Every-Time Safety Sheet** + **live Win32 `HWND` & process verification** immediately before keypress synthesis |
| **Tier 3** | Catastrophic / credential / system paths | **Hard-Blocked (`policy.py`):** Running as Admin/elevated, `C:\Windows\`, registry writes (`reg`, `Set-ItemProperty HKLM:`), disk tools (`format`, `diskpart`, `bcdedit`), `.ssh\`, browser cookie/login SQLite files, `.env` / credential stores, `rm -rf` / `Remove-Item -Recurse` outside explicitly allowlisted project roots, outbound non-gateway `curl`/`Invoke-WebRequest` pipe-to-shell | **Impossible to approve or execute** — immediately rejected in `policy.py`, logged as `blocked_policy`, IMA displays safe refusal |

> **v2.0.0 Runtime Additions:** Exact local control utterances (`stop`, `cancel`, `clear_screen`, `mute`, `unmute`, `new_chat`, `show_history`, `open_settings`, `privacy_on`, `repeat_answer`) are handled locally by `ima/actions/instant.py` with zero LLM calls (`privacy_off` intentionally remains UI-only). Speech-to-text runs offline via `ima/audio/stt.py` (`sherpa-onnx` Whisper INT8 `base.en` / `tiny.en`) when model binaries exist under `data/models/stt/`, falling back gracefully to pooled cloud STT otherwise.

> **v2.1.0 Hands & Modes Delta:** Adds deterministic **Drive + Background UIA** GUI actuation (`ima/actions/input_win32.py`, `ima/vision/ui_elements.py`, `ima/actions/executor.py`) guarded by cross-process `ActingLock` (`ima/actions/acting_lock.py`), `Esc×2` kill + physical human-takeover hooks (`ima/actions/takeover.py`), and branded Cloud Cursor overlay feedback (`design/assets/cursor_blob.svg`, `ima/ui/guide_overlay.py`). Low-impact Tier-1 GUI actions auto-approve by default (`agent_tier1_auto = True`, opt-out supported); `type_text`, `ui_set_value`, risky labels, non-nav hotkeys, and terminal targets stay Tier-2 behind the Safety Sheet; elevated/UIPI targets, admin consoles, password fields, and terminal Tier-3 strings stay hard-blocked—falling back gracefully to read-only `GuideOverlay` highlighting when Windows UIPI blocks actuation. Adds **Buddy** vs **Work** modes (`assistant_mode`: silent autonomous `see -> act -> verify` loop with top-center step pills and 3-identical-no-op halt) plus **continuous live mic** (`live_mic_on` / `live_mic_off`, including `"I'm done"`).

### 5.2 Indirect Prompt-Injection & Wrong-Window Protections

1. **Strict Tool Schema Boundary:** The VLM may only emit Pydantic-validated JSON tool proposals (`paste_to_active_window`, `run_shell_command`, `open_url`). Freeform code execution is impossible.
2. **TOCTOU Window Guard on Paste:** When the Safety Sheet opens, it binds the exact `(target_hwnd, target_exe, target_title)` visible when the question was asked. When you press `Enter`, `executor.py` verifies `GetForegroundWindow()` / target `HWND` still matches before restoring focus, temporarily placing the payload on the clipboard, sending `Ctrl+V`, and **restoring your previous clipboard contents** 150 ms later. If the window closed or changed executable, paste aborts cleanly.
3. **Shell Guardrails:** All shell commands execute with `shell=False` or validated non-elevated `powershell.exe -NoProfile` inside a bounded working directory, hard timeout (`15 s`), and captured stdout/stderr capped at `8 KB`.

### 5.3 Privacy Blackout (`ima/vision/privacy_guard.py`)

Before `capture.py` reads a single pixel, `privacy_guard.py` inspects the foreground process executable and window title against a configurable local denylist (plus a manual **Privacy Shield** toggle in the orb/tray menu):
- **Default Blocked Apps & Title Patterns:** `1password`, `bitwarden`, `keepass`, `credential manager`, Windows UAC prompts (`consent.exe`), `InPrivate` / `Incognito` browser windows, `.env` / `secrets` / `id_rsa` / `password` / banking keywords in window titles.
- **Behavior When Triggered:** Screenshot upload is **hard-aborted locally**; IMA sets expression to `worried` and displays `"Privacy Shield blocked capture for <App>"` in the HUD so you know nothing was sent to Colab.

### 5.4 Hardware Kill Switch (`F12`) & Audit Log

- **Global `F12` Kill Switch (`kill_switch.py`):** Pressing `F12` at any moment immediately cancels active SSE HTTP streams, terminates any running child command process tree, halts local TTS audio, clears pending Safety Gate proposals, returns the orb to `Idle`, and writes a `killed_f12` audit record.
- **Local Audit Trail (`audit.py`):** Every Tier 0–3 proposal, user approval/cancellation, privacy block, and execution result writes both to SQLite `audit_log` and append-only `D:\Project\IMA\data\logs\audit.jsonl`.

### 5.5 Transport Security

- Colab gateway generates a fresh **256-bit cryptographically random Bearer token** (`secrets.token_urlsafe(32)`) on startup and validates `Authorization: Bearer <token>` via constant-time `secrets.compare_digest` on every request (`GET /health` returns minimal `{ok, gpu, model}` only when authenticated).
- Connections strictly require HTTPS (rejected if non-TLS except explicit `http://127.0.0.1` local dev testing).

---

## 6. Colab Pro GPU Gateway & Session Lifecycle

### 6.1 Google AI Pro (`200 CCUs/mo`) Hardware Profiles

`colab/ima_colab_gateway.ipynb` detects the allocated GPU via `nvidia-smi` and applies the matching profile automatically (configurable via notebook dropdown):

| Profile | Colab GPU | Est. CCU Burn / Monthly Runway | Recommended VLM (`vLLM` / `Ollama`) | Speech-to-Text |
| :--- | :--- | :--- | :--- | :--- |
| **Balanced (Daily Driver)** | **NVIDIA L4 (24 GB)** | ~2–3 CCUs/hr (~65–100 hrs/mo) | `Qwen/Qwen2.5-VL-7B-Instruct` (BF16) or `Qwen3-VL-8B` (FP16/Q8); alt: `google/gemma-3-12b-it` (4-bit) | `faster-whisper large-v3-turbo` (~1.6 GB VRAM) |
| **Max Brainpower** | **NVIDIA A100 (80 GB)** | ~7–13 CCUs/hr (~15–28 hrs/mo) | `Qwen/Qwen2.5-VL-32B-Instruct` (BF16) or `Qwen2.5-VL-72B-Instruct-AWQ` (4-bit); alt: `Qwen3-VL-32B` | `faster-whisper large-v3-turbo` (~1.6 GB VRAM) |
| **Uncensored / Abliterated Swap** | L4 or A100 | Same as above | Any Hugging Face Vision checkpoint via 1-line `MODEL_ID` swap (Note: tool-calling strictness verified on startup health check) | Same as above |

### 6.2 Gateway API Contract (`colab/gateway_server.py`)

All endpoints require `Authorization: Bearer <IMA_GATEWAY_TOKEN>`:

1. **`GET /health`**
   - Response `200`: `{"status": "ok", "gpu": "NVIDIA L4", "vram_free_mb": 6420, "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct", "stt_model": "large-v3-turbo", "context_limit": 32768}`
2. **`POST /v1/audio/transcriptions`**
   - Multipart upload (`file`: 16 kHz mono WAV, `language`: `"en"`, optional `prompt`: `"LTspice, KiCad, MOSFET, Schmitt, picofarad, DigiKey"` domain vocabulary hint).
   - Response `200`: `{"text": "...", "duration_ms": 210}`
3. **`POST /v1/chat/completions`**
   - OpenAI-compatible multimodal JSON body (`model`, `messages` with `image_url` base64 data URIs, optional `tools` schema for `paste_to_active_window` / `run_shell_command` / `open_url`, `stream: true`, `max_tokens`).
   - Streams standard OpenAI SSE chunks back to `gateway_client.py`.

### 6.3 Session & CCU Burn Guardrails (`ima/client/session_monitor.py`)

- **Explicit Connect / Disconnect:** Since Google AI Pro Colab tabs do not support unattended background execution and time out when idle, the orb tray provides a 1-click **"Connect Colab"** dialog (paste the `<tunnel_url>` + `<token>` printed by cell 1 of `ima_colab_gateway.ipynb`, saved securely in user-local config).
- **Live CCU Timer & Idle Nudge:** Tracks active session duration (`hh:mm`), polls `/health` every `30 s`, turns the orb micro-pip `tired` if disconnected, and raises a gentle Windows toast reminder after **20 minutes of inactivity** so you remember to disconnect the Colab runtime rather than burning Compute Units overnight.
- **Offline Graceful Fallback:** Typing and history search continue working offline on local SQLite; you can also save a secondary fallback OpenAI-compatible profile in Settings.

---

## 7. Key End-to-End Flows, Error Handling & Verification Strategy

### 7.1 Core User Flows

1. **LTspice Voice Q&A → Safety-Gated Paste:**
   - User says `"Hey IMA"` (or clicks the floating orb) while viewing `LTspice XVII`.
   - Orb wakes (`excited`), captures foreground window after `privacy_guard.py` clears it, records voice until VAD end-of-speech, sends WAV to `/v1/audio/transcriptions` (~200 ms), then builds 3-layer prompt + streams answer from `/v1/chat/completions`.
   - `hud_window.py` streams clean text (`"Bumping R2 to 47k drops the cutoff from 159 Hz → 33.9 Hz..."`) + `.param R2=47k` chip while `speech_filter.py` feeds only the clean prose to local TTS (`happy` eyes).
   - User clicks **`Paste into LTspice →`**. `safety_sheet.py` pops (`worried` eyes) showing target `LTspice XVII` and `.param R2=47k`. Pressing `Enter` verifies HWND match, pastes cleanly, restores prior clipboard, logs `approved`, and flashes confirmation.
2. **Cross-App Shopping Check via Pin (`LTspice` → `Chrome / DigiKey`):**
   - User clicks the quiet **Pin** icon on the LTspice answer (`visual_notes.py` writes structured component note + pins it in `pins`).
   - User opens DigiKey in Chrome 15 minutes later and asks *"Is this cap rated right for that converter?"* `context_builder.py` injects the compact pinned LTspice note + current DigiKey screenshot—using ~2,200 tokens instead of keeping both raw screenshots indefinitely.
3. **Privacy Blackout & Kill Switch Recovery:**
   - If the active window matches `privacy_guard.py` (e.g., Bitwarden or `.env` open in VS Code), capture aborts locally before any pixel leaves RAM.
   - If `F12` is pressed during speech/streaming/tool proposal, `kill_switch.py` stops TTS/HTTP/subprocesses within `<50 ms`.
4. **Colab Disconnected Mid-Session:**
   - On HTTP timeout / `502`/`503` tunnel drop, `gateway_client.py` aborts cleanly without losing local SQLite session history, marks orb pip offline (`tired`), and surfaces a 1-click **"Reconnect Gateway"** action.

### 7.2 Performance Targets

- Wake-word / click to Listening halo: **< 50 ms**
- Foreground window capture + WebP resize + privacy check: **< 80 ms**
- Speech-to-text round trip (Colab L4/A100 `faster-whisper large-v3-turbo`): **< 450 ms**
- Streaming first token to HUD + TTS first sentence: **< 1.5 s** (L4 7B) / **< 2.5 s** (A100 32B)

### 7.3 Automated Verification Pyramid (`tests/` & `colab/`)

| Suite | Scope | Mock Boundary | Pass Criteria |
| :--- | :--- | :--- | :--- |
| **`tests/unit/test_spring_physics.py`** | Critically damped (`1.0`), flick (`0.8`), momentum projection, rubber-banding, interruptibility | Pure math (deterministic `dt`) | Converges to target, velocity continuous on mid-flight retarget, stays above taskbar bounds |
| **`tests/unit/test_privacy_guard.py`** | Denylist process names, window title regexes, Privacy Shield flag | Synthetic `WindowInfo` fixtures | 100% block rate on password managers, `.env`, banking/incognito titles |
| **`tests/unit/test_policy_denylist.py`** | 4-tier classification, Tier-3 shell/path/registry hard blocks, Pydantic schema validation | Pure policy engine | Zero Tier-3 escapes; all Tier 1/2 actions marked `requires_approval=True` |
| **`tests/unit/test_speech_filter.py`** | Markdown code fences, inline backticks, URLs, SPICE tables | Fixture responses | Spoken string contains clean prose only; original Markdown preserved |
| **`tests/unit/test_memory_context.py`** | Hot-window 2-image cap, Visual Note archival, Pin injection, FTS5 search | Temp SQLite DB | Prompt stays within token ceiling; pins persist across simulated restart |
| **`tests/unit/test_gateway_client.py`** | Bearer headers, TLS validation, SSE delta parsing, disconnect error mapping | `httpx.MockTransport` | Clean token parsing + graceful timeout/502 handling |
| **`tests/ui/test_orb_and_hud.py`** & **`test_safety_sheet.py`** | `PySide6` widget creation, state transitions, `Enter`/`Esc` shortcuts, HWND mismatch abort | `pytest-qt` + mocked `win32gui` | Zero uncaught exceptions; HWND mismatch never executes paste |
| **`colab/test_gateway.py`** | FastAPI auth rejection (`401`), `/health`, mock transcription & SSE proxy | FastAPI `TestClient` | Unauthorized rejected; valid Bearer token passes schema checks |

---

## 8. Scope Phasing (v1 MVP vs. v2) & `/swarm` Execution Plan Readiness

### 8.1 Explicit Scope Phasing

- **In Scope — v1 MVP:**
  - Floating Liquid Glass Mascot Orb (`PySide6`, 12 expressions, spring drag/edge-snap, Dark/Light glass).
  - Global hotkey (`Alt+Space`) + local `"Hey IMA"` wake word (`openWakeWord`).
  - Foreground window capture + optional drag-region crop + Privacy Guard + `F12` Kill Switch.
  - Minimal 3-layer Screen Q&A speech bubble + Dual-Channel local TTS (`kokoro-onnx`/`piper-tts`) + behind-the-orb History Drawer.
  - 3-Layer Local SQLite Memory (Hot Window + Visual Notes + Pins + FTS5).
  - Ask-Every-Time Safety Gate + Tier 1/2 tools (`paste_to_active_window` with HWND check, scoped `run_shell_command`, `open_url`) + Tier-3 denylist + Audit log.
  - Turnkey Colab Pro Gateway notebook (`ima_colab_gateway.ipynb` + `gateway_server.py` supporting L4 & A100 + `faster-whisper large-v3-turbo`).
- **Explicitly Deferred — v2 (Out of Scope for v1):**
  - Autonomous multi-step GUI mouse clicking / coordinate clicking ("Computer Use" loops).
  - Offline local-PC VLM inference mode & QLoRA fine-tuning pipeline in Colab.
  - Batch PDF datasheet ingestion / multi-gigabyte RAG vector database.
  - Huawei Band 9 / ESP32-S3 hardware notification relay bridge.

### 8.2 Antigravity `/swarm` Parallel Execution Map (After Spec & Plan Approval)

Because `D:\Project\IMA` cleanly separates UI, core safety/memory, audio, Colab backend, and QA into independent packages with clear Python interfaces, building v1 maps cleanly to **5 parallel `/swarm` workers** with zero write-file overlap:

| Swarm Worker | Workspace | Exclusive Write Scope | Owns |
| :--- | :--- | :--- | :--- |
| **`ui-glass`** | `share` | `ima/ui/*` | Mascot assets (reusing traced paths), spring physics, orb, minimal Q&A HUD, Safety Sheet, History Drawer, Tray UI |
| **`core-memory-safety`** | `share` | `ima/config.py`, `ima/main.py`, `ima/vision/*`, `ima/memory/*`, `ima/actions/*`, `ima/client/*` | Config, capture, privacy guard, 3-layer SQLite memory, 4-tier policy, HWND executor, `F12` kill switch, SSE client |
| **`audio-voice`** | `share` | `ima/audio/*` | `openWakeWord` wake detector, `sounddevice` VAD recorder, dual-channel speech filter, local TTS + barge-in |
| **`colab-gateway`** | `share` | `colab/*`, `pyproject.toml`, `.gitignore` | `FastAPI` gateway, `ima_colab_gateway.ipynb` (L4/A100 auto-profiles + tunnel), package manifest |
| **`qa-verifier`** | `inherit` | `tests/*` | Unit tests, `pytest-qt` UI tests, gateway smoke tests, end-to-end verification before branch merge |

> **Pre-Swarm Prerequisite:** `D:\Project\IMA` is currently a plain directory without a git repository. Before spawning `workspace:"share"` swarm workers, we will initialize git (`git init`) and commit `PSD.md` + `design/` as the clean baseline commit so every worker gets an isolated working tree and diffs can be verified cleanly before landing.
