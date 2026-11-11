"""Opt-in, transcript-grounded readiness assessment for interview Seeds.

This is a transparent rubric, not a measurement of human understanding. It
accepts judgments from any caller and verifies their provenance against the
current session. Scores and historical completion flags have no authority.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ouroboros.bigbang.interview import InterviewState, initial_context_summary_missing
from ouroboros.bigbang.requirement_distillation import (
    build_requirement_distillation,
    is_reference_aware_distillation,
    seed_readiness_details,
)
from ouroboros.core.requirement_candidate import evaluate_promotion


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    section: Literal["goal", "acceptance_criterion", "constraint"]
    source: Literal["initial_context", "round"]
    quote: str = Field(min_length=1, max_length=8000)
    round_number: int | None = None


class Uncertainty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    description: str = Field(min_length=1, max_length=2000)
    blocking: bool


class AssessmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    judgment: Literal["ready", "not_ready", "unable_to_assess"]
    rationale: str = Field(min_length=1, max_length=4000)
    evidence: list[Evidence] = Field(max_length=100)
    uncertainties: list[Uncertainty] = Field(max_length=100)
    restatement_offered: bool
    restatement_taken: bool
    model_inferences: list[str] = Field(default_factory=list, max_length=100)


def assess_readiness(state: InterviewState, raw: Any) -> dict[str, Any]:
    """Evaluate a caller's rubric against current transcript and safety gates.

    Invalid/missing assessments are unknown, rather than optimistic defaults.
    Evidence is quoted exactly from user-authored material; inference never
    becomes a requirement merely because it appears in an assessment.
    """
    try:
        assessment = AssessmentInput.model_validate(raw)
    except (ValidationError, TypeError, ValueError):
        return {
            "outcome": "unable_to_assess",
            "evidence": [],
            "uncertainties": ["Assessment missing or invalid."],
            "intent_provenance": {"restatement_offered": False, "restatement_taken": False},
        }

    from ouroboros.bigbang.provisional_result import confirmation_blockers

    blockers: list[str] = confirmation_blockers(state)
    for item in assessment.evidence:
        quote = item.quote.strip()
        if not quote:
            blockers.append("Evidence quote is blank.")
            continue
        if item.source == "initial_context":
            source = state.initial_context if item.round_number is None else ""
        else:
            rounds = [r for r in state.rounds if r.round_number == item.round_number]
            source = (
                (rounds[0].user_response or "")
                if len(rounds) == 1 and rounds[0].provenance == "user"
                else ""
            )
        if quote not in source:
            blockers.append(f"Unverified user evidence: {item.section} ({item.source}).")
    sections = {e.section for e in assessment.evidence}
    if "goal" not in sections:
        blockers.append("User-stated intended outcome is missing.")
    if "acceptance_criterion" not in sections:
        blockers.append("An observable acceptance criterion is missing.")
    if not assessment.restatement_offered:
        blockers.append("An opportunity to restate the intended outcome has not been offered.")
    if assessment.restatement_taken and not assessment.restatement_offered:
        blockers.append("Restatement provenance is inconsistent.")
    if initial_context_summary_missing(state):
        blockers.append("Initial context summary required before Seed generation.")
    assessment_failed = False
    safeguards: list[dict[str, Any]] = []
    try:
        distillation = build_requirement_distillation(state)
        promotion = evaluate_promotion(distillation)
        safeguards = seed_readiness_details(
            promotion,
            require_promoted_acceptance_criteria=is_reference_aware_distillation(distillation),
        )["blockers"]
    except (ValidationError, ValueError):
        assessment_failed = True
        blockers.append("Unable to evaluate requirement promotion safeguards.")
    if safeguards:
        blockers.append(
            "Existing requirement promotion safeguards require reopening the interview."
        )
    for uncertainty in assessment.uncertainties:
        if uncertainty.blocking:
            blockers.append(uncertainty.description)
    outcome = assessment.judgment
    if assessment_failed:
        outcome = "unable_to_assess"
    elif blockers and outcome == "ready":
        outcome = "not_ready"
    return {
        "outcome": outcome,
        "rationale": assessment.rationale,
        "evidence": [e.model_dump() for e in assessment.evidence],
        "uncertainties": [u.model_dump() for u in assessment.uncertainties],
        "blockers": blockers,
        "requirement_safeguards": safeguards,
        "scope_response": state.provisional_responses[-1]
        if not confirmation_blockers(state)
        else None,
        "confirmed_result": state.provisional_results[-1]
        if not confirmation_blockers(state)
        else None,
        "intent_provenance": {
            "user_stated_goal": [e.quote for e in assessment.evidence if e.section == "goal"],
            "model_inferences": assessment.model_inferences,
            "restatement_offered": assessment.restatement_offered,
            "restatement_taken": assessment.restatement_taken,
        },
    }
