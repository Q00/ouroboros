"""The opt-in MCP flow uses evidence and preserves the existing session."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ouroboros.bigbang.interview import InterviewState, InterviewStatus
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import (
    GenerateSeedHandler,
    InterviewHandler,
    _plugin_load_state,
    _plugin_save_state,
)
from ouroboros.mcp.tools.evidence_completion import complete_with_evidence
from tests.provisional_helpers import approve_fixture


def _state(score: float) -> InterviewState:
    state = InterviewState(
        interview_id="interview_test", initial_context="Create a report.", ambiguity_score=score
    )
    state.record_answer("What proves completion?", "The report includes a totals table.")
    state.ambiguity_score = score
    return approve_fixture(state)


def _assessment() -> dict:
    return {
        "judgment": "ready",
        "rationale": "Goal and test are stated.",
        "evidence": [
            {"section": "goal", "source": "initial_context", "quote": "Create a report."},
            {
                "section": "acceptance_criterion",
                "source": "round",
                "round_number": 1,
                "quote": "The report includes a totals table.",
            },
        ],
        "uncertainties": [],
        "restatement_offered": True,
        "restatement_taken": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [0.01, 0.9])
async def test_closure_uses_evidence_and_keeps_stability_guard(tmp_path, score):
    state = _state(score)
    await _plugin_save_state(tmp_path, state)
    handler = SimpleNamespace(resolved_state_dir=lambda: tmp_path)
    args = {"session_id": state.interview_id, "answer": "done", "evidence_readiness": _assessment()}
    first = await complete_with_evidence(handler, args)
    assert first.value.meta["completed"] is False
    second = await complete_with_evidence(handler, args)
    assert second.value.meta["completed"] is True
    stored = (await _plugin_load_state(tmp_path, state.interview_id)).value
    assert stored.is_complete and stored.rounds[0].user_response == state.rounds[0].user_response
    assert stored.ambiguity_score == score


@pytest.mark.asyncio
async def test_changed_assessment_and_invalid_assessment_cannot_close(tmp_path):
    state = _state(0.01)
    await _plugin_save_state(tmp_path, state)
    handler = SimpleNamespace(resolved_state_dir=lambda: tmp_path)
    args = {"session_id": state.interview_id, "answer": "done", "evidence_readiness": _assessment()}
    await complete_with_evidence(handler, args)
    args["evidence_readiness"] = None
    failed = await complete_with_evidence(handler, args)
    assert failed.value.meta["readiness"]["outcome"] == "unable_to_assess"
    args["evidence_readiness"] = _assessment()
    assert not (await complete_with_evidence(handler, args)).value.meta["completed"]


@pytest.mark.asyncio
async def test_interview_handler_requires_explicit_done(tmp_path):
    handler = InterviewHandler(data_dir=tmp_path)
    result = await handler.handle(
        {
            "session_id": "interview_test",
            "answer": "more detail",
            "evidence_readiness": _assessment(),
        }
    )
    assert result.is_err


@pytest.mark.asyncio
async def test_plugin_seed_gate_rejects_missing_assessment_even_if_score_low(tmp_path):
    state = _state(0.01)
    await _plugin_save_state(tmp_path, state)
    handler = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    result = await handler.handle({"session_id": state.interview_id, "evidence_readiness": None})
    assert result.is_err
    assert result.error.details["outcome"] == "unable_to_assess"


@pytest.mark.asyncio
async def test_plugin_seed_gate_accepts_ready_with_high_stored_score(tmp_path):
    state = _state(0.9)
    state.status = InterviewStatus.COMPLETED
    await _plugin_save_state(tmp_path, state)
    handler = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    with patch(
        "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal",
        new=AsyncMock(return_value=Result.ok("dispatched")),
    ) as dispatch:
        result = await handler.handle(
            {"session_id": state.interview_id, "evidence_readiness": _assessment()}
        )
    assert result.is_ok
    dispatch.assert_not_called()
    assert result.value.meta["ambiguity_score"] == 0.9
    assert "approve v1" in result.value.content[0].text


@pytest.mark.asyncio
async def test_interview_handler_closes_with_ready_evidence_and_high_score(tmp_path):
    state = _state(0.9)
    await _plugin_save_state(tmp_path, state)
    handler = InterviewHandler(data_dir=tmp_path)
    args = {"session_id": state.interview_id, "answer": "done", "evidence_readiness": _assessment()}
    first = await handler.handle(args)
    assert not first.value.meta["completed"]
    second = await handler.handle(args)
    assert second.value.meta["completed"]
    assert second.value.meta["readiness"]["outcome"] == "ready"
