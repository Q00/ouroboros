"""QA Loop tool handler for ouroboros MCP server.

General-purpose quality assurance verdict for any artifact type.
Returns structured JSON verdict with score, dimensions, differences,
and actionable suggestions. Designed for iterative loop usage.

Inspired by oh-my-codex $visual-verdict by @Yeachan-Heo.
https://github.com/Yeachan-Heo/oh-my-codex/commit/6fd5471
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
import json
import math
import re
from typing import Any, cast
import uuid

import structlog

from ouroboros.backends import backend_supports_tool_envelope
from ouroboros.config import get_llm_backend_for_role, get_llm_model_for_role
from ouroboros.core.json_utils import (
    _bracket_extract,
    _extract_fenced_json_payload,
    _FenceScanState,
    _non_answer_ranges,
)
from ouroboros.core.types import Result
from ouroboros.evaluation.json_utils import extract_json_payload
from ouroboros.mcp.errors import MCPServerError, MCPToolError
from ouroboros.mcp.tools.subagent import (
    DELEGATED_TO_SUBAGENT,
    build_qa_subagent,
    dispatch_plugin_terminal,
    should_dispatch_via_plugin,
)
from ouroboros.mcp.types import (
    ContentType,
    MCPContentItem,
    MCPToolDefinition,
    MCPToolParameter,
    MCPToolResult,
    ToolInputType,
)
from ouroboros.persistence.event_store import EventStore
from ouroboros.providers import create_llm_adapter, resolve_llm_backend
from ouroboros.providers.base import LLMAdapter

log = structlog.get_logger(__name__)

# Verdict thresholds
DEFAULT_PASS_THRESHOLD = 0.80
FAIL_THRESHOLD = 0.40

# JSON schema for QA verdict output
QA_VERDICT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "score": {"type": "number", "description": "Quality score 0.0-1.0"},
        "verdict": {
            "type": "string",
            "enum": ["pass", "revise", "fail"],
            "description": "Overall verdict",
        },
        "dimensions": {
            "type": "object",
            "description": "Per-dimension scores",
            "additionalProperties": {"type": "number"},
        },
        "differences": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Specific differences found",
        },
        "suggestions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Actionable improvement suggestions",
        },
        "reasoning": {"type": "string", "description": "Explanation of assessment"},
    },
    "required": ["score", "verdict", "dimensions", "differences", "suggestions", "reasoning"],
    "additionalProperties": False,
}

VALID_ARTIFACT_TYPES = ("code", "api_response", "document", "screenshot", "test_output", "custom")


@dataclass(frozen=True, slots=True)
class QAVerdict:
    """Parsed QA verdict from LLM response."""

    score: float
    verdict: str
    dimensions: dict[str, float]
    differences: list[str]
    suggestions: list[str]
    reasoning: str


def _get_qa_system_prompt() -> str:
    """Lazy-load QA judge system prompt."""
    from ouroboros.agents.loader import load_agent_prompt

    return load_agent_prompt("qa-judge")


def _build_qa_user_prompt(
    artifact: str,
    artifact_type: str,
    quality_bar: str,
    reference: str | None = None,
    pass_threshold: float = DEFAULT_PASS_THRESHOLD,
    iteration_history: list[dict[str, Any]] | None = None,
    seed_content: str | None = None,
) -> str:
    """Build the user prompt for QA evaluation."""
    reference_section = ""
    if reference:
        reference_section = f"""
## Reference
```
{reference}
```
"""

    history_section = ""
    if iteration_history:
        history_lines = []
        for entry in iteration_history:
            history_lines.append(
                f"  - Iteration {entry.get('iteration', '?')}: "
                f"score={entry.get('score', '?')}, "
                f"verdict={entry.get('verdict', '?')}"
            )
        history_section = f"""
## Previous Iterations
{chr(10).join(history_lines)}
"""

    seed_section = ""
    if seed_content:
        seed_section = f"""
## Seed Specification
```yaml
{seed_content}
```
"""

    from ouroboros.evaluation.adversarial import render_adversarial_section

    adversarial_section = "\n" + render_adversarial_section(artifact_type)

    return f"""## Quality Bar
{quality_bar}

