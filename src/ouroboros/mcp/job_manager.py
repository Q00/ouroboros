"""Async job management for long-running MCP operations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import inspect
import json
import logging
import time
from typing import Any
from uuid import uuid4

import structlog

from ouroboros.core.errors import PersistenceError
from ouroboros.events.base import BaseEvent
from ouroboros.mcp.failure_taxonomy import classify_failure
from ouroboros.mcp.job_read_state import JobNotFoundError, PendingJobReceipts, cached_job_snapshot
from ouroboros.mcp.job_snapshot import (
    JobEventFold,
    JobLinks,
    JobSnapshot,
    JobStatus,
    fold_job_events,
)
from ouroboros.mcp.telemetry_boundary import JobTelemetryBoundary
from ouroboros.orchestrator.agent_process import AgentProcessHandle
from ouroboros.orchestrator.events import create_execution_terminal_event
from ouroboros.orchestrator.evidence.common import validate_attempt_judgment_payload
from ouroboros.orchestrator.execution_authority import (
    ProcessLocalCancellationDisposition,
    request_process_local_cancellation,
)
from ouroboros.orchestrator.heartbeat import (
    is_holder_alive,
    is_owned_by_current_process,
)
from ouroboros.orchestrator.persisted_process_identity import (
    current_persisted_process_owner,  # noqa: F401 - compatibility patch seam
    persisted_process_owner_alive,
)
from ouroboros.orchestrator.runner import clear_cancellation, request_cancellation
from ouroboros.orchestrator.session import (
    ACCEPTANCE_ROOT_INDICES_PROGRESS_KEY,
    SessionRepository,
    SessionStatus,
)
from ouroboros.persistence.checkpoint import CheckpointStore
from ouroboros.persistence.event_store import (
    EventStore,
    validate_acceptance_finalization_payload,
)


@dataclass(frozen=True, slots=True)
class _AuthoritativeSessionAcceptance:
    """Validated terminal session plan and its atomically persisted events."""

    terminal_status: str
    terminal_event: BaseEvent
    acceptance_events: tuple[BaseEvent, ...]


def _safe_meta(value: Any) -> Any:
    """Convert arbitrary values into JSON-safe payloads."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _safe_meta(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_safe_meta(v) for v in value]
    return str(value)


def _job_work_failure_meta(exc: BaseException) -> dict[str, Any]:
    """Lift the closed ``result_meta`` a ``JobWorkError`` carries, if any."""
    meta = getattr(exc, "result_meta", None)
    return {"result_meta": _safe_meta(meta)} if isinstance(meta, dict) and meta else {}


def _safe_result_payload(result: Any) -> dict[str, Any]:
    """Return a JSON-safe representation of an MCP tool result."""
    content = []
    for item in getattr(result, "content", ()) or ():
        content.append(
            {
                "type": str(getattr(item, "type", "")),
                "text": getattr(item, "text", None),
                "data": getattr(item, "data", None),
                "mime_type": getattr(item, "mime_type", None),
                "uri": getattr(item, "uri", None),
            }
        )
    return {
        "content": _safe_meta(content),
        "is_error": bool(getattr(result, "is_error", False)),
        "meta": _safe_meta(getattr(result, "meta", {})),
        "text_content": getattr(result, "text_content", str(result)),
    }


def _enrich_terminal_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Add fixed recovery metadata to a terminal payload.

    This helper is shared by durable writes and read-only synthetic
    projections. Existing producer-owned metadata, especially an actionable
    ``next_step`` such as ``ooo evaluate <session_id>``, takes precedence over
    the generic fallback supplied by the taxonomy.
    """
    enriched = dict(data)
    status = enriched.get("status")
    if not isinstance(status, str):
        return enriched
    resolution = classify_failure(
        status,
        enriched.get("result_meta") if isinstance(enriched.get("result_meta"), dict) else None,
    )
    if resolution is None:
        return enriched
    existing_meta = enriched.get("result_meta")
    result_meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
    result_meta.setdefault("failure_reason_code", resolution.reason_code.value)
    result_meta.setdefault("recovery_action", resolution.recovery_action.value)
    result_meta.setdefault("next_step", resolution.next_step)
    enriched["result_meta"] = result_meta
    return enriched


def _canonical_acceptance_payload(payload: Mapping[str, Any]) -> str:
    """Return a stable representation for idempotent plan-entry comparison."""
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _event_belongs_to_linked_session(event: BaseEvent, snapshot: JobSnapshot) -> bool:
    """Bind execution-stream fallback evidence to the job's linked session."""
    session_id = snapshot.links.session_id
    execution_id = snapshot.links.execution_id
    if not session_id or not execution_id:
        return False
    data = event.data
    if event.aggregate_id != execution_id and data.get("execution_id") != execution_id:
        return False
    orchestrator_session_id = data.get("orchestrator_session_id")
    if orchestrator_session_id is not None:
        return orchestrator_session_id == session_id
    # Parent execution projections historically stored the orchestration
    # session directly in ``session_id``. Child runtime lifecycle events must
    # carry the explicit field above; without it, a child aggregate is not
    # trusted as evidence for a parent job.
    return event.aggregate_id == execution_id and data.get("session_id") == session_id


_JOB_TTL = timedelta(hours=1)
_COMPLETED_EXECUTION_CANCEL_GRACE_SECONDS = 5.0
_RECOVERED_COMPLETION_EVENT_ID_PREFIX = "mcp-job-recovered-completed-"
_RECOVERED_FAILURE_EVENT_ID_PREFIX = "mcp-job-recovered-failed-"
_RECOVERED_LINKED_FAILURE_EVENT_ID_PREFIX = "mcp-job-recovered-linked-failed-"
_RECOVERED_INTERRUPTED_EVENT_ID_PREFIX = "mcp-job-recovered-interrupted-"
_STRANDED_INTERRUPTED_EVENT_ID_PREFIX = "mcp-job-stranded-interrupted-"
_DRAIN_INTERRUPTED_EVENT_ID_PREFIX = "mcp-job-drain-interrupted-"
_DRAIN_GRACE_SECONDS = 5.0
_TERMINAL_APPEND_RETRY_DELAY_SECONDS = 0.05
_TERMINAL_JOB_EVENTS = frozenset(
    {"mcp.job.completed", "mcp.job.failed", "mcp.job.cancelled", "mcp.job.interrupted"}
)


def _drain_interrupted_data() -> dict[str, Any]:
    """Terminal payload for jobs interrupted by server shutdown (drain)."""
    return _enrich_terminal_data(
        {
            "status": JobStatus.INTERRUPTED.value,
            "message": "Job interrupted: MCP server shut down before the job finished",
            "error": "MCP server shut down before the job reached a terminal state",
            "result_text": "MCP server shut down before the job reached a terminal state",
            "result_meta": {"interrupted_from_shutdown": True},
            "is_error": True,
        }
    )


