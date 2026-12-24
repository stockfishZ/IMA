# Adapted from walidboulanouar/freefall (MIT License)
"""Screen ChangeGate: 96x60 grayscale thumbnail MAD diff with heartbeat refresh."""

from __future__ import annotations

import io
import time
from collections.abc import Callable

from PIL import Image, ImageChops, ImageStat

from ima.rust_bridge import rust_module

THUMB_SIZE: tuple[int, int] = (96, 60)


def thumbnail(img: Image.Image) -> Image.Image:
    """Convert ``img`` to a 96x60 grayscale thumbnail for fast MAD comparison."""
    return img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    """Mean absolute difference between two grayscale thumbnails (0..255; None -> 255.0)."""
    if a is None:
        return 255.0
    rs = rust_module()
    diff_fn = getattr(rs, "diff_score_gray", None) if rs is not None else None
    if diff_fn is not None and a.mode == "L" and b.mode == "L" and a.size == b.size:
        return float(diff_fn(a.tobytes(), b.tobytes()))
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


def _coerce_image(image: Image.Image | bytes) -> Image.Image:
    if isinstance(image, Image.Image):
        return image
    if isinstance(image, (bytes, bytearray, memoryview)):
        with Image.open(io.BytesIO(image)) as opened:
            opened.load()
            return opened.copy()
    raise TypeError(f"Expected PIL.Image.Image or image bytes, got {type(image).__name__}")


class ChangeGate:
    """Detect whether the screen changed meaningfully since the last kept turn.

    Compares 96x60 grayscale thumbnails using Mean Absolute Difference (MAD).
    Returns ``(changed, mad)`` where ``changed`` is True when ``mad >= threshold``
    or when ``heartbeat_s`` seconds have elapsed since the last kept frame.
    """

    def __init__(
        self,
        threshold: float = 1.5,
        heartbeat_s: float | None = 2.0,
        *,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = float(threshold)
        self.heartbeat_s = float(heartbeat_s) if heartbeat_s is not None else None
        self._clock = clock_fn
        self.last_thumb: Image.Image | None = None
        self.last_kept_t: float | None = None
        rs = rust_module()
        gate_cls = getattr(rs, "GrayChangeGate", None) if rs is not None else None
        self._rs = (
            gate_cls(threshold=self.threshold, heartbeat_s=self.heartbeat_s)
            if gate_cls is not None
            else None
        )

    def reset(self) -> None:
        """Clear stored thumbnail and heartbeat timestamp."""
        self.last_thumb = None
        self.last_kept_t = None
        if self._rs is not None:
            self._rs.reset()

    def check(self, image: Image.Image | bytes, t: float | None = None) -> tuple[bool, float]:
        """Evaluate ``image`` at monotonic time ``t`` and return ``(changed, mad)``."""
        now = float(self._clock()) if t is None else float(t)
        thumb = thumbnail(_coerce_image(image))
        if self._rs is not None:
            changed, mad = self._rs.check_gray(thumb.tobytes(), now)
            if changed:
                self.last_thumb = thumb
                self.last_kept_t = now
            return bool(changed), float(mad)
        mad = diff_score(self.last_thumb, thumb)

        pixel_changed = mad >= self.threshold
        heartbeat_due = (
            self.last_kept_t is None
            or (self.heartbeat_s is not None and (now - self.last_kept_t) >= self.heartbeat_s)
        )
        changed = pixel_changed or heartbeat_due
        if changed:
            self.last_thumb = thumb
            self.last_kept_t = now
        return changed, round(mad, 4)
