"""Wall-clock watchdog for ``ooo auto`` sessions (L2 v1 of #1157 / #1172).

The :class:`Watchdog` is checked at phase boundaries in the auto
pipeline's main loop (integration lands in L2-2, this PR ships the
runner). On each check it compares ``now() - session_started_at``
against :attr:`RuntimeControls.session_wall_clock_seconds`; if exceeded
*and* the watchdog has not yet fired for this session, it appends a
:data:`WATCHDOG_CANCEL_EVENT_TYPE` event to the EventStore and returns
a :class:`WatchdogDecision`.

Resume semantics
----------------

Timer state is *implicit* in the session's persisted ``created_at``
timestamp (``AutoPipelineState.created_at``) and the EventStore. On
resume, the watchdog reads the same ``created_at`` value and re-checks
against ``now()`` — a session paused inside the budget but resumed
*after* it elapses fires the cancellation immediately at the next
check, with no separate serialization step. See #1172 for the
fuller rationale (the earlier draft proposed restarting from the
resume moment; that was wrong and the redesign explicitly corrects
it).

Idempotency
-----------

The watchdog records its decision in-memory after firing
(``_fired_sessions``) so a follow-up check on the same session does
not append a duplicate event. The cancellation is recoverable across
process restarts via EventStore replay; the in-memory guard only
protects against duplicates within a single pipeline run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable

from ouroboros.events.base import BaseEvent
from ouroboros.runtime.controls import RuntimeControls

__all__ = [
    "WATCHDOG_AGGREGATE_TYPE",
    "WATCHDOG_CANCEL_EVENT_TYPE",
    "WATCHDOG_STOP_REASON_CODE",
    "Watchdog",
    "WatchdogDecision",
]


WATCHDOG_AGGREGATE_TYPE: str = "runtime_control"
"""EventStore ``aggregate_type`` for watchdog events. Confirmed additive
to the v1 projection vocabulary via #1172 / #946 informational comment."""

WATCHDOG_CANCEL_EVENT_TYPE: str = "runtime.watchdog.cancel"
"""Sole event family for the watchdog in v1. The v2 expansion path
(WAIT / RETRY / UNSTUCK directives) is intentionally absent."""

WATCHDOG_STOP_REASON_CODE: str = "watchdog_wall_clock_exceeded"
"""Adds the 9th canonical stop_reason_code. The auto pipeline
(L2-2 follow-up) sets this on the result envelope when a watchdog
cancel event is observed."""

_SESSION_STARTED_EVENT_TYPE = "orchestrator.session.started"
_MAX_REPLAY_CANDIDATES = 50


@runtime_checkable
class _EventAppender(Protocol):
    """Minimal protocol the watchdog needs from the EventStore.

    Only ``append`` is consumed. Real production code passes the live
    :class:`ouroboros.persistence.event_store.EventStore` instance;
    tests pass a stub that captures appended events.
    """

    async def append(self, event: BaseEvent) -> None: ...


@runtime_checkable
class _AtomicWatchdogEventAppender(Protocol):
    """Optional durable compare-and-set hook for watchdog cancellation."""

    async def append_watchdog_cancel_if_absent(self, event: BaseEvent) -> BaseEvent: ...


@runtime_checkable
class _OwnedAtomicWatchdogEventAppender(Protocol):
    """Optional CAS hook that reports whether this caller inserted the row."""

    async def append_watchdog_cancel_if_absent_with_status(
        self,
        event: BaseEvent,
    ) -> tuple[BaseEvent, bool]: ...


