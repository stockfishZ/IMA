"""Configuration schema and JSON persistence helpers for IMA."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ima.models import GlassTheme

logger = logging.getLogger(__name__)


def _default_privacy_processes() -> list[str]:
    return [
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        "consent.exe",
        "CredentialUIBroker.exe",
        "LockApp.exe",
        "LogonUI.exe",
        "dashlane.exe",
        "lastpass.exe",
        "protonpass.exe",
        "enpass.exe",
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
        "private browsing",
        "kdbx",
        "vault",
    ]


OPENAI_COMPATIBLE_HOSTS = frozenset(
    {
        "api.deepseek.com",
        "api.groq.com",
        "openrouter.ai",
        "api.openai.com",
        "api.together.xyz",
        "api.fireworks.ai",
        "generativelanguage.googleapis.com",
    }
)

BackendMode = Literal["auto", "gemini", "openai_compatible", "colab"]
EffectiveBackendMode = Literal["gemini", "openai_compatible", "colab"]
SecurityTier = Literal["strict", "balanced", "turbo"]

SECURITY_TIER_PRESETS: dict[SecurityTier, dict[str, bool]] = {
    "strict": {
        "agent_tier1_auto": False,
        "auto_approve_copy": False,
        "auto_approve_allowlisted_apps": False,
    },
    "balanced": {
        "agent_tier1_auto": True,
        "auto_approve_copy": True,
        "auto_approve_allowlisted_apps": True,
    },
    "turbo": {
        "agent_tier1_auto": True,
        "auto_approve_copy": True,
        "auto_approve_allowlisted_apps": True,
    },
}


def normalize_security_tier(tier: str | None) -> SecurityTier:
    """Normalize arbitrary tier text to a valid ``SecurityTier`` (defaults to ``'balanced'``)."""
    cleaned = str(tier or "").strip().lower()
    if cleaned in SECURITY_TIER_PRESETS:
        return cleaned  # type: ignore[return-value]
    return "balanced"


def apply_security_tier_to_settings(settings: "ImaSettings", tier: str) -> SecurityTier:
    """Apply a ``strict`` / ``balanced`` / ``turbo`` preset onto ``settings`` in place."""
    normalized = normalize_security_tier(tier)
    preset = SECURITY_TIER_PRESETS[normalized]
    settings.security_tier = normalized
    settings.agent_tier1_auto = preset["agent_tier1_auto"]
    settings.auto_approve_copy = preset["auto_approve_copy"]
    settings.auto_approve_allowlisted_apps = preset["auto_approve_allowlisted_apps"]
    return normalized


_OPENCODE_HOST_PROVIDER: dict[str, tuple[str, str]] = {
    "api.deepseek.com": ("deepseek", "DEEPSEEK_API_KEY"),
    "openrouter.ai": ("openrouter", "OPENROUTER_API_KEY"),
    "api.openai.com": ("openai", "OPENAI_API_KEY"),
    "api.groq.com": ("groq", "GROQ_API_KEY"),
}


def resolve_opencode_auth_key(provider: str, *, auth_path: Path | None = None) -> str:
    """Read an API key for ``provider`` from OpenCode's local ``auth.json`` (never logged)."""
    target_provider = (provider or "").strip().lower()
    if not target_provider:
        return ""
    if auth_path is not None:
        candidates = [auth_path]
    else:
        candidates = [Path.home() / ".local" / "share" / "opencode" / "auth.json"]
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(Path(local_app_data) / "opencode" / "auth.json")
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        entry = payload.get(target_provider)
        if (
            isinstance(entry, dict)
            and str(entry.get("type") or "").strip().lower() == "api"
            and isinstance(entry.get("key"), str)
            and entry["key"].strip()
        ):
            return entry["key"].strip()
    return ""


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
    colab_notebook_url: str = ""
    gateway_sync_file: str = ""
    vlm_model: str = "Qwen/Qwen2.5-VL-7B-Instruct"

    backend_mode: BackendMode = "auto"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_stt_model: str = "gemini-3.5-flash-lite"
    escalation_model: str = ""
    openai_stt_model: str = "whisper-large-v3-turbo"
    stt_provider: Literal["auto", "local", "gemini", "openai_compatible"] = "auto"
    local_stt_model: Literal["auto", "base.en", "tiny.en"] = "auto"
    stt_api_url: str = ""
    stt_api_key: str = ""
    capture_max_edge: int = 1280

    glass_theme: GlassTheme = GlassTheme.DARK
    wake_word_enabled: bool = True
    wake_phrase: str = "hey_ima"
    wake_word_threshold: float = 0.18
    wake_word_boost: float = 1.7
    wake_chime_enabled: bool = True
    mic_device: str = ""
    tts_enabled: bool = True
    tts_provider: str = "auto"
    tts_voice: str = "af_heart"
    pocket_tts_voice: str = "alba"
    edge_tts_voice: str = "en-US-AvaMultilingualNeural"
    gemini_tts_model: str = "gemini-3.8-flash-lite-tts"
    gemini_tts_voice: str = "Aoede"
    chatterbox_variant: str = "turbo"
    chatterbox_voice_prompt: str = ""
    chatterbox_device: str = "auto"
    chatterbox_exaggeration: float = 0.5
    chatterbox_cfg_weight: float = 0.5
    tts_speed: float = 1.0
    assistant_persona: str = ""
    assistant_mode: Literal["buddy", "work"] = "buddy"
    work_live_thoughts: bool = True
    security_tier: SecurityTier = "balanced"
    agent_tier1_auto: bool = True
    agent_max_steps: int = 35
    agent_settle_ms: int = 250
    agent_cursor_enabled: bool = True
    agent_takeover_enabled: bool = True
    live_steering_enabled: bool = True
    continuous_listening: bool = True
    som_overlay_enabled: bool = True
    takeover_esc_window_s: float = 1.0
    takeover_motion_events: int = 3
    takeover_motion_window_s: float = 0.25
    takeover_motion_jitter_px: int = 8
    takeover_ignore_modifier_keys: bool = True

    guide_overlay_enabled: bool = True
    guide_refine_enabled: bool = True
    guide_refine_timeout_s: float = 8.0
    instant_commands_enabled: bool = True
    vad_noise_escape_enabled: bool = False
    vad_silence_ms: int = 700
    vad_adaptive_silence_ms: int = 1000
    vad_smart_endpoint_enabled: bool = True
    vad_unfinished_silence_ms: int = 2200
    vad_max_record_seconds: float = 40.0
    wake_hotkeys: list[str] = Field(
        default_factory=lambda: ["Alt+Space", "Ctrl+Shift+Space", "Ctrl+Alt+Space"]
    )
    kill_switch_hotkeys: list[str] = Field(
        default_factory=lambda: ["F12", "Ctrl+Shift+F12", "Ctrl+Alt+Pause"]
    )
    screen_heartbeat_s: float = 0.0
    auto_approve_copy: bool = True
    auto_approve_allowlisted_apps: bool = True
    local_only_privacy: bool = False
    allow_cloud_tts: bool = True
    telemetry_enabled: bool = True

    hot_image_limit: int = 2
    hot_text_turns: int = 8
    work_history_turns: int = 2
    session_idle_reset_minutes: float = 10.0
    session_max_turns: int = 20
    idle_ccu_warning_minutes: int = 20
    health_poll_seconds: int = 30

    allowed_project_roots: list[str] = Field(default_factory=lambda: [r"D:\Project\IMA"])
    allowed_read_roots: list[str] = Field(default_factory=lambda: [str(Path.home()), r"D:\\"])
    privacy_blocked_processes: list[str] = Field(default_factory=_default_privacy_processes)
    privacy_blocked_title_keywords: list[str] = Field(default_factory=_default_privacy_keywords)

    @property
    def local_only(self) -> bool:
        """Alias used by EgressPolicy.from_settings."""
        return bool(self.local_only_privacy)

    def resolve_gemini_api_key(self) -> str:
        """Return explicit Gemini API key or fall back to GEMINI_API_KEY / GOOGLE_API_KEY."""
        return (
            (self.gemini_api_key or "").strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )

    def resolve_gateway_token(self, *, auth_path: Path | None = None) -> str:
        """Return explicit gateway token or auto-load provider key from env / OpenCode ``auth.json``."""
        explicit = (self.gateway_token or "").strip()
        if explicit:
            return explicit
        host = (urlparse((self.gateway_url or "").strip()).hostname or "").lower()
        mapping = _OPENCODE_HOST_PROVIDER.get(host)
        if mapping is None:
            return ""
        provider, env_name = mapping
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
        return resolve_opencode_auth_key(provider, auth_path=auth_path)

    def effective_backend_mode(self) -> EffectiveBackendMode:
        """Resolve effective backend from explicit backend_mode or auto-detection."""
        if self.backend_mode != "auto":
            return self.backend_mode
        if self.resolve_gemini_api_key() and not self.local_only_privacy:
            return "gemini"
        raw_url = (self.gateway_url or "").strip()
        if raw_url:
            host = (urlparse(raw_url).hostname or "").lower()
            if host in OPENAI_COMPATIBLE_HOSTS:
                return "openai_compatible"
        return "colab"

    def save(self, path: Path | None = None) -> Path:
        """Persist this settings object atomically to JSON."""
        return save_settings(self, path)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_backend_mode(cls, data: object) -> object:
        if isinstance(data, dict):
            raw_mode = data.get("backend_mode")
            if isinstance(raw_mode, str) and raw_mode.strip().lower() == "opencode_cli":
                updated = dict(data)
                updated["backend_mode"] = "auto"
                return updated
        return data

    @model_validator(mode="after")
    def _sync_privacy_defaults(self) -> "ImaSettings":
        if self.local_only_privacy:
            self.allow_cloud_tts = False
        elif (
            str(self.tts_provider or "").strip().lower() in ("local", "chatterbox")
            and "allow_cloud_tts" not in self.model_fields_set
        ):
            self.allow_cloud_tts = False
        return self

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
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings JSON root must be an object")
            env_keys = {k.upper() for k in os.environ}
            filtered = {
                k: v for k, v in raw.items()
                if f"IMA_{str(k).upper()}" not in env_keys
            }
            return ImaSettings(**filtered)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("Failed to load settings from %s (%s); using defaults.", target, exc)
    return ImaSettings()


