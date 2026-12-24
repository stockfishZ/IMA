"""Integration & unit tests for Gemini Cloud backend, OpenAI-compatible routing, ChangeGate dedup, and Colab autoconnect fixes."""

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
from ima.audio.recorder import AudioRecorder, pcm16_to_wav
from ima.audio.tts import LocalTTS
from ima.audio.wake_word import WakeWordListener
from ima.client.gateway_client import GatewayClient
from ima.client.gemini_client import GeminiClient
from ima.client.session_monitor import SessionMonitor
from ima.config import ImaSettings, load_settings, save_settings
from ima.main import ImaController
from ima.memory.store import MemoryStore
from ima.models import GatewayHealth, WindowInfo
from ima.security.egress import EgressError, EgressPolicy
from ima.ui.tray_settings import format_sync_path_diagnostic
from ima.vision.capture import ScreenCapturer
from ima.vision.change_gate import ChangeGate
from ima.vision.privacy_guard import PrivacyGuard

FAKE_GEMINI_KEY = "AIzaSyTestFastCloudBackendKey1234567890"


class _FakeTTSBackend:
    name = "fake-tts"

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
    def __init__(self) -> None:
        super().__init__(sample_rate=16000)
        self._wav = pcm16_to_wav(b"\x01\x02" * 400, 16000)

    def record_until_silence(
        self,
        max_seconds: float = 12.0,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        return self._wav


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
        "allowed_project_roots": [str(tmp_path)],
        "allowed_read_roots": [str(tmp_path)],
    }
    base.update(overrides)
    return ImaSettings(**base)


def _make_controller(
    qtbot,
    tmp_path: Path,
    *,
    settings_overrides: dict[str, Any] | None = None,
    gateway_client: Any = None,
    frame_color: tuple[int, int, int] = (32, 48, 96),
) -> tuple[ImaController, dict[str, tuple[int, int, int]], dict[str, WindowInfo]]:
    color_box = {"color": frame_color}
    win_box = {
        "window": WindowInfo(
            hwnd=4242,
            process_name="XVIIx64.exe",
            title="RC_Filter.asc",
            rect=(100, 100, 900, 700),
        )
    }
    settings = _make_settings(tmp_path, **(settings_overrides or {}))
    settings.ensure_data_dirs()
    save_settings(settings, settings.data_dir / "settings.json")

    store = MemoryStore(settings.db_path)
    audit = AuditLogger(store, settings.audit_jsonl_path)
    privacy = PrivacyGuard(settings)
    policy = ActionPolicy(settings, privacy_guard=privacy)
    capturer = ScreenCapturer(
        settings,
        privacy,
        window_provider=lambda: win_box["window"],
        grab_fn=lambda _rect: Image.new("RGB", (640, 480), color=color_box["color"]),
        max_edge=settings.capture_max_edge,
    )
    executor = ActionExecutor(
        policy,
        audit,
        verify_foreground_fn=lambda _t: win_box["window"],
        sleep_fn=lambda _s: None,
        is_elevated_fn=lambda: False,
    )
    tts = LocalTTS(enabled=False, backends=[_FakeTTSBackend()])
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
        gateway_client=gateway_client,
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
    return controller, color_box, win_box


# ------------------------------------------- 1. Auto mode & env key safety ---


async def test_auto_mode_picks_gemini_client_from_env_without_saving_key(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)

    settings = _make_settings(tmp_path)
    assert settings.backend_mode == "auto"
    assert settings.resolve_gemini_api_key() == FAKE_GEMINI_KEY
    assert settings.effective_backend_mode() == "gemini"

    controller, _, _ = _make_controller(qtbot, tmp_path)
    try:
        assert isinstance(controller.gateway_client, GeminiClient)
        assert controller.gateway_client.model == "gemini-3.5-flash-lite"
        assert controller.gateway_client.stt_model == "gemini-3.5-flash-lite"
        # Startup orb stays offline until SessionMonitor confirms connectivity
        assert controller.orb.gpu_connected is False

        # Verify SettingsDialog shows env placeholder, never pre-fills env key, and never writes it to settings.json
        dlg = controller.tray.open_settings_dialog()
        assert dlg.gemini_key_input.text() == ""
        assert dlg.gemini_key_input.placeholderText() == "Using GEMINI_API_KEY from environment"
        qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        raw_saved = json.loads((controller.settings.data_dir / "settings.json").read_text(encoding="utf-8"))
        assert raw_saved["gemini_api_key"] == ""
        assert FAKE_GEMINI_KEY not in json.dumps(raw_saved)
        reloaded = load_settings(controller.settings.data_dir / "settings.json")
        assert reloaded.gemini_api_key == ""
    finally:
        await controller.aclose()


