"""Tests for the :class:`Watchdog` runner."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ouroboros.events.base import BaseEvent
from ouroboros.runtime.controls import RuntimeControls
from ouroboros.runtime.watchdog import (
    WATCHDOG_AGGREGATE_TYPE,
    WATCHDOG_CANCEL_EVENT_TYPE,
    WATCHDOG_STOP_REASON_CODE,
    Watchdog,
    WatchdogDecision,
)


class _CapturingAppender:
    """Test double for ``EventStore.append`` — records every appended event."""

    def __init__(self) -> None:
        self.events: list[BaseEvent] = []

    async def append(self, event: BaseEvent) -> None:
        self.events.append(event)

    async def query_events(
        self,
        aggregate_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[BaseEvent]:
        del offset
        events = [
            event
            for event in self.events
            if (aggregate_id is None or event.aggregate_id == aggregate_id)
            and (event_type is None or event.type == event_type)
        ]
        return events[:limit]


def _fixed_now(value: datetime):
    return lambda: value


@pytest.mark.asyncio
async def test_under_budget_does_not_fire() -> None:
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    now = started + timedelta(seconds=30)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=600),
        event_appender=appender,
        now=_fixed_now(now),
    )

    decision = await watchdog.check(session_id="auto_001", session_started_at=started)

    assert decision is None
    assert appender.events == []
    assert not watchdog.has_fired_for("auto_001")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "started_at", "message"),
    [
        ("", datetime(2026, 5, 22, 10, 0, tzinfo=UTC), "session_id"),
        ("   ", datetime(2026, 5, 22, 10, 0, tzinfo=UTC), "session_id"),
        ("auto_naive", datetime(2026, 5, 22, 10, 0), "session_started_at"),
    ],
)
async def test_check_rejects_ambiguous_identity_and_time(
    session_id: str,
    started_at: datetime,
    message: str,
) -> None:
    """A watchdog cannot persist a blank identity or ambiguous timestamp."""
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=_CapturingAppender(),
        now=_fixed_now(datetime(2026, 5, 22, 10, 1, tzinfo=UTC)),
    )

    with pytest.raises(ValueError, match=message):
        await watchdog.check(session_id=session_id, session_started_at=started_at)


@pytest.mark.asyncio
async def test_exact_budget_does_not_fire() -> None:
    """At ``elapsed == budget`` the watchdog must NOT fire — strict
    inequality reserves the precise budget boundary for the session's
    own clean exit. Off-by-one mistakes here would cancel sessions that
    finish *exactly* on budget."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    now = started + timedelta(seconds=600)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=600),
        event_appender=appender,
        now=_fixed_now(now),
    )

    decision = await watchdog.check(session_id="auto_001", session_started_at=started)

    assert decision is None
    assert appender.events == []


@pytest.mark.asyncio
async def test_over_budget_fires_and_appends_event() -> None:
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    now = started + timedelta(seconds=601)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=600),
        event_appender=appender,
        now=_fixed_now(now),
    )

    decision = await watchdog.check(session_id="auto_001", session_started_at=started)

    assert isinstance(decision, WatchdogDecision)
    assert decision.session_id == "auto_001"
    assert decision.fired_at == now
    assert decision.elapsed_seconds == 601
    assert decision.configured_budget_seconds == 600
    assert decision.stop_reason_code == WATCHDOG_STOP_REASON_CODE

    # Exactly one event appended; shape matches the documented contract.
    assert len(appender.events) == 1
    event = appender.events[0]
    assert event.type == WATCHDOG_CANCEL_EVENT_TYPE
    assert event.aggregate_type == WATCHDOG_AGGREGATE_TYPE
    assert event.aggregate_id == "auto_001"
    assert event.data["reason"] == "wall_clock_exceeded"
    assert event.data["elapsed_seconds"] == 601
    assert event.data["configured_budget_seconds"] == 600
    assert event.data["fired_at"] == now.isoformat()
    assert event.data["session_started_at"] == started.isoformat()


