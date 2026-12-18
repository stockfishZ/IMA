# Adapted from walidboulanouar/freefall (MIT License)
"""Single-instance OS file lock using Windows msvcrt.locking (with POSIX fcntl fallback)."""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType

try:
    import fcntl
except ImportError:  # Windows uses msvcrt.locking below
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX uses fcntl.flock above
    msvcrt = None  # type: ignore[assignment]


class InstanceLockError(RuntimeError):
    """Base error for single-instance lock failures."""


class InstanceAlreadyRunningError(InstanceLockError):
    """Another IMA instance already holds the single-instance lock."""


class LockUnavailableError(InstanceLockError):
    """The lock file cannot be created or opened (fail closed)."""


def _default_lock_path() -> Path:
    from ima.config import ImaSettings

    return Path(ImaSettings().data_dir) / "ima.lock"


def _try_lock_fd(fd: int) -> bool:
    if msvcrt is not None and fcntl is None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError:
            return False
        return True
    return True


def _unlock_fd(fd: int) -> None:
    if msvcrt is not None and fcntl is None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


class SingleInstanceLock:
    """Exclusive non-blocking single-instance lock backed by ``data/ima.lock``.

    Supports both explicit ``acquire()`` / ``release()`` and ``with SingleInstanceLock(...):``.
    """

    def __init__(self, lock_path: Path | str | None = None) -> None:
        self.path: Path = Path(lock_path) if lock_path is not None else _default_lock_path()
        self._fd: int | None = None

    @property
    def is_locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        """Attempt to acquire the lock without blocking.

        Returns ``True`` if acquired (or already held by this instance), ``False`` if
        another instance holds the lock, and raises :class:`LockUnavailableError` if
        the lock file cannot be opened or created.
        """
        if self._fd is not None:
            return True

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise LockUnavailableError(
                f"Cannot open single-instance lock {self.path}: {exc.strerror or type(exc).__name__}"
            ) from exc

        if not _try_lock_fd(fd):
            try:
                os.close(fd)
            except OSError:
                pass
            return False

        self._fd = fd
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        return True

    def release(self) -> None:
        """Release the lock and close the underlying file descriptor."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            _unlock_fd(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire():
            raise InstanceAlreadyRunningError(
                f"Another IMA instance is already running (lock held: {self.path})."
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        self.release()
