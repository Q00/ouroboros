"""A run's first seal must satisfy the same timestamp check on write and recovery."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from ouroboros.boundary.events import RunContract, boundary_version_id
from ouroboros.boundary.ledger import (
    BoundaryLedger,
    BoundaryOrderError,
    RecoveryBound,
    RecoveryNoPackage,
    recovery_projection,
    verify_boundary_order,
)
from ouroboros.persistence.event_store import EventStore, sqlite_database_url

from .conftest import INPUT_DIGEST
from .journal_fixtures import admission_receipt


@asynccontextmanager
async def _open_ledger(path: Path):
    store = EventStore(sqlite_database_url(path))
    await store.initialize()
    try:
        yield BoundaryLedger(store)
    finally:
        await store.close()


@pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "construction_failed"])
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["rollback", "equal", "later"])
@patch("ouroboros.events.base.datetime")
async def test_first_seal_order_survives_reopen(
    clock, tmp_path: Path, seed, package, base_checkout, frozen: bool, offset: int
) -> None:
    path = tmp_path / "events.db"
    run = "exec_order"
    key = boundary_version_id(run, 1)
    enabled_at = datetime(2026, 1, 1, tzinfo=UTC)

    async def seal(ledger: BoundaryLedger) -> None:
        if frozen:
            await ledger.record_package_frozen(key, package, seed=seed)
        else:
            await ledger.record_construction_failed(
                key, seed_digest=package.seed_digest, input_digest=INPUT_DIGEST, reason="parse"
            )

    async with _open_ledger(path) as ledger:
        clock.now.return_value = enabled_at
        # A smaller seal ID is valid at equal times across these two aggregates.
        with patch("ouroboros.events.base.uuid4", return_value="b"):
            await ledger.record_check_package_enabled(run, RunContract(check_timeout_seconds=120))
        before = await ledger.events(run)
        clock.now.return_value = enabled_at + timedelta(microseconds=offset)
        with patch("ouroboros.events.base.uuid4", return_value="a"):
            if offset < 0:
                with pytest.raises(BoundaryOrderError, match="enabled record"):
                    await seal(ledger)
                assert await ledger.events(key) == []
                assert await ledger.events(run) == before
                clock.now.return_value = enabled_at + timedelta(seconds=1)
            await seal(ledger)
        if frozen:
            clock.now.return_value = enabled_at + timedelta(seconds=2)
            await ledger.record_admission(key, admission_receipt(package, base_checkout))
        clock.now.return_value = enabled_at + timedelta(seconds=3)
        await ledger.record_actor_started(run, [key])

    async with _open_ledger(path) as reopened:
        events = await reopened.events(run)
        versions = await reopened.run_versions(run)
        assert events == before
        assert verify_boundary_order(versions[1], run_events=events) == ()
        result = recovery_projection(run, events, versions)
        assert isinstance(result, RecoveryBound if frozen else RecoveryNoPackage)
