"""Explicit personal-agent host contract for Ouroboros.

This module is a deliberately small adapter at the edge of the system.  It
does not implement an agent loop, a provider client, or a platform-specific
callback API.  A personal-agent host supplies a callable MCP tool transport;
the adapter then translates one *explicit* invocation into Ouroboros's
existing ``start_auto``/job lifecycle and host-driven dispatch contract.

The Grok Build CLI runtime is intentionally not used here.  That runtime owns
a local ``grok`` subprocess.  This adapter instead assumes that the calling
host can reach the public Ouroboros MCP tools and, when the selected runtime is
``host``, can execute the worker described by ``pending_host_dispatches``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
from typing import Any, Protocol
from uuid import uuid4

from ouroboros.core.file_lock import file_lock
from ouroboros.integrations._keyed_locks import KeyedAsyncLockPool
from ouroboros.integrations.vm_agent_profile import (
    GROK_BOT_VM_PROFILE,
    GrokBotVMProfile,
)

HOST_ADAPTER_PROTOCOL = "ouroboros.personal-agent-host/v1"
GROK_BOT_HOST_NAME = "grok_bot"

START_AUTO_TOOL = "ouroboros_start_auto"
JOB_WAIT_TOOL = "ouroboros_job_wait"
JOB_RESULT_TOOL = "ouroboros_job_result"
CANCEL_JOB_TOOL = "ouroboros_cancel_job"
SUBMIT_FANOUT_TOOL = "ouroboros_submit_fanout_results"

REQUIRED_HOST_TOOLS: tuple[str, ...] = (
    START_AUTO_TOOL,
    JOB_WAIT_TOOL,
    JOB_RESULT_TOOL,
    SUBMIT_FANOUT_TOOL,
)

_HOST_RESPONSE_KEYS = frozenset(
    {
        "auto_session_id",
        "cursor",
        "evaluation",
        "failure",
        "fanout_id",
        "is_terminal",
        "job_id",
        "links",
        "pending_host_dispatches",
        "recovery",
        "result_available",
        "result_payload",
        "runtime_backend",
        "seed",
        "status",
        "verification",
    }
)

_DEFAULT_INVOCATION_PREFIXES: tuple[str, ...] = ("/ouroboros", "ooo auto")
_RESUME_WORDS = frozenset({"resume", "--resume"})
_HOST_TERMINAL_STATUSES = frozenset(
    {"completed", "complete", "failed", "cancelled", "canceled", "interrupted"}
)
_START_RESERVATION_WAIT_SECONDS = 5.0
_START_RESERVATION_POLL_SECONDS = 0.01
_MAX_HOST_RECEIPT_FILE_BYTES = 2 * 1024 * 1024


class HostToolTransport(Protocol):
    """Minimal public seam a host integration must provide.

    The returned value may be an Ouroboros ``MCPToolResult``, an MCP SDK
    result, or a JSON-like wire mapping.  Normalization happens at this
    boundary so host adapters do not depend on a particular MCP SDK version.
    """

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Call one public Ouroboros MCP tool."""


class HostAdapterError(RuntimeError):
    """A host invocation or Ouroboros lifecycle response failed closed."""

    def __init__(
        self,
        message: str,
        *,
        tool_name: str | None = None,
        response: HostToolResponse | None = None,
    ) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.response = response


class HostSubmissionError(HostAdapterError):
    """A host dispatch result was rejected or became stale."""


@dataclass(frozen=True, slots=True)
class HostToolResponse:
    """SDK-neutral snapshot of one MCP tool response."""

    tool_name: str
    is_error: bool = False
    text: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)
    structured_content: Any = None
    raw: Any = field(default=None, repr=False, compare=False)

    @property
    def payload(self) -> dict[str, Any]:
        """Return the machine-readable response payload.

        MCP ``meta`` is the compatibility surface used by Ouroboros's older
        clients; ``structuredContent`` is authoritative when both carry the
        same key.  Keeping both in the merge preserves the current server
        contract while allowing newer hosts to use structured content.
        """
        payload = dict(self.meta)
        if isinstance(self.structured_content, Mapping):
            payload.update(self.structured_content)
        elif self.structured_content is not None:
            payload.setdefault("structured_content", self.structured_content)
        return payload


@dataclass(frozen=True, slots=True)
class HostInvocation:
    """A parsed, explicitly authorized host request."""

    request_id: str
    host_session_id: str | None
    raw_message: str
    command_prefix: str
    goal: str | None = None
    resume_auto_session_id: str | None = None
    explicit: bool = True

    @property
    def is_resume(self) -> bool:
        """Whether this invocation resumes a persisted auto session."""
        return self.resume_auto_session_id is not None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe request record suitable for host logs."""
        return {
            "request_id": self.request_id,
            "host_session_id": self.host_session_id,
            "raw_message": self.raw_message,
            "command_prefix": self.command_prefix,
            "goal": self.goal,
            "resume_auto_session_id": self.resume_auto_session_id,
            "explicit": self.explicit,
        }


@dataclass(frozen=True, slots=True)
class PendingHostDispatch:
    """A single actionable worker request emitted by ``job_wait``."""

    dispatch_id: str
    fanout_id: str
    session_id: str
    result_correlation_key: str
    submit_tool: str
    prompt: str
    working_directory: str | None
    actionable: bool
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Return the exact host work handoff plus normalized convenience fields."""
        return {
            "dispatch_id": self.dispatch_id,
            "fanout_id": self.fanout_id,
            "session_id": self.session_id,
            "result_correlation_key": self.result_correlation_key,
            "submit_tool": self.submit_tool,
            "prompt": self.prompt,
            "working_directory": self.working_directory,
            "actionable": self.actionable,
            "raw": _json_copy(self.raw),
        }


