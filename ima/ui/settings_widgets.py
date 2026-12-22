"""Reusable Skydive Obsidian & Light UI components for IMA SettingsDialog."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ima.models import GlassTheme
from ima.ui.mascot_assets import AGY_ACCENT, AGY_ACCENT_HOVER, render_svg_icon, ui_font

ACCENT_BLUE = AGY_ACCENT
ACCENT_BLUE_HOVER = AGY_ACCENT_HOVER
ACCENT_BLUE_PRESSED = "#1D4ED8"
LED_GREEN = "#22C55E"
AMBER_TONE = "#F59E0B"

ICON_BRAIN = (
    '<path d="M8 2.2a2.6 2.6 0 0 0-2.5 1.9A2.4 2.4 0 0 0 3.2 6.4a2.4 2.4 0 0 0 .9 1.9 '
    '2.5 2.5 0 0 0-.4 3.4 2.4 2.4 0 0 0 2.1 1.2A2.5 2.5 0 0 0 8 13.8m0-11.6a2.6 2.6 0 0 1 2.5 1.9 '
    '2.4 2.4 0 0 1 2.3 2.3 2.4 2.4 0 0 1-.9 1.9 2.5 2.5 0 0 1 .4 3.4 2.4 2.4 0 0 1-2.1 1.2 '
    '2.5 2.5 0 0 1-2.2.9M8 2.2v11.6"/>'
)
ICON_MIC = (
    '<rect x="5.5" y="2" width="5" height="7.5" rx="2.5"/>'
    '<path d="M3.2 7.8a4.8 4.8 0 0 0 9.6 0M8 12.6V14.4M5.6 14.4h4.8"/>'
)
ICON_SHIELD = (
    '<path d="M8 1.9 13 3.9v3.8c0 3.1-2.1 5.4-5 6.4-2.9-1-5-3.3-5-6.4V3.9L8 1.9Z"/>'
    '<path d="m5.8 8.1 1.5 1.5 3-3"/>'
)
ICON_SLIDERS = (
    '<path d="M2.5 4.2h11M2.5 8h11M2.5 11.8h11"/>'
    '<circle cx="5.5" cy="4.2" r="1.4" fill="currentColor" stroke="none"/>'
    '<circle cx="10.6" cy="8" r="1.4" fill="currentColor" stroke="none"/>'
    '<circle cx="6.8" cy="11.8" r="1.4" fill="currentColor" stroke="none"/>'
)
ICON_SPARK = (
    '<path d="M8 1.8 9.6 6.4 14.2 8 9.6 9.6 8 14.2 6.4 9.6 1.8 8 6.4 6.4 8 1.8Z"/>'
)
ICON_KEY = (
    '<circle cx="5.6" cy="9.8" r="2.8"/>'
    '<path d="m7.7 7.7 5.6-5.5M11.1 4.4l1.8 1.8M9.3 6.2l1.6 1.6"/>'
)
ICON_TERMINAL = (
    '<rect x="2" y="3" width="12" height="10" rx="2"/>'
    '<path d="m4.8 6.3 2.2 1.9-2.2 1.9M8.3 10.2h2.9"/>'
)
ICON_CLOUD = (
    '<path d="M4.5 12.2h7.4a2.6 2.6 0 0 0 .3-5.2A3.9 3.9 0 0 0 4.6 6a2.8 2.8 0 0 0-.1 6.2Z"/>'
)
ICON_AUTO = (
    '<path d="M8 2.2v2.2M8 11.6v2.2M2.2 8h2.2M11.6 8h2.2M4 4l1.5 1.5M10.5 10.5 12 12'
    'M12 4l-1.5 1.5M5.5 10.5 4 12"/>'
    '<circle cx="8" cy="8" r="2.3"/>'
)
ICON_LOCK = (
    '<rect x="3.4" y="7.2" width="9.2" height="6.4" rx="1.6"/>'
    '<path d="M5.4 7.2V5.3a2.6 2.6 0 0 1 5.2 0v1.9"/>'
)
ICON_BOLT = '<path d="M9.1 1.8 3.6 8.8h4L6.9 14.2l5.5-7h-4l.7-5.4Z"/>'


@dataclass(frozen=True, slots=True)
class SkydivePalette:
    """Crisp Skydive Obsidian dark & light color tokens for the Settings window."""

    dark: bool
    main_bg: str
    rail_bg: str
    surface: str
    surface_hover: str
    input_bg: str
    border: str
    input_rim: str
    ink: str
    ink_2: str
    ink_3: str
    accent: str
    accent_hover: str
    accent_soft: str
    accent_border: str
    status_connected_ink: str
    status_connected_bg: str
    status_offline_bg: str
    diag_bg: str
    diag_border: str
    diag_ink: str
    switch_off_bg: str
    switch_thumb: str
    scroll_handle: str
    scroll_hover: str


def get_skydive_palette(theme: GlassTheme) -> SkydivePalette:
    if theme == GlassTheme.LIGHT:
        return SkydivePalette(
            dark=False,
            main_bg="#FFFFFF",
            rail_bg="#F4F5F8",
            surface="#F4F5F8",
            surface_hover="#E9ECF2",
            input_bg="#E9ECF2",
            border="#E2E6EE",
            input_rim="#D2D8E3",
            ink="#0F172A",
            ink_2="#475569",
            ink_3="#64748B",
            accent=ACCENT_BLUE,
            accent_hover=ACCENT_BLUE_HOVER,
            accent_soft="rgba(37, 99, 235, 0.10)",
            accent_border="#2563EB",
            status_connected_ink="#0284C7",
            status_connected_bg="rgba(2, 132, 199, 0.10)",
            status_offline_bg="#E9ECF2",
            diag_bg="#FEF2F2",
            diag_border="#FECACA",
            diag_ink="#DC2626",
            switch_off_bg="#CBD5E1",
            switch_thumb="#FFFFFF",
            scroll_handle="#CBD5E1",
            scroll_hover="#94A3B8",
        )
    return SkydivePalette(
        dark=True,
        main_bg="#12151C",
        rail_bg="#0E1117",
        surface="#171B24",
        surface_hover="#1E2430",
        input_bg="#0D1016",
        border="#222836",
        input_rim="#262E3E",
        ink="#F1F5F9",
        ink_2="#B2BED0",
        ink_3="#7B879B",
        accent=ACCENT_BLUE,
        accent_hover=ACCENT_BLUE_HOVER,
        accent_soft="rgba(37, 99, 235, 0.18)",
        accent_border="#3B82F6",
        status_connected_ink="#38BDF8",
        status_connected_bg="rgba(56, 189, 248, 0.13)",
        status_offline_bg="#171B24",
        diag_bg="#261418",
        diag_border="#5C242C",
        diag_ink="#F87171",
        switch_off_bg="#293142",
        switch_thumb="#F8FAFC",
        scroll_handle="#2E3647",
        scroll_hover="#465066",
    )


class AutoHeightStackedWidget(QStackedWidget):
    """QStackedWidget whose sizeHint tracks the active page rather than the tallest hidden page."""

    def sizeHint(self) -> QSize:
        cur = self.currentWidget()
        if cur is not None:
            return cur.sizeHint()
        return super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        cur = self.currentWidget()
        if cur is not None:
            return cur.minimumSizeHint()
        return super().minimumSizeHint()

    def setCurrentIndex(self, index: int) -> None:
        super().setCurrentIndex(index)
        for i in range(self.count()):
            w = self.widget(i)
            if w is not None:
                if i == index:
                    w.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
                else:
                    w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.updateGeometry()


class StatusLedDot(QWidget):
    """Crisp 8px status LED dot for the rail connection card."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._connected = False
        self._offline_color = "#64748B"
        self.setFixedSize(12, 12)

    def set_state(self, connected: bool, offline_color: str = "#64748B") -> None:
        self._connected = connected
        self._offline_color = offline_color
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if self._connected:
            halo = QColor(LED_GREEN)
            halo.setAlpha(64)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(QPointF(cx, cy), 5.5, 5.5)
            painter.setBrush(QColor(LED_GREEN))
            painter.drawEllipse(QPointF(cx, cy), 3.3, 3.3)
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self._offline_color))
            painter.drawEllipse(QPointF(cx, cy), 3.0, 3.0)
        painter.end()


