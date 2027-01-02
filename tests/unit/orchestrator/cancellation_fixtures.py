"""Lease isolation for tests that intentionally leave runner sessions active."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ouroboros.orchestrator import heartbeat


@contextmanager
def isolated_session_leases(root: Path) -> Iterator[None]:
    """Keep real locks local to one test, even when it reuses a worker's session ID."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(heartbeat, "LOCK_DIR", root / "locks")
        patch.setattr(heartbeat, "CANCELLATION_DIR", root / "signals")
        patch.setattr(heartbeat, "_HELD_LEASE_FDS", {})
        try:
            yield
        finally:
            # Close descriptors before restoring the worker's paths and lease table.
            errors: list[Exception] = []
            for session_id in tuple(heartbeat._HELD_LEASE_FDS):
                try:
                    heartbeat.release(session_id)
                except Exception as exc:
                    errors.append(exc)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise ExceptionGroup(
                    "Failed to release isolated session leases during teardown",
                    errors,
                )
