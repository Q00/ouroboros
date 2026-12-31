"""Read the same failed-workflow evidence through the CLI and MCP status surfaces."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from ouroboros.cli.commands.status import app
from ouroboros.cli.formatters import console
from ouroboros.events.base import BaseEvent
from ouroboros.mcp.tools.query_handlers import SessionStatusHandler
from ouroboros.mcp.types import MCPToolResult
from ouroboros.orchestrator.execution_runtime_scope import (
    ExecutionNodeIdentity,
    build_ac_runtime_identity,
)
from ouroboros.orchestrator.session import SessionRepository
from ouroboros.persistence.event_store import EventStore, sqlite_database_url

_SESSION = "session-main"
_EXECUTION = "exec-main"


async def _record_attempts(store: EventStore, index: int) -> None:
    node = ExecutionNodeIdentity.root(execution_context_id=_EXECUTION, ac_index=index)
    # The first attempt describes a different problem. Only the last one counts.
    for attempt, (backend, error) in enumerate(
        (
            ("codex_cli", "Selected model is at capacity. Please try a different model."),
            ("claude_mcp", "You've hit your weekly limit · resets Dec 4 · out of usage credits"),
        )
    ):
        worker = build_ac_runtime_identity(
            index, execution_context_id=_EXECUTION, node_identity=node, retry_attempt=attempt
        )
        await store.append(
            BaseEvent(
                type="execution.session.failed",
                aggregate_type="execution",
                aggregate_id=worker.session_scope_id,
                data={
                    **worker.to_metadata(),
                    "orchestrator_session_id": _SESSION,
                    "session_id": worker.session_attempt_id,
                    "runtime_backend": backend,
                    "acceptance_criterion": "Read /private/task.txt",
                    "success": False,
                    "error": error,
                },
            )
        )
    await store.append(
        BaseEvent(
            type="execution.ac.recovery_exhausted",
            aggregate_type="execution",
            aggregate_id=_EXECUTION,
            data={
                "session_id": _SESSION,
                "execution_id": _EXECUTION,
                "root_ac_index": index,
                "retry_attempt": 1,
                "configured_retry_attempts": 2,
                "retry_termination_reason": "routes_exhausted",
                "last_failure_class": "BLOCKED",
                "human_handoff_required": True,
                "success": False,
            },
        )
    )


async def _record_run(store: EventStore, status: str) -> None:
    repo = SessionRepository(store)
    assert (await repo.create_session(_EXECUTION, "seed-main", session_id=_SESSION)).is_ok
    for index in (7, 5, 6):
        await _record_attempts(store, index)
    if status == "failed":
        assert (
            await repo.mark_failed(_SESSION, "Partial failure: 0 failed, 3 blocked, 0 invalid")
        ).value
    elif status == "completed":
        assert (await repo.mark_completed(_SESSION)).value
    elif status == "paused":
        assert (await repo.mark_paused(_SESSION, "Waiting for input")).value
    await store.append(
        BaseEvent(
            type="execution.started" if status == "running" else "execution.terminal",
            aggregate_type="execution",
            aggregate_id=_EXECUTION,
            data={"session_id": _SESSION, "execution_id": _EXECUTION, "status": status},
        )
    )


async def _query_status(path: Path, status: str, *, fail_related: bool = False) -> MCPToolResult:
    store = EventStore(sqlite_database_url(path))
    await store.initialize()
    try:
        await _record_run(store, status)
        if fail_related:
            store.query_session_related_events = AsyncMock(
                side_effect=OSError("cannot read /private/history")
            )
        response = await SessionStatusHandler(event_store=store).handle({"session_id": _SESSION})
        assert response.is_ok
        return response.value
    finally:
        await store.close()


@pytest.mark.parametrize("status", ["failed", "running", "completed", "paused"])
def test_status_guidance_is_scoped_to_failed_runs(tmp_path: Path, monkeypatch, status: str) -> None:
    path = tmp_path / "status.db"
    response = asyncio.run(_query_status(path, status))
    text = response.text_content
    assert f"Status: {status}" in text.splitlines()
    assert f"Terminal: {status in ('failed', 'completed')}" in text.splitlines()

    monkeypatch.setattr("ouroboros.cli.commands.status._configured_event_store_path", lambda: path)
    monkeypatch.setattr(console, "_width", 240)
    cli = CliRunner().invoke(app, ["execution", _EXECUTION])
    assert cli.exit_code == 0, cli.output
    for output in (text, cli.output):
        assert "resets Dec 4" not in output
        assert "/private/task.txt" not in output
        assert "capacity" not in output
        if status == "failed":
            assert "Tasks 6, 7, 8" in output
            assert "weekly limit" in output.lower()
        else:
            assert "Tasks 6, 7, 8" not in output
            assert "weekly limit" not in output.lower()
    if status == "failed":
        guidance = response.meta["recovery_guidance"]
        assert guidance and guidance in text
    else:
        assert "recovery_guidance" not in response.meta


async def test_failed_status_survives_unavailable_worker_events(tmp_path: Path) -> None:
    response = await _query_status(tmp_path / "failed.db", "failed", fail_related=True)
    assert "Status: failed" in response.text_content.splitlines()
    assert "Terminal: True" in response.text_content.splitlines()
    assert "/private/history" not in response.text_content
