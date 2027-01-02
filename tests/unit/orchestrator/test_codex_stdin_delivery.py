"""Exercise prompt delivery through real stdin pipes and local CLI fixtures."""

import asyncio
from pathlib import Path
import sys

import pytest

from ouroboros.orchestrator.adapter import AgentRuntime, RuntimeHandle
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.runtime_message_projection import project_runtime_message

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")

LARGE_PROMPT = "x" * 524288


def _codex(tmp_path: Path, body: str, *, idle: float | None = None) -> AgentRuntime:
    exe = tmp_path / "codex"
    exe.write_text(f"""#!{sys.executable}
import sys
import asyncio
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex fixture")
    sys.exit(0)
assert sys.argv[1] == "exec" and "--json" in sys.argv
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
{body}
""")
    exe.chmod(0o700)
    return create_agent_runtime(
        backend="codex", cli_path=exe, cwd=tmp_path, stdout_idle_timeout_seconds=idle
    )


@pytest.mark.parametrize(
    "body",
    [
        "sys.exit(0)",
        """print('{"type":"thread.started","thread_id":"demo"}')""",
        'print("stopping", file=sys.stderr)',
    ],
    ids=["silent", "init-only", "stderr-only"],
)
async def test_codex_zero_exit_without_answer_during_prompt_delivery(tmp_path, body):
    # The child exits without reading. The prompt exceeds the pipe and drain buffers.
    runtime = _codex(tmp_path, body)
    result = await runtime.execute_task_to_result(LARGE_PROMPT)
    assert result.is_err, result.value.final_message
    assert "stdin" in result.error.message


@pytest.mark.parametrize(
    ("previous", "action", "error"),
    [
        (0, "pass", "BrokenPipeError"),
        (
            0,
            """print('{"type":"item.completed","item":{"type":"agent_message","text":" "}}')""",
            "BrokenPipeError",
        ),
        (
            0,
            """print('{"type":"item.completed","item":{"type":"agent_message","content":[{"type":"text","text":" "}]}}')""",
            "BrokenPipeError",
        ),
        (0, "sys.exit(3)", "CodexCliError"),
        (3, 'output.write_text("new answer")', None),
        (0, """print('{"type":"turn.failed","error":{"message":"failed"}}')""", "TurnFailed"),
    ],
    ids=[
        "silent",
        "blank-text",
        "blank-part",
        "exit-error",
        "answer-after-failure",
        "stream-error",
    ],
)
async def test_interrupted_resume_uses_current_verdict(tmp_path, previous, action, error):
    runtime = _codex(
        tmp_path,
        f"""
if "resume" not in sys.argv:
    assert sys.stdin.read() == "start"
    print('{{"type":"thread.started","thread_id":"demo"}}')
    output.write_text("first answer")
    sys.exit({previous})
assert sys.argv[-1] == "demo"
assert sys.stdin.buffer.read(1) == b"x"
{action}
""",
    )
    first = [m async for m in runtime.execute_task("start")]
    handle = first[-1].resume_handle
    before = await handle.observe()
    assert before["returncode"] == previous
    (result,) = [m async for m in runtime.execute_task(LARGE_PROMPT, resume_handle=handle)]
    assert result.is_final and result.is_error == bool(error)
    if error == "BrokenPipeError":
        assert result.data["error_type"] in {"BrokenPipeError", "ConnectionResetError"}
    else:
        assert result.data.get("error_type") == error
    status = "failed" if error else "completed"
    projected = project_runtime_message(result)
    assert projected.runtime_signal == f"session_{status}"
    assert projected.runtime_metadata["runtime_event_type"] == f"run.{status}"
    assert result.resume_handle.runtime_event_type == f"run.{status}"
    assert (await result.resume_handle.observe())["lifecycle_state"] == status
    assert await handle.observe() == before


@pytest.mark.parametrize(
    ("body", "prompt", "expected"),
    [
        ('assert sys.stdin.read(1) == "x"', "x" * 32, "Codex CLI task completed."),
        ("assert len(sys.stdin.read()) == 524288", LARGE_PROMPT, "Codex CLI task completed."),
        ('output.write_text("file answer")', LARGE_PROMPT, "file answer"),
        (
            """print('{"type":"item.completed","item":{"type":"agent_message","text":"reply"}}')""",
            LARGE_PROMPT,
            "reply",
        ),
    ],
    ids=["short-early-exit", "fully-read", "answer-file", "answer-stream"],
)
async def test_codex_normal_delivery_or_real_answer_still_succeeds(
    tmp_path, body, prompt, expected
):
    result = await _codex(tmp_path, body).execute_task_to_result(prompt)
    assert result.is_ok
    assert result.value.final_message == expected


async def test_codex_early_failure_preserves_child_status(tmp_path):
    runtime = _codex(tmp_path, 'print("bad option", file=sys.stderr)\nsys.exit(3)')
    (result,) = [m async for m in runtime.execute_task(LARGE_PROMPT)]
    assert result.is_final and result.is_error
    assert result.data["returncode"] == 3
    assert result.data["error_type"] == "CodexCliError"
    assert result.content == "bad option"


