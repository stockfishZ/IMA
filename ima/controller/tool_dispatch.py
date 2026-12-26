"""Tool routing, inline Work-mode power tools, safe GUI micro-batching, and DSML/tool-error repair."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ima.actions.policy import _GUI_ACTIONS
from ima.audio.speech_filter import IncrementalSpeechChunker, filter_for_speech
from ima.audio.tts import SpeechStream
from ima.client.gateway_client import _repair_tool_args_json
from ima.controller.post_action_verify import (
    DistressLadder,
    extract_pixel_changed,
    parse_click_verify_feedback,
    verify_post_gui_action,
)
from ima.controller.prompt_helpers import (
    _accepts_kwarg,
    _build_action_proposal,
    _coerce_int,
    _extract_snippet,
    _format_capture_user_message,
    _format_work_step_label,
    _gui_action_signature,
    _gui_not_found_key,
    _gui_target_key,
    _is_full_image_user_msg,
    _parse_gui_action_json,
    format_tool_validation_error,
    resolve_tool_alias,
)
from ima.controller.task_state import (
    OscillationTracker,
    TaskStateLedger,
    action_may_open_overlay,
    format_action_target,
)
from ima.controller.steering import SteeringMailbox
from ima.controller.tools import (
    SEARCH_MEMORY_TOOL_NAME,
    _NOT_FOUND_ABORT_LIMIT,
    _SPATIAL_GUARD_ACTIONS,
    _SPATIAL_MISS_LIMIT,
    _SPATIAL_MISS_RADIUS_PX,
    _WORK_CAPTURE_MIN_MAX_EDGE,
)
from ima.models import ActionProposal, ActionType, AssistantReply, CaptureResult, ImaState, PermissionTier
from ima.security.redact import redact_secrets
from ima.telemetry.clock import TurnClock

log = logging.getLogger("ima.main")

_INLINE_WORK_POWER_TOOLS = frozenset(
    {
        ActionType.OPEN_APP,
        ActionType.OPEN_URL,
        ActionType.RUN_SHELL_COMMAND,
        ActionType.WRITE_FILE,
        ActionType.PATCH_FILE,
        ActionType.COPY_TO_CLIPBOARD,
        ActionType.PASTE_TO_ACTIVE_WINDOW,
        ActionType.WINDOW_CONTROL,
        ActionType.BROWSER_TABS,
        ActionType.BROWSER_NAVIGATE,
        ActionType.BROWSER_ACT,
    }
)
_WINDOW_REFRESH_POWER_TOOLS = frozenset(
    {
        ActionType.OPEN_APP,
        ActionType.OPEN_URL,
        ActionType.WINDOW_CONTROL,
        ActionType.BROWSER_TABS,
        ActionType.BROWSER_NAVIGATE,
        ActionType.BROWSER_ACT,
    }
)
READ_SCREEN_TEXT_TOOL_NAME = "read_screen_text"

_SPECULATIVE_TIER0_TOOLS = frozenset(
    {
        ActionType.READ_FILE.value,
        ActionType.LIST_DIRECTORY.value,
        ActionType.SEARCH_FILES.value,
        ActionType.GREP_FILES.value,
        ActionType.LIST_WINDOWS.value,
        ActionType.READ_CLIPBOARD.value,
        SEARCH_MEMORY_TOOL_NAME,
        READ_SCREEN_TEXT_TOOL_NAME,
        ActionType.BROWSER_READ_DOM.value,
        ActionType.BROWSER_TABS.value,
    }
)
_MICRO_BATCH_CONTINUATION_ACTIONS = frozenset({ActionType.TYPE_TEXT, ActionType.PRESS_KEY})
_TARGET_ARG_KEYS = ("element_id", "point_2d", "start_point_2d", "box_2d", "x", "y", "x1", "y1")
_MICRO_BATCH_SETTLE_S = 0.03
_MAX_VALIDATION_ERRORS_PER_TURN = 2

_LEAKED_TOOL_TAG_RE = re.compile(
    r"<(?:tool_call|function_call)>\s*([\s\S]*?)\s*</(?:tool_call|function_call)>",
    re.IGNORECASE,
)
_DSML_INVOKE_RE = re.compile(
    r"<[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*invoke\s+name=[\"']([^\"']+)[\"'][^>]*>"
    r"([\s\S]*?)"
    r"</[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*invoke>",
    re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    r"<[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*parameter\s+name=[\"']([^\"']+)[\"']([^>]*)>"
    r"([\s\S]*?)"
    r"</[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*parameter>",
    re.IGNORECASE,
)
_XML_INVOKE_RE = re.compile(
    r"<invoke\s+name=[\"']([^\"']+)[\"'][^>]*>([\s\S]*?)</invoke>",
    re.IGNORECASE,
)
_XML_PARAM_RE = re.compile(
    r"<parameter\s+name=[\"']([^\"']+)[\"']([^>]*)>([\s\S]*?)</parameter>",
    re.IGNORECASE,
)
_STRING_TRUE_ATTR_RE = re.compile(r"\bstring\s*=\s*[\"']true[\"']", re.IGNORECASE)
_JSON_NUM_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$")
_LEAKED_MARKUP_STRIP_RE = re.compile(
    r"<[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*(?:function_)?calls[^>]*>[\s\S]*?</[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*(?:function_)?calls>"
    r"|<[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*invoke\b[^>]*>[\s\S]*?</[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*invoke>"
    r"|<(?:tool_calls?|function_calls?)>[\s\S]*?</(?:tool_calls?|function_calls?)>"
    r"|<[^>]*DSML[^>]*>[\s\S]*?(?:</[^>]*DSML[^>]*>|$)"
    r"|<invoke\b[\s\S]*?</invoke>",
    re.IGNORECASE,
)


def _append_note_to_followups(followup_user_msgs: list[dict[str, Any]], note_text: str) -> None:
    """Attach ``note_text`` onto the tail user message (avoiding consecutive user roles)."""
    if not note_text:
        return
    if followup_user_msgs and followup_user_msgs[-1].get("role") == "user":
        tail = followup_user_msgs[-1]
        content = tail.get("content")
        if isinstance(content, list):
            followup_user_msgs[-1] = {
                **tail,
                "content": [*content, {"type": "text", "text": note_text}],
            }
            return
        if isinstance(content, str):
            followup_user_msgs[-1] = {
                **tail,
                "content": [{"type": "text", "text": content}, {"type": "text", "text": note_text}],
            }
            return
    followup_user_msgs.append({"role": "user", "content": [{"type": "text", "text": note_text}]})


def _append_round_tool_messages(
    messages: list[dict[str, Any]],
    *,
    round_text: str,
    auto_read_pairs: list[tuple[dict[str, Any], ActionProposal | None]],
    auto_read_results: list[tuple[dict[str, Any], ActionProposal | None, str]],
    zoom_images: list[tuple[str, list[int]]],
    followup_user_msgs: list[dict[str, Any]],
) -> int | None:
    """Append assistant tool_calls, tool results, zoom crops, and followups; return zoom start idx."""
    tool_calls: list[dict[str, Any]] = []
    for raw_ev, prop in auto_read_pairs:
        tc_entry: dict[str, Any] = {
            "id": str(raw_ev.get("id") or (prop.id if prop is not None else "call_0")),
            "type": "function",
            "function": {
                "name": str(raw_ev.get("name") or (prop.action_type.value if prop is not None else "unknown")),
                "arguments": json.dumps(raw_ev.get("arguments") or {}),
            },
        }
        thought_sig = raw_ev.get("thought_signature")
        if isinstance(thought_sig, str) and thought_sig:
            tc_entry["extra_content"] = {"google": {"thought_signature": thought_sig}}
        tool_calls.append(tc_entry)
    messages.append({"role": "assistant", "content": round_text or "", "tool_calls": tool_calls})
    for raw_ev, prop, tool_out in auto_read_results:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": str(raw_ev.get("id") or (prop.id if prop is not None else "call_0")),
                "content": tool_out,
            }
        )
    round_zoom_start_idx: int | None = len(messages) if zoom_images else None
    merged_user_parts: list[dict[str, Any]] = []
    for zoom_uri, box_norm in zoom_images:
        merged_user_parts.append(
            {
                "type": "text",
                "text": (
                    f"Zoomed native crop covering full-window box_2d={box_norm} (0-1000). "
                    "If the control is in Visible UI controls, pass its element_id to annotate_screen "
                    "or click/ui_press; otherwise pass zoom_relative: true with box_2d/point_2d "
                    "relative to this crop (0=top/left, 1000=bottom/right), or full-window box_2d "
                    "inside this region."
                ),
            }
        )
        merged_user_parts.append({"type": "image_url", "image_url": {"url": zoom_uri}})
    for user_msg in followup_user_msgs:
        content = user_msg.get("content")
        if isinstance(content, list):
            merged_user_parts.extend(dict(p) for p in content if isinstance(p, dict))
        elif isinstance(content, str) and content:
            merged_user_parts.append({"type": "text", "text": content})
    if merged_user_parts:
        messages.append({"role": "user", "content": merged_user_parts})
    return round_zoom_start_idx


def _capture_window_title(capture: CaptureResult | None) -> str:
    win = getattr(capture, "window", None)
    return str(getattr(win, "title", "") or "") if win is not None else ""


def _short_tool_outcome(out_txt: str, *, default_ok: str = "ok") -> str:
    clean = " ".join(str(out_txt or "").split())
    low = clean.lower()
    if low.startswith(("blocked", "error", "failed", "invalid", "not executed", "tool error")):
        return clean[:48]
    return default_ok


def _coerce_xml_param_value(raw_val: str, attr_text: str) -> Any:
    """Coerce XML/DSML parameter text to bool/number/JSON unless ``string=\"true\"`` is specified."""
    if _STRING_TRUE_ATTR_RE.search(attr_text or ""):
        return raw_val
    stripped = raw_val.strip()
    if not stripped:
        return raw_val
    low = stripped.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if _JSON_NUM_RE.match(stripped) or stripped[0] in ("{", "["):
        try:
            return json.loads(stripped)
        except ValueError:
            if stripped[0] in ("{", "["):
                repaired = _repair_tool_args_json(stripped)
                if repaired is not None:
                    return repaired
    return raw_val


