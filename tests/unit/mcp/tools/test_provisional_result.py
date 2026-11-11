"""Real MCP persistence/reload and extraction boundaries for V1 scope evidence."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ouroboros.bigbang.evidence_readiness import assess_readiness
from ouroboros.bigbang.interview import InterviewState, InterviewStatus
from ouroboros.bigbang.provisional_result import confirmation_blockers
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.errors import ProviderError
from ouroboros.core.types import Result
from ouroboros.mcp.tools.authoring_handlers import (
    GenerateSeedHandler,
    InterviewHandler,
    _plugin_load_state,
    _plugin_save_state,
)
from tests.provisional_helpers import proposal
from tests.unit.mcp.tools.test_evidence_readiness_flow import _assessment


async def setup(tmp_path):
    state = InterviewState(interview_id="interview_result", initial_context="Create a report.")
    state.record_answer("What proves completion?", "The report includes a totals table.")
    state.ambiguity_score = 0.99
    assert (await _plugin_save_state(tmp_path, state)).is_ok
    return InterviewHandler(data_dir=tmp_path), state.interview_id


async def load(tmp_path, sid):
    result = await _plugin_load_state(tmp_path, sid)
    assert result.is_ok
    return result.value


@pytest.mark.asyncio
async def test_present_confirm_close_resume_and_delegate_exact_version(tmp_path):
    handler, sid = await setup(tmp_path)
    presented = await handler.handle({"session_id": sid, "provisional_result": proposal()})
    assert presented.is_ok
    visible = json.loads(presented.value.content[0].text)["provisional_result"]
    assert visible["content"] == proposal()
    assert "does not guarantee" in visible["notice"]
    assert not presented.value.meta["seed_ready"]
    for _ in range(2):
        blocked = await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
        )
        assert not blocked.value.meta["completed"]
    approved = await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    assert approved.is_ok
    saved = await load(tmp_path, sid)
    assert saved.provisional_results == [visible]
    assert saved.provisional_responses[0]["answer"] == "approve v1"
    assert not confirmation_blockers(saved)
    args = {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
    assert not (await handler.handle(args)).value.meta["completed"]
    assert (await handler.handle(args)).value.meta["completed"]
    # Omitting the option cannot switch this session back to a numeric policy.
    resumed = await handler.handle({"session_id": sid})
    assert not resumed.value.meta["seed_ready"]
    generator = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    with patch(
        "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal",
        new=AsyncMock(return_value=Result.ok("sent")),
    ) as dispatch:
        result = await generator.handle({"session_id": sid})
    assert result.is_ok
    dispatch.assert_not_called()
    assert visible["digest"] in result.value.content[0].text
    assert (
        proposal()["picture"]
        in __import__("yaml").safe_load(
            result.value.content[0].text.split("--- Seed YAML ---\n")[1]
        )["goal"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,answer",
    [
        ("correct", "Use weekly totals instead."),
        ("reject", "I do not want that."),
        ("unknown", "I cannot tell yet."),
    ],
)
async def test_nonapproval_persists_and_cannot_seed_even_force(tmp_path, decision, answer):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    result = await handler.handle(
        {
            "session_id": sid,
            "answer": answer,
            "result_response": {"version": 1, "decision": decision},
        }
    )
    assert result.is_ok
    state = await load(tmp_path, sid)
    assert state.provisional_responses[-1]["answer"] == answer
    assert not state.is_complete
    assert assess_readiness(state, _assessment())["outcome"] == "not_ready"
    seed = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    assert (await seed.handle({"session_id": sid, "force": True})).is_err
    if decision == "correct":
        assert state.rounds[-1].user_response == answer
        revised = proposal()
        revised["picture"] = "Weekly totals: Week 1 | 10"
        await handler.handle({"session_id": sid, "provisional_result": revised})
        state = await load(tmp_path, sid)
        assert len(state.provisional_results) == 2
        assert state.provisional_results[-1]["content"]["picture"] == revised["picture"]
        stale = await handler.handle(
            {
                "session_id": sid,
                "answer": "approve v1",
                "result_response": {"version": 1, "decision": "approve"},
            }
        )
        assert stale.is_err
        assert (
            await handler.handle(
                {
                    "session_id": sid,
                    "answer": "approve v2",
                    "result_response": {"version": 2, "decision": "approve"},
                }
            )
        ).is_ok
        assert not confirmation_blockers(await load(tmp_path, sid))


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["done", "yes", "", "[from-auto] approve v1", "approve v2"])
async def test_ambiguous_or_automated_answer_is_not_consent(tmp_path, answer):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    result = await handler.handle(
        {
            "session_id": sid,
            "answer": answer,
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    assert result.is_err
    assert not (await load(tmp_path, sid)).provisional_responses


@pytest.mark.asyncio
async def test_transcript_and_blocking_decision_invalidate_approval(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    await handler.handle(
        {
            "session_id": sid,
            "answer": "Actually, no totals table.",
            "last_question": "Any correction to the output?",
        }
    )
    state = await load(tmp_path, sid)
    assert "Transcript changed" in confirmation_blockers(state)[0]
    revised = proposal()
    revised["unresolved"] = [{"description": "Output disputed", "blocking": True}]
    await handler.handle({"session_id": sid, "provisional_result": revised})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v2",
            "result_response": {"version": 2, "decision": "approve"},
        }
    )
    assert "Resolve consequential" in confirmation_blockers(await load(tmp_path, sid))[0]


@pytest.mark.asyncio
async def test_missing_corrupt_session_invalid_proposal_and_save_error(tmp_path):
    handler = InterviewHandler(data_dir=tmp_path)
    args = {"session_id": "absent", "provisional_result": proposal()}
    assert (await handler.handle(args)).is_err
    (tmp_path / "interview_absent.json").write_text("not JSON")
    assert (await handler.handle(args)).is_err
    handler, sid = await setup(tmp_path)
    invalid = proposal()
    invalid["user_statements"] = ["Invented user instruction"]
    assert (await handler.handle({"session_id": sid, "provisional_result": invalid})).is_err
    with patch("ouroboros.mcp.tools.authoring_handlers.write_owner_only", return_value=False):
        assert (await handler.handle({"session_id": sid, "provisional_result": proposal()})).is_err


@pytest.mark.asyncio
async def test_stale_writer_cannot_overwrite_newer_response(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    stale = await load(tmp_path, sid)
    await handler.handle(
        {
            "session_id": sid,
            "answer": "Not this scope",
            "result_response": {"version": 1, "decision": "reject"},
        }
    )
    assert (await _plugin_save_state(tmp_path, stale)).is_err
    assert (await load(tmp_path, sid)).provisional_responses[-1]["decision"] == "reject"


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["plugin", "engine"])
async def test_writer_loaded_before_opt_in_cannot_erase_new_review(tmp_path, writer):
    from ouroboros.bigbang.interview import InterviewEngine

    handler, sid = await setup(tmp_path)
    engine = InterviewEngine(llm_adapter=MagicMock(), state_dir=tmp_path, model="test-model")
    stale = (
        (await engine.load_state(sid)).value if writer == "engine" else await load(tmp_path, sid)
    )
    assert stale.provisional_results == []
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    result = (
        await engine.save_state(stale)
        if writer == "engine"
        else await _plugin_save_state(tmp_path, stale)
    )
    assert result.is_err
    assert not confirmation_blockers(await load(tmp_path, sid))


def test_old_completed_session_does_not_acquire_approval():
    state = InterviewState.model_validate(
        {"interview_id": "legacy", "status": InterviewStatus.COMPLETED, "ambiguity_score": 0.01}
    )
    assert state.is_complete
    assert state.provisional_results == [] and state.provisional_responses == []
    assert confirmation_blockers(state)


@pytest.mark.asyncio
async def test_subprocess_extraction_receives_confirmed_picture(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    state = await load(tmp_path, sid)
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value=Result.err(ProviderError("offline sentinel")))
    generator = SeedGenerator(llm_adapter=adapter, output_dir=tmp_path)
    await generator._extract_requirements(state)
    prompt = adapter.complete.call_args.args[0][1].content
    assert proposal()["picture"] in prompt
    assert "approve v1" in prompt and state.provisional_results[-1]["digest"] in prompt


@pytest.mark.asyncio
async def test_correction_can_close_and_generate_without_inventing_new_score(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "Use only supplied rows.",
            "result_response": {"version": 1, "decision": "correct"},
        }
    )
    revised = proposal()
    revised["picture"] += "\nOnly supplied rows are included."
    await handler.handle({"session_id": sid, "provisional_result": revised})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v2",
            "result_response": {"version": 2, "decision": "approve"},
        }
    )
    for _ in range(2):
        result = await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
        )
    assert result.value.meta["completed"]
    state = await load(tmp_path, sid)
    assert state.ambiguity_score is None
    assert state.provisional_results[-1]["legacy_score_metadata"]["score"] == 0.99
    generator = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    with patch(
        "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal",
        new=AsyncMock(return_value=Result.ok("sent")),
    ) as dispatch:
        result = await generator.handle({"session_id": sid})
        assert result.is_ok
    dispatch.assert_not_called()
    assert result.value.meta["ambiguity_score"] == 0.99
    assert "Historical numeric metadata only" in result.value.content[0].text


@pytest.mark.asyncio
async def test_new_reference_and_confusion_are_saved_and_block_old_approval(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    result = await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
            "references": [{"reference_id": "linear", "label": "Linear", "origin": "user_text"}],
            "confused_terms": ["affordance"],
        }
    )
    assert result.is_ok
    state = await load(tmp_path, sid)
    assert state.reference_cues[0].reference_id == "linear"
    assert state.pending_confused_terms == ("affordance",)
    assert confirmation_blockers(state)


@pytest.mark.asyncio
async def test_non_done_cannot_close_by_including_an_assessment(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    result = await handler.handle(
        {"session_id": sid, "answer": "Some more detail.", "evidence_readiness": _assessment()}
    )
    assert result.is_err
    assert not (await load(tmp_path, sid)).is_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("assessment", ["bad assessment", [], 1, False])
async def test_invalid_assessment_cannot_corrupt_the_saved_session(tmp_path, assessment):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    result = await handler.handle(
        {"session_id": sid, "answer": "done", "evidence_readiness": assessment}
    )
    assert result.is_ok
    assert result.value.meta["readiness"]["outcome"] == "unable_to_assess"
    state = await load(tmp_path, sid)
    assert state.evidence_assessment is None
    assert not state.is_complete


@pytest.mark.asyncio
async def test_automatic_synthesis_cannot_reuse_stored_assessment_to_close(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    await handler.handle({"session_id": sid, "answer": "done", "evidence_readiness": _assessment()})
    result = await handler.handle(
        {"session_id": sid, "answer": "[from-auto][safe-default-synthesis] generate seed"}
    )
    assert result.is_err
    state = await load(tmp_path, sid)
    assert not state.is_complete and state.evidence_completion_streak == 1


@pytest.mark.asyncio
async def test_engine_save_preserves_newer_review_and_reports_durability_failure(tmp_path):
    from ouroboros.bigbang.interview import InterviewEngine

    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    engine = InterviewEngine(llm_adapter=MagicMock(), state_dir=tmp_path, model="test-model")
    stale = (await engine.load_state(sid)).value
    await handler.handle(
        {"session_id": sid, "answer": "No", "result_response": {"version": 1, "decision": "reject"}}
    )
    assert (await engine.save_state(stale)).is_err
    fresh = (await engine.load_state(sid)).value
    with patch("ouroboros.bigbang.interview.write_owner_only", return_value=False):
        assert (await engine.save_state(fresh)).is_err


@pytest.mark.parametrize(
    "picture",
    [
        "Screen: [Add task] -> Task list: Buy milk",
        "CLI: totals input.csv -> Food 10; Total 10",
        "API: POST /totals {rows: [10]} -> {total: 10}",
        "Document: Monthly report / Food 10 / Total 10",
        "Trigger: new CSV arrives -> Action: calculate totals -> Result: report saved",
    ],
)
def test_task_appropriate_concrete_pictures_are_preserved(picture):
    from ouroboros.bigbang.provisional_result import present_result

    state = InterviewState(interview_id="forms", initial_context="Create a report.")
    content = proposal()
    content["picture"] = picture
    saved = present_result(state, content)
    restored = InterviewState.model_validate_json(state.model_dump_json())
    assert restored.provisional_results[-1] == saved
    assert saved["content"]["picture"] == picture


@pytest.mark.parametrize("damage", ["content", "answer", "missing"])
def test_damaged_persisted_evidence_never_produces_confirmation(damage):
    from tests.provisional_helpers import approve_fixture

    state = approve_fixture(
        InterviewState(interview_id="damage", initial_context="Create a report.")
    )
    if damage == "content":
        state.provisional_results[-1]["content"]["picture"] = "Silently changed scope"
    elif damage == "answer":
        state.provisional_responses[-1]["answer"] = "done"
    else:
        state.provisional_results[-1] = {}
    assert confirmation_blockers(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plugin", "domain"])
async def test_reference_aware_seed_keeps_exact_approved_scope(tmp_path, mode):
    from tests.unit.bigbang.test_requirement_distillation import _low_ambiguity, _reference_state

    criterion = "For the Linear-like reference, keyboard-first navigation is required."
    state = _reference_state(confirmation=criterion)
    state.ambiguity_score = 0.1
    sid = state.interview_id
    assert (await _plugin_save_state(tmp_path, state)).is_ok
    handler = InterviewHandler(data_dir=tmp_path)
    content = proposal(state.initial_context)
    content["acceptance_criteria"] = [criterion]
    content["picture"] = "Issue triage: press j to select next issue; command menu excluded."
    await handler.handle({"session_id": sid, "provisional_result": content})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    assessment = _assessment()
    assessment["evidence"] = [
        {"section": "goal", "source": "initial_context", "quote": state.initial_context},
        {
            "section": "acceptance_criterion",
            "source": "round",
            "round_number": 3,
            "quote": criterion,
        },
    ]
    for _ in range(2):
        closed = await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": assessment}
        )
    assert closed.value.meta["completed"]
    state = await load(tmp_path, sid)
    digest = state.provisional_results[-1]["digest"]
    if mode == "plugin":
        generator = GenerateSeedHandler(
            data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
        )
        result = await generator.handle({"session_id": sid})
        assert result.is_ok
        rendered = result.value.content[0].text
    else:
        generator = SeedGenerator(llm_adapter=MagicMock(), output_dir=tmp_path)
        result = await generator.generate(state, _low_ambiguity())
        assert result.is_ok
        rendered = "\n".join(result.value.constraints)
    assert content["picture"] in rendered
    assert digest in rendered and "approve v1" in rendered


@pytest.mark.asyncio
async def test_generated_nonreference_seed_contains_approved_record(tmp_path):
    from tests.unit.bigbang.test_requirement_distillation import _low_ambiguity
    from tests.unit.bigbang.test_seed_generator import (
        create_mock_completion_response,
        create_valid_extraction_response,
    )

    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    state = await load(tmp_path, sid)
    response = create_mock_completion_response(
        create_valid_extraction_response(
            goal="Create a report",
            constraints='["Use supplied rows only"]',
            acceptance_criteria="The report includes a totals table | Totals match the supplied rows",
        )
    )
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value=Result.ok(response))
    generator = SeedGenerator(llm_adapter=adapter, output_dir=tmp_path)
    state.status = InterviewStatus.COMPLETED
    result = await generator.generate(state, _low_ambiguity(), evidence_readiness=_assessment())
    assert result.is_ok
    scope = result.value.constraints[-1]
    assert state.provisional_results[-1]["digest"] in scope
    assert "approve v1" in scope
    record = json.loads(scope.split(": ", 1)[1])
    assert record["proposal"] == state.provisional_results[-1]
    assert record["response"] == state.provisional_responses[-1]


@pytest.mark.asyncio
async def test_never_measured_session_generates_seed_without_inventing_score(tmp_path):
    handler, sid = await setup(tmp_path)
    state = await load(tmp_path, sid)
    state.ambiguity_score = None
    await _plugin_save_state(tmp_path, state)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    for _ in range(2):
        await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
        )
    seed = GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    result = await seed.handle({"session_id": sid})
    assert result.is_ok
    import yaml

    from ouroboros.core.seed import Seed

    produced = Seed.from_dict(
        yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n")[1])
    )
    assert produced.metadata.ambiguity_score is None
    assert produced.metadata.interview_id == sid
    assert produced.goal == proposal()["picture"]
    assert [c.description for c in produced.acceptance_criteria] == [
        "The report includes a totals table."
    ]
    assert "approve v1" in produced.constraints[-1]
    state = await load(tmp_path, sid)
    assert state.ambiguity_score is None
    assert state.provisional_results[-1]["legacy_score_metadata"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", [False, True])
@pytest.mark.parametrize(
    "declared,prefix,expected",
    [
        (None, "", "user"),
        (None, "[from-research] ", "observation"),
        (None, "[from-code] ", "observation"),
        (None, "[from-repo] ", "observation"),
        (None, "[from-assumption] ", "assumption"),
        (None, "[from-inference] ", "assumption"),
        (None, "[from-auto] ", "assumption"),
        (None, "[from-safe-default] ", "assumption"),
        ("assumption", "", "assumption"),
        ("requester", "", "requester"),
        ("repo_fact", "", "repo_fact"),
        ("unknown", "[from-code] ", "observation"),
    ],
)
async def test_review_answer_paths_preserve_every_provenance(
    tmp_path, correction, declared, prefix, expected
):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    args = {
        "session_id": sid,
        "answer": prefix + "Use weekly totals.",
        "last_question": "What totals should V1 show?",
        "answer_provenance": declared,
    }
    if correction:
        args["result_response"] = {"version": 1, "decision": "correct"}
    assert (await handler.handle(args)).is_ok
    state = await load(tmp_path, sid)
    assert state.rounds[-1].provenance == expected
    assert state.rounds[-1].user_response == args["answer"]
    if correction:
        assert state.provisional_responses[-1]["provenance"] == expected
    if expected != "user":
        content = proposal()
        content["user_statements"] = [args["answer"]]
        assert (await handler.handle({"session_id": sid, "provisional_result": content})).is_err


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["assumption", "repo_fact"])
async def test_declared_nonuser_approval_never_confers_consent(tmp_path, source):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    before = (tmp_path / f"interview_{sid}.json").read_bytes()
    result = await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "answer_provenance": source,
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    assert result.is_err
    assert (tmp_path / f"interview_{sid}.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", [False, True])
async def test_review_answers_cannot_bypass_security_or_intent_guard(tmp_path, correction):
    from ouroboros.auto.intent_guard import IntentGuardCheck, IntentGuardReport, IntentGuardStatus

    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    args = {"session_id": sid, "answer": "Changed scope", "answer_provenance": "assumption"}
    if correction:
        args["result_response"] = {"version": 1, "decision": "correct"}
    before = (tmp_path / f"interview_{sid}.json").read_bytes()
    with patch(
        "ouroboros.mcp.tools.authoring_handlers._guard_interview_answer",
        return_value=IntentGuardReport(
            (IntentGuardCheck(code="blocked", status=IntentGuardStatus.FAIL, message="blocked"),)
        ),
    ) as guard:
        assert (await handler.handle(args)).is_err
        assert guard.call_args.kwargs["arguments"]["answer_provenance"] == "assumption"
    with patch(
        "ouroboros.core.security.InputValidator.validate_user_response",
        return_value=(False, "Security limit"),
    ):
        assert (await handler.handle(args)).is_err
    assert (tmp_path / f"interview_{sid}.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plugin", "subprocess"])
@pytest.mark.parametrize("force", [False, True])
async def test_no_score_approved_seed_end_to_end(tmp_path, mode, force):
    import yaml

    from ouroboros.bigbang.interview import InterviewEngine
    from ouroboros.core.seed import Seed
    from tests.unit.bigbang.test_seed_generator import (
        create_mock_completion_response,
        create_valid_extraction_response,
    )

    handler, sid = await setup(tmp_path)
    state = await load(tmp_path, sid)
    state.ambiguity_score = None
    state.readiness_mode = "evidence"
    await _plugin_save_state(tmp_path, state)
    content = proposal()
    content["acceptance_criteria"] = ["The report includes a totals table."]
    assert (await handler.handle({"session_id": sid, "provisional_result": content})).is_ok
    assert (
        await handler.handle(
            {
                "session_id": sid,
                "answer": "approve v1",
                "result_response": {"version": 1, "decision": "approve"},
            }
        )
    ).is_ok
    for _ in range(2):
        closed = await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
        )
    assert closed.value.meta["completed"]
    adapter = MagicMock()
    adapter.complete = AsyncMock(
        return_value=Result.ok(create_mock_completion_response(create_valid_extraction_response()))
    )
    engine = InterviewEngine(state_dir=tmp_path, llm_adapter=adapter)
    generator = GenerateSeedHandler(
        data_dir=tmp_path,
        interview_engine=engine,
        llm_adapter=adapter,
        seed_generator=SeedGenerator(llm_adapter=adapter, output_dir=tmp_path),
        agent_runtime_backend="opencode" if mode == "plugin" else None,
        opencode_mode=mode,
    )
    with (
        patch("ouroboros.mcp.tools.authoring_handlers.AmbiguityScorer") as scorer,
        patch("ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal") as dispatch,
    ):
        result = await generator.handle({"session_id": sid, "force": force})
    assert result.is_ok, str(result.error) if result.is_err else ""
    scorer.assert_not_called()
    dispatch.assert_not_called()
    produced = Seed.from_dict(
        yaml.safe_load(result.value.content[0].text.split("--- Seed YAML ---\n")[1])
    )
    assert produced.goal == content["picture"]
    assert [c.description for c in produced.acceptance_criteria] == content["acceptance_criteria"]
    assert not any("task" in str(c).lower() for c in produced.acceptance_criteria)
    assert len(produced.constraints) == 1
    assert produced.assumptions == tuple(content["model_assumptions"])
    adapter.complete.assert_not_awaited()
    assert produced.metadata.ambiguity_score is None
    record = json.loads(produced.constraints[-1].split(": ", 1)[1])
    state = await load(tmp_path, sid)
    assert record == {
        "proposal": state.provisional_results[-1],
        "response": state.provisional_responses[-1],
    }
    assert produced.metadata.gate_forced is False


@pytest.mark.asyncio
async def test_new_mcp_sessions_default_evidence_legacy_sessions_stay_legacy(tmp_path):
    handler = InterviewHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    )
    with patch(
        "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal",
        new=AsyncMock(return_value=Result.ok("delegated")),
    ):
        assert (await handler.handle({"initial_context": "Create a report."})).is_ok
    saved_path = next(tmp_path.glob("interview_*.json"))
    state = InterviewState.model_validate_json(saved_path.read_text())
    assert state.readiness_mode == "evidence"
    sid = state.interview_id
    for _ in range(3):
        result = await handler.handle({"session_id": sid, "answer": "done"})
        assert not result.value.meta["completed"]
    assert (
        await GenerateSeedHandler(
            data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
        ).handle({"session_id": sid, "force": True, "ambiguity_score": 0.0})
    ).is_err
    assert (await handler.handle({"session_id": sid, "readiness_mode": "legacy"})).is_err
    legacy = InterviewState.model_validate(
        {"interview_id": "old", "initial_context": "Create a report."}
    )
    assert legacy.readiness_mode == "legacy"
    await _plugin_save_state(tmp_path, legacy)
    with patch(
        "ouroboros.mcp.tools.authoring_handlers.dispatch_plugin_terminal",
        new=AsyncMock(return_value=Result.ok("delegated")),
    ) as dispatch:
        assert (await handler.handle({"session_id": "old"})).is_ok
        dispatch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", [False, True])
async def test_real_intent_guard_blocks_declared_assumptions_in_review_paths(tmp_path, correction):
    from tests.unit.mcp.tools.test_interview_intent_guard import REVIEW_ONLY_QUESTION, VIDEO_GOAL

    state = InterviewState(
        interview_id="intent_review", initial_context=VIDEO_GOAL, readiness_mode="evidence"
    )
    await _plugin_save_state(tmp_path, state)
    handler = InterviewHandler(data_dir=tmp_path)
    args = {
        "session_id": state.interview_id,
        "last_question": REVIEW_ONLY_QUESTION,
        "answer": "Use review-only mode.",
        "answer_provenance": "assumption",
    }
    if correction:
        await handler.handle(
            {"session_id": state.interview_id, "provisional_result": proposal(VIDEO_GOAL)}
        )
        args["result_response"] = {"version": 1, "decision": "correct"}
    result = await handler.handle(args)
    assert result.is_err and "IntentGuard" in str(result.error)
    assert not (await load(tmp_path, state.interview_id)).rounds


@pytest.mark.asyncio
async def test_no_approved_criterion_can_be_added_after_review(tmp_path):
    handler, sid = await setup(tmp_path)
    state = await load(tmp_path, sid)
    state.record_answer("Another criterion?", "Export private data too.")
    await _plugin_save_state(tmp_path, state)
    content = proposal()
    content["picture"] = "Only a totals report."
    await handler.handle({"session_id": sid, "provisional_result": content})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    assessment = _assessment()
    assessment["evidence"][-1] = {
        "section": "acceptance_criterion",
        "source": "round",
        "round_number": 2,
        "quote": "Export private data too.",
    }
    for _ in range(2):
        await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": assessment}
        )
    result = await GenerateSeedHandler(
        data_dir=tmp_path, agent_runtime_backend="opencode", opencode_mode="plugin"
    ).handle({"session_id": sid})
    assert result.is_err and "revised V1" in str(result.error)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["assumption", "repo_fact"])
async def test_nonuser_done_cannot_close_review(tmp_path, source):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    for _ in range(2):
        result = await handler.handle(
            {
                "session_id": sid,
                "answer": "done",
                "answer_provenance": source,
                "evidence_readiness": _assessment(),
            }
        )
        assert result.is_err
    assert not (await load(tmp_path, sid)).is_complete


@pytest.mark.asyncio
async def test_reviewed_plugin_preserves_promoted_constraints_and_brownfield(tmp_path):
    from ouroboros.bigbang.requirement_distillation import build_requirement_distillation
    from ouroboros.bigbang.reviewed_seed import build_reviewed_seed
    from ouroboros.core.requirement_candidate import RequirementSection, evaluate_promotion

    handler, sid = await setup(tmp_path)
    state = await load(tmp_path, sid)
    state.record_answer("What constraints apply?", "The report must use Python only.")
    state.is_brownfield = True
    state.codebase_paths = [{"path": "src", "role": "primary"}]
    state.codebase_context = "Existing reporting app"
    await _plugin_save_state(tmp_path, state)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    await handler.handle(
        {
            "session_id": sid,
            "answer": "approve v1",
            "result_response": {"version": 1, "decision": "approve"},
        }
    )
    for _ in range(2):
        await handler.handle(
            {"session_id": sid, "answer": "done", "evidence_readiness": _assessment()}
        )
    state = await load(tmp_path, sid)
    promoted = evaluate_promotion(build_requirement_distillation(state)).promoted
    constraints = [
        c.text
        for c in promoted
        if c.section in {RequirementSection.CONSTRAINT, RequirementSection.EXISTING_CONSTRAINT}
    ]
    assert "The report must use Python only." in constraints
    seed = build_reviewed_seed(state, _assessment())
    assert all(c in seed.constraints for c in constraints)
    assert seed.brownfield_context.project_type == "brownfield"
    assert seed.brownfield_context.context_references[0].path == "src"
    assert seed.brownfield_context.context_references[0].summary == "Existing reporting app"


@pytest.mark.asyncio
async def test_new_subprocess_session_persists_evidence_before_first_question(tmp_path):
    from ouroboros.bigbang.interview import InterviewEngine

    engine = InterviewEngine(state_dir=tmp_path, llm_adapter=MagicMock())
    handler = InterviewHandler(data_dir=tmp_path)
    with (
        patch.object(handler, "_create_interview_engine", return_value=(engine, MagicMock())),
        patch(
            "ouroboros.mcp.tools.authoring_handlers._ask_next_question",
            new=AsyncMock(return_value=Result.ok("What should the report show?")),
        ),
    ):
        result = await handler.handle({"initial_context": "Create a report.", "cwd": str(tmp_path)})
    assert result.is_ok
    state = InterviewState.model_validate_json(next(tmp_path.glob("interview_*.json")).read_text())
    assert state.readiness_mode == "evidence"
    assert state.ambiguity_score is None


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["plugin", "engine"])
async def test_new_evidence_policy_requires_durable_storage_before_any_proposal(tmp_path, writer):
    from ouroboros.bigbang.interview import InterviewEngine

    state = InterviewState(
        interview_id="new_evidence", initial_context="Create a report.", readiness_mode="evidence"
    )
    module = (
        "ouroboros.mcp.tools.authoring_handlers"
        if writer == "plugin"
        else "ouroboros.bigbang.interview"
    )
    with patch(module + ".write_owner_only", return_value=False):
        result = (
            await _plugin_save_state(tmp_path, state)
            if writer == "plugin"
            else await InterviewEngine(state_dir=tmp_path, llm_adapter=MagicMock()).save_state(
                state
            )
        )
    assert result.is_err


def test_seed_metadata_keeps_legacy_numbers_and_roundtrips_unmeasured_score():
    from ouroboros.core.seed import SeedMetadata

    assert SeedMetadata.model_validate({}).ambiguity_score == 0.15
    assert SeedMetadata.model_validate({"ambiguity_score": 0.99}).ambiguity_score == 0.99
    unmeasured = SeedMetadata(ambiguity_score=None)
    assert SeedMetadata.model_validate_json(unmeasured.model_dump_json()).ambiguity_score is None


@pytest.mark.asyncio
async def test_review_followup_requires_exact_question_before_recording(tmp_path):
    handler, sid = await setup(tmp_path)
    await handler.handle({"session_id": sid, "provisional_result": proposal()})
    before = (tmp_path / f"interview_{sid}.json").read_bytes()
    result = await handler.handle({"session_id": sid, "answer": "Use weekly totals."})
    assert result.is_err and "last_question" in str(result.error)
    assert (tmp_path / f"interview_{sid}.json").read_bytes() == before


@pytest.mark.asyncio
async def test_legacy_injected_engine_is_not_silently_claimed_as_converted(tmp_path):
    from ouroboros.mcp.tools.provisional_result import start_with_readiness_policy
    from tests.unit.mcp.tools.test_interview_allowed_tools_wiring import _FakeInterviewEngine

    engine = _FakeInterviewEngine(state_dir=tmp_path)
    legacy = await start_with_readiness_policy(
        engine, {}, "Create a report.", cwd=str(tmp_path), interview_id=None
    )
    assert legacy.is_ok and legacy.value.readiness_mode == "legacy"
    before = len(engine.saved_states)
    unsupported = await start_with_readiness_policy(
        engine,
        {"readiness_mode": "evidence"},
        "Create a report.",
        cwd=str(tmp_path),
        interview_id=None,
    )
    assert unsupported.is_err
    assert len(engine.saved_states) == before
