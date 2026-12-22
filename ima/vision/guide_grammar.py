# Adapted from walidboulanouar/freefall (MIT License)
"""Read-only Guide Mode screen annotation grammar, lenient parser, and DPI rect mapper."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

MAX_ANNOTATIONS = 24
MAX_LABEL_LENGTH = 120
MAX_STEP = 99
MAX_WIDTH = 24
MIN_ALPHA = 0x40
GRID_MAX = 1000
COORDINATE_SPACES = ("norm1000", "pixels", "screen")

# Antigravity-extension high-contrast annotation palette
GUIDE_COLORS: dict[str, str] = {
    "blue": "#3B82F6",
    "cyan": "#06B6D4",
    "purple": "#8B5CF6",
    "gold": "#F59E0B",
    "coral": "#EF4444",
    "red": "#EF4444",
    "orange": "#F97316",
    "yellow": "#EAB308",
    "green": "#22C55E",
    "mint": "#10B981",
    "teal": "#14B8A6",
    "indigo": "#6366F1",
    "pink": "#EC4899",
    "white": "#ECEEF2",
    "gray": "#94A3B8",
    "grey": "#94A3B8",
    "black": "#18191C",
}
DEFAULT_COLOR = GUIDE_COLORS["blue"]

_DEFAULT_KIND_COLORS: dict[str, str] = {
    "point": GUIDE_COLORS["blue"],
    "box": GUIDE_COLORS["blue"],
    "highlight": GUIDE_COLORS["gold"],
    "circle": GUIDE_COLORS["blue"],
    "arrow": GUIDE_COLORS["coral"],
    "step": GUIDE_COLORS["blue"],
    "label": GUIDE_COLORS["blue"],
    "erase": DEFAULT_COLOR,
    "clear": DEFAULT_COLOR,
}

_VERB_ALIASES: dict[str, str] = {
    "rect": "box",
    "rectangle": "box",
    "frame": "box",
    "badge": "step",
    "eraser": "erase",
    "tag": "label",
    "callout": "label",
    "dot": "point",
    "pin": "point",
}

_CONTROL_KINDS = frozenset({"erase", "clear"})

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?")
_FUNC_HEAD_RE = re.compile(r"^([A-Za-z_]+)\(")
_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s,"\']+')
_SEP_RE = re.compile(r"[\s,]*")
_FENCE_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_SMART_QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})

# Never display marks prompting the user for credentials/codes on screen
_ASKS_SECRET_RE = re.compile(
    r"\b(?:enter|type|give|send|share|tell|provide|paste|input|write|re-?enter|confirm|submit|say|read out|"
    r"what(?:'s| is))\b[^.\n]{0,30}?\b(?:password|passcode|passphrase|pin|"
    r"(?:verification|security|one[- ]time|2fa|login|sms|authentication) code)s?\b",
    re.IGNORECASE,
)
_MD_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(([^)\n]*)\)")
_AUTOLINK_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9+.-]*:[^>\s]*)>")


class AnnotationKind(str, Enum):
    """Supported read-only Guide Mode visual primitives."""

    POINT = "point"
    BOX = "box"
    HIGHLIGHT = "highlight"
    CIRCLE = "circle"
    ARROW = "arrow"
    STEP = "step"
    LABEL = "label"
    ERASE = "erase"
    CLEAR = "clear"


@dataclass(frozen=True, slots=True)
class GuideAnnotation:
    """Single parsed or mapped visual guidance annotation."""

    kind: AnnotationKind
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    r: float = 0.0
    x1: float = 0.0
    y1: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    step: int = 1
    label: str = ""
    color: str = DEFAULT_COLOR
    id: str | None = None
    width: int = 3
    keep: bool = False
    straight: bool = False
    space: str = "norm1000"
    raw: str = ""
    element_id: str | None = None


ANNOTATE_SCREEN_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "annotate_screen",
        "description": (
            "Draw read-only visual annotations (boxes, highlights, circles, points, arrows, "
            "numbered steps, and short labels) over the captured window to guide the user "
            "without clicking or modifying anything. Whenever the target button, toolbar icon, "
            "tab, menu, or control appears in 'Visible UI controls', ALWAYS pass its exact "
            "element_id (e.g. '#24') instead of guessing coordinates. Otherwise pass tight "
            "box_2d: [ymin, xmin, ymax, xmax] (or point_2d: [y, x]) in 0-1000 normalized coordinates. "
            "For schematic/canvas components, box the component symbol/body (e.g. the resistor zig-zag), "
            "NOT its reference designator or value label, unless the user explicitly asks about the label. "
            "After inspect_region, you may set zoom_relative: true to give coordinates relative to the zoomed crop."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "annotations": {
                    "type": "array",
                    "maxItems": MAX_ANNOTATIONS,
                    "description": f"Up to {MAX_ANNOTATIONS} visual annotations to display on screen.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": [k.value for k in AnnotationKind],
                                "description": "Annotation primitive type.",
                            },
                            "element_id": {
                                "type": "string",
                                "description": (
                                    "Exact UI control ID (e.g. '#24') from the 'Visible UI controls' list. "
                                    "ALWAYS use element_id instead of box_2d whenever the target button, "
                                    "toolbar icon, tab, menu, or input is in that list."
                                ),
                            },
                            "box_2d": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "description": (
                                    "Bounding box [ymin, xmin, ymax, xmax] in 0-1000 normalized coordinates "
                                    "(0=top/left, 1000=bottom/right). Use for schematic/canvas regions not in Visible UI controls; "
                                    "box the component symbol/body (e.g. resistor zig-zag), not its reference designator or value text."
                                ),
                            },
                            "point_2d": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "description": (
                                    "Target point [y, x] in 0-1000 normalized coordinates (0=top/left, 1000=bottom/right). "
                                    "For schematic/canvas components, point at the symbol/body, not its text label."
                                ),
                            },
                            "zoom_relative": {
                                "type": "boolean",
                                "description": (
                                    "Set true when box_2d/point_2d/arrow coords are 0-1000 relative to the most recent "
                                    "inspect_region zoomed crop; IMA maps them back to full-window coordinates."
                                ),
                            },
                            "x1": {"type": "number", "description": "Arrow start X (0-1000 normalized)."},
                            "y1": {"type": "number", "description": "Arrow start Y (0-1000 normalized)."},
                            "x2": {"type": "number", "description": "Arrow end X (0-1000 normalized)."},
                            "y2": {"type": "number", "description": "Arrow end Y (0-1000 normalized)."},
                            "step": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": MAX_STEP,
                                "description": "Badge number 1-99 (step).",
                            },
                            "label": {
                                "type": "string",
                                "maxLength": MAX_LABEL_LENGTH,
                                "description": "Short text label or callout.",
                            },
                            "color": {
                                "type": "string",
                                "description": "Named palette color (cyan, purple, gold, coral, green, ...) or #RRGGBB.",
                            },
                            "id": {
                                "type": "string",
                                "description": "Optional identifier (1-24 chars) to replace or erase a specific mark.",
                            },
                            "width": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": MAX_WIDTH,
                                "description": "Stroke width in px (1-24).",
                            },
                            "keep": {
                                "type": "boolean",
                                "description": "Keep visible until explicitly cleared or erased.",
                            },
                            "straight": {
                                "type": "boolean",
                                "description": "Draw a straight arrow instead of a gentle curve.",
                            },
                        },
                        "required": ["type"],
                    },
                },
            },
            "required": ["annotations"],
        },
    },
}

INSPECT_REGION_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "inspect_region",
        "description": (
            "Zoom into a region of the captured window at full native resolution so you can "
            "read small labels, schematic pins, or tiny icons accurately before calling annotate_screen "
            "or precise GUI actions (click, double_click, right_click, move_mouse, drag) on small/dense targets."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "box_2d": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Region [ymin, xmin, ymax, xmax] in 0-1000 normalized coordinates to zoom into.",
                },
                "reason": {
                    "type": "string",
                    "description": "Short note of what detail you are zooming in to inspect.",
                },
            },
            "required": ["box_2d"],
        },
    },
}


def asks_for_secret(text: str) -> bool:
    """Return True if text attempts to solicit a password, PIN, or 2FA code."""
    return bool(_ASKS_SECRET_RE.search(text))


def strip_links(text: str) -> str:
    """Strip Markdown links and autolinks down to plain label text."""
    return _AUTOLINK_RE.sub(r"\1", _MD_LINK_RE.sub(r"\1", text))


def resolve_color(color: str | None, *, default: str = DEFAULT_COLOR) -> str:
    """Normalize a named palette color or #RRGGBB[AA] hex into a valid hex string."""
    if not color or not isinstance(color, str):
        return default
    raw = color.strip()
    low = raw.lower()
    if low in GUIDE_COLORS:
        return GUIDE_COLORS[low]
    if _HEX_RE.fullmatch(raw):
        if len(raw) == 9:
            alpha = int(raw[7:], 16)
            if alpha < MIN_ALPHA:
                return f"{raw[:7].upper()}{MIN_ALPHA:02X}"
        return raw.upper()
    return default


