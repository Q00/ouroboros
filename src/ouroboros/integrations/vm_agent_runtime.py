"""Safe, resumable execution bridge for VM-providing personal agents.

The bridge is deliberately independent from any one personal-agent product.
It accepts either a command transport or a public MCP transport, maps only
approved workspace paths, and persists one receipt per dispatch correlation
key.  A receipt in ``running`` or ``disconnected`` state is never replayed by
calling the original command again; it can only be resumed through a
transport execution identifier.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import hashlib
import inspect
import json
import math
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
from typing import Any, Protocol
import unicodedata

from ouroboros.core.file_lock import file_lock
from ouroboros.integrations._keyed_locks import KeyedAsyncLockPool


class VMRuntimeError(RuntimeError):
    """Base error for the VM runtime bridge."""


class VMBackpressureError(VMRuntimeError):
    """The runtime has reached its configured execution queue ceiling."""


class VMPathError(VMRuntimeError):
    """A host or VM path is outside the configured workspace."""


class VMTransportError(VMRuntimeError):
    """A VM transport rejected a request or returned an invalid response."""


class VMTransportDisconnected(VMTransportError):
    """The host connection dropped while a remote execution was in flight."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


class VMTransportTimeout(VMTransportError):
    """The VM accepted an operation but did not finish before the timeout."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


@dataclass(frozen=True, slots=True)
class VMResourceSnapshot:
    """Current bounded-admission counters for one runtime instance."""

    active_executions: int
    queued_executions: int
    max_concurrent_executions: int
    max_queue_size: int


class _ExecutionAdmission:
    """Bound transport work and reject excess callers before they allocate state."""

    def __init__(self, max_concurrent: int, max_queue: int) -> None:
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self._slots = asyncio.Semaphore(max_concurrent)
        self._guard = asyncio.Lock()
        self._active = 0
        self._queued = 0

    @property
    def active(self) -> int:
        return self._active

    @property
    def queued(self) -> int:
        return self._queued

    @asynccontextmanager
    async def slot(self):
        """Wait for one execution slot while enforcing the total queue ceiling."""
        registered = False
        slot_acquired = False
        active_registered = False
        async with self._guard:
            if self._active + self._queued >= self.max_concurrent + self.max_queue:
                raise VMBackpressureError(
                    "VM execution queue is full "
                    f"(active={self._active}, queued={self._queued}, "
                    f"max_concurrent={self.max_concurrent}, max_queue={self.max_queue})"
                )
            self._queued += 1
            registered = True
        try:
            await self._slots.acquire()
            slot_acquired = True
            async with self._guard:
                self._queued -= 1
                self._active += 1
                registered = False
                active_registered = True
            yield
        except BaseException:
            if registered or active_registered:
                async with self._guard:
                    if registered:
                        self._queued -= 1
                        registered = False
                    if active_registered:
                        self._active -= 1
                        active_registered = False
            if slot_acquired:
                self._slots.release()
            raise
        else:
            async with self._guard:
                self._active -= 1
            self._slots.release()

    def snapshot(self) -> VMResourceSnapshot:
        return VMResourceSnapshot(
            active_executions=self._active,
            queued_executions=self._queued,
            max_concurrent_executions=self.max_concurrent,
            max_queue_size=self.max_queue,
        )


def _path_text(value: str | os.PathLike[str], label: str) -> str:
    """Return a path string while converting invalid path input to VMPathError."""
    try:
        text = os.fspath(value)
    except TypeError as exc:
        raise VMPathError(f"{label} must be a path string") from exc
    if not isinstance(text, str):
        raise VMPathError(f"{label} must be a text path")
    if "\x00" in text:
        raise VMPathError(f"{label} must not contain NUL bytes")
    return text


@dataclass(frozen=True, slots=True)
class VMWorkspaceMapper:
    """Map paths between one approved host root and one VM root."""

    host_root: Path
    vm_root: PurePosixPath
    _host_identity: tuple[int, int]

    def __init__(self, host_root: str | Path, vm_root: str) -> None:
        host_text = _path_text(host_root, "host_root")
        vm_text = _path_text(vm_root, "vm_root")
        try:
            host = Path(host_text).expanduser().resolve()
            vm = PurePosixPath(vm_text)
            host_stat = host.stat()
        except (OSError, RuntimeError, ValueError) as exc:
            raise VMPathError("workspace paths must be valid paths") from exc
        if not stat.S_ISDIR(host_stat.st_mode):
            raise VMPathError("host_root must be a directory")
        if not vm.is_absolute():
            raise VMPathError("vm_root must be an absolute POSIX path")
        if ".." in vm.parts:
            raise VMPathError("vm_root must not contain parent traversal")
        object.__setattr__(self, "host_root", host)
        object.__setattr__(self, "vm_root", vm)
        object.__setattr__(self, "_host_identity", (host_stat.st_dev, host_stat.st_ino))

    def map_host_path(self, path: str | Path) -> str:
        """Map an approved host path to its VM path, rejecting escapes."""
        resolved = self._resolve_host_path(path)
        relative = self._relative_host_path(resolved)
        return str(self.vm_root / PurePosixPath(relative.as_posix()))

    def map_vm_path(self, path: str) -> Path:
        """Map an approved VM path back to a host path, rejecting escapes."""
        text = _path_text(path, "VM path")
        try:
            candidate = PurePosixPath(text)
        except (OSError, ValueError) as exc:
            raise VMPathError(f"VM path is invalid: {path}") from exc
        try:
            relative = candidate.relative_to(self.vm_root)
        except ValueError as exc:
            raise VMPathError(f"VM path escapes approved workspace: {path}") from exc
        resolved = (self.host_root / Path(*relative.parts)).resolve(strict=False)
        try:
            self._relative_host_path(resolved)
        except ValueError as exc:
            raise VMPathError(f"VM path escapes approved workspace: {path}") from exc
        return resolved

    def resolve_dispatch_workspace(self, path: str | Path) -> Path:
        """Resolve a dispatch cwd supplied in host or VM path notation."""
        text = _path_text(path, "dispatch workspace")
        try:
            candidate = Path(text)
            expanduser = getattr(candidate, "expanduser", None)
            if callable(expanduser):
                candidate = expanduser()
        except (OSError, RuntimeError, ValueError) as exc:
            raise VMPathError(f"dispatch workspace is invalid: {path!s}") from exc
        if candidate.is_absolute():
            try:
                resolved_host = candidate.resolve(strict=False)
            except (OSError, RuntimeError, ValueError) as exc:
                raise VMPathError(f"dispatch workspace is invalid: {path!s}") from exc
            try:
                self._relative_host_path(resolved_host)
            except ValueError:
                pass
            else:
                return resolved_host
        vm_candidate = PurePosixPath(text)
        if vm_candidate.is_relative_to(self.vm_root):
            return self.map_vm_path(text)
        if not candidate.is_absolute():
            return self._resolve_host_path(candidate)
        raise VMPathError(f"dispatch workspace escapes approved workspace: {path!s}")

    def host_relative(self, path: str | Path) -> str:
        """Return a stable workspace-relative path for an artifact receipt."""
        return self._relative_host_path(self._resolve_host_path(path)).as_posix()

    def resolve_artifact_path(self, path: str | Path) -> Path:
        """Resolve a host or VM artifact path using one containment rule."""
        text = _path_text(path, "artifact path")
        try:
            candidate = Path(text)
            expanduser = getattr(candidate, "expanduser", None)
            if callable(expanduser):
                candidate = expanduser()
        except (OSError, RuntimeError, ValueError) as exc:
            raise VMPathError(f"artifact path is invalid: {path!s}") from exc
        if candidate.is_absolute():
            try:
                resolved_host = candidate.resolve(strict=False)
            except (OSError, RuntimeError, ValueError) as exc:
                raise VMPathError(f"artifact path is invalid: {path!s}") from exc
            try:
                self._relative_host_path(resolved_host)
            except ValueError:
                pass
            else:
                return resolved_host
        vm_candidate = PurePosixPath(text)
        if vm_candidate.is_absolute() and vm_candidate.is_relative_to(self.vm_root):
            return self.map_vm_path(text)
        return self._resolve_host_path(candidate)

    def _resolve_host_path(self, path: str | Path) -> Path:
        text = _path_text(path, "host path")
        try:
            candidate = Path(text).expanduser()
            if not candidate.is_absolute():
                candidate = self.host_root / candidate
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError) as exc:
            raise VMPathError(f"host path is invalid: {path!s}") from exc
        try:
            self._relative_host_path(resolved)
        except ValueError as exc:
            raise VMPathError(f"host path escapes approved workspace: {path!s}") from exc
        return resolved

    def _relative_host_path(self, path: Path) -> Path:
        """Return a relative path while verifying case-folded roots by identity."""
        try:
            current_root = self.host_root.stat()
        except OSError as exc:
            raise ValueError from exc
        if (current_root.st_dev, current_root.st_ino) != self._host_identity:
            raise ValueError
        try:
            return path.relative_to(self.host_root)
        except ValueError:
            pass
        root_parts = self.host_root.parts
        path_parts = path.parts
        if len(path_parts) < len(root_parts) or tuple(
            _normalized_casefold(part) for part in path_parts[: len(root_parts)]
        ) != tuple(_normalized_casefold(part) for part in root_parts):
            raise ValueError
        root_spelling = type(self.host_root)(*path_parts[: len(root_parts)])
        try:
            same_root = os.path.samefile(root_spelling, self.host_root)
        except OSError as exc:
            raise ValueError from exc
        if not same_root:
            raise ValueError
        return type(self.host_root)(*path_parts[len(root_parts) :])


@dataclass(frozen=True, slots=True)
class VMExecutionRequest:
    """One idempotent command or personal-agent turn."""

    dispatch_id: str
    session_id: str
    command: str
    host_workspace: str | None = None
    vm_workspace: str | None = None
    timeout_seconds: float = 300.0
    idempotency_key: str | None = None
    artifact_paths: tuple[str, ...] = ()
    vm_artifact_paths: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("dispatch_id", self.dispatch_id),
            ("session_id", self.session_id),
            ("command", self.command),
        ):
            if not isinstance(value, str) or not value.strip():
                raise VMRuntimeError(f"{name} must be non-empty text")
            if "\x00" in value:
                raise VMRuntimeError(f"{name} must not contain NUL bytes")
        if self.idempotency_key is not None:
            if not isinstance(self.idempotency_key, str):
                raise VMRuntimeError("idempotency_key must be text")
            if not self.idempotency_key.strip():
                raise VMRuntimeError("idempotency_key must be non-empty text")
            if "\x00" in self.idempotency_key:
                raise VMRuntimeError("idempotency_key must not contain NUL bytes")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
        ):
            raise VMRuntimeError("timeout_seconds must be finite")
        if self.timeout_seconds <= 0:
            raise VMRuntimeError("timeout_seconds must be positive")
        if isinstance(self.artifact_paths, (str, bytes)) or not isinstance(
            self.artifact_paths, Iterable
        ):
            raise VMRuntimeError("artifact_paths must be an iterable of text paths")
        materialized_paths = tuple(self.artifact_paths)
        object.__setattr__(self, "artifact_paths", materialized_paths)
        for path in materialized_paths:
            if not isinstance(path, str) or not path.strip():
                raise VMRuntimeError("artifact_paths must contain non-empty text paths")
            if "\x00" in path:
                raise VMRuntimeError("artifact_paths must not contain NUL bytes")
        if self.vm_artifact_paths is not None:
            if isinstance(self.vm_artifact_paths, (str, bytes)) or not isinstance(
                self.vm_artifact_paths, Iterable
            ):
                raise VMRuntimeError("vm_artifact_paths must be an iterable of text paths")
            vm_paths = tuple(self.vm_artifact_paths)
            object.__setattr__(self, "vm_artifact_paths", vm_paths)
            for path in vm_paths:
                if not isinstance(path, str) or not path.strip():
                    raise VMRuntimeError("vm_artifact_paths must contain non-empty text paths")
                if "\x00" in path:
                    raise VMRuntimeError("vm_artifact_paths must not contain NUL bytes")

    @property
    def correlation_key(self) -> str:
        """Return the durable key shared by retries and host restarts."""
        return self.idempotency_key or f"{self.session_id}:{self.dispatch_id}"

    def with_vm_workspace(self, vm_workspace: str) -> VMExecutionRequest:
        """Return the transport-facing request with its mapped VM cwd."""
        return replace(self, vm_workspace=vm_workspace)


@dataclass(frozen=True, slots=True)
class VMArtifact:
    """Metadata for an artifact collected from the approved workspace."""

    relative_path: str
    vm_path: str
    exists: bool
    size: int = 0
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "vm_path": self.vm_path,
            "exists": self.exists,
            "size": self.size,
            "sha256": self.sha256,
        }


_TERMINAL_STATUSES = frozenset({"completed", "failed"})
_REMOTE_RUNNING_STATUSES = frozenset({"accepted", "queued", "running"})
_RECEIPT_STATUSES = _TERMINAL_STATUSES | frozenset(
    {"running", "disconnected", "recovery_required", "timed_out"}
)
_MAX_RAW_RECEIPT_CHARS = 256 * 1024
_MAX_RECEIPT_FILE_BYTES = 2 * 1024 * 1024
_MAX_BOUNDED_JSON_NODES = 4096
_RAW_PAYLOAD_TRUNCATION_MARKER = "...[raw payload truncated]"
_RESUME_LOCKS = KeyedAsyncLockPool()


@dataclass(frozen=True, slots=True)
class VMExecutionReceipt:
    """Durable structured evidence for a VM execution."""

    dispatch_id: str
    session_id: str
    idempotency_key: str
    status: str
    command: str
    host_workspace: str
    vm_workspace: str
    timeout_seconds: float
    execution_id: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stdout_truncated: bool = False
    stderr: str = ""
    stderr_truncated: bool = False
    artifacts: tuple[VMArtifact, ...] = ()
    artifact_paths: tuple[str, ...] = ()
    error: str | None = None
    recovery_required: bool = False
    started_at: str = ""
    finished_at: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.status not in _RECEIPT_STATUSES:
            raise ValueError(f"receipt status is unsupported: {self.status!r}")

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "dispatch_id": self.dispatch_id,
            "session_id": self.session_id,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "command": self.command,
            "host_workspace": self.host_workspace,
            "vm_workspace": self.vm_workspace,
            "timeout_seconds": self.timeout_seconds,
            "execution_id": self.execution_id,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stdout_truncated": self.stdout_truncated,
            "stderr": self.stderr,
            "stderr_truncated": self.stderr_truncated,
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
            "artifact_paths": list(self.artifact_paths),
            "error": self.error,
            "recovery_required": self.recovery_required,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "raw": _json_value(self.raw),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> VMExecutionReceipt:
        artifacts: list[VMArtifact] = []
        raw_artifacts = value.get("artifacts", ())
        if raw_artifacts is None:
            raw_artifacts = ()
        if not isinstance(raw_artifacts, (list, tuple)):
            raise ValueError("artifacts must be a list")
        for item in raw_artifacts:
            if not isinstance(item, Mapping):
                raise ValueError("artifact entries must be objects")
            artifacts.append(
                VMArtifact(
                    relative_path=_receipt_text(item.get("relative_path"), "relative_path"),
                    vm_path=_receipt_text(item.get("vm_path"), "vm_path"),
                    exists=_receipt_bool(item.get("exists"), "exists", default=False),
                    size=_receipt_int(item.get("size"), "size", default=0, minimum=0),
                    sha256=_receipt_optional_text(item.get("sha256"), "sha256"),
                )
            )
        raw_artifact_paths = value.get("artifact_paths", ())
        if raw_artifact_paths is None:
            raw_artifact_paths = ()
        if not isinstance(raw_artifact_paths, (list, tuple)):
            raise ValueError("artifact_paths must be a list")
        artifact_paths = tuple(
            _receipt_text(item, "artifact_paths entry") for item in raw_artifact_paths
        )
        raw_payload = value.get("raw", {})
        if not isinstance(raw_payload, Mapping):
            raise ValueError("raw receipt payload must be an object")
        bounded_raw = _bounded_json_value(raw_payload, _MAX_RAW_RECEIPT_CHARS)
        if not isinstance(bounded_raw, Mapping):
            bounded_raw = {"value": _RAW_PAYLOAD_TRUNCATION_MARKER}
        status = _receipt_text(value.get("status"), "status")
        if status not in _RECEIPT_STATUSES:
            raise ValueError(f"receipt status is unsupported: {status!r}")
        return cls(
            dispatch_id=_receipt_text(value.get("dispatch_id"), "dispatch_id"),
            session_id=_receipt_text(value.get("session_id"), "session_id"),
            idempotency_key=_receipt_text(value.get("idempotency_key"), "idempotency_key"),
            status=status,
            command=_receipt_text(value.get("command", ""), "command", allow_empty=True),
            host_workspace=_receipt_text(
                value.get("host_workspace", ""), "host_workspace", allow_empty=True
            ),
            vm_workspace=_receipt_text(
                value.get("vm_workspace", ""), "vm_workspace", allow_empty=True
            ),
            timeout_seconds=_receipt_float(value.get("timeout_seconds", 300.0), "timeout_seconds"),
            execution_id=_receipt_optional_text(value.get("execution_id"), "execution_id"),
            exit_code=_receipt_optional_int(value.get("exit_code"), "exit_code"),
            stdout=_receipt_text(value.get("stdout", ""), "stdout", allow_empty=True),
            stdout_truncated=_receipt_bool(
                value.get("stdout_truncated"), "stdout_truncated", default=False
            ),
            stderr=_receipt_text(value.get("stderr", ""), "stderr", allow_empty=True),
            stderr_truncated=_receipt_bool(
                value.get("stderr_truncated"), "stderr_truncated", default=False
            ),
            artifacts=tuple(artifacts),
            artifact_paths=artifact_paths,
            error=_receipt_optional_text(value.get("error"), "error"),
            recovery_required=_receipt_bool(
                value.get("recovery_required"), "recovery_required", default=False
            ),
            started_at=_receipt_text(value.get("started_at", ""), "started_at", allow_empty=True),
            finished_at=_receipt_optional_text(value.get("finished_at"), "finished_at"),
            raw=dict(bounded_raw),
        )


class VMReceiptStore(Protocol):
    """Minimal persistence seam used by the runtime."""

    def get(self, key: str) -> VMExecutionReceipt | None:
        """Read one receipt."""

    def put(self, receipt: VMExecutionReceipt) -> None:
        """Atomically persist one receipt."""

    def put_if_absent(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt | None:
        """Claim a new receipt, returning the existing receipt when raced."""

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        """Find a receipt after a process restart."""


class MemoryVMReceiptStore:
    """Small deterministic store useful for embedding and tests."""

    def __init__(self) -> None:
        self._receipts: dict[str, VMExecutionReceipt] = {}

    def get(self, key: str) -> VMExecutionReceipt | None:
        return self._receipts.get(key)

    def put(self, receipt: VMExecutionReceipt) -> None:
        self.put_monotonic(receipt)

    def put_monotonic(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt:
        existing = self.get(receipt.idempotency_key)
        if existing is not None and existing.is_terminal:
            return existing
        self._receipts[receipt.idempotency_key] = receipt
        return receipt

    def put_if_absent(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt | None:
        existing = self._receipts.get(receipt.idempotency_key)
        if existing is not None:
            return existing
        self._receipts[receipt.idempotency_key] = receipt
        return None

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        matches = [
            receipt
            for receipt in self._receipts.values()
            if receipt.dispatch_id == dispatch_id
            and (session_id is None or receipt.session_id == session_id)
        ]
        if len(matches) > 1:
            raise VMRuntimeError(f"ambiguous VM receipt for dispatch {dispatch_id!r}")
        return matches[0] if matches else None


class JsonVMReceiptStore:
    """Atomic JSON receipt store that survives host process restarts."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).expanduser().absolute()
        self.directory.mkdir(parents=True, exist_ok=True)
        directory_stat = self.directory.lstat()
        if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
            raise VMRuntimeError("VM receipt directory must be a real directory")
        self._find_index_by_dispatch: dict[str, set[str]] | None = None
        self._find_index_by_pair: dict[tuple[str, str], set[str]] | None = None
        self._find_index_paths: dict[str, tuple[str, str]] | None = None
        self._find_index_mtime_ns: int | None = None

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def execution_lock(self, key: str) -> AbstractContextManager[None]:
        """Return a cross-process lock for one remote resume operation."""
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return file_lock(
            self.directory / f"{digest}.resume",
            stable_parent_authority=True,
        )

    def get(self, key: str) -> VMExecutionReceipt | None:
        path = self._path(key)
        try:
            receipt = VMExecutionReceipt.from_dict(self._read_json(path))
            if receipt.idempotency_key != key:
                raise ValueError("receipt idempotency key does not match its filename")
            return receipt
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VMRuntimeError(f"corrupt VM receipt for {key!r}") from exc

    def put(self, receipt: VMExecutionReceipt) -> None:
        self.put_monotonic(receipt)

    def put_monotonic(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt:
        path = self._path(receipt.idempotency_key)
        with file_lock(path, stable_parent_authority=True):
            existing = self.get(receipt.idempotency_key)
            if existing is not None and existing.is_terminal:
                return existing
            self._put_unlocked(receipt, path)
            return receipt

    def _put_unlocked(self, receipt: VMExecutionReceipt, path: Path) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".receipt-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                serialized = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
                if len(serialized.encode("utf-8")) > _MAX_RECEIPT_FILE_BYTES:
                    raise VMRuntimeError("VM receipt exceeds the resource ceiling")
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            _fsync_directory(self.directory)
            self._index_put(receipt, path.name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def put_if_absent(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt | None:
        """Create a receipt without allowing concurrent runtimes to overwrite a claim."""
        path = self._path(receipt.idempotency_key)
        with file_lock(path, stable_parent_authority=True):
            if path.exists():
                existing = self.get(receipt.idempotency_key)
                if existing is None:
                    raise VMRuntimeError(
                        "VM receipt claim disappeared; refusing to replay the command"
                    )
                return existing
            self._put_unlocked(receipt, path)
            return None

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        self._ensure_find_index()
        assert self._find_index_by_dispatch is not None
        assert self._find_index_by_pair is not None
        path_names = (
            self._find_index_by_pair.get((dispatch_id, session_id), set())
            if session_id is not None
            else self._find_index_by_dispatch.get(dispatch_id, set())
        )
        matches: list[VMExecutionReceipt] = []
        for path_name in path_names:
            path = self.directory / path_name
            try:
                receipt = VMExecutionReceipt.from_dict(self._read_json(path))
                if self._path(receipt.idempotency_key).name != path.name:
                    raise ValueError("receipt idempotency key does not match its filename")
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise VMRuntimeError(f"corrupt VM receipt file {path.name!r}") from exc
            if receipt.dispatch_id == dispatch_id and (
                session_id is None or receipt.session_id == session_id
            ):
                matches.append(receipt)
        if len(matches) > 1:
            raise VMRuntimeError(f"ambiguous VM receipt for dispatch {dispatch_id!r}")
        return matches[0] if matches else None

    def _ensure_find_index(self) -> None:
        current_mtime_ns = self._directory_mtime_ns()
        if self._find_index_by_dispatch is None or self._find_index_mtime_ns != current_mtime_ns:
            self._build_find_index(current_mtime_ns)

    def _build_find_index(self, directory_mtime_ns: int) -> None:
        by_dispatch: dict[str, set[str]] = {}
        by_pair: dict[tuple[str, str], set[str]] = {}
        paths: dict[str, tuple[str, str]] = {}
        for path in self.directory.glob("*.json"):
            try:
                receipt = VMExecutionReceipt.from_dict(self._read_json(path))
                if self._path(receipt.idempotency_key).name != path.name:
                    raise ValueError("receipt idempotency key does not match its filename")
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise VMRuntimeError(f"corrupt VM receipt file {path.name!r}") from exc
            identity = (receipt.dispatch_id, receipt.session_id)
            by_dispatch.setdefault(receipt.dispatch_id, set()).add(path.name)
            by_pair.setdefault(identity, set()).add(path.name)
            paths[path.name] = identity
        self._find_index_by_dispatch = by_dispatch
        self._find_index_by_pair = by_pair
        self._find_index_paths = paths
        self._find_index_mtime_ns = directory_mtime_ns

    def _index_put(self, receipt: VMExecutionReceipt, path_name: str) -> None:
        """Update a warm lookup index without rescanning unrelated receipts."""
        if (
            self._find_index_by_dispatch is None
            or self._find_index_by_pair is None
            or self._find_index_paths is None
        ):
            return
        old_identity = self._find_index_paths.pop(path_name, None)
        if old_identity is not None:
            self._find_index_by_dispatch[old_identity[0]].discard(path_name)
            self._find_index_by_pair[old_identity].discard(path_name)
        identity = (receipt.dispatch_id, receipt.session_id)
        self._find_index_paths[path_name] = identity
        self._find_index_by_dispatch.setdefault(receipt.dispatch_id, set()).add(path_name)
        self._find_index_by_pair.setdefault(identity, set()).add(path_name)
        self._find_index_mtime_ns = self._directory_mtime_ns()

    def _directory_mtime_ns(self) -> int:
        try:
            return self.directory.stat().st_mtime_ns
        except OSError as exc:
            raise VMRuntimeError("VM receipt directory cannot be inspected") from exc

    @staticmethod
    def _read_json(path: Path) -> Any:
        """Read a receipt without following a replacement symlink."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = -1
        parent_fd = -1
        try:
            if (
                os.name != "nt"
                and hasattr(os, "O_DIRECTORY")
                and os.open in os.supports_dir_fd
                and os.stat in os.supports_dir_fd
                and os.stat in os.supports_follow_symlinks
            ):
                parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                expected_parent = os.fstat(parent_fd)
                descriptor = os.open(path.name, flags, dir_fd=parent_fd)
            else:
                descriptor = os.open(path, flags)
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > _MAX_RECEIPT_FILE_BYTES:
                raise OSError("VM receipt file exceeds the resource ceiling")
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = -1
                data = handle.read(_MAX_RECEIPT_FILE_BYTES + 1)
            if len(data) > _MAX_RECEIPT_FILE_BYTES:
                raise OSError("VM receipt file exceeds the resource ceiling")
            if parent_fd >= 0:
                current_parent = os.stat(path.parent, follow_symlinks=False)
                if (expected_parent.st_dev, expected_parent.st_ino) != (
                    current_parent.st_dev,
                    current_parent.st_ino,
                ):
                    raise OSError("VM receipt directory changed during read")
            return json.loads(data.decode("utf-8"))
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if parent_fd >= 0:
                os.close(parent_fd)


class VMTransport(Protocol):
    """Transport-neutral command/turn execution surface."""

    async def execute(self, request: VMExecutionRequest) -> Any:
        """Start or complete one idempotent VM operation."""


class ResumableVMTransport(VMTransport, Protocol):
    """Optional transport extension for reconnecting to a running operation."""

    async def resume(self, request: VMExecutionRequest, execution_id: str) -> Any:
        """Resume an execution already accepted by the VM."""


class CancellableVMTransport(VMTransport, Protocol):
    """Optional transport extension for cleaning up timed-out executions."""

    async def cancel(self, request: VMExecutionRequest, execution_id: str) -> Any:
        """Cancel or terminate an execution already accepted by the VM."""


@dataclass(slots=True)
class CommandVMTransport:
    """Adapt an async VM shell/command callable to ``VMTransport``."""

    target: Any

    async def execute(self, request: VMExecutionRequest) -> Any:
        caller = getattr(self.target, "execute_command", None)
        if caller is None:
            caller = getattr(self.target, "run_command", None)
        if caller is None and callable(self.target):
            caller = self.target
        if not callable(caller):
            raise VMTransportError("command transport needs execute_command or run_command")
        return await _await_if_needed(
            caller(
                request.command,
                cwd=request.vm_workspace,
                timeout_seconds=request.timeout_seconds,
                idempotency_key=request.correlation_key,
            )
        )

    async def resume(self, request: VMExecutionRequest, execution_id: str) -> Any:
        caller = getattr(self.target, "resume_execution", None)
        if not callable(caller):
            raise VMTransportError("command transport cannot resume execution")
        return await _await_if_needed(
            caller(
                execution_id,
                cwd=request.vm_workspace,
                timeout_seconds=request.timeout_seconds,
                idempotency_key=request.correlation_key,
            )
        )

    async def cancel(self, request: VMExecutionRequest, execution_id: str) -> Any:
        caller = getattr(self.target, "cancel_execution", None)
        if caller is None:
            caller = getattr(self.target, "terminate_execution", None)
        if not callable(caller):
            raise VMTransportError("command transport cannot cancel execution")
        return await _await_if_needed(
            caller(
                execution_id,
                cwd=request.vm_workspace,
                timeout_seconds=request.timeout_seconds,
                idempotency_key=request.correlation_key,
            )
        )


VMCommandTransport = CommandVMTransport


@dataclass(slots=True)
class MCPVMTransport:
    """Adapt a public MCP command/turn tool to ``VMTransport``."""

    target: Any
    execute_tool: str = "vm.execute"
    resume_tool: str = "vm.resume"
    cancel_tool: str = "vm.cancel"

    async def execute(self, request: VMExecutionRequest) -> Any:
        artifact_paths = (
            request.artifact_paths
            if request.vm_artifact_paths is None
            else request.vm_artifact_paths
        )
        return await self._call(
            self.execute_tool,
            {
                "operation": "execute",
                "command": request.command,
                "cwd": request.vm_workspace,
                "timeout_seconds": request.timeout_seconds,
                "idempotency_key": request.correlation_key,
                "dispatch_id": request.dispatch_id,
                "session_id": request.session_id,
                "artifact_paths": list(artifact_paths),
            },
        )

    async def resume(self, request: VMExecutionRequest, execution_id: str) -> Any:
        return await self._call(
            self.resume_tool,
            {
                "operation": "resume",
                "execution_id": execution_id,
                "cwd": request.vm_workspace,
                "timeout_seconds": request.timeout_seconds,
                "idempotency_key": request.correlation_key,
                "dispatch_id": request.dispatch_id,
                "session_id": request.session_id,
            },
        )

    async def cancel(self, request: VMExecutionRequest, execution_id: str) -> Any:
        return await self._call(
            self.cancel_tool,
            {
                "operation": "cancel",
                "execution_id": execution_id,
                "cwd": request.vm_workspace,
                "timeout_seconds": request.timeout_seconds,
                "idempotency_key": request.correlation_key,
                "dispatch_id": request.dispatch_id,
                "session_id": request.session_id,
            },
        )

    async def _call(self, name: str, arguments: dict[str, Any]) -> Any:
        caller = getattr(self.target, "call_tool", self.target)
        if not callable(caller):
            raise VMTransportError("MCP transport needs call_tool or an async callable")
        try:
            raw = await _await_if_needed(caller(name, arguments))
        except (ConnectionError, BrokenPipeError, EOFError) as exc:
            raise VMTransportDisconnected(str(exc)) from exc
        payload = _payload(raw)
        if _is_error(raw, payload):
            raise VMTransportError(str(payload.get("error") or "VM MCP tool returned an error"))
        return payload


VMMCPTransport = MCPVMTransport


class VMPersonalAgentRuntime:
    """Execute host dispatches in a VM with durable idempotent receipts."""

    def __init__(
        self,
        transport: VMTransport,
        *,
        workspace: VMWorkspaceMapper,
        receipt_store: VMReceiptStore | None = None,
        default_timeout_seconds: float = 300.0,
        max_output_chars: int = 64 * 1024,
        max_concurrent_executions: int = 8,
        max_queue_size: int = 128,
        max_artifact_paths: int = 128,
        max_artifact_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        if (
            isinstance(default_timeout_seconds, bool)
            or not isinstance(default_timeout_seconds, (int, float))
            or not math.isfinite(default_timeout_seconds)
        ):
            raise VMRuntimeError("default_timeout_seconds must be finite")
        if default_timeout_seconds <= 0:
            raise VMRuntimeError("default_timeout_seconds must be positive")
        if (
            not isinstance(max_output_chars, int)
            or isinstance(max_output_chars, bool)
            or max_output_chars <= 0
        ):
            raise VMRuntimeError("max_output_chars must be a positive integer")
        if (
            not isinstance(max_concurrent_executions, int)
            or isinstance(max_concurrent_executions, bool)
            or max_concurrent_executions <= 0
        ):
            raise VMRuntimeError("max_concurrent_executions must be a positive integer")
        if (
            not isinstance(max_queue_size, int)
            or isinstance(max_queue_size, bool)
            or max_queue_size < 0
        ):
            raise VMRuntimeError("max_queue_size must be a non-negative integer")
        if (
            not isinstance(max_artifact_paths, int)
            or isinstance(max_artifact_paths, bool)
            or max_artifact_paths <= 0
        ):
            raise VMRuntimeError("max_artifact_paths must be a positive integer")
        if (
            not isinstance(max_artifact_bytes, int)
            or isinstance(max_artifact_bytes, bool)
            or max_artifact_bytes <= 0
        ):
            raise VMRuntimeError("max_artifact_bytes must be a positive integer")
        self.transport = transport
        self.workspace = workspace
        self.receipt_store = receipt_store or MemoryVMReceiptStore()
        self.default_timeout_seconds = default_timeout_seconds
        self.max_output_chars = max_output_chars
        self.max_artifact_paths = max_artifact_paths
        self.max_artifact_bytes = max_artifact_bytes
        self._locks = KeyedAsyncLockPool()
        self._admission = _ExecutionAdmission(max_concurrent_executions, max_queue_size)

    @property
    def resource_snapshot(self) -> VMResourceSnapshot:
        """Return bounded execution and queue counters for health reporting."""
        return self._admission.snapshot()

    async def execute_command(
        self,
        command: str,
        *,
        dispatch_id: str,
        session_id: str,
        host_workspace: str | Path | None = None,
        timeout_seconds: float | None = None,
        artifact_paths: Iterable[str] = (),
        idempotency_key: str | None = None,
    ) -> VMExecutionReceipt:
        """Execute one command, or return the durable receipt for its retry."""
        artifact_paths = _bounded_paths(
            artifact_paths,
            self.max_artifact_paths,
            identity=lambda item: self.workspace.host_relative(
                self.workspace.resolve_artifact_path(item)
            ),
        )
        request = VMExecutionRequest(
            dispatch_id=dispatch_id,
            session_id=session_id,
            command=command,
            host_workspace=str(host_workspace) if host_workspace is not None else None,
            timeout_seconds=(
                self.default_timeout_seconds if timeout_seconds is None else timeout_seconds
            ),
            artifact_paths=artifact_paths,
            idempotency_key=idempotency_key,
        )
        return await self._execute_request(request)

    async def execute_dispatch(
        self,
        dispatch: Any,
        *,
        command: str | None = None,
        timeout_seconds: float | None = None,
        artifact_paths: Iterable[str] = (),
    ) -> VMExecutionReceipt:
        """Execute a normalized ``PendingHostDispatch`` or equivalent mapping."""
        values = _object_mapping(dispatch)
        dispatch_id = _required_text(values, "dispatch_id")
        session_id = _required_text(values, "session_id")
        selected_command = (
            command or _optional_text(values, "command") or _optional_text(values, "prompt")
        )
        if selected_command is None:
            raise VMRuntimeError("host dispatch has no command or prompt")
        working_directory = values.get("working_directory")
        if working_directory is None or (
            isinstance(working_directory, str) and not working_directory.strip()
        ):
            host_workspace = None
        elif isinstance(working_directory, (str, Path)):
            host_workspace = str(self.workspace.resolve_dispatch_workspace(working_directory))
        else:
            raise VMRuntimeError("host dispatch working_directory must be a path string")
        return await self.execute_command(
            selected_command,
            dispatch_id=dispatch_id,
            session_id=session_id,
            host_workspace=host_workspace,
            timeout_seconds=timeout_seconds,
            artifact_paths=artifact_paths,
        )

    async def resume_dispatch(
        self,
        dispatch_id: str,
        *,
        session_id: str | None = None,
    ) -> VMExecutionReceipt:
        """Resume a persisted operation without replaying its original command."""
        if not isinstance(dispatch_id, str) or not dispatch_id.strip():
            raise VMRuntimeError("dispatch_id must be non-empty text")
        if not isinstance(session_id, str) or not session_id.strip():
            raise VMRuntimeError("session_id is required to resume a VM dispatch")
        receipt = self.receipt_store.find(dispatch_id, session_id)
        if receipt is None:
            raise VMRuntimeError(f"no persisted VM receipt for dispatch {dispatch_id}")
        if len(receipt.artifact_paths) > self.max_artifact_paths:
            raise VMRuntimeError("persisted VM receipt exceeds the configured artifact path limit")
        approved_host_workspace = self.workspace.map_vm_path(receipt.vm_workspace)
        persisted_request = VMExecutionRequest(
            dispatch_id=receipt.dispatch_id,
            session_id=receipt.session_id,
            command=receipt.command,
            host_workspace=str(approved_host_workspace),
            timeout_seconds=receipt.timeout_seconds,
            idempotency_key=receipt.idempotency_key,
            artifact_paths=receipt.artifact_paths,
        )
        request = self._prepare_request(persisted_request)
        async with self._locks.hold(request.correlation_key):
            current = self.receipt_store.get(request.correlation_key) or receipt
            self._validate_receipt_match(current, request)
            if current.is_terminal:
                return current
            async with self._admission.slot():
                return await self._resume_or_recover(current, request)

    def collect_artifacts(self, paths: Iterable[str]) -> tuple[VMArtifact, ...]:
        """Collect metadata only for files within the approved workspace."""
        artifacts: list[VMArtifact] = []
        seen_relative_paths: set[str] = set()
        total_bytes = 0
        for path in _bounded_paths(
            paths,
            self.max_artifact_paths,
            identity=lambda item: self.workspace.host_relative(
                self.workspace.resolve_artifact_path(item)
            ),
        ):
            if not isinstance(path, str) or not path.strip():
                raise VMPathError("artifact paths must be non-empty strings")
            host_path = self.workspace.resolve_artifact_path(path)
            relative = self.workspace.host_relative(host_path)
            if relative in seen_relative_paths:
                continue
            seen_relative_paths.add(relative)
            vm_path = self.workspace.map_host_path(host_path)
            if not host_path.exists():
                artifacts.append(VMArtifact(relative, vm_path, False))
                continue
            if not host_path.is_file():
                raise VMPathError(f"artifact path is not a regular file: {path}")
            try:
                size, digest = _hash_file(
                    host_path,
                    self.max_artifact_bytes - total_bytes,
                    workspace_root=self.workspace.host_root,
                    relative_path=Path(relative),
                )
            except OSError as exc:
                raise VMPathError(f"artifact path cannot be read: {path}") from exc
            total_bytes += size
            artifacts.append(VMArtifact(relative, vm_path, True, size, digest))
        return tuple(artifacts)

    async def _execute_request(self, request: VMExecutionRequest) -> VMExecutionReceipt:
        key = request.correlation_key
        async with self._locks.hold(key):
            transport_request = self._prepare_request(request)
            existing = self.receipt_store.get(key)
            if existing is not None:
                self._validate_receipt_match(existing, transport_request)
                if existing.is_terminal:
                    return existing
                async with self._admission.slot():
                    return await self._resume_or_recover(existing, transport_request)

            async with self._admission.slot():
                started = _now()
                running = VMExecutionReceipt(
                    dispatch_id=request.dispatch_id,
                    session_id=request.session_id,
                    idempotency_key=key,
                    status="running",
                    command=request.command,
                    host_workspace=transport_request.host_workspace
                    or str(self.workspace.host_root),
                    vm_workspace=transport_request.vm_workspace or str(self.workspace.vm_root),
                    timeout_seconds=request.timeout_seconds,
                    artifact_paths=request.artifact_paths,
                    started_at=started,
                )
                claim = getattr(self.receipt_store, "put_if_absent", None)
                existing_after_claim = (
                    claim(running) if callable(claim) else self._put_without_claim(running)
                )
                if existing_after_claim is not None:
                    self._validate_receipt_match(existing_after_claim, transport_request)
                    if existing_after_claim.is_terminal:
                        return existing_after_claim
                    return await self._resume_or_recover(existing_after_claim, transport_request)
                return await self._call_and_store(running, transport_request, resume=False)

    def _put_without_claim(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt | None:
        """Keep compatibility with third-party stores predating atomic claims."""
        self.receipt_store.put(receipt)
        return None

    @staticmethod
    def _validate_receipt_match(receipt: VMExecutionReceipt, request: VMExecutionRequest) -> None:
        """Reject accidental correlation-key reuse before touching the VM."""
        if (
            receipt.idempotency_key != request.correlation_key
            or receipt.dispatch_id != request.dispatch_id
            or receipt.session_id != request.session_id
            or receipt.command != request.command
            or receipt.vm_workspace != request.vm_workspace
            or receipt.timeout_seconds != request.timeout_seconds
            or receipt.artifact_paths != request.artifact_paths
        ):
            raise VMRuntimeError(
                "idempotency key already belongs to a different VM request; refusing replay"
            )

    async def _resume_or_recover(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
    ) -> VMExecutionReceipt:
        async with _RESUME_LOCKS.hold(request.correlation_key):
            durable_lock = getattr(self.receipt_store, "execution_lock", None)
            if callable(durable_lock):
                with durable_lock(request.correlation_key):
                    current = self.receipt_store.get(request.correlation_key) or receipt
                    self._validate_receipt_match(current, request)
                    if current.is_terminal:
                        return current
                    return await self._resume_or_recover_unlocked(current, request)
            return await self._resume_or_recover_unlocked(receipt, request)

    async def _resume_or_recover_unlocked(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
    ) -> VMExecutionReceipt:
        if receipt.execution_id is None:
            return self._store_recovery(
                receipt,
                "The VM accepted no resumable execution id; refusing to replay the command.",
            )
        resume = getattr(self.transport, "resume", None)
        if not callable(resume):
            return self._store_recovery(
                receipt,
                "The VM transport cannot resume the accepted execution id; refusing replay.",
            )
        return await self._call_and_store(receipt, request, resume=True)

    async def _call_and_store(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
        *,
        resume: bool,
    ) -> VMExecutionReceipt:
        try:
            operation = (
                self.transport.resume(request, receipt.execution_id or "")
                if resume
                else self.transport.execute(request)
            )
            raw = await asyncio.wait_for(operation, timeout=request.timeout_seconds)
        except VMTransportTimeout as exc:
            return await self._store_timeout(
                receipt,
                request,
                execution_id=exc.execution_id or receipt.execution_id,
                detail=str(exc),
            )
        except TimeoutError:
            return await self._store_timeout(
                receipt,
                request,
                execution_id=receipt.execution_id,
                detail="VM execution exceeded its timeout",
            )
        except VMTransportDisconnected as exc:
            updated = replace(
                receipt,
                status="disconnected",
                execution_id=exc.execution_id or receipt.execution_id,
                error=str(exc),
                recovery_required=True,
            )
            return self._store_receipt(updated)
        except asyncio.CancelledError:
            updated = replace(
                receipt,
                status="disconnected",
                error="VM execution task was cancelled before completion; refusing replay.",
                recovery_required=True,
            )
            self._store_receipt(updated)
            raise
        except ProcessLookupError as exc:
            updated = replace(
                receipt,
                status="disconnected",
                execution_id=getattr(exc, "execution_id", None) or receipt.execution_id,
                error=f"VM subprocess disappeared: {exc}; refusing replay.",
                recovery_required=True,
            )
            return self._store_receipt(updated)
        except (ConnectionError, BrokenPipeError, EOFError) as exc:
            updated = replace(
                receipt, status="disconnected", error=str(exc), recovery_required=True
            )
            return self._store_receipt(updated)
        except Exception as exc:  # transport errors are evidence in the receipt
            updated = replace(receipt, status="failed", error=str(exc), finished_at=_now())
            return self._store_receipt(updated)

        try:
            updated = await self._receipt_from_response(receipt, request, raw)
        except Exception as exc:  # malformed response evidence belongs in the receipt
            updated = replace(
                receipt,
                status="failed",
                error=f"invalid VM response: {exc}",
                recovery_required=False,
                finished_at=_now(),
            )
        return self._store_receipt(updated)

    async def _store_timeout(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
        *,
        execution_id: str | None,
        detail: str,
    ) -> VMExecutionReceipt:
        cleanup_error: str | None = None
        if execution_id is not None:
            cancel = getattr(self.transport, "cancel", None)
            if callable(cancel):
                try:
                    await asyncio.wait_for(
                        _await_if_needed(cancel(request, execution_id)),
                        timeout=1.0,
                    )
                except Exception as exc:  # cleanup evidence belongs in the receipt
                    cleanup_error = f"; VM cleanup failed: {exc}"
            else:
                cleanup_error = "; VM transport has no cancellation hook"
        updated = replace(
            receipt,
            status="timed_out",
            execution_id=execution_id,
            error=(
                f"{detail}{cleanup_error or ''}"
                if execution_id is not None
                else f"{detail}; remote execution identity is unknown; recovery required"
            ),
            recovery_required=True,
            finished_at=_now(),
        )
        return self._store_receipt(updated)

    def _prepare_request(self, request: VMExecutionRequest) -> VMExecutionRequest:
        host_workspace = request.host_workspace or str(self.workspace.host_root)
        resolved_workspace = self.workspace._resolve_host_path(host_workspace)
        vm_workspace = self.workspace.map_host_path(resolved_workspace)
        vm_artifact_paths = tuple(
            self.workspace.map_host_path(self.workspace.resolve_artifact_path(path))
            for path in request.artifact_paths
        )
        return replace(
            request,
            host_workspace=str(resolved_workspace),
            vm_workspace=vm_workspace,
            vm_artifact_paths=vm_artifact_paths,
        )

    async def _receipt_from_response(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
        raw: Any,
    ) -> VMExecutionReceipt:
        payload = _payload(raw)
        execution_id = _optional_text(payload, "execution_id") or receipt.execution_id
        status = _optional_text(payload, "status")
        response_error = _optional_text(payload, "error")
        exit_code = _response_exit_code(payload)
        if status is None:
            status = (
                "failed"
                if response_error is not None or (exit_code is not None and exit_code != 0)
                else "completed"
            )
        elif status == "error" or status == "completed" and response_error is not None:
            status = "failed"
        elif status == "completed" and exit_code not in (None, 0):
            response_error = response_error or (f"VM execution exited with code {exit_code}")
            status = "failed"
        elif status not in _REMOTE_RUNNING_STATUSES | _TERMINAL_STATUSES:
            response_error = response_error or f"unsupported VM execution status: {status!r}"
            status = "failed"
        if status in _REMOTE_RUNNING_STATUSES:
            status = "running"
        known_artifact_paths = tuple(artifact.vm_path for artifact in receipt.artifacts)
        artifact_paths = _artifact_paths(
            payload,
            (*request.artifact_paths, *known_artifact_paths),
            max_paths=self.max_artifact_paths,
            workspace=self.workspace,
        )
        artifacts = await asyncio.to_thread(self.collect_artifacts, artifact_paths)
        stdout, stdout_truncated = _truncate_text(
            _optional_text(payload, "stdout") or _optional_text(payload, "output") or "",
            self.max_output_chars,
        )
        raw_payload = dict(payload)
        if "stdout" in raw_payload:
            raw_payload["stdout"] = stdout
        if "output" in raw_payload:
            raw_payload["output"] = stdout
        stderr, stderr_truncated = _truncate_text(
            _optional_text(payload, "stderr") or "", self.max_output_chars, label="stderr"
        )
        if "stderr" in raw_payload:
            raw_payload["stderr"] = stderr
        bounded_raw = _bounded_json_value(raw_payload, _MAX_RAW_RECEIPT_CHARS)
        if not isinstance(bounded_raw, Mapping):
            bounded_raw = {"value": _RAW_PAYLOAD_TRUNCATION_MARKER}
        return replace(
            receipt,
            status=status,
            execution_id=execution_id,
            exit_code=exit_code,
            stdout=stdout,
            stdout_truncated=stdout_truncated,
            stderr=stderr,
            stderr_truncated=stderr_truncated,
            artifacts=artifacts,
            artifact_paths=request.artifact_paths,
            error=response_error,
            recovery_required=status in {"running", "disconnected", "accepted", "queued"},
            finished_at=None if status == "running" else _now(),
            raw=bounded_raw,
        )

    def _store_recovery(self, receipt: VMExecutionReceipt, error: str) -> VMExecutionReceipt:
        updated = replace(receipt, status="recovery_required", error=error, recovery_required=True)
        return self._store_receipt(updated)

    def _store_receipt(self, receipt: VMExecutionReceipt) -> VMExecutionReceipt:
        """Keep a terminal receipt from being regressed by a stale writer."""
        put_monotonic = getattr(self.receipt_store, "put_monotonic", None)
        if callable(put_monotonic):
            return put_monotonic(receipt)
        existing = self.receipt_store.get(receipt.idempotency_key)
        if existing is not None and existing.is_terminal:
            return existing
        self.receipt_store.put(receipt)
        return receipt


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _normalized_casefold(value: str) -> str:
    """Match case and canonical-equivalent spellings used by APFS."""
    return unicodedata.normalize("NFD", value).casefold()


def _fsync_directory(directory: Path) -> None:
    """Durably publish a receipt rename on POSIX filesystems."""
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        return
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(by_alias=True, mode="json", exclude_none=False)
        if isinstance(dumped, Mapping):
            return dumped
    return {}


def _receipt_text(value: Any, key: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"receipt {key} must be text")
    return value


def _receipt_optional_text(value: Any, key: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"receipt {key} must be text or null")
    return value.strip() or None


def _receipt_bool(value: Any, key: str, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"receipt {key} must be boolean")
    return value


def _receipt_int(value: Any, key: str, *, default: int, minimum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"receipt {key} must be an integer >= {minimum}")
    return value


def _receipt_optional_int(value: Any, key: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"receipt {key} must be an integer or null")
    return value


def _receipt_float(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"receipt {key} must be finite")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"receipt {key} must be positive and finite")
    return number


def _unwrap_result(value: Any) -> Any:
    """Unwrap Ouroboros's ``Result`` without importing the core type."""
    if hasattr(value, "is_err"):
        if bool(value.is_err):
            error = getattr(value, "error", "VM MCP tool call failed")
            raise VMTransportError(str(error))
        return value.value
    return value


def _normalize_vm_envelope(value: Any) -> Any:
    """Unwrap and decode before inspecting either payload or error flag."""
    value = _unwrap_result(value)
    if isinstance(value, (str, bytes, bytearray)):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VMTransportError("VM transport returned invalid JSON") from exc
        if not isinstance(decoded, Mapping):
            raise VMTransportError("VM JSON payload must be an object")
        value = decoded
    return value


def _payload(value: Any) -> dict[str, Any]:
    value = _normalize_vm_envelope(value)
    mapping = dict(_mapping(value))
    if not mapping:
        structured = getattr(value, "structured_content", None)
        if structured is None:
            structured = getattr(value, "structuredContent", None)
        mapping = {
            "content": getattr(value, "content", None),
            "structured_content": structured,
            "meta": getattr(value, "meta", None),
            "is_error": getattr(value, "is_error", getattr(value, "isError", False)),
        }
    structured = mapping.get("structuredContent", mapping.get("structured_content"))
    meta = mapping.get("meta")
    if structured is not None and not isinstance(structured, Mapping):
        raise VMTransportError("VM structured content must be an object")
    if meta is not None and not isinstance(meta, Mapping):
        raise VMTransportError("VM metadata must be an object")
    payload = {
        str(key): item
        for key, item in mapping.items()
        if key
        not in {"content", "isError", "is_error", "meta", "structuredContent", "structured_content"}
    }
    if isinstance(meta, Mapping):
        payload.update(meta)
    if isinstance(structured, Mapping):
        payload.update(structured)
    if not payload:
        content_texts = _text_content_items(mapping.get("content"))
        for text in content_texts:
            try:
                decoded = json.loads(text)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(decoded, Mapping):
                payload.update(decoded)
        if not payload and content_texts:
            payload["output"] = "\n".join(content_texts)
    if not payload:
        raise VMTransportError("VM transport returned an empty or malformed payload")
    if not any(
        key in payload
        for key in (
            "status",
            "exit_code",
            "execution_id",
            "stdout",
            "stderr",
            "output",
            "artifacts",
            "error",
        )
    ):
        raise VMTransportError("VM transport returned an unrecognized payload")
    return payload


def _text_content_items(content: Any) -> tuple[str, ...]:
    if not isinstance(content, Iterable) or isinstance(content, (str, bytes, Mapping)):
        return ()
    texts: list[str] = []
    for item in content:
        if isinstance(item, Mapping):
            item_type = item.get("type")
            item_text = item.get("text")
        else:
            item_type = getattr(item, "type", None)
            item_text = getattr(item, "text", None)
        if getattr(item_type, "value", item_type) == "text" and isinstance(item_text, str):
            texts.append(item_text)
    return tuple(texts)


def _is_error(raw: Any, payload: Mapping[str, Any]) -> bool:
    raw = _normalize_vm_envelope(raw)
    mapping = _mapping(raw)
    if mapping:
        return bool(
            mapping.get("isError", mapping.get("is_error", payload.get("error") is not None))
        )
    return bool(getattr(raw, "is_error", getattr(raw, "isError", payload.get("error") is not None)))


def _object_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    result: dict[str, Any] = {}
    for name in ("dispatch_id", "session_id", "working_directory", "prompt", "command"):
        if hasattr(value, name):
            result[name] = getattr(value, name)
    return result


def _required_text(values: Mapping[str, Any], key: str) -> str:
    value = values.get(key)
    if not isinstance(value, str) or not value.strip():
        raise VMRuntimeError(f"VM dispatch is missing {key}")
    return value.strip()


def _optional_text(values: Mapping[str, Any], key: str) -> str | None:
    if key not in values or values[key] is None:
        return None
    value = values[key]
    if not isinstance(value, str):
        raise VMTransportError(f"VM {key} must be text or null")
    return value.strip() or None


def _response_exit_code(values: Mapping[str, Any]) -> int | None:
    """Parse an exit code without turning malformed provider data into success."""
    if "exit_code" not in values or values["exit_code"] is None:
        return None
    value = values["exit_code"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise VMTransportError("VM exit_code must be an integer or null")
    return value


def _bounded_paths(
    paths: Iterable[str],
    limit: int,
    *,
    identity: Any = None,
) -> tuple[str, ...]:
    if isinstance(paths, (str, bytes)):
        raise VMRuntimeError("artifact_paths must be an iterable of text paths")
    try:
        iterator = iter(paths)
    except TypeError as exc:
        raise VMRuntimeError("artifact_paths must be an iterable of text paths") from exc
    bounded: list[str] = []
    seen: set[Any] = set()
    raw_limit = limit if identity is None else max(limit * 4, limit + 32)
    for index, path in enumerate(iterator):
        if index >= raw_limit:
            raise VMRuntimeError(f"artifact_paths cannot contain more than {limit} paths")
        path_identity = path if identity is None else identity(path)
        if path_identity in seen:
            continue
        if len(bounded) >= limit:
            raise VMRuntimeError(f"artifact_paths cannot contain more than {limit} paths")
        seen.add(path_identity)
        bounded.append(path)
    return tuple(bounded)


def _artifact_paths(
    payload: Mapping[str, Any],
    requested: Iterable[str],
    *,
    max_paths: int,
    workspace: VMWorkspaceMapper | None = None,
) -> tuple[str, ...]:
    paths: list[str] = []
    seen = set(paths)
    identity = (
        None
        if workspace is None
        else lambda item: workspace.host_relative(workspace.resolve_artifact_path(item))
    )
    seen_identities: set[Any] = set()
    for path in _bounded_paths(requested, max_paths, identity=identity):
        path_identity = path if identity is None else identity(path)
        seen_identities.add(path_identity)
        if path not in seen:
            paths.append(path)
            seen.add(path)
    if "artifacts" not in payload or payload["artifacts"] is None:
        return tuple(paths)
    remote = payload["artifacts"]
    if not isinstance(remote, Iterable) or isinstance(remote, (str, bytes, Mapping)):
        raise VMTransportError("VM artifacts must be a list of paths or path objects")
    raw_limit = max(max_paths * 4, max_paths + 32)
    for index, item in enumerate(remote):
        if index >= raw_limit:
            raise VMTransportError(f"VM artifacts cannot contain more than {max_paths} paths")
        if isinstance(item, str) and item.strip():
            path = item
        elif isinstance(item, Mapping) and isinstance(item.get("path"), str):
            if not item["path"].strip():
                raise VMTransportError("VM artifact path must be non-empty text")
            path = item["path"]
        else:
            raise VMTransportError("VM artifacts must contain path strings or path objects")
        path_identity = path if identity is None else identity(path)
        if path_identity in seen_identities:
            continue
        if len(paths) >= max_paths:
            raise VMTransportError(f"VM artifacts cannot contain more than {max_paths} paths")
        paths.append(path)
        seen.add(path)
        seen_identities.add(path_identity)
    return tuple(paths)


def _hash_file(
    path: Path,
    max_bytes: int,
    *,
    workspace_root: Path | None = None,
    relative_path: Path | None = None,
) -> tuple[int, str]:
    """Hash a file without reopening a parent symlink outside the workspace."""
    if workspace_root is not None and os.open in os.supports_dir_fd:
        return _hash_file_beneath(
            path,
            workspace_root,
            max_bytes,
            relative_path=relative_path,
        )
    try:
        resolved_path = path.resolve(strict=True)
        if workspace_root is not None:
            resolved_root = workspace_root.resolve(strict=True)
            resolved_path.relative_to(resolved_root)
        expected_stat = resolved_path.stat()
        if not stat.S_ISREG(expected_stat.st_mode):
            raise VMPathError(f"artifact path is not a regular file: {path}")
        if expected_stat.st_size > max_bytes:
            raise VMPathError(f"artifact exceeds the {max_bytes}-byte resource ceiling: {path}")
    except (OSError, ValueError) as exc:
        raise VMPathError(f"artifact path cannot be read: {path}") from exc
    digest = hashlib.sha256()
    size = 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(resolved_path, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        opened_stat = os.fstat(descriptor)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise VMPathError(f"artifact path is not a regular file: {path}")
        if (opened_stat.st_dev, opened_stat.st_ino) != (
            expected_stat.st_dev,
            expected_stat.st_ino,
        ):
            raise VMPathError(f"artifact path changed during access: {path}")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                size += len(chunk)
                if size > max_bytes:
                    raise VMPathError(
                        f"artifact exceeds the {max_bytes}-byte resource ceiling: {path}"
                    )
                digest.update(chunk)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return size, digest.hexdigest()


def _hash_file_beneath(
    path: Path,
    workspace_root: Path,
    max_bytes: int,
    *,
    relative_path: Path | None = None,
) -> tuple[int, str]:
    """Open every workspace component with ``O_NOFOLLOW`` where supported."""
    if relative_path is None:
        try:
            relative = path.relative_to(workspace_root)
        except ValueError as exc:
            raise VMPathError(f"artifact path escapes approved workspace: {path}") from exc
    else:
        relative = relative_path
    if relative.is_absolute() or ".." in relative.parts:
        raise VMPathError(f"artifact path escapes approved workspace: {path}")
    if not relative.parts:
        raise VMPathError(f"artifact path is not a regular file: {path}")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    root_fd = -1
    try:
        expected_root = os.stat(workspace_root, follow_symlinks=False)
        root_fd = os.open(workspace_root, os.O_RDONLY | directory | nofollow)
        actual_root = os.fstat(root_fd)
    except OSError as exc:
        if root_fd >= 0:
            os.close(root_fd)
        raise VMPathError(f"artifact workspace cannot be opened: {workspace_root}") from exc
    if (actual_root.st_dev, actual_root.st_ino) != (expected_root.st_dev, expected_root.st_ino):
        os.close(root_fd)
        raise VMPathError(f"artifact workspace changed during access: {workspace_root}")
    parent_fd = root_fd
    opened_parents: list[int] = []
    try:
        for component in relative.parts[:-1]:
            next_fd = os.open(
                component,
                os.O_RDONLY | directory | nofollow,
                dir_fd=parent_fd,
            )
            opened_parents.append(next_fd)
            parent_fd = next_fd
        file_fd = os.open(
            relative.parts[-1],
            os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
            dir_fd=parent_fd,
        )
        try:
            file_stat = os.fstat(file_fd)
            if not stat.S_ISREG(file_stat.st_mode):
                raise VMPathError(f"artifact path is not a regular file: {path}")
            if file_stat.st_size > max_bytes:
                raise VMPathError(f"artifact exceeds the {max_bytes}-byte resource ceiling: {path}")
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(file_fd, "rb") as handle:
                file_fd = -1
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > max_bytes:
                        raise VMPathError(
                            f"artifact exceeds the {max_bytes}-byte resource ceiling: {path}"
                        )
                    digest.update(chunk)
            return size, digest.hexdigest()
        finally:
            if file_fd >= 0:
                os.close(file_fd)
    finally:
        for parent in reversed(opened_parents):
            os.close(parent)
        os.close(root_fd)


def _truncate_text(value: str, limit: int, *, label: str = "stdout") -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    marker = f"\n...[{label} truncated]"
    if limit <= len(marker):
        return marker[:limit], True
    return value[: limit - len(marker)] + marker, True


def _json_value(value: Any) -> Any:
    return _bounded_json_value(value, _MAX_RAW_RECEIPT_CHARS)


def _bounded_json_value(
    value: Any,
    budget: int,
    depth: int = 0,
    _remaining_nodes: list[int] | None = None,
) -> Any:
    """Copy provider evidence while keeping durable receipt growth bounded."""
    if _remaining_nodes is None:
        _remaining_nodes = [_MAX_BOUNDED_JSON_NODES]
    if budget <= 0 or depth >= 8 or _remaining_nodes[0] <= 0:
        return _RAW_PAYLOAD_TRUNCATION_MARKER
    _remaining_nodes[0] -= 1
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        item_budget = max(1, budget // 64)
        for index, (key, item) in enumerate(value.items()):
            if index >= 64:
                result["_truncated_items"] = _RAW_PAYLOAD_TRUNCATION_MARKER
                break
            key_text = str(key)
            if len(key_text) > 256:
                key_text = key_text[:232] + _RAW_PAYLOAD_TRUNCATION_MARKER
            result[key_text] = _bounded_json_value(item, item_budget, depth + 1, _remaining_nodes)
        if _json_size(result) > budget:
            return _RAW_PAYLOAD_TRUNCATION_MARKER
        return result
    if isinstance(value, (list, tuple)):
        result = [
            _bounded_json_value(item, max(1, budget // 64), depth + 1, _remaining_nodes)
            for item in value[:64]
        ]
        if len(value) > 64:
            result.append(_RAW_PAYLOAD_TRUNCATION_MARKER)
        if _json_size(result) > budget:
            return _RAW_PAYLOAD_TRUNCATION_MARKER
        return result
    if isinstance(value, str):
        if len(value) <= budget and _json_size(value) <= budget:
            return value
        return _truncate_json_string(value, budget)
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > budget * 3:
        return _RAW_PAYLOAD_TRUNCATION_MARKER
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if _json_size(value) <= budget else _RAW_PAYLOAD_TRUNCATION_MARKER
    text = str(value)
    if _json_size(text) <= budget:
        return text
    return _truncate_json_string(text, budget)


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _truncate_json_string(value: str, budget: int) -> str:
    """Keep a JSON string within a UTF-8 byte budget without splitting code points."""
    marker = _RAW_PAYLOAD_TRUNCATION_MARKER
    if _json_size(marker) > budget:
        return ""
    low = 0
    high = min(len(value), budget)
    while low < high:
        midpoint = (low + high + 1) // 2
        if _json_size(value[:midpoint] + marker) <= budget:
            low = midpoint
        else:
            high = midpoint - 1
    return value[:low] + marker


__all__ = [
    "CommandVMTransport",
    "JsonVMReceiptStore",
    "MCPVMTransport",
    "MemoryVMReceiptStore",
    "ResumableVMTransport",
    "CancellableVMTransport",
    "VMArtifact",
    "VMBackpressureError",
    "VMCommandTransport",
    "VMExecutionReceipt",
    "VMExecutionRequest",
    "VMMCPTransport",
    "VMPersonalAgentRuntime",
    "VMPathError",
    "VMReceiptStore",
    "VMRuntimeError",
    "VMResourceSnapshot",
    "VMTransport",
    "VMTransportDisconnected",
    "VMTransportTimeout",
    "VMTransportError",
    "VMWorkspaceMapper",
]
