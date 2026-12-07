"""Unit coverage for the VM personal-agent runtime bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from ouroboros.core.types import Result
from ouroboros.integrations import (
    GROK_BOT_VM_PROFILE,
    CommandVMTransport,
    GrokBotHostAdapter,
    JsonVMReceiptStore,
    MCPVMTransport,
    MemoryVMReceiptStore,
    VMBackpressureError,
    VMExecutionReceipt,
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


class SinkReceiptStore:
    """Avoid receipt retention when stressing runtime coordination state."""

    def get(self, _key: str) -> None:
        return None

    def put(self, _receipt: Any) -> None:
        return None

    def put_if_absent(self, _receipt: Any) -> None:
        return None

    def find(self, _dispatch_id: str, _session_id: str | None = None) -> None:
        return None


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

    with pytest.raises(VMPathError, match="parent traversal"):
        VMWorkspaceMapper(tmp_path, "/cloud/workspace/../unsafe")

    missing = mapper.map_vm_path("/cloud/workspace/missing/../still-missing.txt")
    assert missing == tmp_path / "still-missing.txt"
    assert not missing.exists()


def test_workspace_mapping_resolves_symlink_escapes(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-vm-workspace.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(outside)
    mapper = VMWorkspaceMapper(tmp_path, "/workspace")

    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_host_path("link")


def test_workspace_mapping_accepts_case_variant_existing_path_on_casefolding_fs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ouroboros.integrations.vm_agent_runtime as runtime_module

    workspace = tmp_path / "CaseRoot"
    payload = workspace / "Payload"
    payload.mkdir(parents=True)

    def samefile(left: str | Path, right: str | Path) -> bool:
        return Path(left).as_posix().casefold() == Path(right).as_posix().casefold()

    monkeypatch.setattr(
        runtime_module.os.path,
        "samefile",
        samefile,
    )
    mapper = VMWorkspaceMapper(workspace, "/workspace")

    assert mapper.map_host_path(str(workspace).lower() + "/payload") == "/workspace/payload"
    assert (
        mapper.resolve_dispatch_workspace(str(workspace).lower()).as_posix().casefold()
        == str(workspace).casefold()
    )
    assert (
        mapper.resolve_artifact_path(str(workspace).lower() + "/payload").as_posix().casefold()
        == str(payload).casefold()
    )


def test_workspace_mapping_rejects_case_variant_without_samefile_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ouroboros.integrations.vm_agent_runtime as runtime_module

    workspace = tmp_path / "CaseRoot"
    workspace.mkdir()
    monkeypatch.setattr(
        runtime_module.os.path,
        "samefile",
        lambda _left, _right: False,
    )
    mapper = VMWorkspaceMapper(workspace, "/workspace")

    with pytest.raises(VMPathError, match="escapes"):
        mapper.map_host_path(str(workspace).lower() + "/payload")


def test_overlapping_host_and_vm_roots_keep_absolute_host_paths_unambiguous(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "host"
    host_root.mkdir()
    mapper = VMWorkspaceMapper(host_root, str(tmp_path))
    host_child = host_root / "src"

    assert mapper.resolve_dispatch_workspace(host_child) == host_child
    assert mapper.resolve_artifact_path(host_child) == host_child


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


def test_dispatch_workspace_checks_posix_vm_root_before_windows_host_absolute_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import ouroboros.integrations.vm_agent_runtime as runtime_module

    mapper = VMWorkspaceMapper(tmp_path, "/workspace")
    monkeypatch.setattr(runtime_module, "Path", PureWindowsPath)

    assert mapper.resolve_dispatch_workspace("/workspace/src") == tmp_path / "src"


@pytest.mark.parametrize("operation", ["host", "vm", "dispatch", "artifact"])
def test_nul_bytes_are_rejected_as_vm_path_errors(
    operation: str,
    tmp_path: Path,
) -> None:
    mapper = VMWorkspaceMapper(tmp_path, "/workspace")
    runtime = VMPersonalAgentRuntime(RecordingCommand(), workspace=mapper)

    with pytest.raises(VMPathError):
        if operation == "host":
            mapper.map_host_path("bad\x00name")
        elif operation == "vm":
            mapper.map_vm_path("/workspace/bad\x00name")
        elif operation == "dispatch":
            mapper.resolve_dispatch_workspace("/workspace/bad\x00name")
        else:
            runtime.collect_artifacts(["bad\x00name"])


@pytest.mark.parametrize("key", ["", "   ", "bad\x00key"])
def test_invalid_explicit_idempotency_keys_are_rejected(key: str) -> None:
    with pytest.raises(VMRuntimeError, match="idempotency_key"):
        VMExecutionRequest(
            dispatch_id="dispatch",
            session_id="session",
            command="echo test",
            idempotency_key=key,
        )


def test_vm_request_rejects_boolean_timeout_and_string_artifact_iterables() -> None:
    with pytest.raises(VMRuntimeError, match="timeout_seconds must be finite"):
        VMExecutionRequest(
            dispatch_id="dispatch",
            session_id="session",
            command="echo test",
            timeout_seconds=True,
        )


@pytest.mark.asyncio
async def test_execute_command_rejects_a_single_artifact_string(tmp_path: Path) -> None:
    runtime = VMPersonalAgentRuntime(
        RecordingCommand(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    with pytest.raises(VMRuntimeError, match="artifact_paths must be an iterable"):
        await runtime.execute_command(
            "pytest -q",
            dispatch_id="artifact-string",
            session_id="session",
            artifact_paths="result.json",
        )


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
async def test_host_artifact_path_is_normalized_consistently_before_and_after_dispatch(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(RecordingCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command(
        "pytest -q",
        dispatch_id="host-artifact",
        session_id="session",
        artifact_paths=(str(artifact),),
    )

    assert receipt.artifact_paths == (str(artifact),)
    assert receipt.artifacts[0].relative_path == "result.json"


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
async def test_mcp_transport_maps_host_artifacts_to_vm_paths(tmp_path: Path) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    target = RecordingMCP()
    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/cloud/workspace"),
    )

    await runtime.execute_command(
        "pytest -q",
        dispatch_id="artifact-dispatch",
        session_id="artifact-session",
        artifact_paths=(str(artifact),),
    )

    assert target.calls[0][1]["artifact_paths"] == ["/cloud/workspace/result.json"]


@pytest.mark.asyncio
async def test_mcp_transport_unwraps_internal_result_envelopes(tmp_path: Path) -> None:
    class ResultMCP:
        async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> Result[Any, str]:
            return Result.ok({"status": "completed", "exit_code": 0, "stdout": "ok"})

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(ResultMCP()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("echo test", dispatch_id="result", session_id="s")

    assert receipt.status == "completed"
    assert receipt.stdout == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_text", "expected_stdout"),
    [
        ('{"status":"completed","exit_code":0,"stdout":"json-output"}', "json-output"),
        ("plain-output", "plain-output"),
    ],
)
async def test_mcp_transport_accepts_standard_content_text_payloads(
    content_text: str,
    expected_stdout: str,
    tmp_path: Path,
) -> None:
    class ContentOnlyResult:
        def __init__(self, text: str) -> None:
            self.content = ({"type": "text", "text": text},)
            self.structured_content = None
            self.meta: dict[str, Any] = {}
            self.is_error = False

    class ContentOnlyMCP:
        async def call_tool(self, _name: str, _arguments: dict[str, Any]) -> object:
            return ContentOnlyResult(content_text)

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(ContentOnlyMCP()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("echo test", dispatch_id="content", session_id="s")

    assert receipt.status == "completed"
    assert receipt.stdout == expected_stdout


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
async def test_oversized_stderr_is_truncated_and_receipt_raw_is_bounded(tmp_path: Path) -> None:
    class VerboseCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0, "stderr": "x" * 100}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(VerboseCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_output_chars=32,
    )

    receipt = await runtime.execute_command("verbose", dispatch_id="stderr", session_id="s")

    assert len(receipt.stderr) == 32
    assert receipt.stderr_truncated is True
    assert receipt.stderr.endswith("stderr truncated]")
    assert receipt.raw["stderr"] == receipt.stderr


@pytest.mark.asyncio
async def test_unicode_provider_metadata_respects_the_utf8_receipt_ceiling(
    tmp_path: Path,
) -> None:
    class UnicodeCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "completed",
                "exit_code": 0,
                "metadata": {"debug": "🚀" * (256 * 1024)},
            }

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(UnicodeCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("unicode", dispatch_id="unicode", session_id="s")

    assert len(json.dumps(receipt.to_dict()["raw"], ensure_ascii=False).encode("utf-8")) <= (
        256 * 1024
    )


@pytest.mark.asyncio
async def test_nested_provider_metadata_is_bounded_before_receipt_persistence(
    tmp_path: Path,
) -> None:
    class VerboseCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "completed",
                "exit_code": 0,
                "metadata": {"debug": "x" * (512 * 1024)},
            }

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(VerboseCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verbose", dispatch_id="metadata", session_id="s")

    encoded = json.dumps(receipt.to_dict()["raw"])
    assert len(encoded) <= 256 * 1024
    assert receipt.raw["metadata"]["debug"].endswith("raw payload truncated]")


@pytest.mark.asyncio
async def test_wide_nested_provider_metadata_is_bounded_by_node_budget(
    tmp_path: Path,
) -> None:
    nested: dict[str, Any] = {"leaf": "value"}
    for _ in range(8):
        nested = {str(index): nested for index in range(64)}

    class VerboseCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0, "metadata": nested}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(VerboseCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("wide", dispatch_id="wide", session_id="s")

    encoded = json.dumps(receipt.to_dict()["raw"])
    assert len(encoded) <= 256 * 1024


@pytest.mark.asyncio
async def test_command_error_payload_is_failed_instead_of_defaulting_to_success(
    tmp_path: Path,
) -> None:
    class RejectingCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"error": "permission denied"}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(RejectingCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("private command", dispatch_id="error", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert receipt.error == "permission denied"


@pytest.mark.asyncio
async def test_completed_nonzero_exit_code_is_failed_instead_of_success(
    tmp_path: Path,
) -> None:
    class FailedCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 7}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(FailedCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("false", dispatch_id="exit", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert receipt.error == "VM execution exited with code 7"


@pytest.mark.asyncio
async def test_malformed_exit_code_is_failed_instead_of_success(tmp_path: Path) -> None:
    class MalformedExitCodeCommand:
        calls = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"status": "completed", "exit_code": "not-an-integer"}

    target = MalformedExitCodeCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="bad-exit", session_id="s")
    retried = await runtime.execute_command("verify", dispatch_id="bad-exit", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert "invalid VM response" in (receipt.error or "")
    assert retried == receipt
    assert target.calls == 1


@pytest.mark.asyncio
async def test_malformed_artifact_container_is_failed_instead_of_ignored(tmp_path: Path) -> None:
    class MalformedArtifactCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0, "artifacts": {"path": "../escape"}}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(MalformedArtifactCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="bad-artifacts", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert "invalid VM response" in (receipt.error or "")


def test_invalid_output_limit_is_rejected_as_runtime_input(tmp_path: Path) -> None:
    with pytest.raises(VMRuntimeError, match="positive integer"):
        VMPersonalAgentRuntime(
            RecordingCommand(),
            workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
            max_output_chars=True,
        )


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
async def test_unique_dispatch_stress_releases_idle_lock_entries(tmp_path: Path) -> None:
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(RecordingCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=SinkReceiptStore(),
        max_queue_size=512,
    )

    await asyncio.gather(
        *(
            runtime.execute_command("echo once", dispatch_id=f"stress-{index}", session_id="s")
            for index in range(512)
        )
    )

    assert runtime._locks.size == 0


@pytest.mark.asyncio
async def test_malformed_remote_artifact_response_is_stored_as_failed_receipt(
    tmp_path: Path,
) -> None:
    class MaliciousArtifactCommand:
        calls = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"status": "completed", "exit_code": 0, "artifacts": ["../escape.txt"]}

    target = MaliciousArtifactCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="bad-artifact", session_id="s")
    retried = await runtime.execute_command("verify", dispatch_id="bad-artifact", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert "invalid VM response" in (receipt.error or "")
    assert retried == receipt
    assert target.calls == 1


@pytest.mark.asyncio
async def test_duplicate_remote_artifact_does_not_consume_the_path_ceiling(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "result.txt"
    artifact.write_text("ok", encoding="utf-8")

    class EchoingTransport:
        async def execute(self, _request: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0, "artifacts": ["result.txt"]}

    runtime = VMPersonalAgentRuntime(
        EchoingTransport(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_artifact_paths=1,
    )

    receipt = await runtime.execute_command(
        "verify",
        dispatch_id="duplicate-artifact",
        session_id="s",
        artifact_paths=("result.txt",),
    )

    assert receipt.status == "completed"
    assert receipt.artifact_paths == ("result.txt",)


@pytest.mark.asyncio
async def test_raw_receipt_budget_bounds_large_scalar_and_binary_values(tmp_path: Path) -> None:
    class OversizedMetadataTransport:
        async def execute(self, _request: Any) -> dict[str, Any]:
            return {
                "status": "completed",
                "exit_code": 0,
                "metadata": {"large_integer": 10**5000, "large_bytes": b"x" * 5000},
            }

    runtime = VMPersonalAgentRuntime(
        OversizedMetadataTransport(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="raw-budget", session_id="s")

    metadata = receipt.raw["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["large_integer"] == "...[raw payload truncated]"
    assert metadata["large_bytes"].endswith("...[raw payload truncated]")
    assert len(json.dumps(receipt.raw, ensure_ascii=False).encode("utf-8")) <= 256 * 1024


@pytest.mark.asyncio
async def test_raw_receipt_budget_handles_a_giant_provider_string(tmp_path: Path) -> None:
    class GiantMetadataTransport:
        async def execute(self, _request: Any) -> dict[str, Any]:
            return {
                "status": "completed",
                "exit_code": 0,
                "metadata": {"debug": "x" * (2 * 1024 * 1024)},
            }

    runtime = VMPersonalAgentRuntime(
        GiantMetadataTransport(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="giant-raw", session_id="s")

    metadata = receipt.raw["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["debug"].endswith("...[raw payload truncated]")
    assert len(json.dumps(receipt.raw, ensure_ascii=False).encode("utf-8")) <= 256 * 1024


def test_reloaded_receipt_raw_payload_is_bounded_before_exposure(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    receipt = VMExecutionReceipt(
        dispatch_id="raw-reload",
        session_id="session",
        idempotency_key="session:raw-reload",
        status="completed",
        command="verify",
        host_workspace=str(tmp_path),
        vm_workspace="/workspace",
        timeout_seconds=30.0,
        started_at="now",
        finished_at="later",
    )
    store.put(receipt)
    path = store._path(receipt.idempotency_key)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["raw"] = {"metadata": {"debug": "x" * (512 * 1024)}}
    path.write_text(json.dumps(payload), encoding="utf-8")

    reloaded = store.get(receipt.idempotency_key)

    assert reloaded is not None
    metadata = reloaded.raw["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["debug"].endswith("...[raw payload truncated]")
    assert len(json.dumps(reloaded.raw).encode("utf-8")) <= 256 * 1024


def test_json_receipt_store_rejects_an_oversized_receipt_file(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    store._path("oversized").write_bytes(b"{" + b"x" * (2 * 1024 * 1024) + b"}")

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt"):
        store.get("oversized")


@pytest.mark.asyncio
async def test_unknown_remote_status_fails_closed(tmp_path: Path) -> None:
    class UnknownStatusCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "mystery-state", "exit_code": 0}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(UnknownStatusCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = await runtime.execute_command("verify", dispatch_id="bad-status", session_id="s")

    assert receipt.status == "failed"
    assert receipt.is_terminal is True
    assert "unsupported VM execution status" in (receipt.error or "")


@pytest.mark.asyncio
async def test_separate_runtimes_sharing_json_store_claim_a_dispatch_once(tmp_path: Path) -> None:
    class BlockingCommand:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            self.started.set()
            await self.release.wait()
            return {"status": "completed", "exit_code": 0}

    target = BlockingCommand()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    mapper = VMWorkspaceMapper(tmp_path, "/workspace")
    first = VMPersonalAgentRuntime(
        CommandVMTransport(target), workspace=mapper, receipt_store=store
    )
    second = VMPersonalAgentRuntime(
        CommandVMTransport(target), workspace=mapper, receipt_store=store
    )

    first_task = asyncio.create_task(
        first.execute_command("echo once", dispatch_id="shared", session_id="s")
    )
    await asyncio.wait_for(target.started.wait(), timeout=1)
    second_task = asyncio.create_task(
        second.execute_command("echo once", dispatch_id="shared", session_id="s")
    )
    second_result = await asyncio.wait_for(second_task, timeout=1)
    target.release.set()
    first_result = await asyncio.wait_for(first_task, timeout=1)

    assert target.calls == 1
    assert first_result.status == "completed"
    assert second_result.status == "recovery_required"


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


def test_json_receipt_claim_disappearance_fails_closed(tmp_path: Path) -> None:
    class HidingReceiptStore(JsonVMReceiptStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory)
            self.hide_receipt = False

        def get(self, key: str) -> VMExecutionReceipt | None:
            if self.hide_receipt:
                return None
            return super().get(key)

    store = HidingReceiptStore(tmp_path / "receipts")
    receipt = VMExecutionReceipt(
        dispatch_id="claim",
        session_id="s",
        idempotency_key="s:claim",
        status="running",
        command="echo claim",
        host_workspace=str(tmp_path),
        vm_workspace="/workspace",
        timeout_seconds=30.0,
        started_at="now",
    )
    store.put(receipt)
    store.hide_receipt = True

    with pytest.raises(VMRuntimeError, match="claim disappeared"):
        store.put_if_absent(receipt)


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


@pytest.mark.asyncio
async def test_retry_rejects_a_changed_timeout_but_resume_uses_persisted_timeout(
    tmp_path: Path,
) -> None:
    transport = DisconnectingTransport()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=store,
    )

    disconnected = await runtime.execute_command(
        "make verify", dispatch_id="timeout-policy", session_id="s", timeout_seconds=20
    )
    assert disconnected.status == "disconnected"

    with pytest.raises(VMRuntimeError, match="different VM request"):
        await runtime.execute_command(
            "make verify", dispatch_id="timeout-policy", session_id="s", timeout_seconds=2
        )

    assert transport.resume_calls == 0
    resumed = await runtime.resume_dispatch("timeout-policy", session_id="s")
    assert resumed.status == "completed"
    assert resumed.timeout_seconds == 20
    assert transport.resume_calls == 1


@pytest.mark.asyncio
async def test_resume_dispatch_restores_artifact_paths_from_json_receipt(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    transport = DisconnectingTransport()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    workspace = VMWorkspaceMapper(tmp_path, "/workspace")
    first_runtime = VMPersonalAgentRuntime(transport, workspace=workspace, receipt_store=store)

    disconnected = await first_runtime.execute_command(
        "make verify",
        dispatch_id="artifact-resume",
        session_id="s",
        artifact_paths=("result.json",),
    )
    assert disconnected.artifact_paths == ("result.json",)

    restarted = VMPersonalAgentRuntime(transport, workspace=workspace, receipt_store=store)
    resumed = await restarted.resume_dispatch("artifact-resume", session_id="s")

    assert resumed.artifact_paths == ("result.json",)
    assert resumed.artifacts[0].relative_path == "result.json"


@pytest.mark.asyncio
async def test_resume_dispatch_rejects_a_receipt_with_an_unapproved_vm_workspace(
    tmp_path: Path,
) -> None:
    transport = DisconnectingTransport()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    workspace = VMWorkspaceMapper(tmp_path, "/workspace")
    runtime = VMPersonalAgentRuntime(transport, workspace=workspace, receipt_store=store)

    await runtime.execute_command("make verify", dispatch_id="tampered", session_id="s")
    receipt_path = store._path("s:tampered")
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    payload["vm_workspace"] = "/outside-tenant"
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(VMPathError, match="escapes"):
        await runtime.resume_dispatch("tampered", session_id="s")
    assert transport.resume_calls == 0


@pytest.mark.parametrize("store_kind", ["memory", "json"])
def test_find_fails_closed_for_ambiguous_dispatch_id(
    store_kind: str,
    tmp_path: Path,
) -> None:
    store = (
        MemoryVMReceiptStore()
        if store_kind == "memory"
        else JsonVMReceiptStore(tmp_path / "receipts")
    )
    target = RecordingCommand()

    async def populate() -> None:
        runtime = VMPersonalAgentRuntime(
            target, workspace=VMWorkspaceMapper(tmp_path, "/workspace"), receipt_store=store
        )
        await runtime.execute_command("echo one", dispatch_id="shared", session_id="one")
        await runtime.execute_command("echo two", dispatch_id="shared", session_id="two")

    asyncio.run(populate())

    with pytest.raises(VMRuntimeError, match="ambiguous VM receipt"):
        store.find("shared")


def test_corrupt_json_receipt_fails_closed(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    receipt_path = store._path("session:dispatch")
    receipt_path.write_text("not json", encoding="utf-8")

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt"):
        store.get("session:dispatch")


def test_json_receipt_store_rejects_symlinked_receipts(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    store._path("session:dispatch").symlink_to(outside)

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt"):
        store.get("session:dispatch")


def test_find_fails_closed_when_any_json_receipt_is_corrupt(tmp_path: Path) -> None:
    store = JsonVMReceiptStore(tmp_path / "receipts")
    (store.directory / "corrupt.json").write_text("not json", encoding="utf-8")

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt file"):
        store.find("missing")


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
    assert timed_out.recovery_required is True
    assert "recovery required" in (timed_out.error or "")
    assert recovered.status == "recovery_required"
    assert "refusing to replay" in (recovered.error or "")


@pytest.mark.asyncio
async def test_external_cancellation_persists_recovery_and_never_replays(
    tmp_path: Path,
) -> None:
    class BlockingCommand:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            self.started.set()
            await self.release.wait()
            return {"status": "completed", "exit_code": 0}

    target = BlockingCommand()
    store = JsonVMReceiptStore(tmp_path / "receipts")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=store,
    )
    task = asyncio.create_task(
        runtime.execute_command("long task", dispatch_id="cancelled", session_id="s")
    )
    await target.started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    receipt = store.get("s:cancelled")
    assert receipt is not None
    assert receipt.status == "disconnected"
    assert receipt.recovery_required is True
    assert "refusing replay" in (receipt.error or "")

    recovered = await runtime.execute_command("long task", dispatch_id="cancelled", session_id="s")
    assert recovered.status == "recovery_required"
    assert target.calls == 1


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

    running = await runtime.execute_command(
        "long task",
        dispatch_id="zombie",
        session_id="s",
        timeout_seconds=0.01,
    )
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


@pytest.mark.asyncio
async def test_burst_admission_caps_active_work_and_rejects_excess_queue(
    tmp_path: Path,
) -> None:
    class BlockingCommand:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.active = 0
            self.max_active = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.started.set()
            try:
                await self.release.wait()
                return {"status": "completed", "exit_code": 0}
            finally:
                self.active -= 1

    target = BlockingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_concurrent_executions=1,
        max_queue_size=1,
    )

    first = asyncio.create_task(
        runtime.execute_command("first", dispatch_id="first", session_id="s")
    )
    await target.started.wait()
    second = asyncio.create_task(
        runtime.execute_command("second", dispatch_id="second", session_id="s")
    )
    for _ in range(20):
        if runtime.resource_snapshot.queued_executions == 1:
            break
        await asyncio.sleep(0)

    assert runtime.resource_snapshot.active_executions == 1
    assert runtime.resource_snapshot.queued_executions == 1
    third = runtime.execute_command("third", dispatch_id="third", session_id="s")
    with pytest.raises(VMBackpressureError, match="queue is full"):
        await third

    target.release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert first_result.status == "completed"
    assert second_result.status == "completed"
    assert target.max_active == 1
    assert runtime.resource_snapshot.active_executions == 0
    assert runtime.resource_snapshot.queued_executions == 0


@pytest.mark.asyncio
async def test_burst_resource_snapshot_never_exceeds_concurrency_ceiling(tmp_path: Path) -> None:
    class YieldingCommand:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0)
                return {"status": "completed", "exit_code": 0}
            finally:
                self.active -= 1

    target = YieldingCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_concurrent_executions=3,
        max_queue_size=64,
    )

    receipts = await asyncio.gather(
        *(
            runtime.execute_command("burst", dispatch_id=f"burst-{index}", session_id="s")
            for index in range(32)
        )
    )

    assert {receipt.status for receipt in receipts} == {"completed"}
    assert target.max_active <= 3
    assert runtime.resource_snapshot.max_concurrent_executions == 3
    assert runtime.resource_snapshot.active_executions == 0
    assert runtime.resource_snapshot.queued_executions == 0


def test_artifact_collection_enforces_byte_and_count_ceilings(tmp_path: Path) -> None:
    artifact = tmp_path / "large.bin"
    artifact.write_bytes(b"0123456789")
    runtime = VMPersonalAgentRuntime(
        RecordingCommand(),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_artifact_bytes=4,
        max_artifact_paths=1,
    )

    with pytest.raises(VMPathError, match="resource ceiling"):
        runtime.collect_artifacts(["large.bin"])
    with pytest.raises(VMRuntimeError, match="more than 1 paths"):
        asyncio.run(
            runtime.execute_command(
                "verify",
                dispatch_id="too-many-artifacts",
                session_id="s",
                artifact_paths=("one", "two"),
            )
        )


@pytest.mark.asyncio
async def test_persisted_unknown_receipt_status_fails_before_resume(tmp_path: Path) -> None:
    class ResumeProbe:
        def __init__(self) -> None:
            self.resume_calls = 0

        async def resume(self, _request: Any, _execution_id: str) -> Any:
            self.resume_calls += 1
            return {"status": "completed", "exit_code": 0}

    store = JsonVMReceiptStore(tmp_path / "receipts")
    store.put(
        VMExecutionReceipt(
            dispatch_id="dispatch-status",
            session_id="session-status",
            idempotency_key="session-status:dispatch-status",
            status="running",
            command="verify",
            host_workspace=str(tmp_path),
            vm_workspace="/workspace",
            timeout_seconds=30.0,
            execution_id="remote-status",
            started_at="now",
        )
    )
    receipt_path = store._path("session-status:dispatch-status")
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    payload["status"] = "mystery-state"
    receipt_path.write_text(json.dumps(payload), encoding="utf-8")

    transport = ResumeProbe()
    runtime = VMPersonalAgentRuntime(
        transport,
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=store,
    )

    with pytest.raises(VMRuntimeError, match="corrupt VM receipt"):
        await runtime.resume_dispatch("dispatch-status", session_id="session-status")
    assert transport.resume_calls == 0