class NavRailButton(QPushButton):
    """Left-rail navigation button with SVG icon and active cobalt indicator bar."""

    def __init__(self, label: str, icon_svg: str, parent: QWidget | None = None) -> None:
        super().__init__(label.replace("&", "&&"), parent)
        self._icon_svg = icon_svg
        self._pal: SkydivePalette | None = None
        self.setCheckable(True)
        self.setMinimumHeight(38)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.setIconSize(QSize(15, 15))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def apply_palette(self, pal: SkydivePalette) -> None:
        self._pal = pal
        icon_col = pal.accent if self.isChecked() else pal.ink_3
        svg = self._icon_svg.replace("currentColor", icon_col)
        self.setIcon(QIcon(render_svg_icon(svg, icon_col, size=15)))
        if self.isChecked():
            bg = "rgba(37, 99, 235, 0.14)" if pal.dark else "rgba(37, 99, 235, 0.10)"
            fg = pal.ink
        else:
            bg = "transparent"
            fg = pal.ink_2
        self.setStyleSheet(
            "QPushButton {"
            f"  background: {bg}; color: {fg}; border: none; border-radius: 8px;"
            "  text-align: left; padding: 8px 12px 8px 14px;"
            "}"
            f"QPushButton:hover {{ background: {pal.surface_hover}; color: {pal.ink}; }}"
        )
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        super().paintEvent(event)
        if self.isChecked() and self._pal is not None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self._pal.accent))
            painter.drawRoundedRect(QRectF(2.0, 9.0, 3.0, self.height() - 18.0), 1.5, 1.5)
            painter.end()


