# IMA

Privacy-first Windows 11 **voice computer operator** (`PySide6` + `qasync` + native Rust engine `_ima_rust`, optional FastAPI Colab gateway).
**Dedicated ground-truth branch:** `main` (tracking `origin/main`) or an active release branch explicitly forked from latest `origin/main` (currently `v3.1.1`). Test commands: `pytest`, `cargo test -p ima-core -p ima-win32 -p ima-audio` (in `rust/`).

## 0. Product direction (read before designing or styling)

- **Core goal:** Make IMA a fast, privacy-first, **Skydive-class voice computer operator on Windows 11** with two standout modes — **Work Mode** (autonomous multi-step desktop operator) and **Guide Mode** (non-destructive visual pointing/teaching overlays) — plus **Buddy Mode** for natural voice chat.
- **Safety model:** Keep IMA's deterministic 3-tier `Strict` / `Balanced` / `Turbo` policy (`ActionPolicy`, `SafetySheet`, `TakeoverMonitor`, `ActingLock`, Privacy Shield). Do **not** regress to v1 "Ask-Every-Time-only" copy or prompts.
- **UI & visual design:** Use IMA's current floating obsidian/frosted glass pill, orb, aura, Geist fonts, and 2-pane Settings (`ima/ui/`). Do **not** follow legacy v1/v2 "Antigravity styling", "Apple Liquid Glass", or purple magnifying-glass specs from `PSD.md` or old code comments.
- **Scope guard:** Keep file/shell tools (`patch_file`, `grep_files`, `PersistentPowerShellSession`) as quiet under-the-hood shortcuts for desktop tasks and keep Colab/EE apps working, without marketing IMA as Colab-first, EE-only, or an IDE coding agent.

## 1. Pre-flight check (mandatory before reading or editing)

1. Run `git branch --show-current; git rev-parse --short HEAD` (and `git fetch origin` when network is available).
2. Confirm you are on `main` or an active release branch explicitly forked from the latest `origin/main` (e.g. `v3.1.1`).
3. If on any legacy branch (e.g. `v2` / `v2.1` / `v2.1.1`) or behind `origin/main`, **STOP and tell the user** before reading code or editing. Do not work against older branches unless explicitly asked.

## 2. Where things live

| Path | Universe | Role |
|---|---|---|
| `ima/` | live | Desktop operator (`actions`, `audio`, `client`, `controller`, `memory`, `security`, `telemetry`, `ui`, `vision`, `formatting.py`, `rust_bridge.py`) |
| `rust/` | live | Native Rust background engine (`ima-core`, `ima-win32`, `ima-audio`, `ima-py` → `_ima_rust`) |
| `colab/` | live | Optional standalone FastAPI GPU gateway (`gateway_server.py`, notebook, `test_gateway.py`) |
| `tests/` | live | `unit/` + `ui/` test suites (`conftest.py`) |
| `map/` | live | Citation-only system map & binding architecture guide |
| `design/` | live | App icons, wallpaper, mascot & cursor SVGs (`assets/`), Geist fonts (`fonts/`) |
| `README.md` | live | User quickstart & current positioning (see [map/CONTEXT.md](map/CONTEXT.md)) |
| `CHANGELOG.md` | live | Release notes through `3.1.1` |
| `PSD.md` | leftover | Historical v1.0 spec with inline v2.0/v2.1 notes; code wins — do not treat as active requirements |
| `docs/plans/` | ghost | Historical v1 plan & Rust blueprint; do not implement against |

## 3. Route by task

| Task | Open first |
|---|---|
| Where new code goes, layering, file sizes, shim rules | [map/architecture.md](map/architecture.md) |
| Map rules, known doc drift, sync checklist | [map/CONTEXT.md](map/CONTEXT.md) |
| What an edit hits & which pytest files to run | [map/effects/CONTEXT.md](map/effects/CONTEXT.md) |
| Enums, `ImaSettings`, `SecurityTier`, API key presets | [map/objects/contracts.md](map/objects/contracts.md) |
| TTS backends, Chatterbox, local STT (`sherpa-onnx`), wake word | [map/objects/tts-audio.md](map/objects/tts-audio.md) |
| LLM / STT backends (`gemini`, `gateway`, OpenAI-compatible) | [map/objects/backends.md](map/objects/backends.md) |
| Guide Mode grammar, overlays, UIA tree, 2x crop grounding | [map/objects/guide-grounding.md](map/objects/guide-grounding.md) |
| Loop pruning, prefix stability, unchanged-skip, usage telemetry | [map/objects/token-efficiency.md](map/objects/token-efficiency.md) |
| Main turn loop (`ima/controller/` + `ImaController`) | [map/processes/turn-loop.md](map/processes/turn-loop.md) |
| Policy tiers, `acting_lock`, takeover, Win32 hands, executor | [map/processes/hands-and-safety.md](map/processes/hands-and-safety.md) |

## 4. End-of-task sync (mandatory before finishing)

Whenever you change code, config, tests, or file layout on `main`:
1. Follow [map/architecture.md](map/architecture.md) for where code belongs (do not re-bloat `ima/main.py`, `ima/audio/tts.py`, or shims).
2. Update **only** the affected citations, line numbers, or test entries in `map/` (no prose essays).
3. Update `verified_commit:` in each touched card (`<short-sha>` or `uncommitted`).
4. If you added or removed a card, run `python -I map/_tools/index.py map/objects map/processes`.
5. Run `python -I map/_tools/links.py . --skip docs` (from repo root) and fix any broken link.
6. Note which `map/` files you updated in your final reply.
