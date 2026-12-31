"""Small per-key async lock pool with idle-entry cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from dataclasses import dataclass


@dataclass(slots=True)
class _LockEntry:
    lock: asyncio.Lock
    users: int = 0


class KeyedAsyncLockPool:
    """Serialize equal keys without retaining completed keys forever."""

    def __init__(self) -> None:
        self._entries: dict[Hashable, _LockEntry] = {}

    @property
    def size(self) -> int:
        """Return the number of keys with an active or waiting caller."""
        return len(self._entries)

    @asynccontextmanager
    async def hold(self, key: Hashable) -> AsyncIterator[None]:
        entry = self._entries.get(key)
        if entry is None:
            entry = _LockEntry(asyncio.Lock())
            self._entries[key] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0 and not entry.lock.locked():
                self._entries.pop(key, None)


__all__ = ["KeyedAsyncLockPool"]
