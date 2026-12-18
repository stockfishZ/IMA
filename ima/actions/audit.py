"""Append-only audit trail: SQLite ``audit_log`` + ``data/logs/audit.jsonl`` (PSD 5.4)."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path

from ima.memory.store import MemoryStore
from ima.models import AuditRecord, PermissionTier
from ima.security.redact import redact_secrets

log = logging.getLogger(__name__)
PAYLOAD_PREVIEW_MAX = 240


def preview(payload: str, limit: int = PAYLOAD_PREVIEW_MAX) -> str:
    """Single-line, secret-scrubbed, length-bounded payload preview."""
    scrubbed = redact_secrets(payload or "")
    flat = " ".join(scrubbed.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


class AuditLogger:
    def __init__(self, store: MemoryStore, jsonl_path: Path | str) -> None:
        self._store = store
        self._path = Path(jsonl_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(self, entry: AuditRecord) -> None:
        """Persist to SQLite first (enforces the decision CHECK), then append one JSON line."""
        clean_status = redact_secrets(entry.result_status) if entry.result_status is not None else None
        entry = entry.model_copy(
            update={
                "payload_preview": preview(entry.payload_preview),
                "result_status": clean_status,
            }
        )
        with self._lock:
            self._store.log_audit(entry)
            line = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False)
            try:
                with self._path.open("a", encoding="utf-8") as fh:  # append-only; never rewritten
                    fh.write(line + "\n")
                    fh.flush()
            except OSError as exc:
                log.warning("Failed to append audit JSONL (%s): %s", self._path, exc)

    def make_record(
        self,
        *,
        session_id: str,
        tier: PermissionTier | int,
        action_type: str,
        decision: str,
        payload: str = "",
        target_app: str | None = None,
        target_hwnd: int | None = None,
        result_status: str | None = None,
    ) -> AuditRecord:
        return AuditRecord(
            id=uuid.uuid4().hex,
            session_id=session_id,
            tier=PermissionTier(int(tier)),
            action_type=action_type,
            target_app=target_app,
            target_hwnd=target_hwnd,
            payload_preview=preview(payload),
            decision=decision,
            result_status=redact_secrets(result_status) if result_status is not None else None,
            created_at=int(time.time()),
        )
