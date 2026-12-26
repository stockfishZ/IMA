"""End-to-end controller integration tests for ImaController (ima/main.py)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.kill_switch import KillSwitch
from ima.actions.policy import ActionPolicy
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient
from ima.client.session_monitor import SessionMonitor
from ima.config import ImaSettings, load_settings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import (
    ActionProposal,
    ActionType,
    GlassTheme,
    ImaState,
    MascotExpression,
    PermissionTier,
    WindowInfo,
)
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


# --------------------------------------------------------------------- fakes


class FakeClipboard:
    def __init__(self, initial: str = "prior-user-clipboard") -> None:
        self.text: str | None = initial
        self.history: list[str | None] = [initial]

    def snapshot(self) -> str | None:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text
        self.history.append(text)

    def restore(self, snap: str | None) -> None:
        self.text = snap
        self.history.append(snap)


class FakeKeyboard:
    def __init__(self) -> None:
        self.ctrl_v_count = 0

    def send_ctrl_v(self) -> None:
        self.ctrl_v_count += 1


class FakeTTSBackend:
    name = "fake-tts"

    def __init__(self, hold_seconds: float = 0.0) -> None:
        self.spoken: list[str] = []
        self.stop_calls = 0
        self.hold_seconds = hold_seconds
        self.started_event = threading.Event()
        self.interrupted = False

    def speak(self, text: str, stop_event: threading.Event) -> None:
        self.spoken.append(text)
        self.started_event.set()
        if self.hold_seconds > 0:
            if stop_event.wait(self.hold_seconds):
                self.interrupted = True

    def stop(self) -> None:
        self.stop_calls += 1


class NoopHotkeyBackend:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class FakeRecorder(AudioRecorder):
    def __init__(self, wav_bytes: bytes | None = None, error: str | None = None) -> None:
        super().__init__(sample_rate=16000)
        self._wav = wav_bytes if wav_bytes is not None else pcm16_to_wav(b"\x01\x02" * 400, 16000)
        self._error = error
        self.calls = 0

    def record_until_silence(
        self,
        max_seconds: float = 12.0,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        self.calls += 1
        self.last_error = self._error
        if cancel_event is not None and cancel_event.is_set():
            return b""
        return self._wav


# ------------------------------------------------------------------- helpers


def _make_settings(tmp_path: Path, *, gateway_url: str = "https://colab.example.com", token: str = "tok-256") -> ImaSettings:
    data_dir = tmp_path / "data"
    return ImaSettings(
        project_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "ima.db",
        screenshots_dir=data_dir / "screenshots",
        audit_jsonl_path=data_dir / "logs" / "audit.jsonl",
        gateway_url=gateway_url,
        gateway_token=token,
        wake_word_enabled=False,
        tts_enabled=True,
        allowed_project_roots=[str(tmp_path)],
    )


def _ltspice_window() -> WindowInfo:
    return WindowInfo(
        hwnd=4242,
        process_name="XVIIx64.exe",
        title="RC_Filter.asc",
        rect=(40, 40, 680, 520),
    )


def _sse_payload(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _audit_rows(store: MemoryStore) -> list[dict[str, Any]]:
    rows = store.conn.execute("SELECT * FROM audit_log ORDER BY rowid ASC").fetchall()
    return [dict(r) for r in rows]


def _audit_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _build_controller(
    qtbot,
    tmp_path: Path,
    *,
    window: WindowInfo | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    recorder: FakeRecorder | None = None,
    tts_backend: FakeTTSBackend | None = None,
    verify_fg_window: WindowInfo | None = None,
    gateway_url: str = "https://colab.example.com",
    token: str = "tok-256",
) -> tuple[ImaController, FakeClipboard, FakeKeyboard, FakeTTSBackend]:
    settings = _make_settings(tmp_path, gateway_url=gateway_url, token=token)
    settings.ensure_data_dirs()

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    policy = ActionPolicy(settings)
    privacy = PrivacyGuard(settings)

    target_win = window or _ltspice_window()
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: target_win,
        grab_fn=lambda rect: Image.new("RGB", (320, 240), color=(24, 18, 52)),
    )

    clipboard = FakeClipboard()
    keyboard = FakeKeyboard()
    fg_window = verify_fg_window or target_win
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _target: fg_window,
        clipboard=clipboard,
        keyboard=keyboard,
        sleep_fn=lambda _sec: None,
        is_elevated_fn=lambda: False,
    )

    gw_client = (
        GatewayClient(settings, transport=transport)
        if gateway_url and token
        else None
    )

    backend = tts_backend or FakeTTSBackend()
    tts = LocalTTS(enabled=True, backends=[backend])
    rec = recorder or FakeRecorder()
    wake = WakeWordListener(lambda _src: None, settings, hotkey_backend=NoopHotkeyBackend())

    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=gw_client,
        recorder=rec,
        tts=tts,
        wake_word=wake,
    )
    # Bind controller's real wake callback into our no-op hotkey wake listener
    controller.wake_word._on_wake = controller._on_wake_from_thread

    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    return controller, clipboard, keyboard, backend


# --------------------------------------------------------------------- tests


async def test_e2e_ltspice_qa_dual_channel_and_safety_approve_cancel(qtbot, tmp_path: Path) -> None:
    """Full flow: LTspice voice Q&A -> Dual-channel speech -> Safety Sheet approve & cancel."""
    seen_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request.url.path)
        if request.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "What happens if I bump R2 to 47k?", "duration_ms": 140})
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            assert any(
                isinstance(m.get("content"), list)
                and any(p.get("type") == "image_url" for p in m["content"])
                for m in body["messages"]
            )
            sse = _sse_payload(
                [
                    {"choices": [{"delta": {"content": "Bumping R2 to **47k** drops the cutoff "}}]},
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "from **159 Hz** → **33.9 Hz**.\n\n```spice\n.param R2=47k\n```"
                                }
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_paste_1",
                                            "function": {
                                                "name": "paste_to_active_window",
                                                "arguments": json.dumps(
                                                    {"payload": ".param R2=47k", "label": "Paste into LTspice"}
                                                ),
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                ]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    controller, clipboard, keyboard, tts_backend = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.handle_voice_turn(source="wake_word")
        assert reply is not None
        assert seen_requests == ["/v1/audio/transcriptions", "/v1/chat/completions"]

        # Dual-channel speech: full markdown & snippet in HUD, clean prose only in TTS
        assert "33.9 Hz" in controller.hud.answer_label.text()
        assert controller.hud.snippet_label.text() == ".param R2=47k"
        assert controller.hud.action_btn.text() == "Paste into LTspice"
        assert ".param" not in reply.spoken_text
        assert "```" not in reply.spoken_text
        assert "159 Hz to 33.9 Hz" in reply.spoken_text

        if controller._tts_task is not None:
            await controller._tts_task
        assert tts_backend.spoken == [reply.spoken_text]

        # Capture logged auto_read in SQLite + JSONL
        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "auto_read" and r["target_app"] == "XVIIx64.exe" for r in rows)

        # Clicking CTA opens Safety Sheet (SAFETY_GATE / worried)
        assert reply.proposal is not None
        qtbot.mouseClick(controller.hud.action_btn, Qt.MouseButton.LeftButton)
        assert controller.safety_sheet.isVisible()
        assert controller.orb.state == ImaState.SAFETY_GATE
        assert controller.orb.expression == MascotExpression.WORRIED

        # Approve via Enter -> executes paste off-thread with HWND verify & restores prior clipboard
        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Return)
        assert not controller.safety_sheet.isVisible()
        for _ in range(200):
            if keyboard.ctrl_v_count == 1 and controller.orb.expression == MascotExpression.WINK:
                break
            await asyncio.sleep(0.01)
        assert keyboard.ctrl_v_count == 1
        assert ".param R2=47k" in clipboard.history
        assert clipboard.text == "prior-user-clipboard"
        assert controller.orb.expression == MascotExpression.WINK

        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "approved" and r["action_type"] == "paste_to_active_window" for r in rows)
        jsonl_entries = _audit_jsonl(controller.settings.audit_jsonl_path)
        assert any(e["decision"] == "approved" for e in jsonl_entries)

        # Second action request -> Cancel via Esc -> NOT executed, logs cancelled
        qtbot.mouseClick(controller.hud.action_btn, Qt.MouseButton.LeftButton)
        assert controller.safety_sheet.isVisible()
        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Escape)
        assert not controller.safety_sheet.isVisible()
        assert keyboard.ctrl_v_count == 1  # unchanged

        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "cancelled" and r["action_type"] == "paste_to_active_window" for r in rows)
    finally:
        await controller.aclose()


async def test_tier3_blocked_proposal_never_opens_safety_sheet(qtbot, tmp_path: Path) -> None:
    """Tier-3 hard-blocked proposal is refused immediately, never opens SafetySheet, logs blocked_policy."""
    controller, _clip, keyboard, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    try:
        malicious = ActionProposal(
            id="tier3-1",
            action_type=ActionType.RUN_SHELL_COMMAND,
            tier=PermissionTier.LOW_IMPACT,  # model attempts to downgrade tier; policy ignores it
            payload=r"Remove-Item -Recurse -Force C:\Windows\System32",
            label="Clean disk",
            working_dir=str(tmp_path),
            requires_approval=False,
        )

        controller.hud.action_requested.emit(malicious)

        assert not controller.safety_sheet.isVisible()
        assert controller.safety_sheet.current_proposal is None
        assert controller.orb.state == ImaState.BLOCKED
        assert "Blocked by local safety policy" in controller.hud.answer_label.text()
        assert keyboard.ctrl_v_count == 0

        rows = _audit_rows(controller.store)
        blocked = [r for r in rows if r["decision"] == "blocked_policy"]
        assert len(blocked) == 1
        assert blocked[0]["tier"] == int(PermissionTier.HARD_BLOCKED)
        assert any(e["decision"] == "blocked_policy" for e in _audit_jsonl(controller.settings.audit_jsonl_path))
    finally:
        await controller.aclose()


async def test_privacy_blackout_aborts_before_network_and_sets_blocked_worried(qtbot, tmp_path: Path) -> None:
    """PrivacyBlockedError halts capture before recording or any network call, setting BLOCKED/worried."""
    network_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        return httpx.Response(200)

    blocked_window = WindowInfo(
        hwnd=9001,
        process_name="Bitwarden.exe",
        title="Bitwarden Vault",
        rect=(0, 0, 800, 600),
    )
    recorder = FakeRecorder()
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        window=blocked_window,
        transport=httpx.MockTransport(handler),
        recorder=recorder,
    )
    try:
        result = await controller.handle_voice_turn(source="hotkey")

        assert result is None
        assert network_calls == 0
        assert recorder.calls == 0
        assert controller.orb.state == ImaState.BLOCKED
        assert controller.orb.expression == MascotExpression.WORRIED
        assert "Privacy Shield blocked capture for Bitwarden.exe" in controller.hud.answer_label.text()

        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "blocked_privacy" and r["target_app"] == "Bitwarden.exe" for r in rows)
    finally:
        await controller.aclose()


async def test_f12_kill_switch_aborts_stream_tts_safety_and_logs_killed_f12(qtbot, tmp_path: Path) -> None:
    """F12 KillSwitch aborts in-flight SSE stream, halts TTS, clears SafetySheet, logs killed_f12."""
    stream_started = asyncio.Event()

    class HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Starting analysis..."}}]}\n\n'
            stream_started.set()
            await asyncio.sleep(10.0)
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            pass

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=HangingStream(),
            )
        return httpx.Response(404)

    slow_tts = FakeTTSBackend(hold_seconds=5.0)
    controller, _clip, _kb, _ = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        tts_backend=slow_tts,
    )
    try:
        # Start a slow TTS utterance and an in-flight SSE stream + open SafetySheet
        tts_task = asyncio.create_task(controller.tts.speak("Long spoken explanation that should stop immediately."))
        controller._tts_task = tts_task
        await asyncio.to_thread(slow_tts.started_event.wait, 1.0)

        stream_task = asyncio.create_task(controller.submit_prompt("Analyze my schematic"))
        controller._active_turn_task = stream_task
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)

        proposal = ActionProposal(
            id="pending-1",
            action_type=ActionType.OPEN_URL,
            tier=PermissionTier.LOW_IMPACT,
            payload="https://www.digikey.com",
            label="Open DigiKey",
            requires_approval=True,
        )
        controller.handle_action_request(proposal)
        assert controller.safety_sheet.isVisible()

        # Trigger F12 from a background thread (simulating Win32 hotkey thread)
        t0 = time.perf_counter()
        bg = threading.Thread(target=controller.kill_switch.trigger, daemon=True)
        bg.start()
        bg.join(timeout=2.0)

        # Pump Qt event loop so QueuedConnection signal executes on Qt thread
        qtbot.waitUntil(lambda: not controller.safety_sheet.isVisible(), timeout=1500)
        QApplication.processEvents()

        # Wait for stream & TTS tasks to settle cleanly
        for task in (stream_task, tts_task):
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.CancelledError:
                pass
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert elapsed_ms < 2000.0
        assert slow_tts.interrupted is True
        assert not controller.safety_sheet.isVisible()
        assert not controller.hud.isVisible()
        assert controller.orb.state == ImaState.IDLE

        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "killed_f12" for r in rows)
        assert any(e["decision"] == "killed_f12" for e in _audit_jsonl(controller.settings.audit_jsonl_path))
    finally:
        await controller.aclose()


async def test_colab_disconnect_recovers_to_offline_tired_and_preserves_history(qtbot, tmp_path: Path) -> None:
    """HTTP 502 / tunnel disconnect recovers cleanly to OFFLINE (tired) without losing SQLite history."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(502)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.submit_prompt("Check this buck converter", capture_screen=True)

        assert reply is None
        assert controller.orb.state == ImaState.OFFLINE
        assert controller.orb.expression == MascotExpression.TIRED
        assert not controller.orb.gpu_connected
        assert "disconnected" in controller.hud.answer_label.text().lower()

        # User turn remained safely persisted in local SQLite despite gateway outage
        msgs = controller.store.get_messages(controller.session_id)
        assert any(m["role"] == "user" and "buck converter" in m["content"] for m in msgs)
    finally:
        await controller.aclose()


