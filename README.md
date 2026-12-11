# IMA — private, screen-aware desktop companion

IMA is a Windows 11 desktop AI companion for electrical-engineering and coding work. Summon it, and it looks at your **focused window** (LTspice, DigiKey, VS Code, a datasheet…), listens to your question, answers out loud with a short summary, and keeps the full Markdown answer in a floating glass HUD.

All heavy lifting (vision-language model + speech-to-text) runs on **your Google AI Pro Colab GPU**; your laptop only runs the UI, wake word, privacy guard, memory and safety gate.

```text
Windows laptop (PySide6 orb, memory, safety) ──HTTPS + Bearer──▶ Colab GPU (FastAPI ▸ vLLM + faster-whisper)
```

Full design: [PSD.md](PSD.md) · Build plan: [docs/plans/2026-12-12-ima-v1-plan.md](docs/plans/2026-12-12-ima-v1-plan.md)

## Quickstart

### 1. Laptop (Windows 11, Python 3.11+)

```powershell
cd D:\Project\IMA
uv venv .venv --python 3.11
uv pip install -e ".[dev]"          # add ".[voice]" for openWakeWord + Kokoro/Piper TTS
.\.venv\Scripts\python.exe -m pytest   # optional: run the full test suite
```

Launch with `uv run ima` (or `.\.venv\Scripts\ima.exe`). Without the optional voice extras IMA falls back to the `Alt+Space` hotkey and Windows SAPI speech.

### 2. Colab Pro GPU gateway

1. Open [`colab/ima_colab_gateway.ipynb`](colab/ima_colab_gateway.ipynb) in Google Colab (upload it, or open it from your Drive/GitHub).
2. **Runtime ▸ Change runtime type ▸ GPU** — pick **L4** (daily driver) or **A100** (max brainpower).
3. **Runtime ▸ Run all.** The notebook auto-detects the GPU and installs/starts everything:

   | GPU | Default model | Context |
   | :--- | :--- | :--- |
   | L4 24 GB | `Qwen/Qwen2.5-VL-7B-Instruct` | 24k |
   | A100 40 GB | `Qwen/Qwen2.5-VL-32B-Instruct-AWQ` | 32k |
   | A100 80 GB | `Qwen/Qwen2.5-VL-32B-Instruct` | 24k |

   Want a different or abliterated checkpoint? Set the one-line `MODEL_ID = "user/some-vl-model"` in the Settings cell. Tunnel defaults to `cloudflared` (no account); switch to `ngrok` with your auth token if you prefer.
4. The last cell prints a **Tunnel URL** and a fresh **256-bit Bearer Token**.

### 3. Connect

Tray icon ▸ **Connect Colab** ▸ paste the URL and token (or set `IMA_GATEWAY_URL` / `IMA_GATEWAY_TOKEN`). The orb's cyan pip turns on when `/health` succeeds. IMA polls every 30 s and reminds you to disconnect after 20 idle minutes so Compute Units are not burned overnight — run the notebook's **Shutdown** cell when you are done.

## Using IMA

| Key / action | What it does |
| :--- | :--- |
| `Alt+Space` (or say "Hey IMA") | Summon: capture the focused window (after the privacy check) and start listening |
| Click / tap the orb | Same as summon; tap while it speaks to interrupt |
| `Enter` / `Esc` on a safety sheet | Approve / cancel the proposed action |
| `F12` | **Kill switch** — instantly cancels streaming, speech, running commands and pending approvals |
| Pin icon | Keep the current screen as a pinned note across app switches |

Ask things like *"What does bumping R2 to 47k do to the cutoff?"* in LTspice, then click **Paste into LTspice →** to drop the suggested `.param R2=47k` in.

## 3-layer memory (local SQLite, `data/ima.db`)

Long multi-app sessions stay within a ~3k–8k-token prompt instead of exhausting GPU VRAM:

1. **Hot window** — the last 8 turns plus raw images for only the latest 2 screenshots.
2. **Visual Notes** — older screenshots are compressed to ~60-token summaries (app, window, part values); the raw image stays archived on disk.
3. **Pins + FTS5** — pinned screens are injected at the top of the prompt and survive restarts; full-text search covers the whole history.

## Safety: Ask Every Time

The model never executes anything. Every side effect goes through deterministic local Python, not model self-policing.

- **Read on summon only.** Capture happens when you call IMA, never in the background.
- **Every write/act asks first.** Pasting text, running a shell command, opening a URL or copying to the clipboard blocks behind a sheet showing the exact target window and payload until you press `Enter`. `Esc` cancels.
- **Wrong-window protection.** Before a paste, IMA re-verifies the target window handle and process, aborts if it changed, and restores your previous clipboard.
- **Hard blocks (cannot be approved).** Elevated shells, `C:\Windows\`, registry writes, disk tools, `.ssh`, browser credential stores, `.env`, recursive deletes outside allowlisted roots, and pipe-to-shell downloads.
- **Privacy Shield.** Password managers, UAC prompts, private/incognito windows and titles like `.env` or `password` are never captured; nothing leaves your laptop.
- **Audit log.** Every proposal, approval, block and result is written to SQLite and `data/logs/audit.jsonl`.
- **Authenticated transport.** The gateway demands `Authorization: Bearer <token>` on every endpoint (constant-time comparison); the token is new each Colab session. Use HTTPS tunnels only (plain HTTP is accepted solely for `127.0.0.1` dev).

## Gateway API

| Endpoint | Purpose |
| :--- | :--- |
| `GET /health` | `{status, gpu, vram_free_mb, vlm_model, stt_model, context_limit}` |
| `POST /v1/audio/transcriptions` | Multipart 16 kHz mono WAV (`file`, `language`, `prompt`) → `{text, duration_ms}` via `faster-whisper large-v3-turbo` |
| `POST /v1/chat/completions` | OpenAI-compatible multimodal chat, streaming SSE or JSON, proxied to vLLM/Ollama |

Smoke-test the gateway locally (no GPU needed):

```powershell
.\.venv\Scripts\python.exe -m pytest colab/test_gateway.py -v
```

To point the gateway at Ollama instead of vLLM, start it with `--vlm-base-url http://127.0.0.1:11434/v1 --vlm-model <ollama-model>`.

## Project layout

```text
ima/        desktop client (ui, audio, vision, memory, actions, client)
colab/      gateway_server.py, ima_colab_gateway.ipynb, test_gateway.py
tests/      unit + UI tests
design/     approved visual design assets
data/       local runtime store (gitignored)
```
