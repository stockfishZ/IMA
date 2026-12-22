"""Two-pane, four-tab Skydive SettingsDialog for AI backends, voice, safety, and system."""

from __future__ import annotations

import inspect
import os

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ima.config import (
    ImaSettings,
    apply_security_tier_to_settings,
    normalize_security_tier,
)
from ima.models import GlassTheme, MascotExpression
from ima.ui.mascot_assets import (
    detect_windows_accessibility,
    get_palette,
    paint_studio_card,
    render_mascot_pixmap,
    render_svg_icon,
    screen_work_area,
    ui_font,
)
from ima.ui.settings_presets import (
    BACKEND_MODE_OPTIONS,
    OPENAI_PROVIDER_PRESETS,
    OPENCODE_FREE_VISION_MODELS,
    SECURITY_TIER_HINTS,
    SECURITY_TIER_OPTIONS,
    _NoWheelComboBox,
    _WidthLockedScrollArea,
    _detect_openai_provider_preset,
    _get_openai_provider_preset,
)
from ima.ui.settings_widgets import (
    ACCENT_BLUE,
    ACCENT_BLUE_HOVER,
    ACCENT_BLUE_PRESSED,
    AMBER_TONE,
    ICON_AUTO,
    ICON_BOLT,
    ICON_BRAIN,
    ICON_CLOUD,
    ICON_KEY,
    ICON_LOCK,
    ICON_MIC,
    ICON_SHIELD,
    ICON_SLIDERS,
    ICON_SPARK,
    ICON_TERMINAL,
    AutoHeightStackedWidget,
    NavRailButton,
    PresetChip,
    ProviderTile,
    SecurityTierCard,
    SkydivePalette,
    SkydiveSwitch,
    StatusLedDot,
    VoiceEnginePill,
    get_skydive_palette,
    make_switch_card_row,
    paint_skydive_window,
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

_TAB_META: tuple[tuple[str, str, str], ...] = (
    ("Brain & Models", "Choose your AI provider, endpoint, and model.", ICON_BRAIN),
    ("Voice & Mic", "Pick a speech engine and audition voices live.", ICON_MIC),
    ("Safety & Control", "Set approval tiers, annotations, and privacy.", ICON_SHIELD),
    ("Overlay & System", "Appearance theme, focus aura, and telemetry.", ICON_SLIDERS),
)

_PROVIDER_TILES: tuple[tuple[str, str, str, str], ...] = (
    ("auto", "Auto", "Smart pick", ICON_AUTO),
    ("gemini", "Gemini", "API key", ICON_SPARK),
    ("opencode_cli", "OpenCode", "Local CLI", ICON_TERMINAL),
    ("openai_compatible", "API Key", "OpenAI-compat", ICON_KEY),
    ("colab", "Colab GPU", "Remote tunnel", ICON_CLOUD),
)

_VOICE_PILLS: tuple[tuple[str, str, str], ...] = (
    ("chatterbox", "Chatterbox", "Local voice clone"),
    ("pocket", "Pocket CPU", "Fast offline"),
    ("kokoro", "Kokoro", "Warm CPU voice"),
    ("edge", "Edge Cloud", "Free neural TTS"),
    ("gemini", "Gemini TTS", "API key speech"),
    ("local", "Local Only", "System offline"),
)

_PRESET_CHIP_LABELS: tuple[tuple[str, str], ...] = (
    ("opencode_zen", "OpenCode Zen"),
    ("deepseek", "DeepSeek"),
    ("openai", "OpenAI"),
    ("groq", "Groq"),
    ("openrouter", "OpenRouter"),
    ("custom", "Custom"),
)

_SECURITY_TIER_CARDS: tuple[tuple[str, str, str, str, str], ...] = (
    ("strict", "Strict", "Ask every action", ICON_LOCK, "#38BDF8"),
    ("balanced", "Balanced", "Tier-1 auto", ICON_SHIELD, ACCENT_BLUE),
    ("turbo", "Turbo", "Auto type & edit", ICON_BOLT, AMBER_TONE),
)


class SettingsDialog(QDialog):
    """Two-pane, four-tab Skydive Settings dialog for IMA backends, voice, safety, and system."""

    gateway_updated = Signal(str, str)
    settings_updated = Signal()
    sync_now_requested = Signal()
    theme_changed = Signal(object)  # GlassTheme
    colab_launch_requested = Signal()
    voice_preview_requested = Signal(str, str)  # (provider, pocket_voice)

    SHADOW_INSET = 10
    PANEL_RADIUS = 14.0
    RAIL_WIDTH = 182
    WINDOW_WIDTH = 760
    TARGET_HEIGHT = 568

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
        self.aura_enabled: bool = bool(getattr(settings, "aura_enabled", True))
        self._active_tab = 0
        self._switch_descs: list[QLabel] = []
        self._switch_cards: list[QFrame] = []
        self._section_captions: list[QLabel] = []

        self.setWindowTitle("IMA · Desktop Companion Settings")
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        if not self._use_native_dwm:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedWidth(self.WINDOW_WIDTH)

        self._root_layout = QHBoxLayout(self)
        self._root_layout.setSpacing(0)
        self._sync_margins()

        self._build_rail()
        self._build_main_pane()

        self._switch_tab(0)
        self._refresh_backend_widgets()
        self._refresh_styles()
        self.resize(self.WINDOW_WIDTH, self.TARGET_HEIGHT)

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------

    def _build_rail(self) -> None:
        self._rail = QWidget(self)
        self._rail.setFixedWidth(self.RAIL_WIDTH)
        rail_lay = QVBoxLayout(self._rail)
        rail_lay.setContentsMargins(14, 18, 14, 16)
        rail_lay.setSpacing(6)

        # Brand header: exact #2563EB Cloud Blob mascot + IMA / SETTINGS
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(4, 0, 4, 0)
        brand_row.setSpacing(10)

        self.mascot_badge = QLabel(self._rail)
        self.mascot_badge.setFixedSize(36, 36)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_row.addWidget(self.mascot_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        brand_text = QVBoxLayout()
        brand_text.setContentsMargins(0, 0, 0, 0)
        brand_text.setSpacing(0)
        self._brand_title = QLabel("IMA", self._rail)
        self._brand_title.setFont(ui_font(12, QFont.Weight.Bold))
        self._brand_sub = QLabel("SETTINGS", self._rail)
        self._brand_sub.setFont(ui_font(7, QFont.Weight.Bold))
        brand_text.addWidget(self._brand_title)
        brand_text.addWidget(self._brand_sub)
        brand_row.addLayout(brand_text, 1)
        rail_lay.addLayout(brand_row)
        rail_lay.addSpacing(14)

        # 4 exclusive nav buttons
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[NavRailButton] = []
        for idx, (title, _sub, icon_svg) in enumerate(_TAB_META):
            btn = NavRailButton(title, icon_svg, self._rail)
            btn.clicked.connect(lambda _checked=False, i=idx: self._switch_tab(i))
            self.nav_group.addButton(btn, idx)
            self.nav_buttons.append(btn)
            rail_lay.addWidget(btn)

        rail_lay.addStretch(1)

        # Bottom live status card
        self._status_card = QFrame(self._rail)
        sc_lay = QVBoxLayout(self._status_card)
        sc_lay.setContentsMargins(10, 9, 10, 9)
        sc_lay.setSpacing(4)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)
        self._status_led = StatusLedDot(self._status_card)
        status_row.addWidget(self._status_led, 0, Qt.AlignmentFlag.AlignVCenter)

        self.status_label = QLabel("Offline", self._status_card)
        self.status_label.setFont(ui_font(8, QFont.Weight.Bold))
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        status_row.addWidget(self.status_label, 1)
        sc_lay.addLayout(status_row)

        self.ccu_label = QLabel("Session Uptime: 00:00", self._status_card)
        self.ccu_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.ccu_label.setFont(ui_font(7, QFont.Weight.Normal))
        sc_lay.addWidget(self.ccu_label)

        rail_lay.addWidget(self._status_card)
        self._root_layout.addWidget(self._rail)

    def _build_main_pane(self) -> None:
        self._main_pane = QWidget(self)
        main_lay = QVBoxLayout(self._main_pane)
        main_lay.setContentsMargins(24, 18, 22, 16)
        main_lay.setSpacing(12)

        # Header
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(12)

        head_text = QVBoxLayout()
        head_text.setContentsMargins(0, 0, 0, 0)
        head_text.setSpacing(2)
        self.heading_label = QLabel(_TAB_META[0][0], self._main_pane)
        self.heading_label.setFont(ui_font(14, QFont.Weight.Bold))
        head_text.addWidget(self.heading_label)

        self._page_subtitle = QLabel(_TAB_META[0][1], self._main_pane)
        self._page_subtitle.setFont(ui_font(9, QFont.Weight.Normal))
        head_text.addWidget(self._page_subtitle)
        head.addLayout(head_text, 1)

        self.header_close_btn = QPushButton("✕", self._main_pane)
        self.header_close_btn.setFixedSize(28, 28)
        self.header_close_btn.setFont(ui_font(10, QFont.Weight.Bold))
        self.header_close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_close_btn.setToolTip("Close (Esc)")
        self.header_close_btn.setAccessibleName("Close Settings")
        self.header_close_btn.clicked.connect(self.hide)
        head.addWidget(self.header_close_btn, 0, Qt.AlignmentFlag.AlignTop)
        main_lay.addLayout(head)

        self._header_divider = QFrame(self._main_pane)
        self._header_divider.setFixedHeight(1)
        main_lay.addWidget(self._header_divider)

        # Scrollable middle body containing diagnostic banner + 4-tab stacked widget
        self._scroll_area = _WidthLockedScrollArea(self._main_pane)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll_area.viewport().setAutoFillBackground(False)

        self._scroll_body = QWidget(self._scroll_area)
        body_lay = QVBoxLayout(self._scroll_body)
        body_lay.setContentsMargins(0, 2, 10, 4)
        body_lay.setSpacing(12)

        self.diagnostic_label = QLabel("", self._scroll_body)
        self.diagnostic_label.setWordWrap(True)
        self.diagnostic_label.setFont(ui_font(8, QFont.Weight.Medium))
        self.diagnostic_label.setContentsMargins(10, 7, 10, 7)
        self.diagnostic_label.setVisible(False)
        body_lay.addWidget(self.diagnostic_label)

        self._pages_stack = AutoHeightStackedWidget(self._scroll_body)
        self._pages_stack.addWidget(self._build_brain_page())
        self._pages_stack.addWidget(self._build_voice_page())
        self._pages_stack.addWidget(self._build_safety_page())
        self._pages_stack.addWidget(self._build_system_page())
        body_lay.addWidget(self._pages_stack)
        body_lay.addStretch(1)

        self._scroll_area.setWidget(self._scroll_body)
        main_lay.addWidget(self._scroll_area, 1)

        # Sticky footer divider + actions
        self._footer_divider = QFrame(self._main_pane)
        self._footer_divider.setFixedHeight(1)
        main_lay.addWidget(self._footer_divider)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)

        self.close_btn = QPushButton("Close", self._main_pane)
        self.close_btn.setMinimumHeight(36)
        self.close_btn.setMinimumWidth(84)
        self.close_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        actions.addWidget(self.close_btn)

        actions.addStretch(1)

        self.launch_btn = QPushButton("Launch Colab", self._main_pane)
        self.launch_btn.setMinimumHeight(36)
        self.launch_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.launch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.launch_btn.clicked.connect(self.colab_launch_requested.emit)
        actions.addWidget(self.launch_btn)

        self.save_btn = QPushButton("Connect && Save", self._main_pane)
        self.save_btn.setMinimumHeight(36)
        self.save_btn.setMinimumWidth(148)
        self.save_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.clicked.connect(self._on_save)
        actions.addWidget(self.save_btn)
        main_lay.addLayout(actions)

        self._root_layout.addWidget(self._main_pane, 1)

    def _make_caption(self, text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setFont(ui_font(8, QFont.Weight.Bold))
        self._section_captions.append(lbl)
        return lbl

    def _build_brain_page(self) -> QWidget:
        page = QWidget(self._pages_stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # Hidden backing combo kept strictly in sync with the 5 visual tiles
        self.backend_mode_combo = _NoWheelComboBox(page)
        self.backend_mode_combo.setFont(ui_font(10))
        for label, value in BACKEND_MODE_OPTIONS:
            self.backend_mode_combo.addItem(label, value)
        self.backend_mode_combo.currentIndexChanged.connect(self._on_backend_mode_changed)
        self.backend_mode_combo.setVisible(False)

        self._backend_caption = self._make_caption("AI Backend", page)
        lay.addWidget(self._backend_caption)

        tile_row = QHBoxLayout()
        tile_row.setContentsMargins(0, 0, 0, 0)
        tile_row.setSpacing(7)
        self._provider_tile_group = QButtonGroup(self)
        self._provider_tile_group.setExclusive(True)
        self.provider_tiles: dict[str, ProviderTile] = {}
        for mode_id, title, sub, icon_svg in _PROVIDER_TILES:
            tile = ProviderTile(mode_id, title, sub, icon_svg, page)
            tile.clicked.connect(lambda _c=False, m=mode_id: self._select_backend_mode(m))
            self._provider_tile_group.addButton(tile)
            self.provider_tiles[mode_id] = tile
            tile_row.addWidget(tile, 1)
        lay.addLayout(tile_row)

        # OpenCode Local CLI group
        self._opencode_group = QWidget(page)
        oc_lay = QVBoxLayout(self._opencode_group)
        oc_lay.setContentsMargins(0, 2, 0, 0)
        oc_lay.setSpacing(6)
        self._opencode_model_caption = self._make_caption("OpenCode Free Model", self._opencode_group)
        self._opencode_model_caption.setWordWrap(True)
        oc_lay.addWidget(self._opencode_model_caption)

        self.opencode_model_combo = _NoWheelComboBox(self._opencode_group)
        self.opencode_model_combo.setEditable(True)
        self.opencode_model_combo.setMinimumHeight(34)
        self.opencode_model_combo.setFont(ui_font(10))
        for m_id in OPENCODE_FREE_VISION_MODELS:
            self.opencode_model_combo.addItem(f"opencode/{m_id}")
        self.opencode_model_combo.setToolTip(
            "Uses your installed OpenCode CLI directly — zero API key required"
        )
        oc_lay.addWidget(self.opencode_model_combo)

        self._opencode_hint = QLabel(
            "Runs through your local OpenCode CLI session — no API key needed.",
            self._opencode_group,
        )
        self._opencode_hint.setWordWrap(True)
        self._opencode_hint.setFont(ui_font(8))
        oc_lay.addWidget(self._opencode_hint)
        lay.addWidget(self._opencode_group)

        # Gemini group
        self._gemini_group = QWidget(page)
        gem_lay = QVBoxLayout(self._gemini_group)
        gem_lay.setContentsMargins(0, 2, 0, 0)
        gem_lay.setSpacing(6)

        gem_row = QHBoxLayout()
        gem_row.setContentsMargins(0, 0, 0, 0)
        gem_row.setSpacing(10)

        gm_col = QVBoxLayout()
        gm_col.setSpacing(5)
        self._gemini_model_caption = self._make_caption("Gemini Model", self._gemini_group)
        gm_col.addWidget(self._gemini_model_caption)
        self.gemini_model_input = QLineEdit(self._settings.gemini_model, self._gemini_group)
        self.gemini_model_input.setMinimumWidth(0)
        self.gemini_model_input.setFont(ui_font(9))
        self.gemini_model_input.setPlaceholderText("gemini-3.5-flash-lite")
        self.gemini_model_input.returnPressed.connect(self._on_save)
        gm_col.addWidget(self.gemini_model_input)
        gem_row.addLayout(gm_col, 1)

        gk_col = QVBoxLayout()
        gk_col.setSpacing(5)
        self._gemini_key_caption = self._make_caption("Gemini API Key", self._gemini_group)
        gk_col.addWidget(self._gemini_key_caption)
        gk_input_row = QHBoxLayout()
        gk_input_row.setContentsMargins(0, 0, 0, 0)
        gk_input_row.setSpacing(6)
        self.gemini_key_input = QLineEdit(self._settings.gemini_api_key, self._gemini_group)
        self.gemini_key_input.setMinimumWidth(0)
        self.gemini_key_input.setFont(ui_font(9))
        self.gemini_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_input.returnPressed.connect(self._on_save)
        gk_input_row.addWidget(self.gemini_key_input, 1)

        self.gemini_key_toggle_btn = QPushButton(self._gemini_group)
        self.gemini_key_toggle_btn.setCheckable(True)
        self.gemini_key_toggle_btn.setFixedSize(34, 34)
        self.gemini_key_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.gemini_key_toggle_btn.setToolTip("Show Gemini API key")
        self.gemini_key_toggle_btn.setAccessibleName("Toggle Gemini API key visibility")
        self.gemini_key_toggle_btn.clicked.connect(self._toggle_gemini_key_visibility)
        gk_input_row.addWidget(self.gemini_key_toggle_btn)
        gk_col.addLayout(gk_input_row)
        gem_row.addLayout(gk_col, 1)
        gem_lay.addLayout(gem_row)
        lay.addWidget(self._gemini_group)

        # Gateway / OpenAI-Compatible group
        self._gateway_group = QWidget(page)
        gw_lay = QVBoxLayout(self._gateway_group)
        gw_lay.setContentsMargins(0, 2, 0, 0)
        gw_lay.setSpacing(8)

        self._provider_caption = self._make_caption("Provider Preset", self._gateway_group)
        gw_lay.addWidget(self._provider_caption)

        # Quick clickable preset chips (2x3 grid so width never overflows)
        self._preset_chips_container = QWidget(self._gateway_group)
        chips_grid = QGridLayout(self._preset_chips_container)
        chips_grid.setContentsMargins(0, 0, 0, 0)
        chips_grid.setHorizontalSpacing(6)
        chips_grid.setVerticalSpacing(6)
        self._preset_chip_group = QButtonGroup(self)
        self._preset_chip_group.setExclusive(True)
        self.preset_chips: dict[str, PresetChip] = {}
        for idx, (pid, label) in enumerate(_PRESET_CHIP_LABELS):
            chip = PresetChip(pid, label, self._preset_chips_container)
            chip.clicked.connect(lambda _c=False, p=pid: self._select_provider_preset(p))
            self._preset_chip_group.addButton(chip)
            self.preset_chips[pid] = chip
            chips_grid.addWidget(chip, idx // 3, idx % 3)
        gw_lay.addWidget(self._preset_chips_container)

        self.provider_preset_combo = _NoWheelComboBox(self._gateway_group)
        self.provider_preset_combo.setMinimumWidth(0)
        self.provider_preset_combo.setMinimumHeight(34)
        self.provider_preset_combo.setFont(ui_font(9))
        for preset in OPENAI_PROVIDER_PRESETS:
            self.provider_preset_combo.addItem(str(preset["label"]), str(preset["id"]))
        self.provider_preset_combo.currentIndexChanged.connect(self._on_provider_preset_changed)
        gw_lay.addWidget(self.provider_preset_combo)

        self._url_caption = self._make_caption("API URL", self._gateway_group)
        gw_lay.addWidget(self._url_caption)
        self.url_input = QLineEdit(self._settings.gateway_url, self._gateway_group)
        self.url_input.setMinimumWidth(0)
        self.url_input.setFont(ui_font(9))
        self.url_input.setPlaceholderText("https://<tunnel>.trycloudflare.com")
        self.url_input.returnPressed.connect(self._on_save)
        gw_lay.addWidget(self.url_input)

        self._token_caption = self._make_caption("API Key", self._gateway_group)
        gw_lay.addWidget(self._token_caption)
        token_row = QHBoxLayout()
        token_row.setContentsMargins(0, 0, 0, 0)
        token_row.setSpacing(6)
        self.token_input = QLineEdit(self._settings.gateway_token, self._gateway_group)
        self.token_input.setMinimumWidth(0)
        self.token_input.setFont(ui_font(9))
        self.token_input.setPlaceholderText("API key")
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.returnPressed.connect(self._on_save)
        token_row.addWidget(self.token_input, 1)

        self.token_toggle_btn = QPushButton(self._gateway_group)
        self.token_toggle_btn.setCheckable(True)
        self.token_toggle_btn.setFixedSize(34, 34)
        self.token_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.token_toggle_btn.setToolTip("Show API key")
        self.token_toggle_btn.setAccessibleName("Toggle API key visibility")
        self.token_toggle_btn.clicked.connect(self._toggle_token_visibility)
        token_row.addWidget(self.token_toggle_btn)
        gw_lay.addLayout(token_row)

        self._vlm_model_caption = self._make_caption("Model ID", self._gateway_group)
        self._vlm_model_caption.setWordWrap(True)
        gw_lay.addWidget(self._vlm_model_caption)
        vlm_row = QHBoxLayout()
        vlm_row.setContentsMargins(0, 0, 0, 0)
        vlm_row.setSpacing(6)
        self.vlm_model_combo = _NoWheelComboBox(self._gateway_group)
        self.vlm_model_combo.setEditable(True)
        self.vlm_model_combo.setMinimumHeight(34)
        self.vlm_model_combo.setFont(ui_font(9))
        for m_id in (*OPENCODE_FREE_VISION_MODELS, "Qwen/Qwen2.5-VL-7B-Instruct"):
            self.vlm_model_combo.addItem(m_id)
        self.vlm_model_combo.setToolTip(
            "Model ID for OpenCode Zen, DeepSeek, OpenAI, Groq, OpenRouter, Ollama, or Colab"
        )
        self.vlm_model_combo.currentTextChanged.connect(self._on_vlm_model_changed)
        vlm_row.addWidget(self.vlm_model_combo, 1)

        self.opencode_preset_btn = QPushButton("OpenCode Zen", self._gateway_group)
        self.opencode_preset_btn.setMinimumHeight(34)
        self.opencode_preset_btn.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.opencode_preset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.opencode_preset_btn.setToolTip(
            "Fill OpenCode Zen free vision endpoint (https://opencode.ai/zen/v1)"
        )
        self.opencode_preset_btn.clicked.connect(self._apply_opencode_zen_preset)
        vlm_row.addWidget(self.opencode_preset_btn)
        gw_lay.addLayout(vlm_row)

        self.provider_hint_label = QLabel("", self._gateway_group)
        self.provider_hint_label.setWordWrap(True)
        self.provider_hint_label.setFont(ui_font(8))
        self.provider_hint_label.setVisible(False)
        gw_lay.addWidget(self.provider_hint_label)
        lay.addWidget(self._gateway_group)

        # Colab-only group
        self._colab_group = QWidget(page)
        co_lay = QVBoxLayout(self._colab_group)
        co_lay.setContentsMargins(0, 2, 0, 0)
        co_lay.setSpacing(6)

        self._notebook_caption = self._make_caption("Colab Notebook URL", self._colab_group)
        self._notebook_caption.setWordWrap(True)
        co_lay.addWidget(self._notebook_caption)
        self.notebook_input = QLineEdit(self._settings.colab_notebook_url, self._colab_group)
        self.notebook_input.setMinimumWidth(0)
        self.notebook_input.setFont(ui_font(9))
        self.notebook_input.setPlaceholderText("https://colab.research.google.com/drive/...")
        self.notebook_input.returnPressed.connect(self._on_save)
        co_lay.addWidget(self.notebook_input)

        self._sync_caption = self._make_caption("Drive Auto-Sync JSON", self._colab_group)
        self._sync_caption.setWordWrap(True)
        co_lay.addWidget(self._sync_caption)
        sync_row = QHBoxLayout()
        sync_row.setContentsMargins(0, 0, 0, 0)
        sync_row.setSpacing(6)
        self.sync_file_input = QLineEdit(self._settings.gateway_sync_file, self._colab_group)
        self.sync_file_input.setMinimumWidth(0)
        self.sync_file_input.setFont(ui_font(9))
        self.sync_file_input.setPlaceholderText(r"G:\My Drive\IMA\gateway_endpoint.json")
        self.sync_file_input.returnPressed.connect(self._on_save)
        sync_row.addWidget(self.sync_file_input, 1)

        self.sync_now_btn = QPushButton("Sync Now", self._colab_group)
        self.sync_now_btn.setMinimumHeight(34)
        self.sync_now_btn.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.sync_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sync_now_btn.setToolTip("Read the Drive Auto-Sync JSON right now and reconnect")
        self.sync_now_btn.clicked.connect(self._on_sync_now)
        sync_row.addWidget(self.sync_now_btn)
        co_lay.addLayout(sync_row)
        lay.addWidget(self._colab_group)

        lay.addStretch(1)
        return page

    def _build_voice_page(self) -> QWidget:
        page = QWidget(self._pages_stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        self._voice_caption = QLabel("Voice", page)
        self._voice_caption.setWordWrap(True)
        self._voice_caption.setFont(ui_font(8, QFont.Weight.Bold))
        self._section_captions.append(self._voice_caption)
        lay.addWidget(self._voice_caption)

        # Hidden backing combo kept strictly in sync with the 6 Voice Engine pills
        self.tts_provider_combo = _NoWheelComboBox(page)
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
        self.tts_provider_combo.setVisible(False)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self._voice_pill_group = QButtonGroup(self)
        self._voice_pill_group.setExclusive(True)
        self.voice_engine_pills: dict[str, VoiceEnginePill] = {}
        for idx, (pid, title, sub) in enumerate(_VOICE_PILLS):
            pill = VoiceEnginePill(pid, title, sub, page)
            pill.clicked.connect(lambda _c=False, p=pid: self._select_tts_provider(p))
            self._voice_pill_group.addButton(pill)
            self.voice_engine_pills[pid] = pill
            grid.addWidget(pill, idx // 3, idx % 3)
        lay.addLayout(grid)

        self._auto_voice_note = QLabel(
            "Auto mode is active — picks Pocket TTS first, then Kokoro.", page
        )
        self._auto_voice_note.setWordWrap(True)
        self._auto_voice_note.setFont(ui_font(8))
        lay.addWidget(self._auto_voice_note)

        # Chatterbox cloning options
        self._chatterbox_group = QWidget(page)
        cb_lay = QVBoxLayout(self._chatterbox_group)
        cb_lay.setContentsMargins(0, 2, 0, 2)
        cb_lay.setSpacing(6)
        self._cb_caption = self._make_caption("Chatterbox Model & Voice Clone", self._chatterbox_group)
        cb_lay.addWidget(self._cb_caption)

        self.chatterbox_variant_combo = _NoWheelComboBox(self._chatterbox_group)
        self.chatterbox_variant_combo.setMinimumHeight(34)
        self.chatterbox_variant_combo.setFont(ui_font(9))
        self.chatterbox_variant_combo.addItem("Turbo (350M)", "turbo")
        self.chatterbox_variant_combo.addItem("Standard (500M)", "standard")
        self.chatterbox_variant_combo.setToolTip("Select Chatterbox model variant")
        cb_lay.addWidget(self.chatterbox_variant_combo)

        cb_prompt_row = QHBoxLayout()
        cb_prompt_row.setContentsMargins(0, 0, 0, 0)
        cb_prompt_row.setSpacing(6)
        self.chatterbox_prompt_input = QLineEdit(self._chatterbox_group)
        self.chatterbox_prompt_input.setMinimumHeight(34)
        self.chatterbox_prompt_input.setFont(ui_font(9))
        self.chatterbox_prompt_input.setPlaceholderText("Optional reference WAV (5-10s) for cloning")
        cb_prompt_row.addWidget(self.chatterbox_prompt_input, 1)

        self.chatterbox_browse_btn = QPushButton("Browse...", self._chatterbox_group)
        self.chatterbox_browse_btn.setMinimumHeight(34)
        self.chatterbox_browse_btn.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.chatterbox_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chatterbox_browse_btn.clicked.connect(self._on_browse_chatterbox_prompt)
        cb_prompt_row.addWidget(self.chatterbox_browse_btn)
        cb_lay.addLayout(cb_prompt_row)
        lay.addWidget(self._chatterbox_group)

        # Voice selection & audition card
        self._voice_picker_caption = self._make_caption("Voice Preset & Preview", page)
        lay.addWidget(self._voice_picker_caption)

        voice_row = QHBoxLayout()
        voice_row.setContentsMargins(0, 0, 0, 0)
        voice_row.setSpacing(8)

        self.pocket_voice_combo = _NoWheelComboBox(page)
        self.pocket_voice_combo.setEditable(False)
        self.pocket_voice_combo.setMinimumHeight(36)
        self.pocket_voice_combo.setFont(ui_font(9))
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

        self.edge_voice_combo = _NoWheelComboBox(page)
        self.edge_voice_combo.setEditable(False)
        self.edge_voice_combo.setMinimumHeight(36)
        self.edge_voice_combo.setFont(ui_font(9))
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

        self.preview_voice_btn = QPushButton("Preview", page)
        self.preview_voice_btn.setMinimumHeight(36)
        self.preview_voice_btn.setMinimumWidth(92)
        self.preview_voice_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.preview_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_voice_btn.setToolTip("Hear IMA speak with this voice")
        self.preview_voice_btn.clicked.connect(self._on_preview_voice)
        voice_row.addWidget(self.preview_voice_btn)
        lay.addLayout(voice_row)

        # Listening & endpointing controls
        self._listening_group = QWidget(page)
        ls_lay = QVBoxLayout(self._listening_group)
        ls_lay.setContentsMargins(0, 4, 0, 0)
        ls_lay.setSpacing(8)

        self._listening_caption = self._make_caption(
            "Listening & Pause Detection", self._listening_group
        )
        ls_lay.addWidget(self._listening_caption)

        self.smart_endpoint_cb = SkydiveSwitch("Smart pause detection", self._listening_group)
        self.smart_endpoint_cb.setChecked(
            bool(getattr(self._settings, "vad_smart_endpoint_enabled", True))
        )
        c_smart, d_smart = make_switch_card_row(
            self._listening_group,
            self.smart_endpoint_cb,
            "Waits longer after words like 'and', 'open', or 'um' so you aren't cut off.",
        )
        if c_smart.layout() is not None:
            c_smart.layout().setContentsMargins(12, 9, 12, 9)
        self._switch_cards.append(c_smart)
        self._switch_descs.append(d_smart)
        ls_lay.addWidget(c_smart)

        timing_row = QHBoxLayout()
        timing_row.setContentsMargins(0, 0, 0, 0)
        timing_row.setSpacing(8)

        pause_col = QVBoxLayout()
        pause_col.setContentsMargins(0, 0, 0, 0)
        pause_col.setSpacing(4)
        self._pause_preset_caption = self._make_caption(
            "Pause before sending", self._listening_group
        )
        self._pause_preset_caption.setWordWrap(True)
        pause_col.addWidget(self._pause_preset_caption)
        self.pause_preset_combo = _NoWheelComboBox(self._listening_group)
        self.pause_preset_combo.setMinimumHeight(34)
        self.pause_preset_combo.setFont(ui_font(9))
        for label, ms in (
            ("Fast (0.8s)", 800),
            ("Balanced (1.2s)", 1200),
            ("Patient (1.8s)", 1800),
            ("Very patient (2.5s)", 2500),
        ):
            self.pause_preset_combo.addItem(label, ms)
        self.pause_preset_combo.setToolTip("Silence duration before sending your utterance")
        pause_col.addWidget(self.pause_preset_combo)
        timing_row.addLayout(pause_col, 1)

        unfinished_col = QVBoxLayout()
        unfinished_col.setContentsMargins(0, 0, 0, 0)
        unfinished_col.setSpacing(4)
        self._unfinished_wait_caption = self._make_caption(
            "Unfinished sentence wait", self._listening_group
        )
        self._unfinished_wait_caption.setWordWrap(True)
        unfinished_col.addWidget(self._unfinished_wait_caption)
        self.unfinished_wait_combo = _NoWheelComboBox(self._listening_group)
        self.unfinished_wait_combo.setMinimumHeight(34)
        self.unfinished_wait_combo.setFont(ui_font(9))
        for label, ms in (
            ("Normal (2.2s)", 2200),
            ("Relaxed (3.0s)", 3000),
            ("Extra (4.0s)", 4000),
        ):
            self.unfinished_wait_combo.addItem(label, ms)
        self.unfinished_wait_combo.setToolTip(
            "Extra wait when your sentence sounds unfinished"
        )
        unfinished_col.addWidget(self.unfinished_wait_combo)
        timing_row.addLayout(unfinished_col, 1)
        ls_lay.addLayout(timing_row)

        limits_row = QHBoxLayout()
        limits_row.setContentsMargins(0, 0, 0, 0)
        limits_row.setSpacing(8)

        max_record_card = QFrame(self._listening_group)
        mr_lay = QVBoxLayout(max_record_card)
        mr_lay.setContentsMargins(12, 9, 12, 9)
        mr_lay.setSpacing(4)
        mr_lay.addStretch(1)
        self._max_record_caption = self._make_caption("Max recording", max_record_card)
        self._max_record_caption.setWordWrap(True)
        mr_lay.addWidget(self._max_record_caption)
        self.max_record_combo = _NoWheelComboBox(max_record_card)
        self.max_record_combo.setMinimumHeight(34)
        self.max_record_combo.setFont(ui_font(9))
        for label, seconds in (
            ("20 s", 20.0),
            ("40 s", 40.0),
            ("60 s", 60.0),
        ):
            self.max_record_combo.addItem(label, seconds)
        self.max_record_combo.setToolTip("Maximum length of a single voice recording")
        mr_lay.addWidget(self.max_record_combo)
        mr_lay.addStretch(1)
        self._switch_cards.append(max_record_card)
        limits_row.addWidget(max_record_card, 1)

        self.noise_escape_cb = SkydiveSwitch("Noise escape cutoff", self._listening_group)
        self.noise_escape_cb.setChecked(
            bool(getattr(self._settings, "vad_noise_escape_enabled", False))
        )
        c_noise, d_noise = make_switch_card_row(
            self._listening_group,
            self.noise_escape_cb,
            "Cuts steady loud background noise early (turn off if quiet speech clips).",
        )
        if c_noise.layout() is not None:
            c_noise.layout().setContentsMargins(12, 9, 12, 9)
        self._switch_cards.append(c_noise)
        self._switch_descs.append(d_noise)
        limits_row.addWidget(c_noise, 2)
        ls_lay.addLayout(limits_row)

        lay.addWidget(self._listening_group)

        lay.addStretch(1)
        return page

    def _build_safety_page(self) -> QWidget:
        page = QWidget(self._pages_stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        self._security_tier_caption = self._make_caption("Security Tier", page)
        lay.addWidget(self._security_tier_caption)

        # Hidden backing combo synced bidirectionally with the 3 Security Tier Cards
        self.security_tier_combo = _NoWheelComboBox(page)
        self.security_tier_combo.setMinimumHeight(32)
        self.security_tier_combo.setFont(ui_font(9, QFont.Weight.Medium))
        for label, tier_id in SECURITY_TIER_OPTIONS:
            self.security_tier_combo.addItem(label, tier_id)
        self.security_tier_combo.currentIndexChanged.connect(self._on_security_tier_changed)
        self.security_tier_combo.setVisible(False)

        tier_row = QHBoxLayout()
        tier_row.setContentsMargins(0, 0, 0, 0)
        tier_row.setSpacing(8)
        self._tier_card_group = QButtonGroup(self)
        self._tier_card_group.setExclusive(True)
        self.security_tier_cards: dict[str, SecurityTierCard] = {}
        for tid, title, sub, icon_svg, accent in _SECURITY_TIER_CARDS:
            card = SecurityTierCard(tid, title, sub, icon_svg, accent, page)
            card.clicked.connect(lambda _c=False, t=tid: self._select_security_tier(t))
            self._tier_card_group.addButton(card)
            self.security_tier_cards[tid] = card
            tier_row.addWidget(card, 1)
        lay.addLayout(tier_row)

        self.security_tier_hint = QLabel("", page)
        self.security_tier_hint.setWordWrap(True)
        self.security_tier_hint.setMinimumWidth(0)
        self.security_tier_hint.setFont(ui_font(8, QFont.Weight.Normal))
        lay.addWidget(self.security_tier_hint)

        self._controls_caption = self._make_caption("Controls & Privacy", page)
        lay.addWidget(self._controls_caption)

        self.guide_overlay_cb = SkydiveSwitch("Guide Mode annotations", page)
        self.guide_overlay_cb.setChecked(bool(self._settings.guide_overlay_enabled))
        c1, d1 = make_switch_card_row(
            page,
            self.guide_overlay_cb,
            "Highlight UI targets directly on screen during walkthroughs.",
        )
        self._switch_cards.append(c1)
        self._switch_descs.append(d1)
        lay.addWidget(c1)

        self.instant_commands_cb = SkydiveSwitch("Instant voice commands", page)
        self.instant_commands_cb.setChecked(bool(self._settings.instant_commands_enabled))
        c2, d2 = make_switch_card_row(
            page,
            self.instant_commands_cb,
            "Run quick local actions without waiting for a full model turn.",
        )
        self._switch_cards.append(c2)
        self._switch_descs.append(d2)
        lay.addWidget(c2)

        self.local_only_cb = SkydiveSwitch("Local-only privacy", page)
        self.local_only_cb.setChecked(bool(self._settings.local_only_privacy))
        c3, d3 = make_switch_card_row(
            page,
            self.local_only_cb,
            "Block cloud vision and cloud speech egress from this device.",
        )
        self._switch_cards.append(c3)
        self._switch_descs.append(d3)
        lay.addWidget(c3)

        lay.addStretch(1)
        return page

    def _build_system_page(self) -> QWidget:
        page = QWidget(self._pages_stack)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        self._appearance_caption = self._make_caption("Theme", page)
        lay.addWidget(self._appearance_caption)

        self._theme_card = QFrame(page)
        self._theme_card.setObjectName("settingsCard")
        theme_row = QHBoxLayout(self._theme_card)
        theme_row.setContentsMargins(14, 12, 14, 12)
        theme_row.setSpacing(10)

        theme_col = QVBoxLayout()
        theme_col.setContentsMargins(0, 0, 0, 0)
        theme_col.setSpacing(1)
        self.theme_hint = QLabel("Appearance", self._theme_card)
        self.theme_hint.setFont(ui_font(9, QFont.Weight.DemiBold))
        theme_col.addWidget(self.theme_hint)
        self._theme_sub = QLabel("Switch between Skydive Obsidian dark and light.", self._theme_card)
        self._theme_sub.setFont(ui_font(8, QFont.Weight.Normal))
        theme_col.addWidget(self._theme_sub)
        theme_row.addLayout(theme_col, 1)

        self._theme_segment = QFrame(self._theme_card)
        self._theme_segment.setObjectName("themeSegment")
        seg_lay = QHBoxLayout(self._theme_segment)
        seg_lay.setContentsMargins(3, 3, 3, 3)
        seg_lay.setSpacing(4)

        self.dark_btn = QPushButton("Dark", self._theme_segment)
        self.dark_btn.setCheckable(True)
        self.dark_btn.setMinimumWidth(64)
        self.dark_btn.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.dark_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dark_btn.clicked.connect(lambda: self._select_theme(GlassTheme.DARK))

        self.light_btn = QPushButton("Light", self._theme_segment)
        self.light_btn.setCheckable(True)
        self.light_btn.setMinimumWidth(64)
        self.light_btn.setFont(ui_font(8, QFont.Weight.DemiBold))
        self.light_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.light_btn.clicked.connect(lambda: self._select_theme(GlassTheme.LIGHT))

        seg_lay.addWidget(self.dark_btn)
        seg_lay.addWidget(self.light_btn)
        theme_row.addWidget(self._theme_segment, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._theme_card)

        self._system_caption = self._make_caption("Overlay & Diagnostics", page)
        lay.addWidget(self._system_caption)

        self.aura_cb = SkydiveSwitch("Screen-edge focus aura", page)
        self.aura_cb.setChecked(self.aura_enabled)
        self.aura_cb.toggled.connect(self._on_aura_toggled)
        c_aura, d_aura = make_switch_card_row(
            page,
            self.aura_cb,
            "Show a subtle perimeter cue when IMA is actively listening or acting.",
        )
        self._switch_cards.append(c_aura)
        self._switch_descs.append(d_aura)
        lay.addWidget(c_aura)

        self.telemetry_cb = SkydiveSwitch("Speed telemetry", page)
        self.telemetry_cb.setChecked(bool(self._settings.telemetry_enabled))
        c_tel, d_tel = make_switch_card_row(
            page,
            self.telemetry_cb,
            "Record local response latency and token throughput metrics.",
        )
        self._switch_cards.append(c_tel)
        self._switch_descs.append(d_tel)
        lay.addWidget(c_tel)

        lay.addStretch(1)
        return page

    # ------------------------------------------------------------------
    # Navigation & tile synchronization
    # ------------------------------------------------------------------

    def _switch_tab(self, index: int) -> None:
        clamped = max(0, min(len(_TAB_META) - 1, index))
        self._active_tab = clamped
        self._pages_stack.setCurrentIndex(clamped)
        title, subtitle, _icon = _TAB_META[clamped]
        self.heading_label.setText(title)
        self._page_subtitle.setText(subtitle)
        for i, btn in enumerate(self.nav_buttons):
            btn.blockSignals(True)
            btn.setChecked(i == clamped)
            btn.blockSignals(False)
        pal = get_skydive_palette(self._theme)
        for btn in self.nav_buttons:
            btn.apply_palette(pal)
        self._scroll_area.verticalScrollBar().setValue(0)
        self._clamp_to_screen()

    def _select_backend_mode(self, mode_id: str) -> None:
        idx = self.backend_mode_combo.findData(mode_id)
        if idx >= 0:
            self.backend_mode_combo.setCurrentIndex(idx)

    def _select_provider_preset(self, preset_id: str) -> None:
        idx = self.provider_preset_combo.findData(preset_id)
        if idx >= 0:
            self.provider_preset_combo.setCurrentIndex(idx)

    def _select_tts_provider(self, provider_id: str) -> None:
        idx = self.tts_provider_combo.findData(provider_id)
        if idx >= 0:
            self.tts_provider_combo.setCurrentIndex(idx)

    def _select_security_tier(self, tier_id: str) -> None:
        idx = self.security_tier_combo.findData(tier_id)
        if idx >= 0:
            self.security_tier_combo.setCurrentIndex(idx)

    def _on_aura_toggled(self, checked: bool) -> None:
        self.aura_enabled = bool(checked)

    def _sync_provider_tiles_from_combo(self) -> None:
        mode = str(self.backend_mode_combo.currentData() or "auto")
        pal = get_skydive_palette(self._theme)
        for mid, tile in self.provider_tiles.items():
            tile.blockSignals(True)
            tile.setChecked(mid == mode)
            tile.blockSignals(False)
            tile.apply_palette(pal)

    def _sync_preset_chips_from_combo(self) -> None:
        preset_id = str(self.provider_preset_combo.currentData() or "opencode_zen")
        pal = get_skydive_palette(self._theme)
        for pid, chip in self.preset_chips.items():
            chip.blockSignals(True)
            chip.setChecked(pid == preset_id)
            chip.blockSignals(False)
            chip.apply_palette(pal)

    def _sync_voice_pills_from_combo(self) -> None:
        provider = str(self.tts_provider_combo.currentData() or "auto")
        pal = get_skydive_palette(self._theme)
        self._voice_pill_group.setExclusive(False)
        for pid, pill in self.voice_engine_pills.items():
            pill.blockSignals(True)
            pill.setChecked(pid == provider)
            pill.blockSignals(False)
            pill.apply_palette(pal)
        self._voice_pill_group.setExclusive(True)
        self._auto_voice_note.setVisible(provider == "auto")

    def _sync_security_tier_cards_from_combo(self) -> None:
        tier = normalize_security_tier(str(self.security_tier_combo.currentData() or "balanced"))
        pal = get_skydive_palette(self._theme)
        for tid, card in self.security_tier_cards.items():
            card.blockSignals(True)
            card.setChecked(tid == tier)
            card.blockSignals(False)
            card.apply_palette(pal)

    # ------------------------------------------------------------------
    # Window chrome, backdrop & screen clamping
    # ------------------------------------------------------------------

    def _sync_margins(self) -> None:
        inset = 0 if (self._native_dwm or self._use_native_dwm) else self.SHADOW_INSET
        self._root_layout.setContentsMargins(inset, inset, inset, inset)

    def _apply_backdrop(self) -> None:
        if not self._use_native_dwm:
            self._native_dwm = False
            self._sync_margins()
            return
        pal = get_palette(self._theme, self._reduce_transparency)
        border_col = getattr(pal, "card_border", QColor("#283041"))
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
        avail_h = max(420, bottom - top)
        max_h = max(420, min(620, avail_h - 60))
        self.setMaximumHeight(max_h)
        desired_h = min(max(460, self.TARGET_HEIGHT), max_h)
        self.resize(self.WINDOW_WIDTH, desired_h)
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
                122,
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

    # ------------------------------------------------------------------
    # Settings <-> UI synchronization
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_float(value: object, default: float) -> float:
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _select_nearest_combo_value(combo: _NoWheelComboBox, target: float) -> None:
        best_idx = 0
        best_diff: float | None = None
        for i in range(combo.count()):
            try:
                val = float(combo.itemData(i))
            except (TypeError, ValueError):
                continue
            diff = abs(val - target)
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best_idx = i
        combo.blockSignals(True)
        combo.setCurrentIndex(best_idx)
        combo.blockSignals(False)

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

        self.smart_endpoint_cb.setChecked(
            bool(getattr(self._settings, "vad_smart_endpoint_enabled", True))
        )
        self._select_nearest_combo_value(
            self.pause_preset_combo,
            self._safe_float(getattr(self._settings, "vad_silence_ms", 1200), 1200.0),
        )
        self._select_nearest_combo_value(
            self.unfinished_wait_combo,
            self._safe_float(getattr(self._settings, "vad_unfinished_silence_ms", 2200), 2200.0),
        )
        self._select_nearest_combo_value(
            self.max_record_combo,
            self._safe_float(getattr(self._settings, "vad_max_record_seconds", 40.0), 40.0),
        )
        self.noise_escape_cb.setChecked(
            bool(getattr(self._settings, "vad_noise_escape_enabled", False))
        )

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
        self._sync_preset_chips_from_combo()

    def _on_provider_preset_changed(self, _index: int) -> None:
        preset = self._current_provider_preset()
        p_url = str(preset.get("url") or "").strip()
        if p_url:
            self.url_input.setText(p_url)
        self._populate_vlm_models_for_preset(preset, preserve_current=(preset["id"] == "custom"))
        self._sync_preset_chips_from_combo()
        self._update_backend_field_visibility()

    def _update_backend_field_visibility(self) -> None:
        mode = str(self.backend_mode_combo.currentData() or "auto")
        self._sync_provider_tiles_from_combo()
        self._sync_preset_chips_from_combo()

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
            self._preset_chips_container.setVisible(True)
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
            self._preset_chips_container.setVisible(False)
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
            self.launch_btn.setVisible(False)

            self._provider_caption.setVisible(False)
            self._preset_chips_container.setVisible(False)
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
        self._sync_voice_pills_from_combo()
        self._chatterbox_group.setVisible(provider == "chatterbox")
        self.edge_voice_combo.setVisible(provider == "edge")
        self.pocket_voice_combo.setVisible(provider != "edge")
        self._clamp_to_screen()

    def _on_tts_provider_changed(self, _index: int) -> None:
        self._update_tts_field_visibility()

    def _update_security_tier_hint(self) -> None:
        tier = normalize_security_tier(str(self.security_tier_combo.currentData() or "balanced"))
        self.security_tier_hint.setText(SECURITY_TIER_HINTS[tier])
        self._sync_security_tier_cards_from_combo()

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
        if hasattr(self._settings, "aura_enabled"):
            self.aura_enabled = bool(getattr(self._settings, "aura_enabled"))
        self.aura_cb.setChecked(self.aura_enabled)

    # ------------------------------------------------------------------
    # Dragging & uptime
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # Actions & signals
    # ------------------------------------------------------------------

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
        pal = get_skydive_palette(self._theme)
        icon_svg = _ICON_EYE_CLOSED if self._token_visible else _ICON_EYE_OPEN
        icon_col = pal.accent if self._token_visible else pal.ink_3
        self.token_toggle_btn.setIcon(QIcon(render_svg_icon(icon_svg, icon_col, size=15)))

        g_svg = _ICON_EYE_CLOSED if self._gemini_key_visible else _ICON_EYE_OPEN
        g_col = pal.accent if self._gemini_key_visible else pal.ink_3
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
        if hasattr(self._settings, "vad_smart_endpoint_enabled"):
            setattr(
                self._settings,
                "vad_smart_endpoint_enabled",
                self.smart_endpoint_cb.isChecked(),
            )
        pause_ms = int(self.pause_preset_combo.currentData() or 1200)
        if hasattr(self._settings, "vad_silence_ms"):
            setattr(self._settings, "vad_silence_ms", pause_ms)
        if hasattr(self._settings, "vad_adaptive_silence_ms"):
            setattr(self._settings, "vad_adaptive_silence_ms", max(600, pause_ms - 200))
        if hasattr(self._settings, "vad_unfinished_silence_ms"):
            setattr(
                self._settings,
                "vad_unfinished_silence_ms",
                int(self.unfinished_wait_combo.currentData() or 2200),
            )
        if hasattr(self._settings, "vad_max_record_seconds"):
            setattr(
                self._settings,
                "vad_max_record_seconds",
                float(self.max_record_combo.currentData() or 40.0),
            )
        if hasattr(self._settings, "vad_noise_escape_enabled"):
            setattr(
                self._settings,
                "vad_noise_escape_enabled",
                self.noise_escape_cb.isChecked(),
            )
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
        self.aura_enabled = self.aura_cb.isChecked()
        if hasattr(self._settings, "aura_enabled"):
            setattr(self._settings, "aura_enabled", self.aura_enabled)

        self.settings_updated.emit()
        self.gateway_updated.emit(url, token)
        self.hide()

    # ------------------------------------------------------------------
    # Styling & painting
    # ------------------------------------------------------------------

    def _refresh_styles(self) -> None:
        pal: SkydivePalette = get_skydive_palette(self._theme)
        dpr = self.devicePixelRatioF() or 1.0

        # Exact #2563EB Cloud Blob mascot
        self.mascot_badge.setPixmap(
            render_mascot_pixmap(MascotExpression.HAPPY, size=34, device_pixel_ratio=dpr)
        )
        self.mascot_badge.setStyleSheet("background: transparent; border: none;")

        self._brand_title.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self._brand_sub.setStyleSheet(
            f"color: {pal.ink_3}; background: transparent; letter-spacing: 1px;"
        )

        self.heading_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self._page_subtitle.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")

        for lbl in self._section_captions:
            lbl.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")

        self._opencode_hint.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self._auto_voice_note.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.provider_hint_label.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.security_tier_hint.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
        self.theme_hint.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self._theme_sub.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")

        divider_css = f"background: {pal.border}; border: none;"
        self._header_divider.setStyleSheet(divider_css)
        self._footer_divider.setStyleSheet(divider_css)

        # Rail status card + LED + status label (must include #38BDF8 / #0284C7 / #2563EB when connected)
        self._status_card.setStyleSheet(
            f"QFrame {{ background: {pal.surface}; border: 1px solid {pal.border}; border-radius: 10px; }}"
        )
        self._status_led.set_state(self._connected, offline_color=pal.ink_3)
        if self._connected:
            self.status_label.setStyleSheet(
                f"color: {pal.status_connected_ink}; background: transparent; border: none;"
            )
        else:
            self.status_label.setStyleSheet(
                f"color: {pal.ink_3}; background: transparent; border: none;"
            )
        self.ccu_label.setStyleSheet(
            f"color: {pal.ink_3}; background: transparent; border: none;"
        )

        # Rail nav buttons
        for btn in self.nav_buttons:
            btn.apply_palette(pal)

        # Visual tiles, pills, preset chips, security cards
        self._sync_provider_tiles_from_combo()
        self._sync_preset_chips_from_combo()
        self._sync_voice_pills_from_combo()
        self._sync_security_tier_cards_from_combo()

        # Diagnostic banner
        self.diagnostic_label.setStyleSheet(
            f"color: {pal.diag_ink}; background: {pal.diag_bg}; "
            f"border: 1px solid {pal.diag_border}; border-radius: 8px;"
        )

        # Inputs
        input_css = (
            "QLineEdit {"
            f"  background: {pal.input_bg}; color: {pal.ink};"
            f"  border: 1px solid {pal.input_rim}; border-radius: 8px; padding: 7px 11px;"
            "}"
            f"QLineEdit:focus {{ border: 1.5px solid {pal.accent}; }}"
        )
        for edit in (
            self.gemini_model_input,
            self.gemini_key_input,
            self.url_input,
            self.token_input,
            self.notebook_input,
            self.sync_file_input,
            self.chatterbox_prompt_input,
        ):
            edit.setStyleSheet(input_css)

        # Combos
        combo_css = (
            "QComboBox {"
            f"  color: {pal.ink}; background: {pal.input_bg};"
            f"  border: 1px solid {pal.input_rim}; border-radius: 8px;"
            "  padding: 6px 28px 6px 11px;"
            "}"
            f"QComboBox:focus {{ border: 1.5px solid {pal.accent}; }}"
            "QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: top right; "
            "width: 24px; border: none; }"
            "QComboBox::down-arrow { image: none; width: 0px; height: 0px; border: none; }"
            f"QComboBox QAbstractItemView {{ background: {pal.surface}; color: {pal.ink}; "
            f"border: 1px solid {pal.input_rim}; selection-background-color: {pal.accent}; "
            "selection-color: #FFFFFF; }}"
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
            self.pause_preset_combo,
            self.unfinished_wait_combo,
            self.max_record_combo,
            self.security_tier_combo,
        ):
            combo.setStyleSheet(combo_css)
            combo.set_chevron_color(pal.ink_3)

        # Eye toggle buttons
        self._refresh_token_toggle_icon()
        eye_css = (
            "QPushButton {"
            f"  background: {pal.input_bg}; border: 1px solid {pal.input_rim}; border-radius: 8px;"
            "}"
            f"QPushButton:hover {{ background: {pal.surface_hover}; border-color: {pal.accent}; }}"
            f"QPushButton:checked {{ background: {pal.accent_soft}; border-color: {pal.accent}; }}"
        )
        self.token_toggle_btn.setStyleSheet(eye_css)
        self.gemini_key_toggle_btn.setStyleSheet(eye_css)

        # Secondary & primary buttons
        primary_css = (
            "QPushButton {"
            f"  background: {ACCENT_BLUE}; color: #FFFFFF;"
            "  border: none; border-radius: 18px; padding: 7px 18px;"
            "}"
            f"QPushButton:hover {{ background: {ACCENT_BLUE_HOVER}; }}"
            f"QPushButton:pressed {{ background: {ACCENT_BLUE_PRESSED}; }}"
        )
        secondary_css = (
            "QPushButton {"
            f"  background: {pal.surface}; color: {pal.ink};"
            f"  border: 1px solid {pal.border}; border-radius: 18px; padding: 7px 16px;"
            "}"
            f"QPushButton:hover {{ background: {pal.surface_hover}; border-color: {pal.input_rim}; }}"
        )
        tool_btn_css = (
            "QPushButton {"
            f"  background: {pal.surface}; color: {pal.ink_2};"
            f"  border: 1px solid {pal.border}; border-radius: 8px; padding: 5px 12px;"
            "}"
            f"QPushButton:hover {{ background: {pal.surface_hover}; color: {pal.ink}; border-color: {pal.input_rim}; }}"
        )
        preview_css = (
            "QPushButton {"
            f"  background: {ACCENT_BLUE}; color: #FFFFFF;"
            "  border: none; border-radius: 8px; padding: 6px 16px;"
            "}"
            f"QPushButton:hover {{ background: {ACCENT_BLUE_HOVER}; }}"
            f"QPushButton:pressed {{ background: {ACCENT_BLUE_PRESSED}; }}"
        )

        self.save_btn.setStyleSheet(primary_css)
        self.preview_voice_btn.setStyleSheet(preview_css)
        self.close_btn.setStyleSheet(secondary_css)
        self.launch_btn.setStyleSheet(secondary_css)
        self.sync_now_btn.setStyleSheet(tool_btn_css)
        self.opencode_preset_btn.setStyleSheet(tool_btn_css)
        self.chatterbox_browse_btn.setStyleSheet(tool_btn_css)
        self.header_close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; "
            f"color: {pal.ink_3}; }}"
            f"QPushButton:hover {{ background: {pal.surface_hover}; color: {pal.ink}; }}"
        )

        # Appearance card & segmented toggle
        card_css = (
            f"QFrame#settingsCard {{ background: {pal.surface}; border: 1px solid {pal.border}; border-radius: 10px; }}"
            f"QFrame {{ background: {pal.surface}; border: 1px solid {pal.border}; border-radius: 10px; }}"
            "QLabel { border: none; background: transparent; }"
        )
        self._theme_card.setStyleSheet(card_css)
        self.theme_hint.setStyleSheet(f"color: {pal.ink}; background: transparent; border: none;")
        self._theme_sub.setStyleSheet(f"color: {pal.ink_3}; background: transparent; border: none;")
        for card in self._switch_cards:
            card.setStyleSheet(card_css)
        for desc in self._switch_descs:
            desc.setStyleSheet(f"color: {pal.ink_3}; background: transparent; border: none;")

        for sw in (
            self.smart_endpoint_cb,
            self.noise_escape_cb,
            self.guide_overlay_cb,
            self.instant_commands_cb,
            self.local_only_cb,
            self.aura_cb,
            self.telemetry_cb,
        ):
            sw.apply_palette(pal)

        self._theme_segment.setStyleSheet(
            f"#themeSegment {{ background: {pal.input_bg}; border: 1px solid {pal.input_rim}; border-radius: 9px; }}"
        )
        is_dark = self._theme == GlassTheme.DARK
        self.dark_btn.setChecked(is_dark)
        self.light_btn.setChecked(not is_dark)
        seg_active = (
            f"QPushButton {{ background: {ACCENT_BLUE}; color: #FFFFFF; border: none; "
            "border-radius: 6px; padding: 5px 14px; }"
        )
        seg_idle = (
            f"QPushButton {{ background: transparent; color: {pal.ink_2}; border: none; "
            "border-radius: 6px; padding: 5px 14px; }"
            f"QPushButton:hover {{ color: {pal.ink}; }}"
        )
        self.dark_btn.setStyleSheet(seg_active if is_dark else seg_idle)
        self.light_btn.setStyleSheet(seg_idle if is_dark else seg_active)

        # Scroll area
        self._scroll_body.setStyleSheet("background: transparent;")
        self._scroll_area.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollBar:vertical { width: 6px; background: transparent; margin: 2px 0; }"
            f"QScrollBar::handle:vertical {{ background: {pal.scroll_handle}; border-radius: 3px; min-height: 24px; }}"
            f"QScrollBar::handle:vertical:hover {{ background: {pal.scroll_hover}; }}"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }"
        )

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_skydive_palette(self._theme)
        rect = QRectF(self.rect())
        if self._native_dwm:
            paint_skydive_window(
                painter,
                rect,
                pal,
                rail_width=float(self.RAIL_WIDTH),
                radius=0.0,
                shadow_inset=0.0,
                native_dwm=True,
            )
        else:
            inset = 0.0 if self._use_native_dwm else float(self.SHADOW_INSET)
            radius = 0.0 if self._use_native_dwm else self.PANEL_RADIUS
            paint_skydive_window(
                painter,
                rect,
                pal,
                rail_width=float(self.RAIL_WIDTH),
                radius=radius,
                shadow_inset=inset,
                native_dwm=False,
            )
        painter.end()
