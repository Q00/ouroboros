"""Compare decisions in real, reference-aware Seeds from two interview transcripts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.ambiguity import AmbiguityScorer
from ouroboros.bigbang.interview import InterviewEngine
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.requirement_candidate import evaluate_promotion
from ouroboros.core.seed import ac_texts
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler

_GOAL = "Build a report exporter."
_CHOICES = ("Reports must support CSV.", "Reports must support XML.", "Reports must support PDF.")
_CLARITY = json.dumps(
    {
        "goal_clarity_score": 0.95,
        "constraint_clarity_score": 0.95,
        "success_criteria_clarity_score": 0.95,
    }
)


async def _interview(root, selection=None):
    project = root / "project"
    project.mkdir(parents=True)
    if selection is None:
        replies = [
            "Should reports support CSV?",
            "Should reports support XML?",
            "Should reports support PDF?",
            _CLARITY,  # The planner also scores the third answer.
        ]
        answers = [
            {"answer": "Yes. Reports must support CSV."},
            {"answer": "No."},
            {"answer": "Yes. Reports must support PDF."},
        ]
    else:
        question = {
            "question": "Which formats are required? Select all that apply.",
            "choices": _CHOICES,
            "direct_input_label": "Or type your own answer",
            "multi_select": True,
        }
        replies = [json.dumps(question)]
        answers = [dict(selection)]

    adapter = SimpleNamespace(
        complete=AsyncMock(side_effect=[Result.ok(SimpleNamespace(content=r)) for r in replies])
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=root / "states", model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=root)
    started = await handler.handle(
        {
            "initial_context": _GOAL,
            "structured_first_question": selection is not None,
            "multi_select_first_question": selection is not None,
            "cwd": str(project),
        }
    )
    assert started.is_ok, started
    sid = started.value.meta["session_id"]
    # Resolve the same user-supplied reference in both sessions. This selects
    # the deterministic Seed path without supplying any export requirements.
    answers[-1]["references"] = [
        {"reference_id": "sample", "label": "Sample report", "origin": "user_text"}
    ]
    for answer in answers:
        result = await handler.handle({"session_id": sid, **answer})
        assert result.is_ok, result

    state = (await engine.load_state(sid)).value
    contrast = state.rounds[-1].question
    assert state.reference_resolutions[0].asked_question == contrast
    recorded = await engine.record_response(state, "Keep the layout, not the palette.", contrast)
    assert recorded.is_ok, recorded
    assert (await engine.complete_interview(state)).is_ok
    assert (await engine.save_state(state)).is_ok
    return (await engine.load_state(sid)).value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection",
    [{"selected_first_choices_text": "a,c"}, {"selected_first_choices": [1, 3]}],
    ids=["text", "indices"],
)
async def test_one_multi_select_preserves_three_explicit_yes_no_decisions(tmp_path, selection):
    separate = await _interview(tmp_path / "separate")
    together = await _interview(tmp_path / "together", selection)
    assert (len(separate.rounds), len(together.rounds)) == (4, 2)
    assert together.rounds[0].first_question_selected_indices == (1, 3)
    assert together.rounds[0].first_question_presentation.choices == _CHOICES

    adapter = AsyncMock()
    adapter.complete.side_effect = AssertionError("Seed extraction must not call a model")
    score = AmbiguityScorer(llm_adapter=adapter, model="synthetic").parse_score_response(_CLARITY)
    generator = SeedGenerator(llm_adapter=adapter, model="synthetic", output_dir=tmp_path / "seeds")
    decisions = []
    for state in (separate, together):
        result = await generator.generate(state, score)
        assert result.is_ok, result
        assert result.value.goal == _GOAL
        assert not result.value.constraints
        promoted = evaluate_promotion(state.requirement_distillation).promoted
        assert all("XML" not in candidate.text for candidate in promoted)
        decisions.append(ac_texts(result.value.acceptance_criteria))
    adapter.complete.assert_not_awaited()

    # The reference path preserves answers verbatim. Compare the actual
    # requirements inside those two encodings, including order and cardinality.
    individual, (combined,) = decisions
    affirmative = [answer.removeprefix("Yes. ") for answer in individual]
    selected = json.loads(combined.removeprefix("[from-user] Selected options (JSON): "))
    assert affirmative == selected == ["Reports must support CSV.", "Reports must support PDF."]
