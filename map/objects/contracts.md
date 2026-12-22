---
type: object
universe: live
status: verified
verified_commit: uncommitted
description: Shared enums, Pydantic models, settings, security tiers, and API key presets
---

# Contracts & Settings

Shared domain types (`ima/models.py`), persisted settings (`ima/config.py`), and provider preset lists (`ima/ui/settings_presets.py`).

## Source citations

- Enums & models: `ima/models.py:40` (`GlassTheme`), `:47` (`AssistantMode`), `:54` (`WindowInfo`), `:63` (`CaptureResult`), `:78` (`PermissionTier`), `:101` (v2.1 GUI `ActionType` values), `:113` (`ActionProposal`), `:126` (`PolicyDecision`), `:135` (`ActionResult`), `:180` (`AssistantReply`), `:191` (`AuditRecord`)
- Backend & security tiers: `ima/config.py:54` (`OPENAI_COMPATIBLE_HOSTS`), `:67` (`BackendMode`/`EffectiveBackendMode`), `:69` (`SecurityTier`/`SECURITY_TIER_PRESETS`), `:90` (`normalize_security_tier`), `:98` (`apply_security_tier_to_settings`), `:109` (`_OPENCODE_HOST_PROVIDER`/`resolve_opencode_auth_key`)
- Settings model: `ima/config.py:150` (`ImaSettings`), `:169`–`:178` (backend/STT), `:189`–`:195` (TTS), `:202`–`:208` (Buddy/Work, security tier, hands/takeover), `:215`–`:234` (VAD, hotkeys, context, session), `:248`–`:297` (key resolvers & `_sync_privacy_defaults`)
- UI presets: `ima/ui/settings_presets.py:9` (`BACKEND_MODE_OPTIONS`), `:17` (`OPENCODE_FREE_VISION_MODELS`), `:23` (`OPENAI_PROVIDER_PRESETS`), `:105` (`SECURITY_TIER_OPTIONS`), `:111` (`SECURITY_TIER_HINTS`)
- Shim: `ima/ui/tray_settings.py` (pure re-export only; do not add logic or new imports)

## Known traps

- `SECURITY_TIER_PRESETS["turbo"]` (`ima/config.py:77-86`) shares booleans with `"balanced"`; `turbo`-only auto rules live in `ima/actions/policy.py:998-1038`.
- `_sync_privacy_defaults` (`ima/config.py:288-297`) forces `allow_cloud_tts=False` for `local_only_privacy` or default `tts_provider` in `("local", "chatterbox")`.

## If you change this

- **Hits:** `ima/main.py:914`, `:928`, `ima/controller/settings_mixin.py:270`, `ima/ui/settings_dialog.py:77`, `ima/actions/policy.py:575`, `tests/unit/test_security_tiers.py`, `tests/unit/test_v2_1_hands_and_modes.py`, `tests/ui/test_orb_and_hud.py`
- **Does not hit:** `colab/gateway_server.py`, `ima/formatting.py`
