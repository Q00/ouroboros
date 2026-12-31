"""Assertion-safe retry hints derived from harness and worker traces."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any

from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.harness.deliver_gate import load_ac_evidence_manifest
from ouroboros.harness.journal import EvidenceKind, EvidenceManifest
from ouroboros.observability.logging import get_logger
from ouroboros.orchestrator.contract_redaction import (
    HiddenValueReach,
    contains_transformed_hidden_contract_value,
    contains_unsupported_terminal_control,
    hidden_value_spans,
    redact_hidden_contract_values,
    replace_spans,
    transformed_value_reach,
)
from ouroboros.orchestrator.decomposition_policy import redact_and_truncate_text
from ouroboros.orchestrator.evidence.runtime_metadata import _STALL_SENTINEL
from ouroboros.orchestrator.execution_runtime_scope import build_ac_runtime_identity
from ouroboros.orchestrator.failure_taxonomy import FailureClass, classify_hard_precondition
from ouroboros.orchestrator.parallel_executor_models import (
    ACExecutionOutcome,
    ACExecutionResult,
    package_failure_class,
    package_repair,
)
from ouroboros.orchestrator.verify_gate_outcome import _VERIFY_OUTPUT_TAIL_CHARS
from ouroboros.resilience.lateral import build_lateral_change_of_approach_directive

if TYPE_CHECKING:
    from ouroboros.orchestrator.parallel_executor import _VerifyGateOutcome


_MAX_HINT_CHARS = 4_000
_MAX_TRACE_FACTS = 12
# Stands for one removed copy while the output is examined; no check prints it.
_REMOVED = "\ue000"
_MAX_REDACTION_WINDOW_CHARS = 1_000_000
log = get_logger(__name__)


def _sanitize_fragment(
    text: str, spec: AcceptanceCriterionSpec | None, *, max_chars: int = _MAX_HINT_CHARS
) -> str:
    """Redact exact values and drop fragments carrying transformed variants."""

    if spec is None:
        return redact_and_truncate_text(text, max_chars=max_chars)
    if contains_unsupported_terminal_control(text):
        return ""
    hidden_values = (spec.verify_command, spec.output_assertion)
    if contains_transformed_hidden_contract_value(text, hidden_values) or any(
        transformed_value_reach(text, value, len(text)) is HiddenValueReach.IN_TAIL
        for value in hidden_values
        if value
    ):
        return ""
    sanitized = redact_hidden_contract_values(text, hidden_values)
    return redact_and_truncate_text(sanitized, max_chars=max_chars)


def worker_output_tail(output: str, spec: AcceptanceCriterionSpec) -> str:
    """Return the tail of a check's whole output that a worker may read.

    Hidden values are removed before the cut. Afterwards, part of a quoted or
    prefixed value can remain that no detector recognises.
    """
    hidden = tuple(value for value in (spec.verify_command, spec.output_assertion) if value)
    size = 2 * _VERIFY_OUTPUT_TAIL_CHARS + 16 * max(map(len, hidden), default=0)
    while True:
        window = output[-size:]
        spans = hidden_value_spans(window, hidden)
        redacted = replace_spans(window, spans, _REMOVED)
        # How much of the output the shown tail stands for, removed copies included.
        removed = redacted[-_VERIFY_OUTPUT_TAIL_CHARS:].count(_REMOVED)
        shown = _VERIFY_OUTPUT_TAIL_CHARS + sum(
            end - start for start, end in spans[len(spans) - min(removed, len(spans)) :]
        )
        reach = [transformed_value_reach(window, value, shown) for value in hidden]
        if HiddenValueReach.IN_TAIL in reach:
            return ""
        if len(window) == len(output) or HiddenValueReach.MAY_START_EARLIER not in reach:
            break
        if size >= _MAX_REDACTION_WINDOW_CHARS:
            return ""
        size *= 2
    if contains_unsupported_terminal_control(window):
        return ""
    tail = redacted[-_VERIFY_OUTPUT_TAIL_CHARS:].replace(_REMOVED, "[REDACTED CONTRACT VALUE]")
    return _sanitize_fragment(tail, spec, max_chars=len(tail))[-_VERIFY_OUTPUT_TAIL_CHARS:]


def _worker_output(outcome: Any, spec: AcceptanceCriterionSpec | None) -> str:
    if outcome.worker_output_tail is not None:
        return _sanitize_fragment(outcome.worker_output_tail, spec)
    if spec is not None and len(outcome.output_tail) >= _VERIFY_OUTPUT_TAIL_CHARS:
        # Restored from a checkpoint: the whole output is gone, so the cut end of
        # a hidden value cannot be ruled out.
        return ""
    return _sanitize_fragment(outcome.output_tail, spec)


def _entry_fact(entry: Any) -> str | None:
    payload = entry.payload
    if not isinstance(payload, Mapping):
        return None
    status = "succeeded" if entry.ok is True else "failed" if entry.ok is False else "pending"
    preview = payload.get("args_preview")
    if not isinstance(preview, str) or not preview.strip():
        preview = payload.get("tool_name")
    if not isinstance(preview, str) or not preview.strip():
        return None
    if entry.kind is EvidenceKind.COMMAND_EXECUTED:
        return f"Command observed ({status}): {preview.strip()}"
    if entry.kind is EvidenceKind.FILE_MODIFIED:
        return f"File operation observed ({status}): {preview.strip()}"
    return None


def _manifest_facts(
    manifest: EvidenceManifest | None,
    spec: AcceptanceCriterionSpec | None,
) -> tuple[str, ...]:
    if manifest is None:
        return ()
    facts: list[str] = []
    for entry in manifest.entries:
        fact = _entry_fact(entry)
        if fact is None:
            continue
        sanitized = _sanitize_fragment(fact, spec)
        if sanitized:
            facts.append(sanitized)
        if len(facts) >= _MAX_TRACE_FACTS:
            break
    return tuple(facts)


def build_assertion_safe_retry_hint(
    *,
    outcome: _VerifyGateOutcome | None,
    result: ACExecutionResult,
    manifest: EvidenceManifest | None,
    spec: AcceptanceCriterionSpec | None,
) -> str:
    """Build a deterministic hint without exposing harness grading inputs."""

    sections: list[str] = []
    if outcome is not None:
        observations: list[str] = []
        if outcome.missing_artifacts:
            observations.append(
                "Missing required artifacts: " + ", ".join(outcome.missing_artifacts)
            )
        if outcome.reason:
            observations.append("Harness verification failed: " + outcome.reason)
        if outcome.workspace_mutated:
            observations.append(
                "verify_command itself created, modified, or deleted workspace files. "
                "Verification must only observe. If your tests or the program under "
                "test write state (fixtures, JSON stores, logs, generated data), make "
                "them write to a temporary directory instead of the workspace. "
                "Bytecode caches and Git-ignored outputs are already exempt, so "
                "disabling them changes nothing."
            )
        if observations:
            sections.append(
                "### Harness observations\n"
                + "\n".join(f"- {_sanitize_fragment(item, spec)}" for item in observations)
            )
        if outcome.output_tail:
            output_tail = _worker_output(outcome, spec)
            if output_tail:
                sections.append("### Harness verification output (tail)\n" + output_tail)

    facts = _manifest_facts(manifest, spec)
    if facts:
        sections.append("### Observed work trace\n" + "\n".join(f"- {fact}" for fact in facts))

    if outcome is None:
        fallback = result.error or result.final_message or ""
        if fallback:
            sanitized = _sanitize_fragment(fallback, spec)
            if sanitized:
                sections.append("### Last error (tail)\n" + sanitized[-500:])

    return redact_and_truncate_text("\n\n".join(sections), max_chars=_MAX_HINT_CHARS)


def build_ac_retry_prompt(
    *,
    failure_class: str | None,
    outcome: _VerifyGateOutcome | None,
    result: ACExecutionResult,
    ac_content: str,
    is_repeated_failure: bool,
    manifest: EvidenceManifest | None = None,
    spec: AcceptanceCriterionSpec | None = None,
    earlier_attempts: str = "",
) -> str:
    """Build assertion-safe retry coaching for one re-dispatched AC."""

    # Keep the call signature, but let AtomicPromptBuilder supply the outcome.
    # The Seed's raw criterion can be hidden, or just one of a shared attempt's
    # criteria. Repeating it as the retry objective would change the assignment.
    del ac_content
    parts: list[str] = [earlier_attempts] if earlier_attempts else []
    if failure_class:
        parts.append(f"### Prior failure classification\n{failure_class}")
    if repair := package_repair(result):
        # The frozen check package failed this criterion; its counterexample is
        # the repair signal (held-out inputs are already withheld upstream).
        parts.append("### Check package counterexample\n" + _sanitize_fragment(repair, spec))
    elif result.error != _STALL_SENTINEL:
        hint = build_assertion_safe_retry_hint(
            outcome=outcome,
            result=result,
            manifest=manifest,
            spec=spec,
        )
        if hint:
            parts.append(hint)
    if is_repeated_failure:
        parts.append(
            build_lateral_change_of_approach_directive(
                problem_context="",
                current_approach=(
                    "The previous attempts failed as described above; the same "
                    "approach is not working."
                ),
                failed_attempts=(failure_class,) if failure_class else (),
            )
        )
    return "\n\n".join(parts)


def failure_class_for_result(result: ACExecutionResult) -> str | None:
    """Return the best available failure taxonomy label for an AC result."""

    if result.outcome is ACExecutionOutcome.BLOCKED:
        return FailureClass.BLOCKED.value
    if (package_class := package_failure_class(result)) is not None:
        # A package-owned failure; a legacy-owned one keeps the legacy class below.
        return package_class
    for message in reversed(result.messages):
        if not (message.is_final and message.is_error):
            continue
        hard_precondition = classify_hard_precondition(message.content, message.data)
        if hard_precondition is not None:
            return hard_precondition.value
    hard_precondition = classify_hard_precondition(
        " ".join(part for part in (result.error, result.final_message) if part)
    )
    if hard_precondition is not None:
        return hard_precondition.value
    verdict = result.atomic_verifier_verdict
    if verdict is not None and verdict.failure_class:
        return verdict.failure_class
    if result.error == _STALL_SENTINEL:
        return FailureClass.STALL.value
    return None


def _has_terminal_hermes_configuration_error(result: ACExecutionResult) -> bool:
    for message in reversed(result.messages):
        if message.is_final:
            return message.is_error and message.data.get("error_type") == "HermesConfigurationError"
    return False


# Text a check runner prints differently on every run of the same failure. Only
# recognised forms are listed: a bare time, path or hex number can be the very
# value under test, and removing it would hide a worker's progress.
_RUN_NOISE = (
    # Runner summaries: "1 failed in 0.31s (0:01:02)", "Ran 3 tests in 0.004s".
    (
        re.compile(
            r"(?m)^((?:=+ )?(?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|"
            r"warnings?)(?:, )?)+|Ran \d+ tests?) in \d+(?:\.\d+)?s"
            r"(?: \(\d+:\d{2}:\d{2}\))?(?=(?: =+)?$)"
        ),
        r"\1",
    ),
    # Go: "--- FAIL: TestX (0.01s)", and "FAIL example.com/x 0.312s" set with tabs.
    (re.compile(r"(?m)^((?:FAIL|ok  )\t\S+)\t\d+\.\d{3}s$"), r"\1"),
    (
        re.compile(
            r"(?m)^( *--- (?:FAIL|PASS|SKIP): (?:Test|Example|Fuzz|Benchmark)\S*) \(\d+\.\d{2}s\)$"
        ),
        r"\1",
    ),
    # Jest, Vitest and Node, only next to the lines the runner prints around them:
    # a program can report a measurement of its own under the same name.
    (
        re.compile(
            r"(?m)^(Snapshots: +\d.*\n)Time: {2,}\d+(?:\.\d+)? m?s(?:, estimated \d+(?:\.\d+)? m?s)?$"
        ),
        r"\1",
    ),
    (re.compile(r"(?m)^ +Start at  \d{2}:\d{2}:\d{2}(?=\n +Duration  )"), ""),
    (re.compile(r"(?m)^ +Duration  \d+(?:\.\d+)?m?s \(transform \d.*\)$"), ""),
    (re.compile(r"(?m)^( +---\n +duration_ms:) \d+(?:\.\d+)?$"), r"\1"),
    (re.compile(r"(?m)^([#ℹ] todo \d+\n[#ℹ] duration_ms) \d+(?:\.\d+)?$"), r"\1"),
    # Object addresses and the random directory a temp helper creates.
    (
        re.compile(
            r"(<(?:[\w.]+ object|(?:function|generator object|coroutine object) [\w.<>]+))"
            r" at 0x[0-9a-fA-F]{6,16}(?=>)"
        ),
        r"\1",
    ),
    # Only beneath a temp root, and only a name that looks generated.
    (
        re.compile(
            r"(?<![\w.~/-])((?:/private)?(?:/var)?/tmp|(?:/private)?/var/folders/\w+/\w+/T)/"
            r"(?:tmp(?=[a-z]*\d)[a-z0-9]{8}"
            r"|tmp\.(?=\w*\d)(?=\w*[a-z])(?=\w*[A-Z])[A-Za-z0-9]{8,})(?=[/\s'\":]|$)"
        ),
        r"\1",
    ),
    (re.compile(r"(/pytest-of-[^/\s]+)/pytest-\d+(?=/)"), r"\1"),
    # A log line's leading timestamp. Without a level after it, it can be a value.
    (
        re.compile(
            r"(?m)^\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.,\dZ+:-]*\]?"
            r"(?= +\[?(?:DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|FATAL)\b)"
        ),
        "",
    ),
    # Headings padded to the terminal width.
    (re.compile(r"(?m)^([=_-])\1{2,} (.+?) \1{2,}$"), r"\2"),
)
# The time after a listed test, in the output of a runner that prints such lists.
# Without that runner's summary the line can be a program's own measurement.
_LISTED_TEST_TIME_RE = re.compile(
    r"(?m)^( *[✓✔✕✖×√] .*?) (?:\(\d+(?:\.\d+)? ?m?s\)|\d+(?:\.\d+)?m?s)$"
)
_LISTING_RUNNER_RE = re.compile(
    r"(?m)^(?:Snapshots: +\d.*\nTime: {2,}\d|[#ℹ] todo \d+\n[#ℹ] duration_ms \d"
    r"| +Duration  \d+(?:\.\d+)?m?s \(transform \d)"
)
_MAX_LOG_ENTRY_CHARS = 600


def _same_output(first: str, second: str) -> bool:
    """Return whether two outputs show one failure, apart from run noise."""
    a, b = _without_run_noise(first), _without_run_noise(second)
    if a == b:
        return True
    if min(len(first), len(second)) < _VERIFY_OUTPUT_TAIL_CHARS:
        return False
    # Both were cut to one length. A longer duration in one moved its cut, so
    # one starts earlier in the same text; any other difference is evidence.
    return bool(a and b) and (a.endswith(b) or b.endswith(a))


def _without_run_noise(text: str) -> str:
    if _LISTING_RUNNER_RE.search(text):
        text = _LISTED_TEST_TIME_RE.sub(r"\1", text)
    for pattern, replacement in _RUN_NOISE:
        text = pattern.sub(replacement, text)
    return text


@dataclass(frozen=True, slots=True)
class _FailedAttempt:
    failure_class: str | None
    # What the harness check or the verifier observed, or None when the class names it.
    observed: tuple[object, ...] | None
    output: str
    # What a worker may read of it. Removed values leave room for earlier lines.
    readable: str
    summary: str


class AttemptLog:
    """What each attempt at a criterion failed on.

    The retry loop reads it to tell a stuck worker from one whose failure is
    changing, and the next worker reads it to see what was already tried. It lives
    as long as the loop: a run resumed after a restart begins a new log.
    """

    def __init__(self) -> None:
        self._attempts: dict[int, list[_FailedAttempt]] = {}

    def record(
        self, ac_index: int, result: ACExecutionResult | BaseException, spec: object = None
    ) -> None:
        """Add one failed attempt."""
        if not isinstance(result, ACExecutionResult):
            return
        criterion = spec if isinstance(spec, AcceptanceCriterionSpec) else None
        failure_class = failure_class_for_result(result)
        outcome: Any = result.verify_gate_outcome
        observed = None
        raw_output = ""
        # A package-owned class already names its counterexample.
        if outcome is not None and not outcome.passed and package_repair(result) is None:
            output = _worker_output(outcome, criterion)
            observed = (
                outcome.reason,
                outcome.missing_artifacts,
                outcome.workspace_mutated,
            )
            raw_output = outcome.output_tail
            reason = _sanitize_fragment(outcome.reason or "", criterion)
        else:
            if package_repair(result) is None:
                verdict = result.atomic_verifier_verdict
                observed = (
                    _without_run_noise(result.error or ""),
                    verdict.reasons if verdict is not None else (),
                )
            output = _sanitize_fragment(package_repair(result) or result.error or "", criterion)
            reason = ""
        # The output is redacted already: never cut it first.
        excerpt = output[-_MAX_LOG_ENTRY_CHARS:]
        self._attempts.setdefault(ac_index, []).append(
            _FailedAttempt(
                failure_class,
                observed,
                raw_output,
                output if raw_output else "",
                f"{reason}\n{excerpt}".strip(),
            )
        )

    def is_stuck(self, ac_index: int) -> bool:
        """Return whether the last two attempts failed the same way.

        Every rejection by the verify gate has one class, so the class alone
        cannot tell ten failing tests from one. When the check's own output is
        known for either attempt, it has to repeat as well.
        """
        attempts = self._attempts.get(ac_index, [])
        if len(attempts) < 2:
            return False
        previous, latest = attempts[-2:]
        return (
            latest.failure_class is not None
            and latest.failure_class == previous.failure_class
            and latest.observed == previous.observed
            and _same_output(previous.output, latest.output)
            and _same_output(previous.readable, latest.readable)
        )

    def render_earlier(self, ac_index: int) -> str:
        """Render every attempt before the last, whose details the retry hint carries."""
        earlier = self._attempts.get(ac_index, [])[:-1]
        if not earlier:
            return ""
        entries = "\n".join(
            f"- Attempt {number} ({attempt.failure_class or 'unclassified'}): "
            + (attempt.summary.replace("\n", "\n  ") or "no details recorded")
            for number, attempt in enumerate(earlier, 1)
        )
        return (
            "### Earlier attempts\n"
            f"{entries}\n"
            "Compare these with the latest failure below. Keep what already works, and do "
            "not repeat a fix this log shows failing."
        )


def is_retryable_failure(result: ACExecutionResult | BaseException) -> bool:
    """Return whether a batch result is a runnable non-stall AC failure."""

    return (
        isinstance(result, ACExecutionResult)
        and not result.success
        and not result.is_blocked
        and not result.is_invalid
        and result.error != _STALL_SENTINEL
        and not _has_terminal_hermes_configuration_error(result)
    )


async def load_ac_retry_manifest(
    event_store: Any,
    *,
    ac_index: int,
    execution_id: str,
) -> EvidenceManifest | None:
    """Best-effort read-only evidence load for retry coaching."""

    try:
        identity = build_ac_runtime_identity(
            ac_index,
            execution_context_id=execution_id,
            retry_attempt=0,
        )
        return await load_ac_evidence_manifest(
            event_store,
            ac_id=identity.ac_id,
            execution_id=execution_id,
        )
    except Exception as exc:
        log.warning(
            "parallel_executor.ac.retry_hint_manifest_unavailable",
            ac_index=ac_index,
            execution_id=execution_id,
            error=str(exc),
        )
        return None


# A throttled attempt (HTTP 429 or rate-limit pressure) is retried only after a
# wait, so the re-dispatch does not land in the same throttle window. The wait
# doubles with each retry of the AC and is capped; a provider retry-after is
# honored up to the same ceiling.
THROTTLE_BACKOFF_BASE_SECONDS = 60.0
THROTTLE_BACKOFF_MAX_SECONDS = 300.0
THROTTLE_RETRY_AFTER_CEILING_SECONDS = 600.0
# Seam for tests; the wait in ``throttle_wait``.
_throttle_sleep = asyncio.sleep


def throttle_retry_delay(result: ACExecutionResult | BaseException, retry_attempt: int) -> float:
    """Seconds to wait before re-dispatching ``result``'s AC, or 0 when not throttled.

    Throttling is read from the attempt's provider messages by the shared
    capacity classifier (``adaptive_concurrency.classify_backend_pressure``):
    a structured ``http_status`` of 429 first, then the classifier's existing
    fallback for runtimes that report no status.
    """
    if not isinstance(result, ACExecutionResult) or result.success:
        return 0.0
    from ouroboros.orchestrator.adaptive_concurrency import (
        BackendPressureKind,
        capacity_feedback_messages,
        classify_backend_pressure,
    )

    observation = classify_backend_pressure(
        capacity_feedback_messages(result), provider_completed=False
    )
    if observation.kind is not BackendPressureKind.CONCURRENCY_REJECTION:
        return 0.0
    scheduled = min(
        THROTTLE_BACKOFF_MAX_SECONDS,
        THROTTLE_BACKOFF_BASE_SECONDS * 2 ** max(0, retry_attempt - 1),
    )
    retry_after = float(observation.retry_after_seconds or 0)
    return min(THROTTLE_RETRY_AFTER_CEILING_SECONDS, max(scheduled, retry_after))


async def throttle_wait(
    results: list[ACExecutionResult | BaseException],
    position_by_idx: Mapping[int, int],
    retry_idxs: list[int],
    retry_attempts: Mapping[int, int],
    *,
    sleep: Any = None,
) -> float:
    """Wait once before a retry batch for the longest throttle delay among its ACs.

    Returns the seconds waited (0 when no AC in the batch was throttled).
    """
    delay = max(
        (
            throttle_retry_delay(results[position_by_idx[ac_idx]], retry_attempts[ac_idx])
            for ac_idx in retry_idxs
        ),
        default=0.0,
    )
    if delay > 0:
        log.info(
            "parallel_executor.ac.throttle_backoff",
            ac_indices=list(retry_idxs),
            wait_seconds=delay,
        )
        await (sleep or _throttle_sleep)(delay)
    return delay
