"""System tray controller, Dark/Light Liquid Glass toggle, Colab Connect dialog, and CCU timer."""

from __future__ import annotations

from PySide6.QtCore import QObject, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QFont, QIcon, QPainter
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ima.config import ImaSettings
from ima.models import GlassTheme, MascotExpression
from ima.ui.mascot_assets import (
    MASCOT_PURPLE,
    detect_windows_accessibility,
    get_palette,
    paint_liquid_glass_panel,
    render_mascot_pixmap,
)


class SettingsDialog(QDialog):
    """Liquid Glass Colab Pro Gateway Connect, Dark/Light theme, and CCU uptime dialog."""

    gateway_updated = Signal(str, str)
    theme_changed = Signal(object)  # GlassTheme

    SHADOW_INSET = 10
    PANEL_RADIUS = 20.0

    def __init__(
        self,
        settings: ImaSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._theme = settings.glass_theme
        _, reduce_transparency = detect_windows_accessibility()
        self._reduce_transparency = reduce_transparency

        self.setWindowTitle("IMA · Colab Pro Gateway & Glass Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 20,
            self.SHADOW_INSET + 18,
            self.SHADOW_INSET + 20,
            self.SHADOW_INSET + 18,
        )
        root.setSpacing(12)

        head = QHBoxLayout()
        self.heading_label = QLabel("Colab Pro Gateway", self)
        self.heading_label.setFont(QFont("Segoe UI Variable", 12, QFont.Weight.Bold))
        head.addWidget(self.heading_label)
        head.addStretch(1)

        self.status_label = QLabel("Offline", self)
        self.status_label.setFont(QFont("Segoe UI Variable", 9, QFont.Weight.DemiBold))
        head.addWidget(self.status_label)
        root.addLayout(head)

        self.ccu_label = QLabel("Session Uptime: 00:00", self)
        self.ccu_label.setFont(QFont("Cascadia Code", 9))
        root.addWidget(self.ccu_label)

        self.url_input = QLineEdit(settings.gateway_url, self)
        self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
        root.addWidget(self.url_input)

        self.token_input = QLineEdit(settings.gateway_token, self)
        self.token_input.setPlaceholderText("256-bit Bearer Token")
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        root.addWidget(self.token_input)

        # Dark / Light Glass segmented toggle
        theme_row = QHBoxLayout()
        theme_row.setSpacing(8)
        self.theme_hint = QLabel("Liquid Glass Material", self)
        theme_row.addWidget(self.theme_hint)
        theme_row.addStretch(1)

        self.dark_btn = QPushButton("Dark", self)
        self.dark_btn.setCheckable(True)
        self.dark_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dark_btn.clicked.connect(lambda: self._select_theme(GlassTheme.DARK))

        self.light_btn = QPushButton("Light", self)
        self.light_btn.setCheckable(True)
        self.light_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.light_btn.clicked.connect(lambda: self._select_theme(GlassTheme.LIGHT))

        theme_row.addWidget(self.dark_btn)
        theme_row.addWidget(self.light_btn)
        root.addLayout(theme_row)

        # Save / Close buttons
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.close_btn = QPushButton("Close", self)
        self.close_btn.setMinimumHeight(34)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        actions.addWidget(self.close_btn, 1)

        self.save_btn = QPushButton("Connect & Save", self)
        self.save_btn.setMinimumHeight(34)
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self._on_save)
        actions.addWidget(self.save_btn, 1)
        root.addLayout(actions)

        self._refresh_styles()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self.update()

    def set_connected(self, connected: bool, gpu_name: str = "") -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        if connected:
            label = f"Connected · {gpu_name}" if gpu_name else "Connected"
            self.status_label.setText(label)
            self.status_label.setStyleSheet(f"color: {pal.cyan_ink}; background: transparent;")
        else:
            self.status_label.setText("Offline")
            self.status_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")

    def update_uptime(self, seconds: int) -> None:
        mins, _ = divmod(max(0, seconds), 60)
        hours, mins = divmod(mins, 60)
        self.ccu_label.setText(f"Session Uptime: {hours:02d}:{mins:02d}")

    def _select_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self.theme_changed.emit(theme)
        self.update()

    def _on_save(self) -> None:
        url = self.url_input.text().strip()
        token = self.token_input.text().strip()
        self.gateway_updated.emit(url, token)
        self.hide()

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        self.heading_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.ccu_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.theme_hint.setStyleSheet(f"color: {pal.ink_2}; font-size: 12px; background: transparent;")
        self.status_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")

        input_css = (
            f"QLineEdit {{ background: {pal.well_bg}; color: {pal.ink}; "
            f"border: 1px solid {pal.well_rim}; border-radius: 10px; padding: 7px 10px; font-size: 12px; }}"
        )
        self.url_input.setStyleSheet(input_css)
        self.token_input.setStyleSheet(input_css)

        self.dark_btn.setChecked(self._theme == GlassTheme.DARK)
        self.light_btn.setChecked(self._theme == GlassTheme.LIGHT)
        for btn in (self.dark_btn, self.light_btn):
            active = btn.isChecked()
            bg = MASCOT_PURPLE if active else pal.well_bg
            fg = "#FFFFFF" if active else pal.ink_2
            btn.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {pal.well_rim}; "
                "border-radius: 8px; padding: 4px 12px; font-size: 11px; font-weight: 600; }}"
            )

        self.save_btn.setStyleSheet(
            f"QPushButton {{ background: {MASCOT_PURPLE}; color: #FFFFFF; border: none; "
            "border-radius: 12px; font-weight: 600; font-size: 12px; }}"
            "QPushButton:hover { background: #9A52FA; }"
        )
        self.close_btn.setStyleSheet(
            f"QPushButton {{ background: {pal.well_bg}; color: {pal.ink_2}; "
            f"border: 1px solid {pal.well_rim}; border-radius: 12px; font-size: 12px; }}"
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


class TrayController(QObject):
    """System tray icon, menu actions, Dark/Light glass toggle, and CCU uptime tracker."""

    theme_changed = Signal(object)  # GlassTheme
    gateway_updated = Signal(str, str)
    privacy_shield_toggled = Signal(bool)
    history_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        settings: ImaSettings | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings or ImaSettings()
        self._theme = self._settings.glass_theme
        self._dialog = SettingsDialog(self._settings)
        self._dialog.gateway_updated.connect(self.gateway_updated.emit)
        self._dialog.theme_changed.connect(self.set_theme)

        self._tray: QSystemTrayIcon | None = None
        self._uptime_action: QAction | None = None
        self._theme_action: QAction | None = None
        self._privacy_action: QAction | None = None

        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = QIcon(render_mascot_pixmap(MascotExpression.NEUTRAL, size=32))
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip("IMA · Liquid Glass Companion")
            self._menu = QMenu()

            self._uptime_action = self._menu.addAction("Colab Session: Offline (00:00)")
            self._uptime_action.setEnabled(False)
            self._menu.addSeparator()

            connect_act = self._menu.addAction("Connect Colab / Settings…")
            connect_act.triggered.connect(self.open_settings_dialog)

            history_act = self._menu.addAction("History & Pinned Screens")
            history_act.triggered.connect(self.history_requested.emit)

            self._theme_action = self._menu.addAction("Switch to Light Glass")
            self._theme_action.triggered.connect(self.toggle_theme)

            self._privacy_action = self._menu.addAction("Privacy Shield")
            self._privacy_action.setCheckable(True)
            self._privacy_action.toggled.connect(self.privacy_shield_toggled.emit)

            self._menu.addSeparator()
            quit_act = self._menu.addAction("Quit IMA")
            quit_act.triggered.connect(self.quit_requested.emit)

            self._tray.setContextMenu(self._menu)
            self._tray.activated.connect(self._on_tray_activated)

    @property
    def settings_dialog(self) -> SettingsDialog:
        return self._dialog

    def show(self) -> None:
        if self._tray is not None:
            self._tray.show()

    def hide(self) -> None:
        if self._tray is not None:
            self._tray.hide()

    def set_theme(self, theme: GlassTheme) -> None:
        if theme == self._theme:
            return
        self._theme = theme
        self._dialog.set_theme(theme)
        if self._theme_action is not None:
            self._theme_action.setText(
                "Switch to Dark Glass" if theme == GlassTheme.LIGHT else "Switch to Light Glass"
            )
        self.theme_changed.emit(theme)

    def toggle_theme(self) -> None:
        next_theme = (
            GlassTheme.LIGHT if self._theme == GlassTheme.DARK else GlassTheme.DARK
        )
        self.set_theme(next_theme)

    def set_connected(self, connected: bool, gpu_name: str = "") -> None:
        self._dialog.set_connected(connected, gpu_name)
        if self._uptime_action is not None and not connected:
            self._uptime_action.setText("Colab Session: Offline (00:00)")

    def update_uptime(self, seconds: int) -> None:
        self._dialog.update_uptime(seconds)
        if self._uptime_action is not None:
            mins, _ = divmod(max(0, seconds), 60)
            hours, mins = divmod(mins, 60)
            self._uptime_action.setText(f"Colab Session: {hours:02d}:{mins:02d}")

    def show_ccu_warning(self, idle_minutes: int = 20) -> None:
        if self._tray is not None:
            self._tray.showMessage(
                "IMA · Colab CCU Reminder",
                f"Idle for {idle_minutes} min — disconnect Colab runtime when done to save Compute Units.",
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )

    def open_settings_dialog(self) -> SettingsDialog:
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
        return self._dialog

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_settings_dialog()
