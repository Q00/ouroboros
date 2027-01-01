"""Vibe worker results, live handles and projected workflow events must agree."""

import asyncio
import json
import signal
import sys

import pytest

from ouroboros.orchestrator.adapter import ResolvedWorkerCwd, RuntimeHandle
from ouroboros.orchestrator.runtime_message_projection import project_runtime_message
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")

EFFECT = {
    "type": "effect",
    "sessionId": "demo",
    "toolCallId": "read-1",
    "detail": {"toolName": "file_system.read_file"},
    "state": {"status": "completed", "outputText": "tool output"},
}
ANSWER = {
    "type": "message",
    "sessionId": "demo",
    "role": "assistant",
    "content": [{"type": "text", "text": "answer"}],
}


@pytest.fixture
def worker_cli(tmp_path):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json, sys, time
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
prompt = sys.stdin.read()
if prompt.startswith("stall"):
    if prompt != "stall":
        import signal
        status = int(prompt.split()[1])
        def stop(*_):
            if prompt.endswith("slow"):
                time.sleep(0.6)
            sys.exit(status)
        signal.signal(signal.SIGTERM, stop)
    if prompt.endswith("answer"):
        print({json.dumps(ANSWER)!r}, flush=True)
    print({json.dumps(EFFECT)!r}, flush=True)
    time.sleep(10)
    sys.exit(1)
if prompt == "follow-up":
    assert "--resume=demo" in sys.argv
    print({json.dumps(ANSWER)!r})
    sys.exit(0)
events, code, resumed = json.loads(prompt)
assert ("--resume=demo" in sys.argv) == resumed
for event in events:
    print(json.dumps(event))
