"""An interview question carries no subagent panel unless the caller asks for one."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ouroboros.bigbang.interview import InterviewRound, InterviewState, InterviewStatus
from ouroboros.config import get_question_advisory_mode
from ouroboros.config.loader import _load_env_file
from ouroboros.core.types import Result
from ouroboros.gui.interview_assist import RecordingInterviewHandler
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler
from ouroboros.mcp.tools.fanout import FanoutRegistry
from tests.unit.mcp.tools.test_interview_lateral_review_advisory import _score


def _handler(tmp_path: Path) -> InterviewHandler:
    state = InterviewState(
        interview_id="interview_on_demand",
        initial_context="Build a video tool",
        rounds=[InterviewRound(round_number=1, question="What format?")],
    )
    engine = MagicMock()
    engine.state_dir = tmp_path
    engine.load_state = AsyncMock(return_value=Result.ok(state))
    engine.save_state = AsyncMock(return_value=MagicMock(is_err=False))
    handler = InterviewHandler(
        interview_engine=engine,
        llm_adapter=MagicMock(),
        fanout_registry=FanoutRegistry(tmp_path / "fanout"),
    )
    handler._emit_event_bg = MagicMock()
    return handler


@pytest.mark.asyncio
async def test_a_question_carries_no_panel_by_default(tmp_path: Path) -> None:
    result = await _handler(tmp_path).handle({"session_id": "interview_on_demand"})

    response = result.unwrap()
    assert response.meta["question_advisory_delivery_mode"] == "on_demand"
    assert "question_advisory_subagents" not in response.meta
    assert "Host action" not in response.content[0].text
    assert "What format?" in response.content[0].text
    assert not (tmp_path / "fanout").exists()


@pytest.mark.asyncio
async def test_the_caller_can_ask_for_the_pending_questions_panel(tmp_path: Path) -> None:
    result = await _handler(tmp_path).handle(
        {"session_id": "interview_on_demand", "question_advisory": True}
    )

    response = result.unwrap()
    assert response.meta["question_advisory_subagents"]
    assert response.meta["question_advisory_fanout_id"]
    assert response.content[0].text.index("What format?") < response.content[0].text.index(
        "Host action"
    )


@pytest.mark.asyncio
async def test_an_answer_that_crosses_a_milestone_starts_no_review(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    engine = handler.interview_engine
    state = (await engine.load_state("interview_on_demand")).unwrap()
    state.rounds[:] = [
        InterviewRound(round_number=1, question="Q1?", user_response="A1"),
        InterviewRound(round_number=2, question="Q2?", user_response="A2"),
        InterviewRound(round_number=3, question="Q3?"),
    ]

    async def record(state: InterviewState, user_response: str, question: str) -> Result:
        state.rounds.append(
            InterviewRound(round_number=3, question=question, user_response=user_response)
        )
        return Result.ok(state)

    engine.record_response = AsyncMock(side_effect=record)
    engine.ask_next_question = AsyncMock(return_value=Result.ok("What edge case remains?"))
    handler._score_interview_state = AsyncMock(return_value=_score(0.35))

    result = await handler.handle({"session_id": "interview_on_demand", "answer": "A3"})

    response = result.unwrap()
    assert response.meta["milestone"] == "progress"
    assert "lateral_review_required" not in response.meta
    assert "question_advisory_subagents" not in response.meta
    assert "What edge case remains?" in response.content[0].text


@pytest.mark.asyncio
async def test_the_console_still_receives_the_code_fact_request(tmp_path: Path) -> None:
    recorder = RecordingInterviewHandler(_handler(tmp_path))

    await recorder.handle({"session_id": "interview_on_demand"})

    request = recorder.code_request("interview_on_demand")
    assert request is not None
    assert request["question"] == "What format?"


def test_a_project_env_file_cannot_turn_the_panel_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OUROBOROS_QUESTION_ADVISORY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("OUROBOROS_QUESTION_ADVISORY=every_question\n", encoding="utf-8")

    _load_env_file(env_file, trusted=False)

    assert "OUROBOROS_QUESTION_ADVISORY" not in os.environ
    assert get_question_advisory_mode() == "on_demand"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("every_question", "every_question"), ("on_demand", "on_demand"), ("typo", "on_demand")],
)
def test_the_environment_selects_the_mode(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    monkeypatch.setenv("OUROBOROS_QUESTION_ADVISORY", value)
    assert get_question_advisory_mode() == expected


@pytest.mark.asyncio
async def test_a_question_the_host_asked_itself_gets_the_panel(tmp_path: Path) -> None:
    """A ``parent_question_required`` hand-off leaves the question unrecorded."""
    handler = _handler(tmp_path)
    engine = handler.interview_engine
    state = (await engine.load_state("interview_on_demand")).unwrap()
    state.rounds.clear()
    engine.ask_next_question = AsyncMock(return_value=Result.ok("Which operating system?"))
    request = {
        "session_id": "interview_on_demand",
        "question_advisory": True,
        "last_question": "Which output format?",
    }

    response = (await handler.handle(request)).unwrap()
    later = (await handler.handle({"session_id": "interview_on_demand"})).unwrap()

    engine.ask_next_question.assert_not_awaited()
    engine.save_state.assert_awaited()
    assert response.meta["question_advisory_subagents"]
    assert "Which output format?" in response.content[0].text
    assert [entry.question for entry in state.rounds] == ["Which output format?"]
    assert "Which output format?" in later.content[0].text
    assert "question_advisory_subagents" not in later.meta


@pytest.mark.asyncio
async def test_advice_on_a_question_after_completion_leaves_the_interview_complete(
    tmp_path: Path,
) -> None:
    handler = _handler(tmp_path)
    engine = handler.interview_engine
    state = (await engine.load_state("interview_on_demand")).unwrap()
    state.rounds[-1].user_response = "answered"
    state.status = InterviewStatus.COMPLETED
    before = state.model_dump()
    engine.ask_next_question = AsyncMock(side_effect=AssertionError("must not generate"))

    response = await handler.handle(
        {
            "session_id": "interview_on_demand",
            "question_advisory": True,
            "last_question": "May the tool delete files?",
        }
    )

    assert "May the tool delete files?" in response.unwrap().content[0].text
    assert response.unwrap().meta["question_advisory_subagents"]
    assert state.model_dump() == before


@pytest.mark.asyncio
async def test_a_plugin_child_advises_on_the_question_the_user_sees(tmp_path: Path) -> None:
    engine = MagicMock()
    engine.state_dir = tmp_path
    handler = InterviewHandler(
        interview_engine=engine,
        event_store=AsyncMock(),
        agent_runtime_backend="opencode",
        opencode_mode="plugin",
    )
    started = await handler.handle({"initial_context": "Build a video tool"})
    request = {"session_id": started.unwrap().meta["session_id"], "question_advisory": True}

    unnamed = await handler.handle(request)
    advised = await handler.handle({**request, "last_question": "Which codec matters most?"})
    resumed = await handler.handle({"session_id": request["session_id"]})

    assert unnamed.is_err and "last_question" in str(unnamed.error)
    prompt = advised.unwrap().meta["_subagent"]["prompt"]
    assert "## Pending Question\nWhich codec matters most?" in prompt
    assert "Question-first Advisory" in prompt
    assert "Continue the interview." not in prompt
    # One request changes neither the interview nor the next call.
    later = resumed.unwrap().meta["_subagent"]["prompt"]
    assert "Which codec" not in later and "Question-first Advisory" not in later


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
async def test_plugin_advice_does_not_use_up_the_next_reference_question(
    tmp_path: Path, named: bool
) -> None:
    engine = MagicMock()
    engine.state_dir = tmp_path
    handler = InterviewHandler(
        interview_engine=engine,
        event_store=AsyncMock(),
        agent_runtime_backend="opencode",
        opencode_mode="plugin",
    )
    references = [
        {"reference_id": name.lower(), "label": name, "origin": "user_text"}
        for name in ("Linear", "Trello")
    ]
    started = await handler.handle({"initial_context": "Build a tracker", "references": references})
    session = {"session_id": started.unwrap().meta["session_id"]}

    async def turn(**arguments: object) -> str:
        result = await handler.handle({**session, **arguments})
        return result.unwrap().meta["_subagent"]["prompt"]

    first = await turn(answer="A tracker for small teams", last_question="What is it?")
    assert "Linear" in first and "Trello" not in first.split("Linear", 1)[1][:200]
    state_file = next(tmp_path.glob("interview_*.json"))
    before = json.loads(state_file.read_text())["reference_resolutions"]

    question = "What about Linear should it copy?"
    asked = {"last_question": question} if named else {}
    advice = await handler.handle({**session, "question_advisory": True, **asked})

    assert advice.is_ok is named
    assert json.loads(state_file.read_text())["reference_resolutions"] == before
    assert "Trello" in await turn(answer="Its speed", last_question=question)