async def test_pin_history_search_tray_settings_and_ccu_warning(qtbot, tmp_path: Path) -> None:
    """Pin toggle, HistoryDrawer FTS5 search & re-read, Dark/Light glass toggle, Colab save, CCU warning."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            sse = _sse_payload(
                [{"choices": [{"delta": {"content": "LM2596 buck converter uses L1=33uH and Cout=220uF/35V."}}]}]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "gpu": "NVIDIA L4",
                    "vram_free_mb": 6420,
                    "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct",
                    "stt_model": "large-v3-turbo",
                    "context_limit": 32768,
                },
            )
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.submit_prompt("Inspect LM2596 buck converter", capture_screen=True)
        assert reply is not None

        # Pin screen via HUD toggle -> creates VisualNote + active PinRecord
        qtbot.mouseClick(controller.hud.pin_btn, Qt.MouseButton.LeftButton)
        pins = controller.store.list_active_pins(None)
        assert len(pins) == 1
        assert "LTspice" in pins[0].label

        # Open HistoryDrawer & search via FTS5
        controller.open_history_drawer()
        assert controller.history_drawer.isVisible()
        controller.history_drawer.search_requested.emit("LM2596")
        assert len(controller.history_drawer._messages) >= 1
        found_id = controller.history_drawer._messages[0]["id"]
        assert found_id

        # Re-read transcript item into HUD
        controller.history_drawer.item_selected.emit(found_id)
        assert "LM2596" in controller.hud.answer_label.text()

        # Unpin via HistoryDrawer pin toggle
        controller.history_drawer.pin_toggled.emit(pins[0].id, False)
        assert controller.store.list_active_pins(None) == []

        # Dark -> Light Liquid Glass toggle persists to settings.json
        controller.tray.toggle_theme()
        assert controller.settings.glass_theme == GlassTheme.LIGHT
        reloaded = load_settings(controller.settings.data_dir / "settings.json")
        assert reloaded.glass_theme == GlassTheme.LIGHT

        # Update Colab gateway URL & token persists to settings.json
        ok = controller.update_gateway("https://new-colab.trycloudflare.com", "fresh-token-256")
        assert ok is True
        reloaded = load_settings(controller.settings.data_dir / "settings.json")
        assert reloaded.gateway_url == "https://new-colab.trycloudflare.com"
        assert reloaded.gateway_token == "fresh-token-256"

        # 20-minute CCU idle nudge fires cleanly via SessionMonitor
        warned: list[int] = []
        controller.tray.show_ccu_warning = lambda mins=20: warned.append(mins)  # type: ignore[method-assign]
        now_box = [1000.0]
        monitor = SessionMonitor(
            controller.gateway_client,
            controller.settings,
            clock=lambda: now_box[0],
            on_health=controller._on_health_update,
            on_idle_warning=controller._on_idle_ccu_warning,
        )
        monitor.begin_session()
        now_box[0] += 20 * 60 + 1
        assert monitor.check_idle() is True
        assert warned == [20]
    finally:
        await controller.aclose()


async def test_empty_recording_and_mute_toggle_behave_cleanly(qtbot, tmp_path: Path) -> None:
    """Silent/cancelled recording (b'') does not call gateway; mute disables TTS cleanly."""
    network_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        return httpx.Response(200)

    silent_recorder = FakeRecorder(wav_bytes=b"", error="No microphone found")
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        recorder=silent_recorder,
    )
    try:
        # Mute toggle updates TTS + settings
        controller.hud.mute_toggled.emit(True)
        assert not controller.tts.enabled
        assert not controller.settings.tts_enabled

        reply = await controller.handle_voice_turn(source="orb")
        assert reply is None
        assert network_calls == 0
        assert controller.orb.state == ImaState.IDLE
        assert not controller.hud.isVisible()
    finally:
        await controller.aclose()


async def test_toctou_hwnd_mismatch_aborts_paste_and_preserves_clipboard(qtbot, tmp_path: Path) -> None:
    """If foreground window changed before pressing Enter on SafetySheet, paste aborts cleanly."""
    wrong_window = WindowInfo(
        hwnd=9999,
        process_name="notepad.exe",
        title="Untitled - Notepad",
        rect=(10, 10, 500, 400),
    )
    controller, clipboard, keyboard, _tts = _build_controller(
        qtbot,
        tmp_path,
        window=_ltspice_window(),
        verify_fg_window=wrong_window,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    try:
        proposal = ActionProposal(
            id="toctou-1",
            action_type=ActionType.PASTE_TO_ACTIVE_WINDOW,
            tier=PermissionTier.STATE_CHANGING,
            payload=".param R2=47k",
            label="Paste into LTspice",
            target_window=_ltspice_window(),
            requires_approval=True,
        )
        controller.hud.action_requested.emit(proposal)
        assert controller.safety_sheet.isVisible()

        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Return)
        assert not controller.safety_sheet.isVisible()
        for _ in range(200):
            if controller.orb.state == ImaState.BLOCKED:
                break
            await asyncio.sleep(0.01)
        assert keyboard.ctrl_v_count == 0
        assert clipboard.text == "prior-user-clipboard"
        assert controller.orb.state == ImaState.BLOCKED
        assert "Target window changed" in controller.hud.answer_label.text()

        rows = _audit_rows(controller.store)
        assert any(r["result_status"] == "hwnd_mismatch" for r in rows)
    finally:
        await controller.aclose()


async def test_offline_orb_click_opens_settings_and_wake_thread_marshals(qtbot, tmp_path: Path) -> None:
    """Offline orb click opens Colab settings; background WakeWord thread marshals safely to Qt."""
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        gateway_url="",
        token="",
    )
    try:
        assert controller.gateway_client is None
        assert controller.orb.state == ImaState.OFFLINE
        assert controller.orb.expression == MascotExpression.TIRED

        controller.orb.clicked.emit()
        assert controller.tray.settings_dialog.isVisible()

        # Background thread wake trigger must marshal onto Qt thread without raising
        woke_sources: list[str] = []
        controller._wake_signal.connect(woke_sources.append)
        t = threading.Thread(target=controller.wake_word.trigger_hotkey, daemon=True)
        t.start()
        t.join(timeout=2.0)
        qtbot.waitUntil(lambda: "hotkey" in woke_sources, timeout=1500)
        assert "hotkey" in woke_sources
    finally:
        await controller.aclose()


async def test_submit_prompt_stores_vlm_visual_note_and_offline_orb_opens_settings(qtbot, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            sse = _sse_payload(
                [{"choices": [{"delta": {"content": "R2=47k sets the RC pole with C1=100nF on LM2596."}}]}]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(502)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.submit_prompt("Check this circuit", capture_screen=True)
        assert reply is not None
        assert controller._last_user_message_id is not None
        note = controller.store.get_visual_note_for_message(controller._last_user_message_id)
        assert note is not None
        assert note.entities.get("R2") == "47k"
        assert "LM2596" in note.entities.values()

        # Simulate tunnel disconnect while gateway_client still exists -> orb click opens settings
        controller._handle_gateway_disconnect("tunnel lost")
        assert controller.gateway_client is not None
        assert not controller.orb.gpu_connected
        controller.orb.clicked.emit()
        assert controller.tray.settings_dialog.isVisible()
    finally:
        await controller.aclose()
        await controller.aclose()  # idempotent shutdown


async def test_settings_env_precedence_and_corrupt_json_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ima.config import save_settings

    cfg_path = tmp_path / "settings.json"
    save_settings(ImaSettings(gateway_url="", gateway_token=""), cfg_path)
    monkeypatch.setenv("IMA_GATEWAY_URL", "https://env-override.trycloudflare.com")
    loaded = load_settings(cfg_path)
    assert loaded.gateway_url == "https://env-override.trycloudflare.com"

    cfg_path.write_text("{corrupt json", encoding="utf-8")
    fallback = load_settings(cfg_path)
    assert isinstance(fallback, ImaSettings)


async def test_approved_shell_command_runs_async_and_displays_output(qtbot, tmp_path: Path) -> None:
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    try:
        prop = ActionProposal(
            id="sh-1",
            action_type=ActionType.RUN_SHELL_COMMAND,
            tier=PermissionTier.STATE_CHANGING,
            payload="Write-Output ima-async-ok",
            label="Echo ok",
            working_dir=str(tmp_path),
            requires_approval=True,
        )
        controller.handle_action_request(prop)
        assert controller.safety_sheet.isVisible()
        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Return)
        for _ in range(250):
            if "ima-async-ok" in controller.hud.answer_label.text():
                break
            await asyncio.sleep(0.02)
        assert "ima-async-ok" in controller.hud.answer_label.text()
        assert controller.orb.expression == MascotExpression.WINK
    finally:
        await controller.aclose()


async def test_gateway_sync_file_auto_connects_and_launch_colab_opens_url(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_file = tmp_path / "gateway_endpoint.json"
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        gateway_url="",
        token="",
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    try:
        controller.settings.gateway_sync_file = str(sync_file)
        controller.settings.colab_notebook_url = "https://colab.research.google.com/drive/1XLUoNWwE3na4WVX6eUyjPgiu5LPenURA"
        sync_file.write_text(
            json.dumps(
                {
                    "gateway_url": "https://synced-host.ngrok-free.app",
                    "gateway_token": "synced-token-256",
                    "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
                }
            ),
            encoding="utf-8",
        )
        assert controller.check_gateway_sync_file() is True
        assert controller.settings.gateway_url == "https://synced-host.ngrok-free.app"
        assert controller.settings.gateway_token == "synced-token-256"
        assert controller.settings.vlm_model == "Qwen/Qwen2.5-VL-7B-Instruct-AWQ"
        assert controller.gateway_client is not None
        # Repeated check with unchanged mtime is a no-op
        assert controller.check_gateway_sync_file() is False

        opened: list[str] = []
        monkeypatch.setattr("ima.main.webbrowser.open", lambda u: opened.append(u) or True)
        controller.tray.colab_launch_requested.emit()
        assert opened == ["https://colab.research.google.com/drive/1XLUoNWwE3na4WVX6eUyjPgiu5LPenURA"]
    finally:
        await controller.aclose()


async def test_hud_prompt_submitted_captures_active_screen(qtbot, tmp_path: Path) -> None:
    """Submitting a prompt in HUD quick-chat captures and attaches the active desktop screen."""
    seen_has_image = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_has_image
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            seen_has_image = any(
                isinstance(m.get("content"), list)
                and any(p.get("type") == "image_url" for p in m["content"])
                for m in body["messages"]
            )
            sse = _sse_payload([{"choices": [{"delta": {"content": "I see LTspice open."}}]}])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        controller.hud.prompt_submitted.emit("What is on my screen?")
        task = controller._active_turn_task
        assert task is not None
        reply = await asyncio.wait_for(task, timeout=2.0)
        assert reply is not None
        assert seen_has_image is True
        rows = _audit_rows(controller.store)
        assert any(r["decision"] == "auto_read" and r["target_app"] == "XVIIx64.exe" for r in rows)
    finally:
        await controller.aclose()


async def test_stt_http_500_does_not_mark_gateway_offline(qtbot, tmp_path: Path) -> None:
    """Server-side HTTP 500 from /v1/audio/transcriptions keeps the tunnel connected and orb IDLE."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/audio/transcriptions":
            return httpx.Response(
                500,
                json={"detail": "Transcription failed: Library libcublas.so.12 is not found or cannot be loaded"},
            )
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.handle_voice_turn(source="orb")
        assert reply is None
        assert controller.orb.gpu_connected is True
        assert controller.orb.state == ImaState.IDLE
        assert controller.orb.expression == MascotExpression.CONFUSED
        hud_text = controller.hud.answer_label.text()
        assert "libcublas.so.12" in hud_text
        assert "disconnected" not in hud_text.lower()
    finally:
        await controller.aclose()


