"""Unit tests for Wave 1 Lane C Tier 1 & Tier 2 reliability fixes."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from ima.actions.desktop_tools import focus_window_by_target, focus_window_hardened
from ima.actions.input_win32 import (
    IMA_EVENT_TAG,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    VK_RETURN,
    SendInputError,
    Win32InputDriver,
    _INPUT,
)
from ima.actions.shell_session import PersistentPowerShellSession
from ima.controller.actions_mixin import logical_to_physical, physical_to_logical
from ima.controller.grounding_mixin import (
    GroundingMixin,
    _REFINE_DEFAULT_TIMEOUT_S,
    _REFINE_MAX_TOKENS,
    _REFINED_TARGET_MAX_MAD,
)
from ima.models import ActionProposal, ActionType, CaptureResult, PermissionTier, WindowInfo
from ima.vision.change_gate import ChangeGate, ChangeGateResult, compute_roi_mad


# ------------------------------------------------------------ 1. ChangeGate ---


def test_change_gate_splits_pixel_changed_and_heartbeat_due() -> None:
    gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
    img = Image.new("RGB", (640, 360), (50, 50, 50))

    res0 = gate.check(img, t=0.0)
    assert isinstance(res0, ChangeGateResult)
    changed0, mad0 = res0
    assert changed0 is True and res0.changed is True
    assert res0.pixel_changed is True
    assert res0.heartbeat_due is True
    assert mad0 == 255.0

    # Identical frame within heartbeat window
    res1 = gate.check(img, t=1.0)
    assert res1 == (False, 0.0)
    assert res1.changed is False
    assert res1.pixel_changed is False
    assert res1.heartbeat_due is False

    # Identical frame after heartbeat elapsed: changed=True for refresh, pixel_changed=False!
    res2 = gate.check(img, t=3.5)
    changed2, mad2 = res2
    assert changed2 is True and mad2 == 0.0
    assert res2.changed is True
    assert res2.heartbeat_due is True
    assert res2.pixel_changed is False
    assert gate.last_pixel_changed is False
    assert gate.last_heartbeat_due is True

    # Real pixel change within heartbeat window: pixel_changed=True, heartbeat_due=False
    img_changed = Image.new("RGB", (640, 360), (200, 200, 200))
    res3 = gate.check(img_changed, t=4.0)
    assert res3.changed is True
    assert res3.pixel_changed is True
    assert res3.heartbeat_due is False
    assert res3.mad >= 100.0


def test_compute_roi_mad_detects_small_local_checkbox_toggle() -> None:
    base = Image.new("RGB", (1920, 1080), (240, 240, 240))
    toggled = base.copy()
    draw = ImageDraw.Draw(toggled)
    # 18x18 checkbox toggle at (960, 540): <0.02% of 1920x1080 screen
    draw.rectangle([951, 531, 969, 549], fill=(20, 20, 20))

    gate = ChangeGate(threshold=1.5, heartbeat_s=10.0)
    gate.check(base, t=0.0)
    global_res = gate.check(toggled, t=0.5)
    assert global_res.pixel_changed is False  # washed out by 96x60 global thumbnail

    roi_mad = compute_roi_mad(base, toggled, (960, 540), radius_px=100)
    assert roi_mad > 1.5
    assert compute_roi_mad(base, base, (960, 540), radius_px=100) == 0.0
    assert compute_roi_mad(None, toggled, (960, 540)) == 255.0


# --------------------------------------------------------- 2. Shell session ---


def test_shell_session_idle_kill_env_and_push_pop_location(tmp_path: Path) -> None:
    session = PersistentPowerShellSession()
    try:
        # Idle kill_active before any run must not poison the next command
        session.kill_active()
        rc, out, err, timed = session.run(
            "Write-Output \"$($env:GIT_TERMINAL_PROMPT)|$($env:GCM_INTERACTIVE)\""
        )
        assert (rc, err, timed) == (0, "", False)
        assert out == "0|never"

        rc_orig, orig_cwd, _e0, _t0 = session.run("(Get-Location).Path")
        assert rc_orig == 0

        sub = tmp_path / "sub dir"
        sub.mkdir()
        rc_sub, sub_cwd, _e1, _t1 = session.run("(Get-Location).Path", working_dir=str(sub))
        assert rc_sub == 0
        assert os.path.normcase(os.path.normpath(sub_cwd)) == os.path.normcase(os.path.normpath(str(sub)))

        # Pop-Location restored original cwd automatically
        rc_after, after_cwd, _e2, _t2 = session.run("(Get-Location).Path")
        assert rc_after == 0
        assert os.path.normcase(os.path.normpath(after_cwd)) == os.path.normcase(os.path.normpath(orig_cwd))

        # Idle kill after a completed run does not poison next command either
        session.kill_active()
        rc_next, out_next, _e3, _t3 = session.run("Write-Output 'still-works'")
        assert (rc_next, out_next) == (0, "still-works")
    finally:
        session.close()


# ----------------------------------------------------------- 3. input_win32 ---


def test_move_to_rejects_invalid_virtual_desktop_bounds() -> None:
    sent: list[list[_INPUT]] = []
    for bad_bounds in ((0, 0, 0, 0), (0, 0, -100, 1080), (0, 0, 1920, 0)):
        drv = Win32InputDriver(
            send_input_fn=lambda inp: (sent.append(list(inp)), len(inp))[1],
            virtual_bounds_fn=lambda b=bad_bounds: b,
            sleep_fn=lambda _s: None,
        )
        with pytest.raises(SendInputError) as exc_info:
            drv.move_to(500, 500)
        assert exc_info.value.likely_uipi is False
        assert "virtual desktop bounds" in str(exc_info.value).lower()
    assert sent == []


def test_type_text_batches_long_strings_with_tags_drift_and_fast_yield() -> None:
    calls: list[list[_INPUT]] = []
    sleeps: list[float] = []
    drv = Win32InputDriver(
        send_input_fn=lambda inp: (calls.append(list(inp)), len(inp))[1],
        sleep_fn=sleeps.append,
    )
    text = "https://example.com/search?q=windows+11+voice+operator\nnext line"
    sent = drv.type_text(text)
    assert sent == len(text)
    # 54 chars before '\n' -> 3 batches (24, 24, 6), then 1 batch for '\n', then 1 batch (9 chars) = 5 SendInput calls
    assert len(calls) == 5
    assert calls[3][0].union.ki.wVk == VK_RETURN
    assert all(ev.union.ki.dwExtraInfo == IMA_EVENT_TAG for batch in calls for ev in batch)
    assert all(s <= 0.002 + 1e-9 for s in sleeps)
    assert calls[0][0].union.ki.dwFlags & KEYEVENTF_UNICODE

    # Focus drift checked before each batch aborts before batch 2
    fg_seq = iter([500, 999])
    drift_calls: list[list[_INPUT]] = []
    drv_drift = Win32InputDriver(
        send_input_fn=lambda inp: (drift_calls.append(list(inp)), len(inp))[1],
        foreground_fn=lambda: next(fg_seq),
        sleep_fn=lambda _s: None,
    )
    sent_drift = drv_drift.type_text("a" * 40, expected_hwnd=500, chunk_size=16)
    assert sent_drift == 16
    assert len(drift_calls) == 1


def test_drag_uses_distance_scaled_steps_fast_yield_and_rollback() -> None:
    short_calls: list[list[_INPUT]] = []
    short_sleeps: list[float] = []
    drv_short = Win32InputDriver(
        send_input_fn=lambda inp: (short_calls.append(list(inp)), len(inp))[1],
        virtual_bounds_fn=lambda: (0, 0, 1920, 1080),
        sleep_fn=short_sleeps.append,
    )
    assert drv_short.drag(100, 100, 130, 110) is True
    # move(start) + down + 3 steps + up = 6 calls
    assert len(short_calls) == 6
    assert short_calls[1][0].union.mi.dwFlags == MOUSEEVENTF_LEFTDOWN
    assert short_calls[-1][0].union.mi.dwFlags == MOUSEEVENTF_LEFTUP
    assert all(s <= 0.02 + 1e-9 for s in short_sleeps)
    # inter-step sleeps are 6ms (between 5-8ms)
    assert all(0.005 <= s <= 0.008 for s in short_sleeps[1:])

    long_calls: list[list[_INPUT]] = []
    drv_long = Win32InputDriver(
        send_input_fn=lambda inp: (long_calls.append(list(inp)), len(inp))[1],
        virtual_bounds_fn=lambda: (0, 0, 1920, 1080),
        sleep_fn=lambda _s: None,
    )
    assert drv_long.drag(0, 0, 1200, 800) is True
    # move(start) + down + 6 steps + up = 9 calls
    assert len(long_calls) == 9


# --------------------------------------------------------- 4. desktop_tools ---


class _FakeUser32:
    def __init__(
        self,
        *,
        initial_fg: int = 10,
        iconic: bool = False,
        direct_succeeds: bool = True,
        attach_succeeds: bool = True,
    ) -> None:
        self.fg = initial_fg
        self.iconic = iconic
        self.direct_succeeds = direct_succeeds
        self.attach_succeeds = attach_succeeds
        self.attached = False
        self.attach_calls: list[tuple[int, int, bool]] = []
        self.restored: list[tuple[int, int]] = []
        self.brought_to_top: list[int] = []

    def GetForegroundWindow(self) -> int:
        return self.fg

    def IsIconic(self, hwnd: int) -> bool:
        return self.iconic

    def ShowWindow(self, hwnd: int, cmd: int) -> bool:
        self.restored.append((hwnd, cmd))
        self.iconic = False
        return True

    def SetForegroundWindow(self, hwnd: int) -> bool:
        if self.direct_succeeds or (self.attached and self.attach_succeeds):
            self.fg = hwnd
            return True
        return False

    def BringWindowToTop(self, hwnd: int) -> bool:
        self.brought_to_top.append(hwnd)
        return True

    def GetWindowThreadProcessId(self, hwnd: int, _pid: Any) -> int:
        return 1000 + int(hwnd)

    def AttachThreadInput(self, a: int, b: int, attach: bool) -> bool:
        self.attach_calls.append((a, b, attach))
        self.attached = bool(attach)
        return True

    def AllowSetForegroundWindow(self, _pid: int) -> bool:
        return True


class _FakeKernel32:
    def GetCurrentThreadId(self) -> int:
        return 999


def test_focus_window_hardened_restore_attach_detach_and_timeout() -> None:
    clock = {"t": 0.0}

    def fake_sleep(dt: float) -> None:
        clock["t"] += dt

    # Fallback via AttachThreadInput when direct SetForegroundWindow fails
    u32 = _FakeUser32(initial_fg=10, iconic=True, direct_succeeds=False, attach_succeeds=True)
    ok = focus_window_hardened(
        42,
        timeout_ms=150,
        user32=u32,
        kernel32=_FakeKernel32(),
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock["t"],
    )
    assert ok is True
    assert u32.restored == [(42, 9)]
    # Attached and guaranteed detached
    assert any(call[2] is True for call in u32.attach_calls)
    assert sum(1 for call in u32.attach_calls if call[2] is True) == sum(
        1 for call in u32.attach_calls if call[2] is False
    )

    # Persistent denial times out and returns False cleanly
    clock["t"] = 0.0
    u32_deny = _FakeUser32(initial_fg=10, direct_succeeds=False, attach_succeeds=False)
    ok_deny = focus_window_hardened(
        42,
        timeout_ms=80,
        user32=u32_deny,
        kernel32=_FakeKernel32(),
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: clock["t"],
    )
    assert ok_deny is False


def test_focus_window_by_target_uses_prefetched_windows_without_relisting() -> None:
    wins = [WindowInfo(hwnd=77, process_name="chrome.exe", title="Docs", rect=(0, 0, 800, 600))]
    listed = {"count": 0}
    focused: list[int] = []

    def spy_list(**_kwargs: Any) -> list[WindowInfo]:
        listed["count"] += 1
        return wins

    ok, out, err = focus_window_by_target(
        "chrome",
        windows=wins,
        windows_fn=spy_list,
        focus_fn=lambda h: focused.append(h),
    )
    assert ok is True and err is None
    assert "hwnd=77" in out
    assert focused == [77]
    assert listed["count"] == 0


# ------------------------------------------------------- 5. GroundingMixin ---


class _FakeSettings:
    guide_overlay_enabled = True
    guide_refine_enabled = True
    guide_refine_timeout_s = 10.0


class _RecordingClient:
    def __init__(self, reply_text: str = "", *, sleep_s: float = 0.0) -> None:
        self.reply_text = reply_text
        self.sleep_s = sleep_s
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: Any = None,
        temperature: float = 0.0,
        max_tokens: int = 256,
        thinking_level: str | None = None,
    ):
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "thinking_level": thinking_level,
            }
        )
        if self.sleep_s > 0:
            await asyncio.sleep(self.sleep_s)
        if self.reply_text:
            yield {"type": "delta", "content": self.reply_text}
        yield {"type": "done"}


class _HarnessGrounding(GroundingMixin):
    def __init__(self, client: Any) -> None:
        self.settings = _FakeSettings()
        self.gateway_client = client
        self._active_turn_clock = None
        self._last_refined_targets: list[dict[str, Any]] = []
        self._last_refined_window_state = None
        self._last_inspect_crop = None
        self._inspect_crops: dict[str, Any] = {}
        self._last_refine_fallback = False
        self.session_id = "s1"


def _make_cap(hwnd: int = 100, title: str = "Tab A", color: tuple[int, int, int] = (240, 240, 240)) -> CaptureResult:
    return CaptureResult(
        window=WindowInfo(hwnd=hwnd, process_name="chrome.exe", title=title, rect=(0, 0, 1000, 1000)),
        image_bytes=b"",
        mime_type="image/webp",
        width=1000,
        height=1000,
        window_rect=(0, 0, 1000, 1000),
        dpi_scale=1.0,
        native_image=Image.new("RGB", (1000, 1000), color=color),
    )


async def test_grounding_cache_mad_title_invalidation_zero_vlm_hit_and_fallback() -> None:
    assert _REFINED_TARGET_MAX_MAD == 3.0
    assert _REFINE_MAX_TOKENS == 256
    assert _REFINE_DEFAULT_TIMEOUT_S == 2.5

    client = _RecordingClient('{"box_2d":[400,400,600,600]}')
    g = _HarnessGrounding(client)
    cap_a = _make_cap(hwnd=100, title="Tab A", color=(240, 240, 240))
    g._record_refined_target(cap_a, "Submit", (300.0, 400.0, 360.0, 480.0))

    raw_ev = {
        "id": "tc1",
        "name": "click",
        "arguments": {"point_2d": [320, 430], "label": "Submit"},
    }
    prop = ActionProposal(
        id="tc1",
        action_type=ActionType.CLICK,
        tier=PermissionTier.LOW_IMPACT,
        payload=json.dumps({"x": 430, "y": 320, "label": "Submit"}),
        label="Submit",
        target_window=cap_a.window,
    )

    # Verified cache hit fast-returns with ZERO VLM calls!
    rebuilt, outcome = await g._maybe_refine_gui_proposal_detailed(raw_ev, prop, cap_a, context="click Submit")
    assert len(client.calls) == 0
    assert outcome is not None and outcome.stage == "cache_hit"
    rebuilt_data = json.loads(rebuilt.payload)
    assert rebuilt_data["x"] == 440 and rebuilt_data["y"] == 330
    assert "refine_fallback" not in rebuilt_data

    # Window title change invalidates cache immediately
    cap_b = _make_cap(hwnd=100, title="Tab B", color=(240, 240, 240))
    assert g._lookup_cached_refined_target(cap_b, "Submit", "click Submit") is None
    assert g._last_refined_targets == []

    # MAD > 3.0 invalidates cache even on same hwnd + title
    g._record_refined_target(cap_b, "Submit", (300.0, 400.0, 360.0, 480.0))
    cap_b_shifted = _make_cap(hwnd=100, title="Tab B", color=(230, 230, 230))  # MAD=10 > 3.0
    assert g._lookup_cached_refined_target(cap_b_shifted, "Submit", "click Submit") is None

    # _refine_model_call enforces max_tokens=256, thinking_level="off", and timeout cap
    reply = await g._refine_model_call([{"role": "user", "content": "hi"}])
    assert reply == '{"box_2d":[400,400,600,600]}'
    assert client.calls[-1]["max_tokens"] == 256
    assert client.calls[-1]["thinking_level"] == "off"

    # Refine failure surfaces refine_fallback=True on proposal payload
    bad_client = _RecordingClient("not valid json")
    g_bad = _HarnessGrounding(bad_client)
    fb_prop, fb_outcome = await g_bad._maybe_refine_gui_proposal_detailed(
        raw_ev, prop, cap_a, context="click Submit"
    )
    assert fb_outcome is None
    assert json.loads(fb_prop.payload).get("refine_fallback") is True
    assert g_bad._last_refine_fallback is True


def test_parallel_inspect_crops_keyed_by_crop_id_prevent_clobbering() -> None:
    g = _HarnessGrounding(_RecordingClient())
    c1 = ((0, 0, 200, 200), (1000, 1000))
    c2 = ((500, 500, 900, 900), (1000, 1000))
    id1 = g._register_inspect_crop(c1, crop_id="crop_left")
    id2 = g._register_inspect_crop(c2, crop_id="crop_right")
    assert id1 == "crop_left" and id2 == "crop_right"
    assert g._resolve_inspect_crop("crop_left") == c1
    assert g._resolve_inspect_crop("crop_right") == c2
    # Missing crop_id falls back to _last_inspect_crop
    assert g._resolve_inspect_crop(None) == c2


# ---------------------------------------------- 6. Mixed-DPI QScreen mapping ---


@dataclass
class _FakeRect:
    _x: int
    _y: int
    _w: int
    _h: int

    def x(self) -> int:
        return self._x

    def y(self) -> int:
        return self._y

    def width(self) -> int:
        return self._w

    def height(self) -> int:
        return self._h


class _FakeScreen:
    def __init__(
        self,
        log_rect: tuple[int, int, int, int],
        dpr: float,
        phys_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        self._geom = _FakeRect(*log_rect)
        self._dpr = dpr
        self.physical_rect = phys_rect

    def geometry(self) -> _FakeRect:
        return self._geom

    def devicePixelRatio(self) -> float:
        return self._dpr


def test_mixed_dpi_multimonitor_physical_logical_roundtrip() -> None:
    # Monitor 1: Primary 1920x1080 @ 150% -> logical (0, 0, 1280, 720)
    # Monitor 2: Right 2560x1440 @ 200% anchored at physical x=1920 -> logical (1920, 0, 1280, 720)
    # Monitor 3: Left 1920x1080 @ 100% anchored at physical x=-1920 -> logical (-1920, 0, 1920, 1080)
    screens = [
        _FakeScreen((0, 0, 1280, 720), 1.5, phys_rect=(0, 0, 1920, 1080)),
        _FakeScreen((1920, 0, 1280, 720), 2.0, phys_rect=(1920, 0, 2560, 1440)),
        _FakeScreen((-1920, 0, 1920, 1080), 1.0, phys_rect=(-1920, 0, 1920, 1080)),
    ]

    # Point on 150% primary
    lx1, ly1 = physical_to_logical(960, 540, screens=screens)
    assert (lx1, ly1) == pytest.approx((640.0, 360.0))
    assert logical_to_physical(lx1, ly1, screens=screens) == pytest.approx((960.0, 540.0))

    # Point on 200% secondary monitor at physical (2560, 400): offset +640px -> +320 logical -> (2240, 200)
    # Scalar px/2.0 would wrongly give (1280, 200) on the wrong monitor!
    lx2, ly2 = physical_to_logical(2560, 400, screens=screens)
    assert (lx2, ly2) == pytest.approx((2240.0, 200.0))
    assert logical_to_physical(lx2, ly2, screens=screens) == pytest.approx((2560.0, 400.0))

    # Point on 100% left monitor (negative X)
    lx3, ly3 = physical_to_logical(-920, 500, screens=screens)
    assert (lx3, ly3) == pytest.approx((-920.0, 500.0))
    assert logical_to_physical(lx3, ly3, screens=screens) == pytest.approx((-920.0, 500.0))