def _sanitize_label(text: str | None) -> str | None:
    """Normalize, link-strip, and length-cap label text; return None if unsafe."""
    if not text:
        return ""
    cleaned = strip_links(str(text))
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    cleaned = "".join(ch for ch in cleaned if ch.isprintable())
    if not cleaned:
        return ""
    if asks_for_secret(cleaned):
        return None
    if len(cleaned) > MAX_LABEL_LENGTH:
        cleaned = cleaned[: MAX_LABEL_LENGTH - 1].rstrip() + "…"
    return cleaned


def _unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
        out: list[str] = []
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": " ", "t": " ", '"': '"', "'": "'", "\\": "\\"}.get(nxt, nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _is_quoted(tok: str) -> bool:
    return len(tok) >= 2 and tok[0] in "\"'" and tok[-1] == tok[0]


def _parse_float(tok: Any) -> float | None:
    if isinstance(tok, bool):
        return None
    if isinstance(tok, (int, float)):
        val = float(tok)
    elif isinstance(tok, str) and _NUM_RE.fullmatch(tok.strip()):
        val = float(tok.strip())
    else:
        return None
    if not (-1e9 <= val <= 1e9):
        return None
    return val


_PIXEL_COORD_BOUND = 16384.0


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _clamp_point(x: float, y: float, space: str) -> tuple[float, float]:
    if space == "norm1000":
        return (_clamp(x, 0.0, float(GRID_MAX)), _clamp(y, 0.0, float(GRID_MAX)))
    return (_clamp(x, -_PIXEL_COORD_BOUND, _PIXEL_COORD_BOUND), _clamp(y, -_PIXEL_COORD_BOUND, _PIXEL_COORD_BOUND))


