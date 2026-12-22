# IMA Architecture Guide (`v3`)

Rules for where new code goes and how modules stay small, readable, and cycle-free. Every agent adding or refactoring code on `main` (`v3.x`) MUST follow this structure.

## 1. Layering & Dependency Direction

Keep imports flowing downward — **never** add upward or bidirectional package cycles:

```text
Leaf contracts:   ima/models.py, ima/config.py, ima/formatting.py
Pure leaves:      ima/security/, ima/memory/, ima/telemetry/
Subsystems:       ima/audio/, ima/client/, ima/vision/, ima/actions/
UI layer:         ima/ui/  (may import vision/actions/models/config; NOTHING imports from ima/ui/ except ima/main.py & ima/controller/)
Orchestration:    ima/controller/  (mixins & pure helpers composed by ImaController)
Entry facade:     ima/main.py  (wires ImaController, Qt lifecycle, entrypoint, re-exports for tests)
Rust engine:      rust/crates/{ima-core,ima-win32,ima-audio}/ (pure/OS Rust), rust/crates/ima-py/ (PyO3 `_ima_rust`), loaded via ima/rust_bridge.py
Remote server:    colab/  (standalone FastAPI gateway; HTTP/SSE boundary only)
```

- `ima/vision/guide_grammar.py` is the real home of Guide Mode schemas/parsing (zero Qt imports). Do **not** import from the `ima/ui/guide_grammar.py` compatibility shim in new code.
- `ima/ui/settings_presets.py`, `ima/ui/settings_dialog.py`, and `ima/ui/tray_controller.py` are the real homes for settings/tray code. Do **not** import from the `ima/ui/tray_settings.py` shim in new code.

## 2. Where New Code Goes

| Adding or changing | Put it here | Do NOT put it here |
|---|---|---|
| A new TTS backend | `ima/audio/tts_backends/` (`cloud.py`, `local_light.py`, `chatterbox.py`, or a new module) + factory & chain entry in `ima/audio/tts.py` | Do not bloat `ima/audio/tts.py` with backend internals |
| A new LLM / STT backend | `ima/client/<provider>_client.py` + routing in `ima/controller/backends_mixin.py` + preset in `ima/ui/settings_presets.py` | Do not put HTTP client logic inside `ima/main.py` |
| A new `ActionType` or safety rule | `ima/models.py` + `ima/actions/policy.py` + `ima/actions/executor.py` + tool schema in `ima/controller/tools.py` | Do not enforce safety only in prompts |
| A pure controller helper / loop-pruning rule | `ima/controller/prompt_helpers.py` | Do not drop pure helpers inside `ima/main.py` |
| Controller turn / grounding / action / settings logic | Matching mixin in `ima/controller/` (`turn_loop_mixin.py`, `grounding_mixin.py`, `actions_mixin.py`, `settings_mixin.py`, `backends_mixin.py`) | Do not grow `ima/main.py` directly |
| A new UI widget / settings section | Focused file under `ima/ui/` (split tabs/panels once a dialog nears 1,000 lines) | Do not import `ima/ui/*` from `vision/`, `actions/`, `audio/`, or `client/` |
| A new test | Mirror the subsystem under `tests/unit/` or `tests/ui/` | Do not merge unrelated features into one giant test file |

## 3. File Size Guardrails

- **Target:** `<= 800` lines per module (fits in one full agent read).
- **Split trigger:** if a change pushes a file past **~1,200 lines** with two distinct responsibilities, split along the seam instead of appending.
- Known remaining large files to watch (split only when actively changing them): `ima/actions/executor.py` (1,386), `ima/ui/settings_dialog.py` (1,356), `ima/controller/turn_loop_mixin.py` (1,296), `ima/ui/hud_window.py` (1,576), `ima/formatting.py` (1,519).

## 4. Compatibility Shims & Test Mock Rules

Existing tests monkeypatch specific facade attributes and capture specific logger names. Preserve both when moving code:

- **`ima/audio/tts.py` facade:** keep `_*_factory` functions, `KokoroBackend`, `_stream_pcm_chunks`, `_find_chatterbox_worker_python`, `_chatterbox_worker_script`, `importlib`, and `logger = logging.getLogger("ima.audio.tts")`. Submodules under `ima/audio/tts_backends/` resolve patchable attributes through `_tts_attr()` in `common.py` and log to `"ima.audio.tts"`.
- **`ima/main.py` facade:** keep `load_settings`, `SingleInstanceLock`, `exclude_window_from_capture`, `webbrowser`, `GeminiClient`, `_drive_sync_candidate_roots`, and re-exports used by tests. Mixins under `ima/controller/` resolve patchable attributes through `_main_attr()` in `prompt_helpers.py` and log to `"ima.main"`.
- **Shims (`ima/ui/guide_grammar.py`, `ima/ui/tray_settings.py`):** pure re-exports only — never add logic to a shim.

## 5. Change Workflow Checklist

1. Run the ground-truth branch check in [AGENTS.md](../AGENTS.md).
2. Check [effects/CONTEXT.md](effects/CONTEXT.md) for the exact files and targeted `pytest` suite.
3. Keep changes inside the module responsible for that seam (following Section 2).
4. Run targeted `pytest` (and full `pytest` for cross-cutting refactors).
5. Update only the affected citations in `map/`, rebuild `_index.md` if cards changed, and run `python -I map/_tools/links.py . --skip docs`.
