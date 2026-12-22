"""Skydive screen-edge perimeter aura overlay — lightweight, click-through, zero idle CPU."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPen,
    QPolygonF,
    QScreen,
)
from PySide6.QtWidgets import QWidget

from ima.models import GlassTheme
from ima.ui.mascot_assets import AGY_ACCENT, AGY_FOCUS_BLUE, SUNSHINE_GOLD, detect_windows_accessibility

try:
    from ima.vision.capture import exclude_window_from_capture
except ImportError:
    exclude_window_from_capture = None  # type: ignore[assignment]

_VALID_MODES = frozenset({"off", "listening", "acting", "paused", "safety"})

# Per-mode visual parameters: (edge_hex, inner_hex, base_alpha, pulse_amp, band_px, border_width, pulse_step)
_MODE_SPECS_DARK: dict[str, tuple[str, str, int, int, float, float, float]] = {
    "listening": (AGY_FOCUS_BLUE, AGY_ACCENT, 76, 36, 46.0, 2.0, 0.10),
    "acting": (AGY_ACCENT, AGY_FOCUS_BLUE, 108, 34, 42.0, 2.4, 0.15),
    "paused": (SUNSHINE_GOLD, SUNSHINE_GOLD, 52, 12, 34.0, 1.5, 0.05),
    "safety": (SUNSHINE_GOLD, SUNSHINE_GOLD, 92, 28, 44.0, 2.2, 0.12),
}

_MODE_SPECS_LIGHT: dict[str, tuple[str, str, int, int, float, float, float]] = {
    "listening": (AGY_ACCENT, AGY_FOCUS_BLUE, 56, 26, 42.0, 2.0, 0.10),
    "acting": (AGY_ACCENT, AGY_FOCUS_BLUE, 84, 24, 38.0, 2.4, 0.15),
    "paused": (SUNSHINE_GOLD, SUNSHINE_GOLD, 42, 10, 32.0, 1.5, 0.05),
    "safety": (SUNSHINE_GOLD, SUNSHINE_GOLD, 76, 22, 42.0, 2.2, 0.12),
}


class SkydiveAuraOverlay(QWidget):
    """Click-through screen-edge perimeter glow overlay for Skydive runtime states.

    Paints only thin layered linear-gradient edge strips (clipped to 45-degree edge
    trapezoids for seamless corners) plus a crisp perimeter border line. The center of
    the screen is left completely unobstructed, and the animation timer stops whenever
    the mode is ``"off"``, disabled, hidden, or reduced-motion is enabled.
    """

    def __init__(
        self,
        theme: GlassTheme = GlassTheme.DARK,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, _ = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._enabled = True
        self._mode = "off"
        self._exclude_from_capture = True
        self._screen: QScreen | None = None
        self._phase = 0.0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

        self._sync_screen_geometry()

    @property
    def mode(self) -> str:
        """Return active aura mode ('off', 'listening', 'acting', 'paused', or 'safety')."""
        return self._mode

    @property
    def enabled(self) -> bool:
        """Return whether the aura overlay is enabled."""
        return self._enabled

    @property
    def theme(self) -> GlassTheme:
        """Return active UI theme."""
        return self._theme

    @property
    def reduced_motion(self) -> bool:
        """Return whether animations are suppressed."""
        return self._reduced_motion

    @property
    def is_animating(self) -> bool:
        """Return True while the breathing animation timer is running."""
        return self._timer.isActive()

    def set_screen(self, screen: QScreen | None) -> None:
        """Target a specific display (or fall back to the primary screen when None)."""
        self._screen = screen
        self._sync_screen_geometry()
        if self.isVisible():
            self.update()

    def set_mode(self, mode: str) -> None:
        """Switch aura mode ('off', 'listening', 'acting', 'paused', 'safety')."""
        normalized = str(mode or "off").strip().lower()
        if normalized not in _VALID_MODES:
            normalized = "off"
        if normalized == self._mode and (
            (normalized == "off" or not self._enabled) == (not self.isVisible())
        ):
            return
        self._mode = normalized
        self._sync_state()

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable the overlay. Disabling immediately hides and stops the timer."""
        self._enabled = bool(enabled)
        self._sync_state()

    def set_theme(self, theme: GlassTheme) -> None:
        """Update dark/light edge intensity tokens."""
        self._theme = theme
        if self.isVisible():
            self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        """Disable or re-enable breathing edge pulse animation."""
        self._reduced_motion = bool(enabled)
        self._sync_timer()
        if self.isVisible():
            self.update()

    def set_exclude_from_capture(self, excluded: bool) -> bool:
        """Update WDA_EXCLUDEFROMCAPTURE state safely on the overlay handle if created."""
        self._exclude_from_capture = bool(excluded)
        return self._apply_capture_exclusion()

    def _apply_capture_exclusion(self) -> bool:
        if exclude_window_from_capture is None:
            return False
        if not self.isVisible() and not self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            return False
        try:
            hwnd = int(self.winId())
        except Exception:
            return False
        if not hwnd:
            return False
        try:
            return bool(exclude_window_from_capture(hwnd, self._exclude_from_capture))
        except Exception:
            return False

    def _resolve_target_screen(self) -> QScreen | None:
        if self._screen is not None:
            return self._screen
        app = QGuiApplication.instance()
        if app is None:
            return None
        return QGuiApplication.primaryScreen()

    def _sync_screen_geometry(self) -> None:
        screen = self._resolve_target_screen()
        if screen is None:
            return
        geom = screen.geometry()
        if geom.isValid() and self.geometry() != geom:
            self.setGeometry(geom)

    def _sync_timer(self) -> None:
        should_animate = (
            self._enabled
            and self._mode != "off"
            and not self._reduced_motion
            and self.isVisible()
        )
        if should_animate:
            if not self._timer.isActive():
                self._timer.start()
        else:
            if self._timer.isActive():
                self._timer.stop()

    def _sync_state(self) -> None:
        active = self._enabled and self._mode != "off"
        if not active:
            self._timer.stop()
            if self.isVisible():
                self.hide()
            return

        self._sync_screen_geometry()
        if not self.isVisible():
            self.show()
        self.raise_()
        self._apply_capture_exclusion()
        self._sync_timer()
        self.update()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._apply_capture_exclusion()
        self._sync_timer()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        specs = _MODE_SPECS_DARK if self._theme == GlassTheme.DARK else _MODE_SPECS_LIGHT
        spec = specs.get(self._mode)
        step = spec[6] if spec is not None else 0.10
        self._phase = (self._phase + step) % (2.0 * math.pi)
        self.update()

    def _paint_edge_strip(
        self,
        painter: QPainter,
        polygon: QPolygonF,
        start: QPointF,
        end: QPointF,
        edge_color: QColor,
        mid_color: QColor,
        transparent: QColor,
    ) -> None:
        grad = QLinearGradient(start, end)
        grad.setColorAt(0.0, edge_color)
        grad.setColorAt(0.32, mid_color)
        grad.setColorAt(1.0, transparent)
        painter.setBrush(grad)
        painter.drawPolygon(polygon)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        if not self._enabled or self._mode == "off":
            return
        specs = _MODE_SPECS_DARK if self._theme == GlassTheme.DARK else _MODE_SPECS_LIGHT
        spec = specs.get(self._mode)
        if spec is None:
            return

        edge_hex, inner_hex, base_alpha, pulse_amp, band_px, border_w, _ = spec
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return

        band = min(band_px, w * 0.25, h * 0.25)
        pulse = 0.55 if self._reduced_motion else (0.5 + 0.5 * math.sin(self._phase))
        alpha_edge = max(0, min(255, int(round(base_alpha + pulse_amp * pulse))))
        alpha_mid = max(0, min(255, int(round(alpha_edge * 0.36))))

        edge_col = QColor(edge_hex)
        edge_col.setAlpha(alpha_edge)
        mid_col = QColor(inner_hex)
        mid_col.setAlpha(alpha_mid)
        transparent = QColor(inner_hex)
        transparent.setAlpha(0)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        # Seamless 45-degree corner trapezoids prevent double-alpha overlap at corners
        top_poly = QPolygonF(
            [QPointF(0.0, 0.0), QPointF(w, 0.0), QPointF(w - band, band), QPointF(band, band)]
        )
        bottom_poly = QPolygonF(
            [QPointF(band, h - band), QPointF(w - band, h - band), QPointF(w, h), QPointF(0.0, h)]
        )
        left_poly = QPolygonF(
            [QPointF(0.0, 0.0), QPointF(band, band), QPointF(band, h - band), QPointF(0.0, h)]
        )
        right_poly = QPolygonF(
            [QPointF(w, 0.0), QPointF(w, h), QPointF(w - band, h - band), QPointF(w - band, band)]
        )

        self._paint_edge_strip(painter, top_poly, QPointF(0.0, 0.0), QPointF(0.0, band), edge_col, mid_col, transparent)
        self._paint_edge_strip(painter, bottom_poly, QPointF(0.0, h), QPointF(0.0, h - band), edge_col, mid_col, transparent)
        self._paint_edge_strip(painter, left_poly, QPointF(0.0, 0.0), QPointF(band, 0.0), edge_col, mid_col, transparent)
        self._paint_edge_strip(painter, right_poly, QPointF(w, 0.0), QPointF(w - band, 0.0), edge_col, mid_col, transparent)

        # Crisp thin perimeter rim
        rim_col = QColor(edge_hex)
        rim_col.setAlpha(max(0, min(255, int(round(alpha_edge * 1.9 + 24)))))
        half = border_w * 0.5
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim_col, border_w))
        painter.drawRect(QRectF(half, half, max(0.0, w - border_w), max(0.0, h - border_w)))

        # Subtle inner specular hairline for definition
        hair_col = QColor(inner_hex)
        hair_col.setAlpha(max(0, min(255, int(round(alpha_edge * 0.65)))))
        inset = border_w + 1.5
        if w > inset * 2.0 and h > inset * 2.0:
            painter.setPen(QPen(hair_col, 1.0))
            painter.drawRect(QRectF(inset, inset, w - inset * 2.0, h - inset * 2.0))

        painter.end()
