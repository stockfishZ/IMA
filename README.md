# IMA — Screen-Aware Voice Sidekick for Builders & Engineers

**IMA** is a fast, privacy-first Windows 11 desktop AI companion built for engineering, hardware design, and coding workflows. Summon it with `"Hey IMA"` or `Alt+Space`, and it sees your **focused window** (LTspice, KiCad, VS Code, datasheets, terminals), points right to the exact button or schematic part on screen, thinks out loud in a calm conversational voice, and keeps code, netlists, and actions inside a crisp floating Antigravity-style HUD.

```text
Windows 11 Desktop (PySide6 Orb/HUD · Guide Overlay · Privacy Shield · 3-Layer Memory)
   ├──▶ Voice In:  Sherpa-ONNX ("Hey IMA") / Alt+Space · VAD Noise Escape · Instant Local Commands (~1 ms)
   ├──▶ Brain:     Gemini Cloud  |  OpenAI-Compatible (Groq / OpenRouter / Ollama)  |  Colab GPU Gateway
   └──▶ Voice Out: Kyutai Pocket TTS (CPU) · Kokoro-82M (ONNX) · Edge TTS (Free Cloud) · Gemini TTS · SAPI
```

---

## Why IMA Feels Different

- **Pixel-Exact Guide Mode:** Ask *"Where is the component button?"* or *"Point out R1"* and IMA draws live screen callouts using Windows UIA/MSAA accessibility trees (`element_id`), tight normalized `box_2d` grounding, and 2× native `inspect_region` crop zoom.
- **Zero-GPU, Human-Sounding Voice Stack:** Switch voice engines and audition voices live from **Tray → Settings… → Preview** without restarting:
  - **Kyutai Pocket TTS (Default, CPU):** Streaming generative speech (~170–315 ms first-audio latency on CPU, 0% GPU, 0 API quota).
  - **Kokoro-82M (CPU ONNX):** Pre-warmed at startup with per-sentence emotional voice blending and breath pacing.
  - **Edge TTS (Free Cloud):** Unlimited free cloud neural voice when you want 0% local CPU/GPU load.
  - **Gemini TTS (Opt-In):** Native expressive PCM audio when explicitly selected (`gemini` provider).
  - **Instant `<20 ms` Barge-In:** Tap the orb, press `Esc`, or speak to cut audio mid-word.
- **Fast Local Escape Hatches:** Say *"stop"*, *"shut up"*, *"mute"*, *"copy"*, or *"new chat"* and `InstantCommandRouter` handles it locally in ~1 ms without burning a single LLM token.
- **Flexible AI Backends (Cloud, Local, or Colab GPU):** Run with a direct Gemini API key (`gemini-3.5-flash-lite`), any OpenAI-compatible server (Groq, OpenRouter, Ollama / `llama.cpp`), or your own Google Colab `L4`/`A100` gateway (`vLLM` + `faster-whisper`).
- **3-Layer Local Memory (`SQLite` + `FTS5`):**
  1. **Hot Window:** Last 8 text turns + raw images for only the latest 2 screenshots.
  2. **Visual Notes:** Older captures compress into ~60-token structured summaries while raw images stay archived locally.
  3. **Pinned Context + Full-Text Search:** Pin key schematics or docs across app switches and search prior sessions instantly.
- **Ask-Every-Time Safety:** Captures happen only on summon. Pasting text, running shell commands, writing files, or opening URLs blocks behind a native approval sheet until you press `Enter`. Privacy Shield blocks password managers, incognito windows, `.env` titles, and fail-closed egress + secret redaction protect your credentials. Press `F12` anytime as an instant hardware kill switch.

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

### 2. Configure Backend & Voice

Right-click the **IMA** icon in the Windows system tray and open **Settings…**:

- **AI Backend:** Choose **Auto**, **Gemini Cloud**, **OpenAI-Compatible** (Groq, OpenRouter, local Ollama), or **Colab Gateway**.
- **Voice Engine & Pocket Voice:** Pick `Auto (Pocket TTS → Kokoro)`, `Pocket TTS (CPU)`, `Kokoro (CPU)`, `Edge TTS (Free Cloud)`, `Gemini TTS`, or `Local Only`, pick a voice (`Alba`, `Marius`, `Javert`, `Jean`, `Fantine`, `Cosette`, `Eponine`, `Azelma`), and click **Preview** to hear it live.

### 3. Optional: Colab Pro GPU Gateway

If you prefer self-hosting a Vision-Language Model + `faster-whisper` on Colab instead of a cloud API key:

1. Open [`colab/ima_colab_gateway.ipynb`](colab/ima_colab_gateway.ipynb) in Google Colab (**L4** or **A100** GPU).
2. Run all cells — the gateway prints a Cloudflare/ngrok Tunnel URL and a fresh 256-bit Bearer token (plus optional Google Drive auto-sync).
3. Paste them in **Settings…** or let IMA auto-sync from Google Drive.

---

## Controls & Shortcuts

| Action / Shortcut | What it does |
| :--- | :--- |
| `"Hey IMA"` or `Alt+Space` | Summon IMA, capture the focused window (after Privacy Shield), and listen |
| Click orb (idle / speaking) | Summon IMA, or immediately interrupt speech (`<20 ms` barge-in) |
| `Enter` / `Esc` | Approve or cancel the active Safety Sheet action |
| `F12` | Global Kill Switch — aborts speech, streaming generation, and pending actions |
| Pin icon (HUD) | Pin the current screen note across app switches |
| Tray → **Settings…** | Live backend, Drive sync, voice engine/voice preview, theme, and privacy controls |

---

## Roadmap

- **DeepSeek API Compatibility:** First-class DeepSeek provider preset and routing cleanly integrated into **Settings…**.
- **Optional Local GPU Presets:** One-click Ollama / `llama-server` presets (`Qwen3-VL-4B` / `Qwen2.5-VL-7B`) for running fully offline on 6 GB+ laptop GPUs.

---

## Acknowledgments & Open-Source Inspiration

IMA builds upon and integrates several outstanding open-source projects — huge respect to their authors and maintainers:

- **[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)** *(MIT License)* — Inspired and provided the foundation for IMA's Guide Mode screen annotation overlay & grammar, ~1 ms instant local command fast-path, VAD background-noise escape, secret redaction & fail-closed egress policy, single-instance lock, turn latency telemetry clock, and visual change gating.
- **[kyutai-labs/pocket-tts](https://github.com/kyutai-labs/pocket-tts)** — Real-time, CPU-friendly generative streaming TTS behind IMA's default conversational voice.
- **[hexgrad/kokoro](https://github.com/hexgrad/kokoro)** & **[thewh1teagle/kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx)** *(Apache 2.0 / MIT)* — Ultra-lightweight 82M local neural voice model powering IMA's offline ONNX fallback.
- **[rany2/edge-tts](https://github.com/rany2/edge-tts)** — Zero-CPU free cloud neural voice option.
- **[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)** — Local offline keyword spotting for `"Hey IMA"` wake-word detection.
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
