"""Exercise the packaged interview through the configured Vibe worker."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from ouroboros.cli.commands.setup_runtime_only import setup_vibe
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler
from ouroboros.mcp.types import MCPToolResult
from ouroboros.orchestrator.adapter import RuntimeHandle
from ouroboros.orchestrator.interview_session import (
    INTERVIEW_CALIBRATION_METADATA_KEY,
    INTERVIEW_SESSION_METADATA_KEY,
)
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.runtime_message_projection import project_runtime_message
from ouroboros.orchestrator.session import SessionRepository
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime
from ouroboros.orchestrator.workflow_state import WorkflowStateTracker
from ouroboros.persistence.event_store import EventStore


@pytest.fixture
async def vibe_worker(tmp_path, monkeypatch):
    """Stand in only for the version probe and the worker process."""
    # The direct handler otherwise shares the directory captured at import time.
    monkeypatch.setattr("ouroboros.mcp.tools.authoring_handlers._DATA_DIR", tmp_path)
    cli = tmp_path / "vibe"
    cli.touch(mode=0o700)
    setup_vibe(str(cli), llm_backend="deferred", non_interactive=True)

    def version(command, **kwargs):
        assert command == [str(cli), "--version"]
        return subprocess.CompletedProcess(command, 0, stdout="vibe 3.2.10", stderr="")

    monkeypatch.setattr(subprocess, "run", version)
    spawn = AsyncMock(return_value=_worker(0))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return cli, spawn, spawn.return_value.stdin


def _worker(code):
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        b'{"type":"message","sessionId":"worker","role":"assistant","content":[{"type":"text","text":"worker"}]}\n'
    )
    stdout.feed_eof()
    stdin = Mock(spec=asyncio.StreamWriter)
    return Mock(
        stdin=stdin,
        stdout=stdout,
        stderr=None,
        pid=None,
        returncode=code,
        wait=AsyncMock(return_value=code),
    )


@pytest.fixture(params=["direct", "factory"])
def vibe(request, vibe_worker, tmp_path):
    cli, spawn, _ = vibe_worker
    options = {
        "cwd": tmp_path,
        "cli_path": cli,
        "permission_mode": "default",
        "llm_backend": "deferred",
    }
    runtime = (
        VibeCliRuntime(**options)
        if request.param == "direct"
        else create_agent_runtime(backend="vibe", **options)
    )
    return runtime, spawn


@pytest.mark.parametrize("direct", [True, False], ids=["direct", "factory"])
async def test_deferred_interview_stays_local(vibe_worker, tmp_path, direct):
    cli, spawn, _ = vibe_worker
    if direct:
        runtime = VibeCliRuntime(cwd=tmp_path, cli_path=cli, llm_backend="deferred")
    else:
        runtime = create_agent_runtime(cwd=tmp_path)
    assert runtime.runtime_backend == "vibe_cli"
    assert runtime.llm_backend == "deferred"

    messages = [m async for m in runtime.execute_task('ooo interview "Build a todo app"')]
    spawn.assert_not_called()
    assert messages[0].tool_name == "ouroboros_interview"
    assert messages[0].data["tool_input"]["initial_context"] == "Build a todo app"
    result = messages[-1]
    assert result.is_final and result.is_error
    assert "separate completion provider" in result.content and "llm.backend" in result.content
    session = result.data["session_id"]
    assert result.resume_handle is not None
    assert result.resume_handle.metadata[INTERVIEW_SESSION_METADATA_KEY] == session
    assert result.data["recoverable"] is True
    if not direct:
        path = Path.home() / ".ouroboros/data" / f"interview_{session}.json"
        assert json.loads(path.read_text(encoding="utf-8"))["initial_context"] == "Build a todo app"

    retry = [
        m async for m in runtime.execute_task("ooo interview", resume_handle=result.resume_handle)
    ]
    spawn.assert_not_called()
    assert retry[0].data["tool_input"]["session_id"] == session
    assert retry[-1].is_error and "llm.backend" in retry[-1].content


async def test_deferred_execution_still_runs(vibe_worker, tmp_path):
    cli, spawn, stdin = vibe_worker
    runtime = create_agent_runtime(cwd=tmp_path)
    result = await runtime.execute_task_to_result("Build a todo app")
    spawn.assert_awaited_once()
    assert spawn.await_args.args[0] == str(cli)
    stdin.write.assert_called_once_with(b"Build a todo app")
    assert result.is_ok and result.value.final_message == "worker"


@pytest.mark.parametrize("code", [0, 3])
async def test_worker_exit_is_not_an_interview_tool_result(vibe, code):
    runtime, spawn = vibe
    spawn.return_value = _worker(code)
    first = [m async for m in runtime.execute_task("work")]
    old = first[-1].resume_handle
    before = await old.observe()
    assert before["returncode"] == code
    assert old.lifecycle_state == ("failed" if code else "completed")

    call, error = [
        m async for m in runtime.execute_task("ooo interview Build a CLI", resume_handle=old)
    ]
    spawn.assert_awaited_once()
    assert call.tool_name == "ouroboros_interview"
    assert error.is_error and error.data["recoverable"] and "llm.backend" in error.content
    assert await old.observe() == before
    assert INTERVIEW_SESSION_METADATA_KEY not in old.metadata
    tracker = WorkflowStateTracker(acceptance_criteria=[])
    tracker.process_runtime_message(call)
    assert tracker.state.last_update["runtime_signal"] == "tool_called"
    assert tracker.state.tool_calls_count == 1
    assert project_runtime_message(call).runtime_status == "running"
    assert not call.resume_handle.is_terminal and not call.resume_handle.can_terminate
    assert await call.resume_handle.observe() == call.resume_handle.snapshot()
    final = project_runtime_message(error)
    assert final.runtime_signal == "session_failed"
    assert final.runtime_metadata["runtime_event_type"] == "run.failed"
    assert final.runtime_metadata["runtime"]["metadata"]["runtime_event_type"] == "run.failed"
    assert await error.resume_handle.observe() == error.resume_handle.snapshot()


async def test_local_failure_keeps_both_resume_ids_and_worker_policy(vibe):
    runtime, spawn = vibe
    spawn.side_effect = [_worker(0), _worker(0)]
    old = (await runtime.execute_task_to_result("work")).value.resume_handle
    _, error = [
        m async for m in runtime.execute_task("ooo interview Build a CLI", resume_handle=old)
    ]
    session = error.data["session_id"]
    handle = error.resume_handle
    observed = await handle.observe()
    assert (observed["lifecycle_state"], observed.get("returncode")) == ("failed", None)
    assert handle.metadata == {
        **old.metadata,
        "runtime_event_type": "run.failed",
        INTERVIEW_SESSION_METADATA_KEY: session,
    }
    assert handle.approval_mode == old.approval_mode == "default"
    restored = RuntimeHandle.from_dict(handle.to_session_state_dict())
    call, retry = [m async for m in runtime.execute_task("ooo interview", resume_handle=restored)]
    assert call.data["tool_input"]["session_id"] == session
    assert "initial_context" not in call.data["tool_input"]
    assert retry.is_error and "llm.backend" in retry.content
    spawn.assert_awaited_once()
    resumed = await runtime.execute_task_to_result("continue", resume_handle=retry.resume_handle)
    assert resumed.is_ok and resumed.value.session_id == "worker"
    args = spawn.await_args.args
    assert "--resume=worker" in args and args[args.index("--approval-policy") + 1] == "ask"
    assert old.runtime_event_type == "run.completed" and handle.runtime_event_type == "run.failed"


async def test_local_calibration_does_not_inherit_worker_failure(vibe):
    runtime, spawn = vibe
    spawn.return_value = _worker(3)
    old = [m async for m in runtime.execute_task("work")][-1].resume_handle
    call, result = [
        m async for m in runtime.execute_task("ooo idk Explain retries", resume_handle=old)
    ]
    spawn.assert_awaited_once()
    assert result.is_final and not result.is_error
    assert project_runtime_message(result).runtime_signal == "session_completed"
    handle = result.resume_handle
    assert handle.lifecycle_state == "completed"
    assert "returncode" not in await handle.observe()
    assert project_runtime_message(call).is_tool_call
    assert (
        handle.metadata[INTERVIEW_CALIBRATION_METADATA_KEY] == result.data["interview_calibration"]
    )
    assert INTERVIEW_CALIBRATION_METADATA_KEY not in handle.to_session_state_dict()["metadata"]
    assert old.lifecycle_state == "failed" and (await old.observe())["returncode"] == 3


@pytest.mark.parametrize("backend", ["codex", "gemini", "litellm"])
@pytest.mark.parametrize("code", [0, 3])
@pytest.mark.parametrize("outcome", ["calibration", "failure", "fallback"])
async def test_explicit_provider_interview_after_worker(
    vibe_worker, tmp_path, monkeypatch, backend, code, outcome
):
    if backend == "litellm":
        pytest.importorskip("litellm")
    cli, spawn, _ = vibe_worker
    runtime = create_agent_runtime(
        backend="vibe", cwd=tmp_path, cli_path=cli, llm_backend=backend, permission_mode="default"
    )
    spawn.side_effect = [_worker(code), _worker(0)]
    old = [m async for m in runtime.execute_task("work")][-1].resume_handle
    before = await old.observe()
    assert before["returncode"] == code
    prompt = "ooo idk Explain retries"
    if outcome != "calibration":
        prompt = "ooo interview Build a CLI"
        failure = MCPToolResult(is_error=True, meta={"recoverable": outcome == "fallback"})
        monkeypatch.setattr(InterviewHandler, "handle", AsyncMock(return_value=Result.ok(failure)))
    messages = [m async for m in runtime.execute_task(prompt, resume_handle=old)]
    assert await old.observe() == before
    if outcome != "fallback":
        spawn.assert_awaited_once()
        call, final = messages
        assert project_runtime_message(call).is_tool_call
        assert not call.resume_handle.can_terminate
        handle = final.resume_handle
        assert handle.lifecycle_state == ("failed" if outcome == "failure" else "completed")
        assert await handle.observe() == handle.snapshot()
        messages = [m async for m in runtime.execute_task("continue", resume_handle=handle)]
    assert spawn.await_count == 2
    args = spawn.await_args.args
    assert "--resume=worker" in args and args[args.index("--approval-policy") + 1] == "ask"
    assert messages[-1].content == "worker" and not messages[-1].is_error


async def test_local_status_after_failed_worker(vibe):
    runtime, spawn = vibe
    store = EventStore()
    await store.initialize()
    try:
        session = (await SessionRepository(store).create_session("exec_one", "seed_one")).unwrap()
    finally:
        await store.close()
    spawn.return_value = _worker(3)
    old = [m async for m in runtime.execute_task("work")][-1].resume_handle
    task = (
        await runtime.execute_task_to_result(f"ooo status {session.session_id}", resume_handle=old)
    ).unwrap()
    call, final = task.messages
    assert project_runtime_message(call).is_tool_call
    assert final.data["seed_id"] == session.seed_id
    assert final.resume_handle.lifecycle_state == "completed"
    assert await final.resume_handle.observe() == final.resume_handle.snapshot()
    assert old.lifecycle_state == "failed" and (await old.observe())["returncode"] == 3
    spawn.assert_awaited_once()


async def test_local_turn_after_exit_without_native_id(vibe):
    runtime, spawn = vibe
    handle = (
        (await runtime.execute_task_to_result("ooo idk Explain retries")).unwrap().resume_handle
    )
    worker = _worker(3)
    worker.stdout = asyncio.StreamReader()
    worker.stdout.feed_eof()
    spawn.return_value = worker
    old = [m async for m in runtime.execute_task("work", resume_handle=handle)][-1].resume_handle
    assert old.native_session_id is None
    task = (
        await runtime.execute_task_to_result("ooo idk Explain queues", resume_handle=old)
    ).unwrap()
    assert project_runtime_message(task.messages[0]).is_tool_call
    assert task.resume_handle.lifecycle_state == "completed"
    assert "returncode" not in await task.resume_handle.observe()
    assert (await old.observe())["returncode"] == 3
    spawn.assert_awaited_once()


@pytest.mark.parametrize("backend", ["gemini", "codex"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("shape", ["full", "final", "bare_retry", "bare", "partial", "replacement"])
async def test_saved_question_failure_and_retry_stay_local(
    vibe_worker, tmp_path, monkeypatch, backend, prior, shape
):
    from tests.unit.mcp.tools.test_interview_persists_session_on_failure import _FakeInterviewEngine

    cli, spawn, _ = vibe_worker
    runtime = create_agent_runtime(
        backend="vibe", cwd=tmp_path, cli_path=cli, llm_backend=backend, permission_mode="default"
    )
    if shape != "full":
        dispatch = runtime._skill_dispatcher

        async def final_only(request, handle):
            final = (await dispatch(request, handle))[-1]
            if shape == "bare" or (shape == "bare_retry" and not request.first_argument):
                final = replace(final, resume_handle=None)
            elif not request.first_argument and shape in {"partial", "replacement"}:
                original = final.resume_handle
                metadata = dict(original.metadata)
                metadata.pop(INTERVIEW_SESSION_METADATA_KEY)
                if shape == "replacement":
                    metadata[INTERVIEW_SESSION_METADATA_KEY] = "replacement"
                final = replace(final, resume_handle=replace(original, metadata=metadata))
            return (final,)

        runtime._skill_dispatcher = final_only
    handler = InterviewHandler(
        interview_engine=_FakeInterviewEngine(state_dir=tmp_path),
        agent_runtime_backend=None,
        opencode_mode=None,
        data_dir=tmp_path,
    )
    monkeypatch.setattr(InterviewHandler, "handle", handler.handle)
    spawn.side_effect = [_worker(0), _worker(0)]
    old = (await runtime.execute_task_to_result("work")).unwrap().resume_handle if prior else None
    before = await old.observe() if old else None
    spawn.reset_mock()

    *_, first = [
        m async for m in runtime.execute_task("ooo interview Build a CLI", resume_handle=old)
    ]
    assert first.is_error and first.data["recoverable"]
    session = first.data["session_id"]
    assert (tmp_path / f"interview_{session}.json").exists()
    restored = RuntimeHandle.from_dict(first.resume_handle.to_session_state_dict())
    *calls, retry = [m async for m in runtime.execute_task("ooo interview", resume_handle=restored)]
    if shape != "full":
        assert not calls
    else:
        assert calls[0].data["tool_input"]["session_id"] == session
        assert "initial_context" not in calls[0].data["tool_input"]
    assert retry.is_error and "Question generation timed out" in retry.content
    expected = "replacement" if shape == "replacement" else session
    assert retry.resume_handle.metadata[INTERVIEW_SESSION_METADATA_KEY] == expected
    assert project_runtime_message(retry).runtime_signal == "session_failed"
    spawn.assert_not_awaited()
    if old:
        assert await old.observe() == before
        resumed = await runtime.execute_task_to_result(
            "continue", resume_handle=retry.resume_handle
        )
        assert resumed.unwrap().session_id == "worker"
        args = spawn.await_args.args
        assert "--resume=worker" in args and args[args.index("--approval-policy") + 1] == "ask"
