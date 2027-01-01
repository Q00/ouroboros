"""Bootstrap a portable cloud bundle without auth, sockets, or child daemons."""

from __future__ import annotations

from pathlib import Path

from ouroboros.cloud.bundle import import_bundle


def bootstrap_bundle(bundle: str | Path, workspace: str | Path) -> Path:
    """Restore ``bundle`` into ``workspace`` and return its portable state path."""
    return import_bundle(bundle, workspace)


__all__ = ["bootstrap_bundle"]
