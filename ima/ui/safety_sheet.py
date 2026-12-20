"""Ask-Every-Time Tactile Studio Safety Gate approval card."""

from __future__ import annotations

import inspect

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeyEvent, QLinearGradient, QMouseEvent, QPainter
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
    CORAL_PUNCH,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    danger_btn_qss,
    detect_windows_accessibility,
    get_palette,
    ghost_btn_qss,
    mono_font,
    paint_studio_card,
    primary_btn_qss,
    render_mascot_pixmap,
    render_svg_icon,
    scrollbar_qss,
    ui_font,
)
from ima.ui.win_dwm import apply_dwm_backdrop, is_win11_backdrop_supported

_PAINT_CARD_SUPPORTS_NATIVE_DWM = "native_dwm" in inspect.signature(paint_studio_card).parameters

_ICON_PRIVACY = (
    '<path d="M2.2 8s2.2-4 5.8-4 5.8 4 5.8 4-2.2 4-5.8 4-5.8-4-5.8-4Z"/>'
    '<circle cx="8" cy="8" r="1.7"/>'
    '<path d="M2.8 13.2 13.2 2.8"/>'
)
_ICON_POWER = '<path d="M8 2.2v4.6M4.8 4a5.2 5.2 0 1 0 6.4 0"/>'


