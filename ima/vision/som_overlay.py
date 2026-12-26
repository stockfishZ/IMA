"""Lightweight Set-of-Marks (SoM) PIL overlay for VLM screenshot grounding.

Draws crisp, high-contrast, collision-avoided ``#N`` micro-badges onto a fresh
copy of a screenshot (never mutating ``capture.native_image`` or
``capture.image_bytes``), plus an optional subtle cursor reticle when the
cursor lies inside the active window.
"""

from __future__ import annotations

import functools
import io
from collections.abc import Iterable
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ima.vision.ui_elements import MAX_PROMPT_ELEMENTS, UIElement, UIElementTable

__all__ = [
    "render_som_overlay",
    "encode_som_webp",
    "encode_capture_for_vlm",
]

_EDITABLE_ROLES = frozenset({"Edit", "ComboBox"})
_PRIMARY_ROLES = frozenset({"Button", "SplitButton", "CheckBox", "RadioButton"})
_NAV_ROLES = frozenset({"Hyperlink", "TabItem", "MenuItem", "ListItem", "TreeItem"})

# High-contrast RGB fills (paired with white badge text + dark 1px border)
_COLOR_EDITABLE = (13, 148, 136)   # teal
_COLOR_PRIMARY = (220, 38, 38)     # crimson red
_COLOR_NAV = (37, 99, 235)         # royal blue
_COLOR_OCR = (217, 119, 6)         # amber
_COLOR_STATIC = (75, 85, 99)       # slate gray
_COLOR_DEFAULT = (180, 50, 120)    # magenta
_COLOR_CURSOR = (6, 182, 212)      # cyan


