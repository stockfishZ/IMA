---
type: process
universe: live
status: verified
verified_commit: uncommitted
description: Action proposal, security tier policy, acting lock, takeover guard, execution, and audit
consumes: [../objects/contracts.md, ../objects/guide-grounding.md]
produces: []
---

# Hands & Safety Gate

Action proposal → `ActionPolicy` (Strict/Balanced/Turbo) → optional `SafetySheet` approval → `ActingLock` + `TakeoverMonitor` + `KillSwitch` → `ActionExecutor` / `Win32InputDriver` → `AuditLogger`.

## Steps (source citations)

1. Proposal build & dispatch: `ima/controller/prompt_helpers.py` (`_build_action_proposal` incl. `window_control` + `browser_*` + aliases), `ima/controller/actions_mixin.py` (`_execute_instant_match`, `_execute_instant_proposal`, `handle_action_request`, `_apply_action_result`)
2. Policy & tiers: `ima/actions/policy.py` (`ActionPolicy`, `_check_shell_tier3`, `evaluate`, `_evaluate_window_control`, `_evaluate_browser_cdp`, `_evaluate_gui`, `strict`/`turbo` rules); `ima/main.py` (`_sync_policy_from_settings`, `set_security_tier`)
3. User approval & UIPI fallback: `ima/ui/safety_sheet.py`, `ima/controller/actions_mixin.py` (`_show_uipi_guide_fallback`, `_wait_for_safety_decision`, `_on_safety_approved`, `_on_safety_cancelled`)
4. Guards & kill switch: `ima/actions/acting_lock.py:24` (`ActingLock`), `ima/actions/takeover.py:80` (`TakeoverDetector`), (`TakeoverMonitor` w/ `is_own_window` & `ignored_hotkey_vks` exemptions), `ima/actions/kill_switch.py:86` (`KillSwitch`), `ima/main.py` (`_ensure_takeover_armed`, `_parse_ignored_wake_hotkeys`, `_on_takeover_from_thread`, `_on_kill_qt` w/ `_stop_steer_listener()` + `release_all_inputs()`)
5. Execution, desktop tools, opt-in loopback CDP, persistent shell & Win32 input: `ima/actions/executor.py` (`ActionExecutor` slim facade w/ `set_abort_event`, `READ_SCREEN_TEXT` + `window_control` + `browser_*` dispatch, `foreground_hwnd_fn`/`focus_hwnd_fn` DI seams, `IMA_EVENT_TAG`-stamped `_Win32Keyboard.send_ctrl_v`, non-text-safe `_Win32Clipboard.restore`), `ima/actions/gui_executor.py` (`GuiExecutorMixin`: `_ensure_gui_target_focused` auto-focus before keyboard/pointer actions w/ `focus_failed` guard, `TYPE_TEXT` target/`clear_first`/clipboard fast-path, `WindowFromPoint` `occluded_by` precheck, `UI_PRESS` zero-delta click retry, grounded click-echo skip), `ima/actions/file_and_shell_executor.py` (`FileAndShellExecutorMixin`: `window_control` + lazy `browser_cdp` handlers, `_shell_timeout_and_hint` runaway recursive scan guard, `write_file` retry + `.tmp` cleanup, single-fetch `focus_window`, bounded `open_app` HWND poll, `prewarm_shell_async`), `ima/actions/desktop_tools.py` (`execute_read_screen_text`, `window_control_action`, `focus_window_hardened`, `focus_window_by_target(..., windows=...)`, `format_click_echo`, `resolve_row_target`), `ima/actions/browser_cdp.py` (`is_cdp_available`, `browser_tabs`, `browser_navigate`, `browser_read_dom`, `browser_act`, `LoopbackWebSocket`), `ima/actions/shell_session.py` (`PersistentPowerShellSession`), `ima/actions/input_win32.py` (`Win32InputDriver`, `is_own_window`)
6. Audit: `ima/actions/audit.py:27` (`AuditLogger`)

## If you change this

- **Hits:** `tests/unit/test_steer_ui_and_takeover.py`, `tests/unit/test_phase1_2_e2e_qa.py`, `tests/unit/test_tier3_browser_cdp_and_instant.py`, `tests/unit/test_tier3_any_model_guarantee.py`, `tests/unit/test_tier3_integration.py`, `tests/unit/test_tier1_reliability_fixes.py`, `tests/unit/test_tier2_executor_and_hud_thoughts.py`, `tests/unit/test_desktop_tools.py`, `tests/unit/test_shell_session.py`, `tests/unit/test_phase3_executor.py`, `tests/unit/test_phase3_uia.py`, `tests/unit/test_v2_1_hands_and_modes.py`, `tests/unit/test_security_tiers.py`, `tests/unit/test_policy_denylist.py`, `tests/unit/test_instant_commands.py`, `tests/ui/test_safety_sheet.py`
- **Does not hit:** `ima/audio/`, `ima/memory/context_builder.py`, `colab/gateway_server.py`
