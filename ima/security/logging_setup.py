"""Secret-scrubbed rotating file logging for IMA."""

from __future__ import annotations

import logging
import threading
import traceback
import weakref
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ima.security.redact import redact_secrets

__all__ = [
    "DEFAULT_LOG_FILENAME",
    "DEFAULT_LOG_FORMAT",
    "RedactingFilter",
    "configure_file_logging",
    "update_log_redaction_secrets",
]

DEFAULT_LOG_FILENAME = "ima.log"
DEFAULT_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

_lock = threading.RLock()
_registered_filters: weakref.WeakSet[RedactingFilter] = weakref.WeakSet()


def _normalize_secrets(extra_secrets: Iterable[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for item in extra_secrets:
        if isinstance(item, str) and item and item not in seen:
            seen.append(item)
    return tuple(seen)


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials and configured secrets from log records."""

    def __init__(self, extra_secrets: Iterable[str] = (), name: str = "") -> None:
        super().__init__(name=name)
        self._lock = threading.RLock()
        self._extra_secrets: tuple[str, ...] = _normalize_secrets(extra_secrets)

    def update_extra_secrets(self, extra_secrets: Iterable[str]) -> None:
        """Replace the runtime list of extra secret strings to redact."""
        normalized = _normalize_secrets(extra_secrets)
        with self._lock:
            self._extra_secrets = normalized

    def _snapshot_secrets(self) -> tuple[str, ...]:
        with self._lock:
            return self._extra_secrets

    def filter(self, record: logging.LogRecord) -> bool:
        secrets = self._snapshot_secrets()

        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg, extra_secrets=secrets)
        elif record.msg is not None and not record.args:
            record.msg = redact_secrets(str(record.msg), extra_secrets=secrets)

        if isinstance(record.args, dict):
            record.args = {
                k: redact_secrets(v, extra_secrets=secrets) if isinstance(v, str) else v
                for k, v in record.args.items()
            }
        elif isinstance(record.args, tuple):
            record.args = tuple(
                redact_secrets(v, extra_secrets=secrets) if isinstance(v, str) else v
                for v in record.args
            )
        elif isinstance(record.args, str):
            record.args = redact_secrets(record.args, extra_secrets=secrets)

        try:
            formatted = record.getMessage()
        except Exception:
            formatted = None

        if formatted is not None:
            scrubbed_formatted = redact_secrets(formatted, extra_secrets=secrets)
            if scrubbed_formatted != formatted:
                record.msg = scrubbed_formatted
                record.args = None

        if not record.exc_text and record.exc_info:
            if (
                isinstance(record.exc_info, tuple)
                and len(record.exc_info) == 3
                and record.exc_info[0] is not None
            ):
                try:
                    record.exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
                except Exception:
                    pass

        if record.exc_text:
            record.exc_text = redact_secrets(str(record.exc_text), extra_secrets=secrets)

        if isinstance(record.stack_info, str) and record.stack_info:
            record.stack_info = redact_secrets(record.stack_info, extra_secrets=secrets)

        return True


def _find_existing_file_handler(root: logging.Logger, resolved_target: Path) -> RotatingFileHandler | None:
    for handler in root.handlers:
        if isinstance(handler, RotatingFileHandler):
            try:
                if Path(handler.baseFilename).resolve() == resolved_target:
                    return handler
            except OSError:
                continue
    return None


def configure_file_logging(
    log_dir: Path | str,
    *,
    level: int = logging.INFO,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
    extra_secrets: Iterable[str] = (),
) -> Path:
    """Attach a secret-redacting RotatingFileHandler writing to ``<log_dir>/ima.log``.

    Idempotent for repeated calls targeting the same directory: avoids attaching
    duplicate handlers and returns the log file path.
    """
    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / DEFAULT_LOG_FILENAME
    resolved_target = log_path.resolve()
    normalized_secrets = _normalize_secrets(extra_secrets)

    with _lock:
        root = logging.getLogger()
        if root.level == logging.NOTSET or root.level > level:
            root.setLevel(level)

        existing = _find_existing_file_handler(root, resolved_target)
        if existing is not None:
            existing.setLevel(level)
            existing.maxBytes = max_bytes
            existing.backupCount = backup_count
            has_filter = False
            for flt in existing.filters:
                if isinstance(flt, RedactingFilter):
                    has_filter = True
                    _registered_filters.add(flt)
                    if normalized_secrets:
                        flt.update_extra_secrets(normalized_secrets)
            if not has_filter:
                flt = RedactingFilter(extra_secrets=normalized_secrets)
                existing.addFilter(flt)
                _registered_filters.add(flt)
            return log_path

        handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter(DEFAULT_LOG_FORMAT))
        flt = RedactingFilter(extra_secrets=normalized_secrets)
        handler.addFilter(flt)
        _registered_filters.add(flt)
        root.addHandler(handler)
        return log_path


def update_log_redaction_secrets(extra_secrets: Iterable[str]) -> None:
    """Update runtime extra secrets across all active RedactingFilter instances."""
    normalized = _normalize_secrets(extra_secrets)
    with _lock:
        seen: set[int] = set()
        for flt in list(_registered_filters):
            seen.add(id(flt))
            flt.update_extra_secrets(normalized)

        root = logging.getLogger()
        for flt in root.filters:
            if isinstance(flt, RedactingFilter) and id(flt) not in seen:
                seen.add(id(flt))
                flt.update_extra_secrets(normalized)
        for handler in root.handlers:
            for flt in handler.filters:
                if isinstance(flt, RedactingFilter) and id(flt) not in seen:
                    seen.add(id(flt))
                    flt.update_extra_secrets(normalized)
