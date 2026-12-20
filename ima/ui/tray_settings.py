"""System tray controller, Dark/Light Studio Theme toggle, Colab Connect dialog, and CCU timer."""

from __future__ import annotations

import inspect
import os

from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ima.config import (
    ImaSettings,
    apply_security_tier_to_settings,
    is_windows_autostart_enabled,
    normalize_security_tier,
    resolve_opencode_auth_key,
)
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
    screen_work_area,
    secondary_btn_qss,
    ui_font,
)
from ima.ui.win_dwm import apply_dwm_backdrop, is_win11_backdrop_supported

_PAINT_CARD_SUPPORTS_NATIVE_DWM = "native_dwm" in inspect.signature(paint_studio_card).parameters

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
    ("Auto (Gemini if key set, else Colab)", "auto"),
    ("Gemini (Just paste API Key)", "gemini"),
    ("API Key (DeepSeek / OpenAI / Groq / OpenRouter / Zen)", "openai_compatible"),
    ("OpenCode CLI (Free, Local)", "opencode_cli"),
    ("Colab GPU Tunnel (Advanced)", "colab"),
)

OPENCODE_FREE_VISION_MODELS: tuple[str, ...] = (
    "deepseek-v4.1-flash-free",
    "nemotron-3.5-super-vl-free",
    "mimo-v2.6-flash-free",
)

OPENAI_PROVIDER_PRESETS: tuple[dict[str, object], ...] = (
    {
        "id": "opencode_zen",
        "label": "OpenCode Zen (Free Vision)",
        "url": "https://opencode.ai/zen/v1",
        "models": OPENCODE_FREE_VISION_MODELS,
        "key_label": "API Key (optional if logged into OpenCode)",
        "key_placeholder": "Auto-loaded from OpenCode auth.json (or paste key)",
        "hint": "",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "url": "https://api.deepseek.com/v1",
        "models": ("deepseek-chat", "deepseek-reasoner"),
        "key_label": "DeepSeek API Key",
        "key_placeholder": "sk-...",
        "hint": (
            "Note: DeepSeek's API is text-only — screen vision/clicking needs a "
            "vision model (e.g., Gemini, OpenAI, or OpenCode Zen)."
        ),
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "url": "https://api.openai.com/v1",
        "models": ("gpt-4o-mini", "gpt-4o"),
        "key_label": "OpenAI API Key",
        "key_placeholder": "sk-...",
        "hint": "",
    },
    {
        "id": "groq",
        "label": "Groq",
        "url": "https://api.groq.com/openai/v1",
        "models": ("meta-llama/llama-4-scout-17b-16e-instruct", "llama-3.3-70b-versatile"),
        "key_label": "Groq API Key",
        "key_placeholder": "gsk_...",
        "hint": "",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "url": "https://openrouter.ai/api/v1",
        "models": ("google/gemini-2.5-flash", "anthropic/claude-3.7-sonnet"),
        "key_label": "OpenRouter API Key",
        "key_placeholder": "sk-or-...",
        "hint": "",
    },
    {
        "id": "custom",
        "label": "Custom URL / Ollama / Local",
        "url": "",
        "models": ("Qwen/Qwen2.5-VL-7B-Instruct",),
        "key_label": "API Key",
        "key_placeholder": "Optional for local Ollama / LM Studio",
        "hint": "",
    },
)


def _detect_openai_provider_preset(raw_url: str) -> str:
    """Return the preset id matching ``raw_url``, defaulting empty URLs to OpenCode Zen."""
    clean = (raw_url or "").strip().lower().rstrip("/")
    if not clean:
        return "opencode_zen"
    for preset in OPENAI_PROVIDER_PRESETS:
        p_url = str(preset["url"]).strip().lower().rstrip("/")
        if not p_url:
            continue
        p_base = p_url[:-3] if p_url.endswith("/v1") else p_url
        if clean.startswith(p_url) or clean == p_base:
            return str(preset["id"])
    return "custom"


def _get_openai_provider_preset(preset_id: str) -> dict[str, object]:
    for preset in OPENAI_PROVIDER_PRESETS:
        if preset["id"] == preset_id:
            return preset
    return OPENAI_PROVIDER_PRESETS[-1]

SECURITY_TIER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Strict — Ask every action", "strict"),
    ("Balanced — Tier-1 auto", "balanced"),
    ("Turbo — Auto type & edit", "turbo"),
)

SECURITY_TIER_HINTS: dict[str, str] = {
    "strict": "Confirms every click, copy, and app launch.",
    "balanced": "Auto-runs safe clicks, copy, and allowlisted apps.",
    "turbo": (
        "Also auto-types and presses Enter/Ctrl+S outside terminals. "
        "Passwords, UIPI & destructive actions stay blocked."
    ),
}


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


class _WidthLockedScrollArea(QScrollArea):
    """QScrollArea that locks its inner widget width to the viewport so nothing clips horizontally."""

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        super().resizeEvent(event)
        inner = self.widget()
        if inner is not None:
            vp_w = self.viewport().width()
            if vp_w > 0:
                inner.setMaximumWidth(vp_w)