async def test_agentic_read_file_tool_loop_feeds_contents_back_to_vlm(qtbot, tmp_path: Path) -> None:
    """Round-1 read_file tool call auto-executes locally and feeds real contents into Round-2 VLM answer."""
    sample = tmp_path / "main.c"
    sample.write_text("struct Node { int val; struct Node *next; };\n", encoding="utf-8")

    rounds: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            rounds.append(body["messages"])
            if len(rounds) == 1:
                sse = _sse_payload(
                    [
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_read_1",
                                                "function": {
                                                    "name": "read_file",
                                                    "arguments": json.dumps({"path": str(sample)}),
                                                },
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ]
                )
            else:
                sse = _sse_payload(
                    [{"choices": [{"delta": {"content": "Your main.c defines a singly-linked struct Node!"}}]}]
                )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        reply = await controller.submit_prompt("Read my main.c and tell me the struct", capture_screen=False)
        assert reply is not None
        assert len(rounds) == 2
        tool_msgs = [m for m in rounds[1] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert "struct Node { int val;" in tool_msgs[0]["content"]
        assert "struct Node" in controller.hud.answer_label.text()
    finally:
        await controller.aclose()


async def test_drive_sync_recovers_from_partial_write_and_reconnects_offline_static_endpoint(
    qtbot, tmp_path: Path
) -> None:
    """Partial/empty sync JSON does not poison mtime; valid sync updates UI; offline touch triggers poll."""
    sync_file = tmp_path / "gateway_endpoint.json"
    health_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_calls
        if request.url.path == "/health":
            health_calls += 1
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "gpu": "Tesla T4",
                    "vram_free_mb": 12000,
                    "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
                    "stt_model": "large-v3-turbo",
                    "context_limit": 8192,
                },
            )
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        gateway_url="",
        token="",
        transport=httpx.MockTransport(handler),
    )
    try:
        controller.settings.gateway_sync_file = str(sync_file)

        # Partial/corrupt JSON written mid-sync must NOT cache mtime
        sync_file.write_text('{"gateway_url": ""', encoding="utf-8")
        assert controller.check_gateway_sync_file() is False
        assert controller._sync_file_mtime_ns is None

        # Valid write connects immediately and refreshes SettingsDialog fields
        payload = {
            "gateway_url": "https://synced-live.trycloudflare.com",
            "gateway_token": "synced-tok-256",
            "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
        }
        sync_file.write_text(json.dumps(payload), encoding="utf-8")
        assert controller.check_gateway_sync_file() is True
        assert controller.settings.gateway_url == "https://synced-live.trycloudflare.com"
        assert controller.tray.settings_dialog.url_input.text() == "https://synced-live.trycloudflare.com"
        assert controller.tray.settings_dialog.token_input.text() == "synced-tok-256"

        # Simulate offline state with unchanged static URL/token -> force check triggers poll_once
        mock_gw = GatewayClient(controller.settings, transport=httpx.MockTransport(handler))
        await controller.gateway_client.aclose()  # type: ignore[union-attr]
        controller.gateway_client = mock_gw
        controller.session_monitor.set_client(mock_gw)
        controller.orb.set_gpu_connected(False)
        before_polls = health_calls
        assert controller.check_gateway_sync_file(force=True) is True
        for _ in range(50):
            if health_calls > before_polls:
                break
            await asyncio.sleep(0.01)
        assert health_calls > before_polls
        assert controller.orb.gpu_connected is True
    finally:
        await controller.aclose()


