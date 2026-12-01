"""Concurrency regressions and bounded local stress measurements for MCP jobs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
import tracemalloc

import pytest

from ouroboros.events.base import BaseEvent
from ouroboros.mcp.job_manager import JobManager, JobStatus
from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult
from ouroboros.persistence.event_store import EventStore


def _event_store(tmp_path: Path) -> EventStore:
    return EventStore(f"sqlite+aiosqlite:///{tmp_path / 'events.db'}")


async def _wait_for_terminal(manager: JobManager, job_id: str) -> tuple[float, str]:
    started = time.perf_counter()
    while True:
        snapshot = await manager.get_snapshot(job_id)
        if snapshot.is_terminal:
            return time.perf_counter() - started, snapshot.status.value
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_concurrent_start_calls_initialize_event_store_once(tmp_path: Path) -> None:
    """Concurrent MCP starts share one initialization boundary."""
    store = _event_store(tmp_path)
    manager = JobManager(store)
    initialize_calls = 0
    original_initialize = store.initialize

    async def counted_initialize() -> None:
        nonlocal initialize_calls
        initialize_calls += 1
        await asyncio.sleep(0)
        await original_initialize()

    store.initialize = counted_initialize  # type: ignore[method-assign]

    async def runner() -> MCPToolResult:
        return MCPToolResult(
            content=(MCPContentItem(type=ContentType.TEXT, text="ok"),),
        )

    try:
        started = await asyncio.gather(
            *(
                manager.start_job(
                    job_type="concurrency",
                    initial_message="queued",
                    runner=runner(),
                )
                for _ in range(16)
            )
        )
        assert len({snapshot.job_id for snapshot in started}) == 16
        assert initialize_calls == 1
        await manager.drain(0)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_progress_failure_retry_yields_to_concurrent_cancellation(tmp_path: Path) -> None:
    """A cancel request observed during retry prevents a stale FAILED event."""
    store = _event_store(tmp_path)
    manager = JobManager(store)
    job_id = "job_progress_cancel_race"
    await store.initialize()
    await store.append(
        BaseEvent(
            type="mcp.job.created",
            aggregate_type="job",
            aggregate_id=job_id,
            data={"job_type": "stress", "status": JobStatus.RUNNING.value},
        )
    )
    original_append = manager._append_event
    attempts = 0

    async def fail_once_then_cancel(
        event_type: str,
        aggregate_id: str,
        data: dict[str, object],
        *,
        event_id: str | None = None,
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await original_append(
                "mcp.job.updated",
                aggregate_id,
                {"status": JobStatus.CANCEL_REQUESTED.value, "message": "Cancellation requested"},
            )
            raise RuntimeError("transient append failure")
        raise AssertionError("stale progress failure retry crossed cancellation boundary")

    manager._append_event = fail_once_then_cancel  # type: ignore[method-assign]
    try:
        persisted = await manager._append_progress_accounting_failed_event(
            job_id,
            "progress accounting stalled",
            event_id="mcp-job-progress-accounting-failed-job_progress_cancel_race",
        )
        assert persisted is False
        assert attempts == 1
        assert (await manager.get_snapshot(job_id)).status is JobStatus.CANCEL_REQUESTED
        events, _ = await store.get_events_after("job", job_id, last_row_id=0)
        assert [event.type for event in events] == ["mcp.job.created", "mcp.job.updated"]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_terminal_append_cannot_cross_durable_cancellation_boundary(tmp_path: Path) -> None:
    """A stale worker append loses atomically after another manager requests cancel."""
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'events.db'}"
    owner_store = EventStore(database_url)
    controller_store = EventStore(database_url)
    owner = JobManager(owner_store)
    controller = JobManager(controller_store)
    job_id = "job_terminal_cancel_boundary"
    try:
        await owner_store.initialize()
        await controller_store.initialize()
        await owner_store.append(
            BaseEvent(
                type="mcp.job.created",
                aggregate_type="job",
                aggregate_id=job_id,
                data={"job_type": "stress", "status": JobStatus.QUEUED.value},
            )
        )
        await owner.update_status(job_id, JobStatus.RUNNING, "working")
        await controller.update_status(job_id, JobStatus.CANCEL_REQUESTED, "cancel requested")

        appended = await owner._append_execution_completed_event(
            job_id,
            "stale completion",
            check_current=False,
        )

        assert appended is False
        cancelled = await owner._append_event(
            "mcp.job.cancelled",
            job_id,
            {"status": JobStatus.CANCELLED.value, "message": "Job cancelled"},
        )
        assert cancelled is True
        snapshot = await owner.get_snapshot(job_id)
        assert snapshot.status is JobStatus.CANCELLED
        events, _ = await owner_store.get_events_after("job", job_id, last_row_id=0)
        assert [event.type for event in events] == [
            "mcp.job.created",
            "mcp.job.updated",
            "mcp.job.updated",
            "mcp.job.cancelled",
        ]
    finally:
        await owner_store.close()
        await controller_store.close()


@pytest.mark.performance
@pytest.mark.asyncio
async def test_high_concurrency_job_stress_has_tail_and_memory_ceiling(
    tmp_path: Path,
) -> None:
    """A 32-job burst keeps terminal tail latency and traced memory bounded."""
    store = _event_store(tmp_path)
    manager = JobManager(store)
    initialize_calls = 0
    original_initialize = store.initialize

    async def counted_initialize() -> None:
        nonlocal initialize_calls
        initialize_calls += 1
        await asyncio.sleep(0)
        await original_initialize()

    store.initialize = counted_initialize  # type: ignore[method-assign]
    job_count = 32
    tracemalloc.start()
    burst_started = time.perf_counter()

    async def launch(index: int) -> tuple[float, float, str]:
        started = time.perf_counter()

        async def runner() -> MCPToolResult:
            await asyncio.sleep(0)
            return MCPToolResult(
                content=(MCPContentItem(type=ContentType.TEXT, text=f"job-{index}"),),
            )

        snapshot = await manager.start_job(
            job_type="stress",
            initial_message=f"queued {index}",
            runner=runner(),
        )
        accepted = time.perf_counter() - started
        terminal, status = await _wait_for_terminal(manager, snapshot.job_id)
        return accepted, accepted + terminal, status

    try:
        samples = await asyncio.wait_for(
            asyncio.gather(*(launch(index) for index in range(job_count))),
            timeout=60,
        )
        _, peak_bytes = tracemalloc.get_traced_memory()
        accepted = sorted(sample[0] for sample in samples)
        terminal = sorted(sample[1] for sample in samples)
        p95_index = max(0, int(job_count * 0.95) - 1)
        p99_index = max(0, int(job_count * 0.99) - 1)
        metrics = {
            "jobs": job_count,
            "initialization_calls": initialize_calls,
            "burst_seconds": round(time.perf_counter() - burst_started, 3),
            "accept_p95_seconds": round(accepted[p95_index], 3),
            "terminal_p95_seconds": round(terminal[p95_index], 3),
            "terminal_p99_seconds": round(terminal[p99_index], 3),
            "peak_traced_mib": round(peak_bytes / 1024 / 1024, 3),
        }
        print(json.dumps(metrics, sort_keys=True))
        assert initialize_calls == 1
        assert {sample[2] for sample in samples} == {"completed"}
        assert terminal[p95_index] < 45
        assert terminal[p99_index] < 60
        assert peak_bytes < 64 * 1024 * 1024
    finally:
        tracemalloc.stop()
        await manager.drain(0)
        await store.close()


def test_windows_worker_evidence_runs_after_previous_check_failure() -> None:
    """The JUnit-producing worker step must run after an earlier CI failure."""
    workflow = (
        Path(__file__).resolve().parents[3] / ".github" / "workflows" / "test.yml"
    ).read_text(encoding="utf-8")
    step = workflow.split("      - name: Run targeted Windows detached worker regressions", 1)[1]
    step = step.split("      - name: Report detached worker verification scope", 1)[0]
    assert "if: ${{ always() && !cancelled() }}" in step
    assert "--junitxml $junit" in step
    report = workflow.split("      - name: Report detached worker verification scope", 1)[1]
    report = report.split("      - name: Upload detached worker regression evidence", 1)[0]
    assert "failed > 0 or skipped > 0" in report