def _clamp_rect(x: float, y: float, w: float, h: float, space: str) -> tuple[float, float, float, float]:
    if space == "norm1000":
        cx = _clamp(x, 0.0, float(GRID_MAX - 1))
        cy = _clamp(y, 0.0, float(GRID_MAX - 1))
        cw = _clamp(w, 1.0, float(GRID_MAX) - cx)
        ch = _clamp(h, 1.0, float(GRID_MAX) - cy)
        return (cx, cy, cw, ch)
    return (
        _clamp(x, -_PIXEL_COORD_BOUND, _PIXEL_COORD_BOUND),
        _clamp(y, -_PIXEL_COORD_BOUND, _PIXEL_COORD_BOUND),
        _clamp(w, 1.0, _PIXEL_COORD_BOUND * 2.0),
        _clamp(h, 1.0, _PIXEL_COORD_BOUND * 2.0),
    )


def _clamp_circle(x: float, y: float, r: float, space: str) -> tuple[float, float, float]:
    cx, cy = _clamp_point(x, y, space)
    cr = _clamp(r, 1.0, float(GRID_MAX)) if space == "norm1000" else _clamp(r, 1.0, _PIXEL_COORD_BOUND)
    return (cx, cy, cr)


def _normalize_kind(raw_kind: str) -> AnnotationKind | None:
    low = raw_kind.strip().lower()
    low = _VERB_ALIASES.get(low, low)
    try:
        return AnnotationKind(low)
    except ValueError:
        return None


def _valid_id(raw_id: Any) -> str | None:
    if not isinstance(raw_id, str):
        return None
    clean = raw_id.strip().lstrip("@")
    return clean if _ID_RE.fullmatch(clean) else None


def _tokenize(rest: str) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        m_sep = _SEP_RE.match(rest, i)
        i = m_sep.end() if m_sep else i
        if i >= n:
            break
        m = _TOKEN_RE.match(rest, i)
        if not m:
            break
        out.append(m.group(0))
        i = m.end()
    return out


def _unwrap_func_call(s: str) -> str:
    m = _FUNC_HEAD_RE.match(s)
    if not m:
        return s
    quote_ch: str | None = None
    escaped = False
    for idx in range(m.end(), len(s)):
        ch = s[idx]
        if escaped:
            escaped = False
            continue
        if quote_ch is not None:
            if ch == "\\":
                escaped = True
            elif ch == quote_ch:
                quote_ch = None
            continue
        if ch in ('"', "'"):
            quote_ch = ch
        elif ch == ")":
            inner = s[m.end() : idx].strip()
            tail = s[idx + 1 :].strip().lstrip(";").strip()
            return f"{m.group(1)} {inner} {tail}".strip()
    return s


def _clean_line(line: str) -> str:
    s = line.translate(_SMART_QUOTES).strip()
    s = _BULLET_PREFIX_RE.sub("", s, count=1)
    s = s.strip("`").strip()
    s = _unwrap_func_call(s)
    return s.strip()


def _parse_options(tokens: Sequence[str], kind: AnnotationKind) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    for tok in tokens:
        low = tok.lower()
        key, eq, value = tok.partition("=")
        k_low = key.lower()
        if tok.startswith("@"):
            ident = _valid_id(tok)
            if ident:
                opts["id"] = ident
        elif eq and k_low == "id":
            ident = _valid_id(value)
            if ident:
                opts["id"] = ident
        elif not eq and low == "keep":
            opts["keep"] = True
        elif not eq and low == "straight" and kind == AnnotationKind.ARROW:
            opts["straight"] = True
        elif eq and k_low in ("color", "colour"):
            opts["color"] = resolve_color(value, default=_DEFAULT_KIND_COLORS[kind.value])
        elif not eq and low in GUIDE_COLORS:
            opts["color"] = GUIDE_COLORS[low]
        elif not eq and _HEX_RE.fullmatch(tok):
            opts["color"] = resolve_color(tok, default=_DEFAULT_KIND_COLORS[kind.value])
        elif eq and k_low == "width":
            w_val = _parse_float(value)
            if w_val is not None:
                opts["width"] = int(_clamp(round(w_val), 1, MAX_WIDTH))
        elif eq and k_low == "keep":
            opts["keep"] = value.strip().lower() in ("1", "true", "yes")
        elif eq and k_low == "straight" and kind == AnnotationKind.ARROW:
            opts["straight"] = value.strip().lower() in ("1", "true", "yes")
    return opts


def _is_option_token(tok: str) -> bool:
    low = tok.lower()
    if tok.startswith("@") or low in ("keep", "straight") or low in GUIDE_COLORS:
        return True
    if _HEX_RE.fullmatch(tok):
        return True
    key, eq, _ = tok.partition("=")
    return bool(eq and key.lower() in ("id", "color", "colour", "width", "keep", "straight"))


def _parse_box_2d(raw: Any, space: str) -> tuple[float, float, float, float] | None:
    """Parse Gemini native box_2d=[ymin, xmin, ymax, xmax] into clamped (x, y, w, h)."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    nums = [_parse_float(v) for v in raw]
    if any(v is None for v in nums):
        return None
    y0, x0, y1, x1 = (float(nums[0]), float(nums[1]), float(nums[2]), float(nums[3]))  # type: ignore[arg-type]
    ymin, ymax = (y0, y1) if y0 <= y1 else (y1, y0)
    xmin, xmax = (x0, x1) if x0 <= x1 else (x1, x0)
    return _clamp_rect(xmin, ymin, max(1.0, xmax - xmin), max(1.0, ymax - ymin), space)


def _parse_point_2d(raw: Any, space: str) -> tuple[float, float] | None:
    """Parse Gemini native point_2d=[y, x] into clamped (x, y)."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    fy = _parse_float(raw[0])
    fx = _parse_float(raw[1])
    if fy is None or fx is None:
        return None
    return _clamp_point(fx, fy, space)


