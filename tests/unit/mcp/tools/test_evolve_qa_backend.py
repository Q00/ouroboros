"""An explicit MCP completion backend must survive both sides of the job handoff."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ouroboros.auto.pipeline import AutoPipeline, AutoPipelineResult
from ouroboros.config import get_llm_backend_for_role
from ouroboros.core.errors import ConfigError
from ouroboros.core.lineage import ACResult, EvaluationSummary
from ouroboros.core.seed import OntologySchema, Seed, SeedMetadata
from ouroboros.core.types import Result
from ouroboros.evolution.loop import EvolutionaryLoop
from ouroboros.mcp.job_manager import JobManager
from ouroboros.mcp.server.adapter import create_ouroboros_server
from ouroboros.mcp.tools.auto_handler import StartAutoHandler, _state_runtime_plan
from ouroboros.persistence.event_store import EventStore, sqlite_database_url
from ouroboros.providers.base import CompletionResponse, UsageInfo


@pytest.fixture
def server_runtime():
    return "codex"


@pytest.fixture
def stage_profile():
    return {}


@pytest.fixture(params=["opencode", None], ids=["explicit", "role-default"])
async def configured_server(
    request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage_profile, server_runtime
):
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OUROBOROS_LLM_BACKEND", raising=False)
    monkeypatch.delenv("OUROBOROS_RUNTIME", raising=False)
    monkeypatch.setenv("OUROBOROS_AGENT_RUNTIME", "claude")
    if stage_profile:
        config = home / ".ouroboros" / "config.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(
            json.dumps({"orchestrator": {"runtime_profile": {"stages": stage_profile}}})
        )
    store = EventStore(sqlite_database_url(tmp_path / "events.db"))
    server = create_ouroboros_server(
        runtime_backend=server_runtime,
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
    request = await _capture_request(server.call_tool(tool, {"lineage_id": "example"}))
    assert request.runtime_backend == "codex"
    assert request.llm_backend == override


async def _capture_request(invocation):
    snapshot = MagicMock(job_id="job_example", cursor=0)
    snapshot.status.value = "queued"
    snapshot.links.execution_id = None
    snapshot.links.session_id = "ses_example"
    with patch(
        "ouroboros.mcp.tools.background.launch_detached_job", new=AsyncMock(return_value=snapshot)
    ) as launch:
        result = await invocation

    assert result.is_ok, result.error
    return launch.await_args.kwargs["request"]


@pytest.mark.parametrize("stage_profile", [{}, {"reflect": "codex"}])
async def test_standalone_start_keeps_its_own_backends(configured_server, stage_profile):
    _, store, override = configured_server
    handler = StartAutoHandler(
        event_store=store,
        job_manager=JobManager(store, durable_jobs=True),
        agent_runtime_backend="claude",
        llm_backend=override,
    )
    request = await _capture_request(handler.handle({"goal": "Build a CLI"}))
    assert request.runtime_backend == "claude"
    assert request.llm_backend == override


async def _planned_execute(auto, arguments):
    # Stop at the pipeline boundary after Auto has constructed the real run starter.
    async def capture(pipeline, state):
        nonlocal execute
        execute = pipeline.run_starter.handler
        return AutoPipelineResult(
            status="complete", auto_session_id=state.auto_session_id, phase="complete"
        )

    execute = None
    with patch.object(AutoPipeline, "run", new=capture):
        await auto._run(arguments)
    return execute


@pytest.mark.parametrize("server_runtime", ["host", "codex"])
@pytest.mark.parametrize("stage_profile", [{"reflect": "claude"}])
async def test_reflect_profile_does_not_replace_auto_fallback(
    configured_server, server_runtime, stage_profile, tmp_path
):
    server, _, override = configured_server
    auto = server._tool_handlers["ouroboros_auto"]
    start = server._tool_handlers["ouroboros_start_auto"]
    arguments = {"goal": "Build a CLI", "cwd": str(tmp_path)}
    direct = await _planned_execute(auto, arguments)
    assert direct.agent_runtime_backend == server_runtime

    async def accept(*, runner, **kwargs):
        runner.close()
        snapshot = MagicMock(job_id=kwargs["job_id"], cursor=0)
        snapshot.status.value = "queued"
        return snapshot

    if server_runtime == "host":
        with (
            patch.object(server.job_manager, "start_job", side_effect=accept) as inline,
            patch("ouroboros.mcp.tools.background.launch_detached_job", new=AsyncMock()) as launch,
        ):
            result = await start.handle(arguments)
            assert result.is_ok, result.error
            inline.assert_awaited_once()
            launch.assert_not_awaited()
            session = result.value.meta["auto_session_id"]
    else:
        request = await _capture_request(start.handle(arguments))
        assert request.llm_backend == override
        session = request.arguments["resume"]
    state = start._store.load(session)
    plan = _state_runtime_plan(
        state,
        fallback_runtime_backend=start.agent_runtime_backend,
        fallback_opencode_mode=start.opencode_mode,
    )
    assert state.runtime_backend == server_runtime
    assert plan.reflect.runtime_backend == "claude"
    assert plan.execute.runtime_backend == server_runtime
    resumed = await _planned_execute(start._inner_auto, {"resume": session})
    assert resumed.agent_runtime_backend == server_runtime


@pytest.mark.parametrize("server_runtime", ["host", "codex"])
@pytest.mark.parametrize("stage_profile", [{"reflect": "claude"}])
async def test_previous_auto_session_keeps_saved_fallback(
    configured_server, tmp_path, server_runtime, stage_profile
):
    server, _, override = configured_server
    start = server._tool_handlers["ouroboros_start_auto"]
    state = start._preallocate_state(
        {"cwd": str(tmp_path)}, "Build a CLI", pipeline_timeout_seconds=None
    )
    state.runtime_backend = "claude"
    start._store.save(state)
    resume = {"resume": state.auto_session_id}
    # A synchronous resume can rebuild the execute handler in the current
    # server, while a background resume reconstructs Auto in a worker first.
    execute = await _planned_execute(server._tool_handlers["ouroboros_auto"], resume)
    assert execute.agent_runtime_backend == "claude"
    request = await _capture_request(
        execute.handle({"seed_content": "goal: example\n", "cwd": str(tmp_path)})
    )
    assert request.runtime_backend == "claude"
    assert request.llm_backend == override
    evaluate = execute.start_evaluate_handler
    ralph = evaluate.start_ralph_handler
    for successor in (
        evaluate.handle({"session_id": "ses_example", "artifact": "Sample", "auto_evolve": True}),
        ralph.handle({"lineage_id": "example"}),
    ):
        queued = await _capture_request(successor)
        assert queued.runtime_backend == request.runtime_backend
        assert queued.llm_backend == override
    restart = await _capture_request(start.handle(resume))
    assert restart.runtime_backend == request.runtime_backend
    assert restart.llm_backend == override


@pytest.mark.parametrize(
    ("saved", "stage_profile"), [("claude", {"execute": "host"}), ("opencode", {})]
)
@pytest.mark.parametrize("concurrent", [False, True])
async def test_resumed_starters_share_execution_receipts(
    configured_server, tmp_path, saved, stage_profile, concurrent
):
    server, store, _ = configured_server
    start = server._tool_handlers["ouroboros_start_auto"]
    state = start._preallocate_state(
        {"cwd": str(tmp_path)}, "Retry execution", pipeline_timeout_seconds=None
    )
    state.runtime_backend = saved
    state.opencode_mode = "plugin" if saved == "opencode" else None
    start._store.save(state)
    resume = {"resume": state.auto_session_id}
    direct = await _planned_execute(server._tool_handlers["ouroboros_auto"], resume)
    retry = await _planned_execute(start._inner_auto, resume)
    assert (
        direct.agent_runtime_backend
        == retry.agent_runtime_backend
        == stage_profile.get("execute", saved)
    )

    args = {
        "seed_content": "goal: sample\n",
        "cwd": str(tmp_path),
        "idempotency_key": state.auto_session_id,
    }
    enqueued = []

    async def accept(*, runner, links, **kwargs):
        runner.close()
        job_id = f"job_{len(enqueued)}"
        enqueued.append(job_id)
        # Let a concurrent retry observe the cache miss if the lock is not shared.
        await asyncio.sleep(0)
        snapshot = MagicMock(job_id=job_id, cursor=0, links=links)
        snapshot.status.value = "queued"
        return snapshot

    with (
        patch.object(server.job_manager, "start_job", side_effect=accept),
        patch("ouroboros.mcp.tools.background.launch_detached_job", new=AsyncMock()) as launch,
    ):
        if concurrent:
            first, second = await asyncio.gather(direct.handle(args), retry.handle(args))
        else:
            first = await direct.handle(args)
            second = await retry.handle(args)
        launch.assert_not_awaited()

    assert first.is_ok and second.is_ok
    if saved == "opencode":
        assert not enqueued
        assert first.value.meta["_subagent"] == second.value.meta["_subagent"]
        events, _ = await store.get_events_after("subagent", first.value.meta["session_id"])
        assert sum(event.type == "subagent.dispatched" for event in events) == 1
    else:
        assert enqueued == ["job_0"]
        assert first.value.meta["job_id"] == second.value.meta["job_id"] == enqueued[0]
    assert first.value.meta == second.value.meta


@pytest.mark.parametrize(
    ("saved", "stage_profile"),
    [
        ("host", {}),
        ("host", {"evaluate": "claude"}),
        ("host", {"execute": "host", "evaluate": "codex"}),
        ("claude", {"execute": "host"}),
    ],
)
async def test_inline_resume_preserves_successor_plan(
    configured_server, tmp_path, saved, stage_profile
):
    server, store, override = configured_server
    start = server._tool_handlers["ouroboros_start_auto"]
    state = start._preallocate_state(
        {"cwd": str(tmp_path)}, "Resume host", pipeline_timeout_seconds=None
    )
    state.runtime_backend = saved
    start._store.save(state)
    resume = {"resume": state.auto_session_id}
    with (
        patch(
            "ouroboros.orchestrator.runtime_factory.create_agent_runtime_async", new=AsyncMock()
        ) as create_runtime,
        patch("ouroboros.mcp.server.adapter.stamp_backend_context") as stamp,
        patch("ouroboros.mcp.server.adapter.MCPServerAdapter") as create_server,
    ):
        execute = await _planned_execute(start._inner_auto, resume)
        stamp.assert_not_called()
        create_server.assert_not_called()
    evaluate = execute.start_evaluate_handler
    ralph = evaluate.start_ralph_handler
    evolve = ralph.evolve_handler
    assert execute.agent_runtime_backend == "host"
    assert evaluate.agent_runtime_backend == stage_profile.get("evaluate", saved)
    assert evaluate.evaluate_handler.llm_backend == get_llm_backend_for_role(
        "semantic_evaluation", explicit_backend=override, fallback_runtime_backend=saved
    )
    assert ralph.agent_runtime_backend == evolve.agent_runtime_backend == "host"
    assert evolve.llm_backend == override
    assert (
        execute.execute_handler.host_dispatch_bridge
        is server._tool_handlers["ouroboros_job_wait"].host_dispatch_bridge
    )
    assert evaluate.seed_handoff_registry is execute.seed_handoff_registry
    assert evaluate.job_manager is ralph.job_manager is server.job_manager
    assert evaluate.event_store is ralph.event_store is store
    assert server._tool_handlers["ouroboros_start_evaluate"] is not evaluate

    async def accept(*, runner, **kwargs):
        runner.close()
        snapshot = MagicMock(job_id=kwargs["job_id"], cursor=0)
        snapshot.status.value = "queued"
        snapshot.links = kwargs["links"]
        return snapshot

    with (
        patch.object(server.job_manager, "start_job", side_effect=accept) as inline,
        patch("ouroboros.mcp.tools.background.launch_detached_job", new=AsyncMock()) as launch,
    ):
        assert (await start.handle(resume)).is_ok
        assert (
            await execute.handle({"seed_content": "goal: sample\n", "cwd": str(tmp_path)})
        ).is_ok
        arguments = {"session_id": "ses_example", "artifact": "Sample", "auto_evolve": True}
        if evaluate.agent_runtime_backend != "host":
            request = await _capture_request(evaluate.handle(arguments))
            assert request.runtime_backend == saved
            assert request.llm_backend == override
        else:
            assert (await evaluate.handle(arguments)).is_ok
        assert (await ralph.handle({"lineage_id": "example"})).is_ok
        launch.assert_not_awaited()
        assert [c.kwargs["job_type"] for c in inline.await_args_list] == (
            ["auto", "execute_seed"]
            + ([] if evaluate.agent_runtime_backend != "host" else ["evaluate"])
            + ["ralph"]
        )

    # The executor itself closes over the selected runtime. Host execution
    # is unsupported for Ralph and must fail before launching a CLI.
    with pytest.raises(ConfigError, match="not supported for evolve/Ralph"):
        await evolve.evolutionary_loop.executor(None)
    create_runtime.assert_not_awaited()
    await _assert_qa_backend(
        evolve, store, get_llm_backend_for_role("qa", explicit_backend=override), tmp_path
    )


@pytest.mark.parametrize(
    ("via_auto", "stage_profile"),
    [
        (False, {}),
        (True, {}),
        (False, {"execute": "claude"}),
        (True, {"execute": "claude"}),
        (True, {"reflect": "claude"}),
        (True, {"interview": "claude", "reflect": "claude", "evaluate": "claude"}),
    ],
    ids=["direct", "auto", "direct-execute", "auto-execute", "auto-reflect", "auto-mixed"],
)
async def test_parent_jobs_keep_stage_defaults_out_of_worker_overrides(
    configured_server, tmp_path, via_auto, stage_profile
):
    server, store, override = configured_server
    execution_runtime = stage_profile.get("execute", "codex")
    evaluation_backend = override or stage_profile.get("evaluate", "codex")

    expected_qa = get_llm_backend_for_role("qa", explicit_backend=override)

    def worker(request):
        assert request.runtime_backend == "codex"
        assert request.llm_backend == override
        instance = create_ouroboros_server(
            runtime_backend=request.runtime_backend,
            llm_backend=request.llm_backend,
            opencode_mode=request.opencode_mode,
            event_store=store,
            state_dir=tmp_path / "state",
            project_dir=tmp_path,
        )
        workers.push_async_callback(instance.shutdown)
        return instance._tool_handlers[request.tool_name]

    # The worker reconstructs the server from the request, not from the
    # original handler objects. The evaluation fallback must remain local.
    async with AsyncExitStack() as workers:
        if via_auto:
            auto = await _capture_request(
                server.call_tool("ouroboros_start_auto", {"goal": "Build a CLI"})
            )
            auto_worker = worker(auto)
            execute = await _planned_execute(auto_worker._inner_auto, auto.arguments)
        else:
            execute = server._tool_handlers["ouroboros_start_execute_seed"]
        assert execute.agent_runtime_backend == execution_runtime
        execution = await _capture_request(
            execute.handle(
                {"seed_content": "goal: example\n", "cwd": str(tmp_path), "auto_evaluate": True}
            )
        )
        execution_worker = worker(execution)
        assert execution_worker.agent_runtime_backend == execution_runtime
        evaluate = execution_worker.start_evaluate_handler
        assert evaluate.evaluate_handler.llm_backend == evaluation_backend
        evaluation = await _capture_request(
            evaluate.handle(
                {"session_id": "ses_example", "artifact": "Sample", "auto_evolve": True}
            )
        )
        ralph = worker(evaluation).start_ralph_handler
        successor = await _capture_request(ralph.handle({"lineage_id": "example"}))
        evolve = worker(successor).evolve_handler
        assert evolve.agent_runtime_backend == execution_runtime
        await _assert_qa_backend(evolve, store, expected_qa, tmp_path)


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

    await _assert_qa_backend(evolve, store, override or "claude_code", tmp_path)


async def _assert_qa_backend(evolve, store, expected_backend, tmp_path):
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
    with (
        patch("ouroboros.evolution.loop.record_generation_drift", new=AsyncMock()),
        patch("ouroboros.mcp.tools.qa.create_llm_adapter", return_value=adapter) as factory,
    ):
        result = await evolve.handle(
            {"lineage_id": "example", "seed_content": json.dumps(seed.to_dict())}
        )

    assert result.is_ok, result.error
    assert factory.call_args.kwargs["backend"] == expected_backend
    assert result.value.meta["qa"]["passed"] is False
    assert result.value.meta["qa"]["pass_threshold"] == 0.8
