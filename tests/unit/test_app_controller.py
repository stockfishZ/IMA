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

        # Approve via Enter -> executes paste with HWND verify & restores prior clipboard
        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Return)
        assert not controller.safety_sheet.isVisible()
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

