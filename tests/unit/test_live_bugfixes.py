"""Regression tests for live Wikipedia stuck-pill and LTspice ui_press no-op fixes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ima.models import ActionProposal, ActionResult, ActionType, ImaState, MascotExpression, PermissionTier
from tests.unit.test_phase1_loop import (
    _Phase1Client,
    _all_text,
    _make_controller,
    _make_ui_table,
)


def _prop(action_type: ActionType, payload: str = "") -> ActionProposal:
    return ActionProposal(
        id="p-live-1",
        action_type=action_type,
        tier=PermissionTier.STATE_CHANGING,
        label=action_type.value,
        payload=payload,
    )


async def test_work_mode_open_url_and_paste_close_out_working_pill(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _color, _wb, _ui = _make_controller(
        qtbot,
        tmp_path,
        _Phase1Client([]),
        settings_overrides={"assistant_mode": "work"},
    )
    pill_calls: list[tuple[str, bool]] = []
    hide_delays: list[int] = []
    idle_calls: list[int] = []
    orig_idle = controller._set_idle_or_offline  # noqa: SLF001

    monkeypatch.setattr(
        controller.hud,
        "show_work_step",
        lambda text, *, done=False, **_kw: pill_calls.append((text, done)),
    )
    monkeypatch.setattr(
        controller,
        "_schedule_work_pill_hide",
        lambda ms: hide_delays.append(ms),
    )
    monkeypatch.setattr(
        controller,
        "_set_idle_or_offline",
        lambda: (idle_calls.append(1), orig_idle())[1],
    )
    try:
        controller.hud._capsule_mode = "working"  # noqa: SLF001
        controller._apply_action_result(  # noqa: SLF001
            _prop(ActionType.OPEN_URL, "https://en.wikipedia.org/wiki/Charlie_Kirk"),
            ActionResult(proposal_id="p-live-1", ok=True, decision="approved", output="Opened URL"),
        )
        assert pill_calls[-1] == ("Opened", True)
        assert hide_delays[-1] == 1600
        assert len(idle_calls) == 1
        assert controller.orb.state in (ImaState.IDLE, ImaState.OFFLINE)
        assert controller.orb.expression == MascotExpression.WINK

        controller._apply_action_result(  # noqa: SLF001
            _prop(ActionType.PASTE_TO_ACTIVE_WINDOW, "hello"),
            ActionResult(proposal_id="p-live-1", ok=True, decision="approved", output="Pasted"),
        )
        assert pill_calls[-1] == ("Done", True)
        assert len(idle_calls) == 2

        listening_calls: list[str] = []
        monkeypatch.setattr(
            controller.hud,
            "show_listening",
            lambda text="", **_kw: listening_calls.append(text),
        )
        controller._live_mic_active = True  # noqa: SLF001
        controller._apply_action_result(  # noqa: SLF001
            _prop(ActionType.OPEN_URL, "https://example.com"),
            ActionResult(proposal_id="p-live-1", ok=True, decision="approved", output="Opened URL"),
        )
        assert listening_calls == [""]
        assert controller.orb.state == ImaState.LISTENING
    finally:
        await controller.aclose()


async def test_buddy_mode_open_url_settles_idle_and_shell_still_shows_reply(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _color, _wb, _ui = _make_controller(
        qtbot,
        tmp_path,
        _Phase1Client([]),
        settings_overrides={"assistant_mode": "buddy"},
    )
    replies: list[str] = []
    monkeypatch.setattr(
        controller.hud,
        "show_reply",
        lambda reply, **_kw: replies.append(reply.text),
    )
    try:
        controller.hud._capsule_mode = "reply"  # noqa: SLF001
        controller._apply_action_result(  # noqa: SLF001
            _prop(ActionType.OPEN_URL, "https://en.wikipedia.org/wiki/Charlie_Kirk"),
            ActionResult(proposal_id="p-live-1", ok=True, decision="approved", output="Opened URL"),
        )
        assert controller.orb.state in (ImaState.IDLE, ImaState.OFFLINE)
        assert controller.orb.expression == MascotExpression.WINK

        controller._apply_action_result(  # noqa: SLF001
            _prop(ActionType.RUN_SHELL_COMMAND, "echo hi"),
            ActionResult(proposal_id="p-live-1", ok=True, decision="approved", output="hi"),
        )
        assert replies and "hi" in replies[-1]
        assert controller.orb.state == ImaState.ANSWERING
        assert controller.orb.expression == MascotExpression.WINK
    finally:
        await controller.aclose()


async def test_ui_press_silent_noop_surfaces_physical_click_hint(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Phase1Client(
        [
            [
                {
                    "type": "tool_call",
                    "id": "lt1",
                    "name": "ui_press",
                    "arguments": {"element_id": "#1", "label": "Run/Pause"},
                },
                {"type": "done"},
            ],
            [{"type": "delta", "content": "Will retry with click."}, {"type": "done"}],
        ]
    )
    controller, _color, _wb, ui_box = _make_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "work", "agent_max_steps": 4},
    )
    ui_box["table"] = _make_ui_table(
        [
            ("Button", "Run/Pause"),
            ("Button", "Zoom"),
            ("Button", "Cut"),
            ("Button", "Wire"),
            ("Button", "Ground"),
        ]
    )

    def _fake_exec(prop: Any, *_a: Any, **_kw: Any) -> ActionResult:
        return ActionResult(
            proposal_id=prop.id,
            ok=True,
            decision="executed",
            output="UIA ui_press: Run/Pause",
        )

    monkeypatch.setattr(controller, "_exec_proposal_sync", _fake_exec)
    try:
        cap0 = controller.capturer.capture_foreground(save=False, extract_ui=True)
        reply = await controller.submit_prompt("Run LTspice simulation", capture=cap0)
        assert reply is not None
        r2_tail = _all_text(client.calls[1]["messages"][-1])
        assert "ignore UIA Invoke" in r2_tail
        assert "physical click" in r2_tail
    finally:
        await controller.aclose()
