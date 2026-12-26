# IMA System Map

Citation-only map and architecture contract for the `v3.1.1` codebase. The code in `ima/`, `rust/`, `colab/`, and `tests/` is always the source of truth.

## Start here

| File | Purpose |
|---|---|
| [architecture.md](architecture.md) | Binding rules for where new code goes, layering, file sizes, and shims |
| [CONTEXT.md](CONTEXT.md) | Ground-truth branch rule, universe tags, known doc drift, end-of-task sync |
| [effects/CONTEXT.md](effects/CONTEXT.md) | First-order change-impact table + targeted `pytest` files |
| [objects/_index.md](objects/_index.md) | Generated index of core noun cards |
| [processes/_index.md](processes/_index.md) | Generated index of core runtime loops |

## Rules

- Do not copy behavior essays into cards; cite `path:line`.
- Never hand-edit `_index.md` files — rebuild with `python -I map/_tools/index.py map/objects map/processes`.
- Verify links from repo root with `python -I map/_tools/links.py . --skip docs`.
