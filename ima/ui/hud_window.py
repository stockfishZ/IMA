"""Minimal 3-layer Apple Liquid Glass Screen Q&A speech bubble and Listening capsule."""

from __future__ import annotations

import html
import math
import re

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ima.models import ActionProposal, AssistantReply, GlassTheme
from ima.ui.mascot_assets import (
    CORAL_PUNCH,
    ELECTRIC_CYAN,
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    paint_liquid_glass_panel,
    render_svg_icon,
)

_ICON_PIN = (
    '<path d="M9.8 2.4 13.6 6.2 11.4 8.4l.4 2.8-2.4-2.4-3.6 3.6-1-1 3.6-3.6-2.4-2.4 2.8.4 1-3.4Z"/>'
)
_ICON_CLOSE = '<path d="M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6"/>'
_ICON_COPY = (
    '<rect x="5.5" y="5.5" width="8" height="8" rx="1.6"/>'
    '<path d="M10.5 5.5V4A1.5 1.5 0 0 0 9 2.5H4A1.5 1.5 0 0 0 2.5 4v5A1.5 1.5 0 0 0 4 10.5h1.5"/>'
)
_ICON_CHECK = '<path d="M3.2 8.4 6.4 11.6 12.8 4.8"/>'
_ICON_ARROW = '<path d="M3.5 8h9M8.8 4.2 12.6 8l-3.8 3.8"/>'


def _format_prose_html(text: str, ink_color: str, cyan_color: str) -> str:
    """Convert inline **bold** and arrows into crisp HTML without exposing raw markup."""
    escaped = html.escape(text)
    escaped = re.sub(
        r"\*\*(.+?)\*\*",
        rf'<strong style="color:{ink_color};font-weight:600">\1</strong>',
        escaped,
    )
    escaped = escaped.replace(
        "→", f'<span style="color:{cyan_color};font-weight:600">→</span>'
    )
    escaped = escaped.replace(
        "-&gt;", f'<span style="color:{cyan_color};font-weight:600">→</span>'
    )
    return escaped.replace("\n", "<br/>")


