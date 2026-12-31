"""Interview transcript formatting and response-size accounting."""

from typing import Any

from ouroboros.bigbang.ambiguity import AmbiguityScore
from ouroboros.bigbang.answer_provenance import DECLARED_PROVENANCES, extraction_rounds
from ouroboros.bigbang.interview import (
    INITIAL_CONTEXT_SUMMARY_QUESTION,
    MAX_PROMPT_SAFE_INITIAL_CONTEXT_CHARS,
    InterviewState,
)
from ouroboros.mcp.tools.interview_advisory import _milestone_for_score
from ouroboros.mcp.tools.question_advisory import build_question_advisory_request


def _compute_transcript_chars(state: InterviewState) -> int:
    """Sum question + user_response length over every round in ``state``.

    Used by the response-shape diagnostic event (Q00/ouroboros#831) so we
    can correlate hang reports with cumulative interview context size.
    """
    total = 0
    for round_data in state.rounds:
        total += len(round_data.question or "")
        total += len(round_data.user_response or "")
    return total


def _keep_ends(text: str, budget: int) -> str:
    """Keep an opening instruction and a late correction within the dispatch budget."""
    if len(text) <= budget:
        return text
    marker = " … [truncated] … "
    keep = budget - len(marker)
    if keep < 2:
        return ""
    return text[: keep // 2] + marker + text[-(keep - keep // 2) :]


def _prior_history(state: InterviewState, budget: int) -> str:
    """Keep the last decision and the most recent source together in a short history."""
    answered = [r for r in state.rounds[:-1] if r.user_response]
    if not answered:
        return _keep_ends(state.initial_context or "", budget)
    brief = state.initial_context or ""
    questions: list[str] = []
    replies: list[str] = []
    decision: int | None = None
    for index, turn in enumerate(answered):
        label = f"[{turn.provenance}] " if turn.provenance in DECLARED_PROVENANCES else ""
        questions.append(f"**Q{turn.round_number}:** {turn.question}\n")
        replies.append(f"**A{turn.round_number}:** {label}{turn.user_response}")
        if turn.provenance in {"user", "requester"}:
            decision = index

    # A short decision like "No" needs its question. Give it and the latest
    # observation their combined space before dropping any earlier replies.
    recent = len(replies) - 1
    priority = [recent]
    if decision is not None and decision != recent:
        priority.insert(0, decision)
    pair_size = sum(len(questions[i]) + len(replies[i]) for i in priority) + len(priority) - 1
    # Only divide the space when the full pairs won't fit, or when the
    # initial brief is the sole user decision competing with an observation.
    limit = budget if decision is not None and pair_size <= budget else (budget - 1) // 2
    for i in priority:
        if len(questions[i]) + len(replies[i]) <= limit:
            replies[i] = questions[i] + replies[i]
            questions[i] = ""

    compact = "\n".join(replies)
    if len(compact) <= budget:
        remaining = budget - len(compact) - (1 if brief else 0)
        reserved = min(len(brief), budget // 2)
        for index in reversed(range(len(answered))):
            if len(questions[index]) <= remaining - reserved:
                replies[index] = questions[index] + replies[index]
                remaining -= len(questions[index])
        compact = "\n".join(replies)
    elif decision is not None and pair_size <= budget:
        compact = "\n".join(replies[i] for i in priority)
    else:
        if decision == recent:
            return _keep_ends(replies[recent], budget)
        previous = replies[decision] if decision is not None else brief
        opening = _keep_ends(previous, budget // 2)
        if not opening:
            return _keep_ends(replies[recent], budget)
        return opening + "\n" + _keep_ends(replies[recent], budget - len(opening) - 1)

    opening = _keep_ends(brief, budget - len(compact) - 1)
    return opening + "\n" + compact if opening else compact


def _latest_prompt_answer(state: InterviewState | None, answer: str | None) -> str | None:
    """Keep declared sources visible in the separate latest-answer section."""
    if not answer or not state or not state.rounds:
        return answer
    turn = state.rounds[-1]
    if turn.provenance == "user" or turn.user_response != answer:
        return answer
    from ouroboros.mcp.tools.subagent import _INTERVIEW_SUBAGENT_MAX_ANSWER_CHARS

    return _keep_ends(f"[{turn.provenance}] {answer}", _INTERVIEW_SUBAGENT_MAX_ANSWER_CHARS)


def _format_interview_transcript(
    state: InterviewState, *, withhold_observations: bool = False
) -> str:
    """Label sources for the interviewer. Keep Seed extraction separate and unabridged."""
    from ouroboros.mcp.tools import subagent

    history_budget = subagent._INTERVIEW_SUBAGENT_MAX_PREVIOUS_TRANSCRIPT_CHARS
    answer_budget = subagent._INTERVIEW_SUBAGENT_MAX_TRANSCRIPT_ANSWER_CHARS
    lines: list[str] = []
    if state.initial_context:
        lines.extend([f"**Initial Context:** {state.initial_context}", ""])
    if withhold_observations:
        for item in extraction_rounds(state):
            lines.append(f"**Q{item.round_number}:** {item.question}")
            if item.answer:
                lines.append(f"**A{item.round_number}:** {item.answer}")
            lines.append("")
        return "\n".join(lines).rstrip()

    if not state.rounds:
        return _keep_ends("\n".join(lines).rstrip(), history_budget)
    for turn in state.rounds:
        latest = turn is state.rounds[-1]
        if latest and len("\n".join(lines).rstrip()) > history_budget:
            # The dispatcher otherwise takes a raw tail, which can drop the
            # provenance while retaining an assumption as apparent user text.
            lines = [_prior_history(state, history_budget), ""]
        question, answer = turn.question, turn.user_response
        if answer and turn.provenance in DECLARED_PROVENANCES:
            label = f"[{turn.provenance}] "
            if len(label) + len(answer) <= answer_budget:
                answer = label + answer
            else:
                # A label must never displace an otherwise intact answer.
                question = f"[Answer source: {turn.provenance}] {question}"
        if answer and latest and turn.provenance in {"user", "requester"}:
            answer = _keep_ends(answer, answer_budget)
        lines.append(f"**Q{turn.round_number}:** {question}")
        if answer:
            lines.append(f"**A{turn.round_number}:** {answer}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _build_question_advisory_request(
    *,
    session_id: str,
    question: str,
    phase: str,
    score: AmbiguityScore | None,
    code_investigation_request: dict[str, Any] | None = None,
    last_question: str | None = None,
) -> dict[str, Any]:
    """Build the interview's advisory request. Kept for existing importers.

    The builder moved to ``question_advisory`` and is shared with every tool
    that declares a catalog; this signature stays so a caller that had the
    interview's ambiguity score in hand does not have to unpack it here.
    """
    return build_question_advisory_request(
        tool_name="ouroboros_interview",
        session_id=session_id,
        question=question,
        phase=phase,
        ambiguity_score=score.overall_score if score is not None else None,
        milestone=_milestone_for_score(score),
        code_investigation_request=code_investigation_request,
        last_question=last_question,
    )


def _count_answered_rounds(state: InterviewState) -> int:
    """Return the number of completed interview rounds."""
    return sum(1 for round_data in state.rounds if round_data.user_response is not None)


def _is_initial_context_length_guard_question(question: str) -> bool:
    """Return True when ``question`` is the length-guard meta-directive.

    The interview engine surfaces a fixed string as the "next question" when
    ``initial_context`` exceeds ``MAX_PROMPT_SAFE_INITIAL_CONTEXT_CHARS``.
    That string is not a real interview question — it asks the *caller* to
    re-send a shorter summary — so MCP responses carrying it must carry a
    distinguishing meta signal.  See Q00/ouroboros#831.
    """
    return question == INITIAL_CONTEXT_SUMMARY_QUESTION


def _length_guard_meta_fields() -> dict[str, Any]:
    """Return the meta keys that mark a length-guard response.

    The handler merges these into the existing ``meta`` dict (``session_id``,
    ``ambiguity_score``, etc.) when the returned question is the length-guard
    meta-directive.  Clients can branch on ``meta.reason`` to handle the case
    programmatically instead of mis-routing the question to a human via
    AskUserQuestion.
    """
    return {
        "recoverable": True,
        "reason": "initial_context_too_large",
        "expected_action": "resend_with_summary",
        "max_chars": MAX_PROMPT_SAFE_INITIAL_CONTEXT_CHARS,
    }


_QUESTION_GENERATION_ENVELOPE_VIOLATION = "ToolUseBlockViolation"


def _provider_error_type(error: Any) -> str | None:
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        error_type = details.get("error_type")
        if isinstance(error_type, str) and error_type:
            return error_type
    return None


def _is_question_generation_envelope_violation(error: Any) -> bool:
    """Return true for strict provider tool-envelope violations."""
    provider_error_type = _provider_error_type(error)
    if provider_error_type == _QUESTION_GENERATION_ENVELOPE_VIOLATION:
        return True
    return _QUESTION_GENERATION_ENVELOPE_VIOLATION in str(error)