class SafetySheet(QWidget):
    """Modal Ask-Every-Time approval card displaying exact target window and payload."""

    approved = Signal(object)  # ActionProposal
    cancelled = Signal(object)  # ActionProposal
    privacy_toggled = Signal(bool)
    kill_requested = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 12.0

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
        self.setFixedWidth(400)

        self._root_layout = QVBoxLayout(self)
        self._sync_margins()
        self._root_layout.setSpacing(14)
        root = self._root_layout

        # Header: Worried Cloud Blob + Action Pill / Title / Target Pill
        head = QHBoxLayout()
        head.setSpacing(12)

        self.mascot_badge = QLabel(self)
        self.mascot_badge.setFixedSize(40, 40)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.mascot_badge, 0, Qt.AlignmentFlag.AlignTop)

        title_col = QVBoxLayout()
        title_col.setSpacing(5)

        self.action_badge_label = QLabel("", self)
        self.action_badge_label.setTextFormat(Qt.TextFormat.PlainText)
        self.action_badge_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.action_badge_label.setContentsMargins(8, 2, 8, 2)
        self.action_badge_label.setFont(ui_font(8, QFont.Weight.Bold))

        self.title_label = QLabel("Approve action?", self)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setFont(ui_font(13, QFont.Weight.Bold))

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

        # Solid high-contrast payload well (bounded height prevents pushing buttons off-screen)
        self.payload_well = QFrame(self)
        self.payload_well.setObjectName("payloadWell")
        well_layout = QVBoxLayout(self.payload_well)
        well_layout.setContentsMargins(14, 10, 10, 10)
        self._payload_scroll = QScrollArea(self.payload_well)
        self._payload_scroll.setWidgetResizable(True)
        self._payload_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._payload_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._payload_scroll.setMaximumHeight(210)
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

        # Tactile decision buttons: Approve [Enter] | Cancel [Esc]
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.approve_btn = QPushButton("Approve  ↵", self)
        self.approve_btn.setMinimumHeight(40)
        self.approve_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_btn.clicked.connect(self.approve)
        btn_row.addWidget(self.approve_btn, 1)

        self.cancel_btn = QPushButton("Cancel  Esc", self)
        self.cancel_btn.setMinimumHeight(40)
        self.cancel_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.cancel)
        btn_row.addWidget(self.cancel_btn, 1)
        root.addLayout(btn_row)

        # Hairline divider + clean footer bar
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
            inset + 20,
            inset + 20,
            inset + 20,
            inset + 16,
        )

    def _apply_backdrop(self) -> None:
        if not self._use_native_dwm:
            self._native_dwm = False
            self._sync_margins()
            return
        pal = get_palette(self._theme, self._reduce_transparency)
        border_col = getattr(pal, "glass_border", pal.card_border)
        border_hex = border_col.name() if isinstance(border_col, QColor) else str(border_col)
        self._native_dwm = apply_dwm_backdrop(
            self,
            material="acrylic",
            dark=(self._theme == GlassTheme.DARK),
            reduce_transparency=self._reduce_transparency,
            border_color=border_hex,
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
        hint_h = min(210, max(36, self.payload_label.sizeHint().height() + 8))
        self._payload_scroll.setMinimumHeight(hint_h)
        self.adjustSize()

        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))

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
                radius=8,
                padding="5px 10px",
                checked_bg=gold_bg,
                checked_color=pal.gold_ink,
            )
        )

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dpr = self.devicePixelRatioF() or 1.0
        dark = self._theme == GlassTheme.DARK
        gold_bg = "#241F14" if dark else "#FFFBEB"
        gold_border = "#5C4A1E" if dark else "#FCD34D"

        self.mascot_badge.setPixmap(
            render_mascot_pixmap(MascotExpression.WORRIED, size=32, device_pixel_ratio=dpr)
        )
        mascot_wash = "rgba(245, 158, 11, 0.14)" if dark else "rgba(245, 158, 11, 0.12)"
        self.mascot_badge.setStyleSheet(
            f"background: {mascot_wash}; border: none; border-radius: 10px;"
        )

        self.action_badge_label.setStyleSheet(
            f"color: {pal.gold_ink}; background: {gold_bg}; "
            f"border: 1px solid {gold_border}; border-radius: 6px;"
        )
        self.title_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        target_tint = "rgba(255, 255, 255, 0.06)" if dark else "rgba(15, 23, 42, 0.045)"
        self.target_label.setStyleSheet(
            f"color: {pal.ink_2}; background: {target_tint}; border: none; border-radius: 6px;"
        )

        self.payload_well.setStyleSheet(
            f"#payloadWell {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 10px; }}"
        )
        self._payload_scroll.setStyleSheet(scrollbar_qss(pal))
        self.payload_label.setStyleSheet(f"color: {pal.cyan_ink}; background: transparent;")

        self.approve_btn.setStyleSheet(primary_btn_qss(pal, radius=8, padding="9px 16px"))
        self.cancel_btn.setStyleSheet(danger_btn_qss(pal, radius=8, padding="9px 16px"))
        self._divider.setStyleSheet(f"background: {pal.hairline}; border: none;")

        self._refresh_privacy_style()

        coral_hover = "#29171A" if dark else "#FEF2F2"
        self.kill_btn.setIcon(QIcon(render_svg_icon(_ICON_POWER, pal.coral_ink, size=13)))
        self.kill_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {pal.ink_3}; "
            "font-size: 11px; font-weight: 600; padding: 5px 10px; border-radius: 8px; }}"
            f"QPushButton:hover {{ background: {coral_hover}; color: {pal.coral_ink}; }}"
            f"QPushButton:focus {{ outline: none; border: 1.5px solid {CORAL_PUNCH}; }}"
        )

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        rect = QRectF(self.rect())
        if self._native_dwm:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(rect, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            if _PAINT_CARD_SUPPORTS_NATIVE_DWM:
                paint_studio_card(
                    painter,
                    rect,
                    pal,
                    radius=0.0,
                    shadow_inset=0.0,
                    accent_color=SUNSHINE_GOLD,
                    accent_height=2.0,
                    native_dwm=True,
                )
            else:
                tint = QColor(getattr(pal, "glass_bg", pal.card_bg))
                if tint.alpha() == 255:
                    tint.setAlpha(214 if self._theme == GlassTheme.DARK else 208)
                painter.fillRect(rect, tint)
                spec = QColor(
                    getattr(
                        pal,
                        "glass_specular",
                        QColor(255, 255, 255, 28 if self._theme == GlassTheme.DARK else 140),
                    )
                )
                painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), 1.0), spec)
                grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
                edge = QColor(SUNSHINE_GOLD)
                edge.setAlpha(40)
                mid = QColor(SUNSHINE_GOLD)
                mid.setAlpha(220)
                grad.setColorAt(0.0, edge)
                grad.setColorAt(0.18, mid)
                grad.setColorAt(0.82, mid)
                grad.setColorAt(1.0, edge)
                painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), 2.0), grad)
        else:
            inset = 0.0 if self._use_native_dwm else float(self.SHADOW_INSET)
            radius = 0.0 if self._use_native_dwm else self.PANEL_RADIUS
            paint_studio_card(
                painter,
                rect,
                pal,
                radius=radius,
                shadow_inset=inset,
                accent_color=SUNSHINE_GOLD,
                accent_height=2.0,
            )
        painter.end()
