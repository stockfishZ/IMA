"""Tests for the persistent PowerShell session."""

from __future__ import annotations

import os
import threading
import time

import pytest

from ima.actions.shell_session import PersistentPowerShellSession, _kill_process_tree


@pytest.fixture
def session():
    s = PersistentPowerShellSession()
    try:
        yield s
    finally:
        s.close()


def test_state_persists_across_commands(session):
    rc1, out1, _err1, timed1 = session.run("$ima_test_x = 42")
    assert (rc1, timed1) == (0, False)
    assert out1 == ""

    rc2, out2, _err2, timed2 = session.run("Write-Output $ima_test_x")
    assert (rc2, timed2) == (0, False)
    assert out2 == "42"


def test_nonzero_exit_code_captured(session):
    rc, _out, _err, timed = session.run("cmd /c exit 7")
    assert rc == 7
    assert timed is False

    rc_err, _out2, err2, timed2 = session.run("Get-Item 'C:\\ima_definitely_missing_path_xyz'")
    assert rc_err != 0
    assert timed2 is False
    assert "ima_definitely_missing_path_xyz" in err2


def test_throw_captures_failure(session):
    rc, _out, err, timed = session.run("throw 'boom'")
    assert rc != 0
    assert timed is False
    assert "boom" in err


def test_working_dir_honored_with_spaces(session, tmp_path):
    target = tmp_path / "dir with spaces"
    target.mkdir()
    rc, out, _err, timed = session.run("(Get-Location).Path", working_dir=str(target))
    assert (rc, timed) == (0, False)
    assert os.path.normcase(os.path.normpath(out)) == os.path.normcase(os.path.normpath(str(target)))


def test_timeout_kills_tree_and_recovers(tmp_path):
    killed_pids: list[int] = []

    def spy_kill(proc):
        killed_pids.append(proc.pid)
        _kill_process_tree(proc)

    session = PersistentPowerShellSession(kill_tree_fn=spy_kill)
    try:
        started = time.monotonic()
        rc, _out, _err, timed = session.run("Start-Sleep -Seconds 30", timeout_s=1.0)
        elapsed = time.monotonic() - started
        assert timed is True
        assert rc != 0
        assert elapsed < 8.0
        assert len(killed_pids) == 1

        rc2, out2, _err2, timed2 = session.run("Write-Output 'fresh'")
        assert (rc2, timed2) == (0, False)
        assert out2 == "fresh"
    finally:
        session.close()


def test_output_cap_enforced_without_deadlock(session):
    rc, out, _err, timed = session.run(
        "1..3000 | ForEach-Object { 'a' * 100 }",
        timeout_s=10.0,
    )
    assert (rc, timed) == (0, False)
    assert len(out.encode("utf-8")) <= 8192
    assert "...[truncated at 8KB]" in out


def test_secrets_redacted(session):
    rc, out, _err, timed = session.run("Write-Output 'sk-1234567890abcdefXYZ'")
    assert (rc, timed) == (0, False)
    assert "sk-1234567890abcdefXYZ" not in out
    assert "[REDACTED]" in out


def test_kill_active_from_other_thread_and_recover(session):
    result: dict[str, object] = {}

    def worker():
        result["value"] = session.run("Start-Sleep -Seconds 30", timeout_s=20.0)

    thread = threading.Thread(target=worker, daemon=True)
    started = time.monotonic()
    thread.start()
    time.sleep(0.8)
    session.kill_active()
    thread.join(timeout=5.0)
    elapsed = time.monotonic() - started
    assert not thread.is_alive()
    assert elapsed < 5.0
    _rc, _out, _err, timed = result["value"]
    assert timed is False

    rc2, out2, _err2, timed2 = session.run("Write-Output 'alive'")
    assert (rc2, timed2) == (0, False)
    assert out2 == "alive"


def test_utf8_roundtrip(session):
    rc, out, err, timed = session.run("Write-Output 'café 中文'")
    assert (rc, timed, err) == (0, False, "")
    assert out == "café 中文"


def test_command_cannot_read_sentinels_via_myinvocation(session):
    rc, out, err, timed = session.run("Write-Output $MyInvocation.MyCommand.Definition")
    assert (rc, timed) == (0, False)
    assert "MyInvocation" in out
    assert "__IMA_DONE_" not in out
    assert "__IMA_ERR_DONE_" not in out
    assert "__IMA_DONE_" not in err


def test_exit_command_returns_cleanly_and_respawns(session):
    rc, out, err, timed = session.run("Write-Output 'bye'; exit 0")
    assert (rc, timed, err) == (0, False, "")
    assert out == "bye"

    rc2, out2, _err2, timed2 = session.run("Write-Output 'fresh'")
    assert (rc2, out2, timed2) == (0, "fresh", False)


def test_kill_active_during_startup_aborts_without_executing(tmp_path):
    session = PersistentPowerShellSession()
    marker = tmp_path / "ran.txt"
    orig_ensure = session._ensure_started

    def racing_start():
        session._ensure_started = orig_ensure  # type: ignore[method-assign]
        session.kill_active()
        return orig_ensure()

    try:
        session._ensure_started = racing_start  # type: ignore[method-assign]
        rc, _out, _err, timed = session.run(
            f"Set-Content -LiteralPath '{marker}' -Value x"
        )
        assert timed is False
        assert rc != 0
        assert not marker.exists()

        rc2, out2, _err2, timed2 = session.run("Write-Output 'ok'")
        assert (rc2, out2, timed2) == (0, "ok", False)
    finally:
        session.close()


def test_idle_kill_active_does_not_poison_next_run(session):
    session.kill_active()
    rc, out, _err, timed = session.run("Write-Output 'runs-cleanly'")
    assert timed is False
    assert rc == 0
    assert out == "runs-cleanly"

    # Idle kill after a finished run also does not poison the following run
    session.kill_active()
    rc2, out2, _err2, timed2 = session.run("Write-Output 'ok'")
    assert (rc2, out2, timed2) == (0, "ok", False)
