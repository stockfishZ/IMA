# Adapted from walidboulanouar/freefall (MIT License)
"""Best-effort Windows UI Automation + MSAA interactive element table for pixel-exact Guide grounding."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Iterable, Iterator

from ima.rust_bridge import rust_module

MAX_UI_ELEMENTS = 250
MAX_PROMPT_ELEMENTS = 140
MAX_STATIC_TEXT_ELEMENTS = 30
MAX_ELEMENT_NAME_LEN = 80
MAX_ELEMENT_VALUE_LEN = 35
OCR_MERGE_MIN_UIA_CONTROLS = 8
DEFAULT_EXTRACT_TIMEOUT_MS = 250.0
_EDITABLE_ROLE_NAMES = frozenset({"Edit", "ComboBox"})
_PROMPT_HINT_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "that",
        "this",
        "then",
        "click",
        "press",
        "open",
        "type",
        "button",
        "field",
    }
)
_SENSITIVE_FIELD_KEYWORDS = (
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "secret",
    "api key",
    "apikey",
    "api_key",
    "access token",
    "auth token",
    "private key",
    "credit card",
    "card number",
    "cvv",
    "cvc",
    "security code",
    "ssn",
    "social security",
    "one-time",
    "otp",
    "2fa",
    "pin code",
    "enter pin",
)
_SENSITIVE_FIELD_TOKENS = frozenset({"pin", "pwd", "token", "totp"})
_NUDGE_COOLDOWN_S = 60.0
_NUDGE_RETRY_S = 5.0
_CHROMIUM_PROCESS_STEMS = frozenset(
    {"chrome", "msedge", "code", "cursor", "spotify", "discord", "electron", "brave", "arc"}
)
_nudge_last: dict[int, float] = {}
_UIA_SLOW_THRESHOLD_S = 1.2
_UIA_SLOW_BACKOFF_S = 60.0
_UIA_SLOW_MAX_ENTRIES = 256
_uia_slow_until: dict[int, float] = {}
_uia_slow_lock = threading.Lock()

_UIA_ROLE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50031: "SplitButton",
}

_UIA_INTERACTIVE_ROLES = frozenset(
    {
        50000,  # Button
        50002,  # CheckBox
        50003,  # ComboBox
        50004,  # Edit
        50005,  # Hyperlink
        50007,  # ListItem
        50011,  # MenuItem
        50013,  # RadioButton
        50019,  # TabItem
        50024,  # TreeItem
        50031,  # SplitButton
    }
)

_MSAA_ROLE_NAMES: dict[int, str] = {
    12: "MenuItem",
    30: "Hyperlink",
    34: "ListItem",
    36: "TreeItem",
    37: "TabItem",
    42: "Edit",
    43: "Button",
    44: "CheckBox",
    45: "RadioButton",
    46: "ComboBox",
    62: "SplitButton",
}

_MSAA_CHILD_CLASSES = frozenset(
    {
        "toolbarwindow32",
        "systabcontrol32",
        "button",
        "rebarwindow32",
        "toolbar",
        "menubar",
    }
)

_UIA_INVOKE_PATTERN_ID = 10000
_UIA_VALUE_PATTERN_ID = 10002
_UIA_EXPAND_COLLAPSE_PATTERN_ID = 10005
_UIA_SELECTION_ITEM_PATTERN_ID = 10010
_UIA_TOGGLE_PATTERN_ID = 10015
_UIA_LEGACY_IACCESSIBLE_PATTERN_ID = 10018

_IID_IUI_INVOKE_PATTERN = "{FB377FBE-8EA6-46D5-9C73-6499642D3059}"
_IID_IUI_VALUE_PATTERN = "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}"
_IID_IUI_EXPAND_COLLAPSE_PATTERN = "{619BE086-1F4E-4EE4-BAFA-210128738730}"
_IID_IUI_SELECTION_ITEM_PATTERN = "{A8EFA66A-0FDA-421A-9194-38021F3578EA}"
_IID_IUI_TOGGLE_PATTERN = "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}"
_IID_IUI_LEGACY_IACCESSIBLE_PATTERN = "{828055AD-355B-4435-86D5-3B51C14A9B1B}"

_CLSID_CUI_AUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUI_AUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

# ExpandCollapseState enum from UIAutomationClient.h
_EXPAND_COLLAPSE_EXPANDED = 1
_EXPAND_COLLAPSE_LEAF_NODE = 3

# Verified COM vtable indices (0..2 are IUnknown: QueryInterface, AddRef, Release)
_VT_QUERY_INTERFACE = 0
_VT_UIA_ELEMENT_FROM_HANDLE = 6
_VT_UIA_ELEMENT_FROM_POINT = 7
_VT_UIA_CREATE_TRUE_CONDITION = 21
_VT_EL_FIND_ALL = 6
_VT_EL_GET_CURRENT_PATTERN = 16
_VT_EL_CURRENT_CONTROL_TYPE = 21
_VT_EL_CURRENT_NAME = 23
_VT_EL_CURRENT_HAS_KEYBOARD_FOCUS = 26
_VT_EL_CURRENT_IS_ENABLED = 28
_VT_EL_CURRENT_IS_PASSWORD = 35
_VT_EL_CURRENT_IS_OFFSCREEN = 38
_VT_EL_CURRENT_BOUNDING_RECT = 43
_VT_INVOKE_INVOKE = 3
_VT_TOGGLE_TOGGLE = 3
_VT_SELECTION_ITEM_SELECT = 3
_VT_EXPAND_COLLAPSE_EXPAND = 3
_VT_EXPAND_COLLAPSE_COLLAPSE = 4
_VT_EXPAND_COLLAPSE_STATE = 5
_VT_VALUE_SET_VALUE = 3
_VT_VALUE_IS_READ_ONLY = 5
_VT_LEGACY_DO_DEFAULT_ACTION = 4

_STATE_SYSTEM_INVISIBLE = 0x00008000
_STATE_SYSTEM_OFFSCREEN = 0x00010000
_STATE_SYSTEM_PROTECTED = 0x20000000

_OBJID_MENU = -3
_OBJID_CLIENT = -4


def sanitize_element_name(text: str | None) -> str:
    """Strip invisible/format/control chars and truncate an element label safely."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", str(text))
    cleaned = "".join(
        " " if ch in ("\r", "\n", "\t") else ch
        for ch in norm
        if unicodedata.category(ch) not in ("Cf", "Cc", "Cs") or ch in ("\r", "\n", "\t")
    )
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > MAX_ELEMENT_NAME_LEN:
        return collapsed[: MAX_ELEMENT_NAME_LEN - 1].rstrip() + "…"
    return collapsed


def _is_sensitive_field_name(name: str | None) -> bool:
    low = (name or "").lower()
    if any(k in low for k in _SENSITIVE_FIELD_KEYWORDS):
        return True
    tok = []
    for ch in low:
        if ch.isalnum():
            tok.append(ch)
        else:
            if tok and "".join(tok) in _SENSITIVE_FIELD_TOKENS:
                return True
            tok.clear()
    return bool(tok and "".join(tok) in _SENSITIVE_FIELD_TOKENS)


def _looks_like_secret_value(val: str) -> bool:
    trimmed = val.strip()
    if not trimmed:
        return False
    low = trimmed.lower()
    if low.startswith(
        (
            "sk-",
            "ghp_",
            "gho_",
            "ghu_",
            "github_pat_",
            "aiza",
            "xoxb-",
            "xoxp-",
            "bearer ",
            "basic ",
            "eyj",
        )
    ) or "-----begin " in low:
        return True
    if len(trimmed) >= 3 and all(ch in ("•", "*", "●") for ch in trimmed):
        return True
    digits = sum(1 for ch in trimmed if ch.isdigit())
    if 13 <= digits <= 19 and all(ch.isdigit() or ch in (" ", "-") for ch in trimmed):
        return True
    if (
        len(trimmed) >= 32
        and not any(ch.isspace() for ch in trimmed)
        and any(ch.isalpha() for ch in trimmed)
        and any(ch.isdigit() for ch in trimmed)
        and not low.startswith(("http://", "https://"))
    ):
        return True
    return False


def redact_element_value(
    value: str | None,
    control_name: str = "",
    *,
    is_password: bool = False,
    max_chars: int = MAX_ELEMENT_VALUE_LEN,
) -> str:
    """Sanitize, redact secrets, and cap an editable field's value (fail-closed on passwords)."""
    if is_password or not value or max_chars <= 0 or _is_sensitive_field_name(control_name):
        return ""
    norm = unicodedata.normalize("NFKC", str(value))
    cleaned = "".join(
        " " if ch in ("\r", "\n", "\t") else ch
        for ch in norm
        if unicodedata.category(ch) not in ("Cf", "Cc", "Cs") or ch in ("\r", "\n", "\t")
    )
    collapsed = " ".join(cleaned.split())
    if not collapsed:
        return ""
    if _looks_like_secret_value(collapsed):
        return "[REDACTED]"
    cap = min(int(max_chars), MAX_ELEMENT_VALUE_LEN)
    if len(collapsed) > cap:
        return collapsed[: max(0, cap - 1)].rstrip() + "…"
    return collapsed


