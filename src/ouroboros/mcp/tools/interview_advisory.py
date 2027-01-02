"""The interview's own half of its advisory turn.

The fan-out itself lives in ``question_advisory``, which serves every tool that
declares a catalog — one implementation, so the interview and the PM interview
cannot drift apart where being identical matters. What lives here is the part
that is only the interview's: the code-fact investigation request, which exists
because in this interview a code fact may become the answer.

Extracted from ``authoring_handlers`` so that module can shrink rather than
grow, which is the #1797 ratchet's standing instruction for it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ouroboros.bigbang.ambiguity import AmbiguityScore, get_milestone
from ouroboros.bigbang.interview import InterviewRound, InterviewState
from ouroboros.config import get_question_advisory_mode
from ouroboros.mcp.host_context import QuestionDeliveryCapability, current_mcp_host_context
from ouroboros.mcp.tools.advisory_dispatch import strip_bridge_notice
from ouroboros.mcp.tools.fanout import FanoutRegistry
from ouroboros.mcp.tools.question_advisory import attach_question_advisory
from ouroboros.mcp.tools.subagent import SubagentDispatchMode
from ouroboros.orchestrator.capabilities import (
    ouroboros_tool_capability_metadata,
    stable_code_investigation_question_identity,
)
from ouroboros.orchestrator.capabilities.interview_schemas import (
    interview_code_investigation_answer_contract,
)


def _milestone_for_score(score: AmbiguityScore | None) -> str | None:
    """Return the milestone label for an ambiguity score, or None."""
    if score is None:
        return None
    milestone, _ = get_milestone(score.overall_score)
    return milestone.value


_MILESTONE_RANKS = {
    "initial": 0,
    "progress": 1,
    "refined": 2,
    "ready": 3,
}


def _maybe_record_lateral_review_advisory(
    state: InterviewState,
    *,
    previous_milestone: str | None,
    score: AmbiguityScore | None,
) -> dict[str, Any] | None:
    """Return advisory meta for a first-time forward milestone transition.

    This helper is intentionally deterministic and side-effect free: it only
    computes whether the next response should carry an advisory. The caller
    persists the advised milestone after it knows a question-bearing response
    will actually be returned, so auto-complete and question-generation failure
    paths do not consume the advisory without surfacing it.
    """
    if get_question_advisory_mode() == "on_demand":
        return None
    current_milestone = _milestone_for_score(score)
    if previous_milestone is None or current_milestone is None:
        return None

    previous_rank = _MILESTONE_RANKS.get(previous_milestone)
    current_rank = _MILESTONE_RANKS.get(current_milestone)
    if previous_rank is None or current_rank is None or current_rank <= previous_rank:
        return None

    if current_milestone in state.lateral_review_advised_milestones:
        return None

    return {
        "lateral_review_recommended": True,
        "lateral_review_milestone": current_milestone,
        "lateral_review_from_milestone": previous_milestone,
        "lateral_review_reason": "first_forward_milestone_transition",
    }


def _build_code_investigation_request(
    *,
    session_id: str,
    question: str,
    last_question: str | None = None,
) -> dict[str, Any]:
    """Build stable metadata for caller-side code-fact investigation.

    The interview MCP tool is only the question generator; repo inspection runs
    in the parent runtime. This metadata gives that runtime a concrete request
    envelope keyed to the exact question text, so investigation results can be
    correlated even when the user-facing display has an ambiguity prefix.
    """
    mcp_tool_capability = ouroboros_tool_capability_metadata("ouroboros_interview")
    code_investigation = mcp_tool_capability["orchestration"]["code_investigation"]
    request: dict[str, Any] = {
        "session_id": session_id,
        "question_identity": stable_code_investigation_question_identity(question),
        "question": question,
        "investigation_goal": "describe_current_state_from_code",
        "investigation_targets": [{"target_type": "workspace", "scope": "active"}],
        "fact_categories": [
            "tech_stack",
            "frameworks",
            "dependencies",
            "current_patterns",
            "architecture",
            "file_structure",
            "configuration",
        ],
        "allowed_capabilities": ["inspect_code"],
        "repo_inspection_tool_capabilities": list(
            code_investigation["repo_inspection_tool_capabilities"]
        ),
        "confidence_policy": {
            "auto_confirm_when": ["exact manifest or config match with a single clear answer"],
            "confirmation_required_when": [
                "multiple code paths or configuration sources disagree",
                "the answer implies a product or architecture decision",
            ],
            "human_judgment_when": [
                "desired future behavior",
                "priority, scope, ownership, rollout, or acceptance criteria",
            ],
        },
        "answer_prefixes": ["[from-code]", "[from-code][auto-confirmed]"],
        "answer_contract": interview_code_investigation_answer_contract(),
        "mcp_tool_capability": mcp_tool_capability,
    }
    if last_question:
        request["last_question"] = last_question
    return request


ADVISED_QUESTION_MISSING = (
    "Send last_question with the exact question on screen: the server does not hold a "
    "question that an interview child asked."
)


def question_advisory_wanted(requested: object) -> bool:
    """Whether this call's question carries the panel, on every dispatch path."""
    return requested is True or get_question_advisory_mode() != "on_demand"