## Pass Threshold
{pass_threshold}

## Artifact Type
{artifact_type}

## Artifact Content
```
{artifact}
```
{reference_section}{history_section}{seed_section}{adversarial_section}
Provide your evaluation as a JSON object."""


_VERDICT_WRAPPER_KEYS = ("qa_verdict", "verdict", "result", "evaluation")
_VERDICT_FIELDS = frozenset(cast(dict[str, object], QA_VERDICT_SCHEMA["properties"]))


def _unwrap_verdict_data(data: dict[str, Any]) -> dict[str, Any]:
    """Unwrap a pure envelope such as ``{"qa_verdict": {...}}``.

    Only an outer object that is nothing but the envelope is unwrapped: exactly
    one named wrapper key holds a dict carrying ``score``, no other key is a
    verdict-schema field, and no other value is an object carrying one. An outer
    object that carries its own verdict fields (``verdict``, ``reasoning``,
    ``differences``, ...) *is* the verdict, missing its score — promoting a nested
    object's score over it would discard the model's own verdict, so it is
    returned unchanged and fails validation. A second object carrying verdict
    fields (``{"qa_verdict": {"verdict": "fail"}, "result": {"score": 0.95}}``)
    is a competing verdict, not envelope metadata, so it blocks unwrapping too.
    """
    if "score" in data:
        return data
    wrappers = [
        key
        for key in _VERDICT_WRAPPER_KEYS
        if isinstance(data.get(key), dict) and "score" in data[key]
    ]
    if len(wrappers) != 1:
        return data
    for key, value in data.items():
        if key == wrappers[0]:
            continue
        if key in _VERDICT_FIELDS:
            return data
        if isinstance(value, dict) and any(field in _VERDICT_FIELDS for field in value):
            return data
    inner: dict[str, Any] = data[wrappers[0]]
    return inner


def _is_finite_number(value: object) -> bool:
    """True for a finite int/float; a JSON boolean is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_LINE_DECORATION_RE = re.compile(r"^\s*(?:[-*]\s+|\d+[.)]\s+)")
_BOLD_RE = re.compile(r"\*{1,2}([^*]+)\*{1,2}")
_KV_RE = re.compile(r"(?im)^(\w[\w ]*?)[ \t]*[:=\-][ \t]*(.+)$")
# Unicode whitespace is allowed within a line, but never cross a line break.
_HSPACE = r"[^\S\r\n\v\f\x85\u2028\u2029]"
_SCORE_FIELD_RE = re.compile(rf"(?im)^{_HSPACE}*score{_HSPACE}*[:=\-]{_HSPACE}*([^\r\n]*)$")
_SCORE_FALLBACK_RE = re.compile(rf"(?im)\bscore\b{_HSPACE}*(?:is\b|-){_HSPACE}*([^\r\n]*)")
_PLAIN_SCORE_RE = re.compile(
    r"\s*([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*"
    r"(?:/\s*1(?:\.0+)?\s*)?(?:\[(?:pass|revise|fail)\]\s*)?",
    re.IGNORECASE,
)


def _strip_line_decorations(text: str) -> str:
    """Strip markdown/bullet formatting so downstream parsing stays simple."""
    lines = []
    for line in text.splitlines():
        line = _LINE_DECORATION_RE.sub("", line)
        line = _BOLD_RE.sub(r"\1", line)
        lines.append(line)
    return "\n".join(lines)


def _extract_kv_fields(text: str) -> dict[str, str]:
    """Extract ``Key: Value`` or ``Key = Value`` pairs from cleaned text."""
    fields: dict[str, str] = {}
    for m in _KV_RE.finditer(text):
        fields.setdefault(m.group(1).strip().lower(), m.group(2).strip())
    return fields


