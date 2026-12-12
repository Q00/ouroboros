"""Cooperative access to the existing VM receipt lock protocol."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    ExitStack,
    asynccontextmanager,
)
import errno
from typing import Any, Protocol


class _Receipt(Protocol):
    @property
    def timeout_seconds(self) -> float: ...

    @property
    def idempotency_key(self) -> str: ...

    @property
    def is_terminal(self) -> bool: ...


_BUSY = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})


class ReceiptLockTimeout(TimeoutError):
    """The original receipt lock remained busy throughout the acquisition budget."""


async def _retry[R](operation: Callable[[], R], timeout_seconds: float) -> R:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        try:
            return operation()
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ReceiptLockTimeout("VM receipt lock acquisition timed out") from exc
            await asyncio.sleep(min(0.01, remaining))


@asynccontextmanager
async def _acquire(
    factory: Callable[[], AbstractContextManager[None]], timeout_seconds: float
) -> AsyncIterator[None]:
    # Enter in the caller's task: its authority must be reentrant during finalization.
    with ExitStack() as stack:
        await _retry(lambda: stack.enter_context(factory()), timeout_seconds)
        yield


class CooperativeReceiptStore:
    """Optional async capabilities; synchronous hooks retain their original defaults."""

    async def async_put_monotonic[T](self: Any, receipt: T, *, timeout_seconds: float) -> T:
        return await _retry(lambda: self.put_monotonic(receipt, blocking=False), timeout_seconds)

    async def async_put_if_absent[T](self: Any, receipt: T, *, timeout_seconds: float) -> T | None:
        return await _retry(lambda: self.put_if_absent(receipt, blocking=False), timeout_seconds)

    def async_execution_lock(
        self: Any, key: str, *, timeout_seconds: float
    ) -> AbstractAsyncContextManager[None]:
        return _acquire(lambda: self.execution_lock(key, blocking=False), timeout_seconds)


async def claim_receipt[T: _Receipt](
    store: Any, receipt: T, *, timeout_error: type[Exception]
) -> T | None:
    cooperative = getattr(store, "async_put_if_absent", None)
    try:
        if callable(cooperative):
            return await cooperative(receipt, timeout_seconds=receipt.timeout_seconds)
        legacy = getattr(store, "put_if_absent", None)
        if callable(legacy):
            return legacy(receipt)
        store.put(receipt)
        return None
    except ReceiptLockTimeout as exc:
        raise timeout_error(str(exc)) from exc


async def store_receipt[T: _Receipt](
    store: Any, receipt: T, *, timeout_error: type[Exception]
) -> T:
    cooperative = getattr(store, "async_put_monotonic", None)
    try:
        if callable(cooperative):
            return await cooperative(receipt, timeout_seconds=receipt.timeout_seconds)
        legacy = getattr(store, "put_monotonic", None)
        if callable(legacy):
            return legacy(receipt)
        existing = store.get(receipt.idempotency_key)
        if existing is not None and existing.is_terminal:
            return existing
        store.put(receipt)
        return receipt
    except ReceiptLockTimeout as exc:
        raise timeout_error(str(exc)) from exc


@asynccontextmanager
async def execution_lock(
    store: Any, key: str, timeout_seconds: float, *, timeout_error: type[Exception]
) -> AsyncIterator[None]:
    cooperative = getattr(store, "async_execution_lock", None)
    try:
        if callable(cooperative):
            async with cooperative(key, timeout_seconds=timeout_seconds):
                yield
            return
        legacy = getattr(store, "execution_lock", None)
        if callable(legacy):
            with legacy(key):
                yield
        else:
            yield
    except ReceiptLockTimeout as exc:
        raise timeout_error(str(exc)) from exc
