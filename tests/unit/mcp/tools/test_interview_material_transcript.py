"""Optional first-batch material costs no extra answer and stays outside the transcript."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.answer_provenance import extraction_rounds
from ouroboros.bigbang.interview import InterviewEngine
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler
from ouroboros.mcp.tools.interview_transcript import _format_interview_transcript
from tests.unit.mcp.tools.test_interview_batch_prototype import _proposal


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", [False, True], ids=["omitted", "alongside-answers"])
async def test_optional_material_preserves_the_ordinary_answer_transcript(tmp_path, attach):
    goal = "Build a garden planner."
    answers = ("Community gardeners", "A single plot", "A plan in under a minute")
    proposal = _proposal()
    adapter = SimpleNamespace(
        complete=AsyncMock(return_value=Result.ok(SimpleNamespace(content=proposal)))
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path / "states", model="synthetic")

    # Record the same three answers outside the batch protocol as a control.
    control = (await engine.start_interview(goal, interview_id="ordinary")).value
    for item, answer in zip(json.loads(proposal)["questions"], answers, strict=True):
        recorded = await engine.record_response(control, answer, item["presentation"]["question"])
        assert recorded.is_ok, recorded

    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    start = await handler.handle(
        {"initial_context": goal, "cwd": str(project), "structured_first_batch": True}
    )
    assert start.is_ok, start
    batch = start.value.meta
    items = batch["questions"]
    material = "A garden note mentions winter squash."
    reply = {
        "session_id": batch["session_id"],
        "batch_confirm_digest": batch["batch_digest"],
        "batch_independence_confirmed": True,
        "batch_answers": [
            {"question_id": item["question_id"], "answer": answer}
            for item, answer in zip(items, answers, strict=True)
        ],
    }
    if attach:
        reply.update(inline_material_text=material, inline_material_consent=True)

    result = await handler.handle(reply)
    assert result.is_ok, result
    assert result.value.meta["batch_complete"] is True
    assert result.value.meta["answered_question_ids"] == [q["question_id"] for q in items]
    adapter.complete.assert_awaited_once()

    saved = (await engine.load_state(batch["session_id"])).value
    assert len(saved.rounds) == len(answers)
    assert tuple(r.user_response for r in saved.rounds) == answers
    assert extraction_rounds(saved) == extraction_rounds(control)
    assert _format_interview_transcript(saved) == _format_interview_transcript(control)

    # The host can present excerpts separately only if no question block
    # contains the note. Derive the questions from the ordinary transcript.
    questions = {r.question for r in control.rounds}
    seen = set()
    excerpts = []
    for item in result.value.content:
        matching = {question for question in questions if question in item.text}
        if matching:
            seen.update(matching)
            assert material not in item.text
        else:
            excerpts.append(item.text)
    assert seen == questions
    if attach:
        assert result.value.meta["inline_material_status"] == "ready"
        assert saved.inline_material.text == material
        assert any(material in text for text in excerpts)
    else:
        assert "inline_material_status" not in result.value.meta
        assert saved.inline_material is None
        assert not excerpts
