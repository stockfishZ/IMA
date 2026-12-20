"""Gateway health poller, CCU session timer, and 20-minute idle nudge (PSD 6.3)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from ima.client.gateway_client import (
    GatewayAuthError,
    GatewayError,
    GatewayUnavailableError,
)
from ima.config import ImaSettings
from ima.models import GatewayHealth

logger = logging.getLogger(__name__)


@runtime_checkable
class HealthCheckClient(Protocol):
    """Minimal protocol satisfied by GatewayClient, GeminiClient, and test doubles."""

    async def check_health(self) -> GatewayHealth: ...


def _format_health_error(exc: GatewayError, *, is_cloud: bool = False) -> tuple[str, int | None]:
    """Turn a raw gateway exception into an actionable short status message and HTTP code."""
    if isinstance(exc, GatewayAuthError):
        if is_cloud:
            return ("Invalid API key (HTTP 401/403) — check your API key in Settings", 401)
        return ("Invalid Bearer token (HTTP 401/403) — click Sync Now or check Colab Cell 8", 401)
    if isinstance(exc, GatewayUnavailableError):
        code = exc.status_code
        if code in (530, 502, 503, 504):
            if is_cloud:
                return (f"Cloud API error (HTTP {code}) — try again shortly", code)
            return (f"Colab tunnel expired (HTTP {code}) — press Ctrl+F9 (Run all) in Colab", code)
        if exc.kind == "timeout":
            if is_cloud:
                return ("Cloud API timed out — check internet or try again", code)
            return ("Health check timed out — Colab may still be starting up", code)
        if exc.kind == "unreachable":
            if is_cloud:
                return ("Cloud API unreachable — check internet, URL, and API key", code)
            return ("Colab tunnel unreachable — check internet or press Ctrl+F9 in Colab", code)
        return (str(exc), code)
    return (str(exc), None)


class SessionMonitor:
    """Tracks Colab gateway health, active session uptime, and idle CCU warnings."""

    def __init__(
        self,
        client: HealthCheckClient | None,
        settings: ImaSettings,
        *,
        clock: Callable[[], float] | None = None,
        on_health: Callable[[bool, GatewayHealth | None], None] | None = None,
        on_idle_warning: Callable[[int], None] | None = None,
        poll_interval_override: float | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._clock = clock or time.monotonic
        self._on_health = on_health
        self._on_idle_warning = on_idle_warning
        self._poll_interval = (
            poll_interval_override if poll_interval_override is not None else float(settings.health_poll_seconds)
        )

        self._session_start: float | None = None
        self._last_activity: float | None = None
        self._idle_warned = False
        self._task: asyncio.Task[None] | None = None
        self.connected = False
        self.last_health: GatewayHealth | None = None
        self.last_error: str = ""
        self.last_error_code: int | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def set_client(self, client: HealthCheckClient | None) -> None:
        """Update the backend client reference cleanly without resetting an active loop."""
        self._client = client
        self.last_health = None
        self.last_error = ""
        self.last_error_code = None
        self._idle_warned = False
        if client is None:
            self.connected = False
            self._session_start = None
            self._last_activity = None

    def begin_session(self) -> None:
        now = self._clock()
        self._session_start = now
        self._last_activity = now
        self._idle_warned = False

    def record_activity(self) -> None:
        self._last_activity = self._clock()
        self._idle_warned = False

    def uptime_seconds(self) -> int:
        if self._session_start is None:
            return 0
        return max(0, int(self._clock() - self._session_start))

    def uptime_hhmm(self) -> str:
        secs = self.uptime_seconds()
        hours = secs // 3600
        minutes = (secs % 3600) // 60
        return f"{hours:02d}:{minutes:02d}"

    def _is_cloud_direct_backend(self) -> bool:
        """Return True when connected to (or configured with) a direct cloud API that uses no Colab CCUs."""
        if self.last_health is not None:
            return "cloud" in (self.last_health.gpu or "").lower()
        if self._client is not None:
            if getattr(self._client, "api_mode", None) in ("openai_compatible", "opencode_cli"):
                return True
            if type(self._client).__name__ in ("GeminiClient", "OpenCodeClient"):
                return True
        return False

    def check_idle(self) -> bool:
        """Return True and notify once when idle time reaches ``idle_ccu_warning_minutes``."""
        if self._last_activity is None or self._idle_warned:
            return False
        if self._is_cloud_direct_backend():
            return False
        threshold_mins = self._settings.idle_ccu_warning_minutes
        if self._clock() - self._last_activity >= threshold_mins * 60:
            self._idle_warned = True
            if self._on_idle_warning is not None:
                self._on_idle_warning(threshold_mins)
            return True
        return False

    async def poll_once(self) -> bool:
        if self._client is None:
            self.connected = False
            self.last_health = None
            self.last_error = "Gateway not configured — open Settings or run Colab Cell 8"
            self.last_error_code = None
            if self._on_health is not None:
                self._on_health(False, None)
            return False
        try:
            health = await self._client.check_health()
        except GatewayError as exc:
            self.connected = False
            self.last_health = None
            self.last_error, self.last_error_code = _format_health_error(
                exc, is_cloud=self._is_cloud_direct_backend()
            )
            if self._on_health is not None:
                self._on_health(False, None)
            return False

        self.connected = True
        self.last_health = health
        self.last_error = ""
        self.last_error_code = None
        if self._session_start is None:
            self.begin_session()
        if self._on_health is not None:
            self._on_health(True, health)
        return True

    def start(self) -> None:
        if self.running:
            return
        self._task = asyncio.create_task(self._loop(), name="ima-session-monitor")

    def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    await self.poll_once()
                    self.check_idle()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("SessionMonitor poll iteration failed: %s", exc)
                sleep_s = (
                    self._poll_interval
                    if self.connected or self._client is None
                    else min(self._poll_interval, 8.0)
                )
                await asyncio.sleep(sleep_s)
        except asyncio.CancelledError:
            return
