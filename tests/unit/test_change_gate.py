"""Unit tests for `ima.vision.change_gate.ChangeGate`."""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from ima.vision.change_gate import THUMB_SIZE, ChangeGate, thumbnail


def _solid_image(rgb: tuple[int, int, int], size: tuple[int, int] = (640, 360)) -> Image.Image:
    return Image.new("RGB", size, rgb)


def test_thumbnail_is_96x60_grayscale() -> None:
    th = thumbnail(_solid_image((120, 130, 140), size=(1920, 1080)))
    assert th.size == THUMB_SIZE == (96, 60)
    assert th.mode == "L"


def test_first_frame_and_identical_within_and_after_heartbeat() -> None:
    gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
    img = _solid_image((40, 40, 40))

    changed, mad = gate.check(img, t=0.0)
    assert changed is True
    assert mad == 255.0

    changed, mad = gate.check(img, t=0.5)
    assert changed is False
    assert mad == 0.0

    changed, mad = gate.check(img, t=1.99)
    assert changed is False
    assert mad == 0.0

    # Heartbeat elapsed: triggers refresh while still reporting exact mad=0.0
    changed, mad = gate.check(img, t=2.0)
    assert changed is True
    assert mad == 0.0

    # Subsequent frame within next heartbeat window is gated again
    changed, mad = gate.check(img, t=2.5)
    assert changed is False
    assert mad == 0.0


def test_threshold_detects_real_change_and_ignores_tiny_noise() -> None:
    gate = ChangeGate(threshold=1.5, heartbeat_s=10.0)
    base = _solid_image((100, 100, 100))
    assert gate.check(base, t=0.0)[0] is True

    # Subtle 1-level shift across image -> MAD = 1.0 < 1.5 -> not changed
    slight = _solid_image((101, 101, 101))
    changed, mad = gate.check(slight, t=0.2)
    assert changed is False
    assert mad < 1.5

    # Visible UI block drawn -> MAD >= 1.5 -> changed
    modified = base.copy()
    draw = ImageDraw.Draw(modified)
    draw.rectangle([100, 80, 420, 260], fill=(240, 240, 240))
    changed, mad = gate.check(modified, t=0.4)
    assert changed is True
    assert mad >= 1.5


def test_accepts_encoded_image_bytes_and_reset() -> None:
    gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
    buf = io.BytesIO()
    _solid_image((80, 90, 100)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    changed, mad = gate.check(png_bytes, t=1.0)
    assert changed is True
    assert mad == 255.0

    changed, mad = gate.check(png_bytes, t=1.2)
    assert changed is False
    assert mad == 0.0

    gate.reset()
    changed, mad = gate.check(png_bytes, t=1.3)
    assert changed is True
    assert mad == 255.0
