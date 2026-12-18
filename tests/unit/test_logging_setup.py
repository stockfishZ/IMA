"""Unit tests for secret-scrubbed rotating file logging and ScreenCapturer profiles."""

from __future__ import annotations

import io
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from ima.config import ImaSettings
from ima.models import WindowInfo
from ima.security.logging_setup import (
    RedactingFilter,
    configure_file_logging,
    update_log_redaction_secrets,
)
from ima.security.redact import MARK
from ima.vision.capture import MAX_EDGE, WEBP_QUALITY, ScreenCapturer
from ima.vision.privacy_guard import PrivacyGuard


@pytest.fixture(autouse=True)
def _cleanup_root_file_handlers():
    """Remove and close any RotatingFileHandlers added during a test."""
    root = logging.getLogger()
    before_handlers = list(root.handlers)
    before_level = root.level
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in before_handlers:
                root.removeHandler(handler)
                try:
                    handler.flush()
                finally:
                    handler.close()
        root.setLevel(before_level)


def test_configure_file_logging_creates_file_and_rotates(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_path = configure_file_logging(
        log_dir,
        level=logging.INFO,
        max_bytes=220,
        backup_count=2,
    )

    assert log_path == log_dir / "ima.log"
    assert log_path.exists()

    logger = logging.getLogger("ima.test.rotation")
    for idx in range(25):
        logger.info("log-entry-%02d payload=%s", idx, "x" * 40)

    for handler in logging.getLogger().handlers:
        handler.flush()

    assert log_path.exists()
    assert (log_dir / "ima.log.1").exists()
    assert (log_dir / "ima.log.2").exists()
    assert not (log_dir / "ima.log.3").exists()


def test_configure_file_logging_is_idempotent(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    path1 = configure_file_logging(log_dir, extra_secrets=["tok_initial_1234"])
    path2 = configure_file_logging(log_dir)
    path3 = configure_file_logging(log_dir, level=logging.DEBUG, extra_secrets=["tok_updated_5678"])

    assert path1 == path2 == path3 == log_dir / "ima.log"

    matching = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, RotatingFileHandler)
        and Path(h.baseFilename).resolve() == path1.resolve()
    ]
    assert len(matching) == 1
    assert matching[0].level == logging.DEBUG

    logger = logging.getLogger("ima.test.idempotent")
    logger.debug("debug token tok_updated_5678 visible_tag")
    matching[0].flush()

    content = path1.read_text(encoding="utf-8")
    assert "visible_tag" in content
    assert "tok_updated_5678" not in content
    assert MARK in content


def test_redacts_api_keys_tokens_and_runtime_secrets_in_file_logs(tmp_path: Path) -> None:
    log_path = configure_file_logging(
        tmp_path,
        level=logging.INFO,
        extra_secrets=["custom_gw_secret_alpha"],
    )
    logger = logging.getLogger("ima.test.redact")

    logger.info("Authorization: Bearer tok_super_secret_999")
    logger.info("Provider key %s and extra %s count=%d", "sk-proj-abc123def456ghi789", "custom_gw_secret_alpha", 7)
    logger.info("Dict arg key=%(k)s", {"k": "hf_AbCdEfGhIjKlMnOpQrStUvWxYz"})

    update_log_redaction_secrets(["rotated_runtime_token_xyz"])
    logger.info("Rotated secret rotated_runtime_token_xyz in message")

    for handler in logging.getLogger().handlers:
        handler.flush()

    text = log_path.read_text(encoding="utf-8")
    assert "tok_super_secret_999" not in text
    assert "sk-proj-abc123def456ghi789" not in text
    assert "custom_gw_secret_alpha" not in text
    assert "hf_AbCdEfGhIjKlMnOpQrStUvWxYz" not in text
    assert "rotated_runtime_token_xyz" not in text

    lines = text.splitlines()
    assert f"Authorization: Bearer {MARK}" in lines[0]
    assert f"Provider key {MARK} and extra {MARK} count=7" in lines[1]
    assert f"Dict arg key={MARK}" in lines[2]
    assert f"Rotated secret {MARK} in message" in lines[3]


