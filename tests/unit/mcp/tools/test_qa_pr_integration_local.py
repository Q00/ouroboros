from unittest.mock import AsyncMock

from ouroboros.core.types import Result
from ouroboros.mcp.server.adapter import MCPServerAdapter
from ouroboros.mcp.tools.qa import QAHandler
from ouroboros.mcp.tools.query_handlers import SessionStatusHandler
from ouroboros.persistence.event_store import EventStore, sqlite_database_url
from ouroboros.providers.base import CompletionResponse, UsageInfo


async def test_serialized_qa_arguments_produce_queryable_persisted_status(tmp_path):
    store = EventStore(sqlite_database_url(tmp_path / "events.db"))
    await store.initialize()
    try:
        adapter = AsyncMock()
        adapter.complete.return_value = Result.ok(
            CompletionResponse(content='{"score": 0.9}', model="fake", usage=UsageInfo(0, 0, 0))
        )
        server = MCPServerAdapter()
        server.register_tool(QAHandler(llm_adapter=adapter, llm_backend="claude_code", event_store=store))
        server.register_tool(SessionStatusHandler(event_store=store))
        result = await server.call_tool("ouroboros_qa", {
            "artifact": "synthetic", "quality_bar": "works", "pass_threshold": "0.8",
            "iteration_history": '[{"iteration": 1}]',
        })
        assert result.is_ok
        assert result.value.meta["pass_threshold"] == 0.8
        status = await server.call_tool("ouroboros_session_status", {
            "session_id": result.value.meta["qa_session_id"]
        })
        assert status.is_ok
        assert status.value.meta["session_kind"] == "qa"
        assert status.value.meta["status"] == "completed"
        assert status.value.meta["score"] == 0.9
        adapter.complete.assert_awaited_once()
    finally:
        await store.close()
