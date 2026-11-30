"""Tests for the coordinator adapter used by the integration pass."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from ouroboros.core.seed import Seed
from ouroboros.execution.integration_ownership import (
    IntegrationOwnershipStatus,
    build_integration_contract,
)
from ouroboros.execution.integration_review import review_integration_contract
from ouroboros.orchestrator.adapter import AgentMessage
from ouroboros.orchestrator.coordinator import CoordinatorReview
from ouroboros.orchestrator.parallel_executor_models import ACExecutionResult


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
