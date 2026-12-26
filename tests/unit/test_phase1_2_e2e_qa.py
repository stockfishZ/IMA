"""Cross-seam end-to-end integration QA suite for IMA v3.1.1 Phase 1 (Live Steering) & Phase 2 (Intuitive Vision).

Exercises real integrated subsystems across commits 2adb27c, 4624a56, be8b4da, and fd7f740
with zero mocks on internal seams — stubbing only external boundaries (LLM HTTP stream,
hardware PortAudio stream / STT inference, and Win32 SendInput/GDI/WinRT-OCR syscalls).
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import sys
import threading
import time
import types
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

import ima.actions.desktop_tools as desktop_tools_mod
import ima.actions.input_win32 as input_win32
import ima.audio.wake_word as wake_mod
import ima.controller.post_action_verify as pav_mod
import ima.vision.capture as capture_mod
from ima.actions.audit import AuditLogger
from ima.actions.desktop_tools import execute_read_screen_text
from ima.actions.executor import ActionExecutor
from ima.actions.input_win32 import (
    VK_LMENU,
    VK_SPACE,
)
from ima.actions.policy import ActionPolicy
from ima.actions.takeover import LLKHF_ALTDOWN, TakeoverMonitor
from ima.audio.mic_hub import MicHub
from ima.audio.recorder import AudioRecorder
from ima.audio.steer_listener import SteerListener
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import OWW_FRAME_SAMPLES, WakeWordListener
from ima.config import ImaSettings, save_settings
from ima.controller.post_action_verify import (
    compute_uia_viewport_coverage,
    supplement_ocr_if_sparse,
    verify_post_gui_action,
)
from ima.controller.prompt_helpers import (
    _format_capture_text_only_message,
    _format_capture_user_message,
)
from ima.controller.steering import LIVE_STEERING_HEADER, SteeringMailbox
from ima.controller.task_state import TASK_STATE_HEADER
from ima.main import ImaController
from ima.memory.context_builder import ContextBuilder
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionType,
    AssistantMode,
    CaptureResult,
    GlassTheme,
    PermissionTier,
    WindowInfo,
)
from ima.ui.hud_window import HudWindow
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard
from ima.vision.ui_elements import (
    MAX_PROMPT_ELEMENTS,
    MAX_STATIC_TEXT_ELEMENTS,
    UIElement,
    UIElementTable,
    build_element_table,
)

SR = 16000
BLOCK = 512  # 32 ms @ 16 kHz


# ===================================================================== helpers


def _tone_pcm16(amplitude: int, *, samples: int = BLOCK, freq: float = 260.0) -> bytes:
    t = np.arange(samples, dtype=np.float64)
    return (amplitude * np.sin(2.0 * np.pi * freq * t / SR)).astype("<i2").tobytes()


def _silence_pcm16(samples: int = BLOCK) -> bytes:
    return np.zeros(samples, dtype="<i2").tobytes()


def _png_bytes(size: tuple[int, int] = (1280, 800), color: tuple[int, int, int] = (235, 238, 244)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _all_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def _image_data_uris(msg: dict[str, Any]) -> list[str]:
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    return [
        str(p["image_url"]["url"])
        for p in content
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]


def _pump_qt() -> None:
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def _make_settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    base: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "screenshots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "wake_word_enabled": False,
        "tts_enabled": False,
        "assistant_mode": "work",
        "agent_settle_ms": 0,
        "guide_refine_enabled": False,
        "live_steering_enabled": True,
        "som_overlay_enabled": True,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
        "security_tier": "turbo",
    }
    base.update(overrides)
    return ImaSettings(**base)


class _NoopHotkey:
    def start(self, callback: Any) -> bool:
        return True

    def stop(self) -> None:
        pass


class _FakeTTSBackend:
    name = "fake-tts"

    def speak(self, text: str, stop_event: threading.Event) -> None:
        pass

    def stop(self) -> None:
        pass


class _FakeClipboard:
    def __init__(self) -> None:
        self.text: str | None = "orig"

    def snapshot(self) -> str | None:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text

    def restore(self, snap: str | None) -> None:
        self.text = snap


class _FakeKeyboard:
    def send_ctrl_v(self) -> None:
        pass


class _RecordingPointer:
    """Stubs ONLY Win32 SendInput pointer/keyboard syscalls while preserving full ActionExecutor logic."""

    def __init__(self, *, on_click: Any = None, on_type: Any = None, on_drag: Any = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._on_click = on_click
        self._on_type = on_type
        self._on_drag = on_drag

    def move_to(self, x: int, y: int) -> None:
        self.calls.append(("move_to", x, y))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.calls.append(("click", x, y, button, clicks))
        if callable(self._on_click):
            self._on_click(x, y, button, clicks)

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
        self.calls.append(("drag", x1, y1, x2, y2, button))
        if callable(self._on_drag):
            self._on_drag(x1, y1, x2, y2, abort_event)

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> None:
        self.calls.append(("scroll", x, y, dx, dy))

    def type_text(
        self,
        text: str,
        *,
        abort_event: threading.Event | None = None,
        expected_hwnd: int | None = None,
    ) -> None:
        self.calls.append(("type_text", text, expected_hwnd))
        if callable(self._on_type):
            self._on_type(text, abort_event)

    def press_key(self, keys: str | list[str]) -> None:
        self.calls.append(("press_key", keys))


class _FakeUia:
    def press(
        self,
        hwnd: int | None,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: Any = None,
    ) -> str:
        return "uia_invoked"

    def set_value(
        self,
        hwnd: int | None,
        value: str,
        *,
        element_name: str = "",
        element_role: str = "",
        rect: Any = None,
    ) -> str:
        return "uia_invoked"


class _ScriptedLLMClient:
    """Stubs ONLY external LLM HTTP streaming while recording every message list sent."""

    def __init__(
        self,
        scripts: list[list[dict[str, Any]]],
        *,
        round_started: dict[int, asyncio.Event] | None = None,
    ) -> None:
        self._scripts = list(scripts)
        self._idx = 0
        self._round_started = round_started or {}
        self.model = "qa-e2e-vlm"
        self.calls: list[list[dict[str, Any]]] = []
        self.abort_count = 0
        self._abort_evt: asyncio.Event | None = None

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ):
        call_idx = self._idx
        self._idx += 1
        self.calls.append(copy.deepcopy(messages))
        self._abort_evt = asyncio.Event()
        ev_gate = self._round_started.get(call_idx)
        events = self._scripts[min(call_idx, len(self._scripts) - 1)]
        for ev in events:
            if ev.get("type") == "__wait_for_abort__":
                if ev_gate is not None:
                    ev_gate.set()
                await self._abort_evt.wait()
                yield {"type": "error", "kind": "aborted", "message": "aborted"}
                return
            if self._abort_evt.is_set():
                yield {"type": "error", "kind": "aborted", "message": "aborted"}
                return
            yield ev

    def abort(self) -> None:
        self.abort_count += 1
        if self._abort_evt is not None:
            self._abort_evt.set()

    async def aclose(self) -> None:
        pass


class _StubLocalSTT:
    """Stubs ONLY local STT model inference; supports both transcribe_partial and transcribe_pcm16."""

    def __init__(self, *, partial_text: str = "", final_text: str = "") -> None:
        self.partial_text = partial_text
        self.final_text = final_text
        self.partial_calls = 0
        self.final_calls = 0

    def available(self) -> bool:
        return True

    def transcribe_partial(self, pcm: np.ndarray, sample_rate: int = SR) -> str:
        self.partial_calls += 1
        return self.partial_text

    def transcribe_pcm16(self, pcm: np.ndarray, sample_rate: int = SR) -> str:
        self.final_calls += 1
        return self.final_text


def _build_real_controller(
    qtbot: Any,
    tmp_path: Path,
    client: Any,
    *,
    settings_overrides: dict[str, Any] | None = None,
    window_box: dict[str, WindowInfo] | None = None,
    ui_box: dict[str, UIElementTable | None] | None = None,
    img_box: dict[str, tuple[int, int, int]] | None = None,
    cursor_box: dict[str, tuple[int, int] | None] | None = None,
    other_windows_fn: Any = None,
    pointer: _RecordingPointer | None = None,
    local_stt: Any = None,
    mic_hub: MicHub | None = None,
    steer_listener: SteerListener | None = None,
    takeover_monitor: TakeoverMonitor | None = None,
    hud: HudWindow | None = None,
):
    """Assemble a real ImaController with real ActionExecutor, ActionPolicy, PrivacyGuard,
    ScreenCapturer, ContextBuilder, MemoryStore, AuditLogger, and HudWindow."""
    w_box = window_box or {
        "window": WindowInfo(
            hwnd=7001,
            process_name="outlook.exe",
            title="Inbox - Mail",
            rect=(0, 0, 1000, 700),
        )
    }
    u_box: dict[str, UIElementTable | None] = (
        ui_box
        if ui_box is not None
        else {
            "table": UIElementTable(
                [
                    UIElement(
                        id="#1",
                        role="ListItem",
                        name="Email A (Wrong)",
                        rect=(40, 100, 300, 40),
                        compact_rect=(40, 143, 300, 57),
                    ),
                    UIElement(
                        id="#2",
                        role="ListItem",
                        name="Email B (Correct)",
                        rect=(40, 160, 300, 40),
                        compact_rect=(40, 229, 300, 57),
                    ),
                    UIElement(
                        id="#3",
                        role="Button",
                        name="Reply",
                        rect=(600, 80, 90, 32),
                        compact_rect=(600, 114, 90, 46),
                    ),
                ],
                window_rect=(0, 0, 1000, 700),
            )
        }
    )
    c_box = img_box or {"color": (34, 42, 56)}
    cur_box = cursor_box or {"pos": (180, 120)}

    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(
        settings,
        privacy_guard=privacy,
        auto_approve_copy=True,
        auto_approve_allowlisted_apps=True,
        agent_tier1_auto=True,
        security_tier=settings.security_tier,
    )
    ptr = pointer or _RecordingPointer()
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: w_box["window"],
        clipboard=_FakeClipboard(),
        keyboard=_FakeKeyboard(),
        pointer_backend=ptr,
        uia_backend=_FakeUia(),
        elevated_check_fn=lambda _h: False,
        window_at_point_fn=lambda _x, _y: w_box["window"].hwnd,
        password_check_fn=lambda _x, _y: False,
        own_window_fn=lambda _h: False,
        window_info_fn=lambda _h: w_box["window"],
        foreground_hwnd_fn=lambda: w_box["window"].hwnd,
        focus_hwnd_fn=lambda _h: True,
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
        open_app_fn=lambda _a: True,
        use_persistent_shell=False,
    )

    class _RealCapturerWithStubGrab(ScreenCapturer):
        def capture_foreground(
            self,
            save: bool = True,
            extract_ui: bool = True,
            max_edge: int | None = None,
        ) -> CaptureResult:
            cap = super().capture_foreground(save=save, extract_ui=False, max_edge=max_edge)
            if extract_ui and u_box["table"] is not None:
                ui_tbl = u_box["table"]
                c_summary = ""
                if cap.cursor_pos is not None and cap.window_rect is not None:
                    hit = ui_tbl.find_element_at_point(cap.cursor_pos[0], cap.cursor_pos[1])
                    if hit is not None:
                        c_summary = f"{hit.id} [{hit.role}] {hit.name}"
                cap = cap.model_copy(
                    update={"ui_elements": ui_tbl, "cursor_element_summary": c_summary}
                )
            return cap

    capturer = _RealCapturerWithStubGrab(
        settings,
        privacy,
        window_provider=lambda: w_box["window"],
        grab_fn=lambda _rect: Image.new("RGB", (1000, 700), color=c_box["color"]),
        other_windows_provider=other_windows_fn,
        cursor_pos_provider=lambda: cur_box["pos"],
        max_edge=settings.capture_max_edge,
    )

    real_hud = hud or HudWindow(theme=GlassTheme.DARK)
    ctrl = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        audit=audit,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        executor=executor,
        gateway_client=client,
        wake_word=WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey()),
        recorder=AudioRecorder(frame_source=lambda _n, _c: iter(())),
        local_stt=local_stt,
        tts=LocalTTS(enabled=False, backends=[_FakeTTSBackend()]),
        hud=real_hud,
        takeover_monitor=takeover_monitor,
        mic_hub=mic_hub,
        steer_listener=steer_listener,
    )
    qtbot.addWidget(ctrl.orb)
    qtbot.addWidget(ctrl.hud)
    qtbot.addWidget(ctrl.safety_sheet)
    qtbot.addWidget(ctrl.history_drawer)
    qtbot.addWidget(ctrl.guide_overlay)
    qtbot.addWidget(ctrl.aura_overlay)
    return ctrl, ptr, w_box, u_box, c_box


# ============================================================ 1. LIVE STEERING


def test_e2e_live_voice_steering_wrong_email_freezes_next_click_and_redirects(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """Full voice steering chain:
    MicHub.feed_pcm16 (background thread) -> SteerListener -> ImaController callbacks
    -> SteeringMailbox -> HudWindow.set_steer_listening (thread-safe Qt) -> turn_loop_mixin
    + tool_dispatch mid-flight plan rewrite -> freeze next click -> redirect to Email B.
    """
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    stt = _StubLocalSTT(
        partial_text="hey wrong email",
        final_text="hey wrong email, I meant this one",
    )

    # Round 0: LLM clicks Email A (#1) AND queues a second click Reply (#3) in the same round.
    # Round 1 (after live steer): LLM clicks Email B (#2) and finishes.
    scripts = [
        [
            {"type": "delta", "content": "Opening Email A and replying."},
            {
                "type": "tool_call",
                "id": "call_wrong_1",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Email A (Wrong)"},
            },
            {
                "type": "tool_call",
                "id": "call_wrong_reply",
                "name": "click",
                "arguments": {"element_id": "#3", "label": "Reply"},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Switching to Email B instead."},
            {
                "type": "tool_call",
                "id": "call_right_2",
                "name": "click",
                "arguments": {"element_id": "#2", "label": "Email B (Correct)"},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Switched to Email B as requested."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedLLMClient(scripts)

    click_1_done = threading.Event()
    allow_finalize_audio = threading.Event()
    audio_thread_errors: list[BaseException] = []
    hud_observations: dict[str, Any] = {
        "saw_hold_badge": False,
        "saw_partial_text": False,
        "clicks_while_held": None,
    }

    def _on_click(x: int, y: int, _btn: str, _clicks: int) -> None:
        # Email A (#1) center is (190, 120).
        if abs(x - 190) <= 5 and abs(y - 120) <= 5 and not click_1_done.is_set():
            click_1_done.set()

    ptr = _RecordingPointer(on_click=_on_click)
    ctrl, ptr, _w_box, _u_box, img_box = _build_real_controller(
        qtbot,
        tmp_path,
        client,
        pointer=ptr,
        local_stt=stt,
        mic_hub=hub,
        settings_overrides={"agent_settle_ms": 250},
    )

    # Wire a REAL SteerListener onto the controller's REAL cross-thread callbacks.
    steer_listener = SteerListener(
        hub,
        stt,
        on_voice_hold=ctrl.on_steer_voice_hold,
        on_voice_release=ctrl.on_steer_voice_release,
        on_partial=ctrl._on_steer_partial_from_thread,
        on_steer_text=ctrl._on_steer_text_from_thread,
        min_speech_ms=200,
        silence_ms=320,
        partial_interval_ms=220,
        loopback_guard=False,
        async_transcribe=False,
    )
    ctrl._steer_listener = steer_listener
    ctrl._steer_listener_injected = True

    def _audio_feeder_thread() -> None:
        try:
            # Wait until Email A click executes so voice onset lands right before click #3 ("Reply").
            if not click_1_done.wait(timeout=4.0):
                raise AssertionError("Click #1 never executed")
            # Feed 320 ms of quiet baseline, then 384 ms of voiced speech (>=200ms onset + partial).
            for _ in range(4):
                hub.feed_pcm16(_silence_pcm16())
            for _ in range(14):  # 448 ms voiced -> triggers hold + partial STT
                hub.feed_pcm16(_tone_pcm16(12000))
                time.sleep(0.002)
            # Hold until main Qt/asyncio loop confirms HUD updated and click #3 stays frozen!
            if not allow_finalize_audio.wait(timeout=4.0):
                raise AssertionError("Main thread did not observe voice hold")
            # Change screen color so fresh steering capture visibly differs
            img_box["color"] = (70, 90, 120)
            # Feed 448 ms trailing silence -> endpoints and emits final steer text.
            for _ in range(14):
                hub.feed_pcm16(_silence_pcm16())
                time.sleep(0.004)
        except BaseException as exc:  # pragma: no cover - surfaced in assertion below
            audio_thread_errors.append(exc)

    feeder = threading.Thread(target=_audio_feeder_thread, name="qa-audio-feeder", daemon=True)

    async def _run() -> Any:
        feeder.start()
        turn_task = asyncio.create_task(
            ctrl.submit_prompt("Check the email and draft a reply", capture_screen=True)
        )
        ctrl._active_turn_task = turn_task

        # Poll Qt events while voice hold is active on the background audio thread.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not turn_task.done():
            _pump_qt()
            mailbox = ctrl._active_steering_mailbox
            if mailbox is not None and mailbox.is_voice_held():
                if ctrl.hud.status_badge.text() == "Listening…" and ctrl.hud._steer_holding:
                    hud_observations["saw_hold_badge"] = True
                if "hey wrong email" in ctrl.hud.transcript_label.text().lower():
                    hud_observations["saw_partial_text"] = True
                if hud_observations["saw_hold_badge"] and hud_observations["saw_partial_text"]:
                    # Confirm click #3 ("Reply" at x=645, y=96) is frozen while voice is held!
                    await asyncio.sleep(0.08)
                    _pump_qt()
                    hud_observations["clicks_while_held"] = [
                        c for c in ptr.calls if c[0] == "click"
                    ]
                    allow_finalize_audio.set()
                    break
            await asyncio.sleep(0.01)

        # Keep pumping Qt while the turn finishes the redirected Round 1 & 2.
        while not turn_task.done():
            _pump_qt()
            await asyncio.sleep(0.01)
        _pump_qt()
        return await turn_task

    try:
        reply = asyncio.run(_run())
        feeder.join(timeout=3.0)
        assert not audio_thread_errors, f"Audio thread failed: {audio_thread_errors}"
        assert reply is not None

        # 1. Verify thread-safe Qt HUD updates during voice hold + partial transcript.
        assert hud_observations["saw_hold_badge"] is True
        assert hud_observations["saw_partial_text"] is True
        assert hud_observations["clicks_while_held"] is not None
        assert len(hud_observations["clicks_while_held"]) == 1  # Only Email A clicked; Reply frozen!

        # 2. Verify physical clicks: Email A (#1 at 190,120) clicked, Reply (#3 at 645,96) NEVER clicked,
        #    and redirected Email B (#2 at 190,180) executed!
        clicks = [(c[1], c[2]) for c in ptr.calls if c[0] == "click"]
        assert (190, 120) in clicks
        assert (645, 96) not in clicks, f"Frozen click #3 ('Reply') leaked through! clicks={clicks}"
        assert (190, 180) in clicks, f"Redirected click #2 ('Email B') did not execute! clicks={clicks}"

        # 3. Verify Round 1 appended to EXISTING messages list without losing Round 0's tool output,
        #    AND injected fresh capture + SoM + [LIVE USER STEERING].
        assert len(client.calls) >= 2
        round1_msgs = client.calls[1]
        tool_msgs = [m for m in round1_msgs if m.get("role") == "tool"]
        assert tool_msgs, "Prior Round 0 tool output was lost on mid-flight steer!"
        assert any(m.get("tool_call_id") == "call_wrong_1" for m in tool_msgs)

        steer_user_msgs = [
            m
            for m in round1_msgs
            if m.get("role") == "user" and LIVE_STEERING_HEADER in _all_text(m)
        ]
        assert len(steer_user_msgs) == 1
        steer_text = _all_text(steer_user_msgs[0])
        assert "hey wrong email, I meant this one" in steer_text
        assert TASK_STATE_HEADER in steer_text
        assert "Wrong target:" in steer_text
        # Fresh SoM-overlaid WebP screenshot attached to steering message
        uris = _image_data_uris(steer_user_msgs[0])
        assert uris and uris[0].startswith("data:image/webp;base64,")
        b64_payload = uris[0].split(",", 1)[1]
        with Image.open(io.BytesIO(base64.b64decode(b64_payload))) as decoded:
            assert decoded.size[0] > 0 and decoded.size[1] > 0
    finally:
        ctrl.stop()
        ctrl.store.close()
        hub.stop()


def test_e2e_live_voice_steering_preempts_stale_llm_stream_and_preserves_prior_tool_outputs(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """When Round 1's LLM stream is in flight, real voiced audio on MicHub -> SteerListener
    pre-empts the stale stream cleanly without cancelling the turn or dropping Round 0's tool output."""
    note_file = tmp_path / "draft.txt"
    note_file.write_text("Quarterly budget draft for Bob", encoding="utf-8")

    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    stt = _StubLocalSTT(
        partial_text="actually send it to Alice",
        final_text="actually open Email B for Alice instead",
    )
    round1_streaming = asyncio.Event()

    scripts = [
        # Round 0: real Tier-0 read_file executed through real ActionExecutor
        [
            {
                "type": "tool_call",
                "id": "call_read_draft",
                "name": "read_file",
                "arguments": {"path": str(note_file)},
            },
            {"type": "done"},
        ],
        # Round 1: stale LLM stream stalls until pre-empted by live voice steering
        [
            {"type": "delta", "content": "Opening Email A for Bob…"},
            {"type": "__wait_for_abort__"},
        ],
        # Round 2: redirected plan after steer pre-emption
        [
            {
                "type": "tool_call",
                "id": "call_email_b",
                "name": "click",
                "arguments": {"element_id": "#2", "label": "Email B (Correct)"},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "Opened Email B for Alice."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedLLMClient(scripts, round_started={1: round1_streaming})
    ctrl, ptr, _w, _u, _c = _build_real_controller(
        qtbot,
        tmp_path,
        client,
        local_stt=stt,
        mic_hub=hub,
    )
    steer_listener = SteerListener(
        hub,
        stt,
        on_voice_hold=ctrl.on_steer_voice_hold,
        on_voice_release=ctrl.on_steer_voice_release,
        on_partial=ctrl._on_steer_partial_from_thread,
        on_steer_text=ctrl._on_steer_text_from_thread,
        min_speech_ms=200,
        silence_ms=320,
        loopback_guard=False,
        async_transcribe=False,
    )
    ctrl._steer_listener = steer_listener
    ctrl._steer_listener_injected = True

    def _speak_steer_from_bg() -> None:
        for _ in range(4):
            hub.feed_pcm16(_silence_pcm16())
        for _ in range(12):  # 384 ms voiced
            hub.feed_pcm16(_tone_pcm16(13000))
            time.sleep(0.004)
        for _ in range(14):  # 448 ms silence -> finalize steer
            hub.feed_pcm16(_silence_pcm16())
            time.sleep(0.004)

    async def _run() -> Any:
        turn_task = asyncio.create_task(ctrl.submit_prompt("Read draft.txt and open the email"))
        ctrl._active_turn_task = turn_task
        await asyncio.wait_for(round1_streaming.wait(), timeout=3.0)
        bg = threading.Thread(target=_speak_steer_from_bg, daemon=True)
        bg.start()
        while not turn_task.done():
            _pump_qt()
            await asyncio.sleep(0.01)
        bg.join(timeout=3.0)
        _pump_qt()
        return await turn_task

    try:
        reply = asyncio.run(_run())
        assert reply is not None
        assert client.abort_count >= 1, "Stale LLM stream was not pre-empted via client.abort()"
        assert len(client.calls) >= 3

        # Verify Round 2 kept Round 0's real read_file tool output AND appended [LIVE USER STEERING]!
        round2_msgs = client.calls[2]
        tool_contents = [
            str(m.get("content") or "")
            for m in round2_msgs
            if m.get("role") == "tool" and m.get("tool_call_id") == "call_read_draft"
        ]
        assert tool_contents and "Quarterly budget draft for Bob" in tool_contents[0]
        assert any(
            m.get("role") == "user"
            and LIVE_STEERING_HEADER in _all_text(m)
            and "actually open Email B for Alice instead" in _all_text(m)
            for m in round2_msgs
        )
        clicks = [(c[1], c[2]) for c in ptr.calls if c[0] == "click"]
        assert (190, 180) in clicks
    finally:
        ctrl.stop()
        ctrl.store.close()
        hub.stop()


def test_e2e_hud_inline_steer_input_redirects_active_work_turn(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """Typing in HudWindow's inline steer bar during an active Work turn routes through
    prompt_submitted -> ImaController._on_hud_prompt_submitted -> steer_active_turn() without
    cancelling the active turn task."""
    round0_streaming = asyncio.Event()
    scripts = [
        [{"type": "delta", "content": "Starting wrong flow…"}, {"type": "__wait_for_abort__"}],
        [
            {
                "type": "tool_call",
                "id": "call_redirect",
                "name": "click",
                "arguments": {"element_id": "#2", "label": "Email B (Correct)"},
            },
            {"type": "done"},
        ],
        [{"type": "delta", "content": "Done with Email B."}, {"type": "done"}],
    ]
    client = _ScriptedLLMClient(scripts, round_started={0: round0_streaming})
    ctrl, ptr, _w, _u, _c = _build_real_controller(qtbot, tmp_path, client)

    async def _run() -> Any:
        turn_task = asyncio.create_task(
            ctrl.submit_prompt("Check the email and draft a reply", capture_screen=True)
        )
        ctrl._active_turn_task = turn_task
        await asyncio.wait_for(round0_streaming.wait(), timeout=3.0)
        _pump_qt()

        # User clicks HUD steer button, types correction, presses Enter.
        assert ctrl.hud.steer_btn.isVisible()
        qtbot.mouseClick(ctrl.hud.steer_btn, Qt.MouseButton.LeftButton)
        assert ctrl.hud.steer_container.isVisible()
        ctrl.hud.steer_input.setText("use Email B instead")
        qtbot.keyClick(ctrl.hud.steer_input, Qt.Key.Key_Return)
        _pump_qt()

        while not turn_task.done():
            _pump_qt()
            await asyncio.sleep(0.01)
        return await turn_task

    try:
        reply = asyncio.run(_run())
        assert reply is not None
        assert client.abort_count >= 1
        assert any(
            m.get("role") == "user"
            and LIVE_STEERING_HEADER in _all_text(m)
            and "use Email B instead" in _all_text(m)
            for m in client.calls[1]
        )
        assert any(c[0] == "click" and (c[1], c[2]) == (190, 180) for c in ptr.calls)
    finally:
        ctrl.stop()
        ctrl.store.close()


def test_e2e_steer_listener_finalize_handoff_has_no_unprotected_gap_before_enqueue(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """Seam race check (ima/audio/steer_listener.py:589-592 <-> ima/main.py:689-705):
    When SteerListener finishes transcribing a valid steering utterance, the mailbox must
    NEVER transiently observe (voice_hold=False, has_pending_steer=False) between
    on_voice_release and on_steer_text — otherwise wait_if_voice_held() can wake up and
    execute the wrong GUI click before the steering correction is enqueued."""
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    stt = _StubLocalSTT(final_text="hey wrong email, I meant this one")
    client = _ScriptedLLMClient([[{"type": "done"}]])
    ctrl, _ptr, _w, _u, _c = _build_real_controller(qtbot, tmp_path, client, local_stt=stt, mic_hub=hub)
    mailbox = ctrl._active_steering_mailbox = SteeringMailbox()
    gap_observed: list[tuple[bool, bool]] = []

    def _spy_voice_release() -> None:
        ctrl.on_steer_voice_release()
        # Snapshot mailbox immediately after on_voice_release returns (before on_steer_text runs):
        # if voice_hold is cleared AND no steer is pending yet, an awaiting click can leak through!
        gap_observed.append((mailbox.is_voice_held(), mailbox.has_pending_steer()))

    steer = SteerListener(
        hub,
        stt,
        on_voice_hold=ctrl.on_steer_voice_hold,
        on_voice_release=_spy_voice_release,
        on_steer_text=ctrl._on_steer_text_from_thread,
        min_speech_ms=200,
        silence_ms=260,
        loopback_guard=False,
        async_transcribe=False,
    )
    try:
        steer.start()
        for _ in range(4):
            hub.feed_pcm16(_silence_pcm16())
        for _ in range(10):
            hub.feed_pcm16(_tone_pcm16(12000))
        assert mailbox.is_voice_held() is True
        for _ in range(12):
            hub.feed_pcm16(_silence_pcm16())
        assert mailbox.has_pending_steer() is True
        assert gap_observed, "Expected on_voice_release to be called"
        # Must NOT have an unprotected (False, False) window when final steer text is being delivered!
        assert (False, False) not in gap_observed, (
            "SEAM BUG: SteerListener._run_finalize called on_voice_release() BEFORE on_steer_text(), "
            "leaving an unprotected (voice_hold=False, has_pending_steer=False) race window!"
        )
    finally:
        steer.stop()
        ctrl.stop()
        ctrl.store.close()
        hub.stop()


# ============================ 2. TAKEOVER MONITOR + HUD + EXECUTOR COEXISTENCE


@pytest.mark.skipif(sys.platform != "win32", reason="Real HWND / is_own_window check requires Windows")
def test_takeover_monitor_hud_exemption_alt_space_and_ledger_recovery(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """Real HudWindow HWND + real input_win32.is_own_window + real TakeoverMonitor wired via
    ImaController:
    - Clicking/moving/typing on IMA's own HUD widget does NOT trip TakeoverMonitor.
    - Pressing Alt+Space on an external app does NOT trip TakeoverMonitor.
    - Clicking on a target app window DOES trip takeover AND preserves _last_task_ledger
      so a follow-up prompt within 60s automatically rehydrates [TASK STATE].
    """
    real_hud = HudWindow(theme=GlassTheme.DARK)
    real_hud.show_work_step("Working…", anchor_center=QPoint(600, 120))
    _pump_qt()
    hud_hwnd = int(real_hud.winId())
    assert hud_hwnd > 0
    assert input_win32.is_own_window(hud_hwnd) is True

    foreign_hwnd = 0x0BADF00D
    assert input_win32.is_own_window(foreign_hwnd) is False

    # Dynamic point/foreground providers so we test real TakeoverMonitor filtering paths
    # with the real input_win32.is_own_window installed by ImaController.__init__.
    active_pt_hwnd = {"hwnd": hud_hwnd}
    active_fg_hwnd = {"hwnd": hud_hwnd}

    takeover_reasons: list[str] = []
    round1_streaming = asyncio.Event()
    scripts = [
        # Turn 1, Round 0: executes a real click so TaskStateLedger has a completed step
        [
            {
                "type": "tool_call",
                "id": "call_step1",
                "name": "click",
                "arguments": {"element_id": "#1", "label": "Email A (Wrong)"},
            },
            {"type": "done"},
        ],
        # Turn 1, Round 1: waits while TakeoverMonitor is armed so we can probe HUD/Alt+Space/target clicks
        [{"type": "__wait_for_abort__"}],
        # Turn 2 (follow-up within 60s): should receive rehydrated [TASK STATE]
        [{"type": "delta", "content": "Got it — switching to Email B."}, {"type": "done"}],
    ]
    client = _ScriptedLLMClient(scripts, round_started={1: round1_streaming})

    # Create TakeoverMonitor without real LL hook install (we exercise real _process_* methods directly)
    monitor: TakeoverMonitor | None = None
    ctrl_holder: dict[str, ImaController] = {}

    def _on_takeover(reason: str) -> None:
        takeover_reasons.append(reason)
        ctrl_holder["ctrl"]._on_takeover_from_thread(reason)

    monitor = TakeoverMonitor(
        on_kill=lambda: ctrl_holder["ctrl"]._on_kill_from_thread(),
        on_takeover=_on_takeover,
        armed=False,
        window_at_point_fn=lambda _x, _y: active_pt_hwnd["hwnd"],
        foreground_hwnd_fn=lambda: active_fg_hwnd["hwnd"],
    )
    # Mark monitor running so _ensure_takeover_armed() arms it without installing global OS hooks in pytest.
    monitor._running = True

    ctrl, _ptr, _w, _u, _c = _build_real_controller(
        qtbot,
        tmp_path,
        client,
        hud=real_hud,
        takeover_monitor=monitor,
        settings_overrides={"agent_takeover_enabled": True},
    )
    ctrl_holder["ctrl"] = ctrl
    # Verify ImaController.__init__ wired the real own-window checker onto TakeoverMonitor!
    assert monitor._is_own_window is input_win32.is_own_window

    async def _run() -> tuple[bool, Any]:
        t1 = asyncio.create_task(
            ctrl.submit_prompt("Check the email and draft a reply", capture_screen=True)
        )
        ctrl._active_turn_task = t1
        await asyncio.wait_for(round1_streaming.wait(), timeout=3.0)
        _pump_qt()

        assert monitor.detector.armed is True

        # 1. Clicking, moving, and typing on IMA's OWN real HudWindow HWND must NOT trip takeover!
        active_pt_hwnd["hwnd"] = hud_hwnd
        active_fg_hwnd["hwnd"] = hud_hwnd
        assert monitor._process_mouse_button(500, 100) is None
        for i in range(6):
            assert monitor._process_mouse_move(500 + i * 10, 100, now=1.0 + i * 0.01) is None
        assert monitor._process_key_event(ord("A"), is_down=True, now=1.1) is None
        assert monitor._process_key_event(ord("A"), is_down=False, now=1.12) is None
        _pump_qt()
        assert not takeover_reasons
        assert not ctrl._turn_cancel_event.is_set()

        # 2. Pressing Alt+Space while a target app has focus must NOT trip takeover!
        active_fg_hwnd["hwnd"] = foreign_hwnd
        assert monitor._process_key_event(VK_LMENU, is_down=True, now=2.0) is None
        assert (
            monitor._process_key_event(VK_SPACE, is_down=True, flags=LLKHF_ALTDOWN, now=2.01)
            is None
        )
        assert (
            monitor._process_key_event(VK_SPACE, is_down=False, flags=LLKHF_ALTDOWN, now=2.02)
            is None
        )
        assert monitor._process_key_event(VK_LMENU, is_down=False, now=2.03) is None
        _pump_qt()
        assert not takeover_reasons
        assert not ctrl._turn_cancel_event.is_set()

        # 3. Real click on the external target app window MUST trip takeover!
        active_pt_hwnd["hwnd"] = foreign_hwnd
        sig = monitor._process_mouse_button(250, 250, now=3.0)
        assert sig == "human_takeover_click"

        # Wait for Qt signal delivery -> _on_takeover_qt -> turn cancellation
        deadline = time.monotonic() + 3.0
        while not t1.done() and time.monotonic() < deadline:
            _pump_qt()
            await asyncio.sleep(0.01)
        _pump_qt()
        t1_cancelled = False
        try:
            res1 = await t1
            t1_cancelled = res1 is None
        except asyncio.CancelledError:
            t1_cancelled = True

        # Verify _last_task_ledger preserved with paused_reason and step 1!
        saved_ledger = ctrl._last_task_ledger
        assert saved_ledger is not None
        assert saved_ledger.paused_reason and "took control" in saved_ledger.paused_reason.lower()
        assert any(e.tool == "click" for e in saved_ledger.entries)
        assert ctrl._last_task_ledger_at is not None

        # 4. Follow-up correction within 60s automatically rehydrates _last_task_ledger!
        res2 = await ctrl.submit_prompt("no I meant the other email", capture_screen=True)
        _pump_qt()
        return t1_cancelled, res2

    try:
        t1_cancelled, res2 = asyncio.run(_run())
        assert t1_cancelled is True  # Turn 1 cancelled by takeover
        assert res2 is not None
        assert takeover_reasons == ["human_takeover_click"]
        # Turn 2 is client.calls[2]; verify rehydrated [TASK STATE] with prior click step & Avoid!
        turn2_msgs = client.calls[2]
        turn2_tail = _all_text(turn2_msgs[-1])
        assert TASK_STATE_HEADER in turn2_tail
        assert "Email A (Wrong)" in turn2_tail
        assert "Wrong target:" in turn2_tail
    finally:
        monitor._running = False
        ctrl.stop()
        ctrl.store.close()


def test_controller_wired_abort_event_aborts_shell_window_browser_and_gui(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ActionExecutor.set_abort_event(turn_cancel) wired by ImaController cleanly aborts
    in-flight shell, window, browser, and GUI calls."""
    import ima.actions.browser_cdp as cdp_mod

    client = _ScriptedLLMClient([[{"type": "done"}]])
    ctrl, ptr, w_box, _u, _c = _build_real_controller(qtbot, tmp_path, client)
    ex = ctrl.executor
    target = w_box["window"]

    def _prop(action: ActionType, payload: Any, *, pid: str) -> ActionProposal:
        raw = json.dumps(payload) if isinstance(payload, dict) else str(payload)
        return ActionProposal(
            id=pid,
            action_type=action,
            tier=PermissionTier.STATE_CHANGING,
            payload=raw,
            label=f"qa {action.value}",
            target_window=target,
            working_dir=str(tmp_path),
            requires_approval=False,
        )

    try:
        # 1. In-flight SHELL command aborted cleanly when turn_cancel fires mid-execution
        shell_cancel = threading.Event()
        ctrl._bind_turn_cancel(shell_cancel)
        assert ex._abort_event is shell_cancel

        def _trip_soon() -> None:
            time.sleep(0.18)
            shell_cancel.set()

        t_abort = threading.Thread(target=_trip_soon, daemon=True)
        t_abort.start()
        t0 = time.monotonic()
        shell_prop = _prop(
            ActionType.RUN_SHELL_COMMAND,
            f'"{sys.executable}" -c "import time; time.sleep(10)"',
            pid="sh1",
        )
        shell_res = ex.execute(shell_prop, approved=True, session_id=ctrl.session_id)
        elapsed = time.monotonic() - t0
        t_abort.join(timeout=1.0)
        assert shell_res.ok is False
        assert shell_res.decision == "killed"
        assert elapsed < 4.0, f"Shell abort took too long ({elapsed:.2f}s)"

        # 2. In-flight WINDOW_CONTROL aborted cleanly (both mid-flight and pre-aborted)
        win_cancel = threading.Event()
        ctrl._bind_turn_cancel(win_cancel)

        def _slow_window_control(*args: Any, **kwargs: Any) -> tuple[bool, str, str | None]:
            win_cancel.set()
            return True, "Maximized", None

        monkeypatch.setattr(desktop_tools_mod, "window_control_action", _slow_window_control)
        win_prop = _prop(ActionType.WINDOW_CONTROL, {"op": "maximize", "hwnd": target.hwnd}, pid="wc1")
        win_res = ex.execute(win_prop, approved=True, session_id=ctrl.session_id)
        assert win_res.ok is False
        assert win_res.decision == "killed"

        # 3. In-flight BROWSER actions (tabs / navigate / act) aborted cleanly
        for b_action, b_payload, fn_name in (
            (ActionType.BROWSER_TABS, {"action": "list"}, "browser_tabs"),
            (ActionType.BROWSER_NAVIGATE, {"url": "https://example.com"}, "browser_navigate"),
            (ActionType.BROWSER_ACT, {"action": "click", "selector_or_id": "#go"}, "browser_act"),
        ):
            b_cancel = threading.Event()
            ctrl._bind_turn_cancel(b_cancel)

            def _mid_abort_cdp(*args: Any, _ev: threading.Event = b_cancel, **kwargs: Any):
                _ev.set()
                return True, "ok", None

            monkeypatch.setattr(cdp_mod, fn_name, _mid_abort_cdp)
            b_res = ex.execute(_prop(b_action, b_payload, pid=f"b_{b_action.value}"), True, ctrl.session_id)
            assert b_res.ok is False
            assert b_res.decision == "killed"

        # 4. GUI calls: pre-aborted click never fires SendInput, and mid-flight type_text/drag aborts cleanly
        gui_cancel = threading.Event()
        ctrl._bind_turn_cancel(gui_cancel)
        gui_cancel.set()
        ptr.calls.clear()
        click_res = ex.execute(
            _prop(ActionType.CLICK, {"x": 200, "y": 200, "target_hwnd": target.hwnd}, pid="g1"),
            True,
            ctrl.session_id,
        )
        assert click_res.ok is False
        assert click_res.decision == "killed"
        assert ptr.calls == []

        # Mid-flight type_text abort
        type_cancel = threading.Event()
        ctrl._bind_turn_cancel(type_cancel)
        ptr._on_type = lambda _txt, ev: type_cancel.set()
        type_res = ex.execute(
            _prop(ActionType.TYPE_TEXT, {"text": "hello", "target_hwnd": target.hwnd}, pid="g2"),
            True,
            ctrl.session_id,
        )
        assert type_res.ok is False
        assert type_res.decision == "killed"

        # Mid-flight drag abort
        drag_cancel = threading.Event()
        ctrl._bind_turn_cancel(drag_cancel)
        ptr._on_drag = lambda _x1, _y1, _x2, _y2, ev: drag_cancel.set()
        drag_res = ex.execute(
            _prop(
                ActionType.DRAG,
                {"x1": 100, "y1": 100, "x2": 300, "y2": 300, "target_hwnd": target.hwnd},
                pid="g3",
            ),
            True,
            ctrl.session_id,
        )
        assert drag_res.ok is False
        assert drag_res.decision == "killed"
    finally:
        ctrl.stop()
        ctrl.store.close()


# ============================================ 3. INTUITIVE VISION PIPELINE E2E


def test_e2e_intuitive_vision_200_elements_som_immutability_cursor_other_windows_and_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real CaptureResult (ScreenCapturer) -> Real UIElementTable (200+ elements, duplicates,
    static text) -> Real som_overlay -> Real ContextBuilder -> Real prompt_helpers -> Real post_action_verify."""
    win_rect = (100, 60, 1280, 800)
    win = WindowInfo(
        hwnd=8801,
        process_name="outlook.exe",
        title="Inbox - Work Mail",
        rect=(100, 60, 1380, 860),
    )

    # Construct 220 raw elements: 40 static text labels + 180 interactive controls including
    # duplicate "Reply" and "Open" labels at distinct coordinates.
    raw_items: list[tuple[Any, ...]] = []
    for i in range(40):
        raw_items.append(("Text", f"Status Label {i}", (120, 80 + i * 16, 180, 14), True, False, True))
    for i in range(170):
        raw_items.append(
            ("TabItem", f"Tab {i}", (110 + (i % 16) * 75, 70 + (i // 16) * 26, 70, 22), False, False, True)
        )
    # Duplicate "Reply" and "Open" controls in main viewport
    raw_items.extend(
        [
            ("Button", "Reply", (300, 320, 80, 32), False, False, True),
            ("Button", "Reply", (300, 480, 80, 32), False, False, True),
            ("Button", "Reply", (300, 640, 80, 32), False, False, True),
            ("Button", "Open", (420, 320, 80, 32), False, False, True),
            ("Button", "Open", (420, 480, 80, 32), False, False, True),
            ("Button", "Archive", (540, 320, 80, 32), False, False, True),
            ("Edit", "Search Mail", (260, 140, 420, 32), False, True, True),
            ("Button", "Forward", (660, 480, 80, 32), False, False, True),
            ("Button", "Mark Read", (780, 480, 90, 32), False, False, True),
            ("Button", "Flag", (900, 480, 70, 32), False, False, True),
        ]
    )
    table = build_element_table(raw_items, window_rect=win_rect)
    assert len(table) == 210  # 180 interactive + 30 capped static
    assert sum(1 for el in table.elements if el.is_static) == MAX_STATIC_TEXT_ELEMENTS
    assert sum(1 for el in table.elements if not el.is_static) == 180

    # Place cursor directly over the second "Reply" button at (300, 480, 80, 32)
    cursor_xy = (335, 495)
    other_wins = [
        WindowInfo(hwnd=8801, process_name="outlook.exe", title="Inbox - Work Mail", rect=(100, 60, 1380, 860)),
        WindowInfo(hwnd=8802, process_name="code.exe", title="main.py - IMA", rect=(0, 0, 900, 700)),
        WindowInfo(hwnd=8803, process_name="1password.exe", title="1Password Vault", rect=(0, 0, 500, 500)),
        WindowInfo(hwnd=8804, process_name="chrome.exe", title="Bank - InPrivate", rect=(0, 0, 800, 600)),
        WindowInfo(hwnd=8805, process_name="notepad.exe", title="meeting_notes.txt", rect=(0, 0, 600, 400)),
    ]

    settings_on = _make_settings(tmp_path / "on", som_overlay_enabled=True)
    settings_on.ensure_data_dirs()
    privacy = PrivacyGuard(settings_on)
    base_img = Image.new("RGB", (1280, 800), color=(240, 242, 246))

    monkeypatch.setattr(capture_mod, "get_foreground_window", lambda: win)
    monkeypatch.setattr(capture_mod, "extract_ui_elements", lambda _hwnd, **_kw: table)
    capturer = ScreenCapturer(
        settings_on,
        privacy,
        grab_fn=lambda _rect: base_img.copy(),
        other_windows_provider=lambda **_kw: other_wins,
        cursor_pos_provider=lambda: cursor_xy,
        max_edge=1280,
    )
    cap = capturer.capture_foreground(save=False, extract_ui=True)

    # Verify ScreenCapturer populated cursor awareness, privacy-filtered other_windows, monotonic clock
    assert cap.cursor_pos == cursor_xy
    assert "[Button] Reply" in cap.cursor_element_summary
    assert cap.captured_at_monotonic > 0.0
    assert any("code.exe" in w for w in cap.other_windows)
    assert any("notepad.exe" in w for w in cap.other_windows)
    assert not any("1password" in w.lower() for w in cap.other_windows)
    assert not any("inprivate" in w.lower() for w in cap.other_windows)

    orig_native_bytes = cap.native_image.tobytes()
    orig_image_bytes = bytes(cap.image_bytes)

    store = MemoryStore(settings_on.db_path)
    try:
        sid = store.create_session("vision-qa")
        builder_on = ContextBuilder(store, settings_on)
        msgs_on = builder_on.build_messages(
            sid,
            "Click Reply or Open on the second email",
            cap,
            assistant_mode="work",
        )
        user_txt = _all_text(msgs_on[-1])
        assert "[rect=100,60,1280x800]" in user_txt
        assert "Cursor: (335,495)" in user_txt
        assert "over #" in user_txt and "Reply" in user_txt
        assert "Other windows:" in user_txt and "code.exe: main.py - IMA" in user_txt
        assert "1password" not in user_txt.lower()

        # Verify prompt_hint promoted duplicate "Reply" & "Open" buttons with distinct @(x,y) coords
        reply_lines = [ln for ln in user_txt.splitlines() if ln.startswith("#") and "[Button] Reply" in ln]
        open_lines = [ln for ln in user_txt.splitlines() if ln.startswith("#") and "[Button] Open" in ln]
        assert len(reply_lines) == 3, f"Expected all 3 Reply buttons promoted, got: {reply_lines}"
        assert len(open_lines) == 2, f"Expected both Open buttons promoted, got: {open_lines}"
        reply_coords = {ln.split("@(", 1)[1] for ln in reply_lines if "@(" in ln}
        assert len(reply_coords) == 3, f"Duplicate Reply labels must carry distinct @(x,y) coords: {reply_lines}"

        # Respect MAX_PROMPT_ELEMENTS cap (<=140 lines in UI controls section)
        ui_lines = [ln for ln in user_txt.splitlines() if ln.startswith("#")]
        assert len(ui_lines) <= MAX_PROMPT_ELEMENTS

        # Valid WebP with SoM badges drawn, WITHOUT mutating capture.native_image or capture.image_bytes
        uris_on = _image_data_uris(msgs_on[-1])
        assert len(uris_on) == 1 and uris_on[0].startswith("data:image/webp;base64,")
        som_bytes = base64.b64decode(uris_on[0].split(",", 1)[1])
        assert som_bytes[:4] == b"RIFF"
        assert som_bytes != orig_image_bytes
        with Image.open(io.BytesIO(som_bytes)) as som_img:
            assert som_img.size == (1280, 800)
            assert som_img.convert("RGB").tobytes() != orig_native_bytes
        assert cap.native_image.tobytes() == orig_native_bytes
        assert cap.image_bytes == orig_image_bytes

        # som_overlay_enabled=False sends unmodified raw capture bytes
        settings_off = _make_settings(tmp_path / "off", som_overlay_enabled=False)
        builder_off = ContextBuilder(store, settings_off)
        msgs_off = builder_off.build_messages(
            sid,
            "Click Reply on the second email",
            cap,
            assistant_mode="work",
        )
        uris_off = _image_data_uris(msgs_off[-1])
        assert len(uris_off) == 1
        raw_sent = base64.b64decode(uris_off[0].split(",", 1)[1])
        assert raw_sent == orig_image_bytes

        # prompt_helpers + post_action_verify end-to-end integration
        msg_vis = _format_capture_user_message(cap, "Clicked Reply", prompt_hint="Reply")
        vis_txt = _all_text(msg_vis)
        assert "Cursor: (335,495)" in vis_txt
        assert "@(" in vis_txt
        assert base64.b64decode(_image_data_uris(msg_vis)[0].split(",", 1)[1]) != orig_image_bytes
        assert cap.native_image.tobytes() == orig_native_bytes
        assert cap.image_bytes == orig_image_bytes

        msg_txt = _format_capture_text_only_message(cap, "Clicked Reply", prompt_hint="Reply")
        assert "@(" in _all_text(msg_txt)

        # Post-action verification emits compact [OBSERVATION]
        prop = ActionProposal(
            id="p_click",
            action_type=ActionType.CLICK,
            tier=PermissionTier.LOW_IMPACT,
            payload=json.dumps({"x": 340, "y": 496, "element_name": "Reply"}),
            label="Click Reply",
            target_window=win,
            requires_approval=False,
        )
        ver = verify_post_gui_action(
            exec_prop=prop,
            exec_data={"x": 340, "y": 496, "element_name": "Reply", "element_role": "Button"},
            out_txt='Clicked "Reply"',
            prev_cap=cap,
            new_cap=cap,
            prev_ui_table=table,
            last_ui_hwnd=win.hwnd,
            pixel_changed=True,
            global_mad=4.2,
            has_prior_screen=True,
        )
        assert "[OBSERVATION]" in ver.observation
        assert ver.followup_message is not None
    finally:
        store.close()


def test_e2e_hybrid_canvas_ocr_triggers_on_sparse_coverage_and_in_guide_mode(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hybrid canvas window with 10 top toolbar buttons (<20% viewport coverage):
    1. supplement_ocr_if_sparse() triggers despite 10 >= 8 UIA controls.
    2. Guide Mode (AssistantMode.BUDDY + guide_overlay_enabled=True) automatically invokes
       hybrid OCR supplementation inside ImaController.submit_prompt() and sends #N [OCR]
       controls to the VLM."""
    win_rect = (0, 0, 1200, 800)
    win = WindowInfo(hwnd=9101, process_name="figma.exe", title="Design Canvas", rect=(0, 0, 1200, 800))

    # 10 top toolbar buttons: 10 * (90 * 32) = 28,800 px^2 out of 960,000 px^2 = 3.0% (<20% <50%)
    toolbar = UIElementTable(
        [
            UIElement(
                id=f"#{i + 1}",
                role="Button",
                name=f"Tool {i + 1}",
                rect=(10 + i * 95, 8, 90, 32),
                compact_rect=(round((10 + i * 95) * 1000 / 1200), 10, 75, 40),
            )
            for i in range(10)
        ],
        source="uia",
        window_rect=win_rect,
    )
    coverage = compute_uia_viewport_coverage(toolbar, win_rect)
    assert coverage < 0.20, f"Expected <20% coverage, got {coverage:.3f}"

    ocr_spans = [
        {"text": "Export PNG", "rect": (520, 420, 130, 32)},
        {"text": "Checkout Frame", "rect": (460, 560, 180, 34)},
    ]
    monkeypatch.setattr(pav_mod, "ocr_image_spans", lambda _img_bytes: list(ocr_spans))

    # Direct supplement_ocr_if_sparse verification
    cap_direct = CaptureResult(
        window=win,
        image_bytes=_png_bytes((1200, 800)),
        mime_type="image/png",
        width=1200,
        height=800,
        window_rect=win_rect,
        ui_elements=toolbar,
    )
    added = supplement_ocr_if_sparse(cap_direct)
    assert added == 2
    assert "ocr" in cap_direct.ui_elements.source
    assert any(el.role == "OCR" and el.name == "Export PNG" for el in cap_direct.ui_elements)

    # Guide Mode end-to-end inside ImaController.submit_prompt()
    cap_guide = CaptureResult(
        window=win,
        image_bytes=_png_bytes((1200, 800)),
        mime_type="image/png",
        width=1200,
        height=800,
        window_rect=win_rect,
        ui_elements=toolbar,
    )
    client = _ScriptedLLMClient(
        [
            [{"type": "delta", "content": "The Export PNG control is highlighted in the center."}, {"type": "done"}]
        ]
    )
    ctrl, _ptr, _w, _u, _c = _build_real_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"assistant_mode": "buddy", "guide_overlay_enabled": True},
    )
    try:
        reply = asyncio.run(
            ctrl.submit_prompt(
                "Where is the Export PNG button on this canvas?",
                capture=cap_guide,
                capture_screen=False,
            )
        )
        assert reply is not None
        assert len(client.calls) == 1
        sent_user_txt = _all_text(client.calls[0][-1])
        assert "[OCR] Export PNG" in sent_user_txt
        assert "[OCR] Checkout Frame" in sent_user_txt
        assert "ocr" in cap_guide.ui_elements.source
    finally:
        ctrl.stop()
        ctrl.store.close()


def test_e2e_read_screen_text_policy_tiers_and_tool_dispatch_redaction(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1. ActionPolicy auto-allows READ_SCREEN_TEXT in Strict, Balanced, and Turbo tiers, and blocks
       under Privacy Shield / blocked apps.
    2. tool_dispatch executes read_screen_text end-to-end through execute_read_screen_text()
       with secret redaction."""
    settings = _make_settings(tmp_path / "policy")
    normal_win = WindowInfo(hwnd=333, process_name="notepad.exe", title="report.txt", rect=(0, 0, 800, 600))
    blocked_win = WindowInfo(hwnd=334, process_name="1password.exe", title="1Password", rect=(0, 0, 800, 600))

    for tier_name in ("strict", "balanced", "turbo"):
        guard = PrivacyGuard(settings)
        pol = ActionPolicy(settings, privacy_guard=guard, security_tier=tier_name)
        prop_ok = ActionProposal(
            id=f"rst_{tier_name}",
            action_type=ActionType.READ_SCREEN_TEXT,
            tier=PermissionTier.READ_ONLY,
            payload="{}",
            label="Read screen text",
            target_window=normal_win,
            requires_approval=True,  # model-supplied flag MUST NOT be trusted
        )
        dec = pol.evaluate(prop_ok)
        assert dec.allowed is True, f"read_screen_text should be allowed in {tier_name}"
        assert dec.requires_approval is False, f"read_screen_text should be auto-allowed in {tier_name}"
        assert dec.tier == PermissionTier.READ_ONLY

        # Blocked app
        dec_app = pol.evaluate(prop_ok.model_copy(update={"target_window": blocked_win}))
        assert dec_app.allowed is False and dec_app.tier == PermissionTier.HARD_BLOCKED

        # Manual Privacy Shield
        guard.set_manual_shield(True)
        dec_shield = pol.evaluate(prop_ok)
        assert dec_shield.allowed is False and dec_shield.tier == PermissionTier.HARD_BLOCKED

    # Direct execute_read_screen_text privacy & secret redaction check
    secret_tok = "sk-proj-LiveSecretToken9876543210abcdef"
    monkeypatch.setattr(
        capture_mod,
        "ocr_image_bytes",
        lambda _b: f"Invoice #402\nAPI Key: {secret_tok}\nTotal: $128.00",
    )
    guard_block = PrivacyGuard(settings)
    guard_block.set_manual_shield(True)
    cap_normal = CaptureResult(
        window=normal_win,
        image_bytes=_png_bytes((640, 480)),
        mime_type="image/png",
        width=640,
        height=480,
    )
    blocked_res = execute_read_screen_text(cap_normal, privacy_guard=guard_block)
    assert blocked_res["ok"] is False and "Privacy Shield" in str(blocked_res["error"])

    # End-to-end tool_dispatch execution inside real ImaController
    scripts = [
        [
            {
                "type": "tool_call",
                "id": "call_rst_1",
                "name": "read_screen_text",
                "arguments": {"max_chars": 2000},
            },
            {"type": "done"},
        ],
        [
            {"type": "delta", "content": "The invoice total is $128.00."},
            {"type": "done"},
        ],
    ]
    client = _ScriptedLLMClient(scripts)
    ctrl, _ptr, _w, _u, _c = _build_real_controller(
        qtbot,
        tmp_path / "ctrl",
        client,
        settings_overrides={"security_tier": "strict"},
    )
    try:
        reply = asyncio.run(
            ctrl.submit_prompt(
                "Read the invoice total on screen",
                capture=cap_normal,
                capture_screen=False,
            )
        )
        assert reply is not None
        assert len(client.calls) == 2
        tool_msgs = [m for m in client.calls[1] if m.get("role") == "tool" and m.get("tool_call_id") == "call_rst_1"]
        assert len(tool_msgs) == 1
        tool_out = str(tool_msgs[0].get("content") or "")
        assert "Invoice #402" in tool_out
        assert "$128.00" in tool_out
        assert secret_tok not in tool_out, f"Secret token leaked unredacted in read_screen_text: {tool_out}"
    finally:
        ctrl.stop()
        ctrl.store.close()


def test_e2e_read_screen_text_tool_dispatch_enforces_controller_privacy_shield_and_policy(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-seam security check: when controller.privacy_guard has manual_shield=True or a
    custom privacy_blocked_apps entry, tool_dispatch MUST enforce controller.policy &
    controller.privacy_guard on read_screen_text instead of falling back to default PrivacyGuard."""
    monkeypatch.setattr(
        capture_mod,
        "ocr_image_bytes",
        lambda _b: "CONFIDENTIAL SALARY TABLE $999,000",
    )
    custom_win = WindowInfo(
        hwnd=9901,
        process_name="payroll_app.exe",
        title="Executive Payroll",
        rect=(0, 0, 800, 600),
    )
    cap_custom = CaptureResult(
        window=custom_win,
        image_bytes=_png_bytes((640, 480)),
        mime_type="image/png",
        width=640,
        height=480,
    )
    scripts = [
        [
            {
                "type": "tool_call",
                "id": "call_rst_priv",
                "name": "read_screen_text",
                "arguments": {"max_chars": 2000},
            },
            {"type": "done"},
        ],
        [{"type": "delta", "content": "Blocked by privacy shield."}, {"type": "done"}],
    ]
    client = _ScriptedLLMClient(scripts)
    ctrl, _ptr, _w, _u, _c = _build_real_controller(
        qtbot,
        tmp_path,
        client,
        settings_overrides={"privacy_blocked_processes": ["payroll_app.exe"]},
    )
    try:
        # Case A: custom privacy_blocked_apps on controller.privacy_guard MUST block read_screen_text!
        asyncio.run(
            ctrl.submit_prompt(
                "Read the screen text",
                capture=cap_custom,
                capture_screen=False,
            )
        )
        assert len(client.calls) >= 2
        tool_msgs = [
            m for m in client.calls[1] if m.get("role") == "tool" and m.get("tool_call_id") == "call_rst_priv"
        ]
        assert len(tool_msgs) == 1
        tool_out = str(tool_msgs[0].get("content") or "")
        assert "CONFIDENTIAL SALARY TABLE" not in tool_out, (
            f"SEAM BUG: tool_dispatch bypassed controller.policy/privacy_guard for read_screen_text! "
            f"Leaked: {tool_out!r}"
        )

        # Case B: manual Privacy Shield enabled on controller.privacy_guard MUST block read_screen_text!
        ctrl.privacy_guard.set_manual_shield(True)
        normal_cap = CaptureResult(
            window=WindowInfo(hwnd=9902, process_name="notepad.exe", title="notes.txt", rect=(0, 0, 800, 600)),
            image_bytes=_png_bytes((640, 480)),
            mime_type="image/png",
            width=640,
            height=480,
        )
        client._idx = 0
        client.calls.clear()
        asyncio.run(
            ctrl.submit_prompt(
                "Read the screen text",
                capture=normal_cap,
                capture_screen=False,
            )
        )
        shield_msgs = [
            m for m in client.calls[1] if m.get("role") == "tool" and m.get("tool_call_id") == "call_rst_priv"
        ]
        assert len(shield_msgs) == 1
        assert "CONFIDENTIAL SALARY TABLE" not in str(shield_msgs[0].get("content") or "")
    finally:
        ctrl.stop()
        ctrl.store.close()


# ============================ 4. SHARED MIC HUB CONCURRENT CONSUMERS


def test_shared_mic_hub_wake_word_recorder_and_steer_listener_without_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WakeWordListener + AudioRecorder + SteerListener all share ONE MicHub simultaneously
    with at most ONE PortAudio InputStream opened and zero contention."""
    stream_opens: list[dict[str, Any]] = []

    class _FakeInputStream:
        def __init__(self, **kwargs: Any) -> None:
            stream_opens.append(dict(kwargs))
            self.started = False
            self.closed = False

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.started = False

        def close(self) -> None:
            self.closed = True

        def __enter__(self) -> "_FakeInputStream":
            self.start()
            return self

        def __exit__(self, *_exc: Any) -> None:
            self.close()

    fake_sd = types.SimpleNamespace(InputStream=_FakeInputStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    # Stub openWakeWord model so WakeWordListener activates its real MicHub consumer thread
    model_dir = tmp_path / "data" / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "hey_ima.onnx").write_bytes(b"fake-onnx")

    class _FakeOwwModel:
        def __init__(self, **_kwargs: Any) -> None:
            self.frames_seen = 0

        def predict(self, frame: np.ndarray) -> dict[str, float]:
            self.frames_seen += 1
            peak = int(np.max(np.abs(frame))) if frame.size else 0
            # Trigger wake word only on high-amplitude (>=22000) wake burst
            return {"hey_ima": 0.95 if peak >= 22000 else 0.02}

    fake_oww = types.SimpleNamespace(model=types.SimpleNamespace(Model=_FakeOwwModel))
    monkeypatch.setattr(wake_mod, "_load_sherpa_onnx", lambda: None)
    monkeypatch.setattr(wake_mod, "_load_openwakeword", lambda: fake_oww)

    settings = _make_settings(tmp_path, wake_word_enabled=True, wake_phrase="hey_ima")
    hub = MicHub(sample_rate=SR, blocksize=BLOCK)
    assert hub.start() is True
    assert len(stream_opens) == 1

    wake_events: list[str] = []
    wake_hit = threading.Event()

    def _on_wake(src: str) -> None:
        wake_events.append(src)
        wake_hit.set()

    wake = WakeWordListener(
        _on_wake,
        settings,
        hotkey_backend=_NoopHotkey(),
        mic_hub=hub,
        cooldown_s=0.1,
    )
    recorder = AudioRecorder(
        sample_rate=SR,
        frame_ms=30,
        silence_ms=240,
        no_speech_timeout_s=3.0,
        min_speech_ms=90,
        mic_hub=hub,
        shared_ring=hub.shared_ring,
    )
    stt = _StubLocalSTT(final_text="scroll down a little")
    steer_holds: list[str] = []
    steer_texts: list[str] = []
    steer_done = threading.Event()

    steer = SteerListener(
        hub,
        stt,
        on_voice_hold=lambda: steer_holds.append("hold"),
        on_voice_release=lambda: steer_holds.append("release"),
        on_steer_text=lambda txt: (steer_texts.append(txt), steer_done.set()),
        min_speech_ms=200,
        silence_ms=280,
        loopback_guard=False,
        async_transcribe=False,
    )

    try:
        wake.start()
        steer.start()
        steer.set_muted(True)  # muted while idle/listening for wake word
        assert wake.wake_word_active is True
        assert steer.is_active is True
        assert len(stream_opens) == 1, f"Expected single PortAudio stream, saw {len(stream_opens)}"

        # 1. Wake burst triggers WakeWordListener via MicHub (OWW needs >=1280 samples = 3x512 chunks)
        for _ in range(4):
            hub.feed_pcm16(_tone_pcm16(26000, samples=BLOCK))
        assert wake_hit.wait(timeout=2.0), "WakeWordListener did not fire via shared MicHub"
        assert wake_events == ["wake_word"]
        assert steer_holds == []  # muted SteerListener stayed quiet

        # 2. Pause wake listener, hand pre-roll to AudioRecorder on the SAME MicHub (still 1 stream!)
        wake.pause()
        pre_roll = wake.get_pre_roll_pcm16(clear=True)
        assert pre_roll.size > 0

        rec_result: dict[str, bytes] = {}
        rec_cancel = threading.Event()

        def _run_rec() -> None:
            rec_result["wav"] = recorder.record_until_silence(
                max_seconds=3.0,
                cancel_event=rec_cancel,
                pre_roll_pcm16=pre_roll,
            )

        rec_thread = threading.Thread(target=_run_rec, daemon=True)
        rec_thread.start()
        time.sleep(0.05)  # allow recorder to subscribe to MicHub
        # Feed command speech + trailing silence into the SAME MicHub
        for _ in range(10):
            hub.feed_pcm16(_tone_pcm16(10000, samples=BLOCK))
            time.sleep(0.005)
        for _ in range(16):
            hub.feed_pcm16(_silence_pcm16(samples=BLOCK))
            time.sleep(0.005)
        rec_thread.join(timeout=3.0)
        assert not rec_thread.is_alive(), "AudioRecorder hung on shared MicHub"
        wav_bytes = rec_result.get("wav", b"")
        assert wav_bytes[:4] == b"RIFF"
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            assert wf.getframerate() == SR
            assert wf.getnchannels() == 1
            assert wf.getnframes() > 0

        # 3. Resume wake listener AND unmute SteerListener simultaneously on the SAME MicHub!
        wake.resume()
        steer.set_muted(False)
        assert wake.wake_word_active is True
        assert steer.is_active is True

        # Feed moderate-amplitude speech (triggers SteerListener, below wake threshold) + silence
        for _ in range(4):
            hub.feed_pcm16(_silence_pcm16(samples=BLOCK))
        for _ in range(10):  # 320 ms voiced
            hub.feed_pcm16(_tone_pcm16(11000, samples=BLOCK))
            time.sleep(0.004)
        for _ in range(12):  # 384 ms silence -> endpoints steer utterance
            hub.feed_pcm16(_silence_pcm16(samples=BLOCK))
            time.sleep(0.004)

        assert steer_done.wait(timeout=2.0), "SteerListener did not emit steering text on shared MicHub"
        assert steer_texts == ["scroll down a little"]
        assert "hold" in steer_holds and "release" in steer_holds

        # Crucial contention check: STILL only ONE PortAudio stream opened across all 3 consumers!
        assert len(stream_opens) == 1
    finally:
        steer.stop()
        wake.stop()
        hub.stop()