@dataclass(frozen=True, slots=True)
class HostCapabilityNegotiation:
    """Result of checking whether a host can consume this adapter contract."""

    protocol: str
    checked: bool
    supported: bool
    required_tools: tuple[str, ...]
    missing_tools: tuple[str, ...]
    explicit_invocation_only: bool = True
    runtime_backend: str = "host"
    resume_supported: bool = True
    host_dispatch_supported: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return a wire-safe negotiation result."""
        return {
            "protocol": self.protocol,
            "checked": self.checked,
            "supported": self.supported,
            "required_tools": list(self.required_tools),
            "missing_tools": list(self.missing_tools),
            "explicit_invocation_only": self.explicit_invocation_only,
            "runtime_backend": self.runtime_backend,
            "resume_supported": self.resume_supported,
            "host_dispatch_supported": self.host_dispatch_supported,
        }


@dataclass(frozen=True, slots=True)
class HostExecutionReceipt:
    """Correlated lifecycle state returned to a personal-agent host.

    The evidence fields are intentionally additive views over the raw MCP
    payload.  Unknown fields are retained in ``state`` so a newer Ouroboros
    server can add evaluation or verification evidence without breaking an
    older host adapter.
    """

    host_name: str
    invocation: HostInvocation
    auto_session_id: str
    job_id: str
    status: str
    start_key: str = ""
    cursor: int = 0
    is_terminal: bool = False
    result_available: bool = False
    links: Mapping[str, Any] = field(default_factory=dict)
    pending_host_dispatches: tuple[PendingHostDispatch, ...] = ()
    seed: Mapping[str, Any] = field(default_factory=dict)
    execution: Mapping[str, Any] = field(default_factory=dict)
    evaluation: Mapping[str, Any] = field(default_factory=dict)
    verification: Mapping[str, Any] = field(default_factory=dict)
    failure: Mapping[str, Any] = field(default_factory=dict)
    recovery: Mapping[str, Any] = field(default_factory=dict)
    state: Mapping[str, Any] = field(default_factory=dict)
    last_submission: Mapping[str, Any] = field(default_factory=dict)
    start_response: HostToolResponse | None = field(default=None, repr=False, compare=False)
    last_response: HostToolResponse | None = field(default=None, repr=False, compare=False)
    result_response: HostToolResponse | None = field(default=None, repr=False, compare=False)

    @property
    def resume_arguments(self) -> dict[str, str]:
        """Return the exact arguments needed to resume this auto session."""
        return {"resume": self.auto_session_id}

    def to_dict(self) -> dict[str, Any]:
        """Return a complete host-facing, JSON-safe receipt."""
        return {
            "protocol": HOST_ADAPTER_PROTOCOL,
            "host": self.host_name,
            "request": self.invocation.to_dict(),
            "auto_session_id": self.auto_session_id,
            "job_id": self.job_id,
            "status": self.status,
            "start_key": self.start_key,
            "cursor": self.cursor,
            "is_terminal": self.is_terminal,
            "result_available": self.result_available,
            "links": _json_copy(self.links),
            "pending_host_dispatches": [
                dispatch.to_dict() for dispatch in self.pending_host_dispatches
            ],
            "seed": _json_copy(self.seed),
            "execution": _json_copy(self.execution),
            "evaluation": _json_copy(self.evaluation),
            "verification": _json_copy(self.verification),
            "failure": _json_copy(self.failure),
            "recovery": _json_copy(self.recovery),
            "state": _json_copy(self.state),
            "last_submission": _json_copy(self.last_submission),
            "resume": {
                "tool": START_AUTO_TOOL,
                "arguments": self.resume_arguments,
            },
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> HostExecutionReceipt:
        """Restore durable lifecycle state without live MCP response objects."""
        return _host_receipt_from_dict(cls, value)


@dataclass(frozen=True, slots=True)
class HostStartReservation:
    """Durable ownership of a start key before the external start call."""

    key: str
    arguments: Mapping[str, Any]
    created_at: str


class HostReceiptStore(Protocol):
    """Persistence seam for explicit host starts across adapter restarts."""

    def get(self, key: str) -> HostExecutionReceipt | None:
        """Read one receipt."""

    def put(self, key: str, receipt: HostExecutionReceipt) -> None:
        """Persist one receipt."""

    def put_if_absent(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt | None:
        """Atomically persist a first receipt for a key."""

    def reserve_start(
        self, key: str, arguments: Mapping[str, Any]
    ) -> tuple[bool, HostStartReservation | HostExecutionReceipt]:
        """Reserve a start key before its external side effect."""

    def finalize_start(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        """Publish the receipt for a previously reserved start key."""

    def abort_start(self, key: str) -> None:
        """Release a reservation when the host explicitly rejected the start."""

    def put_merged(
        self,
        key: str,
        incoming: HostExecutionReceipt,
        acknowledged_dispatch_id: str | None = None,
    ) -> HostExecutionReceipt:
        """Merge and persist one lifecycle update atomically."""

    def claim_submission(
        self, key: str, receipt: HostExecutionReceipt, dispatch: PendingHostDispatch
    ) -> tuple[HostExecutionReceipt, bool]:
        """Claim one host dispatch exactly once across adapter processes."""


class MemoryHostReceiptStore:
    """Small in-memory store for hosts that do not need process restart recovery."""

    def __init__(self) -> None:
        self._receipts: dict[str, HostExecutionReceipt | HostStartReservation] = {}

    def get(self, key: str) -> HostExecutionReceipt | None:
        value = self._receipts.get(key)
        return value if isinstance(value, HostExecutionReceipt) else None

    def put(self, key: str, receipt: HostExecutionReceipt) -> None:
        self._receipts[key] = receipt

    def put_merged(
        self,
        key: str,
        incoming: HostExecutionReceipt,
        acknowledged_dispatch_id: str | None = None,
    ) -> HostExecutionReceipt:
        persisted = self.get(key)
        receipt = _receipt_after_persist(persisted, incoming, acknowledged_dispatch_id)
        self._receipts[key] = receipt
        return receipt

    def claim_submission(
        self, key: str, receipt: HostExecutionReceipt, dispatch: PendingHostDispatch
    ) -> tuple[HostExecutionReceipt, bool]:
        persisted = self.get(key)
        current = _receipt_after_persist(persisted, receipt)
        if _submission_is_in_flight(current.last_submission, dispatch.dispatch_id):
            return current, False
        claimed = replace(current, last_submission=_submission_intent(dispatch))
        self._receipts[key] = claimed
        return claimed, True

    def put_if_absent(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt | None:
        existing = self._receipts.get(key)
        if existing is not None:
            return existing if isinstance(existing, HostExecutionReceipt) else None
        self._receipts[key] = receipt
        return None

    def reserve_start(
        self, key: str, arguments: Mapping[str, Any]
    ) -> tuple[bool, HostStartReservation | HostExecutionReceipt]:
        existing = self._receipts.get(key)
        if existing is not None:
            return False, existing
        reservation = HostStartReservation(key, dict(arguments), _now())
        self._receipts[key] = reservation
        return True, reservation

    def finalize_start(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        existing = self._receipts.get(key)
        if isinstance(existing, HostExecutionReceipt):
            return existing
        self._receipts[key] = receipt
        return receipt

    def abort_start(self, key: str) -> None:
        if isinstance(self._receipts.get(key), HostStartReservation):
            del self._receipts[key]


class JsonHostReceiptStore:
    """Atomic JSON store for host receipts that must survive process restarts."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).expanduser().absolute()
        self.directory.mkdir(parents=True, exist_ok=True)
        directory_stat = self.directory.lstat()
        if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
            raise HostAdapterError("host receipt directory must be a real directory")

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def get(self, key: str) -> HostExecutionReceipt | None:
        record = self._read_record(key)
        if isinstance(record, HostExecutionReceipt) and record.start_key != key:
            raise HostAdapterError("host receipt key does not match its filename")
        return record if isinstance(record, HostExecutionReceipt) else None

    def put(self, key: str, receipt: HostExecutionReceipt) -> None:
        receipt = _bind_host_receipt_key(key, receipt)
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            self._put_unlocked(path, receipt)

    def _put_unlocked(self, path: Path, receipt: HostExecutionReceipt) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".host-receipt-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                serialized = _bounded_host_json(receipt.to_dict())
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            _fsync_directory(self.directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def put_merged(
        self,
        key: str,
        incoming: HostExecutionReceipt,
        acknowledged_dispatch_id: str | None = None,
    ) -> HostExecutionReceipt:
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            persisted = self.get(key)
            receipt = _receipt_after_persist(
                persisted,
                _bind_host_receipt_key(key, incoming),
                acknowledged_dispatch_id,
            )
            self._put_unlocked(path, receipt)
            return receipt

    def claim_submission(
        self, key: str, receipt: HostExecutionReceipt, dispatch: PendingHostDispatch
    ) -> tuple[HostExecutionReceipt, bool]:
        receipt = _bind_host_receipt_key(key, receipt)
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            persisted = self.get(key)
            current = _receipt_after_persist(persisted, receipt)
            if _submission_is_in_flight(current.last_submission, dispatch.dispatch_id):
                return current, False
            claimed = replace(current, last_submission=_submission_intent(dispatch))
            self._put_unlocked(path, claimed)
            return claimed, True

    def put_if_absent(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt | None:
        receipt = _bind_host_receipt_key(key, receipt)
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            if path.exists():
                return self.get(key)
            self._put_unlocked(path, receipt)
            return None

    def reserve_start(
        self, key: str, arguments: Mapping[str, Any]
    ) -> tuple[bool, HostStartReservation | HostExecutionReceipt]:
        """Atomically reserve a key before the start tool can create a job."""
        path = self._path(key)
        reservation = HostStartReservation(key, dict(arguments), _now())
        fd, temporary = tempfile.mkstemp(
            prefix=".host-reservation-", suffix=".tmp", dir=self.directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(
                    _bounded_host_json(
                        {
                            "kind": "start_reservation",
                            "key": reservation.key,
                            "arguments": _json_copy(reservation.arguments),
                            "created_at": reservation.created_at,
                        }
                    )
                )
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
                _fsync_directory(self.directory)
            except FileExistsError:
                existing = self._read_record(key)
                if existing is None:
                    raise HostAdapterError(f"host start record disappeared for {key!r}")
                return False, existing
            return True, reservation
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def finalize_start(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        """Replace the reservation with the first durable start receipt."""
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            existing = self._read_record(key)
            if isinstance(existing, HostExecutionReceipt):
                return existing
            if not isinstance(existing, HostStartReservation):
                raise HostAdapterError(f"host start reservation disappeared for {key!r}")
            receipt = _bind_host_receipt_key(key, receipt)
            self._put_unlocked(path, receipt)
            return receipt

    def abort_start(self, key: str) -> None:
        path = self._path(key)
        with file_lock(path, stable_parent_authority=True):
            try:
                if isinstance(self._read_record(key), HostStartReservation):
                    path.unlink()
            except FileNotFoundError:
                return

    def _read_record(self, key: str) -> HostExecutionReceipt | HostStartReservation | None:
        path = self._path(key)
        try:
            raw = self._read_json(path)
        except FileNotFoundError:
            return None
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HostAdapterError(f"corrupt host receipt for {key!r}") from exc
        if not isinstance(raw, Mapping):
            raise HostAdapterError(f"corrupt host receipt for {key!r}")
        if raw.get("kind") == "start_reservation":
            arguments = raw.get("arguments")
            if not isinstance(arguments, Mapping):
                raise HostAdapterError(f"corrupt host start reservation for {key!r}")
            created_at = raw.get("created_at")
            if not isinstance(created_at, str) or not created_at:
                raise HostAdapterError(f"corrupt host start reservation for {key!r}")
            stored_key = raw.get("key")
            if stored_key != key:
                raise HostAdapterError(f"host start reservation key mismatch for {key!r}")
            return HostStartReservation(key, dict(arguments), created_at)
        return HostExecutionReceipt.from_dict(raw)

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
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_size > _MAX_HOST_RECEIPT_FILE_BYTES
            ):
                raise OSError("host receipt file exceeds the resource ceiling")
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = -1
                data = handle.read(_MAX_HOST_RECEIPT_FILE_BYTES + 1)
            if len(data) > _MAX_HOST_RECEIPT_FILE_BYTES:
                raise OSError("host receipt file exceeds the resource ceiling")
            if parent_fd >= 0:
                current_parent = os.stat(path.parent, follow_symlinks=False)
                if (expected_parent.st_dev, expected_parent.st_ino) != (
                    current_parent.st_dev,
                    current_parent.st_ino,
                ):
                    raise OSError("host receipt directory changed during read")
            return json.loads(data.decode("utf-8"))
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if parent_fd >= 0:
                os.close(parent_fd)


@dataclass(slots=True)
class MCPToolTransport:
    """Adapt an MCP server/client object or callable to ``HostToolTransport``."""

    target: Any

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Call ``target.call_tool`` without importing an optional MCP SDK."""
        caller = getattr(self.target, "call_tool", self.target)
        if not callable(caller):
            raise TypeError("MCPToolTransport target must expose callable call_tool")
        return await caller(name, arguments)


def _json_copy(value: Any) -> Any:
    """Detach a JSON-like value without requiring every host to use a model class."""
    if isinstance(value, Mapping):
        return {str(key): _json_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_copy(item) for item in value]
    return value


def _bind_host_receipt_key(key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
    """Keep a host receipt's durable key aligned with its filename."""
    if receipt.start_key and receipt.start_key != key:
        raise HostAdapterError("host receipt key does not match its filename")
    return receipt if receipt.start_key == key else replace(receipt, start_key=key)


def _bounded_host_json(value: Any) -> str:
    """Serialize one host record without creating an unreadable receipt."""
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(serialized.encode("utf-8")) > _MAX_HOST_RECEIPT_FILE_BYTES:
        raise HostAdapterError("host receipt exceeds the resource ceiling")
    return serialized


def _fsync_directory(directory: Path) -> None:
    """Durably publish a host receipt rename on POSIX filesystems."""
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        return
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _model_mapping(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump(by_alias=True, mode="json", exclude_none=False)
        except TypeError:
            dumped = model_dump()
        return dict(dumped) if isinstance(dumped, Mapping) else None
    return None


def _unwrap_result(value: Any) -> Any:
    """Unwrap Ouroboros's ``Result`` without importing the core type."""
    if hasattr(value, "is_err"):
        if bool(value.is_err):
            error = getattr(value, "error", "MCP tool call failed")
            raise HostAdapterError(str(error))
        return value.value
    return value


def normalize_tool_response(tool_name: str, value: Any) -> HostToolResponse:
    """Normalize common MCP SDK, Ouroboros, and wire response shapes."""
    value = _unwrap_result(value)
    if isinstance(value, HostToolResponse):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HostAdapterError(
                "MCP response contained invalid JSON", tool_name=tool_name
            ) from exc
        if not isinstance(value, Mapping):
            raise HostAdapterError(
                "MCP JSON response must be an object",
                tool_name=tool_name,
            )

    # Avoid importing the optional MCP package; the internal result exposes
    # the same attributes as the SDK mapping boundary.
    meta = _model_mapping(getattr(value, "meta", None)) or {}
    structured = getattr(value, "structured_content", None)
    if structured is None:
        structured = getattr(value, "structuredContent", None)
    is_error = _wire_bool(
        getattr(value, "is_error", getattr(value, "isError", False)),
        key="is_error",
        tool_name=tool_name,
    )
    content = getattr(value, "content", None)
    raw_mapping = _model_mapping(value)
    if raw_mapping is not None:
        meta = _model_mapping(raw_mapping.get("meta")) or meta
        if structured is None:
            structured = raw_mapping.get("structuredContent", raw_mapping.get("structured_content"))
        is_error = _wire_bool(
            raw_mapping.get("isError", raw_mapping.get("is_error", is_error)),
            key="is_error",
            tool_name=tool_name,
        )
        content = raw_mapping.get("content", content)
        envelope_keys = {
            "content",
            "isError",
            "is_error",
            "meta",
            "structuredContent",
            "structured_content",
        }
        direct_payload = {
            key: item for key, item in raw_mapping.items() if key not in envelope_keys
        }
        if not meta and structured is None and content is None and direct_payload:
            # A tiny fake or a host-side shim may return the structured payload
            # directly.  Accept that shape at the edge, while all production
            # MCP calls still use the standard envelope.
            structured = direct_payload

    if structured is not None and not isinstance(structured, Mapping):
        raise HostAdapterError(
            "MCP structured content must be an object",
            tool_name=tool_name,
        )

    text = _content_text(content)
    if not text and isinstance(value, str):
        text = value
    if not meta and structured is None and text.strip():
        try:
            content_payload = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            content_payload = None
        if isinstance(content_payload, Mapping):
            structured = dict(content_payload)
    payload_keys = set(meta)
    if isinstance(structured, Mapping):
        payload_keys.update(structured)
    if not is_error and not payload_keys.intersection(_HOST_RESPONSE_KEYS):
        raise HostAdapterError(
            "MCP response did not contain a recognized Ouroboros payload",
            tool_name=tool_name,
        )
    return HostToolResponse(
        tool_name=tool_name,
        is_error=is_error,
        text=text,
        meta=meta,
        structured_content=structured,
        raw=value,
    )


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes, bytearray)):
        return ""
    values: list[str] = []
    for item in content:
        mapping = _model_mapping(item)
        if mapping is None:
            continue
        text = mapping.get("text")
        if isinstance(text, str) and text:
            values.append(text)
    return "\n".join(values)


def _new_request_id() -> str:
    return f"hostreq_{uuid4().hex}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _start_key(
    invocation: HostInvocation,
    cwd: str | None,
    *,
    host_name: str = "",
) -> str:
    action = (
        f"resume:{invocation.resume_auto_session_id}"
        if invocation.is_resume
        else f"goal:{invocation.goal}"
    )
    return json.dumps(
        [
            host_name,
            invocation.host_session_id,
            invocation.command_prefix.casefold(),
            action,
            cwd or "",
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _normalized_session_id(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HostAdapterError("host_session_id must be a string")
    normalized = value.strip()
    return normalized or None


def parse_explicit_invocation(
    message: str,
    *,
    host_session_id: str | None = None,
    prefixes: Iterable[str] = _DEFAULT_INVOCATION_PREFIXES,
    request_id: str | None = None,
) -> HostInvocation | None:
    """Parse a command only when it starts with an exact supported prefix.

    Ordinary messages return ``None`` and are never sent to an Ouroboros
    tool.  Supported forms are ``/ouroboros <goal>`` and ``ooo auto <goal>``;
    resume forms are ``/ouroboros resume <auto_session_id>`` and
    ``ooo auto --resume <auto_session_id>``.  Prefix matching is
    case-insensitive, while the goal is preserved verbatim.
    """
    if not isinstance(message, str):
        raise HostAdapterError("host message must be a string")
    stripped = message.strip()
    if not stripped:
        return None

    normalized_prefixes = tuple(
        prefix.strip() for prefix in prefixes if isinstance(prefix, str) and prefix.strip()
    )
    for prefix in sorted(normalized_prefixes, key=len, reverse=True):
        prefix_folded = prefix.casefold()
        stripped_folded = stripped.casefold()
        if (
            stripped_folded != prefix_folded
            and not stripped_folded.startswith(f"{prefix_folded} ")
            and not (
                len(stripped) > len(prefix)
                and stripped_folded.startswith(prefix_folded)
                and stripped[len(prefix)].isspace()
            )
        ):
            continue

        remainder = stripped[len(prefix) :].strip()
        if not remainder:
            raise HostAdapterError(f"{prefix} requires a goal or an auto session id to resume")
        resume_id = _parse_resume_id(remainder)
        if resume_id is not None:
            return HostInvocation(
                request_id=request_id or _new_request_id(),
                host_session_id=_normalized_session_id(host_session_id),
                raw_message=message,
                command_prefix=prefix,
                resume_auto_session_id=resume_id,
            )
        return HostInvocation(
            request_id=request_id or _new_request_id(),
            host_session_id=_normalized_session_id(host_session_id),
            raw_message=message,
            command_prefix=prefix,
            goal=remainder,
        )
    return None


def _parse_resume_id(remainder: str) -> str | None:
    try:
        tokens = shlex.split(remainder)
    except ValueError as exc:
        raise HostAdapterError(f"invalid explicit Ouroboros invocation: {exc}") from exc
    if not tokens:
        return None
    first = tokens[0].casefold()
    if first not in _RESUME_WORDS and not first.startswith("--resume="):
        return None
    if first.startswith("--resume="):
        if len(tokens) != 1:
            raise HostAdapterError("resume accepts exactly one auto_session_id")
        candidate = tokens[0].split("=", 1)[1].strip()
    else:
        if len(tokens) != 2:
            raise HostAdapterError("resume accepts exactly one auto_session_id")
        candidate = tokens[1].strip()
    if not candidate:
        raise HostAdapterError("resume requires a non-empty auto_session_id")
    return candidate


class PersonalAgentHostAdapter:
    """Translate explicit personal-agent requests into existing MCP calls."""

    def __init__(
        self,
        transport: HostToolTransport | Callable[[str, dict[str, Any]], Awaitable[Any]],
        *,
        host_name: str = "personal_agent",
        invocation_prefixes: Iterable[str] = _DEFAULT_INVOCATION_PREFIXES,
        expected_runtime_backend: str | None = "host",
        receipt_store: HostReceiptStore | None = None,
    ) -> None:
        self.transport = transport
        self.host_name = host_name
        self.invocation_prefixes = tuple(invocation_prefixes)
        self.expected_runtime_backend = expected_runtime_backend
        self.receipt_store = receipt_store or MemoryHostReceiptStore()
        self._start_locks = KeyedAsyncLockPool()
        self._start_receipts: dict[str, HostExecutionReceipt] = {}

    @property
    def required_tools(self) -> tuple[str, ...]:
        """Return the minimum public MCP surface for this adapter."""
        return REQUIRED_HOST_TOOLS

    def negotiate(
        self,
        advertised_tools: Iterable[str] | None,
    ) -> HostCapabilityNegotiation:
        """Check a host's negotiated tool list without making a tool call."""
        if advertised_tools is None:
            return HostCapabilityNegotiation(
                protocol=HOST_ADAPTER_PROTOCOL,
                checked=False,
                supported=False,
                required_tools=REQUIRED_HOST_TOOLS,
                missing_tools=(),
            )
        available = {str(name) for name in advertised_tools}
        missing = tuple(name for name in REQUIRED_HOST_TOOLS if name not in available)
        return HostCapabilityNegotiation(
            protocol=HOST_ADAPTER_PROTOCOL,
            checked=True,
            supported=not missing,
            required_tools=REQUIRED_HOST_TOOLS,
            missing_tools=missing,
        )

    def parse(self, message: str, *, host_session_id: str | None = None) -> HostInvocation | None:
        """Parse a host message without invoking Ouroboros."""
        return parse_explicit_invocation(
            message,
            host_session_id=host_session_id,
            prefixes=self.invocation_prefixes,
        )

    async def start(
        self,
        message: str,
        *,
        host_session_id: str | None = None,
        cwd: str | None = None,
    ) -> HostExecutionReceipt | None:
        """Start a request, returning ``None`` for ordinary host messages."""
        invocation = self.parse(message, host_session_id=host_session_id)
        if invocation is None:
            return None
        arguments: dict[str, Any]
        if invocation.is_resume:
            arguments = {"resume": invocation.resume_auto_session_id}
        else:
            arguments = {"goal": invocation.goal}
        normalized_cwd: str | None = None
        if cwd is not None:
            if not isinstance(cwd, str):
                raise HostAdapterError("cwd must be a string")
            normalized_cwd = cwd.strip()
            if not normalized_cwd:
                raise HostAdapterError("cwd must not be empty")
            arguments["cwd"] = normalized_cwd

        key = _start_key(invocation, normalized_cwd, host_name=self.host_name)
        async with self._start_locks.hold(key):
            cached = self._start_receipts.get(key)
            if cached is not None:
                return cached
            persisted = self.receipt_store.get(key)
            if persisted is None:
                legacy_key = _start_key(invocation, normalized_cwd)
                if legacy_key != key:
                    legacy = self.receipt_store.get(legacy_key)
                    if legacy is not None and legacy.host_name == self.host_name:
                        migrated = replace(legacy, start_key=key)
                        self.receipt_store.put(key, migrated)
                        persisted = migrated
            if persisted is not None:
                self._start_receipts[key] = persisted
                return persisted

            reserve = getattr(self.receipt_store, "reserve_start", None)
            finalize = getattr(self.receipt_store, "finalize_start", None)
            if callable(reserve) and callable(finalize):
                owner, state = reserve(key, arguments)
                if not owner:
                    if isinstance(state, HostExecutionReceipt):
                        self._start_receipts[key] = state
                        return state
                    persisted = await self._wait_for_start_receipt(key, state)
                    self._start_receipts[key] = persisted
                    return persisted
                try:
                    response = await self._call(START_AUTO_TOOL, arguments)
                except HostAdapterError as exc:
                    # A failed start call cannot be finalized into a durable
                    # receipt.  Release the reservation even when the
                    # transport produced no response, so a retry is not
                    # stranded behind an incomplete start.
                    abort = getattr(self.receipt_store, "abort_start", None)
                    if callable(abort):
                        abort(key)
                    raise
                payload = response.payload
                runtime_backend = payload.get("runtime_backend")
                if (
                    self.expected_runtime_backend is not None
                    and runtime_backend != self.expected_runtime_backend
                ):
                    abort = getattr(self.receipt_store, "abort_start", None)
                    if callable(abort):
                        abort(key)
                    raise HostAdapterError(
                        "Ouroboros start_auto did not negotiate the expected host runtime "
                        f"(expected={self.expected_runtime_backend!r}, received={runtime_backend!r})",
                        tool_name=START_AUTO_TOOL,
                        response=response,
                    )
                try:
                    auto_session_id = _required_text(payload, "auto_session_id", START_AUTO_TOOL)
                    job_id = _required_text(payload, "job_id", START_AUTO_TOOL)
                    receipt = _receipt_from_payload(
                        host_name=self.host_name,
                        invocation=invocation,
                        auto_session_id=auto_session_id,
                        job_id=job_id,
                        payload=payload,
                        response=response,
                        start_response=response,
                        start_key=key,
                    )
                except Exception as exc:
                    receipt = _start_recovery_receipt(
                        host_name=self.host_name,
                        invocation=invocation,
                        key=key,
                        payload=payload,
                        response=response,
                        error=exc,
                    )
                try:
                    finalized = finalize(key, receipt)
                except Exception as exc:
                    # A malformed or oversized successful response must still
                    # leave a durable outcome.  Retry finalization with a
                    # bounded recovery receipt so a serialization failure
                    # cannot strand the reservation or permit a duplicate.
                    recovery = _start_recovery_receipt(
                        host_name=self.host_name,
                        invocation=invocation,
                        key=key,
                        payload={},
                        response=response,
                        error=exc,
                    )
                    finalized = finalize(key, recovery)
                self._start_receipts[key] = finalized
                if finalized.status == "recovery_required":
                    raise HostAdapterError(
                        str(finalized.failure.get("message", "start_auto response is invalid")),
                        tool_name=START_AUTO_TOOL,
                        response=response,
                    )
                return finalized

            response = await self._call(START_AUTO_TOOL, arguments)
            payload = response.payload
            runtime_backend = payload.get("runtime_backend")
            if (
                self.expected_runtime_backend is not None
                and runtime_backend != self.expected_runtime_backend
            ):
                raise HostAdapterError(
                    "Ouroboros start_auto did not negotiate the expected host runtime "
                    f"(expected={self.expected_runtime_backend!r}, received={runtime_backend!r})",
                    tool_name=START_AUTO_TOOL,
                    response=response,
                )
            auto_session_id = _required_text(payload, "auto_session_id", START_AUTO_TOOL)
            job_id = _required_text(payload, "job_id", START_AUTO_TOOL)
            receipt = _receipt_from_payload(
                host_name=self.host_name,
                invocation=invocation,
                auto_session_id=auto_session_id,
                job_id=job_id,
                payload=payload,
                response=response,
                start_response=response,
                start_key=key,
            )
            cached = self._claim_receipt(key, receipt)
            self._start_receipts[key] = cached
            return cached

    async def _wait_for_start_receipt(
        self, key: str, reservation: HostStartReservation
    ) -> HostExecutionReceipt:
        """Wait for another adapter to publish a reserved start receipt."""
        deadline = asyncio.get_running_loop().time() + _START_RESERVATION_WAIT_SECONDS
        while True:
            receipt = self.receipt_store.get(key)
            if receipt is not None:
                return receipt
            if asyncio.get_running_loop().time() >= deadline:
                raise HostAdapterError(
                    "host start reservation remains unresolved; refusing to create a duplicate "
                    f"job for {reservation.key!r}"
                )
            await asyncio.sleep(_START_RESERVATION_POLL_SECONDS)

    async def wait(
        self,
        receipt: HostExecutionReceipt,
        *,
        timeout_seconds: int = 5,
        wait_for: str = "attention_or_ac_change",
    ) -> HostExecutionReceipt:
        """Poll a job and expose actionable host dispatches exactly as issued.

        The server caps this long-poll at five seconds.  Using that cap by
        default keeps a host loop from busy-spinning while still allowing a
        caller to request an immediate snapshot with ``timeout_seconds=0``.
        """
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
            raise HostAdapterError("timeout_seconds must be an integer")
        if timeout_seconds < 0:
            raise HostAdapterError("timeout_seconds must be non-negative")
        response = await self._call(
            JOB_WAIT_TOOL,
            {
                "job_id": receipt.job_id,
                "cursor": receipt.cursor,
                "timeout_seconds": timeout_seconds,
                "view": "summary",
                "stream": "linked",
                "wait_for": wait_for,
            },
        )
        payload = response.payload
        _validate_lifecycle_identity(receipt, payload, JOB_WAIT_TOOL)
        pending = (
            _pending_dispatches(payload["pending_host_dispatches"], JOB_WAIT_TOOL)
            if "pending_host_dispatches" in payload
            else self._durable_pending_dispatches(receipt)
        )
        return self._persist_receipt(_updated_receipt(receipt, payload, response, pending=pending))

    async def submit_dispatch(
        self,
        receipt: HostExecutionReceipt,
        dispatch: PendingHostDispatch,
        content: str | Mapping[str, Any] | None = None,
        *,
        undispatched: bool = False,
    ) -> HostExecutionReceipt:
        """Submit one host worker result through Ouroboros's fail-closed seam."""
        lock_key = (
            "host-submit",
            receipt.start_key or receipt.job_id,
            dispatch.dispatch_id,
        )
        async with self._start_locks.hold(lock_key):
            if receipt.start_key:
                persisted = self.receipt_store.get(receipt.start_key)
                if persisted is not None:
                    receipt = _merge_receipts(persisted, receipt)

            current = next(
                (
                    item
                    for item in receipt.pending_host_dispatches
                    if item.dispatch_id == dispatch.dispatch_id
                ),
                None,
            )
            if current is None:
                raise HostSubmissionError(
                    f"dispatch {dispatch.dispatch_id} is not pending for job {receipt.job_id}"
                )
            if not _same_dispatch_claim(current, dispatch):
                raise HostSubmissionError(
                    f"dispatch {dispatch.dispatch_id} has a stale correlation token"
                )
            if not dispatch.actionable:
                raise HostSubmissionError(f"dispatch {dispatch.dispatch_id} is informational only")
            if not dispatch.session_id:
                raise HostSubmissionError("host dispatch has no session binding")
            if dispatch.submit_tool != SUBMIT_FANOUT_TOOL:
                raise HostSubmissionError(
                    f"host dispatch advertised an unsupported submission tool "
                    f"{dispatch.submit_tool!r}"
                )
            if _submission_is_in_flight(receipt.last_submission, dispatch.dispatch_id):
                raise HostSubmissionError(
                    f"dispatch {dispatch.dispatch_id} has an unknown submission outcome; "
                    "wait for a fresh job snapshot before retrying"
                )
            if undispatched:
                result_entry: dict[str, Any] = {"key": "result", "undispatched": True}
            else:
                _validate_host_content(content)
                result_entry = {"key": "result", "content": _json_copy(content)}
            claim_submission = getattr(self.receipt_store, "claim_submission", None)
            if callable(claim_submission) and receipt.start_key:
                receipt, claimed = claim_submission(receipt.start_key, receipt, dispatch)
                if not claimed:
                    raise HostSubmissionError(
                        f"dispatch {dispatch.dispatch_id} has an unknown submission outcome; "
                        "wait for a fresh job snapshot before retrying"
                    )
            else:
                receipt = self._persist_receipt(
                    replace(receipt, last_submission=_submission_intent(dispatch))
                )
            response = await self._call(
                dispatch.submit_tool or SUBMIT_FANOUT_TOOL,
                {
                    "fanout_id": dispatch.fanout_id,
                    "session_id": dispatch.session_id,
                    "correlation_key": dispatch.result_correlation_key,
                    "results": [result_entry],
                },
            )
            payload = response.payload
            if payload.get("status") != "complete":
                self._persist_receipt(
                    replace(
                        receipt,
                        last_submission={
                            **payload,
                            "status": payload.get("status", "rejected"),
                        },
                    )
                )
                raise HostSubmissionError(
                    f"Ouroboros rejected host dispatch {dispatch.dispatch_id}: "
                    f"{payload.get('status', 'unknown')}",
                    tool_name=dispatch.submit_tool,
                    response=response,
                )
            remaining = tuple(
                item
                for item in receipt.pending_host_dispatches
                if item.dispatch_id != dispatch.dispatch_id
            )
            return self._persist_receipt(
                replace(receipt, pending_host_dispatches=remaining, last_submission=payload),
                acknowledged_dispatch_id=dispatch.dispatch_id,
            )

    async def result(self, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        """Fetch and preserve terminal Seed/execution/evaluation evidence."""
        response = await self._call(JOB_RESULT_TOOL, {"job_id": receipt.job_id})
        payload = response.payload
        _validate_lifecycle_identity(receipt, payload, JOB_RESULT_TOOL)
        pending = (
            _pending_dispatches(payload["pending_host_dispatches"], JOB_RESULT_TOOL)
            if "pending_host_dispatches" in payload
            else self._durable_pending_dispatches(receipt)
        )
        return self._persist_receipt(
            _updated_receipt(
                receipt,
                payload,
                response,
                pending=pending,
                result_response=response,
            )
        )

    async def cancel(self, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        """Request cancellation while retaining the correlated receipt."""
        response = await self._call(CANCEL_JOB_TOOL, {"job_id": receipt.job_id})
        payload = response.payload
        _validate_lifecycle_identity(receipt, payload, CANCEL_JOB_TOOL)
        if "pending_host_dispatches" in payload:
            pending = _pending_dispatches(payload["pending_host_dispatches"], CANCEL_JOB_TOOL)
        elif (
            _status_text(payload.get("status"), default=receipt.status).casefold()
            in _HOST_TERMINAL_STATUSES
        ):
            pending = ()
        else:
            # A cancellation request is not proof that the job stopped. Keep
            # actionable work durable until a terminal snapshot confirms it.
            pending = self._durable_pending_dispatches(receipt)
        return self._persist_receipt(_updated_receipt(receipt, payload, response, pending=pending))

    def _durable_pending_dispatches(
        self, receipt: HostExecutionReceipt
    ) -> tuple[PendingHostDispatch, ...]:
        """Use a newer persisted pending set when a response is sparse."""
        if not receipt.start_key:
            return receipt.pending_host_dispatches
        persisted = self.receipt_store.get(receipt.start_key)
        if persisted is not None and persisted.cursor >= receipt.cursor:
            return persisted.pending_host_dispatches
        return receipt.pending_host_dispatches

    def _persist_receipt(
        self,
        receipt: HostExecutionReceipt,
        *,
        acknowledged_dispatch_id: str | None = None,
    ) -> HostExecutionReceipt:
        """Persist and refresh the in-process cache after every lifecycle response."""
        if receipt.start_key:
            put_merged = getattr(self.receipt_store, "put_merged", None)
            if callable(put_merged):
                receipt = put_merged(
                    receipt.start_key,
                    receipt,
                    acknowledged_dispatch_id,
                )
                self._start_receipts[receipt.start_key] = receipt
                return receipt
            incoming = receipt
            persisted = self.receipt_store.get(receipt.start_key)
            if persisted is not None:
                receipt = _merge_receipts(persisted, receipt)
            if acknowledged_dispatch_id is not None:
                receipt = replace(
                    receipt,
                    pending_host_dispatches=tuple(
                        item
                        for item in receipt.pending_host_dispatches
                        if item.dispatch_id != acknowledged_dispatch_id
                    ),
                    last_submission=incoming.last_submission or receipt.last_submission,
                    last_response=incoming.last_response or receipt.last_response,
                )
            self.receipt_store.put(receipt.start_key, receipt)
            self._start_receipts[receipt.start_key] = receipt
        return receipt

    def _claim_receipt(self, key: str, receipt: HostExecutionReceipt) -> HostExecutionReceipt:
        """Claim a first receipt while supporting older custom stores.

        Stores that implement ``put_if_absent`` provide the cross-process claim
        guarantee.  Older stores fall back to a read followed by a write so
        they keep working, while their existing process-safety boundary stays
        unchanged.
        """
        claim = getattr(self.receipt_store, "put_if_absent", None)
        if callable(claim):
            existing = claim(key, receipt)
            return existing or receipt
        existing = self.receipt_store.get(key)
        if existing is not None:
            return existing
        self.receipt_store.put(key, receipt)
        return receipt

    async def _call(self, tool_name: str, arguments: dict[str, Any]) -> HostToolResponse:
        caller = getattr(self.transport, "call_tool", self.transport)
        if not callable(caller):
            raise HostAdapterError("host transport must expose callable call_tool")
        try:
            raw = await caller(tool_name, arguments)
            response = normalize_tool_response(tool_name, raw)
        except HostAdapterError as exc:
            if exc.tool_name is None:
                exc.tool_name = tool_name
            raise
        except Exception as exc:
            raise HostAdapterError(f"host tool call failed: {exc}", tool_name=tool_name) from exc
        if response.is_error:
            detail = response.text or response.payload.get("error") or "tool returned an error"
            raise HostAdapterError(str(detail), tool_name=tool_name, response=response)
        return response


class GrokBotHostAdapter(PersonalAgentHostAdapter):
    """Explicit-command profile for a Grok Bot MCP host.

    This class only names the host and fixes the invocation vocabulary.  It
    does not claim a private xAI Bot API, install a local ``grok`` binary, or
    bypass the public MCP connector/security boundary.
    """

    def __init__(
        self,
        transport: HostToolTransport | Callable[[str, dict[str, Any]], Awaitable[Any]],
        *,
        invocation_prefixes: Iterable[str] = _DEFAULT_INVOCATION_PREFIXES,
        vm_profile: GrokBotVMProfile = GROK_BOT_VM_PROFILE,
        receipt_store: HostReceiptStore | None = None,
    ) -> None:
        super().__init__(
            transport,
            host_name=GROK_BOT_HOST_NAME,
            invocation_prefixes=invocation_prefixes,
            expected_runtime_backend="host",
            receipt_store=receipt_store,
        )
        self.vm_profile = vm_profile

    def create_vm_runtime(
        self,
        transport: Any,
        *,
        host_workspace: str,
        receipt_store: Any = None,
        default_timeout_seconds: float = 300.0,
    ) -> Any:
        """Create the reusable VM worker configured for this Grok profile."""
        return self.vm_profile.create_runtime(
            transport,
            host_workspace=host_workspace,
            receipt_store=receipt_store,
            default_timeout_seconds=default_timeout_seconds,
        )


def _required_text(payload: Mapping[str, Any], key: str, tool_name: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HostAdapterError(
            f"{tool_name} response is missing required {key}",
            tool_name=tool_name,
        )
    return value.strip()


def _pending_dispatches(value: Any, tool_name: str) -> tuple[PendingHostDispatch, ...]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise HostAdapterError(
            "pending_host_dispatches must be a list",
            tool_name=tool_name,
        )
    parsed: list[PendingHostDispatch] = []
    for raw_value in value:
        raw = _model_mapping(raw_value)
        if raw is None:
            raise HostAdapterError("pending host dispatch must be an object", tool_name=tool_name)
        worker_values = raw.get("subagents")
        if (
            not isinstance(worker_values, Sequence)
            or isinstance(worker_values, (str, bytes, bytearray))
            or not worker_values
        ):
            raise HostAdapterError(
                "pending host dispatch is missing subagents[0]",
                tool_name=tool_name,
            )
        worker = _model_mapping(worker_values[0])
        if worker is None:
            raise HostAdapterError("pending host worker must be an object", tool_name=tool_name)
        context = _model_mapping(worker.get("context")) or {}
        working_directory = context.get("working_directory")
        if working_directory is not None and not isinstance(working_directory, str):
            raise HostAdapterError(
                "host dispatch working_directory must be text", tool_name=tool_name
            )
        parsed.append(
            PendingHostDispatch(
                dispatch_id=_required_text(raw, "dispatch_id", tool_name),
                fanout_id=_required_text(raw, "fanout_id", tool_name),
                session_id=_required_text(raw, "session_id", tool_name),
                result_correlation_key=_required_text(raw, "result_correlation_key", tool_name),
                submit_tool=_required_text(raw, "submit_tool", tool_name),
                prompt=_required_text(worker, "prompt", tool_name),
                working_directory=working_directory,
                actionable=raw.get("actionable") is True,
                raw=raw,
            )
        )
    return tuple(parsed)


def _validate_lifecycle_identity(
    receipt: HostExecutionReceipt, payload: Mapping[str, Any], tool_name: str
) -> None:
    """Reject lifecycle evidence that belongs to another job or session."""
    for key, expected in (
        ("job_id", receipt.job_id),
        ("auto_session_id", receipt.auto_session_id),
        ("session_id", receipt.auto_session_id),
    ):
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise HostAdapterError(
                f"{tool_name} response {key} must be non-empty text", tool_name=tool_name
            )
        if value.strip() != expected:
            raise HostAdapterError(
                f"{tool_name} response {key} does not match the active receipt",
                tool_name=tool_name,
            )
    links = _model_mapping(payload.get("links"))
    if links is not None:
        linked_session = links.get("session_id")
        if linked_session is not None and linked_session != receipt.auto_session_id:
            raise HostAdapterError(
                f"{tool_name} response links.session_id does not match the active receipt",
                tool_name=tool_name,
            )


def _receipt_from_payload(
    *,
    host_name: str,
    invocation: HostInvocation,
    auto_session_id: str,
    job_id: str,
    payload: Mapping[str, Any],
    response: HostToolResponse,
    start_response: HostToolResponse,
    start_key: str = "",
) -> HostExecutionReceipt:
    state = dict(payload)
    status = _status_text(payload.get("status"), default="queued")
    return HostExecutionReceipt(
        host_name=host_name,
        invocation=invocation,
        auto_session_id=auto_session_id,
        job_id=job_id,
        status=status,
        start_key=start_key,
        cursor=_non_negative_cursor(payload.get("cursor")),
        is_terminal=_strict_bool(payload.get("is_terminal"), "is_terminal")
        or status.casefold() in _HOST_TERMINAL_STATUSES,
        result_available=_strict_bool(payload.get("result_available"), "result_available"),
        links=_mapping_value(payload.get("links")),
        pending_host_dispatches=_pending_dispatches(
            payload.get("pending_host_dispatches"), START_AUTO_TOOL
        ),
        seed=_named_evidence(state, "seed", "seed_state", "seed_result"),
        execution=_named_evidence(state, "execution", "execution_state", "execution_result"),
        evaluation=_named_evidence(
            state, "evaluation", "evaluation_state", "evaluation_result", "qa"
        ),
        verification=_named_evidence(
            state, "verification", "verification_state", "verification_result", "verdict"
        ),
        failure=_named_evidence(state, "failure", "failure_state", "error"),
        recovery=_named_evidence(state, "recovery", "recovery_action", "next_step"),
        state=state,
        start_response=start_response,
        last_response=response,
    )


def _start_recovery_receipt(
    *,
    host_name: str,
    invocation: HostInvocation,
    key: str,
    payload: Mapping[str, Any],
    response: HostToolResponse,
    error: Exception,
) -> HostExecutionReceipt:
    """Resolve a successful but unusable start without permitting a duplicate."""
    token = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    auto_session_id = payload.get("auto_session_id")
    job_id = payload.get("job_id")
    safe_auto_session_id = (
        auto_session_id.strip()
        if isinstance(auto_session_id, str) and auto_session_id.strip()
        else f"unknown-start-{token}"
    )
    safe_job_id = (
        job_id.strip() if isinstance(job_id, str) and job_id.strip() else f"unknown-start-{token}"
    )
    message = str(error)
    return HostExecutionReceipt(
        host_name=host_name,
        invocation=invocation,
        auto_session_id=safe_auto_session_id,
        job_id=safe_job_id,
        status="recovery_required",
        start_key=key,
        failure={
            "message": message,
            "kind": "invalid_start_auto_response",
        },
        recovery={
            "action": "inspect_start_auto_outcome",
            "reason": "start_auto returned an unusable success response",
        },
        state={"start_auto_response": "payload validation failed; inspect the live start outcome"},
        start_response=response,
        last_response=response,
    )


def _host_receipt_from_dict(
    receipt_type: type[HostExecutionReceipt], value: Mapping[str, Any]
) -> HostExecutionReceipt:
    request = _model_mapping(value.get("request"))
    if request is None:
        raise HostAdapterError("host receipt is missing request state")

    def optional_text(item: Any) -> str | None:
        return item.strip() if isinstance(item, str) and item.strip() else None

    invocation = HostInvocation(
        request_id=_required_text(request, "request_id", "host receipt"),
        host_session_id=optional_text(request.get("host_session_id")),
        raw_message=_required_text(request, "raw_message", "host receipt"),
        command_prefix=_required_text(request, "command_prefix", "host receipt"),
        goal=optional_text(request.get("goal")),
        resume_auto_session_id=optional_text(request.get("resume_auto_session_id")),
        explicit=request.get("explicit") is True,
    )
    pending_value = value.get("pending_host_dispatches", ())
    if not isinstance(pending_value, Sequence) or isinstance(
        pending_value, (str, bytes, bytearray)
    ):
        raise HostAdapterError("host receipt pending dispatches must be a list")
    pending: list[PendingHostDispatch] = []
    for item in pending_value:
        raw = _model_mapping(item)
        if raw is None:
            raise HostAdapterError("host receipt pending dispatch must be an object")
        working_directory = raw.get("working_directory")
        if working_directory is not None and not isinstance(working_directory, str):
            raise HostAdapterError("host receipt working_directory must be text")
        pending.append(
            PendingHostDispatch(
                dispatch_id=_required_text(raw, "dispatch_id", "host receipt"),
                fanout_id=_required_text(raw, "fanout_id", "host receipt"),
                session_id=_required_text(raw, "session_id", "host receipt"),
                result_correlation_key=_required_text(
                    raw, "result_correlation_key", "host receipt"
                ),
                submit_tool=_required_text(raw, "submit_tool", "host receipt"),
                prompt=_required_text(raw, "prompt", "host receipt"),
                working_directory=working_directory,
                actionable=raw.get("actionable") is True,
                raw=_mapping_value(raw.get("raw")),
            )
        )
    status = _status_text(value.get("status"), default="queued")
    return receipt_type(
        host_name=_required_text(value, "host", "host receipt"),
        invocation=invocation,
        auto_session_id=_required_text(value, "auto_session_id", "host receipt"),
        job_id=_required_text(value, "job_id", "host receipt"),
        status=status,
        start_key=str(value.get("start_key") or _start_key(invocation, None)),
        cursor=_non_negative_cursor(value.get("cursor")),
        is_terminal=_strict_bool(value.get("is_terminal"), "is_terminal")
        or status.casefold() in _HOST_TERMINAL_STATUSES,
        result_available=_strict_bool(value.get("result_available"), "result_available"),
        links=_mapping_value(value.get("links")),
        pending_host_dispatches=tuple(pending),
        seed=_mapping_value(value.get("seed")),
        execution=_mapping_value(value.get("execution")),
        evaluation=_mapping_value(value.get("evaluation")),
        verification=_mapping_value(value.get("verification")),
        failure=_mapping_value(value.get("failure")),
        recovery=_mapping_value(value.get("recovery")),
        state=_mapping_value(value.get("state")),
        last_submission=_mapping_value(value.get("last_submission")),
    )


def _updated_receipt(
    receipt: HostExecutionReceipt,
    payload: Mapping[str, Any],
    response: HostToolResponse,
    *,
    pending: tuple[PendingHostDispatch, ...],
    result_response: HostToolResponse | None = None,
) -> HostExecutionReceipt:
    state = dict(payload)
    reported_cursor = _non_negative_cursor(payload.get("cursor"), default=receipt.cursor)
    incoming_status = _status_text(payload.get("status"), default=receipt.status)
    terminal_statuses = _HOST_TERMINAL_STATUSES
    status = (
        receipt.status
        if receipt.is_terminal and incoming_status.casefold() not in terminal_statuses
        else incoming_status
    )
    pending_snapshot = (
        receipt.pending_host_dispatches if reported_cursor < receipt.cursor else pending
    )
    return replace(
        receipt,
        status=status,
        cursor=max(receipt.cursor, reported_cursor),
        is_terminal=bool(
            receipt.is_terminal
            or _strict_bool(payload.get("is_terminal"), "is_terminal")
            or incoming_status.casefold() in _HOST_TERMINAL_STATUSES
        ),
        result_available=bool(
            receipt.result_available
            or _strict_bool(payload.get("result_available"), "result_available")
        ),
        links=_mapping_value(payload.get("links")) or receipt.links,
        pending_host_dispatches=pending_snapshot,
        seed=_named_evidence(state, "seed", "seed_state", "seed_result") or receipt.seed,
        execution=_named_evidence(state, "execution", "execution_state", "execution_result")
        or receipt.execution,
        evaluation=_named_evidence(
            state, "evaluation", "evaluation_state", "evaluation_result", "qa"
        )
        or receipt.evaluation,
        verification=_named_evidence(
            state, "verification", "verification_state", "verification_result", "verdict"
        )
        or receipt.verification,
        failure=_named_evidence(state, "failure", "failure_state", "error") or receipt.failure,
        recovery=_named_evidence(state, "recovery", "recovery_action", "next_step")
        or receipt.recovery,
        state={**receipt.state, **state},
        last_submission=(
            {}
            if _submission_is_in_flight(receipt.last_submission, None)
            and not any(
                item.dispatch_id == receipt.last_submission.get("dispatch_id")
                for item in pending_snapshot
            )
            else receipt.last_submission
        ),
        last_response=response,
        result_response=result_response or receipt.result_response,
    )


def _merge_receipts(
    persisted: HostExecutionReceipt, incoming: HostExecutionReceipt
) -> HostExecutionReceipt:
    """Keep a newer durable lifecycle snapshot from a stale host writer."""
    if persisted.start_key != incoming.start_key:
        return incoming
    if persisted.is_terminal and (not incoming.is_terminal or incoming.cursor < persisted.cursor):
        return persisted
    if persisted.cursor > incoming.cursor:
        return persisted
    if persisted.cursor < incoming.cursor:
        return incoming
    if persisted.is_terminal and incoming.is_terminal:
        persisted_ids = {item.dispatch_id for item in persisted.pending_host_dispatches}
        pending = incoming.pending_host_dispatches
        if persisted.last_submission and incoming.last_submission:
            pending = tuple(item for item in pending if item.dispatch_id in persisted_ids)
        elif not pending:
            pending = persisted.pending_host_dispatches
        return replace(
            incoming,
            cursor=max(persisted.cursor, incoming.cursor),
            is_terminal=persisted.is_terminal or incoming.is_terminal,
            result_available=persisted.result_available or incoming.result_available,
            links={**persisted.links, **incoming.links},
            pending_host_dispatches=pending,
            seed={**persisted.seed, **incoming.seed},
            execution={**persisted.execution, **incoming.execution},
            evaluation={**persisted.evaluation, **incoming.evaluation},
            verification={**persisted.verification, **incoming.verification},
            failure={**persisted.failure, **incoming.failure},
            recovery={**persisted.recovery, **incoming.recovery},
            state={**persisted.state, **incoming.state},
            last_submission=incoming.last_submission or persisted.last_submission,
            start_response=incoming.start_response or persisted.start_response,
            last_response=incoming.last_response or persisted.last_response,
            result_response=incoming.result_response or persisted.result_response,
        )
    if persisted.last_submission and not incoming.last_submission:
        return persisted
    if persisted.last_submission and incoming.last_submission:
        persisted_ids = {item.dispatch_id for item in persisted.pending_host_dispatches}
        pending = tuple(
            item for item in incoming.pending_host_dispatches if item.dispatch_id in persisted_ids
        )
        return replace(
            incoming,
            pending_host_dispatches=pending,
            state={**persisted.state, **incoming.state},
        )
    return incoming


def _receipt_after_persist(
    persisted: HostExecutionReceipt | None,
    incoming: HostExecutionReceipt,
    acknowledged_dispatch_id: str | None = None,
) -> HostExecutionReceipt:
    """Merge one lifecycle update before a store writes it under its lock."""
    receipt = _merge_receipts(persisted, incoming) if persisted is not None else incoming
    if acknowledged_dispatch_id is not None:
        receipt = replace(
            receipt,
            pending_host_dispatches=tuple(
                item
                for item in receipt.pending_host_dispatches
                if item.dispatch_id != acknowledged_dispatch_id
            ),
            last_submission=incoming.last_submission or receipt.last_submission,
            last_response=incoming.last_response or receipt.last_response,
        )
    return receipt


def _mapping_value(value: Any) -> Mapping[str, Any]:
    return _model_mapping(value) or {}


def _status_text(value: Any, *, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise HostAdapterError("status must be non-empty text")
    return value.strip()


def _strict_bool(value: Any, key: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise HostAdapterError(f"{key} must be a boolean")
    return value


def _wire_bool(value: Any, *, key: str, tool_name: str) -> bool:
    if not isinstance(value, bool):
        raise HostAdapterError(f"{key} must be a boolean", tool_name=tool_name)
    return value


def _non_negative_cursor(value: Any, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HostAdapterError("cursor must be a non-negative integer")
    return value


def _named_evidence(payload: Mapping[str, Any], *names: str) -> Mapping[str, Any]:
    """Find a named evidence object in the current response without flattening it."""
    wanted = set(names)
    queue: list[tuple[Any, int]] = [(payload, 0)]
    while queue:
        current, depth = queue.pop(0)
        if depth > 3 or not isinstance(current, Mapping):
            continue
        for key, value in current.items():
            if key in wanted:
                mapped = _model_mapping(value)
                if mapped is not None:
                    return mapped
                if value is not None:
                    return {"value": _json_copy(value)}
            if isinstance(value, Mapping):
                queue.append((value, depth + 1))
    return {}


def _validate_host_content(content: Any) -> None:
    if isinstance(content, str):
        if content.strip():
            return
        raise HostSubmissionError("host execution content must not be empty")
    if not isinstance(content, Mapping) or not content:
        raise HostSubmissionError("host execution content must be a non-empty string or object")
    success = content.get("success")
    if "success" in content and not isinstance(success, bool):
        raise HostSubmissionError("host execution content.success must be a boolean")
    if success is False:
        return
    substantive = any(
        key != "success"
        and value is not None
        and (not isinstance(value, str) or bool(value.strip()))
        and (not isinstance(value, (Mapping, list, tuple)) or bool(value))
        for key, value in content.items()
    )
    if not substantive:
        raise HostSubmissionError("successful host execution content needs substantive output")


def _submission_intent(dispatch: PendingHostDispatch) -> dict[str, Any]:
    return {
        "status": "in_flight",
        "dispatch_id": dispatch.dispatch_id,
        "fanout_id": dispatch.fanout_id,
        "session_id": dispatch.session_id,
        "correlation_key": dispatch.result_correlation_key,
    }


def _submission_is_in_flight(submission: Mapping[str, Any], dispatch_id: str | None) -> bool:
    if submission.get("status") != "in_flight":
        return False
    recorded_dispatch_id = submission.get("dispatch_id")
    return isinstance(recorded_dispatch_id, str) and (
        dispatch_id is None or recorded_dispatch_id == dispatch_id
    )


def _same_dispatch_claim(left: PendingHostDispatch, right: PendingHostDispatch) -> bool:
    return (
        left.dispatch_id == right.dispatch_id
        and left.fanout_id == right.fanout_id
        and left.session_id == right.session_id
        and left.result_correlation_key == right.result_correlation_key
        and left.submit_tool == right.submit_tool
        and left.prompt == right.prompt
        and left.working_directory == right.working_directory
        and left.actionable == right.actionable
    )


__all__ = [
    "CANCEL_JOB_TOOL",
    "GROK_BOT_HOST_NAME",
    "HOST_ADAPTER_PROTOCOL",
    "JOB_RESULT_TOOL",
    "JOB_WAIT_TOOL",
    "HostAdapterError",
    "HostCapabilityNegotiation",
    "HostExecutionReceipt",
    "HostStartReservation",
    "HostReceiptStore",
    "HostInvocation",
    "HostSubmissionError",
    "HostToolResponse",
    "HostToolTransport",
    "JsonHostReceiptStore",
    "MemoryHostReceiptStore",
    "MCPToolTransport",
    "PendingHostDispatch",
    "PersonalAgentHostAdapter",
    "GrokBotHostAdapter",
    "REQUIRED_HOST_TOOLS",
    "START_AUTO_TOOL",
    "SUBMIT_FANOUT_TOOL",
    "normalize_tool_response",
    "parse_explicit_invocation",
]