def _parse_non_json_qa_response(response_text: str) -> dict[str, Any] | None:
    """Parse QA verdicts from plain-text fallbacks.

    Some providers occasionally ignore structured-output constraints and return
    readable prose such as ``Score: 0.84`` / ``Verdict: pass`` instead of JSON.
    When that happens we still want the tool to degrade gracefully rather than
    failing the whole QA step.
    """
    cleaned = _strip_line_decorations(response_text)
    fields = _extract_kv_fields(cleaned)

    # Multiple score statements have no authoritative winner. In particular,
    # retaining only the first key can turn a later correction into a pass.
    key_matches = list(_SCORE_FIELD_RE.finditer(cleaned))
    score_values = [m.group(1).strip() for m in key_matches]
    for match in _SCORE_FALLBACK_RE.finditer(cleaned):
        # ``Score - 0.85`` is also a key/value match, not a second statement.
        if not any(m.start() <= match.start() < m.end() for m in key_matches):
            score_values.append(match.group(1).strip())
    if len(score_values) != 1:
        return None
    raw_score = score_values[0]
    # Consume the complete score expression: accepting a numeric prefix turns
    # 0.9e-2 or 0.9/10 into a false passing score of 0.9.
    score_num = _PLAIN_SCORE_RE.fullmatch(raw_score) if raw_score else None
    if not score_num:
        return None
    try:
        score = float(score_num.group(1))
    except ValueError:
        return None

    differences: list[str] = []
    suggestions: list[str] = []
    dimensions: dict[str, float] = {}

    # Track which section we're in based on headers
    current_section = "differences"
    _SECTION_RE = re.compile(r"(?i)^\s*#*\s*(suggestions?|differences?|dimensions?)\s*:?\s*$")
    _BULLET_RE = re.compile(r"(?m)^\s*(?:[-*]|\d+[.)])\s+(.+)$")
    _DIM_RE = re.compile(r"^(\w[\w ]*?)[:=\-]\s*([0-9]*\.?[0-9]+)\s*$")

    for line in response_text.splitlines():
        section_match = _SECTION_RE.match(line)
        if section_match:
            header = section_match.group(1).lower().rstrip("s")
            if header == "suggestion":
                current_section = "suggestions"
            elif header == "dimension":
                current_section = "dimensions"
            else:
                current_section = "differences"
            continue

        bullet_match = _BULLET_RE.match(line)
        if bullet_match:
            item = bullet_match.group(1).strip()
            # Check if this bullet is a dimension (e.g. "accuracy: 0.9")
            dim_match = _DIM_RE.match(item)
            if dim_match and current_section == "dimensions":
                dimensions[dim_match.group(1).strip().lower()] = float(dim_match.group(2))
            elif current_section == "suggestions":
                suggestions.append(item)
            else:
                differences.append(item)

    return {
        "score": score,
        "verdict": fields.get("verdict", ""),
        "dimensions": dimensions,
        "differences": differences,
        "suggestions": suggestions,
        "reasoning": fields.get("reasoning", ""),
    }


# These are complete prose candidates, not exemptions for opener fragments.
_PROSE_LIST_NUMBER = r"-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"
_NUMERIC_PROSE_LIST_RE = re.compile(
    rf"\[\s*{_PROSE_LIST_NUMBER}(?:\s*,\s*{_PROSE_LIST_NUMBER})*"
    rf"(?:\s*,\s*|\s+)(?:and|or)\s+{_PROSE_LIST_NUMBER}\s*\]",
    re.IGNORECASE,
)
# Detection only: a whole numeric atom supplies intent, never a decoded value.
_NUMERIC_ATOM_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d*)*")
_NUMERIC_REFERENCE_RE = re.compile(r"\d+(?:[-./]\d+){2,}")