def salvage_leaked_tool_calls(text: str) -> list[dict[str, Any]]:
    """Extract executable OpenAI-style tool calls from DeepSeek DSML, Qwen JSON, and Anthropic XML leaks."""
    if not text:
        return []
    found: list[tuple[int, str, dict[str, Any]]] = []

    # 1. DeepSeek fullwidth (<｜DSML｜invoke ...>) and ASCII (<|DSML|invoke ...>) blocks
    for match in _DSML_INVOKE_RE.finditer(text):
        name = match.group(1).strip()
        if not name:
            continue
        args: dict[str, Any] = {}
        for p_match in _DSML_PARAM_RE.finditer(match.group(2)):
            p_name = p_match.group(1).strip()
            if p_name:
                args[p_name] = _coerce_xml_param_value(p_match.group(3), p_match.group(2))
        found.append((match.start(), name, args))

    # 2. Qwen / Hermes (<tool_call>{...}</tool_call> and <function_call>{...}</function_call>)
    for match in _LEAKED_TOOL_TAG_RE.finditer(text):
        raw_json = match.group(1).strip()
        obj: dict[str, Any] | None = None
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                obj = parsed
        except ValueError:
            obj = _repair_tool_args_json(raw_json)
        if not isinstance(obj, dict):
            continue
        name = str(obj.get("name") or "").strip()
        raw_args = obj.get("arguments")
        if raw_args is None:
            raw_args = obj.get("parameters")
        if raw_args is None:
            raw_args = {}
        elif isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args)
                raw_args = parsed_args if isinstance(parsed_args, dict) else _repair_tool_args_json(raw_args)
            except ValueError:
                raw_args = _repair_tool_args_json(raw_args)
        if not name or not isinstance(raw_args, dict):
            continue
        found.append((match.start(), name, raw_args))

    # 3. Anthropic / generic XML (<invoke name="..."><parameter name="...">...</parameter></invoke>)
    for match in _XML_INVOKE_RE.finditer(text):
        name = match.group(1).strip()
        if not name:
            continue
        args = {}
        for p_match in _XML_PARAM_RE.finditer(match.group(2)):
            p_name = p_match.group(1).strip()
            if p_name:
                args[p_name] = _coerce_xml_param_value(p_match.group(3), p_match.group(2))
        found.append((match.start(), name, args))

    found.sort(key=lambda item: item[0])
    return [
        {
            "type": "tool_call",
            "id": f"salvaged_{idx}_{uuid.uuid4().hex[:6]}",
            "name": name,
            "arguments": args,
        }
        for idx, (_pos, name, args) in enumerate(found)
    ]


def is_executable_salvaged_tool_call(
    tool_ev: dict[str, Any],
    valid_tool_names: list[str] | set[str],
) -> bool:
    """Return True iff a salvaged leaked tool call has a known tool name and schema-valid arguments."""
    resolved = resolve_tool_alias(tool_ev.get("name"))
    if not resolved or resolved not in valid_tool_names:
        return False
    args = tool_ev.get("arguments")
    if not isinstance(args, dict):
        return False
    if resolved in (
        ActionType.CLICK.value,
        ActionType.DOUBLE_CLICK.value,
        ActionType.RIGHT_CLICK.value,
        ActionType.MOVE_MOUSE.value,
        ActionType.DRAG.value,
        ActionType.SCROLL.value,
    ):
        has_grounding = any(
            args.get(k) is not None and str(args.get(k)).strip() != ""
            for k in ("element_id", "point_2d", "start_point_2d", "box_2d")
        )
        if not has_grounding:
            return False
    elif resolved == ActionType.PRESS_KEY.value:
        if not str(args.get("keys") or args.get("key") or "").strip():
            return False
    elif resolved == ActionType.TYPE_TEXT.value:
        if not str(args.get("text") or "").strip():
            return False
    elif resolved == ActionType.WINDOW_CONTROL.value:
        if not str(args.get("op") or args.get("operation") or "").strip():
            return False
    elif resolved == ActionType.BROWSER_NAVIGATE.value:
        if not str(args.get("url") or "").strip():
            return False
    elif resolved == ActionType.BROWSER_ACT.value:
        has_act = bool(str(args.get("action") or args.get("op") or "").strip())
        has_sel = bool(
            str(
                args.get("selector_or_id")
                or args.get("selector")
                or args.get("element_id")
                or args.get("target")
                or ""
            ).strip()
        )
        if not (has_act and has_sel):
            return False
    return True


def is_speculative_tier0_eligible(tool_call: dict[str, Any]) -> bool:
    """Return True ONLY for strictly Tier-0 read-only tools safe to launch mid-stream."""
    if not isinstance(tool_call, dict):
        return False
    resolved = resolve_tool_alias(tool_call.get("name"))
    if resolved not in _SPECULATIVE_TIER0_TOOLS:
        return False
    if resolved == ActionType.BROWSER_TABS.value:
        args = tool_call.get("arguments")
        if not isinstance(args, dict):
            return True
        act = str(args.get("action") or args.get("op") or "list").strip().lower() or "list"
        return act == "list"
    return True


def strip_leaked_tool_markup(text: str) -> str:
    """Remove leaked XML/DSML tool markup from plain-text replies (Buddy safety cleanup)."""
    if not text:
        return ""
    cleaned = _LEAKED_MARKUP_STRIP_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def execute_search_memory(store: Any, args: dict[str, Any]) -> str:
    """Tier-0 read-only local SQLite FTS5 search, redacted and token-bounded."""
    query = str(args.get("query") or "").strip()
    if not query:
        return "Memory search requires a non-empty 'query'."
    raw_limit = _coerce_int(args.get("limit"))
    limit = max(1, min(10, raw_limit if raw_limit is not None else 5))
    try:
        rows = store.search_messages(query, limit=limit)
    except Exception as exc:
        return f"Memory search failed: {exc}"
    if not rows:
        return f"No matching local memory entries for {query!r}."
    lines: list[str] = []
    total_chars = 0
    for row in rows:
        role = str(row.get("role") or "msg")
        app = str(row.get("app_name") or "").strip()
        title = str(row.get("window_title") or "").strip()
        where = f"{app} ({title})".strip(" ()") if (app or title) else ""
        snippet = redact_secrets(" ".join(str(row.get("content") or "").split()))[:140]
        entry = f"- [{role}{' · ' + where if where else ''}] {snippet}"
        if total_chars + len(entry) > 780 and lines:
            break
        lines.append(entry)
        total_chars += len(entry)
    return "\n".join(lines)


def execute_read_screen_text_tool(
    capture: CaptureResult | None,
    args: dict[str, Any] | None = None,
    *,
    privacy_guard: Any = None,
) -> str:
    """Tier-0 read-only screen text extraction via lazy desktop_tools.execute_read_screen_text."""
    if capture is None:
        return "Screen text unavailable: no active screenshot capture."
    raw_max = _coerce_int(args.get("max_chars")) if isinstance(args, dict) else None
    max_chars = max(200, min(16000, raw_max if raw_max is not None else 4000))
    try:
        from ima.actions import desktop_tools

        fn = getattr(desktop_tools, "execute_read_screen_text", None)
    except Exception as exc:
        return f"read_screen_text unavailable: {exc}"
    if not callable(fn):
        return "read_screen_text unavailable: execute_read_screen_text is not available."
    try:
        if privacy_guard is not None:
            try:
                result = fn(capture, max_chars=max_chars, privacy_guard=privacy_guard)
            except TypeError:
                result = fn(capture, max_chars=max_chars)
        else:
            result = fn(capture, max_chars=max_chars)
    except Exception as exc:
        return f"read_screen_text failed: {exc}"
    if isinstance(result, dict):
        if result.get("error") and not result.get("text"):
            return f"read_screen_text failed: {result['error']}"
        text = str(result.get("text") or "").strip()
        if not text:
            return "No readable text found on the current screen."
        return redact_secrets(text)[:max_chars]
    text = str(result or "").strip()
    return redact_secrets(text)[:max_chars] if text else "No readable text found on the current screen."


