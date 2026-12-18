"""Opaque Tactile Studio Screen Q&A card, Listening capsule, and inline follow-up bar."""

from __future__ import annotations

import html
import math
import re

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ima.models import ActionProposal, AssistantReply, GlassTheme, MascotExpression
from ima.ui.mascot_assets import (
    CORAL_PUNCH,
    ELECTRIC_CYAN,
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    mono_font,
    paint_studio_card,
    primary_btn_qss,
    render_mascot_pixmap,
    render_svg_icon,
    scrollbar_qss,
    ui_font,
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
_ICON_RETURN = '<path d="M12.4 4.2v4.1A1.7 1.7 0 0 1 10.7 10H3.8m0 0 2.7-2.7M3.8 10l2.7 2.7"/>'
_ICON_MIC = (
    '<rect x="6" y="2.2" width="4" height="7" rx="2"/>'
    '<path d="M3.5 7.8a4.5 4.5 0 0 0 9 0M8 12.3v2.2M5.8 14.5h4.4"/>'
)
_ICON_KEYBOARD = (
    '<path d="M3 4.2h10a1.2 1.2 0 0 1 1.2 1.2v5.2A1.2 1.2 0 0 1 13 11.8H6.5L3.5 14v-2.2H3A1.2 1.2 0 0 1 1.8 10.6V5.4A1.2 1.2 0 0 1 3 4.2Z"/>'
)

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n?(.*?)(?:```|$)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


def _format_inline_prose(
    segment: str,
    ink_color: str,
    cyan_color: str,
    code_bg: str,
) -> str:
    """Format inline prose with inline code pills, bold emphasis, and directional arrows."""
    parts: list[str] = []
    last_idx = 0
    for match in _INLINE_CODE_RE.finditer(segment):
        before = segment[last_idx : match.start()]
        if before:
            parts.append(_style_plain_segment(before, ink_color, cyan_color))
        code_txt = html.escape(match.group(1))
        parts.append(
            f'<code style="background-color:{code_bg};color:{cyan_color};'
            f"font-family:'Cascadia Code',Consolas,monospace;font-size:10pt;\">"
            f"&nbsp;{code_txt}&nbsp;</code>"
        )
        last_idx = match.end()

    tail = segment[last_idx:]
    if tail:
        parts.append(_style_plain_segment(tail, ink_color, cyan_color))
    return "".join(parts)


def _style_plain_segment(segment: str, ink_color: str, cyan_color: str) -> str:
    escaped = html.escape(segment)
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


def _format_prose_html(
    text: str,
    ink_color: str,
    cyan_color: str,
    code_bg: str = "rgba(17, 18, 21, 0.85)",
    code_border: str = "rgba(236, 238, 242, 0.14)",
    muted_color: str = "rgba(236, 238, 242, 0.56)",
) -> str:
    """Convert fenced code blocks, inline `code`, **bold**, and arrows into crisp RichText HTML."""
    if not text:
        return ""

    chunks: list[str] = []
    last_idx = 0
    for match in _FENCE_RE.finditer(text):
        before = text[last_idx : match.start()].rstrip("\n")
        if before:
            chunks.append(_format_inline_prose(before, ink_color, cyan_color, code_bg))

        lang = html.escape((match.group(1) or "").strip())
        body_raw = match.group(2).strip("\r\n")
        body_html = html.escape(body_raw).replace("\n", "<br/>")
        lang_row = (
            f'<tr><td style="color:{muted_color};font-family:\'Segoe UI Variable\',\'Segoe UI\',sans-serif;'
            f'font-size:8.5pt;font-weight:600;padding:7px 10px 0px 10px;">{lang}</td></tr>'
            if lang
            else ""
        )
        body_pad = "3px 10px 8px 10px" if lang else "8px 10px 8px 10px"
        chunks.append(
            f'<table width="100%" cellspacing="0" cellpadding="0" '
            f'style="background-color:{code_bg};border:1px solid {code_border};'
            f'margin-top:6px;margin-bottom:6px;">'
            f"{lang_row}"
            f'<tr><td style="padding:{body_pad};">'
            f'<span style="color:{ink_color};font-family:\'Cascadia Code\',\'Consolas\',monospace;'
            f'font-size:9.5pt;">{body_html}</span>'
            f"</td></tr></table>"
        )
        last_idx = match.end()

    tail = text[last_idx:]
    if last_idx > 0:
        tail = tail.lstrip("\n")
    if tail:
        chunks.append(_format_inline_prose(tail, ink_color, cyan_color, code_bg))

    joined = "<br/>".join(c for c in chunks if c)
    return f'<div style="line-height: 145%;">{joined}</div>'


class _FollowupLineEdit(QLineEdit):
    """QLineEdit that activates its non-stealing parent HUD only when intentionally clicked."""

    def mousePressEvent(self, event: QMouseEvent) -> None:
        win = self.window()
        if win is not None:
            win.activateWindow()
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        super().mousePressEvent(event)


class VoiceWaveButton(QPushButton):
    """Clear speaker + animated soundwave mute toggle in the HUD header."""

    def __init__(self, parent: QWidget | None = None, *, reduced_motion: bool = False) -> None:
        super().__init__(parent)
        self._muted = False
        self._reduced_motion = reduced_motion
        self._phase = 0.0
        self._accent = QColor(ELECTRIC_CYAN)
        self._muted_color = QColor("#6F7787")
        self._coral_color = QColor("#DC2626")
        self._well_color = QColor("#111215")
        self._border_color = QColor("#2B2E36")
        self._hover_color = QColor("#252830")

        self.setCheckable(True)
        self.setFixedSize(46, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Voice On — Click to mute")
        self.setAccessibleName("Toggle IMA voice")

        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    @property
    def is_muted(self) -> bool:
        return self._muted

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        if enabled:
            self._timer.stop()
        elif not self._muted and self.isVisible():
            self._timer.start()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        if not self._muted and not self._reduced_motion and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._timer.stop()
        super().hideEvent(event)

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self.setChecked(muted)
        self.setToolTip("Voice Muted — Click to unmute" if muted else "Voice On — Click to mute")
        if muted or self._reduced_motion or not self.isVisible():
            self._timer.stop()
        else:
            self._timer.start()
        self.update()

    def set_palette_colors(
        self,
        accent: str,
        muted_color: QColor,
        well_color: QColor,
        border_color: QColor | None = None,
        hover_color: QColor | None = None,
        coral_color: QColor | None = None,
    ) -> None:
        self._accent = QColor(accent)
        self._muted_color = muted_color
        self._well_color = well_color
        if border_color is not None:
            self._border_color = border_color
        if hover_color is not None:
            self._hover_color = hover_color
        if coral_color is not None:
            self._coral_color = coral_color
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.18) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        bg = self._hover_color if self.underMouse() else self._well_color
        painter.setPen(QPen(self._border_color, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 14.0, 14.0)

        y_mid = self.height() * 0.5
        speaker_col = self._muted_color if self._muted else self._accent
        speaker = QPainterPath()
        speaker.moveTo(10.0, y_mid - 2.3)
        speaker.lineTo(13.0, y_mid - 2.3)
        speaker.lineTo(18.0, y_mid - 5.8)
        speaker.lineTo(18.0, y_mid + 5.8)
        speaker.lineTo(13.0, y_mid + 2.3)
        speaker.lineTo(10.0, y_mid + 2.3)
        speaker.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(speaker_col)
        painter.drawPath(speaker)

        if self._muted:
            slash_pen = QPen(self._coral_color, 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(slash_pen)
            painter.drawLine(QPoint(25, int(y_mid - 3)), QPoint(32, int(y_mid + 4)))
            painter.drawLine(QPoint(32, int(y_mid - 3)), QPoint(25, int(y_mid + 4)))
        else:
            painter.setBrush(self._accent)
            base_heights = (7.5, 13.0, 9.5)
            delays = (0.0, 0.9, 1.8)
            start_x = 22.5
            for idx, (base_h, delay) in enumerate(zip(base_heights, delays)):
                scale = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(self._phase + delay))
                h = base_h * (0.85 if self._reduced_motion else scale)
                x = start_x + idx * 5.0
                y = y_mid - h * 0.5
                painter.drawRoundedRect(QRectF(x, y, 2.6, h), 1.3, 1.3)
        painter.end()


class HudWindow(QWidget):
    """Opaque Tactile Studio Screen Q&A card, Listening capsule, and inline follow-up bar."""

    mute_toggled = Signal(bool)
    pin_toggled = Signal(bool)
    copy_clicked = Signal(str)
    action_requested = Signal(object)  # ActionProposal
    prompt_submitted = Signal(str)
    voice_requested = Signal()
    chat_requested = Signal()
    closed = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 12.0
    MAX_ANSWER_SCROLL_HEIGHT = 256

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, reduce_transparency = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._reduce_transparency = reduce_transparency

        self._pinned = False
        self._current_reply: AssistantReply | None = None
        self._stream_buffer = ""
        self._anchor_center: QPoint | None = None
        self._last_fitted_size: tuple[int, int] = (0, 0)
        self._listen_pulse_phase = 0.0
        self._capsule_mode = "listening"

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMinimumWidth(400)
        self.setMaximumWidth(520)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 16,
        )
        root.setSpacing(0)

        self._stack = QStackedWidget(self)
        root.addWidget(self._stack)

        # Page 0: Tactile Studio Screen Q&A Card
        self._qa_page = QWidget(self)
        qa_layout = QVBoxLayout(self._qa_page)
        qa_layout.setContentsMargins(0, 0, 0, 0)
        qa_layout.setSpacing(12)

        # Compact right-aligned header actions (ghost Pin + Close)
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(6)

        self.mute_btn = VoiceWaveButton(self._qa_page, reduced_motion=self._reduced_motion)
        self.mute_btn.setFixedSize(46, 28)
        self.mute_btn.clicked.connect(self._on_mute_clicked)
        top_bar.addWidget(self.mute_btn)

        top_bar.addStretch(1)

        self.pin_btn = QPushButton(self._qa_page)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFixedSize(28, 28)
        self.pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_btn.setToolTip("Pin note to keep on screen")
        self.pin_btn.setAccessibleName("Pin screen note")
        self.pin_btn.clicked.connect(self._on_pin_clicked)
        top_bar.addWidget(self.pin_btn)

        self.close_btn = QPushButton(self._qa_page)
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Dismiss (Esc)")
        self.close_btn.setAccessibleName("Close HUD")
        self.close_btn.clicked.connect(self._on_close_clicked)
        top_bar.addWidget(self.close_btn)
        qa_layout.addLayout(top_bar)

        # Editorial answer prose (bounded scrollable area prevents taskbar overflow)
        self._answer_scroll = QScrollArea(self._qa_page)
        self._answer_scroll.setWidgetResizable(True)
        self._answer_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._answer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._answer_scroll.setMaximumHeight(self.MAX_ANSWER_SCROLL_HEIGHT)

        self.answer_label = QLabel(self._answer_scroll)
        self.answer_label.setWordWrap(True)
        self.answer_label.setTextFormat(Qt.TextFormat.RichText)
        self.answer_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        answer_font = ui_font(11)
        self.answer_label.setFont(answer_font)
        self._answer_scroll.setWidget(self.answer_label)
        qa_layout.addWidget(self._answer_scroll)

        # Compact action bar (Copy chip + #8C3BF7 primary CTA)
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
        self.snippet_label.setFont(mono_font(10))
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
        self.action_btn.setMinimumHeight(34)
        self.action_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.action_btn.clicked.connect(self._on_action_clicked)
        actions_row.addWidget(self.action_btn)

        qa_layout.addWidget(self._actions_row_widget)

        # Cohesive pill follow-up bar with borderless input + rounded Purple Send button
        self.followup_container = QFrame(self._qa_page)
        self.followup_container.setObjectName("followupBar")
        followup_layout = QHBoxLayout(self.followup_container)
        followup_layout.setContentsMargins(4, 3, 4, 3)
        followup_layout.setSpacing(6)

        self.followup_input = _FollowupLineEdit(self.followup_container)
        self.followup_input.setPlaceholderText("Ask IMA anything…")
        self.followup_input.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.followup_input.setMinimumHeight(30)
        self.followup_input.setFont(ui_font(10))
        self.followup_input.returnPressed.connect(self._on_followup_submit)
        followup_layout.addWidget(self.followup_input, 1)

        self.mic_btn = QPushButton(self.followup_container)
        self.mic_btn.setFixedSize(30, 30)
        self.mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mic_btn.setToolTip("Talk to IMA (Voice)")
        self.mic_btn.setAccessibleName("Talk to IMA")
        self.mic_btn.clicked.connect(self.voice_requested.emit)
        followup_layout.addWidget(self.mic_btn)

        self.followup_send_btn = QPushButton(self.followup_container)
        self.followup_send_btn.setFixedSize(32, 30)
        self.followup_send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.followup_send_btn.setToolTip("Send follow-up")
        self.followup_send_btn.setAccessibleName("Send follow-up")
        self.followup_send_btn.clicked.connect(self._on_followup_submit)
        followup_layout.addWidget(self.followup_send_btn)

        qa_layout.addWidget(self.followup_container)
        self._stack.addWidget(self._qa_page)

        # Page 1: Compact Listening / Thinking Capsule
        from PySide6.QtWidgets import QSizePolicy

        self._listen_page = QWidget(self)
        listen_layout = QHBoxLayout(self._listen_page)
        listen_layout.setContentsMargins(4, 2, 4, 2)
        listen_layout.setSpacing(8)

        self._rec_dot = QLabel("●", self._listen_page)
        self._rec_dot.setStyleSheet(f"color: {CORAL_PUNCH}; font-size: 10px; background: transparent;")
        listen_layout.addWidget(self._rec_dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.status_badge = QLabel("Listening", self._listen_page)
        self.status_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.status_badge.setFont(ui_font(9, QFont.Weight.Bold))
        self.status_badge.setFixedHeight(22)
        self.status_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.status_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        listen_layout.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.transcript_label = QLabel("Speak now…", self._listen_page)
        self.transcript_label.setWordWrap(True)
        self.transcript_label.setFont(answer_font)
        listen_layout.addWidget(self.transcript_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.switch_to_chat_btn = QPushButton(self._listen_page)
        self.switch_to_chat_btn.setFixedSize(28, 28)
        self.switch_to_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.switch_to_chat_btn.setToolTip("Type a message instead")
        self.switch_to_chat_btn.setAccessibleName("Type a message instead")
        self.switch_to_chat_btn.clicked.connect(self.chat_requested.emit)
        listen_layout.addWidget(self.switch_to_chat_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._stack.addWidget(self._listen_page)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1500)
        self._copy_reset_timer.timeout.connect(self._refresh_styles)

        self._listen_pulse_timer = QTimer(self)
        self._listen_pulse_timer.setInterval(40)
        self._listen_pulse_timer.timeout.connect(self._on_listen_pulse)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(190)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide_anim = QPropertyAnimation(self, b"pos", self)
        self._slide_anim.setDuration(220)
        self._slide_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._reveal_group = QParallelAnimationGroup(self)
        self._reveal_group.addAnimation(self._fade_anim)
        self._reveal_group.addAnimation(self._slide_anim)

        self._refresh_styles()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        if self._stream_buffer or self._current_reply is not None:
            pal = get_palette(self._theme, self._reduce_transparency)
            self.answer_label.setText(
                _format_prose_html(
                    self._stream_buffer,
                    pal.ink,
                    pal.cyan_ink,
                    code_bg=pal.code_bg,
                    code_border=pal.code_border,
                    muted_color=pal.ink_3,
                )
            )
        self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        self.mute_btn.set_reduced_motion(enabled)
        if enabled:
            self._listen_pulse_timer.stop()
            dot_hex = ELECTRIC_CYAN if self._capsule_mode == "thinking" else CORAL_PUNCH
            self._rec_dot.setStyleSheet(
                f"color: {dot_hex}; font-size: 11px; background: transparent;"
            )

    @property
    def capsule_mode(self) -> str:
        """Return active compact capsule mode ('listening' or 'thinking')."""
        return self._capsule_mode

    def set_muted(self, muted: bool) -> None:
        self.mute_btn.set_muted(muted)

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = pinned
        self.pin_btn.setChecked(pinned)
        self.pin_btn.setToolTip("Unpin note" if pinned else "Pin note to keep on screen")
        self._refresh_styles()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._listen_pulse_timer.stop()
        super().hideEvent(event)

    def _on_listen_pulse(self) -> None:
        self._listen_pulse_phase = (self._listen_pulse_phase + 0.18) % (2.0 * math.pi)
        alpha = int(115 + 140 * (0.5 + 0.5 * math.sin(self._listen_pulse_phase)))
        dot_col = QColor(ELECTRIC_CYAN if self._capsule_mode == "thinking" else CORAL_PUNCH)
        dot_col.setAlpha(alpha)
        self._rec_dot.setStyleSheet(
            f"color: rgba({dot_col.red()}, {dot_col.green()}, {dot_col.blue()}, {dot_col.alpha()}); "
            "font-size: 11px; background: transparent;"
        )

    def _reveal(self) -> None:
        was_visible = self.isVisible()
        self._reveal_group.stop()
        target_pos = self.pos()
        if self._reduced_motion or was_visible:
            self.setWindowOpacity(1.0)
            self.show()
            return
        self.setWindowOpacity(0.0)
        start_pos = QPoint(target_pos.x(), target_pos.y() + 8)
        self.move(start_pos)
        self.show()
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._slide_anim.setStartValue(start_pos)
        self._slide_anim.setEndValue(target_pos)
        self._reveal_group.start()

    def _ideal_qa_width(self) -> int:
        if "```" in self._stream_buffer:
            return 504
        if len(self._stream_buffer) > 200:
            return 476
        if self._actions_row_widget.isVisible() and self._code_chip.isVisible() and self.action_btn.isVisible():
            return 456
        if len(self._stream_buffer) > 90:
            return 432
        return 408

    def _measure_qa_bounds(self) -> tuple[int, int]:
        target_w = max(self.minimumWidth(), min(self.maximumWidth(), self._ideal_qa_width()))
        content_w = max(240, target_w - 2 * (self.SHADOW_INSET + 18) - 10)
        text_h = self.answer_label.heightForWidth(content_w)
        if text_h <= 0:
            text_h = self.answer_label.sizeHint().height()
        hint_h = min(self.MAX_ANSWER_SCROLL_HEIGHT, max(26, text_h + 8))
        return (target_w, hint_h)

    def _fit_and_anchor(self) -> None:
        from PySide6.QtWidgets import QSizePolicy

        self._qa_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._listen_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)

        target_w, hint_h = self._measure_qa_bounds()
        self._last_fitted_size = (target_w, hint_h)
        self._answer_scroll.setMinimumHeight(hint_h)

        self.resize(target_w, self.sizeHint().height())
        self.adjustSize()
        if self.width() < target_w:
            self.resize(target_w, self.height())
        if self.height() > 520:
            self.resize(self.width(), 520)

        if self._anchor_center is not None:
            self.move(anchor_point_near_orb(self._anchor_center, self.width(), self.height()))

    def is_chat_mode(self) -> bool:
        """Return True when the Q&A/chat composer view is currently visible."""
        return self.isVisible() and self._stack.currentWidget() is self._qa_page

    def open_chat(
        self,
        anchor_center: QPoint | None = None,
        *,
        greeting: str = "Hey! Type a message below or tap the mic to talk.",
    ) -> None:
        """Open HUD directly in focused text-chat mode beside the mascot."""
        self._listen_pulse_timer.stop()
        if anchor_center is not None:
            self._anchor_center = anchor_center
        self._stack.setCurrentWidget(self._qa_page)
        if not self._stream_buffer and self._current_reply is None:
            pal = get_palette(self._theme, self._reduce_transparency)
            self.answer_label.setText(
                _format_prose_html(
                    greeting,
                    pal.ink,
                    pal.cyan_ink,
                    code_bg=pal.code_bg,
                    code_border=pal.code_border,
                    muted_color=pal.ink_3,
                )
            )
            self._actions_row_widget.setVisible(False)
        self._fit_and_anchor()
        self._reveal()
        self.activateWindow()
        self.followup_input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def show_listening(
        self,
        transcript: str = "Listening…",
        anchor_center: QPoint | None = None,
    ) -> None:
        """Display the Dynamic-Island listening capsule near the orb."""
        from PySide6.QtWidgets import QSizePolicy

        self._capsule_mode = "listening"
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_capsule_style(pal=pal)
        if anchor_center is not None:
            self._anchor_center = anchor_center

        clean = (transcript or "").strip()
        if not clean or clean.rstrip(".…").lower() == "listening":
            self.transcript_label.setText("Speak now…")
            self.transcript_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        else:
            self.transcript_label.setText(clean)
            self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.transcript_label.setVisible(True)

        self._listen_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._qa_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self._answer_scroll.setMinimumHeight(0)
        self._stack.setCurrentWidget(self._listen_page)
        self.adjustSize()
        if self._anchor_center is not None:
            self.move(anchor_point_near_orb(self._anchor_center, self.width(), self.height()))
        if not self._reduced_motion and not self._listen_pulse_timer.isActive():
            self._listen_pulse_timer.start()
        self._reveal()
        self.update()

    def show_thinking(
        self,
        status: str = "Thinking…",
        *,
        detail: str = "",
        anchor_center: QPoint | None = None,
    ) -> None:
        """Display the compact Thinking/Transcribing capsule clearly distinct from Listening."""
        from PySide6.QtWidgets import QSizePolicy

        self._capsule_mode = "thinking"
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_capsule_style(pal=pal)
        if anchor_center is not None:
            self._anchor_center = anchor_center
        clean_detail = " ".join((detail or "").split())
        clean_status = (status or "").strip()
        if clean_detail:
            trimmed = clean_detail if len(clean_detail) <= 84 else clean_detail[:81].rstrip() + "…"
            self.transcript_label.setText(f"“{trimmed}”")
            self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self.transcript_label.setVisible(True)
        elif clean_status and clean_status.rstrip(".…").lower() != "thinking":
            self.transcript_label.setText(clean_status)
            self.transcript_label.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
            self.transcript_label.setVisible(True)
        else:
            self.transcript_label.setText("")
            self.transcript_label.setVisible(False)
        self._listen_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._qa_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
        self._answer_scroll.setMinimumHeight(0)
        self._stack.setCurrentWidget(self._listen_page)
        self.adjustSize()
        if self._anchor_center is not None:
            self.move(anchor_point_near_orb(self._anchor_center, self.width(), self.height()))
        if not self._reduced_motion and not self._listen_pulse_timer.isActive():
            self._listen_pulse_timer.start()
        self._reveal()
        self.update()

    def show_reply(
        self,
        reply: AssistantReply,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Populate the fluid Screen Q&A speech bubble and anchor beside the orb."""
        self._listen_pulse_timer.stop()
        self._last_fitted_size = (0, 0)
        if anchor_center is not None:
            self._anchor_center = anchor_center
        self._current_reply = reply
        self._stream_buffer = reply.text
        self._stack.setCurrentWidget(self._qa_page)

        pal = get_palette(self._theme, self._reduce_transparency)
        self.answer_label.setText(
            _format_prose_html(
                reply.text,
                pal.ink,
                pal.cyan_ink,
                code_bg=pal.code_bg,
                code_border=pal.code_border,
                muted_color=pal.ink_3,
            )
        )

        has_snippet = bool(reply.snippet)
        has_proposal = reply.proposal is not None
        self._code_chip.setVisible(has_snippet)
        if has_snippet and reply.snippet:
            self.snippet_label.setText(reply.snippet)

        self.action_btn.setVisible(has_proposal)
        if has_proposal and reply.proposal is not None:
            self.action_btn.setText(reply.proposal.label)

        self._actions_row_widget.setVisible(has_snippet or has_proposal)
        self._fit_and_anchor()
        self._reveal()

    def stream_token(self, delta: str) -> None:
        """Append streamed VLM delta token directly into prose."""
        self._listen_pulse_timer.stop()
        self._stack.setCurrentWidget(self._qa_page)
        self._stream_buffer += delta
        pal = get_palette(self._theme, self._reduce_transparency)
        self.answer_label.setText(
            _format_prose_html(
                self._stream_buffer,
                pal.ink,
                pal.cyan_ink,
                code_bg=pal.code_bg,
                code_border=pal.code_border,
                muted_color=pal.ink_3,
            )
        )
        if self._measure_qa_bounds() != self._last_fitted_size:
            self._fit_and_anchor()

    def hide_animated(self) -> None:
        """Collapse HUD cleanly back toward the orb."""
        self._reveal_group.stop()
        self._listen_pulse_timer.stop()
        self._copy_reset_timer.stop()
        self.hide()

    def _on_followup_submit(self) -> None:
        text = self.followup_input.text().strip()
        if not text:
            return
        self.followup_input.clear()
        self.prompt_submitted.emit(text)

    def _on_mute_clicked(self) -> None:
        muted = not self.mute_btn.is_muted
        self.mute_btn.set_muted(muted)
        self.mute_toggled.emit(muted)

    def _on_pin_clicked(self) -> None:
        self._pinned = not self._pinned
        self.pin_btn.setChecked(self._pinned)
        self.pin_btn.setToolTip("Unpin note" if self._pinned else "Pin note to keep on screen")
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
        self._refresh_capsule_style(pal=pal)

        self.mute_btn.set_palette_colors(
            pal.cyan_ink,
            QColor(pal.ink_3),
            QColor(pal.well_bg),
            QColor(pal.well_rim),
            QColor(pal.well_hover),
            QColor(pal.coral_ink),
        )

        self._answer_scroll.setStyleSheet(scrollbar_qss(pal))
        self.answer_label.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.snippet_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")

        self._code_chip.setStyleSheet(
            f"#codeChip {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 8px; }}"
        )

        self.followup_container.setStyleSheet(
            f"#followupBar {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 10px; }}"
        )
        self.followup_input.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; color: {pal.ink}; padding: 5px 8px; font-size: 12px; }}"
        )
        self.mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, pal.ink_2, size=14)))
        self.mic_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; }"
            f"QPushButton:hover {{ background: {pal.well_hover}; }}"
        )
        self.switch_to_chat_btn.setIcon(QIcon(render_svg_icon(_ICON_KEYBOARD, pal.ink_2, size=14)))
        self.switch_to_chat_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; }"
            f"QPushButton:hover {{ background: {pal.well_hover}; }}"
        )
        self.followup_send_btn.setIcon(QIcon(render_svg_icon(_ICON_RETURN, "#FFFFFF", size=14)))
        self.followup_send_btn.setStyleSheet(primary_btn_qss(pal, radius=8, padding="0px"))

        dark = self._theme == GlassTheme.DARK
        pin_icon_color = pal.gold_ink if self._pinned else pal.ink_3
        pin_bg = ("#272115" if dark else "#FEF3C7") if self._pinned else "transparent"
        pin_border = f"1px solid {SUNSHINE_GOLD}" if self._pinned else "none"
        pin_hover = ("#352C1B" if dark else "#FDE68A") if self._pinned else pal.well_hover
        self.pin_btn.setIcon(QIcon(render_svg_icon(_ICON_PIN, pin_icon_color, size=14)))
        self.pin_btn.setStyleSheet(
            f"QPushButton {{ background: {pin_bg}; border: {pin_border}; border-radius: 8px; }}"
            f"QPushButton:hover {{ background: {pin_hover}; }}"
        )

        self.close_btn.setIcon(QIcon(render_svg_icon(_ICON_CLOSE, pal.ink_3, size=14)))
        self.close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; }"
            f"QPushButton:hover {{ background: {pal.well_hover}; }}"
        )

        self.copy_btn.setIcon(QIcon(render_svg_icon(_ICON_COPY, pal.ink_3, size=13)))
        self.copy_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; }"
            f"QPushButton:hover {{ background: {pal.accent_soft}; }}"
        )

        self.action_btn.setIcon(QIcon(render_svg_icon(_ICON_ARROW, "#FFFFFF", size=13)))
        self.action_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.action_btn.setStyleSheet(primary_btn_qss(pal, radius=8, padding="6px 16px"))

    def _refresh_capsule_style(self, *, pal=None) -> None:
        if pal is None:
            pal = get_palette(self._theme, self._reduce_transparency)
        dark = self._theme == GlassTheme.DARK
        thinking = self._capsule_mode == "thinking"

        dot_hex = ELECTRIC_CYAN if thinking else CORAL_PUNCH
        self._rec_dot.setStyleSheet(f"color: {dot_hex}; font-size: 10px; background: transparent;")

        if thinking:
            pill_bg = "#142433" if dark else "#EFF6FF"
            pill_fg = pal.cyan_ink
            pill_border = ELECTRIC_CYAN
            self.status_badge.setText("Thinking")
        else:
            pill_bg = "#29171A" if dark else "#FEF2F2"
            pill_fg = pal.coral_ink
            pill_border = CORAL_PUNCH
            self.status_badge.setText("Listening")

        self.status_badge.setStyleSheet(
            f"color: {pill_fg}; background: {pill_bg}; "
            f"border: 1px solid {pill_border}; border-radius: 6px; padding: 0px 8px;"
        )
        self.switch_to_chat_btn.setVisible(not thinking)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        if self._stack.currentWidget() is self._listen_page:
            accent: str | None = ELECTRIC_CYAN if self._capsule_mode == "thinking" else CORAL_PUNCH
        else:
            accent = None
        paint_studio_card(
            painter,
            QRectF(self.rect()),
            pal,
            radius=self.PANEL_RADIUS,
            shadow_inset=float(self.SHADOW_INSET),
            accent_color=accent,
            accent_height=2.0,
        )
        painter.end()
