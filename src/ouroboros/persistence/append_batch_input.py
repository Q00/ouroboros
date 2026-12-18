"""Bounded materialization for EventStore batch inputs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from itertools import islice
from typing import cast

from ouroboros.core.errors import PersistenceError

MAX_APPEND_BATCH_SIZE = 10_000


def materialize_append_batch(events: object) -> list[object]:
    """Snapshot one batch without consuming more than its allowed bound."""
    if events is None or isinstance(events, (str, bytes, bytearray, Mapping)):
        raise PersistenceError(
            "append_batch requires an iterable of BaseEvent instances.",
            operation="append_batch",
        )
    try:
        materialized = list(islice(cast(Iterable[object], events), MAX_APPEND_BATCH_SIZE + 1))
    except TypeError as exc:
        raise PersistenceError(
            "append_batch requires an iterable of BaseEvent instances.",
            operation="append_batch",
        ) from exc
    if len(materialized) > MAX_APPEND_BATCH_SIZE:
        raise PersistenceError(
            f"append_batch accepts at most {MAX_APPEND_BATCH_SIZE} events.",
            operation="append_batch",
            details={"max_batch_size": MAX_APPEND_BATCH_SIZE},
        )
    return materialized