def _has_explicit_target(args: Any) -> bool:
    if not isinstance(args, dict):
        return False
    for key in _TARGET_ARG_KEYS:
        val = args.get(key)
        if val is not None and str(val).strip() != "":
            return True
    return False


def can_micro_batch_next(
    prev_action: ActionType,
    prev_args: Any,
    next_ev: dict[str, Any],
    next_prop: ActionProposal,
    next_decision: Any,
    *,
    prev_ok: bool,
    prev_window_changed: bool,
) -> bool:
    """Return True iff ``next_prop`` can safely skip intermediate capture/settle after ``prev_action``.

    Per blueprint Item 5 & Challenger Conflict #1:
    - Only target-less ``type_text`` / ``press_key`` continuations may batch.
    - Never batch past an approval boundary (``SafetySheet``), error, window switch,
      overlay-opening click, or any call targeting a new spatial/``#id`` location.
    """
    if not prev_ok or prev_window_changed:
        return False
    if not next_decision.allowed or next_decision.requires_approval:
        return False
    if next_prop.action_type not in _MICRO_BATCH_CONTINUATION_ACTIONS:
        return False
    if _has_explicit_target(next_ev.get("arguments")):
        return False
    prev_label = str((prev_args or {}).get("label") or "") if isinstance(prev_args, dict) else ""
    prev_role = str((prev_args or {}).get("element_role") or "") if isinstance(prev_args, dict) else ""
    if action_may_open_overlay(prev_action.value, target_role=prev_role, target_name=prev_label):
        return False
    return True


@dataclass(slots=True)
class TurnLoopState:
    """Mutable per-turn state shared between ``TurnLoopMixin`` and ``ToolDispatchMixin``."""

    is_work_mode: bool
    use_agent_loop: bool
    max_rounds: int
    capture: CaptureResult | None
    effective_capture: CaptureResult | None
    last_ui_table: Any
    last_ui_hwnd: int | None
    ledger: TaskStateLedger
    osc_tracker: OscillationTracker
    distress: DistressLadder
    turn_cancel: threading.Event
    safety_timeout_s: float | None
    steering: SteeringMailbox = field(default_factory=SteeringMailbox)
    steer_count: int = 0
    proposal: ActionProposal | None = None
    holding_acting_lock: bool = False
    takeover_armed: bool = False
    last_gui_sig: tuple[Any, ...] | None = None
    no_change_streak: int = 0
    recent_gui_clicks: list[tuple[str, int, int, int]] = field(default_factory=list)
    not_found_counts: dict[str, int] = field(default_factory=dict)
    work_notice_shown: bool = False
    clipboard_read_in_turn: bool = False
    stop_loop_early: bool = False
    zero_progress_warned: bool = False
    full_text: str = ""
    deferred_warned_names: set[str] = field(default_factory=set)
    validation_error_count: int = 0
    has_escalation_model: bool = False


