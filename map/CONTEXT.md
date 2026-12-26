# How to Walk & Maintain This Map

**Ground-truth branch:** `main` (`origin/main`) or active release branch forked from latest `origin/main` (`v3.1.1`).

## Universe tags

- **live:** Active on `v3.1.1`. Read, edit, and cite directly.
- **leftover:** Still present, partially out of date. Code wins on any conflict.
- **ghost:** Historical or fallback-only. Do not implement new features against it.

## Known drift & traps (do not get misled)

- Follow [architecture.md](architecture.md) when adding features — never add new logic to compatibility shims (`ima/ui/guide_grammar.py`, `ima/ui/tray_settings.py`) or bloat `ima/main.py` / `ima/audio/tts.py`.
- `PSD.md` is a strictly historical v1.0 base with partial inline v2.0/v2.1 notes; it predates the Rust engine, floating obsidian/frosted UI, RoomEar VAD, `Strict`/`Balanced`/`Turbo` tiers, and Phase 0–3 desktop/shell/perception tools.
- Legacy code comments referencing `"Antigravity"` (`ima/ui/mascot_assets.py`, `ima/vision/guide_grammar.py`) or `"Colab-first"` are historical palette/migration artifacts — do **not** treat them as active styling or architecture mandates (see [AGENTS.md](../AGENTS.md)).
- `openwakeword` (`pyproject.toml:34`, `ima/audio/wake_word.py`) is a lazy fallback behind `sherpa_onnx` KWS despite older docstrings calling it primary.
- `chatterbox-tts` runs in an isolated worker venv (see `ima/audio/chatterbox_worker.py`), so it is intentionally commented in `pyproject.toml:35` instead of pinned in `[voice]`.
- `SECURITY_TIER_PRESETS["turbo"]` in `ima/config.py:81-85` matches `"balanced"`; real `turbo` behavior lives in `ima/actions/policy.py` (see `_evaluate_gui` and IDE/browser terminal split).

## End-of-task sync checklist

1. Update only the changed `path:line` citations, symbols, or test paths in the relevant card(s) and [effects/CONTEXT.md](effects/CONTEXT.md).
2. Update `verified_commit:` in each touched card (`<short-sha>` or `uncommitted`).
3. If cards were added or removed: `python -I map/_tools/index.py map/objects map/processes`.
4. Run `python -I map/_tools/links.py . --skip docs` from repo root.
5. Do not leave stale line citations behind after editing code.

## Maintenance rule

Keep each card compact (~20–40 lines). When a new feature area becomes large enough to need its own card, add it here and link it from root [AGENTS.md](../AGENTS.md).
