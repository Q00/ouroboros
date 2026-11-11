"""Persist the exact presented result and an explicit version-bound user response."""

from __future__ import annotations

import json
from typing import Any

from ouroboros.bigbang.interview import InterviewStatus
from ouroboros.bigbang.provisional_result import NOTICE, confirmation_blockers, present_result
from ouroboros.core.types import Result
from ouroboros.mcp.errors import MCPToolError
from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult


async def handle_provisional_result(handler: Any, arguments: dict[str, Any]) -> Any:
    from ouroboros.bigbang.answer_provenance import declare_provenance
    from ouroboros.bigbang.interview import InterviewRound
    from ouroboros.core.security import InputValidator
    from ouroboros.mcp.tools.authoring_handlers import (
        REQUIRED_CLIENT_GATES,
        IntentGuardStatus,
        _classify_interview_answer_source,
        _format_intent_guard_blocker,
        _guard_interview_answer,
        _plugin_load_state,
        _plugin_save_state,
        echo_carries_dispatch,
        strip_bridge_notice,
    )
    from ouroboros.mcp.tools.evidence_completion import complete_with_evidence

    def error(message: str) -> Any:
        return Result.err(MCPToolError(message, tool_name="ouroboros_interview"))

    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return error("A saved session_id is required for a provisional result.")
    loaded = await _plugin_load_state(handler.resolved_state_dir(), session_id)
    if loaded.is_err:
        return error(str(loaded.error))
    state = loaded.value
    from ouroboros.mcp.tools.authoring_handlers import _normalized_turn_context

    answer = arguments.get("answer")
    response = arguments.get("result_response")
    last_question = arguments.get("last_question")
    pending = (
        state.rounds[-1].question
        if state.rounds and state.rounds[-1].user_response is None
        else None
    )
    question = (
        (pending if echo_carries_dispatch(last_question) else last_question or pending)
        if pending
        else strip_bridge_notice(last_question)
        or (
            "Corrections to provisional V1 " + str(response.get("version"))
            if isinstance(response, dict) and response.get("decision") == "correct"
            else "V1 clarification"
        )
    )
    provenance = "user"
    if answer:
        valid, message = InputValidator.validate_user_response(answer)
        if not valid:
            return error(message)
        report = _guard_interview_answer(
            state=state, question=question, answer=answer, arguments=arguments
        )
        if report.status is IntentGuardStatus.FAIL:
            return error(_format_intent_guard_blocker(report))
        # Use the same attribution entry point as ordinary interview answers.
        incoming = InterviewRound(round_number=1, question=question, user_response=answer)
        declare_provenance(incoming, arguments)
        provenance = incoming.provenance
        source = _classify_interview_answer_source(answer)
        if source == "generated" and provenance == "user":
            provenance = "assumption"
        elif source == "requester" and provenance == "user":
            provenance = "requester"
        if isinstance(response, dict) and response.get("decision") == "approve":
            if (
                provenance not in {"user", "requester"}
                or _classify_interview_answer_source(answer) == "generated"
            ):
                return error(
                    "Approval requires a user-authored answer, not an assumption or observation."
                )

    def record_answer() -> None:
        recorded = state.record_answer(question, answer)
        recorded.provenance = provenance
        state.clear_stored_ambiguity()

    if state.merge_turn_context(_normalized_turn_context(arguments)):
        saved_context = await _plugin_save_state(handler.resolved_state_dir(), state)
        if saved_context.is_err:
            return error(str(saved_context.error))
    answer = arguments.get("answer")
    if "provisional_result" in arguments and "result_response" in arguments:
        return error("Present the result before submitting a response in a later turn.")
    try:
        if "provisional_result" in arguments:
            if answer:
                return error("Present the result separately from an answer.")
            present_result(state, arguments["provisional_result"])
            state.status = InterviewStatus.IN_PROGRESS
        elif "result_response" in arguments:
            response = arguments["result_response"]
            if not isinstance(response, dict) or set(response) != {"version", "decision"}:
                return error("result_response requires only version and decision.")
            if not state.provisional_results:
                return error("Present a V1 result before recording a response.")
            proposal = state.provisional_results[-1]
            version = response["version"]
            decision = response["decision"]
            if type(version) is not int or version != proposal["version"]:
                return error("Response version does not match the presented result.")
            if decision not in {"approve", "correct", "reject", "unknown"}:
                return error("Decision must be approve, correct, reject or unknown.")
            if not isinstance(answer, str) or not answer.strip():
                return error("The exact explicit user answer is required.")
            # A done marker, silence, or model interpretation never constitutes consent.
            if decision == "approve" and answer.strip().casefold() not in {
                f"approve v{version}",
                f"승인 v{version}",
            }:
                return error(f"Approval requires the explicit user answer 'approve v{version}'.")
            state.provisional_responses.append(
                {
                    "version": version,
                    "digest": proposal["digest"],
                    "decision": decision,
                    "answer": answer,
                    "provenance": provenance,
                }
            )
            state.evidence_completion_streak = 0
            state.evidence_completion_fingerprint = None
            state.status = InterviewStatus.IN_PROGRESS
            if decision == "correct":
                record_answer()
        elif answer and "evidence_readiness" not in arguments:
            from ouroboros.mcp.tools.interview_completion_signal import (
                _is_interview_completion_signal,
                _is_safe_default_synthesis_completion,
            )

            if _is_safe_default_synthesis_completion(answer):
                return error("Automatic synthesis cannot replace explicit user completion.")
            if _is_interview_completion_signal(answer):
                arguments = {**arguments, "evidence_readiness": state.evidence_assessment}
                return await complete_with_evidence(handler, arguments)
            if not pending and not last_question:
                return error(
                    "Cannot record answer after an answered round without the exact follow-up last_question."
                )
            record_answer()
            state.status = InterviewStatus.IN_PROGRESS
        elif "evidence_readiness" in arguments:
            from ouroboros.mcp.tools.interview_completion_signal import (
                _is_interview_completion_signal,
                _is_safe_default_synthesis_completion,
            )

            if not _is_interview_completion_signal(answer) or _is_safe_default_synthesis_completion(
                answer
            ):
                return error("Evidence readiness requires an explicit done answer.")
            return await complete_with_evidence(handler, arguments)
    except (ValueError, TypeError, KeyError) as exc:
        return error(f"Invalid provisional result: {exc}")
    saved = await _plugin_save_state(handler.resolved_state_dir(), state)
    if saved.is_err:
        return error(str(saved.error))
    blockers = confirmation_blockers(state)
    current = state.provisional_results[-1] if state.provisional_results else None
    payload = {
        "provisional_result": current,
        "responses": state.provisional_responses,
        "blockers": blockers,
        "notice": NOTICE,
        "next_action": (
            f"Review the result; reply approve v{current['version']}, corrections, rejection, or uncertainty."
            if blockers and current
            else (
                "Continue the interview and present a concrete minimum V1 for user review."
                if current is None
                else "Assess readiness using current evidence, then explicitly send done."
            )
        ),
    }
    return Result.ok(
        MCPToolResult(
            content=(
                MCPContentItem(type=ContentType.TEXT, text=json.dumps(payload, ensure_ascii=False)),
            ),
            meta={
                "session_id": session_id,
                "seed_ready": False,
                "completed": state.is_complete,
                "readiness_mode": state.readiness_mode,
                "required_client_gates": REQUIRED_CLIENT_GATES,
            },
        )
    )