def _compute_compact_rect(
    rect: tuple[int, int, int, int],
    window_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int] | None:
    """Compute a 0..1000 window-relative (x, y, w, h) rect when window_rect is known, else physical rect."""
    left, top, width, height = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    if width <= 0 or height <= 0:
        return None
    if window_rect is None:
        return (left, top, width, height)
    wx, wy, ww, wh = (
        int(window_rect[0]),
        int(window_rect[1]),
        int(window_rect[2]),
        int(window_rect[3]),
    )
    if ww <= 0 or wh <= 0:
        return (left, top, width, height)
    nx = max(0, min(1000, round(((left - wx) * 1000) / ww)))
    ny = max(0, min(1000, round(((top - wy) * 1000) / wh)))
    nw = max(1, min(1000 - nx, round((width * 1000) / ww)))
    nh = max(1, min(1000 - ny, round((height * 1000) / wh)))
    return (int(nx), int(ny), int(nw), int(nh))


def compute_relaxed_drift_px(
    target_rect: tuple[int, int, int, int],
    *,
    max_drift_px: int | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
) -> int:
    """Return drift tolerance >= max(24px, 5% of window/element dimension)."""
    ref_w = int(window_rect[2]) if (window_rect is not None and int(window_rect[2]) > 0) else int(target_rect[2])
    ref_h = int(window_rect[3]) if (window_rect is not None and int(window_rect[3]) > 0) else int(target_rect[3])
    pct_px = round(0.05 * max(ref_w, ref_h, 0))
    relaxed = max(24, int(pct_px))
    if max_drift_px is None:
        return relaxed
    return max(int(max_drift_px), relaxed)


def _normalize_element_id(raw_id: str | int | None) -> str:
    if raw_id is None:
        return ""
    s = str(raw_id).strip()
    if not s:
        return ""
    return s if s.startswith("#") else f"#{s}"


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    return (ax < bx + bw) and (ax + aw > bx) and (ay < by + bh) and (ay + ah > by)


@dataclass(frozen=True, slots=True)
class UIElement:
    """Single interactive UI element in physical screen coordinates (left, top, width, height)."""

    id: str
    role: str
    name: str
    rect: tuple[int, int, int, int]
    is_static: bool = False
    focused: bool = False
    compact_rect: tuple[int, int, int, int] | None = None
    source: str = "uia"
    is_enabled: bool = True
    checked: bool | None = None
    value: str = ""


@dataclass(frozen=True, slots=True)
class UiaActionResult:
    """Outcome of a background UI Automation control-pattern action."""

    ok: bool
    pattern_used: str = ""
    error: str = ""
    stale: bool = False
    blocked_password: bool = False
    rect: tuple[int, int, int, int] | None = None


def _tokenize_prompt_hint(prompt_hint: str) -> tuple[str, tuple[str, ...]]:
    norm = sanitize_element_name(prompt_hint).lower()
    if not norm:
        return ("", ())
    tokens: list[str] = []
    cur: list[str] = []
    for ch in norm:
        if ch.isalnum():
            cur.append(ch)
        else:
            if cur:
                w = "".join(cur)
                if len(w) >= 2 and w not in _PROMPT_HINT_STOPWORDS:
                    tokens.append(w)
                cur.clear()
    if cur:
        w = "".join(cur)
        if len(w) >= 2 and w not in _PROMPT_HINT_STOPWORDS:
            tokens.append(w)
    return (norm, tuple(dict.fromkeys(tokens)))


def _element_norm_y(
    el: UIElement,
    *,
    window_rect: tuple[int, int, int, int] | None,
    y_min: int,
    y_span: int,
) -> int:
    if window_rect is not None and window_rect[3] > 0:
        return max(0, min(1000, round(((el.rect[1] - window_rect[1]) * 1000) / window_rect[3])))
    if el.compact_rect is not None and 0 <= el.compact_rect[1] <= 1000 and el.compact_rect[3] <= 1000:
        # Distinguish normalized 0..1000 compact_rect from raw physical rect when span is large.
        if el.compact_rect != el.rect:
            return int(el.compact_rect[1])
    if y_span >= 300:
        return max(0, min(1000, round(((el.rect[1] - y_min) * 1000) / y_span)))
    return 500


def _rank_elements_by_salience(
    elements: tuple[UIElement, ...],
    *,
    limit: int,
    prompt_hint: str = "",
    window_rect: tuple[int, int, int, int] | None = None,
) -> list[UIElement]:
    """Rank elements so focused, prompt-matched, and main-viewport controls outrank top-chrome clutter."""
    if not elements:
        return []
    hint_phrase, hint_tokens = _tokenize_prompt_hint(prompt_hint)
    if len(elements) <= limit and not hint_phrase:
        return list(elements)

    ys = [el.rect[1] for el in elements]
    y_min = min(ys)
    y_span = max(ys) - y_min

    norm_ys = [
        _element_norm_y(el, window_rect=window_rect, y_min=y_min, y_span=y_span)
        for el in elements
    ]
    tab_count = sum(1 for el in elements if el.role == "TabItem")
    top_strip_count = sum(1 for ny in norm_ys if ny < 140)

    scored: list[tuple[float, bool, int, UIElement]] = []
    for idx, (el, ny) in enumerate(zip(elements, norm_ys)):
        score = 0.0
        high_priority = False

        if el.focused:
            score += 100.0
            high_priority = True

        name_low = sanitize_element_name(el.name).lower()
        if hint_phrase and name_low:
            if name_low == hint_phrase or name_low in hint_phrase:
                score += 110.0
                high_priority = True
            elif hint_tokens:
                hits = sum(1 for tok in hint_tokens if tok in name_low)
                if hits:
                    score += min(90.0, hits * 45.0)
                    high_priority = True

        in_top_chrome = ny < 140
        in_bottom_strip = ny > 940
        in_main_viewport = not in_top_chrome and not in_bottom_strip

        if el.role in _EDITABLE_ROLE_NAMES:
            score += 36.0 if in_main_viewport else 18.0
        elif el.role in ("Button", "Hyperlink", "CheckBox", "RadioButton", "SplitButton", "OCR"):
            score += 28.0 if in_main_viewport else 10.0
        elif el.role in ("ListItem", "TreeItem", "MenuItem"):
            score += 18.0 if in_main_viewport else 4.0
        elif el.role == "TabItem":
            score += 12.0 if tab_count <= 4 else -25.0

        if in_top_chrome:
            if el.role == "TabItem" and tab_count > 4:
                score -= 20.0
            elif top_strip_count > 8 and el.role in ("Button", "MenuItem", "SplitButton", "ToolBar"):
                score -= 18.0
        elif in_bottom_strip:
            score -= 14.0

        if el.is_static and not high_priority:
            score -= 30.0
        if not el.is_enabled and not high_priority:
            score -= 12.0

        # Preserve natural reading order on ties
        score -= idx * 0.0001
        scored.append((score, high_priority, idx, el))

    scored.sort(key=lambda item: item[0], reverse=True)
    selected: list[tuple[float, bool, int, UIElement]] = []
    static_kept = 0
    for item in scored:
        if len(selected) >= limit:
            break
        el = item[3]
        high_priority = item[1]
        if el.is_static and not high_priority:
            if static_kept >= MAX_STATIC_TEXT_ELEMENTS:
                continue
            static_kept += 1
        selected.append(item)
    # Keep high-priority (focused / prompt-matched) items first by salience, then viewport items in reading order.
    selected.sort(key=lambda item: (0 if item[1] else 1, -item[0] if item[1] else float(item[2])))
    return [item[3] for item in selected]


