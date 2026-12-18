# Adapted from walidboulanouar/freefall (MIT License)
"""Screen ChangeGate: 96x60 grayscale thumbnail MAD diff with heartbeat refresh."""

from __future__ import annotations

import io
import time
from collections.abc import Callable

from PIL import Image, ImageChops, ImageStat

THUMB_SIZE: tuple[int, int] = (96, 60)


def thumbnail(img: Image.Image) -> Image.Image:
    """Convert ``img`` to a 96x60 grayscale thumbnail for fast MAD comparison."""
    return img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    """Mean absolute difference between two grayscale thumbnails (0..255; None -> 255.0)."""
    if a is None:
        return 255.0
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

    def reset(self) -> None:
        """Clear stored thumbnail and heartbeat timestamp."""
        self.last_thumb = None
        self.last_kept_t = None

    def check(self, image: Image.Image | bytes, t: float | None = None) -> tuple[bool, float]:
        """Evaluate ``image`` at monotonic time ``t`` and return ``(changed, mad)``."""
        now = float(self._clock()) if t is None else float(t)
        thumb = thumbnail(_coerce_image(image))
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
