"""An explicit MCP completion backend must survive both sides of the job handoff."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ouroboros.core.lineage import ACResult, EvaluationSummary
from ouroboros.core.seed import OntologySchema, Seed, SeedMetadata
from ouroboros.core.types import Result
from ouroboros.evolution.loop import EvolutionaryLoop
from ouroboros.mcp.server.adapter import create_ouroboros_server
from ouroboros.persistence.event_store import EventStore, sqlite_database_url
from ouroboros.providers.base import CompletionResponse, UsageInfo


@pytest.fixture(params=["opencode", None], ids=["explicit", "role-default"])
async def configured_server(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OUROBOROS_LLM_BACKEND", "claude_code")
    store = EventStore(sqlite_database_url(tmp_path / "events.db"))
    server = create_ouroboros_server(
        runtime_backend="claude",
        llm_backend=request.param,
        state_dir=tmp_path / "state",
        project_dir=tmp_path,
        event_store=store,
    )
    try:
        await server.startup()
        yield server, store, request.param
    finally:
        await server.shutdown()


@pytest.mark.parametrize(
    "tool", ["ouroboros_ralph", "ouroboros_start_ralph", "ouroboros_start_evolve_step"]
)
async def test_detached_request_preserves_explicit_override_only(configured_server, tool):
    server, _, override = configured_server
    snapshot = MagicMock(job_id="job_example", cursor=0)
    snapshot.status.value = "queued"
    snapshot.links.execution_id = None
    with patch(
        "ouroboros.mcp.tools.background.launch_detached_job", new=AsyncMock(return_value=snapshot)
    ) as launch:
        result = await server.call_tool(tool, {"lineage_id": "example"})

    assert result.is_ok, result.error
    request = launch.await_args.kwargs["request"]
    assert request.runtime_backend == "claude"
    assert request.llm_backend == override


@pytest.mark.parametrize("parent_owned", [False, True], ids=["public", "parent"])
async def test_evolve_qa_resolves_backend_at_provider_boundary(
    configured_server, tmp_path: Path, parent_owned
):
    server, store, override = configured_server
    handlers = server._tool_handlers
    if parent_owned:
        evolve = handlers["ouroboros_start_evaluate"].start_ralph_handler.evolve_handler
    else:
        evolve = handlers["ouroboros_evolve_step"]
        assert handlers["ouroboros_ralph"].evolve_handler is evolve

    (tmp_path / ".ouroboros").mkdir(exist_ok=True)
    (tmp_path / ".ouroboros" / "mechanical.toml").write_text("[commands]\n")
    seed = Seed(
        goal="Return a sample artifact",
        constraints=(),
        acceptance_criteria=("An artifact is returned",),
        ontology_schema=OntologySchema(name="Artifact", description="Sample", fields=()),
        metadata=SeedMetadata(seed_id="seed-example", ambiguity_score=0.1),
    )
    summary = EvaluationSummary(
        final_approved=True,
        highest_stage_passed=2,
        score=0.9,
        ac_results=(ACResult(ac_index=0, ac_content="An artifact is returned", passed=True),),
    )
    evolve.evolutionary_loop = EvolutionaryLoop(
        event_store=store,
        executor=AsyncMock(return_value="Sample artifact"),
        evaluator=AsyncMock(return_value=Result.ok(summary)),
    )
    response = CompletionResponse(content='{"score": 0.6}', model="fake", usage=UsageInfo(0, 0, 0))
    adapter = SimpleNamespace(complete=AsyncMock(return_value=Result.ok(response)))
    with patch("ouroboros.mcp.tools.qa.create_llm_adapter", return_value=adapter) as factory:
        result = await evolve.handle(
            {"lineage_id": "example", "seed_content": json.dumps(seed.to_dict())}
        )

    assert result.is_ok, result.error
    assert factory.call_args.kwargs["backend"] == (override or "claude_code")
    assert result.value.meta["qa"]["passed"] is False
    assert result.value.meta["qa"]["pass_threshold"] == 0.8