def test_windows_autostart_helper_creates_and_removes_vbs_launcher(tmp_path: Path) -> None:
    from ima.config import is_windows_autostart_enabled, set_windows_autostart

    launcher = tmp_path / "Startup" / "IMA.vbs"
    pyw = tmp_path / ".venv" / "Scripts" / "pythonw.exe"
    pyw.parent.mkdir(parents=True)
    pyw.write_bytes(b"")

    assert is_windows_autostart_enabled(launcher_path=launcher) is False
    assert set_windows_autostart(True, project_root=tmp_path, pythonw_exe=pyw, launcher_path=launcher) is True
    assert is_windows_autostart_enabled(launcher_path=launcher) is True
    vbs = launcher.read_text(encoding="utf-8")
    assert "-m ima.main" in vbs
    assert str(pyw) in vbs

    assert set_windows_autostart(False, launcher_path=launcher) is False
    assert is_windows_autostart_enabled(launcher_path=launcher) is False


async def test_capture_screen_safe_temporarily_excludes_visible_ima_windows(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Visible IMA surfaces stay screenshot-able normally and are excluded only during IMA's own capture."""
    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr("ima.main.exclude_window_from_capture", lambda hwnd, excluded=True: calls.append((hwnd, excluded)) or True)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
    )
    try:
        assert controller.guide_overlay.exclude_from_capture_enabled is False
        controller.orb.show()
        controller.guide_overlay.show_annotations(
            [{"kind": "point", "x": 500, "y": 500, "label": "Look"}],
            target_rect=(100, 100, 800, 600),
            dpi_scale=1.0,
        )
        QApplication.processEvents()
        capture, blocked = await controller._capture_screen_safe()
        assert capture is not None and blocked is False
        orb_hwnd = int(controller.orb.winId())
        guide_hwnd = int(controller.guide_overlay.winId())
        # Non-guide Qt surfaces use permanent WDA_EXCLUDEFROMCAPTURE; GuideOverlay stays toggleable (Tier 1 Item 3)
        assert (orb_hwnd, True) in calls
        assert (orb_hwnd, False) not in calls
        assert (guide_hwnd, True) in calls
        assert (guide_hwnd, False) in calls
        assert calls.index((guide_hwnd, True)) < calls.index((guide_hwnd, False))
    finally:
        await controller.aclose()


