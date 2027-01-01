"""Persistence crash and recovery cases for the runtime watchdog."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from ouroboros.core.errors import PersistenceError
from ouroboros.events.base import BaseEvent
from ouroboros.persistence import watchdog as watchdog_persistence
from ouroboros.persistence.event_store import EventStore
from ouroboros.persistence.schema import events_table
from ouroboros.runtime.controls import RuntimeControls
from ouroboros.runtime.watchdog import (
    WATCHDOG_AGGREGATE_TYPE,
    WATCHDOG_CANCEL_EVENT_TYPE,
    Watchdog,
)


@pytest.fixture
async def event_store(tmp_path: Path):
    """Create an initialized file backed store for crash recovery tests."""
    store = EventStore(f"sqlite+aiosqlite:///{tmp_path / 'watchdog.db'}")
    await store.initialize()
    yield store
    await store.close()


def _cancel_event(session_id: str, *, marker: str = "first") -> BaseEvent:
    return BaseEvent(
        type=WATCHDOG_CANCEL_EVENT_TYPE,
        aggregate_type=WATCHDOG_AGGREGATE_TYPE,
        aggregate_id=session_id,
        data={
            "reason": "wall_clock_exceeded",
            "marker": marker,
            "session_started_at": "2026-05-22T10:00:00+00:00",
            "fired_at": "2026-05-22T10:01:00+00:00",
            "elapsed_seconds": 60,
            "configured_budget_seconds": 10,
        },
    )


@pytest.mark.asyncio
async def test_public_watchdog_append_rejects_raw_inputs(event_store: EventStore) -> None:
    """The direct CAS API keeps malformed values inside the persistence boundary."""
    with pytest.raises(PersistenceError, match="BaseEvent"):
        await event_store.append_watchdog_cancel_if_absent(  # type: ignore[arg-type]
            {"type": WATCHDOG_CANCEL_EVENT_TYPE}
        )

    with pytest.raises(PersistenceError, match="BaseEvent"):
        await event_store.append({"type": WATCHDOG_CANCEL_EVENT_TYPE})  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [None, {}, {"type": "raw.event"}])
async def test_append_batch_rejects_non_batch_inputs(
    event_store: EventStore,
    batch: object,
) -> None:
    """Scalar and mapping inputs cannot cross the batch persistence boundary."""
    with pytest.raises(PersistenceError, match="iterable of BaseEvent"):
        await event_store.append_batch(batch)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_append_batch_materializes_one_shot_iterables(
    event_store: EventStore,
) -> None:
    """Validation must not consume a generator before the insert transaction."""
    event = BaseEvent(
        type="runtime.batch.input-tested",
        aggregate_type="runtime_test",
        aggregate_id="one-shot-batch",
    )

    await event_store.append_batch(event_item for event_item in (event,))

    stored = await event_store.replay("runtime_test", "one-shot-batch")
    assert [item.id for item in stored] == [event.id]


@pytest.mark.asyncio
async def test_append_batch_bounds_one_shot_iterables(event_store: EventStore) -> None:
    """An unbounded producer cannot consume memory before batch validation."""

    def endless_events():
        while True:
            yield BaseEvent(
                type="runtime.batch.bound-tested",
                aggregate_type="runtime_test",
                aggregate_id="bounded-batch",
            )

    with pytest.raises(PersistenceError, match="at most 10000 events"):
        await event_store.append_batch(endless_events())

    assert await event_store.replay("runtime_test", "bounded-batch") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        BaseEvent.model_construct(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id=None,
            data={},
        ),
        BaseEvent.model_construct(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id="malformed-payload",
            data=None,
        ),
    ],
)
async def test_watchdog_cas_rejects_constructed_malformed_events(
    event_store: EventStore,
    event: BaseEvent,
) -> None:
    """Malformed model-constructed events fail closed at the persistence boundary."""
    with pytest.raises(PersistenceError, match="(session ID|mapping payload)"):
        await event_store.append_watchdog_cancel_if_absent(event)


@pytest.mark.asyncio
async def test_watchdog_cancel_cannot_bypass_conditional_append_paths(
    event_store: EventStore,
) -> None:
    """Every generic writer preserves the watchdog one-winner boundary."""
    event = _cancel_event("guarded-session")

    with pytest.raises(PersistenceError, match="ordinary append-only"):
        await event_store.append_durable(event, timeout=1.0)

    with pytest.raises(PersistenceError, match="append_watchdog_cancel_if_absent"):
        await event_store.append_with_rowid(event)

    with pytest.raises(PersistenceError, match="cannot be appended in a batch"):
        await event_store.append_batch([event])

    assert await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "guarded-session") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("reason", "manual", "canonical cancellation reason"),
        ("fired_at", "not-a-timestamp", "valid fired_at timestamp"),
        ("elapsed_seconds", True, "non-negative integer elapsed_seconds"),
        ("configured_budget_seconds", -1, "non-negative integer configured_budget_seconds"),
        ("session_started_at", "", "non-empty session_started_at"),
    ],
)
async def test_watchdog_cas_rejects_malformed_payload(
    event_store: EventStore,
    field: str,
    value: object,
    message: str,
) -> None:
    """Malformed cancellation metadata cannot claim the durable winner."""
    original = _cancel_event("malformed-watchdog")
    event = original.model_copy(update={"data": {**original.data, field: value}})

    with pytest.raises(PersistenceError, match=message):
        await event_store.append_watchdog_cancel_if_absent(event)

    assert await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "malformed-watchdog") == []


@pytest.mark.asyncio
async def test_watchdog_cas_rejects_inconsistent_elapsed_metadata(
    event_store: EventStore,
) -> None:
    """A cancellation cannot claim an elapsed value unrelated to its timestamps."""
    original = _cancel_event("inconsistent-watchdog")
    event = original.model_copy(update={"data": {**original.data, "elapsed_seconds": 11}})

    with pytest.raises(PersistenceError, match="match the timestamps"):
        await event_store.append_watchdog_cancel_if_absent(event)

    assert await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "inconsistent-watchdog") == []


@pytest.mark.asyncio
async def test_watchdog_cas_rejects_future_dated_cancellation(event_store: EventStore) -> None:
    """A future cancellation cannot claim the durable winner."""
    fired_at = datetime.now(UTC) + timedelta(minutes=5)
    event = _cancel_event("future-persistence").model_copy(
        update={
            "data": {
                "reason": "wall_clock_exceeded",
                "session_started_at": (fired_at - timedelta(seconds=60)).isoformat(),
                "fired_at": fired_at.isoformat(),
                "elapsed_seconds": 60,
                "configured_budget_seconds": 10,
            }
        }
    )

    with pytest.raises(PersistenceError, match="not to be in the future"):
        await event_store.append_watchdog_cancel_if_absent(event)

    assert await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "future-persistence") == []


@pytest.mark.asyncio
async def test_watchdog_cas_fails_closed_on_malformed_existing_row(
    event_store: EventStore,
) -> None:
    """A pre-existing corrupt row cannot be accepted as the durable winner."""
    assert event_store._engine is not None
    async with event_store._engine.begin() as conn:
        await conn.execute(
            events_table.insert().values(
                id="corrupt-watchdog-row",
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="corrupt-existing",
                event_type=WATCHDOG_CANCEL_EVENT_TYPE,
                payload={"reason": "manual"},
                timestamp=datetime(2026, 5, 22, 10, 1, tzinfo=UTC),
            )
        )

    with pytest.raises(PersistenceError, match="canonical cancellation reason"):
        await event_store.append_watchdog_cancel_if_absent(_cancel_event("corrupt-existing"))

    stored = await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "corrupt-existing")
    assert [event.id for event in stored] == ["corrupt-watchdog-row"]


@pytest.mark.asyncio
async def test_watchdog_cas_fails_closed_on_multiple_existing_rows(
    event_store: EventStore,
) -> None:
    """A second durable winner cannot be hidden by first-row selection."""
    first = _cancel_event("multiple-existing", marker="first")
    second = _cancel_event("multiple-existing", marker="second").model_copy(
        update={
            "data": {
                **_cancel_event("multiple-existing", marker="second").data,
                "fired_at": "2026-05-22T10:01:30+00:00",
                "elapsed_seconds": 90,
            }
        }
    )
    assert event_store._engine is not None
    async with event_store._engine.begin() as conn:
        await conn.execute(events_table.insert(), [first.to_db_dict(), second.to_db_dict()])

    with pytest.raises(PersistenceError, match="multiple durable"):
        await event_store.append_watchdog_cancel_if_absent(_cancel_event("multiple-existing"))

    stored = await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "multiple-existing")
    assert {event.id for event in stored} == {first.id, second.id}


@pytest.mark.asyncio
async def test_watchdog_cas_returns_the_first_durable_winner(event_store: EventStore) -> None:
    """A replay or concurrent retry returns one row instead of duplicating cancellation."""
    first = _cancel_event("cas-session", marker="first")
    second = _cancel_event("cas-session", marker="retry")

    winner = await event_store.append_watchdog_cancel_if_absent(first)
    replayed_winner = await event_store.append_watchdog_cancel_if_absent(second)

    assert winner.id == first.id
    assert replayed_winner.id == first.id
    stored = await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "cas-session")
    assert [event.id for event in stored] == [first.id]


@pytest.mark.asyncio
async def test_cas_loser_observes_durable_cancel_without_a_new_decision(
    event_store: EventStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both watchers see one cancellation even though only its writer wins."""
    other = EventStore(f"sqlite+aiosqlite:///{tmp_path / 'watchdog.db'}")
    await other.initialize()
    barrier = asyncio.Barrier(2)
    stores = (event_store, other)
    now = datetime.now(UTC) - timedelta(seconds=1)
    started = now - timedelta(seconds=120)
    controls = RuntimeControls(session_wall_clock_seconds=60)
    watchers = tuple(Watchdog(controls, store, now=lambda: now) for store in stores)
    try:
        # Hold both empty replay reads before either watchdog attempts CAS.
        with monkeypatch.context() as patch:
            for store in stores:
                query = store.query_events

                async def synchronized_query(*args, _query=query, **kwargs):  # noqa: ANN002, ANN003
                    rows = await _query(*args, **kwargs)
                    if kwargs.get("event_type") == WATCHDOG_CANCEL_EVENT_TYPE:
                        assert rows == []
                        await barrier.wait()
                    return rows

                patch.setattr(store, "query_events", synchronized_query)
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        watcher.check(session_id="auto_shared", session_started_at=started)
                        for watcher in watchers
                    )
                ),
                timeout=10,
            )

        assert sum(result is not None for result in results) == 1
        assert all(watcher.has_fired_for("auto_shared") for watcher in watchers)
        assert all(not watcher.has_fired_for("auto_other") for watcher in watchers)
        stored = await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "auto_shared")
        assert len(stored) == 1
        assert stored[0].type == WATCHDOG_CANCEL_EVENT_TYPE

        fresh = Watchdog(controls, other, now=lambda: now)
        replayed = await fresh.check(session_id="auto_shared", session_started_at=started)
        assert replayed == next(result for result in results if result is not None)
        assert fresh.has_fired_for("auto_shared")
        assert not fresh.has_fired_for("auto_other")
        assert len(await other.replay(WATCHDOG_AGGREGATE_TYPE, "auto_shared")) == 1
    finally:
        await other.close()