def save_settings(settings: ImaSettings, path: Path | None = None) -> Path:
    """Persist settings atomically to JSON and return the written path."""
    target = path or default_settings_path(settings.data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        payload = settings.model_dump(mode="json")
        # Never persist an environment-sourced GEMINI_API_KEY / GOOGLE_API_KEY when gemini_api_key is unset.
        if not (settings.gemini_api_key or "").strip():
            payload["gemini_api_key"] = ""
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def startup_launcher_path() -> Path:
    """Return the Windows per-user Startup VBScript path for auto-launching IMA on login."""
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "IMA.vbs"


def is_windows_autostart_enabled(launcher_path: Path | None = None) -> bool:
    """Return ``True`` when the IMA Startup launcher file exists."""
    if sys.platform != "win32" and launcher_path is None:
        return False
    return (launcher_path or startup_launcher_path()).is_file()


def set_windows_autostart(
    enabled: bool,
    *,
    project_root: Path | None = None,
    pythonw_exe: Path | None = None,
    launcher_path: Path | None = None,
) -> bool:
    """Create or remove the silent Windows Startup VBScript launcher for IMA."""
    target = launcher_path or startup_launcher_path()
    if not enabled:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove startup launcher %s: %s", target, exc)
        return target.is_file()

    root = (project_root or Path(r"D:\Project\IMA")).resolve(strict=False)
    py_exe = pythonw_exe
    if py_exe is None:
        venv_pyw = root / ".venv" / "Scripts" / "pythonw.exe"
        py_exe = venv_pyw if venv_pyw.is_file() else Path(sys.executable)

    root_vbs = str(root).replace('"', '""')
    py_vbs = str(py_exe).replace('"', '""')
    script = (
        'Set shell = CreateObject("WScript.Shell")\n'
        f'shell.CurrentDirectory = "{root_vbs}"\n'
        f'shell.Run """{py_vbs}"" -m ima.main", 0, False\n'
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(script, encoding="utf-8")
    return True
