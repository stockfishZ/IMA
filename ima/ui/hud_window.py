"""Skydive-style floating glass Dynamic-Island pill, Screen Q&A card, and inline follow-up bar."""

from __future__ import annotations

import inspect
import math
import sys
from types import SimpleNamespace
from urllib.parse import urlparse

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QIcon,
    QLinearGradient,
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
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ima.formatting import has_wide_markdown, render_markdown_html
from ima.models import ActionProposal, AssistantReply, GlassTheme
from ima.security.redact import redact_secrets
from ima.ui import mascot_assets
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
    render_svg_icon,
    screen_work_area,
    scrollbar_qss,
    ui_font,
)

try:
    from ima.ui.win_dwm import apply_dwm_backdrop
except ImportError:
    apply_dwm_backdrop = None  # type: ignore[assignment]

_COBALT_HEX = getattr(mascot_assets, "AGY_ACCENT", MASCOT_PURPLE)
_COBALT_HOVER_HEX = getattr(mascot_assets, "AGY_ACCENT_HOVER", "#3B82F6")
_COBALT_FOCUS_HEX = getattr(mascot_assets, "AGY_FOCUS_BLUE", "#60A5FA")

# Skydive obsidian / frosted porcelain surface overrides (keeps mascot_assets.get_palette untouched)
_SKYDIVE_PILL_DARK = "#0F131B"
_SKYDIVE_PILL_LIGHT = "#F8FAFC"
_SKYDIVE_QA_DARK = "#10141C"
_SKYDIVE_QA_LIGHT = "#F8FAFC"
_SKYDIVE_WELL_DARK = "#0B0E14"
_SKYDIVE_WELL_DARK_HOVER = "#171C28"
_SKYDIVE_WELL_DARK_RIM = "#242C3D"
_SKYDIVE_WELL_LIGHT = "#EEF2F7"
_SKYDIVE_WELL_LIGHT_HOVER = "#E2E8F0"
_SKYDIVE_WELL_LIGHT_RIM = "#CBD5E1"
_SKYDIVE_HAIRLINE_DARK = "#1E2533"
_SKYDIVE_HAIRLINE_LIGHT = "#E2E8F0"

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

def _format_prose_html(
    text: str,
    ink_color: str,
    cyan_color: str,
    code_bg: str = "rgba(17, 18, 21, 0.85)",
    code_border: str = "rgba(236, 238, 242, 0.14)",
    muted_color: str = "rgba(236, 238, 242, 0.56)",
    *,
    ink_2: str | None = None,
    accent_border: str | None = None,
    streaming: bool = False,
) -> str:
    """Convert Markdown + LaTeX math into safe, themed Qt RichText HTML."""
    palette = SimpleNamespace(
        ink=ink_color,
        ink_2=ink_2 if ink_2 is not None else ink_color,
        ink_3=muted_color,
        cyan_ink=cyan_color,
        code_bg=code_bg,
        code_border=code_border,
        accent_border=accent_border if accent_border is not None else cyan_color,
    )
    return render_markdown_html(text, palette, streaming=streaming)


_PAINT_CARD_SUPPORTS_DWM: bool | None = None


def _paint_card(
    painter: QPainter,
    rect: QRectF,
    palette,  # noqa: ANN001
    *,
    radius: float,
    shadow_inset: float,
    accent_color: str | QColor | None = None,
    accent_height: float = 0.0,
    native_dwm: bool = False,
) -> None:
    """Invoke paint_studio_card, forwarding native_dwm when supported."""
    global _PAINT_CARD_SUPPORTS_DWM
    if _PAINT_CARD_SUPPORTS_DWM is None:
        _PAINT_CARD_SUPPORTS_DWM = "native_dwm" in inspect.signature(paint_studio_card).parameters
    if _PAINT_CARD_SUPPORTS_DWM:
        paint_studio_card(
            painter,
            rect,
            palette,
            radius=radius,
            shadow_inset=shadow_inset,
            accent_color=accent_color,
            accent_height=accent_height,
            native_dwm=native_dwm,
        )
    else:
        paint_studio_card(
            painter,
            rect,
            palette,
            radius=radius,
            shadow_inset=shadow_inset,
            accent_color=accent_color,
            accent_height=accent_height,
        )


def _compute_top_center_anchor(
    width: int,
    height: int,
    anchor_center: QPoint | None,
    top_margin: int = 18,
) -> QPoint:
    """Return top-center floating pill position on the active monitor's work area."""
    work_area = screen_work_area(anchor_center)
    fn = getattr(mascot_assets, "top_center_anchor", None)
    if callable(fn):
        try:
            pt = fn(QSize(width, height), work_area, top_margin=top_margin)
            if isinstance(pt, QPoint):
                return pt
        except (TypeError, AttributeError):
            pass
    left, top, right, bottom = work_area
    margin = 16
    x = left + (right - left - width) // 2
    y = top + top_margin
    max_x = max(left + margin, right - width - margin)
    max_y = max(top + margin, bottom - height - margin)
    return QPoint(max(left + margin, min(max_x, x)), max(top + margin, min(max_y, y)))


class _PulseDot(QWidget):
    """Lightweight QPainter status dot with soft expanding halo (zero QSS churn)."""

    def __init__(self, parent: QWidget | None = None, *, reduced_motion: bool = False) -> None:
        super().__init__(parent)
        self._color = QColor(CORAL_PUNCH)
        self._phase = 0.0
        self._active = False
        self._reduced_motion = reduced_motion
        self.setFixedSize(14, 14)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def _sync_timer(self) -> None:
        if self._active and not self._reduced_motion and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def set_color(self, color: str | QColor) -> None:
        self._color = QColor(color)
        self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = bool(enabled)
        self._sync_timer()
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._sync_timer()
        self.update()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.14) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        cx = self.width() * 0.5
        cy = self.height() * 0.5
        pulse = 0.5 if (self._reduced_motion or not self._active) else (0.5 + 0.5 * math.sin(self._phase))

        halo_col = QColor(self._color)
        halo_col.setAlpha(int(26 + 68 * pulse))
        halo_r = 4.6 + 2.1 * pulse
        painter.setBrush(halo_col)
        painter.drawEllipse(QRectF(cx - halo_r, cy - halo_r, halo_r * 2.0, halo_r * 2.0))

        core_col = QColor(self._color)
        core_col.setAlpha(255 if self._reduced_motion else int(195 + 60 * pulse))
        core_r = 3.2 + (0.0 if self._reduced_motion else 0.45 * pulse)
        painter.setBrush(core_col)
        painter.drawEllipse(QRectF(cx - core_r, cy - core_r, core_r * 2.0, core_r * 2.0))
        painter.end()


class _LiveWaveform(QWidget):
    """Skydive-style 5-bar dynamic vertical pill waveform driven by microphone RMS level."""

    _BAR_WEIGHTS = (0.56, 0.84, 1.0, 0.82, 0.54)
    _BAR_PHASES = (0.0, 0.85, 1.7, 2.55, 3.4)

    def __init__(self, parent: QWidget | None = None, *, reduced_motion: bool = False) -> None:
        super().__init__(parent)
        self._reduced_motion = reduced_motion
        self._active = False
        self._thinking = False
        self._target_level = 0.0
        self._smooth_level = 0.0
        self._bars: list[float] = [0.22, 0.34, 0.42, 0.32, 0.22]
        self._phase = 0.0
        self._primary_color = QColor(_COBALT_HEX)
        self._secondary_color = QColor(ELECTRIC_CYAN)
        self.setFixedSize(34, 22)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def _sync_timer(self) -> None:
        if self._active and not self._reduced_motion and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def set_palette_colors(self, primary: str | QColor, secondary: str | QColor) -> None:
        self._primary_color = QColor(primary)
        self._secondary_color = QColor(secondary)
        self.update()

    def set_mode(self, *, thinking: bool) -> None:
        self._thinking = bool(thinking)
        self.update()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        if not self._active:
            self._target_level = 0.0
        self._sync_timer()
        self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = bool(enabled)
        self._sync_timer()
        if self._reduced_motion:
            self._bars = [0.26, 0.40, 0.50, 0.38, 0.26]
        self.update()

    def set_audio_level(self, level: float) -> None:
        clamped = max(0.0, min(1.0, float(level)))
        self._target_level = clamped
        if self._reduced_motion:
            prev = self._smooth_level
            self._smooth_level = clamped
            if abs(clamped - prev) >= 0.05:
                boost = 0.20 + 0.72 * clamped
                self._bars = [max(0.18, min(1.0, w * boost)) for w in self._BAR_WEIGHTS]
                self.update()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.22) % (2.0 * math.pi)
        alpha = 0.45 if self._target_level > self._smooth_level else 0.16
        self._smooth_level += (self._target_level - self._smooth_level) * alpha

        for i, (weight, ph) in enumerate(zip(self._BAR_WEIGHTS, self._BAR_PHASES)):
            wave = 0.5 + 0.5 * math.sin(self._phase + ph)
            if self._thinking:
                target = 0.20 + 0.42 * weight * wave
            else:
                idle_floor = 0.18 + 0.14 * weight * wave
                reactive = self._smooth_level * weight * (0.68 + 0.36 * wave)
                target = max(idle_floor, min(1.0, reactive + 0.14 * weight))
            bar_alpha = 0.48 if target > self._bars[i] else 0.20
            self._bars[i] += (target - self._bars[i]) * bar_alpha
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        bar_w = 3.2
        gap = 3.6
        total_w = len(self._bars) * bar_w + (len(self._bars) - 1) * gap
        start_x = (self.width() - total_w) * 0.5
        mid_y = self.height() * 0.5
        max_h = self.height() - 4.0
        min_h = 3.6

        for i, frac in enumerate(self._bars):
            h = max(min_h, min(max_h, frac * max_h))
            x = start_x + i * (bar_w + gap)
            y = mid_y - h * 0.5

            if frac > 0.35 and not self._reduced_motion:
                glow = QColor(self._primary_color if not self._thinking else self._secondary_color)
                glow.setAlpha(int(24 + 54 * frac))
                painter.setBrush(glow)
                painter.drawRoundedRect(QRectF(x - 1.2, y - 1.0, bar_w + 2.4, h + 2.0), (bar_w + 2.4) * 0.5, (bar_w + 2.4) * 0.5)

            grad = QLinearGradient(x, y, x, y + h)
            if self._thinking:
                grad.setColorAt(0.0, self._secondary_color)
                grad.setColorAt(1.0, self._primary_color)
            else:
                grad.setColorAt(0.0, self._secondary_color)
                grad.setColorAt(0.45, self._primary_color)
                grad.setColorAt(1.0, self._primary_color)
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(x, y, bar_w, h), bar_w * 0.5, bar_w * 0.5)
        painter.end()