@pytest.mark.asyncio
async def test_partial_insert_rolls_back_and_retry_recovers(
    event_store: EventStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash after insertion but before commit leaves no half event behind."""
    original_insert = watchdog_persistence._insert_event

    async def insert_then_crash(conn, event, picker_projection_ready):  # noqa: ANN001
        await original_insert(conn, event, picker_projection_ready)
        raise RuntimeError("simulated worker crash before commit")

    monkeypatch.setattr(watchdog_persistence, "_insert_event", insert_then_crash)
    event = _cancel_event("partial-write")
    with pytest.raises(PersistenceError, match="Failed to conditionally append"):
        await event_store.append_watchdog_cancel_if_absent(event)

    assert await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "partial-write") == []

    monkeypatch.undo()
    recovered = await event_store.append_watchdog_cancel_if_absent(event)
    assert recovered.id == event.id
    assert len(await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "partial-write")) == 1


@pytest.mark.asyncio
async def test_ambiguous_commit_replays_after_retry(
    event_store: EventStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit that succeeds before reporting failure remains idempotently recoverable."""
    original_commit = aiosqlite.Connection.commit
    failed_once = False

    async def commit_then_report_failure(connection):  # noqa: ANN001
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            await original_commit(connection)
            raise RuntimeError("simulated crash after commit")
        await original_commit(connection)

    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_then_report_failure)
    event = _cancel_event("ambiguous-commit")
    with pytest.raises(PersistenceError, match="Failed to conditionally append"):
        await event_store.append_watchdog_cancel_if_absent(event)

    monkeypatch.undo()
    recovered = await event_store.append_watchdog_cancel_if_absent(
        _cancel_event("ambiguous-commit", marker="recovery")
    )
    assert recovered.id == event.id
    assert len(await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "ambiguous-commit")) == 1


