"""Unit tests for 6-stage `TurnClock`, scrubbed `TelemetryLogger`, and `summarize_telemetry`."""

from __future__ import annotations

import json
from codecs import BOM_UTF8
from pathlib import Path

import pytest

from ima.telemetry.clock import ALL_METRICS, STAGES, TelemetryLogger, TurnClock, summarize_telemetry


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += seconds
        return self.t


def test_turn_clock_measures_all_six_stages_and_total() -> None:
    fake = _FakeClock(10.0)
    clock = TurnClock(
        turn_id="t1",
        session_id="s1",
        fast_path=False,
        screen_changed=True,
        clock_fn=fake,
    )
    clock.mark_capture_start()
    fake.advance(0.025)
    clock.mark_capture_done()

    clock.mark_stt_start()
    fake.advance(0.110)
    clock.mark_stt_done()

    clock.mark_request_sent()
    fake.advance(0.045)
    clock.mark_headers_received()
    fake.advance(0.180)
    clock.mark_first_token()

    clock.mark_dispatch_start()
    fake.advance(0.012)
    clock.mark_dispatch_done()

    clock.mark_tts_start()
    fake.advance(0.095)
    clock.mark_tts_first_audio()
    clock.finish()

    c = clock.clocks()
    assert set(c.keys()) == set(ALL_METRICS)
    assert c["capture_ms"] == pytest.approx(25.0)
    assert c["stt_ms"] == pytest.approx(110.0)
    assert c["transport_ms"] == pytest.approx(45.0)
    assert c["inference_ms"] == pytest.approx(180.0)
    assert c["dispatch_ms"] == pytest.approx(12.0)
    assert c["tts_first_audio_ms"] == pytest.approx(95.0)
    assert c["total_ms"] == pytest.approx(467.0)

    rec = clock.to_dict()
    assert rec["turn_id"] == "t1"
    assert rec["fast_path"] is False
    assert rec["screen_changed"] is True
    assert "total=467" in clock.format()


def test_turn_clock_context_manager_and_record_stage() -> None:
    fake = _FakeClock(0.0)
    clock = TurnClock(fast_path=True, screen_changed=None, clock_fn=fake)
    with clock.stage("dispatch"):
        fake.advance(0.0012)
    clock.record_stage("tts_first_audio_ms", 34.5)
    c = clock.clocks()
    assert c["dispatch_ms"] == pytest.approx(1.2)
    assert c["tts_first_audio_ms"] == pytest.approx(34.5)
    assert c["transport_ms"] is None
    assert c["inference_ms"] is None
    assert c["total_ms"] == pytest.approx(35.7)


def test_telemetry_logger_scrubs_secrets_before_writing_jsonl(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "telemetry.jsonl"
    logger = TelemetryLogger(log_path, extra_secrets=("my_gateway_secret_value",))

    clock = TurnClock(turn_id="t_sec", fast_path=True, screen_changed=False)
    clock.record_stage("dispatch_ms", 1.1)
    written = logger.record(
        clock,
        error="Authorization: Bearer tok_supersecret999 failed at https://u:pw@gw.example.com?key=abc123",
        raw_secret="my_gateway_secret_value",
        nested=["sk-proj-secret1234567890"],
    )
    assert written is not None
    raw_file = log_path.read_text(encoding="utf-8")
    assert "tok_supersecret999" not in raw_file
    assert "my_gateway_secret_value" not in raw_file
    assert "sk-proj-secret1234567890" not in raw_file
    assert "abc123" not in raw_file
    assert ":pw@" not in raw_file

    parsed = json.loads(raw_file.strip())
    assert parsed["turn_id"] == "t_sec"
    assert parsed["fast_path"] is True
    assert parsed["screen_changed"] is False


def test_summarize_telemetry_stats_and_resilience(tmp_path: Path) -> None:
    log_path = tmp_path / "telemetry.jsonl"
    missing = summarize_telemetry(log_path)
    assert missing["count"] == 0
    for stage in STAGES:
        assert missing["stages"][stage]["p50"] is None

    logger = TelemetryLogger(log_path)
    samples = [
        (10.0, 100.0, 30.0, 150.0, 5.0, 80.0, 375.0, False, True),
        (20.0, 200.0, 50.0, 250.0, 15.0, 120.0, 655.0, False, True),
        (30.0, 300.0, None, None, 1.0, 40.0, 371.0, True, False),
    ]
    for idx, (cap, stt, tr, inf, disp, tts, tot, fast, chg) in enumerate(samples):
        c = TurnClock(turn_id=f"t{idx}", fast_path=fast, screen_changed=chg)
        c.record_stage("capture_ms", cap)
        c.record_stage("stt_ms", stt)
        if tr is not None:
            c.record_stage("transport_ms", tr)
        if inf is not None:
            c.record_stage("inference_ms", inf)
        c.record_stage("dispatch_ms", disp)
        c.record_stage("tts_first_audio_ms", tts)
        c.record_stage("total_ms", tot)
        logger.record(c)

    logger.log_event("heartbeat", status="ok")

    # Prepend UTF-8 BOM and append a truncated line to verify resilience
    content = BOM_UTF8 + log_path.read_bytes() + b'{"type":"turn","capture_ms":999'
    log_path.write_bytes(content)

    summary = summarize_telemetry(log_path)
    assert summary["count"] == 3
    assert summary["fast_path_count"] == 1
    assert summary["screen_changed_count"] == 2
    assert summary["skipped_lines"] == 1

    cap_stats = summary["stages"]["capture_ms"]
    assert cap_stats["count"] == 3
    assert cap_stats["p50"] == pytest.approx(20.0)
    assert cap_stats["p95"] == pytest.approx(29.0)
    assert cap_stats["mean"] == pytest.approx(20.0)
    assert cap_stats["min"] == pytest.approx(10.0)
    assert cap_stats["max"] == pytest.approx(30.0)

    tr_stats = summary["stages"]["transport_ms"]
    assert tr_stats["count"] == 2
    assert tr_stats["p50"] == pytest.approx(40.0)
    assert tr_stats["mean"] == pytest.approx(40.0)
