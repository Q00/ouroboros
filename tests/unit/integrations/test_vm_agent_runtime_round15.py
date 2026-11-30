"""Round 15 regression and bounded-latency coverage for the VM runtime."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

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
