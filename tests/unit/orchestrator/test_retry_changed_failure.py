"""The retry loop keeps its budget while a failure changes and stops when it repeats."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
from ouroboros.orchestrator.parallel_executor_models import ACExecutionOutcome, ACExecutionResult
from ouroboros.orchestrator.verifier import VerifierVerdict
from ouroboros.orchestrator.verify_gate_outcome import _VerifyGateOutcome
from tests.unit.orchestrator.test_parallel_executor_verify_by_default import (
    _seed_with_specs,
    _StubAdapter,
)


def _rejected(output: str, reason: str = "verify_command exited 1") -> ACExecutionResult:
    """A result as the verify gate returns it: one failure class for every rejection."""
    return ACExecutionResult(
        ac_index=0,
        ac_content="ac",
        success=False,
        error=reason,
        outcome=ACExecutionOutcome.FAILED,
        atomic_verifier_verdict=VerifierVerdict(
            passed=False, reasons=(reason,), failure_class="EVIDENCE_MISSING"
        ),
        verify_gate_outcome=_VerifyGateOutcome(passed=False, reason=reason, output_tail=output),
    )


async def _prompts(
    tmp_path: Any, results: list[ACExecutionResult], criterion: Any = "ac"
) -> list[str]:
    executor = ParallelACExecutor(
        adapter=_StubAdapter(str(tmp_path)),
        event_store=AsyncMock(),
        console=MagicMock(),
        enable_decomposition=False,
        run_verify_commands=False,
        ac_retry_attempts=3,
    )
    prompts: list[str] = []

    async def fake_batch(**kwargs: Any) -> list[ACExecutionResult]:
        prompts.append((kwargs.get("retry_prompts") or {}).get(0, ""))
        return [results[len(prompts) - 1]]

    executor._execute_ac_batch = fake_batch  # type: ignore[method-assign]
    await executor._run_batch_with_verify_and_retry(
        seed=_seed_with_specs(criterion),
        batch_executable=[0],
        session_id="s",
        execution_id="e",
        tools=[],
        tool_catalog=None,
        system_prompt="sys",
        level_contexts=[],
        ac_retry_attempts={0: 0},
        execution_counters=None,
    )
    return prompts


async def _dispatches(tmp_path: Any, results: list[ACExecutionResult]) -> int:
    return len(await _prompts(tmp_path, results))


@pytest.mark.asyncio
async def test_a_changing_failure_keeps_the_whole_budget(tmp_path: Any) -> None:
    outputs = ["10 failed", "4 failed", "1 failed", "2 failed"]
    assert await _dispatches(tmp_path, [_rejected(output) for output in outputs]) == 4


@pytest.mark.asyncio
async def test_a_changing_reason_keeps_the_whole_budget(tmp_path: Any) -> None:
    reasons = ["exited 2", "exited 1", "output_assertion not found", "exited 1"]
    assert await _dispatches(tmp_path, [_rejected("", reason) for reason in reasons]) == 4


@pytest.mark.asyncio
async def test_the_same_failure_twice_stops_early(tmp_path: Any) -> None:
    assert await _dispatches(tmp_path, [_rejected("9 failed"), _rejected("9 failed")]) == 2


@pytest.mark.asyncio
async def test_progress_then_the_same_failure_stops_early(tmp_path: Any) -> None:
    outputs = ["9 failed", "2 failed", "2 failed"]
    assert await _dispatches(tmp_path, [_rejected(output) for output in outputs]) == 3


@pytest.mark.asyncio
async def test_a_retry_sees_every_earlier_failure_once(tmp_path: Any) -> None:
    outputs = ["expected 45s", "expected 1m 05s", "expected -5s", "expected 0s"]
    prompts = await _prompts(tmp_path, [_rejected(output) for output in outputs])

    assert "### Earlier attempts" not in prompts[0] + prompts[1]
    assert "- Attempt 1: expected 45s" in prompts[2] and "Attempt 2" not in prompts[2]
    assert "- Attempt 1: expected 45s" in prompts[3]
    assert "- Attempt 2: expected 1m 05s" in prompts[3] and "Attempt 3" not in prompts[3]
    assert prompts[3].count("expected -5s") == 1


@pytest.mark.asyncio
async def test_earlier_failures_are_redacted_and_bounded(tmp_path: Any) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="run-hidden-check --strict", output_assertion="SECRET_42"
    )
    outputs = ["want SECRET_42 now", "run-hidden-check --strict failed", "x " * 5_000, "last"]
    prompts = await _prompts(tmp_path, [_rejected(output) for output in outputs], spec)

    assert "SECRET_42" not in "".join(prompts)
    assert "run-hidden-check" not in "".join(prompts)
    assert len(prompts[3].split("Compare these with")[0]) < 3_200


@pytest.mark.asyncio
async def test_an_attempt_without_check_output_is_still_listed(tmp_path: Any) -> None:
    prompts = await _prompts(
        tmp_path, [_rejected(""), _rejected("1 failed"), _rejected(""), _rejected("2")]
    )

    assert "- Attempt 1: no check output" in prompts[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["retry in {}s", "1 failed in 0.1{}s", "x" * 2_500 + "{}"])
async def test_any_difference_in_the_output_is_a_change(tmp_path: Any, line: str) -> None:
    outputs = [line.format(number)[-2_000:] for number in (1, 2, 3, 4)]
    assert await _dispatches(tmp_path, [_rejected(output) for output in outputs]) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", ["OK", "K", "x"])
async def test_an_entry_ends_where_the_output_ends(tmp_path: Any, hidden: str) -> None:
    spec = AcceptanceCriterionSpec(
        description="ac", verify_command="run-hidden-check --strict", output_assertion=hidden
    )
    first = (f"{hidden}\n" * 1_000)[-1_980:] + "FAILED test_price"
    prompts = await _prompts(tmp_path, [_rejected(t) for t in (first, "2", "3", "4")], spec)

    entry = prompts[2].split("- Attempt 1: ")[1].split("\nCompare these with")[0]
    assert entry.endswith("FAILED test_price")
    assert len(entry) <= 1_000


@pytest.mark.asyncio
async def test_an_entry_with_many_lines_keeps_the_bound(tmp_path: Any) -> None:
    outputs = ["x\n" * 499 + "yy", "second", "third", "fourth"]
    prompts = await _prompts(tmp_path, [_rejected(output) for output in outputs])

    entry = prompts[2].split("- Attempt 1: ")[1].split("\nCompare these with")[0]
    assert len(entry) == 1_000
    assert entry.endswith("x\n  yy")


@pytest.mark.asyncio
async def test_each_criterion_keeps_its_own_history(tmp_path: Any) -> None:
    executor = ParallelACExecutor(
        adapter=_StubAdapter(str(tmp_path)),
        event_store=AsyncMock(),
        console=MagicMock(),
        enable_decomposition=False,
        run_verify_commands=False,
        ac_retry_attempts=2,
    )
    prompts: list[dict[int, str]] = []

    async def fake_batch(**kwargs: Any) -> list[ACExecutionResult]:
        prompts.append(kwargs.get("retry_prompts") or {})
        return [
            replace(_rejected(f"criterion {index} try {len(prompts)}"), ac_index=index)
            for index in kwargs["batch_indices"]
        ]

    executor._execute_ac_batch = fake_batch  # type: ignore[method-assign]
    await executor._run_batch_with_verify_and_retry(
        seed=_seed_with_specs("first", "second"),
        batch_executable=[0, 1],
        session_id="s",
        execution_id="e",
        tools=[],
        tool_catalog=None,
        system_prompt="sys",
        level_contexts=[],
        ac_retry_attempts={0: 0, 1: 0},
        execution_counters=None,
    )

    for index in (0, 1):
        assert f"- Attempt 1: criterion {index} try 1" in prompts[2][index]
        assert f"criterion {1 - index}" not in prompts[2][index]