class ProviderTile(QPushButton):
    """Compact visual selector tile for the 5 AI backend modes."""

    def __init__(
        self,
        mode_id: str,
        title: str,
        subtitle: str,
        icon_svg: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.mode_id = mode_id
        self._title = title
        self._subtitle = subtitle
        self._icon_svg = icon_svg
        self._pal: SkydivePalette | None = None
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(64)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{title} provider")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 8, 9, 8)
        lay.setSpacing(2)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(0)
        self._icon_lbl = QLabel(self)
        self._icon_lbl.setFixedSize(16, 16)
        self._icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top.addWidget(self._icon_lbl)
        top.addStretch(1)
        self._dot_lbl = QLabel("", self)
        self._dot_lbl.setFixedSize(6, 6)
        self._dot_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top.addWidget(self._dot_lbl, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(top)

        self._title_lbl = QLabel(title, self)
        self._title_lbl.setFont(ui_font(9, QFont.Weight.DemiBold))
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._title_lbl)

        self._sub_lbl = QLabel(subtitle, self)
        self._sub_lbl.setFont(ui_font(7, QFont.Weight.Normal))
        self._sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._sub_lbl)

    def apply_palette(self, pal: SkydivePalette) -> None:
        self._pal = pal
        checked = self.isChecked()
        icon_col = pal.accent if checked else pal.ink_3
        self._icon_lbl.setPixmap(render_svg_icon(self._icon_svg, icon_col, size=15))
        self._icon_lbl.setStyleSheet("background: transparent; border: none;")
        if checked:
            self._dot_lbl.setStyleSheet(
                f"background: {pal.accent}; border-radius: 3px; border: none;"
            )
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.accent_soft};"
                f"  border: 1.5px solid {pal.accent_border};"
                "  border-radius: 10px;"
                "}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        else:
            self._dot_lbl.setStyleSheet("background: transparent; border: none;")
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.surface};"
                f"  border: 1px solid {pal.border};"
                "  border-radius: 10px;"
                "}"
                f"QPushButton:hover {{ background: {pal.surface_hover}; border-color: {pal.input_rim}; }}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")


class VoiceEnginePill(QPushButton):
    """Selectable voice engine pill card for the 3x2 grid on Voice & Mic."""

    def __init__(
        self,
        provider_id: str,
        title: str,
        subtitle: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.provider_id = provider_id
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(52)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{title} voice engine")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(11, 7, 11, 7)
        lay.setSpacing(1)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        self._title_lbl = QLabel(title, self)
        self._title_lbl.setFont(ui_font(9, QFont.Weight.DemiBold))
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self._title_lbl)
        row.addStretch(1)
        self._dot_lbl = QLabel("", self)
        self._dot_lbl.setFixedSize(7, 7)
        self._dot_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self._dot_lbl)
        lay.addLayout(row)

        self._sub_lbl = QLabel(subtitle, self)
        self._sub_lbl.setFont(ui_font(8, QFont.Weight.Normal))
        self._sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._sub_lbl)

    def apply_palette(self, pal: SkydivePalette) -> None:
        checked = self.isChecked()
        if checked:
            self._dot_lbl.setStyleSheet(
                f"background: {pal.accent}; border-radius: 3px; border: none;"
            )
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.accent_soft};"
                f"  border: 1.5px solid {pal.accent_border};"
                "  border-radius: 10px;"
                "}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        else:
            self._dot_lbl.setStyleSheet("background: transparent; border: none;")
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.surface};"
                f"  border: 1px solid {pal.border};"
                "  border-radius: 10px;"
                "}"
                f"QPushButton:hover {{ background: {pal.surface_hover}; border-color: {pal.input_rim}; }}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")


