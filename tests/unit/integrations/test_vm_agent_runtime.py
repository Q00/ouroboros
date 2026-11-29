"""Unit coverage for the VM personal-agent runtime bridge."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ouroboros.integrations import (
    GROK_BOT_VM_PROFILE,
    CommandVMTransport,
    GrokBotHostAdapter,
    JsonVMReceiptStore,
    MCPVMTransport,
    VMExecutionRequest,
    VMPathError,
    VMPersonalAgentRuntime,
    VMRuntimeError,
    VMTransportDisconnected,
    VMTransportError,
    VMWorkspaceMapper,
)


class RecordingCommand:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"command": command, **kwargs})
        return {"status": "completed", "exit_code": 0, "stdout": "ok"}


class RecordingMCP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return {"structuredContent": {"status": "completed", "exit_code": 0}}


def test_grok_profile_is_explicitly_unverified_and_public_surface_only() -> None:
    assert GROK_BOT_VM_PROFILE.host_name == "grok_bot"
    assert GROK_BOT_VM_PROFILE.live_account_verified is False
    assert "custom_mcp" in GROK_BOT_VM_PROFILE.public_surface
    assert "/ouroboros" in GROK_BOT_VM_PROFILE.invocation_prefixes


def test_grok_host_exposes_the_vm_profile() -> None:
    adapter = GrokBotHostAdapter(lambda _name, _arguments: None)
    assert adapter.vm_profile == GROK_BOT_VM_PROFILE


def test_workspace_mapping_rejects_host_and_vm_path_escapes(tmp_path: Path) -> None:
    mapper = VMWorkspaceMapper(tmp_path, "/cloud/workspace")

    assert mapper.map_host_path("src/main.py") == "/cloud/workspace/src/main.py"
    assert mapper.map_vm_path("/cloud/workspace/src/main.py") == tmp_path / "src/main.py"

    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_host_path(tmp_path.parent / "outside.txt")
    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_vm_path("/cloud/other/secret.txt")
    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_vm_path("/cloud/workspace/../secret.txt")


def test_workspace_mapping_resolves_symlink_escapes(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-vm-workspace.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(outside)
    mapper = VMWorkspaceMapper(tmp_path, "/workspace")

    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_host_path("link")


def test_artifact_collection_is_workspace_scoped(tmp_path: Path) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    runtime = VMPersonalAgentRuntime(
        RecordingCommand(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipts = runtime.collect_artifacts(["result.json"])

    assert receipts[0].relative_path == "result.json"
    assert receipts[0].vm_path == "/workspace/result.json"
    assert receipts[0].size > 0
    with pytest.raises(VMPathError):
        runtime.collect_artifacts(["../secret.txt"])


def test_artifact_collection_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-artifact.txt"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)
    runtime = VMPersonalAgentRuntime(
        RecordingCommand(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    with pytest.raises(VMPathError, match="escapes"):
        runtime.collect_artifacts(["link.txt"])


@pytest.mark.asyncio
async def test_command_transport_maps_cwd_and_idempotency_key(tmp_path: Path) -> None:
    target = RecordingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/vm/workspace"),
    )

    receipt = await runtime.execute_command(
        "pytest -q",
        dispatch_id="dispatch-1",
        session_id="session-1",
        host_workspace=tmp_path,
    )

    assert receipt.status == "completed"
    assert target.calls == [
        {
            "command": "pytest -q",
            "cwd": "/vm/workspace",
            "timeout_seconds": 300.0,
            "idempotency_key": "session-1:dispatch-1",
        }
    ]


@pytest.mark.asyncio
async def test_vm_artifact_paths_are_validated_and_collected(tmp_path: Path) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(RecordingCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command(
        "pytest -q",
        dispatch_id="artifact-dispatch",
        session_id="artifact-session",
        artifact_paths=("/workspace/result.json",),
    )

    assert receipt.artifacts[0].relative_path == "result.json"
    assert receipt.artifacts[0].sha256 is not None


@pytest.mark.asyncio
async def test_zero_timeout_is_rejected_instead_of_using_the_default(tmp_path: Path) -> None:
    runtime = VMPersonalAgentRuntime(
        RecordingCommand(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    with pytest.raises(VMRuntimeError, match="timeout_seconds must be positive"):
        await runtime.execute_command(
            "pytest -q",
            dispatch_id="timeout-dispatch",
            session_id="timeout-session",
            timeout_seconds=0,
        )


@pytest.mark.asyncio
async def test_mcp_transport_uses_a_generic_public_command_surface(tmp_path: Path) -> None:
    target = RecordingMCP()
    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(target, execute_tool="agent.command"),
        workspace=VMWorkspaceMapper(tmp_path, "/cloud/workspace"),
    )

    receipt = await runtime.execute_command(
        "python -V",
        dispatch_id="dispatch-2",
        session_id="session-2",
    )

    assert receipt.status == "completed"
    name, arguments = target.calls[0]
    assert name == "agent.command"
    assert arguments["cwd"] == "/cloud/workspace"
    assert arguments["idempotency_key"] == "session-2:dispatch-2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    ["{malformed", "[]", {"structuredContent": ["not an object"]}, {"unknown": True}],
)
async def test_mcp_transport_rejects_malformed_payloads(
    payload: object,
    tmp_path: Path,
) -> None:
    class MalformedMCP:
        async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> object:
            return payload

    request = VMExecutionRequest(
        dispatch_id="malformed",
        session_id="session",
        command="echo test",
        vm_workspace="/workspace",
    )

    with pytest.raises(VMTransportError):
        await MCPVMTransport(MalformedMCP()).execute(request)


@pytest.mark.asyncio
async def test_oversized_stdout_is_truncated_and_receipt_raw_is_bounded(tmp_path: Path) -> None:
    class VerboseCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0, "stdout": "x" * 100}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(VerboseCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_output_chars=32,
    )

    receipt = await runtime.execute_command("verbose", dispatch_id="verbose", session_id="s")

    assert len(receipt.stdout) == 32
    assert receipt.stdout_truncated is True
    assert receipt.stdout.endswith("stdout truncated]")
    assert receipt.raw["stdout"] == receipt.stdout


@pytest.mark.asyncio
async def test_completed_dispatch_is_idempotent_and_never_runs_twice(tmp_path: Path) -> None:
    target = RecordingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    first = await runtime.execute_command("echo one", dispatch_id="d", session_id="s")
    second = await runtime.execute_command("echo one", dispatch_id="d", session_id="s")

    assert first == second
    assert len(target.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_calls_execute_once(tmp_path: Path) -> None:
    class DelayedCommand(RecordingCommand):
        async def execute_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
            await asyncio.sleep(0.01)
            return await super().execute_command(command, **kwargs)

    target = DelayedCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipts = await asyncio.gather(
        *(runtime.execute_command("echo once", dispatch_id="d", session_id="s") for _ in range(20))
    )

    assert {receipt.status for receipt in receipts} == {"completed"}
    assert len(target.calls) == 1


@pytest.mark.asyncio
async def test_idempotency_key_cannot_be_reused_for_a_different_command(tmp_path: Path) -> None:
    target = RecordingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    await runtime.execute_command("echo one", dispatch_id="d", session_id="s")

    with pytest.raises(VMRuntimeError, match="different VM request"):
        await runtime.execute_command("echo two", dispatch_id="d", session_id="s")

    assert len(target.calls) == 1


class DisconnectingTransport:
    def __init__(self) -> None:
        self.execute_calls = 0
        self.resume_calls = 0

    async def execute(self, _request: Any) -> Any:
        self.execute_calls += 1
        raise VMTransportDisconnected("MCP connection dropped", execution_id="remote-1")

    async def resume(self, _request: Any, execution_id: str) -> Any:
        self.resume_calls += 1
        assert execution_id == "remote-1"
        return {"status": "completed", "exit_code": 0, "stdout": "resumed"}


@pytest.mark.asyncio
async def test_disconnect_then_new_runtime_resumes_without_duplicate_execution(
    tmp_path: Path,
) -> None:
    transport = DisconnectingTransport()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    workspace = VMWorkspaceMapper(tmp_path, "/workspace")
    first_runtime = VMPersonalAgentRuntime(transport, workspace=workspace, receipt_store=store)

    disconnected = await first_runtime.execute_command(
        "make verify", dispatch_id="d", session_id="s"
    )
    assert disconnected.status == "disconnected"
    assert disconnected.execution_id == "remote-1"

    restarted = VMPersonalAgentRuntime(transport, workspace=workspace, receipt_store=store)
    resumed = await restarted.resume_dispatch("d", session_id="s")

    assert resumed.status == "completed"
    assert resumed.stdout == "resumed"
    assert transport.execute_calls == 1
    assert transport.resume_calls == 1


def test_corrupt_json_receipt_fails_closed(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    receipt_path = store._path("session:dispatch")
    receipt_path.write_text("not json", encoding="utf-8")

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt"):
        store.get("session:dispatch")


class RunningTransport:
    def __init__(self) -> None:
        self.execute_calls = 0
        self.resume_calls = 0

    async def execute(self, _request: Any) -> Any:
        self.execute_calls += 1
        return {"status": "running", "execution_id": "remote-2"}

    async def resume(self, _request: Any, execution_id: str) -> Any:
        self.resume_calls += 1
        assert execution_id == "remote-2"
        return {"status": "completed", "exit_code": 0}


@pytest.mark.asyncio
async def test_retry_of_running_receipt_calls_resume_instead_of_execute(tmp_path: Path) -> None:
    transport = RunningTransport()
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    running = await runtime.execute_command("long task", dispatch_id="d", session_id="s")
    completed = await runtime.execute_command("long task", dispatch_id="d", session_id="s")

    assert running.status == "running"
    assert completed.status == "completed"
    assert transport.execute_calls == 1
    assert transport.resume_calls == 1


@pytest.mark.asyncio
async def test_timeout_without_execution_id_is_recovery_required_and_not_replayed(
    tmp_path: Path,
) -> None:
    class HangingTransport:
        async def execute(self, _request: Any) -> Any:
            await asyncio.sleep(1)
            return {"status": "completed"}

    runtime = VMPersonalAgentRuntime(
        HangingTransport(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    timed_out = await runtime.execute_command(
        "slow",
        dispatch_id="d",
        session_id="s",
        timeout_seconds=0.01,
    )
    recovered = await runtime.execute_command(
        "slow",
        dispatch_id="d",
        session_id="s",
        timeout_seconds=0.01,
    )

    assert timed_out.status == "timed_out"
    assert recovered.status == "recovery_required"
    assert "refusing to replay" in (recovered.error or "")


@pytest.mark.asyncio
async def test_partial_timeout_cancels_the_remote_execution_before_receipt_is_stored(
    tmp_path: Path,
) -> None:
    class ZombieTransport:
        def __init__(self) -> None:
            self.execute_calls = 0
            self.resume_calls = 0
            self.cancelled: list[str] = []

        async def execute(self, _request: Any) -> Any:
            self.execute_calls += 1
            return {"status": "running", "execution_id": "remote-zombie"}

        async def resume(self, _request: Any, execution_id: str) -> Any:
            self.resume_calls += 1
            assert execution_id == "remote-zombie"
            await asyncio.sleep(1)
            return {"status": "completed", "exit_code": 0}

        async def cancel(self, _request: Any, execution_id: str) -> Any:
            self.cancelled.append(execution_id)
            return {"status": "cancelled", "execution_id": execution_id}

    transport = ZombieTransport()
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    running = await runtime.execute_command("long task", dispatch_id="zombie", session_id="s")
    timed_out = await runtime.execute_command(
        "long task",
        dispatch_id="zombie",
        session_id="s",
        timeout_seconds=0.01,
    )

    assert running.status == "running"
    assert timed_out.status == "timed_out"
    assert timed_out.recovery_required is True
    assert transport.execute_calls == 1
    assert transport.resume_calls == 1
    assert transport.cancelled == ["remote-zombie"]


@pytest.mark.asyncio
async def test_dispatch_object_uses_prompt_and_rejects_unapproved_working_directory(
    tmp_path: Path,
) -> None:
    target = RecordingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    result = await runtime.execute_dispatch(
        {
            "dispatch_id": "d",
            "session_id": "s",
            "prompt": "run the verification command",
            "working_directory": str(tmp_path),
        }
    )
    assert result.status == "completed"

    vm_result = await runtime.execute_dispatch(
        {
            "dispatch_id": "vm-cwd",
            "session_id": "s",
            "prompt": "run from the VM workspace",
            "working_directory": "/workspace",
        }
    )
    assert vm_result.status == "completed"

    with pytest.raises(VMPathError):
        await runtime.execute_dispatch(
            {
                "dispatch_id": "escape",
                "session_id": "s",
                "prompt": "do not run",
                "working_directory": str(tmp_path.parent),
            }
        )
