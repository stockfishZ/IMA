"""Backend/provider presets, security tier copy, Drive sync helpers, and compact input widgets."""

from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QWheelEvent
from PySide6.QtWidgets import QComboBox, QScrollArea, QWidget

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

