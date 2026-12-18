# Adapted from walidboulanouar/freefall (MIT License)
"""Best-effort Windows UI Automation + MSAA interactive element table for pixel-exact Guide grounding."""

from __future__ import annotations

import ctypes
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Iterable

MAX_UI_ELEMENTS = 100
MAX_PROMPT_ELEMENTS = 80
MAX_ELEMENT_NAME_LEN = 80
DEFAULT_EXTRACT_TIMEOUT_MS = 250.0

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


class UIElementTable:
    """Indexed collection of numbered UI elements (#1..#N) extracted from a window."""

    def __init__(self, elements: Iterable[UIElement] = ()) -> None:
        self.elements: tuple[UIElement, ...] = tuple(elements)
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

    def format_for_prompt(self, max_items: int = MAX_PROMPT_ELEMENTS) -> str:
        """Render a compact, sanitized '#id [Role] Name' table for the VLM prompt."""
        limit = max(1, int(max_items))
        lines: list[str] = []
        for el in self.elements[:limit]:
            safe_name = sanitize_element_name(el.name)
            safe_role = sanitize_element_name(el.role) or "Control"
            if not safe_name:
                continue
            lines.append(f"{el.id} [{safe_role}] {safe_name}")
        return "\n".join(lines)


def build_element_table(
    raw_items: Iterable[tuple[str, str, tuple[int, int, int, int]]],
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = MAX_UI_ELEMENTS,
) -> UIElementTable:
    """Sanitize, filter, deduplicate, and number raw (role, name, rect) items into a UIElementTable."""
    seen: set[tuple[str, int, int]] = set()
    elements: list[UIElement] = []
    cap = max(1, int(max_elements))

    for role, name, rect in raw_items:
        clean_name = sanitize_element_name(name)
        if not clean_name:
            continue
        clean_role = sanitize_element_name(role) or "Control"
        left, top, width, height = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if width <= 0 or height <= 0:
            continue
        if window_rect is not None and not _rects_overlap((left, top, width, height), window_rect):
            continue
        dedup_key = (clean_name.lower(), round(left / 4), round(top / 4))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        idx = len(elements) + 1
        elements.append(
            UIElement(
                id=f"#{idx}",
                role=clean_role,
                name=clean_name,
                rect=(left, top, width, height),
            )
        )
        if len(elements) >= cap:
            break

    return UIElementTable(elements)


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

        limit = min(total.value, 250)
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
                get_pw = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ivt[35])
                get_off = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ivt[38])
                get_rect = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wt.RECT))(ivt[43])

                pw = ctypes.c_int()
                if get_pw(item, ctypes.byref(pw)) == 0 and pw.value != 0:
                    continue

                off = ctypes.c_int()
                if get_off(item, ctypes.byref(off)) == 0 and off.value != 0:
                    continue

                ct = ctypes.c_int()
                if get_ct(item, ctypes.byref(ct)) != 0 or ct.value not in _UIA_INTERACTIVE_ROLES:
                    continue

                bstr = ctypes.c_void_p()
                if get_name(item, ctypes.byref(bstr)) != 0 or not bstr.value:
                    continue
                try:
                    name = ctypes.wstring_at(bstr.value)
                finally:
                    oleaut32.SysFreeString(bstr)

                rc = wt.RECT()
                if get_rect(item, ctypes.byref(rc)) != 0:
                    continue
                w = int(rc.right) - int(rc.left)
                h = int(rc.bottom) - int(rc.top)
                if w > 0 and h > 0:
                    out.append((_UIA_ROLE_NAMES.get(ct.value, "Control"), name, (int(rc.left), int(rc.top), w, h)))
            finally:
                _release_com(item)
    finally:
        _release_com(arr)
        _release_com(cond)
        _release_com(el)
        _release_com(uia)


def extract_ui_elements(
    hwnd: int,
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = MAX_UI_ELEMENTS,
    timeout_ms: float = DEFAULT_EXTRACT_TIMEOUT_MS,
) -> UIElementTable:
    """Best-effort extract visible interactive UI controls (MSAA + UIA) for a Win32 hwnd."""
    if sys.platform != "win32" or not hwnd or int(hwnd) <= 0:
        return UIElementTable()

    deadline = time.monotonic() + max(0.01, float(timeout_ms) / 1000.0)
    raw_items: list[tuple[str, str, tuple[int, int, int, int]]] = []
    co_inited = False

    try:
        ole32 = ctypes.windll.ole32
        hr_co = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        if hr_co in (0, 1):  # S_OK or S_FALSE
            co_inited = True

        _extract_msaa_elements(int(hwnd), deadline, raw_items)
        if time.monotonic() < deadline and len(raw_items) < max_elements:
            _extract_uia_elements(int(hwnd), deadline, raw_items)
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
    "MAX_PROMPT_ELEMENTS",
    "MAX_UI_ELEMENTS",
    "UIElement",
    "UIElementTable",
    "build_element_table",
    "extract_ui_elements",
    "sanitize_element_name",
]