class UIElementTable:
    """Indexed collection of numbered UI elements (#1..#N) extracted from a window."""

    def __init__(
        self,
        elements: Iterable[UIElement] = (),
        *,
        source: str = "uia",
        window_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        self.elements: tuple[UIElement, ...] = tuple(elements)
        self.source: str = source
        self.window_rect: tuple[int, int, int, int] | None = window_rect
        self._by_id: dict[str, UIElement] = {_normalize_element_id(el.id): el for el in self.elements}

    def __len__(self) -> int:
        return len(self.elements)

    def __bool__(self) -> bool:
        return bool(self.elements)

    def __iter__(self):
        return iter(self.elements)

    def get(self, element_id: str | int | None) -> UIElement | None:
        """Look up an element by '#N' or 'N'."""
        key = _normalize_element_id(element_id)
        return self._by_id.get(key) if key else None

    def find_by_name(self, query: str) -> UIElement | None:
        """Find first element matching query (exact case-insensitive, then substring)."""
        needle = sanitize_element_name(query).lower()
        if not needle:
            return None
        for el in self.elements:
            if el.name.lower() == needle:
                return el
        for el in self.elements:
            if needle in el.name.lower():
                return el
        return None

    def find_element_at_point(self, x: int, y: int) -> UIElement | None:
        """Return the element with the smallest bounding box containing physical point ``(x, y)``."""
        px, py = int(x), int(y)
        best: UIElement | None = None
        best_area: int | None = None
        for el in self.elements:
            left, top, width, height = el.rect
            if width <= 0 or height <= 0:
                continue
            if left <= px < left + width and top <= py < top + height:
                area = width * height
                if best_area is None or area < best_area:
                    best = el
                    best_area = area
        return best

    def resolve_element(
        self,
        element_id: str | int | None = None,
        *,
        expected_name: str = "",
        expected_role: str = "",
        prev_rect: tuple[int, int, int, int] | None = None,
        window_rect: tuple[int, int, int, int] | None = None,
    ) -> UIElement | None:
        """Resolve an element by '#id', auto-rebinding by unique (role, normalized_name) within max(24px, 5%)."""
        eff_win = window_rect if window_rect is not None else self.window_rect
        drift_limit = (
            compute_relaxed_drift_px(prev_rect, window_rect=eff_win)
            if prev_rect is not None
            else None
        )
        exp_name = sanitize_element_name(expected_name).lower()
        exp_role = sanitize_element_name(expected_role).lower()

        el = self.get(element_id) if element_id is not None else None
        if el is not None:
            role_ok = (not exp_role) or (sanitize_element_name(el.role).lower() == exp_role)
            name_ok = (not exp_name) or (sanitize_element_name(el.name).lower() == exp_name)
            drift_ok = drift_limit is None or prev_rect is None or _rect_drift(el.rect, prev_rect) <= drift_limit
            if role_ok and name_ok and drift_ok:
                return el

        if not exp_name:
            return None

        matches = [
            cand
            for cand in self.elements
            if sanitize_element_name(cand.name).lower() == exp_name
            and ((not exp_role) or (sanitize_element_name(cand.role).lower() == exp_role))
        ]
        if len(matches) != 1:
            return None
        cand = matches[0]
        if drift_limit is not None and prev_rect is not None:
            if _rect_drift(cand.rect, prev_rect) > drift_limit:
                return None
        return cand

    def format_for_prompt(
        self,
        max_items: int = MAX_PROMPT_ELEMENTS,
        *,
        include_state: bool = True,
        prompt_hint: str = "",
        include_coords: bool = False,
    ) -> str:
        """Render an ultra-compact salience-ranked '#id [Role] Name' table for the VLM prompt."""
        limit = max(1, int(max_items))
        chosen = _rank_elements_by_salience(
            self.elements,
            limit=limit,
            prompt_hint=prompt_hint,
            window_rect=self.window_rect,
        )
        lines: list[str] = []
        for el in chosen:
            safe_name = sanitize_element_name(el.name)
            safe_role = sanitize_element_name(el.role) or "Control"
            if not safe_name:
                continue
            line = f"{el.id} [{safe_role}] {safe_name}"
            if include_state:
                if el.focused:
                    line += " *"
                if el.checked is True:
                    line += " [x]"
                if not el.is_enabled:
                    line += " [dis]"
                if el.is_static:
                    line += " [txt]"
                if safe_role in _EDITABLE_ROLE_NAMES and el.value:
                    safe_val = redact_element_value(el.value, safe_name, max_chars=MAX_ELEMENT_VALUE_LEN)
                    if safe_val:
                        escaped = safe_val.replace('"', "'")
                        line += f' val="{escaped}"'
                if include_coords and el.compact_rect is not None:
                    cr = el.compact_rect
                    cx = int(cr[0]) + int(cr[2]) // 2
                    cy = int(cr[1]) + int(cr[3]) // 2
                    line += f" @({cx},{cy})"
            lines.append(line)
        return "\n".join(lines)


def resolve_element(
    table: UIElementTable | None,
    element_id: str | int | None = None,
    *,
    expected_name: str = "",
    expected_role: str = "",
    prev_rect: tuple[int, int, int, int] | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
) -> UIElement | None:
    """Module-level convenience wrapper around ``UIElementTable.resolve_element``."""
    if table is None:
        return None
    return table.resolve_element(
        element_id,
        expected_name=expected_name,
        expected_role=expected_role,
        prev_rect=prev_rect,
        window_rect=window_rect,
    )


def merge_ocr_spans(
    table: UIElementTable,
    spans: Iterable[object] | None,
    *,
    min_uia_controls: int = OCR_MERGE_MIN_UIA_CONTROLS,
    window_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = MAX_UI_ELEMENTS,
    force: bool = False,
) -> UIElementTable:
    """Merge local OCR spans as clickable '#N [OCR]' controls when UIA is sparse or ``force=True``."""
    if not spans or (not force and len(table) >= max(1, int(min_uia_controls))):
        return table

    eff_win = window_rect if window_rect is not None else table.window_rect
    cap = max(len(table), int(max_elements))
    merged: list[UIElement] = list(table.elements)
    seen: set[tuple[str, int, int]] = {
        (sanitize_element_name(el.name).lower(), round(el.rect[0] / 4), round(el.rect[1] / 4))
        for el in merged
    }
    added = 0

    for span in spans:
        if len(merged) >= cap:
            break
        raw_text = ""
        left = top = width = height = 0
        if isinstance(span, dict):
            raw_text = str(span.get("text") or span.get("name") or "")
            if "rect" in span and span.get("rect") is not None:
                r = span["rect"]
                if not isinstance(r, (list, tuple)) or len(r) != 4:
                    continue
                left, top, width, height = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            elif all(k in span for k in ("left", "top", "right", "bottom")):
                left, top = int(span["left"]), int(span["top"])
                width = int(span["right"]) - left
                height = int(span["bottom"]) - top
            else:
                continue
        elif isinstance(span, (list, tuple)):
            if len(span) == 2 and isinstance(span[1], (list, tuple)) and len(span[1]) == 4:
                raw_text = str(span[0] or "")
                left, top, width, height = (int(span[1][0]), int(span[1][1]), int(span[1][2]), int(span[1][3]))
            elif len(span) >= 5:
                raw_text = str(span[0] or "")
                left, top = int(span[1]), int(span[2])
                width = int(span[3]) - left
                height = int(span[4]) - top
            else:
                continue
        else:
            continue

        clean_text = sanitize_element_name(raw_text)
        if not clean_text or width <= 0 or height <= 0:
            continue
        rect = (left, top, width, height)
        if eff_win is not None and not _rects_overlap(rect, eff_win):
            continue
        dedup_key = (clean_text.lower(), round(left / 4), round(top / 4))
        if dedup_key in seen:
            continue
        # Skip OCR span that overlaps an existing UIA element with matching label.
        if any(
            sanitize_element_name(existing.name).lower() == clean_text.lower()
            and _rects_overlap(rect, existing.rect)
            for existing in table.elements
        ):
            continue
        seen.add(dedup_key)
        idx = len(merged) + 1
        merged.append(
            UIElement(
                id=f"#{idx}",
                role="OCR",
                name=clean_text,
                rect=rect,
                is_static=False,
                focused=False,
                compact_rect=_compute_compact_rect(rect, eff_win),
                source="ocr",
            )
        )
        added += 1

    if added == 0:
        return table
    new_source = f"{table.source}+ocr" if table.source else "ocr"
    return UIElementTable(merged, source=new_source, window_rect=eff_win)


def build_element_table(
    raw_items: Iterable[tuple[str, str, tuple[int, int, int, int]]],
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = MAX_UI_ELEMENTS,
    max_static_text: int = MAX_STATIC_TEXT_ELEMENTS,
) -> UIElementTable:
    """Sanitize, filter, deduplicate, and number raw (role, name, rect) items into a UIElementTable.

    Static text items are bounded by ``max_static_text`` and never crowd out interactive controls.
    """
    seen: set[tuple[str, int, int]] = set()
    interactive_items: list[tuple[int, UIElement]] = []
    static_items: list[tuple[int, UIElement]] = []
    cap = max(1, int(max_elements))
    static_cap = max(0, int(max_static_text))
    order = 0

    for item in raw_items:
        role = item[0]
        name = item[1]
        rect = item[2]
        is_static = bool(item[3]) if len(item) > 3 else False
        focused = bool(item[4]) if len(item) > 4 else False
        is_enabled = bool(item[5]) if len(item) > 5 else True
        checked = item[6] if len(item) > 6 else None
        raw_val = str(item[7] or "") if len(item) > 7 else ""

        if is_static and len(static_items) >= static_cap:
            continue
        clean_name = sanitize_element_name(name)
        if not clean_name:
            continue
        clean_role = sanitize_element_name(role) or "Control"
        left, top, width, height = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if width <= 0 or height <= 0:
            continue
        phys_rect = (left, top, width, height)
        if window_rect is not None and not _rects_overlap(phys_rect, window_rect):
            continue
        dedup_key = (clean_name.lower(), round(left / 4), round(top / 4))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        clean_val = (
            redact_element_value(raw_val, clean_name, max_chars=MAX_ELEMENT_VALUE_LEN)
            if clean_role in _EDITABLE_ROLE_NAMES and raw_val
            else ""
        )
        el = UIElement(
            id="#0",
            role=clean_role,
            name=clean_name,
            rect=phys_rect,
            is_static=is_static,
            focused=focused,
            compact_rect=_compute_compact_rect(phys_rect, window_rect),
            is_enabled=is_enabled,
            checked=checked if isinstance(checked, bool) else None,
            value=clean_val,
        )
        order += 1
        if is_static:
            static_items.append((order, el))
        else:
            interactive_items.append((order, el))
            if len(interactive_items) >= cap:
                break

    static_slots = min(len(static_items), max(0, cap - len(interactive_items)))
    combined = [*interactive_items, *static_items[:static_slots]]
    combined.sort(key=lambda pair: pair[0])
    elements = [
        UIElement(
            id=f"#{idx}",
            role=el.role,
            name=el.name,
            rect=el.rect,
            is_static=el.is_static,
            focused=el.focused,
            compact_rect=el.compact_rect,
            source=el.source,
            is_enabled=el.is_enabled,
            checked=el.checked,
            value=el.value,
        )
        for idx, (_, el) in enumerate(combined, start=1)
    ]

    return UIElementTable(elements, window_rect=window_rect)


def _sanitized_table_entries(table: UIElementTable) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for el in table.elements:
        safe_name = sanitize_element_name(el.name)
        if not safe_name:
            continue
        safe_role = sanitize_element_name(el.role) or "Control"
        entries.append((_normalize_element_id(el.id), safe_role, safe_name))
    return entries


def diff_ui_tables(
    prev: UIElementTable | None,
    curr: UIElementTable,
    *,
    max_items: int = MAX_PROMPT_ELEMENTS,
    prompt_hint: str = "",
    include_coords: bool = False,
) -> tuple[str, bool]:
    """Return a compact delta against ``prev``, or the full ``curr`` table when fallback is safer."""
    limit = max(1, int(max_items))
    full_text = curr.format_for_prompt(
        max_items=limit,
        prompt_hint=prompt_hint,
        include_coords=include_coords,
    )
    if prev is None or not prev or not curr:
        return (full_text, False)

    prev_entries = _sanitized_table_entries(prev)
    curr_entries = _sanitized_table_entries(curr)
    if not prev_entries or not curr_entries:
        return (full_text, False)

    prev_occ: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for idx, (el_id, role, name) in enumerate(prev_entries):
        prev_occ.setdefault((role, name), []).append((idx, el_id))

    curr_occ: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for idx, (el_id, role, name) in enumerate(curr_entries):
        curr_occ.setdefault((role, name), []).append((idx, el_id))

    added: list[tuple[int, str]] = []
    removed: list[tuple[int, str]] = []
    reindexed: list[tuple[int, str]] = []

    for key in dict.fromkeys((*prev_occ.keys(), *curr_occ.keys())):
        role, name = key
        p_list = prev_occ.get(key, [])
        c_list = curr_occ.get(key, [])
        common = min(len(p_list), len(c_list))
        for i in range(common):
            _, p_id = p_list[i]
            c_idx, c_id = c_list[i]
            if p_id != c_id:
                reindexed.append((c_idx, f"~ {c_id} [{role}] {name}"))
        for c_idx, c_id in c_list[common:]:
            added.append((c_idx, f"+ {c_id} [{role}] {name}"))
        for p_idx, _ in p_list[common:]:
            removed.append((p_idx, f"- [{role}] {name}"))

    churn_ratio = (len(added) + len(removed)) / max(len(prev), len(curr), 1)
    if churn_ratio > 0.5:
        return (full_text, False)

    if not added and not removed and not reindexed:
        return ("No UI control changes (IDs unchanged).", True)

    added.sort(key=lambda item: item[0])
    removed.sort(key=lambda item: item[0])
    reindexed.sort(key=lambda item: item[0])

    all_lines = [line for _, line in (*added, *removed, *reindexed)]
    if len(all_lines) > len(curr_entries):
        return (full_text, False)

    truncated_count = max(0, len(all_lines) - limit)
    diff_lines = all_lines[:limit]
    if truncated_count > 0:
        diff_lines.append(f"(+{truncated_count} more changes)")

    diff_text = "\n".join(diff_lines)
    unbounded_full_text = (
        full_text if len(curr_entries) <= limit else curr.format_for_prompt(max_items=len(curr.elements))
    )
    if unbounded_full_text and len(diff_text) > len(unbounded_full_text):
        return (full_text, False)
    return (diff_text, True)


# ------------------------------------------------ Windows MSAA + UIA ctypes ---


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("wReserved1", ctypes.c_ushort),
        ("wReserved2", ctypes.c_ushort),
        ("wReserved3", ctypes.c_ushort),
        ("lVal", ctypes.c_longlong),
        ("pad", ctypes.c_longlong),
    ]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def _vtable(ptr: ctypes.c_void_p):
    return ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))


def _release_com(ptr: ctypes.c_void_p | None) -> None:
    if ptr is not None and ptr.value:
        try:
            vt = _vtable(ptr)
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])(ptr)
        except Exception:
            pass


@contextlib.contextmanager
def _com_apartment() -> Iterator[None]:
    """Initialize COM STA on the current thread safely without disrupting MTA callers."""
    co_inited = False
    try:
        ole32 = ctypes.windll.ole32
        hr_co = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        if hr_co in (0, 1):  # S_OK or S_FALSE
            co_inited = True
        yield
    finally:
        if co_inited:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass


def _create_uia_client() -> ctypes.c_void_p | None:
    ole32 = ctypes.windll.ole32
    clsid_uia = _guid(_CLSID_CUI_AUTOMATION)
    iid_uia = _guid(_IID_IUI_AUTOMATION)
    uia = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(clsid_uia), None, 1, ctypes.byref(iid_uia), ctypes.byref(uia))
    if hr != 0 or not uia.value:
        return None
    return uia


def probe_element_at_point(x: int, y: int, hwnd: int = 0) -> tuple[str, str, bool] | None:
    """Probe the UIA element at screen point -> (role, name, is_password); never exposes password text."""
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as wt

    try:
        with _com_apartment():
            oleaut32 = ctypes.windll.oleaut32
            uia = _create_uia_client()
            if uia is None:
                return None
            el = ctypes.c_void_p()
            try:
                vt = _vtable(uia)
                elem_from_point = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, wt.POINT, ctypes.POINTER(ctypes.c_void_p)
                )(vt[_VT_UIA_ELEMENT_FROM_POINT])
                if elem_from_point(uia, wt.POINT(int(x), int(y)), ctypes.byref(el)) != 0 or not el.value:
                    return None
                is_pw, ct_val, name, _rect = _read_element_props(el, oleaut32)
                role = _UIA_ROLE_NAMES.get(ct_val, "Control")
                return (role, "" if is_pw else sanitize_element_name(name), bool(is_pw))
            finally:
                _release_com(el)
                _release_com(uia)
    except Exception:
        return None


def _read_element_props(
    item: ctypes.c_void_p,
    oleaut32,
) -> tuple[bool, int, str, tuple[int, int, int, int] | None]:
    """Read (is_password, control_type, name, rect) safely without ever reading values."""
    import ctypes.wintypes as wt

    ivt = _vtable(item)
    get_ct = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
        ivt[_VT_EL_CURRENT_CONTROL_TYPE]
    )
    get_name = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
        ivt[_VT_EL_CURRENT_NAME]
    )
    get_pw = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
        ivt[_VT_EL_CURRENT_IS_PASSWORD]
    )
    get_rect = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wt.RECT))(
        ivt[_VT_EL_CURRENT_BOUNDING_RECT]
    )

    pw = ctypes.c_int()
    try:
        pw_hr = get_pw(item, ctypes.byref(pw))
    except Exception:
        pw_hr = -1
    is_password = pw_hr != 0 or pw.value != 0
    if is_password:
        # Still read rect for diagnostics, never read name/value on password fields.
        rc_pw = wt.RECT()
        rect_pw = None
        if get_rect(item, ctypes.byref(rc_pw)) == 0:
            rect_pw = (int(rc_pw.left), int(rc_pw.top), int(rc_pw.right) - int(rc_pw.left), int(rc_pw.bottom) - int(rc_pw.top))
        return (True, 0, "", rect_pw)

    ct = ctypes.c_int()
    ct_val = int(ct.value) if get_ct(item, ctypes.byref(ct)) == 0 else 0

    name = ""
    bstr = ctypes.c_void_p()
    if get_name(item, ctypes.byref(bstr)) == 0 and bstr.value:
        try:
            name = ctypes.wstring_at(bstr.value)
        finally:
            oleaut32.SysFreeString(bstr)

    rc = wt.RECT()
    rect: tuple[int, int, int, int] | None = None
    if get_rect(item, ctypes.byref(rc)) == 0:
        rect = (int(rc.left), int(rc.top), int(rc.right) - int(rc.left), int(rc.bottom) - int(rc.top))

    return (False, ct_val, name, rect)


def _rect_drift(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]), abs(a[3] - b[3]))


def _evaluate_element_match(
    rect: tuple[int, int, int, int] | None,
    name: str,
    role: str,
    is_password: bool,
    *,
    target_rect: tuple[int, int, int, int],
    expected_name: str = "",
    expected_role: str = "",
    max_drift_px: int = 4,
) -> tuple[bool, bool, str, int]:
    """Validate a candidate element. Returns (matched, blocked_password, error, drift_px)."""
    drift = _rect_drift(rect, target_rect) if rect is not None else 1_000_000
    if is_password:
        return (False, True, "blocked_password", drift)
    if rect is None or rect[2] <= 0 or rect[3] <= 0:
        return (False, False, "missing_rect", drift)
    if drift > max(0, int(max_drift_px)):
        return (False, False, "rect_drift", drift)
    exp_role = sanitize_element_name(expected_role).lower()
    if exp_role and sanitize_element_name(role).lower() != exp_role:
        return (False, False, "role_mismatch", drift)
    exp_name = sanitize_element_name(expected_name).lower()
    if exp_name and sanitize_element_name(name).lower() != exp_name:
        return (False, False, "name_mismatch", drift)
    return (True, False, "", drift)


def _uia_get_pattern(element: ctypes.c_void_p, pattern_id: int, iid_str: str) -> ctypes.c_void_p | None:
    """Fetch a typed UIA pattern interface via GetCurrentPattern + QueryInterface."""
    evt = _vtable(element)
    get_pattern = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
    )(evt[_VT_EL_GET_CURRENT_PATTERN])

    unk = ctypes.c_void_p()
    hr = get_pattern(element, ctypes.c_int(pattern_id), ctypes.byref(unk))
    if hr != 0 or not unk.value:
        return None
    try:
        uvt = _vtable(unk)
        qi = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        )(uvt[_VT_QUERY_INTERFACE])
        iid = _guid(iid_str)
        typed = ctypes.c_void_p()
        if qi(unk, ctypes.byref(iid), ctypes.byref(typed)) != 0 or not typed.value:
            return None
        return typed
    finally:
        _release_com(unk)


def _best_effort_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if sys.platform != "win32" or not hwnd or int(hwnd) <= 0:
        return None
    try:
        import ctypes.wintypes as wt

        rc = wt.RECT()
        if ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(rc)):
            w = int(rc.right) - int(rc.left)
            h = int(rc.bottom) - int(rc.top)
            if w > 0 and h > 0:
                return (int(rc.left), int(rc.top), w, h)
    except Exception:
        pass
    return None


def _locate_verified_element(
    uia: ctypes.c_void_p,
    oleaut32,
    target_rect: tuple[int, int, int, int],
    *,
    hwnd: int = 0,
    expected_name: str = "",
    expected_role: str = "",
    max_drift_px: int | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
    deadline: float,
) -> tuple[ctypes.c_void_p | None, UiaActionResult | None, tuple[int, int, int, int] | None]:
    """Re-locate and verify a UIA element right before acting, with unique (role, name) auto-rebind."""
    import ctypes.wintypes as wt

    left, top, width, height = (int(target_rect[0]), int(target_rect[1]), int(target_rect[2]), int(target_rect[3]))
    if width <= 0 or height <= 0:
        return (None, UiaActionResult(ok=False, error="invalid_target_rect"), None)
    norm_target = (left, top, width, height)
    eff_win = window_rect if window_rect is not None else _best_effort_window_rect(hwnd)
    relaxed_drift = compute_relaxed_drift_px(norm_target, max_drift_px=max_drift_px, window_rect=eff_win)
    point_drift = relaxed_drift if max_drift_px is None else max(0, int(max_drift_px))
    cx = left + width // 2
    cy = top + height // 2

    first_error = "element_not_found"
    first_rect: tuple[int, int, int, int] | None = None

    vt = _vtable(uia)
    elem_from_point = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, wt.POINT, ctypes.POINTER(ctypes.c_void_p)
    )(vt[_VT_UIA_ELEMENT_FROM_POINT])

    pt_el = ctypes.c_void_p()
    pt = wt.POINT(cx, cy)
    if elem_from_point(uia, pt, ctypes.byref(pt_el)) == 0 and pt_el.value:
        is_pw, ct_val, name, rect = _read_element_props(pt_el, oleaut32)
        role = _UIA_ROLE_NAMES.get(ct_val, "Control")
        matched, blocked_pw, err, _drift = _evaluate_element_match(
            rect,
            name,
            role,
            is_pw,
            target_rect=norm_target,
            expected_name=expected_name,
            expected_role=expected_role,
            max_drift_px=point_drift,
        )
        if blocked_pw:
            _release_com(pt_el)
            stale_pw = rect is None or _rect_drift(rect, norm_target) > relaxed_drift
            return (
                None,
                UiaActionResult(ok=False, error="blocked_password", stale=stale_pw, blocked_password=True, rect=rect),
                rect,
            )
        if matched:
            return (pt_el, None, rect)
        first_error = err or "stale_element"
        first_rect = rect
        _release_com(pt_el)

    if hwnd and int(hwnd) > 0 and time.monotonic() < deadline:
        root_el = ctypes.c_void_p()
        cond = ctypes.c_void_p()
        arr = ctypes.c_void_p()
        best_el: ctypes.c_void_p | None = None
        best_rect: tuple[int, int, int, int] | None = None
        best_drift = 1_000_000
        exp_name_norm = sanitize_element_name(expected_name).lower()
        exp_role_norm = sanitize_element_name(expected_role).lower()
        rebind_matches: list[tuple[ctypes.c_void_p, tuple[int, int, int, int] | None, int]] = []
        try:
            elem_from_hwnd = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, wt.HWND, ctypes.POINTER(ctypes.c_void_p)
            )(vt[_VT_UIA_ELEMENT_FROM_HANDLE])
            create_true = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                vt[_VT_UIA_CREATE_TRUE_CONDITION]
            )
            if elem_from_hwnd(uia, ctypes.c_void_p(int(hwnd)), ctypes.byref(root_el)) == 0 and root_el.value:
                if create_true(uia, ctypes.byref(cond)) == 0 and cond.value:
                    rvt = _vtable(root_el)
                    find_all = ctypes.WINFUNCTYPE(
                        ctypes.c_long,
                        ctypes.c_void_p,
                        ctypes.c_int,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p),
                    )(rvt[_VT_EL_FIND_ALL])
                    if find_all(root_el, 4, cond, ctypes.byref(arr)) == 0 and arr.value:
                        avt = _vtable(arr)
                        get_len = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                            avt[3]
                        )
                        get_el = ctypes.WINFUNCTYPE(
                            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                        )(avt[4])
                        total = ctypes.c_int()
                        if get_len(arr, ctypes.byref(total)) == 0 and total.value > 0:
                            limit = min(total.value, 500)
                            for idx in range(limit):
                                if time.monotonic() >= deadline:
                                    break
                                item = ctypes.c_void_p()
                                if get_el(arr, idx, ctypes.byref(item)) != 0 or not item.value:
                                    continue
                                is_pw, ct_val, name, rect = _read_element_props(item, oleaut32)
                                role = _UIA_ROLE_NAMES.get(ct_val, "Control")
                                matched, blocked_pw, _err, drift = _evaluate_element_match(
                                    rect,
                                    name,
                                    role,
                                    is_pw,
                                    target_rect=norm_target,
                                    expected_name=expected_name,
                                    expected_role=expected_role,
                                    max_drift_px=point_drift,
                                )
                                if blocked_pw and drift <= relaxed_drift:
                                    _release_com(item)
                                    _release_com(best_el)
                                    for r_el, _r_rc, _r_d in rebind_matches:
                                        _release_com(r_el)
                                    rebind_matches.clear()
                                    return (
                                        None,
                                        UiaActionResult(
                                            ok=False,
                                            error="blocked_password",
                                            blocked_password=True,
                                            rect=rect,
                                        ),
                                        rect,
                                    )
                                if matched and drift < best_drift:
                                    _release_com(best_el)
                                    best_el = item
                                    best_rect = rect
                                    best_drift = drift
                                    if best_drift == 0:
                                        break
                                    continue
                                # Track unique (role, normalized_name) auto-rebind candidates within relaxed drift.
                                if (
                                    exp_name_norm
                                    and not is_pw
                                    and rect is not None
                                    and rect[2] > 0
                                    and rect[3] > 0
                                    and drift <= relaxed_drift
                                    and sanitize_element_name(name).lower() == exp_name_norm
                                    and (not exp_role_norm or sanitize_element_name(role).lower() == exp_role_norm)
                                ):
                                    rebind_matches.append((item, rect, drift))
                                else:
                                    _release_com(item)
            if best_el is not None:
                for r_el, _r_rc, _r_d in rebind_matches:
                    _release_com(r_el)
                return (best_el, None, best_rect)
            if len(rebind_matches) == 1:
                chosen_el, chosen_rect, _chosen_drift = rebind_matches[0]
                return (chosen_el, None, chosen_rect)
            for r_el, _r_rc, _r_d in rebind_matches:
                _release_com(r_el)
        finally:
            _release_com(arr)
            _release_com(cond)
            _release_com(root_el)

    return (None, UiaActionResult(ok=False, error=first_error, stale=True, rect=first_rect), first_rect)