def test_effective_backend_mode_and_openai_compatible_routing(
    qtbot,
    tmp_path: Path,
) -> None:
    groq_settings = _make_settings(
        tmp_path,
        gateway_url="https://api.groq.com/openai/v1",
        gateway_token="gsk_test_1234567890",
    )
    assert groq_settings.effective_backend_mode() == "openai_compatible"

    colab_settings = _make_settings(
        tmp_path,
        gateway_url="https://demo.trycloudflare.com",
        gateway_token="colab-tok-256",
    )
    assert colab_settings.effective_backend_mode() == "colab"


async def test_controller_builds_openai_compatible_and_fallback_client(
    qtbot,
    tmp_path: Path,
) -> None:
    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "gateway_url": "https://api.groq.com/openai/v1",
            "gateway_token": "gsk_test_1234567890",
            "openai_stt_model": "whisper-large-v3",
        },
    )
    try:
        assert isinstance(controller.gateway_client, GatewayClient)
        assert controller.gateway_client.api_mode == "openai_compatible"
        assert controller.gateway_client.stt_model == "whisper-large-v3"
        assert controller.capturer._max_edge == 1280
    finally:
        await controller.aclose()

    # Fallback gateway kicks in when primary Gemini mode has no API key
    fb_controller, _, _ = _make_controller(
        qtbot,
        tmp_path / "fb",
        settings_overrides={
            "backend_mode": "gemini",
            "gemini_api_key": "",
            "fallback_gateway_url": "https://openrouter.ai/api/v1",
            "fallback_gateway_token": "or_key_1234567890",
        },
    )
    try:
        assert isinstance(fb_controller.gateway_client, GatewayClient)
        assert fb_controller.gateway_client.api_mode == "openai_compatible"
        assert fb_controller.gateway_client.base_url == "https://openrouter.ai/api/v1"
    finally:
        await fb_controller.aclose()


# ------------------------------------------- 2. local_only_privacy blocking ---


async def test_local_only_privacy_blocks_gemini_and_cloud_egress(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)

    settings = _make_settings(
        tmp_path,
        backend_mode="auto",
        local_only_privacy=True,
        gateway_url="https://api.groq.com/openai/v1",
        gateway_token="gsk_test_1234567890",
    )
    policy = EgressPolicy.from_settings(settings)
    assert policy.local_only is True
    assert "generativelanguage.googleapis.com" not in policy.allowed_gateway_hosts
    with pytest.raises(EgressError):
        policy.check_gateway_url("https://generativelanguage.googleapis.com/v1beta")
    with pytest.raises(EgressError):
        GeminiClient(FAKE_GEMINI_KEY, egress_policy=policy)

    # Explicit backend_mode="gemini" with local_only_privacy=True must still be blocked
    explicit_settings = _make_settings(tmp_path, backend_mode="gemini", local_only_privacy=True)
    explicit_policy = EgressPolicy.from_settings(explicit_settings)
    assert explicit_policy.local_only is True
    with pytest.raises(EgressError):
        GeminiClient(FAKE_GEMINI_KEY, egress_policy=explicit_policy)

    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={"backend_mode": "gemini", "local_only_privacy": True},
    )
    try:
        assert controller.gateway_client is None
        assert controller.orb.gpu_connected is False
    finally:
        await controller.aclose()


# ----------------------- 3. Colab Drive sync, bare ID & trailing-slash fixes ---


