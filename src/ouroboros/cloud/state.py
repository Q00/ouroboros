"""Atomic workspace-local state for the portable cloud runtime.

The state file is deliberately boring JSON.  A ChatGPT Work or Codex Cloud
turn can inspect it, edit neither credentials nor a daemon database, and pass
the directory to the next turn or to another machine.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from ouroboros.core.file_lock import file_lock

_SUPPORTED_VERSION = 1


def _validate_records(value: object, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"cloud {name} must be a list of objects")
    return [dict(item) for item in value]


@dataclass(slots=True)
class CloudState:
    version: int = 1
    seed: str = ""
    git_base_revision: str | None = None
    git_branch: str | None = None
    plan: list[str] = field(default_factory=list)
    next_step: int = 0
    evidence: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    # A durable intent written before a host command starts.  It prevents a
    # disconnect after the command's side effect from silently replaying it.
    in_flight: dict[str, Any] | None = None
    verification_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> CloudState:
        version = value.get("version", _SUPPORTED_VERSION)
        if (
            version != _SUPPORTED_VERSION
            or isinstance(version, bool)
            or not isinstance(version, int)
        ):
            raise ValueError(f"unsupported cloud state version: {version!r}")
        seed = value.get("seed", "")
        if not isinstance(seed, str):
            raise ValueError("cloud seed must be a string")
        plan = value.get("plan", [])
        evidence = value.get("evidence", [])
        if not isinstance(plan, list) or not all(
            isinstance(item, str) and item.strip() for item in plan
        ):
            raise ValueError("cloud plan must be a list of non-empty strings")
        if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            raise ValueError("cloud evidence must be a list of objects")
        for item in evidence:
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("cloud evidence names must be non-empty strings")
            step = item.get("step")
            if step is not None and (
                isinstance(step, bool) or not isinstance(step, int) or step < 0
            ):
                raise ValueError("cloud evidence steps must be non-negative integers")
            if step is not None and step >= len(plan):
                raise ValueError("cloud evidence step is outside the planned steps")
        next_step = value.get("next_step", 0)
        if isinstance(next_step, bool) or not isinstance(next_step, int) or next_step < 0:
            raise ValueError("cloud next_step must be a non-negative integer")
        if next_step > len(plan):
            raise ValueError("cloud next_step cannot exceed the plan length")
        checkpoints = _validate_records(value.get("checkpoints", []), "checkpoints")
        for item in checkpoints:
            returncode = item.get("returncode")
            if isinstance(returncode, bool) or not isinstance(returncode, int):
                raise ValueError("cloud checkpoint returncodes must be integers")
            index = item.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise ValueError("cloud checkpoint indexes must be non-negative integers")
            if not isinstance(item.get("command"), str):
                raise ValueError("cloud checkpoint commands must be strings")
            checkpoint_step = item.get("next_step")
            if (
                isinstance(checkpoint_step, bool)
                or not isinstance(checkpoint_step, int)
                or checkpoint_step < 0
            ):
                raise ValueError("cloud checkpoint next_step must be a non-negative integer")
            if not isinstance(item.get("stdout"), str) or not isinstance(item.get("stderr"), str):
                raise ValueError("cloud checkpoint output must be strings")
        in_flight = value.get("in_flight")
        if in_flight is not None:
            if not isinstance(in_flight, dict):
                raise ValueError("cloud in-flight step must be an object or null")
            in_flight_index = in_flight.get("index")
            if (
                isinstance(in_flight_index, bool)
                or not isinstance(in_flight_index, int)
                or in_flight_index < 0
                or in_flight_index >= len(plan)
            ):
                raise ValueError("cloud in-flight step index is invalid")
            if in_flight_index != next_step:
                raise ValueError("cloud in-flight step must match next_step")
            if in_flight.get("command") != plan[in_flight_index]:
                raise ValueError("cloud in-flight command does not match the plan")
        receipts = _validate_records(
            value.get("verification_receipts", []), "verification receipts"
        )
        return cls(
            version=version,
            seed=seed,
            git_base_revision=_optional_string(value.get("git_base_revision"), "git base revision"),
            git_branch=_optional_string(value.get("git_branch"), "git branch"),
            plan=plan,
            next_step=next_step,
            evidence=evidence,
            checkpoints=checkpoints,
            in_flight=dict(in_flight) if in_flight is not None else None,
            verification_receipts=receipts,
        )


def _optional_string(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"cloud {name} must be a string or null")
    return value


class CloudStateStore:
    """Persist a cloud run beneath ``<workspace>/.ouroboros-cloud``."""

    filename = "state.json"

    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.root = self.workspace / ".ouroboros-cloud"
        self.path = self.root / self.filename

    def _ensure_root(self) -> None:
        if self.workspace.exists() and not self.workspace.is_dir():
            raise ValueError(f"cloud workspace is not a directory: {self.workspace}")
        self.workspace.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise ValueError("cloud state directory must not be a symlink")
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.root.is_dir():
            raise ValueError(f"cloud state path is not a directory: {self.root}")
        if self.path.is_symlink():
            raise ValueError("cloud state file must be a regular file")
        if self.path.exists() and not self.path.is_file():
            raise ValueError("cloud state file must be a regular file")

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize cloud state transactions across host-turn processes."""
        self._ensure_root()
        with file_lock(self.path):
            yield

    def initialize(self) -> CloudState:
        self._ensure_root()
        if self.path.exists():
            return self.load()
        state = CloudState()
        self.save(state)
        return state

    def load(self) -> CloudState:
        self._ensure_root()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self.initialize()
        if not isinstance(value, dict):
            raise ValueError("cloud state must be a JSON object")
        return CloudState.from_dict(value)

    def save(self, state: CloudState) -> None:
        self._ensure_root()
        payload = state.to_dict()
        try:
            json.dumps(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError("cloud state contains values that are not JSON serializable") from exc
        fd, temporary = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass
