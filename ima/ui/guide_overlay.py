# Adapted from walidboulanouar/freefall (MIT License)
"""Click-through, capture-excluded PySide6 Guide Mode screen annotation overlay."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget

from ima.ui.guide_grammar import (
    MAX_ANNOTATIONS,
    AnnotationKind,
    GuideAnnotation,
    map_annotations_to_rect,
    parse_annotations,
)
from ima.ui.mascot_assets import detect_windows_accessibility, ui_font
from ima.vision.capture import exclude_window_from_capture


@dataclass
class _OverlayItem:
    annotation: GuideAnnotation
    opacity: float = 1.0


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

    def __init__(
        self,
        *,
        auto_clear_ms: int = DEFAULT_AUTO_CLEAR_MS,
        exclude_from_capture: bool = True,
        max_shapes: int = MAX_ANNOTATIONS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._default_auto_clear_ms = max(0, int(auto_clear_ms))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._max_shapes = max(1, int(max_shapes))
        reduce_motion, _ = detect_windows_accessibility()
        self._reduced_motion = reduce_motion

        self._items: list[_OverlayItem] = []
        self._fading_all = False
        self._fade_elapsed_ms = 0
        self._target_logical_rect: QRect | None = None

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
        """Immediately clear all annotations and hide the overlay (e.g. Esc / F12 KillSwitch)."""
        self._stop_timers()
        had_items = bool(self._items)
        self._items.clear()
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
        if not self._items:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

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

        painter.end()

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

        # Subtle elevation shadow
        shadow_rect = pill_rect.adjusted(-1.0, 2.0, 1.0, 4.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 120))
        painter.drawRoundedRect(shadow_rect, 7.0, 7.0)

        # Antigravity Carbon pill body + crisp accent border
        border = QColor(accent_color)
        border.setAlpha(210)
        painter.setBrush(QColor(24, 25, 28, 240))
        painter.setPen(QPen(border, 1.2))
        painter.drawRoundedRect(pill_rect, 7.0, 7.0)

        painter.setPen(QColor("#ECEEF2"))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, text)
