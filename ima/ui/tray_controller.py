"""System tray controller, theme toggle, security tier menu, and CCU uptime tracker."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QActionGroup, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ima.config import (
    ImaSettings,
    is_windows_autostart_enabled,
    normalize_security_tier,
)
from ima.models import GlassTheme, MascotExpression
from ima.ui.mascot_assets import MASCOT_PURPLE, get_palette, render_mascot_pixmap
from ima.ui.settings_dialog import SettingsDialog

class TrayController(QObject):
    """System tray icon, menu actions, Dark/Light studio theme toggle, and CCU uptime tracker."""

    theme_changed = Signal(object)  # GlassTheme
    mode_toggle_requested = Signal(str)
    security_tier_changed = Signal(str)
    chat_requested = Signal()
    voice_requested = Signal()
    gateway_updated = Signal(str, str)
    settings_updated = Signal()
    sync_now_requested = Signal()
    colab_launch_requested = Signal()
    voice_preview_requested = Signal(str, str)
    privacy_shield_toggled = Signal(bool)
    autostart_toggled = Signal(bool)
    new_session_requested = Signal()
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
        self._assistant_mode: str = (
            "work"
            if str(getattr(self._settings, "assistant_mode", "buddy") or "buddy").strip().lower() == "work"
            else "buddy"
        )
        self._security_tier: str = normalize_security_tier(
            getattr(self._settings, "security_tier", "balanced")
        )
        self._dialog = SettingsDialog(self._settings)
        self._dialog.gateway_updated.connect(self.gateway_updated.emit)
        self._dialog.settings_updated.connect(self.settings_updated.emit)
        self._dialog.sync_now_requested.connect(self.sync_now_requested.emit)
        self._dialog.theme_changed.connect(self.set_theme)
        self._dialog.colab_launch_requested.connect(self.colab_launch_requested.emit)
        self._dialog.voice_preview_requested.connect(self.voice_preview_requested.emit)

        self._tray: QSystemTrayIcon | None = None
        self._menu: QMenu | None = None
        self._uptime_action: QAction | None = None
        self._hotkey_action: QAction | None = None
        self._theme_action: QAction | None = None
        self._mode_action: QAction | None = None
        self._security_tier_menu: QMenu | None = None
        self._security_tier_group: QActionGroup | None = None
        self._security_tier_actions: dict[str, QAction] = {}
        self._launch_colab_action: QAction | None = None
        self._privacy_action: QAction | None = None
        self._autostart_action: QAction | None = None

        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = QIcon(render_mascot_pixmap(MascotExpression.NEUTRAL, size=32))
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip("IMA · Voice Desktop Operator")
            self._menu = QMenu()

            self._uptime_action = self._menu.addAction(self._offline_status_label())
            self._uptime_action.setEnabled(False)
            self._hotkey_action = self._menu.addAction("Hotkeys: —")
            self._hotkey_action.setEnabled(False)
            self._menu.addSeparator()

            chat_act = self._menu.addAction("Chat with IMA")
            chat_act.triggered.connect(self.chat_requested.emit)

            voice_act = self._menu.addAction("Talk to IMA (Voice)")
            voice_act.triggered.connect(self.voice_requested.emit)

            mode_label = (
                "Switch to Buddy Mode" if self._assistant_mode == "work" else "Switch to Work Mode"
            )
            self._mode_action = self._menu.addAction(mode_label)
            self._mode_action.triggered.connect(self._on_mode_action_triggered)

            self._security_tier_menu = self._menu.addMenu("Security Tier")
            self._security_tier_group = QActionGroup(self)
            self._security_tier_group.setExclusive(True)
            for tier_label, tier_id in (
                ("Strict", "strict"),
                ("Balanced", "balanced"),
                ("Turbo", "turbo"),
            ):
                tier_act = self._security_tier_menu.addAction(tier_label)
                tier_act.setCheckable(True)
                tier_act.setData(tier_id)
                tier_act.setChecked(tier_id == self._security_tier)
                tier_act.triggered.connect(
                    lambda _checked=False, t=tier_id: self._on_security_tier_triggered(t)
                )
                self._security_tier_group.addAction(tier_act)
                self._security_tier_actions[tier_id] = tier_act
            self._menu.addSeparator()

            connect_act = self._menu.addAction("Settings…")
            connect_act.triggered.connect(self.open_settings_dialog)

            launch_act = self._menu.addAction("Launch Colab Notebook")
            launch_act.triggered.connect(self.colab_launch_requested.emit)
            launch_act.setVisible(self._is_colab_mode())
            self._launch_colab_action = launch_act

            history_act = self._menu.addAction("History & Pinned Screens")
            history_act.triggered.connect(self.history_requested.emit)

            new_chat_act = self._menu.addAction("New Chat Session")
            new_chat_act.triggered.connect(self.new_session_requested.emit)

            theme_label = (
                "Switch to Dark Theme" if self._theme == GlassTheme.LIGHT else "Switch to Light Theme"
            )
            self._theme_action = self._menu.addAction(theme_label)
            self._theme_action.triggered.connect(self.toggle_theme)

            self._privacy_action = self._menu.addAction("Privacy Shield")
            self._privacy_action.setCheckable(True)
            self._privacy_action.toggled.connect(self.privacy_shield_toggled.emit)

            self._autostart_action = self._menu.addAction("Start IMA with Windows")
            self._autostart_action.setCheckable(True)
            self._autostart_action.setChecked(is_windows_autostart_enabled())
            self._autostart_action.toggled.connect(self.autostart_toggled.emit)

            self._menu.addSeparator()
            quit_act = self._menu.addAction("Quit IMA")
            quit_act.triggered.connect(self.quit_requested.emit)

            self._apply_menu_style()
            self._tray.setContextMenu(self._menu)
            self._tray.activated.connect(self._on_tray_activated)

    def _apply_menu_style(self) -> None:
        if self._menu is None:
            return
        pal = get_palette(self._theme)
        menu_css = (
            f"QMenu {{ background: {pal.card_bg.name()}; color: {pal.ink}; "
            f"border: 1px solid {pal.card_border.name()}; border-radius: 10px; padding: 6px; }}"
            f"QMenu::item {{ padding: 6px 14px; border-radius: 6px; }}"
            f"QMenu::item:selected {{ background: {MASCOT_PURPLE}; color: #FFFFFF; }}"
            f"QMenu::item:disabled {{ color: {pal.ink_3}; }}"
            f"QMenu::separator {{ height: 1px; background: {pal.hairline}; margin: 4px 8px; }}"
        )
        self._menu.setStyleSheet(menu_css)
        if self._security_tier_menu is not None:
            self._security_tier_menu.setStyleSheet(menu_css)

    @property
    def settings_dialog(self) -> SettingsDialog:
        return self._dialog

    def show(self) -> None:
        if self._tray is not None:
            self._tray.show()

    def hide(self) -> None:
        if self._tray is not None:
            self._tray.hide()

    def set_privacy_shield(self, enabled: bool) -> None:
        if self._privacy_action is not None:
            self._privacy_action.blockSignals(True)
            self._privacy_action.setChecked(bool(enabled))
            self._privacy_action.blockSignals(False)

    def set_assistant_mode(self, mode: str) -> None:
        """Sync tray mode label ('buddy' or 'work') without emitting."""
        normalized = "work" if str(mode or "").strip().lower() == "work" else "buddy"
        self._assistant_mode = normalized
        if self._mode_action is not None:
            self._mode_action.setText(
                "Switch to Buddy Mode" if normalized == "work" else "Switch to Work Mode"
            )

    def _on_mode_action_triggered(self) -> None:
        next_mode = "buddy" if self._assistant_mode == "work" else "work"
        self.set_assistant_mode(next_mode)
        self.mode_toggle_requested.emit(next_mode)

    def set_security_tier(self, tier: str) -> None:
        """Sync tray Security Tier submenu checkmark without emitting."""
        normalized = normalize_security_tier(tier)
        self._security_tier = normalized
        for tier_id, act in self._security_tier_actions.items():
            act.blockSignals(True)
            act.setChecked(tier_id == normalized)
            act.blockSignals(False)

    def _on_security_tier_triggered(self, tier: str) -> None:
        normalized = normalize_security_tier(tier)
        self.set_security_tier(normalized)
        self.security_tier_changed.emit(normalized)

    def set_autostart_checked(self, enabled: bool) -> None:
        if self._autostart_action is not None:
            self._autostart_action.blockSignals(True)
            self._autostart_action.setChecked(bool(enabled))
            self._autostart_action.blockSignals(False)

    def _is_colab_mode(self) -> bool:
        try:
            return self._settings.effective_backend_mode() == "colab"
        except Exception:
            return False

    def _offline_status_label(self) -> str:
        return "Colab Session: Offline (00:00)" if self._is_colab_mode() else "AI Backend: Offline"

    def show_connected_toast(self, gpu_name: str = "") -> None:
        if self._tray is not None:
            fallback = "Colab GPU gateway is online." if self._is_colab_mode() else "AI backend is online."
            detail = f"Ready ({gpu_name})" if gpu_name else fallback
            self._tray.showMessage(
                "IMA · Connected",
                detail,
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def show_warning_toast(self, title: str, message: str) -> None:
        if self._tray is not None:
            self._tray.showMessage(
                title,
                message,
                QSystemTrayIcon.MessageIcon.Warning,
                6000,
            )

    def set_hotkey_status(self, wake_label: str | None, kill_label: str | None) -> None:
        wake = (wake_label or "").strip() or "Unavailable"
        kill = (kill_label or "").strip() or "Unavailable"
        status_text = f"Hotkeys: Wake {wake} · Kill {kill}"
        if self._hotkey_action is not None:
            self._hotkey_action.setText(status_text)
        if self._tray is not None:
            self._tray.setToolTip(f"IMA · Voice Desktop Operator\n{status_text}")

    def cleanup(self) -> None:
        self.hide()
        self._dialog.hide()
        if self._menu is not None:
            self._menu.deleteLater()
            self._menu = None
            self._security_tier_menu = None
            self._security_tier_actions.clear()
        self._dialog.deleteLater()

    def set_theme(self, theme: GlassTheme) -> None:
        if theme == self._theme:
            return
        self._theme = theme
        self._dialog.set_theme(theme)
        if self._theme_action is not None:
            self._theme_action.setText(
                "Switch to Dark Theme" if theme == GlassTheme.LIGHT else "Switch to Light Theme"
            )
        self._apply_menu_style()
        self.theme_changed.emit(theme)

    def toggle_theme(self) -> None:
        next_theme = (
            GlassTheme.LIGHT if self._theme == GlassTheme.DARK else GlassTheme.DARK
        )
        self.set_theme(next_theme)

    def set_connected(self, connected: bool, gpu_name: str = "") -> None:
        self._dialog.set_connected(connected, gpu_name)
        is_colab = self._is_colab_mode()
        if self._launch_colab_action is not None:
            self._launch_colab_action.setVisible(is_colab)
        if self._uptime_action is not None:
            if not connected:
                self._uptime_action.setText(self._offline_status_label())
            elif not is_colab:
                label = f"AI Backend: {gpu_name}" if gpu_name else "AI Backend: Connected"
                self._uptime_action.setText(label)

    def update_uptime(self, seconds: int) -> None:
        self._dialog.update_uptime(seconds)
        if self._uptime_action is not None:
            mins, _ = divmod(max(0, seconds), 60)
            hours, mins = divmod(mins, 60)
            prefix = "Colab Session" if self._is_colab_mode() else "Session"
            self._uptime_action.setText(f"{prefix}: {hours:02d}:{mins:02d}")

    def show_ccu_warning(self, idle_minutes: int = 20) -> None:
        if self._tray is not None:
            self._tray.showMessage(
                "IMA · Colab CCU Reminder",
                f"Idle for {idle_minutes} min — disconnect Colab runtime when done to save Compute Units.",
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )

    def open_settings_dialog(self) -> SettingsDialog:
        self._dialog.sync_from_settings()
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
        return self._dialog

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_settings_dialog()