def parse_annotation_dict(
    item: dict[str, Any],
    *,
    space: str = "norm1000",
    raw: str = "",
) -> GuideAnnotation | None:
    """Parse a structured annotation dictionary (e.g. from tool call JSON)."""
    if not isinstance(item, dict):
        return None
    if space not in ("norm1000", "pixels"):
        raise ValueError(f"Unsupported parse space {space!r}")

    raw_kind = item.get("type") or item.get("kind") or item.get("op") or item.get("verb") or item.get("action")
    if not isinstance(raw_kind, str):
        return None
    kind = _normalize_kind(raw_kind)
    if kind is None:
        return None

    item_space = str(item.get("coordinate_space") or item.get("space") or space).lower()
    if item_space not in ("norm1000", "pixels"):
        item_space = space

    default_color = _DEFAULT_KIND_COLORS[kind.value]
    color = resolve_color(item.get("color") or item.get("colour"), default=default_color)
    ident = _valid_id(item.get("id"))
    raw_width = _parse_float(item.get("width"))
    width = int(_clamp(round(raw_width), 1, MAX_WIDTH)) if raw_width is not None else 3
    keep = bool(item.get("keep", False))
    straight = bool(item.get("straight", False)) if kind == AnnotationKind.ARROW else False

    raw_label = item.get("label") if item.get("label") is not None else item.get("text")
    label = _sanitize_label(raw_label)
    if label is None:
        return None

    if kind == AnnotationKind.CLEAR:
        return GuideAnnotation(kind=kind, color=color, space=item_space, raw=raw)

    box_rect = _parse_box_2d(item.get("box_2d"), item_space)
    pt_2d = _parse_point_2d(item.get("point_2d"), item_space)
    raw_el_id = item.get("element_id")
    element_id: str | None = None
    if raw_el_id is not None and str(raw_el_id).strip():
        el_s = str(raw_el_id).strip()
        if re.fullmatch(r"#?\d{1,4}", el_s):
            element_id = el_s if el_s.startswith("#") else f"#{el_s}"

    if kind == AnnotationKind.ERASE:
        if ident is not None:
            return GuideAnnotation(kind=kind, id=ident, color=color, space=item_space, raw=raw)
        if box_rect is not None:
            cx, cy, cw, ch = box_rect
            return GuideAnnotation(
                kind=kind, x=cx, y=cy, w=cw, h=ch, color=color, space=item_space, raw=raw
            )
        fx, fy, fw, fh = (_parse_float(item.get(k)) for k in ("x", "y", "w", "h"))
        if fw is None:
            fw = _parse_float(item.get("width_px"))
        if fh is None:
            fh = _parse_float(item.get("height_px"))
        if fx is None or fy is None or fw is None or fh is None:
            return None
        cx, cy, cw, ch = _clamp_rect(fx, fy, fw, fh, item_space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, w=cw, h=ch, color=color, space=item_space, raw=raw
        )

    if element_id is not None and kind not in _CONTROL_KINDS:
        step_num = 1
        if kind == AnnotationKind.STEP:
            fstep = _parse_float(item.get("step") if item.get("step") is not None else item.get("n"))
            if fstep is not None:
                step_num = int(_clamp(round(fstep), 1, MAX_STEP))
        if kind == AnnotationKind.LABEL and not label:
            return None
        return GuideAnnotation(
            kind=kind,
            step=step_num,
            label=label,
            color=color,
            id=ident,
            width=width,
            keep=keep,
            straight=straight,
            space=item_space,
            raw=raw,
            element_id=element_id,
        )

    if kind == AnnotationKind.POINT:
        if box_rect is not None:
            cx, cy = _clamp_point(box_rect[0] + box_rect[2] * 0.5, box_rect[1] + box_rect[3] * 0.5, item_space)
        elif pt_2d is not None:
            cx, cy = pt_2d
        else:
            fx = _parse_float(item.get("x"))
            fy = _parse_float(item.get("y"))
            if fx is None or fy is None:
                return None
            cx, cy = _clamp_point(fx, fy, item_space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, label=label, color=color, id=ident, width=width,
            keep=keep, space=item_space, raw=raw,
        )

    if kind in (AnnotationKind.BOX, AnnotationKind.HIGHLIGHT):
        if box_rect is not None:
            cx, cy, cw, ch = box_rect
        else:
            fx = _parse_float(item.get("x"))
            fy = _parse_float(item.get("y"))
            fw = _parse_float(item.get("w"))
            fh = _parse_float(item.get("h"))
            if fx is None or fy is None or fw is None or fh is None:
                return None
            cx, cy, cw, ch = _clamp_rect(fx, fy, fw, fh, item_space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, w=cw, h=ch, label=label, color=color, id=ident,
            width=width, keep=keep, space=item_space, raw=raw,
        )

    if kind == AnnotationKind.CIRCLE:
        fr = _parse_float(item.get("r"))
        if fr is None:
            fr = _parse_float(item.get("radius"))
        if box_rect is not None:
            cx = box_rect[0] + box_rect[2] * 0.5
            cy = box_rect[1] + box_rect[3] * 0.5
            cr_val = fr if fr is not None else max(12.0, max(box_rect[2], box_rect[3]) * 0.6)
            cx, cy, cr = _clamp_circle(cx, cy, cr_val, item_space)
        elif pt_2d is not None:
            cx, cy, cr = _clamp_circle(pt_2d[0], pt_2d[1], fr if fr is not None else 32.0, item_space)
        else:
            fx = _parse_float(item.get("x"))
            fy = _parse_float(item.get("y"))
            if fx is None or fy is None or fr is None:
                return None
            cx, cy, cr = _clamp_circle(fx, fy, fr, item_space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, r=cr, label=label, color=color, id=ident,
            width=width, keep=keep, space=item_space, raw=raw,
        )

    if kind == AnnotationKind.ARROW:
        fx1 = _parse_float(item.get("x1"))
        fy1 = _parse_float(item.get("y1"))
        fx2 = _parse_float(item.get("x2"))
        fy2 = _parse_float(item.get("y2"))
        if fx1 is not None and fy1 is not None and fx2 is not None and fy2 is not None:
            cx1, cy1 = _clamp_point(fx1, fy1, item_space)
            cx2, cy2 = _clamp_point(fx2, fy2, item_space)
        elif box_rect is not None:
            tx = box_rect[0] + box_rect[2] * 0.5
            ty = box_rect[1] + box_rect[3] * 0.5
            offset = 75.0 if item_space == "norm1000" else 80.0
            sx = box_rect[0] - offset if box_rect[0] >= offset else box_rect[0] + box_rect[2] + offset
            sy = box_rect[1] - offset if box_rect[1] >= offset else box_rect[1] + box_rect[3] + offset
            cx1, cy1 = _clamp_point(sx, sy, item_space)
            cx2, cy2 = _clamp_point(tx, ty, item_space)
        elif pt_2d is not None:
            offset = 75.0 if item_space == "norm1000" else 80.0
            sx = pt_2d[0] - offset if pt_2d[0] >= offset else pt_2d[0] + offset
            sy = pt_2d[1] - offset if pt_2d[1] >= offset else pt_2d[1] + offset
            cx1, cy1 = _clamp_point(sx, sy, item_space)
            cx2, cy2 = pt_2d
        else:
            return None
        return GuideAnnotation(
            kind=kind, x1=cx1, y1=cy1, x2=cx2, y2=cy2, label=label, color=color,
            id=ident, width=width, keep=keep, straight=straight, space=item_space, raw=raw,
        )

    if kind == AnnotationKind.STEP:
        fstep = _parse_float(item.get("step") if item.get("step") is not None else item.get("n"))
        if fstep is None:
            fstep = 1.0
        if box_rect is not None:
            cx, cy = _clamp_point(box_rect[0] + box_rect[2] * 0.5, box_rect[1] + box_rect[3] * 0.5, item_space)
        elif pt_2d is not None:
            cx, cy = pt_2d
        else:
            fx = _parse_float(item.get("x"))
            fy = _parse_float(item.get("y"))
            if fx is None or fy is None:
                return None
            cx, cy = _clamp_point(fx, fy, item_space)
        step_num = int(_clamp(round(fstep), 1, MAX_STEP))
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, step=step_num, label=label, color=color,
            id=ident, width=width, keep=keep, space=item_space, raw=raw,
        )

    if kind == AnnotationKind.LABEL:
        if not label:
            return None
        if box_rect is not None:
            label_y = max(0.0, box_rect[1] - 18.0) if item_space == "norm1000" else box_rect[1] - 18.0
            cx, cy = _clamp_point(box_rect[0], label_y, item_space)
        elif pt_2d is not None:
            cx, cy = pt_2d
        else:
            fx = _parse_float(item.get("x"))
            fy = _parse_float(item.get("y"))
            if fx is None or fy is None:
                return None
            cx, cy = _clamp_point(fx, fy, item_space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, label=label, color=color, id=ident,
            width=width, keep=keep, space=item_space, raw=raw,
        )

    return None


