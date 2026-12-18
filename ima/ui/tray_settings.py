"""System tray controller, Dark/Light Studio Theme toggle, Colab Connect dialog, and CCU timer."""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QFont, QIcon, QKeyEvent, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ima.config import ImaSettings, is_windows_autostart_enabled
from ima.models import GlassTheme, MascotExpression
from ima.ui.mascot_assets import (
    ELECTRIC_CYAN,
    MASCOT_PURPLE,
    detect_windows_accessibility,
    get_palette,
    ghost_btn_qss,
    input_qss,
    paint_studio_card,
    pill_tab_qss,
    primary_btn_qss,
    render_mascot_pixmap,
    render_svg_icon,
    secondary_btn_qss,
    ui_font,
)

_ICON_EYE_OPEN = (
    '<path d="M1.8 8s2.3-4.2 6.2-4.2S14.2 8 14.2 8s-2.3 4.2-6.2 4.2S1.8 8 1.8 8Z"/>'
    '<circle cx="8" cy="8" r="1.9"/>'
)
_ICON_EYE_CLOSED = (
    '<path d="M2.2 8s2.2-4 5.8-4 5.8 4 5.8 4-2.2 4-5.8 4-5.8-4-5.8-4Z"/>'
    '<circle cx="8" cy="8" r="1.7"/>'
    '<path d="M2.8 13.2 13.2 2.8"/>'
)

BACKEND_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Auto (Gemini Cloud if key found, else Colab)", "auto"),
    ("Gemini Cloud (Fastest - Zero GPU)", "gemini"),
    ("OpenAI-Compatible Cloud (Groq / OpenRouter)", "openai_compatible"),
    ("Google Colab Gateway", "colab"),
)


def is_linux_drive_sync_path(raw_path: str) -> bool:
    """Return True if ``raw_path`` is a Colab Linux Google Drive path such as ``/content/drive/MyDrive/...``."""
    clean = (raw_path or "").strip().replace("\\", "/").lower()
    return clean.startswith("/content/drive/")


def format_sync_path_diagnostic(raw_path: str) -> str:
    """Return an actionable diagnostic hint when a Drive sync JSON path is not found."""
    clean = (raw_path or "").strip()
    if not clean:
        return ""
    if is_linux_drive_sync_path(clean):
        return (
            r"Linux Colab path detected — use G:\My Drive\IMA\gateway_endpoint.json "
            "with Google Drive for Desktop running (or switch AI Backend to Gemini Cloud for zero-setup instant speed)."
        )
    return "Drive sync JSON not found yet"


