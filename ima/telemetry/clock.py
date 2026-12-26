# Adapted from walidboulanouar/freefall (MIT License)
"""6-stage turn latency clock, scrubbed JSONL telemetry logger, and p50/p95 summary."""

from __future__ import annotations

import atexit
import json
import math
import threading
import time
import uuid
from codecs import BOM_UTF8
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ima.security.redact import redact_secrets

STAGES: tuple[str, ...] = (
    "capture_ms",
    "stt_ms",
    "transport_ms",
    "inference_ms",
    "dispatch_ms",
    "tts_first_audio_ms",
)
ALL_METRICS: tuple[str, ...] = (*STAGES, "total_ms")

_STAGE_ALIASES: dict[str, str] = {
    "capture": "capture_ms",
    "capture_ms": "capture_ms",
    "stt": "stt_ms",
    "stt_ms": "stt_ms",
    "transport": "transport_ms",
    "transport_ms": "transport_ms",
    "inference": "inference_ms",
    "inference_ms": "inference_ms",
    "dispatch": "dispatch_ms",
    "dispatch_ms": "dispatch_ms",
    "tts": "tts_first_audio_ms",
    "tts_first_audio": "tts_first_audio_ms",
    "tts_first_audio_ms": "tts_first_audio_ms",
    "total": "total_ms",
    "total_ms": "total_ms",
}


