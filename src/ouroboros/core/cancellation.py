"""Say why a task was cancelled.

``asyncio`` delivers every cancellation as a bare ``CancelledError``, so the code
that records one cannot tell an expired deadline from a client that went away.
Whoever may cancel wraps the awaited work in ``explain_cancellation`` with a
callable that returns its reason once it has cancelled, and ``None`` before that.
Child tasks inherit the sources because ``asyncio`` copies the context.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

type CancellationSource = Callable[[], str | None]

_sources: ContextVar[tuple[CancellationSource, ...]] = ContextVar(
    "ouroboros_cancellation_sources", default=()
)


@contextmanager
def explain_cancellation(source: CancellationSource) -> Iterator[None]:
    """Let work started inside the block ask *source* why it was cancelled."""
    token = _sources.set((*_sources.get(), source))
    try:
        yield
    finally:
        _sources.reset(token)


def cancellation_cause() -> str | None:
    """The innermost known reason for the current cancellation, if any."""
    for source in reversed(_sources.get()):
        if (reason := source()) is not None:
            return reason
    return None


__all__ = ["CancellationSource", "cancellation_cause", "explain_cancellation"]