def test_capture_foreground_clamps_maximized_window_rect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types
    from ima.config import ImaSettings
    from ima.vision.capture import ScreenCapturer
    from ima.vision.privacy_guard import PrivacyGuard

    class _FakeShot:
        size = (1920, 1020)
        bgra = b"\x20\x30\x40\xff" * (1920 * 1020)

    class _FakeMSS:
        monitors = [{"left": 0, "top": 0, "width": 1920, "height": 1080}]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def grab(self, region):
            assert region == {"left": 0, "top": 0, "width": 1920, "height": 1020}
            return _FakeShot()

    monkeypatch.setitem(sys.modules, "mss", types.SimpleNamespace(mss=lambda: _FakeMSS()))
    settings = ImaSettings(project_root=tmp_path, data_dir=tmp_path / "data")
    guard = PrivacyGuard(settings)
    win = WindowInfo(hwnd=999, process_name="XVIIx64.exe", title="LTspice", rect=(-8, -8, 1928, 1020))
    capturer = ScreenCapturer(settings, guard, window_provider=lambda: win)
    res = capturer.capture_foreground(save=False)
    assert res.window_rect == (0, 0, 1920, 1020)


def test_should_attach_screen_skips_casual_chat_and_keeps_work_prompts() -> None:
    from ima.main import _should_attach_screen

    for casual in (
        "Hello!",
        "Hey IMA",
        "Tell me a joke",
        "On a scale of 1 to 10, how smart are you?",
        "Nevermind",
        "Thanks!",
    ):
        assert _should_attach_screen(casual) is False, casual

    for work in (
        "What am I looking at?",
        "Check this circuit",
        "Read my main.c",
        "What happens if I bump R2 to 47k?",
        "Explain this error in VS Code",
    ):
        assert _should_attach_screen(work) is True, work


