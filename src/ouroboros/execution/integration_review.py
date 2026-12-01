"""Coordinator review adapter for assembled acceptance-criterion slices."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
import os
from typing import Any

import anyio

from ouroboros.execution.integration_ownership import (
    IntegrationContract,
    IntegrationOwnershipStatus,
    IntegrationReview,
    run_integration_ownership_pass,
)
from ouroboros.orchestrator import adaptive_concurrency, provider_effect_scope
from ouroboros.orchestrator.coordinator import CoordinatorReview, FileConflict
from ouroboros.orchestrator.level_context import extract_level_context
from ouroboros.orchestrator.parallel_executor_models import ACExecutionResult

CoordinatorReviewRunner = Callable[..., Awaitable[CoordinatorReview]]
AuthorityGuard = Callable[[], None]


async def run_parallel_integration_ownership_pass(
    executor: Any,
    seed: object,
    results: list[ACExecutionResult],
    execution_id: str,
    stage_results: list[object],
    authority_guard: AuthorityGuard,
    *,
    paused: bool = False,
) -> object:
    """Run the execution-owned integration pass with coordinator context."""

    if paused or not getattr(executor, "_enable_integration_ownership", False):
        return None
    return await run_integration_ownership_pass(
        seed=seed,
        results=results,
        review=partial(
            review_integration_contract,
            execution_id=execution_id,
            level_number=len(stage_results),
            workspace_root=executor._task_cwd or executor._adapter.working_directory,
            adaptive_controller=executor._adaptive_concurrency,
            coordinator_review=executor._authority_coordinator_review,
            authority_guard=authority_guard,
        ),
    )


async def review_integration_contract(
    contract: IntegrationContract,
    slices: tuple[object, ...],
    *,
    execution_id: str,
    level_number: int,
    workspace_root: str | None,
    adaptive_controller: adaptive_concurrency.AdaptiveConcurrencyController,
    coordinator_review: CoordinatorReviewRunner,
    authority_guard: AuthorityGuard,
) -> IntegrationReview:
    """Give the coordinator ownership of the assembled multi-slice product."""

    resolved_workspace_root = workspace_root or os.getcwd()
    level_context = extract_level_context(
        [
            (
                result.ac_index,
                result.ac_content,
                result.success,
                result.messages,
                result.final_message,
            )
            for result in slices
            if isinstance(result, ACExecutionResult)
        ],
        level_number,
        workspace_root=resolved_workspace_root,
    )
    conflicts = [
        FileConflict(
            file_path="(assembled product)",
            ac_indices=tuple(result.ac_index for result in slices),
        )
    ]
    authority_guard()
    review: CoordinatorReview | None = None
    async with adaptive_controller.slot() as permit_epoch:
        authority_guard()
        provider_effect_scope.enter()
        try:
            review = await coordinator_review(
                execution_id=execution_id,
                conflicts=conflicts,
                level_context=level_context,
                level_number=level_number,
                integration_context=contract.to_prompt_text(),
            )
        finally:
            try:
                with anyio.CancelScope(shield=True):
                    await adaptive_concurrency.observe_provider_messages(
                        adaptive_controller,
                        () if review is None else review.messages,
                        permit_epoch,
                        None,
                        provider_completed=review is not None,
                    )
            finally:
                if review is not None:
                    provider_effect_scope.complete()
    if review is None:
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            error="integration reviewer completed without a review artifact",
        )
    if review.review_summary.startswith("Coordinator review failed:"):
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            error=review.review_summary,
        )
    repairs = tuple(review.fixes_applied)
    return IntegrationReview(
        status=(
            IntegrationOwnershipStatus.REPAIRED if repairs else IntegrationOwnershipStatus.COHESIVE
        ),
        issues=tuple(review.warnings_for_next_level),
        repairs=repairs,
    )


__all__ = ["review_integration_contract", "run_parallel_integration_ownership_pass"]
