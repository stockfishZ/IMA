"""Ask-Every-Time Skydive inline confirmation strip for Safety Gate approvals."""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeyEvent, QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ima.models import ActionProposal, GlassTheme, MascotExpression
from ima.ui.mascot_assets import (
    AGY_ACCENT,
    AGY_ACCENT_HOVER,
    AGY_ACCENT_PRESSED,
    AGY_FOCUS_BLUE,
    CORAL_PUNCH,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    ghost_btn_qss,
    mono_font,
    render_mascot_pixmap,
    render_svg_icon,
    screen_work_area,
    scrollbar_qss,
    ui_font,
)
from ima.ui.win_dwm import apply_dwm_backdrop, is_win11_backdrop_supported

_SKYDIVE_STRIP_DARK = "#131720"
_SKYDIVE_STRIP_LIGHT = "#F8FAFC"
_SKYDIVE_WELL_DARK = "#0B0E14"
_SKYDIVE_WELL_DARK_RIM = "#262C38"
_SKYDIVE_WELL_LIGHT = "#EEF2F7"
_SKYDIVE_WELL_LIGHT_RIM = "#CBD5E1"
_SKYDIVE_HAIRLINE_DARK = "#202736"
_SKYDIVE_HAIRLINE_LIGHT = "#E2E8F0"

_ICON_PRIVACY = (
    '<path d="M2.2 8s2.2-4 5.8-4 5.8 4 5.8 4-2.2 4-5.8 4-5.8-4-5.8-4Z"/>'
    '<circle cx="8" cy="8" r="1.7"/>'
    '<path d="M2.8 13.2 13.2 2.8"/>'
)
_ICON_POWER = '<path d="M8 2.2v4.6M4.8 4a5.2 5.2 0 1 0 6.4 0"/>'


def _bottom_center_anchor(width: int, height: int, bottom_offset: int = 76, margin: int = 16) -> QPoint:
    """Anchor the inline strip cleanly near the bottom-center pill, clamped to screen work area."""
    left, top, right, bottom = screen_work_area(None)
    x = left + (right - left - width) // 2
    y = bottom - height - bottom_offset
    max_x = max(left + margin, right - width - margin)
    max_y = max(top + margin, bottom - height - margin)
    return QPoint(max(left + margin, min(max_x, x)), max(top + margin, min(max_y, y)))


