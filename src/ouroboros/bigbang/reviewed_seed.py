"""Server-owned Seed finalization for an explicitly approved V1 interview."""

from typing import Any

from ouroboros.bigbang.evidence_readiness import assess_readiness
from ouroboros.bigbang.interview import InterviewState
from ouroboros.bigbang.provisional_result import attach_approved_scope, legacy_metadata_score
from ouroboros.bigbang.requirement_distillation import build_requirement_distillation
from ouroboros.core.requirement_candidate import RequirementSection, evaluate_promotion
from ouroboros.core.seed import (
    BrownfieldContext,
    ContextReference,
    EvaluationPrinciple,
    ExitCondition,
    OntologySchema,
    Seed,
    SeedMetadata,
)


def build_reviewed_seed(state: InterviewState, assessment: Any) -> Seed:
    # Never trust a passed derived assessment instead of the saved raw evidence.
    current = assess_readiness(state, assessment)
    if not state.is_complete or current["outcome"] != "ready":
        raise ValueError("Current completed evidence and exact V1 approval are required.")
    content = state.provisional_results[-1]["content"]
    criteria = content.get("acceptance_criteria", [])
    if not criteria:
        # Historical proposals remain loadable, but cannot acquire new criteria
        # merely because a later assessment quoted another part of the transcript.
        criteria = [
            e["quote"] for e in current["evidence"] if e["section"] == "acceptance_criterion"
        ]
        approved_text = [content["picture"], *content["user_statements"]]
        if not all(any(criterion in text for text in approved_text) for criterion in criteria):
            raise ValueError("Present and approve a revised V1 containing its acceptance criteria.")
    promotion = evaluate_promotion(build_requirement_distillation(state))
    if promotion.blockers:
        raise ValueError("Requirement promotion requires reopening the interview.")
    constraints = tuple(
        c.text
        for c in promotion.promoted
        if c.section in {RequirementSection.CONSTRAINT, RequirementSection.EXISTING_CONSTRAINT}
    )
    seed = Seed(
        goal=content["picture"],
        constraints=constraints,
        acceptance_criteria=tuple(criteria),
        assumptions=tuple(content["model_assumptions"]),
        ontology_schema=OntologySchema(
            name="ApprovedV1", description="The exact user-approved provisional scope."
        ),
        evaluation_principles=(
            EvaluationPrinciple(
                name="approved_scope", description="Verify the approved criteria.", weight=1.0
            ),
        ),
        exit_conditions=(
            ExitCondition(
                name="approved_criteria_met",
                description="Approved criteria are satisfied.",
                evaluation_criteria="All approved criteria pass.",
            ),
        ),
        brownfield_context=BrownfieldContext(
            project_type="brownfield" if state.is_brownfield else "greenfield",
            context_references=tuple(
                ContextReference(
                    path=entry["path"],
                    role=entry.get("role", "reference"),
                    summary=state.codebase_context,
                )
                for entry in state.codebase_paths
                if entry.get("path")
            ),
        ),
        metadata=SeedMetadata(
            interview_id=state.interview_id,
            ambiguity_score=legacy_metadata_score(state),
            gate_forced=False,
        ),
    )
    return attach_approved_scope(seed, state)
