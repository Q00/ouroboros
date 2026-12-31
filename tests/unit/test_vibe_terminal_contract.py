"""Vibe worker results, live handles and projected workflow events must agree."""

import json
import sys

import pytest

from ouroboros.orchestrator.adapter import ResolvedWorkerCwd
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
def worker(tmp_path):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json, sys
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
    sys.exit(0)
events, code, resumed = json.load(sys.stdin)
assert ("--resume=demo" in sys.argv) == resumed
for event in events:
    print(json.dumps(event))
sys.exit(code)
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path)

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


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resumed"])
async def test_vibe_exit_before_reading_stdin(tmp_path, resume):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("vibe fixture")
elif "--resume=demo" in sys.argv or not {resume}:
    sys.exit(3)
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

    (result,) = [m async for m in runtime.execute_task("x" * 524288, resume_handle=handle)]
    assert result.is_final and result.is_error
    assert result.data["error_type"] == "VibeCliError"
    assert result.data["returncode"] == 3
    if resume:
        await _check_terminal([result], 3, "VibeCliError")
        assert handle.runtime_event_type == "run.completed"
    else:
        assert result.resume_handle is None
