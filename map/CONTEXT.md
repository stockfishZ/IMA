# How to Walk & Maintain This Map

**Ground-truth branch:** `v2.1` (`origin/v2.1`). Baseline verified commit: `229250f`.

## Universe tags

- **live:** Active on `v2.1`. Read, edit, and cite directly.
- **leftover:** Still present, partially out of date. Code wins on any conflict.
- **ghost:** Historical or fallback-only. Do not implement new features against it.

## Known drift & traps (do not get misled)

- `ima/main.py` is **5,784 lines** (and 12 `ima/` files exceed 1,000 lines). Read only cited line ranges, not whole files.
- `README.md:160` still lists DeepSeek API compatibility under Roadmap, though the preset is live in `ima/ui/tray_settings.py:102-112` and `ima/config.py:57`.
- `CHANGELOG.md` stops at `## [2.1.0] - 2026-12-20` (missing token-efficiency changes from `229250f`).
- `PSD.md` is a v1.0 base with partial inline v2.0/v2.1 notes; it omits `chatterbox`, `opencode`, `pocket-tts`, `edge-tts`, DeepSeek preset, and security tiers.
- `pyproject.toml:28-32` (`[voice]` extras) lists `openwakeword>=0.6`, `kokoro-onnx>=0.4`, `piper-tts>=1.2`, omitting `sherpa-onnx`, `edge-tts`, `pocket-tts`, `chatterbox`.
- `openwakeword` in `ima/audio/wake_word.py` is a lazy fallback behind `sherpa_onnx` KWS despite docstrings calling it primary.
- `SECURITY_TIER_PRESETS["turbo"]` in `ima/config.py:77-86` matches `"balanced"`; real `turbo` behavior lives in `ima/actions/policy.py:998-1038`.

## End-of-task sync checklist

1. Update only the changed `path:line` citations, symbols, or test paths in the relevant card(s) and [effects/CONTEXT.md](effects/CONTEXT.md).
2. Update `verified_commit:` in each touched card (`<short-sha>` or `uncommitted`).
3. If cards were added or removed: `python -I map/_tools/index.py map/objects map/processes`.
4. Run `python -I map/_tools/links.py . --skip docs` from repo root.
5. Do not leave stale line citations behind after editing code.

## Maintenance rule

Keep each card compact (~20–40 lines). When a new feature area becomes large enough to need its own card, add it here and link it from root [AGENTS.md](../AGENTS.md).