def _try_press_patterns(element: ctypes.c_void_p, el_rect: tuple[int, int, int, int] | None) -> UiaActionResult:
    """Attempt background press patterns in priority order on a verified non-password element."""
    # 1. InvokePattern
    pat = _uia_get_pattern(element, _UIA_INVOKE_PATTERN_ID, _IID_IUI_INVOKE_PATTERN)
    if pat is not None:
        try:
            invoke = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(_vtable(pat)[_VT_INVOKE_INVOKE])
            if invoke(pat) == 0:
                return UiaActionResult(ok=True, pattern_used="Invoke", rect=el_rect)
        finally:
            _release_com(pat)

    # 2. TogglePattern
    pat = _uia_get_pattern(element, _UIA_TOGGLE_PATTERN_ID, _IID_IUI_TOGGLE_PATTERN)
    if pat is not None:
        try:
            toggle = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(_vtable(pat)[_VT_TOGGLE_TOGGLE])
            if toggle(pat) == 0:
                return UiaActionResult(ok=True, pattern_used="Toggle", rect=el_rect)
        finally:
            _release_com(pat)

    # 3. SelectionItemPattern
    pat = _uia_get_pattern(element, _UIA_SELECTION_ITEM_PATTERN_ID, _IID_IUI_SELECTION_ITEM_PATTERN)
    if pat is not None:
        try:
            select = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(_vtable(pat)[_VT_SELECTION_ITEM_SELECT])
            if select(pat) == 0:
                return UiaActionResult(ok=True, pattern_used="SelectionItem", rect=el_rect)
        finally:
            _release_com(pat)

    # 4. ExpandCollapsePattern
    pat = _uia_get_pattern(element, _UIA_EXPAND_COLLAPSE_PATTERN_ID, _IID_IUI_EXPAND_COLLAPSE_PATTERN)
    if pat is not None:
        try:
            pvt = _vtable(pat)
            get_state = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                pvt[_VT_EXPAND_COLLAPSE_STATE]
            )
            state = ctypes.c_int()
            if get_state(pat, ctypes.byref(state)) == 0 and state.value != _EXPAND_COLLAPSE_LEAF_NODE:
                if state.value == _EXPAND_COLLAPSE_EXPANDED:
                    collapse = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(pvt[_VT_EXPAND_COLLAPSE_COLLAPSE])
                    if collapse(pat) == 0:
                        return UiaActionResult(ok=True, pattern_used="ExpandCollapse.Collapse", rect=el_rect)
                else:
                    expand = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(pvt[_VT_EXPAND_COLLAPSE_EXPAND])
                    if expand(pat) == 0:
                        return UiaActionResult(ok=True, pattern_used="ExpandCollapse.Expand", rect=el_rect)
        finally:
            _release_com(pat)

    # 5. LegacyIAccessiblePattern
    pat = _uia_get_pattern(element, _UIA_LEGACY_IACCESSIBLE_PATTERN_ID, _IID_IUI_LEGACY_IACCESSIBLE_PATTERN)
    if pat is not None:
        try:
            do_default = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(
                _vtable(pat)[_VT_LEGACY_DO_DEFAULT_ACTION]
            )
            if do_default(pat) == 0:
                return UiaActionResult(ok=True, pattern_used="LegacyIAccessible", rect=el_rect)
        finally:
            _release_com(pat)

    return UiaActionResult(ok=False, error="unsupported_pattern", rect=el_rect)


def uia_press_element(
    target_rect: tuple[int, int, int, int],
    *,
    hwnd: int = 0,
    expected_name: str = "",
    expected_role: str = "",
    max_drift_px: int | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
    timeout_ms: float = DEFAULT_EXTRACT_TIMEOUT_MS,
) -> UiaActionResult:
    """Re-locate and activate a UI control in the background via UIA control patterns."""
    if sys.platform != "win32":
        return UiaActionResult(ok=False, error="unsupported_platform")

    deadline = time.monotonic() + max(0.01, float(timeout_ms) / 1000.0)
    try:
        with _com_apartment():
            oleaut32 = ctypes.WinDLL("oleaut32")
            oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
            oleaut32.SysFreeString.restype = None
            uia = _create_uia_client()
            if uia is None:
                return UiaActionResult(ok=False, error="uia_init_failed")
            el: ctypes.c_void_p | None = None
            try:
                el, err_res, el_rect = _locate_verified_element(
                    uia,
                    oleaut32,
                    target_rect,
                    hwnd=hwnd,
                    expected_name=expected_name,
                    expected_role=expected_role,
                    max_drift_px=max_drift_px,
                    window_rect=window_rect,
                    deadline=deadline,
                )
                if err_res is not None:
                    return err_res
                if el is None:
                    return UiaActionResult(ok=False, error="element_not_found", stale=True)
                # Final password guard immediately before invoking any pattern.
                is_pw, _ct, _name, _rc = _read_element_props(el, oleaut32)
                if is_pw:
                    return UiaActionResult(ok=False, error="blocked_password", blocked_password=True, rect=el_rect)
                return _try_press_patterns(el, el_rect)
            finally:
                _release_com(el)
                _release_com(uia)
    except Exception as exc:
        return UiaActionResult(ok=False, error=f"uia_error: {exc}")


def uia_set_value(
    target_rect: tuple[int, int, int, int],
    value: str,
    *,
    hwnd: int = 0,
    expected_name: str = "",
    expected_role: str = "",
    max_drift_px: int | None = None,
    window_rect: tuple[int, int, int, int] | None = None,
    timeout_ms: float = DEFAULT_EXTRACT_TIMEOUT_MS,
) -> UiaActionResult:
    """Re-locate a non-password UI control and set its text via UIA ValuePattern."""
    if sys.platform != "win32":
        return UiaActionResult(ok=False, error="unsupported_platform")

    deadline = time.monotonic() + max(0.01, float(timeout_ms) / 1000.0)
    try:
        with _com_apartment():
            oleaut32 = ctypes.WinDLL("oleaut32")
            oleaut32.SysAllocString.argtypes = [ctypes.c_wchar_p]
            oleaut32.SysAllocString.restype = ctypes.c_void_p
            oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
            oleaut32.SysFreeString.restype = None
            uia = _create_uia_client()
            if uia is None:
                return UiaActionResult(ok=False, error="uia_init_failed")
            el: ctypes.c_void_p | None = None
            pat: ctypes.c_void_p | None = None
            try:
                el, err_res, el_rect = _locate_verified_element(
                    uia,
                    oleaut32,
                    target_rect,
                    hwnd=hwnd,
                    expected_name=expected_name,
                    expected_role=expected_role,
                    max_drift_px=max_drift_px,
                    window_rect=window_rect,
                    deadline=deadline,
                )
                if err_res is not None:
                    return err_res
                if el is None:
                    return UiaActionResult(ok=False, error="element_not_found", stale=True)

                # Explicit CurrentIsPassword == 0 check immediately before accessing ValuePattern.
                get_pw = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    _vtable(el)[_VT_EL_CURRENT_IS_PASSWORD]
                )
                pw = ctypes.c_int()
                if get_pw(el, ctypes.byref(pw)) != 0 or pw.value != 0:
                    return UiaActionResult(ok=False, error="blocked_password", blocked_password=True, rect=el_rect)

                pat = _uia_get_pattern(el, _UIA_VALUE_PATTERN_ID, _IID_IUI_VALUE_PATTERN)
                if pat is None:
                    return UiaActionResult(ok=False, error="unsupported_pattern", rect=el_rect)

                pvt = _vtable(pat)
                get_ro = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    pvt[_VT_VALUE_IS_READ_ONLY]
                )
                ro = ctypes.c_int()
                if get_ro(pat, ctypes.byref(ro)) == 0 and ro.value != 0:
                    return UiaActionResult(ok=False, error="read_only", rect=el_rect)

                bstr = oleaut32.SysAllocString(str(value))
                if not bstr:
                    return UiaActionResult(ok=False, error="bstr_alloc_failed", rect=el_rect)
                try:
                    set_val = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(
                        pvt[_VT_VALUE_SET_VALUE]
                    )
                    hr = set_val(pat, ctypes.c_void_p(bstr))
                    if hr != 0:
                        return UiaActionResult(ok=False, error=f"set_value_failed: 0x{hr & 0xFFFFFFFF:08X}", rect=el_rect)
                    return UiaActionResult(ok=True, pattern_used="Value", rect=el_rect)
                finally:
                    oleaut32.SysFreeString(ctypes.c_void_p(bstr))
            finally:
                _release_com(pat)
                _release_com(el)
                _release_com(uia)
    except Exception as exc:
        return UiaActionResult(ok=False, error=f"uia_error: {exc}")


