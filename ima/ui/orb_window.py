"""Floating frameless Tactile Studio mascot medallion with spring drag, momentum snap, and state rings."""

from __future__ import annotations

import math
import random
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QEnterEvent, QMouseEvent, QPainter, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import QWidget

from ima.config import ImaSettings
from ima.models import GlassTheme, ImaState, MascotExpression
from ima.ui.mascot_assets import (
    AGY_ACCENT,
    CORAL_PUNCH,
    ELECTRIC_CYAN,
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    detect_windows_accessibility,
    expression_for_state,
    render_mascot_blink_pixmap,
    render_mascot_pixmap,
    render_mascot_shadow_pixmap,
    screen_work_area,
)
from ima.ui.spring_physics import (
    Spring1D,
    Spring2D,
    clamp_to_work_area,
    rubberband,
    snap_with_momentum,
)


_BLINKABLE_EXPRESSIONS = frozenset(
    {
        MascotExpression.NEUTRAL,
        MascotExpression.HAPPY,
        MascotExpression.CONFUSED,
        MascotExpression.WORRIED,
        MascotExpression.SURPRISED,
    }
)


def _target_tilt_for_expression(expr: MascotExpression) -> float:
    if expr == MascotExpression.EXCITED:
        return -6.0
    if expr == MascotExpression.CONFUSED:
        return 5.5
    if expr in (MascotExpression.HAPPY, MascotExpression.WINK):
        return -3.0
    if expr in (MascotExpression.WORRIED, MascotExpression.SAD):
        return 4.0
    return 0.0


