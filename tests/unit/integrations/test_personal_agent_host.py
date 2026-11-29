"""Unit tests for the platform-neutral personal-agent host contract."""

from __future__ import annotations

import asyncio

import pytest

from ouroboros.integrations.personal_agent_host import (
    HostAdapterError,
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