@pytest.mark.parametrize("backend", ["goose", "megacode"])
async def test_sibling_workers_propagate_interrupted_stdin(tmp_path, backend):
    exe = tmp_path / backend
    exe.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--version"]:
    print("{backend} fixture")
else:
    assert sys.stdin.buffer.read(1) == b"x"
""")
    exe.chmod(0o700)
    runtime = create_agent_runtime(backend=backend, cli_path=exe, cwd=tmp_path)
    with pytest.raises((BrokenPipeError, ConnectionResetError)):
        await runtime.execute_task_to_result(LARGE_PROMPT)


@pytest.mark.parametrize(
    ("body", "answer"),
    [
        ("pass", None),
        ('output.write_text("file")', "file"),
        (
            """print('{"type":"item.completed","item":{"type":"agent_message","text":"reply"}}')""",
            "reply",
        ),
        ("""print('{"type":"item.completed","item":{"type":"agent_message","text":" "}}')""", None),
    ],
)
async def test_codex_write_failure_after_drain(tmp_path, monkeypatch, body, answer):
    runtime = _codex(tmp_path, "import os\nos.read(0, 1)\n" + body)
    launch = asyncio.create_subprocess_exec
    queued = []

    async def capture(*args, **kwargs):
        child = await launch(*args, **kwargs)
        writer = child.stdin
        # Force a deferred write error, independent of the default high-water mark.
        writer.transport.set_write_buffer_limits(high=2 * 1024 * 1024)
        drain = writer.drain

        async def track():
            await drain()
            queued.append(writer.transport.get_write_buffer_size())

        monkeypatch.setattr(writer, "drain", track)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    result = [m async for m in runtime.execute_task(LARGE_PROMPT)][-1]
    assert queued and queued[0] > 0
    assert result.data["returncode"] == 0
    assert result.is_error == (answer is None)
    if answer:
        assert result.content == answer
    else:
        assert result.data["error_type"] in {"BrokenPipeError", "ConnectionResetError"}


@pytest.mark.parametrize("code", [0, 3])
@pytest.mark.parametrize("hold_stdout", [False, True], ids=["eof", "inherited-stdout"])
async def test_codex_resumed_exit_before_stdout_eof(tmp_path, code, hold_stdout):
    runtime = _codex(
        tmp_path,
        f"""
import os, subprocess
resume = "resume" in sys.argv
assert sys.stdin.buffer.read() == (b"x" * 32 if resume else b"start")
print('{{"type":"thread.started","thread_id":"demo"}}', flush=True)
if not resume:
    output.write_text("first")
    sys.exit(0)
assert sys.argv[-1] == "demo"
if {hold_stdout}:
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.4)"],
                     stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
os._exit({code})
""",
        idle=0.35,
    )
    prior = [m async for m in runtime.execute_task("start")][-1].resume_handle
    before = await prior.observe()
    messages = [m async for m in runtime.execute_task("x" * 32, resume_handle=prior)]
    result = messages[-1]
    live = await result.resume_handle.observe()
    restored = RuntimeHandle.from_dict(result.resume_handle.to_session_state_dict())
    assert result.is_error == (hold_stdout or code != 0)
    if hold_stdout:
        assert result.data["error_type"] == "TimeoutError"
        assert result.data["termination_confirmed"] is False
        assert live["lifecycle_state"] == "termination_unconfirmed"
        assert not await result.resume_handle.terminate()
    else:
        assert live["lifecycle_state"] == ("failed" if code else "completed")
    assert live["returncode"] == code
    event = "run.failed" if result.is_error else "run.completed"
    assert restored.runtime_event_type == event
    assert project_runtime_message(result).runtime_metadata["runtime_event_type"] == event
    assert await prior.observe() == before
    assert prior.runtime_event_type == "run.completed"


async def test_interrupted_resume_reports_timeout_before_inherited_stderr_closes(tmp_path):
    runtime = _codex(
        tmp_path,
        """
import os, subprocess
if "resume" not in sys.argv:
    assert sys.stdin.read() == "start"
    print('{"type":"thread.started","thread_id":"demo"}')
    output.write_text("first")
    sys.exit(0)
assert sys.argv[-1] == "demo"
assert os.read(0, 1) == b"x"
print('{"type":"thread.started","thread_id":"demo"}', flush=True)
print("worker diagnostic", file=sys.stderr, flush=True)
child = subprocess.Popen([sys.executable, "-c",
    "import time, pathlib; time.sleep(3); pathlib.Path('released').touch()"],
    stdin=subprocess.DEVNULL)
os._exit(3)
""",
        idle=0.35,
    )
    prior = [m async for m in runtime.execute_task("start")][-1].resume_handle
    before = await prior.observe()
    stream = runtime.execute_task(LARGE_PROMPT, resume_handle=prior)
    async for message in stream:
        if message.is_final:
            result = message
            released = (tmp_path / "released").exists()

    assert not released
    assert result.is_error and result.data["error_type"] == "TimeoutError"
    assert "idle" in result.content and "worker diagnostic" in result.content
    assert result.data["termination_confirmed"] is False
    live = await result.resume_handle.observe()
    assert live["lifecycle_state"] == "termination_unconfirmed"
    assert live["returncode"] == 3
    assert result.resume_handle.runtime_event_type == "run.failed"
    assert await prior.observe() == before