def parse_annotation_line(line: str, *, space: str = "norm1000") -> GuideAnnotation | None:
    """Parse one messy text/JSON line into a GuideAnnotation, or None for prose/invalid lines."""
    if space not in ("norm1000", "pixels"):
        raise ValueError(f"Unsupported parse space {space!r}")
    if not line or not line.strip():
        return None

    cleaned = _clean_line(line)
    if not cleaned:
        return None

    # Single-line JSON object
    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            return parse_annotation_dict(obj, space=space, raw=line)

    parts = cleaned.split(None, 1)
    verb_word = parts[0].rstrip(":")
    rest = parts[1].strip() if len(parts) > 1 else ""

    # Optional "ink " prefix from freefall line grammar
    if verb_word.lower() == "ink" and rest:
        parts = rest.split(None, 1)
        verb_word = parts[0].rstrip(":")
        rest = parts[1].strip() if len(parts) > 1 else ""

    kind = _normalize_kind(verb_word)
    if kind is None:
        return None

    if kind == AnnotationKind.CLEAR:
        # Ignore capitalized prose like "Clear the form first"
        if rest and verb_word[:1].isupper():
            return None
        if rest and not all(_is_option_token(t) for t in _tokenize(rest)):
            return None
        return GuideAnnotation(kind=kind, color=_DEFAULT_KIND_COLORS["clear"], space=space, raw=line)

    toks = _tokenize(rest)
    if not toks:
        return None

    # Support key=val line syntax: e.g. `box x=100 y=200 w=50 h=30 label="Save"`
    if any(
        t.partition("=")[0].lower() in ("x", "y", "w", "h", "r", "x1", "y1", "x2", "y2", "step", "n")
        for t in toks
        if "=" in t
    ):
        kv_dict: dict[str, Any] = {"type": kind.value}
        for tok in toks:
            if tok.startswith("@"):
                kv_dict["id"] = tok[1:]
                continue
            k, eq, v = tok.partition("=")
            if eq:
                kl = k.lower()
                kv_dict[kl] = _unquote(v) if _is_quoted(v) else v
            elif tok.lower() in GUIDE_COLORS or _HEX_RE.fullmatch(tok):
                kv_dict["color"] = tok
            elif tok.lower() == "keep":
                kv_dict["keep"] = True
            elif tok.lower() == "straight":
                kv_dict["straight"] = True
        return parse_annotation_dict(kv_dict, space=space, raw=line)

    # Positional parsing
    idx = 0
    nums: list[float] = []
    while idx < len(toks) and (val := _parse_float(toks[idx])) is not None:
        nums.append(val)
        idx += 1

    # Ignore prose like "Step 1: Open settings" or "Label the chart"
    if not nums and not (kind == AnnotationKind.ERASE and (toks[0].startswith("@") or toks[0].lower().startswith("id="))):
        return None

    label_text = ""
    if idx < len(toks) and _is_quoted(toks[idx]):
        sanitized = _sanitize_label(_unquote(toks[idx]))
        if sanitized is None:
            return None
        label_text = sanitized
        idx += 1
    elif kind == AnnotationKind.LABEL and idx < len(toks):
        # Lenient unquoted text before trailing options
        text_parts: list[str] = []
        while idx < len(toks) and not _is_option_token(toks[idx]):
            text_parts.append(toks[idx])
            idx += 1
        sanitized = _sanitize_label(" ".join(text_parts))
        if sanitized is None:
            return None
        label_text = sanitized

    opts = _parse_options(toks[idx:], kind)
    color = opts.get("color", _DEFAULT_KIND_COLORS[kind.value])
    ident = opts.get("id")
    width = opts.get("width", 3)
    keep = bool(opts.get("keep", False))
    straight = bool(opts.get("straight", False))

    if kind == AnnotationKind.ERASE:
        if ident is not None and not nums:
            return GuideAnnotation(kind=kind, id=ident, color=color, space=space, raw=line)
        if len(nums) == 4:
            cx, cy, cw, ch = _clamp_rect(nums[0], nums[1], nums[2], nums[3], space)
            return GuideAnnotation(kind=kind, x=cx, y=cy, w=cw, h=ch, color=color, space=space, raw=line)
        return None

    if kind == AnnotationKind.POINT:
        if len(nums) != 2:
            return None
        cx, cy = _clamp_point(nums[0], nums[1], space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, label=label_text, color=color, id=ident,
            width=width, keep=keep, space=space, raw=line,
        )

    if kind in (AnnotationKind.BOX, AnnotationKind.HIGHLIGHT):
        if len(nums) != 4:
            return None
        cx, cy, cw, ch = _clamp_rect(nums[0], nums[1], nums[2], nums[3], space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, w=cw, h=ch, label=label_text, color=color,
            id=ident, width=width, keep=keep, space=space, raw=line,
        )

    if kind == AnnotationKind.CIRCLE:
        if len(nums) != 3:
            return None
        cx, cy, cr = _clamp_circle(nums[0], nums[1], nums[2], space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, r=cr, label=label_text, color=color,
            id=ident, width=width, keep=keep, space=space, raw=line,
        )

    if kind == AnnotationKind.ARROW:
        if len(nums) != 4:
            return None
        cx1, cy1 = _clamp_point(nums[0], nums[1], space)
        cx2, cy2 = _clamp_point(nums[2], nums[3], space)
        return GuideAnnotation(
            kind=kind, x1=cx1, y1=cy1, x2=cx2, y2=cy2, label=label_text,
            color=color, id=ident, width=width, keep=keep, straight=straight,
            space=space, raw=line,
        )

    if kind == AnnotationKind.STEP:
        if len(nums) != 3:
            return None
        step_num = int(_clamp(round(nums[0]), 1, MAX_STEP))
        cx, cy = _clamp_point(nums[1], nums[2], space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, step=step_num, label=label_text,
            color=color, id=ident, width=width, keep=keep, space=space, raw=line,
        )

    if kind == AnnotationKind.LABEL:
        if len(nums) != 2 or not label_text:
            return None
        cx, cy = _clamp_point(nums[0], nums[1], space)
        return GuideAnnotation(
            kind=kind, x=cx, y=cy, label=label_text, color=color,
            id=ident, width=width, keep=keep, space=space, raw=line,
        )

    return None