@pytest.mark.asyncio
async def test_idempotent_within_instance() -> None:
    """A second check on the same session does not append a duplicate
    event — the in-memory ``_fired_sessions`` guard catches it."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    first = await watchdog.check(session_id="auto_dup", session_started_at=started)
    second = await watchdog.check(session_id="auto_dup", session_started_at=started)

    assert first is not None
    assert second is None
    assert len(appender.events) == 1
    assert watchdog.has_fired_for("auto_dup")


@pytest.mark.asyncio
async def test_concurrent_checks_append_only_one_cancel_event() -> None:
    """Concurrent phase checks cannot race before the fired marker is set."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)

    class BlockingAppender(_CapturingAppender):
        def __init__(self) -> None:
            super().__init__()
            self.append_started = asyncio.Event()
            self.release_append = asyncio.Event()

        async def append(self, event: BaseEvent) -> None:
            await super().append(event)
            self.append_started.set()
            await self.release_append.wait()

    appender = BlockingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    first = asyncio.create_task(
        watchdog.check(session_id="auto_concurrent", session_started_at=started)
    )
    await appender.append_started.wait()
    second = asyncio.create_task(
        watchdog.check(session_id="auto_concurrent", session_started_at=started)
    )
    await asyncio.sleep(0)

    assert len(appender.events) == 1
    assert not second.done()

    appender.release_append.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert isinstance(first_result, WatchdogDecision)
    assert second_result is None
    assert len(appender.events) == 1


@pytest.mark.asyncio
async def test_losing_owned_cas_check_does_not_claim_new_decision() -> None:
    """Only the watchdog that wins the durable CAS reports a new decision."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)

    class OwnedAppender(_CapturingAppender):
        async def query_events(self, **kwargs):  # noqa: ANN003
            return []

        async def append_watchdog_cancel_if_absent_with_status(
            self,
            event: BaseEvent,
        ) -> tuple[BaseEvent, bool]:
            if self.events:
                return self.events[0], False
            self.events.append(event)
            return event, True

    appender = OwnedAppender()
    first = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )
    second = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    first_result = await first.check(session_id="owned-cas", session_started_at=started)
    second_result = await second.check(session_id="owned-cas", session_started_at=started)

    assert isinstance(first_result, WatchdogDecision)
    assert second_result is None
    assert len(appender.events) == 1


@pytest.mark.asyncio
async def test_checks_for_different_sessions_do_not_share_a_slow_lock() -> None:
    """A blocked durable write for one session leaves other sessions responsive."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)

    class SlowAtomicAppender:
        def __init__(self) -> None:
            self.events: list[BaseEvent] = []
            self.slow_started = asyncio.Event()
            self.release_slow = asyncio.Event()

        async def append(self, event: BaseEvent) -> None:
            self.events.append(event)

        async def append_watchdog_cancel_if_absent(self, event: BaseEvent) -> BaseEvent:
            if event.aggregate_id == "slow-session":
                self.slow_started.set()
                await self.release_slow.wait()
            self.events.append(event)
            return event

    appender = SlowAtomicAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )
    slow = asyncio.create_task(
        watchdog.check(session_id="slow-session", session_started_at=started)
    )
    await appender.slow_started.wait()

    fast = await asyncio.wait_for(
        watchdog.check(session_id="fast-session", session_started_at=started),
        timeout=0.2,
    )
    assert fast is not None

    appender.release_slow.set()
    slow_result = await slow
    assert slow_result is not None
    assert {event.aggregate_id for event in appender.events} == {
        "slow-session",
        "fast-session",
    }


@pytest.mark.asyncio
async def test_concurrent_watchdogs_append_only_one_cancel_event() -> None:
    """Separate runners cannot race the persisted replay check."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)

    class BlockingQueryAppender(_CapturingAppender):
        def __init__(self) -> None:
            super().__init__()
            self.append_started = asyncio.Event()
            self.release_append = asyncio.Event()
            self.append_lock = asyncio.Lock()
            self.queries_started = asyncio.Event()
            self.release_queries = asyncio.Event()
            self.query_count = 0

        async def query_events(
            self,
            aggregate_id: str | None = None,
            event_type: str | None = None,
            limit: int = 50,
            offset: int = 0,
        ) -> list[BaseEvent]:
            self.query_count += 1
            existing = await super().query_events(aggregate_id, event_type, limit, offset)
            if self.query_count == 2:
                self.queries_started.set()
            await self.release_queries.wait()
            return existing

        async def append_watchdog_cancel_if_absent(self, event: BaseEvent) -> BaseEvent:
            async with self.append_lock:
                existing = await super().query_events(
                    aggregate_id=event.aggregate_id,
                    event_type=event.type,
                    limit=1,
                )
                if existing:
                    return existing[0]
                self.events.append(event)
                self.append_started.set()
                await self.release_append.wait()
                return event

    appender = BlockingQueryAppender()
    first = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )
    second = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    first_task = asyncio.create_task(
        first.check(session_id="auto_cross_instance", session_started_at=started)
    )
    second_task = asyncio.create_task(
        second.check(session_id="auto_cross_instance", session_started_at=started)
    )
    await appender.queries_started.wait()
    appender.release_queries.set()
    await appender.append_started.wait()
    await asyncio.sleep(0)
    assert not second_task.done()
    appender.release_append.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)

    assert isinstance(first_result, WatchdogDecision)
    assert second_result == first_result
    assert len(appender.events) == 1


@pytest.mark.asyncio
async def test_atomic_appender_winner_must_match_requested_session() -> None:
    """A broken CAS adapter cannot redirect a cancellation decision."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)

    class WrongWinnerAppender(_CapturingAppender):
        async def append_watchdog_cancel_if_absent(self, event: BaseEvent) -> BaseEvent:
            return event.model_copy(update={"aggregate_id": "other-session"})

    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=WrongWinnerAppender(),
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    with pytest.raises(ValueError, match="invalid cancellation event"):
        await watchdog.check(session_id="requested-session", session_started_at=started)


