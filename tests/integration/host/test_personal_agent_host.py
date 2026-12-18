"""Fake-host integration for the explicit personal-agent MCP contract."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

import pytest

from ouroboros.integrations.personal_agent_host import (
    START_AUTO_TOOL,
    GrokBotHostAdapter,
    HostSubmissionError,
)
from ouroboros.integrations.vm_agent_runtime import (
    JsonVMReceiptStore,
    VMTransportDisconnected,
)


def _response(meta: dict[str, Any], *, text: str = "ok") -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "isError": False,
        "meta": deepcopy(meta),
    }


def _pending(working_directory: str = "/grok/cloud/workspace") -> dict[str, Any]:
    return {
        "dispatch_id": "fanout_dispatch_1",
        "fanout_id": "fanout_dispatch_1",
        "host_action": "spawn_subagents",
        "dispatch_mode": "host_driven",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "session_id": "auto_session_1",
        "actionable": True,
        "subagents": [
            {
                "prompt": "WORKING DIRECTORY (mandatory): do the Seed work",
                "context": {
                    "kind": "host_execution",
                    "working_directory": working_directory,
                    "session_id": "auto_session_1",
                },
            }
        ],
    }


class FakeHostTransport:
    """Deterministic stand-in for a host's MCP client and worker loop."""

    def __init__(
        self,
        *,
        working_directory: str = "/grok/cloud/workspace",
        expected_submission: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.submitted = False
        self.working_directory = working_directory
        self.expected_submission = expected_submission or {"final_message": "worker finished"}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, deepcopy(arguments)))
        if name == "ouroboros_start_auto":
            return _response(
                {
                    "job_id": "job_1",
                    "auto_session_id": "auto_session_1",
                    "session_id": "auto_session_1",
                    "status": "queued",
                    "runtime_backend": "host",
                    "cursor": 0,
                    "is_terminal": False,
                    "result_available": False,
                },
                text="Started background auto session.",
            )
        if name == "ouroboros_job_wait":
            if not self.submitted:
                return _response(
                    {
                        "job_id": "job_1",
                        "status": "running",
                        "cursor": 1,
                        "is_terminal": False,
                        "result_available": False,
                        "links": {"session_id": "auto_session_1"},
                        "pending_host_dispatches": [_pending(self.working_directory)],
                    },
                    text="A host worker is required.",
                )
            return _response(
                {
                    "job_id": "job_1",
                    "status": "completed",
                    "cursor": 2,
                    "is_terminal": True,
                    "result_available": True,
                    "links": {
                        "session_id": "auto_session_1",
                        "execution_id": "execution_1",
                    },
                    "seed": {"id": "seed_1", "path": ".ouroboros/seeds/seed_1.yaml"},
                    "execution": {"id": "execution_1", "status": "completed"},
                    "evaluation": {"status": "passed", "criteria": 3},
                    "verification": {"status": "passed", "evidence": ["pytest"]},
                },
                text="Verified.",
            )
        if name == "ouroboros_submit_fanout_results":
            assert arguments["fanout_id"] == "fanout_dispatch_1"
            assert arguments["session_id"] == "auto_session_1"
            assert arguments["correlation_key"] == "result"
            assert arguments["results"] == [{"key": "result", "content": self.expected_submission}]
            self.submitted = True
            return _response(
                {
                    "status": "complete",
                    "fanout_id": "fanout_dispatch_1",
                    "kind": "host_execution",
                },
                text="Result delivered.",
            )
        if name == "ouroboros_job_result":
            return _response(
                {
                    "job_id": "job_1",
                    "status": "completed",
                    "cursor": 2,
                    "is_terminal": True,
                    "result_available": True,
                    "links": {
                        "session_id": "auto_session_1",
                        "execution_id": "execution_1",
                    },
                    "result_payload": {
                        "seed": {"id": "seed_1"},
                        "execution": {"id": "execution_1", "status": "completed"},
                        "evaluation": {"status": "passed"},
                        "verification": {"status": "passed", "commands": ["pytest"]},
                    },
                },
                text="Final verified result.",
            )
        raise AssertionError(f"unexpected tool call: {name}")


class DelayedStartHostTransport(FakeHostTransport):
    def __init__(self) -> None:
        super().__init__()
        self.start_entered = asyncio.Event()
        self.release_start = asyncio.Event()
        self.start_calls = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == START_AUTO_TOOL:
            self.start_calls += 1
            self.start_entered.set()
            await self.release_start.wait()
        return await super().call_tool(name, arguments)


