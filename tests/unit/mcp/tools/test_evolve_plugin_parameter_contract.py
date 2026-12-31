"""Every public evolve parameter has an explicit passive-plugin disposition.

This finite contract compares the two tool schemas with the actual payload
builder signature, then checks forwarding through both public handlers. It
does not infer execution from arbitrary source references or validate the
separate conductor authorization protocol.
"""

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from ouroboros.core.types import Result
from ouroboros.events.base import BaseEvent
from ouroboros.mcp.tools.evolution_handlers import EvolveStepHandler, StartEvolveStepHandler
from ouroboros.mcp.tools.subagent import build_evolve_subagent
from ouroboros.persistence.event_store import EventStore

HANDLERS = (EvolveStepHandler, StartEvolveStepHandler)
# These public options intentionally require the in-process runtime. The six
# checkpoint/recovery options are exercised in test_evolve_plugin_options.py;
# benchmark_control has its own public-handler rejection probe below.
PLUGIN_REJECTED_PARAMETERS = frozenset(
    {
        "benchmark_control",
        "commit_policy",
        "auto_session_id",
        "execution_id",
        "checkpoint_commits",
        "checkpoint_attempted_ac_ids",
        "recover_expired_claim",
    }
)


@pytest.mark.parametrize("handler_type", HANDLERS)
def test_declared_evolve_parameters_are_forwarded_or_explicitly_rejected(handler_type) -> None:
    declared = {parameter.name for parameter in handler_type().definition.parameters}
    forwarded = set(inspect.signature(build_evolve_subagent).parameters)

    assert not forwarded & PLUGIN_REJECTED_PARAMETERS
    assert declared == forwarded | PLUGIN_REJECTED_PARAMETERS, (
        "Every declared evolve option needs a plugin disposition: forward it through "
        "build_evolve_subagent or explicitly reject it before delegation."
    )


@pytest.mark.parametrize("handler_type", HANDLERS)
async def test_public_evolve_handler_forwards_every_supported_plugin_parameter(
    handler_type, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directive = {"synthetic_directive": True}
    arguments = {
        "lineage_id": "synthetic-plugin-lineage",
        "seed_content": "goal: Synthetic plugin contract\n",
        "execute": False,
        "parallel": False,
        "skip_qa": True,
        "project_dir": str(tmp_path),
        "conductor_directive": directive,
        "conductor_decision_id": "synthetic-decision",
        "predecessor_execution_id": "synthetic-predecessor",
    }
    assert set(arguments) == set(inspect.signature(build_evolve_subagent).parameters)

    async def resolved_directive(**_kwargs):
        # Receipt authorization has its own tests. Isolate it here so this
        # contract observes only schema -> handler -> envelope transmission.
        return Result.ok(SimpleNamespace(to_event_data=lambda: directive))

    monkeypatch.setattr(
        "ouroboros.mcp.tools.evolution_handlers._resolve_conductor_directive",
        resolved_directive,
    )
    store = EventStore("sqlite+aiosqlite:///:memory:")
    await store.initialize()
    try:
        handler = handler_type(
            event_store=store,
            agent_runtime_backend="opencode",
            opencode_mode="plugin",
        )
        result = await handler.handle(arguments)
        assert result.is_ok, result
        context = result.value.meta["_subagent"]["context"]
        assert {name: context[name] for name in arguments} == arguments
    finally:
        await store.close()


@pytest.mark.parametrize("handler_type", HANDLERS)
async def test_plugin_rejects_benchmark_control_before_delegating(
    handler_type, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Satisfy the direct handler's Gen 2 and clean-baseline preconditions so
    # rejection proves the plugin limitation rather than an earlier input gate.
    monkeypatch.setattr(
        "ouroboros.mcp.tools.evolution_handlers.capture_project_baseline",
        lambda *_a: SimpleNamespace(git_commit="a" * 40, workspace_path=tmp_path, clean=True),
    )
    store = EventStore("sqlite+aiosqlite:///:memory:")
    await store.initialize()
    try:
        await store.append(
            BaseEvent(
                type="lineage.generation.completed",
                aggregate_type="lineage",
                aggregate_id="synthetic-plugin-lineage",
                data={"generation_number": 1},
            )
        )
        handler = handler_type(
            event_store=store,
            agent_runtime_backend="opencode",
            opencode_mode="plugin",
        )
        result = await handler.handle(
            {
                "lineage_id": "synthetic-plugin-lineage",
                "benchmark_control": True,
                "project_dir": str(tmp_path),
            }
        )
        assert result.is_err
        assert result.error.message == "benchmark_control requires the in-process evolve runtime"
        assert await store.count_events() == 1
    finally:
        await store.close()
