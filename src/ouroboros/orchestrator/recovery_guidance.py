"""Local status hints for failed runs. Never copy provider or task text to a hint.

Recovery belongs to the orchestrator session, but each worker attempt has its
own aggregate and session. Only a matching root attempt can explain a stop.
This projection is for display only. It cannot change retry or telemetry policy.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
import json
from typing import Any

from ouroboros.events.base import BaseEvent

_STOP_HINTS = {
    "budget_exhausted": "Retry limit reached. Review the last attempt before retrying.",
    "routes_exhausted": "No recovery routes left. Check the available runtimes.",
    "no_eligible_route": "No eligible runtime. Check the runtime configuration.",
    "repeated_failure_early_stop": "The same failure repeated. Review the last attempt.",
    "not_retryable": "Automatic retry stopped. Review the failed task.",
    "alternate_harness_exhausted": "The alternate runtime also failed. Review both attempts.",
}


def _worker_hint(data: dict[str, Any]) -> str | None:
    """Recognize only known worker diagnostics. An unknown error stays private."""
    backend = data.get("runtime_backend")
    error = data.get("error")
    if not isinstance(error, str):
        return None
    error = error[:4096].strip()
    if backend == "codex_cli":
        if error.startswith("Selected model is at capacity."):
            return "Model at capacity. Retry later or select another model."
        if error.startswith("{"):
            try:
                payload = json.loads(error)
            except (ValueError, RecursionError):
                return None
            detail = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(detail, dict) and detail.get("code") == "model_not_found":
                return "Model unavailable. Choose a model supported by this account."
    if backend == "claude" and error.startswith("Claude Agent SDK is not installed"):
        return "Claude Agent SDK missing. Check the SDK environment or use the Claude CLI."
    if (
        backend == "claude_mcp"
        and error.startswith(("You've hit your weekly limit", "You’ve hit your weekly limit"))
        and "out of usage credits" in error[:160]
    ):
        return "Claude weekly limit reached. Wait for credits to reset before retrying."
    return None


def _task_label(numbers: list[int]) -> str:
    if len(numbers) == 1:
        return f"Task {numbers[0]}"
    label = "Tasks " + ", ".join(map(str, numbers[:5]))
    if len(numbers) > 5:
        label += f" and {len(numbers) - 5} more"
    return label


def _order(event: BaseEvent) -> tuple[datetime, str]:
    stamp = event.timestamp
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC), event.id)


def _final_failures(
    terminal: BaseEvent | None, session_id: str, execution_id: str
) -> set[tuple[int, int]] | None:
    """A terminal plan supersedes earlier exhaustion when sibling work satisfied a task."""
    if terminal is None or "acceptance_finalizations" not in terminal.data:
        return None  # Legacy sessions have only the task events.
    plan = terminal.data["acceptance_finalizations"]
    if not isinstance(plan, list):
        return set()
    return {
        (row["root_ac_index"], row["final_retry_attempt"])
        for row in plan
        if isinstance(row, dict)
        and row.get("session_id") == session_id
        and row.get("execution_id") == execution_id
        and row.get("outcome") in ("failed", "blocked")
        and type(row.get("root_ac_index")) is int
        and type(row.get("final_retry_attempt")) is int
    }


def recovery_guidance(
    events: Iterable[BaseEvent], *, session_id: str, execution_id: str
) -> str | None:
    """Summarize the tasks that ran out of recovery options in a failed session."""
    if not session_id or not execution_id:
        return None
    terminal: BaseEvent | None = None
    stops: dict[int, BaseEvent] = {}
    judgements: dict[int, BaseEvent] = {}
    workers: dict[tuple[int, int], BaseEvent] = {}
    for event in events:
        if (
            event.type == "orchestrator.session.failed"
            and event.aggregate_type == "session"
            and event.aggregate_id == session_id
        ):
            if terminal is None or _order(event) > _order(terminal):
                terminal = event
            continue
        data = event.data
        if event.aggregate_type != "execution" or data.get("execution_id") != execution_id:
            continue
        index = data.get("root_ac_index")
        attempt = data.get("retry_attempt")
        if type(index) is not int or not 0 <= index < 1_000_000:
            continue
        if type(attempt) is not int or attempt < 0:
            continue
        if event.aggregate_id == execution_id and data.get("session_id") == session_id:
            if event.type == "execution.ac.recovery_exhausted" and data.get("success") is False:
                target = stops
            elif event.type == "execution.ac.attempt_judged" and not data.get(
                "is_decomposed_child"
            ):
                target = judgements
            else:
                continue
            previous = target.get(index)
            if previous is None or _order(event) > _order(previous):
                target[index] = event
        elif (
            event.type in ("execution.session.failed", "execution.session.completed")
            and data.get("orchestrator_session_id") == session_id
            and data.get("scope") == "ac"
            and data.get("node_kind", "ac") == "ac"
            and data.get("session_scope_id", event.aggregate_id) == event.aggregate_id
            and data.get("session_role") == "implementation"
            and type(data.get("depth")) is int
            and data.get("depth") == 0
            and type(data.get("ac_index")) is int
            and data.get("ac_index") == index
        ):
            key = index, attempt
            previous = workers.get(key)
            if previous is None or _order(event) > _order(previous):
                workers[key] = event

    final = _final_failures(terminal, session_id, execution_id)
    groups: dict[str, list[int]] = defaultdict(list)
    for index, stop in sorted(stops.items()):
        key = index, stop.data["retry_attempt"]
        if final is not None and key not in final:
            continue
        # A skipped dependent or a task that later succeeded is not a cause.
        judgement = judgements.get(index)
        if judgement is not None and (
            judgement.data.get("outcome") == "blocked"
            or judgement.data.get("success") is True
            or judgement.data["retry_attempt"] > stop.data["retry_attempt"]
        ):
            continue
        worker = workers.get(key)
        hint = None
        if (
            worker is not None
            and worker.type == "execution.session.failed"
            and worker.data.get("success") is False
            and _order(worker)[0] <= _order(stop)[0]
        ):
            hint = _worker_hint(worker.data)
        reason = stop.data.get("retry_termination_reason")
        if not hint and isinstance(reason, str):
            hint = _STOP_HINTS.get(reason)
        if stop.data.get("human_handoff_required") is True:
            hint = "Review required. " + (hint or "Check the last attempt.")
        if hint:
            groups[hint].append(index + 1)
    lines = [f"{_task_label(tasks)} — {hint}" for hint, tasks in list(groups.items())[:3]]
    if len(groups) > 3:
        lines.append("See the execution events for additional failures.")
    return "\n".join(lines) or None