def _ms(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round(max(0.0, (b - a) * 1000.0), 2)


def _default_telemetry_path() -> Path:
    from ima.config import ImaSettings

    return Path(ImaSettings().data_dir) / "logs" / "telemetry.jsonl"


_SAFE_TELEMETRY_KEYS = frozenset(
    {
        "type",
        "turn_id",
        "session_id",
        "ts",
        "capture_ms",
        "stt_ms",
        "transport_ms",
        "inference_ms",
        "dispatch_ms",
        "tts_first_audio_ms",
        "total_ms",
        "fast_path",
        "screen_changed",
        "prompt_tokens",
        "cached_tokens",
        "completion_tokens",
        "thinking_tokens",
        "total_tokens",
        "llm_calls",
        "model",
        "extra",
    }
)


def _scrub(value: Any, extra_secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        if not value or (value == "turn" and "turn" not in extra_secrets):
            return value
        return redact_secrets(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            sk = (
                ks
                if (ks in _SAFE_TELEMETRY_KEYS and not any(s in ks for s in extra_secrets))
                else _scrub(ks, extra_secrets)
            )
            out[sk] = _scrub(v, extra_secrets)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub(item, extra_secrets) for item in value]
    return value


class TurnClock:
    """Monotonic 6-stage latency clock for a single IMA voice/screen turn."""

    def __init__(
        self,
        turn_id: str | None = None,
        *,
        session_id: str = "",
        fast_path: bool = False,
        screen_changed: bool | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock_fn
        self.turn_id = turn_id or uuid.uuid4().hex[:12]
        self.session_id = session_id
        self.fast_path = bool(fast_path)
        self.screen_changed = screen_changed
        self.ts = time.time()

        self.turn_start_t: float = self._clock()
        self.turn_end_t: float | None = None

        self.capture_start_t: float | None = None
        self.capture_end_t: float | None = None
        self.stt_start_t: float | None = None
        self.stt_end_t: float | None = None
        self.request_t: float | None = None
        self.headers_t: float | None = None
        self.first_token_t: float | None = None
        self.dispatch_start_t: float | None = None
        self.dispatch_end_t: float | None = None
        self.tts_start_t: float | None = None
        self.tts_first_audio_t: float | None = None

        self._overrides: dict[str, float] = {}
        self.extra: dict[str, Any] = {}

        self.prompt_tokens: int = 0
        self.cached_tokens: int = 0
        self.completion_tokens: int = 0
        self.thinking_tokens: int = 0
        self.total_tokens: int = 0
        self.llm_calls: int = 0
        self.model: str = ""

    def start(self) -> float:
        self.turn_start_t = self._clock()
        return self.turn_start_t

    def mark_capture_start(self) -> float:
        self.capture_start_t = self._clock()
        return self.capture_start_t

    def mark_capture_done(self) -> float:
        self.capture_end_t = self._clock()
        return self.capture_end_t

    def mark_stt_start(self) -> float:
        self.stt_start_t = self._clock()
        return self.stt_start_t

    def mark_stt_done(self) -> float:
        self.stt_end_t = self._clock()
        return self.stt_end_t

    def mark_request_sent(self) -> float:
        self.request_t = self._clock()
        return self.request_t

    def mark_headers_received(self) -> float:
        self.headers_t = self._clock()
        return self.headers_t

    def mark_response_headers(self) -> float:
        return self.mark_headers_received()

    def mark_first_token(self) -> float:
        self.first_token_t = self._clock()
        return self.first_token_t

    def mark_dispatch_start(self) -> float:
        self.dispatch_start_t = self._clock()
        return self.dispatch_start_t

    def mark_dispatch_done(self) -> float:
        self.dispatch_end_t = self._clock()
        return self.dispatch_end_t

    def mark_tts_start(self) -> float:
        self.tts_start_t = self._clock()
        return self.tts_start_t

    def mark_tts_first_audio(self) -> float:
        self.tts_first_audio_t = self._clock()
        return self.tts_first_audio_t

    def finish(self) -> float:
        self.turn_end_t = self._clock()
        return self.turn_end_t

    @staticmethod
    def _nonneg_int(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        if not math.isfinite(value):
            return 0
        return max(0, int(value))

    def add_usage(self, usage: dict[str, Any] | None, *, model: str | None = None) -> None:
        """Accumulate token usage from OpenAI-compatible or Gemini usageMetadata dicts."""
        if not isinstance(usage, dict) or not usage:
            return
        p_details_raw = usage.get("prompt_tokens_details")
        c_details_raw = usage.get("completion_tokens_details")
        p_details = p_details_raw if isinstance(p_details_raw, dict) else {}
        c_details = c_details_raw if isinstance(c_details_raw, dict) else {}

        has_openai = any(k in usage for k in ("prompt_tokens", "completion_tokens", "total_tokens")) or (
            "cached_tokens" in p_details or "reasoning_tokens" in c_details
        )
        has_gemini = any(
            k in usage
            for k in (
                "promptTokenCount",
                "cachedContentTokenCount",
                "candidatesTokenCount",
                "thoughtsTokenCount",
                "totalTokenCount",
            )
        )
        if not (has_openai or has_gemini):
            return

        prompt = (
            self._nonneg_int(usage["prompt_tokens"])
            if "prompt_tokens" in usage
            else self._nonneg_int(usage.get("promptTokenCount"))
        )
        cached = (
            self._nonneg_int(p_details["cached_tokens"])
            if "cached_tokens" in p_details
            else self._nonneg_int(usage.get("cachedContentTokenCount"))
        )
        completion = (
            self._nonneg_int(usage["completion_tokens"])
            if "completion_tokens" in usage
            else self._nonneg_int(usage.get("candidatesTokenCount"))
        )
        thinking = (
            self._nonneg_int(c_details["reasoning_tokens"])
            if "reasoning_tokens" in c_details
            else self._nonneg_int(usage.get("thoughtsTokenCount"))
        )

        if "total_tokens" in usage:
            raw_total = self._nonneg_int(usage.get("total_tokens"))
        elif "totalTokenCount" in usage:
            raw_total = self._nonneg_int(usage.get("totalTokenCount"))
        else:
            raw_total = 0
        total = raw_total if raw_total > 0 else (prompt + completion + thinking)

        self.prompt_tokens += prompt
        self.cached_tokens += cached
        self.completion_tokens += completion
        self.thinking_tokens += thinking
        self.total_tokens += total
        self.llm_calls += 1
        if isinstance(model, str) and model.strip():
            self.model = model.strip()

    def record_stage(self, stage: str, duration_ms: float) -> None:
        """Directly record a measured duration in milliseconds for a stage."""
        key = _STAGE_ALIASES.get(stage)
        if key is None:
            raise ValueError(f"Unknown telemetry stage: {stage!r}")
        self._overrides[key] = round(max(0.0, float(duration_ms)), 2)

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Time a stage block using this clock's monotonic timer."""
        key = _STAGE_ALIASES.get(name)
        if key is None:
            raise ValueError(f"Unknown telemetry stage: {name!r}")
        t0 = self._clock()
        try:
            yield
        finally:
            t1 = self._clock()
            self._overrides[key] = round(max(0.0, (t1 - t0) * 1000.0), 2)

    def clocks(self) -> dict[str, float | None]:
        """Return computed durations (ms) for all 6 stages and ``total_ms``."""
        capture = self._overrides.get("capture_ms", _ms(self.capture_start_t, self.capture_end_t))
        stt = self._overrides.get("stt_ms", _ms(self.stt_start_t, self.stt_end_t))
        transport = self._overrides.get("transport_ms", _ms(self.request_t, self.headers_t))
        inf_anchor = self.headers_t if self.headers_t is not None else self.request_t
        inference = self._overrides.get("inference_ms", _ms(inf_anchor, self.first_token_t))
        dispatch = self._overrides.get("dispatch_ms", _ms(self.dispatch_start_t, self.dispatch_end_t))
        tts_first = self._overrides.get(
            "tts_first_audio_ms", _ms(self.tts_start_t, self.tts_first_audio_t)
        )

        if "total_ms" in self._overrides:
            total: float | None = self._overrides["total_ms"]
        elif self.turn_end_t is not None:
            total = _ms(self.turn_start_t, self.turn_end_t)
        else:
            marks = [
                t
                for t in (
                    self.capture_end_t,
                    self.stt_end_t,
                    self.headers_t,
                    self.first_token_t,
                    self.dispatch_end_t,
                    self.tts_first_audio_t,
                )
                if t is not None
            ]
            if marks:
                total = _ms(self.turn_start_t, max(marks))
            else:
                stage_vals = [v for v in (capture, stt, transport, inference, dispatch, tts_first) if v is not None]
                total = round(sum(stage_vals), 2) if stage_vals else None

        return {
            "capture_ms": capture,
            "stt_ms": stt,
            "transport_ms": transport,
            "inference_ms": inference,
            "dispatch_ms": dispatch,
            "tts_first_audio_ms": tts_first,
            "total_ms": total,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize turn timings and flags into a JSON-ready dict."""
        data: dict[str, Any] = {
            "type": "turn",
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "ts": round(self.ts, 3),
            **self.clocks(),
            "fast_path": self.fast_path,
            "screen_changed": self.screen_changed,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "thinking_tokens": self.thinking_tokens,
            "total_tokens": self.total_tokens,
            "llm_calls": self.llm_calls,
        }
        if self.model:
            data["model"] = self.model
        if self.extra:
            data["extra"] = dict(self.extra)
        return data

    def format(self) -> str:
        c = self.clocks()

        def _fmt(key: str, short: str) -> str:
            v = c[key]
            return f"{short}={'-' if v is None else f'{v:.0f}'}"

        parts = [
            _fmt("capture_ms", "cap"),
            _fmt("stt_ms", "stt"),
            _fmt("transport_ms", "net"),
            _fmt("inference_ms", "inf"),
            _fmt("dispatch_ms", "disp"),
            _fmt("tts_first_audio_ms", "tts"),
            _fmt("total_ms", "total"),
            f"fast={int(self.fast_path)}",
        ]
        return " ".join(parts) + " ms"


class TelemetryLogger:
    """Thread-safe, secret-scrubbed append-only JSONL logger for ``data/logs/telemetry.jsonl``."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        enabled: bool = True,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        self.path: Path = Path(path) if path is not None else _default_telemetry_path()
        self.enabled = enabled
        self._extra_secrets = tuple(s for s in extra_secrets if isinstance(s, str) and s)
        self._lock = threading.Lock()
        self._fh: Any = None
        atexit.register(self.close)

    def close(self) -> None:
        """Close the cached append handle cleanly."""
        with self._lock:
            fh = self._fh
            self._fh = None
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass

    def _write_record(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        scrubbed = _scrub(payload, self._extra_secrets)
        if not self.enabled:
            return scrubbed
        line = json.dumps(scrubbed, ensure_ascii=False, default=str)
        with self._lock:
            if self._fh is None or self._fh.closed:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = self.path.open("a", encoding="utf-8")
            self._fh.write(line + "\n")
            self._fh.flush()
        return scrubbed

    def record(self, turn: TurnClock | dict[str, Any], **extra: Any) -> dict[str, Any] | None:
        """Scrub and append a turn timing record to the JSONL log."""
        payload = turn.to_dict() if isinstance(turn, TurnClock) else dict(turn)
        if extra:
            existing_extra = payload.get("extra")
            merged = dict(existing_extra) if isinstance(existing_extra, dict) else {}
            merged.update(extra)
            payload["extra"] = merged
        payload.setdefault("type", "turn")
        return self._write_record(payload)

    def log_turn(self, turn: TurnClock | dict[str, Any], **extra: Any) -> dict[str, Any] | None:
        """Alias for :meth:`record`."""
        return self.record(turn, **extra)

    def log_event(self, event_type: str, **fields: Any) -> dict[str, Any] | None:
        """Scrub and append a generic telemetry event record."""
        payload = {"type": str(event_type), "ts": round(time.time(), 3), **fields}
        return self._write_record(payload)

    def __enter__(self) -> "TelemetryLogger":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (p / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)
    return round(val, 2)


def _is_turn_record(rec: dict[str, Any]) -> bool:
    if rec.get("type") == "turn":
        return True
    return any(metric in rec for metric in ALL_METRICS)


def summarize_telemetry(path: Path | str) -> dict[str, Any]:
    """Compute per-stage p50, p95, mean, min, max, and counts from a telemetry JSONL file."""
    target = Path(path)
    samples: dict[str, list[float]] = {m: [] for m in ALL_METRICS}
    count = 0
    fast_path_count = 0
    screen_changed_count = 0
    skipped_lines = 0

    if target.is_file():
        with target.open("rb") as fh:
            for lineno, raw in enumerate(fh, 1):
                if lineno == 1:
                    raw = raw.removeprefix(BOM_UTF8)
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    skipped_lines += 1
                    continue
                if not isinstance(rec, dict) or not _is_turn_record(rec):
                    continue
                count += 1
                if rec.get("fast_path") is True:
                    fast_path_count += 1
                if rec.get("screen_changed") is True:
                    screen_changed_count += 1
                for metric in ALL_METRICS:
                    val = rec.get(metric)
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                        samples[metric].append(float(val))

    stages_summary: dict[str, dict[str, float | int | None]] = {}
    for metric in ALL_METRICS:
        vals = sorted(samples[metric])
        if vals:
            stages_summary[metric] = {
                "count": len(vals),
                "p50": _percentile(vals, 50.0),
                "p95": _percentile(vals, 95.0),
                "mean": round(sum(vals) / len(vals), 2),
                "min": round(vals[0], 2),
                "max": round(vals[-1], 2),
            }
        else:
            stages_summary[metric] = {
                "count": 0,
                "p50": None,
                "p95": None,
                "mean": None,
                "min": None,
                "max": None,
            }

    return {
        "count": count,
        "fast_path_count": fast_path_count,
        "screen_changed_count": screen_changed_count,
        "skipped_lines": skipped_lines,
        "stages": stages_summary,
    }