class ToolDispatchMixin:
    """Multi-pass tool dispatch (reads, inline power tools, safe GUI micro-batching)."""

    @staticmethod
    async def _cancel_speculative_tasks(
        speculative_tasks: dict[str, tuple[ActionProposal | None, asyncio.Task[Any]]] | None,
    ) -> None:
        if not speculative_tasks:
            return
        tasks = [task for _p, task in speculative_tasks.values()]
        speculative_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _maybe_launch_speculative_tier0(
        self,
        tc: Any,
        *,
        active_cap: CaptureResult | None,
        speculative_tasks: dict[str, tuple[ActionProposal | None, asyncio.Task[Any]]] | None,
    ) -> None:
        """Speculatively launch strictly Tier-0 read-only tools on mid-stream ``tool_call_ready``."""
        if speculative_tasks is None or not isinstance(tc, dict) or not is_speculative_tier0_eligible(tc):
            return
        tc_id = str(tc.get("id") or "").strip()
        if not tc_id or tc_id in speculative_tasks:
            return
        resolved = resolve_tool_alias(tc.get("name"))
        if resolved == SEARCH_MEMORY_TOOL_NAME:
            raw_args = tc.get("arguments")
            if isinstance(raw_args, dict):
                speculative_tasks[tc_id] = (
                    None,
                    asyncio.create_task(asyncio.to_thread(execute_search_memory, self.store, raw_args)),
                )
            return
        if resolved == READ_SCREEN_TEXT_TOOL_NAME:
            if getattr(self.privacy_guard, "manual_shield", False):
                return
            raw_args = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
            prop = _build_action_proposal(tc, active_cap, inspect_crop=self._last_inspect_crop)
            if prop is None:
                return
            decision = self.policy.evaluate(prop)
            if decision.allowed and not decision.requires_approval and decision.tier == PermissionTier.READ_ONLY:
                speculative_tasks[tc_id] = (
                    prop,
                    asyncio.create_task(
                        asyncio.to_thread(
                            execute_read_screen_text_tool,
                            active_cap,
                            raw_args,
                            privacy_guard=self.privacy_guard,
                        )
                    ),
                )
            return
        prop = _build_action_proposal(tc, active_cap, inspect_crop=self._last_inspect_crop)
        if prop is None:
            return
        decision = self.policy.evaluate(prop)
        if decision.allowed and not decision.requires_approval and decision.tier == PermissionTier.READ_ONLY:
            speculative_tasks[tc_id] = (
                prop,
                asyncio.create_task(asyncio.to_thread(self.executor.execute, prop, True, self.session_id)),
            )

    async def _dispatch_tool_round(
        self,
        *,
        round_tool_events: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        text_prompt: str,
        clock: Any,
        state: TurnLoopState,
        valid_tool_names: list[str],
        speculative_tasks: dict[str, tuple[ActionProposal | None, asyncio.Task[Any]]] | None = None,
    ) -> tuple[
        list[tuple[dict[str, Any], ActionProposal | None]],
        list[tuple[dict[str, Any], ActionProposal | None, str]],
        list[tuple[str, list[int]]],
        list[dict[str, Any]],
        bool,
    ]:
        """Execute one tool round and return ``(pairs, results, zoom_images, followups, repeated_deferred)``."""
        auto_read_pairs: list[tuple[dict[str, Any], ActionProposal | None]] = []
        auto_read_results: list[tuple[dict[str, Any], ActionProposal | None, str]] = []
        power_planned: list[tuple[dict[str, Any], ActionProposal]] = []
        gui_planned: list[tuple[dict[str, Any], ActionProposal]] = []
        deferred_non_gui: list[tuple[dict[str, Any], ActionProposal]] = []
        zoom_images: list[tuple[str, list[int]]] = []
        followup_user_msgs: list[dict[str, Any]] = []

        clock.mark_dispatch_start()
        active_cap = state.effective_capture or state.capture or self._last_capture

        # Pass 1: partition, resolve aliases, surface validation errors instead of silent drops
        planned: list[tuple[int, str, dict[str, Any], ActionProposal | None, Any]] = []
        coro_indices: list[int] = []
        coros: list[Any] = []
        io_labels: list[str] = []
        has_inspect = False
        has_read = False

        for idx, raw_ev in enumerate(round_tool_events):
            orig_name = str(raw_ev.get("name") or "").strip()
            resolved_name = resolve_tool_alias(orig_name)
            raw_args = raw_ev.get("arguments")
            tc_id = str(raw_ev.get("id") or "").strip()

            if resolved_name == SEARCH_MEMORY_TOOL_NAME:
                if not isinstance(raw_args, dict):
                    err = format_tool_validation_error(orig_name, "arguments must be a JSON object", valid_tools=valid_tool_names)
                    planned.append((idx, "validation_error", raw_ev, None, err))
                    continue
                has_read = True
                io_labels.append("Searching memory…")
                planned.append((idx, "search_memory", raw_ev, None, None))
                coro_indices.append(idx)
                spec_entry = speculative_tasks.pop(tc_id, None) if (speculative_tasks and tc_id) else None
                if spec_entry is not None:
                    coros.append(spec_entry[1])
                else:
                    coros.append(asyncio.to_thread(execute_search_memory, self.store, raw_args))
                continue

            if resolved_name == READ_SCREEN_TEXT_TOOL_NAME:
                if raw_args is not None and not isinstance(raw_args, dict):
                    err = format_tool_validation_error(orig_name, "arguments must be a JSON object", valid_tools=valid_tool_names)
                    planned.append((idx, "validation_error", raw_ev, None, err))
                    continue
                prop = _build_action_proposal(raw_ev, active_cap, inspect_crop=self._last_inspect_crop)
                if prop is None:
                    err = format_tool_validation_error(orig_name or READ_SCREEN_TEXT_TOOL_NAME, "malformed arguments", valid_tools=valid_tool_names)
                    planned.append((idx, "validation_error", raw_ev, None, err))
                    continue
                decision = self.policy.evaluate(prop)
                spec_entry = speculative_tasks.pop(tc_id, None) if (speculative_tasks and tc_id) else None
                if not decision.allowed or decision.requires_approval:
                    if spec_entry is not None and not spec_entry[1].done():
                        spec_entry[1].cancel()
                    if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                        self._record_policy_block(prop, decision)
                    planned.append((idx, "blocked_read", raw_ev, prop, f"Blocked by local safety policy: {decision.reason}"))
                    continue
                has_read = True
                io_labels.append("Reading screen text…")
                planned.append((idx, "read_screen_text", raw_ev, prop, decision))
                coro_indices.append(idx)
                if spec_entry is not None:
                    coros.append(spec_entry[1])
                else:
                    coros.append(
                        asyncio.to_thread(
                            execute_read_screen_text_tool,
                            active_cap,
                            raw_args or {},
                            privacy_guard=self.privacy_guard,
                        )
                    )
                continue

            prop = _build_action_proposal(
                raw_ev,
                active_cap,
                inspect_crop=self._last_inspect_crop,
            )
            if prop is None:
                err = format_tool_validation_error(
                    orig_name or "unknown",
                    "unknown tool or malformed arguments",
                    valid_tools=valid_tool_names,
                )
                planned.append((idx, "validation_error", raw_ev, None, err))
                continue

            is_browser_tabs_list = (
                prop.action_type == ActionType.BROWSER_TABS
                and str(_parse_gui_action_json(prop).get("action") or "list").strip().lower() == "list"
            )

            if prop.action_type == ActionType.ANNOTATE_SCREEN:
                planned.append((idx, "annotate", raw_ev, prop, None))
                coro_indices.append(idx)
                coros.append(self._maybe_refine_annotate_payload(prop, active_cap, context=text_prompt))
            elif prop.action_type == ActionType.INSPECT_REGION:
                decision = self.policy.evaluate(prop)
                if not decision.allowed or decision.requires_approval:
                    if decision.tier == PermissionTier.HARD_BLOCKED:
                        self._record_policy_block(prop, decision)
                    planned.append((idx, "blocked_read", raw_ev, prop, f"Blocked by local safety policy: {decision.reason}"))
                else:
                    has_inspect = True
                    io_labels.append("Inspecting region…")
                    planned.append((idx, "inspect", raw_ev, prop, decision))
                    coro_indices.append(idx)
                    coros.append(asyncio.to_thread(self._prepare_inspect_region, prop, active_cap))
            elif prop.action_type in (
                ActionType.READ_FILE,
                ActionType.LIST_DIRECTORY,
                ActionType.SEARCH_FILES,
                ActionType.GREP_FILES,
                ActionType.LIST_WINDOWS,
                ActionType.READ_CLIPBOARD,
                ActionType.WAIT,
                ActionType.BROWSER_READ_DOM,
            ) or is_browser_tabs_list:
                decision = self.policy.evaluate(prop)
                if decision.allowed and not decision.requires_approval:
                    if prop.action_type == ActionType.READ_CLIPBOARD:
                        state.clipboard_read_in_turn = True
                    has_read = True
                    io_labels.append(f"{prop.label}…")
                    planned.append((idx, "read", raw_ev, prop, decision))
                    coro_indices.append(idx)
                    spec_entry = speculative_tasks.pop(tc_id, None) if (speculative_tasks and tc_id) else None
                    if spec_entry is not None:
                        coros.append(spec_entry[1])
                    elif prop.action_type == ActionType.WAIT:
                        async def _run_interruptible_wait(wait_prop: ActionProposal = prop) -> ActionResult:
                            try:
                                wait_data = _parse_gui_action_json(wait_prop)
                                secs = float(wait_data.get("seconds", 1.0))
                            except (TypeError, ValueError):
                                secs = 1.0
                            secs = max(0.05, min(30.0, secs))
                            w_res = await state.steering.wait_settle(secs, state.turn_cancel)
                            if w_res == "cancelled":
                                return ActionResult(
                                    ok=False,
                                    decision="killed",
                                    error="Wait aborted by user.",
                                )
                            if w_res == "steer":
                                return ActionResult(
                                    ok=True,
                                    decision="approved",
                                    output="Wait interrupted by live user steering.",
                                )
                            return ActionResult(
                                ok=True,
                                decision="approved",
                                output=f"Waited {secs:.1f}s.",
                            )

                        coros.append(_run_interruptible_wait())
                    else:
                        coros.append(asyncio.to_thread(self.executor.execute, prop, True, self.session_id))
                else:
                    if decision.tier == PermissionTier.HARD_BLOCKED:
                        self._record_policy_block(prop, decision)
                    planned.append((idx, "blocked_read", raw_ev, prop, f"Blocked by local safety policy: {decision.reason}"))
            elif prop.action_type == ActionType.OPEN_APP or (
                state.is_work_mode and prop.action_type in _INLINE_WORK_POWER_TOOLS
            ):
                power_planned.append((raw_ev, prop))
            elif prop.action_type in _GUI_ACTIONS:
                state.use_agent_loop = True
                state.max_rounds = max(state.max_rounds, max(1, int(self.settings.agent_max_steps)))
                gui_planned.append((raw_ev, prop))
            elif state.proposal is None:
                state.proposal = prop
            else:
                log.warning("Deferring extra non-read action proposal %s (%s) in same tool round", prop.id, prop.action_type.value)
                deferred_non_gui.append((raw_ev, prop))

        # Pass 2: run Tier-0 read / refine / inspect / search_memory work concurrently (return_exceptions=True)
        if not await state.steering.wait_if_voice_held(state.turn_cancel):
            await self._cancel_speculative_tasks(speculative_tasks)
            for c in coros:
                if asyncio.iscoroutine(c):
                    c.close()
            state.stop_loop_early = True
            clock.mark_dispatch_done()
            return auto_read_pairs, auto_read_results, zoom_images, followup_user_msgs, False
        if state.steering.has_pending_steer():
            await self._cancel_speculative_tasks(speculative_tasks)
            for c in coros:
                if asyncio.iscoroutine(c):
                    c.close()
            clock.mark_dispatch_done()
            return auto_read_pairs, auto_read_results, zoom_images, followup_user_msgs, False

        if has_inspect or has_read:
            status_text = io_labels[0] if len(io_labels) == 1 else f"Running {len(io_labels)} read tools…"
            self.orb.set_state(ImaState.THINKING)
            if state.is_work_mode and hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step(status_text, anchor_center=self.orb.center_point())
            else:
                self.hud.show_thinking(status_text, anchor_center=self.orb.center_point())

        batch_map: dict[int, Any] = {}
        try:
            if coros:
                gathered = await asyncio.gather(*coros, return_exceptions=True)
                batch_map = dict(zip(coro_indices, gathered))
        finally:
            if speculative_tasks:
                leftover = [task for _p, task in speculative_tasks.values()]
                speculative_tasks.clear()
                for task in leftover:
                    if not task.done():
                        task.cancel()
                if leftover:
                    await asyncio.gather(*leftover, return_exceptions=True)

        # Pass 3: apply Pass 2 results in original order
        for idx, kind, raw_ev, prop, meta in planned:
            auto_read_pairs.append((raw_ev, prop))
            tool_name = prop.action_type.value if prop is not None else resolve_tool_alias(raw_ev.get("name"))
            target_desc = format_action_target(tool_name, raw_ev.get("arguments"), prop)

            if kind == "validation_error":
                out_txt = str(meta)
                state.validation_error_count += 1
                state.distress.record_distress("tool validation error", has_escalation_model=state.has_escalation_model)
                state.ledger.record(tool_name or "unknown", target_desc, "validation error", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                if state.validation_error_count >= _MAX_VALIDATION_ERRORS_PER_TURN:
                    state.stop_loop_early = True
                    state.full_text = "Paused — repeated invalid tool calls"
                    state.ledger.paused_reason = state.full_text
                continue

            result_val = batch_map.get(idx)
            if isinstance(result_val, BaseException):
                if isinstance(result_val, asyncio.CancelledError):
                    raise result_val
                out_txt = f"Tool error ({tool_name}): {result_val}"
                state.ledger.record(tool_name, target_desc, f"error: {result_val}", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                continue

            if kind == "search_memory":
                out_txt = str(result_val or "")
                state.distress.record_progress()
                q_txt = str((raw_ev.get("arguments") or {}).get("query") or "")[:36]
                state.ledger.record(SEARCH_MEMORY_TOOL_NAME, f'"{q_txt}"', _short_tool_outcome(out_txt), _capture_window_title(active_cap))
            elif kind == "read_screen_text":
                out_txt = str(result_val or "")
                is_failed = out_txt.startswith("read_screen_text failed:") or out_txt.startswith("Screen text unavailable:")
                if not is_failed:
                    state.distress.record_progress()
                if prop is not None and meta is not None:
                    self.audit.record(
                        self.audit.make_record(
                            session_id=self.session_id,
                            tier=meta.tier,
                            action_type=prop.action_type.value,
                            decision="auto_read",
                            payload=prop.payload,
                            target_app=active_cap.window.process_name if active_cap is not None else None,
                            target_hwnd=active_cap.window.hwnd if active_cap is not None else None,
                            result_status="error" if is_failed else "ok",
                        )
                    )
                state.ledger.record(READ_SCREEN_TEXT_TOOL_NAME, "screen", _short_tool_outcome(out_txt), _capture_window_title(active_cap))
            elif kind == "annotate":
                out_txt = self._execute_annotate_screen(result_val, active_cap)
                state.ledger.record(tool_name, target_desc, _short_tool_outcome(out_txt), _capture_window_title(active_cap))
            elif kind == "inspect":
                out_txt, zoom_info, crop_meta, audit_payload = result_val
                if crop_meta is not None:
                    self._last_inspect_crop = crop_meta
                    if hasattr(self, "_register_inspect_crop"):
                        self._register_inspect_crop(crop_meta)
                if zoom_info is not None:
                    zoom_images.append(zoom_info)
                if audit_payload is not None and prop is not None:
                    self.audit.record(
                        self.audit.make_record(
                            session_id=self.session_id,
                            tier=meta.tier,
                            action_type=prop.action_type.value,
                            decision="auto_read",
                            payload=audit_payload,
                            target_app=active_cap.window.process_name if active_cap is not None else None,
                            target_hwnd=active_cap.window.hwnd if active_cap is not None else None,
                            result_status="ok",
                        )
                    )
                state.ledger.record(tool_name, target_desc, "ok" if zoom_info is not None else _short_tool_outcome(out_txt), _capture_window_title(active_cap))
            elif kind == "read":
                res = result_val
                out_txt = res.output if res.ok else (res.error or "Failed to read target")
                if res.ok:
                    state.distress.record_progress()
                    self._maybe_capture_sticky_fact(state.ledger, tool_name, target_desc, out_txt)
                state.ledger.record(tool_name, target_desc, "ok" if res.ok else f"error: {res.error or 'failed'}", _capture_window_title(active_cap))
            else:
                out_txt = str(meta)
                state.ledger.record(tool_name, target_desc, "blocked", _capture_window_title(active_cap))
            auto_read_results.append((raw_ev, prop, out_txt))

        if state.stop_loop_early:
            clock.mark_dispatch_done()
            return auto_read_pairs, auto_read_results, zoom_images, followup_user_msgs, False

        # Pass 3.5: inline power tools (open_app always; Work Mode also runs shell/file/url/clipboard inline)
        power_switched_window = False
        for raw_ev, prop in power_planned:
            if state.turn_cancel.is_set():
                state.stop_loop_early = True
                break
            if not await state.steering.wait_if_voice_held(state.turn_cancel):
                state.stop_loop_early = True
                break
            if state.steering.has_pending_steer():
                break
            active_cap = state.effective_capture or state.capture or self._last_capture
            switched = await self._execute_inline_power_tool(
                raw_ev=raw_ev,
                prop=prop,
                active_cap=active_cap,
                text_prompt=text_prompt,
                clock=clock,
                state=state,
                auto_read_pairs=auto_read_pairs,
                auto_read_results=auto_read_results,
                followup_user_msgs=followup_user_msgs,
            )
            if switched:
                power_switched_window = True
            if state.stop_loop_early or state.steering.has_pending_steer():
                break

        # Pass 4: sequential GUI execution with safe intra-turn micro-batching
        if not state.stop_loop_early and not state.steering.has_pending_steer() and gui_planned:
            await self._execute_gui_planned(
                gui_planned=gui_planned,
                messages=messages,
                text_prompt=text_prompt,
                clock=clock,
                state=state,
                power_switched_window=power_switched_window,
                auto_read_pairs=auto_read_pairs,
                auto_read_results=auto_read_results,
                followup_user_msgs=followup_user_msgs,
            )

        clock.mark_dispatch_done()
        if state.stop_loop_early or state.turn_cancel.is_set():
            return auto_read_pairs, auto_read_results, zoom_images, followup_user_msgs, False

        repeated_deferred = False
        queued_name = state.proposal.action_type.value if state.proposal is not None else "earlier action"
        active_cap = state.effective_capture or state.capture or self._last_capture
        for raw_ev, prop in deferred_non_gui:
            prop_name = str(raw_ev.get("name") or prop.action_type.value)
            if prop_name in state.deferred_warned_names:
                repeated_deferred = True
            state.deferred_warned_names.add(prop_name)
            deferred_target = format_action_target(prop_name, raw_ev.get("arguments"), prop)
            deferred_msg = (
                f"Not executed: '{queued_name}' is already queued for after this turn "
                f"(limit: 1 non-GUI action per turn). Do NOT retry '{prop_name}' now — "
                f"reply briefly to finish so '{queued_name}' can run."
            )
            auto_read_pairs.append((raw_ev, prop))
            auto_read_results.append((raw_ev, prop, deferred_msg))
            state.ledger.record(prop_name, deferred_target, "deferred (one per round)", _capture_window_title(active_cap))

        return auto_read_pairs, auto_read_results, zoom_images, followup_user_msgs, repeated_deferred

    def _record_policy_block(self, prop: ActionProposal, decision: Any) -> None:
        self.audit.record(
            self.audit.make_record(
                session_id=self.session_id,
                tier=decision.tier,
                action_type=prop.action_type.value,
                decision="blocked_policy",
                payload=prop.payload,
                target_app=prop.target_window.process_name if prop.target_window else None,
                target_hwnd=prop.target_window.hwnd if prop.target_window else None,
                result_status=decision.reason,
            )
        )

    @staticmethod
    def _maybe_capture_sticky_fact(ledger: TaskStateLedger, tool_name: str, target_desc: str, out_txt: str) -> None:
        clean = " ".join(str(out_txt or "").split())
        if not clean:
            return
        if tool_name in ("grep_files", "search_files", "read_clipboard", "run_shell_command", "patch_file", "write_file"):
            ledger.add_fact(f"{tool_name}: {clean[:40]}")
        elif tool_name == "read_file" and target_desc:
            ledger.add_fact(f"read {target_desc}")

    async def _gate_proposal_approval(
        self,
        prop: ActionProposal,
        decision: Any,
        *,
        tool_name: str,
        target_desc: str,
        active_cap: CaptureResult | None,
        state: TurnLoopState,
    ) -> tuple[ActionProposal | None, str | None, bool]:
        """Run SafetySheet approval when required. Returns ``(exec_prop, reject_msg, timed_out)``."""
        if not decision.requires_approval:
            return prop, None, False
        if state.takeover_armed:
            self._set_takeover_armed(False)
            state.takeover_armed = False
        gated = prop.model_copy(update={"tier": decision.tier, "requires_approval": True})
        try:
            if _accepts_kwarg(self._wait_for_safety_decision, "timeout_s"):
                approved = await self._wait_for_safety_decision(gated, timeout_s=state.safety_timeout_s)
            else:
                approved = await self._wait_for_safety_decision(gated)
        except asyncio.TimeoutError:
            await asyncio.to_thread(self._exec_proposal_sync, gated, False, state.turn_cancel)
            notice = "Approval timed out — action not executed"
            state.ledger.record(tool_name, target_desc, "approval timed out", _capture_window_title(active_cap))
            state.ledger.paused_reason = "Approval timed out"
            if state.is_work_mode and hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step(notice, done=True, anchor_center=self.orb.center_point())
                if not self._live_mic_active:
                    self._schedule_work_pill_hide(4500)
                state.work_notice_shown = True
            state.full_text = notice
            state.stop_loop_early = True
            return None, notice, True
        if not approved:
            await asyncio.to_thread(self._exec_proposal_sync, gated, False, state.turn_cancel)
            state.ledger.record(tool_name, target_desc, "declined", _capture_window_title(active_cap))
            state.ledger.add_avoid(f"User declined {tool_name}({target_desc})")
            return None, "User declined this action on SafetySheet.", False
        return gated, None, False

    async def _execute_inline_power_tool(
        self,
        *,
        raw_ev: dict[str, Any],
        prop: ActionProposal,
        active_cap: CaptureResult | None,
        text_prompt: str = "",
        clock: Any,
        state: TurnLoopState,
        auto_read_pairs: list[tuple[dict[str, Any], ActionProposal | None]],
        auto_read_results: list[tuple[dict[str, Any], ActionProposal | None, str]],
        followup_user_msgs: list[dict[str, Any]],
    ) -> bool:
        """Execute ``open_app`` / inline Work power tools. Returns True if foreground HWND changed."""
        tool_name = prop.action_type.value
        target_desc = format_action_target(tool_name, raw_ev.get("arguments"), prop)
        decision = self.policy.evaluate(prop)
        if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
            auto_read_pairs.append((raw_ev, prop))
            self._record_policy_block(prop, decision)
            out_txt = f"Blocked by local safety policy: {decision.reason}"
            state.ledger.record(tool_name, target_desc, f"blocked: {decision.reason}", _capture_window_title(active_cap))
            state.ledger.add_avoid(f"Blocked {tool_name}({target_desc})")
            auto_read_results.append((raw_ev, prop, out_txt))
            return False

        exec_prop, reject_msg, timed_out = await self._gate_proposal_approval(
            prop, decision, tool_name=tool_name, target_desc=target_desc, active_cap=active_cap, state=state
        )
        if timed_out or exec_prop is None:
            auto_read_pairs.append((raw_ev, prop))
            auto_read_results.append((raw_ev, prop, reject_msg or "Not executed."))
            return False

        auto_read_pairs.append((raw_ev, prop))
        step_label = (
            f"Opening {prop.payload.strip() or 'app'}…"
            if prop.action_type == ActionType.OPEN_APP
            else f"{prop.label}…"
        )
        self.orb.set_state(ImaState.THINKING)
        if state.is_work_mode and hasattr(self.hud, "show_work_step"):
            self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())
        else:
            self.hud.show_thinking(step_label, anchor_center=self.orb.center_point())

        prev_win = active_cap.window if active_cap is not None else None
        prev_hwnd = int(prev_win.hwnd) if prev_win is not None else 0
        res = await asyncio.to_thread(self._exec_proposal_sync, exec_prop, True, state.turn_cancel)
        if state.turn_cancel.is_set() or res.decision == "killed":
            state.turn_cancel.set()
            state.stop_loop_early = True
            return False
        if not res.ok:
            out_txt = res.error or f"Failed {tool_name} ({res.decision})."
            state.ledger.record(tool_name, target_desc, f"error: {out_txt}", _capture_window_title(active_cap))
            state.distress.record_distress(out_txt, has_escalation_model=state.has_escalation_model)
            auto_read_results.append((raw_ev, prop, out_txt))
            return False

        state.use_agent_loop = True
        state.max_rounds = max(state.max_rounds, max(1, int(self.settings.agent_max_steps)))
        state.distress.record_progress(new_subgoal=(prop.action_type in _WINDOW_REFRESH_POWER_TOOLS))
        out_txt = res.output.strip() or f"Completed {tool_name}."
        self._maybe_capture_sticky_fact(state.ledger, tool_name, target_desc, out_txt)

        switched = False
        if prop.action_type in _WINDOW_REFRESH_POWER_TOOLS:
            settle_s = max(0.0, float(self.settings.agent_settle_ms) / 1000.0)
            if settle_s > 0.0:
                settle_res = await state.steering.wait_settle(settle_s, state.turn_cancel)
                if settle_res == "cancelled":
                    state.stop_loop_early = True
                    return False
                if settle_res == "steer":
                    state.ledger.record(tool_name, target_desc, "ok (user steering)", _capture_window_title(active_cap))
                    auto_read_results.append((raw_ev, prop, out_txt))
                    return False
            elif state.steering.has_pending_steer():
                state.ledger.record(tool_name, target_desc, "ok (user steering)", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                return False
            clock.screen_changed = None
            new_cap, blocked = await self._capture_screen_safe(
                turn_clock=clock,
                extract_ui=True,
                check_change_gate=True,
                max_edge=max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE),
                save=False,
            )
            if blocked or state.turn_cancel.is_set():
                state.stop_loop_early = True
                return False
            if new_cap is not None:
                post_win = getattr(new_cap, "window", None)
                post_hwnd = int(getattr(post_win, "hwnd", 0) or 0) if post_win is not None else 0
                switched = post_hwnd != prev_hwnd
                state.capture = new_cap
                state.effective_capture = new_cap
                self._last_capture = new_cap
                self._last_inspect_crop = None
                self._sync_refined_cache_window(new_cap)
                state.last_ui_table = getattr(new_cap, "ui_elements", None)
                state.last_ui_hwnd = post_hwnd if post_win is not None else None
                followup_user_msgs.append(
                    _format_capture_user_message(
                        new_cap,
                        out_txt,
                        prompt_hint=text_prompt,
                        som_overlay_enabled=bool(getattr(self.settings, "som_overlay_enabled", True)),
                    )
                )
                state.ledger.record(tool_name, target_desc, "ok", _capture_window_title(new_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                return switched

        state.ledger.record(tool_name, target_desc, "ok", _capture_window_title(active_cap))
        auto_read_results.append((raw_ev, prop, out_txt))
        return False

    async def _execute_gui_planned(
        self,
        *,
        gui_planned: list[tuple[dict[str, Any], ActionProposal]],
        messages: list[dict[str, Any]],
        text_prompt: str,
        clock: Any,
        state: TurnLoopState,
        power_switched_window: bool,
        auto_read_pairs: list[tuple[dict[str, Any], ActionProposal | None]],
        auto_read_results: list[tuple[dict[str, Any], ActionProposal | None, str]],
        followup_user_msgs: list[dict[str, Any]],
    ) -> None:
        """Execute GUI actions sequentially with safe micro-batching and dual-scale verification."""
        for idx, (raw_ev, prop) in enumerate(gui_planned):
            if state.stop_loop_early or state.turn_cancel.is_set():
                state.stop_loop_early = True
                break
            if not await state.steering.wait_if_voice_held(state.turn_cancel):
                state.stop_loop_early = True
                break
            if state.steering.has_pending_steer():
                break
            active_cap = state.effective_capture or state.capture or self._last_capture
            gui_target = format_action_target(prop.action_type.value, raw_ev.get("arguments"), prop)

            if power_switched_window:
                auto_read_pairs.append((raw_ev, prop))
                out_txt = "Deferred: active window changed after open_app; inspect the refreshed screenshot before acting."
                state.ledger.record(prop.action_type.value, gui_target, "deferred (window changed)", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                continue

            pre_decision = self.policy.evaluate(prop)
            if not pre_decision.allowed or pre_decision.tier == PermissionTier.HARD_BLOCKED:
                auto_read_pairs.append((raw_ev, prop))
                self._record_policy_block(prop, pre_decision)
                out_txt = f"Blocked by local safety policy: {pre_decision.reason}"
                state.ledger.record(prop.action_type.value, gui_target, f"blocked: {pre_decision.reason}", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                continue

            gs_args = raw_ev.get("arguments")
            gs_eid = gs_args.get("element_id") if isinstance(gs_args, dict) else None
            gs_ui = getattr(active_cap, "ui_elements", None)
            gs_source = (
                (getattr(gs_ui, "source", None) or "uia")
                if str(gs_eid or "").strip() and gs_ui is not None and gs_ui.get(gs_eid) is not None
                else None
            )
            prop, refine_outcome = await self._maybe_refine_gui_proposal_detailed(
                raw_ev, prop, active_cap, context=text_prompt, grounding_source=gs_source
            )
            if state.turn_cancel.is_set():
                state.stop_loop_early = True
                break
            auto_read_pairs.append((raw_ev, prop))

            if refine_outcome is not None and refine_outcome.not_found:
                raw_label_nf = str(gs_args.get("label") or "").strip() if isinstance(gs_args, dict) else ""
                target_label = (refine_outcome.target or raw_label_nf or prop.label or "target").strip()
                crop_desc = list(refine_outcome.crop_rect) if refine_outcome.crop_rect is not None else "unknown"
                out_txt = (
                    f"NOT EXECUTED: Target '{target_label}' was not found inside crop {crop_desc} "
                    "or on the full screenshot. Re-scan carefully from the full image — do not retry near that empty region."
                )
                auto_read_results.append((raw_ev, prop, out_txt))
                state.ledger.record(prop.action_type.value, gui_target, "not found", _capture_window_title(active_cap))
                state.ledger.add_avoid(f"Not found: {target_label} in {crop_desc}")
                nf_key = _gui_not_found_key(raw_ev, prop, target_label)
                state.not_found_counts[nf_key] = state.not_found_counts.get(nf_key, 0) + 1
                state.distress.record_distress(f"{target_label} not found", has_escalation_model=state.has_escalation_model)
                if state.not_found_counts[nf_key] >= _NOT_FOUND_ABORT_LIMIT:
                    self._pause_with_notice(state, f"Couldn't locate {target_label}")
                    break
                if hasattr(self.hud, "show_work_step"):
                    self.hud.show_work_step(f"Couldn't find {target_label} — re-scanning…", anchor_center=self.orb.center_point())
                continue

            decision = self.policy.evaluate(prop)
            if not decision.allowed or decision.tier == PermissionTier.HARD_BLOCKED:
                self._record_policy_block(prop, decision)
                out_txt = f"Blocked by local safety policy: {decision.reason}"
                state.ledger.record(prop.action_type.value, gui_target, f"blocked: {decision.reason}", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                continue

            exec_prop, reject_msg, timed_out = await self._gate_proposal_approval(
                prop, decision, tool_name=prop.action_type.value, target_desc=gui_target, active_cap=active_cap, state=state
            )
            if timed_out or exec_prop is None:
                auto_read_results.append((raw_ev, prop, reject_msg or "Not executed."))
                if timed_out:
                    break
                continue

            if not state.holding_acting_lock:
                if not self._acting_lock.acquire():
                    state.ledger.record(prop.action_type.value, gui_target, "acting lock busy", _capture_window_title(active_cap))
                    self._pause_with_notice(state, "Another agent is using the mouse")
                    auto_read_results.append((raw_ev, prop, "Acting lock is busy — another agent is controlling input."))
                    break
                state.holding_acting_lock = True

            self._ensure_takeover_armed()
            state.takeover_armed = True
            step_label = _format_work_step_label(exec_prop)
            prev_win = active_cap.window if active_cap is not None else None
            prev_hwnd = int(prev_win.hwnd) if prev_win is not None else 0
            prev_title = str(prev_win.title or "") if prev_win is not None else ""
            exec_data = _parse_gui_action_json(exec_prop)
            is_spatial_click = (
                exec_prop.action_type in _SPATIAL_GUARD_ACTIONS
                and not str(exec_data.get("element_id") or "").strip()
            )
            click_x = _coerce_int(exec_data.get("x"))
            click_y = _coerce_int(exec_data.get("y"))
            self.orb.set_state(ImaState.THINKING)
            if hasattr(self.hud, "show_work_step"):
                self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

            if not await state.steering.wait_if_voice_held(state.turn_cancel):
                if auto_read_pairs and auto_read_pairs[-1][0] is raw_ev:
                    auto_read_pairs.pop()
                state.stop_loop_early = True
                break
            if state.steering.has_pending_steer():
                if auto_read_pairs and auto_read_pairs[-1][0] is raw_ev:
                    auto_read_pairs.pop()
                break

            hid_hud_for_click = self._gui_proposal_hits_hud(exec_prop)
            if hid_hud_for_click:
                self.hud.hide()
                await asyncio.sleep(0.03)
            try:
                res = await asyncio.to_thread(self._exec_proposal_sync, exec_prop, True, state.turn_cancel)
            finally:
                if hid_hud_for_click and not state.turn_cancel.is_set() and hasattr(self.hud, "show_work_step"):
                    self.hud.show_work_step(step_label, anchor_center=self.orb.center_point())

            if state.turn_cancel.is_set() or res.decision == "killed":
                state.turn_cancel.set()
                state.stop_loop_early = True
                break

            if res.decision == "blocked_uipi":
                target_exe = self._show_uipi_guide_fallback(exec_prop, active_cap)
                msg = f"{target_exe} is elevated — pointing instead"
                state.ledger.record(exec_prop.action_type.value, gui_target, "blocked (UIPI)", _capture_window_title(active_cap))
                self._pause_with_notice(state, msg, hide_ms=3000)
                auto_read_results.append((raw_ev, prop, f"Blocked by Windows UIPI: {target_exe} is elevated; pointed at the target on screen instead."))
                break

            if not res.ok:
                out_txt = res.error or f"Action failed ({res.decision})."
                _exp, _act, occ_by, _mis = parse_click_verify_feedback("", error=out_txt, decision=res.decision)
                if occ_by:
                    state.ledger.add_avoid(f"{gui_target} occluded by {occ_by}")
                state.ledger.record(exec_prop.action_type.value, gui_target, f"error: {out_txt}", _capture_window_title(active_cap))
                state.distress.record_distress(out_txt, has_escalation_model=state.has_escalation_model)
                auto_read_results.append((raw_ev, prop, out_txt))
                continue

            out_txt = res.output.strip() or f"Completed {exec_prop.action_type.value}."

            # Safe micro-batching: skip intermediate capture when the next action is a safe target-less continuation!
            batch_continue = False
            if idx + 1 < len(gui_planned):
                next_ev, next_prop = gui_planned[idx + 1]
                next_dec = self.policy.evaluate(next_prop)
                batch_continue = can_micro_batch_next(
                    exec_prop.action_type,
                    raw_ev.get("arguments"),
                    next_ev,
                    next_prop,
                    next_dec,
                    prev_ok=True,
                    prev_window_changed=False,
                )
            if batch_continue:
                mb_res = await state.steering.wait_settle(_MICRO_BATCH_SETTLE_S, state.turn_cancel)
                if mb_res == "cancelled":
                    state.stop_loop_early = True
                    break
                state.ledger.record(exec_prop.action_type.value, gui_target, "ok (batched)", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                if mb_res == "steer":
                    break
                continue

            settle_s = max(0.0, float(self.settings.agent_settle_ms) / 1000.0)
            if settle_s > 0.0:
                settle_res = await state.steering.wait_settle(settle_s, state.turn_cancel)
                if settle_res == "cancelled":
                    state.stop_loop_early = True
                    break
                if settle_res == "steer":
                    state.ledger.record(exec_prop.action_type.value, gui_target, "ok (user steering)", _capture_window_title(active_cap))
                    auto_read_results.append((raw_ev, prop, out_txt))
                    break
            elif state.steering.has_pending_steer():
                state.ledger.record(exec_prop.action_type.value, gui_target, "ok (user steering)", _capture_window_title(active_cap))
                auto_read_results.append((raw_ev, prop, out_txt))
                break

            clock.screen_changed = None
            new_cap, blocked = await self._capture_screen_safe(
                turn_clock=clock,
                extract_ui=True,
                check_change_gate=True,
                max_edge=(
                    max(int(self.settings.capture_max_edge), _WORK_CAPTURE_MIN_MAX_EDGE)
                    if (state.is_work_mode or state.use_agent_loop)
                    else None
                ),
                save=False,
            )
            if blocked or state.turn_cancel.is_set():
                state.stop_loop_early = True
                break

            pixel_changed, _hb_due, _mad = extract_pixel_changed(self.change_gate)
            if pixel_changed is None:
                pixel_changed = clock.screen_changed
            global_mad = clock.extra.get("screen_mad")
            has_prior_screen = any(_is_full_image_user_msg(m) for m in messages) or any(
                _is_full_image_user_msg(m) for m in followup_user_msgs
            )
            ver = verify_post_gui_action(
                exec_prop=exec_prop,
                exec_data=exec_data,
                out_txt=out_txt,
                prev_cap=active_cap,
                new_cap=new_cap,
                prev_ui_table=state.last_ui_table,
                last_ui_hwnd=state.last_ui_hwnd,
                pixel_changed=pixel_changed,
                global_mad=global_mad if isinstance(global_mad, (int, float)) else None,
                has_prior_screen=has_prior_screen,
                force_visual=state.distress.force_visual_next,
                ledger=state.ledger,
                gui_target=gui_target,
                prompt_hint=text_prompt,
                som_overlay_enabled=bool(getattr(self.settings, "som_overlay_enabled", True)),
            )
            if new_cap is not None:
                state.capture = new_cap
                state.effective_capture = new_cap
                self._last_capture = new_cap
                self._last_inspect_crop = None
                self._sync_refined_cache_window(new_cap)
                state.last_ui_table = ver.ui_elements
                state.last_ui_hwnd = ver.curr_hwnd
                if ver.followup_message is not None:
                    followup_user_msgs.append(ver.followup_message)

            state.ledger.record(exec_prop.action_type.value, gui_target, ver.ledger_outcome, _capture_window_title(new_cap or active_cap))

            sig = _gui_action_signature(exec_prop)
            if sig == state.last_gui_sig and not ver.effective_changed:
                state.no_change_streak += 1
            else:
                state.last_gui_sig = sig
                state.no_change_streak = 1 if not ver.effective_changed else 0

            post_win = new_cap.window if new_cap is not None else prev_win
            post_hwnd = int(post_win.hwnd) if post_win is not None else prev_hwnd
            post_title = str(post_win.title or "") if post_win is not None else prev_title
            opened_new_window = (post_hwnd != prev_hwnd) or (post_title != prev_title)

            step_distressed = False
            distress_reason = ""
            if ver.click_mismatch:
                step_distressed = True
                distress_reason = "click landed on wrong control"
            elif ver.effective_changed:
                state.distress.record_progress(new_subgoal=ver.window_changed)
                state.osc_tracker.reset()
            elif state.no_change_streak >= 1:
                step_distressed = True
                distress_reason = "no screen or UI change"

            osc_sig = "|".join(
                str(part)
                for part in (
                    exec_prop.action_type.value,
                    exec_data.get("element_id") or "",
                    exec_data.get("point_2d") or "",
                    exec_data.get("box_2d") or "",
                    exec_data.get("to_point_2d") or "",
                    f"{click_x},{click_y}" if click_x is not None or click_y is not None else "",
                    exec_data.get("dx") or 0,
                    exec_data.get("dy") or 0,
                    exec_data.get("keys") or "",
                    exec_data.get("text") if "text" in exec_data else exec_data.get("value") or "",
                    exec_data.get("element_name") or exec_data.get("label") or "",
                )
            )
            state.osc_tracker.record(osc_sig, ver.effective_changed, post_hwnd)
            osc_cycle = state.osc_tracker.detect_cycle()
            osc_abort = False
            zero_progress_abort = False
            if ver.effective_changed:
                state.zero_progress_warned = False
            if osc_cycle is not None:
                if not state.distress.osc_warned_once:
                    state.distress.osc_warned_once = True
                    step_distressed = True
                    distress_reason = "oscillating actions with no change"
                    _append_note_to_followups(
                        followup_user_msgs,
                        "Loop detected: alternating between two no-effect actions. "
                        "Choose a different strategy or pause.",
                    )
                else:
                    osc_abort = True
            elif state.osc_tracker.detect_zero_progress():
                if not state.zero_progress_warned:
                    state.zero_progress_warned = True
                    step_distressed = True
                    distress_reason = "3 consecutive actions with no screen/UI change"
                    _append_note_to_followups(
                        followup_user_msgs,
                        "Zero progress: 3 consecutive actions produced no screen or UI change. "
                        "Try a different strategy or pause.",
                    )
                else:
                    zero_progress_abort = True

            if step_distressed:
                state.distress.record_distress(distress_reason, has_escalation_model=state.has_escalation_model)
                refl = state.distress.consume_reflection()
                if refl:
                    _append_note_to_followups(followup_user_msgs, refl)

            spatial_miss_limit_hit = False
            spatial_miss_label = ""
            if is_spatial_click and click_x is not None and click_y is not None and not opened_new_window:
                target_key = _gui_target_key(raw_ev, exec_prop)
                state.recent_gui_clicks.append((target_key, click_x, click_y, post_hwnd))
                region_misses = sum(
                    1
                    for k, px, py, ph in state.recent_gui_clicks
                    if k == target_key and ph == post_hwnd and math.hypot(click_x - px, click_y - py) <= _SPATIAL_MISS_RADIUS_PX
                )
                if region_misses >= _SPATIAL_MISS_LIMIT:
                    spatial_miss_limit_hit = True
                    raw_label_sp = str(gs_args.get("label") or "").strip() if isinstance(gs_args, dict) else ""
                    spatial_miss_label = raw_label_sp or exec_prop.label or "target"

            auto_read_results.append((raw_ev, prop, out_txt))
            if osc_abort:
                self._pause_with_notice(state, "Paused — repeating two actions with no screen change")
                break
            if state.no_change_streak >= 3:
                self._pause_with_notice(state, "Stopped — screen didn't change")
                break
            if zero_progress_abort:
                streak_n = state.osc_tracker.zero_progress_streak()
                self._pause_with_notice(state, f"Paused — {streak_n} consecutive actions with no screen change")
                break
            if spatial_miss_limit_hit:
                self._pause_with_notice(state, f"Couldn't locate {spatial_miss_label}")
                break

    def _pause_with_notice(self, state: TurnLoopState, notice: str, *, hide_ms: int = 2500) -> None:
        state.ledger.paused_reason = notice
        if hasattr(self.hud, "show_work_step"):
            self.hud.show_work_step(notice, done=True, anchor_center=self.orb.center_point())
            if not self._live_mic_active:
                self._schedule_work_pill_hide(hide_ms)
        state.work_notice_shown = True
        state.full_text = notice
        state.stop_loop_early = True

    def _finalize_and_emit_reply(
        self,
        *,
        state: TurnLoopState,
        user_msg_id: str,
        clock: TurnClock,
        pause_msg: str,
        dsml_aborted: bool,
        completed_with_reply: bool,
        speech_chunker: IncrementalSpeechChunker,
        speech_stream: SpeechStream | None,
        streamed_any_speech: bool,
        emit_speech_fn: Any,
        mark_first_audio_fn: Any,
    ) -> AssistantReply:
        """Persist assistant turn + visual note and render final HUD / TTS output."""
        is_work_mode = state.is_work_mode
        full_text = state.full_text
        proposal = state.proposal
        effective_capture = state.effective_capture
        capture = state.capture

        if state.ledger.paused_reason:
            self._last_task_ledger = state.ledger
            self._last_task_ledger_at = time.monotonic()
        elif completed_with_reply:
            self._last_task_ledger = None
            self._last_task_ledger_at = None

        spoken_text = "" if is_work_mode else (
            "I checked your clipboard." if state.clipboard_read_in_turn else filter_for_speech(full_text)
        )
        visual_entities = self.compressor.extract_entities(full_text)
        visual_summary = self.compressor.summarize(full_text) if capture is not None else None
        reply = AssistantReply(
            text=full_text,
            spoken_text=spoken_text,
            snippet=_extract_snippet(full_text, proposal),
            proposal=proposal,
            visual_note_summary=visual_summary,
            visual_entities=visual_entities,
        )
        self._last_reply = reply

        if effective_capture is not None and user_msg_id and not dsml_aborted:
            note_path = effective_capture.saved_path or ""
            if not note_path and effective_capture.image_bytes:
                try:
                    self.settings.screenshots_dir.mkdir(parents=True, exist_ok=True)
                    ext = "webp" if effective_capture.mime_type == "image/webp" else "png"
                    final_path = (
                        self.settings.screenshots_dir
                        / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{effective_capture.window.hwnd}.{ext}"
                    )
                    final_path.write_bytes(effective_capture.image_bytes)
                    note_path = str(final_path)
                except OSError:
                    log.warning("Failed to persist final Work-mode screenshot for visual note", exc_info=True)
            note = self.compressor.build_note_record(
                message_id=user_msg_id,
                session_id=self.session_id,
                app_name=effective_capture.window.process_name,
                window_title=effective_capture.window.title,
                screenshot_path=note_path,
                text=full_text,
                summary=visual_summary,
                entities=visual_entities,
            )
            self._last_visual_note_id = self.store.upsert_visual_note(note).id

        if not dsml_aborted:
            self.store.add_message(
                self.session_id,
                "assistant",
                full_text,
                spoken_summary=spoken_text,
                app_name=effective_capture.window.process_name if effective_capture is not None else None,
                window_title=effective_capture.window.title if effective_capture is not None else None,
            )

        if is_work_mode:
            if pause_msg and not state.work_notice_shown and not state.turn_cancel.is_set() and proposal is None:
                if hasattr(self.hud, "show_work_step"):
                    self.hud.show_work_step(pause_msg, done=True, anchor_center=self.orb.center_point())
                    if not self._live_mic_active:
                        self._schedule_work_pill_hide(4500)
                self._set_idle_or_offline()
            elif not state.work_notice_shown and not state.turn_cancel.is_set() and proposal is None:
                if self._live_mic_active:
                    if hasattr(self.guide_overlay, "hide_cursor"):
                        self.guide_overlay.hide_cursor()
                    if hasattr(self.hud, "show_listening"):
                        self.hud.show_listening("Listening…", anchor_center=self.orb.center_point())
                else:
                    if hasattr(self.hud, "show_work_step"):
                        self.hud.show_work_step("Done", done=True, anchor_center=self.orb.center_point())
                    self._schedule_work_pill_hide(1600)
                self._set_idle_or_offline()
            elif proposal is not None:
                self.handle_action_request(proposal, preserve_hud_text=False)
            elif hasattr(self.guide_overlay, "hide_cursor"):
                self.guide_overlay.hide_cursor()
                self._set_idle_or_offline()
            clock.finish()
            self._record_telemetry(clock)
            return reply

        self.orb.set_state(ImaState.ANSWERING)
        if not state.work_notice_shown:
            self.hud.show_reply(reply, anchor_center=self.orb.center_point())
        if hasattr(self.guide_overlay, "hide_cursor"):
            self.guide_overlay.hide_cursor()
        if proposal is not None:
            self.handle_action_request(proposal, preserve_hud_text=True)

        if self.tts.enabled:
            emit_speech_fn(speech_chunker.finish())
        if speech_stream is not None:
            speech_stream.finish()
        elif self.tts.enabled and spoken_text and not streamed_any_speech and not state.clipboard_read_in_turn:
            if clock.tts_start_t is None:
                clock.mark_tts_start()
            tts_gen = self._begin_tts_gen()

            def _speak_first_audio() -> None:
                mark_first_audio_fn()
                if tts_gen == self._tts_gen and self._tts_speaking_allowed:
                    self._tts_speaking_signal.emit(True)

            self._tts_task = self._schedule_coro(self._run_speak_tts_tracked(spoken_text, _speak_first_audio, tts_gen))

        clock.finish()
        self._record_telemetry(clock)
        return reply
