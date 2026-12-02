"""A single opt-in question survives the real MCP engine's persisted round trip."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.answer_provenance import extraction_rounds
from ouroboros.bigbang.interview import InterviewEngine
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import InterviewHandler


@pytest.mark.asyncio
async def test_structured_first_question_resume_and_single_selection(tmp_path):
    adapter = SimpleNamespace(
        complete=AsyncMock(
            side_effect=[
                Result.ok(
                    SimpleNamespace(
                        content='{"question":"Who is this for?","choices":["Gardeners","Doctors"],"direct_input_label":"Or type your own answer"}'
                    )
                ),
                Result.ok(SimpleNamespace(content="What should it do?")),
            ]
        )
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    start = await handler.handle(
        {
            "initial_context": "Build a useful tool",
            "structured_first_question": True,
            "cwd": str(tmp_path),
        }
    )
    assert start.is_ok and not start.value.is_error
    sid = start.value.meta["session_id"]
    assert start.value.meta["first_question_presentation"]["choices"] == ["Gardeners", "Doctors"]
    assert adapter.complete.await_count == 1
    resumed = await handler.handle({"session_id": sid})
    assert resumed.is_ok
    assert (
        resumed.value.meta["first_question_presentation"]
        == start.value.meta["first_question_presentation"]
    )
    assert adapter.complete.await_count == 1
    answered = await handler.handle(
        {
            "session_id": sid,
            "selected_first_choice": 1,
            "last_question": "Who? 1. Gardeners 2. Doctors",
        }
    )
    assert answered.is_ok
    loaded = await engine.load_state(sid)
    assert loaded.is_ok
    first = loaded.value.rounds[0]
    assert first.user_response == "[from-user] Gardeners"
    assert first.question == "Who is this for?"
    projected = extraction_rounds(loaded.value)[0]
    assert "Doctors" not in str(projected)
    seed_context = SeedGenerator._build_interview_context(
        object.__new__(SeedGenerator), loaded.value
    )
    assert "Gardeners" in seed_context
    assert "Doctors" not in seed_context
    assert first.first_question_presentation.choices == ("Gardeners", "Doctors")


@pytest.mark.asyncio
async def test_malformed_structured_output_does_not_show_raw_json(tmp_path):
    adapter = SimpleNamespace(
        complete=AsyncMock(
            return_value=Result.ok(SimpleNamespace(content='{"secret":"synthetic"}'))
        )
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    result = await handler.handle(
        {
            "initial_context": "Build a useful tool",
            "structured_first_question": True,
            "cwd": str(tmp_path),
        }
    )
    assert "synthetic" not in str(result)
    assert result.is_err or result.value.is_error


@pytest.mark.asyncio
async def test_free_text_answer_retains_only_user_answer(tmp_path):
    adapter = SimpleNamespace(
        complete=AsyncMock(
            side_effect=[
                Result.ok(
                    SimpleNamespace(
                        content='{"question":"Who is this for?","choices":["Gardeners","Doctors"],"direct_input_label":"Or type your own answer"}'
                    )
                ),
                Result.ok(SimpleNamespace(content="What should it do?")),
            ]
        )
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    start = await handler.handle(
        {
            "initial_context": "Build a useful tool",
            "structured_first_question": True,
            "cwd": str(tmp_path),
        }
    )
    sid = start.value.meta["session_id"]
    result = await handler.handle({"session_id": sid, "answer": "[from-user] Teachers"})
    assert result.is_ok
    loaded = await engine.load_state(sid)
    first = extraction_rounds(loaded.value)[0]
    assert first.question == "Who is this for?"
    assert first.answer == "[from-user] Teachers"
    assert "Gardeners" not in str(first) and "Doctors" not in str(first)


@pytest.mark.asyncio
async def test_invalid_number_preserves_pending_round(tmp_path):
    adapter = SimpleNamespace(
        complete=AsyncMock(
            return_value=Result.ok(
                SimpleNamespace(
                    content='{"question":"Who is this for?","choices":["Gardeners","Doctors"],"direct_input_label":"Or type your own answer"}'
                )
            )
        )
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    start = await handler.handle(
        {
            "initial_context": "Build a useful tool",
            "structured_first_question": True,
            "cwd": str(tmp_path),
        }
    )
    sid = start.value.meta["session_id"]
    result = await handler.handle({"session_id": sid, "selected_first_choice": 3})
    assert result.is_err
    loaded = await engine.load_state(sid)
    assert loaded.value.rounds[0].user_response is None
    assert loaded.value.rounds[0].first_question_presentation is not None
    assert adapter.complete.await_count == 1


@pytest.mark.asyncio
async def test_opt_in_rejected_in_plugin_mode_before_dispatch(tmp_path):
    adapter = SimpleNamespace(complete=AsyncMock())
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(
        interview_engine=engine,
        llm_adapter=adapter,
        data_dir=tmp_path,
        agent_runtime_backend="opencode",
        opencode_mode="plugin",
    )
    result = await handler.handle(
        {"initial_context": "Build a useful tool", "structured_first_question": True}
    )
    assert result.is_err
    assert adapter.complete.await_count == 0
    assert not list(tmp_path.glob("interview_*.json"))


@pytest.mark.parametrize(
    "content",
    [
        '{"question":"Who?","choices":["one","one"],"direct_input_label":"Other"}',
        '{"question":"Who?","choices":["1","2"],"direct_input_label":"Other"}',
        '{"question":"Who?\n1. x","choices":["x","y"],"direct_input_label":"Other"}',
        '{"question":"Who?","choices":["one","two"],"direct_input_label":"Other","unexpected":true}',
        '{"question":"Who?","choices":["one"],"direct_input_label":"Other"}',
    ],
)
@pytest.mark.asyncio
async def test_invalid_presentations_are_not_accepted_or_exposed(tmp_path, content):
    adapter = SimpleNamespace(
        complete=AsyncMock(return_value=Result.ok(SimpleNamespace(content=content)))
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    result = await handler.handle(
        {
            "initial_context": "Build a useful tool",
            "structured_first_question": True,
            "cwd": str(tmp_path),
        }
    )
    assert result.is_err or result.value.is_error
    assert content not in str(result)
    assert adapter.complete.await_count == 1


@pytest.mark.asyncio
async def test_legacy_start_remains_plain_question(tmp_path):
    adapter = SimpleNamespace(
        complete=AsyncMock(return_value=Result.ok(SimpleNamespace(content="Who is it for?")))
    )
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="synthetic")
    handler = InterviewHandler(interview_engine=engine, llm_adapter=adapter, data_dir=tmp_path)
    handler._create_interview_engine = lambda: (engine, adapter)
    result = await handler.handle({"initial_context": "Build a useful tool", "cwd": str(tmp_path)})
    assert result.is_ok
    assert "first_question_presentation" not in result.value.meta
    assert "Who is it for?" in result.value.content[0].text
    assert adapter.complete.await_count == 1
