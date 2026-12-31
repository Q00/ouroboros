"""A Vibe leader's exit code and its process tree's termination are separate facts."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from ouroboros.orchestrator.runtime_message_projection import project_runtime_message
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal fixture")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json, os, signal, sys

if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)

mode, code = sys.stdin.read().split()

def emit(**event):
    os.write(1, (json.dumps(dict(sessionId="demo", **event)) + "\\n").encode())

def finish(*_):
    if mode != "silent":
        emit(type="message", role="assistant", content=[dict(type="text", text="answer")])
    sys.exit(int(code))

signal.signal(signal.SIGTERM, finish)
signal.alarm(15)
emit(type="effect", toolCallId="read-1", detail=dict(toolName="file_system.read_file"),
     state=dict(status="completed", outputText="tool output"))
if mode == "natural":
    finish()
signal.pause()
""")
    exe.chmod(0o700)
    worker = VibeCliRuntime(cli_path=exe, cwd=tmp_path)
    # This fixture never forks. Keep host process scans out of the test.
    monkeypatch.setattr(worker, "_use_process_group", False)
    return worker


async def _stop_leader(process, code):
    assert process.returncode is None
    process.terminate()
    assert await asyncio.wait_for(process.wait(), timeout=5) == code


@pytest.mark.parametrize("code", [0, 3])
@pytest.mark.parametrize("mode", ["answer", "silent"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_unconfirmed_tree_survives_vibe_exit(runtime, monkeypatch, code, mode, cancel):
    exited = asyncio.Event()

    async def stop(process):
        await _stop_leader(process, code)
        if cancel:
            exited.set()
            await asyncio.Event().wait()
        return False  # The leader was reaped, but tree termination was not confirmed.

    monkeypatch.setattr(runtime, "_terminate_process", stop)
    stream = runtime.execute_task(f"{mode} {code}")
    tool = await anext(stream)
    live = tool.resume_handle
    if cancel:
        stop_task = asyncio.create_task(live.terminate())
        await asyncio.wait_for(exited.wait(), timeout=5)
        stop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop_task
    else:
        assert await live.terminate() is False
    assert (await live.observe())["lifecycle_state"] == "termination_unconfirmed"
    assert await live.terminate() is False

    messages = [tool, *[message async for message in stream]]
    if mode == "answer":
        assert messages[-2].content == "answer"
    (result,) = [message for message in messages if message.is_final]
    assert result.is_error and result.data["error_type"] == "VibeCliError"
    assert result.data["termination_confirmed"] is False
    assert result.data["returncode"] == code
    assert result.data["session_id"] == "demo"
    assert "termination was not confirmed" in result.content
    assert result.resume_handle.is_terminal
    assert result.resume_handle.runtime_event_type == "run.failed"
    projected = project_runtime_message(result)
    assert projected.runtime_signal == "session_failed"
    assert projected.runtime_status == "failed"
    assert projected.runtime_metadata["runtime_event_type"] == "run.failed"
    for message in messages:
        observed = await message.resume_handle.observe()
        assert observed["lifecycle_state"] == "termination_unconfirmed"
        assert observed["runtime_event_type"] == "run.failed"
        assert observed["returncode"] == code
        assert observed.get("terminated") is not True
        assert observed["can_terminate"] is False


async def test_stop_after_natural_exit_does_not_spoil_pending_answer(runtime, monkeypatch):
    launch = asyncio.create_subprocess_exec
    child = None

    async def capture(*args, **kwargs):
        nonlocal child
        child = await launch(*args, **kwargs)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    stop = AsyncMock()
    monkeypatch.setattr(runtime, "_terminate_process", stop)
    stream = runtime.execute_task("natural 0")
    tool = await anext(stream)
    assert await asyncio.wait_for(child.wait(), timeout=5) == 0
    assert await tool.resume_handle.terminate() is False
    stop.assert_not_awaited()
    _, _, result = [message async for message in stream]
    assert not result.is_error and result.content == "answer"
    assert "termination_confirmed" not in result.data
    assert project_runtime_message(result).runtime_signal == "session_completed"
    assert (await tool.resume_handle.observe())["lifecycle_state"] == "completed"


async def test_retry_can_confirm_stop_while_vibe_is_live(runtime, monkeypatch):
    stream = runtime.execute_task("answer 0")
    live = (await anext(stream)).resume_handle
    monkeypatch.setattr(runtime, "_terminate_process", AsyncMock(return_value=False))
    assert await live.terminate() is False
    assert (await live.observe())["can_terminate"]

    async def confirm(process):
        await _stop_leader(process, 0)
        return True

    monkeypatch.setattr(runtime, "_terminate_process", confirm)
    assert await live.terminate() is True
    assert await live.terminate() is False
    _, _, result = [message async for message in stream]
    assert result.is_error and result.data["termination_confirmed"] is True
    assert result.resume_handle.runtime_event_type == "session.terminated"
    assert (await live.observe())["lifecycle_state"] == "terminated"


@pytest.mark.parametrize("confirmed", [False, True])
async def test_vibe_exit_waits_for_pending_tree_check(runtime, monkeypatch, confirmed):
    exited = asyncio.Event()
    drained = asyncio.Event()

    async def stop(process):
        await _stop_leader(process, 0)
        wait = process.wait

        async def wait_after_stdout():
            drained.set()
            return await wait()

        # Release the tree check only when the stream reaches its own wait().
        monkeypatch.setattr(process, "wait", wait_after_stdout)
        exited.set()
        await drained.wait()
        return confirmed

    monkeypatch.setattr(runtime, "_terminate_process", stop)
    stream = runtime.execute_task("answer 0")
    live = (await anext(stream)).resume_handle
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        receipt = tasks.create_task(live.terminate())
        await exited.wait()
        # Cancelling a queued stop must leave the lock owner's decision pending.
        queued = tasks.create_task(live.terminate())
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        output = await anext(stream)
        assert (await output.resume_handle.observe())["lifecycle_state"] == "terminating"
        answer, result = [message async for message in stream]
    assert receipt.result() is confirmed
    assert answer.content == "answer"
    assert result.is_error and result.data["termination_confirmed"] is confirmed
    assert project_runtime_message(result).runtime_signal == "session_failed"
    expected = "terminated" if confirmed else "termination_unconfirmed"
    assert (await live.observe())["lifecycle_state"] == expected
