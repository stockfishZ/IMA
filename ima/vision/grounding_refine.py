"""Code-side grounding refinement for Guide Mode ``box_2d`` / ``point_2d`` annotations.

The chat model localises canvas items (e.g. a schematic resistor) on a downscaled
screenshot and often boxes the designator text or misses by a few percent. This
module re-crops the native-resolution capture around the proposed region, asks
the model once more for a box *relative to that crop*, and maps the answer back
to full-window 0-1000 coordinates in code. Every failure path keeps the
original box.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from ima.vision.guide_grammar import AnnotationKind, _normalize_kind

log = logging.getLogger(__name__)

GRID = 1000.0
DEFAULT_CROP_SCALE = 3.0
DEFAULT_MIN_CROP_FRAC = 0.20
RETRY_CROP_SCALE = 5.0
RETRY_MIN_CROP_FRAC = 0.35
_MIN_RETRY_BUDGET_S = 0.3
DEFAULT_MAX_EDGE = 1024
DEFAULT_FULL_WINDOW_MAX_EDGE = 1600
POINT_HALF_EXTENT = 20.0
GUI_POINT_HALF_EXTENT = 28.0
MAX_REFINES_PER_CALL = 3

ModelCall = Callable[[list[dict[str, Any]]], Awaitable[str]]
Box2D = tuple[float, float, float, float]  # (ymin, xmin, ymax, xmax)
PixelRect = tuple[int, int, int, int]  # (x0, y0, x1, y1), exclusive end

_SKIP_KINDS = {AnnotationKind.ERASE, AnnotationKind.CLEAR}
_GUI_REFINE_ACTIONS = frozenset({"click", "double_click", "right_click", "drag"})
_REFINEABLE_ACTIONS = _GUI_REFINE_ACTIONS
_CAD_EDA_PROCESS_STEMS = frozenset(
    {
        "xviix64",
        "xviix86",
        "ltspice",
        "kicad",
        "eeschema",
        "pcbnew",
        "altium",
        "x2",
        "eagle",
        "multisim",
        "proteus",
        "orcad",
        "capture",
        "allegro",
        "fritzing",
        "easyeda",
    }
)
_CANVAS_DISMISS_LABEL_RE = re.compile(
    r"\b(?:empty|blank|canvas|background|dismiss|outside|nowhere)\b",
    re.IGNORECASE,
)


def is_cad_eda_process(process_name: str | None) -> bool:
    """Return True when ``process_name`` belongs to a CAD/EDA schematic tool."""
    raw = str(process_name or "").strip().replace("/", "\\")
    if not raw:
        return False
    base = raw.rsplit("\\", 1)[-1].lower()
    stem = base[:-4] if base.endswith(".exe") else base
    return stem in _CAD_EDA_PROCESS_STEMS


def is_canvas_dismiss_label(label: str) -> bool:
    """Return True when a GUI target label explicitly describes empty/dismiss space."""
    return bool(_CANVAS_DISMISS_LABEL_RE.search(label or ""))


def extract_gui_seed_box(args: dict[str, Any], *, point_half: float = GUI_POINT_HALF_EXTENT) -> Box2D | None:
    """Extract a normalized 0-1000 seed box from GUI ``box_2d`` or ``point_2d``/``start_point_2d``."""
    box = normalize_box_2d(args.get("box_2d"))
    if box is not None:
        return box
    return box_around_point(args.get("point_2d") or args.get("start_point_2d"), half=point_half)


@dataclass(frozen=True)
class RefineOutcome:
    """Record of one refined annotation (window 0-1000 boxes)."""

    index: int
    target: str
    original: Box2D
    refined: Box2D
    retried_wide: bool = False
    crop_rect: PixelRect | None = None
    not_found: bool = False
    full_window_attempted: bool = False
    stage: str = "tight"


@dataclass(frozen=True)
class _RefineBoxResult:
    """Internal result of refining one box, preserving explicit-null vs error distinction."""

    refined: Box2D | None
    retried_wide: bool = False
    crop_rect: PixelRect | None = None
    explicit_null: bool = False
    full_window_attempted: bool = False
    stage: str = "tight"


def _num(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalize_box_2d(raw: Any) -> Box2D | None:
    """Validate ``[ymin, xmin, ymax, xmax]`` (0-1000), clamp, sort; None when degenerate."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    vals = [_num(v) for v in raw]
    if any(v is None for v in vals):
        return None
    y0, x0, y1, x1 = (max(0.0, min(GRID, float(v))) for v in vals)  # type: ignore[arg-type]
    ymin, ymax = sorted((y0, y1))
    xmin, xmax = sorted((x0, x1))
    if ymax - ymin < 1.0 or xmax - xmin < 1.0:
        return None
    return (ymin, xmin, ymax, xmax)