class PresetChip(QPushButton):
    """Compact clickable preset chip for API Key (openai_compatible) mode."""

    def __init__(self, preset_id: str, label: str, parent: QWidget | None = None) -> None:
        super().__init__(label, parent)
        self.preset_id = preset_id
        self.setCheckable(True)
        self.setMinimumHeight(28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def apply_palette(self, pal: SkydivePalette) -> None:
        if self.isChecked():
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.accent}; color: #FFFFFF;"
                "  border: none; border-radius: 14px; padding: 4px 10px;"
                "}"
                f"QPushButton:hover {{ background: {pal.accent_hover}; }}"
            )
        else:
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.surface}; color: {pal.ink_2};"
                f"  border: 1px solid {pal.border}; border-radius: 14px; padding: 4px 10px;"
                "}"
                f"QPushButton:hover {{ background: {pal.surface_hover}; color: {pal.ink}; }}"
            )


class SecurityTierCard(QPushButton):
    """Visual selectable card for Strict / Balanced / Turbo security tiers."""

    def __init__(
        self,
        tier_id: str,
        title: str,
        subtitle: str,
        icon_svg: str,
        accent_tint: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.tier_id = tier_id
        self._icon_svg = icon_svg
        self._accent_tint = accent_tint
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(78)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{title} security tier")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        self._icon_lbl = QLabel(self)
        self._icon_lbl.setFixedSize(18, 18)
        self._icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top.addWidget(self._icon_lbl)
        top.addStretch(1)
        self._dot_lbl = QLabel("", self)
        self._dot_lbl.setFixedSize(7, 7)
        self._dot_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top.addWidget(self._dot_lbl)
        lay.addLayout(top)

        self._title_lbl = QLabel(title, self)
        self._title_lbl.setFont(ui_font(10, QFont.Weight.DemiBold))
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._title_lbl)

        self._sub_lbl = QLabel(subtitle, self)
        self._sub_lbl.setFont(ui_font(8, QFont.Weight.Normal))
        self._sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._sub_lbl)

    def apply_palette(self, pal: SkydivePalette) -> None:
        checked = self.isChecked()
        icon_col = self._accent_tint if checked else pal.ink_3
        self._icon_lbl.setPixmap(render_svg_icon(self._icon_svg, icon_col, size=16))
        self._icon_lbl.setStyleSheet("background: transparent; border: none;")
        if checked:
            self._dot_lbl.setStyleSheet(
                f"background: {pal.accent}; border-radius: 3px; border: none;"
            )
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.accent_soft};"
                f"  border: 1.5px solid {pal.accent_border};"
                "  border-radius: 10px;"
                "}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        else:
            self._dot_lbl.setStyleSheet("background: transparent; border: none;")
            self.setStyleSheet(
                "QPushButton {"
                f"  background: {pal.surface};"
                f"  border: 1px solid {pal.border};"
                "  border-radius: 10px;"
                "}"
                f"QPushButton:hover {{ background: {pal.surface_hover}; border-color: {pal.input_rim}; }}"
            )
            self._title_lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            self._sub_lbl.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")


