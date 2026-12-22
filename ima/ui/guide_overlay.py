# Adapted from walidboulanouar/freefall (MIT License)
"""Click-through, capture-excluded PySide6 Guide Mode screen annotation overlay."""

from __future__ import annotations

import math
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from PySide6.QtCore import QByteArray, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

from ima.models import GlassTheme
from ima.vision.guide_grammar import (
    MAX_ANNOTATIONS,
    AnnotationKind,
    GuideAnnotation,
    map_annotations_to_rect,
    parse_annotations,
)
from ima.ui.mascot_assets import AGY_ACCENT, detect_windows_accessibility, ui_font
from ima.vision.capture import exclude_window_from_capture

CURSOR_VIEWBOX_SIZE: float = 120.0
CURSOR_HOTSPOT_X: float = 14.48
CURSOR_HOTSPOT_Y: float = 15.55
DEFAULT_CURSOR_SIZE: float = 42.0
_CURSOR_SVG_PATH = Path(__file__).resolve().parents[2] / "design" / "assets" / "cursor_blob.svg"


@dataclass
class _OverlayItem:
    annotation: GuideAnnotation
    opacity: float = 1.0


@dataclass
class _ClickRipple:
    x: float
    y: float
    color: QColor
    elapsed_ms: float = 0.0
    duration_ms: float = 320.0


@lru_cache(maxsize=2)
def _load_cursor_svg_asset(resolved_path: str) -> tuple[bytes, float, float] | None:
    """Load cursor SVG bytes and tip hotspot metadata from disk; return None if missing."""
    path = Path(resolved_path)
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        root = ET.fromstring(raw)
        hx = float(root.attrib.get("data-hotspot-x", CURSOR_HOTSPOT_X))
        hy = float(root.attrib.get("data-hotspot-y", CURSOR_HOTSPOT_Y))
    except (OSError, ValueError, ET.ParseError):
        return None
    return (raw, hx, hy)


def _render_fallback_cursor_image(px_size: int) -> QImage:
    """Draw a minimal vector fallback Cloud Cursor when cursor_blob.svg is unavailable."""
    image = QImage(px_size, px_size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = px_size / CURSOR_VIEWBOX_SIZE
    painter.scale(scale, scale)

    body = QPainterPath()
    body.moveTo(14.5, 15.5)
    body.lineTo(66.0, 29.0)
    body.cubicTo(88.0, 35.0, 106.0, 44.0, 100.0, 62.0)
    body.cubicTo(94.0, 74.0, 106.0, 88.0, 92.0, 102.0)
    body.cubicTo(78.0, 110.0, 68.0, 96.0, 64.0, 95.0)
    body.cubicTo(54.0, 108.0, 30.0, 104.0, 29.0, 84.0)
    body.lineTo(13.0, 26.0)
    body.cubicTo(11.0, 19.0, 12.0, 16.0, 14.5, 15.5)
    body.closeSubpath()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(AGY_ACCENT))
    painter.drawPath(body)

    painter.setBrush(QColor("#FFFFFF"))
    for ex, ey in ((41.5, 50.5), (60.0, 54.0)):
        painter.save()
        painter.translate(ex, ey)
        painter.rotate(12.0)
        painter.drawRoundedRect(QRectF(-5.2, -11.0, 10.4, 22.0), 5.2, 5.2)
        painter.restore()

    painter.end()
    return image


