"""A failed session can include recovered attempts, blocked dependents and sibling work."""

from datetime import UTC, datetime, timedelta

import pytest

from ouroboros.events.base import BaseEvent
from ouroboros.orchestrator.recovery_guidance import recovery_guidance

_NOW = datetime(2026, 12, 3, tzinfo=UTC)
_SESSION = "orch"
_EXEC = "exec"


def _hint(*events: BaseEvent) -> str:
    return recovery_guidance(events, session_id=_SESSION, execution_id=_EXEC) or ""


def _stop(index: int = 0, **metadata: object) -> BaseEvent:
    return BaseEvent(
        type="execution.ac.recovery_exhausted",
        aggregate_type="execution",
        aggregate_id=_EXEC,
        timestamp=_NOW,
        data={
            "execution_id": _EXEC,
            "session_id": _SESSION,
            "success": False,
            "root_ac_index": index,
            "retry_attempt": 2,
            "retry_termination_reason": "budget_exhausted",
            **metadata,
        },
    )


def _worker(**metadata: object) -> BaseEvent:
    return BaseEvent(
        type="execution.session.failed",
        aggregate_type="execution",
        aggregate_id="worker",
        timestamp=_NOW - timedelta(seconds=1),
        data={
            "execution_id": _EXEC,
            "orchestrator_session_id": _SESSION,
            "session_id": "worker-attempt",
            "success": False,
            "root_ac_index": 0,
            "ac_index": 0,
            "scope": "ac",
            "depth": 0,
            "session_role": "implementation",
            "retry_attempt": 2,
            "runtime_backend": "codex_cli",
            "error": "Selected model is at capacity. /private",
            **metadata,
        },
    )


@pytest.mark.parametrize(
    ("backend", "error", "action"),
    [
        ("codex_cli", "Selected model is at capacity. /private", "Retry later"),
        ("codex_cli", '{"error":{"code":"model_not_found","message":"/private"}}', "Choose"),
        ("claude", "Claude Agent SDK is not installed. /private", "Check the SDK"),
    ],
)
def test_specific_guidance_is_closed_and_order_independent(
    backend: str, error: str, action: str
) -> None:
    failure = _worker(runtime_backend=backend, error=error)
    hint = _hint(_stop(), failure)
    assert hint == _hint(failure, _stop())
    assert hint.startswith("Task 1 ") and action in hint
    assert "/private" not in hint


@pytest.mark.parametrize(
    "metadata",
    [
        {"retry_attempt": 1},
        {"orchestrator_session_id": "previous"},
        {"execution_id": "other"},
        {"session_scope_id": "other"},
        {"scope": "sub_ac"},
        {"session_role": "coordinator"},
        {"ac_index": False},
        {"depth": False},
        {"success": True},
        {"runtime_backend": "other"},
        {"error": "Test assertion failed: Selected model is at capacity. /private"},
        {"error": '{"error":' + "[" * 1500},
    ],
)
def test_foreign_or_ambiguous_runtime_events_keep_only_the_recovery_fact(metadata) -> None:
    assert _hint(_worker(**metadata), _stop()) == _hint(_stop())
    assert "Retry limit reached" in _hint(_stop())


def test_terminal_outcome_supersedes_attempts_reconciled_by_siblings() -> None:
    terminal = BaseEvent(
        type="orchestrator.session.failed",
        aggregate_type="session",
        aggregate_id=_SESSION,
        data={
            "acceptance_finalizations": [
                {
                    "execution_id": _EXEC,
                    "session_id": _SESSION,
                    "root_ac_index": index,
                    "final_retry_attempt": attempt,
                    "outcome": outcome,
                    "accepted": False,
                }
                for index, (outcome, attempt) in enumerate(
                    (("satisfied_externally", 2), ("failed", 2), ("failed", 3), ("succeeded", 2))
                )
            ]
        },
    )
    assert _hint(terminal, _worker(), *(_stop(i) for i in range(4))) == _hint(_stop(1))


def _judged(
    outcome: str,
    *,
    historical: bool = False,
    timestamp: datetime = _NOW + timedelta(seconds=1),
    **metadata: object,
) -> BaseEvent:
    data: dict[str, object] = {
        "execution_id": _EXEC,
        "session_id": _SESSION,
        "root_ac_index": 0,
        "retry_attempt": 2,
        "success": outcome == "succeeded",
        "outcome": outcome,
    }
    if not historical:
        data |= {"attempt_number": 3, "is_decomposed": False, "is_decomposed_child": False}
    return BaseEvent(
        type="execution.ac." + ("outcome_finalized" if historical else "attempt_judged"),
        aggregate_type="execution",
        aggregate_id=_EXEC,
        timestamp=timestamp,
        data={**data, **metadata},
    )


def test_a_blocked_task_is_named_and_its_skipped_dependent_is_not() -> None:
    """A route refused before any worker started leaves a judgment and a stop, nothing else."""
    refused = _judged("blocked", timestamp=_NOW - timedelta(seconds=1))
    stop = _stop(retry_termination_reason="not_retryable", human_handoff_required=True)
    dependent = _judged("blocked", root_ac_index=1)

    assert _hint(refused, stop, dependent).startswith("Task 1 — Review required.")
    assert not _hint(dependent)


@pytest.mark.parametrize(
    "judged",
    [
        _judged("succeeded"),
        _judged("succeeded", is_decomposed=True, is_decomposed_child=True),
        _judged("succeeded", historical=True),
    ],
)
def test_a_task_that_later_succeeded_is_not_a_cause(judged: BaseEvent) -> None:
    assert not _hint(_stop(), judged)


def test_an_invalid_or_foreign_judgment_does_not_hide_a_failure() -> None:
    for judged in (
        _judged("failed", success=True),
        _judged("succeeded", attempt_number=9),
        _judged("succeeded", session_id="previous"),
        _judged("succeeded", execution_id="other"),
    ):
        assert _hint(_stop(), judged) == _hint(_stop())


def test_stops_from_another_run_and_malformed_fields_do_not_become_guidance() -> None:
    assert not _hint(
        _stop(session_id="previous"),
        _stop(execution_id="other"),
        _stop(root_ac_index=True),
        _stop(root_ac_index=-1),
        _stop(retry_attempt=False),
        _stop(retry_termination_reason=["/private"]),
        _stop(success=True),
    )


def test_long_group_is_bounded_and_numbers_are_sorted() -> None:
    hint = _hint(*(_stop(i) for i in reversed(range(100))))
    assert hint.startswith("Tasks 1, 2, 3, 4, 5 and 95 more")
    assert len(hint) < 160
