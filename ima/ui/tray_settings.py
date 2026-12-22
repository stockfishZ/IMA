"""Backward-compatibility re-export shim for split tray/settings modules."""

from ima.ui.settings_dialog import (
    _ICON_EYE_CLOSED,
    _ICON_EYE_OPEN,
    _PAINT_CARD_SUPPORTS_NATIVE_DWM,
    SettingsDialog,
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
    format_sync_path_diagnostic,
    is_linux_drive_sync_path,
)
from ima.ui.tray_controller import TrayController

__all__ = [
    "BACKEND_MODE_OPTIONS",
    "OPENAI_PROVIDER_PRESETS",
    "OPENCODE_FREE_VISION_MODELS",
    "SECURITY_TIER_HINTS",
    "SECURITY_TIER_OPTIONS",
    "SettingsDialog",
    "TrayController",
    "_ICON_EYE_CLOSED",
    "_ICON_EYE_OPEN",
    "_NoWheelComboBox",
    "_PAINT_CARD_SUPPORTS_NATIVE_DWM",
    "_WidthLockedScrollArea",
    "_detect_openai_provider_preset",
    "_get_openai_provider_preset",
    "format_sync_path_diagnostic",
    "is_linux_drive_sync_path",
]