@functools.lru_cache(maxsize=4)
def _badge_font(size: int = 11) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for name in ("arialbd.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _role_color(el: Any) -> tuple[int, int, int]:
    role = str(getattr(el, "role", "") or "")
    if role == "OCR" or str(getattr(el, "source", "") or "").lower() == "ocr":
        return _COLOR_OCR
    if bool(getattr(el, "is_static", False)) or role == "Text":
        return _COLOR_STATIC
    if role in _EDITABLE_ROLES:
        return _COLOR_EDITABLE
    if role in _PRIMARY_ROLES:
        return _COLOR_PRIMARY
    if role in _NAV_ROLES:
        return _COLOR_NAV
    return _COLOR_DEFAULT


def _overlap_area(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0
    return (ix1 - ix0) * (iy1 - iy0)


def _clamp_badge(
    x: int,
    y: int,
    bw: int,
    bh: int,
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int]:
    cx = max(0, min(max(0, img_w - bw), x))
    cy = max(0, min(max(0, img_h - bh), y))
    return (cx, cy, min(img_w, cx + bw), min(img_h, cy + bh))


def _place_badge(
    box: tuple[int, int, int, int],
    bw: int,
    bh: int,
    img_w: int,
    img_h: int,
    placed: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    candidates = [
        (x0, y0 - bh),                      # above top-left
        (x0, y0),                           # inside top-left
        (x1 - bw, y0),                      # inside top-right
        (x0, y1 - bh),                      # inside bottom-left
        (x1 - bw, y1 - bh),                 # inside bottom-right
        ((x0 + x1 - bw) // 2, (y0 + y1 - bh) // 2),  # center
        (x0 + bw + 2, y0 - bh),             # shifted right above
        (x0, y1 + 1),                       # below bottom-left
        (x1 + 2, y0),                       # right of box
        (x0 - bw - 2, y0),                  # left of box
    ]
    best_rect: tuple[int, int, int, int] | None = None
    best_overlap: int | None = None
    for cx, cy in candidates:
        rect = _clamp_badge(cx, cy, bw, bh, img_w, img_h)
        overlap = 0
        for other in placed:
            overlap += _overlap_area(rect, other)
            if best_overlap is not None and overlap >= best_overlap:
                break
        if overlap == 0:
            return rect
        if best_overlap is None or overlap < best_overlap:
            best_overlap = overlap
            best_rect = rect
    assert best_rect is not None
    return best_rect


def _iter_elements(ui_elements: UIElementTable | Iterable[Any] | None) -> list[Any]:
    if ui_elements is None:
        return []
    if isinstance(ui_elements, UIElementTable):
        return list(ui_elements.elements)
    elems = getattr(ui_elements, "elements", None)
    if elems is not None:
        return list(elems)
    return list(ui_elements)


def _select_elements_for_marks(elements: list[Any], max_marks: int) -> list[Any]:
    cap = max(0, int(max_marks))
    if cap == 0 or not elements:
        return []
    if len(elements) <= cap:
        return elements
    # Prefer interactive elements over static text if truncation is needed, preserving order.
    interactive_idxs = [i for i, el in enumerate(elements) if not getattr(el, "is_static", False)]
    static_idxs = [i for i, el in enumerate(elements) if getattr(el, "is_static", False)]
    keep = set(interactive_idxs[:cap])
    if len(keep) < cap:
        keep.update(static_idxs[: cap - len(keep)])
    return [el for i, el in enumerate(elements) if i in keep]


def _draw_cursor_reticle(
    draw: ImageDraw.ImageDraw,
    ix: int,
    iy: int,
    img_w: int,
    img_h: int,
) -> None:
    r = 8
    arm = 12
    # Subtle dark halo for contrast on both light and dark UIs
    draw.ellipse((ix - r - 1, iy - r - 1, ix + r + 1, iy + r + 1), outline=(15, 23, 42), width=2)
    draw.ellipse((ix - r, iy - r, ix + r, iy + r), outline=_COLOR_CURSOR, width=1)
    draw.line((max(0, ix - arm), iy, min(img_w - 1, ix + arm), iy), fill=(15, 23, 42), width=3)
    draw.line((ix, max(0, iy - arm), ix, min(img_h - 1, iy + arm)), fill=(15, 23, 42), width=3)
    draw.line((max(0, ix - arm), iy, min(img_w - 1, ix + arm), iy), fill=_COLOR_CURSOR, width=1)
    draw.line((ix, max(0, iy - arm), ix, min(img_h - 1, iy + arm)), fill=_COLOR_CURSOR, width=1)


def render_som_overlay(
    image: Image.Image,
    ui_elements: UIElementTable | Iterable[UIElement] | None,
    *,
    cursor_pos: tuple[int, int] | None = None,
    max_marks: int = MAX_PROMPT_ELEMENTS,
    window_rect: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    """Return a NEW RGB PIL image annotated with collision-avoided ``#N`` Set-of-Marks badges.

    Never mutates ``image``.
    """
    canvas = image.convert("RGB") if image.mode != "RGB" else image.copy()
    img_w, img_h = canvas.size
    if img_w <= 0 or img_h <= 0:
        return canvas

    eff_win = window_rect if window_rect is not None else getattr(ui_elements, "window_rect", None)
    if eff_win is not None and len(eff_win) == 4 and int(eff_win[2]) > 0 and int(eff_win[3]) > 0:
        wx, wy, ww, wh = (int(eff_win[0]), int(eff_win[1]), int(eff_win[2]), int(eff_win[3]))
        sx = img_w / float(ww)
        sy = img_h / float(wh)
        has_win = True
    else:
        wx = wy = 0
        ww, wh = img_w, img_h
        sx = sy = 1.0
        has_win = False

    draw = ImageDraw.Draw(canvas)
    font = _badge_font(11)
    placed_badges: list[tuple[int, int, int, int]] = []

    elements = _select_elements_for_marks(_iter_elements(ui_elements), max_marks)
    for el in elements:
        rect = getattr(el, "rect", None)
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            continue
        el_l, el_t, el_w, el_h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if el_w <= 0 or el_h <= 0:
            continue

        x0 = round((el_l - wx) * sx) if has_win else el_l
        y0 = round((el_t - wy) * sy) if has_win else el_t
        x1 = round((el_l + el_w - wx) * sx) if has_win else (el_l + el_w)
        y1 = round((el_t + el_h - wy) * sy) if has_win else (el_t + el_h)

        # Skip elements completely outside the image
        if x1 <= 0 or y1 <= 0 or x0 >= img_w or y0 >= img_h:
            continue
        bx0 = max(0, min(img_w - 1, x0))
        by0 = max(0, min(img_h - 1, y0))
        bx1 = max(bx0 + 1, min(img_w - 1, x1))
        by1 = max(by0 + 1, min(img_h - 1, y1))

        raw_id = str(getattr(el, "id", "") or "").strip()
        if not raw_id:
            continue
        label = raw_id if raw_id.startswith("#") else f"#{raw_id}"
        color = _role_color(el)

        # Thin crisp outline around element box
        draw.rectangle((bx0, by0, bx1, by1), outline=color, width=1)

        # Measure badge text fast
        try:
            tb = draw.textbbox((0, 0), label, font=font)
            tw = max(8, tb[2] - tb[0])
            th = max(8, tb[3] - tb[1])
            tx_off = tb[0]
            ty_off = tb[1]
        except Exception:
            tw = len(label) * 6
            th = 10
            tx_off = 0
            ty_off = 0

        pad_x, pad_y = 2, 1
        bw = min(img_w, tw + pad_x * 2 + 2)
        bh = min(img_h, th + pad_y * 2 + 2)
        badge_rect = _place_badge((bx0, by0, bx1, by1), bw, bh, img_w, img_h, placed_badges)
        placed_badges.append(badge_rect)

        rx0, ry0, rx1, ry1 = badge_rect
        draw.rectangle((rx0, ry0, rx1, ry1), fill=color, outline=(15, 23, 42), width=1)
        draw.text((rx0 + pad_x + 1 - tx_off, ry0 + pad_y + 1 - ty_off), label, fill=(255, 255, 255), font=font)

    if cursor_pos is not None:
        try:
            cx, cy = int(cursor_pos[0]), int(cursor_pos[1])
        except (TypeError, ValueError, IndexError):
            cx = cy = -1
        else:
            if has_win:
                if wx <= cx < wx + ww and wy <= cy < wy + wh:
                    ix = max(0, min(img_w - 1, round((cx - wx) * sx)))
                    iy = max(0, min(img_h - 1, round((cy - wy) * sy)))
                    _draw_cursor_reticle(draw, ix, iy, img_w, img_h)
            elif 0 <= cx < img_w and 0 <= cy < img_h:
                _draw_cursor_reticle(draw, cx, cy, img_w, img_h)

    return canvas


def encode_som_webp(
    image: Image.Image,
    ui_elements: UIElementTable | Iterable[UIElement] | None,
    *,
    cursor_pos: tuple[int, int] | None = None,
    quality: int = 85,
    max_marks: int = MAX_PROMPT_ELEMENTS,
    window_rect: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Render SoM overlay onto a fresh copy of ``image`` and encode as WebP bytes."""
    annotated = render_som_overlay(
        image,
        ui_elements,
        cursor_pos=cursor_pos,
        max_marks=max_marks,
        window_rect=window_rect,
    )
    q = max(1, min(100, int(quality)))
    buf = io.BytesIO()
    try:
        annotated.save(buf, "WEBP", quality=q, method=1)
        return buf.getvalue()
    except (OSError, KeyError, ValueError):
        buf = io.BytesIO()
        annotated.save(buf, "PNG", optimize=False)
        return buf.getvalue()


def encode_capture_for_vlm(
    capture: Any,
    *,
    som_overlay_enabled: bool = True,
    max_marks: int = MAX_PROMPT_ELEMENTS,
    quality: int = 85,
) -> tuple[bytes, str]:
    """Return ``(image_bytes, mime_type)`` for VLM sending, applying SoM on a copy when enabled.

    Never mutates ``capture.image_bytes`` or ``capture.native_image``.
    """
    raw_bytes: bytes = getattr(capture, "image_bytes", b"") or b""
    raw_mime: str = getattr(capture, "mime_type", None) or "image/webp"
    ui_elements = getattr(capture, "ui_elements", None)
    if not som_overlay_enabled or not ui_elements:
        return raw_bytes, raw_mime
    try:
        if len(ui_elements) <= 0:
            return raw_bytes, raw_mime
    except TypeError:
        pass

    src_img: Image.Image | None = None
    opened_from_bytes = False
    if raw_bytes:
        try:
            src_img = Image.open(io.BytesIO(raw_bytes))
            src_img.load()
            opened_from_bytes = True
        except Exception:
            src_img = None
    if src_img is None:
        native = getattr(capture, "native_image", None)
        if isinstance(native, Image.Image):
            src_img = native
    if src_img is None:
        return raw_bytes, raw_mime

    try:
        data = encode_som_webp(
            src_img,
            ui_elements,
            cursor_pos=getattr(capture, "cursor_pos", None),
            quality=quality,
            max_marks=max_marks,
            window_rect=getattr(capture, "window_rect", None),
        )
        mime = "image/webp" if data[:4] == b"RIFF" else "image/png"
        return data, mime
    except Exception:
        return raw_bytes, raw_mime
    finally:
        if opened_from_bytes and src_img is not None:
            try:
                src_img.close()
            except Exception:
                pass
