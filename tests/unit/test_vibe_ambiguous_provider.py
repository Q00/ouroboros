"""Project local interview refusals through Vibe without a worker or a session store."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from ouroboros.bigbang.interview import InterviewRound, InterviewState
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler, _load_state_ambiguity_score
from ouroboros.mcp.types import ContentType, MCPContentItem
from ouroboros.orchestrator.adapter import AgentMessage, RuntimeHandle
from ouroboros.orchestrator.command_dispatcher import CodexCommandDispatcher
from ouroboros.orchestrator.interview_session import INTERVIEW_SESSION_METADATA_KEY
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.runtime_message_projection import project_runtime_message
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

SESSION = "interview_0123456789abcdef"
DONE = 'ooo interview "done"'


def _gate(rounds=2, score=None):
    # Starting the interview opens round one. The last question is still pending.
    state = InterviewState(
        interview_id=SESSION,
        ambiguity_score=score,
        rounds=[
            InterviewRound(
                round_number=n,
                question=f"Question {n}?",
                user_response="Local files" if n < rounds else None,
            )
            for n in range(1, rounds + 1)
        ],
    )
    return InterviewHandler._ambiguity_gate_response(
        SESSION, _load_state_ambiguity_score(state), state=state, is_brownfield=False
    ).unwrap()


@pytest.fixture
def handle():
    return RuntimeHandle(
        backend="vibe_cli",
        native_session_id="worker",
        metadata={INTERVIEW_SESSION_METADATA_KEY: SESSION, "runtime_event_type": "run.completed"},
    )


@pytest.fixture(params=["factory", "direct"])
def build_runtime(request, tmp_path, monkeypatch):
    spawn = AsyncMock(side_effect=AssertionError("Unexpected worker launch"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    def build(reply, backend="deferred"):
        options = {
            "cwd": tmp_path,
            "cli_path": tmp_path / "vibe",
            "llm_backend": backend,
            "permission_mode": "default",
        }
        respond = AsyncMock(return_value=Result.ok(reply))
        if request.param == "factory":
            server = Mock(call_tool=respond)
            monkeypatch.setattr(CodexCommandDispatcher, "_get_server", lambda _self: server)
            return create_agent_runtime(backend="vibe", **options)
        runtime = VibeCliRuntime(**options)
        runtime._builtin_mcp_handlers = {"ouroboros_interview": Mock(handle=respond)}
        return runtime

    yield build
    spawn.assert_not_called()


@pytest.mark.parametrize("rounds", [2, 3])
async def test_unscored_close_is_a_recoverable_local_failure(build_runtime, handle, rounds):
    reply = _gate(rounds)
    assert not reply.is_error
    runtime = build_runtime(reply)
    call, final = [m async for m in runtime.execute_task(DONE, resume_handle=handle)]
    assert call.tool_name == "ouroboros_interview"
    assert call.data["tool_input"]["session_id"] == SESSION
    assert not call.resume_handle.is_terminal
    assert final.is_final and final.is_error and final.data["recoverable"] is True
    assert "llm.backend" in final.content and final.content.endswith(reply.text_content)
    assert final.data["interview_reasoning"] == reply.meta["interview_reasoning"]
    assert final.data["seed_ready"] is False and final.data["ambiguity_score"] is None
    assert final.resume_handle.metadata[INTERVIEW_SESSION_METADATA_KEY] == SESSION
    assert final.resume_handle.native_session_id == handle.native_session_id
    assert final.resume_handle.runtime_event_type == "run.failed"
    assert project_runtime_message(final).runtime_signal == "session_failed"
    assert handle.runtime_event_type == "run.completed"

    # The result wrapper must report the same failure even with different display text.
    translated = MCPContentItem(type=ContentType.TEXT, text="다음 질문")
    rebuilt = build_runtime(replace(reply, content=(translated,)))
    result = await rebuilt.execute_task_to_result(DONE, resume_handle=handle)
    assert result.is_err and "llm.backend" in result.error.message


@pytest.mark.parametrize(
    ("backend", "rounds", "score"),
    [("deferred", 1, None), ("deferred", 3, 0.55), ("gemini", 3, None)],
    ids=["no-answers", "scored-refusal", "configured-provider"],
)
async def test_other_refusals_remain_successful(build_runtime, handle, backend, rounds, score):
    reply = _gate(rounds, score)
    runtime = build_runtime(reply, backend)
    task = (await runtime.execute_task_to_result(DONE, resume_handle=handle)).unwrap()
    assert task.final_message == reply.text_content
    assert task.messages[-1].data["ambiguity_score"] == score
    assert task.resume_handle.runtime_event_type == "run.completed"


async def test_missing_score_field_is_not_an_explicit_null(build_runtime, handle):
    reply = _gate()
    meta = {key: value for key, value in reply.meta.items() if key != "ambiguity_score"}
    runtime = build_runtime(replace(reply, meta=meta))
    task = (await runtime.execute_task_to_result(DONE, resume_handle=handle)).unwrap()
    assert task.final_message == reply.text_content
    assert task.resume_handle.runtime_event_type == "run.completed"


@pytest.mark.parametrize(
    ("prompt", "phase", "score", "ready"),
    [
        ("ooo interview", "resume_pending", None, False),
        ('ooo interview "Local files"', "answer", None, None),
        (DONE, "completion_stability_check", 0.0, False),
        (DONE, "complete", 0.0, True),
    ],
)
async def test_other_interview_phases_keep_their_status(
    build_runtime, handle, prompt, phase, score, ready
):
    # Use identical refusal text to ensure only structured fields affect the status.
    reply = _gate()
    meta = {
        **reply.meta,
        "seed_ready": ready,
        "ambiguity_score": score,
        "interview_reasoning": {
            **reply.meta["interview_reasoning"],
            "phase": phase,
            "ambiguity_score": score,
        },
    }
    runtime = build_runtime(replace(reply, meta=meta))
    task = (await runtime.execute_task_to_result(prompt, resume_handle=handle)).unwrap()
    assert task.final_message == reply.text_content
    assert task.messages[-1].data["interview_reasoning"] == meta["interview_reasoning"]
    assert task.resume_handle.runtime_event_type == "run.completed"


@pytest.mark.parametrize(
    ("prompt", "score", "failed"),
    [(DONE, None, True), (DONE, 0.1, False), ("ooo run seed.yaml", None, False)],
)
async def test_result_only_dispatch_uses_resolved_tool(tmp_path, handle, prompt, score, failed):
    reply = _gate(score=score)
    final = AgentMessage(
        type="result",
        content=reply.text_content,
        data={"subtype": "success", **reply.meta},
        resume_handle=handle,
    )
    dispatch = AsyncMock(return_value=(final,))
    runtime = VibeCliRuntime(
        cwd=tmp_path, cli_path=tmp_path / "vibe", llm_backend="deferred", skill_dispatcher=dispatch
    )
    (result,) = [m async for m in runtime.execute_task(prompt, resume_handle=handle)]
    dispatch.assert_awaited_once()
    assert result.is_error is failed
    assert result.resume_handle.runtime_event_type == ("run.failed" if failed else "run.completed")
    assert handle.runtime_event_type == "run.completed"
    if failed:
        assert result.data["recoverable"] and "llm.backend" in result.content