class SkydiveSwitch(QCheckBox):
    """Crisp pill toggle switch that retains full QCheckBox API and signals."""

    _TRACK_W = 36
    _TRACK_H = 20

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._pal: SkydivePalette | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(9, QFont.Weight.Medium))
        self.setMinimumHeight(28)

    def apply_palette(self, pal: SkydivePalette) -> None:
        self._pal = pal
        self.update()

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self.text()) if self.text() else 0
        extra = 12 if text_w else 0
        return QSize(self._TRACK_W + extra + text_w, max(26, self._TRACK_H + 6))

    def hitButton(self, pos) -> bool:  # noqa: ANN001
        return self.rect().contains(pos)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = self._pal
        on_color = QColor(pal.accent if pal else ACCENT_BLUE)
        off_color = QColor(pal.switch_off_bg if pal else "#293142")
        thumb_color = QColor(pal.switch_thumb if pal else "#FFFFFF")
        text_color = QColor(pal.ink if pal else "#F1F5F9")

        track_y = (self.height() - self._TRACK_H) / 2.0
        track_rect = QRectF(0.0, track_y, float(self._TRACK_W), float(self._TRACK_H))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(on_color if self.isChecked() else off_color)
        painter.drawRoundedRect(track_rect, self._TRACK_H / 2.0, self._TRACK_H / 2.0)

        thumb_d = self._TRACK_H - 4.0
        thumb_x = (
            track_rect.right() - thumb_d - 2.0
            if self.isChecked()
            else track_rect.left() + 2.0
        )
        painter.setBrush(thumb_color)
        painter.drawEllipse(QRectF(thumb_x, track_y + 2.0, thumb_d, thumb_d))

        if self.text():
            painter.setPen(text_color)
            painter.setFont(self.font())
            text_rect = QRectF(
                float(self._TRACK_W) + 12.0,
                0.0,
                max(0.0, float(self.width()) - float(self._TRACK_W) - 12.0),
                float(self.height()),
            )
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self.text(),
            )
        painter.end()


def make_switch_card_row(
    parent: QWidget,
    switch: SkydiveSwitch,
    description: str,
) -> tuple[QFrame, QLabel]:
    """Wrap a SkydiveSwitch in a clean bordered card row with secondary description."""
    card = QFrame(parent)
    lay = QHBoxLayout(card)
    lay.setContentsMargins(14, 10, 14, 10)
    lay.setSpacing(12)

    text_col = QVBoxLayout()
    text_col.setContentsMargins(0, 0, 0, 0)
    text_col.setSpacing(1)
    text_col.addWidget(switch)
    desc_lbl = QLabel(description, card)
    desc_lbl.setWordWrap(True)
    desc_lbl.setFont(ui_font(8, QFont.Weight.Normal))
    desc_lbl.setContentsMargins(48, 0, 0, 0)
    text_col.addWidget(desc_lbl)
    lay.addLayout(text_col, 1)
    return card, desc_lbl


def paint_skydive_window(
    painter: QPainter,
    rect: QRectF,
    pal: SkydivePalette,
    *,
    rail_width: float,
    radius: float,
    shadow_inset: float,
    native_dwm: bool = False,
) -> None:
    """Paint crisp rounded two-pane Skydive Obsidian/Light frame with left rail seam."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if native_dwm:
        panel_rect = rect
    else:
        # Soft outer shadow rings
        for step, alpha in ((3.0, 22), (2.0, 34), (1.0, 48)):
            if shadow_inset <= 0:
                break
            s_rect = rect.adjusted(
                shadow_inset - step,
                shadow_inset - step + 2.0,
                -(shadow_inset - step),
                -(shadow_inset - step - 2.0),
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, alpha if pal.dark else alpha // 2))
            painter.drawRoundedRect(s_rect, radius + step * 0.6, radius + step * 0.6)
        panel_rect = rect.adjusted(shadow_inset, shadow_inset, -shadow_inset, -shadow_inset)

    clip_path = QPainterPath()
    if radius > 0.0:
        clip_path.addRoundedRect(panel_rect, radius, radius)
    else:
        clip_path.addRect(panel_rect)

    painter.save()
    painter.setClipPath(clip_path)

    # Main pane fill
    painter.fillRect(panel_rect, QColor(pal.main_bg))

    # Left rail fill
    rail_rect = QRectF(panel_rect.left(), panel_rect.top(), rail_width, panel_rect.height())
    painter.fillRect(rail_rect, QColor(pal.rail_bg))

    # Crisp vertical seam between rail and main pane
    seam_x = panel_rect.left() + rail_width
    painter.setPen(QPen(QColor(pal.border), 1.0))
    painter.drawLine(QPointF(seam_x, panel_rect.top()), QPointF(seam_x, panel_rect.bottom()))

    painter.restore()

    if radius > 0.0:
        border_col = QColor("#283041" if pal.dark else "#D6DCE6")
        painter.setPen(QPen(border_col, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(panel_rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
