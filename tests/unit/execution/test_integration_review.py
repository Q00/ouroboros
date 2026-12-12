"""Tests for the coordinator adapter used by the integration pass."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ouroboros.core.seed import Seed
from ouroboros.execution.integration_ownership import (
    IntegrationOwnershipResult,
    IntegrationOwnershipStatus,
    IntegrationReview,
    build_integration_contract,
)
from ouroboros.execution.integration_review import (
    _detect_unreviewed_integration_conflicts,
    finalize_parallel_results,
    review_integration_contract,
    run_parallel_integration_ownership_pass,
)
from ouroboros.orchestrator.adapter import AgentMessage
from ouroboros.orchestrator.coordinator import CoordinatorReview, FileConflict
from ouroboros.orchestrator.parallel_executor_models import (
    ACExecutionResult,
    CoordinatorQuotaPause,
    ParallelExecutionStageResult,
)
from ouroboros.orchestrator.recoverable_failure import UsageLimitPauseConsequence


def _seed() -> Seed:
    return Seed.from_dict(
        {
            "goal": "Build a cohesive application",
            "acceptance_criteria": ["The shell works", "The controls work"],
            "ontology_schema": {"name": "App", "description": "d"},
            "metadata": {"ambiguity_score": 0.1},
        }
    )


def _result(ac_index: int, content: str) -> ACExecutionResult:
    return ACExecutionResult(
        ac_index=ac_index,
        ac_content=content,
        success=True,
        messages=(
            AgentMessage(
                type="result",
                content=f"completed {content}",
                data={},
            ),
        ),
        final_message=f"completed {content}",
    )


def _review_output(
    summary: str = "integration is cohesive",
    fixes: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
) -> str:
    return json.dumps(
        {
            "integration_passed": True,
            "review_summary": summary,
            "fixes_applied": list(fixes),
            "warnings_for_next_level": list(warnings),
            "conflicts_resolved": [],
        }
    )


@dataclass
class _Slot:
    async def __aenter__(self) -> int:
        return 7

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Controller:
    def slot(self) -> _Slot:
        return _Slot()


@pytest.mark.asyncio
async def test_coordinator_repairs_cross_slice_seam(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    guard_calls = 0

    async def coordinator_review(**kwargs: object) -> CoordinatorReview:
        calls.append(kwargs)
        return CoordinatorReview(
            level_number=2,
            fixes_applied=("wired the shared state into the entrypoint",),
            warnings_for_next_level=("keep the shared contract in the route",),
            final_output=_review_output(
                fixes=("wired the shared state into the entrypoint",),
                warnings=("keep the shared contract in the route",),
            ),
            messages=(),
        )

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    def authority_guard() -> None:
        nonlocal guard_calls
        guard_calls += 1

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=authority_guard,
    )

    assert review.status is IntegrationOwnershipStatus.REPAIRED
    assert review.repairs == ("wired the shared state into the entrypoint",)
    assert review.issues == ("keep the shared contract in the route",)
    assert guard_calls == 2
    assert len(calls) == 1
    assert calls[0]["integration_context"] == build_integration_contract(_seed()).to_prompt_text()
    assert calls[0]["conflicts"]
    assert calls[0]["level_context"].completed_acs[0].ac_index == 0


@pytest.mark.asyncio
async def test_coordinator_failure_becomes_failed_review(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def coordinator_review(**_kwargs: object) -> CoordinatorReview:
        return CoordinatorReview(
            review_summary="Coordinator review failed: unavailable", level_number=2
        )

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=lambda: None,
    )

    assert review.status is IntegrationOwnershipStatus.FAILED
    assert review.error == "Coordinator review failed: unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_output",
    [
        "",
        "No review output",
        "{malformed",
        '{"integration_passed":false,' + _review_output()[1:],
        _review_output() + _review_output(),
        f"Review completed.\n```json\n{_review_output()}\n```",
        f"```json\n{_review_output()}\n```\nDone.",
        f"```json\n{_review_output()}\n```\n" * 2,
    ],
)
async def test_unparseable_coordinator_output_fails_closed(
    final_output: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def coordinator_review(**_kwargs: object) -> CoordinatorReview:
        return CoordinatorReview(
            level_number=2,
            review_summary="integration is cohesive",
            final_output=final_output,
        )

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=lambda: None,
    )

    assert review.status is IntegrationOwnershipStatus.FAILED
    assert review.error == "Coordinator review failed: unusable review output"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_output",
    [
        _review_output(),
        f"```json\n{_review_output()}\n```",
        f"```json\r\n{_review_output()}\r\n```",
    ],
    ids=["bare", "fenced", "fenced-crlf"],
)
async def test_conflict_free_product_still_receives_assembled_review(
    final_output: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen: list[object] = []

    async def coordinator_review(**kwargs: object) -> CoordinatorReview:
        seen.append(kwargs["conflicts"])
        return CoordinatorReview(level_number=2, final_output=final_output)

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=lambda: None,
        conflicts=(),
    )

    assert review.status is IntegrationOwnershipStatus.COHESIVE
    assert seen == [[FileConflict(file_path="(assembled product)", ac_indices=(0, 1))]]


@pytest.mark.asyncio
async def test_actual_cross_slice_conflict_is_forwarded_to_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen: list[object] = []

    async def coordinator_review(**kwargs: object) -> CoordinatorReview:
        seen.append(kwargs["conflicts"])
        return CoordinatorReview(level_number=2, final_output=_review_output(), messages=())

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    conflict = FileConflict(file_path="src/shared.py", ac_indices=(0, 1))
    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=lambda: None,
        conflicts=(conflict,),
    )

    assert review.status is IntegrationOwnershipStatus.COHESIVE
    assert seen == [[conflict]]


@pytest.mark.asyncio
async def test_provider_workspace_write_requires_revalidation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def coordinator_review(**_kwargs: object) -> CoordinatorReview:
        return CoordinatorReview(
            level_number=2,
            final_output=_review_output(),
            messages=(
                AgentMessage(
                    type="assistant",
                    content="updated the entrypoint",
                    tool_name="Edit",
                    data={"tool_input": {"file_path": "src/main.py"}},
                ),
            ),
        )

    async def observe(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        observe,
    )

    review = await review_integration_contract(
        execution_id="execution-3062",
        level_number=2,
        contract=build_integration_contract(_seed()),
        slices=(_result(0, "shell"), _result(1, "controls")),
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=coordinator_review,
        authority_guard=lambda: None,
        conflicts=(FileConflict(file_path="src/main.py", ac_indices=(0, 1)),),
    )

    assert review.status is IntegrationOwnershipStatus.REPAIRED
    assert review.repairs == ("Coordinator modified the assembled workspace",)


def test_nested_slice_writes_are_owned_by_the_root_ac() -> None:
    shared_path = "src/shared.py"
    nested = ACExecutionResult(
        ac_index=17,
        ac_content="nested write",
        success=True,
        messages=(
            AgentMessage(
                type="tool",
                content="edit",
                tool_name="Edit",
                data={"input": {"file_path": shared_path}},
            ),
        ),
    )
    first = ACExecutionResult(
        ac_index=0,
        ac_content="root one",
        success=True,
        conflict_files=(shared_path, "src/other.py"),
        messages=(
            AgentMessage(
                type="tool",
                content="edit",
                tool_name="Edit",
                data={"tool_input": {"file_path": "src/stale-history.py"}},
            ),
        ),
        sub_results=(nested,),
    )
    second = replace(
        _result(1, "root two"),
        messages=(
            AgentMessage(
                type="tool",
                content="edit",
                tool_name="Edit",
                data={"tool_input": {"file_path": shared_path}},
            ),
        ),
    )

    conflicts = _detect_unreviewed_integration_conflicts(
        [first, second],
        [ParallelExecutionStageResult(stage_index=0, ac_indices=(0, 1))],
    )

    assert conflicts == (FileConflict(file_path=shared_path, ac_indices=(0, 1)),)


def test_sealed_conflict_projection_ignores_stale_messages() -> None:
    shared_path = "src/shared.py"
    results = [
        ACExecutionResult(
            ac_index=0,
            ac_content="root one",
            success=True,
            conflict_files=(),
            messages=(
                AgentMessage(
                    type="tool",
                    content="old edit",
                    tool_name="Edit",
                    data={"tool_input": {"file_path": shared_path}},
                ),
            ),
        ),
        ACExecutionResult(
            ac_index=1,
            ac_content="root two",
            success=True,
            conflict_files=(),
            messages=(
                AgentMessage(
                    type="tool",
                    content="old edit",
                    tool_name="Edit",
                    data={"tool_input": {"file_path": shared_path}},
                ),
            ),
        ),
    ]

    assert (
        _detect_unreviewed_integration_conflicts(
            results,
            [ParallelExecutionStageResult(stage_index=0, ac_indices=(0, 1))],
        )
        == ()
    )


def test_integration_rechecks_a_new_writer_set_after_stage_review() -> None:
    shared_path = "src/shared.py"
    results = [
        replace(_result(0, "root one"), conflict_files=(shared_path,)),
        replace(_result(1, "root two"), conflict_files=(shared_path,)),
        replace(_result(2, "root three"), conflict_files=(shared_path,)),
    ]
    stage_review = CoordinatorReview(
        level_number=1,
        conflicts_detected=(FileConflict(file_path=shared_path, ac_indices=(0, 1)),),
    )

    assert _detect_unreviewed_integration_conflicts(
        results,
        [
            ParallelExecutionStageResult(
                stage_index=0,
                ac_indices=(0, 1),
                coordinator_review=stage_review,
            )
        ],
    ) == (FileConflict(file_path=shared_path, ac_indices=(0, 1, 2)),)


def test_unresolved_stage_conflict_is_forwarded_to_integration_review() -> None:
    shared_path = "src/shared.py"
    results = [
        replace(_result(0, "root one"), conflict_files=(shared_path,)),
        replace(_result(1, "root two"), conflict_files=(shared_path,)),
    ]
    stage_review = CoordinatorReview(
        level_number=1,
        conflicts_detected=(
            FileConflict(file_path=shared_path, ac_indices=(0, 1), resolved=False),
        ),
    )

    assert _detect_unreviewed_integration_conflicts(
        results,
        [
            ParallelExecutionStageResult(
                stage_index=0,
                ac_indices=(0, 1),
                coordinator_review=stage_review,
            )
        ],
    ) == (FileConflict(file_path=shared_path, ac_indices=(0, 1)),)


@pytest.mark.asyncio
async def test_repair_resettlement_replaces_results_and_stage_snapshots_by_ac_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = [_result(0, "shell"), _result(1, "controls")]
    stages = [
        ParallelExecutionStageResult(
            stage_index=0,
            ac_indices=(0, 1),
            results=tuple(results),
        )
    ]
    settled = [
        replace(results[1], success=True, final_message="settled controls"),
        replace(results[0], success=True, final_message="settled shell"),
    ]
    calls: list[tuple[object, str, str]] = []

    async def ownership(**_kwargs: object) -> IntegrationOwnershipResult:
        return IntegrationOwnershipResult(
            status=IntegrationOwnershipStatus.REPAIRED,
            slice_count=2,
        )

    async def settle(
        *,
        seed: object,
        results: list[ACExecutionResult],
        session_id: str,
        execution_id: str,
    ) -> list[ACExecutionResult]:
        calls.append((seed, session_id, execution_id))
        assert [item.ac_index for item in results] == [0, 1]
        return settled

    executor = SimpleNamespace(
        _enable_integration_ownership=True,
        _task_cwd=str(tmp_path),
        _adapter=SimpleNamespace(working_directory=str(tmp_path)),
        _adaptive_concurrency=_Controller(),
        _authority_coordinator_review=lambda **_kwargs: pytest.fail("review is stubbed"),
        _settle_verify_gate_results=settle,
    )
    monkeypatch.setattr(
        "ouroboros.execution.integration_review.run_integration_ownership_pass", ownership
    )
    seed = _seed()

    result = await run_parallel_integration_ownership_pass(
        executor,
        seed,
        results,
        "execution-3062",
        stages,
        lambda: None,
        session_id="session-3062",
    )

    assert result.status is IntegrationOwnershipStatus.REPAIRED
    assert calls == [(seed, "session-3062", "execution-3062")]
    assert results == settled
    # Stage snapshots retain their declared AC order even when the settlement
    # service returns the refreshed results in a different order.
    assert stages[0].results == (settled[1], settled[0])


@pytest.mark.asyncio
async def test_repair_verification_failure_is_published_and_settled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = [_result(0, "shell"), _result(1, "controls")]
    stages = [
        ParallelExecutionStageResult(
            stage_index=0,
            ac_indices=(0, 1),
            results=tuple(results),
        )
    ]

    async def ownership(**_kwargs: object) -> IntegrationOwnershipResult:
        return IntegrationOwnershipResult(
            status=IntegrationOwnershipStatus.REPAIRED,
            slice_count=2,
        )

    async def settle(
        *,
        seed: object,
        results: list[ACExecutionResult],
        session_id: str,
        execution_id: str,
    ) -> list[ACExecutionResult]:
        del seed, session_id, execution_id
        return [replace(results[0], success=False, error="final verification failed"), results[1]]

    executor = SimpleNamespace(
        _enable_integration_ownership=True,
        _task_cwd=str(tmp_path),
        _adapter=SimpleNamespace(working_directory=str(tmp_path)),
        _adaptive_concurrency=_Controller(),
        _authority_coordinator_review=lambda **_kwargs: pytest.fail("review is stubbed"),
        _settle_verify_gate_results=settle,
    )
    monkeypatch.setattr(
        "ouroboros.execution.integration_review.run_integration_ownership_pass", ownership
    )

    result = await run_parallel_integration_ownership_pass(
        executor,
        _seed(),
        results,
        "execution-3062",
        stages,
        lambda: None,
        session_id="session-3062",
    )

    assert result.status is IntegrationOwnershipStatus.FAILED
    assert result.error == "integration repair failed final verification"
    assert results[0].success is False
    assert stages[0].results[0].success is False


@pytest.mark.asyncio
async def test_repair_resettlement_exception_does_not_partially_replace_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = [_result(0, "shell"), _result(1, "controls")]
    stages = [
        ParallelExecutionStageResult(
            stage_index=0,
            ac_indices=(0, 1),
            results=tuple(results),
        )
    ]

    async def ownership(**_kwargs: object) -> IntegrationOwnershipResult:
        return IntegrationOwnershipResult(
            status=IntegrationOwnershipStatus.REPAIRED,
            slice_count=2,
        )

    async def settle(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("verify service unavailable")

    executor = SimpleNamespace(
        _enable_integration_ownership=True,
        _task_cwd=str(tmp_path),
        _adapter=SimpleNamespace(working_directory=str(tmp_path)),
        _adaptive_concurrency=_Controller(),
        _authority_coordinator_review=lambda **_kwargs: pytest.fail("review is stubbed"),
        _settle_verify_gate_results=settle,
    )
    monkeypatch.setattr(
        "ouroboros.execution.integration_review.run_integration_ownership_pass", ownership
    )

    result = await run_parallel_integration_ownership_pass(
        executor,
        _seed(),
        results,
        "execution-3062",
        stages,
        lambda: None,
        session_id="session-3062",
    )

    assert result.status is IntegrationOwnershipStatus.FAILED
    assert result.error == "integration repair verification failed: verify service unavailable"
    assert all(item.success for item in results)
    assert all(item.success for item in stages[0].results)


@pytest.mark.asyncio
async def test_incomplete_repair_resettlement_fails_closed_without_partial_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = [_result(0, "shell"), _result(1, "controls")]
    stages = [
        ParallelExecutionStageResult(
            stage_index=0,
            ac_indices=(0, 1),
            results=tuple(results),
        )
    ]

    async def ownership(**_kwargs: object) -> IntegrationOwnershipResult:
        return IntegrationOwnershipResult(
            status=IntegrationOwnershipStatus.REPAIRED,
            slice_count=2,
        )

    async def settle(
        *,
        seed: object,
        results: list[ACExecutionResult],
        session_id: str,
        execution_id: str,
    ) -> list[ACExecutionResult]:
        del seed, session_id, execution_id
        return [results[0]]

    executor = SimpleNamespace(
        _enable_integration_ownership=True,
        _task_cwd=str(tmp_path),
        _adapter=SimpleNamespace(working_directory=str(tmp_path)),
        _adaptive_concurrency=_Controller(),
        _authority_coordinator_review=lambda **_kwargs: pytest.fail("review is stubbed"),
        _settle_verify_gate_results=settle,
    )
    monkeypatch.setattr(
        "ouroboros.execution.integration_review.run_integration_ownership_pass", ownership
    )

    result = await run_parallel_integration_ownership_pass(
        executor,
        _seed(),
        results,
        "execution-3062",
        stages,
        lambda: None,
        session_id="session-3062",
    )

    assert result.status is IntegrationOwnershipStatus.FAILED
    assert (
        result.error
        == "integration repair verification failed: integration repair verification returned incomplete AC results"
    )
    assert [item.ac_index for item in results] == [0, 1]
    assert [item.ac_index for item in stages[0].results] == [0, 1]


@pytest.mark.asyncio
async def test_finalization_settles_repaired_results_once_and_updates_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    results = [_result(1, "controls"), _result(0, "shell")]
    stage = ParallelExecutionStageResult(stage_index=0, ac_indices=(1, 0), results=tuple(results))

    async def review(*args: object, **kwargs: object) -> IntegrationOwnershipResult:
        calls.append("review")
        assert [item.ac_index for item in args[2]] == [0, 1]  # type: ignore[union-attr]
        assert kwargs["resettle_after_repair"] is False
        return IntegrationOwnershipResult(status=IntegrationOwnershipStatus.REPAIRED, slice_count=2)

    async def settle(**kwargs: object) -> list[ACExecutionResult]:
        calls.append("settle")
        return [
            replace(item, success=False) if item.ac_index == 1 else item
            for item in kwargs["results"]
        ]  # type: ignore[union-attr]

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.run_parallel_integration_ownership_pass", review
    )
    final, stages, ownership = await finalize_parallel_results(
        SimpleNamespace(_settle_verify_gate_results=settle),
        seed=_seed(),
        results=results,
        stage_results=[stage],
        execution_id="exec",
        session_id="session",
        authority_guard=lambda: None,
        paused=False,
        existing_coordinator_pause=None,
    )
    assert calls == ["review", "settle"]
    assert [item.ac_index for item in stages[0].results] == [1, 0]
    assert stages[0].results[0] == final[1] and not final[1].success
    assert ownership is not None and ownership.status is IntegrationOwnershipStatus.FAILED


@pytest.mark.asyncio
async def test_integration_replay_uses_plan_level_and_consumes_exact_quota_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    quota = UsageLimitPauseConsequence(
        reason="Usage limit reached",
        resume_hint="Resume later",
        pause_seconds=60,
        resume_after=datetime(2026, 1, 1, tzinfo=UTC),
    )
    review = CoordinatorReview(level_number=3, recoverable_quota_pause=quota)
    restore = AsyncMock(return_value=review)
    store = SimpleNamespace(query_events=AsyncMock(return_value=[]), append=AsyncMock())
    executor = SimpleNamespace(
        _enable_integration_ownership=True,
        _task_cwd=str(tmp_path),
        _adapter=SimpleNamespace(working_directory=str(tmp_path)),
        _adaptive_concurrency=_Controller(),
        _restore_completed_coordinator_review=restore,
        _coordinator_aggregate_id=lambda execution_id, level: f"{execution_id}:l{level - 1}:coord",
        _event_store=store,
        _authority_coordinator_review=AsyncMock(),
    )

    async def integration_review(
        _contract: object, _slices: object, **kwargs: object
    ) -> IntegrationReview:
        restored = await kwargs["coordinator_review"]()  # type: ignore[operator]
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            recoverable_quota_pause=restored.recoverable_quota_pause,
        )

    monkeypatch.setattr(
        "ouroboros.execution.integration_review.review_integration_contract", integration_review
    )
    pause = CoordinatorQuotaPause(
        execution_id="exec",
        session_id="session",
        level_number=3,
        coordinator_aggregate_id="exec:l2:coord",
        consequence=quota,
    )
    # A checkpoint can leave no current stage snapshots. The plan still identifies level 3.
    result = await run_parallel_integration_ownership_pass(
        executor,
        _seed(),
        [_result(0, "shell"), _result(1, "controls")],
        "exec",
        [],
        lambda: None,
        session_id="session",
        resettle_after_repair=False,
        integration_level=3,
        published_coordinator_pause_owner=pause.owner_payload(),
    )
    assert result is not None and result.recoverable_coordinator_pause is None
    assert result.status is IntegrationOwnershipStatus.FAILED
    assert restore.await_args.kwargs["level"] == 3
    assert store.append.await_count == 1
    executor._authority_coordinator_review.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_single_slice_keeps_original_verification_error_without_review(
    enabled: bool, tmp_path: Path
) -> None:
    executor = SimpleNamespace(
        _enable_integration_ownership=enabled,
        _task_cwd=str(tmp_path),
        _adaptive_concurrency=_Controller(),
        _authority_coordinator_review=AsyncMock(),
        _settle_verify_gate_results=AsyncMock(side_effect=RuntimeError("verification unavailable")),
    )
    with pytest.raises(RuntimeError, match="verification unavailable"):
        await finalize_parallel_results(
            executor,
            seed=_seed(),
            results=[_result(0, "shell")],
            stage_results=[],
            execution_id="exec",
            session_id="session",
            authority_guard=lambda: None,
            paused=False,
            existing_coordinator_pause=None,
        )
    executor._authority_coordinator_review.assert_not_awaited()
    executor._settle_verify_gate_results.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "subtype"),
    [(None, "success"), (False, "success"), ("true", "success"), (1, "success"), (True, "error")],
)
async def test_failed_verdict_or_provider_error_never_accepts_a_product(
    decision: object, subtype: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = json.loads(_review_output("Integration failed: unresolved cross-slice wiring"))
    if decision is None:
        verdict.pop("integration_passed", None)
    else:
        verdict["integration_passed"] = decision
    if subtype == "error":
        verdict["review_summary"] = "cohesive"
    output = json.dumps(verdict)
    message = AgentMessage(type="result", content=output, data={"subtype": subtype})
    provider = AsyncMock(
        return_value=CoordinatorReview(
            level_number=2,
            final_output=output,
            review_summary=verdict["review_summary"],
            messages=(message,),
        )
    )
    monkeypatch.setattr(
        "ouroboros.execution.integration_review.adaptive_concurrency.observe_provider_messages",
        AsyncMock(),
    )
    review = await review_integration_contract(
        build_integration_contract(_seed()),
        (_result(0, "shell"), _result(1, "controls")),
        execution_id="exec",
        level_number=2,
        workspace_root=str(tmp_path),
        adaptive_controller=_Controller(),
        coordinator_review=provider,
        authority_guard=lambda: None,
    )
    assert review.status is IntegrationOwnershipStatus.FAILED