class DelayedSubmitHostTransport(FakeHostTransport):
    def __init__(self) -> None:
        super().__init__()
        self.submit_entered = asyncio.Event()
        self.release_submit = asyncio.Event()
        self.submit_calls = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "ouroboros_submit_fanout_results":
            self.submit_calls += 1
            self.submit_entered.set()
            await self.release_submit.wait()
        return await super().call_tool(name, arguments)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_grok_profile_round_trips_explicit_request_and_verification() -> None:
    fake_host = FakeHostTransport()
    adapter = GrokBotHostAdapter(fake_host)

    # The host must not let ordinary conversation reach the mutating tool.
    assert await adapter.start("Can you search my notes?", host_session_id="grok-1") is None
    assert fake_host.calls == []

    receipt = await adapter.start(
        "/ouroboros build the requested feature and verify every acceptance criterion",
        host_session_id="grok-1",
        cwd="/grok/cloud/workspace",
    )
    assert receipt is not None
    assert receipt.host_name == "grok_bot"
    assert receipt.invocation.explicit is True
    assert receipt.invocation.host_session_id == "grok-1"
    assert receipt.to_dict()["request"]["request_id"].startswith("hostreq_")
    assert receipt.auto_session_id == "auto_session_1"
    assert receipt.job_id == "job_1"
    assert fake_host.calls[0] == (
        "ouroboros_start_auto",
        {
            "goal": "build the requested feature and verify every acceptance criterion",
            "cwd": "/grok/cloud/workspace",
        },
    )

    waiting = await adapter.wait(receipt)
    assert fake_host.calls[1][1]["timeout_seconds"] == 5
    assert len(waiting.pending_host_dispatches) == 1
    dispatch = waiting.pending_host_dispatches[0]
    assert dispatch.prompt.startswith("WORKING DIRECTORY")
    assert dispatch.working_directory == "/grok/cloud/workspace"

    submitted = await adapter.submit_dispatch(
        waiting,
        dispatch,
        {"final_message": "worker finished"},
    )
    assert submitted.last_submission["status"] == "complete"

    with pytest.raises(HostSubmissionError, match="is not pending"):
        await adapter.submit_dispatch(
            waiting,
            dispatch,
            {"final_message": "worker finished"},
        )
    assert [name for name, _ in fake_host.calls].count("ouroboros_submit_fanout_results") == 1

    completed = await adapter.wait(submitted)
    assert completed.is_terminal is True
    assert completed.verification["status"] == "passed"

    final = await adapter.result(completed)
    assert final.result_response is not None
    assert final.seed["id"] == "seed_1"
    assert final.execution["status"] == "completed"
    assert final.evaluation["status"] == "passed"
    assert final.verification["commands"] == ["pytest"]
    assert final.to_dict()["resume"] == {
        "tool": "ouroboros_start_auto",
        "arguments": {"resume": "auto_session_1"},
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_stale_dispatch_submission_calls_submit_once() -> None:
    fake_host = DelayedSubmitHostTransport()
    adapter = GrokBotHostAdapter(fake_host)
    receipt = await adapter.start("/ouroboros make the change")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    dispatch = waiting.pending_host_dispatches[0]

    first_task = asyncio.create_task(
        adapter.submit_dispatch(waiting, dispatch, {"final_message": "worker finished"})
    )
    await fake_host.submit_entered.wait()
    second_task = asyncio.create_task(
        adapter.submit_dispatch(waiting, dispatch, {"final_message": "worker finished"})
    )
    fake_host.release_submit.set()

    submitted = await first_task
    with pytest.raises(HostSubmissionError, match="is not pending"):
        await second_task

    assert submitted.last_submission["status"] == "complete"
    assert fake_host.submit_calls == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_resume_uses_the_persisted_auto_session_without_new_goal() -> None:
    fake_host = FakeHostTransport()
    adapter = GrokBotHostAdapter(fake_host)

    receipt = await adapter.start("/ouroboros resume auto_session_1", host_session_id="grok-2")

    assert receipt is not None
    assert receipt.invocation.is_resume
    assert fake_host.calls[0] == (
        "ouroboros_start_auto",
        {"resume": "auto_session_1"},
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_duplicate_ouroboros_triggers_share_one_start_receipt() -> None:
    fake_host = DelayedStartHostTransport()
    adapter = GrokBotHostAdapter(fake_host)

    first_task = asyncio.create_task(
        adapter.start("/ouroboros run the verification", host_session_id="grok-duplicate")
    )
    await fake_host.start_entered.wait()
    second_task = asyncio.create_task(
        adapter.start("/ouroboros run the verification", host_session_id="grok-duplicate")
    )
    await asyncio.sleep(0)
    fake_host.release_start.set()

    first, second = await asyncio.gather(first_task, second_task)

    assert first is not None
    assert second == first
    assert fake_host.start_calls == 1
    assert [name for name, _ in fake_host.calls] == [START_AUTO_TOOL]


class FailureHostTransport(FakeHostTransport):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "ouroboros_job_wait" and self.submitted:
            self.calls.append((name, deepcopy(arguments)))
            return _response(
                {
                    "job_id": "job_1",
                    "status": "failed",
                    "cursor": 3,
                    "is_terminal": True,
                    "result_available": True,
                    "failure": {"reason_code": "host_worker_failed"},
                    "recovery": {
                        "next_step": "resume auto_session_1",
                        "action": "retry the failed dispatch",
                    },
                },
                text="Host worker failed.",
            )
        if name == "ouroboros_submit_fanout_results":
            self.calls.append((name, deepcopy(arguments)))
            self.submitted = True
            assert arguments["results"] == [{"key": "result", "undispatched": True}]
            return _response({"status": "complete", "fanout_id": "fanout_dispatch_1"})
        return await super().call_tool(name, arguments)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_undispatched_worker_failure_keeps_recovery_evidence() -> None:
    fake_host = FailureHostTransport()
    adapter = GrokBotHostAdapter(fake_host)
    receipt = await adapter.start("/ouroboros make the change", host_session_id="grok-3")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    submitted = await adapter.submit_dispatch(
        waiting,
        waiting.pending_host_dispatches[0],
        undispatched=True,
    )

    failed = await adapter.wait(submitted)
    assert failed.status == "failed"
    assert failed.failure["reason_code"] == "host_worker_failed"
    assert failed.recovery["next_step"] == "resume auto_session_1"


@pytest.mark.asyncio
async def test_invalid_content_does_not_call_submit_tool() -> None:
    fake_host = FakeHostTransport()
    adapter = GrokBotHostAdapter(fake_host)
    receipt = await adapter.start("/ouroboros make the change")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    dispatch = waiting.pending_host_dispatches[0]
    call_count = len(fake_host.calls)

    with pytest.raises(HostSubmissionError):
        await adapter.submit_dispatch(waiting, dispatch, {})

    assert len(fake_host.calls) == call_count


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stale_dispatch_correlation_token_is_rejected() -> None:
    fake_host = FakeHostTransport()
    adapter = GrokBotHostAdapter(fake_host)
    receipt = await adapter.start("/ouroboros make the change")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    dispatch = waiting.pending_host_dispatches[0]
    stale_dispatch = dispatch.__class__(
        dispatch_id=dispatch.dispatch_id,
        fanout_id=dispatch.fanout_id,
        session_id=dispatch.session_id,
        result_correlation_key="stale-token",
        submit_tool=dispatch.submit_tool,
        prompt=dispatch.prompt,
        working_directory=dispatch.working_directory,
        actionable=dispatch.actionable,
        raw=dispatch.raw,
    )
    call_count = len(fake_host.calls)

    with pytest.raises(HostSubmissionError, match="stale correlation token"):
        await adapter.submit_dispatch(waiting, stale_dispatch, {"final_message": "late"})

    assert len(fake_host.calls) == call_count


@pytest.mark.integration
@pytest.mark.asyncio
async def test_host_and_vm_journey_recovers_a_disconnected_worker_after_restart(
    tmp_path: Any,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    expected_submission = {
        "final_message": "worker recovered",
        "vm_status": "completed",
        "execution_id": "vm-execution-1",
    }
    fake_host = FakeHostTransport(
        working_directory=str(workspace),
        expected_submission=expected_submission,
    )
    host_adapter = GrokBotHostAdapter(fake_host)
    host_receipt = await host_adapter.start(
        "/ouroboros run the verification in the VM",
        host_session_id="grok-recovery",
        cwd=str(workspace),
    )
    assert host_receipt is not None
    waiting = await host_adapter.wait(host_receipt)
    dispatch = waiting.pending_host_dispatches[0]

    class DisconnectThenResume:
        def __init__(self) -> None:
            self.execute_calls = 0
            self.resume_calls = 0

        async def execute(self, _request: Any) -> Any:
            self.execute_calls += 1
            raise VMTransportDisconnected(
                "VM connection dropped after acceptance",
                execution_id="vm-execution-1",
            )

        async def resume(self, _request: Any, execution_id: str) -> Any:
            self.resume_calls += 1
            assert execution_id == "vm-execution-1"
            return {"status": "completed", "exit_code": 0, "stdout": "verified"}

    transport = DisconnectThenResume()
    vm_receipts = JsonVMReceiptStore(tmp_path / "vm-receipts")
    first_runtime = host_adapter.create_vm_runtime(
        transport,
        host_workspace=str(workspace),
        receipt_store=vm_receipts,
    )
    disconnected = await first_runtime.execute_dispatch(dispatch.to_dict())

    assert disconnected.status == "disconnected"
    assert disconnected.execution_id == "vm-execution-1"

    restarted_runtime = host_adapter.create_vm_runtime(
        transport,
        host_workspace=str(workspace),
        receipt_store=vm_receipts,
    )
    recovered = await restarted_runtime.resume_dispatch(
        dispatch.dispatch_id,
        session_id=dispatch.session_id,
    )
    assert recovered.status == "completed"
    assert recovered.stdout == "verified"

    submitted = await host_adapter.submit_dispatch(waiting, dispatch, expected_submission)
    final = await host_adapter.wait(submitted)

    assert final.is_terminal is True
    assert final.verification["status"] == "passed"
    assert transport.execute_calls == 1
    assert transport.resume_calls == 1