class SettingsDialog(QDialog):
    """Opaque Tactile Studio Colab Pro Gateway Connect, Dark/Light theme, and CCU uptime dialog."""

    gateway_updated = Signal(str, str)
    settings_updated = Signal()
    sync_now_requested = Signal()
    theme_changed = Signal(object)  # GlassTheme
    colab_launch_requested = Signal()
    voice_preview_requested = Signal(str, str)  # (provider, pocket_voice)

    SHADOW_INSET = 10
    PANEL_RADIUS = 12.0

    def __init__(
        self,
        settings: ImaSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._theme = settings.glass_theme
        self._connected = False
        self._diagnostic = ""
        self._token_visible = False
        self._gemini_key_visible = False
        self._drag_offset: QPointF | None = None
        _, reduce_transparency = detect_windows_accessibility()
        self._reduce_transparency = reduce_transparency

        self.setWindowTitle("IMA · Desktop Companion Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(440)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 22,
            self.SHADOW_INSET + 20,
            self.SHADOW_INSET + 22,
            self.SHADOW_INSET + 20,
        )
        root.setSpacing(14)

        # Header: Expressive Mascot Avatar + Heading + Session Uptime badge + Live Status Pill
        head = QHBoxLayout()
        head.setSpacing(12)

        self.mascot_badge = QLabel(self)
        self.mascot_badge.setFixedSize(40, 40)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.mascot_badge, 0, Qt.AlignmentFlag.AlignTop)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        self.heading_label = QLabel("Colab Pro Gateway", self)
        self.heading_label.setFont(ui_font(13, QFont.Weight.Bold))
        title_col.addWidget(self.heading_label)

        uptime_row = QHBoxLayout()
        uptime_row.setContentsMargins(0, 0, 0, 0)
        self.ccu_label = QLabel("Session Uptime: 00:00", self)
        self.ccu_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.ccu_label.setContentsMargins(8, 2, 8, 2)
        self.ccu_label.setFont(ui_font(9, QFont.Weight.Medium))
        uptime_row.addWidget(self.ccu_label)
        uptime_row.addStretch(1)
        title_col.addLayout(uptime_row)
        head.addLayout(title_col, 1)

        self.status_label = QLabel("Offline", self)
        self.status_label.setFont(ui_font(9, QFont.Weight.Bold))
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(head)

        self.diagnostic_label = QLabel("", self)
        self.diagnostic_label.setWordWrap(True)
        self.diagnostic_label.setFont(ui_font(9, QFont.Weight.Medium))
        self.diagnostic_label.setContentsMargins(10, 7, 10, 7)
        self.diagnostic_label.setVisible(False)
        root.addWidget(self.diagnostic_label)

        # AI Backend + Gateway URL + Bearer Token (with show/hide toggle)
        fields_col = QVBoxLayout()
        fields_col.setSpacing(8)

        self._backend_caption = QLabel("AI Backend", self)
        self._backend_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._backend_caption)

        self.backend_mode_combo = QComboBox(self)
        self.backend_mode_combo.setFont(ui_font(10))
        for label, value in BACKEND_MODE_OPTIONS:
            self.backend_mode_combo.addItem(label, value)
        self.backend_mode_combo.currentIndexChanged.connect(self._on_backend_mode_changed)
        fields_col.addWidget(self.backend_mode_combo)

        gemini_row = QHBoxLayout()
        gemini_row.setContentsMargins(0, 0, 0, 0)
        gemini_row.setSpacing(8)

        gemini_model_col = QVBoxLayout()
        gemini_model_col.setSpacing(4)
        self._gemini_model_caption = QLabel("Gemini Model", self)
        self._gemini_model_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gemini_model_col.addWidget(self._gemini_model_caption)

        self.gemini_model_input = QLineEdit(settings.gemini_model, self)
        self.gemini_model_input.setFont(ui_font(10))
        self.gemini_model_input.setPlaceholderText("gemini-3.5-flash-lite")
        self.gemini_model_input.returnPressed.connect(self._on_save)
        gemini_model_col.addWidget(self.gemini_model_input)
        gemini_row.addLayout(gemini_model_col, 1)

        gemini_key_col = QVBoxLayout()
        gemini_key_col.setSpacing(4)
        self._gemini_key_caption = QLabel("Gemini API Key", self)
        self._gemini_key_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gemini_key_col.addWidget(self._gemini_key_caption)

        gemini_key_input_row = QHBoxLayout()
        gemini_key_input_row.setContentsMargins(0, 0, 0, 0)
        gemini_key_input_row.setSpacing(6)

        self.gemini_key_input = QLineEdit(settings.gemini_api_key, self)
        self.gemini_key_input.setFont(ui_font(10))
        self.gemini_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_input.returnPressed.connect(self._on_save)
        gemini_key_input_row.addWidget(self.gemini_key_input, 1)

        self.gemini_key_toggle_btn = QPushButton(self)
        self.gemini_key_toggle_btn.setCheckable(True)
        self.gemini_key_toggle_btn.setFixedSize(36, 36)
        self.gemini_key_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.gemini_key_toggle_btn.setToolTip("Show Gemini API key")
        self.gemini_key_toggle_btn.setAccessibleName("Toggle Gemini API key visibility")
        self.gemini_key_toggle_btn.clicked.connect(self._toggle_gemini_key_visibility)
        gemini_key_input_row.addWidget(self.gemini_key_toggle_btn)

        gemini_key_col.addLayout(gemini_key_input_row)
        gemini_row.addLayout(gemini_key_col, 1)
        fields_col.addLayout(gemini_row)

        self._url_caption = QLabel("Gateway URL", self)
        self._url_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._url_caption)

        self.url_input = QLineEdit(settings.gateway_url, self)
        self.url_input.setFont(ui_font(10))
        self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
        self.url_input.returnPressed.connect(self._on_save)
        fields_col.addWidget(self.url_input)

        self._token_caption = QLabel("Bearer Token", self)
        self._token_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._token_caption)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(8)

        self.token_input = QLineEdit(settings.gateway_token, self)
        self.token_input.setFont(ui_font(10))
        self.token_input.setPlaceholderText("256-bit Bearer Token")
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.returnPressed.connect(self._on_save)
        token_row.addWidget(self.token_input, 1)

        self.token_toggle_btn = QPushButton(self)
        self.token_toggle_btn.setCheckable(True)
        self.token_toggle_btn.setFixedSize(36, 36)
        self.token_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.token_toggle_btn.setToolTip("Show token")
        self.token_toggle_btn.setAccessibleName("Toggle bearer token visibility")
        self.token_toggle_btn.clicked.connect(self._toggle_token_visibility)
        token_row.addWidget(self.token_toggle_btn)
        fields_col.addLayout(token_row)

        self._notebook_caption = QLabel("Colab Notebook URL (optional)", self)
        self._notebook_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._notebook_caption)

        self.notebook_input = QLineEdit(settings.colab_notebook_url, self)
        self.notebook_input.setFont(ui_font(10))
        self.notebook_input.setPlaceholderText("https://colab.research.google.com/drive/...")
        self.notebook_input.returnPressed.connect(self._on_save)
        fields_col.addWidget(self.notebook_input)

        self._sync_caption = QLabel("Drive Auto-Sync JSON (optional)", self)
        self._sync_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._sync_caption)

        sync_row = QHBoxLayout()
        sync_row.setContentsMargins(0, 0, 0, 0)
        sync_row.setSpacing(8)

        self.sync_file_input = QLineEdit(settings.gateway_sync_file, self)
        self.sync_file_input.setFont(ui_font(10))
        self.sync_file_input.setPlaceholderText(r"G:\My Drive\IMA\gateway_endpoint.json")
        self.sync_file_input.returnPressed.connect(self._on_save)
        sync_row.addWidget(self.sync_file_input, 1)

        self.sync_now_btn = QPushButton("Sync Now", self)
        self.sync_now_btn.setMinimumHeight(36)
        self.sync_now_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.sync_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sync_now_btn.setToolTip("Read the Drive Auto-Sync JSON right now and reconnect")
        self.sync_now_btn.clicked.connect(self._on_sync_now)
        sync_row.addWidget(self.sync_now_btn)
        fields_col.addLayout(sync_row)

        self._voice_caption = QLabel("Voice Engine && Pocket Voice", self)
        self._voice_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._voice_caption)

        self.tts_provider_combo = QComboBox(self)
        self.tts_provider_combo.setMinimumHeight(34)
        self.tts_provider_combo.setFont(ui_font(10))
        self.tts_provider_combo.addItem("Auto (Pocket TTS → Kokoro)", "auto")
        self.tts_provider_combo.addItem("Pocket TTS (CPU)", "pocket")
        self.tts_provider_combo.addItem("Kokoro (CPU)", "kokoro")
        self.tts_provider_combo.addItem("Edge TTS (Free Cloud)", "edge")
        self.tts_provider_combo.addItem("Gemini TTS (API Key)", "gemini")
        self.tts_provider_combo.addItem("Local Only (Offline)", "local")
        fields_col.addWidget(self.tts_provider_combo)

        voice_row = QHBoxLayout()
        voice_row.setContentsMargins(0, 0, 0, 0)
        voice_row.setSpacing(8)

        self.pocket_voice_combo = QComboBox(self)
        self.pocket_voice_combo.setEditable(False)
        self.pocket_voice_combo.setMinimumHeight(34)
        self.pocket_voice_combo.setFont(ui_font(10))
        for label, voice_id in (
            ("Alba — Warm & Natural", "alba"),
            ("Marius — Calm Male", "marius"),
            ("Javert — Deep & Composed", "javert"),
            ("Jean — Friendly Male", "jean"),
            ("Fantine — Soft & Gentle", "fantine"),
            ("Cosette — Bright & Clear", "cosette"),
            ("Eponine — Expressive", "eponine"),
            ("Azelma — Light & Conversational", "azelma"),
        ):
            self.pocket_voice_combo.addItem(label, voice_id)
        self.pocket_voice_combo.setToolTip("Select Pocket TTS voice")
        voice_row.addWidget(self.pocket_voice_combo, 1)

        self.preview_voice_btn = QPushButton("Preview", self)
        self.preview_voice_btn.setMinimumHeight(34)
        self.preview_voice_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.preview_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_voice_btn.setToolTip("Hear IMA speak with this voice")
        self.preview_voice_btn.clicked.connect(self._on_preview_voice)
        voice_row.addWidget(self.preview_voice_btn)
        fields_col.addLayout(voice_row)
        root.addLayout(fields_col)

        # Appearance row with Dark / Light segmented pill toggle
        theme_row = QHBoxLayout()
        theme_row.setSpacing(10)
        self.theme_hint = QLabel("Appearance", self)
        self.theme_hint.setFont(ui_font(10, QFont.Weight.DemiBold))
        theme_row.addWidget(self.theme_hint)
        theme_row.addStretch(1)

        self._theme_segment = QFrame(self)
        self._theme_segment.setObjectName("themeSegment")
        seg_layout = QHBoxLayout(self._theme_segment)
        seg_layout.setContentsMargins(0, 0, 0, 0)
        seg_layout.setSpacing(6)

        self.dark_btn = QPushButton("Dark", self._theme_segment)
        self.dark_btn.setCheckable(True)
        self.dark_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.dark_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dark_btn.clicked.connect(lambda: self._select_theme(GlassTheme.DARK))

        self.light_btn = QPushButton("Light", self._theme_segment)
        self.light_btn.setCheckable(True)
        self.light_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.light_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.light_btn.clicked.connect(lambda: self._select_theme(GlassTheme.LIGHT))

        seg_layout.addWidget(self.dark_btn)
        seg_layout.addWidget(self.light_btn)
        theme_row.addWidget(self._theme_segment)
        root.addLayout(theme_row)

        # Feature & Privacy Checkboxes
        checks_col = QVBoxLayout()
        checks_col.setContentsMargins(0, 2, 0, 2)
        checks_col.setSpacing(6)

        self.guide_overlay_cb = QCheckBox("Guide Mode screen annotations", self)
        self.guide_overlay_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.guide_overlay_cb.setChecked(bool(settings.guide_overlay_enabled))
        checks_col.addWidget(self.guide_overlay_cb)

        self.instant_commands_cb = QCheckBox("Instant voice commands", self)
        self.instant_commands_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.instant_commands_cb.setChecked(bool(settings.instant_commands_enabled))
        checks_col.addWidget(self.instant_commands_cb)

        self.local_only_cb = QCheckBox("Strict local-only privacy (blocks cloud voice)", self)
        self.local_only_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.local_only_cb.setChecked(bool(settings.local_only_privacy))
        checks_col.addWidget(self.local_only_cb)

        self.telemetry_cb = QCheckBox("Speed telemetry", self)
        self.telemetry_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.telemetry_cb.setChecked(bool(settings.telemetry_enabled))
        checks_col.addWidget(self.telemetry_cb)

        root.addLayout(checks_col)

        # Close / Launch Colab / Connect & Save buttons
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.close_btn = QPushButton("Close", self)
        self.close_btn.setMinimumHeight(38)
        self.close_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        actions.addWidget(self.close_btn)

        self.launch_btn = QPushButton("Launch Colab", self)
        self.launch_btn.setMinimumHeight(38)
        self.launch_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.launch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.launch_btn.clicked.connect(self.colab_launch_requested.emit)
        actions.addWidget(self.launch_btn)

        self.save_btn = QPushButton("Connect && Save", self)
        self.save_btn.setMinimumHeight(38)
        self.save_btn.setFont(ui_font(10, QFont.Weight.DemiBold))
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self._on_save)
        actions.addWidget(self.save_btn, 1)
        root.addLayout(actions)

        self._refresh_backend_widgets()
        self._refresh_styles()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_backend_widgets()
        self._refresh_styles()
        self.update()

    def set_connected(self, connected: bool, gpu_name: str = "") -> None:
        self._connected = connected
        if connected:
            label = f"Connected · {gpu_name}" if gpu_name else "Connected"
            self.status_label.setText(label)
            self._diagnostic = ""
            self.diagnostic_label.setText("")
            self.diagnostic_label.setVisible(False)
        else:
            self.status_label.setText("Offline")
            self.diagnostic_label.setVisible(bool(self._diagnostic))
        self._refresh_backend_widgets()
        self._refresh_styles()
        self.adjustSize()
        self.update()

    def set_diagnostic(self, message: str) -> None:
        clean = (message or "").strip()
        self._diagnostic = clean
        if clean and not self._connected:
            self.diagnostic_label.setText(clean)
            self.diagnostic_label.setVisible(True)
        else:
            self.diagnostic_label.setText("")
            self.diagnostic_label.setVisible(False)
        self.adjustSize()
        self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.hide()
            return
        super().keyPressEvent(event)

    def _refresh_backend_widgets(self) -> None:
        idx = self.backend_mode_combo.findData(self._settings.backend_mode)
        self.backend_mode_combo.blockSignals(True)
        self.backend_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.backend_mode_combo.blockSignals(False)

        tts_idx = self.tts_provider_combo.findData(self._settings.tts_provider)
        self.tts_provider_combo.blockSignals(True)
        self.tts_provider_combo.setCurrentIndex(tts_idx if tts_idx >= 0 else 0)
        self.tts_provider_combo.blockSignals(False)

        cur_voice = (getattr(self._settings, "pocket_tts_voice", "alba") or "alba").strip()
        v_idx = self.pocket_voice_combo.findData(cur_voice)
        if v_idx < 0:
            self.pocket_voice_combo.addItem(cur_voice, cur_voice)
            v_idx = self.pocket_voice_combo.findData(cur_voice)
        self.pocket_voice_combo.blockSignals(True)
        self.pocket_voice_combo.setCurrentIndex(v_idx if v_idx >= 0 else 0)
        self.pocket_voice_combo.blockSignals(False)

        env_has_key = bool(
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not (self._settings.gemini_api_key or "").strip() and env_has_key:
            self.gemini_key_input.setPlaceholderText("Using GEMINI_API_KEY from environment")
        else:
            self.gemini_key_input.setPlaceholderText("AIza... (or set GEMINI_API_KEY env var)")

        mode = str(self.backend_mode_combo.currentData() or "auto")
        if mode == "openai_compatible":
            self.url_input.setPlaceholderText("https://api.groq.com/openai/v1")
        else:
            self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")

    def _on_backend_mode_changed(self, _index: int) -> None:
        mode = str(self.backend_mode_combo.currentData() or "auto")
        if mode == "openai_compatible":
            self.url_input.setPlaceholderText("https://api.groq.com/openai/v1")
        else:
            self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")

    def sync_from_settings(self) -> None:
        self._refresh_backend_widgets()
        self.gemini_model_input.setText(self._settings.gemini_model)
        self.gemini_key_input.setText(self._settings.gemini_api_key)
        self.url_input.setText(self._settings.gateway_url)
        self.token_input.setText(self._settings.gateway_token)
        self.notebook_input.setText(self._settings.colab_notebook_url)
        self.sync_file_input.setText(self._settings.gateway_sync_file)
        self.guide_overlay_cb.setChecked(bool(self._settings.guide_overlay_enabled))
        self.instant_commands_cb.setChecked(bool(self._settings.instant_commands_enabled))
        self.local_only_cb.setChecked(bool(self._settings.local_only_privacy))
        self.telemetry_cb.setChecked(bool(self._settings.telemetry_enabled))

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

    def update_uptime(self, seconds: int) -> None:
        mins, _ = divmod(max(0, seconds), 60)
        hours, mins = divmod(mins, 60)
        self.ccu_label.setText(f"Session Uptime: {hours:02d}:{mins:02d}")
        self.ccu_label.adjustSize()

    def _toggle_token_visibility(self) -> None:
        self._token_visible = not self._token_visible
        self.token_input.setEchoMode(
            QLineEdit.EchoMode.Normal if self._token_visible else QLineEdit.EchoMode.Password
        )
        self.token_toggle_btn.setChecked(self._token_visible)
        self.token_toggle_btn.setToolTip("Hide token" if self._token_visible else "Show token")
        self._refresh_token_toggle_icon()

    def _toggle_gemini_key_visibility(self) -> None:
        self._gemini_key_visible = not self._gemini_key_visible
        self.gemini_key_input.setEchoMode(
            QLineEdit.EchoMode.Normal if self._gemini_key_visible else QLineEdit.EchoMode.Password
        )
        self.gemini_key_toggle_btn.setChecked(self._gemini_key_visible)
        self.gemini_key_toggle_btn.setToolTip(
            "Hide Gemini API key" if self._gemini_key_visible else "Show Gemini API key"
        )
        self._refresh_token_toggle_icon()

    def _refresh_token_toggle_icon(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        icon_svg = _ICON_EYE_CLOSED if self._token_visible else _ICON_EYE_OPEN
        icon_col = MASCOT_PURPLE if self._token_visible else pal.ink_2
        self.token_toggle_btn.setIcon(QIcon(render_svg_icon(icon_svg, icon_col, size=15)))

        g_svg = _ICON_EYE_CLOSED if self._gemini_key_visible else _ICON_EYE_OPEN
        g_col = MASCOT_PURPLE if self._gemini_key_visible else pal.ink_2
        self.gemini_key_toggle_btn.setIcon(QIcon(render_svg_icon(g_svg, g_col, size=15)))

    def _select_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_backend_widgets()
        self._refresh_styles()
        self.theme_changed.emit(theme)
        self.update()

    def _on_sync_now(self) -> None:
        self._settings.colab_notebook_url = self.notebook_input.text().strip()
        self._settings.gateway_sync_file = self.sync_file_input.text().strip()
        self.sync_now_requested.emit()

    def _on_preview_voice(self) -> None:
        provider = str(self.tts_provider_combo.currentData() or "auto")
        pocket_voice = str(
            self.pocket_voice_combo.currentData() or self.pocket_voice_combo.currentText() or "alba"
        ).strip()
        self.voice_preview_requested.emit(provider, pocket_voice)

    def _on_save(self) -> None:
        url = self.url_input.text().strip()
        token = self.token_input.text().strip()
        mode = str(self.backend_mode_combo.currentData() or "auto")
        if mode in ("auto", "gemini", "openai_compatible", "colab"):
            self._settings.backend_mode = mode  # type: ignore[assignment]
        self._settings.tts_provider = str(self.tts_provider_combo.currentData() or "auto")
        self._settings.pocket_tts_voice = str(
            self.pocket_voice_combo.currentData() or self.pocket_voice_combo.currentText() or "alba"
        ).strip()
        self._settings.gemini_model = self.gemini_model_input.text().strip() or "gemini-3.5-flash-lite"
        self._settings.gemini_api_key = self.gemini_key_input.text().strip()
        self._settings.colab_notebook_url = self.notebook_input.text().strip()
        self._settings.gateway_sync_file = self.sync_file_input.text().strip()

        was_local_only = bool(self._settings.local_only_privacy)
        now_local_only = self.local_only_cb.isChecked()
        self._settings.guide_overlay_enabled = self.guide_overlay_cb.isChecked()
        self._settings.instant_commands_enabled = self.instant_commands_cb.isChecked()
        self._settings.local_only_privacy = now_local_only
        if now_local_only:
            self._settings.allow_cloud_tts = False
        elif was_local_only:
            self._settings.allow_cloud_tts = True
        self._settings.telemetry_enabled = self.telemetry_cb.isChecked()

        self.settings_updated.emit()
        self.gateway_updated.emit(url, token)
        self.hide()

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dpr = self.devicePixelRatioF() or 1.0
        dark = self._theme == GlassTheme.DARK

        expr = MascotExpression.HAPPY if self._connected else MascotExpression.TIRED
        badge_bg = ("#142433" if dark else "#EFF6FF") if self._connected else pal.raised_bg
        badge_border = pal.cyan_ink if self._connected else pal.well_rim
        self.mascot_badge.setPixmap(
            render_mascot_pixmap(expr, size=28, device_pixel_ratio=dpr)
        )
        self.mascot_badge.setStyleSheet(
            f"background: {badge_bg}; border: 1px solid {badge_border}; border-radius: 8px;"
        )

        self.heading_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.ccu_label.setStyleSheet(
            f"color: {pal.ink_2}; background: {pal.well_bg}; "
            f"border: 1px solid {pal.well_rim}; border-radius: 7px;"
        )
        self._backend_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._gemini_model_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._gemini_key_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._url_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._token_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._notebook_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._sync_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._voice_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.theme_hint.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")

        if self._connected:
            pill_bg = "#142433" if dark else "#EFF6FF"
            self.status_label.setStyleSheet(
                f"color: {pal.cyan_ink}; background: {pill_bg}; "
                f"border: 1px solid {pal.cyan_ink}; border-radius: 8px; padding: 4px 10px;"
            )
        else:
            self.status_label.setStyleSheet(
                f"color: {pal.ink_3}; background: {pal.well_bg}; "
                f"border: 1px solid {pal.well_rim}; border-radius: 8px; padding: 4px 10px;"
            )

        diag_bg = "#29171A" if dark else "#FEF2F2"
        diag_border = "#5A252C" if dark else "#FECACA"
        self.diagnostic_label.setStyleSheet(
            f"color: {pal.coral_ink}; background: {diag_bg}; "
            f"border: 1px solid {diag_border}; border-radius: 8px;"
        )

        input_css = input_qss(pal, radius=8, padding="8px 12px")
        self.gemini_model_input.setStyleSheet(input_css)
        self.gemini_key_input.setStyleSheet(input_css)
        self.url_input.setStyleSheet(input_css)
        self.token_input.setStyleSheet(input_css)
        self.notebook_input.setStyleSheet(input_css)
        self.sync_file_input.setStyleSheet(input_css)

        combo_css = (
            f"QComboBox {{ color: {pal.ink}; background: {pal.well_bg}; "
            f"border: 1px solid {pal.well_rim}; border-radius: 8px; padding: 7px 28px 7px 12px; }}"
            f"QComboBox:focus {{ border-color: {MASCOT_PURPLE}; }}"
            f"QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right; "
            f"width: 24px; border: none; }}"
            f"QComboBox::down-arrow {{ width: 0px; height: 0px; "
            f"border-left: 4px solid transparent; border-right: 4px solid transparent; "
            f"border-top: 5px solid {pal.ink_2}; }}"
            f"QComboBox QAbstractItemView {{ background: {pal.raised_bg}; color: {pal.ink}; "
            f"border: 1px solid {pal.well_rim}; selection-background-color: {MASCOT_PURPLE}; "
            f"selection-color: #FFFFFF; }}"
        )
        self.backend_mode_combo.setStyleSheet(combo_css)
        self.tts_provider_combo.setStyleSheet(combo_css)
        self.pocket_voice_combo.setStyleSheet(combo_css)

        self._refresh_token_toggle_icon()
        toggle_btn_css = (
            ghost_btn_qss(
                pal,
                radius=8,
                padding="4px",
                checked_bg=pal.accent_soft,
                checked_color=MASCOT_PURPLE,
            )
            + f"QPushButton {{ background: {pal.well_bg}; border: 1px solid {pal.well_rim}; }}"
        )
        self.token_toggle_btn.setStyleSheet(toggle_btn_css)
        self.gemini_key_toggle_btn.setStyleSheet(toggle_btn_css)

        self._theme_segment.setStyleSheet(
            "#themeSegment { background: transparent; border: none; }"
        )
        self.dark_btn.setChecked(self._theme == GlassTheme.DARK)
        self.light_btn.setChecked(self._theme == GlassTheme.LIGHT)
        self.dark_btn.setStyleSheet(
            pill_tab_qss(pal, active=self._theme == GlassTheme.DARK, radius=8, padding="5px 14px")
        )
        self.light_btn.setStyleSheet(
            pill_tab_qss(pal, active=self._theme == GlassTheme.LIGHT, radius=8, padding="5px 14px")
        )

        self.save_btn.setStyleSheet(primary_btn_qss(pal, radius=8, padding="8px 16px"))
        self.launch_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="8px 12px"))
        self.close_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="8px 14px"))
        self.sync_now_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="6px 12px"))
        self.preview_voice_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="6px 12px"))

        cb_qss = (
            f"QCheckBox {{ color: {pal.ink_2}; background: transparent; spacing: 8px; }}"
            f"QCheckBox::indicator {{ width: 15px; height: 15px; border-radius: 4px; "
            f"border: 1.5px solid {pal.well_rim}; background: {pal.well_bg}; }}"
            f"QCheckBox::indicator:checked {{ background: {MASCOT_PURPLE}; border-color: {MASCOT_PURPLE}; }}"
        )
        for cb in (
            self.guide_overlay_cb,
            self.instant_commands_cb,
            self.local_only_cb,
            self.telemetry_cb,
        ):
            cb.setStyleSheet(cb_qss)

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        paint_studio_card(
            painter,
            QRectF(self.rect()),
            pal,
            radius=self.PANEL_RADIUS,
            shadow_inset=float(self.SHADOW_INSET),
            accent_color=None,
            accent_height=0.0,
        )
        painter.end()


