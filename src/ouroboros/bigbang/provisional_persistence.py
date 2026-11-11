"""Revision check shared by session writers, called inside their exclusive lock."""

import json
from pathlib import Path
from typing import Any


def ensure_review_revision(path: Path, state: Any) -> None:
    if not path.exists():
        if (
            state.provisional_results or state.readiness_mode == "evidence"
        ) and state._loaded_content is not None:
            raise ValueError("Interview disappeared concurrently; reload before reviewing V1.")
        return
    current = path.read_text(encoding="utf-8")
    try:
        persisted = json.loads(current)
    except json.JSONDecodeError:
        if state.provisional_results or state.readiness_mode == "evidence":
            raise ValueError("Stored review is invalid; reload before reviewing V1.") from None
        # Preserve the legacy writer's atomic replacement/error behavior.
        return
    persisted_review = isinstance(persisted, dict) and bool(
        persisted.get("provisional_results") or persisted.get("readiness_mode") == "evidence"
    )
    # A writer loaded before opt-in must not erase a newer review or its mode.
    if (
        state.provisional_results or state.readiness_mode == "evidence" or persisted_review
    ) and current != state._loaded_content:
        raise ValueError("Interview changed concurrently; reload before reviewing V1.")