def _extract_msaa_for_hwnd(
    target_hwnd: int,
    obj_id: int,
    deadline: float,
    out: list[tuple[str, str, tuple[int, int, int, int]]],
) -> None:
    if time.monotonic() >= deadline:
        return
    oleacc = ctypes.oledll.oleacc
    oleaut32 = ctypes.windll.oleaut32
    iid_iaccessible = _guid("{618736E0-3C3D-11CF-810C-00AA00389B71}")

    ptr = ctypes.c_void_p()
    try:
        hr = oleacc.AccessibleObjectFromWindow(
            ctypes.c_void_p(target_hwnd),
            ctypes.c_int(obj_id),
            ctypes.byref(iid_iaccessible),
            ctypes.byref(ptr),
        )
    except Exception:
        return
    if hr != 0 or not ptr.value:
        return

    try:
        vt = _vtable(ptr)
        get_count = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_long))(vt[8])
        get_name = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _VARIANT, ctypes.POINTER(ctypes.c_void_p))(vt[10])
        get_role = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _VARIANT, ctypes.POINTER(_VARIANT))(vt[13])
        get_state = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _VARIANT, ctypes.POINTER(_VARIANT))(vt[14])
        acc_loc = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_long),
            ctypes.POINTER(ctypes.c_long),
            ctypes.POINTER(ctypes.c_long),
            ctypes.POINTER(ctypes.c_long),
            _VARIANT,
        )(vt[22])

        cnt = ctypes.c_long()
        if get_count(ptr, ctypes.byref(cnt)) != 0 or cnt.value <= 0:
            return

        limit = min(cnt.value, 120)
        for idx in range(1, limit + 1):
            if time.monotonic() >= deadline:
                break
            child = _VARIANT(vt=3, lVal=idx)

            state_var = _VARIANT()
            if get_state(ptr, child, ctypes.byref(state_var)) == 0 and state_var.vt == 3:
                state_bits = int(state_var.lVal)
                if state_bits & (_STATE_SYSTEM_INVISIBLE | _STATE_SYSTEM_OFFSCREEN | _STATE_SYSTEM_PROTECTED):
                    continue

            bstr = ctypes.c_void_p()
            if get_name(ptr, child, ctypes.byref(bstr)) != 0 or not bstr.value:
                continue
            try:
                name = ctypes.wstring_at(bstr.value)
            finally:
                oleaut32.SysFreeString(bstr)

            if not sanitize_element_name(name):
                continue

            role_var = _VARIANT()
            role_name = "Button"
            if get_role(ptr, child, ctypes.byref(role_var)) == 0 and role_var.vt == 3:
                role_name = _MSAA_ROLE_NAMES.get(int(role_var.lVal), "Control")

            left, top, width, height = ctypes.c_long(), ctypes.c_long(), ctypes.c_long(), ctypes.c_long()
            if acc_loc(ptr, ctypes.byref(left), ctypes.byref(top), ctypes.byref(width), ctypes.byref(height), child) == 0:
                if width.value > 0 and height.value > 0:
                    out.append((role_name, name, (int(left.value), int(top.value), int(width.value), int(height.value))))
    finally:
        _release_com(ptr)


def _extract_msaa_elements(
    hwnd: int,
    deadline: float,
    out: list[tuple[str, str, tuple[int, int, int, int]]],
) -> None:
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    _extract_msaa_for_hwnd(hwnd, _OBJID_MENU, deadline, out)

    candidate_children: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _enum_child(child_hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(child_hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(64)
        if user32.GetClassNameW(child_hwnd, cls_buf, 64) > 0:
            if cls_buf.value.lower() in _MSAA_CHILD_CLASSES:
                candidate_children.append(int(child_hwnd))
        return len(candidate_children) < 24

    try:
        user32.EnumChildWindows(ctypes.c_void_p(hwnd), _enum_child, 0)
    except Exception:
        return

    for child_hwnd in candidate_children:
        if time.monotonic() >= deadline:
            break
        _extract_msaa_for_hwnd(child_hwnd, _OBJID_CLIENT, deadline, out)


def _extract_uia_elements(
    hwnd: int,
    deadline: float,
    out: list[tuple[str, str, tuple[int, int, int, int]]],
    *,
    include_static_text: bool = False,
) -> None:
    import ctypes.wintypes as wt

    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    clsid_uia = _guid("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
    iid_uia = _guid("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")

    uia = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(clsid_uia), None, 1, ctypes.byref(iid_uia), ctypes.byref(uia))
    if hr != 0 or not uia.value:
        return

    el = ctypes.c_void_p()
    cond = ctypes.c_void_p()
    arr = ctypes.c_void_p()
    try:
        vt = _vtable(uia)
        elem_from_hwnd = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wt.HWND, ctypes.POINTER(ctypes.c_void_p))(vt[6])
        create_true = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vt[21])
        if elem_from_hwnd(uia, ctypes.c_void_p(hwnd), ctypes.byref(el)) != 0 or not el.value:
            return
        if create_true(uia, ctypes.byref(cond)) != 0 or not cond.value:
            return
        if time.monotonic() >= deadline:
            return

        evt = _vtable(el)
        find_all = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )(evt[6])
        if find_all(el, 4, cond, ctypes.byref(arr)) != 0 or not arr.value:
            return

        avt = _vtable(arr)
        get_len = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(avt[3])
        get_el = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(avt[4])

        total = ctypes.c_int()
        if get_len(arr, ctypes.byref(total)) != 0 or total.value <= 0:
            return

        limit = min(total.value, 2000)
        static_seen = 0
        for idx in range(limit):
            if time.monotonic() >= deadline:
                break
            item = ctypes.c_void_p()
            if get_el(arr, idx, ctypes.byref(item)) != 0 or not item.value:
                continue
            try:
                ivt = _vtable(item)
                get_ct = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ivt[21])
                get_name = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(ivt[23])
                get_focus = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    ivt[_VT_EL_CURRENT_HAS_KEYBOARD_FOCUS]
                )
                get_enabled = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    ivt[_VT_EL_CURRENT_IS_ENABLED]
                )
                get_pw = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ivt[35])
                get_off = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ivt[38])
                get_rect = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wt.RECT))(ivt[43])

                pw = ctypes.c_int()
                try:
                    pw_hr = get_pw(item, ctypes.byref(pw))
                except Exception:
                    pw_hr = -1
                if pw_hr != 0 or pw.value != 0:
                    continue

                off = ctypes.c_int()
                if get_off(item, ctypes.byref(off)) == 0 and off.value != 0:
                    continue

                ct = ctypes.c_int()
                if get_ct(item, ctypes.byref(ct)) != 0:
                    continue
                ct_val = int(ct.value)
                is_static_text = ct_val == 50020
                if is_static_text and static_seen >= MAX_STATIC_TEXT_ELEMENTS:
                    continue
                if ct_val not in _UIA_INTERACTIVE_ROLES and not (
                    include_static_text and is_static_text
                ):
                    continue

                bstr = ctypes.c_void_p()
                if get_name(item, ctypes.byref(bstr)) != 0 or not bstr.value:
                    continue
                try:
                    name = ctypes.wstring_at(bstr.value)
                finally:
                    oleaut32.SysFreeString(bstr)
                if is_static_text:
                    name = name[:MAX_ELEMENT_NAME_LEN]

                rc = wt.RECT()
                if get_rect(item, ctypes.byref(rc)) != 0:
                    continue
                w = int(rc.right) - int(rc.left)
                h = int(rc.bottom) - int(rc.top)
                if w > 0 and h > 0:
                    foc = ctypes.c_int()
                    focused = get_focus(item, ctypes.byref(foc)) == 0 and foc.value != 0
                    ena = ctypes.c_int(1)
                    is_enabled = not (get_enabled(item, ctypes.byref(ena)) == 0 and ena.value == 0)
                    if is_static_text:
                        static_seen += 1
                    out.append(
                        (
                            _UIA_ROLE_NAMES.get(ct_val, "Control"),
                            name,
                            (int(rc.left), int(rc.top), w, h),
                            is_static_text,
                            focused,
                            is_enabled,
                        )
                    )
            finally:
                _release_com(item)
    finally:
        _release_com(arr)
        _release_com(cond)
        _release_com(el)
        _release_com(uia)


def _row_snapshot_fields(
    row: object,
) -> tuple[str, str, int, int, int, int, bool, bool, str, bool, bool | None, str] | None:
    if isinstance(row, dict):
        role = row.get("role", "")
        name = row.get("name", "")
        if "rect" in row and row.get("rect") is not None:
            r = row.get("rect")
            if not isinstance(r, (list, tuple)) or len(r) != 4:
                return None
            left, top, width, height = r
            right = int(left) + int(width)
            bottom = int(top) + int(height)
        else:
            if not all(k in row for k in ("left", "top", "right", "bottom")):
                return None
            left, top, right, bottom = row.get("left"), row.get("top"), row.get("right"), row.get("bottom")
        is_static = bool(row.get("is_static", False))
        focused = bool(row.get("focused", False))
        source = str(row.get("source") or "rust_uia")
        is_enabled = bool(row.get("is_enabled", True))
        raw_checked = row.get("checked", None)
        checked = bool(raw_checked) if isinstance(raw_checked, bool) else None
        value = str(row.get("value") or "")
    elif isinstance(row, (list, tuple)):
        if len(row) < 6:
            return None
        role, name, left, top, right, bottom = row[:6]
        is_static = bool(row[6]) if len(row) > 6 else False
        focused = bool(row[7]) if len(row) > 7 else False
        source = str(row[8]) if len(row) > 8 and row[8] else "rust_uia"
        is_enabled = bool(row[9]) if len(row) > 9 else True
        raw_checked = row[10] if len(row) > 10 else None
        checked = bool(raw_checked) if isinstance(raw_checked, bool) else None
        value = str(row[11] or "") if len(row) > 11 else ""
    else:
        return None
    try:
        return (
            str(role or ""),
            str(name or ""),
            int(left),
            int(top),
            int(right),
            int(bottom),
            is_static,
            focused,
            source,
            is_enabled,
            checked,
            value,
        )
    except (TypeError, ValueError):
        return None


