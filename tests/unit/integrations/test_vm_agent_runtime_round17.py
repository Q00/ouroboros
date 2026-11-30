"""Round 17 adversarial tests for VM isolation and fault recovery."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from ouroboros.integrations.personal_agent_host import (
    HostAdapterError,
    PersonalAgentHostAdapter,
    parse_explicit_invocation,
)
from ouroboros.integrations.vm_agent_runtime import (
    JsonVMReceiptStore,
    VMExecutionReceipt,
    VMPathError,
    VMPersonalAgentRuntime,
    VMRuntimeError,
    VMTransportDisconnected,
    VMWorkspaceMapper,
    _hash_file,
)


def test_artifact_hash_rejects_a_parent_symlink_after_path_resolution(
    tmp_path: Path,
) -> None:
    """A resolved path must not be reopened through a swapped parent symlink."""
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("directory-relative no-follow opens are unavailable")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    parent = workspace / "nested"
    parent.mkdir()
    target = parent / "result.txt"
    target.write_text("inside", encoding="utf-8")
    resolved_target = target.resolve()

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "result.txt").write_text("outside", encoding="utf-8")
    parent.rename(tmp_path / "original-nested")
    parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        _hash_file(resolved_target, 1024, workspace_root=workspace)


def test_artifact_hash_uses_the_verified_relative_path_for_case_variant_spelling(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "CaseRoot"
    target = workspace / "nested" / "result.txt"
    target.parent.mkdir(parents=True)
    target.write_text("inside", encoding="utf-8")

    case_variant = Path(str(workspace).lower()) / "nested" / "result.txt"
    size, digest = _hash_file(
        case_variant,
        1024,
        workspace_root=workspace,
        relative_path=Path("nested/result.txt"),
    )

    assert size == len("inside")
    assert digest == hashlib.sha256(b"inside").hexdigest()


def test_artifact_hash_rejects_workspace_replacement_before_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.open not in os.supports_dir_fd:
        pytest.skip("directory-relative opens are unavailable")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "result.txt"
    target.write_text("inside", encoding="utf-8")
    original = tmp_path / "original-workspace"
    real_stat = os.stat
    expected_stat = real_stat(workspace, follow_symlinks=False)
    swapped = False

    def racing_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal swapped
        if Path(path) == workspace and not swapped:
            workspace.rename(original)
            workspace.mkdir()
            (workspace / "result.txt").write_text("outside", encoding="utf-8")
            swapped = True
            return expected_stat
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(VMPathError, match="changed during access"):
        _hash_file(target, 1024, workspace_root=workspace)


def test_artifact_hash_closes_workspace_after_root_stat_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.open not in os.supports_dir_fd:
        pytest.skip("directory-relative opens are unavailable")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "result.txt"
    target.write_text("inside", encoding="utf-8")
    real_fstat = os.fstat
    real_close = os.close
    fstat_calls = 0
    closed: list[int] = []

    def failing_fstat(descriptor: int) -> os.stat_result:
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 1:
            raise OSError("simulated root fstat failure")
        return real_fstat(descriptor)

    def recording_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(os, "fstat", failing_fstat)
    monkeypatch.setattr(os, "close", recording_close)
    with pytest.raises(VMPathError, match="cannot be opened"):
        _hash_file(target, 1024, workspace_root=workspace)

    assert closed


def test_terminal_vm_receipt_cannot_be_regressed_by_a_stale_write(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    terminal = VMExecutionReceipt(
        dispatch_id="stale-terminal",
        session_id="tenant-a",
        idempotency_key="tenant-a:stale-terminal",
        status="completed",
        command="verify",
        host_workspace=str(tmp_path),
        vm_workspace="/workspace",
        timeout_seconds=30.0,
        stdout="done",
        started_at="now",
        finished_at="later",
    )
    store.put(terminal)

    store.put(replace(terminal, status="running", finished_at=None, stdout=""))

    persisted = store.get(terminal.idempotency_key)
    assert persisted is not None
    assert persisted.status == "completed"
    assert persisted.stdout == "done"


@pytest.mark.asyncio
async def test_resume_requires_a_session_binding_for_tenant_isolation(tmp_path: Path) -> None:
    class Disconnected:
        resume_calls = 0

        async def execute(self, _request: Any) -> Any:
            raise VMTransportDisconnected("connection dropped", execution_id="remote-17")

        async def resume(self, _request: Any, _execution_id: str) -> Any:
            self.resume_calls += 1
            return {"status": "completed", "exit_code": 0}

    transport = Disconnected()
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )
    disconnected = await runtime.execute_command(
        "verify", dispatch_id="shared", session_id="tenant-a"
    )
    assert disconnected.status == "disconnected"

    with pytest.raises(VMRuntimeError, match="session_id is required"):
        await runtime.resume_dispatch("shared")  # type: ignore[call-arg]
    assert transport.resume_calls == 0


@pytest.mark.asyncio
async def test_disconnect_without_execution_id_is_never_replayed(tmp_path: Path) -> None:
    class LostConnection:
        execute_calls = 0
        resume_calls = 0

        async def execute(self, _request: Any) -> Any:
            self.execute_calls += 1
            raise VMTransportDisconnected("connection dropped before acceptance")

        async def resume(self, _request: Any, _execution_id: str) -> Any:
            self.resume_calls += 1
            return {"status": "completed", "exit_code": 0}

    transport = LostConnection()
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )
    first = await runtime.execute_command("verify", dispatch_id="lost", session_id="tenant-a")
    second = await runtime.execute_command("verify", dispatch_id="lost", session_id="tenant-a")

    assert first.status == "disconnected"
    assert first.recovery_required is True
    assert second.status == "recovery_required"
    assert transport.execute_calls == 1
    assert transport.resume_calls == 0


def test_host_rejects_non_string_session_identity() -> None:
    with pytest.raises(HostAdapterError, match="host_session_id must be a string"):
        parse_explicit_invocation("/ouroboros verify", host_session_id=object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_host_rejects_non_string_cwd_before_transport_call() -> None:
    calls: list[str] = []

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        calls.append(name)
        return {"meta": {"job_id": "job", "auto_session_id": "session", "runtime_backend": "host"}}

    with pytest.raises(HostAdapterError, match="cwd must be a string"):
        await PersonalAgentHostAdapter(call_tool).start("/ouroboros verify", cwd=Path("/workspace"))  # type: ignore[arg-type]
    assert calls == []
