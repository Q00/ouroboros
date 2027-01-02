"""Regression coverage for the host's approved Restate-to-Seed handoff."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from ouroboros.bigbang.interview import InterviewRound, InterviewState, InterviewStatus
from ouroboros.bigbang.requirement_distillation import approved_constraints_note
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.bigbang.session_seed import build_session_context_seed
from ouroboros.core.types import Result
from ouroboros.interview_adapters import ReferenceCue, ReferenceOrigin
from ouroboros.mcp.tools.authoring_handlers import GenerateSeedHandler

APPROVED = "잘못된 이름에는 사용법을 표시하고 종료 코드 2를 반환한다."
GATES = ["seed_ready_acceptance_guard", "restate_goal_approved"]


def make_handler(*, status: InterviewStatus = InterviewStatus.COMPLETED):
    state = InterviewState(interview_id="interview-demo", status=status, ambiguity_score=0.04)
    generated = build_session_context_seed(
        {
            "goal": "Print an attendance message.",
            "acceptance_criteria": ["A valid name is printed."],
            "constraints": ["Use Python."],
        }
    ).seed
    assert generated is not None
    generator = Mock(generate=AsyncMock(return_value=Result.ok(generated)))
    engine = Mock(load_state=AsyncMock(return_value=Result.ok(state)))
    return GenerateSeedHandler(
        interview_engine=engine,
        seed_generator=generator,
        llm_adapter=Mock(),
        agent_runtime_backend="codex",
    )


async def test_approved_constraint_survives_model_omission() -> None:
    handler = make_handler()
    second = "  출력 형식을 유지한다.\n빈 이름도 거부한다.  "
    result = await handler.handle(
        {
            "session_id": "interview-demo",
            "client_gates": GATES,
            "approved_constraints": [APPROVED, "Use Python.", second, APPROVED],
        }
    )

    assert result.is_ok
    document = yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n", 1)[1])
    assert document["constraints"] == ["Use Python.", APPROVED, second]


@pytest.mark.parametrize(
    ("changes", "expected_error"),
    [
        ({"client_gates": []}, "acknowledged"),
        ({"approved_constraints": APPROVED}, "non-blank strings"),
        ({"approved_constraints": [" "]}, "non-blank strings"),
        ({"approved_constraints": []}, "non-empty array"),
        ({"session_id": None, "session_context": {}}, "session_id"),
    ],
)
async def test_approved_constraints_cannot_be_silently_ignored(changes, expected_error) -> None:
    handler = make_handler()
    result = await handler.handle(
        {
            "session_id": "interview-demo",
            "client_gates": GATES,
            "approved_constraints": [APPROVED],
            **changes,
        }
    )

    assert result.is_err
    assert expected_error in result.error.message
    handler.seed_generator.generate.assert_not_awaited()


async def test_approved_constraints_require_a_completed_interview() -> None:
    handler = make_handler(status=InterviewStatus.IN_PROGRESS)

    result = await handler.handle(
        {"session_id": "interview-demo", "client_gates": GATES, "approved_constraints": [APPROVED]}
    )

    assert result.is_err
    assert "completed interview" in result.error.message
    handler.seed_generator.generate.assert_not_awaited()


async def test_approved_constraints_cannot_bypass_reference_promotion() -> None:
    handler = make_handler()
    handler.interview_engine.load_state.return_value.value.reference_cues = (
        ReferenceCue(reference_id="r1", label="Supplied example", origin=ReferenceOrigin.USER_TEXT),
    )

    result = await handler.handle(
        {"session_id": "interview-demo", "client_gates": GATES, "approved_constraints": [APPROVED]}
    )

    assert result.is_err
    assert "without reference cues" in result.error.message
    handler.seed_generator.generate.assert_not_awaited()


async def test_approved_constraints_require_server_side_generation() -> None:
    handler = make_handler()
    handler.agent_runtime_backend = "opencode"
    handler.opencode_mode = "plugin"

    result = await handler.handle(
        {"session_id": "interview-demo", "client_gates": GATES, "approved_constraints": [APPROVED]}
    )

    assert result.is_err
    assert "requires server-side Seed generation" in result.error.message
    handler.seed_generator.generate.assert_not_awaited()


@pytest.mark.parametrize("client_gates", [None, GATES])
async def test_seed_without_approved_constraints_keeps_existing_behavior(
    client_gates, monkeypatch
) -> None:
    monkeypatch.delenv("OUROBOROS_REQUIRE_CLIENT_GATES", raising=False)
    handler = make_handler()
    arguments = {"session_id": "interview-demo"}
    if client_gates is not None:
        arguments["client_gates"] = client_gates

    result = await handler.handle(arguments)

    assert result.is_ok
    document = yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n", 1)[1])
    assert document["constraints"] == ["Use Python."]
    assert bool(result.value.meta.get("missing_client_gates")) == (client_gates is None)


@pytest.mark.parametrize("runtime", ["codex", "opencode"])
async def test_session_context_without_approved_constraints_keeps_existing_behavior(
    runtime, monkeypatch
) -> None:
    # Interview-less crystallization continues to bypass interview gates,
    # including on a runtime that delegates interview-backed generation.
    monkeypatch.setenv("OUROBOROS_REQUIRE_CLIENT_GATES", "1")
    handler = make_handler()
    handler.agent_runtime_backend = runtime
    handler.opencode_mode = "plugin"
    context = {
        "goal": "Print an attendance message.",
        "acceptance_criteria": ["A valid name is printed."],
        "constraints": [APPROVED],
    }

    result = await handler.handle({"session_context": context})

    assert result.is_ok
    document = yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n", 1)[1])
    assert document["goal"] == context["goal"]
    assert document["constraints"] == [APPROVED]
    assert result.value.meta["source"] == "session_context"
    handler.interview_engine.load_state.assert_not_awaited()
    handler.seed_generator.generate.assert_not_awaited()


async def test_adding_approved_constraints_keeps_existing_entries_verbatim() -> None:
    handler = make_handler()
    generated = handler.seed_generator.generate.return_value.value
    handler.seed_generator.generate.return_value = Result.ok(
        generated.model_copy(update={"constraints": ("Use Python.", "Use Python.")})
    )

    result = await handler.handle(
        {"session_id": "interview-demo", "client_gates": GATES, "approved_constraints": [APPROVED]}
    )

    assert result.is_ok
    document = yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n", 1)[1])
    assert document["constraints"] == ["Use Python.", "Use Python.", APPROVED]


async def test_the_extraction_is_told_which_constraints_are_already_approved() -> None:
    handler = make_handler()
    await handler.handle(
        {"session_id": "interview-demo", "client_gates": GATES, "approved_constraints": [APPROVED]}
    )

    call = handler.seed_generator.generate.await_args
    assert call.kwargs["approved_constraints"] == (APPROVED,)
    assert approved_constraints_note(()) == ""
    assert APPROVED in approved_constraints_note((APPROVED,))


async def test_the_final_seed_holds_the_approved_wording_and_not_the_earlier_decision() -> None:
    criterion = {"verify": "python check.py", "artifacts": "NONE", "expect": "NONE"}
    extraction = "\n".join(
        (
            "GOAL: Print a price.",
            'CONSTRAINTS: ["Linux only.", "End the interview.", "Use Python."]',
            "ACCEPTANCE_CRITERIA: "
            + json.dumps([{"description": "The output includes U.S. dollars.", **criterion}]),
            "ONTOLOGY_NAME: Price",
            "ONTOLOGY_DESCRIPTION: A price",
            'ONTOLOGY_FIELDS: [{"name": "amount", "type": "number", "description": "Amount"}]',
            'EVALUATION_PRINCIPLES: [{"name": "works", "description": "Works", "weight": 1.0}]',
            'EXIT_CONDITIONS: [{"name": "done", "description": "Done", "criteria": "All pass"}]',
        )
    )
    completion = Mock(content=extraction)
    adapter = Mock(complete=AsyncMock(return_value=Result.ok(completion)))
    handler = make_handler()
    handler.seed_generator = SeedGenerator(llm_adapter=adapter, model="test")
    state = handler.interview_engine.load_state.return_value.value
    state.initial_context = "Print a price."
    for answer in (
        "[from-user][refined]\nDecision: Linux only.\n\nReasoning:\n- The server runs it.",
        "[from-user][refined] The output includes U.S. dollars.",
        "[from-user][refined][closure] End the interview.",
    ):
        state.rounds.append(
            InterviewRound(
                round_number=len(state.rounds) + 1, question="What next?", user_response=answer
            )
        )

    result = await handler.handle(
        {
            "session_id": "interview-demo",
            "client_gates": GATES,
            "approved_constraints": ["macOS only."],
        }
    )

    assert result.is_ok, result
    document = yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n", 1)[1])
    assert document["constraints"] == ["Use Python.", "macOS only."]
    assert "U.S. dollars" in str(document["acceptance_criteria"])
    assert adapter.complete.await_count == 1
