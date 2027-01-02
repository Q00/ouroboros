"""Tests for generic reference-aware requirement distillation and filtering."""

import itertools
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.ambiguity import AmbiguityScore, ComponentScore, ScoreBreakdown
from ouroboros.bigbang.design_plan import design_assumptions
from ouroboros.bigbang.interview import InterviewRound, InterviewState
from ouroboros.bigbang.requirement_distillation import (
    anchor_promoted_requirements,
    apply_requirement_distillation,
    build_promoted_reference_seed,
    build_requirement_distillation,
    keep_refined_answers,
)
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.requirement_candidate import (
    CandidateContentSource,
    CandidateResolution,
    ConfirmationAuthority,
    RequirementCandidate,
    RequirementDistillation,
    RequirementEvidence,
    RequirementEvidenceKind,
    RequirementSection,
)
from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.core.types import Result
from ouroboros.interview_adapters import (
    InterviewTurnContext,
    ReferenceContrastResolution,
    ReferenceCue,
    ReferenceOrigin,
    ReferenceResolutionStatus,
    build_reference_contrast_question,
)
from ouroboros.providers.base import CompletionResponse, UsageInfo


def _reference_state(*, confirmation: str | None = None) -> InterviewState:
    cue = ReferenceCue(
        reference_id="linear",
        label="Linear-like",
        origin=ReferenceOrigin.USER_TEXT,
    )
    contrast_question = build_reference_contrast_question(cue)
    rounds = [
        InterviewRound(
            round_number=1,
            question="What outcome matters most?",
            user_response="Fast issue triage.",
        ),
        InterviewRound(
            round_number=2,
            question=contrast_question,
            user_response="Copy the workflow speed, not the command menu.",
        ),
    ]
    if confirmation:
        rounds.append(
            InterviewRound(
                round_number=3,
                question="Which reference traits are actual requirements?",
                user_response=confirmation,
            )
        )
    return InterviewState(
        interview_id="reference-test",
        initial_context="Build a Linear-like issue tool",
        rounds=rounds,
        reference_cues=(cue,),
        reference_resolutions=(
            ReferenceContrastResolution(
                reference_id="linear",
                status=ReferenceResolutionStatus.RESOLVED,
                asked_question=contrast_question,
                answer="Copy the workflow speed, not the command menu.",
            ),
        ),
    )


def _requirements() -> dict[str, object]:
    return {
        "goal": "Build an issue tool",
        "constraints": "Python",
        "acceptance_criteria": (
            "Keyboard-first command menu | Queue navigation | Fast issue triage"
        ),
        "ontology_name": "IssueTool",
        "ontology_description": "Issue workflow",
    }


def _low_ambiguity() -> AmbiguityScore:
    return AmbiguityScore(
        overall_score=0.1,
        breakdown=ScoreBreakdown(
            goal_clarity=ComponentScore(
                name="Goal",
                clarity_score=0.9,
                weight=0.4,
                justification="clear",
            ),
            constraint_clarity=ComponentScore(
                name="Constraints",
                clarity_score=0.9,
                weight=0.3,
                justification="clear",
            ),
            success_criteria_clarity=ComponentScore(
                name="Success",
                clarity_score=0.9,
                weight=0.3,
                justification="clear",
            ),
        ),
    )