def _apply_shape_cap(items: Sequence[GuideAnnotation], max_shapes: int) -> list[GuideAnnotation]:
    """Enforce max drawable shape cap while preserving control operations."""
    limit = max(0, int(max_shapes))
    out: list[GuideAnnotation] = []
    drawable_count = 0
    for ann in items:
        if ann.kind == AnnotationKind.CLEAR:
            drawable_count = 0
            out.append(ann)
        elif ann.kind == AnnotationKind.ERASE:
            out.append(ann)
        else:
            if drawable_count < limit:
                out.append(ann)
                drawable_count += 1
    return out


def _parse_json_payload(payload: Any, *, space: str) -> list[GuideAnnotation]:
    items: list[Any]
    effective_space = space
    if isinstance(payload, dict):
        if "annotations" in payload and isinstance(payload["annotations"], list):
            items = payload["annotations"]
            raw_space = payload.get("coordinate_space") or payload.get("space")
            if isinstance(raw_space, str) and raw_space.lower() in ("norm1000", "pixels"):
                effective_space = raw_space.lower()
        else:
            items = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    parsed: list[GuideAnnotation] = []
    for entry in items:
        if isinstance(entry, dict):
            ann = parse_annotation_dict(entry, space=effective_space)
            if ann is not None:
                parsed.append(ann)
        elif isinstance(entry, str):
            ann = parse_annotation_line(entry, space=effective_space)
            if ann is not None:
                parsed.append(ann)
    return parsed


