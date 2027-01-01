"""One proposed batch should preserve the decisions from three separate questions."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.ambiguity import AmbiguityScorer
from ouroboros.bigbang.interview import InterviewEngine
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.seed import ac_texts
from ouroboros.core.types import Result
from ouroboros.interview_adapters import InterviewTurnContext, ReferenceCue, ReferenceOrigin
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler

_QUESTIONS = (
    ("goal", "What should a user see first?", ["A tour", "A dashboard"]),
    ("constraint", "What limit applies?", ["One file", "One device"]),
    ("success", "How can we check the result?", ["A preview", "A receipt"]),
)


async def _seed(root, goal, answers, *, batched):
    project = root / "project"
    project.mkdir(parents=True)
    adapter = AsyncMock()
    engine = InterviewEngine(llm_adapter=adapter, state_dir=root / "states", model="synthetic")
    if batched:
        proposal = [
            {
                "dimension": dimension,
                "presentation": {
                    "question": question,
                    "choices": choices,
                    "direct_input_label": "Or type another answer",
                    "multi_select": False,
                },
                "recommended_index": 1,
                "depends_on": [],
            }
            for dimension, question, choices in _QUESTIONS
        ]
        adapter.complete.return_value = Result.ok(
            SimpleNamespace(content=json.dumps({"questions": proposal}))
        )
        handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=root)
        started = await handler.handle(
            {"initial_context": goal, "structured_first_batch": True, "cwd": str(project)}
        )
        assert started.is_ok, started
        meta = started.value.meta
        # Reverse the submission order so positional matching cannot pass by accident.
        items = [
            {"question_id": q["question_id"], "answer": answer}
            for q, answer in zip(meta["questions"], answers, strict=True)
        ]
        result = await handler.handle(
            {
                "session_id": meta["session_id"],
                "batch_confirm_digest": meta["batch_digest"],
                "batch_independence_confirmed": True,
                "batch_answers": items[::-1],
            }
        )
        assert result.is_ok and result.value.meta["batch_complete"]
        state = (await engine.load_state(meta["session_id"])).value
        assert [r.ambiguity_dimension for r in state.rounds] == [q[0] for q in _QUESTIONS]
    else:
        state = (await engine.start_interview(goal, cwd=str(project))).value
        for (_, question, _), answer in zip(_QUESTIONS, answers, strict=True):
            adapter.complete.return_value = Result.ok(SimpleNamespace(content=question))
            asked = await engine.ask_next_question(state)
            assert asked.is_ok
            recorded = await engine.record_response(state, answer, asked.value)
            assert recorded.is_ok
            assert (await engine.save_state(state)).is_ok
            state = (await engine.load_state(state.interview_id)).value

    assert adapter.complete.await_count == (1 if batched else 3)
    assert [(r.question, r.user_response) for r in state.rounds] == [
        (q[1], answer) for q, answer in zip(_QUESTIONS, answers, strict=True)
    ]

    # Resolve an identical reference after the three decisions to generate
    # both Seeds from recorded requirements without a model extracting them.
    cue = ReferenceCue(
        reference_id="sample", label="Sample layout", origin=ReferenceOrigin.USER_TEXT
    )
    state.merge_turn_context(InterviewTurnContext(references=(cue,)))
    contrast = (await engine.ask_next_question(state)).value
    assert contrast == state.reference_resolutions[0].asked_question
    assert (await engine.record_response(state, "Keep the spacing.", contrast)).is_ok
    assert (await engine.complete_interview(state)).is_ok
    assert (await engine.save_state(state)).is_ok
    state = (await engine.load_state(state.interview_id)).value
    score = AmbiguityScorer(llm_adapter=adapter, model="synthetic").parse_score_response(
        '{"goal_clarity_score":0.95,"constraint_clarity_score":0.95,"success_criteria_clarity_score":0.95}'
    )
    generator = SeedGenerator(llm_adapter=adapter, model="synthetic", output_dir=root / "seeds")
    generated = await generator.generate(state, score)
    assert generated.is_ok, generated
    assert adapter.complete.await_count == (1 if batched else 3)
    return generated.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("goal", "first", "last"),
    [
        (
            "I have an idea for a planning tool.",
            "The planner must open on today's tasks.",
            "Completed tasks must be visible after reopening.",
        ),
        (
            "Build a performance report for maintainers.",
            "The report must show regressions by subsystem.",
            "Each regression must link to the responsible commit.",
        ),
        (
            "Improve onboarding for nontechnical users.",
            "The first screen must show a worked example.",
            "A user must be able to replay the introduction.",
        ),
    ],
    ids=["product-idea", "maintainer-report", "onboarding"],
)
async def test_batch_preserves_individual_seed_requirements(tmp_path, goal, first, last):
    limit = "The tool must not require a network connection."
    answers = (first, limit, last)
    serial = await _seed(tmp_path / "serial", goal, answers, batched=False)
    batch = await _seed(tmp_path / "batch", goal, answers, batched=True)
    assert serial.goal == goal
    assert serial.constraints == (limit,)
    assert list(ac_texts(serial.acceptance_criteria)) == [first, last]
    # The two runs get their own identities and timestamps.
    volatile = {"metadata": {"interview_id", "seed_id", "created_at"}}
    assert batch.model_dump(exclude=volatile) == serial.model_dump(exclude=volatile)
