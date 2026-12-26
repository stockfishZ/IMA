"""Single-owner continuous 16 kHz mono PCM16 microphone hub.

Opens at most one PortAudio input stream (via ``sounddevice.InputStream``),
feeds a thread-safe :class:`SharedMicRingBuffer` (Rust-backed with pure-Python
fallback), and fans out ``(pcm16_bytes, rms)`` frames to named subscribers
with strict per-subscriber exception isolation.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

import numpy as np

from ima.audio.recorder import (
    DEFAULT_SAMPLE_RATE,
    SharedMicRingBuffer,
    resolve_input_device,
    rms_level,
)
from ima.rust_bridge import rust_module

log = logging.getLogger(__name__)

MicSubscriber = Callable[[bytes, float], None]


def _rms_from_pcm16_bytes(pcm16_bytes: bytes) -> float:
    """Compute normalized RMS [0.0, 1.0] from little-endian int16 PCM bytes."""
    if len(pcm16_bytes) < 2:
        return 0.0
    rs = rust_module()
    if rs is not None:
        fn_bytes = getattr(rs, "rms_level_i16_bytes", None)
        if callable(fn_bytes):
            return max(0.0, min(1.0, float(fn_bytes(pcm16_bytes))))
    arr = np.frombuffer(pcm16_bytes, dtype="<i2")
    return max(0.0, min(1.0, float(rms_level(arr))))


class MicHub:
    """Single-owner continuous 16 kHz mono PCM16 mic hub with pub/sub fan-out."""

    def __init__(
        self,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        blocksize: int = 512,
        shared_ring: SharedMicRingBuffer | None = None,
        device: str | int | None = None,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.blocksize = max(1, int(blocksize))
        self.shared_ring: SharedMicRingBuffer = (
            shared_ring
            if shared_ring is not None
            else SharedMicRingBuffer(self.sample_rate * 2, sample_rate=self.sample_rate)
        )
        self.device: int | None = (
            resolve_input_device(device) if device not in (None, "") else None
        )
        self._stream_lock = threading.Lock()
        self._sub_lock = threading.Lock()
        self._subscribers: dict[str, MicSubscriber] = {}
        self._stream: Any | None = None
        self._running: bool = False
        self.last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def subscriber_count(self) -> int:
        with self._sub_lock:
            return len(self._subscribers)

    def start(self) -> bool:
        """Open and start the single PortAudio input stream. Returns False if unavailable."""
        with self._stream_lock:
            if self._running and self._stream is not None:
                return True
            self.last_error = None
            try:
                import sounddevice as sd
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("MicHub sounddevice unavailable: %s", self.last_error)
                self._running = False
                self._stream = None
                return False

            kwargs: dict[str, Any] = {
                "samplerate": self.sample_rate,
                "channels": 1,
                "dtype": "int16",
                "blocksize": self.blocksize,
                "callback": self._sd_callback,
            }
            if self.device is not None:
                kwargs["device"] = self.device

            stream: Any | None = None
            try:
                stream = sd.InputStream(**kwargs)
                stream.start()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("MicHub failed to start PortAudio stream: %s", self.last_error)
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                self._stream = None
                self._running = False
                return False

            self._stream = stream
            self._running = True
            return True

    def stop(self) -> None:
        """Stop and close the PortAudio stream safely (idempotent)."""
        with self._stream_lock:
            stream = self._stream
            self._stream = None
            self._running = False
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def subscribe(self, name: str, callback: MicSubscriber) -> None:
        """Register or replace a named subscriber receiving ``(pcm16_bytes, rms)``."""
        key = str(name or "").strip()
        if not key:
            raise ValueError("Subscriber name must be a non-empty string")
        if not callable(callback):
            raise TypeError("Subscriber callback must be callable")
        with self._sub_lock:
            self._subscribers[key] = callback

    def unsubscribe(self, name: str) -> None:
        """Remove a named subscriber if present."""
        with self._sub_lock:
            self._subscribers.pop(str(name or "").strip(), None)

    def feed_pcm16(self, pcm16_bytes: bytes | bytearray | memoryview | np.ndarray) -> None:
        """Push raw little-endian PCM16 bytes into the ring buffer and fan out to subscribers.

        Thread-safe and isolates subscriber exceptions so one misbehaving consumer
        cannot starve other listeners or crash the PortAudio callback thread.
        """
        if isinstance(pcm16_bytes, np.ndarray):
            arr = np.ascontiguousarray(pcm16_bytes, dtype="<i2")
            if arr.ndim > 1:
                arr = np.ascontiguousarray(arr[:, 0], dtype="<i2")
            raw = arr.tobytes()
        else:
            raw = bytes(pcm16_bytes)

        even = (len(raw) // 2) * 2
        if even <= 0:
            return
        if even != len(raw):
            raw = raw[:even]

        self.shared_ring.push_bytes(raw)
        rms = _rms_from_pcm16_bytes(raw)

        with self._sub_lock:
            subs = list(self._subscribers.items())

        for sub_name, cb in subs:
            try:
                cb(raw, rms)
            except Exception:
                log.exception("MicHub subscriber %r raised during frame delivery", sub_name)

    def get_pre_roll_pcm16(self, clear: bool = False, *, ms: int | None = None) -> bytes:
        """Return buffered little-endian PCM16 bytes from the shared ring buffer."""
        if ms is not None:
            arr = (
                self.shared_ring.drain_last_ms(ms)
                if clear
                else self.shared_ring.snapshot_last_ms(ms)
            )
        else:
            arr = self.shared_ring.snapshot_all()
            if clear:
                self.shared_ring.clear()
        if arr.size == 0:
            return b""
        return arr.astype("<i2", copy=False).tobytes()

    def _sd_callback(self, indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
        try:
            self.feed_pcm16(indata)
        except Exception:
            log.exception("MicHub PortAudio callback error")


__all__ = ["MicHub", "MicSubscriber"]
