"""Ouroboros persistence module - event sourcing infrastructure."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ouroboros.persistence.artifact_store import ArtifactStore
    from ouroboros.persistence.brownfield import BrownfieldRepo, BrownfieldStore
    from ouroboros.persistence.checkpoint import (
        CheckpointData,
        CheckpointStore,
        PeriodicCheckpointer,
        RecoveryManager,
    )
    from ouroboros.persistence.event_store import EventStore
    from ouroboros.persistence.schema import brownfield_repos_table, events_table, metadata
    from ouroboros.persistence.uow import PhaseTransaction, UnitOfWork

__all__ = [
    "BrownfieldRepo",
    "BrownfieldStore",
    "CheckpointData",
    "CheckpointStore",
    "ArtifactStore",
    "EventStore",
    "PeriodicCheckpointer",
    "PhaseTransaction",
    "RecoveryManager",
    "UnitOfWork",
    "brownfield_repos_table",
    "events_table",
    "metadata",
]

_EXPORTS: dict[str, str] = {
    "ArtifactStore": "ouroboros.persistence.artifact_store",
    "BrownfieldRepo": "ouroboros.persistence.brownfield",
    "BrownfieldStore": "ouroboros.persistence.brownfield",
    "CheckpointData": "ouroboros.persistence.checkpoint",
    "CheckpointStore": "ouroboros.persistence.checkpoint",
    "PeriodicCheckpointer": "ouroboros.persistence.checkpoint",
    "RecoveryManager": "ouroboros.persistence.checkpoint",
    "EventStore": "ouroboros.persistence.event_store",
    "brownfield_repos_table": "ouroboros.persistence.schema",
    "events_table": "ouroboros.persistence.schema",
    "metadata": "ouroboros.persistence.schema",
    "PhaseTransaction": "ouroboros.persistence.uow",
    "UnitOfWork": "ouroboros.persistence.uow",
}


def __getattr__(name: str) -> Any:
    """Import a public symbol on first access, so a submodule import stays cheap."""
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc

    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted((*globals(), *__all__))