def _build_rust_table(
    rows: object,
    *,
    window_rect: tuple[int, int, int, int] | None,
    max_elements: int,
    max_static_text: int = MAX_STATIC_TEXT_ELEMENTS,
) -> UIElementTable:
    seen: set[tuple[str, int, int]] = set()
    interactive_items: list[tuple[int, UIElement]] = []
    static_items: list[tuple[int, UIElement]] = []
    cap = max(1, int(max_elements))
    static_cap = max(0, int(max_static_text))
    order = 0
    for row in rows:  # type: ignore[union-attr]
        fields = _row_snapshot_fields(row)
        if fields is None:
            continue
        (
            role,
            name,
            left,
            top,
            right,
            bottom,
            is_static,
            focused,
            source,
            is_enabled,
            checked,
            raw_val,
        ) = fields
        if is_static and len(static_items) >= static_cap:
            continue
        clean_name = sanitize_element_name(name)
        if not clean_name:
            continue
        clean_role = sanitize_element_name(role) or "Control"
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            continue
        phys_rect = (left, top, width, height)
        if window_rect is not None and not _rects_overlap(phys_rect, window_rect):
            continue
        dedup_key = (clean_name.lower(), round(left / 4), round(top / 4))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        clean_val = (
            redact_element_value(raw_val, clean_name, max_chars=MAX_ELEMENT_VALUE_LEN)
            if clean_role in _EDITABLE_ROLE_NAMES and raw_val
            else ""
        )
        el = UIElement(
            id="#0",
            role=clean_role,
            name=clean_name,
            rect=phys_rect,
            is_static=is_static,
            focused=focused,
            compact_rect=_compute_compact_rect(phys_rect, window_rect),
            source=source,
            is_enabled=is_enabled,
            checked=checked,
            value=clean_val,
        )
        order += 1
        if is_static:
            static_items.append((order, el))
        else:
            interactive_items.append((order, el))
            if len(interactive_items) >= cap:
                break
    static_slots = min(len(static_items), max(0, cap - len(interactive_items)))
    combined = [*interactive_items, *static_items[:static_slots]]
    combined.sort(key=lambda pair: pair[0])
    elements = [
        UIElement(
            id=f"#{idx}",
            role=el.role,
            name=el.name,
            rect=el.rect,
            is_static=el.is_static,
            focused=el.focused,
            compact_rect=el.compact_rect,
            source=el.source,
            is_enabled=el.is_enabled,
            checked=el.checked,
            value=el.value,
        )
        for idx, (_, el) in enumerate(combined, start=1)
    ]
    return UIElementTable(elements, source="rust_uia", window_rect=window_rect)


def _try_extract_ui_snapshot(
    hwnd: int,
    *,
    window_rect: tuple[int, int, int, int] | None,
    max_elements: int,
    timeout_ms: float,
    include_static_text: bool,
) -> UIElementTable | None:
    rs = rust_module()
    fn = getattr(rs, "extract_ui_snapshot", None) if rs is not None else None
    if not callable(fn):
        return None
    try:
        fetch_items = min(max(int(max_elements) * 2, int(max_elements) + 32), 2000)
        rows = fn(
            int(hwnd),
            max_visited=2000,
            max_items=fetch_items,
            timeout_ms=float(timeout_ms),
            include_static_text=bool(include_static_text),
        )
        if not rows:
            return None
        return _build_rust_table(rows, window_rect=window_rect, max_elements=max_elements)
    except Exception:
        return None


def _is_chromium_or_electron_window(hwnd: int) -> bool:
    try:
        from ima.vision import capture as capture_mod

        info = capture_mod.window_info_from_hwnd(int(hwnd))
        if info is not None:
            proc = str(info.process_name or "").replace("/", "\\").rsplit("\\", 1)[-1].lower()
            stem = proc[:-4] if proc.endswith(".exe") else proc
            if stem in _CHROMIUM_PROCESS_STEMS:
                return True
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(ctypes.c_void_p(int(hwnd)), buf, 256):
            if buf.value.lower().startswith("chrome_widgetwin"):
                return True
    except Exception:
        pass
    return False


def _maybe_nudge_accessibility(hwnd: int) -> None:
    if not _is_chromium_or_electron_window(hwnd):
        return
    now = time.monotonic()
    for key in [k for k, ts in _nudge_last.items() if now - ts >= _NUDGE_COOLDOWN_S]:
        _nudge_last.pop(key, None)
    last = _nudge_last.get(hwnd)
    if last is not None and (now - last) < _NUDGE_COOLDOWN_S:
        return
    ok = False
    try:
        from ima.vision.capture import nudge_accessibility

        ok = bool(nudge_accessibility(int(hwnd)))
    except Exception:
        ok = False
    if len(_nudge_last) >= 256:
        oldest = min(_nudge_last, key=lambda key: _nudge_last[key])
        _nudge_last.pop(oldest, None)
    # Full 60s cooldown on success; failed nudge stores an older stamp for a 5s retry backoff.
    _nudge_last[hwnd] = now if ok else now - (_NUDGE_COOLDOWN_S - _NUDGE_RETRY_S)


def _uia_is_backed_off(hwnd: int, now: float) -> bool:
    with _uia_slow_lock:
        until = _uia_slow_until.get(hwnd)
        if until is None:
            return False
        if now >= until:
            _uia_slow_until.pop(hwnd, None)
            return False
        return True


def _mark_uia_slow(hwnd: int, now: float) -> None:
    with _uia_slow_lock:
        for key in [k for k, ts in _uia_slow_until.items() if now >= ts]:
            _uia_slow_until.pop(key, None)
        if hwnd not in _uia_slow_until and len(_uia_slow_until) >= _UIA_SLOW_MAX_ENTRIES:
            oldest = min(_uia_slow_until, key=lambda key: _uia_slow_until[key])
            _uia_slow_until.pop(oldest, None)
        _uia_slow_until[hwnd] = now + _UIA_SLOW_BACKOFF_S


def extract_ui_elements(
    hwnd: int,
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = MAX_UI_ELEMENTS,
    timeout_ms: float = DEFAULT_EXTRACT_TIMEOUT_MS,
    include_static_text: bool = True,
) -> UIElementTable:
    """Best-effort extract visible interactive UI controls (MSAA + UIA) for a Win32 hwnd."""
    if sys.platform != "win32" or not hwnd or int(hwnd) <= 0:
        return UIElementTable()

    hwnd_int = int(hwnd)
    uia_backed_off = _uia_is_backed_off(hwnd_int, time.monotonic())
    if not uia_backed_off:
        _maybe_nudge_accessibility(hwnd_int)
        started = time.monotonic()
        rust_table = _try_extract_ui_snapshot(
            hwnd_int,
            window_rect=window_rect,
            max_elements=max_elements,
            timeout_ms=timeout_ms,
            include_static_text=include_static_text,
        )
        finished = time.monotonic()
        if finished - started >= _UIA_SLOW_THRESHOLD_S:
            _mark_uia_slow(hwnd_int, finished)
            uia_backed_off = True
        if rust_table is not None:
            return rust_table

    deadline = time.monotonic() + max(0.01, float(timeout_ms) / 1000.0)
    raw_items: list[tuple[str, str, tuple[int, int, int, int]]] = []
    co_inited = False

    try:
        ole32 = ctypes.windll.ole32
        hr_co = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        if hr_co in (0, 1):  # S_OK or S_FALSE
            co_inited = True

        _extract_msaa_elements(int(hwnd), deadline, raw_items)
        if not uia_backed_off and time.monotonic() < deadline and len(raw_items) < max_elements:
            started = time.monotonic()
            _extract_uia_elements(
                int(hwnd), deadline, raw_items, include_static_text=include_static_text
            )
            finished = time.monotonic()
            if finished - started >= _UIA_SLOW_THRESHOLD_S:
                _mark_uia_slow(hwnd_int, finished)
    except Exception:
        return build_element_table(raw_items, window_rect=window_rect, max_elements=max_elements)
    finally:
        if co_inited:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    return build_element_table(raw_items, window_rect=window_rect, max_elements=max_elements)


__all__ = [
    "DEFAULT_EXTRACT_TIMEOUT_MS",
    "MAX_ELEMENT_NAME_LEN",
    "MAX_ELEMENT_VALUE_LEN",
    "MAX_PROMPT_ELEMENTS",
    "MAX_STATIC_TEXT_ELEMENTS",
    "MAX_UI_ELEMENTS",
    "OCR_MERGE_MIN_UIA_CONTROLS",
    "UIElement",
    "UIElementTable",
    "UiaActionResult",
    "build_element_table",
    "compute_relaxed_drift_px",
    "diff_ui_tables",
    "extract_ui_elements",
    "merge_ocr_spans",
    "probe_element_at_point",
    "redact_element_value",
    "resolve_element",
    "sanitize_element_name",
    "uia_press_element",
    "uia_set_value",
]
