"""Atomic workspace-local state for the portable cloud runtime.

The state file is deliberately boring JSON.  A ChatGPT Work or Codex Cloud
turn can inspect it, edit neither credentials nor a daemon database, and pass
the directory to the next turn or to another machine.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, NoReturn

from ouroboros.cloud.limits import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    LOCK_POLL_INTERVAL_SECONDS,
    MAX_CHECKPOINTS,
    MAX_COMMAND_BYTES,
    MAX_EVIDENCE_NAME_BYTES,
    MAX_EVIDENCE_RECORDS,
    MAX_EVIDENCE_VALUE_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_PLAN_STEPS,
    MAX_RECEIPTS,
    MAX_SEED_BYTES,
    MAX_STATE_BYTES,
)
from ouroboros.core.file_lock import file_lock

_SUPPORTED_VERSION = 1
_GIT_REVISION_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


class CloudStateLockTimeout(TimeoutError):
    """A host turn exceeded the bounded wait for the workspace state lock."""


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
    git_untracked_paths: list[str] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    next_step: int = 0
    evidence: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    # A durable intent written before a host command starts. It prevents a
    # disconnect after the command's side effect from silently replaying it.
    active_step: dict[str, Any] | None = None
    execution_approved: bool = True
    verification_receipts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def in_flight(self) -> dict[str, Any] | None:
        """Compatibility view for state written before ``active_step``."""
        return self.active_step

    @in_flight.setter
    def in_flight(self, value: dict[str, Any] | None) -> None:
        self.active_step = value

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
        _check_text_size(seed, MAX_SEED_BYTES, "cloud seed")
        plan = value.get("plan", [])
        if not isinstance(plan, list) or len(plan) > MAX_PLAN_STEPS:
            raise ValueError(f"cloud plan must contain at most {MAX_PLAN_STEPS} steps")
        evidence = value.get("evidence", [])
        if not isinstance(plan, list) or not all(
            isinstance(item, str) and item.strip() for item in plan
        ):
            raise ValueError("cloud plan must be a list of non-empty strings")
        for command in plan:
            _check_text_size(command, MAX_COMMAND_BYTES, "cloud command")
        if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            raise ValueError("cloud evidence must be a list of objects")
        if len(evidence) > MAX_EVIDENCE_RECORDS:
            raise ValueError(f"cloud evidence must contain at most {MAX_EVIDENCE_RECORDS} records")
        for item in evidence:
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("cloud evidence names must be non-empty strings")
            _check_text_size(name, MAX_EVIDENCE_NAME_BYTES, "cloud evidence name")
            step = item.get("step")
            if step is not None and (
                isinstance(step, bool) or not isinstance(step, int) or step < 0
            ):
                raise ValueError("cloud evidence steps must be non-negative integers")
            if step is not None and step >= len(plan):
                raise ValueError("cloud evidence step is outside the planned steps")
            _check_json_size(item.get("value"), MAX_EVIDENCE_VALUE_BYTES, "cloud evidence value")
        next_step = value.get("next_step", 0)
        if isinstance(next_step, bool) or not isinstance(next_step, int) or next_step < 0:
            raise ValueError("cloud next_step must be a non-negative integer")
        if next_step > len(plan):
            raise ValueError("cloud next_step cannot exceed the plan length")
        checkpoints = _validate_records(value.get("checkpoints", []), "checkpoints")
        if len(checkpoints) > MAX_CHECKPOINTS:
            raise ValueError(f"cloud checkpoints must contain at most {MAX_CHECKPOINTS} records")
        for item in checkpoints:
            returncode = item.get("returncode")
            if isinstance(returncode, bool) or not isinstance(returncode, int):
                raise ValueError("cloud checkpoint returncodes must be integers")
            index = item.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise ValueError("cloud checkpoint indexes must be non-negative integers")
            command = item.get("command")
            if not isinstance(command, str):
                raise ValueError("cloud checkpoint commands must be strings")
            _check_text_size(command, MAX_COMMAND_BYTES, "cloud checkpoint command")
            checkpoint_step = item.get("next_step")
            if (
                isinstance(checkpoint_step, bool)
                or not isinstance(checkpoint_step, int)
                or checkpoint_step < 0
            ):
                raise ValueError("cloud checkpoint next_step must be a non-negative integer")
            if not isinstance(item.get("stdout"), str) or not isinstance(item.get("stderr"), str):
                raise ValueError("cloud checkpoint output must be strings")
            _check_text_size(item["stdout"], MAX_OUTPUT_BYTES, "cloud checkpoint stdout")
            _check_text_size(item["stderr"], MAX_OUTPUT_BYTES, "cloud checkpoint stderr")
        active_step = value.get("active_step")
        legacy_in_flight = value.get("in_flight")
        if active_step is None:
            active_step = legacy_in_flight
        elif legacy_in_flight is not None and active_step != legacy_in_flight:
            raise ValueError("cloud active step and in-flight step disagree")
        if active_step is not None:
            if not isinstance(active_step, dict):
                raise ValueError("cloud active step must be an object or null")
            active_step_index = active_step.get("index")
            if (
                isinstance(active_step_index, bool)
                or not isinstance(active_step_index, int)
                or active_step_index < 0
                or active_step_index >= len(plan)
            ):
                raise ValueError("cloud active step and in-flight step index is invalid")
            if active_step_index != next_step:
                raise ValueError("cloud active step and in-flight step must match next_step")
            if active_step.get("command") != plan[active_step_index]:
                raise ValueError("cloud active step and in-flight command do not match the plan")
        execution_approved = value.get("execution_approved", True)
        if not isinstance(execution_approved, bool):
            raise ValueError("cloud execution approval must be a boolean")
        receipts = _validate_records(
            value.get("verification_receipts", []), "verification receipts"
        )
        if len(receipts) > MAX_RECEIPTS:
            raise ValueError(f"cloud verification receipts must contain at most {MAX_RECEIPTS}")
        git_base_revision = _optional_string(value.get("git_base_revision"), "git base revision")
        if git_base_revision is not None and not _GIT_REVISION_RE.fullmatch(git_base_revision):
            raise ValueError("cloud git base revision must be a full object ID")
        git_untracked_paths = value.get("git_untracked_paths", [])
        if not isinstance(git_untracked_paths, list) or not all(
            isinstance(path, str) and path for path in git_untracked_paths
        ):
            raise ValueError("cloud untracked paths must be a list of non-empty strings")
        for path in git_untracked_paths:
            _check_text_size(path, MAX_COMMAND_BYTES, "cloud untracked path")
        return cls(
            version=version,
            seed=seed,
            git_base_revision=git_base_revision,
            git_branch=_optional_string(value.get("git_branch"), "git branch"),
            git_untracked_paths=list(git_untracked_paths),
            plan=plan,
            next_step=next_step,
            evidence=evidence,
            checkpoints=checkpoints,
            active_step=dict(active_step) if active_step is not None else None,
            execution_approved=execution_approved,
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

    def __init__(
        self,
        workspace: str | Path,
        *,
        lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.root = self.workspace / ".ouroboros-cloud"
        self.path = self.root / self.filename
        if lock_timeout is not None and lock_timeout < 0:
            raise ValueError("cloud lock timeout must be non-negative or None")
        self.lock_timeout = lock_timeout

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
        deadline = None if self.lock_timeout is None else time.monotonic() + self.lock_timeout
        while True:
            lock = file_lock(self.path, blocking=False, stable_parent_authority=True)
            try:
                lock.__enter__()
            except OSError as exc:
                if exc.errno not in {
                    errno.EAGAIN,
                    errno.EACCES,
                    errno.EDEADLK,
                }:
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    raise CloudStateLockTimeout(
                        f"cloud state lock was busy for {self.lock_timeout:.3f}s"
                    ) from exc
                time.sleep(LOCK_POLL_INTERVAL_SECONDS)
                continue
            try:
                yield
            except BaseException:
                lock.__exit__(*sys.exc_info())
                raise
            else:
                lock.__exit__(None, None, None)
            return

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
            with self.path.open("rb") as stream:
                payload = stream.read(MAX_STATE_BYTES + 1)
        except FileNotFoundError:
            return self.initialize()
        if len(payload) > MAX_STATE_BYTES:
            raise ValueError(
                f"cloud state file exceeds the {MAX_STATE_BYTES}-byte resource ceiling"
            )
        try:
            value = json.loads(payload.decode("utf-8"), parse_constant=_reject_nonstandard_json)
        except UnicodeDecodeError as exc:
            raise ValueError("cloud state must be UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("cloud state must be a JSON object")
        return CloudState.from_dict(value)

    def save(self, state: CloudState) -> None:
        payload = state.to_dict()
        # Validate the complete public state shape before replacing a good
        # checkpoint.  Resource checks alone are insufficient for callers
        # that construct or mutate a CloudState directly: without this pass,
        # an invalid checkpoint would be written and fail only on the next
        # load.
        CloudState.from_dict(payload)
        self._ensure_root()
        try:
            encoded = (
                json.dumps(payload, allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True)
                + "\n"
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("cloud state contains values that are not JSON serializable") from exc
        if len(encoded) > MAX_STATE_BYTES:
            raise ValueError(f"cloud state exceeds the {MAX_STATE_BYTES}-byte resource ceiling")
        _validate_resource_limits(state)
        fd, temporary = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    payload,
                    stream,
                    allow_nan=False,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            if os.name == "posix":
                directory_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass


def _check_text_size(value: str, limit: int, name: str) -> None:
    if len(value.encode("utf-8")) > limit:
        raise ValueError(f"{name} exceeds the {limit}-byte resource ceiling")


def _reject_nonstandard_json(value: str) -> NoReturn:
    raise ValueError(f"cloud state contains non-standard JSON number: {value}")


def _check_json_size(value: object, limit: int, name: str) -> None:
    try:
        encoded = json.dumps(
            value, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be JSON serializable") from exc
    if len(encoded) > limit:
        raise ValueError(f"{name} exceeds the {limit}-byte resource ceiling")


def _validate_resource_limits(state: CloudState) -> None:
    """Check growth ceilings without rejecting intentionally forged test state."""
    _check_text_size(state.seed, MAX_SEED_BYTES, "cloud seed")
    if len(state.plan) > MAX_PLAN_STEPS:
        raise ValueError(f"cloud plan must contain at most {MAX_PLAN_STEPS} steps")
    for command in state.plan:
        if isinstance(command, str):
            _check_text_size(command, MAX_COMMAND_BYTES, "cloud command")
    if len(state.evidence) > MAX_EVIDENCE_RECORDS:
        raise ValueError(f"cloud evidence must contain at most {MAX_EVIDENCE_RECORDS} records")
    for item in state.evidence:
        if isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str):
                _check_text_size(name, MAX_EVIDENCE_NAME_BYTES, "cloud evidence name")
            _check_json_size(item.get("value"), MAX_EVIDENCE_VALUE_BYTES, "cloud evidence value")
    if len(state.checkpoints) > MAX_CHECKPOINTS:
        raise ValueError(f"cloud checkpoints must contain at most {MAX_CHECKPOINTS} records")
    for item in state.checkpoints:
        if isinstance(item, dict):
            command = item.get("command")
            if isinstance(command, str):
                _check_text_size(command, MAX_COMMAND_BYTES, "cloud checkpoint command")
            for key in ("stdout", "stderr"):
                value = item.get(key)
                if isinstance(value, str):
                    _check_text_size(value, MAX_OUTPUT_BYTES, f"cloud checkpoint {key}")
    if len(state.verification_receipts) > MAX_RECEIPTS:
        raise ValueError(f"cloud verification receipts must contain at most {MAX_RECEIPTS}")
