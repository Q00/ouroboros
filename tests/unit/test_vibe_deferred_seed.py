"""Exercise packaged Vibe commands with only the CLI processes offline."""

import asyncio
from dataclasses import replace
import json
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from ouroboros.bigbang.interview import InterviewEngine
from ouroboros.cli.commands.setup_runtime_only import setup_vibe
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

GOAL = "Build a CLI that counts lines in a local file"
CRITERION = "A three-line file must print 3"


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ouroboros.mcp.tools.authoring_handlers._DATA_DIR", tmp_path / ".ouroboros/data"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    vibe = tmp_path / "vibe"
    gemini = tmp_path / "gemini"
    vibe.touch(mode=0o700)
    gemini.touch(mode=0o700)
    monkeypatch.setenv("OUROBOROS_GEMINI_CLI_PATH", str(gemini))
    setup_vibe(str(vibe), llm_backend="deferred", non_interactive=True)

    def version(command, **kwargs):
        assert command == [str(vibe), "--version"]
        return subprocess.CompletedProcess(command, 0, stdout="vibe 3.2.10", stderr="")

    replies = iter(
        [
            "What files should the command read?",
            "What output would demonstrate success?",
            "Do you approve counting local lines and printing the count?",
            json.dumps(
                {
                    "next_question": "Are you ready to finish the interview?",
                    "goal_clarity_score": 0.9,
                    "constraint_clarity_score": 0.9,
                    "success_criteria_clarity_score": 0.9,
                }
            ),
            f"""GOAL: {GOAL}
ACCEPTANCE_CRITERIA: [{{"description": "{CRITERION}", "verify": "NONE", "artifacts": "NONE", "expect": "NONE"}}]
ONTOLOGY_NAME: LineCounter
ONTOLOGY_DESCRIPTION: Counts lines in local files""",
        ]
    )
    stdin = Mock(spec=asyncio.StreamWriter)

    async def start(executable, *args, **kwargs):
        if executable == str(gemini):
            event = {"type": "result", "response": next(replies)}
        else:
            assert executable == str(vibe)
            event = {
                "type": "message",
                "role": "assistant",
                "sessionId": "worker",
                "content": [{"type": "text", "text": "worker answer"}],
            }
        stdout = asyncio.StreamReader()
        stdout.feed_data((json.dumps(event) + "\n").encode())
        stdout.feed_eof()
        process = Mock(stdin=stdin, stdout=stdout, stderr=None, pid=None, returncode=0)
        process.wait = AsyncMock(return_value=0)
        return process

    spawn = AsyncMock(side_effect=start)
    monkeypatch.setattr(subprocess, "run", version)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return spawn, stdin


@pytest.fixture
async def ready_interview(offline, tmp_path):
    """Complete a scored interview through the same persisted session as the Seed command."""
    spawn, stdin = offline
    runtime = create_agent_runtime(cwd=tmp_path, llm_backend="gemini")
    handle = None
    for turn in (GOAL, "Only local UTF-8 files", CRITERION, "Yes, I approve", "done"):
        result = await runtime.execute_task_to_result(
            f'ooo interview "{turn}"', resume_handle=handle
        )
        task = result.unwrap()
        assert task.messages[0].tool_name == "ouroboros_interview"
        handle = task.resume_handle
        assert handle is not None
    final = task.messages[-1].data
    assert final["completed"] and final["seed_ready"]
    state = (await InterviewEngine().load_state(final["session_id"])).unwrap()
    assert state.is_complete and state.ambiguity_score == pytest.approx(0.1)
    assert state.rounds[-1].user_response == "Yes, I approve"
    assert [call.args[0] for call in spawn.await_args_list] == [str(tmp_path / "gemini")] * 4
    stdin.write.assert_not_called()
    spawn.reset_mock()
    return state.interview_id