@pytest.mark.asyncio
async def test_cancelled_commit_settles_then_replays(
    event_store: EventStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caller cancellation cannot interrupt the commit and cause a duplicate retry."""
    original_commit = aiosqlite.Connection.commit
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_commit(connection):  # noqa: ANN001
        entered.set()
        await release.wait()
        await original_commit(connection)

    monkeypatch.setattr(aiosqlite.Connection, "commit", gated_commit)
    event = _cancel_event("cancelled-commit")
    task = asyncio.create_task(event_store.append_watchdog_cancel_if_absent(event))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    monkeypatch.undo()
    recovered = await event_store.append_watchdog_cancel_if_absent(
        _cancel_event("cancelled-commit", marker="recovery")
    )
    assert recovered.id == event.id
    assert len(await event_store.replay(WATCHDOG_AGGREGATE_TYPE, "cancelled-commit")) == 1


@pytest.mark.asyncio
async def test_replay_uses_requested_session_and_safe_metadata_defaults() -> None:
    """Corrupt replay metadata cannot redirect or poison a resumed decision."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    now = started + timedelta(seconds=60)

    class CorruptReader:
        def __init__(self) -> None:
            self.events: list[BaseEvent] = []

        async def query_events(self, **kwargs):  # noqa: ANN003
            return [
                BaseEvent(
                    type=WATCHDOG_CANCEL_EVENT_TYPE,
                    aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                    aggregate_id="other-session",
                    data={
                        "fired_at": "not-a-date",
                        "elapsed_seconds": True,
                        "configured_budget_seconds": "-1",
                    },
                )
            ]

        async def append(self, event: BaseEvent) -> None:
            self.events.append(event)

    appender = CorruptReader()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,  # type: ignore[arg-type]
        now=lambda: now,
    )

    decision = await watchdog.check(session_id="requested-session", session_started_at=started)

    assert decision is not None
    assert decision.session_id == "requested-session"
    assert decision.fired_at == now
    assert decision.elapsed_seconds == 60
    assert decision.configured_budget_seconds == 10
    assert len(appender.events) == 1