async def test_linux_drive_sync_path_translation_and_trailing_slash_normalization(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drive_root = tmp_path / "MockGDrive"
    sync_file = drive_root / "IMA" / "gateway_endpoint.json"
    sync_file.parent.mkdir(parents=True)
    sync_file.write_text(
        json.dumps(
            {
                "gateway_url": "https://synced-colab.trycloudflare.com/",
                "gateway_token": "tok-sync-256",
                "vlm_model": "Qwen/Qwen2.5-VL-7B-Instruct-AWQ",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("ima.main._drive_sync_candidate_roots", lambda: [drive_root])

    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "colab",
            "gateway_sync_file": "/content/drive/MyDrive/IMA/gateway_endpoint.json",
        },
    )
    try:
        assert controller.check_gateway_sync_file() is True
        assert controller.settings.gateway_url == "https://synced-colab.trycloudflare.com"
        assert controller.settings.gateway_token == "tok-sync-256"
        assert isinstance(controller.gateway_client, GatewayClient)

        # Touch mtime with trailing-slash variant -> must NOT trigger redundant reconnect
        old_client = controller.gateway_client
        sync_file.write_text(
            json.dumps(
                {
                    "gateway_url": "https://synced-colab.trycloudflare.com/",
                    "gateway_token": "tok-sync-256",
                }
            ),
            encoding="utf-8",
        )
        # Pretend orb is connected so offline re-poll branch does not fire
        controller.orb.set_gpu_connected(True)
        assert controller.check_gateway_sync_file(force=True) is False
        assert controller.gateway_client is old_client
    finally:
        await controller.aclose()


async def test_linux_drive_sync_missing_file_surfaces_helpful_diagnostic(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ima.main._drive_sync_candidate_roots", lambda: [tmp_path / "AbsentDrive"])
    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "colab",
            "gateway_sync_file": "/content/drive/MyDrive/IMA/gateway_endpoint.json",
        },
    )
    try:
        hint = controller._sync_file_diagnostic_hint()
        assert r"G:\My Drive\IMA\gateway_endpoint.json" in hint
        assert "Gemini Cloud" in hint
        assert hint == format_sync_path_diagnostic("/content/drive/MyDrive/IMA/gateway_endpoint.json")
    finally:
        await controller.aclose()


async def test_bare_colab_id_url_repair(
    qtbot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("ima.main.webbrowser.open", lambda u: opened.append(u) or True)

    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={"colab_notebook_url": "1XLUoNWwE3na4WVX6eUyjPgiu5LPenURA"},
    )
    try:
        assert controller.open_colab_notebook() is True
        assert opened == ["https://colab.research.google.com/drive/1XLUoNWwE3na4WVX6eUyjPgiu5LPenURA"]
    finally:
        await controller.aclose()


# ---------------------------------------------- 4. ChangeGate image dedup ---


async def test_changegate_dedup_omits_duplicate_image_for_same_window_unless_explicit(
    qtbot,
    tmp_path: Path,
) -> None:
    seen_current_turn_has_image: list[bool] = []
    seen_any_image_in_payload: list[bool] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/chat/completions":
            body = json.loads(req.content.decode("utf-8"))
            last_msg = body["messages"][-1]
            last_has_img = isinstance(last_msg.get("content"), list) and any(
                p.get("type") == "image_url" for p in last_msg["content"]
            )
            any_img = any(
                isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
                for m in body["messages"]
            )
            seen_current_turn_has_image.append(last_has_img)
            seen_any_image_in_payload.append(any_img)
            sse = (
                'data: {"choices":[{"delta":{"content":"Got it."}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    settings = _make_settings(
        tmp_path,
        backend_mode="colab",
        gateway_url="https://colab.example.com",
        gateway_token="tok-256",
    )
    mock_gw = GatewayClient(settings, transport=httpx.MockTransport(handler))
    controller, _color_box, _win_box = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "colab",
            "gateway_url": "https://colab.example.com",
            "gateway_token": "tok-256",
        },
        gateway_client=mock_gw,
    )
    # Use a fixed monotonic clock so heartbeat_s=2.0 does not expire between turns
    controller.change_gate = ChangeGate(threshold=1.5, heartbeat_s=10.0, clock_fn=lambda: 100.0)
    try:
        # Turn 1: first screen capture -> current turn attaches image
        await controller.submit_prompt("What is R2 set to here?", capture_screen=True)
        # Turn 2: identical pixels & same window, follow-up question -> omit duplicate image on current turn
        await controller.submit_prompt("What happens if I double it?", capture_screen=True)
        # Turn 3: user explicitly asks to re-check/look at the screen -> re-attach image
        await controller.submit_prompt("Re-check the screen for R2", capture_screen=True)

        assert seen_current_turn_has_image == [True, False, True]
        # Hot screen history from Turn 1 is still present in Turn 2 context
        assert seen_any_image_in_payload == [True, True, True]
    finally:
        await controller.aclose()