class TrayController(QObject):
    """System tray icon, menu actions, Dark/Light studio theme toggle, and CCU uptime tracker."""

    theme_changed = Signal(object)  # GlassTheme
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
        self._theme_action: QAction | None = None
        self._privacy_action: QAction | None = None
        self._autostart_action: QAction | None = None

        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = QIcon(render_mascot_pixmap(MascotExpression.NEUTRAL, size=32))
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip("IMA · Desktop Companion")
            self._menu = QMenu()

            self._uptime_action = self._menu.addAction("Colab Session: Offline (00:00)")
            self._uptime_action.setEnabled(False)
            self._menu.addSeparator()

            chat_act = self._menu.addAction("Chat with IMA")
            chat_act.triggered.connect(self.chat_requested.emit)

            voice_act = self._menu.addAction("Talk to IMA (Voice)")
            voice_act.triggered.connect(self.voice_requested.emit)
            self._menu.addSeparator()

            connect_act = self._menu.addAction("Settings…")
            connect_act.triggered.connect(self.open_settings_dialog)

            launch_act = self._menu.addAction("Launch Colab Notebook")
            launch_act.triggered.connect(self.colab_launch_requested.emit)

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
        self._menu.setStyleSheet(
            f"QMenu {{ background: {pal.card_bg.name()}; color: {pal.ink}; "
            f"border: 1px solid {pal.card_border.name()}; border-radius: 10px; padding: 6px; }}"
            f"QMenu::item {{ padding: 6px 14px; border-radius: 6px; }}"
            f"QMenu::item:selected {{ background: {MASCOT_PURPLE}; color: #FFFFFF; }}"
            f"QMenu::item:disabled {{ color: {pal.ink_3}; }}"
            f"QMenu::separator {{ height: 1px; background: {pal.hairline}; margin: 4px 8px; }}"
        )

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

    def set_autostart_checked(self, enabled: bool) -> None:
        if self._autostart_action is not None:
            self._autostart_action.blockSignals(True)
            self._autostart_action.setChecked(bool(enabled))
            self._autostart_action.blockSignals(False)

    def show_connected_toast(self, gpu_name: str = "") -> None:
        if self._tray is not None:
            detail = f"GPU ready ({gpu_name})" if gpu_name else "Colab GPU gateway is online."
            self._tray.showMessage(
                "IMA · Connected",
                detail,
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

    def cleanup(self) -> None:
        self.hide()
        self._dialog.hide()
        if self._menu is not None:
            self._menu.deleteLater()
            self._menu = None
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
        self._dialog.sync_from_settings()
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()
        return self._dialog

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_settings_dialog()
