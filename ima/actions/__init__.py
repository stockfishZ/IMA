"""Safety gate: deterministic policy, HWND-verified executor, F12 kill switch, audit trail."""

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy

__all__ = ["ActionExecutor", "ActionPolicy", "AuditLogger", "KillSwitch"]