@runtime_checkable
class _WatchdogEventReader(Protocol):
    """Optional EventStore replay hook used for restart idempotency."""

    async def query_events(
        self,
        aggregate_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[BaseEvent]: ...


@runtime_checkable
class _SessionStartReader(Protocol):
    """Optional durable session-start replay hook."""

    async def replay(
        self,
        aggregate_type: str,
        aggregate_id: str,
        *,
        event_types: set[str] | None = None,
    ) -> list[BaseEvent]: ...


@dataclass(frozen=True, slots=True)
class WatchdogDecision:
    """Outcome of a single :meth:`Watchdog.check` call when the budget
    was exceeded.

    Attributes
    ----------
    session_id:
        The cancelled session's ``auto_session_id``.
    fired_at:
        Wall-clock UTC moment of the firing decision.
    elapsed_seconds:
        Integer floor of ``fired_at - session_started_at``.
    configured_budget_seconds:
        The :attr:`RuntimeControls.session_wall_clock_seconds` that
        was active when the watchdog fired.
    """

    session_id: str
    fired_at: datetime
    elapsed_seconds: int
    configured_budget_seconds: int

    @property
    def stop_reason_code(self) -> str:
        """The 9th canonical stop_reason_code for the envelope surface."""
        return WATCHDOG_STOP_REASON_CODE


class Watchdog:
    """Wall-clock watchdog for ``ooo auto`` sessions.

    Lifecycle:

    1. ``ooo auto`` instantiates one ``Watchdog`` per pipeline run
       with the active :class:`RuntimeControls` and a reference to the
       EventStore.
    2. At each phase boundary the pipeline calls
       :meth:`check`. If the budget has elapsed and the session has
       not already fired, the watchdog appends a
       ``runtime.watchdog.cancel`` event and returns the decision.
    3. The pipeline transitions to BLOCKED with
       ``stop_reason_code = "watchdog_wall_clock_exceeded"`` (L2-2).

    The watchdog never re-fires for the same ``session_id`` within a
    single ``Watchdog`` instance.
    """

    def __init__(
        self,
        controls: RuntimeControls,
        event_appender: _EventAppender,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """
        Parameters
        ----------
        controls:
            The active runtime-control configuration.
        event_appender:
            Anything satisfying the :class:`_EventAppender` protocol —
            in production this is the live EventStore.
        now:
            Optional clock injection point (``() -> datetime``). Defaults
            to ``datetime.now(UTC)``. Tests pass a frozen ``now`` to
            exercise the budget-exceeded path without sleeping.
        """
        self._controls = controls
        self._appender = event_appender
        self._now: Callable[[], datetime] = now or (lambda: datetime.now(UTC))
        self._fired_sessions: set[str] = set()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_lock_users: dict[str, int] = {}

    @property
    def controls(self) -> RuntimeControls:
        return self._controls

    async def check(
        self,
        *,
        session_id: str,
        session_started_at: datetime,
    ) -> WatchdogDecision | None:
        """Return a :class:`WatchdogDecision` iff the watchdog fires now.

        Returns ``None`` for any of the following:

        - The watchdog is disabled (``session_wall_clock_seconds == 0``).
        - The elapsed time is still under budget.
        - The watchdog has already fired for *session_id* on this
          ``Watchdog`` instance.

        Side effect: when the watchdog *does* fire, exactly one
        ``runtime.watchdog.cancel`` event is appended to the
        configured event appender.
        """
        _validate_check_inputs(session_id, session_started_at)
        session_started_at = session_started_at.astimezone(UTC)
        session_lock = self._lock_for_session(session_id)
        try:
            async with session_lock:
                return await self._check_locked(
                    session_id=session_id,
                    session_started_at=session_started_at,
                )
        finally:
            self._release_session_lock(session_id, session_lock)

    async def _check_locked(
        self,
        *,
        session_id: str,
        session_started_at: datetime,
    ) -> WatchdogDecision | None:
        """Check one session while allowing unrelated sessions to proceed."""
        if session_id in self._fired_sessions:
            return None
        now = _as_utc_datetime(self._now(), field="now")
        session_started_at = await self._resolve_durable_session_started_at(
            session_id=session_id,
            requested_started_at=session_started_at,
        )
        elapsed_seconds = int((now - session_started_at).total_seconds())
        budget = self._controls.session_wall_clock_seconds
        replayed = await self._replay_existing_decision(
            session_id=session_id,
            session_started_at=session_started_at,
            fired_at_default=now,
            elapsed_seconds_default=elapsed_seconds,
            budget_default=budget,
        )
        if replayed is not None:
            return replayed
        if not self._controls.watchdog_enabled:
            return None
        if elapsed_seconds <= budget:
            return None
        decision = WatchdogDecision(
            session_id=session_id,
            fired_at=now,
            elapsed_seconds=elapsed_seconds,
            configured_budget_seconds=budget,
        )
        event = BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id=session_id,
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": session_started_at.isoformat(),
                "fired_at": now.isoformat(),
                "elapsed_seconds": elapsed_seconds,
                "configured_budget_seconds": budget,
            },
        )
        if isinstance(self._appender, _OwnedAtomicWatchdogEventAppender):
            (
                persisted_event,
                inserted,
            ) = await self._appender.append_watchdog_cancel_if_absent_with_status(event)
            if not _is_valid_cancel_event(
                persisted_event,
                session_id=session_id,
                session_started_at=session_started_at,
            ):
                raise ValueError("Watchdog atomic appender returned an invalid cancellation event")
            decision = self._decision_from_event(
                persisted_event,
                session_id=session_id,
                fired_at_default=now,
                elapsed_seconds_default=elapsed_seconds,
                budget_default=budget,
            )
            self._fired_sessions.add(session_id)
            return decision if inserted else None
        if isinstance(self._appender, _AtomicWatchdogEventAppender):
            persisted_event = await self._appender.append_watchdog_cancel_if_absent(event)
            if not _is_valid_cancel_event(
                persisted_event,
                session_id=session_id,
                session_started_at=session_started_at,
            ):
                raise ValueError("Watchdog atomic appender returned an invalid cancellation event")
            decision = self._decision_from_event(
                persisted_event,
                session_id=session_id,
                fired_at_default=now,
                elapsed_seconds_default=elapsed_seconds,
                budget_default=budget,
            )
            self._fired_sessions.add(session_id)
            return decision
        else:
            await self._appender.append(event)
        self._fired_sessions.add(session_id)
        return decision

    async def _resolve_durable_session_started_at(
        self,
        *,
        session_id: str,
        requested_started_at: datetime,
    ) -> datetime:
        """Pin the caller's timestamp to the immutable session-start event."""
        if not isinstance(self._appender, _SessionStartReader):
            return requested_started_at
        starts = await self._appender.replay(
            "session",
            session_id,
            event_types={_SESSION_STARTED_EVENT_TYPE},
        )
        if not starts:
            return requested_started_at

        durable_starts: list[datetime] = []
        for event in starts:
            if not isinstance(event, BaseEvent):
                continue
            if (
                event.type != _SESSION_STARTED_EVENT_TYPE
                or event.aggregate_type != "session"
                or event.aggregate_id != session_id
            ):
                continue
            data = event.data
            raw_started_at = data.get("start_time") if isinstance(data, dict) else None
            durable_started_at = _coerce_datetime(raw_started_at)
            if durable_started_at is None:
                raise ValueError("Watchdog durable session start has no valid start_time timestamp")
            durable_starts.append(durable_started_at)

        if not durable_starts:
            return requested_started_at
        if len(set(durable_starts)) != 1:
            raise ValueError("Watchdog session-start replay returned conflicting timestamps")
        durable_started_at = durable_starts[0]
        if durable_started_at != requested_started_at:
            raise ValueError("Watchdog session_started_at does not match durable session start")
        return durable_started_at

    def _lock_for_session(self, session_id: str) -> asyncio.Lock:
        """Return a lock that serializes only checks for ``session_id``."""
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        self._session_lock_users[session_id] = self._session_lock_users.get(session_id, 0) + 1
        return lock

    def _release_session_lock(self, session_id: str, lock: asyncio.Lock) -> None:
        """Drop idle per-session lock state without touching fired decisions."""
        users = self._session_lock_users.get(session_id, 0) - 1
        if users > 0:
            self._session_lock_users[session_id] = users
            return
        self._session_lock_users.pop(session_id, None)
        if self._session_locks.get(session_id) is lock:
            self._session_locks.pop(session_id, None)

    def _decision_from_event(
        self,
        event: BaseEvent,
        *,
        session_id: str,
        fired_at_default: datetime,
        elapsed_seconds_default: int,
        budget_default: int,
    ) -> WatchdogDecision:
        """Build a decision from the durable winner of a cancellation race."""
        fired_at = _coerce_datetime(event.data.get("fired_at")) or fired_at_default
        return WatchdogDecision(
            session_id=session_id,
            fired_at=fired_at,
            elapsed_seconds=_coerce_int(
                event.data.get("elapsed_seconds"),
                default=elapsed_seconds_default,
            ),
            configured_budget_seconds=_coerce_int(
                event.data.get("configured_budget_seconds"),
                default=budget_default,
            ),
        )

    async def _replay_existing_decision(
        self,
        *,
        session_id: str,
        session_started_at: datetime,
        fired_at_default: datetime,
        elapsed_seconds_default: int,
        budget_default: int,
    ) -> WatchdogDecision | None:
        """Replay a persisted cancel event before evaluating current controls."""
        if isinstance(self._appender, _WatchdogEventReader):
            existing = await self._appender.query_events(
                aggregate_id=session_id,
                event_type=WATCHDOG_CANCEL_EVENT_TYPE,
                limit=_MAX_REPLAY_CANDIDATES + 1,
            )
            if len(existing) > _MAX_REPLAY_CANDIDATES:
                raise ValueError(
                    "Watchdog replay returned more durable cancellation candidates "
                    "than the validation bound"
                )
            valid_events: list[BaseEvent] = []
            for event in existing:
                if not _is_valid_cancel_event(
                    event,
                    session_id=session_id,
                    session_started_at=session_started_at,
                    now=fired_at_default,
                ):
                    continue
                valid_events.append(event)
            if valid_events:
                first = valid_events[0]
                first_metadata = _cancel_event_metadata(first)
                if any(
                    _cancel_event_metadata(event) != first_metadata for event in valid_events[1:]
                ):
                    raise ValueError(
                        "Watchdog replay found conflicting durable cancellation decisions"
                    )
                self._fired_sessions.add(session_id)
                return self._decision_from_event(
                    first,
                    session_id=session_id,
                    fired_at_default=fired_at_default,
                    elapsed_seconds_default=elapsed_seconds_default,
                    budget_default=budget_default,
                )
        return None

    def has_fired_for(self, session_id: str) -> bool:
        """Test/inspection helper — True iff this instance has already
        fired the watchdog for *session_id*."""
        return session_id in self._fired_sessions


