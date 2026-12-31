"""Pending receipt observations for job reads, never job acceptance authority."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
from typing import TYPE_CHECKING, Any

from ouroboros.core.errors import PersistenceError
from ouroboros.events.base import BaseEvent
from ouroboros.mcp.job_snapshot import JobSnapshot
from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult

if TYPE_CHECKING:
    from ouroboros.mcp.job_manager import JobManager
    from ouroboros.persistence.event_store import EventStore

_RECEIPT_AGGREGATE = "job_receipt"
_PENDING_EVENT = "mcp.job.acceptance_pending_observed"
_REJECTED_EVENT = "mcp.job.start_rejection_observed"
_PERSIST_TIMEOUT_SECONDS = 2.0


class JobNotFoundError(ValueError):
    """No durable job rows exist; other snapshot failures are not missing jobs."""


@dataclass(frozen=True, slots=True)
class PendingJobReceipt:
    """Evidence of a pending receipt, not evidence that its worker is still alive."""

    job_id: str
    worker_pid: int
    timeout_seconds: float
    persisted: bool = False
    request_tool_name: str | None = None
    launch_token_digest: str | None = field(default=None, repr=False)
    rejection_retriable: bool | None = None


class PendingJobReceipts:
    """Remember timeout observations in the accepting job's existing EventStore.

    The separate aggregate is observational: writing a real job event would
    prevent the detached worker from claiming its ID. Memory remains a fallback
    when the bounded durable write fails; reads never certify worker liveness.
    """

    def __init__(self, event_store: EventStore) -> None:
        self._event_store = event_store
        self._receipts: dict[str, PendingJobReceipt] = {}

    def remember(
        self,
        *,
        job_id: str,
        worker_pid: int,
        timeout_seconds: float,
        request_tool_name: str | None = None,
        launch_token_digest: str | None = None,
    ) -> PendingJobReceipt:
        receipt = PendingJobReceipt(
            job_id,
            worker_pid,
            timeout_seconds,
            request_tool_name=request_tool_name,
            launch_token_digest=launch_token_digest,
        )
        self._receipts[job_id] = receipt
        return receipt

    def get(self, job_id: str) -> PendingJobReceipt | None:
        return self._receipts.get(job_id)

    def discard(self, job_id: str) -> None:
        self._receipts.pop(job_id, None)

    async def persist(self, receipt: PendingJobReceipt) -> None:
        data: dict[str, Any] = {
            "worker_pid": receipt.worker_pid,
            "startup_timeout_seconds": receipt.timeout_seconds,
        }
        if receipt.request_tool_name is not None and receipt.launch_token_digest is not None:
            data.update(
                request_tool_name=receipt.request_tool_name,
                launch_token_digest=receipt.launch_token_digest,
            )
        if receipt.rejection_retriable is not None:
            data["is_retriable"] = receipt.rejection_retriable
        event_type = _REJECTED_EVENT if receipt.rejection_retriable is not None else _PENDING_EVENT
        event_identity = {}
        if receipt.request_tool_name is not None and receipt.launch_token_digest is not None:
            identity = json.dumps(
                [
                    receipt.job_id,
                    receipt.worker_pid,
                    receipt.request_tool_name,
                    receipt.launch_token_digest,
                ],
                separators=(",", ":"),
            )
            event_identity["id"] = f"{event_type}:{hashlib.sha256(identity.encode()).hexdigest()}"
        event = BaseEvent(
            type=event_type,
            aggregate_type=_RECEIPT_AGGREGATE,
            aggregate_id=receipt.job_id,
            data=data,
            **event_identity,
        )
        try:
            await self._event_store.append_durable(event, timeout=_PERSIST_TIMEOUT_SECONDS)
        except (PersistenceError, TimeoutError):
            # Existing EventStore convention: a deterministic-id conflict is success
            # only after an equivalent durable event has been read back.
            events, _ = await self._event_store.get_events_after(_RECEIPT_AGGREGATE, receipt.job_id)
            if not any(
                stored.id == event.id
                and stored.type == event.type
                and stored.aggregate_type == event.aggregate_type
                and stored.aggregate_id == event.aggregate_id
                and stored.data == event.data
                and stored.event_version == event.event_version
                for stored in events
            ):
                raise
        cached = self._receipts.get(receipt.job_id)
        same_launch = cached is not None and (
            cached.worker_pid,
            cached.request_tool_name,
            cached.launch_token_digest,
        ) == (receipt.worker_pid, receipt.request_tool_name, receipt.launch_token_digest)
        if cached is receipt or (receipt.rejection_retriable is not None and same_launch):
            self._receipts[receipt.job_id] = replace(receipt, persisted=True)

    async def read(self, job_id: str) -> PendingJobReceipt | None:
        cached = self.get(job_id)
        events, _ = await self._event_store.get_events_after(_RECEIPT_AGGREGATE, job_id)
        receipt = None
        for event in events:
            if event.type not in {_PENDING_EVENT, _REJECTED_EVENT}:
                continue
            pid = event.data.get("worker_pid")
            timeout = event.data.get("startup_timeout_seconds")
            tool = event.data.get("request_tool_name")
            digest = event.data.get("launch_token_digest")
            legacy = (
                "request_tool_name" not in event.data and "launch_token_digest" not in event.data
            )
            identity_valid = (
                isinstance(tool, str)
                and bool(tool)
                and len(tool) <= 128
                and tool.isascii()
                and all(char.isalnum() or char == "_" for char in tool)
                and isinstance(digest, str)
                and len(digest) == 64
                and all(char in "0123456789abcdef" for char in digest)
            )
            rejected = event.type == _REJECTED_EVENT
            retriable = event.data.get("is_retriable")
            if (
                event.event_version != 1
                or type(pid) is not int
                or pid <= 0
                or isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or timeout <= 0
                or (not legacy and not identity_valid)
                or (rejected and (not identity_valid or type(retriable) is not bool))
                or (
                    rejected
                    and set(event.data)
                    != {
                        "worker_pid",
                        "startup_timeout_seconds",
                        "request_tool_name",
                        "launch_token_digest",
                        "is_retriable",
                    }
                )
            ):
                raise PersistenceError(
                    "Invalid or unsupported pending job receipt observation.",
                    operation="read_pending_job_receipt",
                    details={"job_id": job_id, "event_id": event.id},
                )
            observed = PendingJobReceipt(
                job_id,
                pid,
                float(timeout),
                persisted=True,
                request_tool_name=tool,
                launch_token_digest=digest,
                rejection_retriable=retriable if rejected else None,
            )
            same_launch = receipt is not None and (
                receipt.worker_pid,
                receipt.request_tool_name,
                receipt.launch_token_digest,
            ) == (observed.worker_pid, tool, digest)
            if rejected and not same_launch:
                raise PersistenceError(
                    "Unbound detached rejection observation.",
                    operation="read_pending_job_receipt",
                    details={"job_id": job_id, "event_id": event.id},
                )
            # A delayed pending write from the same launch cannot reopen its terminal observation.
            if same_launch and receipt.rejection_retriable is not None:
                continue
            receipt = observed
        if receipt is not None and self._receipts.get(job_id) is cached:
            self._receipts[job_id] = receipt
        return receipt if receipt is not None else cached


def cached_job_snapshot(
    snapshots: Mapping[str, JobSnapshot],
    tasks: Mapping[str, asyncio.Task[Any]],
    job_id: str,
) -> JobSnapshot | None:
    """Nonterminal cache is usable only while this manager owns a live task."""
    snapshot = snapshots.get(job_id)
    if snapshot is None or snapshot.is_terminal:
        return snapshot
    task = tasks.get(job_id)
    return snapshot if task is not None and not task.done() else None


async def pending_job_result(manager: JobManager, job_id: str) -> MCPToolResult | None:
    """Render a known pending handle only after a normal snapshot read failed."""
    observations = getattr(manager, "pending_receipts", None)
    if not isinstance(observations, PendingJobReceipts):
        return None
    receipt = await observations.read(job_id)
    if receipt is None:
        return None
    if receipt.request_tool_name is not None and receipt.launch_token_digest is not None:
        from ouroboros.mcp.detached_jobs import (
            cleanup_worker_artifacts,
            read_pending_rejection,
            request_path_for,
        )

        identity = {
            "job_id": receipt.job_id,
            "request_tool_name": receipt.request_tool_name,
            "worker_pid": receipt.worker_pid,
            "launch_token_digest": receipt.launch_token_digest,
        }
        rejection = read_pending_rejection(**identity)
        if rejection is not None and receipt.rejection_retriable is None:
            terminal = replace(receipt, rejection_retriable=rejection.is_retriable, persisted=False)
            try:
                if not receipt.persisted:
                    # A memory-only timeout must first gain replayable launch identity.
                    await observations.persist(receipt)
                await observations.persist(terminal)
            except (PersistenceError, TimeoutError):
                # Keep the authenticated private artifact until replay is durable.
                pass
            else:
                receipt = replace(terminal, persisted=True)
        elif receipt.rejection_retriable is None:
            # Another reader may have committed and removed the receipt after our first read.
            receipt = await observations.read(job_id) or receipt
        if receipt.rejection_retriable is not None:
            if read_pending_rejection(**identity) is not None:
                cleanup_worker_artifacts(request_path_for(job_id))
            return _rejected_job_result(receipt)
    return MCPToolResult(
        content=(
            MCPContentItem(
                type=ContentType.TEXT,
                text=(
                    f"Job {job_id}: acceptance_pending. A pending start receipt was "
                    "recorded, but durable job acceptance is not yet confirmed. "
                    "Current worker state is unknown; no result is available. "
                    "Do not start a duplicate. Poll ouroboros_job_status with the same job_id."
                ),
            ),
        ),
        is_error=False,
        meta={
            "job_id": job_id,
            "status": "acceptance_pending",
            "lifecycle_status": "acceptance_pending",
            "status_category": "non_terminal",
            "is_terminal": False,
            "result_available": False,
            "acceptance_confirmed": False,
            "pending_receipt_persisted": receipt.persisted,
            "worker_state": "unknown",
            "startup_worker_pid": receipt.worker_pid,
            "startup_timeout_seconds": receipt.timeout_seconds,
            "retry_start_allowed": False,
            "cursor": 0,
            "changed": False,
            "status_check": {"tool": "ouroboros_job_status", "arguments": {"job_id": job_id}},
        },
    )


def _rejected_job_result(receipt: PendingJobReceipt) -> MCPToolResult:
    """Publish a closed typed outcome, never private worker prose, details or capability."""
    return MCPToolResult(
        content=(
            MCPContentItem(
                type=ContentType.TEXT,
                text=f"Job {receipt.job_id}: detached Start was rejected before job acceptance.",
            ),
        ),
        is_error=True,
        meta={
            "job_id": receipt.job_id,
            "status": "failed",
            "lifecycle_status": "failed",
            "status_category": "terminal",
            "is_terminal": True,
            "result_available": False,
            "acceptance_confirmed": False,
            "pending_receipt_persisted": receipt.persisted,
            "error_code": "detached_job_start_rejected",
            "is_retriable": receipt.rejection_retriable,
            "retry_start_allowed": receipt.rejection_retriable,
            "cursor": 0,
            "changed": False,
        },
    )
