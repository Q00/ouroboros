"""Durable compare-and-set writes used by the runtime watchdog."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select

from ouroboros.core.errors import PersistenceError
from ouroboros.events.base import BaseEvent
from ouroboros.persistence.picker_projection_updates import (
    insert_event_with_picker_projection as _insert_event,
)
from ouroboros.persistence.schema import events_table
from ouroboros.persistence.write_settlement import run_to_settlement as _run_to_settlement

logger = logging.getLogger(__name__)


async def append_watchdog_cancel_if_absent(store: Any, event: BaseEvent) -> BaseEvent:
    """Append one watchdog cancellation and return the durable winner."""
    if not isinstance(event, BaseEvent):
        details = {"received_type": type(event).__name__}
        raise PersistenceError(
            "EventStore only persists BaseEvent instances.",
            operation="append_watchdog_cancel_if_absent",
            details=details,
        )
    return await _run_to_settlement(
        _append_unfenced(store, event),
        registry=store._settling_writes,
        refuse_when=lambda: store._closing,
        operation="append_watchdog_cancel_if_absent",
    )


async def _append_unfenced(store: Any, event: BaseEvent) -> BaseEvent:
    """Serialize the replay check and insert in one SQLite transaction."""
    if store._engine is None:
        raise PersistenceError(
            "EventStore not initialized. Call initialize() first.",
            operation="append_watchdog_cancel_if_absent",
        )
    if event.aggregate_type != "runtime_control" or event.type != "runtime.watchdog.cancel":
        raise PersistenceError(
            "Conditional watchdog append requires a runtime watchdog cancel event.",
            operation="append_watchdog_cancel_if_absent",
            details={
                "aggregate_type": event.aggregate_type,
                "event_type": event.type,
            },
        )

    for attempt in range(3):
        try:
            async with store._engine.connect() as conn:
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                try:
                    query = (
                        select(events_table)
                        .where(
                            events_table.c.aggregate_type == event.aggregate_type,
                            events_table.c.aggregate_id == event.aggregate_id,
                            events_table.c.event_type == event.type,
                        )
                        .order_by(events_table.c.timestamp.asc(), events_table.c.id.asc())
                        .limit(1)
                    )
                    existing = await conn.execute(query)
                    row = existing.mappings().first()
                    if row is not None:
                        await conn.rollback()
                        return BaseEvent.from_db_row(dict(row))

                    await _insert_event(conn, event, store._picker_projection_ready)
                    await conn.commit()
                    return event
                except BaseException:
                    if conn.in_transaction():
                        await conn.rollback()
                    raise
        except PersistenceError:
            raise
        except Exception as exc:
            if "database is locked" in str(exc) and attempt < 2:
                logger.warning(
                    "event_store.append_watchdog_cancel_if_absent.retry",
                    extra={"attempt": attempt + 1, "event_id": event.id},
                )
                await asyncio.sleep(0.1 * (2**attempt))
                continue
            raise PersistenceError(
                f"Failed to conditionally append watchdog cancel event: {exc}",
                operation="append_watchdog_cancel_if_absent",
                table="events",
                details={"event_id": event.id, "event_type": event.type},
            ) from exc

    raise PersistenceError(
        "Failed to conditionally append watchdog cancel event after retries.",
        operation="append_watchdog_cancel_if_absent",
        table="events",
        details={"event_id": event.id, "event_type": event.type},
    )
