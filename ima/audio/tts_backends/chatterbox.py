"""Optional local neural TTS via Resemble AI ``chatterbox-tts`` (in-process or worker subprocess)."""

from __future__ import annotations

import asyncio
import atexit
import base64
import copy
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import weakref
from pathlib import Path
from typing import Any, Callable

from ima.audio.tts_backends.common import (
    _play_pcm,
    _to_float32_mono,
    _trim_pcm_silence,
    _tts_attr,
    infer_speech_style,
)
from ima.audio.tts_backends.local_light import _sd_stop

log = logging.getLogger("ima.audio.tts")


_CHATTERBOX_PROSODY_DELTAS: dict[str, tuple[float, float]] = {
    "warning": (-0.08, 0.05),
    "empathetic": (-0.05, -0.02),
    "excited": (0.15, -0.05),
    "curious": (0.06, 0.0),
    "warm": (0.0, 0.0),
}


def _resolve_chatterbox_device(device: str) -> str:
    clean = (device or "auto").strip().lower() or "auto"
    if clean != "auto":
        return clean
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def _find_chatterbox_worker_python() -> Path | None:
    override = os.getenv("IMA_CHATTERBOX_PYTHON", "").strip()
    if override:
        cand = Path(override)
        if cand.is_file():
            return cand
    repo_root = Path(__file__).resolve().parents[3]
    candidates = (
        repo_root / ".venv-chatterbox" / "Scripts" / "python.exe",
        repo_root / ".venv-chatterbox" / "bin" / "python",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _chatterbox_worker_script() -> Path:
    return Path(__file__).resolve().parents[1] / "chatterbox_worker.py"


def _chatterbox_inprocess_available() -> bool:
    try:
        return importlib.util.find_spec("chatterbox") is not None
    except (ImportError, ValueError):
        return False


def _log_chatterbox_unavailable(exc: BaseException | None = None) -> None:
    detail = f" ({exc})" if exc is not None else ""
    log.warning(
        "Chatterbox TTS is unavailable%s. Install optional 'chatterbox-tts' to enable it "
        "(note: chatterbox-tts pins numpy<2 and torch==2.6.0, so a separate Python 3.11 venv is recommended).",
        detail,
    )


class ChatterboxBackend:
    """Optional local neural TTS via Resemble AI ``chatterbox-tts`` (standard or turbo)."""

    name = "chatterbox"
    DEFAULT_SAMPLE_RATE = 24000
    _trims_silence = True

    def __init__(
        self,
        *,
        variant: str = "standard",
        voice_prompt: str = "",
        device: str = "auto",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
        model: Any | None = None,
        worker_python: str | Path | None = None,
    ) -> None:
        self._variant = (variant or "standard").strip().lower() or "standard"
        self._voice_prompt = (voice_prompt or "").strip()
        self._device = (device or "auto").strip().lower() or "auto"
        self._exaggeration = float(exaggeration)
        self._cfg_weight = float(cfg_weight)
        self._model: Any | None = model
        self._worker_python_arg: Path | None = Path(worker_python) if worker_python is not None else None
        self._synth_lock = threading.RLock()
        self._default_conds: Any = None
        self._has_default_conds = False
        self._last_prompt_path: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._req_id = 0
        self._worker_sr = self.DEFAULT_SAMPLE_RATE
        self._worker_failed = False
        self._atexit_cb: Callable[[], None] | None = None
        if model is not None:
            self._snapshot_default_conds(model)

    def _use_worker(self) -> bool:
        if self._model is not None:
            return False
        if self._worker_python_arg is not None:
            return True
        inproc_fn = _tts_attr("_chatterbox_inprocess_available", _chatterbox_inprocess_available)
        find_py_fn = _tts_attr("_find_chatterbox_worker_python", _find_chatterbox_worker_python)
        return not inproc_fn() and find_py_fn() is not None

    def _register_atexit(self) -> None:
        if self._atexit_cb is not None:
            return
        ref = weakref.ref(self)

        def _cleanup() -> None:
            inst = ref()
            if inst is not None:
                inst.close()

        self._atexit_cb = _cleanup
        atexit.register(_cleanup)

    def _send_worker_cmd_locked(
        self,
        proc: subprocess.Popen[str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if proc.stdin is None or proc.stdout is None:
            raise BrokenPipeError("Chatterbox worker stdio pipes are closed")
        self._req_id += 1
        req_id = self._req_id
        msg = dict(payload)
        msg["id"] = req_id
        proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if line == "":
                raise BrokenPipeError("Chatterbox worker exited unexpectedly")
            stripped = line.strip()
            if not stripped:
                continue
            try:
                resp = json.loads(stripped)
            except ValueError:
                log.debug("chatterbox-worker non-JSON stdout ignored: %s", stripped[:200])
                continue
            if isinstance(resp, dict):
                resp_id = resp.get("id")
                if resp_id is None or resp_id == req_id:
                    return resp
                log.debug("chatterbox-worker stale reply id=%r (expected %r)", resp_id, req_id)

    def _ensure_worker_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_proc_locked()
        find_py_fn = _tts_attr("_find_chatterbox_worker_python", _find_chatterbox_worker_python)
        py = self._worker_python_arg if self._worker_python_arg is not None else find_py_fn()
        if py is None or not Path(py).is_file():
            self._worker_failed = True
            raise RuntimeError(f"Chatterbox worker Python not found: {py!r}")
        script_fn = _tts_attr("_chatterbox_worker_script", _chatterbox_worker_script)
        script = script_fn()
        if not script.is_file():
            self._worker_failed = True
            raise RuntimeError(f"Chatterbox worker script not found: {script}")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [str(py), str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        self._proc = proc
        self._register_atexit()

        stderr_pipe = proc.stderr
        if stderr_pipe is not None:
            def _drain_stderr() -> None:
                try:
                    for err_line in stderr_pipe:
                        text = err_line.rstrip()
                        if text:
                            log.debug("chatterbox-worker: %s", text)
                except Exception:
                    pass

            t = threading.Thread(target=_drain_stderr, name="ima-chatterbox-stderr", daemon=True)
            t.start()
            self._stderr_thread = t

        try:
            resp = self._send_worker_cmd_locked(
                proc,
                {"cmd": "init", "variant": self._variant, "device": self._device},
            )
            if not resp.get("ok"):
                raise RuntimeError(str(resp.get("error") or "Chatterbox worker init failed"))
            self._worker_sr = int(resp.get("sr", self.DEFAULT_SAMPLE_RATE) or self.DEFAULT_SAMPLE_RATE)
            self._worker_failed = False
            return proc
        except Exception:
            self._worker_failed = True
            self._close_proc_locked()
            raise

    def _close_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    self._req_id += 1
                    proc.stdin.write(
                        json.dumps({"id": self._req_id, "cmd": "shutdown"}, separators=(",", ":")) + "\n"
                    )
                    proc.stdin.flush()
                except Exception:
                    pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def close(self) -> None:
        """Shut down the persistent Chatterbox worker subprocess cleanly."""
        with self._synth_lock:
            cb = self._atexit_cb
            self._atexit_cb = None
            if cb is not None:
                try:
                    atexit.unregister(cb)
                except Exception:
                    pass
            self._close_proc_locked()

    def warmup(self) -> None:
        """Ensure the Chatterbox model or persistent worker is initialized and warmed up."""
        with self._synth_lock:
            if self._use_worker():
                self._ensure_worker_locked()
            else:
                self._ensure_model()

    def _snapshot_default_conds(self, model: Any) -> None:
        if not hasattr(model, "conds"):
            return
        raw_conds = getattr(model, "conds")
        if raw_conds is None:
            return
        try:
            self._default_conds = copy.deepcopy(raw_conds)
            self._has_default_conds = True
        except Exception:
            self._default_conds = None
            self._has_default_conds = False

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        resolved_device = _resolve_chatterbox_device(self._device)
        if self._variant == "turbo":
            from chatterbox.tts_turbo import ChatterboxTurboTTS

            cls: Any = ChatterboxTurboTTS
        else:
            from chatterbox.tts import ChatterboxTTS

            cls = ChatterboxTTS
        model = cls.from_pretrained(device=resolved_device)
        self._snapshot_default_conds(model)
        self._model = model
        return model

    def _resolve_prompt_path(self) -> str | None:
        raw = (self._voice_prompt or "").strip()
        if not raw:
            return None
        if Path(raw).is_file():
            return raw
        return None

    def _generation_params(self, text: str) -> tuple[float, float]:
        if self._variant == "turbo":
            return 0.0, 0.0
        prosody = infer_speech_style(text)
        exag_delta, cfg_delta = _CHATTERBOX_PROSODY_DELTAS.get(prosody.mood, (0.0, 0.0))
        exag = max(0.25, min(1.0, self._exaggeration + exag_delta))
        cfg = max(0.2, min(1.0, self._cfg_weight + cfg_delta))
        return exag, cfg

    def synthesize_pcm(
        self,
        text: str,
        stop_event: threading.Event | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[Any, int] | None:
        del loop
        cleaned = (text or "").strip()
        if not cleaned or (stop_event is not None and stop_event.is_set()):
            return None

        with self._synth_lock:
            if stop_event is not None and stop_event.is_set():
                return None
            if self._use_worker():
                import numpy as np

                try:
                    proc = self._ensure_worker_locked()
                    prompt_path = self._resolve_prompt_path()
                    exag, cfg = self._generation_params(cleaned)
                    resp = self._send_worker_cmd_locked(
                        proc,
                        {
                            "cmd": "synth",
                            "text": cleaned,
                            "audio_prompt_path": prompt_path,
                            "exaggeration": exag,
                            "cfg_weight": cfg,
                        },
                    )
                    if not resp.get("ok"):
                        log.warning("Chatterbox worker synth error: %s", resp.get("error"))
                        self._worker_failed = True
                        return None
                    if stop_event is not None and stop_event.is_set():
                        return None
                    raw_b64 = resp.get("pcm_b64") or ""
                    if not raw_b64:
                        return None
                    arr = np.frombuffer(base64.b64decode(raw_b64), dtype=np.float32).copy()
                    sr = int(resp.get("sr", self._worker_sr) or self._worker_sr)
                    self._worker_failed = False
                except (BrokenPipeError, OSError, ValueError, RuntimeError) as exc:
                    log.warning("Chatterbox worker failed (%s); closing worker for fallback.", exc)
                    self._worker_failed = True
                    self.close()
                    return None
                pcm = _trim_pcm_silence(_to_float32_mono(arr), sr)
                if pcm.size == 0 or (stop_event is not None and stop_event.is_set()):
                    return None
                return pcm, sr

            model = self._ensure_model()
            prompt_path = self._resolve_prompt_path()
            # Guard against upstream Chatterbox Issue #122 where audio_prompt_path mutates model.conds in place.
            if prompt_path is None and self._last_prompt_path is not None and self._has_default_conds:
                try:
                    model.conds = copy.deepcopy(self._default_conds)
                except Exception:
                    pass
            self._last_prompt_path = prompt_path

            exag, cfg = self._generation_params(cleaned)
            wav = model.generate(
                cleaned,
                audio_prompt_path=prompt_path,
                exaggeration=exag,
                cfg_weight=cfg,
            )

        if stop_event is not None and stop_event.is_set():
            return None

        if hasattr(wav, "detach"):
            wav = wav.detach()
        if hasattr(wav, "cpu"):
            wav = wav.cpu()
        if hasattr(wav, "numpy"):
            wav = wav.numpy()

        sr = int(getattr(model, "sr", self.DEFAULT_SAMPLE_RATE) or self.DEFAULT_SAMPLE_RATE)
        pcm = _trim_pcm_silence(_to_float32_mono(wav), sr)
        if pcm.size == 0 or (stop_event is not None and stop_event.is_set()):
            return None
        return pcm, sr

    def speak(self, text: str, stop_event: threading.Event | None = None) -> None:
        ev = stop_event if stop_event is not None else threading.Event()
        if ev.is_set() or not (text or "").strip():
            return
        result = self.synthesize_pcm(text, ev)
        if result is None:
            if not ev.is_set() and self._worker_failed:
                raise RuntimeError("Chatterbox worker failed")
            return
        if ev.is_set():
            return
        pcm, sr = result
        _play_pcm(pcm, sr, ev)

    def stop(self) -> None:
        _sd_stop()
