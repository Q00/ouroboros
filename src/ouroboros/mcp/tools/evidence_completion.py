"""Optional evidence-based closure, using existing interview persistence."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ouroboros.bigbang.ambiguity import AUTO_COMPLETE_STREAK_REQUIRED
from ouroboros.bigbang.evidence_readiness import assess_readiness
from ouroboros.bigbang.interview import InterviewStatus
from ouroboros.core.types import Result
from ouroboros.mcp.errors import MCPToolError
from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult


async def complete_with_evidence(handler: Any, arguments: dict[str, Any]) -> Any:
    """Assess and save a deliberate done request; no numeric score is used."""
    # Imported lazily to share the existing state format and persistence code.
    from ouroboros.mcp.tools.authoring_handlers import (
        REQUIRED_CLIENT_GATES,
        _plugin_load_state,
        _plugin_save_state,
    )

    session_id = arguments.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return Result.err(MCPToolError("session_id is required", tool_name="ouroboros_interview"))
    state_dir = handler.resolved_state_dir()
    loaded = await _plugin_load_state(state_dir, session_id)
    if loaded.is_err:
        return Result.err(MCPToolError(str(loaded.error), tool_name="ouroboros_interview"))
    state = loaded.value
    assessment = assess_readiness(state, arguments.get("evidence_readiness"))
    raw = arguments.get("evidence_readiness")
    state.evidence_assessment = raw if isinstance(raw, dict) else None
    if assessment["outcome"] == "ready":
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "transcript": state.requirement_input_fingerprint(),
                    "assessment": arguments.get("evidence_readiness"),
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        if state.evidence_completion_fingerprint != fingerprint:
            state.evidence_completion_streak = 0
        state.evidence_completion_fingerprint = fingerprint
        state.evidence_completion_streak += 1
        if state.evidence_completion_streak >= AUTO_COMPLETE_STREAK_REQUIRED:
            state.status = InterviewStatus.COMPLETED
    else:
        state.status = InterviewStatus.IN_PROGRESS
        state.evidence_completion_fingerprint = None
        state.evidence_completion_streak = 0
    saved = await _plugin_save_state(state_dir, state)
    if saved.is_err:
        return Result.err(MCPToolError(str(saved.error), tool_name="ouroboros_interview"))
    completed = state.is_complete and assessment["outcome"] == "ready"
    return Result.ok(
        MCPToolResult(
            content=(
                MCPContentItem(
                    type=ContentType.TEXT,
                    text=json.dumps(
                        {
                            "readiness": assessment,
                            "completed": completed,
                            "next_action": (
                                "generate Seed with the same evidence assessment"
                                if completed
                                else "continue interview or repeat done after reviewing the assessment"
                            ),
                        },
                        ensure_ascii=False,
                    ),
                ),
            ),
            is_error=False,
            meta={
                "session_id": session_id,
                "completed": completed,
                "seed_ready": completed,
                "readiness": assessment,
                "completion_candidate_streak": state.evidence_completion_streak,
                "required_client_gates": REQUIRED_CLIENT_GATES,
            },
        )
    )