# --------------------- 5. Live backend switching & SessionMonitor CCU skip ---


async def test_live_settings_backend_switching_and_session_monitor_skips_cloud_ccu_nudge(
    qtbot,
    tmp_path: Path,
) -> None:
    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "colab",
            "gateway_url": "https://demo.trycloudflare.com",
            "gateway_token": "colab-tok-256",
        },
    )
    try:
        assert isinstance(controller.gateway_client, GatewayClient)
        assert controller.gateway_client.api_mode == "colab"
        assert controller.orb.gpu_connected is False

        # Live switch via SettingsDialog UI to Gemini Cloud
        dlg = controller.tray.open_settings_dialog()
        gemini_idx = dlg.backend_mode_combo.findData("gemini")
        assert gemini_idx >= 0
        dlg.backend_mode_combo.setCurrentIndex(gemini_idx)
        dlg.gemini_model_input.setText("gemini-2.5-pro")
        dlg.gemini_key_input.setText(FAKE_GEMINI_KEY)
        qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)

        assert isinstance(controller.gateway_client, GeminiClient)
        assert controller.gateway_client.model == "gemini-2.5-pro"
        assert controller.session_monitor._client is controller.gateway_client

        # Verify SessionMonitor skips Colab CCU idle nudge for GeminiClient & OpenAI-compatible Cloud
        warned: list[int] = []
        now = [1000.0]

        def gemini_handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"name": "models/gemini-2.5-pro"})

        mock_gemini = GeminiClient(
            FAKE_GEMINI_KEY,
            model="gemini-2.5-pro",
            transport=httpx.MockTransport(gemini_handler),
        )
        try:
            mon = SessionMonitor(
                mock_gemini,
                controller.settings,
                clock=lambda: now[0],
                on_health=controller._on_health_update,
                on_idle_warning=warned.append,
            )
            assert await mon.poll_once() is True
            assert controller.orb.gpu_connected is True
            assert "Cloud" in (mon.last_health.gpu if mon.last_health else "")
            now[0] += 30 * 60
            assert mon.check_idle() is False
            assert warned == []
        finally:
            await mock_gemini.close()

        # Also verify OpenAI-compatible cloud skips CCU nudge
        groq_settings = _make_settings(
            tmp_path,
            gateway_url="https://api.groq.com/openai/v1",
            gateway_token="gsk_test_1234567890",
        )
        mock_groq = GatewayClient(
            groq_settings,
            api_mode="openai_compatible",
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"data": [{"id": "llama-4-scout"}]})
            ),
        )
        try:
            mon_groq = SessionMonitor(
                mock_groq,
                groq_settings,
                clock=lambda: now[0],
                on_idle_warning=warned.append,
            )
            assert await mon_groq.poll_once() is True
            now[0] += 30 * 60
            assert mon_groq.check_idle() is False
            assert warned == []
        finally:
            await mock_groq.aclose()

        # Verify Colab backend STILL fires CCU nudge after 20 minutes
        colab_settings = _make_settings(
            tmp_path,
            gateway_url="https://demo.trycloudflare.com",
            gateway_token="colab-tok-256",
        )
        mock_colab = GatewayClient(
            colab_settings,
            api_mode="colab",
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json=GatewayHealth(
                        status="ok",
                        gpu="NVIDIA L4",
                        vram_free_mb=12000,
                        vlm_model="Qwen",
                        stt_model="whisper",
                        context_limit=32768,
                    ).model_dump(),
                )
            ),
        )
        try:
            mon_colab = SessionMonitor(
                mock_colab,
                colab_settings,
                clock=lambda: now[0],
                on_idle_warning=warned.append,
            )
            assert await mon_colab.poll_once() is True
            now[0] += 21 * 60
            assert mon_colab.check_idle() is True
            assert warned == [20]
        finally:
            await mock_colab.aclose()

        # Live switch back to OpenAI-Compatible Cloud via apply_settings()
        controller.settings.backend_mode = "openai_compatible"
        controller.settings.gateway_url = "https://api.groq.com/openai/v1"
        controller.settings.gateway_token = "gsk_test_1234567890"
        controller.settings.capture_max_edge = 1440
        controller.apply_settings()
        await asyncio.sleep(0)
        assert isinstance(controller.gateway_client, GatewayClient)
        assert controller.gateway_client.api_mode == "openai_compatible"
        assert controller.capturer._max_edge == 1440
    finally:
        await controller.aclose()


