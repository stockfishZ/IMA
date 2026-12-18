"""Shared pytest fixtures for deterministic IMA unit and UI test runs."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_cloud_api_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent host GEMINI_API_KEY / GOOGLE_API_KEY env vars from altering unrelated unit tests."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
