"""Cross-process exclusive lock ensuring only one agent actuates input at a time."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import TracebackType

from ima.rust_bridge import rust_module

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class ActingLockBusyError(RuntimeError):
    """Raised when another agent or process already holds the acting lock."""


class ActingLock:
    """Non-blocking cross-process exclusive file lock.

    Uses ``msvcrt.locking(..., LK_NBLCK, 1)`` on Windows and
    ``fcntl.flock(..., LOCK_EX | LOCK_NB)`` on POSIX.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        rs = rust_module()
        self._rs = rs.ActingLock(str(self._path)) if rs is not None else None
        self._fd: int | None = None
        self._guard = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def is_held(self) -> bool:
        if self._rs is not None:
            return self._rs.is_held
        with self._guard:
            return self._fd is not None

    def acquire(self) -> bool:
        """Attempt to acquire the lock without blocking. Returns ``True`` if held."""
        if self._rs is not None:
            return self._rs.acquire()
        with self._guard:
            if self._fd is not None:
                return True
            self._path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(self._path, flags, 0o600)
            locked = False
            try:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                try:
                    payload = f"{os.getpid()} {time.time():.6f}\n".encode("ascii")
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, payload)
                    os.ftruncate(fd, len(payload))
                except OSError:
                    # Keep the valid lock even if diagnostic metadata fails to write.
                    pass
                self._fd = fd
                return True
            except OSError:
                if locked:
                    self._unlock_fd(fd)
                try:
                    os.close(fd)
                except OSError:
                    pass
                return False

    def try_acquire(self) -> None:
        """Acquire the lock or raise ``ActingLockBusyError`` if already held."""
        if not self.acquire():
            raise ActingLockBusyError(f"Acting lock is already held: {self._path}")

    def release(self) -> None:
        """Release the lock if held (idempotent)."""
        if self._rs is not None:
            self._rs.release()
            return
        with self._guard:
            fd = self._fd
            self._fd = None
            if fd is None:
                return
            try:
                self._unlock_fd(fd)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @staticmethod
    def _unlock_fd(fd: int) -> None:
        try:
            if sys.platform == "win32":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass

    def __enter__(self) -> ActingLock:
        self.try_acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


__all__ = ["ActingLock", "ActingLockBusyError"]
