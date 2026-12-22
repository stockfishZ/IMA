"""Optional loader for the native Rust core engine (`_ima_rust`).

Set ``IMA_DISABLE_RUST=1`` to force pure-Python execution for parity checks or debugging.
"""

from __future__ import annotations

import os
from types import ModuleType
from typing import Any

_DISABLED = os.environ.get("IMA_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes")

RUST: ModuleType | None = None
if not _DISABLED:
    try:
        import _ima_rust as _mod  # type: ignore[import-not-found]

        RUST = _mod
    except ImportError:
        RUST = None


def rust_module() -> Any | None:
    """Return the loaded `_ima_rust` extension module, or ``None`` when unavailable/disabled."""
    if os.environ.get("IMA_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes"):
        return None
    return RUST


def using_rust() -> bool:
    """True when the native Rust core engine is loaded and enabled."""
    return rust_module() is not None
