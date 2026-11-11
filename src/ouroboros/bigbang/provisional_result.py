"""Versioned scope proposals, separate from user statements and feasibility proof."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ouroboros.bigbang.evidence_readiness import Uncertainty
from ouroboros.bigbang.interview import InterviewState

NOTICE = (
    "This is a provisional minimum V1 scope. Approval confirms only this presented scope; "
    "it does not guarantee feasibility, completeness, usability or product success. "
    "You may correct, reject, or remain unsure without choosing research options."
)


class ProvisionalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    picture: str = Field(min_length=1, max_length=16000)
    user_statements: list[str] = Field(min_length=1, max_length=100)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=100)
    model_assumptions: list[str] = Field(max_length=100)
    unresolved: list[Uncertainty] = Field(max_length=100)
    feasibility_basis: str = Field(min_length=1, max_length=4000)
    minimum_scope_basis: str = Field(min_length=1, max_length=4000)

    @field_validator("picture", "feasibility_basis", "minimum_scope_basis")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The concrete picture and its scope/feasibility basis cannot be blank")
        return value


def present_result(state: InterviewState, raw: Any) -> dict[str, Any]:
    proposal = ProvisionalResult.model_validate(raw)
    for quote in proposal.user_statements:
        sources = [state.initial_context] + [
            r.user_response or "" for r in state.rounds if r.provenance == "user"
        ]
        if not quote.strip() or not any(quote in source for source in sources):
            raise ValueError("Proposed user statement is not in the saved user transcript")
    content = proposal.model_dump()
    version = len(state.provisional_results) + 1
    record = {
        "version": version,
        "content": content,
        "transcript": state.requirement_input_fingerprint(),
        "notice": NOTICE,
        "legacy_score_metadata": (
            {
                "score": state.ambiguity_score,
                "transcript": state.requirement_input_fingerprint(),
                "meaning": "Historical numeric metadata only; not current readiness evidence.",
            }
            if state.ambiguity_score is not None
            else (
                state.provisional_results[-1].get("legacy_score_metadata")
                if state.provisional_results
                else None
            )
        ),
    }
    record["digest"] = hashlib.sha256(
        json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    state.provisional_results.append(record)
    state.evidence_assessment = None
    state.evidence_completion_streak = 0
    state.evidence_completion_fingerprint = None
    return record


def confirmation_blockers(state: InterviewState) -> list[str]:
    try:
        return _confirmation_blockers(state)
    except (ValueError, TypeError, KeyError, IndexError):
        return ["Stored provisional result or response is invalid; review a new version."]


def _confirmation_blockers(state: InterviewState) -> list[str]:
    if not state.provisional_results:
        return ["Present a concrete provisional minimum V1 result and obtain explicit approval."]
    proposal = state.provisional_results[-1]
    ProvisionalResult.model_validate(proposal["content"])
    canonical = {key: value for key, value in proposal.items() if key != "digest"}
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    if proposal["digest"] != digest:
        return ["Stored V1 content changed; present and confirm a new version."]
    if proposal["transcript"] != state.requirement_input_fingerprint():
        return ["Transcript changed; present and confirm a revised V1 result."]
    if any(item["blocking"] for item in proposal["content"]["unresolved"]):
        return ["Resolve consequential decisions and present a revised V1 result."]
    if not state.provisional_responses:
        return ["The presented V1 result awaits an explicit user response."]
    response = state.provisional_responses[-1]
    if (
        response.get("provenance", "user") not in {"user", "requester"}
        or response["version"] != proposal["version"]
        or response["digest"] != proposal["digest"]
        or response["decision"] != "approve"
        or response["answer"].strip().casefold()
        not in {f"approve v{proposal['version']}", f"승인 v{proposal['version']}"}
    ):
        return ["The current V1 result has not been explicitly approved."]
    return []


def attach_approved_scope(seed: Any, state: InterviewState) -> Any:
    """Carry the exact approved record into the immutable Seed contract."""
    if not state.provisional_results:
        return seed
    blockers = confirmation_blockers(state)
    if blockers:
        raise ValueError("; ".join(blockers))
    record = json.dumps(
        {"proposal": state.provisional_results[-1], "response": state.provisional_responses[-1]},
        ensure_ascii=False,
        sort_keys=True,
    )
    return seed.model_copy(
        update={
            "goal": state.provisional_results[-1]["content"]["picture"],
            "constraints": (
                *seed.constraints,
                "Preserve this user-approved minimum V1 scope: " + record,
            ),
        }
    )


def legacy_metadata_score(state: InterviewState) -> float | None:
    """Use only an actual stored measurement; never invent a numeric score."""
    if state.ambiguity_score is not None:
        return state.ambiguity_score
    if state.provisional_results:
        snapshot = state.provisional_results[-1].get("legacy_score_metadata")
        if isinstance(snapshot, dict):
            score = snapshot.get("score")
            if type(score) in (int, float) and 0 <= score <= 1:
                return float(score)
    return None
