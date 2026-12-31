"""The Seed's own verification commands as Stage 1 evidence, per criterion.

A run accepts a criterion by running the ``verify_command`` its Seed declares.
Formal evaluation runs the same command on the workspace it judges, so a
project without a test suite still gets executed evidence. An exit status of
zero with the declared output is an executed pass, any other exit an executed
failure. A command that could not judge the product (no shell, not found, timed
out, or it changed the workspace) is no evidence, never a failure.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ouroboros.config import load_config
from ouroboros.core.errors import ConfigError
from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.evaluation.models import CheckResult, CheckType

_OUTPUT_TAIL_CHARS = 500
# Beyond this the output is not shown; the verdict still counts.
_MAX_REDACTED_CHARS = 200_000
# What a POSIX shell returns when it found no command to run or could not run it.
_NOT_RUNNABLE = {126, 127}


def _undecided(reason: str) -> CheckResult:
    # Like an unconfigured check: ``passed`` without ``executed`` is no evidence
    # and leaves what the other checks proved untouched.
    return CheckResult(
        check_type=CheckType.SEED_COMMAND,
        passed=True,
        message=f"Seed verification command decided nothing: {reason}",
    )


def _readable_tail(output: str, spec: AcceptanceCriterionSpec) -> str:
    """The end of the output without the hidden values, which are removed before the cut."""
    from ouroboros.orchestrator.contract_redaction import (
        contains_transformed_hidden_contract_value,
        contains_unsupported_terminal_control,
        redact_hidden_contract_values,
    )
    from ouroboros.orchestrator.decomposition_policy import redact_and_truncate_text

    hidden = (spec.verify_command, spec.output_assertion)
    if (
        len(output) > _MAX_REDACTED_CHARS
        or contains_unsupported_terminal_control(output)
        or contains_transformed_hidden_contract_value(output, hidden)
    ):
        return ""
    readable = redact_and_truncate_text(
        redact_hidden_contract_values(output, hidden), max_chars=len(output) + 1_000
    )
    return readable[-_OUTPUT_TAIL_CHARS:]


async def _run(
    spec: AcceptanceCriterionSpec, root: str, shell: str, timeout_seconds: int
) -> CheckResult:
    from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
    from ouroboros.orchestrator.verify_command_runner import run_with_shell
    from ouroboros.orchestrator.verify_cwd import bind_verify_command_cwd
    from ouroboros.orchestrator.verify_gate_outcome import _missing_expected_artifacts
    from ouroboros.orchestrator.verify_shell import project_verify_environment

    assert spec.verify_command is not None

    def digest() -> str | None:
        return ParallelACExecutor._workspace_content_digest(
            root, expected_artifacts=spec.expected_artifacts
        )

    before = digest()
    bound = bind_verify_command_cwd(root, spec)
    if bound.error is not None:
        return _undecided(bound.error)
    try:
        run = await run_with_shell(
            (shell, "-c", spec.verify_command),
            cwd=bound.cwd,
            env=project_verify_environment(root),
            timeout_seconds=timeout_seconds,
            cwd_capability=bound.capability,
        )
    finally:
        bound.close()
    if run.start_error is not None:
        return _undecided("it could not start")
    if run.timed_out:
        return _undecided(f"it did not finish in {timeout_seconds} seconds")
    if run.returncode in _NOT_RUNNABLE:
        return _undecided("the shell could not run it")
    if before is None or digest() != before:
        return _undecided("it changed the workspace, or the workspace could not be compared")
    unmatched = bool(spec.output_assertion) and spec.output_assertion not in run.output
    missing = _missing_expected_artifacts(spec.expected_artifacts, root)
    passed = run.returncode == 0 and not unmatched and not missing
    outcome = "passed" if passed else "failed"
    reason = ""
    if run.returncode == 0 and unmatched:
        reason = "without the declared output"
    elif run.returncode == 0 and missing:
        reason = "because declared artifacts are missing: " + ", ".join(missing)
    return CheckResult(
        check_type=CheckType.SEED_COMMAND,
        passed=passed,
        message=f"Seed verification command {outcome} {reason}".rstrip(),
        # The command and its expected output stay out: this report can reach a
        # worker, and a worker must not see the values it is graded against.
        details={
            "return_code": run.returncode,
            "stdout_tail": _readable_tail(run.output, spec),
        },
        executed=True,
    )


async def seed_command_evidence(
    contracts: Sequence[AcceptanceCriterionSpec | None], working_dir: Path
) -> tuple[tuple[CheckResult, ...], ...]:
    """Run each criterion's declared command once, in order; aligned with ``contracts``."""
    from ouroboros.orchestrator.verify_shell import resolve_verify_shell

    if not any(spec and spec.verify_command for spec in contracts):
        return tuple(() for _ in contracts)
    try:
        execution = load_config().execution
    except ConfigError:
        from ouroboros.config.models import ExecutionConfig

        execution = ExecutionConfig()
    if not execution.run_verify_commands:
        return tuple(() for _ in contracts)
    route = resolve_verify_shell()
    evidence: list[tuple[CheckResult, ...]] = []
    done: dict[tuple[object, ...], CheckResult] = {}
    for spec in contracts:
        if spec is None or not spec.verify_command:
            evidence.append(())
            continue
        key = (
            spec.verify_command,
            spec.verify_cwd,
            spec.output_assertion,
            spec.expected_artifacts,
        )
        if key not in done:
            done[key] = (
                await _run(
                    spec,
                    str(working_dir),
                    route.shell_path,
                    execution.verify_command_timeout_seconds,
                )
                if route is not None
                else _undecided("this machine has no POSIX shell")
            )
        evidence.append((done[key],))
    return tuple(evidence)