@pytest.mark.asyncio
async def test_durable_session_start_cannot_be_overridden_by_caller() -> None:
    """The watchdog uses the immutable session start as its time authority."""
    durable_started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    spoofed_started = durable_started - timedelta(hours=1)

    class DurableStartAppender(_CapturingAppender):
        async def replay(
            self,
            aggregate_type: str,
            aggregate_id: str,
            *,
            event_types: set[str] | None = None,
        ) -> list[BaseEvent]:
            return [
                event
                for event in self.events
                if event.aggregate_type == aggregate_type
                and event.aggregate_id == aggregate_id
                and (event_types is None or event.type in event_types)
            ]

    appender = DurableStartAppender()
    appender.events.append(
        BaseEvent(
            type="orchestrator.session.started",
            aggregate_type="session",
            aggregate_id="durable-start-session",
            data={"start_time": durable_started.isoformat()},
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(durable_started + timedelta(seconds=60)),
    )

    with pytest.raises(ValueError, match="does not match durable session start"):
        await watchdog.check(
            session_id="durable-start-session",
            session_started_at=spoofed_started,
        )

    assert len(appender.events) == 1


@pytest.mark.asyncio
async def test_malformed_durable_session_start_fails_closed() -> None:
    """A corrupt durable start cannot fall back to the row insertion time."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)

    class MalformedStartAppender(_CapturingAppender):
        async def replay(
            self,
            aggregate_type: str,
            aggregate_id: str,
            *,
            event_types: set[str] | None = None,
        ) -> list[BaseEvent]:
            return [
                BaseEvent(
                    type="orchestrator.session.started",
                    aggregate_type=aggregate_type,
                    aggregate_id=aggregate_id,
                    data={"start_time": "not-a-timestamp"},
                )
            ]

    appender = MalformedStartAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    with pytest.raises(ValueError, match="no valid start_time"):
        await watchdog.check(session_id="malformed-start", session_started_at=started)

    assert appender.events == []


@pytest.mark.asyncio
async def test_replay_skips_invalid_row_and_uses_later_valid_winner() -> None:
    """A corrupt newest row cannot hide a valid durable cancellation."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    fired_at = started + timedelta(seconds=60)
    appender = _CapturingAppender()
    appender.events.extend(
        [
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="multi-row-session",
                data={"reason": "manual"},
            ),
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="multi-row-session",
                data={
                    "reason": "wall_clock_exceeded",
                    "session_started_at": started.isoformat(),
                    "fired_at": fired_at.isoformat(),
                    "elapsed_seconds": 60,
                    "configured_budget_seconds": 10,
                },
            ),
        ]
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    decision = await watchdog.check(session_id="multi-row-session", session_started_at=started)

    assert decision is not None
    assert decision.fired_at == fired_at
    assert decision.elapsed_seconds == 60
    assert len(appender.events) == 2


@pytest.mark.asyncio
async def test_conflicting_valid_replay_winners_fail_closed() -> None:
    """Two contradictory durable winners must not be selected by row order."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    appender.events.extend(
        [
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="conflicting-session",
                data={
                    "reason": "wall_clock_exceeded",
                    "session_started_at": started.isoformat(),
                    "fired_at": (started + timedelta(seconds=60)).isoformat(),
                    "elapsed_seconds": 60,
                    "configured_budget_seconds": 10,
                },
            ),
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="conflicting-session",
                data={
                    "reason": "wall_clock_exceeded",
                    "session_started_at": started.isoformat(),
                    "fired_at": (started + timedelta(seconds=90)).isoformat(),
                    "elapsed_seconds": 90,
                    "configured_budget_seconds": 10,
                },
            ),
        ]
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    with pytest.raises(ValueError, match="conflicting durable cancellation decisions"):
        await watchdog.check(session_id="conflicting-session", session_started_at=started)


@pytest.mark.asyncio
async def test_replay_rejects_candidates_beyond_validation_bound() -> None:
    """A conflicting row beyond the replay page cannot be hidden by truncation."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    for _ in range(50):
        appender.events.append(
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="too-many-candidates",
                data={
                    "reason": "wall_clock_exceeded",
                    "session_started_at": started.isoformat(),
                    "fired_at": (started + timedelta(seconds=60)).isoformat(),
                    "elapsed_seconds": 60,
                    "configured_budget_seconds": 10,
                },
            )
        )
    appender.events.append(
        BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id="too-many-candidates",
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": started.isoformat(),
                "fired_at": (started + timedelta(seconds=90)).isoformat(),
                "elapsed_seconds": 90,
                "configured_budget_seconds": 10,
            },
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    with pytest.raises(ValueError, match="validation bound"):
        await watchdog.check(session_id="too-many-candidates", session_started_at=started)


