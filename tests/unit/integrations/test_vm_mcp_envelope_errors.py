"""VM MCP error envelopes must remain failures across supported wrappers."""

import json
from pathlib import Path
from types import SimpleNamespace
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


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["mapping", "json", "result", "result_json"])
@pytest.mark.parametrize("source", ["content", "structured", "mixed", "multiple_texts"])
@pytest.mark.parametrize("error_key", ["isError", "is_error"])
async def test_nested_error_flag_cannot_be_masked_by_outer_success(
    tmp_path: Path, wrapper: str, source: str, error_key: str
) -> None:
    success = {"status": "completed", "exit_code": 0, "stdout": "ok"}
    inner = {**success, error_key: True}
    envelope: dict[str, Any] = {"isError": False}
    if source in {"content", "mixed", "multiple_texts"}:
        envelope["content"] = [{"type": "text", "text": json.dumps(inner)}]
    if source == "multiple_texts":
        envelope["content"].append({"type": "text", "text": json.dumps(success)})
    if source == "structured":
        envelope["structuredContent"] = inner
    if source == "mixed":
        envelope["structuredContent"] = success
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


@pytest.mark.asyncio
@pytest.mark.parametrize("error_key", ["isError", "is_error"])
async def test_nested_success_flag_does_not_mask_outer_error(
    tmp_path: Path, error_key: str
) -> None:
    envelope = {
        error_key: True,
        "content": [
            {"type": "text", "text": json.dumps({"isError": False, "status": "completed"})}
        ],
    }

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return envelope

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["content", "structured", "mixed"])
async def test_nested_false_error_flags_allow_success(tmp_path: Path, source: str) -> None:
    success = {"is_error": False, "status": "completed", "exit_code": 0, "stdout": "ok"}
    envelope: dict[str, Any] = {"isError": False, "is_error": False}
    if source in {"content", "mixed"}:
        envelope["content"] = [{"type": "text", "text": json.dumps(success)}]
    if source in {"structured", "mixed"}:
        envelope["structuredContent"] = success

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return envelope

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "completed"
    assert receipt.stdout == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "envelope",
    [
        {"isError": False, "is_error": True, "status": "completed"},
        {"isError": True, "is_error": False, "status": "completed"},
        {
            "isError": False,
            "meta": {"is_error": True},
            "structuredContent": {"status": "completed"},
        },
    ],
)
async def test_conflicting_error_aliases_fail_closed(
    tmp_path: Path, envelope: dict[str, Any]
) -> None:
    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return envelope

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_one_shot_content_preserves_error_and_success(tmp_path: Path, failed: bool) -> None:
    payload = {"status": "completed", "exit_code": 0, "stdout": "ok", "isError": failed}

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return {"isError": False, "content": iter([{"type": "text", "text": json.dumps(payload)}])}

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == ("failed" if failed else "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("one_shot", [False, True])
@pytest.mark.parametrize("key", ["structured_content", "structuredContent"])
async def test_object_preserves_structured_output_over_text(
    tmp_path: Path, one_shot: bool, key: str
) -> None:
    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        items = [{"type": "text", "text": "fallback text"}]
        return SimpleNamespace(
            content=iter(items) if one_shot else items,
            is_error=False,
            **{key: {"status": "completed", "stdout": "structured output"}},
        )

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "completed"
    assert receipt.stdout == "structured output"


@pytest.mark.asyncio
@pytest.mark.parametrize("one_shot", [False, True])
@pytest.mark.parametrize("error_in_camel", [False, True])
async def test_structured_aliases_cannot_hide_each_others_errors(
    tmp_path: Path, one_shot: bool, error_in_camel: bool
) -> None:
    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        items = [{"type": "text", "text": "fallback text"}]
        return SimpleNamespace(
            content=iter(items) if one_shot else items,
            structured_content={"status": "completed", "is_error": not error_in_camel},
            structuredContent={"status": "completed", "isError": error_in_camel},
        )

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "failed"


@pytest.mark.asyncio
async def test_single_cursor_iterable_cannot_hide_prior_error(tmp_path: Path) -> None:
    from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult

    class SingleCursor:
        def __init__(self) -> None:
            self.cursor = iter(
                [
                    MCPContentItem(type=ContentType.TEXT, text='{"isError":true}'),
                    MCPContentItem(type=ContentType.TEXT, text='{"isError":false,"stdout":"ok"}'),
                ]
            )

        def __iter__(self):
            return self.cursor

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return MCPToolResult(content=SingleCursor())  # type: ignore[arg-type]

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["isError", "is_error"])
@pytest.mark.parametrize("text", ["ok", '{"status":"completed","stdout":"ok"}'])
async def test_flag_only_metadata_preserves_text(tmp_path: Path, flag: str, text: str) -> None:
    from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return MCPToolResult(
            content=(MCPContentItem(type=ContentType.TEXT, text=text),), meta={flag: False}
        )

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "completed"
    assert receipt.stdout == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["isError", "is_error"])
async def test_true_metadata_flag_still_fails(tmp_path: Path, flag: str) -> None:
    from ouroboros.mcp.types import ContentType, MCPContentItem, MCPToolResult

    async def fake(_name: str, _arguments: dict[str, Any]) -> Any:
        return MCPToolResult(
            content=(MCPContentItem(type=ContentType.TEXT, text="ok"),), meta={flag: True}
        )

    runtime = VMPersonalAgentRuntime(
        MCPVMTransport(fake), workspace=VMWorkspaceMapper(tmp_path, "/workspace")
    )
    receipt = await runtime.execute_command("echo test", dispatch_id="d", session_id="s")
    assert receipt.status == "failed"
