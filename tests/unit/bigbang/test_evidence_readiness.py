"""Deterministic checks for the opt-in evidence readiness rubric."""

from copy import deepcopy

import pytest

from ouroboros.bigbang.evidence_readiness import assess_readiness
from ouroboros.bigbang.interview import InterviewState
from tests.provisional_helpers import approve_fixture


def _state(score: float | None = None) -> InterviewState:
    state = InterviewState(
        interview_id="old-session", initial_context="Create a report.", ambiguity_score=score
    )
    state.record_answer("What proves completion?", "The report includes a totals table.")
    # Recording an answer intentionally invalidates the historical score.
    # Restore the fixture's score so these cases really test score independence.
    state.ambiguity_score = score
    return approve_fixture(state)


def _assessment() -> dict:
    return {
        "judgment": "ready",
        "rationale": "The goal and observable outcome are stated.",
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
        "model_inferences": ["A table may be useful"],
    }


@pytest.mark.parametrize("score", [None, 0.0, 0.2, 0.21, 0.99])
def test_score_never_controls_evidence_judgment(score: float | None) -> None:
    state = _state(score)
    assert state.ambiguity_score == score
    result = assess_readiness(state, _assessment())
    assert result["outcome"] == "ready"
    assert result["intent_provenance"]["model_inferences"] == ["A table may be useful"]
    assert not result["intent_provenance"]["restatement_taken"]


def test_missing_and_malformed_assessments_are_unknown() -> None:
    for raw in (None, {}, {"judgment": "ready"}):
        assert assess_readiness(_state(0.01), raw)["outcome"] == "unable_to_assess"


def test_blocking_uncertainty_and_opposing_judgment_override_low_score() -> None:
    request = _assessment()
    request["uncertainties"] = [{"description": "Audience unknown", "blocking": True}]
    assert assess_readiness(_state(0.01), request)["outcome"] == "not_ready"
    request["judgment"] = "unable_to_assess"
    assert assess_readiness(_state(0.01), request)["outcome"] == "unable_to_assess"


def test_invented_quote_and_assumption_are_not_user_evidence() -> None:
    state = _state()
    state.rounds[0].provenance = "assumption"
    assert assess_readiness(state, _assessment())["outcome"] in {"not_ready", "unable_to_assess"}
    state.rounds[0].provenance = "user"
    request = _assessment()
    request["evidence"][1]["quote"] = "The report is secure"
    assert assess_readiness(state, request)["outcome"] == "not_ready"


def test_restatement_and_summary_safeguards() -> None:
    request = _assessment()
    request["restatement_offered"] = False
    assert assess_readiness(_state(), request)["outcome"] == "not_ready"
    state = _state()
    state.initial_context = "Create a report." + ("x" * 100000)
    assert assess_readiness(state, _assessment())["outcome"] in {"not_ready", "unable_to_assess"}


def test_old_json_session_is_usable_and_assessment_does_not_mutate() -> None:
    state = InterviewState.model_validate_json(_state(0.8).model_dump_json())
    original = deepcopy(state.model_dump())
    result = assess_readiness(state, _assessment())
    assert result == assess_readiness(state, _assessment())
    assert result["outcome"] == "ready"
    assert state.model_dump() == original


@pytest.mark.asyncio
async def test_generator_ready_high_score_uses_approved_scope_and_unsafe_low_score_cannot_generate(
    tmp_path,
):
    from unittest.mock import AsyncMock, MagicMock, patch

    from ouroboros.bigbang.seed_generator import SeedGenerator
    from ouroboros.core.errors import ProviderError
    from ouroboros.core.types import Result
    from ouroboros.mcp.tools.authoring_handlers import GenerateSeedHandler

    generator = SeedGenerator(llm_adapter=MagicMock(), output_dir=tmp_path)
    helper = GenerateSeedHandler()
    high = helper._build_ambiguity_score_from_value(0.9)
    low = helper._build_ambiguity_score_from_value(0.01)
    with patch.object(
        SeedGenerator,
        "_extract_requirements",
        new=AsyncMock(return_value=Result.err(ProviderError("offline sentinel"))),
    ) as extract:
        from ouroboros.bigbang.interview import InterviewStatus

        completed = _state()
        completed.status = InterviewStatus.COMPLETED
        result = await generator.generate(completed, high, evidence_readiness=_assessment())
        assert result.is_ok
        assert result.value.goal == completed.provisional_results[-1]["content"]["picture"]
        extract.assert_not_awaited()
        bad = _assessment()
        bad["uncertainties"] = [{"description": "Outcome disputed", "blocking": True}]
        result = await generator.generate(_state(), low, force=True, evidence_readiness=bad)
        assert result.is_err and result.error.details["outcome"] == "not_ready"
        extract.assert_not_awaited()


def test_changed_negated_transcript_requires_fresh_scope_confirmation() -> None:
    """A changed negated transcript cannot reuse approval of a previous scope."""
    state = _state()
    state.rounds[0].user_response = "The report includes a totals table is NOT a requirement."
    request = _assessment()
    request["evidence"][1]["quote"] = "The report includes a totals table"
    assert assess_readiness(state, request)["outcome"] == "not_ready"