def _extraction_response() -> CompletionResponse:
    return CompletionResponse(
        content="""GOAL: Build an issue tool
CONSTRAINTS: ["Python"]
ACCEPTANCE_CRITERIA:
AC: Keyboard-first command menu | verify: NONE | artifacts: NONE | expect: NONE
AC: Queue navigation | verify: NONE | artifacts: NONE | expect: NONE
ONTOLOGY_NAME: IssueTool
ONTOLOGY_DESCRIPTION: Issue workflow
ONTOLOGY_FIELDS: issue:string:Issue
EVALUATION_PRINCIPLES: correctness:Requirements are met:1.0
EXIT_CONDITIONS: done:All criteria met:All criteria pass
PROJECT_TYPE: greenfield""",
        model="test-model",
        usage=UsageInfo(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def test_reference_contrast_does_not_promote_inferred_acceptance_criteria() -> None:
    distillation = build_requirement_distillation(_reference_state())

    applied = apply_requirement_distillation(_requirements(), distillation)

    assert applied.promotion.is_ready_for_seed
    assert applied.requirements["acceptance_criteria"] == ()


def test_unresolved_reference_blocks_seed_generation() -> None:
    cue = ReferenceCue(
        reference_id="linear",
        label="Linear-like",
        origin=ReferenceOrigin.USER_TEXT,
    )
    state = InterviewState(
        interview_id="unresolved-reference",
        initial_context="Build an issue tool",
        rounds=[
            InterviewRound(
                round_number=1,
                question="What outcome matters most?",
                user_response="Fast issue triage.",
            )
        ],
        reference_cues=(cue,),
    )

    applied = apply_requirement_distillation({}, build_requirement_distillation(state))

    assert not applied.promotion.is_ready_for_seed
    blocker = applied.promotion.blockers[0]
    assert blocker.candidate.content_source is CandidateContentSource.REFERENCE_DERIVED
    assert blocker.candidate.resolution is CandidateResolution.UNKNOWN
    assert blocker.reason == "required_unknown"


def test_explicit_reference_confirmation_promotes_exact_user_statement() -> None:
    state = _reference_state(
        confirmation="For the Linear-like reference, keyboard-first navigation is required."
    )
    distillation = build_requirement_distillation(state)

    applied = apply_requirement_distillation(_requirements(), distillation)

    assert applied.promotion.is_ready_for_seed
    assert applied.requirements["acceptance_criteria"] == (
        "For the Linear-like reference, keyboard-first navigation is required.",
    )
    promoted = [
        candidate
        for candidate in applied.promotion.promoted
        if candidate.candidate_id == "round-3:requirement"
    ][0]
    assert promoted.content_source.value == "reference_derived"
    assert promoted.confirmation_authority.value == "user"


@pytest.mark.parametrize(
    "confirmation",
    [
        "확인된 요구사항은 키보드만으로 탐색할 수 있어야 한다는 것입니다.",
        "確認済みの要件は、キーボードだけで移動できることです。",
    ],
)
def test_non_english_confirmation_after_reference_contrast_is_preserved(
    confirmation: str,
) -> None:
    distillation = build_requirement_distillation(_reference_state(confirmation=confirmation))

    applied = apply_requirement_distillation(_requirements(), distillation)

    assert applied.promotion.is_ready_for_seed
    assert applied.requirements["acceptance_criteria"] == (confirmation,)
    promoted = [
        candidate
        for candidate in applied.promotion.promoted
        if candidate.candidate_id == "round-3:requirement"
    ][0]
    assert promoted.content_source is CandidateContentSource.USER_STATED
    assert promoted.confirmation_authority is ConfirmationAuthority.USER


def test_ordinary_follow_up_after_reference_contrast_is_not_promoted() -> None:
    distillation = build_requirement_distillation(
        _reference_state(confirmation="Maybe blue is nice.")
    )

    applied = apply_requirement_distillation(_requirements(), distillation)

    assert applied.promotion.is_ready_for_seed
    assert applied.requirements["acceptance_criteria"] == ()
    assert all(
        candidate.candidate_id != "round-3:requirement" for candidate in distillation.candidates
    )


def test_non_reference_interview_preserves_legacy_extraction() -> None:
    state = InterviewState(
        interview_id="legacy",
        initial_context="Build a CLI",
        rounds=[
            InterviewRound(
                round_number=1,
                question="What matters?",
                user_response="It must print hello.",
            )
        ],
    )
    requirements = _requirements()

    applied = apply_requirement_distillation(
        requirements,
        build_requirement_distillation(state),
    )

    assert applied.requirements == requirements


def test_promoted_reference_seed_preserves_literal_pipe_in_constraint() -> None:
    state = _reference_state(
        confirmation="The CLI must accept only --lang ko|en as the language flag."
    )
    state.rounds.append(
        InterviewRound(
            round_number=4,
            question="How is successful language selection confirmed?",
            user_response="The confirmed requirement is that the selected language is printed.",
        )
    )
    distillation = build_requirement_distillation(state)

    seed = build_promoted_reference_seed(state, distillation, ambiguity_score=0.1)

    assert seed.constraints == ("The CLI must accept only --lang ko|en as the language flag.",)

    forced_seed = build_promoted_reference_seed(
        state,
        distillation,
        ambiguity_score=0.1,
        gate_forced=True,
    )
    assert forced_seed.metadata.gate_forced is True


def test_promoted_reference_seed_preserves_literal_pipe_in_acceptance_criterion() -> None:
    state = _reference_state(
        confirmation="The confirmed requirement is that output must show ko|en verbatim."
    )
    distillation = build_requirement_distillation(state)

    seed = build_promoted_reference_seed(state, distillation, ambiguity_score=0.1)

    assert tuple(str(item) for item in seed.acceptance_criteria) == (
        "The confirmed requirement is that output must show ko|en verbatim.",
    )


def test_promoted_reference_seed_rejects_empty_contract() -> None:
    state = _reference_state()
    distillation = build_requirement_distillation(state)

    with pytest.raises(ValueError, match="no_promoted_acceptance_criteria"):
        build_promoted_reference_seed(state, distillation, ambiguity_score=0.1)


def test_reference_cue_merge_changes_fingerprint_and_revision() -> None:
    state = InterviewState(interview_id="test", initial_context="Build a tool")
    before = build_requirement_distillation(state)
    state.merge_turn_context(
        InterviewTurnContext(
            references=(
                ReferenceCue(
                    reference_id="linear",
                    label="Linear",
                    origin=ReferenceOrigin.USER_TEXT,
                ),
            )
        )
    )
    after = build_requirement_distillation(state)

    assert after.input_revision == before.input_revision + 1
    assert after.input_fingerprint != before.input_fingerprint


@pytest.mark.asyncio
async def test_seed_generator_reopens_when_no_reference_acs_are_promoted(tmp_path) -> None:
    adapter = AsyncMock()
    adapter.complete.return_value = Result.ok(_extraction_response())
    generator = SeedGenerator(
        llm_adapter=adapter,
        model="test-model",
        output_dir=tmp_path,
    )

    result = await generator.generate(_reference_state(), _low_ambiguity())

    assert result.is_err
    assert result.error.details["code"] == "interview_reopen_required"
    assert result.error.details["blockers"][0]["code"] == "no_promoted_acceptance_criteria"
    adapter.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_reference_seed_never_succeeds_with_an_empty_contract(tmp_path) -> None:
    cue = ReferenceCue(
        reference_id="dashboard-shot",
        label="dashboard reference screenshot",
        origin=ReferenceOrigin.FILE_REFERENCE,
        excerpt="A dense desktop dashboard with a sidebar and review queue.",
    )
    contrast_question = build_reference_contrast_question(cue)
    contrast_answer = (
        "Copy the compact hierarchy and sidebar placement; avoid the reference colors and branding."
    )
    rounds = [
        InterviewRound(
            round_number=1,
            question=contrast_question,
            user_response=contrast_answer,
        )
    ]
    rounds.extend(
        InterviewRound(
            round_number=index,
            question=f"Clarify dashboard behavior {index}.",
            user_response=f"""[from-user][refined]
Decision: Panel {index} stays visible after refresh.

Constraints (user-stated):
- Panel {index} uses the shared spacing scale.

Out of scope (user-stated):
- Custom themes for panel {index}.""",
        )
        for index in range(2, 12)
    )
    state = InterviewState(
        interview_id="synthetic-reference-refined",
        initial_context="Create a responsive review dashboard from a reference screenshot.",
        rounds=rounds,
        reference_cues=(cue,),
        reference_resolutions=(
            ReferenceContrastResolution(
                reference_id=cue.reference_id,
                status=ReferenceResolutionStatus.RESOLVED,
                asked_question=contrast_question,
                answer=contrast_answer,
            ),
        ),
    )
    adapter = AsyncMock()
    generator = SeedGenerator(
        llm_adapter=adapter,
        model="test-model",
        output_dir=tmp_path,
    )

    result = await generator.generate(state, _low_ambiguity())

    assert len(state.rounds) == 11
    assert result.is_err
    assert result.error.details["code"] == "interview_reopen_required"
    assert result.error.details["blockers"][0]["code"] == "no_promoted_acceptance_criteria"
    adapter.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_seed_generator_keeps_explicitly_confirmed_reference_ac(tmp_path) -> None:
    adapter = AsyncMock()
    adapter.complete.return_value = Result.ok(_extraction_response())
    generator = SeedGenerator(
        llm_adapter=adapter,
        model="test-model",
        output_dir=tmp_path,
    )
    state = _reference_state(
        confirmation="For the Linear-like reference, keyboard-first navigation is required."
    )

    result = await generator.generate(state, _low_ambiguity())

    assert result.is_ok
    assert tuple(str(item) for item in result.value.acceptance_criteria) == (
        "For the Linear-like reference, keyboard-first navigation is required.",
    )


@pytest.mark.asyncio
async def test_seed_generator_returns_typed_reopen_error_for_conflict(tmp_path) -> None:
    adapter = AsyncMock()
    generator = SeedGenerator(
        llm_adapter=adapter,
        model="test-model",
        output_dir=tmp_path,
    )
    state = InterviewState(interview_id="conflict", initial_context="Build a tool")
    fingerprint = state.requirement_input_fingerprint()
    state.requirement_distillation = RequirementDistillation(
        candidates=(
            RequirementCandidate(
                candidate_id="conflict-1",
                section=RequirementSection.ACCEPTANCE_CRITERION,
                text="Automate approval but require manual approval.",
                content_source=CandidateContentSource.USER_STATED,
                resolution=CandidateResolution.CONFLICTING,
                confirmation_authority=ConfirmationAuthority.NONE,
                evidence_ids=("user-1",),
                required=True,
            ),
        ),
        evidence=(
            RequirementEvidence(
                evidence_id="user-1",
                kind=RequirementEvidenceKind.USER_STATEMENT,
                text="Automate approval but require manual approval.",
            ),
        ),
        input_revision=state.requirement_input_revision,
        input_fingerprint=fingerprint,
    )

    result = await generator.generate(state, _low_ambiguity())

    assert result.is_err
    assert result.error.details["code"] == "interview_reopen_required"
    assert result.error.details["blockers"][0]["reason"] == "conflict_requires_tradeoff"
    adapter.complete.assert_not_awaited()


def test_resolved_reference_with_drifted_round_text_does_not_reblock() -> None:
    # The 0.52.0 field incident: the resolution ledger said RESOLVED, but the
    # persisted round question had drifted from asked_question (host-rendered
    # echo), so the round walk missed it and the unresolved-contrast blocker
    # was resurrected -- Seed generation pinned on
    # reference_confirmation_required with no way out. The ledger is the
    # authority: a RESOLVED reference must never re-block on round-text drift.
    state = _reference_state()
    drifted_rounds = list(state.rounds)
    drifted_rounds[1] = InterviewRound(
        round_number=2,
        question="[rendered by host] " + drifted_rounds[1].question[:40],
        user_response=drifted_rounds[1].user_response,
    )
    state = state.model_copy(update={"rounds": drifted_rounds})

    applied = apply_requirement_distillation(_requirements(), build_requirement_distillation(state))

    assert applied.promotion.is_ready_for_seed
    contrast = [
        candidate
        for candidate in applied.distillation.candidates
        if candidate.reference_ids == ("linear",)
        and candidate.resolution is CandidateResolution.NEEDS_CONFIRMATION
    ]
    assert len(contrast) == 1
    assert contrast[0].text == "Copy the workflow speed, not the command menu."


def test_whitespace_drifted_round_text_still_promotes_contrast_via_round_walk() -> None:
    state = _reference_state()
    drifted_rounds = list(state.rounds)
    drifted_rounds[1] = InterviewRound(
        round_number=2,
        question="  " + drifted_rounds[1].question.replace("\n", " \n ").upper(),
        user_response=drifted_rounds[1].user_response,
    )
    state = state.model_copy(update={"rounds": drifted_rounds})

    distillation = build_requirement_distillation(state)

    contrast = [
        candidate
        for candidate in distillation.candidates
        if candidate.reference_ids == ("linear",)
        and candidate.resolution is CandidateResolution.NEEDS_CONFIRMATION
    ]
    assert len(contrast) == 1
    assert contrast[0].candidate_id.startswith("round-2")


def test_anchor_backstop_appends_dropped_promoted_requirement() -> None:
    committed = "The exporter must emit RFC 3339 timestamps, required."
    state = _reference_state(confirmation=committed)
    distillation = build_requirement_distillation(state)
    applied = apply_requirement_distillation(_requirements(), distillation)

    # Simulate the LLM extraction dropping/paraphrasing the committed line.
    # "must" without a constraint marker classifies it as an acceptance
    # criterion (_CONSTRAINT_RE), so that is where the verbatim copy lands.
    requirements = {"goal": "Build an issue tool", "acceptance_criteria": ["Fast triage"]}
    updated, appended = anchor_promoted_requirements(requirements, applied.promotion)

    assert appended == 1
    assert updated["acceptance_criteria"] == ["Fast triage", committed]


def test_anchor_backstop_is_a_noop_when_wording_survived() -> None:
    committed = "The exporter must emit RFC 3339 timestamps, required."
    state = _reference_state(confirmation=committed)
    distillation = build_requirement_distillation(state)
    applied = apply_requirement_distillation(_requirements(), distillation)

    # Extraction kept the wording (whitespace/case drift tolerated) — the
    # backstop must not duplicate it.
    survived = "  The exporter must emit  RFC 3339 timestamps, REQUIRED. "
    requirements = {
        "goal": "Build an issue tool",
        "acceptance_criteria": [survived],
        "constraints": [],
    }
    updated, appended = anchor_promoted_requirements(requirements, applied.promotion)

    assert appended == 0
    assert updated["acceptance_criteria"] == [survived]
    assert updated["constraints"] == []


def _refined_state(answer: str):
    state = InterviewState(interview_id="refined", initial_context="Build an app")
    state.record_answer("What matters most?", answer)
    return build_requirement_distillation(state)


@pytest.mark.parametrize("approved", [(), ("Use macOS.",)])
@pytest.mark.parametrize("fact", ["", "app.py must be replaced."])
@pytest.mark.parametrize(
    "decision",
    [
        "Reminders must fire once.",
        "The app has to run offline.",
        "책 투표는 첫 버전에 필수",
        "마감 하루 전에 알린다.",
        "Use Stripe.",
    ],
)
def test_a_refined_answer_is_a_constraint_and_never_a_criterion(
    decision: str, fact: str, approved: tuple[str, ...]
) -> None:
    decided = f"Decision: {decision}\n\nOut of scope (user-stated):\n- Chat"
    answer = f"[from-user][refined]\n{decided}"
    if fact:
        answer += f"\n\nCodebase context (main session verified):\n- {fact}"
    distillation = _refined_state(answer)
    applied = apply_requirement_distillation(_requirements(), distillation)
    constraints = ["B"] if approved else ["B", decided]

    requirements = {"acceptance_criteria": ["A"], "constraints": ["B"]}
    kept = keep_refined_answers(requirements, distillation, approved)
    assert kept == {"acceptance_criteria": ["A"], "constraints": constraints}
    assert anchor_promoted_requirements(kept, applied.promotion) == (kept, 0)

    # Copies that the extraction itself made, with any part of the wrapping gone.
    untagged = answer.split("\n", 1)[1]
    wrapped = f"[from-user][refined]\n{decided}"
    flat = " ".join(untagged.split())
    for copy in (answer, answer.upper(), untagged, decided, wrapped, flat):
        leaked = {
            "acceptance_criteria": ["A", AcceptanceCriterionSpec(description=copy)],
            "constraints": ["B", copy],
        }
        assert keep_refined_answers(leaked, distillation, approved) == kept
        with pytest.raises(ValueError, match="observable outcomes"):
            keep_refined_answers({"acceptance_criteria": [copy]}, distillation, approved)


@pytest.mark.parametrize(
    "text",
    ["지금 추가 인터뷰를 종료한다.", "I confirm we can end it.", "Decision: End the interview."],
)
def test_a_closing_answer_binds_only_the_constraints_it_lists(text: str) -> None:
    answer = f"[from-user][refined][closure]\n{text}"
    requirements = {"acceptance_criteria": ["A"], "constraints": ["B"]}
    for copy in (answer, text, text.removeprefix("Decision: ")):
        extracted = {**requirements, "constraints": ["B", copy]}
        assert keep_refined_answers(extracted, _refined_state(answer)) == requirements

    listing = _refined_state(f"{answer}\n\nConstraints (user-stated):\n- No external database.")
    kept = keep_refined_answers(requirements, listing)
    assert kept["constraints"] == ["B", "No external database."]


def test_recorded_wordings_that_differ_only_in_case_both_survive() -> None:
    state = InterviewState(interview_id="refined", initial_context="Build an app")
    for path in ("/Foo", "/foo"):
        state.record_answer(
            f"Keep {path}?", f"[from-user][refined]\nConstraints (user-stated):\n- Preserve {path}."
        )
    kept = keep_refined_answers(
        {"acceptance_criteria": ["A"], "constraints": ["preserve /FOO."]},
        build_requirement_distillation(state),
    )
    assert kept["constraints"] == ["Preserve /Foo.", "Preserve /foo."]


def test_every_combination_of_sections_keeps_the_recorded_wording_once() -> None:
    sections = {
        "Decision: Use files.": "Decision: Use files.",
        "Constraints (user-stated):\n1. Formats:\n   - CSV\n2. Must work at 10:00.": None,
        "Reasoning:\n- It is simple.": "Reasoning:\n- It is simple.",
        "Codebase context (main session verified):\n- app.py must be replaced.": "",
    }
    limits = ["Formats:", "CSV", "Must work at 10:00."]
    for order in itertools.permutations(sections):
        for size in range(1, len(order) + 1):
            chosen = order[:size]
            body = "\n\n".join(chosen)
            distillation = _refined_state(f"[from-user][refined]\n{body}")
            decision = "\n\n".join(text for key in chosen if (text := sections[key]))
            expected = [decision] if decision else []
            if any(sections[key] is None for key in chosen):
                expected += limits
            for extracted in ([], [body], [text.upper() for text in expected]):
                requirements = {"acceptance_criteria": ["A", body], "constraints": extracted}
                kept = keep_refined_answers(requirements, distillation)
                assert " ".join(" ".join(kept["constraints"]).split()) == " ".join(
                    " ".join(expected).split()
                )
                assert kept["acceptance_criteria"] == ["A"]
                approved = keep_refined_answers(requirements, distillation, ["Other"])
                assert approved == {"acceptance_criteria": ["A"], "constraints": []}


@pytest.mark.parametrize(
    "text",
    [
        "Use files. No external database.",
        "The output includes U.S. dollars.",
        "The output includes\nU.S. dollars.",
    ],
)
@pytest.mark.parametrize("fact", ["", "\n\nCodebase context (main session verified):\n- app.py"])
def test_plain_answer_text_is_a_criterion_only_with_a_way_to_check_it(text: str, fact: str) -> None:
    distillation = _refined_state(f"[from-user][refined] {text}{fact}")
    checked = AcceptanceCriterionSpec(description=text, verify_command="python check.py")
    kept = keep_refined_answers({"acceptance_criteria": [checked]}, distillation)
    assert kept == {"acceptance_criteria": [checked], "constraints": [text]}

    unchecked = AcceptanceCriterionSpec(description=text)
    kept = keep_refined_answers({"acceptance_criteria": ["A", unchecked]}, distillation)
    assert kept == {"acceptance_criteria": ["A"], "constraints": [text]}


@pytest.mark.parametrize("closing", ["", "[closure]"])
def test_no_excerpt_of_a_recorded_answer_stays_among_the_extracted_constraints(
    closing: str,
) -> None:
    lines = [
        "Decision: Use files.",
        "Reasoning:",
        "- The server runs it.",
        "Constraints (user-stated):",
        "- Linux only.",
        "- 한국어만 쓴다.",
        "Out of scope (user-stated):",
        "- Chat",
    ]
    distillation = _refined_state(f"[from-user][refined]{closing}\n" + "\n".join(lines))
    baseline = keep_refined_answers(
        {"acceptance_criteria": ["A"], "constraints": ["Use Python."]}, distillation
    )
    for start, end in itertools.combinations(range(len(lines) + 1), 2):
        excerpt = "\n".join(lines[start:end])
        bare = " ".join(line.removeprefix("- ") for line in lines[start:end])
        for copy in (
            excerpt,
            excerpt.upper(),
            " ".join(excerpt.split()),
            excerpt.strip("- .") + ".",
            bare,
        ):
            requirements = {"acceptance_criteria": ["A"], "constraints": ["Use Python.", copy]}
            assert keep_refined_answers(requirements, distillation) == baseline
            approved = keep_refined_answers(requirements, distillation, ["macOS only."])
            assert approved["constraints"] == ["Use Python."]


_MARKS = [
    ("- ", "- "),
    ("* ", "* "),
    ("• ", "• "),
    ("1. ", "2. "),
    ("1) ", "2) "),
    ("(1) ", "(2) "),
]


@pytest.mark.parametrize("recorded", [("- ", "- "), ("* ", "* "), ("1. ", "2. ")])
@pytest.mark.parametrize("copied", [*_MARKS, ("", "")])
@pytest.mark.parametrize("gap", [" ", "\n", "\n\n"])
@pytest.mark.parametrize("change", ["same", "lower", "upper", "unpunctuated"])
def test_reformatted_copies_and_host_facts_are_recognized(
    recorded: tuple[str, str], copied: tuple[str, str], gap: str, change: str
) -> None:
    def listed(marks: tuple[str, str], gap: str) -> str:
        return f"{marks[0]}Linux only.{gap}{marks[1]}Use port 80."

    head, label = "Decision: CLI.", "Constraints (user-stated):"
    fact = "Requires Python 3.9."
    distillation = _refined_state(
        f"[from-user][refined]\n{head}\n\n{label}\n{listed(recorded, chr(10))}\n\n"
        f"Codebase context (main session verified):\n- {fact}"
    )

    def spelled(text: str) -> str:
        if change == "unpunctuated":  # The sentences lose their periods, not the list its marks.
            return text.replace("only.", "only").replace("80.", "80").replace("CLI.", "CLI")
        return {"same": text, "lower": text.lower(), "upper": text.upper()}[change]

    items = spelled(listed(copied, gap))
    section = spelled(f"{label}{gap}{listed(copied, gap)}")
    flat = spelled(f"{head}{gap}{label}{gap}{listed(copied, gap)}")
    extracted = {
        "acceptance_criteria": ["A"],
        "constraints": [items, section, flat, spelled(fact), "Use port 81."],
    }
    approved = keep_refined_answers(extracted, distillation, ["Windows only."])
    assert approved["constraints"] == ["Use port 81."]
    assert keep_refined_answers(extracted, distillation)["constraints"] == [
        "Use port 81.",
        head,
        "Linux only.",
        "Use port 80.",
    ]
    for copy in (section, flat, f"**{flat}**"):
        checked = AcceptanceCriterionSpec(description=copy, verify_command="python check.py")
        with pytest.raises(ValueError, match="observable outcomes"):
            keep_refined_answers({"acceptance_criteria": [checked]}, distillation)


def test_closing_limits_are_bound_without_the_closing_text() -> None:
    distillation = _refined_state(
        "[from-user][refined][closure] End the interview.\n\n"
        "Constraints (user-stated):\n- Use files.\n\nOut of scope (user-stated):\n- Chat"
    )
    extracted = ["End the interview.", "Use filesystem events.", "Chat history is kept."]
    kept = keep_refined_answers(
        {"acceptance_criteria": ["A"], "constraints": extracted}, distillation
    )
    assert kept["constraints"] == [
        "Use filesystem events.",
        "Chat history is kept.",
        "Out of scope (user-stated):\n- Chat",
        "Use files.",
    ]


@pytest.mark.parametrize("copy", ["Linux only.", "linux ONLY.", "Decision: Linux only."])
def test_an_extracted_decision_does_not_stay_next_to_the_approved_list(copy: str) -> None:
    decided = "Decision: Linux only.\n\nReasoning:\n- The server runs it."
    distillation = _refined_state(f"[from-user][refined]\n{decided}")
    requirements = {"acceptance_criteria": ["A"], "constraints": ["B", copy]}
    approved = keep_refined_answers(requirements, distillation, ["macOS only."])
    assert approved["constraints"] == ["B"]
    assert keep_refined_answers(requirements, distillation)["constraints"] == ["B", decided]


@pytest.mark.parametrize("gap", ["\n", "\n\n"])
@pytest.mark.parametrize("extracted", [[], ["no external  DATABASE."], ["No external database."]])
def test_listed_user_constraints_survive_in_their_exact_wording(
    gap: str, extracted: list[str]
) -> None:
    distillation = _refined_state(
        "[from-user][refined]"
        f"{gap}Codebase context (main session verified):\n- app.py is empty."
        f"{gap}Constraints (user-stated):\n- No external database.\n- Must run on Linux.\n- 한국어만 쓴다."
        f"{gap}Nice to have (user-stated):\n- Dark mode"
    )
    requirements = {"acceptance_criteria": ["A"], "constraints": extracted}
    approved = keep_refined_answers(requirements, distillation, ["Keep everything in files."])
    # Neither the recorded wording nor an extracted copy stays next to the approved list.
    assert approved == {"acceptance_criteria": ["A"], "constraints": []}
    kept = keep_refined_answers(requirements, distillation)
    assert sorted(kept["constraints"]) == sorted(
        [
            "Nice to have (user-stated):\n- Dark mode",
            "No external database.",
            "Must run on Linux.",
            "한국어만 쓴다.",
        ]
    )


def test_an_empty_constraint_section_adds_nothing() -> None:
    distillation = _refined_state("[from-user][refined]\nConstraints (user-stated):\n- None")
    requirements = {"acceptance_criteria": ["A"], "constraints": ["B"]}
    assert keep_refined_answers(requirements, distillation) == requirements


def test_a_checkable_criterion_in_the_words_of_a_plain_refined_answer_is_kept() -> None:
    distillation = _refined_state("[from-user][refined] The list must be sorted by date.")
    criterion = AcceptanceCriterionSpec(
        description="The list must be sorted by date.", verify_command="python check.py"
    )
    kept = keep_refined_answers(
        {"acceptance_criteria": [criterion], "constraints": []}, distillation
    )
    assert kept["acceptance_criteria"] == [criterion]
    assert kept["constraints"] == ["The list must be sorted by date."]


def test_design_proposals_follow_their_criterion_when_a_copy_is_removed() -> None:
    answer = "[from-user][refined]\nDecision: Use files."
    proposals = design_assumptions(
        '[{"criterion": 1, "approach": "a", "tradeoff": "t"},'
        ' {"criterion": 2, "approach": "b", "tradeoff": "t"},'
        ' {"criterion": 3, "approach": "c", "tradeoff": "t"}]',
        criterion_count=3,
    )
    kept = keep_refined_answers(
        {"acceptance_criteria": ["A", answer, "C"], "assumptions": ("Solo use", *proposals)},
        _refined_state(answer),
    )
    assert kept["acceptance_criteria"] == ["A", "C"]
    assert kept["assumptions"] == (
        "Solo use",
        "Design option for AC 1 — a (trade-off: t)",
        "Design option for AC 2 — c (trade-off: t)",
    )