sys.exit(code)
""")
    exe.chmod(0o700)
    return exe


@pytest.fixture
def worker(tmp_path, worker_cli):
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path)

    def stream(events, code, handle=None):
        prompt = json.dumps([events, code, handle is not None])
        return runtime.execute_task(prompt, resume_handle=handle)

    return stream


async def _check_terminal(messages, code, error_type):
    result = messages[-1]
    assert result.is_final
    assert result.is_error == (error_type is not None)
    assert result.data.get("error_type") == error_type
    assert result.data["returncode"] == code
    assert result.data["session_id"] == "demo"
    status = "failed" if error_type else "completed"
    event = f"run.{status}"
    handle = result.resume_handle
    projected = project_runtime_message(result)
    assert projected.runtime_signal == f"session_{status}"
    assert projected.runtime_status == status
    assert projected.runtime_metadata["runtime_event_type"] == event
    assert projected.runtime_metadata["runtime"]["metadata"]["runtime_event_type"] == event
    assert handle.is_terminal and handle.runtime_event_type == event
    assert handle.lifecycle_state == status
    for message in messages:
        observed = await message.resume_handle.observe()
        assert observed["returncode"] == code
        assert observed["lifecycle_state"] == status
        assert observed["runtime_event_type"] == event


@pytest.mark.parametrize(
    ("code", "error_type"), [(0, "MissingAssistantResponse"), (3, "VibeCliError")]
)
async def test_vibe_tool_only_exit(worker, code, error_type):
    messages = [m async for m in worker([EFFECT], code)]
    assert [project_runtime_message(m).message_type for m in messages] == [
        "tool",
        "tool_result",
        "result",
    ]
    await _check_terminal(messages, code, error_type)
    final = messages[-1].resume_handle
    before = await final.observe()
    for message in messages:
        assert not await message.resume_handle.terminate()
        assert await message.resume_handle.observe() == before


async def test_vibe_answer_before_tool(worker):
    messages = [m async for m in worker([ANSWER, EFFECT], 0)]
    assert messages[-1].content == "answer"
    await _check_terminal(messages, 0, None)


@pytest.mark.parametrize(("previous", "code"), [(0, 0), (0, 3), (3, 0)])
async def test_vibe_resumed_answer(worker, previous, code):
    first = [m async for m in worker([ANSWER], previous)]
    await _check_terminal(first, previous, "VibeCliError" if previous else None)
    handle = first[-1].resume_handle
    messages = [m async for m in worker([ANSWER], code, handle)]
    assert messages[-1].content == "answer"
    await _check_terminal(messages, code, "VibeCliError" if code else None)
    assistant, _ = messages
    projected = project_runtime_message(assistant)
    assert projected.message_type == "assistant"
    assert projected.runtime_signal is None
    assert assistant.resume_handle.lifecycle_state == "running"
    assert handle.lifecycle_state == ("failed" if previous else "completed")


@pytest.mark.parametrize(
    ("code", "error_type"), [(0, "MissingAssistantResponse"), (3, "VibeCliError")]
)
async def test_vibe_silent_resume(worker, code, error_type):
    first = [m async for m in worker([ANSWER], 0)]
    messages = [m async for m in worker([], code, first[-1].resume_handle)]
    await _check_terminal(messages, code, error_type)


@pytest.mark.parametrize(
    "error_type", ["WorkerCwdUnavailable", "ValueError", "FileNotFoundError", "PermissionError"]
)
async def test_vibe_resume_failure_before_launch(worker, tmp_path, error_type):
    first = [m async for m in worker([ANSWER], 0)]
    handle = first[-1].resume_handle
    exe = tmp_path / "vibe"
    cwd = ResolvedWorkerCwd(None) if error_type == "WorkerCwdUnavailable" else tmp_path
    runtime = VibeCliRuntime(cli_path=exe, cwd=cwd)
    tools = ["*"] if error_type == "ValueError" else None
    if error_type == "FileNotFoundError":
        exe.unlink()
    elif error_type == "PermissionError":
        exe.chmod(0o600)

    (result,) = [m async for m in runtime.execute_task("next", tools=tools, resume_handle=handle)]
    assert result.is_final and result.is_error and result.data["error_type"] == error_type
    projected = project_runtime_message(result)
    assert projected.runtime_signal == "session_failed"
    assert projected.runtime_metadata["runtime_event_type"] == "run.failed"
    assert projected.runtime_metadata["runtime"]["metadata"] == {
        **handle.metadata,
        "runtime_event_type": "run.failed",
    }
    observed = await result.resume_handle.observe()
    assert projected.runtime_status == "failed"
    assert observed["resume_session_id"] == "demo"
    assert observed["lifecycle_state"] == "failed" and "returncode" not in observed
    assert handle.runtime_event_type == "run.completed"
    assert (await handle.observe())["returncode"] == 0


async def test_vibe_interleaved_worker_answers(worker):
    answered = worker([ANSWER], 0)
    assistant = await anext(answered)
    blank = {**ANSWER, "content": [{"type": "text", "text": "  "}]}
    missing = [m async for m in worker([blank], 0)]
    completed = [assistant, *[m async for m in answered]]
    await _check_terminal(missing, 0, "MissingAssistantResponse")
    await _check_terminal(completed, 0, None)


@pytest.mark.parametrize(
    ("resume", "code", "answer", "error"),
    [
        (False, 3, False, "VibeCliError"),
        (True, 3, False, "VibeCliError"),
        (False, 0, False, "MissingAssistantResponse"),
        (False, 0, True, None),
    ],
    ids=["fresh", "resumed", "silent", "answered"],
)
async def test_vibe_exit_before_reading_stdin(tmp_path, resume, code, answer, error):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
elif "--resume=demo" in sys.argv or not {resume}:
    if {answer}:
        print({json.dumps(ANSWER)!r})
    sys.exit({code})
else:
    sys.stdin.read()
    print({json.dumps(ANSWER)!r})
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path)
    handle = None
    if resume:
        first = [m async for m in runtime.execute_task("first")]
        handle = first[-1].resume_handle
        assert handle.native_session_id == "demo"

    messages = [m async for m in runtime.execute_task("x" * 524288, resume_handle=handle)]
    (result,) = [m for m in messages if m.is_final]
    assert result.data["returncode"] == code
    assert result.is_error == bool(error)
    assert result.data.get("error_type") == error
    if answer:
        assert result.content == "answer"
    elif resume:
        await _check_terminal(messages, code, error)
        assert handle.runtime_event_type == "run.completed"
    else:
        assert result.resume_handle is None


@pytest.mark.parametrize("persist", [False, True], ids=["live", "restored"])
@pytest.mark.parametrize("exit_code", [-signal.SIGTERM, 0, 1])
async def test_vibe_resume_after_confirmed_idle_timeout(
    tmp_path, monkeypatch, persist, worker_cli, exit_code
):
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path, stdout_idle_timeout_seconds=0.25)

    # The fixture never forks. Verify its actual exit without a host process scan.
    async def stop_worker(process):
        process.terminate()
        return await process.wait() == exit_code

    monkeypatch.setattr(runtime, "_terminate_process", stop_worker)
    prompt = "stall" if exit_code < 0 else f"stall {exit_code}"
    tool, _, timeout = [m async for m in runtime.execute_task(prompt)]
    assert timeout.is_final and timeout.is_error
    assert timeout.data["error_type"] == "TimeoutError"
    assert "idle" in timeout.content
    assert timeout.data["termination_confirmed"] is True
    old = timeout.resume_handle
    assert old.can_resume and old.native_session_id == "demo"
    assert old.runtime_event_type == "session.terminated"
    observed = await tool.resume_handle.observe()
    assert observed["lifecycle_state"] == "terminated"
    assert observed["terminated"] is True and observed["returncode"] == exit_code
    assert await old.observe() == observed

    handle = RuntimeHandle.from_dict(old.to_session_state_dict()) if persist else old
    assert handle is not None
    assistant, result = [m async for m in runtime.execute_task("follow-up", resume_handle=handle)]
    assert result.is_final and not result.is_error and result.data["returncode"] == 0
    assert result.content == "answer" and result.data["session_id"] == "demo"
    assert old.lifecycle_state == "terminated"
    assert await old.observe() == observed
    projected = project_runtime_message(result)
    assert projected.runtime_signal == "session_completed"
    assert result.resume_handle.runtime_event_type == "run.completed"
    assert projected.runtime_metadata["runtime_event_type"] == "run.completed"
    assert assistant.resume_handle.lifecycle_state == "running"
    assert project_runtime_message(assistant).runtime_signal is None
    assert (await assistant.resume_handle.observe())["lifecycle_state"] == "completed"


async def test_terminate_after_exit_with_pending_tool_output(worker, monkeypatch):
    launch = asyncio.create_subprocess_exec
    child = None

    async def capture(*args, **kwargs):
        nonlocal child
        child = await launch(*args, **kwargs)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    stream = worker([EFFECT], 0)
    tool = await anext(stream)
    assert await asyncio.wait_for(child.wait(), timeout=5) == 0
    assert await tool.resume_handle.terminate() is False
    output, result = [m async for m in stream]
    assert result.is_error and result.data["error_type"] == "MissingAssistantResponse"
    assert result.resume_handle.runtime_event_type == "run.failed"
    assert project_runtime_message(output).message_type == "tool_result"


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("answer", [False, True])
async def test_confirmed_vibe_stop_survives_output_drain(
    tmp_path, worker_cli, monkeypatch, code, answer
):
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path)

    async def stop_worker(process):
        process.terminate()
        return await process.wait() == code

    monkeypatch.setattr(runtime, "_terminate_process", stop_worker)
    stream = runtime.execute_task(f"stall {code}" + (" answer" if answer else ""))
    if answer:
        assert (await anext(stream)).content == "answer"
    tool = await anext(stream)
    assert tool.tool_name == "file_system.read_file"
    assert await tool.resume_handle.terminate()
    assert (await tool.resume_handle.observe())["lifecycle_state"] == "terminated"
    output, result = [message async for message in stream]
    assert result.is_error and result.data["returncode"] == code
    assert result.data["termination_confirmed"] is True
    for message in (tool, output, result):
        live = await message.resume_handle.observe()
        assert live["lifecycle_state"] == "terminated"
        assert live["terminated"] and live["returncode"] == code
    restored = RuntimeHandle.from_dict(result.resume_handle.to_session_state_dict())
    assert restored.lifecycle_state == "terminated"
    assert restored.runtime_event_type == "session.terminated"


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_vibe_drain_waits_for_cleanup_decision(
    tmp_path, worker_cli, monkeypatch, code, confirmed
):
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path)
    exited, release = asyncio.Event(), asyncio.Event()

    async def stop_worker(process):
        process.terminate()
        assert await process.wait() == code
        exited.set()
        await release.wait()
        return confirmed

    monkeypatch.setattr(runtime, "_terminate_process", stop_worker)
    stream = runtime.execute_task(f"stall {code} answer")
    assert (await anext(stream)).content == "answer"
    tool = await anext(stream)
    assert project_runtime_message(await anext(stream)).message_type == "tool_result"
    drain = asyncio.create_task(anext(stream))
    stop = asyncio.create_task(tool.resume_handle.terminate())
    try:
        await asyncio.wait_for(exited.wait(), timeout=5)
        done, _ = await asyncio.wait({drain}, timeout=0.1)
    finally:
        release.set()
    assert await stop is confirmed
    result = await drain
    await stream.aclose()
    assert not done
    live = await result.resume_handle.observe()
    restored = RuntimeHandle.from_dict(result.resume_handle.to_session_state_dict())
    if confirmed:
        assert result.is_error and result.data["termination_confirmed"]
        assert live["lifecycle_state"] == restored.lifecycle_state == "terminated"
        assert live["returncode"] == result.data["returncode"] == code
    else:
        assert live["lifecycle_state"] == "termination_unconfirmed"
        assert restored.lifecycle_state != "terminated"


@pytest.mark.parametrize("code", [0, 1])
async def test_vibe_idle_timeout_during_explicit_stop(tmp_path, worker_cli, code):
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path, stdout_idle_timeout_seconds=0.2)
    stream = runtime.execute_task(f"stall {code} slow")
    tool = await anext(stream)
    await anext(stream)
    timeout, stopped = await asyncio.gather(anext(stream), tool.resume_handle.terminate())
    await stream.aclose()
    assert stopped and not await tool.resume_handle.terminate()
    assert timeout.is_error and timeout.data["error_type"] == "TimeoutError"
    assert timeout.data["termination_confirmed"] is True
    assert "was terminated" in timeout.content
    live = await tool.resume_handle.observe()
    restored = RuntimeHandle.from_dict(timeout.resume_handle.to_session_state_dict())
    assert live["lifecycle_state"] == restored.lifecycle_state == "terminated"
    assert live["returncode"] == code


@pytest.mark.parametrize("tail", [" ", "\t ", "\n ", "updated"])
async def test_last_nonblank_answer_wins(worker, tail):
    ending = {**ANSWER, "content": [{"type": "text", "text": tail}]}
    result = [m async for m in worker([ANSWER, ending], 0)][-1]
    assert not result.is_error and result.content == (tail if tail.strip() else "answer")


@pytest.mark.parametrize(
    ("size", "before", "after", "budget", "fails"),
    [
        (16, 1.3, 0, 0.25, True),
        (1048576, 1.3, 0, 0.25, True),
        (1048576, 0.4, 0.4, 0.65, True),
        (1048576, 0.1, 0.1, 0, False),
        (1048576, 0.1, 0.1, 3, False),
    ],
)
async def test_vibe_startup_includes_stdin(tmp_path, size, before, after, budget, fails):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import sys, time
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
time.sleep({before})
sys.stdin.read()
time.sleep({after})
print({json.dumps(ANSWER)!r})
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, startup_output_timeout_seconds=budget)
    async with asyncio.timeout(8):
        result = [m async for m in runtime.execute_task("x" * size)][-1]
    assert result.is_error is fails
    if fails:
        assert result.data["error_type"] == "TimeoutError"
    else:
        assert result.content == "answer"


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("drained", [False, True])
async def test_vibe_discards_pending_input_on_shutdown(tmp_path, monkeypatch, cancel, drained):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import signal, sys, time
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", file=sys.stderr, flush=True)
time.sleep(4)
""")
    exe.chmod(0o700)
    launch = asyncio.create_subprocess_exec
    pending = asyncio.Event()
    child = None

    async def capture(*args, **kwargs):
        nonlocal child
        child = await launch(*args, **kwargs)
        assert await asyncio.wait_for(child.stderr.readline(), 3) == b"ready\n"
        writer = child.stdin
        # Force either side of the high-water mark regardless of host pipe size.
        writer.transport.set_write_buffer_limits(high=2097152 if drained else 1)
        drain = writer.drain

        async def track():
            assert writer.transport.get_write_buffer_size() > 0
            pending.set()
            await drain()

        monkeypatch.setattr(writer, "drain", track)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, startup_output_timeout_seconds=0.3)
    runtime._process_shutdown_timeout_seconds = 0.25
    stream = runtime.execute_task("x" * 1048576)
    task = asyncio.create_task(anext(stream))
    await asyncio.wait_for(pending.wait(), timeout=5)
    assert child.stdin.is_closing() is drained
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result.is_error and result.data["error_type"] == "TimeoutError"
    await stream.aclose()
    assert child.returncode == -signal.SIGKILL


