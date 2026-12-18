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
from typing import Any, Protocol


class _Receipt(Protocol):
    @property
    def timeout_seconds(self) -> float: ...

    @property
    def idempotency_key(self) -> str: ...

    @property
    def is_terminal(self) -> bool: ...


class ReceiptLockTimeout(TimeoutError):
    """The original receipt lock remained busy throughout the acquisition budget."""


@asynccontextmanager
async def _acquire(
    factory: Callable[[], AbstractContextManager[None]], timeout_seconds: float
) -> AsyncIterator[None]:
    # Enter in the caller's task: its authority must be reentrant during finalization.
    with ExitStack() as stack:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            try:
                stack.enter_context(factory())
                break
            except BlockingIOError as exc:
                # file_lock normalizes only actual flock/msvcrt contention to this message.
                if exc.strerror != "file lock is already held":
                    raise
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ReceiptLockTimeout("VM receipt lock acquisition timed out") from exc
                await asyncio.sleep(min(0.01, remaining))
        yield


def _uses_original(store: Any, name: str) -> bool:
    return getattr(getattr(store, name), "__func__", None) is getattr(
        type(store), f"_cooperative_{name}", None
    )


def put_monotonic_unlocked[T: _Receipt](store: Any, receipt: T) -> T:
    existing = store.get(receipt.idempotency_key)
    if existing is not None and existing.is_terminal:
        return existing
    store._put_unlocked(receipt, store._path(receipt.idempotency_key))
    return receipt


def put_if_absent_unlocked[T: _Receipt](store: Any, receipt: T) -> T | None:
    path = store._path(receipt.idempotency_key)
    if path.exists():
        existing = store.get(receipt.idempotency_key)
        if existing is None:
            raise store._receipt_error(
                "VM receipt claim disappeared; refusing to replay the command"
            )
        return existing
    store._put_unlocked(receipt, path)
    return None


class CooperativeReceiptStore:
    """Optional async capabilities; synchronous hooks retain their original defaults."""

    async def async_put_monotonic[T: _Receipt](
        self: Any, receipt: T, *, timeout_seconds: float
    ) -> T:
        if not _uses_original(self, "put_monotonic"):
            return self.put_monotonic(receipt)
        async with _acquire(
            lambda: self._receipt_write_lock(receipt.idempotency_key, blocking=False),
            timeout_seconds,
        ):
            return put_monotonic_unlocked(self, receipt)

    async def async_put_if_absent[T: _Receipt](
        self: Any, receipt: T, *, timeout_seconds: float
    ) -> T | None:
        if not _uses_original(self, "put_if_absent"):
            return self.put_if_absent(receipt)
        async with _acquire(
            lambda: self._receipt_write_lock(receipt.idempotency_key, blocking=False),
            timeout_seconds,
        ):
            return put_if_absent_unlocked(self, receipt)

    def async_execution_lock(
        self: Any, key: str, *, timeout_seconds: float
    ) -> AbstractAsyncContextManager[None]:
        if not _uses_original(self, "execution_lock"):
            return _legacy_execution_lock(self, key)
        return _acquire(lambda: self.execution_lock(key, blocking=False), timeout_seconds)


@asynccontextmanager
async def _legacy_execution_lock(store: Any, key: str) -> AsyncIterator[None]:
    with store.execution_lock(key):
        yield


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
