"""Exercise the packaged interview through the configured Vibe worker."""

import asyncio
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from ouroboros.cli.commands.setup_runtime_only import setup_vibe
from ouroboros.orchestrator.interview_session import INTERVIEW_SESSION_METADATA_KEY
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime


@pytest.fixture
async def vibe_worker(tmp_path, monkeypatch):
    """Stand in only for the version probe and the worker process."""
    cli = tmp_path / "vibe"
    cli.touch(mode=0o700)
    setup_vibe(str(cli), llm_backend="deferred", non_interactive=True)

    def version(command, **kwargs):
        assert command == [str(cli), "--version"]
        return subprocess.CompletedProcess(command, 0, stdout="vibe 3.2.10", stderr="")

    monkeypatch.setattr(subprocess, "run", version)
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        b'{"type":"message","role":"assistant","content":[{"type":"text","text":"worker"}]}\n'
    )
    stdout.feed_eof()
    stdin = Mock(spec=asyncio.StreamWriter)
    process = Mock(stdin=stdin, stdout=stdout, stderr=None, pid=None, returncode=0)
    process.wait = AsyncMock(return_value=0)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    return cli, spawn, stdin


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
