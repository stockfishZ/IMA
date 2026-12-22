# IMA

Windows 11 screen-aware voice AI companion (`PySide6` + `qasync`, optional FastAPI Colab gateway).
**Dedicated ground-truth branch:** `v2.1` (tracking `origin/v2.1`). Test command: `pytest`.

## 1. Pre-flight check (mandatory before reading or editing)

1. Run `git branch --show-current; git rev-parse --short HEAD` (and `git fetch origin` when network is available).
2. Confirm you are on `v2.1` (or a branch explicitly forked from the latest `origin/v2.1`).
3. If on any other branch (e.g. `main` / `v1.1.0`) or behind `origin/v2.1`, **STOP and tell the user** before reading code or editing. Do not work against older branches unless explicitly asked.

## 2. Where things live

| Path | Universe | Role |
|---|---|---|
| `ima/` | live | Desktop app (`actions`, `audio`, `client`, `memory`, `security`, `telemetry`, `ui`, `vision`, `formatting.py`) |
| `colab/` | live | Standalone FastAPI GPU gateway (`gateway_server.py`, notebook, `test_gateway.py`) |
| `tests/` | live | `unit/` + `ui/` test suites (`conftest.py`) |
| `map/` | live | Citation-only system map (navigation & change-impact index) |
| `design/assets/` | live | Icons, wallpaper, mascot & cursor SVGs |
| `README.md` | live (minor drift) | User quickstart (see [map/CONTEXT.md](map/CONTEXT.md)) |
| `CHANGELOG.md` | live (lags HEAD) | Release notes; stops at `2.1.0` (2026-12-20) |
| `PSD.md` | leftover | v1.0 spec with inline v2.0/v2.1 notes; code wins |
| `docs/plans/` | ghost | Historical v1 plan & Rust blueprint; do not implement against |

## 3. Route by task

| Task | Open first |
|---|---|
| Map rules, known doc drift, sync checklist | [map/CONTEXT.md](map/CONTEXT.md) |
| What an edit hits & which pytest files to run | [map/effects/CONTEXT.md](map/effects/CONTEXT.md) |
| Enums, `ImaSettings`, `SecurityTier`, API key presets | [map/objects/contracts.md](map/objects/contracts.md) |
| TTS, Chatterbox, local STT (`sherpa-onnx`), wake word | [map/objects/tts-audio.md](map/objects/tts-audio.md) |
| LLM / STT backends (`opencode_cli`, `gemini`, `gateway`) | [map/objects/backends.md](map/objects/backends.md) |
| Guide Mode overlays, UIA tree, 2x crop grounding | [map/objects/guide-grounding.md](map/objects/guide-grounding.md) |
| Loop pruning, prefix stability, unchanged-skip, usage telemetry | [map/objects/token-efficiency.md](map/objects/token-efficiency.md) |
| Main turn loop (`ImaController`) | [map/processes/turn-loop.md](map/processes/turn-loop.md) |
| Policy tiers, `acting_lock`, takeover, Win32 hands, executor | [map/processes/hands-and-safety.md](map/processes/hands-and-safety.md) |

## 4. End-of-task sync (mandatory before finishing)

Whenever you change code, config, tests, or file layout on `v2.1`:
1. Update **only** the affected citations, line numbers, or test entries in `map/` (no prose essays).
2. Update `verified_commit:` in each touched card (`<short-sha>` or `uncommitted`).
3. If you added or removed a card, run `python -I map/_tools/index.py map/objects map/processes`.
4. Run `python -I map/_tools/links.py . --skip docs` (from repo root) and fix any broken link.
5. Note which `map/` files you updated in your final reply.
