"""Persistent JSON-lines subprocess worker for Resemble AI Chatterbox TTS.

Run inside the isolated ``.venv-chatterbox`` Python environment by
:class:`ima.audio.tts.ChatterboxBackend`. Keeps the CUDA model and compiled
cuDNN kernels warm across utterances while isolating ``chatterbox-tts``'s
pinned dependencies (``numpy<2``, ``torch==2.6.0``) from IMA's main venv.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

# Configure quiet HF defaults before importing torch/transformers/diffusers.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("PYTHONUNBUFFERED", "1")

# Protect the JSON-lines protocol on stdout from noisy library prints/warnings.
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr


def _send(payload: dict[str, Any]) -> None:
    _PROTO_OUT.write(json.dumps(payload, separators=(",", ":")) + "\n")
    _PROTO_OUT.flush()


def _log_stderr(msg: str) -> None:
    try:
        sys.stderr.write(f"{msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _is_offline_cache_miss(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, OSError)):
        return True
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    markers = (
        "localentrynotfound",
        "offline",
        "not found in cache",
        "cannot find the requested files",
        "couldn't find",
        "does not appear to have",
    )
    return any(m in name or m in text for m in markers)


def _load_model(variant: str, raw_device: str) -> tuple[Any, str]:
    import torch

    if raw_device == "auto":
        resolved_device = "cuda" if torch.cuda.is_available() else "cpu"
    else:
        resolved_device = raw_device

    if variant == "turbo":
        from chatterbox.tts_turbo import ChatterboxTurboTTS

        cls: Any = ChatterboxTurboTTS
    else:
        from chatterbox.tts import ChatterboxTTS

        cls = ChatterboxTTS

    prev_offline = os.environ.get("HF_HUB_OFFLINE")
    try:
        os.environ["HF_HUB_OFFLINE"] = "1"
        try:
            model = cls.from_pretrained(device=resolved_device)
        except Exception as exc:
            if not _is_offline_cache_miss(exc):
                raise
            _log_stderr(f"Offline cache miss for Chatterbox {variant!r} ({exc}); retrying online.")
            os.environ["HF_HUB_OFFLINE"] = "0"
            model = cls.from_pretrained(device=resolved_device)
    finally:
        if prev_offline is None:
            os.environ.pop("HF_HUB_OFFLINE", None)
        else:
            os.environ["HF_HUB_OFFLINE"] = prev_offline

    return model, resolved_device


def main() -> int:
    model: Any = None
    model_sr = 24000
    loaded_variant = "turbo"
    default_conds: Any = None
    has_default_conds = False
    last_prompt_path: str | None = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id: Any = None
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("Request must be a JSON object")
            req_id = req.get("id")
            cmd = str(req.get("cmd") or "").strip().lower()

            if cmd == "shutdown":
                _send({"id": req_id, "ok": True})
                return 0

            if cmd == "init":
                variant = str(req.get("variant") or "turbo").strip().lower() or "turbo"
                raw_device = str(req.get("device") or "auto").strip().lower() or "auto"
                model, resolved_device = _load_model(variant, raw_device)
                loaded_variant = variant
                model_sr = int(getattr(model, "sr", 24000) or 24000)
                default_conds = None
                has_default_conds = False
                last_prompt_path = None
                if hasattr(model, "conds") and getattr(model, "conds") is not None:
                    try:
                        default_conds = copy.deepcopy(getattr(model, "conds"))
                        has_default_conds = True
                    except Exception:
                        default_conds = None
                        has_default_conds = False
                # Tiny warmup compiles cuDNN kernels during background prewarm.
                try:
                    warm_exag, warm_cfg = (0.0, 0.0) if variant == "turbo" else (0.5, 0.5)
                    model.generate(
                        "Ready.",
                        audio_prompt_path=None,
                        exaggeration=warm_exag,
                        cfg_weight=warm_cfg,
                    )
                except Exception as warm_exc:
                    _log_stderr(f"Chatterbox warmup warning: {warm_exc}")
                _send(
                    {
                        "id": req_id,
                        "ok": True,
                        "sr": model_sr,
                        "device": resolved_device,
                        "variant": variant,
                    }
                )
                continue

            if cmd == "synth":
                if model is None:
                    raise RuntimeError("Worker model not initialized; send 'init' first")
                text = str(req.get("text") or "").strip()
                if not text:
                    raise ValueError("Empty text")

                prompt_raw = req.get("audio_prompt_path")
                prompt_path = str(prompt_raw).strip() if prompt_raw else None
                if prompt_path and not Path(prompt_path).is_file():
                    prompt_path = None

                # Guard against upstream Issue #122 in-place mutation of model.conds.
                if prompt_path is None and last_prompt_path is not None and has_default_conds:
                    try:
                        model.conds = copy.deepcopy(default_conds)
                    except Exception:
                        pass
                last_prompt_path = prompt_path

                if loaded_variant == "turbo":
                    exag = 0.0
                    cfg = 0.0
                else:
                    exag = float(req.get("exaggeration", 0.5))
                    cfg = float(req.get("cfg_weight", 0.5))

                wav = model.generate(
                    text,
                    audio_prompt_path=prompt_path,
                    exaggeration=exag,
                    cfg_weight=cfg,
                )
                if hasattr(wav, "detach"):
                    wav = wav.detach()
                if hasattr(wav, "cpu"):
                    wav = wav.cpu()
                if hasattr(wav, "numpy"):
                    wav = wav.numpy()

                import numpy as np

                arr = np.ascontiguousarray(np.asarray(wav, dtype=np.float32).reshape(-1))
                b64 = base64.b64encode(arr.tobytes()).decode("ascii")
                _send(
                    {
                        "id": req_id,
                        "ok": True,
                        "sr": model_sr,
                        "n": int(arr.size),
                        "pcm_b64": b64,
                    }
                )
                continue

            _send({"id": req_id, "ok": False, "error": f"Unknown command: {cmd!r}"})
        except Exception as exc:
            _send({"id": req_id, "ok": False, "error": str(exc)})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