@pytest.mark.asyncio
async def test_atomic_winner_can_be_ahead_of_contender_clock() -> None:
    """A durable CAS winner remains authoritative across runner clock skew."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    fired_at = started + timedelta(seconds=60)

    class WinnerAppender(_CapturingAppender):
        async def append_watchdog_cancel_if_absent(self, event: BaseEvent) -> BaseEvent:
            return event.model_copy(
                update={
                    "data": {
                        "reason": "wall_clock_exceeded",
                        "session_started_at": started.isoformat(),
                        "fired_at": fired_at.isoformat(),
                        "elapsed_seconds": 60,
                        "configured_budget_seconds": 10,
                    }
                }
            )

    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=WinnerAppender(),
        now=_fixed_now(started + timedelta(seconds=30)),
    )

    decision = await watchdog.check(session_id="clock-skew-session", session_started_at=started)

    assert decision is not None
    assert decision.fired_at == fired_at
    assert decision.elapsed_seconds == 60


@pytest.mark.asyncio
async def test_replay_normalizes_equivalent_timestamp_offsets() -> None:
    """Equivalent UTC timestamps do not create a false replay conflict."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    for session_started_at, fired_at in (
        (started.isoformat(), "2026-05-22T10:01:00+00:00"),
        ("2026-05-22T12:00:00+02:00", "2026-05-22T12:01:00+02:00"),
    ):
        appender.events.append(
            BaseEvent(
                type=WATCHDOG_CANCEL_EVENT_TYPE,
                aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                aggregate_id="equivalent-offsets",
                data={
                    "reason": "wall_clock_exceeded",
                    "session_started_at": session_started_at,
                    "fired_at": fired_at,
                    "elapsed_seconds": 60,
                    "configured_budget_seconds": 10,
                },
            )
        )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    decision = await watchdog.check(session_id="equivalent-offsets", session_started_at=started)

    assert decision is not None
    assert decision.fired_at == started + timedelta(seconds=60)


@pytest.mark.asyncio
async def test_future_dated_replay_is_not_a_watchdog_decision() -> None:
    """A future cancellation cannot terminate a session before its timestamp."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    now = started + timedelta(seconds=60)
    future_fired_at = now + timedelta(days=1)
    appender = _CapturingAppender()
    appender.events.append(
        BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id="future-session",
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": started.isoformat(),
                "fired_at": future_fired_at.isoformat(),
                "elapsed_seconds": int((future_fired_at - started).total_seconds()),
                "configured_budget_seconds": 10,
            },
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(now),
    )

    decision = await watchdog.check(session_id="future-session", session_started_at=started)

    assert decision is not None
    assert decision.fired_at == now
    assert len(appender.events) == 2


@pytest.mark.asyncio
async def test_malformed_replay_row_does_not_claim_watchdog_decision() -> None:
    """A malformed persisted row is ignored and replaced by a valid decision."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    now = started + timedelta(seconds=60)

    class MalformedReader(_CapturingAppender):
        async def query_events(self, **kwargs):  # noqa: ANN003
            return [
                BaseEvent(
                    type=WATCHDOG_CANCEL_EVENT_TYPE,
                    aggregate_type=WATCHDOG_AGGREGATE_TYPE,
                    aggregate_id="malformed-session",
                    data={
                        "reason": "manual",
                        "session_started_at": "not-a-date",
                        "fired_at": "not-a-date",
                        "elapsed_seconds": True,
                        "configured_budget_seconds": -1,
                    },
                )
            ]

    appender = MalformedReader()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(now),
    )

    decision = await watchdog.check(
        session_id="malformed-session",
        session_started_at=started,
    )

    assert decision is not None
    assert decision.fired_at == now
    assert decision.elapsed_seconds == 60
    assert len(appender.events) == 1