def parse_annotations(
    source: str | dict[str, Any] | list[Any],
    *,
    space: str = "norm1000",
    max_shapes: int = MAX_ANNOTATIONS,
) -> list[GuideAnnotation]:
    """Leniently parse LLM text, JSON, tool-call payloads, or lists into capped GuideAnnotations."""
    if space not in ("norm1000", "pixels"):
        raise ValueError(f"Unsupported parse space {space!r}")

    if isinstance(source, (dict, list)):
        return _apply_shape_cap(_parse_json_payload(source, space=space), max_shapes)

    if not isinstance(source, str) or not source.strip():
        return []

    stripped = source.strip()

    # Whole-string JSON object or array
    if stripped[0] in "{[":
        try:
            payload = json.loads(stripped)
            return _apply_shape_cap(_parse_json_payload(payload, space=space), max_shapes)
        except json.JSONDecodeError:
            pass

    # Embedded ```json ... ``` blocks
    json_matches = _FENCE_JSON_RE.findall(stripped)
    if json_matches:
        collected: list[GuideAnnotation] = []
        parsed_any_json = False
        for block in json_matches:
            block_str = block.strip()
            if not block_str:
                continue
            try:
                payload = json.loads(block_str)
                collected.extend(_parse_json_payload(payload, space=space))
                parsed_any_json = True
            except json.JSONDecodeError:
                continue
        if parsed_any_json:
            return _apply_shape_cap(collected, max_shapes)

    # Line-by-line fallback (tolerates bullets, fences, prose, inline JSONL)
    results: list[GuideAnnotation] = []
    for raw_line in stripped.splitlines():
        line_s = raw_line.strip()
        if not line_s or line_s.startswith("```"):
            # Handle single-line fenced command like ```box 10 20 30 40```
            if line_s.startswith("```") and line_s.endswith("```") and len(line_s) > 6:
                inner = line_s[3:-3].strip()
                ann = parse_annotation_line(inner, space=space)
                if ann is not None:
                    results.append(ann)
            continue
        ann = parse_annotation_line(line_s, space=space)
        if ann is not None:
            results.append(ann)

    return _apply_shape_cap(results, max_shapes)


