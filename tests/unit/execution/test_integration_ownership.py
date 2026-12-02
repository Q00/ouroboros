"""Tests for the whole-product ownership pass."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from ouroboros.core.seed import Seed, SourcedScope
from ouroboros.execution.integration_ownership import (
    IntegrationOwnershipStatus,
    IntegrationReview,
    build_integration_contract,
    run_integration_ownership_pass,
)


def _seed() -> Seed:
    return Seed.from_dict(
        {
            "goal": "Build a cohesive application",
            "acceptance_criteria": ["The shell works", "The controls work"],
            "ontology_schema": {"name": "App", "description": "d"},
            "metadata": {"ambiguity_score": 0.1},
        }
    )


@dataclass
class _Slice:
    ac_index: int
    success: bool = True
    error: str | None = None


@pytest.mark.asyncio
async def test_multiple_slices_receive_one_shared_contract() -> None:
    seen: list[tuple[str, tuple[object, ...]]] = []

    async def review(contract, slices):
        seen.append((contract.to_prompt_text(), slices))
        return IntegrationReview(IntegrationOwnershipStatus.COHESIVE)

    result = await run_integration_ownership_pass(
        seed=_seed(),
        results=(_Slice(0), _Slice(1)),
        review=review,
    )

    assert result.status is IntegrationOwnershipStatus.COHESIVE
    assert result.passed
    assert len(seen) == 1
    assert "Build a cohesive application" in seen[0][0]
    assert "The shell works" in seen[0][0]
    assert seen[0][1][0].ac_index == 0


@pytest.mark.asyncio
async def test_repaired_seam_is_reported_as_passed() -> None:
    async def review(_contract, _slices):
        return IntegrationReview(
            IntegrationOwnershipStatus.REPAIRED,
            issues=("entrypoint mismatch",),
            repairs=("wired the shared state into the entrypoint",),
        )

    result = await run_integration_ownership_pass(
        seed=_seed(),
        results=(_Slice(0), _Slice(1)),
        review=review,
    )

    assert result.status is IntegrationOwnershipStatus.REPAIRED
    assert result.issues == ("entrypoint mismatch",)
    assert result.repairs == ("wired the shared state into the entrypoint",)
    assert result.passed


@pytest.mark.asyncio
async def test_single_slice_bypasses_reviewer() -> None:
    async def review(_contract, _slices):
        raise AssertionError("single-slice execution must bypass integration review")

    result = await run_integration_ownership_pass(
        seed=_seed(),
        results=(_Slice(0),),
        review=review,
    )

    assert result.status is IntegrationOwnershipStatus.BYPASSED
    assert result.slice_count == 1
    assert result.passed


@pytest.mark.asyncio
async def test_slice_failure_propagates_without_review() -> None:
    async def review(_contract, _slices):
        raise AssertionError("failed slices must stop before integration review")

    result = await run_integration_ownership_pass(
        seed=_seed(),
        results=(_Slice(0), _Slice(1, success=False, error="worker failed")),
        review=review,
    )

    assert result.status is IntegrationOwnershipStatus.FAILED
    assert result.error == "worker failed"
    assert not result.passed


@pytest.mark.asyncio
async def test_reviewer_failure_propagates() -> None:
    async def review(_contract, _slices):
        raise RuntimeError("provider unavailable")

    result = await run_integration_ownership_pass(
        seed=_seed(),
        results=(_Slice(0), _Slice(1)),
        review=review,
    )

    assert result.status is IntegrationOwnershipStatus.FAILED
    assert result.error == "provider unavailable"
    assert not result.passed


def test_contract_prefers_sourced_scope() -> None:
    contract = build_integration_contract(_seed())

    assert contract.acceptance_criteria == ("The shell works", "The controls work")


def test_contract_uses_canonical_sourced_criterion_fallback() -> None:
    seed = _seed().model_copy(
        update={
            "sourced_scope": SourcedScope(
                goal="Build a cohesive application",
                acceptance_criteria=(),
            )
        }
    )

    contract = build_integration_contract(seed)

    assert contract.acceptance_criteria == ("Resolve the request as stated in the goal.",)