@pytest.mark.asyncio
async def test_idempotent_across_new_instance_when_event_exists() -> None:
    """A restarted watchdog replays cancellation without appending again."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    first = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )
    second = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    assert await first.check(session_id="auto_restart", session_started_at=started) is not None
    replayed = await second.check(session_id="auto_restart", session_started_at=started)

    assert replayed is not None
    assert replayed.session_id == "auto_restart"
    assert replayed.elapsed_seconds == 60
    assert len(appender.events) == 1
    assert second.has_fired_for("auto_restart")


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed_budget", [0, 10_000])
async def test_existing_cancel_replays_before_current_budget_gates(resumed_budget: int) -> None:
    """Persisted cancellation remains terminal even if resume controls change."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    fired_at = started + timedelta(seconds=60)
    appender = _CapturingAppender()
    appender.events.append(
        BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id="auto_resume_control_drift",
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": started.isoformat(),
                "fired_at": fired_at.isoformat(),
                "elapsed_seconds": 60,
                "configured_budget_seconds": 10,
            },
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=resumed_budget),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )

    replayed = await watchdog.check(
        session_id="auto_resume_control_drift",
        session_started_at=started,
    )

    assert replayed is not None
    assert replayed.fired_at == fired_at
    assert replayed.elapsed_seconds == 60
    assert replayed.configured_budget_seconds == 10
    assert len(appender.events) == 1
    assert watchdog.has_fired_for("auto_resume_control_drift")


@pytest.mark.asyncio
async def test_multiple_sessions_tracked_separately() -> None:
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    a = await watchdog.check(session_id="auto_A", session_started_at=started)
    b = await watchdog.check(session_id="auto_B", session_started_at=started)

    assert a is not None
    assert b is not None
    assert len(appender.events) == 2
    assert {e.aggregate_id for e in appender.events} == {"auto_A", "auto_B"}


@pytest.mark.asyncio
async def test_disabled_watchdog_never_fires() -> None:
    """``session_wall_clock_seconds == 0`` opts out — no event, no
    decision, no internal state change."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=0),
        event_appender=appender,
        now=_fixed_now(started + timedelta(days=7)),
    )

    decision = await watchdog.check(session_id="auto_off", session_started_at=started)

    assert decision is None
    assert appender.events == []
    assert not watchdog.has_fired_for("auto_off")


@pytest.mark.asyncio
async def test_resume_re_fires_when_elapsed_exceeds_after_paused_gap() -> None:
    """Resume semantics: a session that was paused inside the budget but
    resumed *after* it elapses must fire on the next check. The
    ``Watchdog`` instance does not persist state across pipeline runs;
    a *new* ``Watchdog`` instance after resume will see a fresh
    ``_fired_sessions`` set and fire on the next check past budget."""
    started = datetime(2026, 5, 22, 10, 0, 0, tzinfo=UTC)
    appender = _CapturingAppender()

    # First instance (pre-pause): under budget, does nothing.
    pre = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=600),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=120)),
    )
    assert await pre.check(session_id="auto_resume", session_started_at=started) is None

    # Process pauses, resumes a long time later → new ``Watchdog`` instance.
    post = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=600),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=900)),
    )
    decision = await post.check(session_id="auto_resume", session_started_at=started)

    assert decision is not None
    assert decision.elapsed_seconds == 900
    assert len(appender.events) == 1


def test_constants_documented() -> None:
    """Pin the public constants — the L2-2 pipeline-integration PR
    imports them by name, so a rename here is a contract break."""
    assert WATCHDOG_AGGREGATE_TYPE == "runtime_control"
    assert WATCHDOG_CANCEL_EVENT_TYPE == "runtime.watchdog.cancel"
    assert WATCHDOG_STOP_REASON_CODE == "watchdog_wall_clock_exceeded"


@pytest.mark.asyncio
async def test_replayed_offset_timestamp_is_normalized_to_utc() -> None:
    """A durable winner with an offset cannot leak a mixed-zone decision."""
    started = datetime(2026, 5, 22, 10, 0, tzinfo=UTC)
    appender = _CapturingAppender()
    appender.events.append(
        BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id="offset-session",
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": started.isoformat(),
                "fired_at": "2026-05-22T12:01:00+02:00",
                "elapsed_seconds": 60,
                "configured_budget_seconds": 10,
            },
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=10),
        event_appender=appender,
        now=_fixed_now(started + timedelta(seconds=60)),
    )

    decision = await watchdog.check(session_id="offset-session", session_started_at=started)

    assert decision is not None
    assert decision.fired_at == datetime(2026, 5, 22, 10, 1, tzinfo=UTC)