class VoiceWaveButton(QPushButton):
    """3-bar animated voice-wave mute toggle matching the prototype top-left button."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._muted = False
        self._phase = 0.0
        self._accent = QColor(ELECTRIC_CYAN)
        self._muted_color = QColor(244, 240, 255, 120)
        self._well_color = QColor(12, 7, 32, 120)

        self.setCheckable(True)
        self.setFixedSize(40, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Mute voice summary")
        self.setAccessibleName("Mute voice summary")

        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    @property
    def is_muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self.setChecked(muted)
        self.setToolTip("Unmute voice summary" if muted else "Mute voice summary")
        if muted:
            self._timer.stop()
        else:
            self._timer.start()
        self.update()

    def set_palette_colors(self, accent: str, muted_rgba: QColor, well_rgba: QColor) -> None:
        self._accent = QColor(accent)
        self._muted_color = muted_rgba
        self._well_color = well_rgba
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.25) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        bg = QColor(self._well_color)
        if self.underMouse():
            bg = QColor(0, 210, 211, 42)
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(0.0, 0.0, self.width(), self.height()), 14.0, 14.0)

        bar_color = self._muted_color if self._muted else self._accent
        painter.setBrush(bar_color)

        base_heights = (8.0, 14.0, 10.0)
        delays = (0.0, 0.9, 1.8)
        start_x = 12.5
        for idx, (base_h, delay) in enumerate(zip(base_heights, delays)):
            if self._muted:
                h = 3.5
            else:
                scale = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(self._phase + delay))
                h = base_h * scale
            x = start_x + idx * 6.0
            y = (self.height() - h) * 0.5
            painter.drawRoundedRect(QRectF(x, y, 3.0, h), 1.5, 1.5)
        painter.end()


class HudWindow(QWidget):
    """Minimal 3-layer Apple Liquid Glass Q&A speech bubble and Listening capsule."""

    mute_toggled = Signal(bool)
    pin_toggled = Signal(bool)
    copy_clicked = Signal(str)
    action_requested = Signal(object)  # ActionProposal
    closed = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 20.0

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, reduce_transparency = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._reduce_transparency = reduce_transparency

        self._pinned = False
        self._current_reply: AssistantReply | None = None
        self._stream_buffer = ""

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setMinimumWidth(360)
        self.setMaximumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 14,
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 14,
        )
        root.setSpacing(0)

        self._stack = QStackedWidget(self)
        root.addWidget(self._stack)

        # Page 0: Minimal 3-Layer Screen Q&A Speech Bubble
        self._qa_page = QWidget(self)
        qa_layout = QVBoxLayout(self._qa_page)
        qa_layout.setContentsMargins(0, 0, 0, 0)
        qa_layout.setSpacing(12)

        # Layer 1: Whisper-minimal top bar (Voice-wave mute left; Pin + Close right; NO divider)
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(6)

        self.mute_btn = VoiceWaveButton(self._qa_page)
        self.mute_btn.clicked.connect(self._on_mute_clicked)
        top_bar.addWidget(self.mute_btn)
        top_bar.addStretch(1)

        self.pin_btn = QPushButton(self._qa_page)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFixedSize(28, 28)
        self.pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_btn.setToolTip("Pin screen note")
        self.pin_btn.setAccessibleName("Pin screen note")
        self.pin_btn.clicked.connect(self._on_pin_clicked)
        top_bar.addWidget(self.pin_btn)

        self.close_btn = QPushButton(self._qa_page)
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Close")
        self.close_btn.setAccessibleName("Close HUD")
        self.close_btn.clicked.connect(self._on_close_clicked)
        top_bar.addWidget(self.close_btn)
        qa_layout.addLayout(top_bar)

        # Layer 2: Editorial spoken/readable answer
        self.answer_label = QLabel(self._qa_page)
        self.answer_label.setWordWrap(True)
        self.answer_label.setTextFormat(Qt.TextFormat.RichText)
        self.answer_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        answer_font = QFont("Segoe UI Variable", 11)
        answer_font.setStyleHint(QFont.StyleHint.SansSerif)
        self.answer_label.setFont(answer_font)
        qa_layout.addWidget(self.answer_label)

        # Layer 3: Single-row compact action bar (.param Copy chip + #8C3BF7 primary CTA)
        self._actions_row_widget = QWidget(self._qa_page)
        actions_row = QHBoxLayout(self._actions_row_widget)
        actions_row.setContentsMargins(0, 2, 0, 0)
        actions_row.setSpacing(10)

        self._code_chip = QFrame(self._actions_row_widget)
        self._code_chip.setObjectName("codeChip")
        chip_layout = QHBoxLayout(self._code_chip)
        chip_layout.setContentsMargins(12, 4, 6, 4)
        chip_layout.setSpacing(8)

        self.snippet_label = QLabel(self._code_chip)
        mono_font = QFont("Cascadia Code", 10)
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self.snippet_label.setFont(mono_font)
        chip_layout.addWidget(self.snippet_label)

        self.copy_btn = QPushButton(self._code_chip)
        self.copy_btn.setFixedSize(24, 24)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setToolTip("Copy snippet")
        self.copy_btn.setAccessibleName("Copy snippet")
        self.copy_btn.clicked.connect(self._on_copy_clicked)
        chip_layout.addWidget(self.copy_btn)
        actions_row.addWidget(self._code_chip)

        actions_row.addStretch(1)

        self.action_btn = QPushButton(self._actions_row_widget)
        self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_btn.setMinimumHeight(32)
        self.action_btn.clicked.connect(self._on_action_clicked)
        actions_row.addWidget(self.action_btn)

        qa_layout.addWidget(self._actions_row_widget)
        self._stack.addWidget(self._qa_page)

        # Page 1: Listening Dynamic-Island Capsule
        self._listen_page = QWidget(self)
        listen_layout = QHBoxLayout(self._listen_page)
        listen_layout.setContentsMargins(4, 2, 4, 2)
        listen_layout.setSpacing(10)

        self._rec_dot = QLabel("●", self._listen_page)
        self._rec_dot.setStyleSheet(f"color: {CORAL_PUNCH}; font-size: 11px;")
        listen_layout.addWidget(self._rec_dot)

        self.transcript_label = QLabel("Listening…", self._listen_page)
        self.transcript_label.setWordWrap(True)
        self.transcript_label.setFont(answer_font)
        listen_layout.addWidget(self.transcript_label, 1)
        self._stack.addWidget(self._listen_page)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1500)
        self._copy_reset_timer.timeout.connect(self._refresh_styles)

        self._refresh_styles()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self.update()

    def set_muted(self, muted: bool) -> None:
        self.mute_btn.set_muted(muted)

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = pinned
        self.pin_btn.setChecked(pinned)
        self._refresh_styles()

    def show_listening(
        self,
        transcript: str = "Listening…",
        anchor_center: QPoint | None = None,
    ) -> None:
        """Display the Dynamic-Island listening capsule near the orb."""
        self.transcript_label.setText(transcript)
        self._stack.setCurrentWidget(self._listen_page)
        self.adjustSize()
        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))
        self.setWindowOpacity(1.0)
        self.show()

    def show_reply(
        self,
        reply: AssistantReply,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Populate the 3-layer Screen Q&A speech bubble and anchor beside the orb."""
        self._current_reply = reply
        self._stream_buffer = reply.text
        self._stack.setCurrentWidget(self._qa_page)

        pal = get_palette(self._theme, self._reduce_transparency)
        self.answer_label.setText(_format_prose_html(reply.text, pal.ink, pal.cyan_ink))

        has_snippet = bool(reply.snippet)
        has_proposal = reply.proposal is not None
        self._code_chip.setVisible(has_snippet)
        if has_snippet and reply.snippet:
            self.snippet_label.setText(reply.snippet)

        self.action_btn.setVisible(has_proposal)
        if has_proposal and reply.proposal is not None:
            self.action_btn.setText(reply.proposal.label)

        self._actions_row_widget.setVisible(has_snippet or has_proposal)
        self.adjustSize()

        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))
        self.setWindowOpacity(1.0)
        self.show()

    def stream_token(self, delta: str) -> None:
        """Append streamed VLM delta token directly into Layer 2 prose."""
        self._stack.setCurrentWidget(self._qa_page)
        self._stream_buffer += delta
        pal = get_palette(self._theme, self._reduce_transparency)
        self.answer_label.setText(_format_prose_html(self._stream_buffer, pal.ink, pal.cyan_ink))
        self.adjustSize()

    def hide_animated(self) -> None:
        """Collapse HUD cleanly back toward the orb."""
        self.hide()

    def _on_mute_clicked(self) -> None:
        muted = not self.mute_btn.is_muted
        self.mute_btn.set_muted(muted)
        self.mute_toggled.emit(muted)

    def _on_pin_clicked(self) -> None:
        self._pinned = not self._pinned
        self.pin_btn.setChecked(self._pinned)
        self._refresh_styles()
        self.pin_toggled.emit(self._pinned)

    def _on_close_clicked(self) -> None:
        self.hide_animated()
        self.closed.emit()

    def _on_copy_clicked(self) -> None:
        snippet = self.snippet_label.text()
        if not snippet:
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(snippet)
        pal = get_palette(self._theme, self._reduce_transparency)
        self.copy_btn.setIcon(QIcon(render_svg_icon(_ICON_CHECK, pal.cyan_ink, size=14)))
        self._copy_reset_timer.start()
        self.copy_clicked.emit(snippet)

    def _on_action_clicked(self) -> None:
        if self._current_reply and self._current_reply.proposal is not None:
            self.action_requested.emit(self._current_reply.proposal)

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        well_qcolor = (
            QColor(30, 19, 74, 15) if self._theme == GlassTheme.LIGHT else QColor(12, 7, 32, 122)
        )
        muted_qcolor = (
            QColor(30, 19, 74, 120) if self._theme == GlassTheme.LIGHT else QColor(244, 240, 255, 120)
        )
        self.mute_btn.set_palette_colors(pal.cyan_ink, muted_qcolor, well_qcolor)

        self.answer_label.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.snippet_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")

        self._code_chip.setStyleSheet(
            f"#codeChip {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 14px; }}"
        )

        pin_color = SUNSHINE_GOLD if self._pinned else pal.ink_3
        pin_bg = "rgba(255, 200, 44, 0.16)" if self._pinned else "transparent"
        self.pin_btn.setIcon(QIcon(render_svg_icon(_ICON_PIN, pin_color, size=14)))
        self.pin_btn.setStyleSheet(
            f"QPushButton {{ background: {pin_bg}; border: none; border-radius: 14px; }}"
            f"QPushButton:hover {{ background: {pal.well_bg}; }}"
        )

        self.close_btn.setIcon(QIcon(render_svg_icon(_ICON_CLOSE, pal.ink_3, size=14)))
        self.close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 14px; }}"
            f"QPushButton:hover {{ background: {pal.well_bg}; }}"
        )

        self.copy_btn.setIcon(QIcon(render_svg_icon(_ICON_COPY, pal.ink_3, size=13)))
        self.copy_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 12px; }"
            "QPushButton:hover { background: rgba(140, 59, 247, 0.16); }"
        )

        self.action_btn.setIcon(QIcon(render_svg_icon(_ICON_ARROW, "#FFFFFF", size=13)))
        self.action_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.action_btn.setStyleSheet(
            "QPushButton {"
            f"  background-color: {MASCOT_PURPLE};"
            "  color: #FFFFFF;"
            "  border: none;"
            "  border-radius: 16px;"
            "  padding: 6px 14px;"
            "  font-weight: 600;"
            "  font-size: 12px;"
            "}"
            "QPushButton:hover { background-color: #9A52FA; }"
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
