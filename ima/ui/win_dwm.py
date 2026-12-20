"""Windows 11 DWM native Acrylic, Mica, rounded corners, and border helpers.

Empirical Win11 / PySide6 6.12.1 note (tested on Windows 11 Build 26300):
- ``DwmSetWindowAttribute`` (immersive dark mode 20, rounded corners 33, border color 34,
  system backdrop type 38) and ``DwmExtendFrameIntoClientArea(MARGINS(-1, -1, -1, -1))``
  return ``S_OK`` (0) on frameless Qt6 windows both with and without
  ``Qt.WidgetAttribute.WA_TranslucentBackground`` (``WS_EX_LAYERED``), with clean rounded
  corners, native soft drop shadow, crisp 1px border, and working child-widget painting
  (at 1.25x DPR) as well as ``windowOpacity`` fade transitions.
- To avoid ``WS_EX_LAYERED`` conflicts with live Acrylic/Mica sampling on stricter GPU
  drivers or earlier Win11 builds, ``apply_dwm_backdrop`` only enables the native DWM
  backdrop when ``WA_TranslucentBackground`` is ``False``. Callers opting into native DWM
  should omit ``WA_TranslucentBackground``, set ``WA_NoSystemBackground=True``, and clear
  the client area with ``QPainter.CompositionMode.CompositionMode_Source`` when painting.
- On Windows 11 builds 22000-22620, rounded corners, dark mode, and border color are
  applied cleanly, while ``DWMWA_SYSTEMBACKDROP_TYPE`` (introduced in 22621) is skipped
  and ``apply_dwm_backdrop`` returns ``False``.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import QWidget

# Win11 DWM attribute constants
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWA_SYSTEMBACKDROP_TYPE = 38

# DWM_WINDOW_CORNER_PREFERENCE values
_DWMWCP_ROUND = 2

# DWM_SYSTEMBACKDROP_TYPE values
_DWMSBT_NONE = 1
_DWMSBT_MAINWINDOW = 2  # Mica
_DWMSBT_TRANSIENTWINDOW = 3  # Acrylic

_WIN11_ROUNDED_BUILD = 22000
_WIN11_BACKDROP_BUILD = 22621


class _MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


def _windows_build() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(sys.getwindowsversion().build)
    except Exception:
        return 0


def _is_offscreen_platform() -> bool:
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return True
    app = QGuiApplication.instance()
    if app is not None and app.platformName().strip().lower() == "offscreen":
        return True
    return False


def _color_to_colorref(color: str) -> int | None:
    qc = QColor(color)
    if not qc.isValid():
        return None
    # Windows COLORREF layout is 0x00BBGGRR
    return (qc.blue() << 16) | (qc.green() << 8) | qc.red()


def is_win11_backdrop_supported() -> bool:
    """Return True when running on Win11 >= 22621 with a non-offscreen Qt platform."""
    if sys.platform != "win32":
        return False
    if _is_offscreen_platform():
        return False
    return _windows_build() >= _WIN11_BACKDROP_BUILD


def apply_dwm_backdrop(
    widget: QWidget,
    *,
    material: Literal["acrylic", "mica", "none"] = "acrylic",
    dark: bool = False,
    reduce_transparency: bool = False,
    border_color: str | None = None,
) -> bool:
    """Apply Win11 DWM rounded corners, dark mode, border tint, and Acrylic/Mica backdrop.

    Returns ``True`` when the native system backdrop (Acrylic or Mica) is successfully
    applied, or ``False`` on unsupported platforms, offscreen rendering, reduced
    transparency, ``material == "none"``, ``WA_TranslucentBackground`` windows, builds
    22000-22620 (rounded corners are still applied), or any DWM failure. Never raises.
    """
    if sys.platform != "win32":
        return False
    build = _windows_build()
    if build < _WIN11_ROUNDED_BUILD:
        return False
    if _is_offscreen_platform():
        return False
    if widget.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
        return False
    if reduce_transparency or material == "none":
        return False
    if widget.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
        return False

    backdrop_map = {
        "acrylic": _DWMSBT_TRANSIENTWINDOW,
        "mica": _DWMSBT_MAINWINDOW,
    }
    backdrop_value = backdrop_map.get(material)
    if backdrop_value is None:
        return False

    # Avoid force-allocating a native HWND for hidden widgets that have not been created yet.
    if not widget.isVisible() and not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
        return False

    try:
        raw_id = widget.winId()
        hwnd = int(raw_id) if raw_id else 0
    except Exception:
        return False
    if not hwnd:
        return False

    try:
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        dwmapi.DwmExtendFrameIntoClientArea.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(_MARGINS),
        ]
        dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long

        hwnd_arg = wintypes.HWND(hwnd)

        dark_val = ctypes.c_int(1 if dark else 0)
        dwmapi.DwmSetWindowAttribute(
            hwnd_arg,
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )

        corner_val = ctypes.c_int(_DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            hwnd_arg,
            _DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(corner_val),
            ctypes.sizeof(corner_val),
        )

        if border_color:
            colorref = _color_to_colorref(border_color)
            if colorref is not None:
                border_val = ctypes.c_uint32(colorref)
                dwmapi.DwmSetWindowAttribute(
                    hwnd_arg,
                    _DWMWA_BORDER_COLOR,
                    ctypes.byref(border_val),
                    ctypes.sizeof(border_val),
                )

        if build < _WIN11_BACKDROP_BUILD:
            return False

        margins = _MARGINS(-1, -1, -1, -1)
        hr_extend = dwmapi.DwmExtendFrameIntoClientArea(hwnd_arg, ctypes.byref(margins))

        sb_val = ctypes.c_int(backdrop_value)
        hr_backdrop = dwmapi.DwmSetWindowAttribute(
            hwnd_arg,
            _DWMWA_SYSTEMBACKDROP_TYPE,
            ctypes.byref(sb_val),
            ctypes.sizeof(sb_val),
        )
        return hr_extend == 0 and hr_backdrop == 0
    except Exception:
        return False
