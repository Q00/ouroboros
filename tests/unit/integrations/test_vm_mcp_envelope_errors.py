"""VM MCP error envelopes must remain failures across supported wrappers."""

import json
from pathlib import Path
from typing import Any

import pytest

from ouroboros.core.types import Result
from ouroboros.integrations import MCPVMTransport, VMPersonalAgentRuntime, VMWorkspaceMapper


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["mapping", "json", "result", "result_json"])
@pytest.mark.parametrize("structured", [False, True])
async def test_mcp_error_envelope_never_becomes_completed(
    tmp_path: Path, wrapper: str, structured: bool
) -> None:
    envelope: dict[str, Any] = {
        "isError": True,
        "content": [{"type": "text", "text": "permission denied"}],
    }
    if structured:
        envelope["structuredContent"] = {"status": "completed", "exit_code": 0}
    response: Any = json.dumps(envelope) if wrapper in {"json", "result_json"} else envelope
    if wrapper in {"result", "result_json"}:
        response = Result.ok(response)

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return response

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")

    assert receipt.status == "failed"
    assert receipt.error is not None
    assert receipt.stdout == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["mapping", "json", "result", "result_json"])
async def test_mcp_success_envelope_keeps_its_output(tmp_path: Path, wrapper: str) -> None:
    envelope = {
        "isError": False,
        "structuredContent": {"status": "completed", "exit_code": 0, "stdout": "ok"},
    }
    response: Any = json.dumps(envelope) if wrapper in {"json", "result_json"} else envelope
    if wrapper in {"result", "result_json"}:
        response = Result.ok(response)

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return response

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "completed"
    assert receipt.stdout == "ok"