def test_redacts_exception_tracebacks_and_exc_text(tmp_path: Path) -> None:
    log_path = configure_file_logging(
        tmp_path,
        level=logging.ERROR,
        extra_secrets=["my_runtime_gateway_tok"],
    )
    logger = logging.getLogger("ima.test.exc")

    try:
        raise RuntimeError(
            "Upstream failed with Authorization: Bearer secret_in_traceback_123 "
            "and token my_runtime_gateway_tok and sk-ant-api03-abcdef1234567890"
        )
    except RuntimeError:
        logger.exception("Request failed while calling gateway %s", "hf_SecretTokenValue12345678")

    for handler in logging.getLogger().handlers:
        handler.flush()

    text = log_path.read_text(encoding="utf-8")
    assert "secret_in_traceback_123" not in text
    assert "my_runtime_gateway_tok" not in text
    assert "sk-ant-api03-abcdef1234567890" not in text
    assert "hf_SecretTokenValue12345678" not in text
    assert "RuntimeError:" in text
    assert MARK in text


def test_redacting_filter_scrubs_msg_args_and_preformatted_exc_text() -> None:
    flt = RedactingFilter(extra_secrets=["extra_tok_42"])
    record = logging.LogRecord(
        name="ima.test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Bearer %s",
        args=("short",),
        exc_info=None,
    )
    record.exc_text = "Traceback: key=extra_tok_42 and sk-proj-1234567890abcdef"

    assert flt.filter(record) is True
    assert record.getMessage() == f"Bearer {MARK}"
    assert "extra_tok_42" not in record.exc_text
    assert "sk-proj-1234567890abcdef" not in record.exc_text
    assert MARK in record.exc_text

    flt.update_extra_secrets(["updated_tok_99"])
    record2 = logging.LogRecord(
        name="ima.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="token updated_tok_99 status=%d",
        args=(502,),
        exc_info=None,
    )
    assert flt.filter(record2) is True
    assert record2.msg == f"token {MARK} status=%d"
    assert record2.args == (502,)
    assert record2.getMessage() == f"token {MARK} status=502"


# ------------------------------------------------ ScreenCapturer profile ---


def _make_detailed_image(size: tuple[int, int]) -> Image.Image:
    img = Image.new("RGB", size, (25, 35, 55))
    draw = ImageDraw.Draw(img)
    for x in range(0, size[0], 24):
        draw.line([(x, 0), (x, size[1])], fill=((x * 7) % 255, 180, 90), width=2)
    for y in range(0, size[1], 24):
        draw.line([(0, y), (size[0], y)], fill=(200, (y * 5) % 255, 220), width=2)
    return img


def _capturer_deps(tmp_path: Path, image_size: tuple[int, int]):
    settings = ImaSettings(
        data_dir=tmp_path,
        db_path=tmp_path / "ima.db",
        screenshots_dir=tmp_path / "screenshots",
        audit_jsonl_path=tmp_path / "logs" / "audit.jsonl",
    )
    guard = PrivacyGuard(settings)
    win = WindowInfo(hwnd=777, process_name="LTspice.exe", title="Buck.asc", rect=(0, 0, 1920, 1080))
    source = _make_detailed_image(image_size)
    return settings, guard, lambda: win, lambda _rect: source.copy()


def test_screen_capturer_custom_profile_and_set_capture_profile(tmp_path: Path) -> None:
    settings, guard, win_provider, grab_fn = _capturer_deps(tmp_path, (2000, 1000))

    assert MAX_EDGE == 1440
    assert WEBP_QUALITY == 85

    cap = ScreenCapturer(
        settings,
        guard,
        window_provider=win_provider,
        grab_fn=grab_fn,
        max_edge=800,
        webp_quality=95,
    )
    res_high = cap.capture_foreground(save=False)
    assert (res_high.width, res_high.height) == (800, 400)
    assert res_high.mime_type == "image/webp"
    assert Image.open(io.BytesIO(res_high.image_bytes)).size == (800, 400)

    # Update max_edge only (preserve webp_quality=95), then update both with lower quality
    cap.set_capture_profile(600)
    assert cap._max_edge == 600
    assert cap._webp_quality == 95
    res_600 = cap.capture_foreground(save=False)
    assert (res_600.width, res_600.height) == (600, 300)

    cap.set_capture_profile(800, webp_quality=20)
    assert cap._max_edge == 800
    assert cap._webp_quality == 20
    res_low = cap.capture_foreground(save=False)
    assert (res_low.width, res_low.height) == (800, 400)
    assert len(res_low.image_bytes) < len(res_high.image_bytes)

    with pytest.raises(ValueError):
        cap.set_capture_profile(0)
