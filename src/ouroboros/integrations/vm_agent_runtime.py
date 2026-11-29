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
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
from typing import Any, Protocol


class VMRuntimeError(RuntimeError):
    """Base error for the VM runtime bridge."""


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
class VMWorkspaceMapper:
    """Map paths between one approved host root and one VM root."""

    host_root: Path
    vm_root: PurePosixPath

    def __init__(self, host_root: str | Path, vm_root: str) -> None:
        host = Path(host_root).expanduser().resolve()
        vm = PurePosixPath(vm_root)
        if not vm.is_absolute():
            raise VMPathError("vm_root must be an absolute POSIX path")
        object.__setattr__(self, "host_root", host)
        object.__setattr__(self, "vm_root", vm)

    def map_host_path(self, path: str | Path) -> str:
        """Map an approved host path to its VM path, rejecting escapes."""
        resolved = self._resolve_host_path(path)
        relative = resolved.relative_to(self.host_root)
        return str(self.vm_root / PurePosixPath(relative.as_posix()))

    def map_vm_path(self, path: str) -> Path:
        """Map an approved VM path back to a host path, rejecting escapes."""
        candidate = PurePosixPath(path)
        try:
            relative = candidate.relative_to(self.vm_root)
        except ValueError as exc:
            raise VMPathError(f"VM path escapes approved workspace: {path}") from exc
        resolved = (self.host_root / Path(*relative.parts)).resolve(strict=False)
        try:
            resolved.relative_to(self.host_root)
        except ValueError as exc:
            raise VMPathError(f"VM path escapes approved workspace: {path}") from exc
        return resolved

    def resolve_dispatch_workspace(self, path: str | Path) -> Path:
        """Resolve a dispatch cwd supplied in host or VM path notation."""
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            return self._resolve_host_path(candidate)

        resolved_host = candidate.resolve(strict=False)
        if resolved_host.is_relative_to(self.host_root):
            return resolved_host

        vm_candidate = PurePosixPath(str(path))
        if vm_candidate.is_relative_to(self.vm_root):
            return self.map_vm_path(str(path))
        raise VMPathError(f"dispatch workspace escapes approved workspace: {path!s}")

    def host_relative(self, path: str | Path) -> str:
        """Return a stable workspace-relative path for an artifact receipt."""
        return self._resolve_host_path(path).relative_to(self.host_root).as_posix()

    def _resolve_host_path(self, path: str | Path) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.host_root / candidate
        resolved = candidate.resolve(strict=False)
        try:
            resolved.relative_to(self.host_root)
        except ValueError as exc:
            raise VMPathError(f"host path escapes approved workspace: {path!s}") from exc
        return resolved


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

    def __post_init__(self) -> None:
        if not self.dispatch_id.strip() or not self.session_id.strip():
            raise VMRuntimeError("dispatch_id and session_id are required")
        if not self.command.strip():
            raise VMRuntimeError("command or personal-agent turn must not be empty")
        if self.timeout_seconds <= 0:
            raise VMRuntimeError("timeout_seconds must be positive")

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
    artifacts: tuple[VMArtifact, ...] = ()
    error: str | None = None
    recovery_required: bool = False
    started_at: str = ""
    finished_at: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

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
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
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
        if isinstance(raw_artifacts, Iterable) and not isinstance(raw_artifacts, (str, bytes)):
            for item in raw_artifacts:
                if isinstance(item, Mapping):
                    artifacts.append(
                        VMArtifact(
                            relative_path=str(item.get("relative_path", "")),
                            vm_path=str(item.get("vm_path", "")),
                            exists=bool(item.get("exists", False)),
                            size=int(item.get("size", 0)),
                            sha256=(
                                str(item["sha256"]) if item.get("sha256") is not None else None
                            ),
                        )
                    )
        return cls(
            dispatch_id=str(value["dispatch_id"]),
            session_id=str(value["session_id"]),
            idempotency_key=str(value["idempotency_key"]),
            status=str(value["status"]),
            command=str(value.get("command", "")),
            host_workspace=str(value.get("host_workspace", "")),
            vm_workspace=str(value.get("vm_workspace", "")),
            timeout_seconds=float(value.get("timeout_seconds", 300.0)),
            execution_id=(str(value["execution_id"]) if value.get("execution_id") else None),
            exit_code=(int(value["exit_code"]) if value.get("exit_code") is not None else None),
            stdout=str(value.get("stdout", "")),
            stdout_truncated=bool(value.get("stdout_truncated", False)),
            stderr=str(value.get("stderr", "")),
            artifacts=tuple(artifacts),
            error=(str(value["error"]) if value.get("error") is not None else None),
            recovery_required=bool(value.get("recovery_required", False)),
            started_at=str(value.get("started_at", "")),
            finished_at=(str(value["finished_at"]) if value.get("finished_at") else None),
            raw=_mapping(value.get("raw")),
        )


