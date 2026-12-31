"""Receipt lock contention must not conceal mutation errors or break subclass hooks."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import errno
from pathlib import Path
from typing import Any

import pytest

import ouroboros.integrations.vm_agent_runtime as module
from ouroboros.integrations.vm_agent_runtime import (
    JsonVMReceiptStore,
    VMExecutionReceipt,
    VMPersonalAgentRuntime,
    VMWorkspaceMapper,
)


def _receipt(tmp_path: Path) -> VMExecutionReceipt:
    return VMExecutionReceipt(
        dispatch_id="d",
        session_id="s",
        idempotency_key="s:d",
        status="running",
        command="verify",
        host_workspace=str(tmp_path),
        vm_workspace="/workspace",
        timeout_seconds=0.03,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["claim", "store"])
async def test_post_replace_fsync_permission_error_propagates_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    receipt = _receipt(tmp_path)
    if operation == "store":
        receipt = replace(receipt, status="completed")
    failure = PermissionError(errno.EACCES, "directory fsync denied")
    calls = 0

    def fail_fsync(_directory: Path) -> None:
        nonlocal calls
        calls += 1
        raise failure

    monkeypatch.setattr(module, "_fsync_directory", fail_fsync)
    method = store.async_put_if_absent if operation == "claim" else store.async_put_monotonic
    with pytest.raises(PermissionError) as caught:
        await method(receipt, timeout_seconds=receipt.timeout_seconds)

    assert caught.value is failure
    assert calls == 1
    assert store.get(receipt.idempotency_key) == receipt
    assert not list(store.directory.glob(".receipt-*.tmp"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        PermissionError(errno.EACCES, "write denied"),
        BlockingIOError(errno.EAGAIN, "write busy"),
        BlockingIOError(errno.EAGAIN, "file lock is already held"),
    ],
)
async def test_mutation_errors_are_not_reclassified_as_lock_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError
) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    receipt = _receipt(tmp_path)
    calls = 0

    def fail_write(*_args: Any) -> None:
        nonlocal calls
        calls += 1
        raise failure

    monkeypatch.setattr(store, "_put_unlocked", fail_write)
    with pytest.raises(type(failure)) as caught:
        await store.async_put_if_absent(receipt, timeout_seconds=receipt.timeout_seconds)

    assert caught.value is failure
    assert calls == 1
    assert store.get(receipt.idempotency_key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        PermissionError(errno.EACCES, "lock directory denied"),
        BlockingIOError(errno.EAGAIN, "open busy"),
    ],
)
async def test_lock_open_permission_error_propagates_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError
) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    calls = 0

    @contextmanager
    def denied(*_args: Any, **_kwargs: Any):
        nonlocal calls
        calls += 1
        raise failure
        yield

    monkeypatch.setattr(module, "file_lock", denied)
    with pytest.raises(type(failure)) as caught:
        async with store.async_execution_lock("s:d", timeout_seconds=0.03):
            raise AssertionError("lock acquisition should fail")

    assert caught.value is failure
    assert calls == 1


@pytest.mark.asyncio
async def test_json_subclass_legacy_overrides_do_not_receive_new_keywords(tmp_path: Path) -> None:
    events: list[str] = []

    class LegacyJsonStore(JsonVMReceiptStore):
        def put_if_absent(self, receipt):
            events.append("claim")
            return super().put_if_absent(receipt)

        def put_monotonic(self, receipt):
            events.append("store")
            return super().put_monotonic(receipt)

        @contextmanager
        def execution_lock(self, key):
            events.append("lock")
            with super().execution_lock(key):
                yield

    class Transport:
        async def execute(self, request):
            return {"status": "running", "execution_id": "accepted"}

        async def resume(self, request, execution_id):
            return {"status": "completed", "exit_code": 0}

    store = LegacyJsonStore(tmp_path / "receipts")
    runtime = VMPersonalAgentRuntime(
        Transport(), workspace=VMWorkspaceMapper(tmp_path, "/workspace"), receipt_store=store
    )
    await runtime.execute_command("verify", dispatch_id="d", session_id="s")
    completed = await runtime.execute_command("verify", dispatch_id="d", session_id="s")

    assert completed.status == "completed"
    assert events == ["claim", "store", "lock", "store"]