@pytest.mark.parametrize("stall", [False, True])
async def test_vibe_output_before_input_and_exit_after_eof(tmp_path, stall):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json, sys, time
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
event = {EFFECT!r}
event["state"]["outputText"] = "a" * 4096
for i in range(256):
    event["toolCallId"] = str(i)
    print(json.dumps(event), flush=True)
assert len(sys.stdin.read()) == 1048576
print({json.dumps(ANSWER)!r}, flush=True)
import os
os.close(1)
if {stall!r}:
    time.sleep(5)
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(
        cli_path=exe,
        cwd=tmp_path,
        startup_output_timeout_seconds=3,
        stdout_idle_timeout_seconds=0.5,
    )
    async with asyncio.timeout(8):
        messages = [m async for m in runtime.execute_task("x" * 1048576)]
    assert messages[-2].content == "answer"
    result = messages[-1]
    assert result.is_error is stall
    if stall:
        assert result.data["error_type"] == "TimeoutError"
    else:
        assert result.content == "answer" and result.data["returncode"] == 0


@pytest.mark.parametrize("close_output", [False, True])
async def test_vibe_buffered_delivery_deadline(tmp_path, monkeypatch, close_output):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import os, sys, time
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
print({json.dumps(EFFECT)!r}, flush=True)
if {close_output}:
    print("early diagnostic", file=sys.stderr, flush=True)
    os.close(1)
