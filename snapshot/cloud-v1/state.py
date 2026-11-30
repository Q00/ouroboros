"""Atomic workspace-local state for the portable cloud runtime.

The state file is deliberately boring JSON.  A ChatGPT Work or Codex Cloud
turn can inspect it, edit neither credentials nor a daemon database, and pass
the directory to the next turn or to another machine.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import errno
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_MAX_STATE_BYTES = 2 * 1024 * 1024
_MAX_PLAN_STEPS = 4096
_MAX_PLAN_BYTES = 512 * 1024
_MAX_VERIFICATION_RECEIPTS = 128
_DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_POLL_INTERVAL_SECONDS = 0.01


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
    active_step: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    verification_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> CloudState:
        version = value.get("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("unsupported cloud state version")
        plan = _validate_plan(value.get("plan", []))
        next_step = value.get("next_step", 0)
        if isinstance(next_step, bool) or not isinstance(next_step, int) or next_step < 0:
            raise ValueError("cloud next_step must be a non-negative integer")
        if next_step > len(plan):
            raise ValueError("cloud next_step cannot exceed the plan length")
        evidence = value.get("evidence", [])
        seed = value.get("seed", "")
        if not isinstance(seed, str):
            raise ValueError("cloud seed must be a string")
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
            if step is not None and step >= next_step:
                raise ValueError("cloud evidence step has not executed")
        active_step = value.get("active_step")
        if active_step is not None:
            if not isinstance(active_step, dict):
                raise ValueError("cloud active step must be an object or null")
            active_index = active_step.get("index")
            active_command = active_step.get("command")
            if (
                isinstance(active_index, bool)
                or not isinstance(active_index, int)
                or active_index != next_step
                or active_index >= len(plan)
                or not isinstance(active_command, str)
                or active_command != plan[active_index]
            ):
                raise ValueError("cloud active step does not match the plan")
        checkpoints = _validate_records(value.get("checkpoints", []), "checkpoints")
        for item in checkpoints:
            returncode = item.get("returncode")
            if isinstance(returncode, bool) or not isinstance(returncode, int):
                raise ValueError("cloud checkpoint returncodes must be integers")
        receipts = _validate_records(
            value.get("verification_receipts", []), "verification receipts"
        )
        if len(receipts) > _MAX_VERIFICATION_RECEIPTS:
            receipts = receipts[-_MAX_VERIFICATION_RECEIPTS:]
        return cls(
            version=version,
            seed=seed,
            git_base_revision=_optional_string(value.get("git_base_revision"), "git base revision"),
            git_branch=_optional_string(value.get("git_branch"), "git branch"),
            plan=plan,
            next_step=next_step,
            active_step=dict(active_step) if active_step is not None else None,
            evidence=evidence,
            checkpoints=checkpoints,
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
        lock_path = self.root / ".lock"
        if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
            raise ValueError("cloud state lock must be a regular file")
        if self.path.is_symlink():
            raise ValueError("cloud state file must be a regular file")
        if self.path.exists() and not self.path.is_file():
            raise ValueError("cloud state file must be a regular file")

    @contextmanager
    def lock(self, *, timeout_seconds: float = _DEFAULT_LOCK_TIMEOUT_SECONDS):
        """Serialize a workspace run with bounded backpressure."""
        self._ensure_root()
        deadline = _lock_deadline(timeout_seconds)
        lock_path = self.root / ".lock"
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise ValueError("cloud state lock cannot be opened") from exc
        locked = False
        try:
            _acquire_lock(descriptor, deadline)
            locked = True
            yield
        finally:
            if locked:
                if os.name == "nt":
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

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
                payload = stream.read(_MAX_STATE_BYTES + 1)
        except FileNotFoundError:
            return self.initialize()
        if len(payload) > _MAX_STATE_BYTES:
            raise ValueError(f"cloud state exceeds the {_MAX_STATE_BYTES}-byte limit")
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("cloud state is corrupted") from exc
        if not isinstance(value, dict):
            raise ValueError("cloud state must be a JSON object")
        return CloudState.from_dict(value)

    def save(self, state: CloudState) -> None:
        self._ensure_root()
        try:
            payload = json.dumps(state.to_dict(), indent=2, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("cloud state contains values that are not JSON serializable") from exc
        encoded = (payload + "\n").encode("utf-8")
        if len(encoded) > _MAX_STATE_BYTES:
            raise ValueError(f"cloud state exceeds the {_MAX_STATE_BYTES}-byte limit")
        fd, temporary = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            _fsync_directory(self.root)
        finally:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass


def _fsync_directory(path: Path) -> None:
    """Persist an atomic rename so a power loss cannot lose the new name."""
    if os.name == "nt":
        return
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _validate_plan(value: object) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError("cloud plan must be a list of non-empty strings")
    if len(value) > _MAX_PLAN_STEPS:
        raise ValueError(f"cloud plan exceeds the {_MAX_PLAN_STEPS}-step limit")
    if sum(len(item.encode("utf-8")) for item in value) > _MAX_PLAN_BYTES:
        raise ValueError(f"cloud plan exceeds the {_MAX_PLAN_BYTES}-byte limit")
    return list(value)


def _lock_deadline(timeout_seconds: float) -> float:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ValueError("lock timeout must be a finite non-negative number")
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("lock timeout must be a finite non-negative number")
    return time.monotonic() + timeout_seconds


def _acquire_lock(descriptor: int, deadline: float) -> None:
    if os.name == "nt":
        _acquire_windows_lock(descriptor, deadline)
        return
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            _wait_for_lock(deadline)


def _acquire_windows_lock(descriptor: int, deadline: float) -> None:
    if os.fstat(descriptor).st_size == 0:
        os.write(descriptor, b"\0")
    while True:
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            _wait_for_lock(deadline)


def _wait_for_lock(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("cloud state lock acquisition timed out")
    time.sleep(min(_LOCK_POLL_INTERVAL_SECONDS, remaining))
