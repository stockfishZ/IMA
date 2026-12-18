"""Unit and cross-process tests for `ima.security.instance_lock.SingleInstanceLock`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ima.security.instance_lock import (
    InstanceAlreadyRunningError,
    LockUnavailableError,
    SingleInstanceLock,
)


def test_acquire_release_and_context_manager(tmp_path: Path) -> None:
    lock_file = tmp_path / "ima.lock"
    lock = SingleInstanceLock(lock_file)
    assert lock.is_locked is False

    assert lock.acquire() is True
    assert lock.is_locked is True
    assert lock.acquire() is True  # idempotent on same object
    assert lock_file.is_file()

    lock.release()
    assert lock.is_locked is False
    lock.release()  # idempotent

    with SingleInstanceLock(lock_file) as ctx_lock:
        assert ctx_lock.is_locked is True
    assert ctx_lock.is_locked is False


def test_second_instance_fails_cleanly_while_held(tmp_path: Path) -> None:
    lock_file = tmp_path / "ima.lock"
    first = SingleInstanceLock(lock_file)
    second = SingleInstanceLock(lock_file)

    assert first.acquire() is True
    try:
        assert second.acquire() is False
        assert second.is_locked is False
        with pytest.raises(InstanceAlreadyRunningError):
            with second:
                pass
    finally:
        first.release()

    # Once released, second instance can acquire
    assert second.acquire() is True
    second.release()


def test_context_manager_releases_on_exception(tmp_path: Path) -> None:
    lock_file = tmp_path / "ima.lock"
    with pytest.raises(RuntimeError, match="boom"):
        with SingleInstanceLock(lock_file):
            raise RuntimeError("boom")

    after = SingleInstanceLock(lock_file)
    assert after.acquire() is True
    after.release()


def test_cross_process_lock_exclusion(tmp_path: Path) -> None:
    lock_file = tmp_path / "ima.lock"
    script = (
        "import sys, time; "
        "from ima.security.instance_lock import SingleInstanceLock; "
        "lock = SingleInstanceLock(sys.argv[1]); "
        "ok = lock.acquire(); "
        "print('LOCKED' if ok else 'FAILED', flush=True); "
        "sys.stdin.readline(); "
        "lock.release()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline().strip() if proc.stdout else ""
        assert line == "LOCKED", f"Child failed to acquire lock: {line!r} stderr={proc.stderr.read() if proc.stderr else ''}"

        contender = SingleInstanceLock(lock_file)
        assert contender.acquire() is False
        with pytest.raises(InstanceAlreadyRunningError):
            with contender:
                pass
    finally:
        if proc.stdin:
            proc.stdin.write("exit\n")
            proc.stdin.flush()
        proc.wait(timeout=5)

    reacquired = SingleInstanceLock(lock_file)
    assert reacquired.acquire() is True
    reacquired.release()


def test_lock_unavailable_raises_when_parent_is_a_file(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    lock = SingleInstanceLock(blocker / "ima.lock")
    with pytest.raises(LockUnavailableError):
        lock.acquire()
