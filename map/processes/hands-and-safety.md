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

1. Proposal build & dispatch: `ima/controller/prompt_helpers.py:647` (`_build_action_proposal`), `ima/controller/actions_mixin.py:384` (`handle_action_request`), `:445` (`_apply_action_result`)
2. Policy & tiers: `ima/actions/policy.py:523` (`ActionPolicy`), `:544` (`_check_shell_tier3`), `:575` (`evaluate`), `:897` (`_evaluate_gui`), `:697`/`:817`/`:1017`/`:1059` (`strict` locks), `:998`–`:1038` (`turbo` auto-type/edit keys); `ima/main.py:914` (`_sync_policy_from_settings`), `:928` (`set_security_tier`)
3. User approval & UIPI fallback: `ima/ui/safety_sheet.py` (492 lines), `ima/controller/actions_mixin.py:298` (`_show_uipi_guide_fallback`), `:369` (`_wait_for_safety_decision`), `:481` (`_on_safety_approved`), `:501` (`_on_safety_cancelled`)
4. Guards & kill switch: `ima/actions/acting_lock.py:22` (`ActingLock`), `ima/actions/takeover.py:78` (`TakeoverDetector`), `:295` (`TakeoverMonitor`), `ima/actions/kill_switch.py:81` (`KillSwitch`), `ima/main.py:527` (`_ensure_takeover_armed`), `:748` (`_on_takeover_from_thread`), `:808` (`_on_kill_qt`)
5. Execution & Win32 input: `ima/actions/executor.py:557` (`ActionExecutor`), `:641` (`execute`), `:750` (`_execute_gui`), `:1064` (`_verify_safe_actual_window`), `:1150` (`_execute_shell`), `ima/actions/input_win32.py:908` (`Win32InputDriver`)
6. Audit: `ima/actions/audit.py:27` (`AuditLogger`)

## If you change this

- **Hits:** `tests/unit/test_v2_1_hands_and_modes.py`, `tests/unit/test_security_tiers.py`, `tests/unit/test_policy_denylist.py`, `tests/unit/test_instant_commands.py`, `tests/ui/test_safety_sheet.py`
- **Does not hit:** `ima/audio/`, `ima/memory/context_builder.py`, `colab/gateway_server.py`
