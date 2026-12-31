"""Unit tests for the platform-neutral personal-agent host contract."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import pytest

from ouroboros.core.types import Result
from ouroboros.integrations.personal_agent_host import (
    HostAdapterError,
    HostExecutionReceipt,
    HostSubmissionError,
    JsonHostReceiptStore,
    MCPToolTransport,
    PersonalAgentHostAdapter,
    normalize_tool_response,
    parse_explicit_invocation,
)


@pytest.mark.asyncio
async def test_start_lock_pool_releases_unique_request_keys() -> None:
    calls = 0

    async def call_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "meta": {
                "job_id": f"job-{calls}",
                "auto_session_id": f"auto-{calls}",
                "runtime_backend": "host",
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    await asyncio.gather(*(adapter.start(f"/ouroboros request-{index}") for index in range(128)))

    assert adapter._start_locks.size == 0


def test_ordinary_messages_are_not_claimed() -> None:
    assert parse_explicit_invocation("please remember this for later") is None
    assert parse_explicit_invocation("a sentence containing /ouroboros midway") is None


@pytest.mark.asyncio
async def test_receipt_namespace_includes_host_identity(tmp_path: Path) -> None:
    calls: list[str] = []

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        assert name == "ouroboros_start_auto"
        calls.append(name)
        host = "personal" if len(calls) == 1 else "grok"
        return {
            "meta": {
                "job_id": f"job-{host}",
                "auto_session_id": f"auto-{host}",
                "runtime_backend": "host",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    personal = PersonalAgentHostAdapter(call_tool, host_name="personal", receipt_store=store)
    grok = PersonalAgentHostAdapter(call_tool, host_name="grok_bot", receipt_store=store)

    first = await personal.start("/ouroboros same request", host_session_id="session")
    second = await grok.start("/ouroboros same request", host_session_id="session")

    assert first is not None and second is not None
    assert first.host_name == "personal"
    assert second.host_name == "grok_bot"
    assert first.job_id != second.job_id
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_host_receipt_replace_failure_preserves_previous_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ouroboros.integrations.personal_agent_host as host_module

    async def call_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {
            "meta": {
                "job_id": "job-partial",
                "auto_session_id": "auto-partial",
                "runtime_backend": "host",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    receipt = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros partial write", host_session_id="partial"
    )
    assert receipt is not None

    def fail_replace(_source: str, _destination: str) -> None:
        raise OSError("simulated publish crash")

    monkeypatch.setattr(host_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated publish crash"):
        store.put(receipt.start_key, receipt)

    assert store.get(receipt.start_key) == receipt
    assert not tuple(store.directory.glob(".host-receipt-*.tmp"))


def test_host_receipt_write_is_bounded(tmp_path: Path) -> None:
    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    invocation = parse_explicit_invocation("/ouroboros bounded", host_session_id="session")
    assert invocation is not None
    receipt = HostExecutionReceipt(
        host_name="personal",
        invocation=invocation,
        auto_session_id="auto",
        job_id="job",
        status="queued",
        start_key="key",
        state={"large": "x" * (2 * 1024 * 1024)},
    )

    with pytest.raises(HostAdapterError, match="resource ceiling"):
        store.put("key", replace(receipt, start_key="key"))


def test_explicit_goal_preserves_the_full_user_payload() -> None:
    invocation = parse_explicit_invocation(
        "  /ouroboros   refactor the payment boundary\nwhile preserving recovery  ",
        host_session_id="grok-session-7",
    )

    assert invocation is not None
    assert invocation.explicit is True
    assert invocation.goal == "refactor the payment boundary\nwhile preserving recovery"
    assert invocation.host_session_id == "grok-session-7"
    assert invocation.resume_auto_session_id is None
    assert invocation.request_id.startswith("hostreq_")


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("/ouroboros resume auto_123", "auto_123"),
        ("ooo auto --resume auto_456", "auto_456"),
        ("/ouroboros --resume=auto_789", "auto_789"),
    ],
)
def test_resume_forms_are_explicit_and_structured(message: str, expected: str) -> None:
    invocation = parse_explicit_invocation(message)

    assert invocation is not None
    assert invocation.goal is None
    assert invocation.resume_auto_session_id == expected
    assert invocation.is_resume


@pytest.mark.parametrize(
    "message",
    [
        "/ouroboros",
        "/ouroboros resume",
        "/ouroboros resume one two",
        "ooo auto --resume=",
    ],
)
def test_malformed_explicit_invocations_fail_closed(message: str) -> None:
    with pytest.raises(HostAdapterError):
        parse_explicit_invocation(message)


def test_negotiation_reports_missing_public_tools() -> None:
    adapter = PersonalAgentHostAdapter(lambda _name, _arguments: None)

    result = adapter.negotiate(["ouroboros_start_auto", "ouroboros_job_wait"])

    assert result.checked is True
    assert result.supported is False
    assert result.missing_tools == (
        "ouroboros_job_result",
        "ouroboros_submit_fanout_results",
    )
    assert result.explicit_invocation_only is True
    assert result.runtime_backend == "host"


def test_unknown_tool_inventory_does_not_claim_support() -> None:
    adapter = PersonalAgentHostAdapter(lambda _name, _arguments: None)

    result = adapter.negotiate(None)

    assert result.checked is False
    assert result.supported is False
    assert result.missing_tools == ()


def test_wire_response_normalization_preserves_structured_content() -> None:
    response = normalize_tool_response(
        "ouroboros_start_auto",
        {
            "content": [{"type": "text", "text": "started"}],
            "isError": False,
            "meta": {"status": "queued"},
            "structuredContent": {"job_id": "job_1"},
        },
    )

    assert response.text == "started"
    assert response.payload == {"status": "queued", "job_id": "job_1"}


def test_wire_response_normalization_parses_json_text_content_without_structured_content() -> None:
    response = normalize_tool_response(
        "ouroboros_start_auto",
        {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"status": "queued", "job_id": "job-text"}),
                }
            ],
            "isError": False,
        },
    )

    assert response.text
    assert response.payload == {"status": "queued", "job_id": "job-text"}


def test_restored_terminal_status_overrides_a_stale_non_terminal_flag() -> None:
    receipt = HostExecutionReceipt.from_dict(
        {
            "host": "personal_agent",
            "request": {
                "request_id": "req-1",
                "host_session_id": "session-1",
                "raw_message": "/ouroboros verify",
                "command_prefix": "/ouroboros",
                "goal": "verify",
                "explicit": True,
            },
            "auto_session_id": "auto-1",
            "job_id": "job-1",
            "status": "completed",
            "is_terminal": False,
            "result_available": True,
        }
    )

    assert receipt.is_terminal is True


@pytest.mark.parametrize(
    "payload",
    ["{malformed", "[]", {"structuredContent": ["not an object"]}, {"unknown": True}],
)
def test_malformed_mcp_payloads_fail_closed(payload: object) -> None:
    with pytest.raises(HostAdapterError):
        normalize_tool_response("ouroboros_job_wait", payload)


@pytest.mark.asyncio
async def test_mcp_transport_wraps_an_async_tool_object() -> None:
    class Target:
        async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
            return {"name": name, "arguments": arguments}

    response = await MCPToolTransport(Target()).call_tool("tool", {"value": 1})

    assert response == {"name": "tool", "arguments": {"value": 1}}


@pytest.mark.asyncio
async def test_adapter_rejects_a_non_host_runtime_before_claiming_execution() -> None:
    async def call_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {
            "meta": {
                "job_id": "job_1",
                "auto_session_id": "auto_1",
                "runtime_backend": "grok",
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)

    with pytest.raises(HostAdapterError, match="expected host runtime"):
        await adapter.start("/ouroboros do work")


@pytest.mark.asyncio
async def test_json_receipt_store_prevents_a_duplicate_start_after_host_restart(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-persisted",
                    "auto_session_id": "auto-persisted",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        assert name == "ouroboros_job_wait"
        return {
            "meta": {
                "job_id": "job-persisted",
                "auto_session_id": "auto-persisted",
                "runtime_backend": "host",
                "status": "running",
                "cursor": 4,
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first_adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    first = await first_adapter.start(
        "/ouroboros persist this request",
        host_session_id="conversation-1",
        cwd="/workspace",
    )
    assert first is not None
    await first_adapter.wait(first)

    second = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros persist this request",
        host_session_id="conversation-1",
        cwd="/workspace",
    )

    assert second is not None
    assert second.cursor == 4
    assert calls == 2


@pytest.mark.asyncio
async def test_json_store_reserves_start_before_two_adapters_can_call_tool(
    tmp_path: Path,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        entered.set()
        await release.wait()
        return {
            "meta": {
                "job_id": "job-once",
                "auto_session_id": "auto-once",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first_adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    second_adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    first_task = asyncio.create_task(
        first_adapter.start("/ouroboros reserve this request", host_session_id="shared")
    )
    await entered.wait()
    second_task = asyncio.create_task(
        second_adapter.start("/ouroboros reserve this request", host_session_id="shared")
    )
    await asyncio.sleep(0)
    assert calls == 1

    release.set()
    first, second = await asyncio.gather(first_task, second_task)

    assert first is not None
    assert second == first
    assert calls == 1


@pytest.mark.asyncio
async def test_sparse_equal_cursor_snapshot_keeps_newer_pending_dispatch(
    tmp_path: Path,
) -> None:
    pending = {
        "dispatch_id": "dispatch-sparse",
        "fanout_id": "fanout-sparse",
        "session_id": "auto-sparse",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "run it", "context": {}}],
    }
    waits = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal waits
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-sparse",
                    "auto_session_id": "auto-sparse",
                    "runtime_backend": "host",
                    "status": "queued",
                    "cursor": 0,
                }
            }
        waits += 1
        if waits == 1:
            return {
                "meta": {
                    "job_id": "job-sparse",
                    "auto_session_id": "auto-sparse",
                    "status": "running",
                    "cursor": 2,
                    "pending_host_dispatches": [pending],
                }
            }
        return {
            "meta": {
                "job_id": "job-sparse",
                "auto_session_id": "auto-sparse",
                "status": "running",
                "cursor": 2,
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    initial = await adapter.start("/ouroboros preserve sparse work", host_session_id="sparse")
    assert initial is not None
    newest = await adapter.wait(initial)
    repeated = await adapter.wait(initial)

    assert newest.cursor == 2
    assert [item.dispatch_id for item in repeated.pending_host_dispatches] == ["dispatch-sparse"]


@pytest.mark.asyncio
async def test_lifecycle_snapshot_rejects_a_foreign_job_identity() -> None:
    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-owned",
                    "auto_session_id": "auto-owned",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        return {
            "meta": {
                "job_id": "job-foreign",
                "auto_session_id": "auto-owned",
                "status": "completed",
                "is_terminal": True,
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros reject foreign lifecycle state")
    assert receipt is not None

    with pytest.raises(HostAdapterError, match="job_id does not match"):
        await adapter.wait(receipt)


@pytest.mark.asyncio
async def test_equal_cursor_terminal_snapshot_keeps_persisted_evidence() -> None:
    waits = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal waits
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-terminal-merge",
                    "auto_session_id": "auto-terminal-merge",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        waits += 1
        if waits == 1:
            return {
                "meta": {
                    "job_id": "job-terminal-merge",
                    "auto_session_id": "auto-terminal-merge",
                    "status": "completed",
                    "cursor": 2,
                    "is_terminal": True,
                    "result_available": True,
                    "verification": {"passed": True},
                }
            }
        return {
            "meta": {
                "job_id": "job-terminal-merge",
                "auto_session_id": "auto-terminal-merge",
                "status": "completed",
                "cursor": 2,
                "is_terminal": True,
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    initial = await adapter.start("/ouroboros preserve terminal evidence")
    assert initial is not None
    terminal = await adapter.wait(initial)
    stale = await adapter.wait(initial)

    assert terminal.verification == {"passed": True}
    assert stale.verification == {"passed": True}
    assert stale.result_available is True


@pytest.mark.asyncio
async def test_submit_intent_blocks_replay_after_store_failure_after_acceptance(
    tmp_path: Path,
) -> None:
    pending = {
        "dispatch_id": "dispatch-submit-crash",
        "fanout_id": "fanout-submit-crash",
        "session_id": "auto-submit-crash",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "run it", "context": {}}],
    }

    class CrashAfterAcceptanceStore(JsonHostReceiptStore):
        def __init__(self, directory: Path) -> None:
            super().__init__(directory)
            self.put_calls = 0
            self.fail_on: int | None = None

        def put_merged(
            self,
            key: str,
            incoming: HostExecutionReceipt,
            acknowledged_dispatch_id: str | None = None,
        ) -> HostExecutionReceipt:
            self.put_calls += 1
            if self.fail_on == self.put_calls:
                raise OSError("simulated crash after remote acceptance")
            return super().put_merged(key, incoming, acknowledged_dispatch_id)

    calls: list[str] = []

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        calls.append(name)
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-submit-crash",
                    "auto_session_id": "auto-submit-crash",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        if name == "ouroboros_job_wait":
            return {
                "meta": {
                    "job_id": "job-submit-crash",
                    "auto_session_id": "auto-submit-crash",
                    "status": "running",
                    "cursor": 1,
                    "pending_host_dispatches": [pending],
                }
            }
        assert name == "ouroboros_submit_fanout_results"
        return {"meta": {"status": "complete", "job_id": "job-submit-crash"}}

    store = CrashAfterAcceptanceStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    receipt = await adapter.start("/ouroboros submit once", host_session_id="submit-crash")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    dispatch = waiting.pending_host_dispatches[0]
    store.fail_on = store.put_calls + 1

    with pytest.raises(OSError, match="simulated crash"):
        await adapter.submit_dispatch(waiting, dispatch, {"result": "done"})

    restored = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros submit once", host_session_id="submit-crash"
    )
    assert restored is not None
    with pytest.raises(HostSubmissionError, match="unknown submission outcome"):
        await PersonalAgentHostAdapter(call_tool, receipt_store=store).submit_dispatch(
            restored, dispatch, {"result": "done"}
        )
    assert calls.count("ouroboros_submit_fanout_results") == 1


@pytest.mark.asyncio
async def test_rejected_submission_can_retry_when_dispatch_remains_pending(
    tmp_path: Path,
) -> None:
    pending = {
        "dispatch_id": "dispatch-retry-rejected",
        "fanout_id": "fanout-retry-rejected",
        "session_id": "auto-retry-rejected",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "run it", "context": {}}],
    }
    submissions = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal submissions
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-retry-rejected",
                    "auto_session_id": "auto-retry-rejected",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        if name == "ouroboros_job_wait":
            return {
                "meta": {
                    "job_id": "job-retry-rejected",
                    "auto_session_id": "auto-retry-rejected",
                    "status": "running",
                    "cursor": 1,
                    "pending_host_dispatches": [pending],
                }
            }
        submissions += 1
        return {
            "meta": {
                "status": "partial" if submissions == 1 else "complete",
                "job_id": "job-retry-rejected",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    receipt = await adapter.start("/ouroboros retry a rejected submission", host_session_id="retry")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    dispatch = waiting.pending_host_dispatches[0]

    with pytest.raises(HostSubmissionError, match="partial"):
        await adapter.submit_dispatch(waiting, dispatch, {"result": "first"})

    restored = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros retry a rejected submission", host_session_id="retry"
    )
    assert restored is not None
    assert restored.last_submission["status"] == "partial"
    retried = await PersonalAgentHostAdapter(call_tool, receipt_store=store).submit_dispatch(
        restored, dispatch, {"result": "second"}
    )

    assert retried.last_submission["status"] == "complete"
    assert submissions == 2


def test_json_store_rejects_symlinked_receipt_reads(tmp_path: Path) -> None:
    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    store._path("receipt-key").symlink_to(outside)

    with pytest.raises(HostAdapterError, match="corrupt host receipt"):
        store.get("receipt-key")


def test_json_store_rejects_an_oversized_receipt_file(tmp_path: Path) -> None:
    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    store._path("oversized").write_bytes(b"{" + b"x" * (2 * 1024 * 1024) + b"}")

    with pytest.raises(HostAdapterError, match="corrupt host receipt"):
        store.get("oversized")


@pytest.mark.asyncio
async def test_json_host_receipt_store_rejects_a_symlinked_receipt_directory(
    tmp_path: Path,
) -> None:
    async def call_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {
            "meta": {
                "job_id": "job-parent-link",
                "auto_session_id": "auto-parent-link",
                "runtime_backend": "host",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "receipts")
    receipt = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros parent link", host_session_id="parent-link"
    )
    assert receipt is not None
    path = store._path(receipt.start_key)
    original = tmp_path / "original-receipts"
    outside = tmp_path / "outside-receipts"
    outside.mkdir()
    (outside / path.name).write_bytes(path.read_bytes())
    store.directory.rename(original)
    store.directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(HostAdapterError, match="corrupt host receipt"):
        store.get(receipt.start_key)


@pytest.mark.asyncio
async def test_explicit_start_rejection_releases_the_reservation_for_retry(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        if calls == 1:
            return {
                "isError": True,
                "content": [{"type": "text", "text": "temporary rejection"}],
            }
        return {
            "meta": {
                "job_id": "job-retry",
                "auto_session_id": "auto-retry",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    with pytest.raises(HostAdapterError, match="temporary rejection"):
        await adapter.start("/ouroboros retry this request", host_session_id="retry")

    receipt = await adapter.start("/ouroboros retry this request", host_session_id="retry")

    assert receipt is not None
    assert receipt.job_id == "job-retry"
    assert calls == 2


@pytest.mark.asyncio
async def test_transport_start_failure_releases_the_reservation_for_retry(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        if calls == 1:
            raise ConnectionError("host disconnected before start_auto completed")
        return {
            "meta": {
                "job_id": "job-transport-retry",
                "auto_session_id": "auto-transport-retry",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    with pytest.raises(HostAdapterError, match="host tool call failed"):
        await adapter.start("/ouroboros retry after transport failure", host_session_id="transport")

    receipt = await adapter.start(
        "/ouroboros retry after transport failure", host_session_id="transport"
    )

    assert receipt is not None
    assert receipt.job_id == "job-transport-retry"
    assert calls == 2


@pytest.mark.asyncio
async def test_backend_negotiation_failure_releases_the_reservation_for_retry(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        return {
            "meta": {
                "job_id": f"job-{calls}",
                "auto_session_id": f"auto-{calls}",
                "runtime_backend": "vm" if calls == 1 else "host",
                "status": "queued",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    adapter = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    with pytest.raises(HostAdapterError, match="expected host runtime"):
        await adapter.start("/ouroboros backend retry", host_session_id="backend")

    receipt = await adapter.start("/ouroboros backend retry", host_session_id="backend")

    assert receipt is not None
    assert receipt.job_id == "job-2"
    assert calls == 2


@pytest.mark.asyncio
async def test_invalid_start_response_is_durable_across_a_fresh_adapter_retry(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        return {
            "meta": {
                "job_id": "job-without-session",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    with pytest.raises(HostAdapterError, match="missing required auto_session_id"):
        await first.start("/ouroboros preserve an unusable start", host_session_id="missing")

    second = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    recovered = await second.start(
        "/ouroboros preserve an unusable start", host_session_id="missing"
    )

    assert recovered is not None
    assert recovered.status == "recovery_required"
    assert recovered.failure["kind"] == "invalid_start_auto_response"
    assert recovered.auto_session_id.startswith("unknown-start-")
    assert calls == 1


@pytest.mark.asyncio
async def test_oversized_invalid_start_response_resolves_the_reservation(
    tmp_path: Path,
) -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        return {
            "meta": {
                "job_id": "job-oversized-invalid",
                "auto_session_id": "auto-oversized-invalid",
                "runtime_backend": "host",
                "status": "queued",
                "diagnostic": "x" * (2 * 1024 * 1024),
            }
        }

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    with pytest.raises(HostAdapterError, match="host receipt exceeds the resource ceiling"):
        await first.start("/ouroboros preserve oversized invalid start", host_session_id="large")

    second = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    recovered = await second.start(
        "/ouroboros preserve oversized invalid start", host_session_id="large"
    )

    assert recovered is not None
    assert recovered.status == "recovery_required"
    assert recovered.state["start_auto_response"] == (
        "payload validation failed; inspect the live start outcome"
    )
    assert calls == 1


@pytest.mark.asyncio
async def test_start_supports_a_legacy_receipt_store_without_atomic_claim() -> None:
    class LegacyReceiptStore:
        def __init__(self) -> None:
            self.receipts: dict[str, object] = {}

        def get(self, key: str) -> object:
            return self.receipts.get(key)

        def put(self, key: str, receipt: object) -> None:
            self.receipts[key] = receipt

    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        assert name == "ouroboros_start_auto"
        calls += 1
        return {
            "meta": {
                "job_id": "job-legacy",
                "auto_session_id": "auto-legacy",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    store = LegacyReceiptStore()
    first = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros preserve the old store contract",
        host_session_id="legacy-session",
    )
    second = await PersonalAgentHostAdapter(call_tool, receipt_store=store).start(
        "/ouroboros preserve the old store contract",
        host_session_id="legacy-session",
    )

    assert first is not None
    assert second == first
    assert calls == 1


@pytest.mark.asyncio
async def test_lifecycle_flags_reject_string_values_instead_of_coercing_them() -> None:
    async def call_tool(_name: str, _arguments: dict[str, object]) -> dict[str, object]:
        return {
            "meta": {
                "job_id": "job-flags",
                "auto_session_id": "auto-flags",
                "runtime_backend": "host",
                "status": "queued",
                "is_terminal": "false",
            }
        }

    with pytest.raises(HostAdapterError, match="is_terminal must be a boolean"):
        await PersonalAgentHostAdapter(call_tool).start("/ouroboros validate lifecycle flags")


@pytest.mark.asyncio
async def test_cursor_rejects_ambiguous_wire_values_instead_of_silently_resetting() -> None:
    calls: list[str] = []

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        calls.append(name)
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-cursor",
                    "auto_session_id": "auto-cursor",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        return {"meta": {"status": "running", "cursor": "2"}}

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros validate cursor")
    assert receipt is not None

    with pytest.raises(HostAdapterError, match="cursor must be a non-negative integer"):
        await adapter.wait(receipt)

    assert calls == ["ouroboros_start_auto", "ouroboros_job_wait"]


@pytest.mark.asyncio
async def test_host_transport_unwraps_internal_result_envelopes() -> None:
    response = normalize_tool_response(
        "ouroboros_start_auto",
        Result.ok(
            {
                "meta": {
                    "job_id": "job-result",
                    "auto_session_id": "auto-result",
                    "runtime_backend": "host",
                }
            }
        ),
    )

    assert response.payload["job_id"] == "job-result"


@pytest.mark.asyncio
async def test_sparse_wait_snapshot_preserves_pending_dispatch_and_cursor() -> None:
    pending = {
        "dispatch_id": "dispatch-1",
        "fanout_id": "fanout-1",
        "session_id": "auto-1",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "run it", "context": {}}],
    }
    wait_calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal wait_calls
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-1",
                    "auto_session_id": "auto-1",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        wait_calls += 1
        if wait_calls == 1:
            return {
                "meta": {
                    "job_id": "job-1",
                    "auto_session_id": "auto-1",
                    "runtime_backend": "host",
                    "status": "running",
                    "cursor": 2,
                    "pending_host_dispatches": [pending],
                }
            }
        return {
            "meta": {
                "job_id": "job-1",
                "auto_session_id": "auto-1",
                "runtime_backend": "host",
                "status": "running",
                "cursor": 1,
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros sparse polling")
    assert receipt is not None
    waiting = await adapter.wait(receipt)
    repeated = await adapter.wait(waiting)

    assert len(repeated.pending_host_dispatches) == 1
    assert repeated.pending_host_dispatches[0].dispatch_id == "dispatch-1"
    assert repeated.cursor == 2


@pytest.mark.asyncio
async def test_cancel_keeps_pending_dispatch_until_cancellation_is_terminal() -> None:
    pending = {
        "dispatch_id": "dispatch-cancel",
        "fanout_id": "fanout-cancel",
        "session_id": "auto-cancel",
        "result_correlation_key": "result-cancel",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "finish the work", "context": {}}],
    }

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-cancel",
                    "auto_session_id": "auto-cancel",
                    "runtime_backend": "host",
                    "status": "running",
                    "cursor": 1,
                    "pending_host_dispatches": [pending],
                }
            }
        assert name == "ouroboros_cancel_job"
        return {"meta": {"status": "cancellation_requested", "cursor": 1}}

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros cancel safely")
    assert receipt is not None

    cancelled = await adapter.cancel(receipt)

    assert cancelled.status == "cancellation_requested"
    assert [item.dispatch_id for item in cancelled.pending_host_dispatches] == ["dispatch-cancel"]


@pytest.mark.asyncio
async def test_json_store_does_not_regress_from_a_stale_cross_adapter_snapshot(
    tmp_path: Path,
) -> None:
    wait_calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal wait_calls
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-race",
                    "auto_session_id": "auto-race",
                    "runtime_backend": "host",
                    "status": "queued",
                    "cursor": 0,
                }
            }
        assert name == "ouroboros_job_wait"
        wait_calls += 1
        return {"meta": {"status": "running", "cursor": 2 if wait_calls == 1 else 1}}

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    second = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    receipt = await first.start("/ouroboros protect lifecycle state", host_session_id="race")
    assert receipt is not None
    restored = await second.start("/ouroboros protect lifecycle state", host_session_id="race")
    assert restored == receipt

    newest = await first.wait(receipt)
    stale = await second.wait(restored)

    assert newest.cursor == 2
    assert stale.cursor == 2
    persisted = store.get(receipt.start_key)
    assert persisted is not None
    assert persisted.cursor == 2


@pytest.mark.asyncio
async def test_submission_ack_removes_dispatch_from_a_newer_cross_adapter_snapshot(
    tmp_path: Path,
) -> None:
    pending = {
        "dispatch_id": "dispatch-submit-race",
        "fanout_id": "fanout-submit-race",
        "session_id": "auto-submit-race",
        "result_correlation_key": "result",
        "submit_tool": "ouroboros_submit_fanout_results",
        "actionable": True,
        "subagents": [{"prompt": "run the worker", "context": {}}],
    }
    wait_calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal wait_calls
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-submit-race",
                    "auto_session_id": "auto-submit-race",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        if name == "ouroboros_job_wait":
            wait_calls += 1
            return {
                "meta": {
                    "status": "running",
                    "cursor": wait_calls,
                    "pending_host_dispatches": [pending],
                }
            }
        assert name == "ouroboros_submit_fanout_results"
        return {"meta": {"status": "complete"}}

    store = JsonHostReceiptStore(tmp_path / "host-receipts")
    first = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    second = PersonalAgentHostAdapter(call_tool, receipt_store=store)
    receipt = await first.start("/ouroboros protect a submitted dispatch", host_session_id="race")
    assert receipt is not None
    waiting = await first.wait(receipt)
    restored = await second.start("/ouroboros protect a submitted dispatch", host_session_id="race")
    assert restored is not None
    newer = await second.wait(restored)
    assert newer.cursor == 2

    submitted = await first.submit_dispatch(
        waiting,
        waiting.pending_host_dispatches[0],
        {"final_message": "done"},
    )

    assert submitted.pending_host_dispatches == ()
    persisted = store.get(receipt.start_key)
    assert persisted is not None
    assert persisted.pending_host_dispatches == ()
    assert persisted.last_submission["status"] == "complete"


@pytest.mark.asyncio
async def test_stale_wait_snapshot_cannot_regress_terminal_evidence() -> None:
    calls = 0

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        if name == "ouroboros_start_auto":
            return {
                "meta": {
                    "job_id": "job-terminal",
                    "auto_session_id": "auto-terminal",
                    "runtime_backend": "host",
                    "status": "queued",
                }
            }
        calls += 1
        if calls == 1:
            return {
                "meta": {
                    "status": "complete",
                    "cursor": 4,
                    "is_terminal": True,
                    "result_available": True,
                    "verification": {"passed": True},
                    "future_field": {"keep": True},
                }
            }
        return {
            "meta": {
                "status": "running",
                "cursor": 3,
                "is_terminal": False,
                "result_available": False,
                "future_field": {"new": True},
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros terminal evidence")
    assert receipt is not None
    terminal = await adapter.wait(receipt)
    stale = await adapter.wait(terminal)

    assert stale.status == "complete"
    assert stale.cursor == 4
    assert stale.is_terminal is True
    assert stale.result_available is True
    assert stale.verification == {"passed": True}
    assert stale.state["future_field"] == {"new": True}


@pytest.mark.asyncio
async def test_wait_rejects_boolean_timeout_before_calling_host() -> None:
    calls: list[str] = []

    async def call_tool(name: str, _arguments: dict[str, object]) -> dict[str, object]:
        calls.append(name)
        return {
            "meta": {
                "job_id": "job-timeout",
                "auto_session_id": "auto-timeout",
                "runtime_backend": "host",
                "status": "queued",
            }
        }

    adapter = PersonalAgentHostAdapter(call_tool)
    receipt = await adapter.start("/ouroboros timeout validation")
    assert receipt is not None

    with pytest.raises(HostAdapterError, match="timeout_seconds must be an integer"):
        await adapter.wait(receipt, timeout_seconds=True)

    assert calls == ["ouroboros_start_auto"]
