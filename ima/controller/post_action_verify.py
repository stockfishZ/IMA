"""Post-action verification, dual-scale [OBSERVATION] formatting, and 3-rung distress ladder."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from ima.controller.prompt_helpers import (
    _coerce_int,
    _format_capture_text_only_message,
    _format_capture_user_message,
    format_observation_block,
)
from ima.controller.task_state import (
    DEFAULT_MIN_UIA_CONTROLS,
    TaskStateLedger,
    action_may_open_overlay,
    should_attach_screenshot,
)
from ima.models import ActionProposal, ActionType, CaptureResult
from ima.vision.capture import ocr_image_spans
from ima.vision.change_gate import compute_roi_mad
from ima.vision.ui_elements import UIElementTable, diff_ui_tables, merge_ocr_spans

log = logging.getLogger("ima.main")

_CLICK_MISMATCH_RE = re.compile(r'\(expected "([^"]+)", actual "([^"]+)"\)')
_OCCLUDED_BY_RE = re.compile(r"occluded_by=([^\s;,)]+)", re.IGNORECASE)
_LOCAL_ROI_RADIUS_PX = 100
_LOCAL_ROI_CHANGE_THRESHOLD = 2.0
_OCR_SPARSE_UIA_THRESHOLD = 8
_OCR_MIN_VIEWPORT_COVERAGE = 0.50


@dataclass(slots=True)
class DistressLadder:
    """3-rung model-agnostic self-correction ladder with per-subgoal escalation caps.

    - Default Step-1 thinking_level: ``"off"`` (minimal latency on smooth steps).
    - Rung 1 (first distress): structured 2-line reflection prompt + ``thinking_level="high"``.
    - Rung 2 (second distress): forced full visual + OCR refresh + ``thinking_level="max"``.
    - Rung 3 (third distress): optional 1-turn call to ``settings.escalation_model`` if configured.
    """

    max_escalations_per_subgoal: int = 2
    distress_streak: int = 0
    subgoal_escalations: int = 0
    total_escalations: int = 0
    next_thinking_level: str = "off"
    osc_warned_once: bool = False
    force_visual_next: bool = False
    force_inspect_next: bool = False
    use_escalation_model_next: bool = False
    pending_reflection: str | None = None

    def record_progress(self, *, new_subgoal: bool = False) -> None:
        self.distress_streak = 0
        self.next_thinking_level = "off"
        self.osc_warned_once = False
        self.force_visual_next = False
        self.force_inspect_next = False
        self.use_escalation_model_next = False
        self.pending_reflection = None
        if new_subgoal:
            self.subgoal_escalations = 0

    def record_distress(
        self,
        reason: str = "",
        *,
        has_escalation_model: bool = False,
    ) -> int:
        """Advance distress streak and return the triggered rung (1, 2, 3, or 0 if capped)."""
        self.distress_streak += 1
        clean_reason = " ".join(str(reason or "no effect").split())[:80]

        if self.distress_streak == 1:
            if self.subgoal_escalations < self.max_escalations_per_subgoal:
                self.next_thinking_level = "high"
                self.subgoal_escalations += 1
                self.total_escalations += 1
            else:
                self.next_thinking_level = "off"
            self.pending_reflection = (
                f"Reflection (Rung 1 — {clean_reason}): "
                "1) Diagnose why from [OBSERVATION]. "
                "2) Switch strategy: shortcut key, file/shell tool, UIA #id, or inspect_region."
            )
            return 1

        if self.distress_streak == 2:
            if self.subgoal_escalations < self.max_escalations_per_subgoal:
                self.next_thinking_level = "max"
                self.subgoal_escalations += 1
                self.total_escalations += 1
            else:
                self.next_thinking_level = "off"
            self.force_visual_next = True
            self.force_inspect_next = True
            self.pending_reflection = (
                f"Reflection (Rung 2 — {clean_reason}): "
                "Fresh full screenshot attached. Call inspect_region to zoom in or use a different tool/shortcut."
            )
            return 2

        # Rung 3+: optional 1-turn escalation to configured stronger model
        if has_escalation_model and not self.use_escalation_model_next:
            self.use_escalation_model_next = True
            self.force_visual_next = True
            self.next_thinking_level = "high"
            self.pending_reflection = (
                f"Reflection (Rung 3 — {clean_reason}): "
                "Re-plan from scratch using the current screen, [TASK STATE], and [OBSERVATION]."
            )
            return 3

        self.next_thinking_level = "off"
        self.use_escalation_model_next = False
        self.pending_reflection = None
        return 0

    def consume_reflection(self) -> str | None:
        msg = self.pending_reflection
        self.pending_reflection = None
        return msg

    def consume_escalation_model(self) -> bool:
        flag = self.use_escalation_model_next
        self.use_escalation_model_next = False
        return flag


def extract_pixel_changed(change_gate: Any, check_result: Any = None) -> tuple[bool | None, bool, float | None]:
    """Extract ``(pixel_changed, heartbeat_due, mad)`` without heartbeat poisoning."""
    if check_result is not None:
        if hasattr(check_result, "pixel_changed"):
            pix = bool(check_result.pixel_changed)
            hb = bool(getattr(check_result, "heartbeat_due", False))
            mad = float(getattr(check_result, "mad", 0.0))
            return pix, hb, mad
        if isinstance(check_result, tuple) and len(check_result) >= 2:
            changed = bool(check_result[0])
            mad = float(check_result[1])
            last_pix = getattr(change_gate, "last_pixel_changed", None)
            last_hb = getattr(change_gate, "last_heartbeat_due", False)
            if isinstance(last_pix, bool):
                return last_pix, bool(last_hb), mad
            return changed, False, mad
    last_pix = getattr(change_gate, "last_pixel_changed", None)
    last_hb = getattr(change_gate, "last_heartbeat_due", False)
    if isinstance(last_pix, bool):
        return last_pix, bool(last_hb), None
    return None, False, None


def find_focused_control(ui_elements: Any) -> str:
    """Return a concise descriptor for the currently focused UIA control, or ''."""
    if ui_elements is None:
        return ""
    try:
        for el in ui_elements:
            if getattr(el, "focused", False):
                eid = str(getattr(el, "id", "") or "").strip()
                role = str(getattr(el, "role", "") or "").strip()
                name = str(getattr(el, "name", "") or "").strip()[:24]
                parts = [p for p in (eid, f"[{role}]" if role else "", f'"{name}"' if name else "") if p]
                return " ".join(parts)
    except Exception:
        return ""
    return ""


def compute_local_roi_change(
    prev_cap: CaptureResult | None,
    new_cap: CaptureResult | None,
    exec_data: dict[str, Any],
    *,
    radius_px: int = _LOCAL_ROI_RADIUS_PX,
    threshold: float = _LOCAL_ROI_CHANGE_THRESHOLD,
) -> tuple[float | None, bool | None]:
    """Compute 200x200px local ROI MAD around the acted screen coordinate."""
    if prev_cap is None or new_cap is None:
        return None, None
    img_a = getattr(prev_cap, "native_image", None)
    img_b = getattr(new_cap, "native_image", None)
    if img_a is None or img_b is None:
        return None, None
    if getattr(img_a, "size", None) != getattr(img_b, "size", None):
        return None, None

    x = _coerce_int(exec_data.get("x"))
    y = _coerce_int(exec_data.get("y"))
    if x is None or y is None:
        rect = exec_data.get("rect")
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            rx, ry, rw, rh = (_coerce_int(v) for v in rect)
            if None not in (rx, ry, rw, rh):
                x = int(rx) + int(rw) // 2  # type: ignore[arg-type]
                y = int(ry) + int(rh) // 2  # type: ignore[arg-type]
    if x is None or y is None:
        return None, None

    win_rect = getattr(new_cap, "window_rect", None)
    if win_rect is not None and len(win_rect) == 4:
        local_x = int(x) - int(win_rect[0])
        local_y = int(y) - int(win_rect[1])
    elif getattr(new_cap, "window", None) is not None:
        local_x = int(x) - int(new_cap.window.rect[0])
        local_y = int(y) - int(new_cap.window.rect[1])
    else:
        local_x, local_y = int(x), int(y)

    try:
        mad = float(compute_roi_mad(img_a, img_b, (local_x, local_y), radius_px=radius_px))
    except Exception:
        return None, None
    return mad, mad >= float(threshold)


def parse_click_verify_feedback(
    output: str,
    *,
    error: str = "",
    decision: str = "",
) -> tuple[str, str, str, bool]:
    """Parse click-echo mismatch and occlusion signals.

    Returns ``(expected, actual, occluded_by, has_mismatch)``.
    """
    occluded_by = ""
    if decision == "occluded_by" or "occluded_by" in (error or "").lower():
        m_occ = _OCCLUDED_BY_RE.search(error or output or "")
        occluded_by = m_occ.group(1) if m_occ else "another window"
        return "", "", occluded_by, True
    m_mis = _CLICK_MISMATCH_RE.search(output or "")
    if m_mis:
        return m_mis.group(1), m_mis.group(2), "", True
    return "", "", "", False


def compute_uia_viewport_coverage(
    ui_elements: Any,
    window_rect: tuple[int, int, int, int] | None,
) -> float:
    """Return fraction [0.0, 1.0] of ``window_rect`` covered by non-OCR UIA element boxes."""
    if window_rect is None or len(window_rect) != 4:
        return 1.0
    wx, wy, ww, wh = (int(window_rect[0]), int(window_rect[1]), int(window_rect[2]), int(window_rect[3]))
    if ww <= 0 or wh <= 0:
        return 1.0
    if ui_elements is None:
        return 0.0

    items = getattr(ui_elements, "elements", None)
    if items is None:
        items = ui_elements if isinstance(ui_elements, (list, tuple)) else ()

    wx2 = wx + ww
    wy2 = wy + wh
    clipped: list[tuple[int, int, int, int]] = []
    xs_set: set[int] = set()
    for el in items:
        if str(getattr(el, "source", "uia") or "uia").strip().lower() == "ocr":
            continue
        rect = getattr(el, "rect", None)
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            continue
        ex, ey, ew, eh = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if ew <= 0 or eh <= 0:
            continue
        x0 = max(wx, ex)
        y0 = max(wy, ey)
        x1 = min(wx2, ex + ew)
        y1 = min(wy2, ey + eh)
        if x1 > x0 and y1 > y0:
            clipped.append((x0, y0, x1, y1))
            xs_set.add(x0)
            xs_set.add(x1)

    if not clipped:
        return 0.0

    xs = sorted(xs_set)
    covered_area = 0
    for i in range(len(xs) - 1):
        sx0, sx1 = xs[i], xs[i + 1]
        if sx1 <= sx0:
            continue
        y_intervals = [(y0, y1) for x0, y0, x1, y1 in clipped if x0 <= sx0 and x1 >= sx1]
        if not y_intervals:
            continue
        y_intervals.sort()
        cur_y0, cur_y1 = y_intervals[0]
        y_span = 0
        for ny0, ny1 in y_intervals[1:]:
            if ny0 <= cur_y1:
                if ny1 > cur_y1:
                    cur_y1 = ny1
            else:
                y_span += cur_y1 - cur_y0
                cur_y0, cur_y1 = ny0, ny1
        y_span += cur_y1 - cur_y0
        covered_area += (sx1 - sx0) * y_span

    return min(1.0, max(0.0, covered_area / float(ww * wh)))


def supplement_ocr_if_sparse(
    capture: CaptureResult | None,
    *,
    sparse_threshold: int = _OCR_SPARSE_UIA_THRESHOLD,
    min_viewport_coverage: float = _OCR_MIN_VIEWPORT_COVERAGE,
) -> int:
    """Merge local WinRT OCR spans when UIA is sparse (<threshold) OR >50% of viewport lacks UIA coverage."""
    if capture is None or not getattr(capture, "image_bytes", None):
        return 0
    ui = getattr(capture, "ui_elements", None)
    if ui is not None and "ocr" in str(getattr(ui, "source", "") or "").lower():
        return 0
    ui_count = len(ui) if ui is not None else 0

    win_rect = getattr(capture, "window_rect", None)
    if win_rect is None and getattr(capture, "window", None) is not None:
        r = capture.window.rect
        if len(r) == 4 and int(r[2]) > int(r[0]) and int(r[3]) > int(r[1]):
            win_rect = (int(r[0]), int(r[1]), int(r[2]) - int(r[0]), int(r[3]) - int(r[1]))

    is_sparse_count = ui_count < sparse_threshold
    is_sparse_viewport = False
    if not is_sparse_count and win_rect is not None:
        coverage = compute_uia_viewport_coverage(ui, win_rect)
        is_sparse_viewport = coverage < float(min_viewport_coverage)

    if not (is_sparse_count or is_sparse_viewport):
        return 0
    try:
        spans = ocr_image_spans(capture.image_bytes)
        if not spans:
            return 0
        base_table = ui if isinstance(ui, UIElementTable) else UIElementTable(window_rect=win_rect)
        before = len(base_table)
        merged = merge_ocr_spans(
            base_table,
            spans,
            min_uia_controls=sparse_threshold,
            window_rect=win_rect,
            force=is_sparse_viewport,
        )
        if merged is not None:
            capture.ui_elements = merged
            return max(0, len(merged) - before)
    except Exception as exc:
        log.debug("OCR span supplementation skipped: %s", exc)
    return 0


def _count_ui_diff(prev_ui: Any, curr_ui: Any) -> tuple[bool, int, int, int]:
    """Return ``(ui_changed, added, removed, reindexed)``."""
    if curr_ui is None or prev_ui is None:
        return False, 0, 0, 0
    if len(curr_ui) == 0 and len(prev_ui) == 0:
        return False, 0, 0, 0
    diff_preview, is_diff = diff_ui_tables(prev_ui, curr_ui)
    if is_diff:
        if diff_preview == "No UI control changes (IDs unchanged).":
            return False, 0, 0, 0
        added = removed = reindexed = 0
        for line in diff_preview.splitlines():
            s = line.strip()
            if s.startswith("+ "):
                added += 1
            elif s.startswith("- "):
                removed += 1
            elif s.startswith("~ "):
                reindexed += 1
        return True, added, removed, reindexed
    curr_keys = [(str(getattr(el, "role", "")), str(getattr(el, "name", ""))) for el in curr_ui]
    prev_keys = [(str(getattr(el, "role", "")), str(getattr(el, "name", ""))) for el in prev_ui]
    changed = curr_keys != prev_keys
    if not changed:
        return False, 0, 0, 0
    return True, max(0, len(curr_keys) - len(prev_keys)), max(0, len(prev_keys) - len(curr_keys)), 0


@dataclass(slots=True)
class PostGuiVerification:
    """Structured outcome of verifying one GUI step or micro-batch."""

    window_changed: bool
    pixel_changed: bool | None
    local_changed: bool | None
    local_mad: float | None
    global_mad: float | None
    ui_changed: bool
    effective_changed: bool
    click_mismatch: bool
    observation: str
    followup_message: dict[str, Any] | None
    ui_elements: Any
    curr_hwnd: int | None
    ledger_outcome: str


def _count_native_uia_controls(ui_elements: Any) -> int:
    """Count native non-OCR UIA controls so OCR spans never suppress canvas screenshots."""
    if ui_elements is None:
        return 0
    items = getattr(ui_elements, "elements", None)
    if items is None:
        items = ui_elements if isinstance(ui_elements, (list, tuple)) else ()
    return sum(
        1
        for el in items
        if str(getattr(el, "source", "uia") or "uia").strip().lower() != "ocr"
    )


def verify_post_gui_action(
    *,
    exec_prop: ActionProposal,
    exec_data: dict[str, Any],
    out_txt: str,
    prev_cap: CaptureResult | None,
    new_cap: CaptureResult | None,
    prev_ui_table: Any,
    last_ui_hwnd: int | None,
    pixel_changed: bool | None,
    global_mad: float | None,
    has_prior_screen: bool,
    force_visual: bool = False,
    min_uia_controls: int = DEFAULT_MIN_UIA_CONTROLS,
    ledger: TaskStateLedger | None = None,
    gui_target: str = "",
    prompt_hint: str = "",
    som_overlay_enabled: bool = True,
) -> PostGuiVerification:
    """Compute dual-scale verification, <=60-token [OBSERVATION], and next user message."""
    exp_click, act_click, occ_by, click_mismatch = parse_click_verify_feedback(out_txt)
    if new_cap is None:
        obs = format_observation_block(
            pixel_changed=pixel_changed,
            global_mad=global_mad,
            click_expected=exp_click,
            click_actual=act_click,
            occluded_by=occ_by,
        )
        eff = bool(pixel_changed)
        return PostGuiVerification(
            window_changed=False,
            pixel_changed=pixel_changed,
            local_changed=None,
            local_mad=None,
            global_mad=global_mad,
            ui_changed=False,
            effective_changed=eff,
            click_mismatch=click_mismatch,
            observation=obs,
            followup_message=None,
            ui_elements=prev_ui_table,
            curr_hwnd=last_ui_hwnd,
            ledger_outcome="ok (changed)" if eff else ("ok (no visual change)" if pixel_changed is False else "ok"),
        )

    native_ui_count = _count_native_uia_controls(getattr(new_cap, "ui_elements", None))
    supplement_ocr_if_sparse(new_cap)

    prev_win = getattr(prev_cap, "window", None)
    new_win = getattr(new_cap, "window", None)
    prev_hwnd = getattr(prev_win, "hwnd", None)
    new_hwnd = getattr(new_win, "hwnd", None)
    prev_title = str(getattr(prev_win, "title", "") or "")
    new_title = str(getattr(new_win, "title", "") or "")
    window_changed = (prev_hwnd is not None and new_hwnd != prev_hwnd) or (
        prev_win is not None and new_title != prev_title
    )
    curr_hwnd = int(new_hwnd) if new_hwnd is not None else None
    prev_ui_for_diff = (
        prev_ui_table
        if (not window_changed and curr_hwnd is not None and last_ui_hwnd == curr_hwnd)
        else None
    )

    ui_elements = getattr(new_cap, "ui_elements", None)
    ui_count = len(ui_elements) if ui_elements is not None else 0
    if prev_ui_for_diff is not None and ui_elements is not None:
        ui_changed, ui_added, ui_removed, ui_reindexed = _count_ui_diff(prev_ui_for_diff, ui_elements)
    elif window_changed and ui_count > 0:
        ui_changed, ui_added, ui_removed, ui_reindexed = True, ui_count, 0, 0
    else:
        ui_changed, ui_added, ui_removed, ui_reindexed = False, 0, 0, 0

    local_mad, local_changed = (
        (None, None)
        if window_changed
        else compute_local_roi_change(prev_cap, new_cap, exec_data)
    )
    effective_changed = bool(
        window_changed
        or ui_changed
        or (pixel_changed is True)
        or (local_changed is True)
    )

    focus_before = find_focused_control(prev_ui_table)
    focus_after = find_focused_control(ui_elements)
    observation = format_observation_block(
        focus_before=focus_before,
        focus_after=focus_after,
        window_before=prev_title,
        window_after=new_title,
        ui_added=ui_added,
        ui_removed=ui_removed,
        ui_reindexed=ui_reindexed,
        local_mad=local_mad,
        global_mad=global_mad,
        local_changed=local_changed,
        pixel_changed=pixel_changed,
        click_expected=exp_click,
        click_actual=act_click,
        occluded_by=occ_by,
    )

    summary_with_obs = f"{out_txt}\n{observation}"
    if click_mismatch:
        summary_with_obs += (
            "\nNOTE: Click landed on a different control than intended. "
            "Press Esc if an unwanted menu/dialog opened, then re-ground."
        )
        if ledger is not None and gui_target:
            ledger.add_avoid(f"{gui_target} hit {act_click or 'wrong control'}")

    exec_target_role = str(exec_data.get("element_role") or "")
    exec_target_name = str(
        exec_data.get("element_name") or exec_data.get("label") or exec_prop.label or ""
    )
    action_may_open_popup = action_may_open_overlay(
        exec_prop.action_type.value,
        target_role=exec_target_role,
        target_name=exec_target_name,
    ) or (pixel_changed is True and not ui_changed)

    want_visual = (
        force_visual
        or click_mismatch
        or (exec_prop.action_type == ActionType.SCROLL)
    )

    if (
        pixel_changed is False
        and local_changed is not True
        and has_prior_screen
        and not window_changed
        and not force_visual
    ):
        refresh_note = summary_with_obs
        if exec_prop.action_type == ActionType.UI_PRESS and not ui_changed:
            refresh_note = (
                f"{summary_with_obs}\n"
                "NOTE: UIA Invoke reported success but nothing changed on screen. "
                "Some Win32 toolbars (e.g., LTspice Run/Pause) ignore UIA Invoke — "
                "retry with a physical click (point_2d/box_2d) instead of ui_press."
            )
        followup_msg = _format_capture_text_only_message(
            new_cap,
            refresh_note,
            unchanged=True,
            prev_ui_elements=prev_ui_for_diff,
            prompt_hint=prompt_hint,
        )
    elif should_attach_screenshot(
        is_first_round=not has_prior_screen,
        window_changed=window_changed,
        ui_control_count=native_ui_count,
        force_visual=want_visual,
        action_may_open_popup=action_may_open_popup,
        min_uia_controls=min_uia_controls,
    ):
        followup_msg = _format_capture_user_message(
            new_cap,
            summary_with_obs,
            prompt_hint=prompt_hint,
            som_overlay_enabled=som_overlay_enabled,
        )
    else:
        followup_msg = _format_capture_text_only_message(
            new_cap,
            summary_with_obs,
            unchanged=False,
            prev_ui_elements=prev_ui_for_diff,
            prompt_hint=prompt_hint,
        )

    if pixel_changed is False and local_changed is not True and not window_changed:
        ledger_outcome = "ok (no visual change)"
    elif effective_changed:
        ledger_outcome = "ok (changed)"
    else:
        ledger_outcome = "ok"

    return PostGuiVerification(
        window_changed=window_changed,
        pixel_changed=pixel_changed,
        local_changed=local_changed,
        local_mad=local_mad,
        global_mad=global_mad,
        ui_changed=ui_changed,
        effective_changed=effective_changed,
        click_mismatch=click_mismatch,
        observation=observation,
        followup_message=followup_msg,
        ui_elements=ui_elements,
        curr_hwnd=curr_hwnd,
        ledger_outcome=ledger_outcome,
    )