class SafetySheet(QWidget):
    """Modal Ask-Every-Time Skydive inline confirmation strip showing target window and payload."""

    approved = Signal(object)  # ActionProposal
    cancelled = Signal(object)  # ActionProposal
    privacy_toggled = Signal(bool)
    kill_requested = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 18.0
    MAX_PAYLOAD_HEIGHT = 180

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, reduce_transparency = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._reduce_transparency = reduce_transparency
        self._use_native_dwm = is_win11_backdrop_supported() and not self._reduce_transparency
        self._native_dwm = False

        self._proposal: ActionProposal | None = None
        self._resolved = True
        self._privacy_enabled = False
        self._drag_offset: QPointF | None = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        if not self._use_native_dwm:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(440)

        self._root_layout = QVBoxLayout(self)
        self._sync_margins()
        self._root_layout.setSpacing(11)
        root = self._root_layout

        # Header: Worried Cloud Blob + Action Pill / Title / Target Pill
        head = QHBoxLayout()
        head.setSpacing(11)

        self.mascot_badge = QLabel(self)
        self.mascot_badge.setFixedSize(36, 36)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.mascot_badge, 0, Qt.AlignmentFlag.AlignTop)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)

        self.action_badge_label = QLabel("", self)
        self.action_badge_label.setTextFormat(Qt.TextFormat.PlainText)
        self.action_badge_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.action_badge_label.setContentsMargins(8, 2, 8, 2)
        self.action_badge_label.setFont(ui_font(8, QFont.Weight.Bold))

        self.title_label = QLabel("Approve action?", self)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setFont(ui_font(12, QFont.Weight.Bold))

        self.target_label = QLabel("", self)
        self.target_label.setTextFormat(Qt.TextFormat.PlainText)
        self.target_label.setContentsMargins(8, 3, 8, 3)
        self.target_label.setFont(ui_font(9, QFont.Weight.Medium))
        self.target_label.setWordWrap(True)

        title_col.addWidget(self.action_badge_label)
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.target_label)
        head.addLayout(title_col, 1)
        root.addLayout(head)

        # Recessed high-contrast command well (bounded height prevents pushing buttons off-screen)
        self.payload_well = QFrame(self)
        self.payload_well.setObjectName("payloadWell")
        well_layout = QVBoxLayout(self.payload_well)
        well_layout.setContentsMargins(12, 8, 8, 8)
        self._payload_scroll = QScrollArea(self.payload_well)
        self._payload_scroll.setWidgetResizable(True)
        self._payload_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._payload_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._payload_scroll.setMaximumHeight(self.MAX_PAYLOAD_HEIGHT)
        self._payload_scroll.viewport().setAutoFillBackground(False)

        self.payload_label = QLabel("", self._payload_scroll)
        self.payload_label.setTextFormat(Qt.TextFormat.PlainText)
        self.payload_label.setWordWrap(True)
        self.payload_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.payload_label.setFont(mono_font(10, QFont.Weight.DemiBold))
        self.payload_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._payload_scroll.setWidget(self.payload_label)
        well_layout.addWidget(self._payload_scroll)
        root.addWidget(self.payload_well)

        # Inline pill decision row: Skip [Esc] | Allow once [Enter]
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.cancel_btn = QPushButton("Skip  Esc", self)
        self.cancel_btn.setMinimumHeight(36)
        self.cancel_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.cancel)
        btn_row.addWidget(self.cancel_btn, 1)

        self.approve_btn = QPushButton("Allow once  ↵", self)
        self.approve_btn.setMinimumHeight(36)
        self.approve_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_btn.clicked.connect(self.approve)
        btn_row.addWidget(self.approve_btn, 1)
        root.addLayout(btn_row)

        # Hairline divider + compact footer bar
        self._divider = QFrame(self)
        self._divider.setFixedHeight(1)
        root.addWidget(self._divider)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self.privacy_btn = QPushButton("Privacy Shield", self)
        self.privacy_btn.setCheckable(True)
        self.privacy_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.privacy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.privacy_btn.clicked.connect(self._on_privacy_clicked)
        foot.addWidget(self.privacy_btn)

        foot.addStretch(1)

        self.kill_btn = QPushButton("F12 Kill", self)
        self.kill_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.kill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kill_btn.clicked.connect(self.kill_requested.emit)
        foot.addWidget(self.kill_btn)
        root.addLayout(foot)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(140)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._refresh_styles()

    def _sync_margins(self) -> None:
        inset = 0 if (self._native_dwm or self._use_native_dwm) else self.SHADOW_INSET
        self._root_layout.setContentsMargins(
            inset + 18,
            inset + 16,
            inset + 18,
            inset + 13,
        )

    def _apply_backdrop(self) -> None:
        if not self._use_native_dwm:
            self._native_dwm = False
            self._sync_margins()
            return
        self._native_dwm = apply_dwm_backdrop(
            self,
            material="acrylic",
            dark=(self._theme == GlassTheme.DARK),
            reduce_transparency=self._reduce_transparency,
            border_color=SUNSHINE_GOLD,
        )
        self._sync_margins()

    @property
    def current_proposal(self) -> ActionProposal | None:
        return self._proposal

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        if self.isVisible() or self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            self._apply_backdrop()
        self.update()

    def set_kill_hotkey_label(self, label: str) -> None:
        """Update the kill button text and tooltip to reflect the active global hotkey."""
        clean = (label or "").strip()
        if clean:
            self.kill_btn.setText(f"{clean} Kill")
            self.kill_btn.setToolTip(f"Press {clean} anywhere to stop IMA immediately")
        else:
            self.kill_btn.setText("Kill")
            self.kill_btn.setToolTip("Global kill hotkey unavailable")

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._apply_backdrop()

    def closeEvent(self, event) -> None:  # noqa: ANN001
        if not self._resolved and self._proposal is not None:
            self.cancel()
        super().closeEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition() - QPointF(self.pos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition() - self._drag_offset
            self.move(int(round(target.x())), int(round(target.y())))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
        super().mouseReleaseEvent(event)

    def clear_proposal(self) -> None:
        self._fade_anim.stop()
        self.setWindowOpacity(1.0)
        self._proposal = None
        self._resolved = True
        self.hide()

    def prompt_proposal(
        self,
        proposal: ActionProposal,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Bind proposal details, anchor beside the orb, and focus for Enter/Esc."""
        self._proposal = proposal
        self._resolved = False

        self.action_badge_label.setText(proposal.action_type.value.replace("_", " ").upper())
        label = proposal.label.strip()
        self.title_label.setText(label if label.endswith("?") else f"{label}?")

        if proposal.target_window is not None:
            tw = proposal.target_window
            subtitle = f"{tw.process_name} · {tw.title}" if tw.title else tw.process_name
        elif proposal.working_dir:
            subtitle = proposal.working_dir
        else:
            subtitle = proposal.action_type.value.replace("_", " ").title()
        self.target_label.setText(subtitle)

        self.payload_label.setText(proposal.payload)
        is_multiline = "\n" in proposal.payload or len(proposal.payload) > 56
        self.payload_label.setAlignment(
            (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            if is_multiline
            else Qt.AlignmentFlag.AlignCenter
        )
        hint_h = min(self.MAX_PAYLOAD_HEIGHT, max(34, self.payload_label.sizeHint().height() + 8))
        self._payload_scroll.setMinimumHeight(hint_h)
        self.adjustSize()

        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))
        else:
            self.move(_bottom_center_anchor(self.width(), self.height()))

        was_visible = self.isVisible()
        self._fade_anim.stop()
        if self._reduced_motion or was_visible:
            self.setWindowOpacity(1.0)
            self.show()
        else:
            self.setWindowOpacity(0.0)
            self.show()
            self._fade_anim.setStartValue(0.0)
            self._fade_anim.setEndValue(1.0)
            self._fade_anim.start()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def approve(self) -> None:
        """Confirm proposal once and close the sheet."""
        if self._resolved or self._proposal is None:
            return
        self._resolved = True
        proposal = self._proposal
        self._fade_anim.stop()
        self.setWindowOpacity(1.0)
        self.hide()
        self.approved.emit(proposal)

    def cancel(self) -> None:
        """Cancel proposal once and close the sheet."""
        if self._resolved or self._proposal is None:
            return
        self._resolved = True
        proposal = self._proposal
        self._fade_anim.stop()
        self.setWindowOpacity(1.0)
        self.hide()
        self.cancelled.emit(proposal)

    def _on_privacy_clicked(self) -> None:
        self._privacy_enabled = self.privacy_btn.isChecked()
        self._refresh_privacy_style()
        self.privacy_toggled.emit(self._privacy_enabled)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            focused = self.focusWidget()
            if focused is self.cancel_btn:
                self.cancel()
            elif focused is self.kill_btn:
                self.kill_requested.emit()
            elif focused is self.privacy_btn:
                self.privacy_btn.toggle()
                self._on_privacy_clicked()
            else:
                self.approve()
            return
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.cancel()
            return
        super().keyPressEvent(event)

    def _refresh_privacy_style(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dark = self._theme == GlassTheme.DARK
        gold_bg = "#241F14" if dark else "#FFFBEB"
        active = self.privacy_btn.isChecked()
        icon_col = pal.gold_ink if active else pal.ink_2
        self.privacy_btn.setIcon(QIcon(render_svg_icon(_ICON_PRIVACY, icon_col, size=13)))
        self.privacy_btn.setStyleSheet(
            ghost_btn_qss(
                pal,
                radius=12,
                padding="4px 10px",
                checked_bg=gold_bg,
                checked_color=pal.gold_ink,
            )
        )

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dpr = self.devicePixelRatioF() or 1.0
        dark = self._theme == GlassTheme.DARK
        gold_bg = "rgba(245, 158, 11, 0.14)" if dark else "#FFFBEB"
        gold_border = "rgba(245, 158, 11, 0.42)" if dark else "#FCD34D"
        well_bg = _SKYDIVE_WELL_DARK if dark else _SKYDIVE_WELL_LIGHT
        well_rim = _SKYDIVE_WELL_DARK_RIM if dark else _SKYDIVE_WELL_LIGHT_RIM
        hairline = _SKYDIVE_HAIRLINE_DARK if dark else _SKYDIVE_HAIRLINE_LIGHT

        self.mascot_badge.setPixmap(
            render_mascot_pixmap(MascotExpression.WORRIED, size=28, device_pixel_ratio=dpr)
        )
        mascot_wash = "rgba(245, 158, 11, 0.14)" if dark else "rgba(245, 158, 11, 0.12)"
        self.mascot_badge.setStyleSheet(
            f"background: {mascot_wash}; border: 1px solid {gold_border}; border-radius: 12px;"
        )

        self.action_badge_label.setStyleSheet(
            f"color: {pal.gold_ink}; background: {gold_bg}; "
            f"border: 1px solid {gold_border}; border-radius: 9px;"
        )
        self.title_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        target_tint = "rgba(255, 255, 255, 0.05)" if dark else "rgba(15, 23, 42, 0.045)"
        self.target_label.setStyleSheet(
            f"color: {pal.ink_2}; background: {target_tint}; border: none; border-radius: 8px;"
        )

        self.payload_well.setStyleSheet(
            f"#payloadWell {{ background: {well_bg}; border: 1px solid {well_rim}; border-radius: 10px; }}"
        )
        self._payload_scroll.setStyleSheet(scrollbar_qss(pal))
        self.payload_label.setStyleSheet(
            f"color: {'#7DD3FC' if dark else '#0369A1'}; background: transparent;"
        )

        self.approve_btn.setStyleSheet(
            "QPushButton {"
            f"  background-color: {AGY_ACCENT};"
            "  color: #FFFFFF;"
            "  border: none;"
            "  border-radius: 18px;"
            "  padding: 7px 16px;"
            "  font-weight: 600;"
            "  font-size: 12px;"
            "}"
            f"QPushButton:hover {{ background-color: {AGY_ACCENT_HOVER}; }}"
            f"QPushButton:pressed {{ background-color: {AGY_ACCENT_PRESSED}; }}"
            f"QPushButton:focus {{ outline: none; border: 1.5px solid {AGY_FOCUS_BLUE}; }}"
        )
        cancel_bg = "#1B212D" if dark else "#FFFFFF"
        cancel_fg = "#E5E7EB" if dark else "#334155"
        cancel_border = "#374151" if dark else "#CBD5E1"
        cancel_hover_bg = "#271B20" if dark else "#FEF2F2"
        cancel_hover_fg = "#FCA5A5" if dark else "#B91C1C"
        self.cancel_btn.setStyleSheet(
            "QPushButton {"
            f"  background-color: {cancel_bg};"
            f"  color: {cancel_fg};"
            f"  border: 1px solid {cancel_border};"
            "  border-radius: 18px;"
            "  padding: 7px 16px;"
            "  font-weight: 600;"
            "  font-size: 12px;"
            "}"
            f"QPushButton:hover {{ background-color: {cancel_hover_bg}; color: {cancel_hover_fg}; border-color: {CORAL_PUNCH}; }}"
            f"QPushButton:focus {{ outline: none; border: 1.5px solid {SUNSHINE_GOLD}; }}"
        )
        self._divider.setStyleSheet(f"background: {hairline}; border: none;")

        self._refresh_privacy_style()

        coral_hover = "#29171A" if dark else "#FEF2F2"
        self.kill_btn.setIcon(QIcon(render_svg_icon(_ICON_POWER, pal.coral_ink, size=13)))
        self.kill_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {pal.ink_3}; "
            "font-size: 11px; font-weight: 600; padding: 4px 10px; border-radius: 12px; }}"
            f"QPushButton:hover {{ background: {coral_hover}; color: {pal.coral_ink}; }}"
            f"QPushButton:focus {{ outline: none; border: 1.5px solid {CORAL_PUNCH}; }}"
        )

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        dark = self._theme == GlassTheme.DARK
        rect = QRectF(self.rect())

        fill = QColor(_SKYDIVE_STRIP_DARK if dark else _SKYDIVE_STRIP_LIGHT)
        if self._reduce_transparency:
            fill.setAlpha(255)
        elif self._native_dwm:
            fill.setAlpha(206 if dark else 214)
        else:
            fill.setAlpha(242 if dark else 246)

        amber = QColor(SUNSHINE_GOLD)
        if self._native_dwm:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(rect, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            painter.fillRect(rect, fill)
            grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
            edge = QColor(amber)
            edge.setAlpha(45)
            mid = QColor(amber)
            mid.setAlpha(220)
            grad.setColorAt(0.0, edge)
            grad.setColorAt(0.18, mid)
            grad.setColorAt(0.82, mid)
            grad.setColorAt(1.0, edge)
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), 2.0), grad)
            rim = QColor(amber)
            rim.setAlpha(148 if dark else 118)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(rim, 1.0))
            painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
            painter.end()
            return

        inset = 0.0 if self._use_native_dwm else float(self.SHADOW_INSET)
        radius = 0.0 if self._use_native_dwm else self.PANEL_RADIUS
        panel_rect = rect.adjusted(inset, inset, -inset, -inset)

        if inset > 0.0:
            pal = get_palette(self._theme, self._reduce_transparency)
            for step, y_off, alpha_scale in (
                (8.0, 6.0, 0.09),
                (5.0, 3.8, 0.14),
                (2.5, 2.0, 0.22),
                (1.0, 1.0, 0.30),
            ):
                sc = QColor(pal.shadow_color)
                sc.setAlpha(int(sc.alpha() * alpha_scale))
                sp = QPainterPath()
                sp.addRoundedRect(
                    panel_rect.adjusted(-step * 0.45, y_off, step * 0.45, y_off + step * 0.8),
                    radius + step * 0.45,
                    radius + step * 0.45,
                )
                painter.fillPath(sp, sc)
            if not self._reduce_transparency:
                max_expand = min(inset - 0.5, 5.5)
                for step, alpha_val in ((max_expand, 18), (max_expand * 0.58, 34), (max_expand * 0.28, 56)):
                    gc = QColor(amber)
                    gc.setAlpha(alpha_val)
                    gp = QPainterPath()
                    gp.addRoundedRect(
                        panel_rect.adjusted(-step, -step * 0.75, step, step),
                        radius + step,
                        radius + step,
                    )
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(gc, 1.4))
                    painter.drawPath(gp)

        card_path = QPainterPath()
        card_path.addRoundedRect(panel_rect, radius, radius)
        painter.fillPath(card_path, fill)

        painter.save()
        painter.setClipPath(card_path)
        grad = QLinearGradient(panel_rect.left(), panel_rect.top(), panel_rect.right(), panel_rect.top())
        edge = QColor(amber)
        edge.setAlpha(0)
        mid = QColor(amber)
        mid.setAlpha(210 if dark else 170)
        grad.setColorAt(0.0, edge)
        grad.setColorAt(0.18, mid)
        grad.setColorAt(0.82, mid)
        grad.setColorAt(1.0, edge)
        painter.fillRect(QRectF(panel_rect.left(), panel_rect.top(), panel_rect.width(), 2.0), grad)
        painter.restore()

        rim = QColor(amber)
        rim.setAlpha(156 if dark else 122)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim, 1.25))
        painter.drawPath(card_path)
        painter.end()