def test_egress_policy_includes_gemini_and_fallback_and_main_configures_scrubbed_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging
    import ima.main as main_mod

    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    settings = _make_settings(
        tmp_path,
        backend_mode="auto",
        gateway_url="https://gw.trycloudflare.com",
        fallback_gateway_url="https://fb.openrouter.ai/api/v1",
    )
    policy = EgressPolicy.from_settings(settings)
    assert "gw.trycloudflare.com" in policy.allowed_gateway_hosts
    assert "fb.openrouter.ai" in policy.allowed_gateway_hosts
    assert "generativelanguage.googleapis.com" in policy.allowed_gateway_hosts
    assert policy.check_gateway_url("https://generativelanguage.googleapis.com/v1beta") == (
        "https://generativelanguage.googleapis.com/v1beta"
    )

    # Verify main() wires configure_file_logging and scrubs GEMINI_API_KEY before exiting on lock held
    settings.ensure_data_dirs()
    monkeypatch.setattr(main_mod, "load_settings", lambda: settings)

    class _HeldLock:
        def __init__(self, path: Path) -> None:
            self.path = path

        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(main_mod, "SingleInstanceLock", _HeldLock)
    root_logger = logging.getLogger()
    before_handlers = list(root_logger.handlers)
    try:
        assert main_mod.main([]) == 0

        log_file = settings.data_dir / "logs" / "ima.log"
        assert log_file.is_file()
        logging.getLogger("ima.test_fast_cloud_backend").info("Gemini key leak test: %s", FAKE_GEMINI_KEY)
        for h in root_logger.handlers:
            h.flush()
        log_text = log_file.read_text(encoding="utf-8")
        assert FAKE_GEMINI_KEY not in log_text
        assert "[REDACTED]" in log_text
    finally:
        for h in list(root_logger.handlers):
            if h not in before_handlers:
                root_logger.removeHandler(h)
                h.close()


async def test_controller_annotate_screen_round2_forwards_thought_signature(
    qtbot,
    tmp_path: Path,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "streamGenerateContent" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                sse_payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "annotate_screen",
                                            "args": {
                                                "coordinate_space": "norm1000",
                                                "annotations": [
                                                    {"kind": "point", "x": 500, "y": 500, "label": "Here"}
                                                ],
                                            },
                                        },
                                        "thoughtSignature": "sig-controller-e2e-xyz",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            else:
                sse_payload = {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "I pointed right at it."}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            sse = f"data: {json.dumps(sse_payload)}\n\n".encode("utf-8")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    gemini_client = GeminiClient(FAKE_GEMINI_KEY, transport=httpx.MockTransport(handler))
    controller, _color_box, _win_box = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={"backend_mode": "gemini", "guide_overlay_enabled": True},
        gateway_client=gemini_client,
    )
    try:
        reply = await controller.submit_prompt("Point to the center", capture_screen=True)
        assert reply is not None
        assert reply.text == "I pointed right at it."
        assert len(seen_bodies) == 2
        model_parts = seen_bodies[1]["contents"][1]["parts"]
        assert model_parts[0]["thoughtSignature"] == "sig-controller-e2e-xyz"
        assert model_parts[0]["functionCall"]["name"] == "annotate_screen"
        assert len(controller.guide_overlay.annotations) == 1
    finally:
        await controller.aclose()