async def test_new_chat_session_isolates_history_and_casual_chat_omits_screenshots(
    qtbot, tmp_path: Path
) -> None:
    """Casual chat omits screen/archive images; start_new_session clears old prompt bias."""
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            sse = _sse_payload([{"choices": [{"delta": {"content": "Hey! What're we tackling today?"}}]}])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        # Turn 1: screen-aware question
        await controller.submit_prompt("What is on my screen?", capture_screen=True)
        assert any(
            isinstance(m.get("content"), list)
            and any(p.get("type") == "image_url" for p in m["content"])
            for m in seen_payloads[0]["messages"]
        )
        assert seen_payloads[0]["temperature"] == 0.75
        assert seen_payloads[0]["frequency_penalty"] == 0.3

        # Turn 2: casual greeting -> must NOT attach screenshot or earlier screen image blocks
        await controller.submit_prompt("Hello!", capture_screen=True)
        assert not any(
            isinstance(m.get("content"), list)
            and any(p.get("type") == "image_url" for p in m["content"])
            for m in seen_payloads[1]["messages"]
        )

        # Start new session -> prior messages are excluded
        old_sid = controller.session_id
        new_sid = controller.start_new_session()
        assert new_sid != old_sid
        await controller.submit_prompt("Check this circuit", capture_screen=True)
        last_texts = [
            m["content"] if isinstance(m["content"], str) else m["content"][0].get("text", "")
            for m in seen_payloads[2]["messages"]
            if m.get("role") != "system"
        ]
        assert not any("Hello!" in t for t in last_texts)
    finally:
        await controller.aclose()


