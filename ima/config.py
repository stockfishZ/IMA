"""Configuration schema and JSON persistence helpers for IMA."""

from __future__ import annotations

import json
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from ima.models import GlassTheme


def _default_privacy_processes() -> list[str]:
    return [
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "consent.exe",
    ]


def _default_privacy_keywords() -> list[str]:
    return [
        "inprivate",
        "incognito",
        "credential manager",
        ".env",
        "secrets",
        "id_rsa",
        "password",
        "banking",
    ]


class ImaSettings(BaseSettings):
    """Application settings with IMA_ environment variable support."""

    model_config = SettingsConfigDict(env_prefix="IMA_", extra="ignore")

    project_root: Path = Path(r"D:\Project\IMA")
    data_dir: Path = Path(r"D:\Project\IMA\data")
    db_path: Path = Path(r"D:\Project\IMA\data\ima.db")
    screenshots_dir: Path = Path(r"D:\Project\IMA\data\screenshots")
    audit_jsonl_path: Path = Path(r"D:\Project\IMA\data\logs\audit.jsonl")

    gateway_url: str = ""
    gateway_token: str = ""
    fallback_gateway_url: str = ""
    fallback_gateway_token: str = ""
    vlm_model: str = "Qwen/Qwen2.5-VL-7B-Instruct"

    glass_theme: GlassTheme = GlassTheme.DARK
    wake_word_enabled: bool = True
    wake_phrase: str = "hey_ima"
    tts_enabled: bool = True

    hot_image_limit: int = 2
    hot_text_turns: int = 8
    idle_ccu_warning_minutes: int = 20
    health_poll_seconds: int = 30

    allowed_project_roots: list[str] = Field(default_factory=lambda: [r"D:\Project\IMA"])
    privacy_blocked_processes: list[str] = Field(default_factory=_default_privacy_processes)
    privacy_blocked_title_keywords: list[str] = Field(default_factory=_default_privacy_keywords)

    def ensure_data_dirs(self) -> None:
        """Create local runtime directories if missing."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.audit_jsonl_path.parent.mkdir(parents=True, exist_ok=True)


def default_settings_path(data_dir: Path | None = None) -> Path:
    """Return canonical settings.json path inside data_dir."""
    base = data_dir or Path(r"D:\Project\IMA\data")
    return base / "settings.json"


def load_settings(path: Path | None = None) -> ImaSettings:
    """Load settings from JSON if present, layered with IMA_* env vars."""
    target = path or default_settings_path()
    if target.exists():
        raw = json.loads(target.read_text(encoding="utf-8"))
        return ImaSettings(**raw)
    return ImaSettings()


def save_settings(settings: ImaSettings, path: Path | None = None) -> Path:
    """Persist settings cleanly to JSON and return the written path."""
    target = path or default_settings_path(settings.data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    return target