time.sleep(2)
sys.stdin.read()
print({json.dumps(ANSWER)!r})
""")
    exe.chmod(0o700)
    launch = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        child = await launch(*args, **kwargs)
        child.stdin.transport.set_write_buffer_limits(high=2097152)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, startup_output_timeout_seconds=0.6)
    result = [m async for m in runtime.execute_task("x" * 1048576)][-1]
    assert result.is_error and result.data["error_type"] == "TimeoutError"
    assert "startup deadline expired during prompt delivery" in result.content
    if close_output:
        assert "early diagnostic" in result.content


async def test_vibe_unconfirmed_resume_timeout(worker, worker_cli, tmp_path, monkeypatch):
    prior = [m async for m in worker([ANSWER], 0)][-1].resume_handle
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path, stdout_idle_timeout_seconds=0.25)

    async def unconfirmed(process):
        process.terminate()
        await process.wait()
        return False

    monkeypatch.setattr(runtime, "_terminate_process", unconfirmed)
    result = [m async for m in runtime.execute_task("stall 3", resume_handle=prior)][-1]
    assert result.is_error and not result.data["termination_confirmed"]
    live = await result.resume_handle.observe()
    assert live["lifecycle_state"] == "termination_unconfirmed"
    assert live["returncode"] == 3
    restored = RuntimeHandle.from_dict(result.resume_handle.to_session_state_dict())
    assert restored.runtime_event_type == "run.failed"
    assert prior.runtime_event_type == "run.completed"


@pytest.mark.parametrize("code", [0, 3])
async def test_vibe_stderr_inherited_after_exit(worker, monkeypatch, code):
    launch = asyncio.create_subprocess_exec
    held = asyncio.StreamReader()
    held.feed_data(b"worker diagnostic\n")

    async def capture(*args, **kwargs):
        child = await launch(*args, **kwargs)
        child.stderr = held
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    async with asyncio.timeout(3):
        result = [m async for m in worker([] if code else [ANSWER], code)][-1]
    assert result.is_error == bool(code)
    assert result.content == ("worker diagnostic" if code else "answer")


@pytest.mark.parametrize("code", [0, 3])
async def test_vibe_resume_timeout_after_worker_exit(
    worker, worker_cli, tmp_path, monkeypatch, code
):
    prior = [m async for m in worker([ANSWER], 0)][-1].resume_handle
    runtime = VibeCliRuntime(cli_path=worker_cli, cwd=tmp_path, stdout_idle_timeout_seconds=0.25)
    launch = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        child = await launch(*args, **kwargs)
        # Preserve the real output but withhold EOF like an inherited writer.
        monkeypatch.setattr(child.stdout, "feed_eof", lambda: None)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    prompt = json.dumps([[ANSWER], code, True])
    answer, result = [m async for m in runtime.execute_task(prompt, resume_handle=prior)]
    assert answer.content == "answer"
    assert result.data["error_type"] == "TimeoutError"
    assert not result.data["termination_confirmed"]
    observed = await result.resume_handle.observe()
    assert observed["returncode"] == code
    assert observed["lifecycle_state"] == "termination_unconfirmed"
    assert result.resume_handle.runtime_event_type == "run.failed"
    assert prior.runtime_event_type == "run.completed"


@pytest.mark.parametrize("idle,code", [(0.02, 0), (0.03, 3), (0.02, None)])
async def test_vibe_exit_before_next_poll(idle, code):
    from ouroboros.providers.codex_cli_stream import finish_vibe_output

    class Worker:
        returncode = None

        async def wait(self):
            self.returncode = code
            # A descendant still has stderr open.
            await asyncio.Event().wait()

    if code is None:
        with pytest.raises(TimeoutError, match="idle window"):
            await finish_vibe_output(Worker(), None, idle)
    else:
        assert await finish_vibe_output(Worker(), None, idle) == code
