"""Atomic job event transitions across independent MCP processes."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text

from ouroboros.core.errors import PersistenceError
from ouroboros.events.base import BaseEvent
from ouroboros.persistence.schema import events_table

if TYPE_CHECKING:
    from ouroboros.persistence.event_store import EventStore

_TERMINAL_JOB_EVENT_TYPES = frozenset(
    {
        "mcp.job.completed",
        "mcp.job.failed",
        "mcp.job.cancelled",
        "mcp.job.interrupted",
    }
)


async def append_job_event_if_active(store: EventStore, event: BaseEvent) -> int | None:
    """Append a job event only while its durable lifecycle is still active.

    A cancellation request and a worker's terminal event may be written by
    different EventStore instances.  The lifecycle check and insert therefore
    share one write transaction; an in-memory snapshot check cannot close that
    race.  ``None`` means a durable cancellation or terminal event already won.
    """
    if not isinstance(event, BaseEvent):
        raise PersistenceError(
            "Conditional job append requires a BaseEvent.",
            operation="append_job_event_if_active",
        )
    if event.aggregate_type != "job":
        raise PersistenceError(
            "Conditional job append requires a job aggregate.",
            operation="append_job_event_if_active",
            details={"aggregate_type": event.aggregate_type},
        )

    async def transition(engine: Any) -> int | None:
        async with engine.connect() as conn:
            sqlite = conn.dialect.name == "sqlite"
            if sqlite:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                transaction = None
            else:
                transaction = await conn.begin()
            try:
                terminal = await conn.scalar(
                    select(events_table.c.id)
                    .where(
                        events_table.c.aggregate_type == "job",
                        events_table.c.aggregate_id == event.aggregate_id,
                        events_table.c.event_type.in_(_TERMINAL_JOB_EVENT_TYPES),
                    )
                    .limit(1)
                )
                cancellation_requested = await conn.scalar(
                    select(events_table.c.id)
                    .where(
                        events_table.c.aggregate_type == "job",
                        events_table.c.aggregate_id == event.aggregate_id,
                        events_table.c.event_type == "mcp.job.updated",
                        func.json_extract(events_table.c.payload, "$.status") == "cancel_requested",
                    )
                    .limit(1)
                )
                is_cancel_request = (
                    event.type == "mcp.job.updated"
                    and event.data.get("status") == "cancel_requested"
                )
                cancellation_blocks = (
                    cancellation_requested is not None
                    and not is_cancel_request
                    and event.type != "mcp.job.cancelled"
                )
                if terminal is not None or cancellation_blocks:
                    if sqlite:
                        await conn.rollback()
                    elif transaction is not None:
                        await transaction.rollback()
                    return None

                from ouroboros.persistence.event_store import _insert_event

                await _insert_event(conn, event, store._picker_projection_ready)
                rowid = await conn.scalar(
                    select(text("rowid"))
                    .select_from(events_table)
                    .where(events_table.c.id == event.id)
                )
                if not isinstance(rowid, int):
                    raise PersistenceError(
                        "Inserted job event rowid was not returned.",
                        operation="append_job_event_if_active",
                        table="events",
                        details={"event_id": event.id},
                    )
                if sqlite:
                    await conn.commit()
                elif transaction is not None:
                    await transaction.commit()
                return rowid
            except BaseException:
                if conn.in_transaction():
                    await conn.rollback()
                raise

    for attempt in range(3):
        try:
            return await store.settle_transactional_write(
                transition,
                operation="append_job_event_if_active",
            )
        except Exception as exc:
            if "database is locked" in str(exc) and attempt < 2:
                await asyncio.sleep(0.1 * (2**attempt))
                continue
            if isinstance(exc, PersistenceError):
                raise
            raise PersistenceError(
                f"Failed to append conditional job event: {exc}",
                operation="append_job_event_if_active",
                table="events",
                details={"event_id": event.id, "event_type": event.type},
            ) from exc
    raise PersistenceError(
        "Failed to append conditional job event after retries.",
        operation="append_job_event_if_active",
        table="events",
        details={"event_id": event.id, "event_type": event.type},
    )
