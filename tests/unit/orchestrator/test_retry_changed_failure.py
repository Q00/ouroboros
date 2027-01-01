"""The retry loop keeps its budget while a failure changes and stops when it repeats."""

from __future__ import annotations

from dataclasses import replace
import io
import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from _pytest._io import TerminalWriter
from _pytest.terminal import format_session_duration
import pytest

from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
from ouroboros.orchestrator.parallel_executor_models import ACExecutionOutcome, ACExecutionResult
from ouroboros.orchestrator.retry_hints import is_same_failure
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
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("9 failed", "9 failed"),
        ("9 failed in 1.20s", "9 failed in 3.41s"),
        ("Ran 3 tests in 0.001s\n\nFAILED", "Ran 3 tests in 0.214s\n\nFAILED"),
        (
            "E  assert 1 == 2\n=== 1 failed, 12 passed, 2 warnings in 59.90s ===\n",
            "E  assert 1 == 2\n=== 1 failed, 12 passed, 2 warnings in 61.20s (0:01:01) ===\n",
        ),
    ],
)
async def test_the_same_failure_twice_stops_early(tmp_path: Any, first: str, second: str) -> None:
    assert await _dispatches(tmp_path, [_rejected(first), _rejected(second)]) == 2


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
@pytest.mark.parametrize(
    "line",
    [
        "AssertionError: expected 'retry in 5s', got 'retry in {}s'",
        "build finished in {}s",
        "3 jobs in {}s",
        "log: 1 failed in {}s, limit 5s",
    ],
)
async def test_a_time_the_program_prints_is_a_change(tmp_path: Any, line: str) -> None:
    outputs = [line.format(seconds) for seconds in (1, 2, 3, 4)]
    assert await _dispatches(tmp_path, [_rejected(output) for output in outputs]) == 4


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


_DURATIONS = (0.004, 7.15, 59.9, 61.2, 3_599.0, 4_000.5, 90_061.0)
_COUNTS = (
    "no tests ran",
    "1 failed",
    "12 failed, 3 passed, 1 skipped, 2 deselected, 1 xfailed, 1 xpassed, 1 warning, 2 errors",
    "1 failed, 1 rerun",
    "1 failed, 3 subtests passed",
    "no tests collected",
    "no tests collected (4 deselected)",
    "1 test collected, 1 error",
    "3/7 tests collected (4 deselected), 2 errors",
)


def _pytest_summary(counts: str, seconds: float, *, quiet: bool, color: bool) -> str:
    """The summary line, laid out by pytest itself."""
    message = f"{counts} in {format_session_duration(seconds)}"
    stream = io.StringIO()
    writer = TerminalWriter(stream)
    writer.hasmarkup = color
    writer.fullwidth = 80
    if quiet:
        writer.line(message, red=True)
    else:
        writer.sep("=", message, fullwidth=80, red=True)
    return stream.getvalue()


@pytest.mark.parametrize("before", ["", "E  assert 1 == 2\n" * 200], ids=["short", "cut"])
@pytest.mark.parametrize("color", [False, True])
@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("counts", _COUNTS)
def test_the_run_time_of_pytest_never_hides_a_repeat(
    counts: str, quiet: bool, color: bool, before: str
) -> None:
    tails = [
        (before + _pytest_summary(counts, seconds, quiet=quiet, color=color))[-2000:]
        for seconds in _DURATIONS
    ]
    for first in tails:
        assert all(is_same_failure(_rejected(first), _rejected(second)) for second in tails)
    other = (before + _pytest_summary("2 failed", 7.15, quiet=quiet, color=color))[-2000:]
    assert not any(is_same_failure(_rejected(tail), _rejected(other)) for tail in tails)


def test_any_other_change_in_a_tail_is_seen() -> None:
    rng = random.Random(3319)
    summary = [_pytest_summary("1 failed", time, quiet=False, color=False) for time in (7.1, 61.0)]
    for length in (40, 1_800, 4_000):
        for _ in range(300):
            body = "".join(rng.choice("ab 12=s\n") for _ in range(length)) + "\n"
            first, second = ((body + line)[-2000:] for line in summary)
            assert is_same_failure(_rejected(first), _rejected(second))
            # Both tails show the body from here on.
            shown = min(len(first), len(second)) - len(max(summary, key=len))
            at = len(second) - len(summary[1]) - 1 - rng.randrange(shown)
            changed = second[:at] + "Z" + second[at + 1 :]
            assert not is_same_failure(_rejected(first), _rejected(changed))


@pytest.mark.parametrize("quiet", [False, True])
def test_a_run_time_that_moves_the_cut_never_hides_a_repeat(quiet: bool) -> None:
    summaries = [
        _pytest_summary("1 failed", seconds, quiet=quiet, color=False) for seconds in _DURATIONS
    ]
    for length in range(1_880, 2_010):
        body = "".join(f"{number % 10}" for number in range(length)) + "\n"
        tails = [(body + summary)[-2000:] for summary in summaries]
        for first in tails:
            for second in tails:
                assert is_same_failure(_rejected(first), _rejected(second))
                # A change that both tails show is never taken for a moved cut.
                changed = second[:1_850] + "Z" + second[1_851:]
                assert changed != second
                assert not is_same_failure(_rejected(first), _rejected(changed))


def test_a_whole_output_is_not_the_end_of_a_cut_one() -> None:
    cut = ("E  assert 1 == 2\n" * 200 + "1 failed in 7.15s\n")[-2000:]
    assert not is_same_failure(_rejected("1 failed in 4.40s\n"), _rejected(cut))
    assert not is_same_failure(_rejected(cut), _rejected("1 failed in 4.40s\n"))


@pytest.mark.parametrize("seconds", [0.12, 61.2, 90_061.0])
@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("counts", _COUNTS)
def test_any_other_text_in_a_summary_line_is_compared(
    counts: str, quiet: bool, seconds: float
) -> None:
    line = _pytest_summary(counts, seconds, quiet=quiet, color=False).rstrip("\n")
    for position in range(line.index(counts), line.index(counts) + len(counts) + len(" in ")):
        changed = f"{line[:position]}Z{line[position + 1 :]}"
        assert not is_same_failure(_rejected(line), _rejected(changed))
    for extra in (" (test_price)", " price", "(0:00:01)", " (1:2)", " ="):
        assert not is_same_failure(_rejected(line), _rejected(line + extra))
        assert not is_same_failure(_rejected(line), _rejected(extra + line))
        assert not is_same_failure(_rejected(line + extra), _rejected(line + extra + "!"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line",
    [
        "1 failed in 0.12s (test_{})",
        "=== 1 failed in 0.12s (test_{}) ===",
        "1 failed in {}s",
        "Ran 3 tests in 0.001s (case {})",
        "= 1 failed in 0.1{}s",
    ],
)
async def test_a_changing_note_on_a_summary_keeps_the_budget(tmp_path: Any, line: str) -> None:
    outputs = [line.format(number) for number in (1, 2, 3, 4)]
    assert await _dispatches(tmp_path, [_rejected(output) for output in outputs]) == 4
