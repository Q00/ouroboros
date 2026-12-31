"""Round 15 regression and bounded-latency coverage for the VM runtime."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ouroboros.integrations import (
    CommandVMTransport,
    JsonVMReceiptStore,
    VMExecutionRequest,
    VMPersonalAgentRuntime,
    VMWorkspaceMapper,
)


class CompletedCommand:
    async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "completed", "exit_code": 0}


def test_provider_artifacts_do_not_change_replay_identity(tmp_path: Path) -> None:
    artifact = tmp_path / "provider.txt"
    artifact.write_text("provider output", encoding="utf-8")

    class ProviderArtifactCommand:
        calls = 0

        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {
                "status": "completed",
                "exit_code": 0,
                "artifacts": ["provider.txt"],
            }

    target = ProviderArtifactCommand()
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(target),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    first = asyncio.run(runtime.execute_command("verify", dispatch_id="provider", session_id="s"))
    second = asyncio.run(runtime.execute_command("verify", dispatch_id="provider", session_id="s"))

    assert first == second
    assert first.artifact_paths == ()
    assert first.artifacts[0].relative_path == "provider.txt"
    assert target.calls == 1


def test_resume_recollects_provider_artifacts_from_the_running_receipt(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "provider.txt"
    artifact.write_text("provider output", encoding="utf-8")

    class ResumableProviderArtifactCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {
                "status": "running",
                "execution_id": "remote-provider-artifact",
                "artifacts": ["provider.txt"],
            }

        async def resume_execution(self, _execution_id: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "completed", "exit_code": 0}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(ResumableProviderArtifactCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    running = asyncio.run(runtime.execute_command("verify", dispatch_id="provider", session_id="s"))
    resumed = asyncio.run(runtime.resume_dispatch("provider", session_id="s"))

    assert running.artifacts[0].relative_path == "provider.txt"
    assert resumed.status == "completed"
    assert resumed.artifacts[0].relative_path == "provider.txt"


def test_vm_receipt_replace_failure_preserves_previous_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ouroboros.integrations.vm_agent_runtime as runtime_module

    store = JsonVMReceiptStore(tmp_path / "receipts")

    class RunningCommand:
        async def execute_command(self, _command: str, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "running", "execution_id": "remote-partial"}

    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(RunningCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=store,
    )
    existing = asyncio.run(runtime.execute_command("verify", dispatch_id="partial", session_id="s"))

    def fail_replace(_source: str, _destination: str) -> None:
        raise OSError("simulated publish crash")

    monkeypatch.setattr(runtime_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated publish crash"):
        store.put(replace(existing, error="updated"))

    assert store.get(existing.idempotency_key) == existing
    assert not tuple(store.directory.glob(".receipt-*.tmp"))


def test_vm_request_materializes_one_shot_artifact_iterables() -> None:
    request = VMExecutionRequest(
        dispatch_id="dispatch",
        session_id="session",
        command="verify",
        artifact_paths=iter(("result.json",)),
    )

    assert request.artifact_paths == ("result.json",)


def test_duplicate_artifacts_are_hashed_once_and_recorded_once(tmp_path: Path) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(CompletedCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
    )

    receipt = asyncio.run(
        runtime.execute_command(
            "verify",
            dispatch_id="duplicate-artifact",
            session_id="session",
            artifact_paths=("result.json", "result.json"),
        )
    )

    assert receipt.artifact_paths == ("result.json",)
    assert len(receipt.artifacts) == 1


def test_host_and_vm_artifact_aliases_are_hashed_once(tmp_path: Path) -> None:
    artifact = tmp_path / "result.json"
    artifact.write_text('{"ok": true}', encoding="utf-8")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(CompletedCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        max_artifact_paths=1,
    )

    receipt = asyncio.run(
        runtime.execute_command(
            "verify",
            dispatch_id="aliased-artifact",
            session_id="session",
            artifact_paths=("result.json", "/workspace/result.json"),
        )
    )

    assert receipt.artifact_paths == ("result.json",)
    assert len(receipt.artifacts) == 1


class CountingReceiptStore(JsonVMReceiptStore):
    def __init__(self, directory: Path) -> None:
        self.index_builds = 0
        super().__init__(directory)

    def _build_find_index(self, directory_mtime_ns: int) -> None:
        self.index_builds += 1
        super()._build_find_index(directory_mtime_ns)


def test_json_receipt_find_warms_a_bounded_lookup_index(tmp_path: Path) -> None:
    store = CountingReceiptStore(tmp_path / "receipts")
    runtime = VMPersonalAgentRuntime(
        CommandVMTransport(CompletedCommand()),
        workspace=VMWorkspaceMapper(tmp_path, "/workspace"),
        receipt_store=store,
    )

    async def populate() -> None:
        for index in range(48):
            await runtime.execute_command(
                "verify",
                dispatch_id=f"dispatch-{index}",
                session_id="session",
            )

    asyncio.run(populate())
    assert store.find("dispatch-47", "session") is not None
    for _ in range(100):
        assert store.find("dispatch-47", "session") is not None

    assert store.index_builds == 1