def session_policy(arguments: dict[str, Any], state: Any) -> dict[str, Any]:
    """A reviewed session cannot fall back to numeric readiness by omission."""
    if state.readiness_mode == "evidence" or state.provisional_results:
        return {
            **arguments,
            "evidence_readiness": arguments.get("evidence_readiness", state.evidence_assessment),
        }
    return arguments


def provisional_result_parameters() -> tuple[Any, ...]:
    from ouroboros.mcp.types import MCPToolParameter, ToolInputType

    return (
        MCPToolParameter(
            name="readiness_mode",
            type=ToolInputType.STRING,
            required=False,
            description="New MCP interviews default to evidence and explicit V1 approval. legacy selects the historical score policy at creation only; existing sessions retain saved policy.",
        ),
        MCPToolParameter(
            name="provisional_result",
            type=ToolInputType.OBJECT,
            description="Model-synthesized minimum V1: picture, user_statements, model_assumptions, unresolved, feasibility_basis, minimum_scope_basis. Present before confirmation.",
            required=False,
        ),
        MCPToolParameter(
            name="result_response",
            type=ToolInputType.OBJECT,
            description="Presented version and decision: approve/correct/reject/unknown. answer carries the exact user response. Explicit approval: approve vN.",
            required=False,
        ),
    )


async def route_provisional_result(handler: Any, arguments: dict[str, Any], *, action: str) -> Any:
    from ouroboros.mcp.tools.authoring_handlers import _plugin_load_state

    if "provisional_result" in arguments or "result_response" in arguments:
        if action in {"start", "calibrate"}:
            return Result.err(
                MCPToolError(
                    "Use a saved interview for result review.", tool_name="ouroboros_interview"
                )
            )
        return await handle_provisional_result(handler, arguments)
    session_id = arguments.get("session_id")
    if session_id and action != "start":
        current = await _plugin_load_state(handler.resolved_state_dir(), session_id)
        if current.is_ok and (
            current.value.readiness_mode == "evidence" or current.value.provisional_results
        ):
            return await handle_provisional_result(handler, arguments)
    return None


def seed_persistence_error(error: Any) -> Any:
    return Result.err(MCPToolError(str(error), tool_name="ouroboros_generate_seed"))


def validate_creation_policy(arguments: dict[str, Any]) -> MCPToolError | None:
    """Only creation may select policy; omission preserves saved legacy behavior."""
    mode = arguments.get("readiness_mode", "evidence")
    if mode not in ("legacy", "evidence"):
        return MCPToolError(
            "readiness_mode must be legacy or evidence", tool_name="ouroboros_interview"
        )
    if arguments.get("session_id") and "readiness_mode" in arguments:
        return MCPToolError(
            "Existing session readiness policy cannot be changed by this option",
            tool_name="ouroboros_interview",
        )
    return None


async def start_with_readiness_policy(
    engine: Any,
    arguments: dict[str, Any],
    initial_context: str,
    *,
    cwd: str,
    interview_id: str | None,
) -> Any:
    """Preserve legacy injected engines; native engines persist policy atomically."""
    import inspect

    options: dict[str, Any] = {"cwd": cwd, "interview_id": interview_id}
    if "readiness_mode" in inspect.signature(engine.start_interview).parameters:
        options["readiness_mode"] = arguments.get("readiness_mode", "evidence")
    elif arguments.get("readiness_mode") == "evidence":
        return Result.err(
            MCPToolError(
                "This injected engine does not support evidence policy at creation",
                tool_name="ouroboros_interview",
            )
        )
    return await engine.start_interview(initial_context, **options)
