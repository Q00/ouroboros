"""Reference-aware interview state and first-question regression tests."""

from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.interview import InterviewEngine, InterviewRound, InterviewState
from ouroboros.core.requirement_candidate import RequirementDistillation
from ouroboros.core.types import Result
from ouroboros.interview_adapters import InterviewTurnContext, ReferenceCue, ReferenceOrigin
from ouroboros.providers.base import CompletionResponse, UsageInfo


def _completion(text: str) -> CompletionResponse:
    return CompletionResponse(
        content=text,
        model="test-model",
        usage=UsageInfo(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def _reference_context() -> InterviewTurnContext:
    return InterviewTurnContext(
        references=(
            ReferenceCue(
                reference_id="linear",
                label="Linear-like",
                origin=ReferenceOrigin.USER_TEXT,
            ),
        )
    )


def test_legacy_state_loads_with_empty_adapter_defaults() -> None:
    state = InterviewState.model_validate_json(
        '{"interview_id":"legacy","rounds":[],"initial_context":"Build a tool"}'
    )

    assert state.reference_cues == ()
    assert state.reference_resolutions == ()
    assert state.pending_confused_terms == ()
    assert state.requirement_input_revision == 0
    assert state.requirement_distillation is None


def test_reference_merge_is_idempotent_and_invalidates_changed_inputs() -> None:
    state = InterviewState(interview_id="test", initial_context="Build a tool")

    assert state.merge_turn_context(_reference_context())
    assert state.requirement_input_revision == 1
    assert state.reference_cues[0].reference_id == "linear"

    assert not state.merge_turn_context(_reference_context())
    assert state.requirement_input_revision == 1


@pytest.mark.asyncio
async def test_first_question_never_injects_queued_reference(tmp_path) -> None:
    adapter = AsyncMock()
    adapter.complete.return_value = Result.ok(_completion("What outcome matters most?"))
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="test-model")
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    state.merge_turn_context(_reference_context())

    result = await engine.ask_next_question(state)

    assert result.value == "What outcome matters most?"
    assert "Linear" not in result.value
    adapter.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_reference_contrast_runs_after_base_answer_without_llm_call(tmp_path) -> None:
    adapter = AsyncMock()
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="test-model")
    state = InterviewState(
        interview_id="test",
        initial_context="Build a tool",
        rounds=(
            InterviewRound(
                round_number=1,
                question="What outcome matters most?",
                user_response="Fast issue triage.",
            ),
        ),
    )
    state.merge_turn_context(_reference_context())

    result = await engine.ask_next_question(state)

    assert "Linear-like" in result.value
    assert "surface look" in result.value
    assert state.reference_resolutions[0].status.value == "asked"
    adapter.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_confusion_injects_bounded_glossary_after_base_answer(tmp_path) -> None:
    adapter = AsyncMock()
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="test-model")
    state = InterviewState(
        interview_id="test",
        initial_context="Build a tool",
        rounds=(
            InterviewRound(
                round_number=1,
                question="What outcome matters most?",
                user_response="I do not understand affordance.",
            ),
        ),
        pending_confused_terms=("affordance",),
    )

    result = await engine.ask_next_question(state)

    assert "Glossary help (ui_ux_basics)" in result.value
    assert "affordance" in result.value
    assert state.pending_confused_terms == ()
    adapter.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_response_bounds_postfix_requests_before_glossary_injection(tmp_path) -> None:
    adapter = AsyncMock()
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="test-model")
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    terms = (
        "IA",
        "hierarchy",
        "microcopy",
        "affordance",
        "layout",
        "typography",
        "spacing",
        "contrast",
        "alignment",
    )
    answer = " ".join(f"{term} mean?" for term in terms)

    result = await engine.record_response(state, answer, "What needs clarification?")

    assert result.is_ok
    assert state.rounds[-1].user_response == answer
    assert state.requirement_input_revision == 1
    assert state.pending_confused_terms == terms[:8]
    question = await engine.ask_next_question(state)
    entries = [line.split(":")[0] for line in question.value.splitlines() if line.startswith("- ")]
    assert entries == ["- information architecture", "- hierarchy", "- microcopy"]
    assert state.pending_confused_terms == ()
    adapter.complete.assert_not_awaited()