class _NoWheelComboBox(QComboBox):
    """QComboBox that ignores scroll-wheel events and paints a crisp chevron arrow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._chevron_color = "#94A3B8"
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumWidth(0)

    def set_chevron_color(self, color: str) -> None:
        self._chevron_color = color
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()

    def paintEvent(self, event) -> None:  # noqa: ANN001
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._chevron_color), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = self.width() - 14.0
        cy = self.height() / 2.0
        painter.drawLine(QPointF(cx - 4.0, cy - 2.0), QPointF(cx, cy + 2.0))
        painter.drawLine(QPointF(cx, cy + 2.0), QPointF(cx + 4.0, cy - 2.0))
        painter.end()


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
        self._use_native_dwm = is_win11_backdrop_supported() and not self._reduce_transparency
        self._native_dwm = False

        self.setWindowTitle("IMA · Desktop Companion Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        if not self._use_native_dwm:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(496)

        self._root_layout = QVBoxLayout(self)
        self._sync_margins()
        self._root_layout.setSpacing(12)
        root = self._root_layout

        # Header: Clean Cloud Blob + Heading + compact uptime subtext + single crisp status pill
        head = QHBoxLayout()
        head.setSpacing(12)

        self.mascot_badge = QLabel(self)
        self.mascot_badge.setFixedSize(40, 40)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.mascot_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.heading_label = QLabel("IMA Settings", self)
        self.heading_label.setFont(ui_font(13, QFont.Weight.Bold))
        title_col.addWidget(self.heading_label)

        uptime_row = QHBoxLayout()
        uptime_row.setContentsMargins(0, 0, 0, 0)
        self.ccu_label = QLabel("Session Uptime: 00:00", self)
        self.ccu_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.ccu_label.setContentsMargins(0, 0, 0, 0)
        self.ccu_label.setFont(ui_font(9, QFont.Weight.Normal))
        uptime_row.addWidget(self.ccu_label)
        uptime_row.addStretch(1)
        title_col.addLayout(uptime_row)
        head.addLayout(title_col, 1)

        self.status_label = QLabel("Offline", self)
        self.status_label.setFont(ui_font(9, QFont.Weight.Bold))
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.header_close_btn = QPushButton("✕", self)
        self.header_close_btn.setFixedSize(28, 28)
        self.header_close_btn.setFont(ui_font(10, QFont.Weight.Bold))
        self.header_close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_close_btn.setToolTip("Close (Esc)")
        self.header_close_btn.setAccessibleName("Close Settings")
        self.header_close_btn.clicked.connect(self.hide)
        head.addWidget(self.header_close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(head)

        self._header_divider = QFrame(self)
        self._header_divider.setFixedHeight(1)
        root.addWidget(self._header_divider)

        # Scrollable middle body so Close & Save buttons are ALWAYS pinned on-screen
        self._scroll_area = _WidthLockedScrollArea(self)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll_area.viewport().setAutoFillBackground(False)

        self._scroll_body = QWidget(self._scroll_area)
        body_layout = QVBoxLayout(self._scroll_body)
        body_layout.setContentsMargins(0, 0, 12, 0)
        body_layout.setSpacing(12)

        self.diagnostic_label = QLabel("", self._scroll_body)
        self.diagnostic_label.setWordWrap(True)
        self.diagnostic_label.setFont(ui_font(9, QFont.Weight.Medium))
        self.diagnostic_label.setContentsMargins(10, 7, 10, 7)
        self.diagnostic_label.setVisible(False)
        body_layout.addWidget(self.diagnostic_label)

        # AI Backend + scoped field groups
        fields_col = QVBoxLayout()
        fields_col.setSpacing(8)

        self._backend_caption = QLabel("AI Backend", self._scroll_body)
        self._backend_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._backend_caption)

        self.backend_mode_combo = _NoWheelComboBox(self._scroll_body)
        self.backend_mode_combo.setFont(ui_font(10))
        for label, value in BACKEND_MODE_OPTIONS:
            self.backend_mode_combo.addItem(label, value)
        self.backend_mode_combo.currentIndexChanged.connect(self._on_backend_mode_changed)
        fields_col.addWidget(self.backend_mode_combo)

        # OpenCode Local CLI group (zero API key!)
        self._opencode_group = QWidget(self._scroll_body)
        opencode_group_layout = QVBoxLayout(self._opencode_group)
        opencode_group_layout.setContentsMargins(0, 0, 0, 0)
        opencode_group_layout.setSpacing(6)

        self._opencode_model_caption = QLabel("OpenCode Free Model", self._opencode_group)
        self._opencode_model_caption.setWordWrap(True)
        self._opencode_model_caption.setFont(ui_font(9, QFont.Weight.Bold))
        opencode_group_layout.addWidget(self._opencode_model_caption)

        self.opencode_model_combo = _NoWheelComboBox(self._opencode_group)
        self.opencode_model_combo.setEditable(True)
        self.opencode_model_combo.setMinimumHeight(34)
        self.opencode_model_combo.setFont(ui_font(10))
        for m_id in OPENCODE_FREE_VISION_MODELS:
            self.opencode_model_combo.addItem(f"opencode/{m_id}")
        self.opencode_model_combo.setToolTip(
            "Uses your installed OpenCode CLI directly — zero API key required"
        )
        opencode_group_layout.addWidget(self.opencode_model_combo)
        fields_col.addWidget(self._opencode_group)

        # Gemini group
        self._gemini_group = QWidget(self._scroll_body)
        gemini_group_layout = QVBoxLayout(self._gemini_group)
        gemini_group_layout.setContentsMargins(0, 0, 0, 0)
        gemini_group_layout.setSpacing(6)

        gemini_row = QHBoxLayout()
        gemini_row.setContentsMargins(0, 0, 0, 0)
        gemini_row.setSpacing(8)

        gemini_model_col = QVBoxLayout()
        gemini_model_col.setSpacing(4)
        self._gemini_model_caption = QLabel("Gemini Model", self._gemini_group)
        self._gemini_model_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gemini_model_col.addWidget(self._gemini_model_caption)

        self.gemini_model_input = QLineEdit(settings.gemini_model, self._gemini_group)
        self.gemini_model_input.setFont(ui_font(10))
        self.gemini_model_input.setPlaceholderText("gemini-3.5-flash-lite")
        self.gemini_model_input.returnPressed.connect(self._on_save)
        gemini_model_col.addWidget(self.gemini_model_input)
        gemini_row.addLayout(gemini_model_col, 1)

        gemini_key_col = QVBoxLayout()
        gemini_key_col.setSpacing(4)
        self._gemini_key_caption = QLabel("Gemini API Key", self._gemini_group)
        self._gemini_key_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gemini_key_col.addWidget(self._gemini_key_caption)

        gemini_key_input_row = QHBoxLayout()
        gemini_key_input_row.setContentsMargins(0, 0, 0, 0)
        gemini_key_input_row.setSpacing(6)

        self.gemini_key_input = QLineEdit(settings.gemini_api_key, self._gemini_group)
        self.gemini_key_input.setFont(ui_font(10))
        self.gemini_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_input.returnPressed.connect(self._on_save)
        gemini_key_input_row.addWidget(self.gemini_key_input, 1)

        self.gemini_key_toggle_btn = QPushButton(self._gemini_group)
        self.gemini_key_toggle_btn.setCheckable(True)
        self.gemini_key_toggle_btn.setFixedSize(36, 36)
        self.gemini_key_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.gemini_key_toggle_btn.setToolTip("Show Gemini API key")
        self.gemini_key_toggle_btn.setAccessibleName("Toggle Gemini API key visibility")
        self.gemini_key_toggle_btn.clicked.connect(self._toggle_gemini_key_visibility)
        gemini_key_input_row.addWidget(self.gemini_key_toggle_btn)

        gemini_key_col.addLayout(gemini_key_input_row)
        gemini_row.addLayout(gemini_key_col, 1)
        gemini_group_layout.addLayout(gemini_row)
        fields_col.addWidget(self._gemini_group)

        # Gateway / OpenAI-Compatible group
        self._gateway_group = QWidget(self._scroll_body)
        gateway_group_layout = QVBoxLayout(self._gateway_group)
        gateway_group_layout.setContentsMargins(0, 0, 0, 0)
        gateway_group_layout.setSpacing(8)

        self._provider_caption = QLabel("Provider", self._gateway_group)
        self._provider_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gateway_group_layout.addWidget(self._provider_caption)

        self.provider_preset_combo = _NoWheelComboBox(self._gateway_group)
        self.provider_preset_combo.setMinimumWidth(0)
        self.provider_preset_combo.setMinimumHeight(34)
        self.provider_preset_combo.setFont(ui_font(10))
        for preset in OPENAI_PROVIDER_PRESETS:
            self.provider_preset_combo.addItem(str(preset["label"]), str(preset["id"]))
        self.provider_preset_combo.currentIndexChanged.connect(self._on_provider_preset_changed)
        gateway_group_layout.addWidget(self.provider_preset_combo)

        self._url_caption = QLabel("API URL", self._gateway_group)
        self._url_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gateway_group_layout.addWidget(self._url_caption)

        self.url_input = QLineEdit(settings.gateway_url, self._gateway_group)
        self.url_input.setMinimumWidth(0)
        self.url_input.setFont(ui_font(10))
        self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
        self.url_input.returnPressed.connect(self._on_save)
        gateway_group_layout.addWidget(self.url_input)

        self._token_caption = QLabel("API Key", self._gateway_group)
        self._token_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gateway_group_layout.addWidget(self._token_caption)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(8)

        self.token_input = QLineEdit(settings.gateway_token, self._gateway_group)
        self.token_input.setMinimumWidth(0)
        self.token_input.setFont(ui_font(10))
        self.token_input.setPlaceholderText("API key")
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.returnPressed.connect(self._on_save)
        token_row.addWidget(self.token_input, 1)

        self.token_toggle_btn = QPushButton(self._gateway_group)
        self.token_toggle_btn.setCheckable(True)
        self.token_toggle_btn.setFixedSize(36, 36)
        self.token_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.token_toggle_btn.setToolTip("Show API key")
        self.token_toggle_btn.setAccessibleName("Toggle API key visibility")
        self.token_toggle_btn.clicked.connect(self._toggle_token_visibility)
        token_row.addWidget(self.token_toggle_btn)
        gateway_group_layout.addLayout(token_row)

        self._vlm_model_caption = QLabel("Model ID", self._gateway_group)
        self._vlm_model_caption.setWordWrap(True)
        self._vlm_model_caption.setFont(ui_font(9, QFont.Weight.Bold))
        gateway_group_layout.addWidget(self._vlm_model_caption)

        vlm_row = QHBoxLayout()
        vlm_row.setContentsMargins(0, 0, 0, 0)
        vlm_row.setSpacing(8)

        self.vlm_model_combo = _NoWheelComboBox(self._gateway_group)
        self.vlm_model_combo.setEditable(True)
        self.vlm_model_combo.setMinimumHeight(34)
        self.vlm_model_combo.setFont(ui_font(10))
        for m_id in (*OPENCODE_FREE_VISION_MODELS, "Qwen/Qwen2.5-VL-7B-Instruct"):
            self.vlm_model_combo.addItem(m_id)
        self.vlm_model_combo.setToolTip(
            "Model ID for OpenCode Zen, DeepSeek, OpenAI, Groq, OpenRouter, Ollama, or Colab"
        )
        self.vlm_model_combo.currentTextChanged.connect(self._on_vlm_model_changed)
        vlm_row.addWidget(self.vlm_model_combo, 1)

        self.opencode_preset_btn = QPushButton("OpenCode Zen", self._gateway_group)
        self.opencode_preset_btn.setMinimumHeight(34)
        self.opencode_preset_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.opencode_preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.opencode_preset_btn.setToolTip(
            "Fill OpenCode Zen free vision endpoint (https://opencode.ai/zen/v1)"
        )
        self.opencode_preset_btn.clicked.connect(self._apply_opencode_zen_preset)
        vlm_row.addWidget(self.opencode_preset_btn)
        gateway_group_layout.addLayout(vlm_row)

        self.provider_hint_label = QLabel("", self._gateway_group)
        self.provider_hint_label.setWordWrap(True)
        self.provider_hint_label.setFont(ui_font(8))
        self.provider_hint_label.setVisible(False)
        gateway_group_layout.addWidget(self.provider_hint_label)
        fields_col.addWidget(self._gateway_group)

        # Colab-only group
        self._colab_group = QWidget(self._scroll_body)
        colab_group_layout = QVBoxLayout(self._colab_group)
        colab_group_layout.setContentsMargins(0, 0, 0, 0)
        colab_group_layout.setSpacing(8)

        self._notebook_caption = QLabel("Colab Notebook URL", self._colab_group)
        self._notebook_caption.setWordWrap(True)
        self._notebook_caption.setFont(ui_font(9, QFont.Weight.Bold))
        colab_group_layout.addWidget(self._notebook_caption)

        self.notebook_input = QLineEdit(settings.colab_notebook_url, self._colab_group)
        self.notebook_input.setMinimumWidth(0)
        self.notebook_input.setFont(ui_font(10))
        self.notebook_input.setPlaceholderText("https://colab.research.google.com/drive/...")
        self.notebook_input.returnPressed.connect(self._on_save)
        colab_group_layout.addWidget(self.notebook_input)

        self._sync_caption = QLabel("Drive Auto-Sync JSON", self._colab_group)
        self._sync_caption.setWordWrap(True)
        self._sync_caption.setFont(ui_font(9, QFont.Weight.Bold))
        colab_group_layout.addWidget(self._sync_caption)

        sync_row = QHBoxLayout()
        sync_row.setContentsMargins(0, 0, 0, 0)
        sync_row.setSpacing(8)

        self.sync_file_input = QLineEdit(settings.gateway_sync_file, self._colab_group)
        self.sync_file_input.setMinimumWidth(0)
        self.sync_file_input.setFont(ui_font(10))
        self.sync_file_input.setPlaceholderText(r"G:\My Drive\IMA\gateway_endpoint.json")
        self.sync_file_input.returnPressed.connect(self._on_save)
        sync_row.addWidget(self.sync_file_input, 1)

        self.sync_now_btn = QPushButton("Sync Now", self._colab_group)
        self.sync_now_btn.setMinimumHeight(36)
        self.sync_now_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.sync_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sync_now_btn.setToolTip("Read the Drive Auto-Sync JSON right now and reconnect")
        self.sync_now_btn.clicked.connect(self._on_sync_now)
        sync_row.addWidget(self.sync_now_btn)
        colab_group_layout.addLayout(sync_row)
        fields_col.addWidget(self._colab_group)

        self._voice_divider = QFrame(self._scroll_body)
        self._voice_divider.setFixedHeight(1)
        fields_col.addSpacing(2)
        fields_col.addWidget(self._voice_divider)
        fields_col.addSpacing(2)

        self._voice_caption = QLabel("Voice", self._scroll_body)
        self._voice_caption.setWordWrap(True)
        self._voice_caption.setFont(ui_font(9, QFont.Weight.Bold))
        fields_col.addWidget(self._voice_caption)

        self.tts_provider_combo = _NoWheelComboBox(self._scroll_body)
        self.tts_provider_combo.setMinimumHeight(34)
        self.tts_provider_combo.setFont(ui_font(10))
        self.tts_provider_combo.addItem("Auto (Pocket TTS → Kokoro)", "auto")
        self.tts_provider_combo.addItem("Pocket TTS (CPU)", "pocket")
        self.tts_provider_combo.addItem("Kokoro (CPU)", "kokoro")
        self.tts_provider_combo.addItem("Chatterbox (Local)", "chatterbox")
        self.tts_provider_combo.addItem("Edge TTS (Free Cloud)", "edge")
        self.tts_provider_combo.addItem("Gemini TTS (API Key)", "gemini")
        self.tts_provider_combo.addItem("Local Only (Offline)", "local")
        self.tts_provider_combo.currentIndexChanged.connect(self._on_tts_provider_changed)
        fields_col.addWidget(self.tts_provider_combo)

        self._chatterbox_group = QWidget(self._scroll_body)
        cb_layout = QVBoxLayout(self._chatterbox_group)
        cb_layout.setContentsMargins(0, 2, 0, 2)
        cb_layout.setSpacing(6)

        self.chatterbox_variant_combo = _NoWheelComboBox(self._chatterbox_group)
        self.chatterbox_variant_combo.setMinimumHeight(34)
        self.chatterbox_variant_combo.setFont(ui_font(10))
        self.chatterbox_variant_combo.addItem("Turbo (350M)", "turbo")
        self.chatterbox_variant_combo.addItem("Standard (500M)", "standard")
        self.chatterbox_variant_combo.setToolTip("Select Chatterbox model variant")
        cb_layout.addWidget(self.chatterbox_variant_combo)

        cb_prompt_row = QHBoxLayout()
        cb_prompt_row.setContentsMargins(0, 0, 0, 0)
        cb_prompt_row.setSpacing(8)
        self.chatterbox_prompt_input = QLineEdit(self._chatterbox_group)
        self.chatterbox_prompt_input.setMinimumHeight(34)
        self.chatterbox_prompt_input.setFont(ui_font(10))
        self.chatterbox_prompt_input.setPlaceholderText("Optional reference WAV (5-10s) for cloning")
        cb_prompt_row.addWidget(self.chatterbox_prompt_input, 1)

        self.chatterbox_browse_btn = QPushButton("Browse...", self._chatterbox_group)
        self.chatterbox_browse_btn.setMinimumHeight(34)
        self.chatterbox_browse_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.chatterbox_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chatterbox_browse_btn.clicked.connect(self._on_browse_chatterbox_prompt)
        cb_prompt_row.addWidget(self.chatterbox_browse_btn)
        cb_layout.addLayout(cb_prompt_row)
        fields_col.addWidget(self._chatterbox_group)

        voice_row = QHBoxLayout()
        voice_row.setContentsMargins(0, 0, 0, 0)
        voice_row.setSpacing(8)

        self.pocket_voice_combo = _NoWheelComboBox(self._scroll_body)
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

        self.edge_voice_combo = _NoWheelComboBox(self._scroll_body)
        self.edge_voice_combo.setEditable(False)
        self.edge_voice_combo.setMinimumHeight(34)
        self.edge_voice_combo.setFont(ui_font(10))
        for label, voice_id in (
            ("Ava (Warm, Multilingual)", "en-US-AvaMultilingualNeural"),
            ("Emma (Expressive, Multilingual)", "en-US-EmmaMultilingualNeural"),
            ("Aria (Clear, Conversational)", "en-US-AriaNeural"),
            ("Jenny (Friendly)", "en-US-JennyNeural"),
            ("Andrew (Warm Male, Multilingual)", "en-US-AndrewMultilingualNeural"),
            ("Brian (Natural Male, Multilingual)", "en-US-BrianMultilingualNeural"),
        ):
            self.edge_voice_combo.addItem(label, voice_id)
        self.edge_voice_combo.setToolTip("Select Edge Neural TTS voice")
        voice_row.addWidget(self.edge_voice_combo, 1)

        self.preview_voice_btn = QPushButton("Preview", self._scroll_body)
        self.preview_voice_btn.setMinimumHeight(34)
        self.preview_voice_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.preview_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_voice_btn.setToolTip("Hear IMA speak with this voice")
        self.preview_voice_btn.clicked.connect(self._on_preview_voice)
        voice_row.addWidget(self.preview_voice_btn)
        fields_col.addLayout(voice_row)
        body_layout.addLayout(fields_col)

        self._appearance_divider = QFrame(self._scroll_body)
        self._appearance_divider.setFixedHeight(1)
        body_layout.addWidget(self._appearance_divider)

        # Appearance row with Dark / Light segmented pill toggle
        theme_row = QHBoxLayout()
        theme_row.setSpacing(10)
        self.theme_hint = QLabel("Appearance", self._scroll_body)
        self.theme_hint.setFont(ui_font(10, QFont.Weight.DemiBold))
        theme_row.addWidget(self.theme_hint)
        theme_row.addStretch(1)

        self._theme_segment = QFrame(self._scroll_body)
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
        body_layout.addLayout(theme_row)

        # Feature & Privacy Checkboxes
        checks_col = QVBoxLayout()
        checks_col.setContentsMargins(0, 2, 0, 2)
        checks_col.setSpacing(6)

        self.guide_overlay_cb = QCheckBox("Guide Mode annotations", self._scroll_body)
        self.guide_overlay_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.guide_overlay_cb.setChecked(bool(settings.guide_overlay_enabled))
        checks_col.addWidget(self.guide_overlay_cb)

        self.instant_commands_cb = QCheckBox("Instant voice commands", self._scroll_body)
        self.instant_commands_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.instant_commands_cb.setChecked(bool(settings.instant_commands_enabled))
        checks_col.addWidget(self.instant_commands_cb)

        security_tier_col = QVBoxLayout()
        security_tier_col.setContentsMargins(0, 4, 0, 2)
        security_tier_col.setSpacing(4)

        security_tier_row = QHBoxLayout()
        security_tier_row.setContentsMargins(0, 0, 0, 0)
        security_tier_row.setSpacing(8)
        self._security_tier_caption = QLabel("Security Tier", self._scroll_body)
        self._security_tier_caption.setFont(ui_font(9, QFont.Weight.Bold))
        security_tier_row.addWidget(self._security_tier_caption)

        self.security_tier_combo = _NoWheelComboBox(self._scroll_body)
        self.security_tier_combo.setMinimumHeight(32)
        self.security_tier_combo.setFont(ui_font(9, QFont.Weight.Medium))
        for label, tier_id in SECURITY_TIER_OPTIONS:
            self.security_tier_combo.addItem(label, tier_id)
        self.security_tier_combo.currentIndexChanged.connect(self._on_security_tier_changed)
        security_tier_row.addWidget(self.security_tier_combo, 1)
        security_tier_col.addLayout(security_tier_row)

        self.security_tier_hint = QLabel("", self._scroll_body)
        self.security_tier_hint.setWordWrap(True)
        self.security_tier_hint.setMinimumWidth(0)
        self.security_tier_hint.setFont(ui_font(8, QFont.Weight.Normal))
        security_tier_col.addWidget(self.security_tier_hint)
        checks_col.addLayout(security_tier_col)

        self.local_only_cb = QCheckBox("Local-only privacy", self._scroll_body)
        self.local_only_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.local_only_cb.setChecked(bool(settings.local_only_privacy))
        checks_col.addWidget(self.local_only_cb)

        self.telemetry_cb = QCheckBox("Speed telemetry", self._scroll_body)
        self.telemetry_cb.setFont(ui_font(9, QFont.Weight.Medium))
        self.telemetry_cb.setChecked(bool(settings.telemetry_enabled))
        checks_col.addWidget(self.telemetry_cb)

        body_layout.addLayout(checks_col)
        body_layout.addStretch(1)

        self._scroll_area.setWidget(self._scroll_body)
        root.addWidget(self._scroll_area, 1)

        self._footer_divider = QFrame(self)
        self._footer_divider.setFixedHeight(1)
        root.addWidget(self._footer_divider)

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

    def _sync_margins(self) -> None:
        inset = 0 if (self._native_dwm or self._use_native_dwm) else self.SHADOW_INSET
        self._root_layout.setContentsMargins(
            inset + 22,
            inset + 18,
            inset + 22,
            inset + 18,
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
            material="mica",
            dark=(self._theme == GlassTheme.DARK),
            reduce_transparency=self._reduce_transparency,
            border_color=border_hex,
        )
        self._sync_margins()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_backend_widgets()
        self._refresh_styles()
        if self.isVisible() or self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            self._apply_backdrop()
        self.update()

    def _clamp_to_screen(self) -> None:
        anchor = QPoint(self.x() + self.width() // 2, self.y() + self.height() // 2)
        left, top, right, bottom = screen_work_area(anchor)
        avail_h = max(380, bottom - top)
        max_h = max(380, min(620, avail_h - 80))
        self.setMaximumHeight(max_h)
        desired_h = min(max(380, self.sizeHint().height()), max_h)
        self.resize(self.width(), desired_h)
        new_x = max(left + 12, min(self.x(), right - self.width() - 12))
        new_y = max(top + 12, min(self.y(), bottom - self.height() - 12))
        if new_x != self.x() or new_y != self.y():
            self.move(new_x, new_y)

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._apply_backdrop()
        self._clamp_to_screen()

    def set_connected(self, connected: bool, gpu_name: str = "") -> None:
        self._connected = connected
        if connected:
            full_label = f"Connected · {gpu_name}" if gpu_name else "Connected"
            elided = self.status_label.fontMetrics().elidedText(
                full_label,
                Qt.TextElideMode.ElideRight,
                186,
            )
            self.status_label.setText(elided)
            self.status_label.setToolTip(full_label)
            self._diagnostic = ""
            self.diagnostic_label.setText("")
            self.diagnostic_label.setVisible(False)
        else:
            self.status_label.setText("Offline")
            self.status_label.setToolTip("")
            self.diagnostic_label.setVisible(bool(self._diagnostic))
        self._refresh_backend_widgets()
        self._refresh_styles()
        self._clamp_to_screen()
        self.update()

    def set_diagnostic(self, message: str) -> None:
        clean = (message or "").strip()
        self._diagnostic = clean
        if clean:
            self.diagnostic_label.setText(clean)
            self.diagnostic_label.setVisible(True)
        else:
            self.diagnostic_label.setText("")
            self.diagnostic_label.setVisible(False)
        self._clamp_to_screen()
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

        cb_variant = (getattr(self._settings, "chatterbox_variant", "turbo") or "turbo").strip().lower()
        cb_idx = self.chatterbox_variant_combo.findData(cb_variant)
        self.chatterbox_variant_combo.blockSignals(True)
        self.chatterbox_variant_combo.setCurrentIndex(cb_idx if cb_idx >= 0 else 0)
        self.chatterbox_variant_combo.blockSignals(False)
        self.chatterbox_prompt_input.setText(
            (getattr(self._settings, "chatterbox_voice_prompt", "") or "").strip()
        )
        self._update_tts_field_visibility()

        cur_voice = (getattr(self._settings, "pocket_tts_voice", "alba") or "alba").strip()
        v_idx = self.pocket_voice_combo.findData(cur_voice)
        if v_idx < 0:
            self.pocket_voice_combo.addItem(cur_voice, cur_voice)
            v_idx = self.pocket_voice_combo.findData(cur_voice)
        self.pocket_voice_combo.blockSignals(True)
        self.pocket_voice_combo.setCurrentIndex(v_idx if v_idx >= 0 else 0)
        self.pocket_voice_combo.blockSignals(False)

        cur_edge_voice = (
            getattr(self._settings, "edge_tts_voice", "en-US-AvaMultilingualNeural")
            or "en-US-AvaMultilingualNeural"
        ).strip()
        e_idx = self.edge_voice_combo.findData(cur_edge_voice)
        if e_idx < 0:
            self.edge_voice_combo.addItem(cur_edge_voice, cur_edge_voice)
            e_idx = self.edge_voice_combo.findData(cur_edge_voice)
        self.edge_voice_combo.blockSignals(True)
        self.edge_voice_combo.setCurrentIndex(e_idx if e_idx >= 0 else 0)
        self.edge_voice_combo.blockSignals(False)

        self.vlm_model_combo.blockSignals(True)
        self.vlm_model_combo.setCurrentText(
            (getattr(self._settings, "vlm_model", "Qwen/Qwen2.5-VL-7B-Instruct") or "Qwen/Qwen2.5-VL-7B-Instruct").strip()
        )
        self.vlm_model_combo.blockSignals(False)

        self._sync_provider_preset_from_url(self._settings.gateway_url, preserve_model=True)

        self.opencode_model_combo.blockSignals(True)
        self.opencode_model_combo.setCurrentText(
            (getattr(self._settings, "opencode_model", "opencode/deepseek-v4.1-flash-free") or "opencode/deepseek-v4.1-flash-free").strip()
        )
        self.opencode_model_combo.blockSignals(False)

        cur_tier = normalize_security_tier(getattr(self._settings, "security_tier", "balanced"))
        tier_idx = self.security_tier_combo.findData(cur_tier)
        self.security_tier_combo.blockSignals(True)
        self.security_tier_combo.setCurrentIndex(tier_idx if tier_idx >= 0 else 1)
        self.security_tier_combo.blockSignals(False)
        self._update_security_tier_hint()

        env_has_key = bool(
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not (self._settings.gemini_api_key or "").strip() and env_has_key:
            self.gemini_key_input.setPlaceholderText("Using GEMINI_API_KEY from environment")
        else:
            self.gemini_key_input.setPlaceholderText("AIza... (or set GEMINI_API_KEY env var)")

        self._update_backend_field_visibility()

    def _current_provider_preset(self) -> dict[str, object]:
        preset_id = str(self.provider_preset_combo.currentData() or "opencode_zen")
        return _get_openai_provider_preset(preset_id)

    def _populate_vlm_models_for_preset(
        self, preset: dict[str, object], *, preserve_current: bool
    ) -> None:
        current = self.vlm_model_combo.currentText().strip()
        models = tuple(str(m) for m in (preset.get("models") or ()))
        if preset["id"] == "custom":
            if not preserve_current:
                return
            items = (*OPENCODE_FREE_VISION_MODELS, "Qwen/Qwen2.5-VL-7B-Instruct")
        else:
            items = models
        self.vlm_model_combo.blockSignals(True)
        self.vlm_model_combo.clear()
        for m_id in items:
            self.vlm_model_combo.addItem(m_id)
        if preserve_current and current:
            self.vlm_model_combo.setCurrentText(current)
        elif items:
            self.vlm_model_combo.setCurrentText(items[0])
        self.vlm_model_combo.blockSignals(False)

    def _sync_provider_preset_from_url(self, raw_url: str, *, preserve_model: bool = True) -> None:
        preset_id = _detect_openai_provider_preset(raw_url)
        p_idx = self.provider_preset_combo.findData(preset_id)
        self.provider_preset_combo.blockSignals(True)
        self.provider_preset_combo.setCurrentIndex(p_idx if p_idx >= 0 else 0)
        self.provider_preset_combo.blockSignals(False)
        self._populate_vlm_models_for_preset(
            _get_openai_provider_preset(preset_id),
            preserve_current=preserve_model,
        )

    def _on_provider_preset_changed(self, _index: int) -> None:
        preset = self._current_provider_preset()
        p_url = str(preset.get("url") or "").strip()
        if p_url:
            self.url_input.setText(p_url)
        self._populate_vlm_models_for_preset(preset, preserve_current=(preset["id"] == "custom"))
        self._update_backend_field_visibility()

    def _update_backend_field_visibility(self) -> None:
        mode = str(self.backend_mode_combo.currentData() or "auto")
        if mode == "opencode_cli":
            self._opencode_group.setVisible(True)
            self._gemini_group.setVisible(False)
            self._gateway_group.setVisible(False)
            self._colab_group.setVisible(False)
            self.launch_btn.setVisible(False)
        elif mode == "gemini":
            self._opencode_group.setVisible(False)
            self._gemini_group.setVisible(True)
            self._gateway_group.setVisible(False)
            self._colab_group.setVisible(False)
            self.launch_btn.setVisible(False)
        elif mode == "openai_compatible":
            self._opencode_group.setVisible(False)
            self._gemini_group.setVisible(False)
            self._gateway_group.setVisible(True)
            self._colab_group.setVisible(False)
            self.launch_btn.setVisible(False)

            preset = self._current_provider_preset()
            is_named = preset["id"] != "custom"
            self._provider_caption.setVisible(True)
            self.provider_preset_combo.setVisible(True)
            self._url_caption.setVisible(not is_named)
            self.url_input.setVisible(not is_named)
            self.opencode_preset_btn.setVisible(not is_named)

            if is_named:
                self._vlm_model_caption.setText("Model")
                self._token_caption.setText(str(preset["key_label"]))
                hint = str(preset.get("hint") or "")
                self.provider_hint_label.setText(hint)
                self.provider_hint_label.setVisible(bool(hint))
                if (
                    preset["id"] == "opencode_zen"
                    and not self.token_input.text().strip()
                    and self._settings.resolve_gateway_token()
                ):
                    self.token_input.setPlaceholderText("Using API key from OpenCode auth.json / env")
                else:
                    self.token_input.setPlaceholderText(str(preset["key_placeholder"]))
            else:
                self._url_caption.setText("API URL")
                self.url_input.setPlaceholderText("http://localhost:11434/v1")
                self._vlm_model_caption.setText("Model ID")
                self._token_caption.setText(str(preset["key_label"]))
                self.token_input.setPlaceholderText(str(preset["key_placeholder"]))
                self.provider_hint_label.setText("")
                self.provider_hint_label.setVisible(False)

            self.token_toggle_btn.setToolTip("Hide API key" if self._token_visible else "Show API key")
            self.token_toggle_btn.setAccessibleName("Toggle API key visibility")
        elif mode == "colab":
            self._opencode_group.setVisible(False)
            self._gemini_group.setVisible(False)
            self._gateway_group.setVisible(True)
            self._colab_group.setVisible(True)
            self.launch_btn.setVisible(True)

            self._provider_caption.setVisible(False)
            self.provider_preset_combo.setVisible(False)
            self.provider_hint_label.setVisible(False)
            self._url_caption.setText("Gateway URL")
            self._url_caption.setVisible(True)
            self.url_input.setVisible(True)
            self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
            self._vlm_model_caption.setText("Model ID")
            self.opencode_preset_btn.setVisible(True)
            self._token_caption.setText("Colab Bearer Token")
            self.token_input.setPlaceholderText("256-bit Bearer Token")
            self.token_toggle_btn.setToolTip("Hide token" if self._token_visible else "Show token")
            self.token_toggle_btn.setAccessibleName("Toggle bearer token visibility")
        else:  # auto
            self._opencode_group.setVisible(False)
            self._gemini_group.setVisible(True)
            self._gateway_group.setVisible(True)
            self._colab_group.setVisible(True)
            self.launch_btn.setVisible(True)

            self._provider_caption.setVisible(False)
            self.provider_preset_combo.setVisible(False)
            self.provider_hint_label.setVisible(False)
            self._url_caption.setText("API / Gateway URL")
            self._url_caption.setVisible(True)
            self.url_input.setVisible(True)
            self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
            self._vlm_model_caption.setText("Model ID")
            self.opencode_preset_btn.setVisible(True)
            self._token_caption.setText("API Key")
            self.token_input.setPlaceholderText("API key or Colab token")
            self.token_toggle_btn.setToolTip("Hide API key" if self._token_visible else "Show API key")
            self.token_toggle_btn.setAccessibleName("Toggle API key visibility")
        self._clamp_to_screen()

    def _on_backend_mode_changed(self, _index: int) -> None:
        self._update_backend_field_visibility()

    def _update_tts_field_visibility(self) -> None:
        provider = str(self.tts_provider_combo.currentData() or "auto")
        self._chatterbox_group.setVisible(provider == "chatterbox")
        self.edge_voice_combo.setVisible(provider == "edge")
        self.pocket_voice_combo.setVisible(provider != "edge")
        self._clamp_to_screen()

    def _on_tts_provider_changed(self, _index: int) -> None:
        self._update_tts_field_visibility()

    def _update_security_tier_hint(self) -> None:
        tier = normalize_security_tier(str(self.security_tier_combo.currentData() or "balanced"))
        self.security_tier_hint.setText(SECURITY_TIER_HINTS[tier])

    def _on_security_tier_changed(self, _index: int) -> None:
        self._update_security_tier_hint()
        self._clamp_to_screen()

    def _on_browse_chatterbox_prompt(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Reference Audio for Voice Cloning",
            self.chatterbox_prompt_input.text().strip() or "",
            "Audio Files (*.wav *.flac *.mp3 *.m4a)",
        )
        if path:
            self.chatterbox_prompt_input.setText(path)

    def _on_vlm_model_changed(self, text: str) -> None:
        clean = (text or "").strip()
        if clean not in OPENCODE_FREE_VISION_MODELS:
            return
        cur_url = self.url_input.text().strip().lower()
        if not cur_url or "trycloudflare.com" in cur_url or "ngrok" in cur_url:
            self.url_input.setText("https://opencode.ai/zen/v1")
        self._sync_provider_preset_from_url(self.url_input.text(), preserve_model=True)
        oc_idx = self.backend_mode_combo.findData("openai_compatible")
        if oc_idx >= 0 and self.backend_mode_combo.currentData() != "openai_compatible":
            self.backend_mode_combo.setCurrentIndex(oc_idx)
        else:
            self._update_backend_field_visibility()

    def _apply_opencode_zen_preset(self) -> None:
        oc_idx = self.backend_mode_combo.findData("opencode_cli")
        if oc_idx >= 0:
            self.backend_mode_combo.setCurrentIndex(oc_idx)
        cur_model = self.vlm_model_combo.currentText().strip()
        chosen = cur_model if cur_model in OPENCODE_FREE_VISION_MODELS else OPENCODE_FREE_VISION_MODELS[0]
        self.opencode_model_combo.blockSignals(True)
        self.opencode_model_combo.setCurrentText(f"opencode/{chosen}" if "/" not in chosen else chosen)
        self.opencode_model_combo.blockSignals(False)

    def sync_from_settings(self) -> None:
        self.url_input.setText(self._settings.gateway_url)
        self.token_input.setText(self._settings.gateway_token)
        self._refresh_backend_widgets()
        self.gemini_model_input.setText(self._settings.gemini_model)
        self.gemini_key_input.setText(self._settings.gemini_api_key)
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
        mode = str(self.backend_mode_combo.currentData() or "auto")
        noun = "token" if mode == "colab" else "API key"
        self.token_toggle_btn.setToolTip(f"Hide {noun}" if self._token_visible else f"Show {noun}")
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
        if provider == "edge":
            voice = str(
                self.edge_voice_combo.currentData()
                or self.edge_voice_combo.currentText()
                or "en-US-AvaMultilingualNeural"
            ).strip()
        else:
            voice = str(
                self.pocket_voice_combo.currentData()
                or self.pocket_voice_combo.currentText()
                or "alba"
            ).strip()
        self.voice_preview_requested.emit(provider, voice)

    def _on_save(self) -> None:
        url = self.url_input.text().strip()
        token = self.token_input.text().strip()
        mode = str(self.backend_mode_combo.currentData() or "auto")
        if mode in ("auto", "gemini", "opencode_cli", "openai_compatible", "colab"):
            self._settings.backend_mode = mode  # type: ignore[assignment]
        if mode == "openai_compatible":
            p_url = str(self._current_provider_preset().get("url") or "").strip()
            if p_url:
                url = p_url
                self.url_input.setText(p_url)
                self._settings.gateway_url = p_url
        self._settings.opencode_model = (
            self.opencode_model_combo.currentText().strip() or "opencode/deepseek-v4.1-flash-free"
        )
        self._settings.tts_provider = str(self.tts_provider_combo.currentData() or "auto")
        self._settings.chatterbox_variant = str(self.chatterbox_variant_combo.currentData() or "turbo")
        self._settings.chatterbox_voice_prompt = self.chatterbox_prompt_input.text().strip()
        self._settings.pocket_tts_voice = str(
            self.pocket_voice_combo.currentData() or self.pocket_voice_combo.currentText() or "alba"
        ).strip()
        self._settings.edge_tts_voice = str(
            self.edge_voice_combo.currentData()
            or self.edge_voice_combo.currentText()
            or "en-US-AvaMultilingualNeural"
        ).strip()
        self._settings.vlm_model = self.vlm_model_combo.currentText().strip() or "Qwen/Qwen2.5-VL-7B-Instruct"
        self._settings.gemini_model = self.gemini_model_input.text().strip() or "gemini-3.5-flash-lite"
        self._settings.gemini_api_key = self.gemini_key_input.text().strip()
        self._settings.colab_notebook_url = self.notebook_input.text().strip()
        self._settings.gateway_sync_file = self.sync_file_input.text().strip()

        was_local_only = bool(self._settings.local_only_privacy)
        now_local_only = self.local_only_cb.isChecked()
        selected_tier = str(self.security_tier_combo.currentData() or "balanced")
        apply_security_tier_to_settings(self._settings, selected_tier)
        self._settings.guide_overlay_enabled = self.guide_overlay_cb.isChecked()
        self._settings.instant_commands_enabled = self.instant_commands_cb.isChecked()
        self._settings.local_only_privacy = now_local_only
        if now_local_only:
            self._settings.allow_cloud_tts = False
        elif was_local_only or self._settings.tts_provider in ("edge", "gemini"):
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
        self.mascot_badge.setPixmap(
            render_mascot_pixmap(expr, size=32, device_pixel_ratio=dpr)
        )
        self.mascot_badge.setStyleSheet("background: transparent; border: none;")

        self.heading_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.ccu_label.setStyleSheet(
            f"color: {pal.ink_3}; background: transparent; border: none;"
        )
        divider_css = f"background: {pal.hairline}; border: none;"
        self._header_divider.setStyleSheet(divider_css)
        self._voice_divider.setStyleSheet(divider_css)
        self._appearance_divider.setStyleSheet(divider_css)
        self._footer_divider.setStyleSheet(divider_css)
        self._backend_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._opencode_model_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._gemini_model_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._gemini_key_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._provider_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._url_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._token_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._vlm_model_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.provider_hint_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self._notebook_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._sync_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._voice_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self._security_tier_caption.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
        self.security_tier_hint.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.theme_hint.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")

        if self._connected:
            pill_bg = "rgba(56, 189, 248, 0.14)" if dark else "rgba(2, 132, 199, 0.10)"
            self.status_label.setStyleSheet(
                f"color: {pal.cyan_ink}; background: {pill_bg}; "
                "border: none; border-radius: 9px; padding: 4px 10px;"
            )
        else:
            offline_bg = "rgba(255, 255, 255, 0.06)" if dark else "rgba(15, 23, 42, 0.05)"
            self.status_label.setStyleSheet(
                f"color: {pal.ink_3}; background: {offline_bg}; "
                "border: none; border-radius: 9px; padding: 4px 10px;"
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
        self.chatterbox_prompt_input.setStyleSheet(input_css)

        combo_css = (
            f"QComboBox {{ color: {pal.ink}; background: {pal.well_bg}; "
            f"border: 1px solid {pal.well_rim}; border-radius: 8px; padding: 7px 30px 7px 12px; }}"
            f"QComboBox:focus {{ border-color: {MASCOT_PURPLE}; }}"
            f"QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right; "
            f"width: 24px; border: none; }}"
            f"QComboBox::down-arrow {{ image: none; width: 0px; height: 0px; border: none; }}"
            f"QComboBox QAbstractItemView {{ background: {pal.raised_bg}; color: {pal.ink}; "
            f"border: 1px solid {pal.well_rim}; selection-background-color: {MASCOT_PURPLE}; "
            f"selection-color: #FFFFFF; }}"
        )
        for combo in (
            self.backend_mode_combo,
            self.provider_preset_combo,
            self.opencode_model_combo,
            self.vlm_model_combo,
            self.tts_provider_combo,
            self.chatterbox_variant_combo,
            self.pocket_voice_combo,
            self.edge_voice_combo,
            self.security_tier_combo,
        ):
            combo.setStyleSheet(combo_css)
            combo.set_chevron_color(pal.ink_2)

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
        self.opencode_preset_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="6px 12px"))
        self.preview_voice_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="6px 12px"))
        self.chatterbox_browse_btn.setStyleSheet(secondary_btn_qss(pal, radius=8, padding="6px 12px"))
        self.header_close_btn.setStyleSheet(
            ghost_btn_qss(pal, radius=8, padding="2px")
            + f"QPushButton {{ background: transparent; color: {pal.ink_2}; border: none; }}"
        )
        self._scroll_body.setStyleSheet("background: transparent;")
        scroll_handle = "#3A3D45" if dark else "#CBD5E1"
        scroll_hover = "#525763" if dark else "#94A3B8"
        self._scroll_area.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px 0; }"
            f"QScrollBar::handle:vertical {{ background: {scroll_handle}; border-radius: 3px; min-height: 24px; }}"
            f"QScrollBar::handle:vertical:hover {{ background: {scroll_hover}; }}"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )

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
                    accent_color=None,
                    accent_height=0.0,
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
        else:
            inset = 0.0 if self._use_native_dwm else float(self.SHADOW_INSET)
            radius = 0.0 if self._use_native_dwm else self.PANEL_RADIUS
            paint_studio_card(
                painter,
                rect,
                pal,
                radius=radius,
                shadow_inset=inset,
                accent_color=None,
                accent_height=0.0,
            )
        painter.end()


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
        self._privacy_action: QAction | None = None
        self._autostart_action: QAction | None = None

        if QSystemTrayIcon.isSystemTrayAvailable():
            icon = QIcon(render_mascot_pixmap(MascotExpression.NEUTRAL, size=32))
            self._tray = QSystemTrayIcon(icon, self)
            self._tray.setToolTip("IMA · Desktop Companion")
            self._menu = QMenu()

            self._uptime_action = self._menu.addAction("Colab Session: Offline (00:00)")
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

    def show_connected_toast(self, gpu_name: str = "") -> None:
        if self._tray is not None:
            detail = f"GPU ready ({gpu_name})" if gpu_name else "Colab GPU gateway is online."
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
            self._tray.setToolTip(f"IMA · Desktop Companion\n{status_text}")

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
