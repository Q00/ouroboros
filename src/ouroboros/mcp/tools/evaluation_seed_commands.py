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
from ouroboros.config.models import ExecutionConfig
from ouroboros.core.errors import ConfigError
from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.evaluation.models import CheckResult, CheckType
from ouroboros.orchestrator.verify_command_runner import VerifyRun, run_with_shell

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


def _readable_tail(output: str, hidden: Sequence[str]) -> str:
    """The end of the output without any hidden value of the Seed, removed before the cut."""
    from ouroboros.orchestrator.contract_redaction import (
        contains_transformed_hidden_contract_value,
        contains_unsupported_terminal_control,
        redact_hidden_contract_values,
    )
    from ouroboros.orchestrator.decomposition_policy import redact_and_truncate_text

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


async def _observe(
    spec: AcceptanceCriterionSpec,
    root: str,
    shell: str,
    timeout_seconds: int,
    artifacts: tuple[str, ...],
) -> VerifyRun | str:
    """Run one declared command, or return why it decided nothing."""
    from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
    from ouroboros.orchestrator.verify_cwd import bind_verify_command_cwd
    from ouroboros.orchestrator.verify_shell import project_verify_environment

    assert spec.verify_command is not None

    def digest() -> str | None:
        return ParallelACExecutor._workspace_content_digest(root, expected_artifacts=artifacts)

    before = digest()
    bound = bind_verify_command_cwd(root, spec)
    if bound.error is not None:
        return bound.error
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
        return "it could not start"
    if run.timed_out:
        return f"it did not finish in {timeout_seconds} seconds"
    if run.returncode in _NOT_RUNNABLE:
        return "the shell could not run it"
    if before is None or digest() != before:
        return "it changed the workspace, or the workspace could not be compared"
    return run


def _judge(
    spec: AcceptanceCriterionSpec, observed: VerifyRun | str, root: str, hidden: Sequence[str]
) -> CheckResult:
    """Hold one observed run against what this criterion declares."""
    from ouroboros.orchestrator.verify_gate_outcome import _missing_expected_artifacts

    if isinstance(observed, str):
        return _undecided(observed)
    unmatched = bool(spec.output_assertion) and spec.output_assertion not in observed.output
    missing = _missing_expected_artifacts(spec.expected_artifacts, root)
    passed = observed.returncode == 0 and not unmatched and not missing
    outcome = "passed" if passed else "failed"
    reason = ""
    if observed.returncode == 0 and unmatched:
        reason = "without the declared output"
    elif observed.returncode == 0 and missing:
        reason = "because declared artifacts are missing: " + ", ".join(missing)
    return CheckResult(
        check_type=CheckType.SEED_COMMAND,
        passed=passed,
        message=f"Seed verification command {outcome} {reason}".rstrip(),
        # Commands and expected outputs stay out: this report can reach a
        # worker, and a worker must not see the values it is graded against.
        details={
            "return_code": observed.returncode,
            "stdout_tail": _readable_tail(observed.output, hidden),
        },
        executed=True,
    )


async def seed_command_evidence(
    contracts: Sequence[AcceptanceCriterionSpec | None], working_dir: Path
) -> tuple[tuple[CheckResult, ...], ...]:
    """Run each declared command once, in order; aligned with ``contracts``."""
    from ouroboros.orchestrator.verify_cwd import resolve_verify_command_cwd
    from ouroboros.orchestrator.verify_shell import resolve_verify_shell

    declared = [spec for spec in contracts if spec is not None and spec.verify_command]
    if not declared:
        return tuple(() for _ in contracts)
    try:
        execution = load_config().execution
    except ConfigError:
        execution = ExecutionConfig()
    if not execution.run_verify_commands:
        return tuple(() for _ in contracts)
    route = resolve_verify_shell()
    root = str(working_dir)
    hidden = tuple(
        value
        for spec in declared
        for value in (spec.verify_command, spec.output_assertion)
        if value
    )
    artifacts = tuple(dict.fromkeys(path for spec in declared for path in spec.expected_artifacts))
    observed: dict[tuple[str | None, str], VerifyRun | str] = {}
    evidence: list[tuple[CheckResult, ...]] = []
    for spec in contracts:
        if spec is None or not spec.verify_command:
            evidence.append(())
            continue
        key = (spec.verify_command, resolve_verify_command_cwd(root, spec)[0])
        if key not in observed:
            observed[key] = (
                await _observe(
                    spec,
                    root,
                    route.shell_path,
                    execution.verify_command_timeout_seconds,
                    artifacts,
                )
                if route is not None
                else "this machine has no POSIX shell"
            )
        evidence.append((_judge(spec, observed[key], root, hidden),))
    return tuple(evidence)