async def test_controller_element_id_and_inspect_region_flow(
    qtbot,
    tmp_path: Path,
) -> None:
    from ima.vision.ui_elements import UIElement, UIElementTable

    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if "streamGenerateContent" in str(req.url):
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                sse_payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "inspect_region",
                                            "args": {"box_2d": [40, 420, 100, 520], "reason": "Check Component icon"},
                                        },
                                        "thoughtSignature": "sig-inspect-1",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            elif len(seen_bodies) == 2:
                sse_payload = {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "annotate_screen",
                                            "args": {
                                                "annotations": [
                                                    {"type": "box", "element_id": "#24", "label": "Component (F2)"}
                                                ]
                                            },
                                        },
                                        "thoughtSignature": "sig-annotate-2",
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            else:
                sse_payload = {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "Highlighted Component (F2)."}]},
                            "finishReason": "STOP",
                        }
                    ]
                }
            sse = f"data: {json.dumps(sse_payload)}\n\n".encode("utf-8")
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(404)

    gemini_client = GeminiClient(FAKE_GEMINI_KEY, transport=httpx.MockTransport(handler))
    controller, _color_box, _win_box = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={"backend_mode": "gemini", "guide_overlay_enabled": True},
        gateway_client=gemini_client,
    )
    try:
        cap = controller.capturer.capture_foreground(save=False)
        cap.ui_elements = UIElementTable(
            [UIElement(id="#24", role="Button", name="Component", rect=(910, 59, 39, 39))]
        )
        cap.dpi_scale = 1.25

        reply = await controller.submit_prompt("Show me the Component button", capture=cap)
        assert reply is not None
        assert reply.text == "Highlighted Component (F2)."
        assert len(seen_bodies) == 3

        # Final user message context contains the Visible UI controls table (not systemInstruction)
        sys_text = seen_bodies[0]["systemInstruction"]["parts"][0]["text"]
        assert "#24 [Button] Component" not in sys_text
        r1_user_text = "\n".join(
            p.get("text", "") for p in seen_bodies[0]["contents"][-1]["parts"] if "text" in p
        )
        assert "#24 [Button] Component" in r1_user_text

        # Round 2 received both functionResponse and zoomed native crop inlineData
        r2_user_parts = seen_bodies[1]["contents"][-1]["parts"]
        assert any("functionResponse" in p for p in r2_user_parts)
        assert any("inlineData" in p for p in r2_user_parts)

        # Overlay snapped to exact physical-to-DIP coordinates (910/1.25, 59/1.25, 39/1.25, 39/1.25)
        anns = controller.guide_overlay.annotations
        assert len(anns) == 1
        assert abs(anns[0].x - 728.0) < 1e-6
        assert abs(anns[0].y - 47.2) < 1e-6
        assert abs(anns[0].w - 31.2) < 1e-6
        assert abs(anns[0].h - 31.2) < 1e-6
    finally:
        await controller.aclose()


