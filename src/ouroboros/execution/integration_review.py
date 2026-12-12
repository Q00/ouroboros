"""Coordinator review adapter for assembled acceptance-criterion slices."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
import json
import os
import re
from typing import Any

import anyio

from ouroboros.execution.integration_ownership import (
    IntegrationContract,
    IntegrationOwnershipResult,
    IntegrationOwnershipStatus,
    IntegrationReview,
    run_integration_ownership_pass,
)
from ouroboros.orchestrator import adaptive_concurrency, provider_effect_scope
from ouroboros.orchestrator.coordinator import CoordinatorReview, FileConflict
from ouroboros.orchestrator.coordinator_quota import consume_published_coordinator_pause
from ouroboros.orchestrator.level_context import LevelContext, extract_level_context
from ouroboros.orchestrator.parallel_executor_models import (
    ACExecutionResult,
    CoordinatorQuotaPause,
    ParallelExecutionStageResult,
)

CoordinatorReviewRunner = Callable[..., Awaitable[CoordinatorReview]]
AuthorityGuard = Callable[[], None]
_REQUIRED_REVIEW_FIELDS = frozenset(
    {"review_summary", "fixes_applied", "warnings_for_next_level", "conflicts_resolved"}
)


async def run_parallel_integration_ownership_pass(
    executor: Any,
    seed: object,
    results: list[ACExecutionResult],
    execution_id: str,
    stage_results: list[ParallelExecutionStageResult],
    authority_guard: AuthorityGuard,
    *,
    paused: bool = False,
    session_id: str = "",
    existing_coordinator_pause: object | None = None,
    resettle_after_repair: bool = True,
    integration_level: int | None = None,
    published_coordinator_pause_owner: Mapping[str, object] | None = None,
    level_contexts: list[LevelContext] | None = None,
) -> IntegrationOwnershipResult | None:
    """Run the execution-owned integration pass with coordinator context."""

    if paused or not getattr(executor, "_enable_integration_ownership", False):
        return None

    if existing_coordinator_pause is not None:
        return IntegrationOwnershipResult(
            status=IntegrationOwnershipStatus.FAILED,
            slice_count=len(results),
            error="integration review deferred until the coordinator pause is consumed",
            recoverable_coordinator_pause=existing_coordinator_pause,
        )
    conflicts = _detect_unreviewed_integration_conflicts(results, stage_results, level_contexts)
    if integration_level is None:
        integration_level = max((stage.stage_index for stage in stage_results), default=-1) + 2
    review_conflicts = conflicts or (
        FileConflict(
            file_path="(assembled product)",
            ac_indices=tuple(result.ac_index for result in results),
        ),
    )
    replayed = False

    async def coordinator_review(**kwargs: object) -> CoordinatorReview:
        nonlocal replayed
        restored = await executor._restore_completed_coordinator_review(
            execution_id=execution_id,
            session_id=session_id,
            level=integration_level,
            conflicts=list(review_conflicts),
        )
        if restored is not None:
            replayed = True
            return restored

        await executor._emit_coordinator_started(
            execution_id,
            session_id,
            integration_level,
            list(review_conflicts),
        )
        review = await executor._authority_coordinator_review(**kwargs)
        # Completed events persist the summary and artifact, but omit messages.
        # Preserve a provider failure before replay loses its error subtype.
        review = _normalize_provider_failure(review)
        review = review.with_recoverable_quota_state(
            now=datetime.now(UTC),
            default_pause_seconds=executor._usage_limit_pause_seconds,
        )
        await executor._emit_coordinator_runtime_events(execution_id, session_id, review)
        await executor._emit_coordinator_completed(execution_id, session_id, review)
        return review

    ownership = await run_integration_ownership_pass(
        seed=seed,
        results=results,
        review=partial(
            review_integration_contract,
            execution_id=execution_id,
            level_number=integration_level,
            workspace_root=executor._task_cwd or executor._adapter.working_directory,
            adaptive_controller=executor._adaptive_concurrency,
            coordinator_review=coordinator_review,
            authority_guard=authority_guard,
            conflicts=review_conflicts,
        ),
    )
    if ownership.recoverable_quota_pause is not None:
        pause = CoordinatorQuotaPause(
            execution_id=execution_id,
            session_id=session_id,
            level_number=integration_level,
            coordinator_aggregate_id=executor._coordinator_aggregate_id(
                execution_id, integration_level
            ),
            consequence=ownership.recoverable_quota_pause,
        )
        consumed = replayed and await consume_published_coordinator_pause(
            event_store=executor._event_store,
            pause=pause,
            published_owner=published_coordinator_pause_owner,
        )
        ownership = replace(
            ownership,
            recoverable_coordinator_pause=None if consumed else pause,
        )
    if resettle_after_repair and (
        ownership.status is IntegrationOwnershipStatus.REPAIRED
        or ownership.recoverable_quota_pause is not None
        or replayed
    ):
        settled_results, settled_stages, ownership = await _settle_final_results(
            executor, seed, results, stage_results, session_id, execution_id, ownership
        )
        results[:] = settled_results
        stage_results[:] = settled_stages
    return ownership


async def finalize_parallel_results(
    executor: Any,
    *,
    seed: object,
    results: list[ACExecutionResult],
    stage_results: list[ParallelExecutionStageResult],
    execution_id: str,
    session_id: str,
    authority_guard: AuthorityGuard,
    paused: bool,
    existing_coordinator_pause: object | None,
    integration_level: int | None = None,
    published_coordinator_pause_owner: Mapping[str, object] | None = None,
    level_contexts: list[LevelContext] | None = None,
) -> tuple[
    list[ACExecutionResult], list[ParallelExecutionStageResult], IntegrationOwnershipResult | None
]:
    """Review the assembled work, then settle the final workspace exactly once."""
    results = sorted(results, key=lambda result: result.ac_index)
    ownership = await run_parallel_integration_ownership_pass(
        executor,
        seed,
        results,
        execution_id,
        stage_results,
        authority_guard,
        paused=paused,
        session_id=session_id,
        existing_coordinator_pause=existing_coordinator_pause,
        resettle_after_repair=False,
        integration_level=integration_level,
        published_coordinator_pause_owner=published_coordinator_pause_owner,
        level_contexts=level_contexts,
    )
    return await _settle_final_results(
        executor, seed, results, stage_results, session_id, execution_id, ownership
    )


async def _settle_final_results(
    executor: Any,
    seed: object,
    results: list[ACExecutionResult],
    stage_results: list[ParallelExecutionStageResult],
    session_id: str,
    execution_id: str,
    ownership: IntegrationOwnershipResult | None,
) -> tuple[
    list[ACExecutionResult], list[ParallelExecutionStageResult], IntegrationOwnershipResult | None
]:
    """Publish evidence and stage snapshots together, preserving the legacy error path."""
    try:
        results, stage_results = await resettle_after_integration_repair(
            executor,
            seed=seed,
            results=results,
            stage_results=stage_results,
            session_id=session_id,
            execution_id=execution_id,
        )
    except Exception as exc:
        if ownership is None or ownership.status is IntegrationOwnershipStatus.BYPASSED:
            raise
        ownership = replace(
            ownership,
            status=IntegrationOwnershipStatus.FAILED,
            error=f"integration repair verification failed: {exc}",
        )
    else:
        if (
            ownership is not None
            and ownership.status
            in {IntegrationOwnershipStatus.REPAIRED, IntegrationOwnershipStatus.COHESIVE}
            and any(not result.success for result in results)
        ):
            ownership = replace(
                ownership,
                status=IntegrationOwnershipStatus.FAILED,
                error="integration repair failed final verification",
            )
    return results, stage_results, ownership


def _detect_unreviewed_integration_conflicts(
    results: list[ACExecutionResult],
    stage_results: list[ParallelExecutionStageResult],
    level_contexts: list[LevelContext] | None = None,
) -> tuple[FileConflict, ...]:
    """Find cross-slice conflicts that have not already received a stage review."""

    reviewed_conflicts = {
        (conflict.file_path, conflict.ac_indices)
        for stage in stage_results
        if stage.coordinator_review is not None
        for conflict in stage.coordinator_review.conflicts_detected
        if conflict.resolved
    }
    reviewed_conflicts.update(
        (conflict.file_path, conflict.ac_indices)
        for context in level_contexts or ()
        if context.coordinator_review is not None
        for conflict in context.coordinator_review.conflicts_detected
        if conflict.resolved
    )
    file_to_acs: dict[str, set[int]] = defaultdict(set)

    def visit(result: ACExecutionResult, root_ac_index: int) -> None:
        if result.conflict_files is not None:
            for file_path in result.conflict_files:
                file_to_acs[file_path].add(root_ac_index)
        else:
            for message in result.messages:
                if message.tool_name not in {"Write", "Edit"}:
                    continue
                tool_input = message.data.get("tool_input", {})
                if not isinstance(tool_input, Mapping):
                    continue
                file_path = tool_input.get("file_path")
                if isinstance(file_path, str) and file_path:
                    file_to_acs[file_path].add(root_ac_index)
        for sub_result in result.sub_results:
            visit(sub_result, root_ac_index)

    for result in results:
        visit(result, result.ac_index)
    return tuple(
        FileConflict(file_path=file_path, ac_indices=tuple(sorted(ac_indices)))
        for file_path, ac_indices in sorted(file_to_acs.items())
        if len(ac_indices) >= 2 and (file_path, tuple(sorted(ac_indices))) not in reviewed_conflicts
    )


def _normalize_provider_failure(review: CoordinatorReview) -> CoordinatorReview:
    if any(
        message.is_final
        and (
            message.is_error
            or message.data.get("is_error") is True
            or str(message.data.get("subtype", "")).startswith("error_")
        )
        for message in review.messages
    ):
        return replace(review, review_summary="Coordinator review failed: provider error result")
    return review


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate review field")
    return fields


def _structured_review_verdict(review: CoordinatorReview) -> Mapping[str, object] | None:
    """Require a single, explicit integration decision in the coordinator artifact."""
    if len(review.final_output) > 256_000:
        return None
    response = review.final_output.strip()
    fenced = re.fullmatch(r"```json\s*\n(.*?)\n```", response, re.DOTALL)
    try:
        value = json.loads(
            fenced.group(1) if fenced else response, object_pairs_hook=_unique_fields
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or not _REQUIRED_REVIEW_FIELDS.issubset(value):
        return None
    if type(value.get("integration_passed")) is not bool:
        return None
    if type(value["review_summary"]) is not str or not value["review_summary"].strip():
        return None
    if any(
        type(value[field]) is not list or any(type(item) is not str for item in value[field])
        for field in ("fixes_applied", "warnings_for_next_level", "conflicts_resolved")
    ):
        return None
    return value


async def resettle_after_integration_repair(
    executor: Any,
    *,
    seed: object,
    results: list[ACExecutionResult],
    stage_results: list[ParallelExecutionStageResult],
    session_id: str,
    execution_id: str,
) -> tuple[list[ACExecutionResult], list[ParallelExecutionStageResult]]:
    """Refresh verify evidence after the coordinator writes a repair."""

    original_indices = [result.ac_index for result in results]
    if len(set(original_indices)) != len(original_indices):
        raise ValueError("integration repair verification input has duplicate AC results")

    settled_results = await executor._settle_verify_gate_results(
        seed=seed,
        results=results,
        session_id=session_id,
        execution_id=execution_id,
    )
    settled_indices = [result.ac_index for result in settled_results]
    if len(set(settled_indices)) != len(settled_indices) or set(settled_indices) != set(
        original_indices
    ):
        raise ValueError("integration repair verification returned incomplete AC results")
    settled_by_index = {result.ac_index: result for result in settled_results}
    stage_results = [
        replace(
            stage,
            results=tuple(
                settled_by_index.get(result.ac_index, result) for result in stage.results
            ),
        )
        for stage in stage_results
    ]
    return settled_results, stage_results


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
    conflicts: tuple[FileConflict, ...] | None = None,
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
    review_conflicts = tuple(conflicts or ()) or (
        FileConflict(
            file_path="(assembled product)",
            ac_indices=tuple(result.ac_index for result in slices),
        ),
    )
    authority_guard()
    review: CoordinatorReview | None = None
    async with adaptive_controller.slot() as permit_epoch:
        authority_guard()
        provider_effect_scope.enter()
        try:
            review = await coordinator_review(
                execution_id=execution_id,
                conflicts=list(review_conflicts),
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
    review = _normalize_provider_failure(review)
    if review.review_summary.startswith("Coordinator review failed:"):
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            error=review.review_summary,
            recoverable_quota_pause=review.recoverable_quota_pause,
        )
    verdict = _structured_review_verdict(review)
    if verdict is None:
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            error="Coordinator review failed: unusable review output",
            recoverable_quota_pause=review.recoverable_quota_pause,
        )
    if verdict["integration_passed"] is not True:
        return IntegrationReview(
            status=IntegrationOwnershipStatus.FAILED,
            error=f"Coordinator review failed: integration verdict rejected: {verdict['review_summary']}",
            issues=tuple(review.warnings_for_next_level),
            repairs=tuple(review.fixes_applied),
            recoverable_quota_pause=review.recoverable_quota_pause,
        )
    repairs = tuple(review.fixes_applied)
    if not repairs and any(
        getattr(message, "tool_name", None) in {"Write", "Edit", "Bash"}
        for message in review.messages
    ):
        repairs = ("Coordinator modified the assembled workspace",)
    return IntegrationReview(
        status=(
            IntegrationOwnershipStatus.REPAIRED if repairs else IntegrationOwnershipStatus.COHESIVE
        ),
        issues=tuple(review.warnings_for_next_level),
        repairs=repairs,
        recoverable_quota_pause=review.recoverable_quota_pause,
    )


__all__ = [
    "resettle_after_integration_repair",
    "review_integration_contract",
    "run_parallel_integration_ownership_pass",
]
