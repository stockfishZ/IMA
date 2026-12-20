"""Unit tests for the zero-API-key OpenCodeClient CLI backend and Settings wiring."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from ima.client.gateway_client import GatewayUnavailableError
from ima.client.opencode_client import OpenCodeClient, normalize_opencode_model
from ima.config import ImaSettings
from ima.security.egress import EgressError, EgressPolicy
from ima.ui.tray_settings import TrayController


def test_normalize_opencode_model_adds_provider_prefix() -> None:
    assert normalize_opencode_model("deepseek-v4.1-flash-free") == "opencode/deepseek-v4.1-flash-free"
    assert normalize_opencode_model("opencode/mimo-v2.6-flash-free") == "opencode/mimo-v2.6-flash-free"
    assert normalize_opencode_model("") == "opencode/deepseek-v4.1-flash-free"


async def test_opencode_client_health_and_privacy_gate() -> None:
    client = OpenCodeClient(model="deepseek-v4.1-flash-free", executable="C:/fake/opencode.cmd")
    h = await client.health()
    assert h.status == "ok"
    assert h.vlm_model == "opencode/deepseek-v4.1-flash-free"
    assert "OpenCode" in h.gpu

    local_client = OpenCodeClient(
        executable="C:/fake/opencode.cmd",
        egress_policy=EgressPolicy(local_only=True),
    )
    with pytest.raises(EgressError):
        await local_client.health()

    missing_client = OpenCodeClient(executable="")
    with pytest.raises(GatewayUnavailableError):
        await missing_client.health()

    with pytest.raises(GatewayUnavailableError) as stt_exc:
        await client.transcribe(b"RIFFfake")
    assert stt_exc.value.status_code == 404


async def test_opencode_client_stream_chat_extracts_image_uses_devnull_and_cleans_up(monkeypatch) -> None:
    seen: dict[str, object] = {}
    img_bytes = b"\x89PNG\r\n\x1a\nFAKEPNG"
    b64 = base64.b64encode(img_bytes).decode("ascii")

    class FakeStdout:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = list(lines)

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

    class FakeStderr:
        async def read(self) -> bytes:
            return b""

    class FakeProc:
        def __init__(self, lines: list[bytes]) -> None:
            self.stdout = FakeStdout(lines)
            self.stderr = FakeStderr()
            self.returncode: int | None = None
            self.terminated = False

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        async def wait(self) -> int:
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    ndjson_lines = [
        (json.dumps({"type": "text", "part": {"text": "Solid blue."}}) + "\n").encode("utf-8"),
        (
            json.dumps({"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2}}}) + "\n"
        ).encode("utf-8"),
    ]

    async def fake_exec(*cmd, **kwargs):
        seen["cmd"] = list(cmd)
        seen["stdin"] = kwargs.get("stdin")
        if "--file" in cmd:
            f_path = Path(cmd[cmd.index("--file") + 1])
            seen["tmp_file"] = f_path
            seen["tmp_exists_during_call"] = f_path.is_file()
            seen["tmp_bytes"] = f_path.read_bytes()
        return FakeProc(ndjson_lines)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    client = OpenCodeClient(model="opencode/deepseek-v4.1-flash-free", executable="C:/fake/opencode.cmd")
    events = [
        ev
        async for ev in client.stream_chat(
            [
                {"role": "system", "content": "Be brief."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What color?"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                },
            ]
        )
    ]

    assert seen["stdin"] == asyncio.subprocess.DEVNULL
    assert seen["tmp_exists_during_call"] is True
    assert seen["tmp_bytes"] == img_bytes
    assert not Path(seen["tmp_file"]).exists()  # cleaned up in finally
    cmd = seen["cmd"]
    assert isinstance(cmd, list)
    assert "--standalone" in cmd and "--archived" in cmd and "--format" in cmd
    assert events == [
        {"type": "delta", "content": "Solid blue."},
        {"type": "done", "finish_reason": "stop", "usage": {"input": 10, "output": 2}},
    ]


async def test_opencode_client_abort_terminates_active_process(monkeypatch) -> None:
    started = asyncio.Event()

    class BlockingStdout:
        async def readline(self) -> bytes:
            started.set()
            await asyncio.sleep(5.0)
            return b""

    class FakeStderr:
        async def read(self) -> bytes:
            return b""

    class BlockingProc:
        def __init__(self) -> None:
            self.stdout = BlockingStdout()
            self.stderr = FakeStderr()
            self.returncode: int | None = None
            self.terminated = False

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        async def wait(self) -> int:
            return self.returncode or 0

    proc = BlockingProc()

    async def fake_exec(*_cmd, **_kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    client = OpenCodeClient(executable="C:/fake/opencode.cmd")

    task = asyncio.create_task(
        client.stream_chat([{"role": "user", "content": "hi"}]).__anext__()
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    client.abort()
    assert proc.terminated is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_settings_dialog_opencode_cli_mode_hides_url_token_and_saves_model(qtbot) -> None:
    settings = ImaSettings(backend_mode="opencode_cli", opencode_model="opencode/deepseek-v4.1-flash-free")
    tray = TrayController(settings=settings)
    qtbot.addWidget(tray.settings_dialog)
    try:
        dlg = tray.open_settings_dialog()
        assert dlg.backend_mode_combo.currentData() == "opencode_cli"
        assert dlg._opencode_group.isVisible()
        assert not dlg._gemini_group.isVisible()
        assert not dlg._gateway_group.isVisible()
        assert not dlg._colab_group.isVisible()
        assert not dlg.launch_btn.isVisible()

        dlg.opencode_model_combo.setCurrentText("opencode/mimo-v2.6-flash-free")
        with qtbot.waitSignal(tray.settings_updated, timeout=1000):
            qtbot.mouseClick(dlg.save_btn, Qt.MouseButton.LeftButton)
        assert settings.backend_mode == "opencode_cli"
        assert settings.opencode_model == "opencode/mimo-v2.6-flash-free"
    finally:
        tray.cleanup()
