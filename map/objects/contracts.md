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

- Enums & models: `ima/models.py:40` (`GlassTheme`), `:47` (`AssistantMode`), `:54` (`WindowInfo`), `:63` (`CaptureResult`), `:78` (`PermissionTier`), `ActionType` (incl. Phase 3 desktop/file tools + Tier 3 `window_control`, `browser_tabs`, `browser_navigate`, `browser_read_dom`, `browser_act`), `ActionProposal`, `PolicyDecision`, `ActionResult`, `AssistantReply`, `AuditRecord`
- Backend & security tiers: `ima/config.py:54` (`OPENAI_COMPATIBLE_HOSTS`), `:66` (`BackendMode`/`EffectiveBackendMode`, legacy `"opencode_cli"` coerced to `"auto"`), `:68` (`SecurityTier`, `:70` `SECURITY_TIER_PRESETS`), `:89` (`normalize_security_tier`), `:97` (`apply_security_tier_to_settings`), `:108` (`_OPENCODE_HOST_PROVIDER`/`resolve_opencode_auth_key`; `opencode.ai` removed)
- Settings model: `ima/config.py:148` (`ImaSettings`, incl. `live_steering_enabled`, `continuous_listening`, `som_overlay_enabled`, `takeover_esc_window_s`, `takeover_motion_events`, `takeover_motion_window_s`, `takeover_motion_jitter_px`, `takeover_ignore_modifier_keys`)
- UI presets: `ima/ui/settings_presets.py:9` (`BACKEND_MODE_OPTIONS`), `:16` (`OPENAI_PROVIDER_PRESETS`), `:89` (`SECURITY_TIER_OPTIONS`), `:95` (`SECURITY_TIER_HINTS`; OpenCode removed, default preset `"deepseek"`)
- Shim: `ima/ui/tray_settings.py` (pure re-export only; do not add logic or new imports)

## Known traps

- `SECURITY_TIER_PRESETS["turbo"]` (`ima/config.py:81-85`) shares booleans with `"balanced"`; `turbo`-only auto rules live in `ima/actions/policy.py` (`_evaluate_gui`).
- `_sync_privacy_defaults` (`ima/config.py:305-314`) forces `allow_cloud_tts=False` for `local_only_privacy` or default `tts_provider` in `("local", "chatterbox")`.

## If you change this

- **Hits:** `ima/main.py:973`, `:987`, `ima/controller/settings_mixin.py:273`, `ima/ui/settings_dialog.py:137`, `ima/actions/policy.py:708`, `tests/unit/test_security_tiers.py`, `tests/unit/test_v2_1_hands_and_modes.py`, `tests/ui/test_orb_and_hud.py`
- **Does not hit:** `colab/gateway_server.py`, `ima/formatting.py`
