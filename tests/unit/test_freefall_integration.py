"""End-to-end integration tests for Wave 1+2 freefall modules wired into IMA."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from PySide6.QtCore import Qt

from ima.actions.audit import AuditLogger
from ima.actions.executor import ActionExecutor
from ima.actions.policy import ActionPolicy
from ima.audio import tts as tts_mod
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient, GatewayUnavailableError
from ima.config import ImaSettings
from ima.main import ImaController, IMA_TOOLS
from ima.memory.store import MemoryStore
from ima.models import ActionProposal, ActionType, PermissionTier, WindowInfo
from ima.security.egress import EgressError, EgressPolicy
from ima.telemetry.clock import summarize_telemetry
from ima.vision.capture import ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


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


class _FakeTTSBackend:
    name = "fake-local"

    def __init__(self) -> None:
        self.spoken: list[str] = []

    def speak(self, text: str, stop_event: threading.Event) -> None:
        self.spoken.append(text)

    def stop(self) -> None:
        pass


class _NoopHotkey:
    def start(self, callback) -> bool:  # noqa: ANN001
        return True

    def stop(self) -> None:
        pass


class _FakeRecorder(AudioRecorder):
    def __init__(self, wav_bytes: bytes | None = None) -> None:
        super().__init__(sample_rate=16000)
        self._wav = wav_bytes or pcm16_to_wav(b"\x01\x02" * 400, 16000)

    def record_until_silence(
        self,
        max_seconds: float = 12.0,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        return self._wav


def _settings(tmp_path: Path, **overrides: Any) -> ImaSettings:
    data_dir = tmp_path / "data"
    base: dict[str, Any] = {
        "project_root": tmp_path,
        "data_dir": data_dir,
        "db_path": data_dir / "ima.db",
        "screenshots_dir": data_dir / "screenshots",
        "audit_jsonl_path": data_dir / "logs" / "audit.jsonl",
        "gateway_url": "https://colab.example.com",
        "gateway_token": "tok_super_secret_token_value_12345",
        "wake_word_enabled": False,
        "tts_enabled": True,
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    base.update(overrides)
    return ImaSettings(**base)


def _sse(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _build_controller(
    qtbot,
    tmp_path: Path,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    settings_overrides: dict[str, Any] | None = None,
    frame_color: tuple[int, int, int] = (24, 18, 52),
    win_rect: tuple[int, int, int, int] = (300, 150, 1800, 1050),
) -> tuple[ImaController, _FakeTTSBackend, _FakeClipboard, dict[str, int]]:
    color_box = {"color": frame_color}
    settings = _settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy)
    window = WindowInfo(hwnd=4242, process_name="XVIIx64.exe", title="RC_Filter.asc", rect=win_rect)
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: window,
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=color_box["color"]),
    )
    clipboard = _FakeClipboard()
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: window,
        clipboard=clipboard,
        keyboard=_FakeKeyboard(),
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    gw = (
        GatewayClient(
            settings,
            transport=transport,
            egress_policy=EgressPolicy.from_settings(settings, local_only=settings.local_only_privacy),
        )
        if transport is not None
        else None
    )
    tts_backend = _FakeTTSBackend()
    tts = LocalTTS(enabled=True, backends=[tts_backend])
    wake = WakeWordListener(lambda _s: None, settings, hotkey_backend=_NoopHotkey())

    controller = ImaController(
        settings=settings,
        settings_path=settings.data_dir / "settings.json",
        store=store,
        privacy_guard=privacy,
        capturer=capturer,
        policy=policy,
        audit=audit,
        executor=executor,
        gateway_client=gw,
        recorder=_FakeRecorder(),
        tts=tts,
        wake_word=wake,
    )
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    return controller, tts_backend, clipboard, color_box  # type: ignore[return-value]


# ------------------------------------------- 1. InstantCommandMatcher + Policy


async def test_instant_command_tier0_and_tier1_bypass_vlm_through_policy(qtbot, tmp_path: Path) -> None:
    sample_file = tmp_path / "notes.txt"
    sample_file.write_text("hello from instant read", encoding="utf-8")

    vlm_calls: list[str] = []

    def fail_if_vlm_called(req: httpx.Request) -> httpx.Response:
        vlm_calls.append(req.url.path)
        return httpx.Response(500, json={"detail": "VLM must not be called for instant commands"})

    controller, tts_backend, clipboard, _ = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(fail_if_vlm_called),
    )
    opened_urls: list[str] = []
    controller.executor._open_url = lambda url: opened_urls.append(url) or True  # type: ignore[method-assign]
    try:
        # Tier-0: read file executes locally with zero VLM calls
        reply_read = await controller.submit_prompt(f"read {sample_file}", capture_screen=False)
        assert reply_read is not None
        assert "hello from instant read" in reply_read.text
        assert vlm_calls == []
        assert not controller.safety_sheet.isVisible()
        if controller._tts_task is not None:
            await controller._tts_task
        assert any("Reading notes.txt" in s for s in tts_backend.spoken)

        # Tier-1 (v2 auto-approve default): copy executes locally with zero VLM calls and no SafetySheet
        reply_copy = await controller.submit_prompt('copy "fast path clip"', capture_screen=False)
        assert reply_copy is not None
        assert vlm_calls == []
        assert not controller.safety_sheet.isVisible()
        assert clipboard.text == "fast path clip"

        # Tier-1 (still gated in v2): open URL opens SafetySheet with zero VLM calls and does not auto-execute
        reply_url = await controller.submit_prompt("open https://example.com", capture_screen=False)
        assert reply_url is not None
        assert vlm_calls == []
        assert controller.safety_sheet.isVisible()
        assert opened_urls == []

        qtbot.keyClick(controller.safety_sheet, Qt.Key.Key_Return)
        assert not controller.safety_sheet.isVisible()
        for _ in range(200):
            if opened_urls == ["https://example.com"]:
                break
            await asyncio.sleep(0.01)
        assert opened_urls == ["https://example.com"]

        # Tier-3 blocked by ActionPolicy: open regedit is hard-blocked, never opens SafetySheet
        reply_blocked = await controller.submit_prompt("open regedit", capture_screen=False)
        assert reply_blocked is not None
        assert "Blocked by local safety policy" in reply_blocked.text
        assert not controller.safety_sheet.isVisible()
        assert vlm_calls == []

        # Telemetry recorded fast_path=True turns
        telem_path = controller.settings.data_dir / "logs" / "telemetry.jsonl"
        summary = summarize_telemetry(telem_path)
        assert summary["count"] == 4
        assert summary["fast_path_count"] == 4
    finally:
        await controller.aclose()


# ----------------------------------------- 2. annotate_screen + GuideOverlay


async def test_annotate_screen_policy_and_guide_overlay_lifecycle(qtbot, tmp_path: Path) -> None:
    # Policy unit checks for ANNOTATE_SCREEN
    settings = _settings(tmp_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy)

    empty_prop = ActionProposal(
        id="p1",
        action_type=ActionType.ANNOTATE_SCREEN,
        tier=PermissionTier.READ_ONLY,
        payload='{"annotations": []}',
        label="Annotate",
        requires_approval=False,
    )
    assert policy.evaluate(empty_prop).allowed is False

    valid_prop = ActionProposal(
        id="p2",
        action_type=ActionType.ANNOTATE_SCREEN,
        tier=PermissionTier.READ_ONLY,
        payload='{"annotations": [{"type": "box", "x": 100, "y": 200, "w": 300, "h": 150, "label": "R2"}]}',
        label="Annotate",
        requires_approval=False,
    )
    dec_ok = policy.evaluate(valid_prop)
    assert dec_ok.allowed is True and dec_ok.tier == PermissionTier.READ_ONLY and dec_ok.requires_approval is False

    privacy.set_manual_shield(True)
    dec_shield = policy.evaluate(valid_prop)
    assert dec_shield.allowed is False and dec_shield.tier == PermissionTier.HARD_BLOCKED
    privacy.set_manual_shield(False)

    # Full controller VLM round-trip with annotate_screen tool call + F12 clear
    assert any(t["function"]["name"] == "annotate_screen" for t in IMA_TOOLS)
    round_num = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/chat/completions":
            round_num["n"] += 1
            if round_num["n"] == 1:
                body = _sse(
                    [
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_ann_1",
                                                "function": {
                                                    "name": "annotate_screen",
                                                    "arguments": json.dumps(
                                                        {
                                                            "coordinate_space": "norm1000",
                                                            "annotations": [
                                                                {
                                                                    "type": "box",
                                                                    "x": 100,
                                                                    "y": 200,
                                                                    "w": 500,
                                                                    "h": 400,
                                                                    "label": "Check R2",
                                                                    "id": "r2_box",
                                                                }
                                                            ],
                                                        }
                                                    ),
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
                req_json = json.loads(req.content.decode("utf-8"))
                tool_msgs = [m for m in req_json["messages"] if m.get("role") == "tool"]
                assert any("Displayed 1 screen annotation" in m["content"] for m in tool_msgs)
                body = _sse([{"choices": [{"delta": {"content": "Look at the highlighted **R2** box."}}]}])
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    controller, _, _, _ = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        win_rect=(300, 150, 1800, 1050),
    )
    try:
        reply = await controller.submit_prompt("Show me where R2 is on screen", capture_screen=True)
        assert reply is not None
        assert "Look at the highlighted" in reply.text
        assert controller.guide_overlay.isVisible()
        assert len(controller.guide_overlay.annotations) == 1
        ann = controller.guide_overlay.annotations[0]
        assert ann.space == "screen"
        assert ann.label == "Check R2"

        # F12 KillSwitch clears the overlay immediately
        controller._on_kill_qt()
        assert not controller.guide_overlay.isVisible()
        assert controller.guide_overlay.annotations == []
    finally:
        await controller.aclose()


# ----------------------------- 3. local_only_privacy=True (TTS + EgressPolicy)


async def test_local_only_privacy_skips_edge_tts_and_blocks_remote_egress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge_called = {"count": 0}

    def fake_edge_factory(*, voice: str = "", speed: float = 1.0):
        edge_called["count"] += 1
        return _FakeTTSBackend()

    monkeypatch.setattr(tts_mod, "_edge_factory", fake_edge_factory)
    monkeypatch.setattr(tts_mod, "_kokoro_factory", lambda **kw: None)
    monkeypatch.setattr(tts_mod, "_piper_factory", lambda **kw: None)
    monkeypatch.setattr(tts_mod, "_sapi_factory", lambda: _FakeTTSBackend())

    # allow_cloud_tts=False or EgressPolicy(local_only=True) skips EdgeNeuralBackend
    local_only_policy = EgressPolicy(local_only=True, allow_cloud_tts=True)
    tts_blocked = LocalTTS(enabled=True, provider="auto", egress_policy=local_only_policy)
    await tts_blocked.speak("Testing local only voice")
    assert edge_called["count"] == 0

    tts_no_cloud = LocalTTS(enabled=True, provider="auto", allow_cloud_tts=False)
    await tts_no_cloud.speak("Testing allow_cloud_tts false")
    assert edge_called["count"] == 0

    # Dynamic toggle from cloud-permitted -> local-only removes EdgeNeuralBackend
    tts_dynamic = LocalTTS(enabled=True, provider="auto", allow_cloud_tts=True)
    tts_dynamic.set_egress_policy(local_only_policy)
    await tts_dynamic.speak("Testing dynamic downgrade")
    assert edge_called["count"] == 0

    # GatewayClient enforces EgressPolicy.from_settings with local_only_privacy=True
    remote_settings = _settings(tmp_path, local_only_privacy=True, gateway_url="https://remote.trycloudflare.com")
    egress = EgressPolicy.from_settings(remote_settings)
    assert egress.local_only is True
    assert egress.can_use_cloud_tts() is False
    with pytest.raises(EgressError):
        GatewayClient(remote_settings, egress_policy=egress)

    # Loopback URL is allowed even under local_only_privacy=True
    local_settings = _settings(tmp_path, local_only_privacy=True, gateway_url="http://127.0.0.1:8000")
    local_client = GatewayClient(
        local_settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={
            "status": "ok", "gpu": "Local", "vram_free_mb": 4096,
            "vlm_model": "qwen", "stt_model": "whisper", "context_limit": 8192,
        })),
        egress_policy=EgressPolicy.from_settings(local_settings),
    )
    try:
        health = await local_client.check_health()
        assert health.status == "ok"
    finally:
        await local_client.aclose()

    # Switching an existing remote client to local_only=True blocks subsequent calls
    permissive_settings = _settings(tmp_path, local_only_privacy=False, gateway_url="https://colab.example.com")
    remote_client = GatewayClient(
        permissive_settings,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        egress_policy=EgressPolicy.from_settings(permissive_settings),
    )
    try:
        remote_client.set_egress_policy(EgressPolicy(local_only=True))
        with pytest.raises(EgressError):
            await remote_client.check_health()
    finally:
        await remote_client.aclose()


# ------------------------------------ 4. Secret redaction in Audit & Gateway


async def test_secret_redaction_in_audit_logger_and_gateway_errors(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.ensure_data_dirs()
    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)

    secret_api_key = "sk-proj-secretValue9876543210"
    try:
        audit.record(
            audit.make_record(
                session_id="s1",
                tier=PermissionTier.STATE_CHANGING,
                action_type="run_shell_command",
                decision="blocked_policy",
                payload=f"curl -H 'Authorization: Bearer myTokSecret1234' https://user:pass123@x.com?key={secret_api_key}",
                result_status=f"Failed using {secret_api_key}",
            )
        )
        rows = [dict(r) for r in store.conn.execute("SELECT * FROM audit_log").fetchall()]
        assert len(rows) == 1
        assert secret_api_key not in rows[0]["payload_preview"]
        assert "myTokSecret1234" not in rows[0]["payload_preview"]
        assert "pass123" not in rows[0]["payload_preview"]
        assert secret_api_key not in (rows[0]["result_status"] or "")
        jsonl_raw = settings.audit_jsonl_path.read_text(encoding="utf-8")
        assert secret_api_key not in jsonl_raw
        assert "[REDACTED]" in jsonl_raw
    finally:
        store.close()

    token = settings.gateway_token

    def err_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            raise httpx.ConnectError(f"failed with {token} and {secret_api_key}")
        return httpx.Response(500, json={"detail": f"bad {secret_api_key} token={token}"})

    client = GatewayClient(settings, transport=httpx.MockTransport(err_handler))
    try:
        with pytest.raises(GatewayUnavailableError) as exc1:
            await client.check_health()
        assert token not in str(exc1.value)
        assert secret_api_key not in str(exc1.value)

        with pytest.raises(GatewayUnavailableError) as exc2:
            await client.transcribe(b"RIFFdata")
        assert token not in str(exc2.value)
        assert secret_api_key not in str(exc2.value)
    finally:
        await client.aclose()


# --------------------------- 5. TurnClock + TelemetryLogger + ChangeGate + UI


async def test_telemetry_change_gate_and_settings_dialog_wiring(qtbot, tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "Explain what is on my screen"})
        if req.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                content=_sse([{"choices": [{"delta": {"content": "You have RC_Filter open."}}]}]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(404)

    controller, _, _, color_box = _build_controller(
        qtbot,
        tmp_path,
        transport=httpx.MockTransport(handler),
        settings_overrides={"vad_noise_escape_enabled": False},
    )
    try:
        # First voice turn: screen changed is True
        r1 = await controller.handle_voice_turn(source="wake_word")
        assert r1 is not None
        # Second voice turn with identical pixels within heartbeat: screen_changed is False
        r2 = await controller.handle_voice_turn(source="wake_word")
        assert r2 is not None
        # Third voice turn with different frame color: screen_changed is True
        color_box["color"] = (240, 220, 40)
        r3 = await controller.handle_voice_turn(source="wake_word")
        assert r3 is not None

        telem_path = controller.settings.data_dir / "logs" / "telemetry.jsonl"
        lines = [json.loads(line) for line in telem_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == 3
        assert [row["screen_changed"] for row in lines] == [True, False, True]
        for row in lines:
            assert row["fast_path"] is False
            assert row["capture_ms"] is not None
            assert row["stt_ms"] is not None
            assert row["total_ms"] is not None

        # Verify CaptureResult exposes window_rect & dpi_scale
        cap = controller._last_capture
        assert cap is not None
        assert cap.window_rect == (300, 150, 1500, 900)
        assert cap.dpi_scale >= 0.25

        # Verify SettingsDialog checkboxes load, save, and propagate to ImaController
        dlg = controller.tray.open_settings_dialog()
        assert dlg.guide_overlay_cb.isChecked() is True
        assert dlg.instant_commands_cb.isChecked() is True
        assert dlg.local_only_cb.isChecked() is False
        assert dlg.telemetry_cb.isChecked() is True

        dlg.guide_overlay_cb.setChecked(False)
        dlg.instant_commands_cb.setChecked(False)
        dlg.local_only_cb.setChecked(True)
        dlg.telemetry_cb.setChecked(False)
        qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        assert controller.settings.guide_overlay_enabled is False
        assert controller.settings.instant_commands_enabled is False
        assert controller.settings.local_only_privacy is True
        assert controller.settings.allow_cloud_tts is False
        assert controller.settings.telemetry_enabled is False
        assert controller.telemetry.enabled is False
        # Remote Colab URL should have been blocked by EgressPolicy on save
        assert controller.gateway_client is None
    finally:
        await controller.aclose()


def test_vad_noise_escape_flag_passed_to_recorder(qtbot, tmp_path: Path) -> None:
    settings = _settings(tmp_path, vad_noise_escape_enabled=False, gateway_url="", gateway_token="")
    settings.ensure_data_dirs()
    controller = ImaController(settings=settings, settings_path=settings.data_dir / "settings.json")
    qtbot.addWidget(controller.orb)
    qtbot.addWidget(controller.hud)
    qtbot.addWidget(controller.safety_sheet)
    qtbot.addWidget(controller.history_drawer)
    qtbot.addWidget(controller.tray.settings_dialog)
    qtbot.addWidget(controller.guide_overlay)
    try:
        assert controller.recorder.noise_escape_enabled is False
    finally:
        controller.stop()


def test_main_exits_cleanly_when_single_instance_lock_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ima.main as main_mod

    settings = _settings(tmp_path, gateway_url="", gateway_token="")
    settings.ensure_data_dirs()
    monkeypatch.setattr(main_mod, "load_settings", lambda: settings)

    class _HeldLock:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.released = False

        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            self.released = True

    monkeypatch.setattr(main_mod, "SingleInstanceLock", _HeldLock)
    assert main_mod.main([]) == 0