async def test_orb_click_opens_direct_chat_and_hud_mic_triggers_voice(
    qtbot, tmp_path: Path
) -> None:
    """Single-clicking the connected mascot toggles direct chat; HUD mic triggers voice."""
    recorder = FakeRecorder()
    controller, _clip, _kb, _tts = _build_controller(
        qtbot,
        tmp_path,
        recorder=recorder,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
    )
    try:
        assert not controller.hud.isVisible()
        controller.orb.clicked.emit()
        assert controller.hud.is_chat_mode()
        assert recorder.calls == 0

        # Clicking again hides the chat HUD cleanly
        controller.orb.clicked.emit()
        assert not controller.hud.isVisible()

        # Re-open chat and click the mic button -> triggers voice wake
        controller.open_chat_hud()
        assert controller.hud.is_chat_mode()
        seen_wake: list[str] = []
        controller._on_wake_qt = seen_wake.append  # type: ignore[method-assign]
        qtbot.mouseClick(controller.hud.mic_btn, Qt.MouseButton.LeftButton)
        assert seen_wake == ["hud_mic"]
    finally:
        await controller.aclose()


async def test_realtime_incremental_tts_starts_speaking_before_sse_stream_finishes(
    qtbot, tmp_path: Path
) -> None:
    """IMA starts speaking chunk 1 mid-stream while the remaining answer is still generating."""
    release_second_half = asyncio.Event()
    first_chunk_delivered = asyncio.Event()

    class StagedSseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            first_half = [
                {"choices": [{"delta": {"content": "Here is what I found in your workspace, "}}]},
            ]
            for item in first_half:
                yield f"data: {json.dumps(item)}\n\n".encode("utf-8")
            first_chunk_delivered.set()
            await release_second_half.wait()
            second_half = [
                {"choices": [{"delta": {"content": "everything is wired up and ready to go now."}}]},
            ]
            for item in second_half:
                yield f"data: {json.dumps(item)}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            pass

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=StagedSseStream(),
            )
        return httpx.Response(404)

    controller, _clip, _kb, tts_backend = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        turn_task = asyncio.create_task(controller.submit_prompt("Check status", capture_screen=False))
        await asyncio.wait_for(first_chunk_delivered.wait(), timeout=2.0)

        # Wait until FakeTTSBackend receives chunk 1 WHILE SSE stream is still blocked on release_second_half
        await asyncio.to_thread(tts_backend.started_event.wait, 2.0)
        assert not turn_task.done()
        assert tts_backend.spoken == ["Here is what I found in your workspace,"]

        # Release remaining tokens -> chunk 2 speaks smoothly without repeating chunk 1
        release_second_half.set()
        reply = await asyncio.wait_for(turn_task, timeout=2.0)
        assert reply is not None
        if controller._tts_task is not None:
            await asyncio.wait_for(controller._tts_task, timeout=2.0)

        assert tts_backend.spoken == [
            "Here is what I found in your workspace,",
            "everything is wired up and ready to go now.",
        ]
    finally:
        release_second_half.set()
        await controller.aclose()