logger, log = logging.getLogger(__name__), structlog.get_logger(__name__)


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Drain a detached task result so forced cleanup does not log noise."""
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("Detached job task finished with error", exc_info=True)


def _latest_job_terminal_event(events: list[BaseEvent]) -> BaseEvent | None:
    """Return the latest persisted terminal job event from a job stream."""
    terminal_types = {
        "mcp.job.completed",
        "mcp.job.failed",
        "mcp.job.cancelled",
        "mcp.job.interrupted",
    }
    return next((event for event in reversed(events) if event.type in terminal_types), None)


def _latest_job_status_event(events: list[BaseEvent]) -> BaseEvent | None:
    """Return the latest job event carrying a status field."""
    return next((event for event in reversed(events) if "status" in event.data), None)


def _snapshot_with_status_event(
    snapshot: JobSnapshot,
    event: BaseEvent,
    cursor: int,
) -> JobSnapshot:
    """Project a non-terminal status event onto an existing reconstructed snapshot."""
    data = event.data
    return replace(
        snapshot,
        status=JobStatus(data.get("status", snapshot.status.value)),
        message=data.get("message", snapshot.message),
        updated_at=event.timestamp,
        cursor=cursor,
    )


def _run_only_verification_meta(session_id: str | None) -> dict[str, Any]:
    """Metadata that keeps execution completion separate from formal evaluation."""
    next_step = f"ooo evaluate {session_id}" if session_id else "ooo evaluate <session_id>"
    return {
        "evaluated": False,
        "verification_status": "executed_unverified",
        "formal_evaluation_required": True,
        "next_step": next_step,
    }


def _execution_completed_job_event(
    job_id: str,
    result_text: str,
    *,
    session_id: str | None = None,
    result_meta: Mapping[str, Any] | None = None,
) -> BaseEvent:
    """Build the synthetic/persisted job-completion event for execution recovery."""
    return BaseEvent(
        id=f"{_RECOVERED_COMPLETION_EVENT_ID_PREFIX}{job_id}",
        type="mcp.job.completed",
        aggregate_type="job",
        aggregate_id=job_id,
        data={
            "status": JobStatus.COMPLETED.value,
            "message": "Execution complete; formal evaluation not run",
            "result_text": result_text,
            "result_meta": {
                "completed_from_execution_terminal": True,
                **_run_only_verification_meta(session_id),
                **dict(result_meta or {}),
            },
            "is_error": False,
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )


def _progress_accounting_failed_job_event(
    job_id: str, blocker: str, result_meta: Mapping[str, Any] | None = None
) -> BaseEvent:
    """Build the synthetic/persisted job-failure event for execution recovery."""
    return BaseEvent(
        id=f"{_RECOVERED_FAILURE_EVENT_ID_PREFIX}{job_id}",
        type="mcp.job.failed",
        aggregate_type="job",
        aggregate_id=job_id,
        data=_enrich_terminal_data(
            {
                "status": JobStatus.FAILED.value,
                "message": "Job failed: workflow progress accounting stalled",
                "error": blocker,
                "result_text": blocker,
                "result_meta": {
                    "failed_from_progress_accounting_stall": True,
                    **dict(result_meta or {}),
                },
                "is_error": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ),
    )


def _linked_execution_failed_job_event(
    job_id: str, failure: str, failure_meta: Mapping[str, Any] | None = None
) -> BaseEvent:
    """Build a job-failure event from linked execution failure evidence."""
    return BaseEvent(
        id=f"{_RECOVERED_LINKED_FAILURE_EVENT_ID_PREFIX}{job_id}",
        type="mcp.job.failed",
        aggregate_type="job",
        aggregate_id=job_id,
        data=_enrich_terminal_data(
            {
                "status": JobStatus.FAILED.value,
                "message": "Job failed: linked execution recorded failure",
                "error": failure,
                "result_text": failure,
                "result_meta": {
                    "failed_from_linked_execution_failure": True,
                    **dict(failure_meta or {}),
                },
                "is_error": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ),
    )


def _orphaned_job_interrupted_event(job_id: str) -> BaseEvent:
    """Build the synthetic job-interrupted event for a dead-owner zombie job."""
    return BaseEvent(
        id=f"{_RECOVERED_INTERRUPTED_EVENT_ID_PREFIX}{job_id}",
        type="mcp.job.interrupted",
        aggregate_type="job",
        aggregate_id=job_id,
        data=_enrich_terminal_data(
            {
                "status": JobStatus.INTERRUPTED.value,
                "message": "Job interrupted: owning process is no longer alive",
                "error": "Owning process exited before the job reached a terminal state",
                "result_text": "Owning process exited before the job reached a terminal state",
                "result_meta": {"interrupted_from_dead_owner": True},
                "is_error": True,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ),
    )


def _stranded_job_interrupted_data() -> dict[str, Any]:
    """Terminal payload for a job whose task was released without a terminal event."""
    return _enrich_terminal_data(
        {
            "status": JobStatus.INTERRUPTED.value,
            "message": "Job interrupted: job task released without persisting a terminal state",
            "error": "Job task exited without persisting a terminal event",
            "result_text": "Job task exited without persisting a terminal event",
            "result_meta": {"interrupted_from_stranded_job_task": True},
            "is_error": True,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )


def _stranded_job_interrupted_event(job_id: str) -> BaseEvent:
    """Build the synthetic job-interrupted event for a stranded released job."""
    return BaseEvent(
        id=f"{_STRANDED_INTERRUPTED_EVENT_ID_PREFIX}{job_id}",
        type="mcp.job.interrupted",
        aggregate_type="job",
        aggregate_id=job_id,
        data=_stranded_job_interrupted_data(),
    )


def _snapshot_with_terminal_event(
    snapshot: JobSnapshot,
    event: BaseEvent,
    cursor: int,
) -> JobSnapshot:
    """Project a terminal job event onto an existing reconstructed snapshot."""
    data = _enrich_terminal_data(event.data)
    status = JobStatus(data.get("status", snapshot.status.value))
    return replace(
        snapshot,
        status=status,
        message=data.get("message", snapshot.message),
        updated_at=event.timestamp,
        cursor=cursor,
        result_text=data.get("result_text", snapshot.result_text),
        result_meta=data.get("result_meta") if isinstance(data.get("result_meta"), dict) else {},
        result_payload=(
            data.get("result_payload")
            if isinstance(data.get("result_payload"), dict)
            else snapshot.result_payload
        ),
        error=data.get("error"),
    )


class JobManager:
    """Owns background MCP jobs and persists their state as events."""

    def __init__(
        self,
        event_store: EventStore | None = None,
        checkpoint_store: CheckpointStore | None = None,
        *,
        durable_jobs: bool = False,
        forced_inline_job_id: str | None = None,
    ) -> None:
        self._event_store = event_store or EventStore()
        self._checkpoint_store = checkpoint_store
        # MCP stdio servers are intentionally short-lived: one Codex/Claude
        # turn may tear the process down while an execution is still active.
        # Production composition enables ``durable_jobs`` so Start* handlers
        # transfer ownership to a detached worker process instead of keeping
        # the runner on this event loop.  Directly-constructed managers keep
        # the historical in-process default, which is useful for embedding and
        # deterministic unit tests.
        self._durable_jobs = durable_jobs
        # A detached worker re-enters the exact same Start* handler.  Its first
        # background allocation must use the job id accepted by the parent and
        # run inline in the worker; nested jobs (auto -> run, run -> evaluate)
        # remain durable and are detached again.  This one-shot id is that
        # recursion boundary.
        self._forced_inline_job_id = forced_inline_job_id
        self._forced_inline_allocations: set[str] = set()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._runner_tasks: dict[str, asyncio.Task[Any]] = {}
        self._monitors: dict[str, asyncio.Task[None]] = {}
        self._backstops: dict[str, asyncio.Task[None]] = {}
        self._started_job_ids: set[str] = set()
        self._monitor_terminalized_jobs: set[str] = set()
        self._drained_job_ids: set[str] = set()
        self._recovery_locks: dict[str, asyncio.Lock] = {}
        self._initialization_lock = asyncio.Lock()
        self._initialized = False
        self._known_job_ids: set[str] = set()
        self._reserved_job_ids: set[str] = set()
        self._draining = False
        self._cleanup_running = False
        self._last_cleanup_monotonic = time.monotonic()
        self._live_snapshots: dict[str, JobSnapshot] = {}
        self._fold_cache: dict[str, JobEventFold] = {}
        self._telemetry = JobTelemetryBoundary()
        self.pending_receipts = PendingJobReceipts(self._event_store)

    def get_cached_snapshot(self, job_id: str) -> JobSnapshot | None:
        """Return cache only when durable reconciliation is unnecessary.

        Non-terminal cache is valid only while this manager owns a live task.
        """
        return cached_job_snapshot(self._live_snapshots, self._tasks, job_id)

    def _merge_live_snapshot(self, job_id: str, data: dict[str, Any], *, cursor: int) -> None:
        """Keep a non-authoritative live snapshot for responsive MCP polling."""
        now = datetime.now(UTC)
        links_data = data.get("links") if isinstance(data.get("links"), dict) else {}
        existing = self._live_snapshots.get(job_id)
        if existing is None:
            if "job_type" not in data:
                return
            links = JobLinks(
                session_id=links_data.get("session_id"),
                execution_id=links_data.get("execution_id"),
                lineage_id=links_data.get("lineage_id"),
                preserve_runner_result=links_data.get("preserve_runner_result") is True,
            )
            self._live_snapshots[job_id] = JobSnapshot(
                job_id=job_id,
                job_type=str(data.get("job_type", "unknown")),
                status=JobStatus(data.get("status", JobStatus.QUEUED.value)),
                message=str(data.get("message", "")),
                created_at=now,
                updated_at=now,
                cursor=cursor,
                links=links,
            )
            return
        links = existing.links
        if links_data:
            links = JobLinks(
                session_id=links_data.get("session_id") or links.session_id,
                execution_id=links_data.get("execution_id") or links.execution_id,
                lineage_id=links_data.get("lineage_id") or links.lineage_id,
                preserve_runner_result=(
                    links_data.get("preserve_runner_result")
                    if isinstance(links_data.get("preserve_runner_result"), bool)
                    else links.preserve_runner_result
                ),
            )
        result_meta = existing.result_meta
        if isinstance(data.get("result_meta"), dict):
            result_meta = data["result_meta"]
        self._live_snapshots[job_id] = replace(
            existing,
            status=JobStatus(data.get("status", existing.status.value)),
            message=str(data.get("message", existing.message)),
            updated_at=now,
            cursor=max(existing.cursor, cursor),
            links=links,
            result_text=data.get("result_text", existing.result_text),
            result_meta=result_meta,
            result_payload=(
                data.get("result_payload")
                if isinstance(data.get("result_payload"), dict)
                else existing.result_payload
            ),
            error=data.get("error", existing.error),
        )

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._initialization_lock:
            if self._initialized:
                return
            await self._event_store.initialize()
            self._initialized = True

    async def allocate_job_id(self) -> str:
        """Reserve a fresh job ID before constructing a job runner."""
        await self._ensure_initialized()
        if self._forced_inline_job_id is not None:
            job_id = self._forced_inline_job_id
            self._forced_inline_job_id = None
            if job_id in self._known_job_ids or await self._job_exists(job_id):
                raise ValueError(f"Job already exists: {job_id}")
            self._known_job_ids.add(job_id)
            self._reserved_job_ids.add(job_id)
            self._forced_inline_allocations.add(job_id)
            return job_id
        while True:
            job_id = f"job_{uuid4().hex[:12]}"
            if job_id in self._known_job_ids:
                continue
            if await self._job_exists(job_id):
                continue
            self._known_job_ids.add(job_id)
            self._reserved_job_ids.add(job_id)
            return job_id

    @property
    def durable_jobs_enabled(self) -> bool:
        """Whether Start* jobs should be owned by detached worker processes."""
        return self._durable_jobs

    def claim_forced_inline_allocation(self, job_id: str) -> bool:
        """Consume the worker's one-shot inline allocation marker.

        Returns ``True`` only in the detached worker that was launched for
        ``job_id``.  All later allocations in that worker are ordinary durable
        jobs and therefore detach into their own owners.
        """
        if job_id not in self._forced_inline_allocations:
            return False
        self._forced_inline_allocations.remove(job_id)
        return True

    def abandon_reserved_job_id(self, job_id: str) -> None:
        """Release a reservation when detached process launch was not accepted."""
        self._reserved_job_ids.discard(job_id)
        self._forced_inline_allocations.discard(job_id)
        self._known_job_ids.discard(job_id)
        self.pending_receipts.discard(job_id)

    def settle_external_job_acceptance(self, job_id: str) -> None:
        """Convert a detached reservation into a known externally owned job."""
        self._reserved_job_ids.discard(job_id)
        self._forced_inline_allocations.discard(job_id)
        self._known_job_ids.add(job_id)

    async def start_job(
        self,
        *,
        job_type: str,
        initial_message: str,
        runner: asyncio.Future[Any] | Any,
        links: JobLinks | None = None,
        job_id: str | None = None,
    ) -> JobSnapshot:
        """Create and start a new background job."""
        from ouroboros.mcp.job_start import start_managed_job

        return await start_managed_job(
            self,
            job_type=job_type,
            initial_message=initial_message,
            runner=runner,
            links=links,
            job_id=job_id,
        )

    async def _job_exists(self, job_id: str) -> bool:
        events, _ = await self._event_store.get_events_after("job", job_id, last_row_id=0)
        return bool(events)

    async def _run_job(
        self,
        job_id: str,
        job_type: str,
        runner: asyncio.Task[Any],
    ) -> None:
        """Run the actual background job and persist terminal state.

        ``runner`` is always a Task — :meth:`start_job` converts coroutines
        at the boundary, so the finally-block here does not need to manage
        coroutine ``close()`` cleanup.
        """
        cancel_context = False
        # The terminal event the body intends to persist, captured before each
        # append so the release-point backstop can replay the REAL payload
        # (result_text / result_meta — e.g. chained_evaluate_job_id — matter to
        # consumers) instead of a guard-status fallback if the append is lost.
        intended_terminal: tuple[str, dict[str, Any]] | None = None
        try:
            await self.update_status(job_id, JobStatus.RUNNING, f"Running {job_type}")
            try:
                result = await runner
            except asyncio.CancelledError:
                cancel_context = True
                snapshot = await self.get_snapshot(job_id)
                if snapshot.is_terminal:
                    return
                completed_result = await self._derive_completed_execution_result(snapshot)
                if completed_result is not None and snapshot.status != JobStatus.CANCEL_REQUESTED:
                    await self._append_execution_completed_event_with_fallback(
                        job_id,
                        completed_result,
                    )
                    return
                if not runner.done():
                    runner.cancel()
                    try:
                        await runner
                    except asyncio.CancelledError:
                        pass
                if self._draining:
                    # Server shutdown, not a user cancel: persist INTERRUPTED
                    # (matching the dead-owner reconciliation semantics) — unless a
                    # live external holder owns the terminal state for this job.
                    if self._drain_should_terminalize(snapshot):
                        await self._append_terminal_event_with_fallback(
                            "mcp.job.interrupted",
                            job_id,
                            _drain_interrupted_data(),
                            event_id=f"{_DRAIN_INTERRUPTED_EVENT_ID_PREFIX}{job_id}",
                        )
                    raise
                cancelled_data = {
                    "status": JobStatus.CANCELLED.value,
                    "message": "Job cancelled",
                }
                intended_terminal = ("mcp.job.cancelled", cancelled_data)
                await self._append_terminal_event_with_fallback(
                    "mcp.job.cancelled",
                    job_id,
                    cancelled_data,
                )
                raise
            except Exception as exc:
                snapshot = await self.get_snapshot(job_id)
                if snapshot.is_terminal:
                    return
                cancel_context = snapshot.status is JobStatus.CANCEL_REQUESTED
                failed_data = {
                    "status": JobStatus.FAILED.value,
                    "message": f"Job failed: {exc}",
                    "error": str(exc),
                    "is_error": True,
                    **_job_work_failure_meta(exc),
                }
                intended_terminal = ("mcp.job.failed", failed_data)
                await self._append_terminal_event_with_fallback(
                    "mcp.job.failed",
                    job_id,
                    failed_data,
                )
            else:
                snapshot = await self.get_snapshot(job_id)
                if snapshot.is_terminal:
                    return
                terminal_type = "mcp.job.completed"
                terminal_status = JobStatus.COMPLETED
                result_meta = getattr(result, "meta", {})
                terminal_kind = None
                if isinstance(result_meta, dict):
                    terminal_kind = result_meta.get("action") or result_meta.get("status")
                if snapshot.status == JobStatus.CANCEL_REQUESTED:
                    terminal_type = "mcp.job.cancelled"
                    terminal_status = JobStatus.CANCELLED
                elif terminal_kind == "interrupted":
                    terminal_type = "mcp.job.interrupted"
                    terminal_status = JobStatus.INTERRUPTED
                elif terminal_kind in {"cancel", "cancelled"}:
                    terminal_type = "mcp.job.cancelled"
                    terminal_status = JobStatus.CANCELLED
                elif getattr(result, "is_error", False):
                    terminal_type = "mcp.job.failed"
                    terminal_status = JobStatus.FAILED
                elif job_id in self._monitor_terminalized_jobs:
                    completed_result = await self._derive_completed_execution_result(snapshot)
                    if completed_result is not None:
                        await self._append_execution_completed_event_with_fallback(
                            job_id,
                            completed_result,
                            result_meta=result_meta if isinstance(result_meta, dict) else None,
                        )
                        return
                else:
                    completed_result = await self._derive_completed_execution_result(snapshot)
                    if completed_result is not None:
                        await self._append_execution_completed_event_with_fallback(
                            job_id,
                            completed_result,
                            result_meta=result_meta if isinstance(result_meta, dict) else None,
                        )
                        return
                terminal_data = {
                    "status": terminal_status.value,
                    "message": {
                        JobStatus.COMPLETED: "Job complete",
                        JobStatus.CANCELLED: "Job cancelled",
                        JobStatus.INTERRUPTED: "Job interrupted",
                        JobStatus.FAILED: "Job failed",
                    }.get(terminal_status, "Job complete"),
                    "result_text": getattr(result, "text_content", str(result))[:20_000],
                    "result_meta": _safe_meta(getattr(result, "meta", {})),
                    "result_payload": _safe_result_payload(result),
                    "is_error": bool(getattr(result, "is_error", False)),
                }
                intended_terminal = (terminal_type, terminal_data)
                await self._append_terminal_event_with_fallback(
                    terminal_type,
                    job_id,
                    terminal_data,
                )
        except asyncio.CancelledError:
            # Cancellation can strike the terminal-writing logic itself (e.g. a
            # second cancel landing on the get_snapshot await inside the inner
            # CancelledError handler); make sure SOME terminal state is durably
            # persisted before propagating — with cancel/drain semantics, not
            # FAILED.
            guard_status = await self._terminal_guard_status(job_id, cancel_context=True)
            if guard_status is not None:
                await self._ensure_terminal_event_best_effort(
                    job_id,
                    reason="job task cancelled during terminalization",
                    terminal_status=guard_status,
                )
            raise
        except BaseException as exc:
            # The terminal-writing logic itself crashed before persisting any
            # terminal event (e.g. a transient store error out of
            # get_snapshot/derivation, NOT the append — those already have
            # their own fallback). Without this a job stays RUNNING forever.
            guard_status = await self._terminal_guard_status(job_id, cancel_context=cancel_context)
            if guard_status is not None:
                await self._ensure_terminal_event_best_effort(
                    job_id,
                    reason=f"terminalization failed: {exc}",
                    terminal_status=guard_status,
                )
            raise
        finally:
            # Durability backstop for the residual #1566 zombie class: the
            # terminal-append helpers used in the try body are best-effort and
            # SWALLOW persistence failures, and every inline net above (the
            # except guards and _ensure_terminal_event_best_effort) catches only
            # Exception while awaiting — a late CancelledError landing on any of
            # those awaits (or on the monitor await below) silently aborts the
            # rest of this finally AFTER the pops. PR #1576's own CI run proved
            # an inline backstop can be skipped exactly that way. Launch the
            # backstop as a DETACHED task, synchronously, before anything else
            # in this finally: no cancellation delivered to THIS task can reach
            # it, so a terminal event is guaranteed to be persisted (or
            # legitimately deferred to a live drain holder) even if the rest of
            # the finally is torn down mid-flight.
            backstop = asyncio.create_task(
                self._backstop_terminal_event(
                    job_id,
                    cancel_context=cancel_context,
                    intended_terminal=intended_terminal,
                )
            )
            self._backstops[job_id] = backstop
            backstop.add_done_callback(
                lambda _task, _job_id=job_id: self._backstops.pop(_job_id, None)
            )
            backstop.add_done_callback(_consume_task_result)
            self._tasks.pop(job_id, None)
            self._runner_tasks.pop(job_id, None)
            self._monitor_terminalized_jobs.discard(job_id)
            monitor = self._monitors.pop(job_id, None)
            if monitor is not None:
                monitor.cancel()
                try:
                    await monitor
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # A monitor that already crashed re-raises its failure here;
                    # it must not abort the remainder of this finally.
                    logger.debug(
                        "mcp.job.monitor_finished_with_error",
                        extra={"job_id": job_id},
                        exc_info=True,
                    )
            # Normally the backstop finishes here; if THIS task is (re)cancelled
            # during the wait, the shield lets the detached backstop keep
            # running to completion on the loop.
            await asyncio.shield(backstop)

    async def _backstop_terminal_event(
        self,
        job_id: str,
        *,
        cancel_context: bool,
        intended_terminal: tuple[str, dict[str, Any]] | None = None,
    ) -> None:
        """Guarantee a terminal event exists after ``_run_job`` released a job.

        Runs as a detached task launched at the top of ``_run_job``'s
        ``finally`` so that cancellation of the job task cannot skip or
        interrupt it. No-ops once a terminal event is durably present (the
        normal case). When the body's intended terminal event was lost, replay
        the REAL payload (``intended_terminal``: result_text / result_meta —
        e.g. ``chained_evaluate_job_id`` — matter to consumers) before falling
        back to a guard-status diagnostic terminal. Respects drain semantics:
        when a live external holder legitimately owns the job's terminal
        state, ``_terminal_guard_status`` returns ``None`` and the fallback
        writes nothing. Never raises.
        """
        try:
            if await self._job_has_persisted_terminal_event(job_id):
                return
            if intended_terminal is not None:
                event_type, data = intended_terminal
                try:
                    if await self._append_event(event_type, job_id, data):
                        return
                except Exception:
                    logger.warning(
                        "mcp.job.backstop_intended_terminal_append_failed",
                        extra={"job_id": job_id, "event_type": event_type},
                        exc_info=True,
                    )
                if await self._job_has_persisted_terminal_event(job_id):
                    return
            guard_status = await self._terminal_guard_status(job_id, cancel_context=cancel_context)
            if guard_status is None:
                return
            await self._ensure_terminal_event_best_effort(
                job_id,
                reason="terminal event missing after _run_job body released the job",
                terminal_status=guard_status,
            )
        except Exception:
            logger.error(
                "mcp.job.backstop_terminal_failed",
                extra={"job_id": job_id},
                exc_info=True,
            )

    async def _monitor_job(self, job_id: str) -> None:
        """Mirror linked execution/lineage progress into job updates."""
        last_message: str | None = None
        last_update = asyncio.get_running_loop().time()
        interval = 1.0
        _HEARTBEAT_INTERVAL = 60.0
        while True:
            await asyncio.sleep(interval)
            snapshot = await self._get_snapshot_tail(job_id)
            if snapshot.is_terminal:
                return

            # ``ouroboros_cancel_job`` may be called from a later MCP process
            # than the detached worker that owns this runner.  That controller
            # can persist CANCEL_REQUESTED and the durable AgentProcess marker,
            # but it has no in-memory Task to cancel.  The owning monitor is
            # therefore the cross-process delivery boundary: observe the
            # persisted request and cancel the local runner so _run_job writes
            # the authoritative CANCELLED terminal event.
            if snapshot.status == JobStatus.CANCEL_REQUESTED:
                runner = self._runner_tasks.get(job_id)
                if runner is not None and not runner.done():
                    runner.cancel()
                return

            if snapshot.status != JobStatus.CANCEL_REQUESTED:
                completed_result = await self._derive_completed_execution_result(snapshot)
                if completed_result is not None:
                    runner = self._runner_tasks.get(job_id)
                    if runner is None or runner.done():
                        return
                    if snapshot.links.preserve_runner_result:
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(runner),
                                timeout=_COMPLETED_EXECUTION_CANCEL_GRACE_SECONDS,
                            )
                        except TimeoutError:
                            # execute_seed has post-terminal work (QA and chained
                            # formal evaluation). Keep the live runner authoritative
                            # so its returned metadata is not lost.
                            continue
                        except asyncio.CancelledError:
                            return
                        except Exception:
                            return
                        return
                    self._monitor_terminalized_jobs.add(job_id)
                    runner.cancel()
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(runner),
                            timeout=_COMPLETED_EXECUTION_CANCEL_GRACE_SECONDS,
                        )
                    except TimeoutError:
                        current = await self.get_snapshot(job_id)
                        if current.is_terminal or current.status == JobStatus.CANCEL_REQUESTED:
                            return
                        if await self._append_execution_completed_event(job_id, completed_result):
                            self._runner_tasks.pop(job_id, None)
                            runner.add_done_callback(_consume_task_result)
                            job_task = self._tasks.pop(job_id, None)
                            if job_task is not None and not job_task.done():
                                job_task.cancel()
                                job_task.add_done_callback(_consume_task_result)
                        return
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        return
                    return

                progress_blocker = await self._derive_progress_accounting_blocker(snapshot)
                if progress_blocker is not None:
                    try:
                        await asyncio.shield(
                            self._append_progress_accounting_failed_event(
                                job_id,
                                progress_blocker,
                                event_id=f"mcp-job-progress-accounting-failed-{job_id}",
                            )
                        )
                    except Exception:
                        logger.warning(
                            "mcp.job.progress_accounting_failure_append_failed",
                            extra={"job_id": job_id},
                            exc_info=True,
                        )
                        continue
                    self._monitor_terminalized_jobs.add(job_id)
                    runner = self._runner_tasks.get(job_id)
                    if runner is not None and not runner.done():
                        runner.cancel()
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(runner),
                                timeout=_COMPLETED_EXECUTION_CANCEL_GRACE_SECONDS,
                            )
                        except TimeoutError:
                            self._runner_tasks.pop(job_id, None)
                            runner.add_done_callback(_consume_task_result)
                        except asyncio.CancelledError:
                            return
                        except Exception:
                            self._runner_tasks.pop(job_id, None)
                        else:
                            self._runner_tasks.pop(job_id, None)
                    elif runner is not None:
                        self._runner_tasks.pop(job_id, None)
                    job_task = self._tasks.pop(job_id, None)
                    if job_task is not None and not job_task.done():
                        job_task.cancel()
                        job_task.add_done_callback(_consume_task_result)
                    return

            message = await self._derive_status_message(snapshot)
            now = asyncio.get_running_loop().time()
            changed = message and message != last_message
            heartbeat_due = message and (now - last_update >= _HEARTBEAT_INTERVAL)
            if changed or heartbeat_due:
                await self.update_status(job_id, snapshot.status, message)
                last_message = message
                last_update = now
                interval = 1.0  # Reset on change
            else:
                interval = min(interval * 1.5, 5.0)  # Backoff up to 5s

    async def _append_execution_completed_event(
        self,
        job_id: str,
        result_text: str,
        *,
        session_id: str | None = None,
        result_meta: dict[str, Any] | None = None,
        check_current: bool = True,
        event_id: str | None = None,
    ) -> bool:
        """Persist durable job completion derived from terminal execution evidence."""
        if check_current:
            snapshot = await self.get_snapshot(job_id)
            if snapshot.is_terminal or snapshot.status == JobStatus.CANCEL_REQUESTED:
                return False
        merged_meta = {
            "completed_from_execution_terminal": True,
            **_run_only_verification_meta(
                session_id or snapshot.links.session_id if check_current else session_id
            ),
        }
        if result_meta:
            merged_meta.update(_safe_meta(result_meta))
            merged_meta["completed_from_execution_terminal"] = True
        message = "Execution complete; formal evaluation not run"
        if merged_meta.get("evaluation_status") == "enqueued":
            message = "Execution complete; formal evaluation enqueued"
        elif merged_meta.get("evaluation_status") == "enqueue_failed":
            message = "Execution complete; formal evaluation enqueue failed"
        return await self._append_event(
            "mcp.job.completed",
            job_id,
            {
                "status": JobStatus.COMPLETED.value,
                "message": message,
                "result_text": result_text,
                "result_meta": merged_meta,
                "is_error": False,
            },
            event_id=event_id,
        )

    async def _append_execution_completed_event_with_fallback(
        self,
        job_id: str,
        result_text: str,
        *,
        session_id: str | None = None,
        result_meta: dict[str, Any] | None = None,
    ) -> bool:
        """Persist execution-derived completion, falling back to FAILED on append errors."""
        try:
            return await self._append_execution_completed_event(
                job_id,
                result_text,
                session_id=session_id,
                result_meta=result_meta,
            )
        except Exception as exc:
            await self._append_terminal_fallback_event(
                job_id,
                original_event_type="mcp.job.completed",
                original_data={
                    "status": JobStatus.COMPLETED.value,
                    "message": "Execution complete; formal evaluation not run",
                    "result_text": result_text,
                    "result_meta": result_meta or {},
                    "is_error": False,
                },
                append_error=exc,
                retry_append=lambda: self._append_execution_completed_event(
                    job_id,
                    result_text,
                    session_id=session_id,
                    result_meta=result_meta,
                ),
            )
            return True

    async def _append_terminal_event_with_fallback(
        self,
        event_type: str,
        job_id: str,
        data: dict[str, Any],
        *,
        event_id: str | None = None,
    ) -> None:
        """Persist a terminal job event, falling back to FAILED if persistence fails."""
        try:
            await self._append_event(event_type, job_id, data, event_id=event_id)
        except Exception as exc:
            await self._append_terminal_fallback_event(
                job_id,
                original_event_type=event_type,
                original_data=data,
                append_error=exc,
                retry_append=lambda: self._append_event(
                    event_type, job_id, data, event_id=event_id
                ),
            )

    async def _terminal_guard_status(
        self, job_id: str, *, cancel_context: bool
    ) -> JobStatus | None:
        """Pick the last-resort terminal status for a crashed/cancelled _run_job.

        Returns ``None`` when the job must NOT be terminalized here — during a
        drain whose live external holder owns the terminal state (matching
        ``_drain_should_terminalize``), including when that check itself cannot
        be evaluated (dead-owner reconciliation recovers such jobs at startup).
        """
        if self._draining:
            try:
                snapshot = await self.get_snapshot(job_id)
            except Exception:
                return None
            if not self._drain_should_terminalize(snapshot):
                return None
            return JobStatus.INTERRUPTED
        if cancel_context:
            return JobStatus.CANCELLED
        return JobStatus.FAILED

    async def _ensure_terminal_event_best_effort(
        self,
        job_id: str,
        *,
        reason: str,
        terminal_status: JobStatus = JobStatus.FAILED,
    ) -> None:
        """Last-resort guarantee that a job never stays RUNNING forever.

        Called when the terminal-writing logic in ``_run_job`` itself failed or
        was cancelled. If a terminal event already exists this is a no-op;
        otherwise persist a diagnostic terminal event. Never raises.
        """
        event_type = {
            JobStatus.CANCELLED: "mcp.job.cancelled",
            JobStatus.INTERRUPTED: "mcp.job.interrupted",
        }.get(terminal_status, "mcp.job.failed")
        try:
            if await self._job_has_persisted_terminal_event(job_id):
                return
            await self._append_event(
                event_type,
                job_id,
                {
                    "status": terminal_status.value,
                    "message": "Job terminalized by last-resort guard",
                    "error": reason,
                    "result_text": reason,
                    "result_meta": {"terminal_append_failed": True, "ensure_reason": reason},
                    "is_error": terminal_status is JobStatus.FAILED,
                },
            )
        except Exception:
            logger.error(
                "mcp.job.ensure_terminal_failed",
                extra={"job_id": job_id},
                exc_info=True,
            )

    async def _job_has_persisted_terminal_event(self, job_id: str) -> bool:
        """Best-effort check whether a terminal event already exists for a job."""
        try:
            events, _cursor = await self._event_store.get_events_after("job", job_id, last_row_id=0)
        except Exception:
            return False
        return _latest_job_terminal_event(events) is not None

    async def _append_terminal_fallback_event(
        self,
        job_id: str,
        *,
        original_event_type: str,
        original_data: dict[str, Any],
        append_error: Exception,
        retry_append: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        """Best-effort FAILED event when the intended terminal append fails."""
        logger.warning(
            "mcp.job.terminal_append_failed",
            extra={
                "job_id": job_id,
                "original_event_type": original_event_type,
            },
            exc_info=True,
        )
        # EventStore.append only retries "database is locked"; other transient
        # errors deserve one re-attempt of the ORIGINAL event before we durably
        # downgrade the job's true terminal state to FAILED.
        await asyncio.sleep(_TERMINAL_APPEND_RETRY_DELAY_SECONDS)
        if await self._job_has_persisted_terminal_event(job_id):
            # A concurrent writer (recovery, monitor) already terminalized the
            # job; snapshot projection is latest-wins, so writing the FAILED
            # fallback now would overwrite a truthful terminal state.
            return
        if retry_append is not None:
            try:
                await retry_append()
            except Exception:
                logger.warning(
                    "mcp.job.terminal_append_retry_failed",
                    extra={
                        "job_id": job_id,
                        "original_event_type": original_event_type,
                    },
                    exc_info=True,
                )
            else:
                return
            if await self._job_has_persisted_terminal_event(job_id):
                return
        error = f"Failed to append terminal event {original_event_type}: {append_error}"
        fallback_data = {
            "status": JobStatus.FAILED.value,
            "message": "Job failed while persisting terminal state",
            "error": error,
            "result_text": error,
            "result_meta": {
                "terminal_append_failed": True,
                "original_event_type": original_event_type,
                "original_status": original_data.get("status"),
                "original_message": original_data.get("message"),
            },
            "is_error": True,
        }
        try:
            await self._append_event("mcp.job.failed", job_id, fallback_data)
        except Exception:
            logger.error(
                "mcp.job.terminal_fallback_append_failed",
                extra={
                    "job_id": job_id,
                    "original_event_type": original_event_type,
                },
                exc_info=True,
            )

    async def _append_progress_accounting_failed_event(
        self,
        job_id: str,
        blocker: str,
        *,
        check_current: bool = True,
        event_id: str | None = None,
        result_meta: Mapping[str, Any] | None = None,
    ) -> bool:
        """Persist durable job failure derived from terminal execution evidence."""
        if check_current:
            snapshot = await self._get_snapshot_tail(job_id, exact=True)
            if snapshot.is_terminal or snapshot.status is JobStatus.CANCEL_REQUESTED:
                return False
        data = {
            "status": JobStatus.FAILED.value,
            "message": "Job failed: workflow progress accounting stalled",
            "error": blocker,
            "result_text": blocker,
            "result_meta": {
                "failed_from_progress_accounting_stall": True,
                **dict(result_meta or {}),
            },
            "is_error": True,
        }
        try:
            return await self._append_event("mcp.job.failed", job_id, data, event_id=event_id)
        except Exception:
            await asyncio.sleep(_TERMINAL_APPEND_RETRY_DELAY_SECONDS)
            if check_current:
                snapshot = await self._get_snapshot_tail(job_id, exact=True)
                if snapshot.is_terminal or snapshot.status is JobStatus.CANCEL_REQUESTED:
                    return False
            return await self._append_event("mcp.job.failed", job_id, data, event_id=event_id)

    async def _append_linked_execution_failed_event(
        self,
        job_id: str,
        failure: str,
        *,
        check_current: bool = True,
        event_id: str | None = None,
        failure_meta: Mapping[str, Any] | None = None,
    ) -> bool:
        """Persist durable job failure derived from linked execution evidence."""
        if check_current:
            snapshot = await self.get_snapshot(job_id)
            if snapshot.is_terminal or snapshot.status == JobStatus.CANCEL_REQUESTED:
                return False
        return await self._append_event(
            "mcp.job.failed",
            job_id,
            {
                "status": JobStatus.FAILED.value,
                "message": "Job failed: linked execution recorded failure",
                "error": failure,
                "result_text": failure,
                "result_meta": {
                    "failed_from_linked_execution_failure": True,
                    **dict(failure_meta or {}),
                },
                "is_error": True,
            },
            event_id=event_id,
        )

    async def _read_authoritative_session_acceptance(
        self,
        snapshot: JobSnapshot,
    ) -> _AuthoritativeSessionAcceptance | None:
        """Validate the complete Foundation B terminal plan for one linked session.

        ``None`` means that no Foundation B terminal plan is present. A present
        but malformed, incomplete, mis-scoped, or partially persisted plan raises
        ``PersistenceError`` so recovery fails closed instead of falling back to
        provisional attempt telemetry.
        """
        session_id = snapshot.links.session_id
        execution_id = snapshot.links.execution_id
        if not session_id or not execution_id:
            return None

        terminal_statuses = {
            "orchestrator.session.completed": "completed",
            "orchestrator.session.failed": "failed",
            "orchestrator.session.cancelled": "cancelled",
        }
        # Only the first start and the last terminal row are read below, so the
        # replay skips the session's progress rows (same order, fewer rows).
        session_events = await self._event_store.replay(
            "session", session_id, event_types={"orchestrator.session.started", *terminal_statuses}
        )
        start_event = next(
            (event for event in session_events if event.type == "orchestrator.session.started"),
            None,
        )
        if start_event is None:
            return None
        if start_event.data.get("execution_id") != execution_id:
            raise PersistenceError(
                "Linked session start belongs to a different execution.",
                operation="mcp_recover_authoritative_acceptance",
                details={"session_id": session_id, "execution_id": execution_id},
            )
        current_format = ACCEPTANCE_ROOT_INDICES_PROGRESS_KEY in start_event.data

        terminal_event = next(
            (event for event in reversed(session_events) if event.type in terminal_statuses),
            None,
        )
        if terminal_event is None:
            if current_format:
                raise PersistenceError(
                    "Current-format linked session has no terminal acceptance plan.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            return None
        if "acceptance_finalizations" not in terminal_event.data:
            if current_format:
                raise PersistenceError(
                    "Current-format linked terminal session is missing its acceptance plan.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            return None
        terminal_status = terminal_statuses[terminal_event.type]
        raw_plan = terminal_event.data.get("acceptance_finalizations")
        if not isinstance(raw_plan, list):
            raise PersistenceError(
                "Linked terminal session has a malformed acceptance plan.",
                operation="mcp_recover_authoritative_acceptance",
                details={"session_id": session_id, "execution_id": execution_id},
            )

        expected_roots: set[int] | None = None
        if ACCEPTANCE_ROOT_INDICES_PROGRESS_KEY in start_event.data:
            raw_roots = start_event.data[ACCEPTANCE_ROOT_INDICES_PROGRESS_KEY]
            if not isinstance(raw_roots, list):
                raise PersistenceError(
                    "Linked session has a malformed durable acceptance root set.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            expected_roots = set()
            for raw_root in raw_roots:
                if (
                    isinstance(raw_root, bool)
                    or not isinstance(raw_root, int)
                    or raw_root < 0
                    or raw_root in expected_roots
                ):
                    raise PersistenceError(
                        "Linked session has an invalid durable acceptance root set.",
                        operation="mcp_recover_authoritative_acceptance",
                        details={"session_id": session_id, "execution_id": execution_id},
                    )
                expected_roots.add(raw_root)

        planned_by_root: dict[int, dict[str, Any]] = {}
        for raw_payload in raw_plan:
            if not isinstance(raw_payload, Mapping):
                raise PersistenceError(
                    "Linked terminal acceptance plan contains a malformed entry.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            payload = dict(raw_payload)
            try:
                _generation, root = validate_acceptance_finalization_payload(
                    payload,
                    aggregate_id=execution_id,
                )
            except PersistenceError as exc:
                raise PersistenceError(
                    "Linked terminal acceptance plan contains invalid final evidence.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                ) from exc
            if (
                payload.get("session_id") != session_id
                or payload.get("execution_id") != execution_id
                or payload.get("terminal_status") != terminal_status
            ):
                raise PersistenceError(
                    "Linked terminal acceptance plan is mis-scoped.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            existing = planned_by_root.get(root)
            if existing is not None:
                if _canonical_acceptance_payload(existing) != _canonical_acceptance_payload(
                    payload
                ):
                    raise PersistenceError(
                        "Linked terminal acceptance plan contains conflicting root decisions.",
                        operation="mcp_recover_authoritative_acceptance",
                        details={"session_id": session_id, "execution_id": execution_id},
                    )
                # EventStore treats byte-equivalent duplicate entries in the
                # same terminal plan as idempotent guard hits. Canonicalize
                # them here so recovery mirrors the durable writer exactly.
                continue
            planned_by_root[root] = payload

        if expected_roots is not None and set(planned_by_root) != expected_roots:
            raise PersistenceError(
                "Linked terminal acceptance plan is incomplete for its durable root set.",
                operation="mcp_recover_authoritative_acceptance",
                details={
                    "session_id": session_id,
                    "execution_id": execution_id,
                    "expected_root_indices": sorted(expected_roots),
                    "planned_root_indices": sorted(planned_by_root),
                },
            )

        all_final_events = await self._event_store.query_events(
            aggregate_id=execution_id,
            event_type="execution.ac.acceptance_finalized",
            limit=None,
        )
        scoped_events = tuple(
            event for event in all_final_events if event.data.get("session_id") == session_id
        )
        persisted_by_root: dict[int, dict[str, Any]] = {}
        for acceptance_event in scoped_events:
            try:
                _generation, root = validate_acceptance_finalization_payload(
                    acceptance_event.data,
                    aggregate_id=acceptance_event.aggregate_id,
                )
            except PersistenceError as exc:
                raise PersistenceError(
                    "Linked session contains malformed persisted final acceptance.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                ) from exc
            payload = dict(acceptance_event.data)
            existing = persisted_by_root.get(root)
            if existing is not None:
                raise PersistenceError(
                    "Linked session contains duplicate persisted final acceptance.",
                    operation="mcp_recover_authoritative_acceptance",
                    details={"session_id": session_id, "execution_id": execution_id},
                )
            persisted_by_root[root] = payload

        if persisted_by_root != planned_by_root:
            raise PersistenceError(
                "Linked terminal plan and persisted final acceptance set disagree.",
                operation="mcp_recover_authoritative_acceptance",
                details={
                    "session_id": session_id,
                    "execution_id": execution_id,
                    "planned_root_indices": sorted(planned_by_root),
                    "persisted_root_indices": sorted(persisted_by_root),
                },
            )
        return _AuthoritativeSessionAcceptance(
            terminal_status=terminal_status,
            terminal_event=terminal_event,
            acceptance_events=scoped_events,
        )

    async def _derive_completed_execution_result(self, snapshot: JobSnapshot) -> str | None:
        """Return a terminal result when linked execution state proves completion.

        Background execution runners normally append the terminal job event when
        the MCP handler returns. If the execution stream has already emitted its
        source-of-truth ``execution.terminal`` completion but the handler remains
        open, the job can finish from that terminal execution evidence.
        ``workflow.progress.updated`` remains observational and is used only to
        enrich the result text.
        """
        if not snapshot.links.execution_id:
            return None

        # Foundation B's terminal session plan is authoritative whenever it is
        # present. An older execution.terminal projection must not override
        # that Final Gate decision, even when multiple sessions share an
        # execution aggregate.
        try:
            authoritative = await self._read_authoritative_session_acceptance(snapshot)
        except PersistenceError:
            return None
        if authoritative is not None:
            if authoritative.terminal_status != "completed":
                return None
            if any(
                event.data.get("accepted") is not True for event in authoritative.acceptance_events
            ):
                return None
            summary = authoritative.terminal_event.data.get("summary")
            if isinstance(summary, dict):
                final_message = summary.get("final_message")
                if isinstance(final_message, str) and final_message.strip():
                    return final_message.strip()
            return "Execution complete"

        terminal_events = await self._event_store.query_events(
            aggregate_id=snapshot.links.execution_id,
            event_type="execution.terminal",
            limit=None,
        )
        terminal_event = next(
            (
                event
                for event in terminal_events
                if _event_belongs_to_linked_session(event, snapshot)
            ),
            None,
        )
        terminal_data = terminal_event.data if terminal_event is not None else None
        if terminal_data is None:
            return None
        if terminal_data.get("status") != "completed":
            return None

        workflow_events = await self._event_store.query_events(
            aggregate_id=snapshot.links.execution_id,
            event_type="workflow.progress.updated",
            limit=None,
        )
        workflow_event = next(
            (
                event
                for event in workflow_events
                if _event_belongs_to_linked_session(event, snapshot)
            ),
            None,
        )
        if workflow_event is not None:
            data = workflow_event.data
            completed = data.get("completed_count")
            total = data.get("total_count")
            if (
                isinstance(completed, int)
                and isinstance(total, int)
                and total > 0
                and completed >= total
            ):
                return f"Execution complete: {completed}/{total} ACs completed"
        return "Execution complete"

    async def _derive_progress_accounting_blocker(self, snapshot: JobSnapshot) -> str | None:
        """Return a terminal blocker for failed executions with inconsistent AC progress."""
        if not snapshot.links.session_id or not snapshot.links.execution_id:
            return None

        terminal_events = await self._event_store.query_events(
            aggregate_id=snapshot.links.execution_id,
            event_type="execution.terminal",
            limit=None,
        )
        terminal_event = next(
            (
                event
                for event in terminal_events
                if _event_belongs_to_linked_session(event, snapshot)
            ),
            None,
        )
        if terminal_event is None or terminal_event.data.get("status") != "failed":
            return None

        workflow_events = await self._event_store.query_events(
            aggregate_id=snapshot.links.execution_id,
            event_type="workflow.progress.updated",
            limit=None,
        )
        workflow_event = next(
            (
                event
                for event in workflow_events
                if _event_belongs_to_linked_session(event, snapshot)
            ),
            None,
        )
        if workflow_event is None:
            return None
        data = workflow_event.data
        completed = data.get("completed_count")
        total = data.get("total_count")
        phase = str(data.get("current_phase") or "")
        if completed != 0 or not isinstance(total, int) or total <= 0:
            return None
        if phase.casefold() != "deliver":
            return None

        completed_events = await self._event_store.query_execution_related_events(
            snapshot.links.execution_id,
            event_type="execution.session.completed",
            limit=None,
        )
        if not any(event.data.get("success") is True for event in completed_events):
            return None
        if await self._has_active_execution_session(snapshot.links.execution_id):
            return None

        return (
            "workflow progress accounting stalled: execution reached terminal failed state "
            "after at least one AC execution session reported success, all known AC "
            f"runtime sessions were terminal, but workflow progress remained 0/{total} "
            "in Deliver. Local output may exist, but orchestration did not record "
            "AC completion."
        )

    async def _derive_linked_execution_failure_result(
        self,
        snapshot: JobSnapshot,
        *,
        allow_nonterminal_evidence: bool = False,
    ) -> str | None:
        """Return failure text when linked execution already recorded failure.

        This is intentionally not a success recovery path. It only prevents a
        dead MCP owner from hiding more specific execution evidence such as a
        failed AC runtime session or finalized failed AC outcome.
        """
        if not snapshot.links.execution_id:
            return None
        try:
            authoritative = await self._read_authoritative_session_acceptance(snapshot)
        except PersistenceError:
            return None
        if authoritative is not None:
            if authoritative.terminal_status == "completed":
                return None
            terminal_failure_events = [authoritative.terminal_event]
            failed_session_events: list[BaseEvent] = []
            foreign_failed_session_events: list[BaseEvent] = []
            failed_outcomes = [
                event
                for event in authoritative.acceptance_events
                if event.data.get("accepted") is False
            ]
        else:
            if await self._has_active_execution_session(snapshot.links.execution_id):
                return None

            terminal_events = await self._event_store.query_events(
                aggregate_id=snapshot.links.execution_id,
                event_type="execution.terminal",
                limit=None,
            )
            terminal_failure_events = []
            terminal_event = next(
                (
                    event
                    for event in terminal_events
                    if _event_belongs_to_linked_session(event, snapshot)
                ),
                None,
            )
            if terminal_event is not None:
                status = terminal_event.data.get("status")
                if status == "completed":
                    return None
                if status not in {"failed", "cancelled", "interrupted"}:
                    return None
                terminal_failure_events.append(terminal_event)

            all_failed_session_events = list(
                await self._event_store.query_execution_related_events(
                    snapshot.links.execution_id,
                    event_type="execution.session.failed",
                    limit=None,
                )
            )
            failed_session_events = [
                event
                for event in all_failed_session_events
                if _event_belongs_to_linked_session(event, snapshot)
            ]
            foreign_failed_session_events = [
                event
                for event in all_failed_session_events
                if event.data.get("execution_id") == snapshot.links.execution_id
                and not _event_belongs_to_linked_session(event, snapshot)
            ]

            raw_attempt_events = await self._event_store.query_events(
                aggregate_id=snapshot.links.execution_id,
                event_type="execution.ac.attempt_judged",
                limit=None,
            )
            # Keep the historical event name readable for pre-Foundation-B runs.
            raw_attempt_events.extend(
                await self._event_store.query_events(
                    aggregate_id=snapshot.links.execution_id,
                    event_type="execution.ac.outcome_finalized",
                    limit=None,
                )
            )
            failed_attempt_events: list[BaseEvent] = []
            failed_legacy_outcome_events: list[BaseEvent] = []
            for event in raw_attempt_events:
                if not _event_belongs_to_linked_session(event, snapshot):
                    continue
                try:
                    judgment = validate_attempt_judgment_payload(
                        event.data,
                        event_type=event.type,
                        aggregate_id=event.aggregate_id,
                        expected_execution_id=snapshot.links.execution_id,
                        expected_session_id=snapshot.links.session_id,
                    )
                except ValueError:
                    # A malformed linked attempt is not trustworthy recovery
                    # evidence. Fail closed instead of laundering it into a job
                    # failure or falling back to another retry marker.
                    return None
                if not judgment.success:
                    failed_attempt_events.append(event)
                    if event.type == "execution.ac.outcome_finalized":
                        failed_legacy_outcome_events.append(event)

            final_acceptance_events = await self._event_store.query_events(
                aggregate_id=snapshot.links.execution_id,
                event_type="execution.ac.acceptance_finalized",
                limit=None,
            )
            scoped_final_acceptance_events = [
                event
                for event in final_acceptance_events
                if _event_belongs_to_linked_session(event, snapshot)
            ]
            if scoped_final_acceptance_events:
                # A current-session final event without its complete atomic
                # terminal plan is malformed historical state, not trustworthy
                # failure proof.
                return None

            # Current ``attempt_judged`` failures are diagnostic only and must
            # never determine terminal job disposition. A dead owner with only
            # that provisional telemetry is interrupted by owner recovery. The
            # historical ``outcome_finalized`` alias remains a compatibility
            # fallback for pre-Foundation-B sessions.
            if (
                not terminal_failure_events
                and not failed_session_events
                and (not failed_legacy_outcome_events or not allow_nonterminal_evidence)
            ):
                return None
            failed_outcomes = failed_attempt_events
        if not terminal_failure_events and not failed_session_events and not failed_outcomes:
            return None

        detail = None
        detail_events = [*terminal_failure_events, *failed_session_events, *failed_outcomes]
        for event in detail_events:
            data = event.data
            for key in ("error", "error_message", "final_message", "message"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    detail = value.strip()
                    break
            if detail:
                break
        if not detail and failed_outcomes and foreign_failed_session_events:
            # A foreign child session never contributes failure evidence. Its
            # diagnostic text may still explain a target-session failure that
            # is already established by a target outcome-finalized event.
            for event in foreign_failed_session_events:
                data = event.data
                for key in ("error", "error_message", "final_message", "message"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        detail = value.strip()
                        break
                if detail:
                    break

        base = (
            "Linked execution failed before the MCP job reached a terminal event "
            f"(execution_id={snapshot.links.execution_id})"
        )
        return f"{base}: {detail}" if detail else base

    async def _has_active_execution_session(self, execution_id: str) -> bool:
        """Return True while any known AC runtime lifecycle stream is still active."""
        lifecycle_events = await self._event_store.query_execution_related_events(
            execution_id,
            limit=None,
        )
        lifecycle_types = {
            "execution.session.started",
            "execution.session.resumed",
            "execution.session.recovered",
            "execution.session.completed",
            "execution.session.failed",
        }
        latest_by_scope: dict[str, str] = {}
        for event in lifecycle_events:
            if event.type not in lifecycle_types:
                continue
            scope = event.data.get("session_scope_id") or event.data.get("session_attempt_id")
            if not isinstance(scope, str) or not scope:
                scope = event.aggregate_id
            latest_by_scope.setdefault(scope, event.type)

        active_types = {
            "execution.session.started",
            "execution.session.resumed",
            "execution.session.recovered",
        }
        return any(event_type in active_types for event_type in latest_by_scope.values())

    async def _derive_status_message(self, snapshot: JobSnapshot) -> str | None:
        """Summarize linked execution or lineage progress."""
        if snapshot.links.execution_id:
            workflow_events = await self._event_store.query_events(
                aggregate_id=snapshot.links.execution_id,
                event_type="workflow.progress.updated",
                limit=1,
            )
            subtask_events = await self._event_store.query_events(
                aggregate_id=snapshot.links.execution_id,
                event_type="execution.subtask.updated",
                limit=1,
            )
            workflow_event = workflow_events[0] if workflow_events else None
            subtask_event = subtask_events[0] if subtask_events else None

            if workflow_event is not None:
                data = workflow_event.data
                completed = data.get("completed_count")
                total = data.get("total_count")
                current_phase = data.get("current_phase") or "Working"
                detail = data.get("activity_detail") or data.get("activity") or ""
                if subtask_event is not None:
                    sub_data = subtask_event.data
                    sub_name = sub_data.get("content") or sub_data.get("sub_task_id") or ""
                    sub_status = sub_data.get("status") or ""
                    if sub_name:
                        detail = f"{sub_name} ({sub_status})" if sub_status else sub_name
                progress = (
                    f"{completed}/{total} ACs"
                    if completed is not None and total is not None
                    else ""
                )
                return " | ".join(part for part in (current_phase, detail, progress) if part)

            if subtask_event is not None:
                sub_data = subtask_event.data
                sub_name = sub_data.get("content") or sub_data.get("sub_task_id") or ""
                sub_status = sub_data.get("status") or ""
                if sub_name:
                    return (
                        f"Working | {sub_name} ({sub_status})"
                        if sub_status
                        else f"Working | {sub_name}"
                    )

        if snapshot.links.session_id:
            repo = SessionRepository(self._event_store)
            session = await repo.reconstruct_session(snapshot.links.session_id)
            if session.is_ok:
                tracker = session.value
                return f"Session {tracker.status.value} | messages={tracker.messages_processed}"

        if snapshot.links.lineage_id:
            events = await self._event_store.query_events(
                aggregate_id=snapshot.links.lineage_id,
                limit=10,
            )
            latest = next(
                (e for e in events if e.type.startswith("lineage.")),
                None,
            )
            if latest is not None:
                data = latest.data
                gen = data.get("generation_number")
                phase = data.get("phase")
                reason = data.get("reason")
                if latest.type == "lineage.generation.phase_changed":
                    return f"Generation {gen} | {phase}"
                if latest.type == "lineage.generation.started":
                    return f"Generation {gen} | {phase}"
                if latest.type == "lineage.generation.completed":
                    return f"Generation {gen} completed"
                if latest.type == "lineage.generation.failed":
                    return f"Generation {gen} failed | {phase}"
                if latest.type == "lineage.generation.watchdog_decision":
                    action = data.get("action", "decision")
                    return f"Generation {gen} watchdog {action} | {reason or ''}".strip()
                if latest.type == "lineage.generation.interrupted":
                    gen = data.get("generation_number", "?")
                    last_phase = data.get("last_completed_phase", "unknown")
                    return f"Generation {gen} interrupted (last phase: {last_phase})"
                if latest.type in {
                    "lineage.converged",
                    "lineage.stagnated",
                    "lineage.exhausted",
                }:
                    return f"Lineage {latest.type.split('.', 1)[1]} | {reason or ''}".strip()

        return None

    async def update_status(
        self,
        job_id: str,
        status: JobStatus,
        message: str,
        *,
        links: JobLinks | None = None,
    ) -> None:
        """Persist a non-terminal status update."""
        await self._append_event(
            "mcp.job.updated",
            job_id,
            {
                "status": status.value,
                "message": message,
                "links": {
                    "session_id": links.session_id if links else None,
                    "execution_id": links.execution_id if links else None,
                    "lineage_id": links.lineage_id if links else None,
                    "preserve_runner_result": links.preserve_runner_result if links else None,
                },
            },
        )

    async def get_snapshot(self, job_id: str) -> JobSnapshot:
        """Reconstruct the latest state of a job from persisted events."""
        await self._ensure_initialized()
        await self._maybe_cleanup_expired()
        events, cursor = await self._event_store.get_events_after("job", job_id, last_row_id=0)
        if not events:
            raise JobNotFoundError(f"Job not found: {job_id}")
        self.pending_receipts.discard(job_id)
        fold = fold_job_events(None, events, cursor=cursor)
        # A full replay is authoritative: refresh the tail cache so polling
        # loops resume from here and self-heal any divergence.
        self._fold_cache[job_id] = fold
        return await self._finalize_fold_snapshot(job_id, fold)

    async def _get_snapshot_tail(self, job_id: str, *, exact: bool = False) -> JobSnapshot:
        """``get_snapshot`` variant for polling loops: fold only new events.

        Resumes the cached fold at its rowid cursor instead of replaying the job's
        whole stream; falls back to that replay when no fold is cached yet. With
        ``exact`` the result and side effects equal ``get_snapshot``'s: it also
        replays when the fold may differ (``JobEventFold.replay_equivalent``).
        """
        await self._ensure_initialized()
        await self._maybe_cleanup_expired()
        fold = self._fold_cache.get(job_id)
        if fold is not None:
            events, cursor = await self._event_store.get_events_after(
                "job", job_id, last_row_id=fold.cursor
            )
            fold = fold_job_events(fold, events, cursor=cursor)  # no-op for an empty page
        if fold is None or not fold.replay_equivalent:
            return await self.get_snapshot(job_id)
        if exact:
            self.pending_receipts.discard(job_id)
        return await self._finalize_fold_snapshot(job_id, fold)

    async def _finalize_fold_snapshot(self, job_id: str, fold: JobEventFold) -> JobSnapshot:
        """Turn a fold into the reconciled snapshot ``get_snapshot`` promises."""
        self._telemetry.remember(job_id, fold.created_data)
        snapshot = fold.to_snapshot(job_id)
        owner_alive = persisted_process_owner_alive(fold.created_data)
        snapshot = await self._recover_linked_execution_terminal_snapshot(
            snapshot,
            owner_is_dead=owner_alive is False,
            owner_is_alive=owner_alive is True,
        )
        snapshot = await self._reconcile_orphaned_job_snapshot(
            snapshot,
            owner_data=fold.created_data,
        )
        return await self._reconcile_stranded_started_job_snapshot(snapshot)

    async def _derive_linked_run_failure_meta(self, snapshot: JobSnapshot) -> dict[str, Any]:
        if snapshot.job_type != "execute_seed":
            return {}
        if not snapshot.links.session_id or not snapshot.links.execution_id:
            return {}
        from ouroboros.mcp.tools.run_ac_tally import derive_linked_run_ac_tally
        from ouroboros.mcp.tools.run_failure_meta import derive_run_failure_meta

        ids = {
            "session_id": snapshot.links.session_id,
            "execution_id": snapshot.links.execution_id,
        }
        failure_meta = await derive_run_failure_meta(
            self._event_store, session_status=SessionStatus.FAILED, **ids
        )
        return {**failure_meta, **await derive_linked_run_ac_tally(self._event_store, snapshot)}

    async def _recover_linked_execution_terminal_snapshot(
        self,
        snapshot: JobSnapshot,
        *,
        owner_is_dead: bool = False,
        owner_is_alive: bool = False,
    ) -> JobSnapshot:
        """Recover linked execution terminal jobs when no live runner remains.

        Live jobs keep the existing JobManager invariant: terminal job state is
        emitted by the runner-owned path after the runner exits or cooperates
        with cancellation. After process restart, however, there is no live
        runner left to write that event; if the linked execution already has
        authoritative terminal evidence, materialize the job terminal event
        from that durable evidence.

        A live runner is not only one in this process: a durable job is run by
        a detached worker, and while its recorded owner is alive
        (``owner_is_alive``) that worker still has post-terminal work to do
        (QA, the chained evaluation) and writes the terminal event itself.
        Materializing it here would make the worker see a terminal job and
        stop before that work.
        """
        if (
            snapshot.is_terminal
            or snapshot.status == JobStatus.CANCEL_REQUESTED
            or not snapshot.links.execution_id
            or snapshot.job_id in self._tasks
            or snapshot.job_id in self._runner_tasks
            or owner_is_alive
        ):
            return snapshot
        completed_result = await self._derive_completed_execution_result(snapshot)
        progress_blocker = (
            None
            if completed_result is not None
            else await self._derive_progress_accounting_blocker(snapshot)
        )
        linked_failure = (
            None
            if completed_result is not None or progress_blocker is not None
            else await self._derive_linked_execution_failure_result(
                snapshot,
                allow_nonterminal_evidence=owner_is_dead,
            )
        )
        if completed_result is None and progress_blocker is None and linked_failure is None:
            return snapshot
        linked_failure_meta = (
            await self._derive_linked_run_failure_meta(snapshot)
            if linked_failure is not None
            else None
        )
        from ouroboros.mcp.tools.run_ac_tally import derive_linked_run_ac_tally

        recovery_tally = await derive_linked_run_ac_tally(self._event_store, snapshot)
        if getattr(self._event_store, "_read_only", False):
            if completed_result is not None:
                event = _execution_completed_job_event(
                    snapshot.job_id,
                    completed_result,
                    session_id=snapshot.links.session_id,
                    result_meta=recovery_tally,
                )
            elif progress_blocker is not None:
                event = _progress_accounting_failed_job_event(
                    snapshot.job_id, progress_blocker, recovery_tally
                )
            else:
                event = _linked_execution_failed_job_event(
                    snapshot.job_id, linked_failure or "", linked_failure_meta
                )
            return _snapshot_with_terminal_event(snapshot, event, snapshot.cursor)
        lock = self._recovery_locks.setdefault(snapshot.job_id, asyncio.Lock())
        async with lock:
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            existing_terminal = _latest_job_terminal_event(events)
            if existing_terminal is not None:
                return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
            latest_status_event = _latest_job_status_event(events)
            if (
                latest_status_event is not None
                and latest_status_event.data.get("status") == JobStatus.CANCEL_REQUESTED.value
            ):
                return _snapshot_with_status_event(snapshot, latest_status_event, cursor)
            try:
                if completed_result is not None:
                    recovered = await self._append_execution_completed_event(
                        snapshot.job_id,
                        completed_result,
                        session_id=snapshot.links.session_id,
                        result_meta=recovery_tally,
                        check_current=False,
                        event_id=f"{_RECOVERED_COMPLETION_EVENT_ID_PREFIX}{snapshot.job_id}",
                    )
                elif progress_blocker is not None:
                    recovered = await self._append_progress_accounting_failed_event(
                        snapshot.job_id,
                        progress_blocker,
                        check_current=False,
                        event_id=f"{_RECOVERED_FAILURE_EVENT_ID_PREFIX}{snapshot.job_id}",
                        result_meta=recovery_tally,
                    )
                else:
                    recovered = await self._append_linked_execution_failed_event(
                        snapshot.job_id,
                        linked_failure or "",
                        check_current=False,
                        event_id=(f"{_RECOVERED_LINKED_FAILURE_EVENT_ID_PREFIX}{snapshot.job_id}"),
                        failure_meta=linked_failure_meta,
                    )
            except PersistenceError:
                events, cursor = await self._event_store.get_events_after(
                    "job", snapshot.job_id, last_row_id=0
                )
                existing_terminal = _latest_job_terminal_event(events)
                if existing_terminal is not None:
                    return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
                raise
            if not recovered:
                return snapshot
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            latest = events[-1]
        return _snapshot_with_terminal_event(snapshot, latest, cursor)

    def _job_owner_is_dead(
        self,
        owner_data: Mapping[str, object],
    ) -> bool:
        """Return True only when the recorded owning process is provably gone.

        Conservative by design: a missing owner identity (legacy jobs) or a
        still-running owner — including a different live process — returns
        False, so a job is never reconciled away while it might still progress.
        PID reuse is fenced by versioned Linux identity or legacy epoch time.
        """
        return persisted_process_owner_alive(owner_data) is False

    async def _reconcile_orphaned_job_snapshot(
        self,
        snapshot: JobSnapshot,
        *,
        owner_data: Mapping[str, object],
    ) -> JobSnapshot:
        """Reconcile a non-terminal job whose owning process is gone.

        Closes the zombie gap left by :meth:`_recover_linked_execution_terminal_snapshot`:
        a job stuck in ``QUEUED``/``RUNNING`` whose owner crashed (and which has
        no recoverable linked-execution evidence) would otherwise report
        ``RUNNING`` forever. When the owner is provably dead, no live runner
        remains in this process, and no linked session still holds a live
        heartbeat lock, materialize a terminal ``INTERRUPTED`` event so readers
        see an authoritative final state. Idempotent via a deterministic
        event id, and a no-op on read-only stores (projects without persisting).
        """
        if (
            snapshot.is_terminal
            or snapshot.status == JobStatus.CANCEL_REQUESTED
            or snapshot.job_id in self._tasks
            or snapshot.job_id in self._runner_tasks
        ):
            return snapshot
        if not self._job_owner_is_dead(owner_data):
            return snapshot
        # A linked runtime (execute/auto/evaluate) runs in its own session
        # process with a heartbeat lock. If that holder is still alive it — not
        # this dead MCP owner — is the progress authority and will emit the
        # terminal event itself, so the job is not orphaned. Interrupting now
        # would permanently terminalize still-active work and disable
        # resume/result polling.
        if snapshot.links.session_id is not None and is_holder_alive(snapshot.links.session_id):
            return snapshot

        if getattr(self._event_store, "_read_only", False):
            event = _orphaned_job_interrupted_event(snapshot.job_id)
            return _snapshot_with_terminal_event(snapshot, event, snapshot.cursor)

        lock = self._recovery_locks.setdefault(snapshot.job_id, asyncio.Lock())
        async with lock:
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            existing_terminal = _latest_job_terminal_event(events)
            if existing_terminal is not None:
                return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
            latest_status_event = _latest_job_status_event(events)
            if (
                latest_status_event is not None
                and latest_status_event.data.get("status") == JobStatus.CANCEL_REQUESTED.value
            ):
                return _snapshot_with_status_event(snapshot, latest_status_event, cursor)
            try:
                recovered = await self._append_orphaned_job_interrupted_event(
                    snapshot.job_id,
                    check_current=False,
                    event_id=f"{_RECOVERED_INTERRUPTED_EVENT_ID_PREFIX}{snapshot.job_id}",
                )
            except PersistenceError:
                events, cursor = await self._event_store.get_events_after(
                    "job", snapshot.job_id, last_row_id=0
                )
                existing_terminal = _latest_job_terminal_event(events)
                if existing_terminal is not None:
                    return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
                raise
            if not recovered:
                return snapshot
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            latest = events[-1]
        return _snapshot_with_terminal_event(snapshot, latest, cursor)

    async def _append_orphaned_job_interrupted_event(
        self,
        job_id: str,
        *,
        check_current: bool = True,
        event_id: str | None = None,
    ) -> bool:
        """Persist a terminal INTERRUPTED event for a dead-owner zombie job."""
        if check_current:
            snapshot = await self.get_snapshot(job_id)
            if snapshot.is_terminal or snapshot.status == JobStatus.CANCEL_REQUESTED:
                return False
        return await self._append_event(
            "mcp.job.interrupted",
            job_id,
            {
                "status": JobStatus.INTERRUPTED.value,
                "message": "Job interrupted: owning process is no longer alive",
                "error": "Owning process exited before the job reached a terminal state",
                "result_text": "Owning process exited before the job reached a terminal state",
                "result_meta": {"interrupted_from_dead_owner": True},
                "is_error": True,
            },
            event_id=event_id,
        )

    async def _reconcile_stranded_started_job_snapshot(self, snapshot: JobSnapshot) -> JobSnapshot:
        """Terminalize a job THIS manager started whose tasks are gone with no terminal event.

        Second net behind the ``_run_job`` release-point backstop — and the
        reason a stranded in-process job used to stay RUNNING through thousands
        of ``get_snapshot`` polls: both restart-oriented reconcilers are
        structurally inapplicable in-process.
        :meth:`_recover_linked_execution_terminal_snapshot` needs
        ``execution.terminal`` evidence and
        :meth:`_reconcile_orphaned_job_snapshot` needs a provably dead owner,
        while an in-process zombie has a live owner and may have no execution
        evidence at all.

        Scoped to ``_started_job_ids`` so only the manager instance that owned
        (and released) the runner tasks ever self-heals a job — another
        instance in the same process cannot prove task liveness and must never
        terminalize live work. Defers while the job's release-point backstop is
        still pending, while draining (drain owns those semantics), and while a
        live linked-session holder is the progress authority (it surfaces
        ``execution.terminal`` evidence the linked-execution reconciler
        materializes).
        """
        if (
            snapshot.is_terminal
            or snapshot.status == JobStatus.CANCEL_REQUESTED
            or snapshot.job_id not in self._started_job_ids
            or self.has_live_job_task(snapshot.job_id)
            or snapshot.job_id in self._backstops
            or self._draining
        ):
            return snapshot
        if snapshot.links.session_id is not None and is_holder_alive(snapshot.links.session_id):
            return snapshot

        if getattr(self._event_store, "_read_only", False):
            event = _stranded_job_interrupted_event(snapshot.job_id)
            return _snapshot_with_terminal_event(snapshot, event, snapshot.cursor)

        lock = self._recovery_locks.setdefault(snapshot.job_id, asyncio.Lock())
        async with lock:
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            existing_terminal = _latest_job_terminal_event(events)
            if existing_terminal is not None:
                return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
            latest_status_event = _latest_job_status_event(events)
            if (
                latest_status_event is not None
                and latest_status_event.data.get("status") == JobStatus.CANCEL_REQUESTED.value
            ):
                return _snapshot_with_status_event(snapshot, latest_status_event, cursor)
            try:
                await self._append_event(
                    "mcp.job.interrupted",
                    snapshot.job_id,
                    _stranded_job_interrupted_data(),
                    event_id=f"{_STRANDED_INTERRUPTED_EVENT_ID_PREFIX}{snapshot.job_id}",
                )
            except PersistenceError:
                events, cursor = await self._event_store.get_events_after(
                    "job", snapshot.job_id, last_row_id=0
                )
                existing_terminal = _latest_job_terminal_event(events)
                if existing_terminal is not None:
                    return _snapshot_with_terminal_event(snapshot, existing_terminal, cursor)
                raise
            events, cursor = await self._event_store.get_events_after(
                "job", snapshot.job_id, last_row_id=0
            )
            latest = events[-1]
        return _snapshot_with_terminal_event(snapshot, latest, cursor)

    async def wait_for_change(
        self,
        job_id: str,
        *,
        cursor: int = 0,
        timeout_seconds: int = 10,
    ) -> tuple[JobSnapshot, bool]:
        """Wait until the job aggregate receives a new event."""
        await self._ensure_initialized()
        deadline = asyncio.get_running_loop().time() + timeout_seconds

        while True:
            events, new_cursor = await self._event_store.get_events_after("job", job_id, cursor)
            snapshot = await self._get_snapshot_tail(job_id, exact=bool(events))
            if events:
                return replace(snapshot, cursor=new_cursor), True
            if snapshot.is_terminal or asyncio.get_running_loop().time() >= deadline:
                return snapshot, False

            await asyncio.sleep(0.5)

    def has_live_job_task(self, job_id: str) -> bool:
        """Return true when this process still owns live tasks for ``job_id``."""
        return any(
            task is not None and not task.done()
            for task in (
                self._tasks.get(job_id),
                self._runner_tasks.get(job_id),
                self._monitors.get(job_id),
            )
        )

    def has_accepted_job(self, job_id: str) -> bool:
        """Return whether this manager crossed the local enqueue boundary."""
        return job_id in self._started_job_ids

    def has_unresolved_job_acceptance(self, job_id: str) -> bool:
        """Return whether a reserved job was not definitively rejected.

        Detached launch keeps the parent reservation while worker acceptance
        is pending or externally owned. Definitive launch failures abandon it;
        local acceptance instead moves the id into ``_started_job_ids``.
        """
        return job_id in self._reserved_job_ids or job_id in self._started_job_ids

    async def cancel_job(self, job_id: str) -> JobSnapshot:
        """Request cancellation for a running job."""
        snapshot = await self.get_snapshot(job_id)
        if snapshot.is_terminal:
            return snapshot

        try:
            self._persist_durable_cancel(job_id, reason="Background job cancelled")
        except Exception:  # noqa: BLE001 - durable cancel must not block live cancellation
            logger.warning(
                "job_manager.cancel_job: failed to persist durable cancel marker",
                exc_info=True,
                extra={"job_id": job_id},
            )

        linked_session_repo: SessionRepository | None = None
        linked_session_reconstructed = False
        linked_session_started = False
        linked_session_owned_by_current_process = False
        linked_session_terminal = False
        if snapshot.links.session_id:
            linked_session_repo = SessionRepository(self._event_store)
            session_result = await linked_session_repo.reconstruct_session(
                snapshot.links.session_id
            )
            linked_session_reconstructed = session_result.is_ok
            linked_session_terminal = session_result.is_ok and session_result.value.status in {
                SessionStatus.COMPLETED,
                SessionStatus.FAILED,
                SessionStatus.CANCELLED,
            }
            try:
                terminal_events = await self._event_store.query_events(
                    aggregate_id=snapshot.links.session_id,
                    limit=10,
                )
                linked_session_terminal = linked_session_terminal or any(
                    event.type
                    in {
                        "orchestrator.session.completed",
                        "orchestrator.session.failed",
                        "orchestrator.session.cancelled",
                    }
                    for event in terminal_events
                )
            except Exception:
                pass
            linked_session_started = is_holder_alive(snapshot.links.session_id)
            linked_session_owned_by_current_process = is_owned_by_current_process(
                snapshot.links.session_id
            )

        await self.update_status(job_id, JobStatus.CANCEL_REQUESTED, "Cancellation requested")

        should_persist_linked_cancel = False
        process_local_cancellation = None
        if snapshot.links.session_id:
            if not linked_session_terminal:
                if linked_session_reconstructed:
                    process_local_cancellation = await request_process_local_cancellation(
                        session_result.value,
                        linked_session_repo,
                        reason="Background job cancelled",
                        cancelled_by="mcp_job_manager",
                    )
                if process_local_cancellation is None:
                    # Historical sessions retain the established cooperative
                    # signal/direct-persistence split because they have no
                    # Foundation A capability to reserve.
                    await request_cancellation(snapshot.links.session_id)
                    should_persist_linked_cancel = linked_session_reconstructed and (
                        not linked_session_started or not linked_session_owned_by_current_process
                    )
                elif (
                    process_local_cancellation.disposition
                    == ProcessLocalCancellationDisposition.HELD_ELSEWHERE
                ):
                    logger.info(
                        "job_manager.cancel_job: process-local session held elsewhere",
                        extra={"job_id": job_id, "session_id": snapshot.links.session_id},
                    )
                elif (
                    process_local_cancellation.disposition
                    == ProcessLocalCancellationDisposition.PERSISTENCE_PENDING
                ):
                    logger.warning(
                        "job_manager.cancel_job: process-local cancellation persistence pending",
                        extra={"job_id": job_id, "session_id": snapshot.links.session_id},
                    )

        cancelled_tasks: list[asyncio.Task[Any]] = []
        task = self._tasks.get(job_id)
        if snapshot.links.session_id is None and task is not None and not task.done():
            task.cancel()
            cancelled_tasks.append(task)
        runner_task = self._runner_tasks.get(job_id)
        if (
            runner_task is not None
            and not runner_task.done()
            and (
                snapshot.links.session_id is None
                or process_local_cancellation is None
                or process_local_cancellation.disposition
                == ProcessLocalCancellationDisposition.CANCELLATION_REQUESTED
            )
        ):
            runner_task.cancel()
            cancelled_tasks.append(runner_task)
        # For linked sessions the owning task persists the terminal event
        # after runner cancellation. Unlinked tasks were already queued above.
        if (
            snapshot.links.session_id is not None
            and task is not None
            and not task.done()
            and task is not asyncio.current_task()
        ):
            cancelled_tasks.append(task)
        if cancelled_tasks:
            await asyncio.wait(cancelled_tasks, timeout=5)
        if (
            snapshot.links.session_id
            and snapshot.links.execution_id
            and process_local_cancellation is not None
            and process_local_cancellation.disposition
            == ProcessLocalCancellationDisposition.CANCELLED
        ):
            await self._event_store.append(
                create_execution_terminal_event(
                    execution_id=snapshot.links.execution_id,
                    session_id=snapshot.links.session_id,
                    status="cancelled",
                    error_message="Background job cancelled",
                )
            )
        if snapshot.links.session_id and should_persist_linked_cancel:
            repo = linked_session_repo or SessionRepository(self._event_store)
            latest_session = await repo.reconstruct_session(snapshot.links.session_id)
            if latest_session.is_err:
                raise ValueError(
                    "Failed to inspect linked session before cancellation: "
                    f"{latest_session.error.message}"
                )
            latest_terminal = latest_session.is_ok and latest_session.value.status in {
                SessionStatus.COMPLETED,
                SessionStatus.FAILED,
                SessionStatus.CANCELLED,
            }
            if not latest_terminal:
                from ouroboros.orchestrator.execution_authority import (
                    collect_cancellation_acceptance_plan,
                )

                raw_root_indices = latest_session.value.progress.get(
                    ACCEPTANCE_ROOT_INDICES_PROGRESS_KEY
                )
                expected_root_indices = (
                    tuple(raw_root_indices) if isinstance(raw_root_indices, (list, tuple)) else None
                )
                acceptance_finalizations = await collect_cancellation_acceptance_plan(
                    session_id=snapshot.links.session_id,
                    execution_id=snapshot.links.execution_id or latest_session.value.execution_id,
                    event_store=self._event_store,
                    expected_root_indices=expected_root_indices,
                )
                mark_cancelled = repo.mark_cancelled
                mark_cancelled_kwargs: dict[str, Any] = {
                    "reason": "Background job cancelled",
                    "cancelled_by": "mcp_job_manager",
                }
                # Preserve compatibility with injected legacy repositories;
                # the production SessionRepository accepts the plan-bearing
                # terminal CAS above.
                if "acceptance_finalizations" in inspect.signature(mark_cancelled).parameters:
                    mark_cancelled_kwargs["acceptance_finalizations"] = acceptance_finalizations
                cancel_result = await mark_cancelled(
                    snapshot.links.session_id,
                    **mark_cancelled_kwargs,
                )
                if cancel_result.is_err:
                    raise ValueError(
                        f"Failed to mark linked session cancelled: {cancel_result.error.message}"
                    )
                if cancel_result.value is False:
                    logger.info(
                        "job_manager.cancel_job: linked session became terminal before cancellation",
                        extra={"job_id": job_id, "session_id": snapshot.links.session_id},
                    )
                elif snapshot.links.execution_id:
                    await self._event_store.append(
                        create_execution_terminal_event(
                            execution_id=snapshot.links.execution_id,
                            session_id=snapshot.links.session_id,
                            status="cancelled",
                            error_message="Background job cancelled",
                        )
                    )
        if (
            snapshot.links.session_id
            and not linked_session_started
            and not is_holder_alive(snapshot.links.session_id)
        ):
            await clear_cancellation(snapshot.links.session_id)

        return await self.get_snapshot(job_id)

    async def find_active_job_by_lineage(
        self,
        lineage_id: str,
        *,
        job_type: str | None = None,
        include_terminal: bool = False,
    ) -> JobSnapshot | None:
        """Return the most recently updated job for ``lineage_id``.

        Used by the auto pipeline RALPH_HANDOFF resume path to rediscover an
        already-running Ralph job when the auto state recorded a lineage_id
        but crashed (or returned to caller) before the job_id was persisted.
        Without this lookup, resuming an in-flight handoff would dispatch a
        second Ralph loop for the same lineage. By default, returns ``None``
        when no active match exists; terminal jobs are deliberately ignored for
        legacy callers. Set ``include_terminal=True`` for crash-gap recovery
        paths that must consume the already-finished job result instead of
        starting duplicate lineage work.
        """
        await self._ensure_initialized()
        candidates: list[JobSnapshot] = []
        candidate_job_ids = set(self._known_job_ids)
        offset = 0
        while True:
            created_events = await self._event_store.query_events(
                event_type="mcp.job.created",
                limit=100,
                offset=offset,
            )
            if not created_events:
                break
            for event in created_events:
                links = event.data.get("links") or {}
                if links.get("lineage_id") != lineage_id:
                    continue
                if job_type is not None and event.data.get("job_type") != job_type:
                    continue
                candidate_job_ids.add(event.aggregate_id)
            if len(created_events) < 100:
                break
            offset += 100

        for job_id in candidate_job_ids:
            try:
                snapshot = await self.get_snapshot(job_id)
            except ValueError:
                continue
            if snapshot.is_terminal and not include_terminal:
                continue
            if snapshot.links.lineage_id != lineage_id:
                continue
            if job_type is not None and snapshot.job_type != job_type:
                continue
            self._known_job_ids.add(job_id)
            candidates.append(snapshot)
        if not candidates:
            return None
        return max(candidates, key=lambda s: s.updated_at)

    async def find_active_job_by_session(
        self,
        session_id: str,
        *,
        job_type: str | None = None,
        include_terminal: bool = False,
    ) -> JobSnapshot | None:
        """Return the most recently updated job for ``session_id``.

        Mirrors :meth:`find_active_job_by_lineage` for tools whose durable
        checkpoint is keyed by session id. Returning an active match lets
        accept-boundary handlers reject duplicate starts before two workers
        race on the same session-scoped state file.
        """
        await self._ensure_initialized()
        candidates: list[JobSnapshot] = []
        candidate_job_ids = set(self._known_job_ids)
        offset = 0
        while True:
            created_events = await self._event_store.query_events(
                event_type="mcp.job.created",
                limit=100,
                offset=offset,
            )
            if not created_events:
                break
            for event in created_events:
                links = event.data.get("links") or {}
                if links.get("session_id") != session_id:
                    continue
                if job_type is not None and event.data.get("job_type") != job_type:
                    continue
                candidate_job_ids.add(event.aggregate_id)
            if len(created_events) < 100:
                break
            offset += 100

        for job_id in candidate_job_ids:
            try:
                snapshot = await self.get_snapshot(job_id)
            except ValueError:
                continue
            if snapshot.is_terminal and not include_terminal:
                continue
            if snapshot.links.session_id != session_id:
                continue
            if job_type is not None and snapshot.job_type != job_type:
                continue
            self._known_job_ids.add(job_id)
            candidates.append(snapshot)
        if not candidates:
            return None
        return max(candidates, key=lambda s: s.updated_at)

    def _persist_durable_cancel(self, job_id: str, *, reason: str) -> None:
        """Persist the job-scoped AgentProcess cancel marker before volatile cancel.

        The running AgentProcess normally writes this marker when it observes a
        cooperative cancel, but ``cancel_job`` is the user-facing accept point.
        Persisting here closes the crash window between ``CANCEL_REQUESTED`` and
        runner observation so a restarted job using ``mcp_job:{job_id}`` will
        still see the cancellation.
        """
        store = self._checkpoint_store or CheckpointStore()
        store.initialize()
        AgentProcessHandle.persist_cancel_signal(
            f"mcp_job:{job_id}",
            store=store,
            reason=reason,
            source_process_id=job_id,
        )

    def _drain_should_terminalize(self, snapshot: JobSnapshot) -> bool:
        """During drain, terminalize only when no live external holder owns the job.

        A linked runtime running in *another* live process (heartbeat holder)
        is the progress authority and will emit the terminal event itself —
        interrupting its job here would permanently terminalize still-active
        work. A holder owned by *this* (exiting) process is about to die with
        us, so its job must be terminalized now while the store is still open.
        """
        session_id = snapshot.links.session_id
        if session_id is None:
            return True
        if not is_holder_alive(session_id):
            return True
        return is_owned_by_current_process(session_id)

    async def drain(self, grace_seconds: float = _DRAIN_GRACE_SECONDS) -> int:
        """Terminalize in-process background jobs before the shared EventStore closes.

        Called by the serve shutdown path *before* ``server.shutdown()``.
        Without an explicit drain, job tasks are killed by ``asyncio.run``
        teardown after ``EventStore.close()``, so their terminal appends fail
        with ``PersistenceError`` and the rows stay RUNNING forever —
        manufacturing exactly the dead-owner zombies that
        :meth:`_reconcile_orphaned_job_snapshot` exists to clean up.

        Returns the number of jobs whose tasks finished within the grace.
        """
        self._draining = True
        live_job_ids = [
            job_id
            for job_id, task in self._tasks.items()
            if not task.done() and job_id not in self._drained_job_ids
        ]
        log.info(
            "mcp.job.drain_start",
            live_job_count=len(live_job_ids),
            grace_seconds=grace_seconds,
        )
        # Monitors are progress mirrors with no terminal authority — stop them
        # first so they cannot race the terminal events written below.
        for job_id, monitor in list(self._monitors.items()):
            if not monitor.done():
                monitor.cancel()
                monitor.add_done_callback(_consume_task_result)
            self._monitors.pop(job_id, None)
        if not live_job_ids:
            log.info("mcp.job.drain_complete", drained=0, skipped_external=0)
            return 0
        owned_job_ids: list[str] = []
        skipped_external = 0
        for job_id in live_job_ids:
            try:
                snapshot = await self.get_snapshot(job_id)
            except (PersistenceError, ValueError):
                owned_job_ids.append(job_id)
                continue
            if not snapshot.is_terminal and not self._drain_should_terminalize(snapshot):
                skipped_external += 1
                log.info(
                    "mcp.job.drain_skip_external_holder",
                    job_id=job_id,
                    session_id=snapshot.links.session_id,
                )
                continue
            owned_job_ids.append(job_id)
        live_job_ids = owned_job_ids
        if not live_job_ids:
            log.info(
                "mcp.job.drain_complete",
                drained=0,
                skipped_external=skipped_external,
            )
            return 0
        job_tasks = {
            self._tasks[job_id]
            for job_id in live_job_ids
            if job_id in self._tasks and not self._tasks[job_id].done()
        }
        drained = 0
        if job_tasks:
            done, pending = await asyncio.wait(job_tasks, timeout=grace_seconds)
            drained = len(done)
            for task in done:
                _consume_task_result(task)
            # Give short jobs a chance to finish cleanly before turning server
            # shutdown into an interruption. This keeps stdio client EOF from
            # cancelling work that could have terminalized durably within the
            # normal drain grace.
            for job_id in live_job_ids:
                task = self._tasks.get(job_id)
                if task is None or task.done() or task not in pending:
                    continue
                runner = self._runner_tasks.get(job_id)
                if runner is not None and not runner.done():
                    runner.cancel()
                else:
                    task.cancel()
            if pending:
                cancel_grace = min(grace_seconds, 1.0)
                cancel_done, pending = await asyncio.wait(pending, timeout=cancel_grace)
                drained += len(cancel_done)
                for task in cancel_done:
                    _consume_task_result(task)
            for task in pending:
                task.cancel()
                task.add_done_callback(_consume_task_result)
        # Jobs whose tasks did not unwind within the grace still get an
        # authoritative terminal row (idempotent event id) while the store is
        # open; the wedged task itself dies with the event loop.
        for job_id in live_job_ids:
            task = self._tasks.get(job_id)
            if task is None or task.done():
                continue
            try:
                snapshot = await self.get_snapshot(job_id)
                if snapshot.is_terminal or not self._drain_should_terminalize(snapshot):
                    continue
                log.info(
                    "mcp.job.drain_terminalize",
                    job_id=job_id,
                    session_id=snapshot.links.session_id,
                )
                await self._append_event(
                    "mcp.job.interrupted",
                    job_id,
                    _drain_interrupted_data(),
                    event_id=f"{_DRAIN_INTERRUPTED_EVENT_ID_PREFIX}{job_id}",
                )
            except (PersistenceError, ValueError):
                logger.warning(
                    "mcp.job.drain_terminalize_failed",
                    extra={"job_id": job_id},
                    exc_info=True,
                )
        drained = 0
        for job_id in live_job_ids:
            try:
                snapshot = await self.get_snapshot(job_id)
            except (PersistenceError, ValueError):
                continue
            if snapshot.is_terminal:
                drained += 1
                # The terminal event can become durable just before
                # ``_run_job`` removes its still-live task from ``_tasks``.
                # Remember that this invocation already counted the job so a
                # repeated drain in that scheduling window remains idempotent.
                self._drained_job_ids.add(job_id)
        log.info(
            "mcp.job.drain_complete",
            drained=drained,
            skipped_external=skipped_external,
        )
        return drained

    async def _maybe_cleanup_expired(self) -> None:
        """Throttled TTL sweep of the in-memory job registries.

        Piggybacks on the read path (``get_snapshot``) so the idle case costs
        two comparisons; the sweep itself replays every known job id, so it
        runs at most once per TTL window. Reentrancy-guarded because the
        sweep's own snapshot reads come back through ``get_snapshot``.
        """
        if self._draining or self._cleanup_running:
            return
        now = time.monotonic()
        if now - self._last_cleanup_monotonic < _JOB_TTL.total_seconds():
            return
        self._last_cleanup_monotonic = now
        self._cleanup_running = True
        try:
            await self.cleanup_expired_jobs()
        except Exception:
            logger.warning("mcp.job.ttl_cleanup_failed", exc_info=True)
        finally:
            self._cleanup_running = False

    async def cleanup_expired_jobs(self, ttl: timedelta | None = None) -> int:
        """Remove terminal jobs older than *ttl* from the in-memory registry.

        Returns the number of cleaned-up job IDs.
        """
        ttl = ttl if ttl is not None else _JOB_TTL
        now = datetime.now(UTC)
        expired: list[str] = []
        for job_id in list(self._known_job_ids):
            try:
                snapshot = await self.get_snapshot(job_id)
            except ValueError:
                expired.append(job_id)
                continue
            updated = snapshot.updated_at
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            if snapshot.is_terminal and updated < now - ttl:
                expired.append(job_id)
        for job_id in expired:
            self._known_job_ids.discard(job_id)
            self._live_snapshots.pop(job_id, None)
            self._fold_cache.pop(job_id, None)
            self._tasks.pop(job_id, None)
            self._runner_tasks.pop(job_id, None)
            self._monitors.pop(job_id, None)
            self._recovery_locks.pop(job_id, None)
            self._monitor_terminalized_jobs.discard(job_id)
            self._drained_job_ids.discard(job_id)
            self._started_job_ids.discard(job_id)
            self._reserved_job_ids.discard(job_id)
            self._forced_inline_allocations.discard(job_id)
            self._telemetry.forget(job_id)
        return len(expired)

    async def _append_event(
        self,
        event_type: str,
        job_id: str,
        data: dict[str, Any],
        *,
        event_id: str | None = None,
    ) -> bool:
        """Persist one job event and observe its durable terminal boundary."""
        if event_type in _TERMINAL_JOB_EVENTS:
            status = data.get("status")
            if not isinstance(status, str):
                status = event_type.removeprefix("mcp.job.")
            data = _enrich_terminal_data({**data, "status": status})
            if event_type == "mcp.job.cancelled":
                from ouroboros.mcp.tools.run_ac_tally import derive_cancelled_job_ac_tally

                tally = await derive_cancelled_job_ac_tally(self._event_store, job_id)
                data["result_meta"].update(tally)
        await self._ensure_initialized()
        cursor = await self._event_store.append_job_event_if_active(
            BaseEvent(
                id=event_id or str(uuid4()),
                type=event_type,
                aggregate_type="job",
                aggregate_id=job_id,
                data={**data, "timestamp": datetime.now(UTC).isoformat()},
            )
        )
        if cursor is None:
            return False
        self._merge_live_snapshot(job_id, data, cursor=cursor)
        self._telemetry.observe(event_type, job_id, data)
        return True