@pytest.mark.parametrize("mode", ["factory", "direct", "result_only", "mcp_meta"])
@pytest.mark.parametrize("stage", ["ambiguity", "seed_generation"])
async def test_deferred_seed_stays_local(offline, tmp_path, ready_interview, mode, stage):
    if stage == "ambiguity":
        engine = InterviewEngine()
        state = (await engine.load_state(ready_interview)).unwrap()
        unscored = state.model_copy(update={"ambiguity_score": None, "ambiguity_breakdown": None})
        (await engine.save_state(unscored)).unwrap()
    spawn, stdin = offline
    if mode == "direct":
        runtime = VibeCliRuntime(cwd=tmp_path, cli_path=tmp_path / "vibe")
    else:
        runtime = create_agent_runtime(cwd=tmp_path)
    if mode in {"result_only", "mcp_meta"}:
        dispatch = runtime._skill_dispatcher

        async def final_only(request, handle):
            final = (await dispatch(request, handle))[-1]
            if mode == "mcp_meta":
                data = dict(final.data)
                data["mcp_meta"] = data.pop("meta")
                final = replace(final, data=data)
            return (final,)

        runtime._skill_dispatcher = final_only
    assert runtime.runtime_backend == "vibe_cli" and runtime.llm_backend == "deferred"
    result = await runtime.execute_task_to_result(f"ooo seed {ready_interview}")
    assert result.is_err, (result.value.final_message, stdin.write.call_args)
    spawn.assert_not_called()
    stdin.write.assert_not_called()
    assert f"{stage} requires a separate completion provider" in result.error.message
    assert "llm.backend" in result.error.message


async def test_slash_seed_preserves_local_tool_error(offline, tmp_path, ready_interview):
    spawn, stdin = offline
    runtime = create_agent_runtime(cwd=tmp_path)
    old = (await runtime.execute_task_to_result("work")).unwrap().resume_handle
    spawn.reset_mock()
    stdin.reset_mock()
    command = f"/ouroboros:seed {ready_interview}"
    call, final = [m async for m in runtime.execute_task(command, resume_handle=old)]
    assert old.lifecycle_state == "completed"
    assert final.resume_handle.lifecycle_state == "failed"
    assert final.resume_handle.native_session_id == old.native_session_id == "worker"
    assert "returncode" not in await final.resume_handle.observe()
    assert call.tool_name == "ouroboros_generate_seed"
    assert call.data["tool_input"] == {"session_id": ready_interview}
    assert final.is_final and final.is_error
    assert "llm.backend" in final.content and "OUROBOROS_LLM_BACKEND" in final.content
    assert "seed_id" not in final.data
    spawn.assert_not_called()
    stdin.write.assert_not_called()


async def test_explicit_completion_generates_seed(offline, tmp_path, ready_interview):
    spawn, stdin = offline
    runtime = create_agent_runtime(cwd=tmp_path, llm_backend="gemini")
    old = (await runtime.execute_task_to_result("work")).unwrap().resume_handle
    spawn.reset_mock()
    stdin.reset_mock()
    task = (
        await runtime.execute_task_to_result(f"ooo seed {ready_interview}", resume_handle=old)
    ).unwrap()
    assert task.messages[0].resume_handle.runtime_event_type == "tool.started"
    assert task.resume_handle.lifecycle_state == "completed"
    assert "returncode" not in await task.resume_handle.observe()
    assert (await old.observe())["returncode"] == 0
    spawn.assert_awaited_once()
    assert spawn.await_args.args[0] == str(tmp_path / "gemini")
    assert CRITERION in spawn.await_args.args[-1]
    stdin.write.assert_not_called()
    call, final = task.messages
    assert call.tool_name == "ouroboros_generate_seed"
    assert call.data["tool_input"] == {"session_id": ready_interview}
    # The packaged command supplies only the ID. The default client gate warning is advisory.
    assert final.data["missing_client_gates"] and "Client Gate Warning" in final.content
    seed = yaml.safe_load(final.content.split("--- Seed YAML ---")[1])
    assert seed["metadata"]["interview_id"] == ready_interview
    assert seed["metadata"]["seed_id"] == final.data["seed_id"]
    assert seed["goal"] == GOAL


@pytest.mark.parametrize(
    "prompt",
    [
        "Explain ooo seed usage",
        "ooo seed interview_0123456789abcdef",
        'ooo seed "seed_generation requires a separate completion provider"',
    ],
    ids=["ordinary", "missing-session", "missing-session-echoes-guidance"],
)
async def test_ordinary_task_and_missing_session_still_reach_worker(offline, tmp_path, prompt):
    spawn, stdin = offline
    runtime = create_agent_runtime(cwd=tmp_path)
    task = (await runtime.execute_task_to_result(prompt)).unwrap()
    spawn.assert_awaited_once()
    assert spawn.await_args.args[0] == str(tmp_path / "vibe")
    stdin.write.assert_called_once_with(prompt.encode())
    assert task.final_message == "worker answer"
