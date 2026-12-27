"""Parameters and validation for Seed authoring."""

from collections.abc import Mapping, Sequence
from typing import Any

from ouroboros.core.types import Result
from ouroboros.mcp.errors import MCPToolError
from ouroboros.mcp.types import MCPToolParameter, ToolInputType

CLIENT_GATES_DESCRIPTION = (
    "Caller-reported client-side interview gate acknowledgements. "
    "These names are not server-verified proof that a gate ran or "
    "that a person approved it. Evaluated only for the interview "
    "session_id path, not the interview-less session_context path. "
    "Expected values include seed_ready_acceptance_guard and "
    "restate_goal_approved."
)


def interview_seed_parameters() -> tuple[MCPToolParameter, ...]:
    """Parameters for the interview-backed Seed path."""
    return (
        MCPToolParameter(
            name="ambiguity_score",
            type=ToolInputType.NUMBER,
            description=(
                "Ambiguity score for the interview (0.0 = clear, 1.0 = ambiguous). "
                "Required if interview didn't calculate it. Generation fails if > 0.2."
            ),
            required=False,
        ),
        MCPToolParameter(
            name="client_gates",
            type=ToolInputType.ARRAY,
            description=CLIENT_GATES_DESCRIPTION,
            required=False,
            items={"type": "string"},
        ),
        MCPToolParameter(
            name="approved_constraints",
            type=ToolInputType.ARRAY,
            description=(
                "Verbatim constraints the host presented and the user explicitly approved "
                "at Restate. Applicable to completed, non-reference interviews with "
                "server-side Seed generation and both client gates acknowledged. "
                "Never include agent guesses or unapproved suggestions."
            ),
            required=False,
            items={"type": "string"},
        ),
        MCPToolParameter(
            name="force",
            type=ToolInputType.BOOLEAN,
            description=(
                "Bypass the ambiguity-score threshold and generate the seed even "
                "when ambiguity_score > 0.2. Mirrors the CLI 'Generate Seed anyway' "
                "opt-in: the real score is still recorded in seed metadata for "
                "provenance, and the bypass is emitted to the audit log. "
                "Defaults to false."
            ),
            required=False,
        ),
    )


def validate_approved_constraints(
    arguments: Mapping[str, Any], *, plugin_dispatch: bool, missing_client_gates: Sequence[str]
) -> Result[tuple[str, ...], MCPToolError]:
    """Validate the optional host handoff without inferring any approval."""
    if "approved_constraints" not in arguments:
        return Result.ok(())
    raw = arguments["approved_constraints"]
    error = None
    if (
        not isinstance(raw, (list, tuple))
        or not raw
        or any(not isinstance(item, str) or not item.strip() for item in raw)
    ):
        error = "approved_constraints must be a non-empty array of non-blank strings"
    elif not arguments.get("session_id") or arguments.get("session_context") is not None:
        error = "approved_constraints requires session_id without session_context"
    elif missing_client_gates:
        error = "approved_constraints requires both acknowledged client-side interview gates"
    elif plugin_dispatch:
        error = "approved_constraints requires server-side Seed generation"
    if error:
        return Result.err(approved_constraints_error(error))
    return Result.ok(tuple(raw))


def approved_constraints_error(message: str) -> MCPToolError:
    """Return a Seed handoff validation error."""
    return MCPToolError(message, tool_name="ouroboros_generate_seed")
