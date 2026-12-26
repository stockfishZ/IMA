"""GUI actuation, pre-click occlusion/UIPI/password guards, and fast text entry."""

from __future__ import annotations

import ctypes
import inspect
import json
import ntpath
import sys
import threading
import time
from typing import Any

from ima.actions.desktop_tools import focus_window_hardened, format_click_echo
from ima.actions.policy import (
    _IDE_PROCESSES,
    _is_terminal_window,
)
from ima.models import ActionProposal, ActionResult, ActionType, PermissionTier, WindowInfo
from ima.vision.capture import window_info_from_hwnd

_FAST_PASTE_TEXT_THRESHOLD = 25
_GW_OWNER = 4
_AUTO_FOCUS_ACTIONS = frozenset(
    {
        ActionType.PRESS_KEY,
        ActionType.TYPE_TEXT,
        ActionType.CLICK,
        ActionType.DOUBLE_CLICK,
        ActionType.RIGHT_CLICK,
        ActionType.SCROLL,
        ActionType.DRAG,
    }
)
_KEYBOARD_FOCUS_REQUIRED_ACTIONS = frozenset({ActionType.PRESS_KEY, ActionType.TYPE_TEXT})


def _default_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        from ima.actions.input_win32 import get_foreground_hwnd

        return int(get_foreground_hwnd() or 0)
    except Exception:
        try:
            return int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            return 0


def _default_focus_hwnd(hwnd: int) -> bool:
    focus_fn = _exec_attr("focus_window_hardened", focus_window_hardened)
    try:
        return bool(focus_fn(int(hwnd)))
    except Exception:
        return False


def _exec_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("ima.actions.executor")
    return getattr(mod, name, default) if mod is not None else default


class _DefaultPointerBackend:
    """Lazy-importing Win32 pointer/keyboard adapter backed by ``ima.actions.input_win32``."""

    def __init__(self) -> None:
        self._driver: Any = None

    def _get_driver(self) -> Any:
        if self._driver is None:
            from ima.actions.input_win32 import Win32InputDriver

            self._driver = Win32InputDriver()
        return self._driver

    def move_to(self, x: int, y: int) -> None:
        self._get_driver().move_to(x, y)

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self._get_driver().click(x, y, button=button, clicks=clicks)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
        abort_event: threading.Event | None = None,
    ) -> None:
        self._get_driver().drag(x1, y1, x2, y2, button=button, abort_event=abort_event)

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self._get_driver().scroll(x, y, dx=dx, dy=dy)

    def type_text(
        self,
        text: str,
        *,
        abort_event: threading.Event | None = None,
        expected_hwnd: int | None = None,
    ) -> None:
        self._get_driver().type_text(
            text,
            abort_event=abort_event,
            expected_hwnd=expected_hwnd,
        )

    def press_key(self, keys: str | list[str]) -> None:
        self._get_driver().press_hotkey(keys)


class _DefaultUiaActionBackend:
    """Lazy-importing UIA action adapter backed by ``ima.vision.ui_elements``."""

    @staticmethod
    def _to_status(res: Any) -> str:
        if isinstance(res, str):
            return res
        if getattr(res, "ok", False):
            return "uia_invoked"
        if getattr(res, "blocked_password", False):
            return "blocked_password"
        if getattr(res, "stale", False):
            return "stale"
        return str(getattr(res, "error", "") or "input_failed")

    def press(
        self,
        hwnd: int | None,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str:
        from ima.vision import ui_elements

        if rect is None:
            return "unsupported_pattern"
        res = ui_elements.uia_press_element(
            rect,
            hwnd=int(hwnd or 0),
            expected_name=element_name,
            expected_role=element_role,
        )
        return self._to_status(res)

    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: tuple[int, int, int, int] | None = None,
    ) -> str:
        from ima.vision import ui_elements

        if rect is None:
            return "unsupported_pattern"
        res = ui_elements.uia_set_value(
            rect,
            value,
            hwnd=int(hwnd or 0),
            expected_name=element_name,
            expected_role=element_role,
        )
        return self._to_status(res)


