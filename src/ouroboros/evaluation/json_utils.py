"""Decode evaluation verdicts after extracting the authoritative JSON payload."""

import json
from typing import Any

from ouroboros.core.json_utils import extract_json_payload

__all__ = ["DuplicateEvaluationKeyError", "decode_evaluation_object", "extract_json_payload"]


class DuplicateEvaluationKeyError(ValueError):
    """An ambiguous evaluation cannot safely contribute to a vote."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise DuplicateEvaluationKeyError("duplicate JSON key in evaluation response")
    return obj


def decode_evaluation_object(payload: str) -> dict[str, Any]:
    """Reject non-object verdicts and duplicate keys at any depth."""
    data = json.loads(payload, object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object for the evaluation response")
    return data