async def test_mid_stream_gateway_error_aborts_active_speech_stream(
    qtbot, tmp_path: Path
) -> None:
    """A mid-stream gateway error aborts the active progressive speech stream cleanly."""
    slow_tts = FakeTTSBackend(hold_seconds=5.0)

    class FailingMidStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            item = {"choices": [{"delta": {"content": "Starting to answer your question right now, "}}]}
            yield f"data: {json.dumps(item)}\n\n".encode("utf-8")
            # Ensure progressive TTS has actively started speaking chunk 1 before the mid-stream drop
            await asyncio.to_thread(slow_tts.started_event.wait, 1.5)
            yield f"data: {json.dumps({'error': {'message': 'upstream drop', 'type': 'server_error'}})}\n\n".encode("utf-8")

        async def aclose(self) -> None:
            pass

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=FailingMidStream(),
            )
        return httpx.Response(404)

    controller, _clip, _kb, _ = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        tts_backend=slow_tts,
    )
    try:
        reply = await controller.submit_prompt("Tell me what happened", capture_screen=False)
        assert reply is None
        if controller._tts_task is not None:
            await asyncio.wait_for(controller._tts_task, timeout=1.5)
        assert slow_tts.interrupted is True
    finally:
        await controller.aclose()


async def test_settings_dialog_shows_live_530_diagnostic_with_sync_age_and_guards_bad_notebook_url(
    qtbot, tmp_path: Path, monkeypatch
) -> None:
    """530 health failure surfaces actionable diagnostic + sync age and clears upon reconnect."""
    sync_file = tmp_path / "gateway_endpoint.json"
    sync_file.write_text(
        json.dumps(
            {
                "gateway_url": "https://colab.example.com",
                "gateway_token": "tok-256",
                "updated_at": time.time() - 600,
            }
        ),
        encoding="utf-8",
    )

    state = {"status": 530}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            if state["status"] == 200:
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "gpu": "Tesla T4",
                        "vram_free_mb": 12000,
                        "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
                        "stt_model": "large-v3-turbo",
                        "context_limit": 8192,
                    },
                )
            return httpx.Response(state["status"], text="origin error")
        return httpx.Response(404)

    controller, _clip, _kb, _ = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    try:
        controller.settings.gateway_sync_file = str(sync_file)
        assert await controller.session_monitor.poll_once() is False
        dlg = controller.tray.open_settings_dialog()
        diag = dlg.diagnostic_label.text()
        assert "530" in diag
        assert "Ctrl+F9" in diag
        assert "Drive sync JSON:" in diag
        assert dlg.diagnostic_label.isVisible()

        state["status"] = 200
        assert await controller.session_monitor.poll_once() is True
        assert not dlg.diagnostic_label.isVisible()
        assert dlg.diagnostic_label.text() == ""

        # Guarded Launch Colab rejects accidentally pasted Bearer token
        opened: list[str] = []
        monkeypatch.setattr("ima.main.webbrowser.open", lambda u: opened.append(u) or True)
        controller.settings.colab_notebook_url = "not-a-url-bearer-token"
        assert controller.open_colab_notebook() is True
        assert opened == ["https://colab.research.google.com/"]
    finally:
        await controller.aclose()