class _FollowupLineEdit(QLineEdit):
    """QLineEdit that activates its non-stealing parent HUD only when intentionally clicked."""

    def mousePressEvent(self, event: QMouseEvent) -> None:
        win = self.window()
        if win is not None:
            win.activateWindow()
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        super().mousePressEvent(event)


class _SteerLineEdit(_FollowupLineEdit):
    """Inline Work-pill steer input that closes cleanly on Escape without dismissing the pill."""

    escape_pressed = Signal()

    def keyPressEvent(self, event) -> None:  # noqa: ANN001
        if event.key() == Qt.Key.Key_Escape:
            self.escape_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class VoiceWaveButton(QPushButton):
    """Clear speaker + TTS-gated animated soundwave mute toggle in the HUD header."""

    def __init__(self, parent: QWidget | None = None, *, reduced_motion: bool = False) -> None:
        super().__init__(parent)
        self._muted = False
        self._speaking = False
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

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def _sync_timer(self) -> None:
        if self._speaking and not self._muted and not self._reduced_motion and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def set_speaking(self, speaking: bool) -> None:
        """Animate the wave bars only while TTS playback is actively running."""
        self._speaking = bool(speaking)
        self._sync_timer()
        self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        self._sync_timer()
        self.update()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._timer.stop()
        super().hideEvent(event)

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self.setChecked(muted)
        self.setToolTip("Voice Muted — Click to unmute" if muted else "Voice On — Click to mute")
        self._sync_timer()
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
            idle_scales = (0.68, 0.84, 0.72)
            start_x = 22.5
            animate = self._speaking and not self._reduced_motion
            for idx, (base_h, delay, idle_s) in enumerate(zip(base_heights, delays, idle_scales)):
                scale = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(self._phase + delay)) if animate else idle_s
                h = base_h * scale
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
    mode_toggled = Signal(str)
    live_mic_toggled = Signal()
    steer_mic_toggled = Signal()
    closed = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 18.0
    PILL_MAX_RADIUS = 32.0
    MAX_ANSWER_SCROLL_HEIGHT = 256
    STREAM_COALESCE_MS = 36
    TOP_CENTER_MARGIN = 18

    def __init__(
        self,
        theme: GlassTheme = GlassTheme.DARK,
        parent: QWidget | None = None,
        top_center_mode: bool = True,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, reduce_transparency = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._reduce_transparency = reduce_transparency
        self._top_center_mode = bool(top_center_mode)
        self._native_dwm = False

        self._pinned = False
        self._current_reply: AssistantReply | None = None
        self._stream_buffer = ""
        self._stream_dirty = False
        self._anchor_center: QPoint | None = None
        self._last_fitted_size: tuple[int, int] = (0, 0)
        self._capsule_mode = "listening"
        self._transcript_is_placeholder = True
        self._assistant_mode: str = "buddy"
        self._live_mic_active: bool = False
        self._steer_listening_active: bool = False
        self._steer_muted: bool = False
        self._steer_holding: bool = False
        self._steer_partial: str = ""
        self._saved_work_step_text: str = ""
        self._steer_input_open: bool = False
        self._work_thought_text: str = ""
        self._work_thoughts: list[str] = []
        self._work_thought_expanded: bool = False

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

        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 16,
        )
        self._root_layout.setSpacing(0)

        self._stack = QStackedWidget(self)
        self._root_layout.addWidget(self._stack)

        # Page 0: Frosted Glass Screen Q&A Card
        self._qa_page = QWidget(self)
        qa_layout = QVBoxLayout(self._qa_page)
        qa_layout.setContentsMargins(0, 0, 0, 0)
        qa_layout.setSpacing(10)

        # Compact header actions (Voice wave toggle + Pin + Close)
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(6)

        self.mute_btn = VoiceWaveButton(self._qa_page, reduced_motion=self._reduced_motion)
        self.mute_btn.setFixedSize(46, 28)
        self.mute_btn.clicked.connect(self._on_mute_clicked)
        top_bar.addWidget(self.mute_btn)

        self.mode_btn = QPushButton("Buddy", self._qa_page)
        self.mode_btn.setCheckable(True)
        self.mode_btn.setFixedHeight(28)
        self.mode_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_btn.setToolTip("Switch between Buddy (chat/guide) and Work (silent autonomous doer) mode")
        self.mode_btn.setAccessibleName("Switch assistant mode")
        self.mode_btn.clicked.connect(self._on_mode_clicked)
        top_bar.addWidget(self.mode_btn)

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

        self._header_divider = QFrame(self._qa_page)
        self._header_divider.setFrameShape(QFrame.Shape.HLine)
        self._header_divider.setFixedHeight(1)
        qa_layout.addWidget(self._header_divider)

        # Editorial answer prose (bounded scrollable area prevents taskbar overflow)
        self._answer_scroll = QScrollArea(self._qa_page)
        self._answer_scroll.setWidgetResizable(True)
        self._answer_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._answer_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._answer_scroll.setMaximumHeight(self.MAX_ANSWER_SCROLL_HEIGHT)

        self.answer_label = QLabel(self._answer_scroll)
        self.answer_label.setWordWrap(True)
        self.answer_label.setTextFormat(Qt.TextFormat.RichText)
        self.answer_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self.answer_label.linkActivated.connect(self._on_link_activated)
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

        # Page 1: Skydive Dynamic-Island Listening / Thinking Pill
        # Two-row layout: compact status header + full-width wrapped live transcript below
        self._listen_page = QWidget(self)
        listen_outer = QVBoxLayout(self._listen_page)
        listen_outer.setContentsMargins(4, 2, 4, 2)
        listen_outer.setSpacing(6)

        listen_header = QHBoxLayout()
        listen_header.setContentsMargins(0, 0, 0, 0)
        listen_header.setSpacing(9)

        self._rec_dot = _PulseDot(self._listen_page, reduced_motion=self._reduced_motion)
        listen_header.addWidget(self._rec_dot, 0, Qt.AlignmentFlag.AlignVCenter)

        self.status_badge = QLabel("Listening", self._listen_page)
        self.status_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.status_badge.setFont(ui_font(9, QFont.Weight.Bold))
        self.status_badge.setFixedHeight(22)
        self.status_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.status_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        listen_header.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._live_waveform = _LiveWaveform(self._listen_page, reduced_motion=self._reduced_motion)
        listen_header.addWidget(self._live_waveform, 0, Qt.AlignmentFlag.AlignVCenter)

        listen_header.addStretch(1)

        self.thought_expand_btn = QPushButton("▾", self._listen_page)
        self.thought_expand_btn.setFixedSize(22, 22)
        self.thought_expand_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.thought_expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.thought_expand_btn.setToolTip("Expand or collapse live Work thoughts")
        self.thought_expand_btn.setAccessibleName("Toggle Work thought details")
        self.thought_expand_btn.setVisible(False)
        self.thought_expand_btn.clicked.connect(self._on_toggle_work_thought_expanded)
        listen_header.addWidget(self.thought_expand_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pill_mic_btn = QPushButton(self._listen_page)
        self.pill_mic_btn.setFixedSize(28, 28)
        self.pill_mic_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pill_mic_btn.setToolTip("Continuous mic ON — click or say 'I'm done' to stop")
        self.pill_mic_btn.setAccessibleName("Toggle continuous microphone")
        self.pill_mic_btn.setVisible(False)
        self.pill_mic_btn.clicked.connect(self._on_pill_mic_clicked)
        listen_header.addWidget(self.pill_mic_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.steer_btn = QPushButton(self._listen_page)
        self.steer_btn.setFixedSize(28, 28)
        self.steer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.steer_btn.setToolTip("Steer IMA — type an instruction mid-task")
        self.steer_btn.setAccessibleName("Type steering instruction")
        self.steer_btn.setVisible(False)
        self.steer_btn.clicked.connect(self._on_steer_btn_clicked)
        listen_header.addWidget(self.steer_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.switch_to_chat_btn = QPushButton(self._listen_page)
        self.switch_to_chat_btn.setFixedSize(28, 28)
        self.switch_to_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.switch_to_chat_btn.setToolTip("Type a message instead")
        self.switch_to_chat_btn.setAccessibleName("Type a message instead")
        self.switch_to_chat_btn.clicked.connect(self.chat_requested.emit)
        listen_header.addWidget(self.switch_to_chat_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        listen_outer.addLayout(listen_header)

        self.transcript_label = QLabel("Speak now…", self._listen_page)
        self.transcript_label.setTextFormat(Qt.TextFormat.PlainText)
        self.transcript_label.setWordWrap(True)
        self.transcript_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.transcript_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        self.transcript_label.setFont(answer_font)
        listen_outer.addWidget(self.transcript_label)

        self.work_thought_label = QLabel("", self._listen_page)
        self.work_thought_label.setTextFormat(Qt.TextFormat.PlainText)
        self.work_thought_label.setWordWrap(True)
        self.work_thought_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.work_thought_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.work_thought_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.work_thought_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        self.work_thought_label.setFont(ui_font(9))
        self.work_thought_label.setVisible(False)
        listen_outer.addWidget(self.work_thought_label)

        # Compact inline steering text bar inside the Work/Thinking pill
        self.steer_container = QFrame(self._listen_page)
        self.steer_container.setObjectName("steerBar")
        steer_layout = QHBoxLayout(self.steer_container)
        steer_layout.setContentsMargins(4, 2, 4, 2)
        steer_layout.setSpacing(6)

        self.steer_input = _SteerLineEdit(self.steer_container)
        self.steer_input.setPlaceholderText("Steer IMA…")
        self.steer_input.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.steer_input.setMinimumHeight(26)
        self.steer_input.setFont(ui_font(10))
        self.steer_input.returnPressed.connect(self._on_steer_submit)
        self.steer_input.escape_pressed.connect(lambda: self._set_steer_input_open(False))
        steer_layout.addWidget(self.steer_input, 1)

        self.steer_send_btn = QPushButton(self.steer_container)
        self.steer_send_btn.setFixedSize(28, 26)
        self.steer_send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.steer_send_btn.setToolTip("Send steering instruction")
        self.steer_send_btn.setAccessibleName("Send steering instruction")
        self.steer_send_btn.clicked.connect(self._on_steer_submit)
        steer_layout.addWidget(self.steer_send_btn)

        self.steer_container.setVisible(False)
        listen_outer.addWidget(self.steer_container)
        self._stack.addWidget(self._listen_page)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1500)
        self._copy_reset_timer.timeout.connect(self._refresh_styles)

        self._stream_flush_timer = QTimer(self)
        self._stream_flush_timer.setSingleShot(True)
        self._stream_flush_timer.setInterval(self.STREAM_COALESCE_MS)
        self._stream_flush_timer.timeout.connect(self._on_stream_flush_timeout)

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

    def _shadow_inset(self) -> int:
        return 0 if self._native_dwm else self.SHADOW_INSET

    def _apply_mode_geometry(self, *, qa: bool) -> None:
        inset = self._shadow_inset()
        if qa:
            self._root_layout.setContentsMargins(inset + 18, inset + 14, inset + 18, inset + 14)
            self.setMinimumWidth(400)
            self.setMaximumWidth(520)
        else:
            self._root_layout.setContentsMargins(inset + 14, inset + 8, inset + 12, inset + 8)
            self.setMinimumWidth(260)
            self.setMaximumWidth(468)

    def _target_position(self, width: int, height: int) -> QPoint | None:
        if self._top_center_mode:
            return _compute_top_center_anchor(
                width,
                height,
                self._anchor_center,
                top_margin=self.TOP_CENTER_MARGIN,
            )
        if self._anchor_center is not None:
            return anchor_point_near_orb(self._anchor_center, width, height)
        return None

    def _set_capsule_anim_active(self, active: bool) -> None:
        self._rec_dot.set_active(active)
        self._live_waveform.set_active(active)

    def _sync_dwm_backdrop(self) -> None:
        if apply_dwm_backdrop is None or sys.platform != "win32" or not self.isVisible():
            return
        pal = get_palette(self._theme, self._reduce_transparency)
        border_col = getattr(pal, "glass_border", pal.card_border)
        border_hex = border_col.name() if isinstance(border_col, QColor) else str(border_col)
        try:
            applied = bool(
                apply_dwm_backdrop(
                    self,
                    material="acrylic",
                    dark=(self._theme == GlassTheme.DARK),
                    reduce_transparency=self._reduce_transparency,
                    border_color=border_hex,
                )
            )
        except Exception:
            applied = False
        if applied != self._native_dwm:
            self._native_dwm = applied
            on_qa = self._stack.currentWidget() is self._qa_page
            if on_qa:
                self._fit_and_anchor()
            else:
                self._fit_and_anchor_pill()
            self.update()

    @staticmethod
    def _tail_clip_words(text: str, max_chars: int = 220) -> str:
        clean = " ".join((text or "").split())
        if len(clean) <= max_chars:
            return clean
        tail = clean[-max_chars:]
        if " " in tail:
            tail = tail.split(" ", 1)[1]
        return f"… {tail.lstrip()}"

    def _compute_pill_size(self) -> tuple[int, int]:
        text = self.transcript_label.text()
        has_text = (not self.transcript_label.isHidden()) and bool(text)
        thought = self.work_thought_label.text()
        has_thought = (not self.work_thought_label.isHidden()) and bool(thought)
        has_steer = not self.steer_container.isHidden()
        if not has_text and not has_thought and not has_steer:
            self.transcript_label.setMinimumHeight(0)
            self.transcript_label.setMaximumHeight(16777215)
            self.work_thought_label.setMinimumHeight(0)
            self.work_thought_label.setMaximumHeight(16777215)
            return (260, 48)
        fm = self.transcript_label.fontMetrics()
        tfm = self.work_thought_label.fontMetrics()
        ideal_text_w = fm.horizontalAdvance(text) + 10 if has_text else 0
        ideal_thought_w = (
            max((tfm.horizontalAdvance(line) for line in thought.splitlines()), default=0) + 12
            if has_thought
            else 0
        )
        margins = self._root_layout.contentsMargins()
        outer_pad = margins.left() + margins.right() + 16
        min_w = 332 if has_steer else 296
        target_w = max(min_w, min(480, max(ideal_text_w, ideal_thought_w) + outer_pad))
        inner_text_w = max(220, target_w - outer_pad)

        wrapped_h = 0
        if has_text:
            self.transcript_label.setMinimumWidth(0)
            self.transcript_label.setMaximumWidth(inner_text_w)
            rect = fm.boundingRect(0, 0, inner_text_w, 1000, Qt.TextFlag.TextWordWrap, text)
            wrapped_h = min(140, max(fm.lineSpacing(), rect.height() + 6))
            self.transcript_label.setMinimumHeight(wrapped_h)
            self.transcript_label.setMaximumHeight(140)
        else:
            self.transcript_label.setMinimumHeight(0)
            self.transcript_label.setMaximumHeight(16777215)

        thought_h = 0
        if has_thought:
            self.work_thought_label.setMinimumWidth(0)
            self.work_thought_label.setMaximumWidth(inner_text_w)
            max_lines = 6 if self._work_thought_expanded else 3
            max_thought_h = max(36, tfm.lineSpacing() * max_lines + 8)
            trect = tfm.boundingRect(0, 0, inner_text_w, 1000, Qt.TextFlag.TextWordWrap, thought)
            thought_h = min(max_thought_h, max(tfm.lineSpacing() + 4, trect.height() + 6))
            self.work_thought_label.setMinimumHeight(thought_h)
            self.work_thought_label.setMaximumHeight(max_thought_h)
        else:
            self.work_thought_label.setMinimumHeight(0)
            self.work_thought_label.setMaximumHeight(16777215)

        extra_gap = 6 if (has_text and has_thought) else 0
        steer_h = 34 if has_steer else 0
        steer_gap = 6 if (has_steer and (has_text or has_thought)) else 0
        body_gap = 6 if (has_text or has_thought or has_steer) else 0
        target_h = (
            margins.top()
            + margins.bottom()
            + 4
            + 28
            + body_gap
            + wrapped_h
            + extra_gap
            + thought_h
            + steer_gap
            + steer_h
            + 6
        )
        max_pill_h = (352 if self._work_thought_expanded else 284) if has_steer else (310 if self._work_thought_expanded else 240)
        return (target_w, max(48, min(max_pill_h, target_h)))

    def _fit_and_anchor_pill(self) -> None:
        self._apply_mode_geometry(qa=False)
        self._listen_page.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._qa_page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self._answer_scroll.setMinimumHeight(0)
        self._stack.setCurrentWidget(self._listen_page)
        target_w, target_h = self._compute_pill_size()
        self._root_layout.activate()
        self.resize(target_w, target_h)
        pos = self._target_position(self.width(), self.height())
        if pos is not None:
            self.move(pos)

    def set_top_center_mode(self, enabled: bool) -> None:
        """Toggle top-center Dynamic-Island placement vs anchoring beside the orb."""
        self._top_center_mode = bool(enabled)
        if self.isVisible():
            pos = self._target_position(self.width(), self.height())
            if pos is not None:
                self.move(pos)

    def set_audio_level(self, level: float) -> None:
        """Drive the 5-bar Listening pill waveform from normalized mic level (0.0–1.0)."""
        self._live_waveform.set_audio_level(level)

    def flush_stream(self) -> None:
        """Immediately flush any coalesced streamed tokens to the answer label."""
        self._stream_flush_timer.stop()
        if self._stream_dirty:
            self._stream_dirty = False
            self._render_answer(streaming=True, refit=True)

    def _on_stream_flush_timeout(self) -> None:
        if self._stream_dirty:
            self._stream_dirty = False
            self._render_answer(streaming=True, refit=True)
            self._stream_flush_timer.start()

    def _render_answer(self, *, streaming: bool, refit: bool = False) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dark = self._theme == GlassTheme.DARK
        code_bg = _SKYDIVE_WELL_DARK if dark else _SKYDIVE_WELL_LIGHT
        code_border = _SKYDIVE_WELL_DARK_RIM if dark else _SKYDIVE_WELL_LIGHT_RIM
        self.answer_label.setText(
            _format_prose_html(
                self._stream_buffer,
                pal.ink,
                _COBALT_FOCUS_HEX if dark else pal.cyan_ink,
                code_bg=code_bg,
                code_border=code_border,
                muted_color=pal.ink_3,
                ink_2=pal.ink_2,
                accent_border=_COBALT_HOVER_HEX,
                streaming=streaming,
            )
        )
        if refit and self._measure_qa_bounds() != self._last_fitted_size:
            self._fit_and_anchor()

    def _on_link_activated(self, url: str) -> None:
        cleaned = (url or "").strip()
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
            QDesktopServices.openUrl(QUrl(cleaned))

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        if self._stream_buffer or self._current_reply is not None:
            self._render_answer(streaming=False, refit=False)
        self._sync_dwm_backdrop()
        self.update()

    def set_reduced_motion(self, enabled: bool) -> None:
        self._reduced_motion = enabled
        self.mute_btn.set_reduced_motion(enabled)
        self._rec_dot.set_reduced_motion(enabled)
        self._live_waveform.set_reduced_motion(enabled)

    @property
    def capsule_mode(self) -> str:
        """Return active compact capsule mode ('listening', 'thinking', 'working', or 'work_done')."""
        return self._capsule_mode

    @property
    def assistant_mode(self) -> str:
        """Return active assistant mode ('buddy' or 'work')."""
        return self._assistant_mode

    def set_assistant_mode(self, mode: str) -> None:
        """Update Buddy / Work mode toggle state and accent tint without emitting."""
        normalized = "work" if str(mode or "").strip().lower() == "work" else "buddy"
        self._assistant_mode = normalized
        is_work = normalized == "work"
        self.mode_btn.blockSignals(True)
        self.mode_btn.setChecked(is_work)
        self.mode_btn.setText("Work" if is_work else "Buddy")
        self.mode_btn.blockSignals(False)
        self._refresh_styles()
        self.update()

    @property
    def live_mic_active(self) -> bool:
        """Return whether continuous live microphone mode is currently active."""
        return self._live_mic_active

    @property
    def steer_listening_active(self) -> bool:
        """Return whether live mid-task voice steering is currently active."""
        return self._steer_listening_active

    @property
    def steer_holding(self) -> bool:
        """Return whether the Work pill is currently holding for live steering speech."""
        return self._steer_holding

    def open_steer_input(self) -> None:
        """Reveal and focus the inline steering text bar without leaving Work/Thinking mode."""
        if self._capsule_mode not in ("working", "thinking"):
            return
        self._set_steer_input_open(True)

    def _set_steer_input_open(self, opened: bool, *, refit: bool = True) -> None:
        want = bool(opened) and self._capsule_mode in ("working", "thinking")
        changed = self._steer_input_open != want or self.steer_container.isVisible() != want
        self._steer_input_open = want
        self.steer_container.setVisible(want)
        if not want:
            self.steer_input.clearFocus()
        if changed:
            self._refresh_styles()
        if refit and self._stack.currentWidget() is self._listen_page and self.isVisible():
            self._fit_and_anchor_pill()
            self.update()
        if want:
            self.activateWindow()
            self.steer_input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _on_steer_btn_clicked(self) -> None:
        self._set_steer_input_open(not self._steer_input_open)

    def _on_steer_submit(self) -> None:
        text = self.steer_input.text().strip()
        if not text:
            return
        self.steer_input.clear()
        self._set_steer_input_open(False, refit=True)
        self.prompt_submitted.emit(text)

    def _apply_saved_work_step_display(self, pal) -> None:  # noqa: ANN001
        saved = self._saved_work_step_text
        self.transcript_label.setText(saved)
        self.transcript_label.setToolTip("")
        self.transcript_label.setStyleSheet(
            f"color: {pal.ink if saved else pal.ink_2}; background: transparent;"
        )
        self.transcript_label.setVisible(bool(saved))
        self.transcript_label.setWordWrap(len(saved) > 38)

    @property
    def steer_muted(self) -> bool:
        return self._steer_muted

    def _on_pill_mic_clicked(self) -> None:
        if self._live_mic_active:
            self.live_mic_toggled.emit()
        elif self._steer_listening_active or self._capsule_mode in ("working", "thinking"):
            self.steer_mic_toggled.emit()
        else:
            self.live_mic_toggled.emit()

    def set_steer_listening(
        self,
        active: bool,
        partial: str = "",
        holding: bool = False,
        *,
        muted: bool | None = None,
    ) -> None:
        """Update live voice-steering indicator and hold transcript on the Work/Thinking pill."""
        was_holding = self._steer_holding
        self._steer_listening_active = bool(active)
        if not self._steer_listening_active:
            self._steer_muted = False
        elif muted is not None:
            self._steer_muted = bool(muted)
        self._steer_holding = bool(active and holding and not self._steer_muted)
        self._steer_partial = " ".join((partial or "").split()) if self._steer_holding else ""
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_styles()

        if self._capsule_mode in ("working", "thinking"):
            if self._steer_holding:
                if self._steer_partial:
                    clipped = self._tail_clip_words(self._steer_partial, max_chars=180)
                    self.transcript_label.setText(f"“{clipped}”")
                    self.transcript_label.setToolTip(self._steer_partial)
                    self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
                else:
                    self.transcript_label.setText("Listening…")
                    self.transcript_label.setToolTip("")
                    self.transcript_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
                self.transcript_label.setVisible(True)
                self.transcript_label.setWordWrap(True)
            elif was_holding:
                self._apply_saved_work_step_display(pal)

            if self.isVisible() and self._stack.currentWidget() is self._listen_page:
                self._fit_and_anchor_pill()
                self._set_capsule_anim_active(True)
                self.update()
        elif self.isVisible():
            self.update()

    @property
    def work_thought_text(self) -> str:
        """Return currently displayed redacted live Work-mode thought text."""
        return self._work_thought_text

    @property
    def work_thought_expanded(self) -> bool:
        """Return whether the live Work-mode thought ticker is expanded."""
        return self._work_thought_expanded

    def set_work_thought_expanded(self, expanded: bool) -> None:
        """Toggle compact (1–3 line) vs expanded live Work-mode thought display."""
        self._work_thought_expanded = bool(expanded)
        self.thought_expand_btn.setText("▴" if self._work_thought_expanded else "▾")
        if self._work_thoughts:
            self._apply_work_thought_display()
            if self._stack.currentWidget() is self._listen_page and self._capsule_mode == "working":
                self._fit_and_anchor_pill()
                self.update()

    def _on_toggle_work_thought_expanded(self) -> None:
        self.set_work_thought_expanded(not self._work_thought_expanded)

    def clear_work_thought(self) -> None:
        """Clear and hide the live Work-mode thought ticker."""
        self._work_thoughts.clear()
        self._work_thought_text = ""
        self._work_thought_expanded = False
        self.work_thought_label.setText("")
        self.work_thought_label.setVisible(False)
        self.thought_expand_btn.setText("▾")
        self.thought_expand_btn.setVisible(False)

    def _apply_work_thought_display(self) -> None:
        max_lines = 5 if self._work_thought_expanded else 3
        max_chars = 480 if self._work_thought_expanded else 210
        joined = "\n".join(self._work_thoughts[-max_lines:])
        if len(joined) > max_chars:
            joined = joined[: max_chars - 1].rstrip() + "…"
        self._work_thought_text = joined
        self.work_thought_label.setText(joined)
        has_thought = bool(joined)
        self.work_thought_label.setVisible(has_thought)
        can_expand = has_thought and (
            len(self._work_thoughts) > 1 or len(" ".join(self._work_thoughts)) > 90
        )
        self.thought_expand_btn.setVisible(can_expand and self._capsule_mode == "working")
        self.thought_expand_btn.setText("▴" if self._work_thought_expanded else "▾")

    def set_work_thought(
        self,
        thought: str,
        action_label: str = "",
        *,
        anchor_center: QPoint | None = None,
        append: bool = False,
    ) -> None:
        """Show redacted live model thoughts + optional next action inside the floating Work pill.

        Strictly silent (zero TTS), non-focus-stealing, and click-through safe.
        """
        if anchor_center is not None:
            self._anchor_center = anchor_center
        safe_thought = " ".join(redact_secrets(str(thought or "")).split())
        safe_action = " ".join(redact_secrets(str(action_label or "")).split())
        if not safe_thought and not safe_action:
            self.clear_work_thought()
            if self.isVisible() and self._capsule_mode == "working":
                self._fit_and_anchor_pill()
                self.update()
            return

        self._capsule_mode = "working"
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_capsule_style(pal=pal)

        if safe_action:
            self._saved_work_step_text = safe_action
            if not self._steer_holding:
                self.transcript_label.setText(safe_action)
                self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
                self.transcript_label.setVisible(True)
                self.transcript_label.setWordWrap(len(safe_action) > 38)

        if safe_thought:
            if append:
                if not self._work_thoughts or self._work_thoughts[-1] != safe_thought:
                    self._work_thoughts.append(safe_thought)
                    if len(self._work_thoughts) > 5:
                        del self._work_thoughts[:-5]
            else:
                self._work_thoughts = [safe_thought]
            self._apply_work_thought_display()
        else:
            self.clear_work_thought()

        self._fit_and_anchor_pill()
        self._set_capsule_anim_active(True)
        self._reveal()
        self.update()

    def set_live_mic_active(self, active: bool) -> None:
        """Toggle glowing cobalt continuous-mic indicator on HUD and pill mic buttons."""
        self._live_mic_active = bool(active)
        tip = (
            "Continuous mic ON — click or say 'I'm done' to stop"
            if self._live_mic_active
            else "Talk to IMA (Voice)"
        )
        self.mic_btn.setToolTip(tip)
        self.pill_mic_btn.setToolTip("Continuous mic ON — click or say 'I'm done' to stop")
        self._refresh_styles()
        self.update()

    def set_muted(self, muted: bool) -> None:
        self.mute_btn.set_muted(muted)

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = pinned
        self.pin_btn.setChecked(pinned)
        self.pin_btn.setToolTip("Unpin note" if pinned else "Pin note to keep on screen")
        self._refresh_styles()

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._sync_dwm_backdrop()

    def hideEvent(self, event) -> None:  # noqa: ANN001
        self._set_capsule_anim_active(False)
        super().hideEvent(event)

    def _reveal(self) -> None:
        was_visible = self.isVisible()
        self._reveal_group.stop()
        target_pos = self.pos()
        if self._reduced_motion or was_visible:
            self.setWindowOpacity(1.0)
            self.show()
            return
        self.setWindowOpacity(0.0)
        offset_y = -8 if self._top_center_mode else 8
        start_pos = QPoint(target_pos.x(), target_pos.y() + offset_y)
        self.move(start_pos)
        self.show()
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._slide_anim.setStartValue(start_pos)
        self._slide_anim.setEndValue(target_pos)
        self._reveal_group.start()

    def _ideal_qa_width(self) -> int:
        if has_wide_markdown(self._stream_buffer):
            return 504
        if len(self._stream_buffer) > 200:
            return 476
        if self._actions_row_widget.isVisible() and self._code_chip.isVisible() and self.action_btn.isVisible():
            return 456
        if len(self._stream_buffer) > 90:
            return 432
        return 408

    def _measure_qa_bounds(self) -> tuple[int, int]:
        target_w = max(400, min(520, self._ideal_qa_width()))
        content_w = max(240, target_w - 2 * (self._shadow_inset() + 18) - 10)
        text_h = self.answer_label.heightForWidth(content_w)
        if text_h <= 0:
            text_h = self.answer_label.sizeHint().height()
        hint_h = min(self.MAX_ANSWER_SCROLL_HEIGHT, max(26, text_h + 8))
        return (target_w, hint_h)

    def _fit_and_anchor(self) -> None:
        self._apply_mode_geometry(qa=True)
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

        pos = self._target_position(self.width(), self.height())
        if pos is not None:
            self.move(pos)

    def is_chat_mode(self) -> bool:
        """Return True when the Q&A/chat composer view is currently visible."""
        return self.isVisible() and self._stack.currentWidget() is self._qa_page

    def open_chat(
        self,
        anchor_center: QPoint | None = None,
        *,
        greeting: str = "Hey! Type a message below or tap the mic to talk.",
    ) -> None:
        """Open HUD directly in focused text-chat mode."""
        self.clear_work_thought()
        self._steer_holding = False
        self._steer_partial = ""
        self._saved_work_step_text = ""
        self._set_steer_input_open(False, refit=False)
        self._set_capsule_anim_active(False)
        self.flush_stream()
        if anchor_center is not None:
            self._anchor_center = anchor_center
        self._stack.setCurrentWidget(self._qa_page)
        if not self._stream_buffer and self._current_reply is None:
            pal = get_palette(self._theme, self._reduce_transparency)
            dark = self._theme == GlassTheme.DARK
            self.answer_label.setText(
                _format_prose_html(
                    greeting,
                    pal.ink,
                    _COBALT_FOCUS_HEX if dark else pal.cyan_ink,
                    code_bg=_SKYDIVE_WELL_DARK if dark else _SKYDIVE_WELL_LIGHT,
                    code_border=_SKYDIVE_WELL_DARK_RIM if dark else _SKYDIVE_WELL_LIGHT_RIM,
                    muted_color=pal.ink_3,
                    ink_2=pal.ink_2,
                    accent_border=_COBALT_HOVER_HEX,
                    streaming=False,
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
        """Display the Skydive Dynamic-Island listening pill."""
        self.clear_work_thought()
        self._steer_holding = False
        self._steer_partial = ""
        self._saved_work_step_text = ""
        if self._steer_input_open or not self.steer_container.isHidden():
            self._steer_input_open = False
            self.steer_container.setVisible(False)
        already_listening = (
            self.isVisible()
            and self._capsule_mode == "listening"
            and self._stack.currentWidget() is self._listen_page
        )
        self._capsule_mode = "listening"
        pal = get_palette(self._theme, self._reduce_transparency)
        if anchor_center is not None:
            self._anchor_center = anchor_center

        clean = (transcript or "").strip()
        is_placeholder = not clean or clean.rstrip(".…").lower() == "listening"
        display_text = "Speak now…" if is_placeholder else self._tail_clip_words(clean, max_chars=220)
        text_color = pal.ink_3 if is_placeholder else pal.ink

        if not already_listening:
            self._refresh_capsule_style(pal=pal)

        placeholder_changed = self._transcript_is_placeholder != is_placeholder
        text_changed = self.transcript_label.text() != display_text
        if not already_listening or placeholder_changed:
            self._transcript_is_placeholder = is_placeholder
            self.transcript_label.setStyleSheet(f"color: {text_color}; background: transparent;")
        if not already_listening or text_changed:
            self.transcript_label.setText(display_text)
            self.transcript_label.setToolTip("" if is_placeholder else clean)
            self.transcript_label.setWordWrap(True)
        if not already_listening:
            self.transcript_label.setVisible(True)

        if already_listening:
            if text_changed or placeholder_changed:
                target_w, target_h = self._compute_pill_size()
                need_w = max(self.width(), target_w)
                need_h = max(self.height(), target_h) if not is_placeholder else target_h
                if need_w != self.width() or need_h != self.height():
                    self.resize(need_w, need_h)
                    pos = self._target_position(self.width(), self.height())
                    if pos is not None:
                        self.move(pos)
                self._root_layout.activate()
                self.update()
            return

        self._fit_and_anchor_pill()
        self._set_capsule_anim_active(True)
        self._reveal()
        self.update()

    def show_thinking(
        self,
        status: str = "Thinking…",
        *,
        detail: str = "",
        anchor_center: QPoint | None = None,
    ) -> None:
        """Display the compact Thinking/Transcribing pill clearly distinct from Listening."""
        self.clear_work_thought()
        self._capsule_mode = "thinking"
        self._set_steer_input_open(False, refit=False)
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_capsule_style(pal=pal)
        if anchor_center is not None:
            self._anchor_center = anchor_center
        clean_detail = " ".join((detail or "").split())
        clean_status = (status or "").strip()
        if clean_detail:
            trimmed = clean_detail if len(clean_detail) <= 84 else clean_detail[:81].rstrip() + "…"
            rendered = f"“{trimmed}”"
            self._saved_work_step_text = rendered
            if not self._steer_holding:
                self.transcript_label.setText(rendered)
                self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
                self.transcript_label.setVisible(True)
        elif clean_status and clean_status.rstrip(".…").lower() != "thinking":
            self._saved_work_step_text = clean_status
            if not self._steer_holding:
                self.transcript_label.setText(clean_status)
                self.transcript_label.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
                self.transcript_label.setVisible(True)
        else:
            self._saved_work_step_text = ""
            if not self._steer_holding:
                self.transcript_label.setText("")
                self.transcript_label.setVisible(False)
        self.transcript_label.setWordWrap(len(self.transcript_label.text()) > 38)
        self._fit_and_anchor_pill()
        self._set_capsule_anim_active(True)
        self._reveal()
        self.update()

    def show_work_step(
        self,
        step_text: str,
        *,
        done: bool = False,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Display a compact top-center Work-mode status pill without opening the Q&A card."""
        prev_mode = self._capsule_mode
        self._capsule_mode = "work_done" if done else "working"
        if done:
            self._steer_holding = False
            self._steer_partial = ""
            self._set_steer_input_open(False, refit=False)
        if done or prev_mode != "working":
            self.clear_work_thought()
        pal = get_palette(self._theme, self._reduce_transparency)
        self._refresh_capsule_style(pal=pal)
        if anchor_center is not None:
            self._anchor_center = anchor_center
        clean = " ".join((step_text or "").split())
        self._saved_work_step_text = "" if done else clean
        if done or not self._steer_holding:
            self.transcript_label.setText(clean)
            self.transcript_label.setStyleSheet(
                f"color: {pal.ink if clean else pal.ink_2}; background: transparent;"
            )
            self.transcript_label.setVisible(bool(clean))
            self.transcript_label.setWordWrap(len(clean) > 38)
        self._fit_and_anchor_pill()
        self._set_capsule_anim_active(not done)
        self._reveal()
        self.update()

    def show_reply(
        self,
        reply: AssistantReply,
        anchor_center: QPoint | None = None,
    ) -> None:
        """Populate the frosted glass Screen Q&A card and position it."""
        self.clear_work_thought()
        self._steer_holding = False
        self._steer_partial = ""
        self._saved_work_step_text = ""
        self._set_steer_input_open(False, refit=False)
        self._set_capsule_anim_active(False)
        self._stream_flush_timer.stop()
        self._stream_dirty = False
        self._last_fitted_size = (0, 0)
        if anchor_center is not None:
            self._anchor_center = anchor_center
        self._current_reply = reply
        self._stream_buffer = reply.text
        self._stack.setCurrentWidget(self._qa_page)
        self._render_answer(streaming=False, refit=False)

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
        """Append streamed VLM delta token with 36 ms burst coalescing."""
        self._set_capsule_anim_active(False)
        switched_from_capsule = self._stack.currentWidget() is not self._qa_page
        self._stack.setCurrentWidget(self._qa_page)
        if switched_from_capsule:
            self._apply_mode_geometry(qa=True)
        is_new_stream = not self._stream_buffer
        self._stream_buffer += delta
        self._stream_dirty = True
        if is_new_stream or switched_from_capsule or not self._stream_flush_timer.isActive():
            self._stream_dirty = False
            self._render_answer(streaming=True, refit=True)
            self._stream_flush_timer.start()

    def hide_animated(self) -> None:
        """Collapse HUD cleanly and flush any pending streamed tokens."""
        self.clear_work_thought()
        self._steer_holding = False
        self._steer_partial = ""
        self._saved_work_step_text = ""
        self._set_steer_input_open(False, refit=False)
        self._reveal_group.stop()
        self._set_capsule_anim_active(False)
        self._copy_reset_timer.stop()
        self.flush_stream()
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

    def _on_mode_clicked(self) -> None:
        next_mode = "work" if self._assistant_mode != "work" else "buddy"
        self.set_assistant_mode(next_mode)
        self.mode_toggled.emit(next_mode)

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

        dark = self._theme == GlassTheme.DARK
        well_bg = _SKYDIVE_WELL_DARK if dark else _SKYDIVE_WELL_LIGHT
        well_hover = _SKYDIVE_WELL_DARK_HOVER if dark else _SKYDIVE_WELL_LIGHT_HOVER
        well_rim = _SKYDIVE_WELL_DARK_RIM if dark else _SKYDIVE_WELL_LIGHT_RIM
        hairline = _SKYDIVE_HAIRLINE_DARK if dark else _SKYDIVE_HAIRLINE_LIGHT

        self.mute_btn.set_palette_colors(
            _COBALT_FOCUS_HEX if dark else _COBALT_HEX,
            QColor(pal.ink_3),
            QColor(well_bg),
            QColor(well_rim),
            QColor(well_hover),
            QColor(pal.coral_ink),
        )

        is_work = self._assistant_mode == "work"
        mode_bg = ("rgba(37, 99, 235, 0.24)" if dark else "rgba(37, 99, 235, 0.14)") if is_work else well_bg
        mode_fg = "#93C5FD" if (is_work and dark) else (_COBALT_HEX if is_work else pal.ink_2)
        mode_border = f"1px solid rgba(59, 130, 246, {0.62 if dark else 0.45})" if is_work else f"1px solid {well_rim}"
        mode_hover = ("rgba(37, 99, 235, 0.34)" if dark else "rgba(37, 99, 235, 0.20)") if is_work else well_hover
        self.mode_btn.setStyleSheet(
            f"QPushButton {{ background: {mode_bg}; color: {mode_fg}; border: {mode_border}; "
            f"border-radius: 14px; padding: 0px 11px; }}"
            f"QPushButton:hover {{ background: {mode_hover}; }}"
        )

        self._header_divider.setStyleSheet(f"background: {hairline}; border: none;")
        self._answer_scroll.setStyleSheet(scrollbar_qss(pal))
        self.answer_label.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.transcript_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.snippet_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")

        self._code_chip.setStyleSheet(
            f"#codeChip {{ background: {well_bg}; border: 1px solid {well_rim}; border-radius: 14px; }}"
        )

        self.followup_container.setStyleSheet(
            f"#followupBar {{ background: {well_bg}; border: 1px solid {well_rim}; border-radius: 18px; }}"
        )
        self.followup_input.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; color: {pal.ink}; padding: 5px 10px; font-size: 12px; }}"
        )
        if self._live_mic_active:
            self.mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, "#FFFFFF", size=14)))
            self.mic_btn.setStyleSheet(
                f"QPushButton {{ background: {_COBALT_HEX}; border: 1px solid {_COBALT_FOCUS_HEX}; border-radius: 15px; }}"
                "QPushButton:hover { background: #1D4ED8; }"
            )
        else:
            self.mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, pal.ink_2, size=14)))
            self.mic_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 15px; }"
                f"QPushButton:hover {{ background: {well_hover}; }}"
            )

        if self._steer_holding:
            self.pill_mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, "#FFFFFF", size=14)))
            self.pill_mic_btn.setToolTip("Listening for live steering…")
            self.pill_mic_btn.setStyleSheet(
                f"QPushButton {{ background: {_COBALT_HEX}; border: 1.5px solid {ELECTRIC_CYAN}; border-radius: 14px; }}"
                "QPushButton:hover { background: #1D4ED8; }"
            )
        elif self._live_mic_active:
            self.pill_mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, "#FFFFFF", size=14)))
            self.pill_mic_btn.setToolTip("Continuous mic ON — click or say 'I'm done' to stop")
            self.pill_mic_btn.setStyleSheet(
                f"QPushButton {{ background: {_COBALT_HEX}; border: 1px solid {_COBALT_FOCUS_HEX}; border-radius: 14px; }}"
                "QPushButton:hover { background: #1D4ED8; }"
            )
        elif self._steer_listening_active:
            if self._steer_muted:
                self.pill_mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, pal.ink_3, size=14)))
                self.pill_mic_btn.setToolTip("Live steering mic muted — click to unmute")
                self.pill_mic_btn.setStyleSheet(
                    f"QPushButton {{ background: transparent; border: 1px solid {well_rim}; border-radius: 14px; }}"
                    f"QPushButton:hover {{ background: {well_hover}; }}"
                )
            else:
                ear_icon_col = "#93C5FD" if dark else _COBALT_HEX
                ear_bg = "rgba(37, 99, 235, 0.22)" if dark else "rgba(37, 99, 235, 0.12)"
                ear_border = "rgba(96, 165, 250, 0.52)" if dark else "rgba(37, 99, 235, 0.38)"
                ear_hover = "rgba(37, 99, 235, 0.34)" if dark else "rgba(37, 99, 235, 0.20)"
                self.pill_mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, ear_icon_col, size=14)))
                self.pill_mic_btn.setToolTip("Live steering mic active — speak anytime or click to mute")
                self.pill_mic_btn.setStyleSheet(
                    f"QPushButton {{ background: {ear_bg}; border: 1px solid {ear_border}; border-radius: 14px; }}"
                    f"QPushButton:hover {{ background: {ear_hover}; }}"
                )
        else:
            self.pill_mic_btn.setIcon(QIcon(render_svg_icon(_ICON_MIC, pal.ink_2, size=14)))
            self.pill_mic_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 14px; }"
                f"QPushButton:hover {{ background: {well_hover}; }}"
            )

        if self._steer_input_open:
            steer_icon_col = "#93C5FD" if dark else _COBALT_HEX
            steer_bg = "rgba(37, 99, 235, 0.24)" if dark else "rgba(37, 99, 235, 0.12)"
            steer_border = "rgba(96, 165, 250, 0.55)" if dark else "rgba(37, 99, 235, 0.40)"
            self.steer_btn.setIcon(QIcon(render_svg_icon(_ICON_KEYBOARD, steer_icon_col, size=14)))
            self.steer_btn.setStyleSheet(
                f"QPushButton {{ background: {steer_bg}; border: 1px solid {steer_border}; border-radius: 14px; }}"
                f"QPushButton:hover {{ background: {well_hover}; }}"
            )
        else:
            self.steer_btn.setIcon(QIcon(render_svg_icon(_ICON_KEYBOARD, pal.ink_2, size=14)))
            self.steer_btn.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 14px; }"
                f"QPushButton:hover {{ background: {well_hover}; }}"
            )
        self.steer_container.setStyleSheet(
            f"#steerBar {{ background: {well_bg}; border: 1px solid {well_rim}; border-radius: 14px; }}"
        )
        self.steer_input.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; color: {pal.ink}; padding: 3px 8px; font-size: 12px; }}"
        )
        self.steer_send_btn.setIcon(QIcon(render_svg_icon(_ICON_RETURN, "#FFFFFF", size=13)))
        self.steer_send_btn.setStyleSheet(primary_btn_qss(pal, radius=13, padding="0px"))

        self.switch_to_chat_btn.setIcon(QIcon(render_svg_icon(_ICON_KEYBOARD, pal.ink_2, size=14)))
        self.switch_to_chat_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 14px; }"
            f"QPushButton:hover {{ background: {well_hover}; }}"
        )
        self.followup_send_btn.setIcon(QIcon(render_svg_icon(_ICON_RETURN, "#FFFFFF", size=14)))
        self.followup_send_btn.setStyleSheet(primary_btn_qss(pal, radius=15, padding="0px"))

        pin_icon_color = pal.gold_ink if self._pinned else pal.ink_3
        pin_bg = ("#272115" if dark else "#FEF3C7") if self._pinned else "transparent"
        pin_border = f"1px solid {SUNSHINE_GOLD}" if self._pinned else "none"
        pin_hover = ("#352C1B" if dark else "#FDE68A") if self._pinned else well_hover
        self.pin_btn.setIcon(QIcon(render_svg_icon(_ICON_PIN, pin_icon_color, size=14)))
        self.pin_btn.setStyleSheet(
            f"QPushButton {{ background: {pin_bg}; border: {pin_border}; border-radius: 14px; }}"
            f"QPushButton:hover {{ background: {pin_hover}; }}"
        )

        self.close_btn.setIcon(QIcon(render_svg_icon(_ICON_CLOSE, pal.ink_3, size=14)))
        self.close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 14px; }"
            f"QPushButton:hover {{ background: {well_hover}; }}"
        )

        self.copy_btn.setIcon(QIcon(render_svg_icon(_ICON_COPY, pal.ink_3, size=13)))
        self.copy_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 12px; }"
            f"QPushButton:hover {{ background: {well_hover}; }}"
        )

        self.action_btn.setIcon(QIcon(render_svg_icon(_ICON_ARROW, "#FFFFFF", size=13)))
        self.action_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.action_btn.setStyleSheet(primary_btn_qss(pal, radius=17, padding="6px 16px"))

    def _refresh_capsule_style(self, *, pal=None) -> None:
        if pal is None:
            pal = get_palette(self._theme, self._reduce_transparency)
        dark = self._theme == GlassTheme.DARK
        mode = self._capsule_mode
        thinking = mode == "thinking"
        working = mode == "working"
        work_done = mode == "work_done"

        if work_done:
            green_hex = "#34D399" if dark else "#059669"
            self._rec_dot.set_color("#10B981" if dark else "#059669")
            self._live_waveform.set_palette_colors("#10B981", green_hex)
            self._live_waveform.set_mode(thinking=True)
            pill_bg = "rgba(16, 185, 129, 0.16)" if dark else "rgba(5, 150, 105, 0.10)"
            pill_fg = green_hex
            pill_border = "rgba(52, 211, 153, 0.52)" if dark else "rgba(5, 150, 105, 0.42)"
            self.status_badge.setText("Done")
        elif (working or thinking) and self._steer_holding:
            self._rec_dot.set_color(ELECTRIC_CYAN)
            self._live_waveform.set_palette_colors(_COBALT_HEX, ELECTRIC_CYAN)
            self._live_waveform.set_mode(thinking=False)
            pill_bg = "rgba(37, 99, 235, 0.30)" if dark else "rgba(37, 99, 235, 0.14)"
            pill_fg = "#7DD3FC" if dark else "#1D4ED8"
            pill_border = "rgba(56, 189, 248, 0.68)" if dark else "rgba(37, 99, 235, 0.50)"
            self.status_badge.setText("Listening…")
        elif working:
            self._rec_dot.set_color(_COBALT_FOCUS_HEX if dark else _COBALT_HEX)
            self._live_waveform.set_palette_colors(_COBALT_HEX, _COBALT_FOCUS_HEX)
            self._live_waveform.set_mode(thinking=True)
            pill_bg = "rgba(37, 99, 235, 0.24)" if dark else "rgba(37, 99, 235, 0.12)"
            pill_fg = "#93C5FD" if dark else _COBALT_HEX
            pill_border = "rgba(96, 165, 250, 0.60)" if dark else "rgba(37, 99, 235, 0.45)"
            self.status_badge.setText("Working")
        elif thinking:
            self._rec_dot.set_color(ELECTRIC_CYAN)
            self._live_waveform.set_palette_colors(_COBALT_HEX, _COBALT_FOCUS_HEX)
            self._live_waveform.set_mode(thinking=True)
            pill_bg = "rgba(56, 189, 248, 0.15)" if dark else "rgba(2, 132, 199, 0.10)"
            pill_fg = "#7DD3FC" if dark else "#0284C7"
            pill_border = "rgba(56, 189, 248, 0.52)" if dark else "rgba(2, 132, 199, 0.42)"
            self.status_badge.setText("Thinking")
        else:
            is_work = self._assistant_mode == "work"
            self._rec_dot.set_color(_COBALT_FOCUS_HEX if is_work else CORAL_PUNCH)
            self._live_waveform.set_palette_colors(_COBALT_HEX, _COBALT_FOCUS_HEX)
            self._live_waveform.set_mode(thinking=False)
            pill_bg = "rgba(37, 99, 235, 0.22)" if dark else "rgba(37, 99, 235, 0.11)"
            pill_fg = "#93C5FD" if dark else "#1D4ED8"
            pill_border = "rgba(59, 130, 246, 0.56)" if dark else "rgba(37, 99, 235, 0.42)"
            self.status_badge.setText("Listening")

        self.status_badge.setStyleSheet(
            f"color: {pill_fg}; background: {pill_bg}; "
            f"border: 1px solid {pill_border}; border-radius: 11px; padding: 0px 9px;"
        )
        thought_fg = pal.ink_3 if dark else pal.ink_2
        thought_bg = "rgba(15, 23, 42, 0.36)" if dark else "rgba(15, 23, 42, 0.05)"
        thought_border = "rgba(96, 165, 250, 0.22)" if dark else "rgba(37, 99, 235, 0.16)"
        self.work_thought_label.setStyleSheet(
            f"color: {thought_fg}; background: {thought_bg}; "
            f"border-left: 2px solid {thought_border}; border-radius: 6px; padding: 3px 7px;"
        )
        self.thought_expand_btn.setStyleSheet(
            f"QPushButton {{ color: {pal.ink_3}; background: transparent; border: none; border-radius: 11px; }}"
            f"QPushButton:hover {{ color: {pal.ink}; background: {thought_bg}; }}"
        )
        mic_available = self._live_mic_active or self._steer_listening_active
        self.pill_mic_btn.setVisible(mic_available and mode in ("listening", "working", "thinking"))
        self.steer_btn.setVisible(mode in ("working", "thinking"))
        self.switch_to_chat_btn.setVisible(mode == "listening")
        if mode not in ("working", "thinking"):
            self._steer_input_open = False
            self.steer_container.setVisible(False)
        if mode != "working":
            self.thought_expand_btn.setVisible(False)

    def _resolve_skydive_fill(self, *, pill: bool) -> QColor:
        dark = self._theme == GlassTheme.DARK
        base_hex = (
            (_SKYDIVE_PILL_DARK if pill else _SKYDIVE_QA_DARK)
            if dark
            else (_SKYDIVE_PILL_LIGHT if pill else _SKYDIVE_QA_LIGHT)
        )
        col = QColor(base_hex)
        if self._reduce_transparency:
            col.setAlpha(255)
        elif self._native_dwm:
            col.setAlpha(192 if dark else 208)
        else:
            col.setAlpha(236 if (dark and pill) else (242 if dark else 244))
        return col

    def _resolve_glass_fill(self, pal) -> QColor:  # noqa: ANN001
        del pal
        return self._resolve_skydive_fill(pill=(self._stack.currentWidget() is self._listen_page))

    def _resolve_glass_border(self, pal) -> QColor:  # noqa: ANN001
        del pal
        dark = self._theme == GlassTheme.DARK
        col = QColor(_COBALT_HOVER_HEX if dark else _COBALT_HEX)
        col.setAlpha(165 if dark else 110)
        return col

    def _resolve_glass_specular(self, pal) -> QColor:  # noqa: ANN001
        dark = self._theme == GlassTheme.DARK
        fallback = QColor(147, 197, 253, 56 if dark else 190)
        raw = getattr(pal, "glass_specular", fallback)
        col = QColor(raw)
        if not self._reduce_transparency:
            col.setAlpha(max(col.alpha(), 48 if dark else 180))
        return col

    def _paint_cobalt_glow(
        self,
        painter: QPainter,
        panel_rect: QRectF,
        radius: float,
        glow_color: QColor,
        inset: float,
    ) -> None:
        if inset <= 0.0:
            return
        max_expand = min(inset - 0.5, 6.0)
        for step, alpha_val in ((max_expand, 18), (max_expand * 0.62, 34), (max_expand * 0.30, 58)):
            if step <= 0.2:
                continue
            gc = QColor(glow_color)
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

    def _paint_dynamic_island_pill(self, painter: QPainter, rect: QRectF, pal, inset: float) -> None:  # noqa: ANN001
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        panel_rect = rect.adjusted(inset, inset, -inset, -inset)
        radius = min(self.PILL_MAX_RADIUS, max(14.0, panel_rect.height() * 0.5))
        dark = self._theme == GlassTheme.DARK

        mode = self._capsule_mode
        if mode == "work_done":
            rim_hex = "#10B981"
            tint_hex = "#34D399" if dark else "#10B981"
        elif mode == "thinking":
            rim_hex = _COBALT_HOVER_HEX if dark else _COBALT_HEX
            tint_hex = ELECTRIC_CYAN
        else:
            rim_hex = _COBALT_HOVER_HEX if dark else _COBALT_HEX
            tint_hex = _COBALT_FOCUS_HEX if dark else _COBALT_HEX

        if inset > 0.0:
            for step, y_off, alpha_scale in (
                (7.0, 5.0, 0.10),
                (4.0, 3.0, 0.16),
                (2.0, 1.5, 0.24),
            ):
                sc = QColor(pal.shadow_color)
                sc.setAlpha(int(sc.alpha() * alpha_scale))
                sp = QPainterPath()
                sp.addRoundedRect(
                    panel_rect.adjusted(-step * 0.4, y_off, step * 0.4, y_off + step * 0.75),
                    radius + step * 0.4,
                    radius + step * 0.4,
                )
                painter.fillPath(sp, sc)
            if not self._reduce_transparency:
                self._paint_cobalt_glow(painter, panel_rect, radius, QColor(rim_hex), inset)

        pill_path = QPainterPath()
        pill_path.addRoundedRect(panel_rect, radius, radius)
        painter.fillPath(pill_path, self._resolve_skydive_fill(pill=True))

        painter.save()
        painter.setClipPath(pill_path)
        tint = QLinearGradient(panel_rect.left(), panel_rect.top(), panel_rect.right(), panel_rect.bottom())
        c_left = QColor(tint_hex)
        c_left.setAlpha(30 if dark else 14)
        c_mid = QColor(_COBALT_HEX)
        c_mid.setAlpha(14 if dark else 6)
        c_right = QColor(_COBALT_HEX)
        c_right.setAlpha(0)
        tint.setColorAt(0.0, c_left)
        tint.setColorAt(0.45, c_mid)
        tint.setColorAt(1.0, c_right)
        painter.fillRect(panel_rect, tint)

        spec_col = QColor(tint_hex if dark else "#FFFFFF")
        spec_col.setAlpha(56 if dark else 190)
        spec_grad = QLinearGradient(panel_rect.left(), panel_rect.top(), panel_rect.right(), panel_rect.top())
        s_edge = QColor(spec_col)
        s_edge.setAlpha(0)
        spec_grad.setColorAt(0.0, s_edge)
        spec_grad.setColorAt(0.24, spec_col)
        spec_grad.setColorAt(0.76, spec_col)
        spec_grad.setColorAt(1.0, s_edge)
        painter.fillRect(
            QRectF(
                panel_rect.left() + radius * 0.35,
                panel_rect.top() + 0.8,
                max(0.0, panel_rect.width() - radius * 0.7),
                1.0,
            ),
            spec_grad,
        )
        painter.restore()

        rim_col = QColor(rim_hex)
        rim_col.setAlpha(215 if dark else 175)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim_col, 1.5))
        painter.drawPath(pill_path)

        painter.restore()

    def _paint_skydive_qa_card(self, painter: QPainter, rect: QRectF, pal, inset: float) -> None:  # noqa: ANN001
        dark = self._theme == GlassTheme.DARK
        if self._native_dwm:
            painter.save()
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(rect, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            painter.fillRect(rect, self._resolve_skydive_fill(pill=False))
            top_accent = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
            c_edge = QColor(_COBALT_HEX)
            c_edge.setAlpha(45)
            c_mid = QColor(_COBALT_HOVER_HEX if dark else _COBALT_HEX)
            c_mid.setAlpha(220)
            top_accent.setColorAt(0.0, c_edge)
            top_accent.setColorAt(0.20, c_mid)
            top_accent.setColorAt(0.80, c_mid)
            top_accent.setColorAt(1.0, c_edge)
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), 1.5), top_accent)
            rim = QColor(_COBALT_HOVER_HEX if dark else _COBALT_HEX)
            rim.setAlpha(128 if dark else 88)
            painter.setPen(QPen(rim, 1.0))
            painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
            painter.restore()
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        panel_rect = rect.adjusted(inset, inset, -inset, -inset)
        radius = self.PANEL_RADIUS

        if inset > 0.0:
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
                self._paint_cobalt_glow(painter, panel_rect, radius, QColor(_COBALT_HEX), inset)

        card_path = QPainterPath()
        card_path.addRoundedRect(panel_rect, radius, radius)
        painter.fillPath(card_path, self._resolve_skydive_fill(pill=False))

        painter.save()
        painter.setClipPath(card_path)
        top_grad = QLinearGradient(panel_rect.left(), panel_rect.top(), panel_rect.right(), panel_rect.top())
        c_edge = QColor(_COBALT_HEX)
        c_edge.setAlpha(0)
        c_mid = QColor(_COBALT_FOCUS_HEX if dark else _COBALT_HOVER_HEX)
        c_mid.setAlpha(150 if dark else 110)
        top_grad.setColorAt(0.0, c_edge)
        top_grad.setColorAt(0.18, c_mid)
        top_grad.setColorAt(0.82, c_mid)
        top_grad.setColorAt(1.0, c_edge)
        painter.fillRect(QRectF(panel_rect.left(), panel_rect.top(), panel_rect.width(), 1.5), top_grad)
        painter.restore()

        rim = QColor(_COBALT_HOVER_HEX if dark else _COBALT_HEX)
        rim.setAlpha(156 if dark else 96)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim, 1.25))
        painter.drawPath(card_path)

        if dark:
            inner_path = QPainterPath()
            inner_path.addRoundedRect(
                panel_rect.adjusted(1.0, 1.0, -1.0, -1.0),
                max(1.0, radius - 1.0),
                max(1.0, radius - 1.0),
            )
            painter.setPen(QPen(QColor(255, 255, 255, 14), 1.0))
            painter.drawPath(inner_path)

        painter.restore()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        inset = float(self._shadow_inset())
        rect = QRectF(self.rect())

        if self._stack.currentWidget() is self._listen_page:
            self._paint_dynamic_island_pill(painter, rect, pal, inset)
        else:
            self._paint_skydive_qa_card(painter, rect, pal, inset)
        painter.end()