def rect_from_window_bounds(bounds: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Convert Win32 (left, top, right, bottom) bounds into (left, top, width, height)."""
    left, top, right, bottom = bounds
    return (int(left), int(top), max(1, int(right) - int(left)), max(1, int(bottom) - int(top)))


def map_annotation_to_rect(
    ann: GuideAnnotation,
    target_rect: tuple[float, float, float, float],
    *,
    dpi_scale: float = 1.0,
    source_size: tuple[float, float] | None = None,
) -> GuideAnnotation:
    """Map an annotation from norm1000 or image pixels onto a target (left, top, width, height) rect in DIPs."""
    if ann.space == "screen":
        return ann

    left, top, width, height = target_rect
    win_w = max(1.0, float(width))
    win_h = max(1.0, float(height))
    scale = max(0.25, float(dpi_scale))

    if ann.kind == AnnotationKind.CLEAR or (ann.kind == AnnotationKind.ERASE and ann.id is not None):
        return replace(ann, space="screen")

    if ann.space == "norm1000":
        def map_x(val: float) -> float:
            return (float(left) + (_clamp(val, 0.0, float(GRID_MAX)) / float(GRID_MAX)) * win_w) / scale

        def map_y(val: float) -> float:
            return (float(top) + (_clamp(val, 0.0, float(GRID_MAX)) / float(GRID_MAX)) * win_h) / scale

        def map_w(val: float, origin_x: float) -> float:
            avail = float(GRID_MAX) - _clamp(origin_x, 0.0, float(GRID_MAX - 1))
            nw = _clamp(val, 1.0, max(1.0, avail))
            return max(1.0, ((nw / float(GRID_MAX)) * win_w) / scale)

        def map_h(val: float, origin_y: float) -> float:
            avail = float(GRID_MAX) - _clamp(origin_y, 0.0, float(GRID_MAX - 1))
            nh = _clamp(val, 1.0, max(1.0, avail))
            return max(1.0, ((nh / float(GRID_MAX)) * win_h) / scale)

        def map_r(val: float) -> float:
            nr = _clamp(val, 1.0, float(GRID_MAX))
            mean_side = (win_w + win_h) * 0.5
            return max(1.0, ((nr / float(GRID_MAX)) * mean_side) / scale)
    else:
        # Image/window-relative pixels
        if source_size is not None and source_size[0] > 0 and source_size[1] > 0:
            src_w, src_h = float(source_size[0]), float(source_size[1])
        else:
            src_w, src_h = win_w, win_h
        sx = win_w / src_w
        sy = win_h / src_h

        def map_x(val: float) -> float:
            return (float(left) + _clamp(val, 0.0, src_w) * sx) / scale

        def map_y(val: float) -> float:
            return (float(top) + _clamp(val, 0.0, src_h) * sy) / scale

        def map_w(val: float, origin_x: float) -> float:
            avail = max(1.0, src_w - _clamp(origin_x, 0.0, max(0.0, src_w - 1.0)))
            return max(1.0, (_clamp(val, 1.0, avail) * sx) / scale)

        def map_h(val: float, origin_y: float) -> float:
            avail = max(1.0, src_h - _clamp(origin_y, 0.0, max(0.0, src_h - 1.0)))
            return max(1.0, (_clamp(val, 1.0, avail) * sy) / scale)

        def map_r(val: float) -> float:
            mean_s = (sx + sy) * 0.5
            return max(1.0, (_clamp(val, 1.0, max(src_w, src_h)) * mean_s) / scale)

    if ann.kind in (AnnotationKind.BOX, AnnotationKind.HIGHLIGHT, AnnotationKind.ERASE):
        cx = _clamp(ann.x, 0.0, float(GRID_MAX - 1)) if ann.space == "norm1000" else max(0.0, ann.x)
        cy = _clamp(ann.y, 0.0, float(GRID_MAX - 1)) if ann.space == "norm1000" else max(0.0, ann.y)
        return replace(
            ann,
            x=map_x(cx),
            y=map_y(cy),
            w=map_w(ann.w, cx),
            h=map_h(ann.h, cy),
            space="screen",
        )

    if ann.kind == AnnotationKind.CIRCLE:
        return replace(
            ann,
            x=map_x(ann.x),
            y=map_y(ann.y),
            r=map_r(ann.r),
            space="screen",
        )

    if ann.kind == AnnotationKind.ARROW:
        return replace(
            ann,
            x1=map_x(ann.x1),
            y1=map_y(ann.y1),
            x2=map_x(ann.x2),
            y2=map_y(ann.y2),
            space="screen",
        )

    return replace(
        ann,
        x=map_x(ann.x),
        y=map_y(ann.y),
        space="screen",
    )


def map_annotations_to_rect(
    annotations: Sequence[GuideAnnotation],
    target_rect: tuple[float, float, float, float],
    *,
    dpi_scale: float = 1.0,
    source_size: tuple[float, float] | None = None,
) -> list[GuideAnnotation]:
    """Map a sequence of annotations onto a target (left, top, width, height) rect in DIPs."""
    return [
        map_annotation_to_rect(ann, target_rect, dpi_scale=dpi_scale, source_size=source_size)
        for ann in annotations
    ]


def resolve_element_annotations(
    annotations: Sequence[GuideAnnotation],
    ui_elements: Any,
    *,
    dpi_scale: float = 1.0,
) -> list[GuideAnnotation]:
    """Resolve annotations referencing ui_elements (#N) into pixel-exact DIP screen coords."""
    if ui_elements is None:
        return list(annotations)
    scale = max(0.25, float(dpi_scale))
    resolved: list[GuideAnnotation] = []
    for ann in annotations:
        if not ann.element_id:
            resolved.append(ann)
            continue
        el = ui_elements.get(ann.element_id) if hasattr(ui_elements, "get") else None
        if el is None:
            # Drop unresolvable element-only marks instead of drawing at (0, 0)
            if ann.x == 0.0 and ann.y == 0.0 and ann.w == 0.0 and ann.h == 0.0 and ann.x2 == 0.0 and ann.y2 == 0.0:
                continue
            resolved.append(ann)
            continue

        left, top, width, height = el.rect
        dx = float(left) / scale
        dy = float(top) / scale
        dw = max(4.0, float(width) / scale)
        dh = max(4.0, float(height) / scale)
        cx = dx + dw * 0.5
        cy = dy + dh * 0.5

        if ann.kind in (AnnotationKind.BOX, AnnotationKind.HIGHLIGHT):
            resolved.append(replace(ann, x=dx, y=dy, w=dw, h=dh, space="screen"))
        elif ann.kind == AnnotationKind.CIRCLE:
            r = max(14.0, max(dw, dh) * 0.65)
            resolved.append(replace(ann, x=cx, y=cy, r=r, space="screen"))
        elif ann.kind == AnnotationKind.ARROW:
            sx = dx - 36.0 if dx < 0.0 else max(4.0, dx - 36.0)
            if dy < 0.0:
                sy = dy + dh + 28.0
            elif dy < 80.0:
                sy = max(4.0, dy + dh + 28.0)
            else:
                sy = max(4.0, dy - 32.0)
            resolved.append(replace(ann, x1=sx, y1=sy, x2=cx, y2=cy, space="screen"))
        elif ann.kind == AnnotationKind.LABEL:
            ly = dy + dh + 6.0 if dy < 36.0 else dy - 26.0
            resolved.append(replace(ann, x=dx, y=ly, space="screen"))
        else:
            # POINT or STEP centered directly on control
            resolved.append(replace(ann, x=cx, y=cy, space="screen"))
    return resolved