def _tint_pixmap_shadow(image: QImage, color: QColor, dpr: float) -> QPixmap:
    """Create a silhouette-matching solid shadow pixmap from an ARGB cursor image."""
    shadow = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
    shadow.fill(Qt.GlobalColor.transparent)
    painter = QPainter(shadow)
    painter.drawImage(0, 0, image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(shadow.rect(), color)
    painter.end()
    pix = QPixmap.fromImage(shadow)
    pix.setDevicePixelRatio(dpr)
    return pix


def _ease_out_cubic(t: float) -> float:
    clamped = max(0.0, min(1.0, t))
    inv = 1.0 - clamped
    return 1.0 - inv * inv * inv


@lru_cache(maxsize=16)
def _cached_cursor_pixmaps(
    svg_path: str,
    size_dip: int,
    dpr_key: int,
) -> tuple[QPixmap, QPixmap, QPixmap, float, float]:
    """Return cached (cursor_pix, dark_shadow_pix, light_shadow_pix, hotspot_x, hotspot_y)."""
    dpr = max(1.0, dpr_key / 100.0)
    px_size = max(16, int(round(size_dip * dpr)))
    loaded = _load_cursor_svg_asset(svg_path)
    if loaded is not None:
        svg_bytes, hx, hy = loaded
        renderer = QSvgRenderer(QByteArray(svg_bytes))
        if renderer.isValid():
            image = QImage(px_size, px_size, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            renderer.render(painter)
            painter.end()
        else:
            image = _render_fallback_cursor_image(px_size)
            hx, hy = CURSOR_HOTSPOT_X, CURSOR_HOTSPOT_Y
    else:
        image = _render_fallback_cursor_image(px_size)
        hx, hy = CURSOR_HOTSPOT_X, CURSOR_HOTSPOT_Y

    cursor_pix = QPixmap.fromImage(image)
    cursor_pix.setDevicePixelRatio(dpr)
    dark_shadow = _tint_pixmap_shadow(image, QColor(0, 0, 0, 125), dpr)
    light_shadow = _tint_pixmap_shadow(image, QColor(15, 23, 42, 68), dpr)
    return (cursor_pix, dark_shadow, light_shadow, hx, hy)


def _annotation_bounds(ann: GuideAnnotation) -> QRectF:
    """Return an approximate logical-DIP bounding rect for erase hit-testing."""
    if ann.kind in (AnnotationKind.BOX, AnnotationKind.HIGHLIGHT):
        return QRectF(ann.x, ann.y, max(1.0, ann.w), max(1.0, ann.h))
    if ann.kind == AnnotationKind.CIRCLE:
        r = max(1.0, ann.r)
        return QRectF(ann.x - r, ann.y - r, r * 2.0, r * 2.0)
    if ann.kind == AnnotationKind.ARROW:
        left = min(ann.x1, ann.x2)
        top = min(ann.y1, ann.y2)
        w = max(8.0, abs(ann.x2 - ann.x1))
        h = max(8.0, abs(ann.y2 - ann.y1))
        return QRectF(left, top, w, h)
    if ann.kind in (AnnotationKind.POINT, AnnotationKind.STEP):
        return QRectF(ann.x - 16.0, ann.y - 16.0, 32.0, 32.0)
    if ann.kind == AnnotationKind.LABEL:
        est_w = max(48.0, len(ann.label) * 7.5 + 20.0)
        return QRectF(ann.x, ann.y, est_w, 28.0)
    return QRectF()


class GuideOverlay(QWidget):
    """Translucent, click-through vector overlay for read-only Guide Mode annotations."""

    annotations_changed = Signal(int)
    cleared = Signal()

    DEFAULT_AUTO_CLEAR_MS = 12_000
    FADE_INTERVAL_MS = 30
    FADE_DURATION_MS = 360
    OVERLAY_PADDING = 48
    ANIM_INTERVAL_MS = 16
    CURSOR_GLIDE_MS = 180.0
    CURSOR_FADE_OUT_MS = 180.0
    CURSOR_BOUNCE_MS = 220.0
    RIPPLE_DURATION_MS = 320.0
    CURSOR_SIZE = DEFAULT_CURSOR_SIZE

    def __init__(
        self,
        *,
        auto_clear_ms: int = DEFAULT_AUTO_CLEAR_MS,
        exclude_from_capture: bool = True,
        max_shapes: int = MAX_ANNOTATIONS,
        theme: GlassTheme = GlassTheme.DARK,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._default_auto_clear_ms = max(0, int(auto_clear_ms))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._max_shapes = max(1, int(max_shapes))
        self._theme: GlassTheme = self._coerce_theme(theme)
        reduce_motion, _ = detect_windows_accessibility()
        self._reduced_motion = reduce_motion

        self._items: list[_OverlayItem] = []
        self._fading_all = False
        self._fade_elapsed_ms = 0
        self._target_logical_rect: QRect | None = None

        # Animated Cloud Cursor & click ripple state
        self._cursor_svg_path = str(_CURSOR_SVG_PATH.resolve())
        self._cursor_visible = False
        self._cursor_x = 0.0
        self._cursor_y = 0.0
        self._cursor_start_x = 0.0
        self._cursor_start_y = 0.0
        self._cursor_target_x = 0.0
        self._cursor_target_y = 0.0
        self._cursor_glide_elapsed_ms = 0.0
        self._cursor_gliding = False
        self._cursor_opacity = 0.0
        self._cursor_fading_out = False
        self._cursor_fade_elapsed_ms = 0.0
        self._cursor_label = ""
        self._cursor_pending_ripple = False
        self._cursor_bounce_elapsed_ms: float | None = None
        self._cursor_scale = 1.0
        self._ripples: list[_ClickRipple] = []
        self._last_anim_ts: float | None = None

        self.setWindowFlags(
            Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("IMA Guide Overlay")

        self._auto_clear_timer = QTimer(self)
        self._auto_clear_timer.setSingleShot(True)
        self._auto_clear_timer.timeout.connect(self._on_auto_clear_timeout)

        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(self.FADE_INTERVAL_MS)
        self._fade_timer.timeout.connect(self._on_fade_tick)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(self.ANIM_INTERVAL_MS)
        self._anim_timer.timeout.connect(self._on_anim_tick)

    @staticmethod
    def _coerce_theme(theme: GlassTheme | str) -> GlassTheme:
        if isinstance(theme, GlassTheme):
            return theme
        raw = str(theme).strip().lower()
        if raw == GlassTheme.LIGHT.value:
            return GlassTheme.LIGHT
        return GlassTheme.DARK

    @property
    def theme(self) -> GlassTheme:
        """Return the active pill/halo visual theme."""
        return self._theme

    def set_theme(self, theme: GlassTheme | str) -> None:
        """Switch pill and halo styling between Dark Carbon and Light frosted glass."""
        resolved = self._coerce_theme(theme)
        if resolved == self._theme:
            return
        self._theme = resolved
        if self._items or self._cursor_visible or self._ripples:
            self.update()

    @property
    def annotations(self) -> list[GuideAnnotation]:
        """Return currently active annotations in screen logical-DIP coordinates."""
        return [item.annotation for item in self._items]

    @property
    def auto_clear_active(self) -> bool:
        """Return True if the auto-clear or fade timer is currently running."""
        return self._auto_clear_timer.isActive() or self._fade_timer.isActive()

    @property
    def exclude_from_capture_enabled(self) -> bool:
        return self._exclude_from_capture

    def set_exclude_from_capture(self, excluded: bool) -> bool:
        """Update WDA_EXCLUDEFROMCAPTURE state on the overlay window handle if created."""
        self._exclude_from_capture = bool(excluded)
        return self._apply_capture_exclusion()

    def _apply_capture_exclusion(self) -> bool:
        try:
            hwnd = int(self.winId())
        except Exception:
            return False
        if not hwnd:
            return False
        return exclude_window_from_capture(hwnd, self._exclude_from_capture)

    @staticmethod
    def resolve_dpi_scale(
        target_rect: tuple[float, float, float, float] | None = None,
        fallback: float = 1.0,
    ) -> float:
        """Resolve display DPI scale factor for a physical-pixel target_rect."""
        app = QGuiApplication.instance()
        if app is None:
            return max(0.25, float(fallback))

        screen = None
        if target_rect is not None:
            cx = int(round(target_rect[0] + target_rect[2] * 0.5))
            cy = int(round(target_rect[1] + target_rect[3] * 0.5))
            for cand in QGuiApplication.screens():
                dpr = float(cand.devicePixelRatio() or 1.0)
                geom = cand.geometry()
                phys = QRect(
                    int(round(geom.x() * dpr)),
                    int(round(geom.y() * dpr)),
                    int(round(geom.width() * dpr)),
                    int(round(geom.height() * dpr)),
                )
                if phys.contains(cx, cy):
                    screen = cand
                    break
            if screen is None:
                screen = QGuiApplication.screenAt(QPoint(cx, cy))

        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            return max(0.25, float(fallback))
        return max(0.25, float(screen.devicePixelRatio() or fallback))

    def _default_target_rect(self, dpi_scale: float) -> tuple[float, float, float, float]:
        app = QGuiApplication.instance()
        screen = QGuiApplication.primaryScreen() if app is not None else None
        if screen is not None:
            g = screen.geometry()
            return (
                float(g.x()) * dpi_scale,
                float(g.y()) * dpi_scale,
                max(1.0, float(g.width()) * dpi_scale),
                max(1.0, float(g.height()) * dpi_scale),
            )
        return (0.0, 0.0, 1920.0 * dpi_scale, 1080.0 * dpi_scale)

    def _ensure_overlay_covers_point(self, x: float, y: float, pad: int = 64) -> None:
        """Ensure overlay geometry in logical DIPs covers the screen containing (x, y)."""
        ix, iy = int(round(x)), int(round(y))
        app = QGuiApplication.instance()
        screen = None
        if app is not None:
            screen = QGuiApplication.screenAt(QPoint(ix, iy)) or QGuiApplication.primaryScreen()
        if screen is not None:
            screen_geom = screen.geometry()
            if screen_geom.contains(ix, iy):
                geom = screen_geom
            else:
                pt_rect = QRect(ix - pad, iy - pad, pad * 2, pad * 2)
                geom = screen_geom.united(pt_rect)
        else:
            geom = QRect(ix - pad, iy - pad, pad * 2, pad * 2)
        if self._target_logical_rect is not None and (self._items or self._cursor_visible):
            geom = geom.united(self._target_logical_rect)
        if self._target_logical_rect != geom or self.geometry() != geom:
            self._target_logical_rect = geom
            self.setGeometry(geom)

    def _physical_to_logical(self, px_x: float, px_y: float) -> tuple[float, float]:
        """Convert physical screen pixel coordinates into logical Qt DIP coordinates."""
        app = QGuiApplication.instance()
        if app is None:
            return (float(px_x), float(px_y))
        ix = int(round(px_x))
        iy = int(round(px_y))
        for cand in QGuiApplication.screens():
            dpr = max(0.25, float(cand.devicePixelRatio() or 1.0))
            geom = cand.geometry()
            phys = QRect(
                int(round(geom.x() * dpr)),
                int(round(geom.y() * dpr)),
                int(round(geom.width() * dpr)),
                int(round(geom.height() * dpr)),
            )
            if phys.contains(ix, iy):
                return (
                    geom.x() + (float(px_x) - phys.x()) / dpr,
                    geom.y() + (float(px_y) - phys.y()) / dpr,
                )
        primary = QGuiApplication.primaryScreen()
        if primary is not None:
            dpr = max(0.25, float(primary.devicePixelRatio() or 1.0))
            return (float(px_x) / dpr, float(px_y) / dpr)
        return (float(px_x), float(px_y))

    def move_cursor(
        self,
        x: float,
        y: float,
        *,
        clicking: bool = False,
        label: str = "",
    ) -> None:
        """Show or smoothly glide the Cloud Cursor tip hotspot to logical DIP coords (x, y).

        Coordinates are in logical screen/virtual-desktop DIPs (matching ``self.geometry()``
        and mapped ``GuideAnnotation`` items). For raw physical screen pixels, call
        :meth:`move_cursor_physical`.
        """
        tx = float(x)
        ty = float(y)
        was_visible = self._cursor_visible and self._cursor_opacity > 0.01
        self._cursor_visible = True
        self._cursor_fading_out = False
        self._cursor_fade_elapsed_ms = 0.0
        self._cursor_opacity = 1.0
        self._cursor_label = label.strip()
        self._cursor_target_x = tx
        self._cursor_target_y = ty

        self._ensure_overlay_covers_point(tx, ty)
        if not self.isVisible():
            self.show()
            self.raise_()
            self._apply_capture_exclusion()

        dist = math.hypot(tx - self._cursor_x, ty - self._cursor_y) if was_visible else 0.0
        if self._reduced_motion or not was_visible or dist < 1.5:
            self._cursor_x = tx
            self._cursor_y = ty
            self._cursor_start_x = tx
            self._cursor_start_y = ty
            self._cursor_gliding = False
            self._cursor_glide_elapsed_ms = 0.0
            self._cursor_pending_ripple = False
            if clicking:
                self.show_click_ripple(tx, ty)
        else:
            self._cursor_start_x = self._cursor_x
            self._cursor_start_y = self._cursor_y
            self._cursor_glide_elapsed_ms = 0.0
            self._cursor_gliding = True
            self._cursor_pending_ripple = bool(clicking)
            self._start_anim_timer()

        self.update()

    def move_cursor_physical(
        self,
        px_x: float,
        px_y: float,
        *,
        clicking: bool = False,
        label: str = "",
    ) -> None:
        """Convert physical screen pixels to logical DIPs and move the Cloud Cursor tip hotspot."""
        lx, ly = self._physical_to_logical(px_x, px_y)
        self.move_cursor(lx, ly, clicking=clicking, label=label)

    def show_click_ripple(
        self,
        x: float,
        y: float,
        *,
        color: str = AGY_ACCENT,
    ) -> None:
        """Play an expanding ring ripple at logical DIP coords (x, y) and bounce the cursor."""
        if self._reduced_motion:
            return
        tx = float(x)
        ty = float(y)
        qcolor = QColor(color)
        if not qcolor.isValid():
            qcolor = QColor(AGY_ACCENT)

        self._ensure_overlay_covers_point(tx, ty)
        if not self.isVisible():
            self.show()
            self.raise_()
            self._apply_capture_exclusion()

        self._ripples.append(
            _ClickRipple(x=tx, y=ty, color=qcolor, elapsed_ms=0.0, duration_ms=self.RIPPLE_DURATION_MS)
        )
        if self._cursor_visible and not self._cursor_fading_out:
            self._cursor_bounce_elapsed_ms = 0.0
            self._cursor_scale = 0.88
        self._start_anim_timer()
        self.update()

    def hide_cursor(self) -> None:
        """Fade out and clear the Cloud Cursor without affecting Guide annotations."""
        if not self._cursor_visible:
            return
        self._cursor_gliding = False
        self._cursor_pending_ripple = False
        self._cursor_bounce_elapsed_ms = None
        self._cursor_scale = 1.0
        if self._reduced_motion or self._cursor_opacity <= 0.01:
            self._clear_cursor_state()
            if not self._items and not self._ripples:
                self.hide()
            self.update()
            return
        self._cursor_fading_out = True
        self._cursor_fade_elapsed_ms = 0.0
        self._start_anim_timer()
        self.update()

    def _clear_cursor_state(self) -> None:
        self._cursor_visible = False
        self._cursor_gliding = False
        self._cursor_glide_elapsed_ms = 0.0
        self._cursor_fading_out = False
        self._cursor_fade_elapsed_ms = 0.0
        self._cursor_opacity = 0.0
        self._cursor_label = ""
        self._cursor_pending_ripple = False
        self._cursor_bounce_elapsed_ms = None
        self._cursor_scale = 1.0

    def _start_anim_timer(self) -> None:
        self._last_anim_ts = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _stop_anim_timer(self) -> None:
        if self._anim_timer.isActive():
            self._anim_timer.stop()
        self._last_anim_ts = None

    def _on_anim_tick(self) -> None:
        now = time.monotonic()
        dt_ms = (now - self._last_anim_ts) * 1000.0 if self._last_anim_ts is not None else float(self.ANIM_INTERVAL_MS)
        dt_ms = max(1.0, min(64.0, dt_ms))
        self._last_anim_ts = now

        if self._cursor_gliding:
            self._cursor_glide_elapsed_ms += dt_ms
            t = min(1.0, self._cursor_glide_elapsed_ms / self.CURSOR_GLIDE_MS)
            eased = _ease_out_cubic(t)
            self._cursor_x = self._cursor_start_x + (self._cursor_target_x - self._cursor_start_x) * eased
            self._cursor_y = self._cursor_start_y + (self._cursor_target_y - self._cursor_start_y) * eased
            if t >= 1.0:
                self._cursor_gliding = False
                self._cursor_x = self._cursor_target_x
                self._cursor_y = self._cursor_target_y
                if self._cursor_pending_ripple:
                    self._cursor_pending_ripple = False
                    if not self._reduced_motion:
                        self._ripples.append(
                            _ClickRipple(
                                x=self._cursor_x,
                                y=self._cursor_y,
                                color=QColor(AGY_ACCENT),
                                elapsed_ms=0.0,
                                duration_ms=self.RIPPLE_DURATION_MS,
                            )
                        )
                        self._cursor_bounce_elapsed_ms = 0.0
                        self._cursor_scale = 0.88

        if self._cursor_bounce_elapsed_ms is not None:
            self._cursor_bounce_elapsed_ms += dt_ms
            bt = min(1.0, self._cursor_bounce_elapsed_ms / self.CURSOR_BOUNCE_MS)
            if bt >= 1.0:
                self._cursor_bounce_elapsed_ms = None
                self._cursor_scale = 1.0
            else:
                self._cursor_scale = 0.88 + 0.12 * _ease_out_cubic(bt)

        if self._cursor_fading_out:
            self._cursor_fade_elapsed_ms += dt_ms
            ft = min(1.0, self._cursor_fade_elapsed_ms / self.CURSOR_FADE_OUT_MS)
            self._cursor_opacity = max(0.0, 1.0 - _ease_out_cubic(ft))
            if ft >= 1.0:
                self._clear_cursor_state()
                if not self._items and not self._ripples:
                    self.hide()

        if self._ripples:
            next_ripples: list[_ClickRipple] = []
            for ripple in self._ripples:
                ripple.elapsed_ms += dt_ms
                if ripple.elapsed_ms < ripple.duration_ms:
                    next_ripples.append(ripple)
            self._ripples = next_ripples
            if not self._ripples and not self._items and not self._cursor_visible:
                self.hide()

        still_active = (
            self._cursor_gliding
            or self._cursor_fading_out
            or self._cursor_bounce_elapsed_ms is not None
            or bool(self._ripples)
        )
        if not still_active:
            self._stop_anim_timer()

        self.update()

    def _sync_overlay_geometry(
        self,
        target_rect: tuple[float, float, float, float],
        dpi_scale: float,
    ) -> None:
        """Size and position the overlay widget in logical DIPs to cover target_rect without clipping."""
        scale = max(0.25, float(dpi_scale))
        pad = self.OVERLAY_PADDING
        lx = int(math.floor(target_rect[0] / scale)) - pad
        ly = int(math.floor(target_rect[1] / scale)) - pad
        lw = max(1, int(math.ceil(target_rect[2] / scale))) + pad * 2
        lh = max(1, int(math.ceil(target_rect[3] / scale))) + pad * 2
        logical_target = QRect(lx, ly, lw, lh)

        app = QGuiApplication.instance()
        screen = None
        if app is not None:
            screen = QGuiApplication.screenAt(logical_target.center()) or QGuiApplication.primaryScreen()
        if screen is not None:
            geom = screen.geometry().united(logical_target)
        else:
            geom = logical_target

        self._target_logical_rect = geom
        self.setGeometry(geom)

    def show_annotations(
        self,
        annotations: str | dict[str, Any] | list[Any] | Sequence[GuideAnnotation],
        *,
        target_rect: tuple[float, float, float, float] | None = None,
        dpi_scale: float | None = None,
        source_size: tuple[float, float] | None = None,
        space: str = "norm1000",
        auto_clear_ms: int | None = None,
    ) -> list[GuideAnnotation]:
        """Parse, map onto target_rect, and render annotations, replacing any prior marks."""
        self._stop_timers()
        self._items.clear()
        return self.add_annotations(
            annotations,
            target_rect=target_rect,
            dpi_scale=dpi_scale,
            source_size=source_size,
            space=space,
            auto_clear_ms=auto_clear_ms,
        )

    def add_annotations(
        self,
        annotations: str | dict[str, Any] | list[Any] | Sequence[GuideAnnotation],
        *,
        target_rect: tuple[float, float, float, float] | None = None,
        dpi_scale: float | None = None,
        source_size: tuple[float, float] | None = None,
        space: str = "norm1000",
        auto_clear_ms: int | None = None,
    ) -> list[GuideAnnotation]:
        """Merge parsed or structured annotations onto the active overlay."""
        self._stop_timers()
        for item in self._items:
            item.opacity = 1.0

        parsed = self._coerce_annotations(annotations, space=space)
        resolved_scale = float(dpi_scale) if dpi_scale is not None else self.resolve_dpi_scale(target_rect)
        resolved_scale = max(0.25, resolved_scale)
        rect = target_rect if target_rect is not None else self._default_target_rect(resolved_scale)

        mapped = map_annotations_to_rect(
            parsed,
            rect,
            dpi_scale=resolved_scale,
            source_size=source_size,
        )

        for ann in mapped:
            if ann.kind == AnnotationKind.CLEAR:
                self._items.clear()
                continue
            if ann.kind == AnnotationKind.ERASE:
                if ann.id is not None:
                    self._remove_by_id(ann.id)
                else:
                    self._remove_by_rect(QRectF(ann.x, ann.y, ann.w, ann.h))
                continue
            if ann.id is not None:
                replaced = False
                for idx, existing in enumerate(self._items):
                    if existing.annotation.id == ann.id:
                        self._items[idx] = _OverlayItem(annotation=ann, opacity=1.0)
                        replaced = True
                        break
                if replaced:
                    continue
            if len(self._items) < self._max_shapes:
                self._items.append(_OverlayItem(annotation=ann, opacity=1.0))

        if not self._items:
            if not self._cursor_visible and not self._ripples:
                self.hide()
            self.update()
            self.annotations_changed.emit(0)
            return []

        self._sync_overlay_geometry(rect, resolved_scale)
        self.show()
        self.raise_()
        self._apply_capture_exclusion()
        self.update()

        timeout = self._default_auto_clear_ms if auto_clear_ms is None else max(0, int(auto_clear_ms))
        if timeout > 0 and any(not item.annotation.keep for item in self._items):
            self._auto_clear_timer.start(timeout)

        self.annotations_changed.emit(len(self._items))
        return self.annotations

    def _coerce_annotations(
        self,
        annotations: str | dict[str, Any] | list[Any] | Sequence[GuideAnnotation],
        *,
        space: str,
    ) -> list[GuideAnnotation]:
        if isinstance(annotations, (str, dict)):
            return parse_annotations(annotations, space=space, max_shapes=self._max_shapes)
        seq = list(annotations)
        if not seq:
            return []
        if all(isinstance(item, GuideAnnotation) for item in seq):
            return seq  # type: ignore[return-value]
        return parse_annotations(seq, space=space, max_shapes=self._max_shapes)

    def _remove_by_id(self, target_id: str) -> int:
        before = len(self._items)
        self._items = [item for item in self._items if item.annotation.id != target_id]
        return before - len(self._items)

    def _remove_by_rect(self, erase_rect: QRectF) -> int:
        before = len(self._items)
        self._items = [
            item for item in self._items if not _annotation_bounds(item.annotation).intersects(erase_rect)
        ]
        return before - len(self._items)

    def erase(
        self,
        target_id: str | None = None,
        *,
        rect: tuple[float, float, float, float] | None = None,
    ) -> int:
        """Remove annotations matching target_id or intersecting rect (logical DIPs)."""
        removed = 0
        if target_id is not None:
            clean_id = target_id.strip().lstrip("@")
            removed += self._remove_by_id(clean_id)
        if rect is not None:
            removed += self._remove_by_rect(QRectF(rect[0], rect[1], max(1.0, rect[2]), max(1.0, rect[3])))

        if removed == 0:
            return 0

        if not self._items:
            self._stop_timers()
            if not self._cursor_visible and not self._ripples:
                self.hide()
            self.update()
            self.annotations_changed.emit(0)
            return removed

        if not any(not item.annotation.keep for item in self._items):
            self._stop_timers()

        self.update()
        self.annotations_changed.emit(len(self._items))
        return removed

    def cancel_auto_clear(self) -> None:
        """Cancel any pending auto-clear or fade-out animation and keep current marks opaque."""
        self._stop_timers()
        changed = False
        for item in self._items:
            if item.opacity < 1.0:
                item.opacity = 1.0
                changed = True
        if changed:
            self.update()

    def clear(self) -> None:
        """Immediately clear all annotations, cursor, ripples, and hide the overlay."""
        self._stop_timers()
        self._stop_anim_timer()
        self._clear_cursor_state()
        self._ripples.clear()
        had_items = bool(self._items)
        self._items.clear()
        self._target_logical_rect = None
        self.hide()
        self.update()
        if had_items:
            self.annotations_changed.emit(0)
        self.cleared.emit()

    def _stop_timers(self) -> None:
        self._auto_clear_timer.stop()
        self._fade_timer.stop()
        self._fading_all = False
        self._fade_elapsed_ms = 0

    def _on_auto_clear_timeout(self) -> None:
        if not self._items:
            return
        if self._reduced_motion:
            self._expire_ephemeral_items()
            return
        self._fade_elapsed_ms = 0
        self._fading_all = all(not item.annotation.keep for item in self._items)
        self._fade_timer.start()

    def _on_fade_tick(self) -> None:
        self._fade_elapsed_ms += self.FADE_INTERVAL_MS
        progress = min(1.0, self._fade_elapsed_ms / max(1, self.FADE_DURATION_MS))
        if progress >= 1.0:
            self._fade_timer.stop()
            self._expire_ephemeral_items()
            return
        alpha = max(0.0, 1.0 - progress)
        for item in self._items:
            if not item.annotation.keep:
                item.opacity = alpha
        self.update()

    def _expire_ephemeral_items(self) -> None:
        kept = [item for item in self._items if item.annotation.keep]
        self._items = kept
        if not self._items:
            if not self._cursor_visible and not self._ripples:
                self.hide()
            self.update()
            self.annotations_changed.emit(0)
            self.cleared.emit()
        else:
            for item in self._items:
                item.opacity = 1.0
            self.update()
            self.annotations_changed.emit(len(self._items))

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._apply_capture_exclusion()

    # --------------------------------------------------------- vector rendering

    def paintEvent(self, event) -> None:  # noqa: ANN001
        if not self._items and not self._cursor_visible and not self._ripples:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        ox = float(self.x())
        oy = float(self.y())
        painter.translate(-ox, -oy)
        viewport = QRectF(ox + 6.0, oy + 6.0, max(24.0, self.width() - 12.0), max(24.0, self.height() - 12.0))

        for item in self._items:
            if item.opacity <= 0.01:
                continue
            painter.save()
            painter.setOpacity(item.opacity)
            self._paint_annotation(painter, item.annotation, viewport)
            painter.restore()

        for ripple in self._ripples:
            self._paint_click_ripple(painter, ripple)

        if self._cursor_visible and self._cursor_opacity > 0.01:
            self._paint_cursor(painter, viewport)

        painter.end()

    def _paint_click_ripple(self, painter: QPainter, ripple: _ClickRipple) -> None:
        progress = min(1.0, max(0.0, ripple.elapsed_ms / max(1.0, ripple.duration_ms)))
        eased = _ease_out_cubic(progress)
        fade = (1.0 - progress) ** 1.3
        if fade <= 0.01:
            return

        outer_r = 6.0 + 28.0 * eased
        inner_r = max(3.0, outer_r * 0.62)
        center = QPointF(ripple.x, ripple.y)

        painter.save()
        wash = QColor(ripple.color)
        wash.setAlpha(int(round(48.0 * fade)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(wash)
        painter.drawEllipse(center, outer_r, outer_r)

        ring = QColor(ripple.color)
        ring.setAlpha(int(round(220.0 * fade)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring, max(1.2, 2.6 - 1.1 * eased)))
        painter.drawEllipse(center, outer_r, outer_r)

        echo = QColor(ripple.color)
        echo.setAlpha(int(round(145.0 * fade)))
        painter.setPen(QPen(echo, 1.3))
        painter.drawEllipse(center, inner_r, inner_r)
        painter.restore()

    def _paint_cursor(self, painter: QPainter, viewport: QRectF) -> None:
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        size_dip = max(16, int(round(self.CURSOR_SIZE)))
        cursor_pix, dark_shadow, light_shadow, hx, hy = _cached_cursor_pixmaps(
            self._cursor_svg_path,
            size_dip,
            int(round(dpr * 100.0)),
        )
        scale_to_dip = size_dip / CURSOR_VIEWBOX_SIZE
        draw_x = -hx * scale_to_dip
        draw_y = -hy * scale_to_dip

        painter.save()
        painter.setOpacity(self._cursor_opacity)

        # Anchor press bounce directly at the cursor tip hotspot (self._cursor_x, self._cursor_y)
        painter.save()
        painter.translate(self._cursor_x, self._cursor_y)
        if abs(self._cursor_scale - 1.0) > 1e-4:
            painter.scale(self._cursor_scale, self._cursor_scale)
        shadow_pix = light_shadow if self._theme == GlassTheme.LIGHT else dark_shadow
        painter.drawPixmap(QPointF(draw_x + 1.5, draw_y + 2.5), shadow_pix)
        painter.drawPixmap(QPointF(draw_x, draw_y), cursor_pix)
        painter.restore()

        if self._cursor_label:
            font = ui_font(10, QFont.Weight.DemiBold)
            metrics = QFontMetricsF(font)
            est_w = metrics.horizontalAdvance(self._cursor_label) + 20.0
            est_h = metrics.height() + 10.0
            lx = self._cursor_x + size_dip * 0.92
            ly = self._cursor_y + size_dip * 0.42
            if lx + est_w > viewport.right():
                lx = self._cursor_x - est_w - 10.0
            if ly + est_h > viewport.bottom():
                ly = self._cursor_y - est_h - 8.0
            self._draw_label_pill(painter, lx, ly, self._cursor_label, QColor(AGY_ACCENT), viewport)

        painter.restore()

    def _paint_annotation(self, painter: QPainter, ann: GuideAnnotation, viewport: QRectF) -> None:
        color = QColor(ann.color)
        if not color.isValid():
            color = QColor("#3B82F6")
        halo_color = QColor(0, 0, 0, 150)

        if ann.kind == AnnotationKind.POINT:
            self._paint_point(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.BOX:
            self._paint_box(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.HIGHLIGHT:
            self._paint_highlight(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.CIRCLE:
            self._paint_circle(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.ARROW:
            self._paint_arrow(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.STEP:
            self._paint_step(painter, ann, color, halo_color, viewport)
        elif ann.kind == AnnotationKind.LABEL:
            self._draw_label_pill(painter, ann.x, ann.y, ann.label, color, viewport)

    def _paint_point(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        center = QPointF(ann.x, ann.y)
        outer_r = 14.0
        inner_r = 5.0

        soft_fill = QColor(color)
        soft_fill.setAlpha(45)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(soft_fill)
        painter.drawEllipse(center, outer_r, outer_r)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(halo, float(ann.width) + 2.5))
        painter.drawEllipse(center, outer_r, outer_r)
        painter.setPen(QPen(color, max(2.0, float(ann.width))))
        painter.drawEllipse(center, outer_r, outer_r)

        painter.setPen(QPen(halo, 2.0))
        painter.setBrush(color)
        painter.drawEllipse(center, inner_r, inner_r)

        if ann.label:
            self._draw_label_pill(painter, ann.x + outer_r + 8.0, ann.y - 12.0, ann.label, color, viewport)

    def _paint_box(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        rect = QRectF(ann.x, ann.y, max(2.0, ann.w), max(2.0, ann.h))
        radius = min(8.0, rect.width() * 0.25, rect.height() * 0.25)

        tint = QColor(color)
        tint.setAlpha(24)
        painter.setBrush(tint)
        painter.setPen(QPen(halo, float(ann.width) + 2.5))
        painter.drawRoundedRect(rect, radius, radius)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, float(ann.width)))
        painter.drawRoundedRect(rect, radius, radius)

        if ann.label:
            ly = rect.top() - 28.0 if rect.top() - 32.0 >= viewport.top() else rect.bottom() + 6.0
            self._draw_label_pill(painter, rect.left(), ly, ann.label, color, viewport)

    def _paint_highlight(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        rect = QRectF(ann.x, ann.y, max(2.0, ann.w), max(2.0, ann.h))
        radius = min(8.0, rect.width() * 0.25, rect.height() * 0.25)

        wash = QColor(color)
        wash.setAlpha(60)
        border = QColor(color)
        border.setAlpha(225)

        painter.setPen(QPen(halo, 3.5))
        painter.setBrush(wash)
        painter.drawRoundedRect(rect, radius, radius)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border, max(1.5, float(ann.width) * 0.75)))
        painter.drawRoundedRect(rect, radius, radius)

        if ann.label:
            ly = rect.top() - 28.0 if rect.top() - 32.0 >= viewport.top() else rect.bottom() + 6.0
            self._draw_label_pill(painter, rect.left(), ly, ann.label, color, viewport)

    def _paint_circle(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        center = QPointF(ann.x, ann.y)
        r = max(4.0, ann.r)

        tint = QColor(color)
        tint.setAlpha(22)
        painter.setBrush(tint)
        painter.setPen(QPen(halo, float(ann.width) + 2.5))
        painter.drawEllipse(center, r, r)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, float(ann.width)))
        painter.drawEllipse(center, r, r)

        if ann.label:
            ly = center.y() - r - 30.0 if center.y() - r - 34.0 >= viewport.top() else center.y() + r + 8.0
            self._draw_label_pill(painter, center.x() - r * 0.5, ly, ann.label, color, viewport)

    def _paint_arrow(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        p1 = QPointF(ann.x1, ann.y1)
        p2 = QPointF(ann.x2, ann.y2)
        dx = p2.x() - p1.x()
        dy = p2.y() - p1.y()
        dist = math.hypot(dx, dy)

        if dist < 2.0:
            painter.setPen(QPen(halo, 2.0))
            painter.setBrush(color)
            painter.drawEllipse(p1, 5.0, 5.0)
            if ann.label:
                self._draw_label_pill(painter, p1.x() + 10.0, p1.y() - 12.0, ann.label, color, viewport)
            return

        head_len = max(11.0, float(ann.width) * 3.4)
        spread = 0.44

        if ann.straight:
            ctrl = QPointF((p1.x() + p2.x()) * 0.5, (p1.y() + p2.y()) * 0.5)
            angle = math.atan2(dy, dx)
        else:
            nx = -dy / dist
            ny = dx / dist
            bend = min(44.0, dist * 0.18)
            ctrl = QPointF((p1.x() + p2.x()) * 0.5 + nx * bend, (p1.y() + p2.y()) * 0.5 + ny * bend)
            angle = math.atan2(p2.y() - ctrl.y(), p2.x() - ctrl.x())

        shaft_end = QPointF(
            p2.x() - math.cos(angle) * (head_len * 0.65),
            p2.y() - math.sin(angle) * (head_len * 0.65),
        )
        shaft = QPainterPath(p1)
        if ann.straight:
            shaft.lineTo(shaft_end)
        else:
            shaft.quadTo(ctrl, shaft_end)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(halo, float(ann.width) + 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(shaft)
        painter.setPen(QPen(color, float(ann.width), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(shaft)

        wing1 = QPointF(
            p2.x() - head_len * math.cos(angle - spread),
            p2.y() - head_len * math.sin(angle - spread),
        )
        wing2 = QPointF(
            p2.x() - head_len * math.cos(angle + spread),
            p2.y() - head_len * math.sin(angle + spread),
        )
        head_poly = QPolygonF([p2, wing1, wing2])
        painter.setPen(QPen(halo, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(color)
        painter.drawPolygon(head_poly)

        if ann.label:
            label_pt = ctrl if not ann.straight else QPointF((p1.x() + p2.x()) * 0.5, (p1.y() + p2.y()) * 0.5)
            self._draw_label_pill(painter, label_pt.x() + 8.0, label_pt.y() - 14.0, ann.label, color, viewport)

    def _paint_step(
        self,
        painter: QPainter,
        ann: GuideAnnotation,
        color: QColor,
        halo: QColor,
        viewport: QRectF,
    ) -> None:
        center = QPointF(ann.x, ann.y)
        badge_r = 14.0

        painter.setPen(QPen(halo, 4.0))
        painter.setBrush(color)
        painter.drawEllipse(center, badge_r, badge_r)

        painter.setPen(QPen(QColor("#ECEEF2"), 1.6))
        painter.setBrush(color)
        painter.drawEllipse(center, badge_r, badge_r)

        font = ui_font(10, QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(QColor("#FFFFFF"))
        text_rect = QRectF(center.x() - badge_r, center.y() - badge_r, badge_r * 2.0, badge_r * 2.0)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, str(ann.step))

        if ann.label:
            self._draw_label_pill(painter, center.x() + badge_r + 8.0, center.y() - 13.0, ann.label, color, viewport)

    def _draw_label_pill(
        self,
        painter: QPainter,
        x: float,
        y: float,
        text: str,
        accent_color: QColor,
        viewport: QRectF,
    ) -> None:
        if not text:
            return
        font = ui_font(10, QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = QFontMetricsF(font)
        pad_x = 10.0
        pad_y = 5.0
        text_w = metrics.horizontalAdvance(text)
        text_h = metrics.height()
        pill_w = text_w + pad_x * 2.0
        pill_h = text_h + pad_y * 2.0

        px = max(viewport.left(), min(viewport.right() - pill_w, x))
        py = max(viewport.top(), min(viewport.bottom() - pill_h, y))
        pill_rect = QRectF(px, py, pill_w, pill_h)

        is_light = self._theme == GlassTheme.LIGHT

        # Subtle elevation shadow
        shadow_rect = pill_rect.adjusted(-1.0, 2.0, 1.0, 4.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(15, 23, 42, 42) if is_light else QColor(0, 0, 0, 120))
        painter.drawRoundedRect(shadow_rect, 7.0, 7.0)

        # Theme-aware pill body + crisp accent border
        border = QColor(accent_color)
        border.setAlpha(200 if is_light else 210)
        painter.setBrush(QColor(255, 255, 255, 242) if is_light else QColor(24, 25, 28, 240))
        painter.setPen(QPen(border, 1.2))
        painter.drawRoundedRect(pill_rect, 7.0, 7.0)

        painter.setPen(QColor("#15171C") if is_light else QColor("#ECEEF2"))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, text)
