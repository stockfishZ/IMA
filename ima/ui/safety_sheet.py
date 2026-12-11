"""Ask-Every-Time Apple Liquid Glass Safety Gate approval card."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ima.models import ActionProposal, GlassTheme
from ima.ui.mascot_assets import (
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    paint_liquid_glass_panel,
    render_svg_icon,
)

_ICON_SHIELD = (
    '<path d="M9 2 3.2 4.4v4.4c0 3.7 2.5 6.4 5.8 7.4 '
    '3.3-1 5.8-3.7 5.8-7.4V4.4L9 2Z"/>'
    '<path d="M9 6.2v3.3M9 12h.01"/>'
)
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
    PANEL_RADIUS = 20.0

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        _, reduce_transparency = detect_windows_accessibility()
        self._reduce_transparency = reduce_transparency

        self._proposal: ActionProposal | None = None
        self._resolved = True
        self._privacy_enabled = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(376)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 14,
        )
        root.setSpacing(12)

        # Header: Sunshine Gold shield badge + Title + Target Window subtitle
        head = QHBoxLayout()
        head.setSpacing(10)

        self.shield_badge = QLabel(self)
        self.shield_badge.setFixedSize(36, 36)
        self.shield_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.shield_badge)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_label = QLabel("Approve action?", self)
        title_font = QFont("Segoe UI Variable", 12, QFont.Weight.Bold)
        self.title_label.setFont(title_font)

        self.target_label = QLabel("", self)
        sub_font = QFont("Segoe UI Variable", 9)
        self.target_label.setFont(sub_font)
        self.target_label.setWordWrap(True)

        title_col.addWidget(self.title_label)
        title_col.addWidget(self.target_label)
        head.addLayout(title_col, 1)
        root.addLayout(head)

        # Payload well
        self.payload_well = QFrame(self)
        self.payload_well.setObjectName("payloadWell")
        well_layout = QVBoxLayout(self.payload_well)
        well_layout.setContentsMargins(12, 10, 12, 10)
        self.payload_label = QLabel("", self.payload_well)
        self.payload_label.setWordWrap(True)
        self.payload_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mono_font = QFont("Cascadia Code", 10, QFont.Weight.DemiBold)
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self.payload_label.setFont(mono_font)
        self.payload_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        well_layout.addWidget(self.payload_label)
        root.addWidget(self.payload_well)

        # Action buttons row: Approve [Enter] | Cancel [Esc]
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.approve_btn = QPushButton("Approve   ↵", self)
        self.approve_btn.setMinimumHeight(36)
        self.approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_btn.clicked.connect(self.approve)
        btn_row.addWidget(self.approve_btn, 1)

        self.cancel_btn = QPushButton("Cancel   Esc", self)
        self.cancel_btn.setMinimumHeight(36)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.cancel)
        btn_row.addWidget(self.cancel_btn, 1)
        root.addLayout(btn_row)

        # Hairline divider + subtle footer links
        self._divider = QFrame(self)
        self._divider.setFixedHeight(1)
        root.addWidget(self._divider)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self.privacy_btn = QPushButton("Privacy Shield", self)
        self.privacy_btn.setCheckable(True)
        self.privacy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.privacy_btn.clicked.connect(self._on_privacy_clicked)
        foot.addWidget(self.privacy_btn)

        foot.addStretch(1)

        self.kill_btn = QPushButton("F12 Kill", self)
        self.kill_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kill_btn.clicked.connect(self.kill_requested.emit)
        foot.addWidget(self.kill_btn)
        root.addLayout(foot)

        self._refresh_styles()

    @property
    def current_proposal(self) -> ActionProposal | None:
        return self._proposal

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self.update()

    def prompt_proposal(
        self,
        proposal: ActionProposal,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Bind proposal details, anchor beside the orb, and focus for Enter/Esc."""
        self._proposal = proposal
        self._resolved = False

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
        self.adjustSize()

        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))

        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def approve(self) -> None:
        """Confirm proposal once and close the sheet."""
        if self._resolved or self._proposal is None:
            return
        self._resolved = True
        proposal = self._proposal
        self.hide()
        self.approved.emit(proposal)

    def cancel(self) -> None:
        """Cancel proposal once and close the sheet."""
        if self._resolved or self._proposal is None:
            return
        self._resolved = True
        proposal = self._proposal
        self.hide()
        self.cancelled.emit(proposal)

    def _on_privacy_clicked(self) -> None:
        self._privacy_enabled = self.privacy_btn.isChecked()
        self.privacy_toggled.emit(self._privacy_enabled)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.approve()
            return
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.cancel()
            return
        super().keyPressEvent(event)

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)

        self.shield_badge.setPixmap(
            render_svg_icon(_ICON_SHIELD, pal.gold_ink, size=18, viewbox="0 0 18 18")
        )
        self.shield_badge.setStyleSheet(
            "background: rgba(255, 200, 44, 0.15);"
            "border: 1px solid rgba(255, 200, 44, 0.35);"
            "border-radius: 10px;"
        )

        self.title_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.target_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.payload_well.setStyleSheet(
            f"#payloadWell {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 12px; }}"
        )
        self.payload_label.setStyleSheet(f"color: {pal.cyan_ink}; background: transparent;")

        self.approve_btn.setStyleSheet(
            "QPushButton {"
            f"  background-color: {MASCOT_PURPLE};"
            "  color: #FFFFFF;"
            "  border: none;"
            "  border-radius: 12px;"
            "  font-weight: 600;"
            "  font-size: 12px;"
            "}"
            "QPushButton:hover { background-color: #9A52FA; }"
        )
        self.cancel_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 94, 126, 0.12);"
            f"  color: {pal.coral_ink};"
            "  border: 1px solid rgba(255, 94, 126, 0.34);"
            "  border-radius: 12px;"
            "  font-weight: 600;"
            "  font-size: 12px;"
            "}"
            "QPushButton:hover { background-color: rgba(255, 94, 126, 0.22); }"
        )
        self._divider.setStyleSheet(f"background: {pal.hairline}; border: none;")

        self.privacy_btn.setIcon(QIcon(render_svg_icon(_ICON_PRIVACY, pal.ink_2, size=13)))
        self.privacy_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {pal.ink_2}; font-size: 11px; padding: 3px 6px; border-radius: 6px; }}"
            f"QPushButton:hover {{ background: {pal.well_bg}; color: {pal.ink}; }}"
            f"QPushButton:checked {{ color: {SUNSHINE_GOLD}; }}"
        )

        self.kill_btn.setIcon(QIcon(render_svg_icon(_ICON_POWER, pal.coral_ink, size=13)))
        self.kill_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {pal.ink_3}; font-size: 11px; padding: 3px 6px; border-radius: 6px; }}"
            f"QPushButton:hover {{ background: {pal.well_bg}; color: {pal.coral_ink}; }}"
        )

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        paint_liquid_glass_panel(
            painter,
            QRectF(self.rect()),
            pal,
            radius=self.PANEL_RADIUS,
            shadow_inset=float(self.SHADOW_INSET),
        )
        painter.end()
