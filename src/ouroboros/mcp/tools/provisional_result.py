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
    from ouroboros.mcp.tools.authoring_handlers import _plugin_load_state, _plugin_save_state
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
                }
            )
            state.evidence_completion_streak = 0
            state.evidence_completion_fingerprint = None
            state.status = InterviewStatus.IN_PROGRESS
            if decision == "correct":
                state.record_answer("Corrections to provisional V1 " + str(version), answer)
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
            state.record_answer(arguments.get("last_question") or "V1 clarification", answer)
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
            else "Assess readiness using current evidence, then explicitly send done."
        ),
    }
    return Result.ok(
        MCPToolResult(
            content=(
                MCPContentItem(type=ContentType.TEXT, text=json.dumps(payload, ensure_ascii=False)),
            ),
            meta={"session_id": session_id, "seed_ready": False, "completed": state.is_complete},
        )
    )


def session_policy(arguments: dict[str, Any], state: Any) -> dict[str, Any]:
    """A reviewed session cannot fall back to numeric readiness by omission."""
    if state.provisional_results:
        return {
            **arguments,
            "evidence_readiness": arguments.get("evidence_readiness", state.evidence_assessment),
        }
    return arguments


def provisional_result_parameters() -> tuple[Any, ...]:
    from ouroboros.mcp.types import MCPToolParameter, ToolInputType

    return (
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
        if current.is_ok and current.value.provisional_results:
            return await handle_provisional_result(handler, arguments)
    return None


def seed_persistence_error(error: Any) -> Any:
    return Result.err(MCPToolError(str(error), tool_name="ouroboros_generate_seed"))
