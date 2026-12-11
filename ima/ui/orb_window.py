"""Floating frameless Liquid Glass mascot orb with spring drag, momentum snap, and aura."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

from ima.config import ImaSettings
from ima.models import GlassTheme, ImaState, MascotExpression
from ima.ui.mascot_assets import (
    CORAL_PUNCH,
    ELECTRIC_CYAN,
    LAVENDER_CREAM,
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    detect_windows_accessibility,
    expression_for_state,
    render_mascot_pixmap,
    screen_work_area,
)
from ima.ui.spring_physics import (
    Spring1D,
    Spring2D,
    clamp_to_work_area,
    rubberband,
    snap_with_momentum,
)


class OrbWindow(QWidget):
    """Always-on-top transparent mascot orb reacting with Apple damped-spring physics."""

    clicked = Signal()
    drag_finished = Signal(QPoint)
    state_changed = Signal(object)  # ImaState
    history_requested = Signal()

    ORB_CANVAS_SIZE = 136
    MASCOT_RENDER_SIZE = 96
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
        self._state = ImaState.IDLE if not self._settings.gateway_url else ImaState.IDLE
        self._gpu_connected = bool(self._settings.gateway_url)
        self._expression = (
            MascotExpression.NEUTRAL if self._gpu_connected else MascotExpression.TIRED
        )

        reduce_motion, _ = detect_windows_accessibility()
        self._reduced_motion = reduce_motion

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedSize(self.ORB_CANVAS_SIZE, self.ORB_CANVAS_SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleName("IMA Mascot Orb")

        # Initial resting spot at bottom-right above Windows taskbar
        work_area = screen_work_area()
        init_x = work_area[2] - self.ORB_CANVAS_SIZE - self.EDGE_MARGIN
        init_y = work_area[3] - self.ORB_CANVAS_SIZE - self.EDGE_MARGIN - 24.0
        init_x, init_y = clamp_to_work_area(
            init_x, init_y, self.ORB_CANVAS_SIZE, work_area, margin=self.EDGE_MARGIN
        )

        self._pos_spring = Spring2D(x=init_x, y=init_y, damping=1.0, response=0.35)
        self._scale_spring = Spring1D(value=1.0, target=1.0, damping=1.0, response=0.22)
        self._tilt_spring = Spring1D(value=0.0, target=0.0, damping=0.9, response=0.35)
        self.move(int(round(init_x)), int(round(init_y)))

        self._dragging = False
        self._moved_past_threshold = False
        self._grab_offset = QPointF()
        self._press_global = QPointF()
        self._samples: list[tuple[float, float, float]] = []
        self._last_tick = time.perf_counter()
        self._breath_phase = 0.0

        self._pixmap = render_mascot_pixmap(
            self._expression,
            size=self.MASCOT_RENDER_SIZE,
            device_pixel_ratio=self.devicePixelRatioF() or 1.0,
        )

        self._spring_timer = QTimer(self)
        self._spring_timer.setInterval(16)
        self._spring_timer.timeout.connect(self._on_spring_tick)

        self._breath_timer = QTimer(self)
        self._breath_timer.setInterval(40)
        self._breath_timer.timeout.connect(self._on_breath_tick)
        if not self._reduced_motion:
            self._breath_timer.start()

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

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        if enabled:
            self._breath_timer.stop()
            self._breath_phase = 0.0
        else:
            self._breath_timer.start()
        self.update()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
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

        # Subtle expressive head tilt when listening
        self._tilt_spring.retarget(-6.0 if state == ImaState.LISTENING else 0.0, damping=0.9)
        self._ensure_spring_loop()
        self.state_changed.emit(state)
        self.update()

    def set_expression(self, expr: MascotExpression) -> None:
        """Update pure-white eye expression rendered onto the #8C3BF7 silhouette."""
        if expr == self._expression and not self._pixmap.isNull():
            return
        self._expression = expr
        self._pixmap = render_mascot_pixmap(
            expr,
            size=self.MASCOT_RENDER_SIZE,
            device_pixel_ratio=self.devicePixelRatioF() or 1.0,
        )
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

    def _on_breath_tick(self) -> None:
        self._breath_phase = (self._breath_phase + 0.09) % (2.0 * math.pi)
        self.update()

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
            raw_y = max_y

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

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return

        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._scale_spring.retarget(1.0, damping=1.0, response=0.25)
        self._tilt_spring.retarget(0.0, damping=0.9, response=0.35)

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
        if self._state == ImaState.BLOCKED:
            return QColor(CORAL_PUNCH)
        if self._state == ImaState.OFFLINE or (
            self._state == ImaState.IDLE and not self._gpu_connected
        ):
            c = QColor(LAVENDER_CREAM)
            c.setAlpha(102)  # 40% opacity muted lavender
            return c
        return QColor(ELECTRIC_CYAN)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cx = self.width() * 0.5
        cy = self.height() * 0.5
        breath = 0.5 + 0.5 * math.sin(self._breath_phase)

        # Ambient halo (intensifies in Listening state)
        halo_radius = self.width() * (0.49 if self._state == ImaState.LISTENING else 0.44)
        halo_alpha = int(145 + 65 * breath) if self._state == ImaState.LISTENING else int(75 + 45 * breath)
        grad = QRadialGradient(QPointF(cx, cy), halo_radius)
        cyan = QColor(ELECTRIC_CYAN)
        cyan.setAlpha(halo_alpha)
        purple = QColor(MASCOT_PURPLE)
        purple.setAlpha(int(halo_alpha * 0.72))
        grad.setColorAt(0.0, cyan)
        grad.setColorAt(0.52, purple)
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawEllipse(QPointF(cx, cy), halo_radius, halo_radius)

        # Mascot silhouette with live scale + tilt transform
        painter.save()
        painter.translate(cx, cy)
        painter.scale(self._scale_spring.value, self._scale_spring.value)
        painter.rotate(self._tilt_spring.value)
        half = self.MASCOT_RENDER_SIZE * 0.5
        painter.drawPixmap(QRectF(-half, -half, self.MASCOT_RENDER_SIZE, self.MASCOT_RENDER_SIZE), self._pixmap, QRectF(self._pixmap.rect()))
        painter.restore()

        # Delicate breathing status micro-pip (bottom-left of orb)
        pip_x = self.width() * 0.22
        pip_y = self.height() * 0.78
        pip_r = 5.0 + (0.8 * breath if not self._reduced_motion else 0.0)
        pip_color = self._pip_color()
        painter.setPen(QPen(QColor(20, 13, 48, 130), 2.0))
        painter.setBrush(pip_color)
        painter.drawEllipse(QPointF(pip_x, pip_y), pip_r, pip_r)

        # Live Coral mic dot when listening
        if self._state == ImaState.LISTENING:
            mic_color = QColor(CORAL_PUNCH)
            painter.setPen(QPen(QColor(20, 13, 48, 140), 1.8))
            painter.setBrush(mic_color)
            painter.drawEllipse(QPointF(self.width() * 0.78, self.height() * 0.22), 4.6, 4.6)

        painter.end()
