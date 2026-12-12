"""Integration tests for the L2-2 auto pipeline watchdog wiring (#1172).

Pins:

- An ``AutoPipeline`` constructed without a ``watchdog`` parameter
  behaves identically to before the L2-2 integration — pure
  backwards-compatibility guard.
- A wired ``Watchdog`` whose budget has elapsed (relative to
  ``state.created_at``) fires on the first ``run()`` call, transitions
  the session to BLOCKED, and surfaces
  ``stop_reason_code = "watchdog_wall_clock_exceeded"`` on the result
  envelope.
- The watchdog appends exactly one ``runtime.watchdog.cancel`` event.
- A watchdog whose budget has *not* elapsed never fires.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ouroboros.auto.interview_driver import (
    AutoInterviewDriver,
    FunctionInterviewBackend,
    InterviewTurn,
)
from ouroboros.auto.ledger import SeedDraftLedger
from ouroboros.auto.pipeline import AutoPipeline
from ouroboros.auto.state import AutoPhase, AutoPipelineState, AutoStore
from ouroboros.core.seed import (
    EvaluationPrinciple,
    ExitCondition,
    OntologyField,
    OntologySchema,
    Seed,
    SeedMetadata,
)
from ouroboros.events.base import BaseEvent
from ouroboros.runtime.controls import RuntimeControls
from ouroboros.runtime.watchdog import (
    WATCHDOG_AGGREGATE_TYPE,
    WATCHDOG_CANCEL_EVENT_TYPE,
    WATCHDOG_STOP_REASON_CODE,
    Watchdog,
)


def _seed() -> Seed:
    return Seed(
        goal="Build a CLI",
        constraints=("Use existing project patterns",),
        acceptance_criteria=("Command prints stable output",),
        ontology_schema=OntologySchema(
            name="CliTask",
            description="CLI task ontology",
            fields=(OntologyField(name="command", field_type="string", description="Command"),),
        ),
        evaluation_principles=(
            EvaluationPrinciple(name="testability", description="Observable behavior", weight=1.0),
        ),
        exit_conditions=(
            ExitCondition(
                name="verified",
                description="Checks pass",
                evaluation_criteria="All acceptance criteria pass",
            ),
        ),
        metadata=SeedMetadata(seed_id="seed_test_watchdog", ambiguity_score=0.12),
    )


class _CapturingAppender:
    def __init__(self) -> None:
        self.events: list[BaseEvent] = []

    async def append(self, event: BaseEvent) -> None:
        self.events.append(event)

    async def query_events(
        self,
        aggregate_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[BaseEvent]:
        del offset
        events = [
            event
            for event in self.events
            if (aggregate_id is None or event.aggregate_id == aggregate_id)
            and (event_type is None or event.type == event_type)
        ]
        return events[:limit]


def _fill_ready(ledger: SeedDraftLedger) -> None:
    from ouroboros.auto.ledger import LedgerEntry, LedgerSource, LedgerStatus

    for section, value in {
        "actors": "Single local CLI user",
        "inputs": "Command arguments",
        "outputs": "Stable stdout and files",
        "constraints": "Use existing project patterns",
        "non_goals": "No cloud sync",
        "acceptance_criteria": "Command prints stable output",
        "verification_plan": "Run command-level tests",
        "failure_modes": "Invalid input exits non-zero",
        "runtime_context": "Existing repository runtime",
    }.items():
        source = (
            LedgerSource.NON_GOAL if section == "non_goals" else LedgerSource.CONSERVATIVE_DEFAULT
        )
        ledger.add_entry(
            section,
            LedgerEntry(
                key=f"{section}.test",
                value=value,
                source=source,
                confidence=0.85,
                status=LedgerStatus.DEFAULTED,
            ),
        )


@pytest.mark.asyncio
async def test_pipeline_without_watchdog_behaves_unchanged(tmp_path) -> None:
    """No ``watchdog`` parameter → no behaviour change. Existing pipelines
    that never set the field keep working."""

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", "interview_1", seed_ready=True, completed=True)

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", session_id, seed_ready=True, completed=True)

    async def generate_seed(_session_id: str) -> Seed:
        return _seed()

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    ledger = SeedDraftLedger.from_goal(state.goal)
    _fill_ready(ledger)
    state.ledger = ledger.to_dict()
    driver = AutoInterviewDriver(
        FunctionInterviewBackend(start, answer),
        store=AutoStore(tmp_path),
        max_rounds=1,
    )
    pipeline = AutoPipeline(
        driver,
        generate_seed,
        store=AutoStore(tmp_path),
        skip_run=True,
        # no watchdog
    )

    result = await pipeline.run(state)

    assert result.status == "complete"
    assert result.stop_reason_code is None


@pytest.mark.asyncio
async def test_pipeline_with_watchdog_under_budget_unchanged(tmp_path) -> None:
    """Watchdog wired but budget not exceeded → no firing. Wire the
    fixed ``now`` clock to a moment just inside the budget."""

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", "interview_2", seed_ready=True, completed=True)

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", session_id, seed_ready=True, completed=True)

    async def generate_seed(_session_id: str) -> Seed:
        return _seed()

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    ledger = SeedDraftLedger.from_goal(state.goal)
    _fill_ready(ledger)
    state.ledger = ledger.to_dict()

    appender = _CapturingAppender()
    # ``created_at`` already set to "now" by the state factory; wire
    # the watchdog's clock to just *after* ``created_at`` but well
    # inside the 1h budget.
    started = datetime.fromisoformat(state.created_at)
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=3600),
        event_appender=appender,
        now=lambda: started + timedelta(seconds=10),
    )

    driver = AutoInterviewDriver(
        FunctionInterviewBackend(start, answer),
        store=AutoStore(tmp_path),
        max_rounds=1,
    )
    pipeline = AutoPipeline(
        driver,
        generate_seed,
        store=AutoStore(tmp_path),
        skip_run=True,
        watchdog=watchdog,
    )

    result = await pipeline.run(state)

    assert result.status == "complete"
    assert result.stop_reason_code is None
    assert appender.events == []


@pytest.mark.asyncio
async def test_pipeline_with_watchdog_over_budget_blocks(tmp_path) -> None:
    """Watchdog wired with elapsed budget → fires at ``run()`` entry,
    transitions to BLOCKED, surfaces the typed stop_reason_code on the
    envelope, appends one ``runtime.watchdog.cancel`` event."""

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", "interview_3", seed_ready=True, completed=True)

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", session_id, seed_ready=True, completed=True)

    async def generate_seed(_session_id: str) -> Seed:  # pragma: no cover - watchdog blocks first
        raise AssertionError("seed_generator should not run when watchdog fires at entry")

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    started = datetime.fromisoformat(state.created_at)

    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=60),
        event_appender=appender,
        now=lambda: started + timedelta(seconds=120),
    )

    driver = AutoInterviewDriver(
        FunctionInterviewBackend(start, answer),
        store=AutoStore(tmp_path),
        max_rounds=1,
    )
    pipeline = AutoPipeline(
        driver,
        generate_seed,
        store=AutoStore(tmp_path),
        watchdog=watchdog,
    )

    result = await pipeline.run(state)

    assert result.status == "blocked"
    assert state.phase is AutoPhase.BLOCKED
    assert result.stop_reason_code == WATCHDOG_STOP_REASON_CODE
    assert state.last_tool_name == "runtime_watchdog"
    assert "120s" in (state.last_error or "")
    assert "budget 60s" in (state.last_error or "")

    # Exactly one event with the documented shape.
    assert len(appender.events) == 1
    event = appender.events[0]
    assert event.type == WATCHDOG_CANCEL_EVENT_TYPE
    assert event.aggregate_type == WATCHDOG_AGGREGATE_TYPE
    assert event.aggregate_id == state.auto_session_id
    assert event.data["reason"] == "wall_clock_exceeded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retired_phase",
    [AutoPhase.RALPH_HANDOFF, AutoPhase.EVALUATE, AutoPhase.UNSTUCK_LATERAL],
)
async def test_retired_phase_migration_preempts_fired_watchdog(
    tmp_path, retired_phase: AutoPhase
) -> None:
    async def unused_start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        raise AssertionError("retired phases must not enter interview")

    async def unused_answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        raise AssertionError("retired phases must not enter interview")

    async def unused_seed(_session_id: str) -> Seed:
        raise AssertionError("retired phases must not generate a Seed")

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    state.phase = retired_phase
    started = datetime.fromisoformat(state.created_at)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=60),
        event_appender=appender,
        now=lambda: started + timedelta(seconds=120),
    )
    pipeline = AutoPipeline(
        AutoInterviewDriver(
            FunctionInterviewBackend(unused_start, unused_answer),
            store=AutoStore(tmp_path),
            max_rounds=1,
        ),
        unused_seed,
        store=AutoStore(tmp_path),
        watchdog=watchdog,
    )

    result = await pipeline.run(state)

    assert result.status == "blocked"
    assert "was retired with --complete-product" in (result.blocker or "")
    assert result.stop_reason_code != WATCHDOG_STOP_REASON_CODE
    assert state.last_tool_name == "retired_phase_migration"
    assert state.resume_capability().value == "none"
    assert appender.events == []

    # The migration blocker is intentionally non-recoverable.  Resuming the
    # persisted state must preserve the explanation rather than dispatching
    # through the normal run-starter recovery path.
    second = await pipeline.run(state)
    assert second.status == "blocked"
    assert second.blocker == result.blocker
    assert state.phase == AutoPhase.BLOCKED
    assert state.resume_capability().value == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed_budget", [0, 10_000])
async def test_pipeline_blocks_when_prior_watchdog_cancel_event_exists(
    tmp_path,
    resumed_budget: int,
) -> None:
    """Replay must preserve a watchdog cancellation even if state was not saved."""

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        raise AssertionError("interview should not start after watchdog cancellation replay")

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        raise AssertionError("interview should not answer after watchdog cancellation replay")

    async def generate_seed(_session_id: str) -> Seed:
        raise AssertionError("seed_generator should not run after watchdog cancellation replay")

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    started = datetime.fromisoformat(state.created_at)
    fired_at = started + timedelta(seconds=120)

    appender = _CapturingAppender()
    appender.events.append(
        BaseEvent(
            type=WATCHDOG_CANCEL_EVENT_TYPE,
            aggregate_type=WATCHDOG_AGGREGATE_TYPE,
            aggregate_id=state.auto_session_id,
            data={
                "reason": "wall_clock_exceeded",
                "session_started_at": started.isoformat(),
                "fired_at": fired_at.isoformat(),
                "elapsed_seconds": 120,
                "configured_budget_seconds": 60,
            },
        )
    )
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=resumed_budget),
        event_appender=appender,
        now=lambda: started + timedelta(seconds=180),
    )

    driver = AutoInterviewDriver(
        FunctionInterviewBackend(start, answer),
        store=AutoStore(tmp_path),
        max_rounds=1,
    )
    pipeline = AutoPipeline(
        driver,
        generate_seed,
        store=AutoStore(tmp_path),
        watchdog=watchdog,
    )

    result = await pipeline.run(state)

    assert result.status == "blocked"
    assert state.phase is AutoPhase.BLOCKED
    assert result.stop_reason_code == WATCHDOG_STOP_REASON_CODE
    assert "120s" in (state.last_error or "")
    assert len(appender.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_phase", [AutoPhase.CREATED, AutoPhase.FAILED])
async def test_pipeline_reused_watchdog_blocks_pre_cancellation_state_copy(
    tmp_path, monkeypatch, stale_phase: AutoPhase
) -> None:
    """A stale state copy must not bypass cancellation on the same watchdog."""
    calls: list[str] = []

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        calls.append("start")
        return InterviewTurn("done", "interview_repeated_watchdog", seed_ready=True, completed=True)

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        calls.append("answer")
        return InterviewTurn("done", session_id, seed_ready=True, completed=True)

    async def generate_seed(_session_id: str) -> Seed:
        calls.append("generate_seed")
        return _seed()

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    ledger = SeedDraftLedger.from_goal(state.goal)
    _fill_ready(ledger)
    state.ledger = ledger.to_dict()
    before_cancellation = state.to_dict()
    started = datetime.fromisoformat(state.created_at)
    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=60),
        event_appender=appender,
        now=lambda: started + timedelta(seconds=120),
    )
    pipeline = AutoPipeline(
        AutoInterviewDriver(
            FunctionInterviewBackend(start, answer),
            store=AutoStore(tmp_path),
            max_rounds=1,
        ),
        generate_seed,
        store=AutoStore(tmp_path),
        skip_run=True,
        watchdog=watchdog,
    )

    first = await pipeline.run(state)
    assert first.status == "blocked"
    assert first.stop_reason_code == WATCHDOG_STOP_REASON_CODE
    assert calls == []
    assert len(appender.events) == 1

    # Model a stale persisted snapshot, not the mutated BLOCKED state.
    stored = AutoStore(tmp_path).path_for(state.auto_session_id)
    original = stored.read_bytes()
    restored = AutoPipelineState.from_dict(before_cancellation)
    assert restored.auto_session_id == state.auto_session_id
    restored.phase = stale_phase
    restored.last_authoring_backend = "stale"
    snapshot = restored.to_dict()

    async def unexpected_terminal_hook(*args, **kwargs):
        pytest.fail("a stale observer must not publish a terminal transition")

    monkeypatch.setattr(
        "ouroboros.auto.pipeline.best_effort_export_trace", unexpected_terminal_hook
    )
    monkeypatch.setattr(
        "ouroboros.auto.pipeline.emit_blocked_session_event", unexpected_terminal_hook
    )
    second = await pipeline.run(restored)

    assert (second.status, second.stop_reason_code, calls, len(appender.events)) == (
        "blocked",
        WATCHDOG_STOP_REASON_CODE,
        [],
        1,
    )
    assert second.phase == "blocked"
    assert second.resume_capability.value == "none"
    assert stored.read_bytes() == original
    assert second.last_authoring_backend is None
    assert restored.to_dict() == snapshot


@pytest.mark.asyncio
async def test_pipeline_with_disabled_watchdog_never_fires(tmp_path) -> None:
    """A watchdog with ``session_wall_clock_seconds=0`` is the opt-out
    knob — the pipeline must run normally even when the wall-clock has
    elapsed past any plausible default."""

    async def start(goal: str, cwd: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", "interview_4", seed_ready=True, completed=True)

    async def answer(session_id: str, text: str) -> InterviewTurn:  # noqa: ARG001
        return InterviewTurn("done", session_id, seed_ready=True, completed=True)

    async def generate_seed(_session_id: str) -> Seed:
        return _seed()

    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    ledger = SeedDraftLedger.from_goal(state.goal)
    _fill_ready(ledger)
    state.ledger = ledger.to_dict()

    appender = _CapturingAppender()
    watchdog = Watchdog(
        controls=RuntimeControls(session_wall_clock_seconds=0),
        event_appender=appender,
        now=lambda: datetime.now(UTC) + timedelta(days=30),
    )

    driver = AutoInterviewDriver(
        FunctionInterviewBackend(start, answer),
        store=AutoStore(tmp_path),
        max_rounds=1,
    )
    pipeline = AutoPipeline(
        driver,
        generate_seed,
        store=AutoStore(tmp_path),
        skip_run=True,
        watchdog=watchdog,
    )

    result = await pipeline.run(state)

    assert result.status == "complete"
    assert appender.events == []


@pytest.mark.asyncio
async def test_mcp_auto_handler_wires_watchdog_to_event_store(tmp_path) -> None:
    """Production MCP AutoHandler wiring must make the L2 watchdog active.

    A resumed session whose persisted ``created_at`` is already beyond the
    default 4h wall-clock budget should block before interview/seed work and
    persist the watchdog cancel event to the handler's EventStore.
    """

    from ouroboros.mcp.tools.auto_handler import AutoHandler
    from ouroboros.persistence.event_store import EventStore

    store = AutoStore(tmp_path)
    state = AutoPipelineState(goal="Build a CLI", cwd=str(tmp_path))
    state.created_at = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
    store.save(state)

    event_store = EventStore("sqlite+aiosqlite:///:memory:")
    await event_store.initialize()
    try:
        result = await AutoHandler(store=store, event_store=event_store).handle(
            {"resume": state.auto_session_id}
        )

        assert result.is_ok
        value = result.value
        assert value.is_error is True
        assert value.meta["status"] == "blocked"
        assert value.meta["stop_reason_code"] == WATCHDOG_STOP_REASON_CODE

        events = await event_store.query_events(
            aggregate_id=state.auto_session_id,
            event_type=WATCHDOG_CANCEL_EVENT_TYPE,
        )
        assert len(events) == 1
        assert events[0].aggregate_type == WATCHDOG_AGGREGATE_TYPE
        assert events[0].data["reason"] == "wall_clock_exceeded"
    finally:
        await event_store.close()
