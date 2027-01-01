"""One strict decoder for live and replayed whole-product reviews."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re

_REQUIRED_REVIEW_FIELDS = frozenset(
    {"review_summary", "fixes_applied", "warnings_for_next_level", "conflicts_resolved"}
)


@dataclass(frozen=True, slots=True)
class IntegrationVerdict:
    """Validated fields tied to the exact provider artifact."""

    output: str
    passed: bool
    summary: str
    fixes: tuple[str, ...]
    warnings: tuple[str, ...]
    resolved: tuple[str, ...]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate review field")
    return fields


def parse_integration_verdict(output: str) -> IntegrationVerdict | None:
    """Require a single, explicit integration decision in the coordinator artifact."""
    if len(output) > 256_000:
        return None
    response = output.strip()
    fenced = re.fullmatch(r"```json\s*\n(.*?)\n```", response, re.DOTALL)
    try:
        value = json.loads(
            fenced.group(1) if fenced else response, object_pairs_hook=_unique_fields
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or not _REQUIRED_REVIEW_FIELDS.issubset(value):
        return None
    if type(value.get("integration_passed")) is not bool:
        return None
    if type(value["review_summary"]) is not str or not value["review_summary"].strip():
        return None
    if any(
        type(value[field]) is not list or any(type(item) is not str for item in value[field])
        for field in ("fixes_applied", "warnings_for_next_level", "conflicts_resolved")
    ):
        return None
    return IntegrationVerdict(
        output=output,
        passed=value["integration_passed"],
        summary=value["review_summary"],
        fixes=tuple(value["fixes_applied"]),
        warnings=tuple(value["warnings_for_next_level"]),
        resolved=tuple(value["conflicts_resolved"]),
    )
