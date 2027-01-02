"""Build and apply the derived requirement projection for interview Seeds."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import re
from typing import Any

from ouroboros.bigbang.answer_provenance import (
    WITHHELD_PROVENANCES,
    classify_answer_provenance,
)
from ouroboros.bigbang.design_plan import renumber_design_assumptions
from ouroboros.bigbang.interview import INITIAL_CONTEXT_SUMMARY_QUESTION, InterviewState
from ouroboros.bigbang.opening_seed import anchor_opening_confirmations
from ouroboros.core.requirement_candidate import (
    CandidateContentSource,
    CandidateResolution,
    ConfirmationAuthority,
    PromotionResult,
    RequirementCandidate,
    RequirementDistillation,
    RequirementEvidence,
    RequirementEvidenceKind,
    RequirementSection,
    evaluate_promotion,
)
from ouroboros.core.seed import (
    BrownfieldContext,
    ContextReference,
    EvaluationPrinciple,
    ExitCondition,
    OntologySchema,
    Seed,
    SeedMetadata,
)
from ouroboros.interview_adapters import (
    ReferenceResolutionStatus,
    candidates_from_contrast_answer,
    normalized_question_key,
)

_EXPLICIT_REQUIREMENT_RE = re.compile(
    r"(?:"
    r"\b(?:must|need(?:s|ed)? to|required?|requirement|acceptance criteri(?:on|a)|"
    r"confirm(?:ed|ing)?|shall)\b"
    r"|(?:확인|확정)(?:된|한)?\s*(?:요구\s*사항|조건)"
    r"|요구\s*사항|필수|반드시|해야\s*(?:한다|합니다|함)|되어야\s*(?:한다|합니다|함)"
    r"|確認済み|確定(?:した|済み)?|要件|必須|必要(?:です|がある)|"
    r"なければならない|べき(?:です|だ)?"
    r")",
    re.IGNORECASE,
)
_CONSTRAINT_RE = re.compile(
    r"\b(?:constraint|must not|cannot|can't|no external|only|at most|at least)\b",
    re.IGNORECASE,
)

_REFINED_ANSWER_PREFIX = "[from-user][refined]"
_CLOSURE_TAG = "[closure]"
_ANSWER_TAGS_RE = re.compile(r"\A\s*(?:\[[a-z-]+\])+\s*", re.IGNORECASE)
# The sections of the refined-answer payload in skills/interview/SKILL.md. Hosts add
# headings of their own, so any unlisted line that ends in a colon ends a list.
_SECTION_LABEL = r"^(?:Decision|Reasoning|Constraints|Out of scope|Codebase context)\b[^\n:]*:"
_ANY_HEADING = rf"(?:{_SECTION_LABEL}|^(?![-*•]|\d+[.)])\S[^\n]*:[ \t]*$)"
_LABELED_RE = re.compile(rf"[\W\d_]*{_SECTION_LABEL.removeprefix('^')}", re.IGNORECASE)
_HEADING_RE = re.compile(_ANY_HEADING, re.MULTILINE)
_CODEBASE_SECTION_RE = re.compile(
    rf"^Codebase context\b.*?(?={_SECTION_LABEL}|\Z)", re.MULTILINE | re.DOTALL | re.IGNORECASE
)
_CONSTRAINT_SECTION_RE = re.compile(
    rf"^(?:Constraints\b|제약)[^\n:]*:(.*?)(?={_ANY_HEADING}|\Z)", re.MULTILINE | re.DOTALL
)
_EXCLUSION_SECTION_RE = re.compile(
    rf"^(?:Out of scope\b|제외)[^\n:]*:.*?(?={_ANY_HEADING}|\Z)", re.MULTILINE | re.DOTALL
)
_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])[ \t]+", re.MULTILINE)
_LIST_NUMBER_RE = re.compile(r"(?<!\S)\(?(\d+)[.)](?=\s)")
_NO_CONSTRAINT = frozenset({"none", "none.", "n/a", "없음", "없음."})


@dataclass(frozen=True, slots=True)
class AppliedRequirementDistillation:
    """Requirements after the deterministic reference-aware promotion gate."""

    requirements: dict[str, Any]
    distillation: RequirementDistillation
    promotion: PromotionResult


def is_reference_aware_distillation(distillation: RequirementDistillation) -> bool:
    """Return whether reference evidence activates the deterministic Seed path."""
    return any(
        item.kind
        in {
            RequirementEvidenceKind.REFERENCE_CUE,
            RequirementEvidenceKind.REFERENCE_CONTRAST,
        }
        for item in distillation.evidence
    ) or any(
        candidate.content_source is CandidateContentSource.REFERENCE_DERIVED
        for candidate in distillation.candidates
    )


def build_requirement_distillation(state: InterviewState) -> RequirementDistillation:
    """Derive a conservative candidate projection from canonical interview inputs."""
    fingerprint = state.requirement_input_fingerprint()
    cached = state.requirement_distillation
    if cached is not None and cached.is_current(
        input_revision=state.requirement_input_revision,
        input_fingerprint=fingerprint,
    ):
        return cached

    evidence: list[RequirementEvidence] = []
    candidates: list[RequirementCandidate] = []

    if state.initial_context.strip():
        evidence_id = "initial-context"
        evidence.append(
            RequirementEvidence(
                evidence_id=evidence_id,
                kind=RequirementEvidenceKind.USER_STATEMENT,
                text=state.initial_context.strip(),
            )
        )
        candidates.append(
            RequirementCandidate(
                candidate_id="initial-goal",
                section=RequirementSection.GOAL,
                text=state.initial_context.strip(),
                content_source=CandidateContentSource.USER_STATED,
                resolution=CandidateResolution.CONFIRMED,
                confirmation_authority=ConfirmationAuthority.USER,
                evidence_ids=(evidence_id,),
                required=True,
            )
        )

    # Keyed by normalized question text: rounds can carry a host-rendered echo
    # of the asked question (whitespace/case drift), and a missed lookup here
    # used to resurrect the unresolved-contrast blocker for an already-RESOLVED
    # reference. See normalized_question_key.
    reference_by_question = {
        normalized_question_key(resolution.asked_question): cue
        for resolution in state.reference_resolutions
        for cue in state.reference_cues
        if (
            resolution.status is ReferenceResolutionStatus.RESOLVED
            and resolution.asked_question
            and resolution.answer
            and resolution.reference_id == cue.reference_id
        )
    }
    resolved_answers_by_id = {
        resolution.reference_id: resolution.answer
        for resolution in state.reference_resolutions
        if resolution.status is ReferenceResolutionStatus.RESOLVED and resolution.answer
    }
    resolved_reference_ids: set[str] = set()

    for round_data in state.rounds:
        answer = (round_data.user_response or "").strip()
        if not answer or round_data.question == INITIAL_CONTEXT_SUMMARY_QUESTION:
            continue
        if round_data.provenance in WITHHELD_PROVENANCES:
            # An adopted fact or a declared assumption, not a decision. This
            # path promotes answers to RequirementCandidates and
            # build_promoted_reference_seed emits a Seed from them with no LLM
            # in between, so withholding at prompt assembly would never reach
            # it, so the rule has to sit on this walk too (#1755). Note the
            # evidence kind below is USER_STATEMENT: either entering here
            # would be labelled a user statement. Assumptions are declared
            # only by ``ooo auto``, which supplies no reference cues, so this
            # never turns an answered contrast into an unresolved one there.
            continue
        reference_cue = reference_by_question.get(normalized_question_key(round_data.question))
        if reference_cue is not None:
            if reference_cue.reference_id in resolved_reference_ids:
                continue
            contrast_evidence, contrast_candidate = candidates_from_contrast_answer(
                cue=reference_cue,
                answer=answer,
                candidate_id_prefix=f"round-{round_data.round_number}",
            )
            evidence.append(contrast_evidence)
            candidates.append(contrast_candidate)
            resolved_reference_ids.add(reference_cue.reference_id)
            continue

        evidence_id = f"round-{round_data.round_number}:user"
        evidence.append(
            RequirementEvidence(
                evidence_id=evidence_id,
                kind=RequirementEvidenceKind.USER_STATEMENT,
                text=answer,
            )
        )
        explicitly_required = bool(_EXPLICIT_REQUIREMENT_RE.search(answer))
        if not explicitly_required:
            continue

        referenced = tuple(
            cue.reference_id
            for cue in state.reference_cues
            if cue.reference_id.casefold() in answer.casefold()
            or cue.label.casefold() in answer.casefold()
        )
        candidate_evidence_ids = [evidence_id]
        for reference_id in referenced:
            reference_evidence_id = f"round-{round_data.round_number}:reference:{reference_id}"
            evidence.append(
                RequirementEvidence(
                    evidence_id=reference_evidence_id,
                    kind=RequirementEvidenceKind.REFERENCE_CUE,
                    text=answer,
                    reference_id=reference_id,
                )
            )
            candidate_evidence_ids.append(reference_evidence_id)
        section = (
            RequirementSection.CONSTRAINT
            if _CONSTRAINT_RE.search(answer)
            else RequirementSection.ACCEPTANCE_CRITERION
        )
        candidates.append(
            RequirementCandidate(
                candidate_id=f"round-{round_data.round_number}:requirement",
                section=section,
                text=answer,
                content_source=(
                    CandidateContentSource.REFERENCE_DERIVED
                    if referenced
                    else CandidateContentSource.USER_STATED
                ),
                resolution=CandidateResolution.CONFIRMED,
                confirmation_authority=ConfirmationAuthority.USER,
                reference_ids=referenced,
                evidence_ids=tuple(candidate_evidence_ids),
                required=True,
            )
        )

    for index, cue in enumerate(state.reference_cues):
        if cue.reference_id in resolved_reference_ids:
            continue
        resolved_answer = resolved_answers_by_id.get(cue.reference_id)
        if resolved_answer and classify_answer_provenance(resolved_answer) != "observation":
            # The resolution ledger is the authority on whether a contrast was
            # answered — not a re-derivation from round question text. A
            # RESOLVED reference whose round text drifted from asked_question
            # used to fall through to the unresolved blocker below and pin
            # Seed generation on reference_confirmation_required permanently;
            # emit its contrast candidate from the stored answer instead. The
            # #1755 withholding rule still applies on this walk too: an
            # observation (adopted fact) resolving the ledger is not a user
            # decision, so it falls through to the unresolved blocker exactly
            # as the round walk would have refused it.
            contrast_evidence, contrast_candidate = candidates_from_contrast_answer(
                cue=cue,
                answer=resolved_answer,
                candidate_id_prefix=f"reference-{index}",
            )
            evidence.append(contrast_evidence)
            candidates.append(contrast_candidate)
            resolved_reference_ids.add(cue.reference_id)
            continue
        evidence_id = f"reference-{index}:cue"
        evidence.append(
            RequirementEvidence(
                evidence_id=evidence_id,
                kind=RequirementEvidenceKind.REFERENCE_CUE,
                text=cue.excerpt or cue.label,
                reference_id=cue.reference_id,
            )
        )
        candidates.append(
            RequirementCandidate(
                candidate_id=f"reference-{index}:contrast-required",
                section=RequirementSection.CONTEXT,
                text=f"Reference contrast is unresolved for {cue.label}.",
                content_source=CandidateContentSource.REFERENCE_DERIVED,
                resolution=CandidateResolution.UNKNOWN,
                confirmation_authority=ConfirmationAuthority.NONE,
                reference_ids=(cue.reference_id,),
                evidence_ids=(evidence_id,),
                required=True,
            )
        )

    return RequirementDistillation(
        candidates=tuple(candidates),
        evidence=tuple(evidence),
        input_revision=state.requirement_input_revision,
        input_fingerprint=fingerprint,
    )


def apply_requirement_distillation(
    requirements: dict[str, Any],
    distillation: RequirementDistillation,
) -> AppliedRequirementDistillation:
    """Apply the deterministic gate while preserving legacy non-reference behavior."""
    promotion = evaluate_promotion(distillation)
    if promotion.blockers:
        return AppliedRequirementDistillation(
            requirements=dict(requirements),
            distillation=distillation,
            promotion=promotion,
        )

    has_reference_context = is_reference_aware_distillation(distillation)
    if not has_reference_context:
        return AppliedRequirementDistillation(
            requirements=dict(requirements),
            distillation=distillation,
            promotion=promotion,
        )

    promoted_goals = [
        candidate.text
        for candidate in promotion.promoted
        if candidate.section is RequirementSection.GOAL
    ]
    promoted_criteria = [
        candidate.text
        for candidate in promotion.promoted
        if candidate.section is RequirementSection.ACCEPTANCE_CRITERION
    ]
    promoted_constraints = [
        candidate.text
        for candidate in promotion.promoted
        if candidate.section
        in {RequirementSection.CONSTRAINT, RequirementSection.EXISTING_CONSTRAINT}
    ]
    filtered = {
        "goal": promoted_goals[0] if promoted_goals else "Confirmed interview requirements",
        "constraints": tuple(dict.fromkeys(promoted_constraints)),
        "acceptance_criteria": tuple(promoted_criteria),
        "ontology_name": "ConfirmedRequirementContract",
        "ontology_description": "Only user-authorized interview requirements.",
        "ontology_fields": "",
        "evaluation_principles": (
            EvaluationPrinciple(
                name="confirmed_requirements",
                description="Evaluate only promoted user-authorized requirements",
                weight=1.0,
            ),
        ),
        "exit_conditions": (
            ExitCondition(
                name="confirmed_requirements_met",
                description="All promoted requirements are satisfied",
                evaluation_criteria="Every promoted acceptance criterion passes",
            ),
        ),
        "project_type": "greenfield",
    }

    return AppliedRequirementDistillation(
        requirements=filtered,
        distillation=distillation,
        promotion=promotion,
    )


def _anchor_text_key(text: str) -> str:
    """Whitespace-collapsed, casefolded comparison key for anchor membership."""
    return re.sub(r"\s+", " ", text).strip().casefold()


def _requirement_entry_text(entry: object) -> str:
    """Extract the comparable text of one extracted requirement entry.

    Extraction can yield bare strings or AC-spec-shaped mappings; the
    user-visible wording lives in the string itself or the ``description``.
    """
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return str(entry.get("description") or "")
    return str(getattr(entry, "description", entry))


def _without_list_numbers(text: str) -> str:
    """Drop numbers that count list items; "port 80." is not one of them."""
    last: int | None = None

    def drop(match: re.Match[str]) -> str:
        nonlocal last
        number = int(match[1])
        starts_line = not text[: match.start()].rpartition("\n")[2].strip()
        if starts_line or number == 1 or (last is not None and number == last + 1):
            last = number
            return " "
        return match[0]

    return _LIST_NUMBER_RE.sub(drop, text)


def _word_views(text: str) -> tuple[str, ...]:
    """Return the bare words of ``text``, with its list numbers and without them.

    Two texts with the same words in the same order are the same wording, whatever
    happened to line breaks, bullets, list numbers, punctuation and letter case.
    """
    return tuple(
        f" {' '.join(re.findall(r'[^\W_]+', view.casefold()))} "
        for view in (text, _without_list_numbers(text))
    )


@dataclass(frozen=True, slots=True)
class _RefinedAnswer:
    """A refined answer, read once: what it binds and how copies of it look."""

    binding: tuple[str, ...]
    recorded: tuple[str, ...]  # the words of the whole answer
    decided: tuple[str, ...]  # the same without the facts the host read itself
    has_sections: bool

    @classmethod
    def parse(cls, answer: str) -> _RefinedAnswer:
        untagged = _ANSWER_TAGS_RE.sub("", answer)
        decided = _CODEBASE_SECTION_RE.sub("", untagged).strip()
        listed = (
            item.strip()
            for section in _CONSTRAINT_SECTION_RE.findall(decided)
            for item in _LIST_ITEM_RE.split(section)
        )
        if _CLOSURE_TAG in answer[: len(answer) - len(untagged)]:
            # The text of a closing answer ends the interview; only its lists set limits.
            stated = tuple(text.strip() for text in _EXCLUSION_SECTION_RE.findall(decided))
        else:
            stated = (_CONSTRAINT_SECTION_RE.sub("", decided).strip(),)
        return cls(
            binding=tuple(
                part
                for part in (*stated, *listed)
                if part and part.casefold() not in _NO_CONSTRAINT
            ),
            recorded=_word_views(untagged),
            decided=_word_views(decided),
            has_sections=bool(_HEADING_RE.search(decided)),
        )

    def is_copied_by_criterion(self, entry: object) -> bool:
        """Whether a criterion is this payload, or one of its sections, and not an outcome.

        Text without tags or sections may still be a good criterion. It counts as
        one when the extraction also named a way to check it.
        """
        text = _requirement_entry_text(entry)
        untagged = _ANSWER_TAGS_RE.sub("", text)
        if not self._repeats(untagged):
            return False
        if untagged != text or _LABELED_RE.match(untagged):
            return True
        words = _word_views(untagged)
        if not set(words) & set(self.decided):
            return bool(set(words) & set(self.recorded))
        checkable = getattr(entry, "verify_command", None) or getattr(
            entry, "expected_artifacts", None
        )
        return self.has_sections or not checkable

    def is_excerpted_by_constraint(self, entry: object) -> bool:
        """Whether a constraint repeats this answer, or any part of it, word for word."""
        return self._repeats(_ANSWER_TAGS_RE.sub("", _requirement_entry_text(entry)))

    def _repeats(self, text: str) -> bool:
        return any(
            words in whole
            for words in _word_views(text)
            for whole in (*self.recorded, *self.decided)
        )


def _requirement_entries(raw: object) -> list[object]:
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return [raw] if isinstance(raw, str) and raw.strip() else []


def keep_refined_answers(
    requirements: dict[str, Any],
    distillation: RequirementDistillation,
    approved_constraints: Sequence[str] = (),
) -> dict[str, Any]:
    """Carry refined interview answers as constraints, never as acceptance criteria.

    A refined answer bundles a decision with its reasons and limits. No single
    check can pass or fail such a bundle, so a copy of it among the criteria is
    removed. Without an approved list, its decision and each limit it lists join
    the constraints in the exact recorded wording and replace a copy that differs
    only in case or spacing. An approved list is the user's last word on the whole
    interview, so earlier wording is neither added nor kept next to it.

    Raises:
        ValueError: If the extraction offered nothing but such copies as criteria.
    """
    answers = [
        _RefinedAnswer.parse(text)
        for text in dict.fromkeys(item.text for item in distillation.evidence)
        if text.startswith(_REFINED_ANSWER_PREFIX)
    ]
    if not answers:
        return requirements
    original = _requirement_entries(requirements.get("acceptance_criteria"))
    criteria = [
        entry
        for entry in original
        if not any(answer.is_copied_by_criterion(entry) for answer in answers)
    ]
    # Take every copy out first, then add the authoritative wording once.
    recorded = tuple(dict.fromkeys(text for answer in answers for text in answer.binding))
    recorded_keys = {_anchor_text_key(text) for text in recorded}
    constraints = [
        entry
        for entry in _requirement_entries(requirements.get("constraints"))
        if _anchor_text_key(_requirement_entry_text(entry)) not in recorded_keys
        and not any(answer.is_excerpted_by_constraint(entry) for answer in answers)
    ]
    if not approved_constraints:
        constraints += recorded
    if original and not criteria:
        raise ValueError(
            "ACCEPTANCE_CRITERIA only repeats recorded interview answers; "
            "name observable outcomes of the finished work instead"
        )
    updated = {**requirements, "acceptance_criteria": criteria, "constraints": constraints}
    if len(criteria) != len(original) and "assumptions" in requirements:
        kept_ids = {id(entry) for entry in criteria}
        updated["assumptions"] = renumber_design_assumptions(
            requirements["assumptions"],
            [number for number, entry in enumerate(original, start=1) if id(entry) in kept_ids],
        )
    return updated


def approved_constraints_note(approved: Sequence[str]) -> str:
    """Tell the extraction which constraints the Seed will carry anyway.

    The caller appends the approved wording itself. Without this note the model
    restates the same rules in other words and the Seed holds each rule twice.
    """
    if not approved:
        return ""
    listed = json.dumps(list(approved), ensure_ascii=False)
    return (
        "\n\nThe user approved these constraints and the Seed already carries them word for "
        f"word:\n{listed}\nFollow them in every field, but list in CONSTRAINTS only what they "
        "do not already say; use `[]` when nothing is left."
    )


def anchor_promoted_requirements(
    requirements: dict[str, Any],
    promotion: PromotionResult,
) -> tuple[dict[str, Any], int]:
    """Append promoted user requirements the LLM extraction dropped or re-worded.

    The verbatim-anchor backstop at the SeedGenerator chokepoint
    (grounded-lateral RFC D6, owner decision 2026-09-01): a requirement the
    user explicitly committed during the interview (promoted candidate,
    CONFIRMED by USER authority) must reach the Seed in the user's own
    wording. LLM extraction remains the composer for everything else — this
    only *adds*, never rewrites or removes, so extraction quality is
    untouched while no committed requirement can silently vanish or survive
    only as a paraphrase.

    Membership is judged by whitespace/case-normalized equality — no
    similarity scoring, so a paraphrase does not count as present and the
    verbatim original is appended alongside it. That duplication is the
    deliberate price of the guarantee, and it is bounded: only answers that
    matched the explicit-requirement pattern ever become promoted candidates.

    Refined answers are not handled here: see :func:`keep_refined_answers`.

    Returns the (possibly updated) requirements dict and how many verbatim
    entries were appended.
    """
    section_keys = {
        RequirementSection.CONSTRAINT: "constraints",
        RequirementSection.EXISTING_CONSTRAINT: "constraints",
        RequirementSection.ACCEPTANCE_CRITERION: "acceptance_criteria",
    }
    appended = 0
    updated = dict(requirements)
    for candidate in promotion.promoted:
        key = section_keys.get(candidate.section)
        if key is None:
            continue
        if candidate.resolution is not CandidateResolution.CONFIRMED:
            continue
        if candidate.confirmation_authority is not ConfirmationAuthority.USER:
            continue
        text = candidate.text.strip()
        if not text or text.startswith(_REFINED_ANSWER_PREFIX):
            continue
        existing = _requirement_entries(updated.get(key))
        anchor_key = _anchor_text_key(text)
        if any(
            _anchor_text_key(_requirement_entry_text(entry)) == anchor_key for entry in existing
        ):
            continue
        existing.append(text)
        updated[key] = existing
        appended += 1
    return updated, appended


def _normalized_requirement_values(raw_value: object) -> tuple[str, ...]:
    """Normalize promoted requirement values without splitting literal pipes.

    Promoted candidates carry verbatim user statements, so a delimiter-based
    round trip would corrupt values that legitimately contain ``|`` (#1696).
    A plain string therefore stays one value instead of being pipe-split.
    """
    if isinstance(raw_value, str):
        value = raw_value.strip()
        return (value,) if value else ()
    if isinstance(raw_value, list | tuple):
        return tuple(item for item in (str(entry).strip() for entry in raw_value) if item)
    return ()


def build_promoted_reference_seed(
    state: InterviewState,
    distillation: RequirementDistillation,
    *,
    ambiguity_score: float,
    gate_forced: bool | None = None,
) -> Seed:
    """Build a Seed without exposing reference-aware sessions to LLM extraction.

    ``gate_forced`` is supplied by the Gen-1 caller so this fast path carries
    the same ambiguity-gate provenance as the regular extraction path.
    """
    applied = apply_requirement_distillation({}, distillation)
    readiness = seed_readiness_details(
        applied.promotion,
        require_promoted_acceptance_criteria=True,
    )
    if readiness["blockers"]:
        raise ValueError(readiness)
    requirements = applied.requirements
    constraints = _normalized_requirement_values(requirements.get("constraints"))
    criteria = _normalized_requirement_values(requirements.get("acceptance_criteria"))
    context_references = tuple(
        ContextReference(
            path=entry.get("path", ""),
            role=entry.get("role", "reference"),
            summary=state.codebase_context,
        )
        for entry in state.codebase_paths
        if entry.get("path")
    )
    brownfield_context = BrownfieldContext(
        project_type="brownfield" if state.is_brownfield else "greenfield",
        context_references=context_references,
    )
    seed = Seed(
        goal=str(requirements["goal"]),
        constraints=constraints,
        acceptance_criteria=criteria,
        ontology_schema=OntologySchema(
            name="ConfirmedRequirementContract",
            description="Only user-authorized interview requirements.",
        ),
        evaluation_principles=(
            EvaluationPrinciple(
                name="confirmed_requirements",
                description="Evaluate only promoted user-authorized requirements.",
                weight=1.0,
            ),
        ),
        exit_conditions=(
            ExitCondition(
                name="confirmed_requirements_met",
                description="All promoted requirements are satisfied.",
                evaluation_criteria="Every promoted acceptance criterion passes.",
            ),
        ),
        brownfield_context=brownfield_context,
        metadata=SeedMetadata(
            ambiguity_score=ambiguity_score,
            gate_forced=gate_forced,
            interview_id=state.interview_id,
        ),
    )
    return anchor_opening_confirmations(seed, state)


def seed_readiness_details(
    promotion: PromotionResult,
    *,
    require_promoted_acceptance_criteria: bool = False,
) -> dict[str, Any]:
    """Return typed caller metadata for Seed readiness blockers."""
    blockers = []
    for decision in promotion.blockers:
        candidate = decision.candidate
        code = decision.reason
        if (
            candidate.content_source is CandidateContentSource.REFERENCE_DERIVED
            and candidate.resolution is not CandidateResolution.CONFIRMED
        ):
            code = "reference_confirmation_required"
        blockers.append(
            {
                "candidate_id": candidate.candidate_id,
                "code": code,
                "reason": decision.reason,
                "section": candidate.section.value,
                "reference_ids": list(candidate.reference_ids),
            }
        )
    if (
        not blockers
        and require_promoted_acceptance_criteria
        and not any(
            candidate.section is RequirementSection.ACCEPTANCE_CRITERION
            for candidate in promotion.promoted
        )
    ):
        blockers.append(
            {
                "candidate_id": "promoted-acceptance-criteria",
                "code": "no_promoted_acceptance_criteria",
                "reason": "no_promoted_acceptance_criteria",
                "section": RequirementSection.ACCEPTANCE_CRITERION.value,
                "reference_ids": [],
            }
        )
    return {
        "code": "interview_reopen_required",
        "blockers": blockers,
    }


__all__ = [
    "AppliedRequirementDistillation",
    "apply_requirement_distillation",
    "build_promoted_reference_seed",
    "build_requirement_distillation",
    "is_reference_aware_distillation",
    "seed_readiness_details",
]