def _default_is_uipi_blocked(hwnd: int) -> bool:
    try:
        from ima.actions.input_win32 import is_uipi_blocked
    except Exception:
        return False
    try:
        return bool(is_uipi_blocked(hwnd))
    except Exception:
        return False


def _default_window_root_at_point(x: int, y: int) -> int | None:
    try:
        from ima.actions.input_win32 import window_root_at_point
    except Exception:
        if sys.platform != "win32":
            return None
        try:
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            hwnd = user32.WindowFromPoint(wt.POINT(int(x), int(y)))
            if not hwnd:
                return None
            root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
            return int(root or hwnd)
        except Exception:
            return None
    try:
        hit = window_root_at_point(x, y)
        return int(hit) if hit else None
    except Exception:
        return None


def _default_window_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    try:
        from ima.actions.input_win32 import get_window_pid

        return int(get_window_pid(int(hwnd)) or 0)
    except Exception:
        return 0


def _default_window_owner(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    try:
        owner = ctypes.windll.user32.GetWindow(ctypes.c_void_p(int(hwnd)), _GW_OWNER)
        return int(owner or 0)
    except Exception:
        return 0


def _default_window_info(hwnd: int) -> WindowInfo | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        return window_info_from_hwnd(int(hwnd))
    except Exception:
        return None


def _default_password_check(x: int | None, y: int | None) -> bool:
    try:
        from ima.actions import input_win32
    except Exception:
        return False
    try:
        if x is not None and y is not None and bool(input_win32.is_password_element_at(x, y)):
            return True
        return bool(input_win32.is_focused_element_password())
    except Exception:
        return False


def _default_own_window(_hwnd: int) -> bool:
    return False


def _is_send_input_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "SendInputError":
        return True
    try:
        from ima.actions.input_win32 import SendInputError

        return isinstance(exc, SendInputError)
    except Exception:
        return False


def _parse_int_coord(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _parse_rect(raw: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    vals = [_parse_int_coord(v) for v in raw]
    if any(v is None for v in vals):
        return None
    left, top, width, height = vals  # type: ignore[misc]
    if width <= 0 or height <= 0:
        return None
    return (left, top, width, height)


def _parse_action_json(payload: str) -> dict[str, Any]:
    raw = (payload or "").strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


class _AnySetEvent:
    """Minimal event union so waits abort on kill switch, turn cancel, or explicit abort."""

    def __init__(self, *events: Any) -> None:
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(bool(e.is_set()) for e in self._events)


def _win_field(win: Any, name: str, default: Any = "") -> Any:
    if isinstance(win, dict):
        return win.get(name, default)
    return getattr(win, name, default)


def _matches_target(actual: WindowInfo | None, target: WindowInfo) -> bool:
    if actual is None or actual.hwnd != target.hwnd:
        return False
    actual_proc = ntpath.basename((actual.process_name or "").replace("/", "\\")).lower()
    target_proc = ntpath.basename((target.process_name or "").replace("/", "\\")).lower()
    return actual_proc == target_proc


def _fn_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _is_ide_window(win: WindowInfo | None) -> bool:
    if win is None:
        return False
    proc = ntpath.basename((win.process_name or "").replace("/", "\\")).strip().lower()
    return proc in _IDE_PROCESSES


def _default_ui_delta_snapshot(hwnd: int | None, xy: tuple[int, int] | None) -> Any:
    """Capture a tiny (<2 ms) foreground/ROI state signature to detect zero-delta UIA invokes."""
    if sys.platform != "win32":
        return None
    try:
        from ima.actions.input_win32 import get_foreground_hwnd

        fg = int(get_foreground_hwnd() or 0)
        title = ""
        if fg:
            info = window_info_from_hwnd(fg)
            if info is not None:
                title = info.title or ""
        roi_sig: bytes | None = None
        if xy is not None:
            try:
                import mss

                cx, cy = int(xy[0]), int(xy[1])
                box = {"left": max(0, cx - 24), "top": max(0, cy - 24), "width": 48, "height": 48}
                with mss.mss() as sct:
                    shot = sct.grab(box)
                    roi_sig = bytes(shot.raw[::16])
            except Exception:
                roi_sig = None
        return (fg, title, roi_sig)
    except Exception:
        return None


class GuiExecutorMixin:
    """GUI actuation mixin for ``ActionExecutor``."""

    def _emit_cursor(self, x: int | None, y: int | None, clicking: bool, label: str) -> None:
        if self._cursor_callback is None or x is None or y is None:
            return
        try:
            self._cursor_callback(int(x), int(y), bool(clicking), label)
        except Exception:
            pass

    def _resolve_gui_window(self, proposal: ActionProposal) -> WindowInfo | None:
        target = proposal.target_window
        default_verify = _exec_attr("_default_verify_foreground", None)
        if target is not None:
            if default_verify is not None and self._verify_fg is not default_verify:
                actual = self._verify_fg(target)
                return actual if actual is not None else target
            if sys.platform == "win32" and target.hwnd:
                info = window_info_from_hwnd(target.hwnd)
                if info is not None:
                    return info
            return target
        if sys.platform == "win32":
            try:
                import win32gui

                fg_hwnd = win32gui.GetForegroundWindow()
                if fg_hwnd:
                    return window_info_from_hwnd(fg_hwnd)
            except Exception:
                return None
        return None

    def _check_point_occlusion(self, hit_hwnd: int, target_hwnd: int | None) -> tuple[bool, str]:
        """Return ``(is_occluded, descriptor)`` if ``hit_hwnd`` belongs to an unrelated window."""
        if not hit_hwnd or not target_hwnd or hit_hwnd == target_hwnd:
            return (False, "")
        try:
            target_pid = int(self._window_pid(target_hwnd) or 0)
            hit_pid = int(self._window_pid(hit_hwnd) or 0)
            if target_pid > 0 and hit_pid > 0 and target_pid == hit_pid:
                return (False, "")
        except Exception:
            pass
        try:
            owner = int(self._window_owner(hit_hwnd) or 0)
            if owner and owner == target_hwnd:
                return (False, "")
        except Exception:
            pass
        occ_info = None
        try:
            occ_info = self._window_info(hit_hwnd)
        except Exception:
            occ_info = None
        if occ_info is not None:
            proc = str(getattr(occ_info, "process_name", "") or "unknown.exe")
            title = str(getattr(occ_info, "title", "") or "")
            desc = f'{proc} ("{title}")' if title else proc
        else:
            desc = f"hwnd={hit_hwnd}"
        return (True, desc)

    def _call_pointer_type_text(
        self,
        text_val: str,
        *,
        abort_event: Any,
        expected_hwnd: int | None,
    ) -> None:
        if _fn_accepts_kwarg(self._pointer.type_text, "expected_hwnd"):
            self._pointer.type_text(
                text_val,
                abort_event=abort_event,
                expected_hwnd=expected_hwnd,
            )
        else:
            self._pointer.type_text(text_val, abort_event=abort_event)

    def _should_use_fast_clipboard_type(
        self,
        text_val: str,
        active_win: WindowInfo | None,
    ) -> bool:
        if len(text_val) <= _FAST_PASTE_TEXT_THRESHOLD:
            return False
        if self._fast_clipboard_type is False:
            return False
        if self._fast_clipboard_type is None and not isinstance(self._pointer, _DefaultPointerBackend):
            return False
        if active_win is not None and (_is_terminal_window(active_win) or _is_ide_window(active_win)):
            return False
        return True

    def _try_fast_clipboard_type(
        self,
        text_val: str,
        expected_hwnd: int | None,
        abort_event: Any,
    ) -> bool:
        """Atomic clipboard paste fast-path for long non-terminal GUI text entry."""
        if abort_event is not None and abort_event.is_set():
            return False
        if expected_hwnd and sys.platform == "win32" and isinstance(self._pointer, _DefaultPointerBackend):
            try:
                from ima.actions.input_win32 import get_foreground_hwnd

                if int(get_foreground_hwnd() or 0) != int(expected_hwnd):
                    return False
            except Exception:
                pass
        restore_delay = float(_exec_attr("_CLIPBOARD_RESTORE_DELAY_SECONDS", 0.15))
        with self._clipboard_lock:
            prior_clip = self._clipboard.snapshot()
            try:
                self._clipboard.set_text(text_val)
                if abort_event is not None and abort_event.is_set():
                    return False
                self._keyboard.send_ctrl_v()
                self._sleep(min(restore_delay, 0.05))
                return True
            except Exception:
                return False
            finally:
                try:
                    self._clipboard.restore(prior_clip)
                except Exception:
                    pass

    def _capture_ui_delta(self, hwnd: int | None, x: int | None, y: int | None) -> Any:
        xy = (int(x), int(y)) if (x is not None and y is not None) else None
        if self._ui_delta_check is not None:
            try:
                return self._ui_delta_check(hwnd, xy)
            except Exception:
                return None
        if isinstance(self._uia, _DefaultUiaActionBackend) and xy is not None:
            return _default_ui_delta_snapshot(hwnd, xy)
        return None

    def _ensure_gui_target_focused(
        self,
        proposal: ActionProposal,
        action: ActionType,
        hwnd: int | None,
        tier: PermissionTier,
        session_id: str,
    ) -> ActionResult | None:
        """Auto-focus ``target_hwnd`` before Win32 GUI actions; block keyboard input if focus fails."""
        if action not in _AUTO_FOCUS_ACTIONS or not hwnd:
            return None
        try:
            target_hwnd = int(hwnd)
        except (TypeError, ValueError):
            return None
        if target_hwnd <= 0:
            return None

        fg_fn = getattr(self, "_foreground_hwnd_fn", None)
        if fg_fn is None and not (sys.platform == "win32" and isinstance(self._pointer, _DefaultPointerBackend)):
            return None

        get_fg = fg_fn if fg_fn is not None else _default_foreground_hwnd
        try:
            cur_fg = int(get_fg() or 0)
        except Exception:
            cur_fg = 0
        if cur_fg == target_hwnd:
            return None

        focus_fn = getattr(self, "_focus_hwnd_fn", None) or _default_focus_hwnd
        try:
            focused = bool(focus_fn(target_hwnd))
        except Exception:
            focused = False
        if not focused:
            try:
                focused = int(get_fg() or 0) == target_hwnd
            except Exception:
                focused = False

        if not focused and action in _KEYBOARD_FOCUS_REQUIRED_ACTIONS:
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=tier,
                decision="cancelled",
                result_status="focus_failed",
            )
            return ActionResult(
                ok=False,
                decision="focus_failed",
                error=f"Could not focus target window hwnd={target_hwnd} before {action.value}",
            )
        return None

    def _execute_gui(
        self,
        proposal: ActionProposal,
        tier: PermissionTier,
        session_id: str,
        *,
        abort_event: threading.Event | None = None,
    ) -> ActionResult:
        action = proposal.action_type
        data = _parse_action_json(proposal.payload)
        rect = _parse_rect(data.get("rect"))
        x = _parse_int_coord(data.get("x", data.get("x1")))
        y = _parse_int_coord(data.get("y", data.get("y1")))
        if (x is None or y is None) and rect is not None:
            x = rect[0] + rect[2] // 2
            y = rect[1] + rect[3] // 2
        x2 = _parse_int_coord(data.get("x2", data.get("end_x")))
        y2 = _parse_int_coord(data.get("y2", data.get("end_y")))
        dx = _parse_int_coord(data.get("dx")) or 0
        dy = _parse_int_coord(data.get("dy", data.get("amount"))) or 0
        raw_button = str(data.get("button") or ("right" if action == ActionType.RIGHT_CLICK else "left")).lower()
        button = raw_button if raw_button in ("left", "right", "middle") else "left"
        clicks_default = 2 if action == ActionType.DOUBLE_CLICK else 1
        clicks = max(1, _parse_int_coord(data.get("clicks")) or clicks_default)
        element_name = str(data.get("element_name") or "")
        if not element_name and not data and action == ActionType.UI_PRESS:
            element_name = (proposal.payload or "").strip()
        element_role = str(data.get("element_role") or "")
        element_id = str(data.get("element_id") or "")
        prefer_uia = bool(data.get("prefer_uia", False))
        clear_first = _parse_bool_flag(data.get("clear_first", False))
        if "text" in data:
            text_val = str(data.get("text") or "")
        elif data:
            text_val = str(data.get("value") or "")
        else:
            text_val = proposal.payload or ""
        keys_val = data.get("keys", data.get("key", "")) if data else (proposal.payload or "")
        label = element_name or str(data.get("label") or proposal.label or action.value)

        eff_abort = abort_event if abort_event is not None else self._abort_event
        if eff_abort is not None and eff_abort.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch or user takeover")
        pass_abort = eff_abort if eff_abort is not None else self._killed_event

        # 2. Target window PrivacyGuard check
        active_win = self._resolve_gui_window(proposal)
        if active_win is not None:
            blocked, privacy_reason = self._policy._privacy.check_window(active_win)
            if blocked:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status=privacy_reason or "privacy_blocked",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_privacy",
                    error=privacy_reason or "Target window is privacy-blocked",
                )
        hwnd = active_win.hwnd if active_win is not None else (
            proposal.target_window.hwnd if proposal.target_window is not None else None
        )

        # 3. UIPI / elevated target check
        if hwnd and self._elevated_check(hwnd):
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision="blocked_policy",
                result_status="blocked_uipi",
            )
            return ActionResult(
                ok=False,
                decision="blocked_uipi",
                error=f"Target window hwnd={hwnd} is elevated / UIPI-blocked",
            )

        # 3b. Auto-focus target window before Win32 keyboard/pointer actuation
        focus_err = self._ensure_gui_target_focused(proposal, action, hwnd, tier, session_id)
        if focus_err is not None:
            return focus_err

        # 4. Self-hit, hit-window UIPI, and <1 ms WindowFromPoint occlusion assertion
        points_to_check: list[tuple[int, int]] = []
        if x is not None and y is not None:
            points_to_check.append((x, y))
        if action == ActionType.DRAG and x2 is not None and y2 is not None:
            points_to_check.append((x2, y2))
        for px, py in points_to_check:
            hit_hwnd = self._window_at_point(px, py)
            if not hit_hwnd:
                continue
            if self._own_window(hit_hwnd):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=tier,
                    decision="cancelled",
                    result_status="blocked_self_hit",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_self_hit",
                    error="Action refused: target point hits IMA's own window",
                )
            if hit_hwnd != hwnd and self._elevated_check(hit_hwnd):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status="blocked_uipi",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_uipi",
                    error=f"Target window hwnd={hit_hwnd} at ({px}, {py}) is elevated / UIPI-blocked",
                )
            occluded, occ_desc = self._check_point_occlusion(int(hit_hwnd), hwnd)
            if occluded:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=tier,
                    decision="cancelled",
                    result_status=f"occluded_by:{occ_desc[:64]}",
                )
                return ActionResult(
                    ok=False,
                    decision="occluded_by",
                    error=f"Target point ({px}, {py}) is occluded_by={occ_desc} (hwnd={hit_hwnd}, expected hwnd={hwnd})",
                )

        # 5. Password field guard for text entry / UIA set value
        if action in (ActionType.TYPE_TEXT, ActionType.UI_SET_VALUE):
            is_pw = self._password_check(x, y)
            if is_pw:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status="blocked_password",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_password",
                    error="Refused to enter text into a password field",
                )

        cursor_emitted = False

        # 6. UIA-first execution for UI_PRESS / UI_SET_VALUE (and grounded CLICK / TYPE_TEXT)
        type_text_try_uia = (
            action == ActionType.TYPE_TEXT
            and bool(text_val)
            and rect is not None
            and bool(element_name)
            and (bool(element_id) or prefer_uia)
            and (isinstance(self._uia, _DefaultUiaActionBackend) or prefer_uia)
        )
        try_uia = (
            action in (ActionType.UI_PRESS, ActionType.UI_SET_VALUE)
            or (action == ActionType.CLICK and prefer_uia and rect is not None and bool(element_name))
            or type_text_try_uia
        )
        if try_uia:
            self._emit_cursor(x, y, True, label)
            cursor_emitted = x is not None and y is not None
            pre_delta = (
                self._capture_ui_delta(hwnd, x, y)
                if action == ActionType.UI_PRESS
                else None
            )
            try:
                if action in (ActionType.UI_SET_VALUE, ActionType.TYPE_TEXT):
                    uia_status = self._uia.set_value(
                        hwnd,
                        text_val,
                        element_name=element_name,
                        element_role=element_role,
                        rect=rect,
                    )
                else:
                    uia_status = self._uia.press(
                        hwnd,
                        element_name=element_name,
                        element_role=element_role,
                        rect=rect,
                    )
            except Exception as exc:
                if type_text_try_uia:
                    uia_status = "unsupported_pattern"
                else:
                    self._audit_entry(
                        proposal, session_id=session_id, tier=tier, decision="approved", result_status="input_failed"
                    )
                    return ActionResult(ok=False, decision="input_failed", error=f"UIA action failed: {exc}")

            status_norm = str(uia_status or "").strip().lower()
            if status_norm in ("ok", "uia_invoked"):
                # Auto-retry once via physical click if UI_PRESS produced zero observable delta.
                if (
                    action == ActionType.UI_PRESS
                    and pre_delta is not None
                    and x is not None
                    and y is not None
                    and not pass_abort.is_set()
                    and not self._killed_event.is_set()
                ):
                    self._sleep(0.04)
                    post_delta = self._capture_ui_delta(hwnd, x, y)
                    if post_delta is not None and post_delta == pre_delta:
                        try:
                            self._pointer.click(x, y, button="left", clicks=1)
                            self._audit_entry(
                                proposal,
                                session_id=session_id,
                                tier=tier,
                                decision="approved",
                                result_status="uia_fallback_click",
                            )
                            return ActionResult(
                                ok=True,
                                decision="approved",
                                output=f"UIA {action.value}: {label} (retried via physical click after zero delta)",
                            )
                        except Exception as exc:
                            if _is_send_input_error(exc) and bool(getattr(exc, "likely_uipi", False)):
                                self._audit_entry(
                                    proposal,
                                    session_id=session_id,
                                    tier=PermissionTier.HARD_BLOCKED,
                                    decision="blocked_policy",
                                    result_status="blocked_uipi",
                                )
                                return ActionResult(ok=False, decision="blocked_uipi", error=str(exc))
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="approved", result_status="uia_invoked"
                )
                return ActionResult(ok=True, decision="approved", output=f"UIA {action.value}: {label}")
            if status_norm == "blocked_password":
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_privacy",
                    result_status="blocked_password",
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_password",
                    error="UIA refused to interact with a password field",
                )
            if status_norm == "stale" and not type_text_try_uia:
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="stale"
                )
                return ActionResult(
                    ok=False,
                    decision="stale",
                    error=f"Target UI element {label!r} is stale or no longer present",
                )
            if not type_text_try_uia and (
                status_norm != "unsupported_pattern" or action == ActionType.UI_SET_VALUE or x is None or y is None
            ):
                res_status = status_norm or "input_failed"
                self._audit_entry(
                    proposal, session_id=session_id, tier=tier, decision="cancelled", result_status=res_status
                )
                return ActionResult(
                    ok=False,
                    decision=res_status,
                    error=f"UIA action {action.value} returned {res_status!r}",
                )
            # Fall through gracefully to SendInput for unsupported_pattern on UI_PRESS / CLICK / TYPE_TEXT

        if pass_abort.is_set() or self._killed_event.is_set():
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
            )
            return ActionResult(ok=False, decision="killed", error="Aborted by kill switch or user takeover")

        # 7. Drive SendInput execution
        try:
            if action == ActionType.MOVE_MOUSE:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "move_mouse requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, False, label)
                self._pointer.move_to(x, y)
                output = f"Moved mouse to ({x}, {y})"
            elif action in (ActionType.CLICK, ActionType.UI_PRESS):
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, f"{action.value} requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                click_count = 1 if action == ActionType.UI_PRESS else clicks
                self._pointer.click(x, y, button=button, clicks=click_count)
                uia_grounded = bool(
                    element_id and element_role and element_name and rect is not None
                )
                output = self._click_echo(
                    x,
                    y,
                    button=button,
                    clicks=click_count,
                    element_id=element_id,
                    expected_name=element_name,
                    hwnd=hwnd,
                    grounded_role=element_role if uia_grounded else "",
                    grounded_name=element_name if uia_grounded else "",
                    skip_probe=uia_grounded,
                )
            elif action == ActionType.DOUBLE_CLICK:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "double_click requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.click(x, y, button=button, clicks=2)
                output = f"Double-clicked ({x}, {y}) [{button}]"
            elif action == ActionType.RIGHT_CLICK:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "right_click requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.click(x, y, button="right", clicks=1)
                output = f"Right-clicked ({x}, {y})"
            elif action == ActionType.DRAG:
                if x is None or y is None or x2 is None or y2 is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "drag requires x, y, x2, and y2")
                if not cursor_emitted:
                    self._emit_cursor(x, y, True, label)
                self._pointer.drag(x, y, x2, y2, button=button, abort_event=pass_abort)
                if pass_abort.is_set() or self._killed_event.is_set():
                    self._audit_entry(
                        proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                    )
                    return ActionResult(ok=False, decision="killed", error="Drag aborted by kill switch or user takeover")
                self._emit_cursor(x2, y2, False, label)
                output = f"Dragged ({x}, {y}) -> ({x2}, {y2})"
            elif action == ActionType.SCROLL:
                if x is None or y is None:
                    return self._gui_invalid_payload(proposal, tier, session_id, "scroll requires x and y")
                if not cursor_emitted:
                    self._emit_cursor(x, y, False, label)
                self._pointer.scroll(x, y, dx=dx, dy=dy)
                output = f"Scrolled at ({x}, {y}) dx={dx} dy={dy}"
            elif action == ActionType.TYPE_TEXT:
                if not text_val:
                    return self._gui_invalid_payload(proposal, tier, session_id, "type_text requires non-empty text")
                if x is not None and y is not None:
                    if not cursor_emitted:
                        self._emit_cursor(x, y, True, label)
                    self._pointer.click(x, y, button="left", clicks=1)
                    if pass_abort.is_set() or self._killed_event.is_set():
                        self._audit_entry(
                            proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                        )
                        return ActionResult(
                            ok=False, decision="killed", error="Typing aborted by kill switch or user takeover"
                        )
                if clear_first:
                    self._pointer.press_key("Ctrl+A")
                    if pass_abort.is_set() or self._killed_event.is_set():
                        self._audit_entry(
                            proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                        )
                        return ActionResult(
                            ok=False, decision="killed", error="Typing aborted by kill switch or user takeover"
                        )
                used_fast_paste = False
                if self._should_use_fast_clipboard_type(text_val, active_win):
                    used_fast_paste = self._try_fast_clipboard_type(text_val, hwnd, pass_abort)
                if not used_fast_paste:
                    self._call_pointer_type_text(text_val, abort_event=pass_abort, expected_hwnd=hwnd)
                if pass_abort.is_set() or self._killed_event.is_set():
                    self._audit_entry(
                        proposal, session_id=session_id, tier=tier, decision="killed_f12", result_status="aborted"
                    )
                    return ActionResult(
                        ok=False, decision="killed", error="Typing aborted by kill switch or user takeover"
                    )
                output = f"Typed {len(text_val)} characters"
            elif action == ActionType.PRESS_KEY:
                if not keys_val:
                    return self._gui_invalid_payload(proposal, tier, session_id, "press_key requires keys")
                self._pointer.press_key(keys_val)
                output = f"Pressed key {keys_val!r}"
            else:
                return ActionResult(ok=False, decision="blocked_policy", error=f"Unsupported GUI action: {action}")
        except Exception as exc:
            if _is_send_input_error(exc) and bool(getattr(exc, "likely_uipi", False)):
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status="blocked_uipi",
                )
                return ActionResult(ok=False, decision="blocked_uipi", error=str(exc))
            self._audit_entry(
                proposal, session_id=session_id, tier=tier, decision="approved", result_status="input_failed"
            )
            return ActionResult(ok=False, decision="input_failed", error=str(exc))

        self._audit_entry(proposal, session_id=session_id, tier=tier, decision="approved", result_status="ok")
        return ActionResult(ok=True, decision="approved", output=output)

    def _click_echo(
        self,
        x: int,
        y: int,
        *,
        button: str,
        clicks: int,
        element_id: str,
        expected_name: str,
        hwnd: int | None,
        grounded_role: str = "",
        grounded_name: str = "",
        skip_probe: bool = False,
    ) -> str:
        if skip_probe and grounded_role:
            return format_click_echo(
                int(x),
                int(y),
                button=button,
                clicks=clicks,
                element_id=element_id,
                expected_name=expected_name,
                actual_role=grounded_role,
                actual_name=grounded_name,
            )
        actual_role = ""
        actual_name = ""
        probe = None
        try:
            from ima.vision import ui_elements

            probe_fn = getattr(ui_elements, "probe_element_at_point", None)
            if probe_fn is not None:
                box: list[Any] = [None]

                def _probe() -> None:
                    try:
                        box[0] = probe_fn(int(x), int(y), int(hwnd or 0))
                    except Exception:
                        pass

                t = threading.Thread(target=_probe, daemon=True)
                t.start()
                t.join(0.15)  # best-effort: never stall click feedback on slow UIA
                probe = box[0] if not t.is_alive() else None
        except Exception:
            probe = None
        if isinstance(probe, (tuple, list)) and len(probe) >= 3:
            role, name, is_pw = probe[0], probe[1], bool(probe[2])
            if is_pw:
                actual_role = "Password"
                actual_name = ""
            else:
                actual_role = str(role or "")
                actual_name = str(name or "")
        return format_click_echo(
            int(x),
            int(y),
            button=button,
            clicks=clicks,
            element_id=element_id,
            expected_name=expected_name,
            actual_role=actual_role,
            actual_name=actual_name,
        )

    def _gui_invalid_payload(
        self, proposal: ActionProposal, tier: PermissionTier, session_id: str, reason: str
    ) -> ActionResult:
        self._audit_entry(
            proposal, session_id=session_id, tier=tier, decision="cancelled", result_status="invalid_payload"
        )
        return ActionResult(ok=False, decision="invalid_payload", error=reason)

    def _verify_safe_actual_window(
        self, proposal: ActionProposal, actual: WindowInfo | None, tier: PermissionTier, session_id: str
    ) -> ActionResult | None:
        target = proposal.target_window
        assert target is not None
        if not _matches_target(actual, target):
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=tier,
                decision="cancelled",
                result_status="hwnd_mismatch",
            )
            return ActionResult(
                ok=False,
                decision="hwnd_mismatch",
                error=f"Target window changed or closed (expected hwnd={target.hwnd}, {target.process_name})",
            )
        assert actual is not None
        blocked, privacy_reason = self._policy._privacy.check_window(actual)
        if blocked:
            self._audit_entry(
                proposal,
                session_id=session_id,
                tier=PermissionTier.HARD_BLOCKED,
                decision="blocked_privacy",
                result_status=privacy_reason or "privacy_blocked",
            )
            return ActionResult(
                ok=False,
                decision="blocked_privacy",
                error=privacy_reason or "Target window switched to privacy-blocked view",
            )
        if _is_terminal_window(actual):
            tier3_reason = self._policy._check_shell_tier3(proposal.payload, proposal.working_dir)
            if tier3_reason:
                self._audit_entry(
                    proposal,
                    session_id=session_id,
                    tier=PermissionTier.HARD_BLOCKED,
                    decision="blocked_policy",
                    result_status=tier3_reason,
                )
                return ActionResult(
                    ok=False,
                    decision="blocked_policy",
                    error=f"Terminal paste blocked: {tier3_reason}",
                )
        return None