async def test_deepseek_host_autodetect_and_stt_fallback(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    s_oc = _make_settings(tmp_path, gateway_url="https://opencode.ai/zen/v1", backend_mode="auto")
    assert s_oc.effective_backend_mode() == "colab"

    s_ds = _make_settings(tmp_path, gateway_url="https://api.deepseek.com/v1", backend_mode="auto")
    assert s_ds.effective_backend_mode() == "openai_compatible"

    # Active OpenAI-compatible client returns HTTP 404 on /audio/transcriptions -> falls back to Gemini STT
    from ima.client.gateway_client import GatewayUnavailableError

    class NoSttClient:
        api_mode = "openai_compatible"

        def abort(self) -> None:
            pass

        async def transcribe(self, wav_bytes: bytes, prompt: str = "", language: str = "en") -> str:
            raise GatewayUnavailableError("HTTP 404", kind="http_error", status_code=404)

        async def close(self) -> None:
            pass

        async def aclose(self) -> None:
            pass

    seen_stt: list[str] = []

    class FakeGeminiStt:
        def __init__(self, api_key: str, **kwargs) -> None:
            seen_stt.append(api_key)

        async def transcribe(self, wav_bytes: bytes, prompt: str = "", language: str = "en") -> str:
            return "Show me R1"

        async def close(self) -> None:
            seen_stt.append("closed")

    import ima.main as main_mod

    monkeypatch.setattr(main_mod, "GeminiClient", FakeGeminiStt)

    controller, _, _ = _make_controller(
        qtbot,
        tmp_path,
        settings_overrides={
            "backend_mode": "openai_compatible",
            "gateway_url": "https://api.deepseek.com/v1",
            "gateway_token": "ds-test-token",
            "vlm_model": "deepseek-flash",
            "gemini_api_key": FAKE_GEMINI_KEY,
            "local_only_privacy": False,
        },
        gateway_client=NoSttClient(),
    )
    try:
        text = await controller._transcribe_voice(b"RIFFfake")
        assert text == "Show me R1"
        assert seen_stt == [FAKE_GEMINI_KEY]

        # Cached fallback _stt_client is reused across subsequent calls
        text2 = await controller._transcribe_voice(b"RIFFfake")
        assert text2 == "Show me R1"
        assert seen_stt == [FAKE_GEMINI_KEY]

        # Strict local-only privacy MUST block cloud STT fallback
        seen_stt.clear()
        controller.settings.local_only_privacy = True
        with pytest.raises(GatewayUnavailableError):
            await controller._transcribe_voice(b"RIFFfake")
        assert seen_stt == []

        # Non-Colab mode must never leak Linux Colab Drive sync path hints
        controller.settings.backend_mode = "openai_compatible"
        controller.settings.gateway_sync_file = "/content/drive/MyDrive/IMA/gateway_endpoint.json"
        assert controller._sync_file_diagnostic_hint() == ""

        # sync_gateway_from_drive_now runs cleanly and returns a bool
        sync_res = controller.sync_gateway_from_drive_now()
        assert isinstance(sync_res, bool)
    finally:
        await controller.aclose()
    assert seen_stt == ["closed"]


def test_resolve_opencode_auth_key_and_gateway_token(tmp_path: Path, monkeypatch) -> None:
    from ima.config import resolve_opencode_auth_key

    for env_var in ("OPENCODE_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "opencode": {"type": "api", "key": "oc-from-auth-json"},
                "deepseek": {"type": "api", "key": "ds-from-auth-json"},
                "openrouter": {"type": "api", "key": "or-from-auth-json"},
                "google": {"type": "oauth", "access": "should-be-ignored"},
            }
        ),
        encoding="utf-8",
    )

    assert resolve_opencode_auth_key("deepseek", auth_path=auth_file) == "ds-from-auth-json"
    assert resolve_opencode_auth_key("openrouter", auth_path=auth_file) == "or-from-auth-json"
    assert resolve_opencode_auth_key("google", auth_path=auth_file) == ""  # oauth != api
    assert resolve_opencode_auth_key("missing", auth_path=auth_file) == ""

    s_ds = _make_settings(tmp_path, gateway_url="https://api.deepseek.com/v1", gateway_token="")
    assert s_ds.resolve_gateway_token(auth_path=auth_file) == "ds-from-auth-json"

    s_oc = _make_settings(tmp_path, gateway_url="https://opencode.ai/zen/v1", gateway_token="")
    assert s_oc.resolve_gateway_token(auth_path=auth_file) == ""

    # Explicit token always wins over auth.json
    s_explicit = _make_settings(tmp_path, gateway_url="https://api.deepseek.com/v1", gateway_token="explicit-tok")
    assert s_explicit.resolve_gateway_token(auth_path=auth_file) == "explicit-tok"


def test_legacy_opencode_cli_backend_mode_coerces_to_auto_and_takeover_defaults(tmp_path: Path) -> None:
    direct = _make_settings(
        tmp_path,
        backend_mode="opencode_cli",
        opencode_model="opencode/deepseek-v4.1-flash-free",
    )
    assert direct.backend_mode == "auto"
    assert not hasattr(direct, "opencode_model")
    assert direct.takeover_esc_window_s == 1.0
    assert direct.takeover_motion_events == 3
    assert direct.takeover_motion_window_s == 0.25
    assert direct.takeover_motion_jitter_px == 8
    assert direct.takeover_ignore_modifier_keys is True

    settings_file = tmp_path / "legacy_settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "backend_mode": "opencode_cli",
                "opencode_model": "opencode/nemotron-3.5-super-vl-free",
            }
        ),
        encoding="utf-8",
    )
    loaded = load_settings(settings_file)
    assert loaded.backend_mode == "auto"
    assert not hasattr(loaded, "opencode_model")