def _explicit_correction(text: str, start: int, end: int) -> bool:
    """A standalone labeled candidate declares answer intent, not descriptive prose."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    return text[line_start:start].strip().casefold() == "correction:" and not text[
        end:line_end
    ].strip(" ]}.,\t")


def _is_attempted_answer(candidate: str, *, explicit: bool) -> bool:
    """Classify one opaque boundary; never repair it or inspect nested fragments."""
    try:
        json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        pass
    else:
        return True

    contents = candidate[1:-1].strip()
    if candidate[0] == "{":
        if explicit or ":" in contents or contents.startswith(('"', "'")):
            return True
        # A known QA field followed by a value is still a QA mapping attempt
        # when its colon is missing. A field name mentioned in prose is not.
        fields = contents.split(None, 1)
        return (
            len(fields) == 2
            and fields[0] in cast(dict[str, object], QA_VERDICT_SCHEMA["properties"])
            and bool(fields[1])
            and (fields[1][0].isalnum() or fields[1][0] in "\"'[{+-.")
        )

    if _NUMERIC_PROSE_LIST_RE.fullmatch(candidate):
        return False
    if not contents:
        return False
    if any(char in contents for char in "{}[]"):
        return True
    if contents[0] in "\"'":
        return True
    for literal in ("true", "false", "null"):
        if not contents.startswith(literal):
            continue
        suffix = contents[len(literal) :]
        if suffix and suffix[0].isalnum():
            continue
        if explicit or not suffix or not suffix[0].isspace():
            return True
        remainder = suffix.lstrip()
        if not remainder or not remainder[0].isalpha():
            return True
        # A literal used before language is prose, not a JSON value list.
        # Another scalar (including NaN/Infinity), a number or quoted value
        # still establishes attempted array syntax. Decode only for evidence;
        # never promote or repair any part of this malformed candidate.
        try:
            _, end = json.JSONDecoder().raw_decode(remainder)
        except json.JSONDecodeError:
            return False
        return end == len(remainder) or not (remainder[end].isalnum() or remainder[end] == "_")
    first_atom = re.split(r"[\s,\"'{}\[\]]", contents, maxsplit=1)[0]
    if not (contents[0].isdigit() or contents[0] in "+-" or _NUMERIC_ATOM_RE.fullmatch(first_atom)):
        return False
    if explicit and all(char.isdigit() or char.isspace() or char in "eE+-.," for char in contents):
        return True
    if _NUMERIC_REFERENCE_RE.fullmatch(contents):
        return False
    if any(char in contents for char in ",\"'{}[]"):
        return True
    # Numeric-only malformed tokens and adjacent JSON literals are attempted
    # arrays. Words in count/reference prose ("of", "edition", etc.) are not.
    numeric = contents
    for literal in ("true", "false", "null"):
        numeric = numeric.replace(literal, "")
    return all(char.isdigit() or char.isspace() or char in "eE+-." for char in numeric)


def _carries_json_object(text: str, selected_payload: str | None = None) -> bool:
    """Find an attempted answer outside the one selected unfenced boundary.

    Reuse the extractor's fence, literal-range and balanced-bracket boundaries.
    Each outer candidate is opaque, including malformed candidates. Selection
    consumes exactly one matching span, never every occurrence of its text.
    """
    fence_state, _, segments = _extract_fenced_json_payload(text)
    if fence_state is not _FenceScanState.NO_FENCE:
        return True
    selected = False
    for segment in segments:
        excluded = _non_answer_ranges(segment)
        excluded_index = pos = 0
        while pos < len(segment):
            starts = [index for char in "{[" if (index := segment.find(char, pos)) != -1]
            if not starts:
                break
            start = min(starts)
            while excluded_index < len(excluded) and excluded[excluded_index][1] <= start:
                excluded_index += 1
            if excluded_index < len(excluded) and excluded[excluded_index][0] <= start:
                pos = excluded[excluded_index][1]
                continue
            candidate = _bracket_extract(segment, start)
            if candidate is None:
                return True
            end = start + len(candidate)
            if not selected and candidate == selected_payload:
                selected = True
            elif _is_attempted_answer(
                candidate, explicit=_explicit_correction(segment, start, end)
            ):
                return True
            pos = end
    return False


def _parse_qa_response(
    response_text: str,
    pass_threshold: float = DEFAULT_PASS_THRESHOLD,
) -> Result[QAVerdict, str]:
    """Parse LLM response into QAVerdict.

    Returns:
        Result containing QAVerdict or error string.
    """
    json_str = extract_json_payload(response_text)
    if json_str:
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            return Result.err(f"Invalid JSON in QA response: {e}")
        if not isinstance(data, dict):
            return Result.err("QA response JSON must be an object, got " + type(data).__name__)
        if _extract_fenced_json_payload(response_text)[1] is None and _carries_json_object(
            response_text, selected_payload=json_str
        ):
            # The extractor counts only *valid* objects, so a malformed second
            # verdict (``{"score": 0.1, "verdict": "fail",}``) beside a passing
            # one leaves the passing one "unique". Only a supported answer
            # fence can outrank surrounding objects; reuse the extractor's
            # boundary rules rather than recognizing only labeled fences.
            return Result.err("QA response contains JSON but no single unambiguous verdict object")
    elif _carries_json_object(response_text):
        # The model answered in JSON, but not with one authoritative object
        # (competing fences, or several objects). Reading ``Score: 0.95`` out of
        # the surrounding prose would let an example outrank that answer.
        return Result.err("QA response contains JSON but no single unambiguous verdict object")
    else:
        data = _parse_non_json_qa_response(response_text)
        if data is None:
            return Result.err("Could not find JSON in QA response")

    # Unwrap nested verdict objects (e.g. {"qa_verdict": {...}})
    data = _unwrap_verdict_data(data)

    # Validate required fields
    score = data.get("score")
    if not _is_finite_number(score) or score < 0.0 or score > 1.0:
        return Result.err(f"score must be a float between 0.0 and 1.0, got: {score}")

    # Score is authoritative for both the displayed verdict and loop outcome.
    if score >= pass_threshold:
        verdict = "pass"
    elif score >= FAIL_THRESHOLD:
        verdict = "revise"
    else:
        verdict = "fail"

    dimensions = data.get("dimensions", {})
    if not isinstance(dimensions, dict):
        dimensions = {}

    differences = data.get("differences", [])
    if not isinstance(differences, list):
        differences = []
    differences = [str(d).strip() for d in differences if str(d).strip()]

    suggestions = data.get("suggestions", [])
    if not isinstance(suggestions, list):
        suggestions = []
    suggestions = [str(s).strip() for s in suggestions if str(s).strip()]

    reasoning = str(data.get("reasoning", "")).strip()

    return Result.ok(
        QAVerdict(
            score=float(score),
            verdict=verdict,
            dimensions={k: float(v) for k, v in dimensions.items() if _is_finite_number(v)},
            differences=differences,
            suggestions=suggestions,
            reasoning=reasoning,
        )
    )


def _determine_loop_action(verdict: QAVerdict, pass_threshold: float) -> str:
    """Determine loop action based on verdict."""
    if verdict.score >= pass_threshold:
        return "done"
    if verdict.score >= FAIL_THRESHOLD:
        return "continue"
    return "escalate"


def _format_qa_number(value: float) -> str:
    """Preserve the verdict value in the unsigned decimal syntax read by scripts/ralph.py."""
    rounded = f"{value:z.2f}"  # Display either sign of zero as 0.00.
    if float(rounded) == value:
        return rounded
    # Expand exponents without introducing digits from the binary representation.
    return format(Decimal(str(value)), "f")


def _format_verdict_text(
    verdict: QAVerdict,
    pass_threshold: float,
    loop_action: str,
    iteration: int,
    qa_session_id: str,
) -> str:
    """Format verdict as human-readable text."""
    status_label = verdict.verdict.upper()
    lines = [
        f"QA Verdict [Iteration {iteration}]",
        "=" * 60,
        f"Session: {qa_session_id}",
        f"Score: {_format_qa_number(verdict.score)} / 1.00 [{status_label}]",
        f"Verdict: {verdict.verdict}",
        f"Threshold: {_format_qa_number(pass_threshold)}",
        "",
    ]

    if verdict.dimensions:
        lines.append("Dimensions:")
        for dim_name, dim_score in verdict.dimensions.items():
            label = dim_name.replace("_", " ").title()
            lines.append(f"  {label:20s} {dim_score:.2f}")
        lines.append("")

    if verdict.differences:
        lines.append("Differences:")
        for diff in verdict.differences:
            lines.append(f"  - {diff}")
        lines.append("")

    if verdict.suggestions:
        lines.append("Suggestions:")
        for sug in verdict.suggestions:
            lines.append(f"  - {sug}")
        lines.append("")

    if verdict.reasoning:
        lines.append(f"Reasoning: {verdict.reasoning}")
        lines.append("")

    lines.append(f"Loop Action: {loop_action}")

    return "\n".join(lines)


def _reject_json_constant(value: str) -> None:
    """Reject NaN and infinities, which are not JSON values."""
    raise ValueError(f"Invalid JSON constant: {value}")


@dataclass
class QAHandler:
    """Handler for the ouroboros_qa tool.

    Performs general-purpose QA verdict on any artifact type.
    Supports iterative loop until pass or max_iterations reached.
    """

    llm_adapter: LLMAdapter | None = field(default=None, repr=False)
    llm_backend: str | None = field(default=None, repr=False)
    event_store: EventStore | None = field(default=None, repr=False)
    agent_runtime_backend: str | None = field(default=None, repr=False)
    opencode_mode: str | None = field(default=None, repr=False)

    @property
    def definition(self) -> MCPToolDefinition:
        """Return the tool definition."""
        definition = MCPToolDefinition(
            name="ouroboros_qa",
            description=(
                "General-purpose QA verdict for any artifact type. "
                "Evaluates code, API responses, documents, screenshots, or custom artifacts "
                "against a quality bar. Returns structured verdict with score, differences, "
                "and actionable suggestions. Designed for iterative loop usage."
            ),
            parameters=(
                MCPToolParameter(
                    name="artifact",
                    type=ToolInputType.STRING,
                    description="The artifact content to evaluate (code, text, JSON, etc.)",
                    required=True,
                ),
                MCPToolParameter(
                    name="quality_bar",
                    type=ToolInputType.STRING,
                    description=(
                        "Natural language description of what 'pass' means. "
                        "E.g., 'All public functions must have type hints and docstrings.'"
                    ),
                    required=True,
                ),
                MCPToolParameter(
                    name="artifact_type",
                    type=ToolInputType.STRING,
                    description=(
                        "Type of artifact: code, api_response, document, "
                        "screenshot, test_output, custom. Default: code"
                    ),
                    required=False,
                    default="code",
                    enum=VALID_ARTIFACT_TYPES,
                ),
                MCPToolParameter(
                    name="reference",
                    type=ToolInputType.STRING,
                    description=(
                        "Optional reference artifact for comparison "
                        "(expected output, target schema, reference description)."
                    ),
                    required=False,
                ),
                MCPToolParameter(
                    name="pass_threshold",
                    type=ToolInputType.NUMBER,
                    description="Score threshold for pass verdict (0.0-1.0). Default: 0.80",
                    required=False,
                    default=DEFAULT_PASS_THRESHOLD,
                ),
                MCPToolParameter(
                    name="qa_session_id",
                    type=ToolInputType.STRING,
                    description=(
                        "QA session ID for multi-iteration tracking. "
                        "If omitted, a new session is created."
                    ),
                    required=False,
                ),
                MCPToolParameter(
                    name="iteration_history",
                    type=ToolInputType.ARRAY,
                    description="Previous iteration results for loop context (JSON array).",
                    required=False,
                ),
                MCPToolParameter(
                    name="seed_content",
                    type=ToolInputType.STRING,
                    description="Optional seed YAML for additional context (goal, constraints).",
                    required=False,
                ),
            ),
        )
        schema = definition.to_input_schema()
        threshold_schema = schema["properties"]["pass_threshold"]
        threshold_schema.pop("type")
        threshold_schema["anyOf"] = [
            {"type": "number", "minimum": 0.0, "maximum": 1.0},
            {
                "type": "string",
                "pattern": r"^[ \t\r\n]*-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?[ \t\r\n]*$",
            },
        ]
        threshold_schema["description"] += " A JSON-encoded number is also accepted."
        history_schema = schema["properties"]["iteration_history"]
        history_schema.pop("type")
        history_schema["anyOf"] = [{"type": "array"}, {"type": "string"}]
        history_schema["description"] += " A JSON-encoded array is also accepted."
        return replace(definition, input_schema=schema)

    async def handle(
        self,
        arguments: dict[str, Any],
    ) -> Result[MCPToolResult, MCPServerError]:
        """Handle a QA verdict request."""
        artifact = arguments.get("artifact")
        if "artifact" not in arguments or not isinstance(artifact, str):
            return Result.err(
                MCPToolError(
                    "artifact is required",
                    tool_name="ouroboros_qa",
                )
            )

        quality_bar = arguments.get("quality_bar")
        if not quality_bar:
            return Result.err(
                MCPToolError(
                    "quality_bar is required",
                    tool_name="ouroboros_qa",
                )
            )

        artifact_type = arguments.get("artifact_type", "code")
        reference = arguments.get("reference")
        threshold = arguments.get("pass_threshold", DEFAULT_PASS_THRESHOLD)
        if isinstance(threshold, str):
            try:
                threshold = json.loads(threshold, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                threshold = None
        if not _is_finite_number(threshold) or not 0.0 <= threshold <= 1.0:
            return Result.err(
                MCPToolError(
                    "pass_threshold must be a finite number between 0.0 and 1.0",
                    tool_name="ouroboros_qa",
                )
            )
        pass_threshold = float(threshold)
        plugin_dispatch = should_dispatch_via_plugin(self.agent_runtime_backend, self.opencode_mode)
        qa_session_id = arguments.get("qa_session_id")
        if not qa_session_id:
            random_id = uuid.uuid4().hex
            qa_session_id = f"qa-{random_id[:8]}" if plugin_dispatch else f"qa-{random_id}"
        iteration_history = arguments.get("iteration_history")
        if isinstance(iteration_history, str):
            try:
                iteration_history = json.loads(
                    iteration_history, parse_constant=_reject_json_constant
                )
            except (ValueError, RecursionError):
                return Result.err(
                    MCPToolError(
                        "iteration_history must be a list of objects",
                        tool_name="ouroboros_qa",
                    )
                )
            # A serialized null is not an omitted optional parameter.
            if iteration_history is None:
                return Result.err(
                    MCPToolError(
                        "iteration_history must be a list of objects",
                        tool_name="ouroboros_qa",
                    )
                )
        if iteration_history is None:
            iteration_history = []
        if not isinstance(iteration_history, list) or not all(
            isinstance(entry, dict) for entry in iteration_history
        ):
            return Result.err(
                MCPToolError(
                    "iteration_history must be a list of objects",
                    tool_name="ouroboros_qa",
                )
            )
        seed_content = arguments.get("seed_content")

        iteration = len(iteration_history) + 1

        log.info(
            "mcp.tool.qa",
            qa_session_id=qa_session_id,
            artifact_type=artifact_type,
            iteration=iteration,
            pass_threshold=pass_threshold,
        )

        # --- Subagent dispatch: gate on runtime + opencode_mode ---
        payload = build_qa_subagent(
            artifact=artifact,
            quality_bar=quality_bar,
            artifact_type=artifact_type,
            reference=reference,
            pass_threshold=pass_threshold,
            qa_session_id=qa_session_id,
            iteration_history=iteration_history,
            seed_content=seed_content,
        )
        if plugin_dispatch:
            return await dispatch_plugin_terminal(
                self.event_store,
                session_id=qa_session_id,
                payload=payload,
                response_shape={
                    "qa_session_id": qa_session_id,
                    "artifact_type": artifact_type,
                    "status": DELEGATED_TO_SUBAGENT,
                    "dispatch_mode": "plugin",
                },
            )

        # Fall-through: real in-process QA LLM call (subprocess / non-opencode runtimes).

        if (
            not isinstance(qa_session_id, str)
            or not qa_session_id.strip()
            or qa_session_id != qa_session_id.strip()
            or qa_session_id.startswith("auto_")
        ):
            return Result.err(
                MCPToolError(
                    "qa_session_id must be a nonblank session ID outside the auto_ namespace",
                    tool_name="ouroboros_qa",
                )
            )

        try:
            from ouroboros.providers.base import CompletionConfig, Message, MessageRole

            system_prompt = _get_qa_system_prompt()
            user_prompt = _build_qa_user_prompt(
                artifact=artifact,
                artifact_type=artifact_type,
                quality_bar=quality_bar,
                reference=reference,
                pass_threshold=pass_threshold,
                iteration_history=iteration_history,
                seed_content=seed_content,
            )

            messages = [
                Message(role=MessageRole.SYSTEM, content=system_prompt),
                Message(role=MessageRole.USER, content=user_prompt),
            ]

            # ``allowed_tools=[]`` paired with ``max_turns=1``: any tool-use
            # block emitted by the model would consume the only allowed turn
            # and the SDK then raises ``Reached maximum number of turns (1)``
            # before a final text response can stream. See issue #781.
            backend = get_llm_backend_for_role("qa", explicit_backend=self.llm_backend)
            llm_adapter = self.llm_adapter or create_llm_adapter(
                backend=backend,
                max_turns=1,
                allowed_tools=[]
                if backend_supports_tool_envelope(resolve_llm_backend(backend))
                else None,
            )
            config = CompletionConfig(
                model=get_llm_model_for_role("qa", backend=backend),
                role="qa",
                temperature=0.2,
                max_tokens=2048,
                response_format={"type": "json_schema", "json_schema": QA_VERDICT_SCHEMA},
            )

            llm_result = await llm_adapter.complete(messages, config)
            if llm_result.is_err:
                return Result.err(
                    MCPToolError(
                        f"LLM call failed: {llm_result.error}",
                        tool_name="ouroboros_qa",
                    )
                )

            response = llm_result.value
            parse_result = _parse_qa_response(response.content, pass_threshold)

            if parse_result.is_err:
                return Result.err(
                    MCPToolError(
                        f"Failed to parse QA verdict: {parse_result.error}",
                        tool_name="ouroboros_qa",
                    )
                )

            verdict = parse_result.value
            loop_action = _determine_loop_action(verdict, pass_threshold)
            result_text = _format_verdict_text(
                verdict, pass_threshold, loop_action, iteration, qa_session_id
            )

            # Build iteration entry for history tracking
            iteration_entry = {
                "iteration": iteration,
                "score": verdict.score,
                "verdict": verdict.verdict,
                "loop_action": loop_action,
            }

            meta = {
                "qa_session_id": qa_session_id,
                "iteration": iteration,
                "score": verdict.score,
                "verdict": verdict.verdict,
                "loop_action": loop_action,
                "pass_threshold": pass_threshold,
                "passed": verdict.score >= pass_threshold,
                "dimensions": verdict.dimensions,
                "differences": verdict.differences,
                "suggestions": verdict.suggestions,
                "reasoning": verdict.reasoning,
                "iteration_entry": iteration_entry,
            }

            # Persist only completed in-process evaluations before reporting
            # success; session status fails closed if ownership later conflicts.
            from ouroboros.mcp.tools.qa_session import record_qa_evaluation

            await record_qa_evaluation(self.event_store, qa_session_id, meta)

            return Result.ok(
                MCPToolResult(
                    content=(MCPContentItem(type=ContentType.TEXT, text=result_text),),
                    is_error=False,
                    meta=meta,
                )
            )

        except (ValueError, RuntimeError) as e:
            # Configuration/bootstrap errors (unsupported backend, missing
            # provider install) — actionable by the user, safe to surface.
            log.warning("mcp.tool.qa.config_error", error=str(e))
            return Result.err(
                MCPToolError(
                    f"QA setup failed: {e}",
                    tool_name="ouroboros_qa",
                )
            )
        except Exception:
            log.exception("mcp.tool.qa.error")
            return Result.err(
                MCPToolError(
                    "QA evaluation failed due to an internal error. Check server logs for details.",
                    tool_name="ouroboros_qa",
                )
            )
