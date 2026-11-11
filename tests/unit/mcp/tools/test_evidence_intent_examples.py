"""Offline examples of intent provenance across the evidence closure API.

The interviewer's questions are scripted here; these tests do not establish
that an arbitrary model will follow the interviewing instructions.
"""

import pytest

from ouroboros.bigbang.interview import InterviewState
from ouroboros.mcp.tools.authoring_handlers import (
    InterviewHandler,
    _plugin_load_state,
    _plugin_save_state,
    get_client_gate_status,
)
from tests.provisional_helpers import approve_fixture


@pytest.mark.asyncio
@pytest.mark.parametrize("restated", [True, False])
async def test_scripted_interview_preserves_intent_and_does_not_require_repeated_questions(
    tmp_path, restated: bool
) -> None:
    state = InterviewState(
        interview_id="interview_intent_example",
        initial_context="Help me understand monthly spending.",
    )
    state.record_answer(
        "A table or chart could help; which output, or another, do you want?",
        "I want a table showing spending by category.",
    )
    state.record_answer("What would make it useful?", "Include a monthly total.")
    question = "Would you like to state the outcome in your own words, or continue?"
    answer = (
        "I want a monthly table of spending by category and the total."
        if restated
        else "Continue with what I already said."
    )
    state.record_answer(question, answer)
    approve_fixture(state)
    await _plugin_save_state(tmp_path, state)
    handler = InterviewHandler(data_dir=tmp_path)
    goal_quote = answer if restated else "I want a table showing spending by category."
    assessment = {
        "judgment": "ready",
        "rationale": "The user described the result and a check.",
        "evidence": [
            {
                "section": "goal",
                "source": "round",
                "round_number": 3 if restated else 1,
                "quote": goal_quote,
            },
            {
                "section": "acceptance_criterion",
                "source": "round",
                "round_number": 2,
                "quote": "Include a monthly total.",
            },
        ],
        "uncertainties": [],
        "restatement_offered": True,
        "restatement_taken": restated,
        "model_inferences": ["A chart might also be useful."],
    }
    args = {"session_id": state.interview_id, "answer": "done", "evidence_readiness": assessment}
    first = await handler.handle(args)
    second = await handler.handle(args)

    assert not first.value.meta["completed"]
    assert second.value.meta["completed"]
    provenance = second.value.meta["readiness"]["intent_provenance"]
    assert provenance["user_stated_goal"] == [goal_quote]
    assert provenance["model_inferences"] == ["A chart might also be useful."]
    assert provenance["restatement_taken"] is restated
    stored = (await _plugin_load_state(tmp_path, state.interview_id)).value
    assert [(r.question, r.user_response) for r in stored.rounds] == [
        (r.question, r.user_response) for r in state.rounds
    ]
    # Readiness and an offered/restated goal are not client gate approval.
    assert "restate_goal_approved" in get_client_gate_status({})["missing_client_gates"]


@pytest.mark.asyncio
async def test_no_offered_opportunity_cannot_produce_ready(tmp_path) -> None:
    state = InterviewState(interview_id="interview_no_offer", initial_context="Make a report.")
    state.record_answer("How can it be checked?", "Include a totals table.")
    await _plugin_save_state(tmp_path, state)
    result = await InterviewHandler(data_dir=tmp_path).handle(
        {
            "session_id": state.interview_id,
            "answer": "done",
            "evidence_readiness": {
                "judgment": "ready",
                "rationale": "Two requirements stated.",
                "evidence": [
                    {"section": "goal", "source": "initial_context", "quote": "Make a report."},
                    {
                        "section": "acceptance_criterion",
                        "source": "round",
                        "round_number": 1,
                        "quote": "Include a totals table.",
                    },
                ],
                "uncertainties": [],
                "restatement_offered": False,
                "restatement_taken": False,
            },
        },
    )
    assert result.value.meta["readiness"]["outcome"] == "not_ready"
    assert not result.value.meta["completed"]