def _coerce_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _as_utc_datetime(value: object, *, field: str) -> datetime:
    """Require an aware clock value and normalize it to UTC."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"Watchdog {field} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _validate_check_inputs(session_id: object, session_started_at: object) -> None:
    """Reject ambiguous session identities and timestamps before persistence."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("Watchdog session_id must be a non-empty string")
    _as_utc_datetime(session_started_at, field="session_started_at")


def _coerce_int(value: object, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str):
        try:
            parsed = int(value)
        except ValueError:
            return default
        return parsed if parsed >= 0 else default
    return default


def _is_valid_cancel_event_data(data: object) -> bool:
    """Reject malformed replay rows before they become runtime decisions."""
    if not isinstance(data, dict) or data.get("reason") != "wall_clock_exceeded":
        return False
    for key in ("session_started_at", "fired_at"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            return False
        if _coerce_datetime(data[key]) is None:
            return False
    for key in ("elapsed_seconds", "configured_budget_seconds"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
    return True


def _cancel_event_metadata(event: BaseEvent) -> tuple[datetime, datetime, int, int]:
    """Return canonical replay metadata after validation has succeeded."""
    started_at = _coerce_datetime(event.data["session_started_at"])
    fired_at = _coerce_datetime(event.data["fired_at"])
    elapsed_seconds = event.data["elapsed_seconds"]
    configured_budget = event.data["configured_budget_seconds"]
    if (
        started_at is None
        or fired_at is None
        or isinstance(elapsed_seconds, bool)
        or not isinstance(elapsed_seconds, int)
        or isinstance(configured_budget, bool)
        or not isinstance(configured_budget, int)
    ):
        raise ValueError("Watchdog replay metadata became invalid after validation")
    return started_at, fired_at, elapsed_seconds, configured_budget


def _is_valid_cancel_event(
    event: object,
    *,
    session_id: str,
    session_started_at: datetime,
    now: datetime | None = None,
) -> bool:
    """Accept a replay or CAS winner only when it matches the requested session."""
    if not isinstance(event, BaseEvent):
        return False
    if (
        event.type != WATCHDOG_CANCEL_EVENT_TYPE
        or event.aggregate_type != WATCHDOG_AGGREGATE_TYPE
        or event.aggregate_id != session_id
    ):
        return False
    if not _is_valid_cancel_event_data(event.data):
        return False
    persisted_started = _coerce_datetime(event.data["session_started_at"])
    fired_at = _coerce_datetime(event.data["fired_at"])
    if persisted_started != session_started_at or fired_at is None:
        return False
    elapsed_seconds = event.data["elapsed_seconds"]
    configured_budget = event.data["configured_budget_seconds"]
    return (
        fired_at >= persisted_started
        and (now is None or fired_at <= now)
        and int((fired_at - persisted_started).total_seconds()) == elapsed_seconds
        and elapsed_seconds > configured_budget
    )
