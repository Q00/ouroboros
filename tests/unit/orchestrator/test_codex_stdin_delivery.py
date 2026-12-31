"""Exercise prompt delivery through real stdin pipes and local CLI fixtures."""

from pathlib import Path
import sys

import pytest

from ouroboros.orchestrator.adapter import AgentRuntime
from ouroboros.orchestrator.runtime_factory import create_agent_runtime

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")

LARGE_PROMPT = "x" * 524288


def _codex(tmp_path: Path, body: str) -> AgentRuntime:
    exe = tmp_path / "codex"
    exe.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex fixture")
    sys.exit(0)
assert sys.argv[1] == "exec" and "--json" in sys.argv
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
{body}
""")
    exe.chmod(0o700)
    return create_agent_runtime(backend="codex", cli_path=exe, cwd=tmp_path)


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


async def test_codex_interrupted_resume_does_not_report_previous_success(tmp_path):
    runtime = _codex(
        tmp_path,
        """
if "resume" not in sys.argv:
    assert sys.stdin.read() == "start"
    print('{"type":"thread.started","thread_id":"demo"}')
    output.write_text("first answer")
else:
    assert sys.argv[-1] == "demo"
    assert sys.stdin.buffer.read(1) == b"x"
""",
    )
    first = [m async for m in runtime.execute_task("start")]
    handle = first[-1].resume_handle
    assert handle.runtime_event_type == "run.completed"
    (result,) = [m async for m in runtime.execute_task(LARGE_PROMPT, resume_handle=handle)]
    assert result.is_final and result.is_error
    assert result.data["returncode"] == 0
    assert result.resume_handle.runtime_event_type == "run.failed"
    assert (await result.resume_handle.observe())["lifecycle_state"] == "failed"
    assert handle.runtime_event_type == "run.completed"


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
