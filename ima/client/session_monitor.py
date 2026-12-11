"""Gateway health poller, CCU session timer, and 20-minute idle nudge (PSD 6.3)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from ima.client.gateway_client import GatewayClient, GatewayError
from ima.config import ImaSettings
from ima.models import GatewayHealth


class SessionMonitor:
    """Tracks Colab gateway health, active session uptime, and idle CCU warnings."""

    def __init__(
        self,
        client: GatewayClient | None,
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

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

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

    def check_idle(self) -> bool:
        """Return True and notify once when idle time reaches ``idle_ccu_warning_minutes``."""
        if self._last_activity is None or self._idle_warned:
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
            if self._on_health is not None:
                self._on_health(False, None)
            return False
        try:
            health = await self._client.check_health()
        except GatewayError:
            self.connected = False
            self.last_health = None
            if self._on_health is not None:
                self._on_health(False, None)
            return False

        self.connected = True
        self.last_health = health
        if self._on_health is not None:
            self._on_health(True, health)
        return True

    def start(self) -> None:
        if self.running:
            return
        if self._session_start is None:
            self.begin_session()
        self._task = asyncio.create_task(self._loop(), name="ima-session-monitor")

    def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    async def _loop(self) -> None:
        try:
            while True:
                await self.poll_once()
                self.check_idle()
                await asyncio.sleep(self._poll_interval)
        except asyncio.CancelledError:
            return