class OrbWindow(QWidget):
    """Always-on-top standalone mascot companion with blink, emotion transitions, and spring physics."""

    clicked = Signal()
    double_clicked = Signal()
    drag_finished = Signal(QPoint)
    state_changed = Signal(object)  # ImaState
    history_requested = Signal()

    ORB_CANVAS_SIZE = 136
    MEDALLION_RADIUS = 50.0
    MASCOT_RENDER_SIZE = 92
    EDGE_MARGIN = 16.0
    DRAG_THRESHOLD_PX = 6.0

    def __init__(
        self,
        settings: ImaSettings | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings or ImaSettings()
        self._theme = self._settings.glass_theme
        self._gpu_connected = bool(
            self._settings.gateway_url or (self._settings.gemini_api_key or "").strip()
        )
        self._state = ImaState.IDLE if self._gpu_connected else ImaState.OFFLINE
        self._expression = (
            MascotExpression.NEUTRAL if self._gpu_connected else MascotExpression.TIRED
        )

        reduce_motion, _ = detect_windows_accessibility()
        self._reduced_motion = reduce_motion

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.ORB_CANVAS_SIZE, self.ORB_CANVAS_SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleName("IMA Mascot Orb")
        self.setToolTip(
            "IMA · Click to chat · Double-click to talk · Drag to move · Right-click for History"
        )

        # Initial resting spot at top-right corner of the work area
        work_area = screen_work_area()
        init_x = work_area[2] - self.ORB_CANVAS_SIZE - self.EDGE_MARGIN
        init_y = work_area[1] + self.EDGE_MARGIN
        init_x, init_y = clamp_to_work_area(
            init_x, init_y, self.ORB_CANVAS_SIZE, work_area, margin=self.EDGE_MARGIN
        )

        self._pos_spring = Spring2D(x=init_x, y=init_y, damping=1.0, response=0.35)
        self._scale_spring = Spring1D(
            value=1.0,
            target=1.0,
            damping=1.0,
            response=0.22,
            position_epsilon=0.002,
            velocity_epsilon=0.01,
        )
        self._tilt_spring = Spring1D(value=0.0, target=0.0, damping=0.9, response=0.35)
        self.move(int(round(init_x)), int(round(init_y)))

        self._dragging = False
        self._hovered = False
        self._moved_past_threshold = False
        self._ignore_next_release = False
        self._grab_offset = QPointF()
        self._press_global = QPointF()
        self._samples: list[tuple[float, float, float]] = []
        self._last_tick = time.perf_counter()
        self._last_anim_tick = self._last_tick
        self._breath_phase = 0.0
        self._orbit_angle = 0.0
        self._audio_level = 0.0
        self._target_audio_level = 0.0
        self._rendered_dpr = self.devicePixelRatioF() or 1.0

        self._prev_pixmap: QPixmap | None = None
        self._expr_blend: float = 1.0
        self._is_blinking = False
        self._double_blink_pending = False

        self._pixmap = render_mascot_pixmap(
            self._expression,
            size=self.MASCOT_RENDER_SIZE,
            device_pixel_ratio=self._rendered_dpr,
        )
        self._blink_pixmap = render_mascot_blink_pixmap(
            size=self.MASCOT_RENDER_SIZE,
            device_pixel_ratio=self._rendered_dpr,
        )
        self._shadow_pixmap = self._render_shadow_pixmap(self._rendered_dpr)

        self._spring_timer = QTimer(self)
        self._spring_timer.setInterval(16)
        self._spring_timer.timeout.connect(self._on_spring_tick)

        self._breath_timer = QTimer(self)
        self._breath_timer.setInterval(16)
        self._breath_timer.timeout.connect(self._on_breath_tick)

        self._blink_timer = QTimer(self)
        self._blink_timer.setSingleShot(True)
        self._blink_timer.timeout.connect(self._on_blink_timer)

        self._blink_end_timer = QTimer(self)
        self._blink_end_timer.setSingleShot(True)
        self._blink_end_timer.setInterval(135)
        self._blink_end_timer.timeout.connect(self._on_blink_end)

    @property
    def state(self) -> ImaState:
        return self._state

    @property
    def expression(self) -> MascotExpression:
        return self._expression

    @property
    def gpu_connected(self) -> bool:
        return self._gpu_connected

    def center_point(self) -> QPoint:
        """Return global screen center of the orb for HUD emergence anchoring."""
        pos = self.pos()
        return QPoint(pos.x() + self.width() // 2, pos.y() + self.height() // 2)

    def _render_shadow_pixmap(self, dpr: float) -> QPixmap:
        dark = self._theme == GlassTheme.DARK
        return render_mascot_shadow_pixmap(
            size=self.MASCOT_RENDER_SIZE,
            color="#000000" if dark else "#0F172A",
            opacity=0.34 if dark else 0.18,
            device_pixel_ratio=dpr,
        )

    def _schedule_next_blink(self, delay_ms: int | None = None) -> None:
        if self._reduced_motion or not self.isVisible():
            return
        self._blink_timer.start(delay_ms if delay_ms is not None else random.randint(3200, 5800))

    def _needs_animation(self) -> bool:
        """Return True only while live visual motion or audio reactivity requires 60Hz repaints."""
        return (
            self._state not in (ImaState.IDLE, ImaState.OFFLINE)
            or self._hovered
            or self._is_blinking
            or self._expr_blend < 1.0
            or self._dragging
            or self._spring_timer.isActive()
            or self._audio_level >= 0.02
            or self._target_audio_level >= 0.02
        )

    def _sync_breath_timer(self) -> None:
        if self._reduced_motion or not self.isVisible() or not self._needs_animation():
            self._breath_timer.stop()
            return
        if not self._breath_timer.isActive():
            self._last_anim_tick = time.perf_counter()
            self._breath_timer.start()

    def set_audio_level(self, level: float) -> None:
        """Update smoothed microphone RMS level (0.0..1.0) for the LISTENING halo pulse."""
        clamped = max(0.0, min(1.0, float(level)))
        self._target_audio_level = clamped
        if self._reduced_motion or not self.isVisible():
            self._audio_level = clamped
            self.update()
        self._sync_breath_timer()

    def _trigger_blink(self, allow_double: bool = False) -> None:
        if self._reduced_motion or self._expression not in _BLINKABLE_EXPRESSIONS:
            return
        self._double_blink_pending = allow_double and random.random() < 0.18
        self._is_blinking = True
        self.update()
        if self.isVisible():
            self._blink_end_timer.start(135)
        self._sync_breath_timer()

    def _on_blink_timer(self) -> None:
        if self._reduced_motion or not self.isVisible():
            return
        if self._expression in _BLINKABLE_EXPRESSIONS and self._expr_blend >= 1.0:
            self._trigger_blink(allow_double=True)
        else:
            self._schedule_next_blink()

    def _on_blink_end(self) -> None:
        self._is_blinking = False
        self.update()
        self._sync_breath_timer()
        if self._double_blink_pending:
            self._double_blink_pending = False
            self._schedule_next_blink(delay_ms=120)
        else:
            self._schedule_next_blink()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        if not self._reduced_motion:
            self._sync_breath_timer()
            if not self._blink_timer.isActive():
                self._schedule_next_blink()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._breath_timer.stop()
        self._spring_timer.stop()
        self._blink_timer.stop()
        self._blink_end_timer.stop()
        self._is_blinking = False
        self._double_blink_pending = False
        super().hideEvent(event)

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        if enabled:
            self._breath_timer.stop()
            self._blink_timer.stop()
            self._blink_end_timer.stop()
            self._breath_phase = 0.0
            self._orbit_angle = 0.0
            self._is_blinking = False
            self._double_blink_pending = False
            self._prev_pixmap = None
            self._expr_blend = 1.0
        elif self.isVisible():
            self._sync_breath_timer()
            self._schedule_next_blink()
        self.update()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._shadow_pixmap = self._render_shadow_pixmap(self.devicePixelRatioF() or 1.0)
        self.update()

    def set_gpu_connected(self, connected: bool) -> None:
        self._gpu_connected = connected
        if self._state in (ImaState.IDLE, ImaState.OFFLINE):
            self._state = ImaState.IDLE if connected else ImaState.OFFLINE
            self.set_expression(
                MascotExpression.NEUTRAL if connected else MascotExpression.TIRED
            )
            self.state_changed.emit(self._state)
        else:
            self.update()

    def set_state(self, state: ImaState) -> None:
        """Transition orb lifecycle state, mascot expression, and ambient aura."""
        self._state = state
        if state == ImaState.IDLE and not self._gpu_connected:
            expr = MascotExpression.TIRED
        else:
            expr = expression_for_state(state)
        self.set_expression(expr)
        self._tilt_spring.retarget(_target_tilt_for_expression(expr), damping=0.85, response=0.28)
        self._ensure_spring_loop()
        self._sync_breath_timer()
        self.state_changed.emit(state)
        self.update()

    def set_expression(self, expr: MascotExpression) -> None:
        """Update pure-white eye expression rendered onto the #2563EB Cloud Blob silhouette."""
        dpr = self.devicePixelRatioF() or 1.0
        dpr_changed = abs(dpr - self._rendered_dpr) >= 0.01
        if dpr_changed:
            self._blink_pixmap = render_mascot_blink_pixmap(
                size=self.MASCOT_RENDER_SIZE,
                device_pixel_ratio=dpr,
            )
            self._shadow_pixmap = self._render_shadow_pixmap(dpr)
        if expr == self._expression and not self._pixmap.isNull() and not dpr_changed:
            return
        self._prev_pixmap = (
            self._pixmap if (not self._reduced_motion and not self._pixmap.isNull()) else None
        )
        self._expression = expr
        self._rendered_dpr = dpr
        self._pixmap = render_mascot_pixmap(
            expr,
            size=self.MASCOT_RENDER_SIZE,
            device_pixel_ratio=dpr,
        )
        self._is_blinking = False
        self._expr_blend = 1.0 if (self._reduced_motion or self._prev_pixmap is None) else 0.0
        if not self._reduced_motion and not self._dragging:
            self._scale_spring.value = 0.95
            self._scale_spring.retarget(
                1.06 if self._hovered else 1.0,
                damping=0.72,
                response=0.24,
            )
            self._tilt_spring.retarget(_target_tilt_for_expression(expr), damping=0.85, response=0.28)
            self._ensure_spring_loop()
        self._sync_breath_timer()
        self.update()

    def move_with_spring(self, x: float, y: float, damping: float = 1.0) -> None:
        """Animate orb smoothly from its live presentation position to (x, y)."""
        work_area = screen_work_area(QPoint(int(x), int(y)))
        cx, cy = clamp_to_work_area(x, y, self.ORB_CANVAS_SIZE, work_area, margin=self.EDGE_MARGIN)
        self._pos_spring.retarget(cx, cy, damping=damping, response=0.35)
        self._ensure_spring_loop()

    def _ensure_spring_loop(self) -> None:
        if not self._spring_timer.isActive():
            self._last_tick = time.perf_counter()
            self._spring_timer.start()
        self._sync_breath_timer()

    def _on_breath_tick(self) -> None:
        now = time.perf_counter()
        dt = min(0.05, max(0.001, now - self._last_anim_tick))
        self._last_anim_tick = now
        self._breath_phase = (self._breath_phase + dt * 2.0) % (2.0 * math.pi)
        self._orbit_angle = (self._orbit_angle + dt * 190.0) % 360.0
        if self._expr_blend < 1.0:
            self._expr_blend = min(1.0, self._expr_blend + dt / 0.22)
            if self._expr_blend >= 1.0:
                self._prev_pixmap = None
        if self._target_audio_level != self._audio_level:
            rate = 18.0 if self._target_audio_level > self._audio_level else 9.0
            blend = min(1.0, dt * rate)
            self._audio_level += (self._target_audio_level - self._audio_level) * blend
            if self._target_audio_level < 0.02 and self._audio_level < 0.005:
                self._audio_level = 0.0
        self.update()
        if not self._needs_animation():
            self._breath_timer.stop()

    def _on_spring_tick(self) -> None:
        now = time.perf_counter()
        dt = now - self._last_tick
        self._last_tick = now

        active = False
        if not self._dragging:
            active = self._pos_spring.step(dt, reduced_motion=self._reduced_motion) or active
            px, py = self._pos_spring.position
            self.move(int(round(px)), int(round(py)))

        active = self._scale_spring.step(dt, reduced_motion=self._reduced_motion) or active
        active = self._tilt_spring.step(dt, reduced_motion=self._reduced_motion) or active
        self.update()

        if not active and not self._dragging:
            self._spring_timer.stop()
            self._sync_breath_timer()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        if not self._dragging:
            self._scale_spring.retarget(1.06, damping=0.82, response=0.18)
            self._ensure_spring_loop()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        if not self._dragging:
            self._scale_spring.retarget(1.0, damping=1.0, response=0.22)
            self._ensure_spring_loop()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.history_requested.emit()
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        # Interruptibility: grab immediately from live presentation position
        gpos = event.globalPosition()
        cur_x, cur_y = self._pos_spring.position
        self._grab_offset = QPointF(gpos.x() - cur_x, gpos.y() - cur_y)
        self._press_global = gpos
        self._moved_past_threshold = False
        self._dragging = False
        self._samples = [(cur_x, cur_y, time.perf_counter())]

        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._scale_spring.retarget(0.94, damping=1.0, response=0.18)
        self._ensure_spring_loop()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            super().mouseMoveEvent(event)
            return

        gpos = event.globalPosition()
        if not self._moved_past_threshold:
            dist = math.hypot(
                gpos.x() - self._press_global.x(),
                gpos.y() - self._press_global.y(),
            )
            if dist < self.DRAG_THRESHOLD_PX:
                return
            self._moved_past_threshold = True
            self._dragging = True
            self._scale_spring.retarget(1.03, damping=1.0, response=0.18)

        work_area = screen_work_area(gpos.toPoint())
        min_x = work_area[0] + self.EDGE_MARGIN
        max_x = max(min_x, work_area[2] - self.ORB_CANVAS_SIZE - self.EDGE_MARGIN)
        min_y = work_area[1] + self.EDGE_MARGIN
        max_y = max(min_y, work_area[3] - self.ORB_CANVAS_SIZE - self.EDGE_MARGIN)

        raw_x = gpos.x() - self._grab_offset.x()
        raw_y = gpos.y() - self._grab_offset.y()

        # Progressive rubber-banding when dragged past safe edges (while keeping above taskbar)
        stage_w = max(240.0, float(work_area[2] - work_area[0]))
        stage_h = max(240.0, float(work_area[3] - work_area[1]))
        if raw_x < min_x:
            raw_x = min_x - rubberband(min_x - raw_x, stage_w * 0.12)
        elif raw_x > max_x:
            raw_x = max_x + rubberband(raw_x - max_x, stage_w * 0.12)

        if raw_y < min_y:
            raw_y = min_y - rubberband(min_y - raw_y, stage_h * 0.12)
        elif raw_y > max_y:
            raw_y = max_y + rubberband(raw_y - max_y, stage_h * 0.12)

        prev_x, _ = self._pos_spring.position
        self._pos_spring.set_value(raw_x, raw_y, snap_target=True)
        self._tilt_spring.retarget(max(-14.0, min(14.0, (raw_x - prev_x) * 0.75)))
        self.move(int(round(raw_x)), int(round(raw_y)))

        now = time.perf_counter()
        self._samples.append((raw_x, raw_y, now))
        while len(self._samples) > 2 and (now - self._samples[0][2]) > 0.09:
            self._samples.pop(0)

        self._ensure_spring_loop()
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._ignore_next_release = True
            self._dragging = False
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return

        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._scale_spring.retarget(1.06 if self._hovered else 1.0, damping=1.0, response=0.25)
        self._tilt_spring.retarget(
            _target_tilt_for_expression(self._expression), damping=0.9, response=0.35
        )

        if self._ignore_next_release:
            self._ignore_next_release = False
            self._dragging = False
            self._ensure_spring_loop()
            event.accept()
            return

        if not self._moved_past_threshold:
            self._dragging = False
            self._ensure_spring_loop()
            self.clicked.emit()
            event.accept()
            return

        self._dragging = False
        vx = 0.0
        vy = 0.0
        if len(self._samples) >= 2:
            x0, y0, t0 = self._samples[0]
            x1, y1, t1 = self._samples[-1]
            dt = max(0.012, t1 - t0)
            vx = (x1 - x0) / dt
            vy = (y1 - y0) / dt

        cur_x, cur_y = self._pos_spring.position
        work_area = screen_work_area(event.globalPosition().toPoint())
        snap_x, snap_y, damping = snap_with_momentum(
            cur_x,
            cur_y,
            vx,
            vy,
            orb_size=self.ORB_CANVAS_SIZE,
            work_area=work_area,
            margin=self.EDGE_MARGIN,
        )
        self._pos_spring.retarget(snap_x, snap_y, vx=vx, vy=vy, damping=damping, response=0.35)
        self._ensure_spring_loop()
        self.drag_finished.emit(QPoint(int(round(snap_x)), int(round(snap_y))))
        event.accept()

    def _pip_color(self) -> QColor:
        if self._state == ImaState.SAFETY_GATE:
            return QColor(SUNSHINE_GOLD)
        if self._state in (ImaState.BLOCKED, ImaState.LISTENING):
            return QColor(CORAL_PUNCH)
        if self._state == ImaState.OFFLINE or (
            self._state == ImaState.IDLE and not self._gpu_connected
        ):
            return QColor("#64748B") if self._theme == GlassTheme.DARK else QColor("#94A3B8")
        return QColor(ELECTRIC_CYAN)

    def _ring_color(self) -> QColor:
        """Return sleek medallion state ring color."""
        if self._state == ImaState.LISTENING or self._state == ImaState.BLOCKED:
            return QColor(CORAL_PUNCH)
        if self._state == ImaState.SAFETY_GATE:
            return QColor(SUNSHINE_GOLD)
        if self._state == ImaState.OFFLINE or (
            self._state == ImaState.IDLE and not self._gpu_connected
        ):
            return QColor("#2A2D35") if self._theme == GlassTheme.DARK else QColor("#DCE0E8")
        if self._state in (ImaState.THINKING, ImaState.ANSWERING):
            return QColor(ELECTRIC_CYAN)
        if self._hovered:
            return QColor(MASCOT_PURPLE)
        return QColor("#2E323B") if self._theme == GlassTheme.DARK else QColor("#DCE0E8")

    def _ambient_glow_color(self) -> QColor:
        if self._state in (ImaState.LISTENING, ImaState.BLOCKED):
            return QColor(CORAL_PUNCH)
        if self._state == ImaState.SAFETY_GATE:
            return QColor(SUNSHINE_GOLD)
        if self._state in (ImaState.THINKING, ImaState.ANSWERING):
            return QColor(ELECTRIC_CYAN)
        return QColor(MASCOT_PURPLE)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        dpr = self.devicePixelRatioF() or 1.0
        if abs(dpr - self._rendered_dpr) >= 0.01:
            self._rendered_dpr = dpr
            self._pixmap = render_mascot_pixmap(
                self._expression,
                size=self.MASCOT_RENDER_SIZE,
                device_pixel_ratio=dpr,
            )
            self._blink_pixmap = render_mascot_blink_pixmap(
                size=self.MASCOT_RENDER_SIZE,
                device_pixel_ratio=dpr,
            )
            self._shadow_pixmap = self._render_shadow_pixmap(dpr)
            if self._prev_pixmap is not None:
                self._prev_pixmap = None
                self._expr_blend = 1.0
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cx = self.width() * 0.5
        cy = self.height() * 0.5
        breath = 0.5 + 0.5 * math.sin(self._breath_phase)
        scale = self._scale_spring.value
        hover_lift = 1.8 if self._hovered else 0.0

        # Diffuse atmospheric glow ONLY for active states or subtle hover (no circle stroke)
        is_active = self._state in (
            ImaState.LISTENING,
            ImaState.THINKING,
            ImaState.ANSWERING,
            ImaState.SAFETY_GATE,
        )
        # RMS-reactive #2563EB halo pulse when LISTENING or receiving live audio level
        if self._state == ImaState.LISTENING or self._audio_level > 0.02:
            rms = 0.0 if self._reduced_motion else self._audio_level
            pulse = 0.0 if self._reduced_motion else 0.5 + 0.5 * math.sin(self._breath_phase)
            halo_r = (48.0 + 18.0 * rms + 3.5 * pulse) * scale
            halo_alpha = int(min(140, (34 + 22 * pulse) + 84 * rms))
            if self._reduced_motion:
                halo_r = 52.0 * scale
                halo_alpha = 46 if self._audio_level <= 0.02 else int(min(120, 46 + 70 * self._audio_level))
            halo_col = QColor(AGY_ACCENT)
            c_center = QColor(halo_col)
            c_center.setAlpha(halo_alpha)
            c_edge = QColor(halo_col)
            c_edge.setAlpha(0)
            halo_grad = QRadialGradient(QPointF(cx, cy), halo_r)
            halo_grad.setColorAt(0.28, c_center)
            halo_grad.setColorAt(1.0, c_edge)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo_grad)
            painter.drawEllipse(QPointF(cx, cy), halo_r, halo_r)
        elif is_active or self._hovered:
            glow_r = 54.0 * scale
            glow_col = self._ambient_glow_color()
            glow_alpha = int((26 + 34 * breath) if is_active else 26)
            if self._reduced_motion:
                glow_alpha = 38 if is_active else 24
            c_center = QColor(glow_col)
            c_center.setAlpha(glow_alpha)
            c_edge = QColor(glow_col)
            c_edge.setAlpha(0)
            glow_grad = QRadialGradient(QPointF(cx, cy), glow_r)
            glow_grad.setColorAt(0.25, c_center)
            glow_grad.setColorAt(1.0, c_edge)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(glow_grad)
            painter.drawEllipse(QPointF(cx, cy), glow_r, glow_r)

        # True silhouette drop shadow (matches mascot shape, zero surrounding circle)
        half = self.MASCOT_RENDER_SIZE * 0.5
        mascot_rect = QRectF(-half, -half, self.MASCOT_RENDER_SIZE, self.MASCOT_RENDER_SIZE)

        painter.save()
        painter.translate(cx, cy + 4.0 + hover_lift)
        painter.scale(scale, scale)
        painter.rotate(self._tilt_spring.value)
        painter.drawPixmap(mascot_rect, self._shadow_pixmap, QRectF(self._shadow_pixmap.rect()))
        painter.restore()

        # Standalone mascot silhouette with smooth emotion cross-fade & periodic blink
        painter.save()
        painter.translate(cx, cy)
        painter.scale(scale, scale)
        painter.rotate(self._tilt_spring.value)
        if self._is_blinking:
            painter.drawPixmap(mascot_rect, self._blink_pixmap, QRectF(self._blink_pixmap.rect()))
        elif self._prev_pixmap is not None and self._expr_blend < 1.0:
            eased = 1.0 - (1.0 - self._expr_blend) ** 3
            painter.setOpacity(max(0.0, min(1.0, 1.0 - eased)))
            painter.drawPixmap(mascot_rect, self._prev_pixmap, QRectF(self._prev_pixmap.rect()))
            painter.setOpacity(max(0.0, min(1.0, eased)))
            painter.drawPixmap(mascot_rect, self._pixmap, QRectF(self._pixmap.rect()))
        else:
            painter.drawPixmap(mascot_rect, self._pixmap, QRectF(self._pixmap.rect()))
        painter.restore()

        # Discreet corner status dot tucked near the Cloud Blob's lower-right puff
        pip_x = cx + 28.0 * scale
        pip_y = cy + 22.0 * scale
        outline_col = QColor("#18191C") if self._theme == GlassTheme.DARK else QColor("#FFFFFF")
        painter.setPen(QPen(outline_col, 1.6))
        painter.setBrush(self._pip_color())
        painter.drawEllipse(QPointF(pip_x, pip_y), 4.5, 4.5)

        painter.end()
