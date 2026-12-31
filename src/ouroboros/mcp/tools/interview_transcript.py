"""Interview transcript formatting and response-size accounting."""

import re
from typing import Any

from ouroboros.bigbang.ambiguity import AmbiguityScore
from ouroboros.bigbang.answer_provenance import DECLARED_PROVENANCES, extraction_rounds
from ouroboros.bigbang.interview import (
    INITIAL_CONTEXT_SUMMARY_QUESTION,
    MAX_PROMPT_SAFE_INITIAL_CONTEXT_CHARS,
    InterviewRound,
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


def _history_answer(turn: InterviewRound, budget: int | None = None) -> str:
    """Keep provenance intact, even when only a fragment of the answer fits."""
    label = f"[{turn.provenance}] " if turn.provenance in DECLARED_PROVENANCES else ""
    prefix = f"**A{turn.round_number}:** {label}"
    answer = turn.user_response or ""
    if budget is not None and len(prefix) + len(answer) > budget:
        if turn.provenance == "observation":
            # Adopted facts carry their source in the answer, sometimes with
            # a second marker such as [auto-confirmed]. Keep both intact.
            markers = re.match(r"\s*(?:\[[^\]\n]+\])+\s*", answer)
            if not markers:
                return ""
            prefix += markers.group()
            answer = answer[markers.end() :]
        answer = _keep_ends(answer, budget - len(prefix))
    return prefix + answer if answer else ""


def _prior_history(state: InterviewState, budget: int) -> str:
    """Fit decisions first, then render the selected rounds in conversation order."""
    answered = [r for r in state.rounds[:-1] if r.user_response]
    brief = state.initial_context or ""
    if not answered:
        return _keep_ends(brief, budget)

    questions = [f"**Q{r.round_number}:** {r.question}\n" for r in answered]
    replies = [_history_answer(r) for r in answered]
    selected = [""] * len(answered)
    oversized: list[int] = []
    observations: list[int] = []
    # Charge each included block one newline. The last block needs none.
    space = budget + 1
    for i in reversed(range(len(answered))):
        turn = answered[i]
        if turn.provenance not in {"user", "requester"}:
            observations.append(i)
            continue
        pair = questions[i] + replies[i]
        if len(pair) >= space:
            if space != budget + 1:
                # Try its answer only after checking for earlier fitting pairs.
                oversized.append(i)
                continue
            # Even the newest decision alone is oversized. Retain its answer.
            pair = _history_answer(turn, budget)
        selected[i] = pair
        space -= len(pair) + 1

    # An oversized question can still have a short, explicit correction.
    for i in oversized:
        if len(replies[i]) < space:
            selected[i] = replies[i]
            space -= len(replies[i]) + 1

    # Reserve a fitting brief. For a long brief, keep both ends alongside
    # complete observation answers, sharing the space if both are oversized.
    opening = brief
    if len(brief) >= space:
        cost = sum(len(replies[i]) + 1 for i in observations)
        opening = _keep_ends(brief, (space - cost - 1) if cost <= space else (space - 1) // 2)
    if opening:
        space -= len(opening) + 1

    # Keep observation sources and answers together before adding their questions.
    for i in observations:
        if len(replies[i]) < space:
            selected[i] = replies[i]
            space -= len(replies[i]) + 1
    for i in observations:
        if selected[i] and len(questions[i]) <= space:
            selected[i] = questions[i] + selected[i]
            space -= len(questions[i])
    for i in observations:
        if not selected[i]:
            selected[i] = _history_answer(answered[i], space - 1)
            if selected[i]:
                break

    return "\n".join(filter(None, [opening, *selected]))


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
