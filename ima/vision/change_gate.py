# Adapted from walidboulanouar/freefall (MIT License)
"""Screen ChangeGate: 96x60 grayscale thumbnail MAD diff with heartbeat refresh."""

from __future__ import annotations

import io
import time
from collections.abc import Callable

from PIL import Image, ImageChops, ImageStat

from ima.rust_bridge import rust_module

THUMB_SIZE: tuple[int, int] = (96, 60)

__all__ = [
    "THUMB_SIZE",
    "ChangeGate",
    "ChangeGateResult",
    "compute_roi_mad",
    "diff_score",
    "thumbnail",
]


class ChangeGateResult(tuple):
    """Backwards-compatible 2-tuple ``(changed, mad)`` exposing ``pixel_changed`` and ``heartbeat_due``."""

    changed: bool
    mad: float
    pixel_changed: bool
    heartbeat_due: bool

    def __new__(
        cls,
        changed: bool,
        mad: float,
        *,
        pixel_changed: bool,
        heartbeat_due: bool,
    ) -> ChangeGateResult:
        c = bool(changed)
        m = float(mad)
        inst = super().__new__(cls, (c, m))
        inst.changed = c
        inst.mad = m
        inst.pixel_changed = bool(pixel_changed)
        inst.heartbeat_due = bool(heartbeat_due)
        return inst

    def __repr__(self) -> str:
        return (
            f"ChangeGateResult(changed={self.changed!r}, mad={self.mad!r}, "
            f"pixel_changed={self.pixel_changed!r}, heartbeat_due={self.heartbeat_due!r})"
        )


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


def compute_roi_mad(
    img_a: Image.Image | bytes | None,
    img_b: Image.Image | bytes | None,
    center_xy: tuple[int | float, int | float],
    radius_px: int = 100,
) -> float:
    """Compute local grayscale MAD in a ``(2*radius_px)x(2*radius_px)`` ROI around ``center_xy``."""
    if img_a is None or img_b is None:
        return 255.0
    im_a = _coerce_image(img_a)
    im_b = _coerce_image(img_b)
    w = min(im_a.width, im_b.width)
    h = min(im_a.height, im_b.height)
    if w <= 0 or h <= 0:
        return 0.0
    r = max(1, int(radius_px))
    cx = max(0, min(w - 1, int(round(float(center_xy[0])))))
    cy = max(0, min(h - 1, int(round(float(center_xy[1])))))
    x0 = max(0, cx - r)
    y0 = max(0, cy - r)
    x1 = min(w, cx + r)
    y1 = min(h, cy + r)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    crop_a = im_a.crop((x0, y0, x1, y1)).convert("L")
    crop_b = im_b.crop((x0, y0, x1, y1)).convert("L")
    return round(diff_score(crop_a, crop_b), 4)


class ChangeGate:
    """Detect whether the screen changed meaningfully since the last kept turn.

    Compares 96x60 grayscale thumbnails using Mean Absolute Difference (MAD).
    Returns a :class:`ChangeGateResult` 2-tuple ``(changed, mad)`` where
    ``pixel_changed`` reflects real pixel delta (``mad >= threshold`` or first frame)
    and ``heartbeat_due`` reflects periodic refresh independently of ``pixel_changed``.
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
        self.last_pixel_changed: bool = False
        self.last_heartbeat_due: bool = False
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
        self.last_pixel_changed = False
        self.last_heartbeat_due = False
        if self._rs is not None:
            self._rs.reset()

    def check(self, image: Image.Image | bytes, t: float | None = None) -> ChangeGateResult:
        """Evaluate ``image`` at monotonic time ``t`` and return :class:`ChangeGateResult`."""
        now = float(self._clock()) if t is None else float(t)
        thumb = thumbnail(_coerce_image(image))
        is_first = self.last_thumb is None
        heartbeat_due = (
            self.last_kept_t is None
            or (self.heartbeat_s is not None and (now - self.last_kept_t) >= self.heartbeat_s)
        )
        if self._rs is not None:
            changed, mad = self._rs.check_gray(thumb.tobytes(), now)
            mad_rounded = round(float(mad), 4)
            pixel_changed = is_first or (mad_rounded >= self.threshold)
            changed_bool = bool(changed)
            self.last_pixel_changed = pixel_changed
            self.last_heartbeat_due = heartbeat_due
            if changed_bool:
                self.last_thumb = thumb
                self.last_kept_t = now
            return ChangeGateResult(
                changed_bool,
                mad_rounded,
                pixel_changed=pixel_changed,
                heartbeat_due=heartbeat_due,
            )

        mad = diff_score(self.last_thumb, thumb)
        mad_rounded = round(mad, 4)
        pixel_changed = is_first or (mad >= self.threshold)
        changed_bool = pixel_changed or heartbeat_due
        self.last_pixel_changed = pixel_changed
        self.last_heartbeat_due = heartbeat_due
        if changed_bool:
            self.last_thumb = thumb
            self.last_kept_t = now
        return ChangeGateResult(
            changed_bool,
            mad_rounded,
            pixel_changed=pixel_changed,
            heartbeat_due=heartbeat_due,
        )