def plugin_question_advisory_meta(wanted: bool) -> dict[str, Any]:
    """Tell a plugin host whether its interview child was asked for the panel."""
    if not wanted:
        return {"question_advisory_delivery_mode": "on_demand"}
    return {
        "question_advisory_strategy": "plugin_child_question_first_advisory",
        "question_advisory_recommended": True,
    }


def plugin_question_to_advise(
    arguments: Mapping[str, Any], state: InterviewState | None
) -> str | None:
    """The displayed question a plugin caller asked for help with, if it did.

    A plugin child asks its question without recording it, so the caller that
    showed the question has to name it. A question the state did record wins.
    """
    if arguments.get("question_advisory") is not True or arguments.get("answer"):
        return None
    if state is not None and state.rounds and state.rounds[-1].user_response is None:
        return state.rounds[-1].question
    question = strip_bridge_notice(arguments.get("last_question"))
    return question if isinstance(question, str) and question.strip() else None


def adopt_displayed_question(
    arguments: Mapping[str, Any], state: InterviewState
) -> tuple[InterviewState, bool]:
    """Record the question on screen as pending when advice is asked for it.

    After a ``parent_question_required`` hand-off the caller asked its own
    question, which the interview has not recorded. Without this, asking for
    help with it would generate a different question.

    Returns the state to answer from and whether it has to be saved. A completed
    interview, whose host asks a last question before the Seed, stays as it is:
    only an answer reopens it, so the question joins a copy.
    """
    if state.rounds and state.rounds[-1].user_response is None:
        return state, False
    question = plugin_question_to_advise(arguments, state)
    if question is None:
        return state, False
    saved = not state.is_complete
    if not saved:
        state = state.model_copy(deep=True)
    state.rounds.append(
        InterviewRound(
            round_number=state.current_round_number, question=question, user_response=None
        )
    )
    state.mark_updated()
    return state, saved


def _attach_question_assist_requests(
    meta: dict[str, Any],
    *,
    session_id: str,
    question: str,
    phase: str,
    score: AmbiguityScore | None,
    last_question: str | None = None,
    dispatch_mode: SubagentDispatchMode = SubagentDispatchMode.SEQUENTIAL,
    runtime_backend: str | None = None,
    opencode_mode: str | None = None,
    fanout_registry: FanoutRegistry | None = None,
    findings_store: Any | None = None,
    requested: bool = False,
) -> None:
    """Attach the interview's code-fact request and its advisory fan-out.

    The panel costs up to six child sessions and holds the question until they
    all return, so by default a turn carries it only when this call ``requested``
    it. ``clarification.question_advisory: every_question`` attaches it to every
    question.

    The fan-out itself lives in ``question_advisory``, which serves every tool
    that declares a catalog — one implementation, so the interview and the PM
    interview cannot drift apart in the places where being identical matters.
    What stays here is the part that is only the interview's: the code-fact
    investigation request, which exists because in this interview a code fact
    may become the answer.
    """
    if not question:
        return
    host = current_mcp_host_context()
    if host.is_mcp_host and host.question_delivery is QuestionDeliveryCapability.QUESTION_ONLY:
        # Do not register a fan-out that this host has explicitly declined to
        # run. The question remains available without synchronous child work.
        meta["question_advisory_recommended"] = True
        meta["question_advisory_delivery_mode"] = "question_only_degraded"
        meta["question_advisory_degradation_reason"] = "host_requested_question_only"
        return
    code_request = _build_code_investigation_request(
        session_id=session_id,
        question=question,
        last_question=last_question,
    )
    if not question_advisory_wanted(requested):
        meta["question_advisory_delivery_mode"] = "on_demand"
        # The code-fact request starts no child session: the caller, such as the
        # Console, answers it itself.
        meta["code_investigation_request"] = code_request
        return
    attach_question_advisory(
        meta,
        tool_name="ouroboros_interview",
        session_id=session_id,
        question=question,
        phase=phase,
        ambiguity_score=score.overall_score if score is not None else None,
        milestone=_milestone_for_score(score),
        code_investigation_request=code_request,
        last_question=last_question,
        dispatch_mode=dispatch_mode,
        runtime_backend=runtime_backend,
        opencode_mode=opencode_mode,
        fanout_registry=fanout_registry,
        findings_store=findings_store,
    )