def test_postfix_requests_fill_only_remaining_slots_after_structured_terms() -> None:
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    state.merge_turn_context(InterviewTurnContext(confused_terms=("Affordance", "IA")))

    terms = ("hierarchy", "microcopy", "layout", "typography", "spacing", "contrast", "alignment")
    answer = "ia mean? " + " ".join(f"{term} mean?" for term in terms)
    state.record_answer("What needs clarification?", answer)

    assert state.pending_confused_terms == ("Affordance", "IA", *terms[:6])
    question = state.next_adapter_question()
    assert question is not None
    assert question.startswith("Glossary help")


@pytest.mark.asyncio
async def test_record_response_resolves_reference_and_invalidates_cache(tmp_path) -> None:
    adapter = AsyncMock()
    engine = InterviewEngine(llm_adapter=adapter, state_dir=tmp_path, model="test-model")
    state = InterviewState(
        interview_id="test",
        initial_context="Build a tool",
        rounds=(
            InterviewRound(
                round_number=1,
                question="What outcome matters most?",
                user_response="Fast issue triage.",
            ),
        ),
    )
    state.merge_turn_context(_reference_context())
    contrast = state.next_adapter_question()
    assert contrast is not None
    state.requirement_distillation = RequirementDistillation(
        input_revision=state.requirement_input_revision,
        input_fingerprint=state.requirement_input_fingerprint(),
    )

    result = await engine.record_response(
        state,
        "Copy the speed, not the command menu.",
        contrast,
    )

    assert result.is_ok
    assert state.reference_resolutions[0].status.value == "resolved"
    assert state.reference_resolutions[0].answer == "Copy the speed, not the command menu."
    assert state.requirement_distillation is None
    assert state.requirement_input_revision == 2


def test_stale_distillation_is_discarded() -> None:
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    state.requirement_distillation = RequirementDistillation(
        input_revision=0,
        input_fingerprint=state.requirement_input_fingerprint(),
    )
    state.rounds.append(InterviewRound(round_number=1, question="Q", user_response="A"))

    assert state.discard_stale_requirement_distillation()
    assert state.requirement_distillation is None


def _asked_state() -> tuple[InterviewState, str]:
    """State with one reference contrast in ASKED status, as the engine asks it."""
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    state.merge_turn_context(_reference_context())
    state.rounds.append(
        InterviewRound(round_number=1, question="Base?", user_response="Fast triage.")
    )
    question = state.next_adapter_question()
    assert question is not None
    return state, question


def test_whitespace_drifted_echo_still_resolves_contrast() -> None:
    # A host that reflows whitespace/case in last_question must not strand the
    # resolution in ASKED: next_adapter_question never re-asks an ASKED cue, so
    # a missed match here used to block Seed generation permanently.
    state, question = _asked_state()

    drifted = "  " + question.replace("\n", "  \n\t").upper() + " \n"
    state.record_answer(drifted, "Copy the speed.")

    resolution = state.reference_resolutions[0]
    assert resolution.status.value == "resolved"
    assert resolution.answer == "Copy the speed."
    # The engine's original text stays authoritative, not the drifted echo.
    assert resolution.asked_question == question


def test_truncated_echo_resolves_via_reference_anchor() -> None:
    state, question = _asked_state()

    truncated = question.splitlines()[0]  # host dropped everything after line 1
    state.record_answer(truncated, "Avoid the command menu.")

    assert state.reference_resolutions[0].status.value == "resolved"


def test_unrelated_question_does_not_resolve_contrast() -> None:
    state, _question = _asked_state()

    state.record_answer("What database should we use?", "Postgres.")

    assert state.reference_resolutions[0].status.value == "asked"


def test_stored_question_only_round_resolves_despite_caller_echo_drift() -> None:
    # MCP transports persist the round question-only with the engine's text and
    # fill the answer later; the caller's drifted echo used to overwrite that
    # stored text before matching, defeating the engine's own record.
    state, question = _asked_state()
    state.rounds.append(InterviewRound(round_number=2, question=question, user_response=None))

    state.record_answer("Totally rephrased by the host?", "Copy the layout.")

    assert state.reference_resolutions[0].status.value == "resolved"