def box_around_point(raw: Any, half: float = POINT_HALF_EXTENT) -> Box2D | None:
    """Turn ``point_2d=[y, x]`` into a small proposal box."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    y, x = _num(raw[0]), _num(raw[1])
    if y is None or x is None:
        return None
    y = max(0.0, min(GRID, y))
    x = max(0.0, min(GRID, x))
    return (max(0.0, y - half), max(0.0, x - half), min(GRID, y + half), min(GRID, x + half))


def compute_refine_crop(
    box: Box2D,
    image_size: tuple[int, int],
    *,
    scale: float = DEFAULT_CROP_SCALE,
    min_frac: float = DEFAULT_MIN_CROP_FRAC,
) -> PixelRect:
    """Native-pixel crop centred on ``box``: >= ``scale``x its size and >= ``min_frac`` of the min side.

    The crop is shifted (not shrunk) to stay inside the image whenever it fits.
    """
    width, height = int(image_size[0]), int(image_size[1])
    if width <= 0 or height <= 0:
        raise ValueError("image_size must be positive")
    ymin, xmin, ymax, xmax = box
    bx0, bx1 = xmin / GRID * width, xmax / GRID * width
    by0, by1 = ymin / GRID * height, ymax / GRID * height
    cx, cy = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5
    min_side = max(1.0, min_frac * min(width, height))
    cw = min(float(width), max((bx1 - bx0) * scale, min_side))
    ch = min(float(height), max((by1 - by0) * scale, min_side))

    def _span(center: float, size: float, limit: int) -> tuple[int, int]:
        lo = center - size * 0.5
        lo = max(0.0, min(lo, limit - size))
        a = int(math.floor(lo))
        b = int(math.ceil(lo + size))
        a = max(0, min(a, limit - 1))
        b = max(a + 1, min(b, limit))
        return a, b

    x0, x1 = _span(cx, cw, width)
    y0, y1 = _span(cy, ch, height)
    return (x0, y0, x1, y1)


def crop_box_to_window_box(
    crop_box: Box2D,
    crop_rect: PixelRect,
    image_size: tuple[int, int],
) -> Box2D:
    """Map a crop-relative 0-1000 box to full-window 0-1000 via native pixels."""
    width, height = float(image_size[0]), float(image_size[1])
    x0, y0, x1, y1 = crop_rect
    cw, ch = float(x1 - x0), float(y1 - y0)
    ymin, xmin, ymax, xmax = crop_box

    def _wx(v: float) -> float:
        return max(0.0, min(GRID, (x0 + v / GRID * cw) / width * GRID))

    def _wy(v: float) -> float:
        return max(0.0, min(GRID, (y0 + v / GRID * ch) / height * GRID))

    return (_wy(ymin), _wx(xmin), _wy(ymax), _wx(xmax))


_JSON_LIST_RE = re.compile(r"\[[^\[\]]*\]")
_JSON_DECODER = json.JSONDecoder()


def _extract_first_json_dict(text: str) -> dict[str, Any] | None:
    """Decode the first valid JSON object in ``text`` without greedy brace matching."""
    idx = 0
    while True:
        start = text.find("{", idx)
        if start < 0:
            return None
        try:
            obj, _ = _JSON_DECODER.raw_decode(text, start)
        except ValueError:
            idx = start + 1
            continue
        if isinstance(obj, dict):
            return obj
        idx = start + 1


def _parse_refine_status(text: Any) -> tuple[Box2D | None, bool]:
    """Parse a refine reply into ``(crop_box, is_explicit_null)``.

    ``is_explicit_null`` is True only when the model returned a valid JSON object
    with ``"box_2d": null`` (meaning target not visible in the crop), distinct from
    parse errors or implausible boxes.
    """
    if not isinstance(text, str) or not text.strip():
        return None, False
    cleaned = text.strip().replace("```json", "").replace("```", "").strip()
    raw: Any = None
    obj = _extract_first_json_dict(cleaned)
    if obj is not None:
        if "box_2d" not in obj:
            return None, False
        raw = obj.get("box_2d")
        if raw is None:
            return None, True
    if raw is None:
        lm = _JSON_LIST_RE.search(cleaned)
        if not lm:
            return None, False
        try:
            raw = json.loads(lm.group(0))
        except ValueError:
            return None, False
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None, False
    vals = [_num(v) for v in raw]
    if any(v is None for v in vals):
        return None, False
    # Reject coordinates clearly outside the crop (tiny tolerance for rounding)
    if any(v < -5.0 or v > GRID + 5.0 for v in vals):  # type: ignore[operator]
        return None, False
    box = normalize_box_2d(vals)
    if box is None:
        return None, False
    ymin, xmin, ymax, xmax = box
    if ymax - ymin < 2.0 or xmax - xmin < 2.0:
        return None, False
    # A box spanning nearly the whole >=3x context crop means the model failed to localise.
    if ymax - ymin > 950.0 and xmax - xmin > 950.0:
        return None, False
    return box, False


def parse_refine_response(text: Any) -> Box2D | None:
    """Extract a sane crop-relative box from the model reply; None for null/garbage/implausible."""
    box, _ = _parse_refine_status(text)
    return box


def encode_crop(image: Any, crop_rect: PixelRect, *, max_edge: int = DEFAULT_MAX_EDGE) -> str:
    """Crop a PIL image, rescale its longest edge toward ``max_edge`` (<=4x upscale) and return a data URI."""
    from PIL import Image

    crop = image.crop(crop_rect)
    if crop.mode not in ("RGB", "RGBA"):
        crop = crop.convert("RGB")
    longest = max(1, max(crop.size))
    scale = min(4.0, float(max_edge) / float(longest))
    if abs(scale - 1.0) > 0.05:
        crop = crop.resize(
            (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
            Image.Resampling.LANCZOS,
        )
    buf = io.BytesIO()
    try:
        crop.save(buf, "WEBP", quality=90, method=1)
        mime = "image/webp"
    except Exception:
        buf = io.BytesIO()
        crop.save(buf, "PNG", optimize=False)
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"


def build_refine_prompt(target: str, context: str = "", *, process_name: str = "") -> str:
    """Focused, tool-less localisation prompt for one crop (CAD/EDA hints gated by process)."""
    tgt = (target or "").strip() or "the item the user asked about"
    ctx = (context or "").strip()
    lines = [
        f"Locate {tgt!s} in this cropped, zoomed screenshot.",
    ]
    if ctx:
        lines.append(f"User request for context: {ctx[:300]}")
    if is_cad_eda_process(process_name):
        target_guidance = (
            "Box the component symbol/body itself (e.g. resistor zig-zag, capacitor plates, inductor coil), "
            "not its reference-designator or value text, unless the target is explicitly that text. "
        )
    else:
        target_guidance = (
            "Box the exact clickable UI control, button, icon, or visual target itself tightly. "
        )
    lines.append(
        'Return ONLY JSON {"box_2d":[ymin,xmin,ymax,xmax]} in 0-1000 coordinates relative to THIS crop '
        f"(0=top/left, 1000=bottom/right). {target_guidance}"
        'If it is not visible, return {"box_2d":null}.'
    )
    return "\n".join(lines)


def build_full_window_locate_prompt(target: str, context: str = "", *, process_name: str = "") -> str:
    """Full-window fallback localisation prompt used after tight + wide crops returned null."""
    tgt = (target or "").strip() or "the item the user asked about"
    ctx = (context or "").strip()
    lines = [
        f"Locate {tgt!s} on this FULL window screenshot (it was not found near the initial guess).",
    ]
    if ctx:
        lines.append(f"User request for context: {ctx[:300]}")
    if is_cad_eda_process(process_name):
        target_guidance = (
            "Box the component symbol/body itself (e.g. capacitor plates, inductor coil, resistor zig-zag), "
            "NOT its reference-designator or value text, unless the target is explicitly that text. "
        )
    else:
        target_guidance = (
            "Box the exact clickable UI control, button, icon, or visual target itself tightly. "
        )
    lines.append(
        'Return ONLY JSON {"box_2d":[ymin,xmin,ymax,xmax]} in 0-1000 coordinates relative to this FULL image '
        f"(0=top/left, 1000=bottom/right). {target_guidance}"
        'If it is absent or not visible anywhere in the window, return {"box_2d":null}.'
    )
    return "\n".join(lines)


def _fmt_box(box: Box2D) -> list[int]:
    return [round(v) for v in box]


def _is_full_image_crop(crop_rect: PixelRect, image_size: tuple[int, int]) -> bool:
    x0, y0, x1, y1 = crop_rect
    return x0 <= 0 and y0 <= 0 and x1 >= image_size[0] and y1 >= image_size[1]


def _crop_area(rect: PixelRect) -> int:
    return max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])


def _build_refine_messages(
    image: Any,
    crop_rect: PixelRect,
    target: str,
    context: str,
    max_edge: int,
    *,
    process_name: str = "",
) -> list[dict[str, Any]]:
    uri = encode_crop(image, crop_rect, max_edge=max_edge)
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": build_refine_prompt(target, context, process_name=process_name)},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        }
    ]


async def _build_refine_messages_async(
    image: Any,
    crop_rect: PixelRect,
    target: str,
    context: str,
    max_edge: int,
    *,
    full_window: bool = False,
    process_name: str = "",
) -> list[dict[str, Any]]:
    if _crop_area(crop_rect) >= 16_384:
        uri = await asyncio.to_thread(encode_crop, image, crop_rect, max_edge=max_edge)
    else:
        uri = encode_crop(image, crop_rect, max_edge=max_edge)
    prompt_text = (
        build_full_window_locate_prompt(target, context, process_name=process_name)
        if full_window
        else build_refine_prompt(target, context, process_name=process_name)
    )
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        }
    ]


async def _refine_box_status(
    image: Any,
    box: Box2D,
    target: str,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    max_edge: int = DEFAULT_MAX_EDGE,
    deadline: float | None = None,
    allow_wide: bool = True,
    allow_full_window: bool = False,
    full_window_max_edge: int = DEFAULT_FULL_WINDOW_MAX_EDGE,
    process_name: str = "",
) -> _RefineBoxResult:
    """Refine one box with wide retry on explicit null and optional full-window relocate."""
    stage = "tight"
    retried_wide = False
    full_window_attempted = False
    confirmed_wide_null = False
    last_crop: PixelRect | None = None
    wide_crop_for_not_found: PixelRect | None = None
    try:
        size = (int(image.size[0]), int(image.size[1]))
        loop = asyncio.get_running_loop()
        eff_deadline = deadline if deadline is not None else (loop.time() + max(0.1, float(timeout)))

        crop_rect = compute_refine_crop(
            box,
            size,
            scale=DEFAULT_CROP_SCALE,
            min_frac=DEFAULT_MIN_CROP_FRAC,
        )
        last_crop = crop_rect
        messages = await _build_refine_messages_async(
            image, crop_rect, target, context, max_edge, process_name=process_name
        )
        remaining = eff_deadline - loop.time()
        if remaining <= 0.05:
            return _RefineBoxResult(None, False, crop_rect, False, False, "tight")
        reply = await asyncio.wait_for(model_call(messages), timeout=max(0.1, remaining))
        crop_box, is_explicit_null = _parse_refine_status(reply)
        if crop_box is not None:
            refined = crop_box_to_window_box(crop_box, crop_rect, size)
            if normalize_box_2d(list(refined)) is not None:
                log.info(
                    "Grounding refine hit (tight): target=%r orig=%s crop=%s refined=%s",
                    target,
                    _fmt_box(box),
                    crop_rect,
                    _fmt_box(refined),
                )
                return _RefineBoxResult(refined, False, crop_rect, False, False, "tight")
            log.info(
                "Grounding refine fallback (degenerate mapped box, tight): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, False, False, "tight")
        if not is_explicit_null:
            log.info(
                "Grounding refine fallback (invalid/non-null reply, tight): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, False, False, "tight")

        if not allow_wide:
            log.info(
                "Grounding refine null (wide retry disabled): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, True, False, "tight")

        if _is_full_image_crop(crop_rect, size):
            log.info(
                "Grounding refine null on full-image crop (no retry): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, True, allow_full_window, "not_found")

        wide_crop = compute_refine_crop(
            box,
            size,
            scale=RETRY_CROP_SCALE,
            min_frac=RETRY_MIN_CROP_FRAC,
        )
        if _crop_area(wide_crop) <= _crop_area(crop_rect):
            log.info(
                "Grounding refine null (wide crop not larger, no retry): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, True, False, "not_found")

        remaining = eff_deadline - loop.time()
        if remaining <= _MIN_RETRY_BUDGET_S:
            log.info(
                "Grounding refine null (insufficient budget %.2fs for wide retry): target=%r orig=%s crop=%s",
                remaining,
                target,
                _fmt_box(box),
                crop_rect,
            )
            return _RefineBoxResult(None, False, crop_rect, False, False, "tight")

        log.info(
            "Grounding refine null on tight crop; retrying wide: target=%r orig=%s tight=%s wide=%s remaining=%.2fs",
            target,
            _fmt_box(box),
            crop_rect,
            wide_crop,
            remaining,
        )
        stage = "wide"
        retried_wide = True
        last_crop = wide_crop
        wide_messages = await _build_refine_messages_async(
            image, wide_crop, target, context, max_edge, process_name=process_name
        )
        remaining = eff_deadline - loop.time()
        if remaining <= 0.05:
            return _RefineBoxResult(None, True, wide_crop, False, False, "wide")
        wide_reply = await asyncio.wait_for(model_call(wide_messages), timeout=max(0.1, remaining))
        wide_box, wide_explicit_null = _parse_refine_status(wide_reply)
        if wide_box is not None:
            refined = crop_box_to_window_box(wide_box, wide_crop, size)
            if normalize_box_2d(list(refined)) is not None:
                log.info(
                    "Grounding refine hit (wide): target=%r orig=%s crop=%s refined=%s",
                    target,
                    _fmt_box(box),
                    wide_crop,
                    _fmt_box(refined),
                )
                return _RefineBoxResult(refined, True, wide_crop, False, False, "wide")
            log.info(
                "Grounding refine fallback (degenerate mapped box, wide): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                wide_crop,
            )
            return _RefineBoxResult(None, True, wide_crop, False, False, "wide")

        if not wide_explicit_null:
            log.info(
                "Grounding refine fallback (invalid/non-null reply, wide): target=%r orig=%s crop=%s",
                target,
                _fmt_box(box),
                wide_crop,
            )
            return _RefineBoxResult(None, True, wide_crop, False, False, "wide")

        confirmed_wide_null = True
        wide_crop_for_not_found = wide_crop

        if allow_full_window and not _is_full_image_crop(wide_crop, size):
            remaining = eff_deadline - loop.time()
            if remaining > _MIN_RETRY_BUDGET_S:
                full_rect: PixelRect = (0, 0, size[0], size[1])
                log.info(
                    "Grounding refine null on tight+wide; trying full-window relocate: target=%r orig=%s wide=%s remaining=%.2fs",
                    target,
                    _fmt_box(box),
                    wide_crop,
                    remaining,
                )
                stage = "full_window"
                full_window_attempted = True
                last_crop = wide_crop
                full_messages = await _build_refine_messages_async(
                    image,
                    full_rect,
                    target,
                    context,
                    full_window_max_edge,
                    full_window=True,
                    process_name=process_name,
                )
                remaining = eff_deadline - loop.time()
                if remaining > 0.05:
                    full_reply = await asyncio.wait_for(
                        model_call(full_messages),
                        timeout=max(0.1, remaining),
                    )
                    full_box, full_explicit_null = _parse_refine_status(full_reply)
                    if full_box is not None:
                        refined = crop_box_to_window_box(full_box, full_rect, size)
                        if normalize_box_2d(list(refined)) is not None:
                            log.info(
                                "Grounding refine hit (full_window): target=%r orig=%s refined=%s",
                                target,
                                _fmt_box(box),
                                _fmt_box(refined),
                            )
                            return _RefineBoxResult(refined, True, full_rect, False, True, "full_window")
                    reason = "null" if full_explicit_null else "invalid/non-null reply"
                    log.info(
                        "Grounding refine not_found (%s, full_window): target=%r orig=%s wide_crop=%s",
                        reason,
                        target,
                        _fmt_box(box),
                        wide_crop,
                    )
                    return _RefineBoxResult(None, True, wide_crop, True, True, "not_found")
                log.info(
                    "Grounding refine not_found (budget exhausted before full_window call): target=%r wide_crop=%s",
                    target,
                    wide_crop,
                )
                return _RefineBoxResult(None, True, wide_crop, True, False, "not_found")
            log.info(
                "Grounding refine not_found (insufficient budget %.2fs for full_window): target=%r wide_crop=%s",
                remaining,
                target,
                wide_crop,
            )
            return _RefineBoxResult(None, True, wide_crop, True, False, "not_found")

        log.info(
            "Grounding refine fallback (null, wide): target=%r orig=%s crop=%s",
            target,
            _fmt_box(box),
            wide_crop,
        )
        return _RefineBoxResult(
            None,
            True,
            wide_crop,
            True,
            allow_full_window and _is_full_image_crop(wide_crop, size),
            "not_found" if allow_full_window else "wide",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # timeouts, transport, decode
        if confirmed_wide_null:
            log.info(
                "Grounding refine not_found (error after explicit wide null on %s): target=%r orig=%s wide_crop=%s err=%s",
                stage,
                target,
                _fmt_box(box),
                wide_crop_for_not_found,
                exc,
            )
            return _RefineBoxResult(
                None,
                retried_wide,
                wide_crop_for_not_found,
                True,
                full_window_attempted,
                "not_found",
            )
        log.info(
            "Grounding refine fallback (error on %s): target=%r orig=%s crop=%s err=%s",
            stage,
            target,
            _fmt_box(box),
            last_crop,
            exc,
        )
        return _RefineBoxResult(None, retried_wide, last_crop, False, full_window_attempted, stage)


async def _refine_box_detailed(
    image: Any,
    box: Box2D,
    target: str,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    max_edge: int = DEFAULT_MAX_EDGE,
    deadline: float | None = None,
    allow_wide: bool = True,
    allow_full_window: bool = False,
    process_name: str = "",
) -> tuple[Box2D | None, bool, PixelRect | None]:
    """Refine one box with a single wide-crop retry on explicit ``{"box_2d": null}``."""
    res = await _refine_box_status(
        image,
        box,
        target,
        model_call,
        timeout=timeout,
        context=context,
        max_edge=max_edge,
        deadline=deadline,
        allow_wide=allow_wide,
        allow_full_window=allow_full_window,
        process_name=process_name,
    )
    return res.refined, res.retried_wide, res.crop_rect


async def refine_box(
    image: Any,
    box: Box2D,
    target: str,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    max_edge: int = DEFAULT_MAX_EDGE,
    process_name: str = "",
) -> Box2D | None:
    """One refine round-trip (with one wide retry on explicit null). Returns window 0-1000 box or None."""
    refined, _, _ = await _refine_box_detailed(
        image,
        box,
        target,
        model_call,
        timeout=timeout,
        context=context,
        max_edge=max_edge,
        process_name=process_name,
    )
    return refined


def _item_space_ok(item: dict[str, Any], default_space: str = "norm1000") -> bool:
    space = str(item.get("coordinate_space") or item.get("space") or default_space).lower()
    return space == "norm1000"


def _items_from_payload(obj: Any) -> list[Any] | None:
    if isinstance(obj, dict):
        anns = obj.get("annotations")
        if isinstance(anns, list):
            return anns
        return [obj]
    if isinstance(obj, list):
        return obj
    return None


def map_zoom_relative_items(
    items: Sequence[Any],
    crop_rect: PixelRect | None,
    image_size: tuple[int, int] | None,
) -> list[Any]:
    """Convert items flagged ``zoom_relative`` from inspect_region-crop to full-window 0-1000 coords."""
    out: list[Any] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("zoom_relative"):
            out.append(item)
            continue
        new = dict(item)
        new.pop("zoom_relative", None)
        if crop_rect is None or image_size is None:
            out.append(new)
            continue
        box = normalize_box_2d(new.get("box_2d"))
        if box is not None:
            mapped = crop_box_to_window_box(box, crop_rect, image_size)
            new["box_2d"] = [round(v) for v in mapped]
        else:
            pt = new.get("point_2d")
            if isinstance(pt, (list, tuple)) and len(pt) == 2 and _num(pt[0]) is not None and _num(pt[1]) is not None:
                py, px = float(pt[0]), float(pt[1])
                my, mx, _, _ = crop_box_to_window_box((py, px, py, px), crop_rect, image_size)
                new["point_2d"] = [round(my), round(mx)]
        for key in ("x1", "x2"):
            v = _num(new.get(key))
            if v is not None:
                new[key] = crop_box_to_window_box((0.0, v, 0.0, v), crop_rect, image_size)[1]
        for key in ("y1", "y2"):
            v = _num(new.get(key))
            if v is not None:
                new[key] = crop_box_to_window_box((v, 0.0, v, 0.0), crop_rect, image_size)[0]
        out.append(new)
    return out


def apply_zoom_relative_payload(
    payload: str,
    crop_rect: PixelRect | None,
    image_size: tuple[int, int] | None,
) -> str:
    """Rewrite a JSON annotate payload so any ``zoom_relative`` items use full-window coords."""
    try:
        obj = json.loads(payload)
    except (TypeError, ValueError):
        return payload
    items = _items_from_payload(obj)
    if not items or not any(isinstance(it, dict) and it.get("zoom_relative") for it in items):
        return payload
    mapped = map_zoom_relative_items(items, crop_rect, image_size)
    return json.dumps(_rebuild_payload(obj, mapped), ensure_ascii=False)


def _rebuild_payload(obj: Any, items: list[Any]) -> Any:
    if isinstance(obj, dict) and isinstance(obj.get("annotations"), list):
        new = dict(obj)
        new["annotations"] = items
        return new
    if isinstance(obj, dict):
        return items[0] if items else obj
    return items


async def refine_annotation_items(
    items: Sequence[Any],
    image: Any,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    max_refines: int = MAX_REFINES_PER_CALL,
    max_concurrency: int = MAX_REFINES_PER_CALL,
    default_space: str = "norm1000",
    skip_indices: set[int] | None = None,
    process_name: str = "",
) -> tuple[list[Any], list[RefineOutcome]]:
    """Refine coordinate-based items concurrently within an overall ``timeout`` budget."""
    out = [copy.deepcopy(it) for it in items]
    outcomes: list[RefineOutcome] = []
    if image is None or max_refines <= 0:
        return out, outcomes

    selected: list[tuple[int, Box2D, bool, str]] = []
    for idx, item in enumerate(out):
        if len(selected) >= max_refines:
            break
        if skip_indices and idx in skip_indices:
            continue
        if not isinstance(item, dict) or item.get("element_id") or item.get("zoom_relative"):
            continue
        raw_kind = item.get("type") or item.get("kind") or item.get("op") or item.get("verb") or item.get("action")
        kind = _normalize_kind(raw_kind) if isinstance(raw_kind, str) else None
        if kind is None or kind in _SKIP_KINDS or not _item_space_ok(item, default_space=default_space):
            continue
        box = normalize_box_2d(item.get("box_2d"))
        is_point = False
        if box is None:
            box = box_around_point(item.get("point_2d"))
            is_point = box is not None
        if box is None:
            continue
        raw_label = item.get("label") if item.get("label") is not None else item.get("text")
        target = str(raw_label).strip() if raw_label is not None else ""
        selected.append((idx, box, is_point, target))

    if not selected:
        return out, outcomes

    load_fn = getattr(image, "load", None)
    if callable(load_fn):
        load_fn()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.1, float(timeout))
    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def _run_one(
        idx: int,
        box: Box2D,
        is_point: bool,
        target: str,
    ) -> tuple[RefineOutcome, bool] | None:
        async with sem:
            remaining = deadline - loop.time()
            if remaining <= 0.05:
                log.info(
                    "Grounding refine skipped (deadline exhausted): idx=%d target=%r box=%s",
                    idx,
                    target,
                    _fmt_box(box),
                )
                return None
            try:
                refined, retried_wide, crop_rect = await _refine_box_detailed(
                    image,
                    box,
                    target,
                    model_call,
                    timeout=remaining,
                    context=context,
                    deadline=deadline,
                    process_name=process_name,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info(
                    "Grounding refine kept original (error): idx=%d target=%r box=%s err=%s",
                    idx,
                    target,
                    _fmt_box(box),
                    exc,
                )
                return None
            if refined is None:
                log.info(
                    "Grounding refine kept original: idx=%d target=%r box=%s retried_wide=%s",
                    idx,
                    target,
                    _fmt_box(box),
                    retried_wide,
                )
                return None
            return (
                RefineOutcome(
                    index=idx,
                    target=target,
                    original=box,
                    refined=refined,
                    retried_wide=retried_wide,
                    crop_rect=crop_rect,
                ),
                is_point,
            )

    tasks = [
        asyncio.create_task(_run_one(idx, box, is_point, target))
        for idx, box, is_point, target in selected
    ]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    for res in results:
        if res is None:
            continue
        outcome, is_point = res
        ymin, xmin, ymax, xmax = outcome.refined
        if is_point:
            out[outcome.index]["point_2d"] = [round((ymin + ymax) * 0.5), round((xmin + xmax) * 0.5)]
        else:
            out[outcome.index]["box_2d"] = [round(ymin), round(xmin), round(ymax), round(xmax)]
        outcomes.append(outcome)
    return out, outcomes


async def refine_annotation_payload(
    payload: str,
    image: Any,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    max_refines: int = MAX_REFINES_PER_CALL,
    max_concurrency: int = MAX_REFINES_PER_CALL,
    skip_indices: set[int] | None = None,
    process_name: str = "",
) -> tuple[str, list[RefineOutcome]]:
    """Refine a JSON annotate_screen payload; returns the (possibly unchanged) payload and outcomes."""
    try:
        obj = json.loads(payload)
    except (TypeError, ValueError):
        return payload, []
    items = _items_from_payload(obj)
    if not items:
        return payload, []
    default_space = "norm1000"
    if isinstance(obj, dict):
        raw_space = obj.get("coordinate_space") or obj.get("space")
        if isinstance(raw_space, str) and raw_space.strip():
            default_space = raw_space.strip().lower()
    try:
        new_items, outcomes = await refine_annotation_items(
            items,
            image,
            model_call,
            timeout=timeout,
            context=context,
            max_refines=max_refines,
            max_concurrency=max_concurrency,
            default_space=default_space,
            skip_indices=skip_indices,
            process_name=process_name,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Grounding refine pass failed: %s", exc)
        return payload, []
    if not outcomes:
        return payload, []
    return json.dumps(_rebuild_payload(obj, new_items), ensure_ascii=False), outcomes


async def refine_gui_target(
    action_name: str,
    args: dict[str, Any],
    image: Any,
    model_call: ModelCall,
    *,
    timeout: float,
    context: str = "",
    seed_box_override: Box2D | None = None,
    max_edge: int = DEFAULT_MAX_EDGE,
    full_window_max_edge: int = DEFAULT_FULL_WINDOW_MAX_EDGE,
    tight_only: bool = False,
    process_name: str = "",
) -> tuple[dict[str, Any], RefineOutcome | None]:
    """Refine a single non-``element_id`` GUI action target using native-resolution crops.

    When both tight and wide crops return explicit ``{"box_2d": null}``, performs ONE
    full-window locate pass on ``image`` (bounded by ``full_window_max_edge``). If that
    also fails to locate the target, returns ``(args, RefineOutcome(..., not_found=True))``
    so callers never click empty space. On non-null transport/parse errors before wide
    ``null``, keeps the original ``args`` and returns ``None``.
    """
    action_norm = str(action_name or "").strip().lower()
    if image is None or not isinstance(args, dict) or action_norm not in _GUI_REFINE_ACTIONS:
        return args, None
    raw_eid = args.get("element_id")
    if raw_eid is not None and str(raw_eid).strip():
        return args, None
    if args.get("zoom_relative"):
        return args, None
    raw_label = str(args.get("label") or "").strip()
    if raw_label and is_canvas_dismiss_label(raw_label):
        return args, None

    orig_seed = extract_gui_seed_box(args)
    if orig_seed is None:
        return args, None

    seed_box = seed_box_override if seed_box_override is not None else orig_seed
    target = raw_label or (context or "").strip()[:120]

    load_fn = getattr(image, "load", None)
    if callable(load_fn):
        load_fn()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.1, float(timeout))
    res = await _refine_box_status(
        image,
        seed_box,
        target,
        model_call,
        timeout=timeout,
        context=context,
        max_edge=max_edge,
        deadline=deadline,
        allow_wide=not tight_only,
        allow_full_window=not tight_only,
        full_window_max_edge=full_window_max_edge,
        process_name=process_name,
    )
    if tight_only and res.refined is None:
        return args, None
    if res.refined is None and res.explicit_null:
        return args, RefineOutcome(
            index=0,
            target=target,
            original=seed_box,
            refined=seed_box,
            retried_wide=res.retried_wide,
            crop_rect=res.crop_rect,
            not_found=True,
            full_window_attempted=res.full_window_attempted,
            stage="not_found",
        )

    updated = dict(args)
    outcome: RefineOutcome | None = None
    if res.refined is not None:
        ymin, xmin, ymax, xmax = res.refined
        updated["box_2d"] = [ymin, xmin, ymax, xmax]
        updated["point_2d"] = [(ymin + ymax) * 0.5, (xmin + xmax) * 0.5]
        updated.pop("start_point_2d", None)
        for k in ("x", "y", "x1", "y1"):
            updated.pop(k, None)
        outcome = RefineOutcome(
            index=0,
            target=target,
            original=seed_box,
            refined=res.refined,
            retried_wide=res.retried_wide,
            crop_rect=res.crop_rect,
            not_found=False,
            full_window_attempted=res.full_window_attempted,
            stage=res.stage,
        )

    if action_norm == "drag":
        end_box = normalize_box_2d(args.get("to_box_2d"))
        if end_box is not None:
            remaining = deadline - loop.time()
            if remaining > 0.05:
                end_label = str(args.get("to_label") or "").strip() or (
                    f"destination of {target}" if target else "drag destination"
                )
                if not is_canvas_dismiss_label(end_label):
                    end_refined, _, _ = await _refine_box_detailed(
                        image,
                        end_box,
                        end_label,
                        model_call,
                        timeout=remaining,
                        context=context,
                        max_edge=max_edge,
                        deadline=deadline,
                        allow_wide=not tight_only,
                        allow_full_window=not tight_only,
                        process_name=process_name,
                    )
                    if end_refined is not None:
                        ey0, ex0, ey1, ex1 = end_refined
                        updated["to_box_2d"] = [ey0, ex0, ey1, ex1]
                        updated["to_point_2d"] = [(ey0 + ey1) * 0.5, (ex0 + ex1) * 0.5]
                        updated.pop("end_point_2d", None)
                        for k in ("x2", "y2", "end_x", "end_y"):
                            updated.pop(k, None)

    if outcome is None and updated == args:
        return args, None
    return updated, outcome
