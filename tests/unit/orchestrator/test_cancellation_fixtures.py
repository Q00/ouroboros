"""Unit tests for isolated_session_leases teardown error handling."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ouroboros.orchestrator import heartbeat
from tests.unit.orchestrator.cancellation_fixtures import isolated_session_leases


def _is_fd_open_for(fd: int, path: Path) -> bool:
    try:
        return path.exists() and os.path.samestat(os.fstat(fd), path.stat())
    except OSError:
        return False


def test_isolated_session_leases_releases_remaining_when_first_fails(tmp_path: Path) -> None:
    """A failure on the first release must not skip remaining leases or leak outer state."""
    outer_lock_dir = heartbeat.LOCK_DIR
    outer_cancel_dir = heartbeat.CANCELLATION_DIR
    outer_leases = heartbeat._HELD_LEASE_FDS

    heartbeat.acquire("outer_keep")
    outer_fd = heartbeat._HELD_LEASE_FDS["outer_keep"]
    outer_path = heartbeat.lock_path("outer_keep")

    original_lock_path = heartbeat.lock_path
    attempts: list[str] = []

    def failing_first_lookup(sid: str) -> Path:
        attempts.append(sid)
        if sid == "first":
            raise PermissionError(13, "Permission denied", str(tmp_path / "locks" / sid))
        return original_lock_path(sid)

    try:
        with (
            pytest.raises(PermissionError, match="Permission denied"),
            patch.object(heartbeat, "lock_path", wraps=original_lock_path) as probe,
        ):
            with isolated_session_leases(tmp_path):
                heartbeat.acquire("first")
                heartbeat.acquire("second")
                heartbeat.acquire("third")
                first_fd = heartbeat._HELD_LEASE_FDS["first"]
                second_fd = heartbeat._HELD_LEASE_FDS["second"]
                third_fd = heartbeat._HELD_LEASE_FDS["third"]
                probe.side_effect = failing_first_lookup

        assert attempts == ["first", "second", "third"]
        assert outer_lock_dir == heartbeat.LOCK_DIR
        assert outer_cancel_dir == heartbeat.CANCELLATION_DIR
        assert heartbeat._HELD_LEASE_FDS is outer_leases
        assert _is_fd_open_for(outer_fd, outer_path)
        assert not _is_fd_open_for(second_fd, tmp_path / "locks" / "second")
        assert not _is_fd_open_for(third_fd, tmp_path / "locks" / "third")
        # Close the intentionally failed first descriptor so the test does not leak it.
        os.close(first_fd)
    finally:
        heartbeat.release("outer_keep")


def test_isolated_session_leases_releases_remaining_when_middle_fails(tmp_path: Path) -> None:
    """A failure on a middle release must still release earlier and later leases."""
    original_lock_path = heartbeat.lock_path
    attempts: list[str] = []

    def failing_middle_lookup(sid: str) -> Path:
        attempts.append(sid)
        if sid == "second":
            raise OSError("transient I/O error on second")
        return original_lock_path(sid)

    with (
        pytest.raises(OSError, match="transient I/O error on second"),
        patch.object(heartbeat, "lock_path", wraps=original_lock_path) as probe,
    ):
        with isolated_session_leases(tmp_path):
            heartbeat.acquire("first")
            heartbeat.acquire("second")
            heartbeat.acquire("third")
            first_fd = heartbeat._HELD_LEASE_FDS["first"]
            second_fd = heartbeat._HELD_LEASE_FDS["second"]
            third_fd = heartbeat._HELD_LEASE_FDS["third"]
            probe.side_effect = failing_middle_lookup

    assert attempts == ["first", "second", "third"]
    assert not _is_fd_open_for(first_fd, tmp_path / "locks" / "first")
    assert not _is_fd_open_for(third_fd, tmp_path / "locks" / "third")
    os.close(second_fd)


def test_isolated_session_leases_surfaces_all_multiple_release_failures(tmp_path: Path) -> None:
    """Multiple release failures raise an ExceptionGroup while still releasing healthy leases."""
    original_lock_path = heartbeat.lock_path
    attempts: list[str] = []

    def failing_two_lookups(sid: str) -> Path:
        attempts.append(sid)
        if sid in ("first", "third"):
            raise OSError(f"failed {sid}")
        return original_lock_path(sid)

    with (
        pytest.raises(ExceptionGroup) as exc_info,
        patch.object(heartbeat, "lock_path", wraps=original_lock_path) as probe,
    ):
        with isolated_session_leases(tmp_path):
            heartbeat.acquire("first")
            heartbeat.acquire("second")
            heartbeat.acquire("third")
            first_fd = heartbeat._HELD_LEASE_FDS["first"]
            second_fd = heartbeat._HELD_LEASE_FDS["second"]
            third_fd = heartbeat._HELD_LEASE_FDS["third"]
            probe.side_effect = failing_two_lookups

    assert attempts == ["first", "second", "third"]
    assert [str(err) for err in exc_info.value.exceptions] == ["failed first", "failed third"]
    assert not _is_fd_open_for(second_fd, tmp_path / "locks" / "second")
    os.close(first_fd)
    os.close(third_fd)