class VMReceiptStore(Protocol):
    """Minimal persistence seam used by the runtime."""

    def get(self, key: str) -> VMExecutionReceipt | None:
        """Read one receipt."""

    def put(self, receipt: VMExecutionReceipt) -> None:
        """Atomically persist one receipt."""

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        """Find a receipt after a process restart."""


class MemoryVMReceiptStore:
    """Small deterministic store useful for embedding and tests."""

    def __init__(self) -> None:
        self._receipts: dict[str, VMExecutionReceipt] = {}

    def get(self, key: str) -> VMExecutionReceipt | None:
        return self._receipts.get(key)

    def put(self, receipt: VMExecutionReceipt) -> None:
        self._receipts[receipt.idempotency_key] = receipt

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        for receipt in self._receipts.values():
            if receipt.dispatch_id == dispatch_id and (
                session_id is None or receipt.session_id == session_id
            ):
                return receipt
        return None


class JsonVMReceiptStore:
    """Atomic JSON receipt store that survives host process restarts."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.json"

    def get(self, key: str) -> VMExecutionReceipt | None:
        path = self._path(key)
        try:
            return VMExecutionReceipt.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VMRuntimeError(f"corrupt VM receipt for {key!r}") from exc

    def put(self, receipt: VMExecutionReceipt) -> None:
        path = self._path(receipt.idempotency_key)
        fd, temporary = tempfile.mkstemp(prefix=".receipt-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(receipt.to_dict(), handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def find(self, dispatch_id: str, session_id: str | None = None) -> VMExecutionReceipt | None:
        for path in self.directory.glob("*.json"):
            try:
                receipt = VMExecutionReceipt.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if receipt.dispatch_id == dispatch_id and (
                session_id is None or receipt.session_id == session_id
            ):
                return receipt
        return None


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
                "artifact_paths": list(request.artifact_paths),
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
    ) -> None:
        if default_timeout_seconds <= 0:
            raise VMRuntimeError("default_timeout_seconds must be positive")
        if max_output_chars <= 0:
            raise VMRuntimeError("max_output_chars must be positive")
        self.transport = transport
        self.workspace = workspace
        self.receipt_store = receipt_store or MemoryVMReceiptStore()
        self.default_timeout_seconds = default_timeout_seconds
        self.max_output_chars = max_output_chars
        self._locks: dict[str, asyncio.Lock] = {}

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
        request = VMExecutionRequest(
            dispatch_id=dispatch_id,
            session_id=session_id,
            command=command,
            host_workspace=str(host_workspace) if host_workspace is not None else None,
            timeout_seconds=(
                self.default_timeout_seconds if timeout_seconds is None else timeout_seconds
            ),
            artifact_paths=tuple(artifact_paths),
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
        receipt = self.receipt_store.find(dispatch_id, session_id)
        if receipt is None:
            raise VMRuntimeError(f"no persisted VM receipt for dispatch {dispatch_id}")
        request = VMExecutionRequest(
            dispatch_id=receipt.dispatch_id,
            session_id=receipt.session_id,
            command=receipt.command,
            host_workspace=receipt.host_workspace,
            vm_workspace=receipt.vm_workspace,
            timeout_seconds=receipt.timeout_seconds,
            idempotency_key=receipt.idempotency_key,
        )
        lock = self._locks.setdefault(request.correlation_key, asyncio.Lock())
        async with lock:
            current = self.receipt_store.get(request.correlation_key) or receipt
            self._validate_receipt_match(current, request)
            if current.is_terminal:
                return current
            return await self._resume_or_recover(current, request)

    def collect_artifacts(self, paths: Iterable[str]) -> tuple[VMArtifact, ...]:
        """Collect metadata only for files within the approved workspace."""
        artifacts: list[VMArtifact] = []
        for path in paths:
            if not isinstance(path, str) or not path.strip():
                raise VMPathError("artifact paths must be non-empty strings")
            if PurePosixPath(path).is_absolute() and not path.startswith(
                str(self.workspace.vm_root)
            ):
                raise VMPathError(f"artifact path escapes VM workspace: {path}")
            host_path = (
                self.workspace.map_vm_path(path)
                if PurePosixPath(path).is_absolute()
                else self.workspace.host_root / path
            )
            relative = self.workspace.host_relative(host_path)
            vm_path = self.workspace.map_host_path(host_path)
            if not host_path.exists():
                artifacts.append(VMArtifact(relative, vm_path, False))
                continue
            if not host_path.is_file():
                raise VMPathError(f"artifact path is not a regular file: {path}")
            digest = hashlib.sha256(host_path.read_bytes()).hexdigest()
            artifacts.append(VMArtifact(relative, vm_path, True, host_path.stat().st_size, digest))
        return tuple(artifacts)

    async def _execute_request(self, request: VMExecutionRequest) -> VMExecutionReceipt:
        key = request.correlation_key
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            existing = self.receipt_store.get(key)
            if existing is not None:
                self._validate_receipt_match(existing, request)
                if existing.is_terminal:
                    return existing
                return await self._resume_or_recover(existing, request)

            transport_request = self._prepare_request(request)
            started = _now()
            running = VMExecutionReceipt(
                dispatch_id=request.dispatch_id,
                session_id=request.session_id,
                idempotency_key=key,
                status="running",
                command=request.command,
                host_workspace=str(self.workspace.host_root),
                vm_workspace=transport_request.vm_workspace or str(self.workspace.vm_root),
                timeout_seconds=request.timeout_seconds,
                started_at=started,
            )
            self.receipt_store.put(running)
            return await self._call_and_store(running, transport_request, resume=False)

    @staticmethod
    def _validate_receipt_match(receipt: VMExecutionReceipt, request: VMExecutionRequest) -> None:
        """Reject accidental correlation-key reuse before touching the VM."""
        if (
            receipt.dispatch_id != request.dispatch_id
            or receipt.session_id != request.session_id
            or receipt.command != request.command
        ):
            raise VMRuntimeError(
                "idempotency key already belongs to a different VM request; refusing replay"
            )

    async def _resume_or_recover(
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
            self.receipt_store.put(updated)
            return updated
        except (ConnectionError, BrokenPipeError, EOFError) as exc:
            updated = replace(
                receipt, status="disconnected", error=str(exc), recovery_required=True
            )
            self.receipt_store.put(updated)
            return updated
        except Exception as exc:  # transport errors are evidence in the receipt
            updated = replace(receipt, status="failed", error=str(exc), finished_at=_now())
            self.receipt_store.put(updated)
            return updated

        updated = self._receipt_from_response(receipt, request, raw)
        self.receipt_store.put(updated)
        return updated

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
            error=f"{detail}{cleanup_error or ''}",
            recovery_required=execution_id is not None,
            finished_at=_now(),
        )
        self.receipt_store.put(updated)
        return updated

    def _prepare_request(self, request: VMExecutionRequest) -> VMExecutionRequest:
        host_workspace = request.host_workspace or str(self.workspace.host_root)
        vm_workspace = self.workspace.map_host_path(host_workspace)
        for artifact in request.artifact_paths:
            candidate = PurePosixPath(artifact)
            if candidate.is_absolute() and (
                candidate == self.workspace.vm_root or self.workspace.vm_root in candidate.parents
            ):
                self.workspace.map_vm_path(artifact)
            else:
                self.workspace.map_host_path(artifact)
        return request.with_vm_workspace(vm_workspace)

    def _receipt_from_response(
        self,
        receipt: VMExecutionReceipt,
        request: VMExecutionRequest,
        raw: Any,
    ) -> VMExecutionReceipt:
        payload = _payload(raw)
        execution_id = _optional_text(payload, "execution_id") or receipt.execution_id
        status = _optional_text(payload, "status")
        if status is None:
            status = "completed" if _optional_int(payload, "exit_code", 0) == 0 else "failed"
        if status in {"queued", "running", "accepted"}:
            status = "running"
        exit_code = _optional_int(payload, "exit_code", None)
        artifacts = self.collect_artifacts(_artifact_paths(payload, request.artifact_paths))
        stdout, stdout_truncated = _truncate_text(
            _optional_text(payload, "stdout") or _optional_text(payload, "output") or "",
            self.max_output_chars,
        )
        raw_payload = dict(payload)
        if "stdout" in raw_payload:
            raw_payload["stdout"] = stdout
        if "output" in raw_payload:
            raw_payload["output"] = stdout
        return replace(
            receipt,
            status=status,
            execution_id=execution_id,
            exit_code=exit_code,
            stdout=stdout,
            stdout_truncated=stdout_truncated,
            stderr=_optional_text(payload, "stderr") or "",
            artifacts=artifacts,
            error=_optional_text(payload, "error"),
            recovery_required=status in {"running", "disconnected", "accepted", "queued"},
            finished_at=None if status == "running" else _now(),
            raw=raw_payload,
        )

    def _store_recovery(self, receipt: VMExecutionReceipt, error: str) -> VMExecutionReceipt:
        updated = replace(receipt, status="recovery_required", error=error, recovery_required=True)
        self.receipt_store.put(updated)
        return updated


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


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


def _payload(value: Any) -> dict[str, Any]:
    if isinstance(value, (str, bytes, bytearray)):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VMTransportError("VM transport returned invalid JSON") from exc
        if not isinstance(decoded, Mapping):
            raise VMTransportError("VM JSON payload must be an object")
        value = decoded
    mapping = dict(_mapping(value))
    if not mapping:
        structured = getattr(value, "structured_content", None)
        if structured is None:
            structured = getattr(value, "structuredContent", None)
        mapping = {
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


def _is_error(raw: Any, payload: Mapping[str, Any]) -> bool:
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
    value = values.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _optional_int(values: Mapping[str, Any], key: str, default: int | None) -> int | None:
    value = values.get(key, default)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return default


def _artifact_paths(payload: Mapping[str, Any], requested: Iterable[str]) -> tuple[str, ...]:
    paths = list(requested)
    remote = payload.get("artifacts")
    if isinstance(remote, Iterable) and not isinstance(remote, (str, bytes, Mapping)):
        for item in remote:
            if isinstance(item, str):
                paths.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("path"), str):
                paths.append(item["path"])
    return tuple(dict.fromkeys(paths))


def _truncate_text(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    marker = "\n...[stdout truncated]"
    if limit <= len(marker):
        return marker[:limit], True
    return value[: limit - len(marker)] + marker, True


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


__all__ = [
    "CommandVMTransport",
    "JsonVMReceiptStore",
    "MCPVMTransport",
    "MemoryVMReceiptStore",
    "ResumableVMTransport",
    "CancellableVMTransport",
    "VMArtifact",
    "VMCommandTransport",
    "VMExecutionReceipt",
    "VMExecutionRequest",
    "VMMCPTransport",
    "VMPersonalAgentRuntime",
    "VMPathError",
    "VMReceiptStore",
    "VMRuntimeError",
    "VMTransport",
    "VMTransportDisconnected",
    "VMTransportTimeout",
    "VMTransportError",
    "VMWorkspaceMapper",
]
