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
from ouroboros.evaluation.seed_redaction import hidden_seed_values, readable_tail
from ouroboros.orchestrator.verify_command_runner import VerifyRun, run_with_shell

# What a POSIX shell returns when it found no command to run or could not run it.
_NOT_RUNNABLE = {126, 127}
# What looking up a path raises, for example for a link to itself or to a name that
# is too long.
_UNRESOLVABLE = (OSError, RuntimeError, ValueError)


def _undecided(reason: str) -> CheckResult:
    # Like an unconfigured check: ``passed`` without ``executed`` is no evidence
    # and leaves what the other checks proved untouched.
    return CheckResult(
        check_type=CheckType.SEED_COMMAND,
        passed=True,
        message=f"Seed verification command decided nothing: {reason}",
    )


def _resolves(root: str, path: str) -> bool:
    try:
        (Path(root) / path).resolve().exists()
    except _UNRESOLVABLE:
        return False
    return True


def _absent(root: str, names: tuple[str, ...]) -> tuple[str, ...]:
    """The declared artifacts that are missing; a path that leads nowhere is."""
    from ouroboros.orchestrator.verify_gate_outcome import _missing_expected_artifacts

    usable = tuple(name for name in names if _resolves(root, name))
    unusable = tuple(name for name in names if name not in usable)
    return (*_missing_expected_artifacts(usable, root), *unusable)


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

    def digest() -> tuple[str, tuple[str, ...]] | None:
        # A path that leads nowhere cannot be compared; a command can make one.
        usable = tuple(path for path in artifacts if _resolves(root, path))
        content = ParallelACExecutor._workspace_content_digest(root, expected_artifacts=usable)
        return None if content is None else (content, usable)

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
    spec: AcceptanceCriterionSpec,
    observed: VerifyRun | str,
    missing: tuple[str, ...],
    hidden: Sequence[str],
) -> CheckResult:
    """Hold one observed run against what this criterion declares.

    ``missing`` names its artifacts that were absent when that run ended.
    """
    if isinstance(observed, str):
        return _undecided(observed)
    unmatched = bool(spec.output_assertion) and spec.output_assertion not in observed.output
    # A signal counts as a failure here: a shell can replace itself with its last
    # command, so the crash of the product itself ends the run that way.
    passed = observed.returncode == 0 and not unmatched and not missing
    outcome = "passed" if passed else "failed"
    reason = ""
    if observed.returncode == 0 and unmatched:
        reason = "without the declared output"
    elif observed.returncode == 0 and missing:
        names = readable_tail(", ".join(missing), hidden)
        reason = "because declared artifacts are missing" + (f": {names}" if names else "")
    return CheckResult(
        check_type=CheckType.SEED_COMMAND,
        passed=passed,
        message=f"Seed verification command {outcome} {reason}".rstrip(),
        # Commands and expected outputs stay out: this report can reach a
        # worker, and a worker must not see the values it is graded against.
        details={
            "return_code": observed.returncode,
            "stdout_tail": readable_tail(observed.output, hidden),
        },
        executed=True,
    )


async def seed_command_evidence(
    contracts: Sequence[AcceptanceCriterionSpec | None],
    working_dir: Path,
    *,
    hidden: Sequence[str] = (),
) -> tuple[tuple[CheckResult, ...], ...]:
    """Run each declared command once, in order; aligned with ``contracts``.

    ``hidden`` adds the values of criteria that are not evaluated here.
    """
    from ouroboros.orchestrator.verify_cwd import bind_verify_command_cwd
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
    hidden = (*hidden, *hidden_seed_values(declared))
    artifacts = tuple(dict.fromkeys(path for spec in declared for path in spec.expected_artifacts))
    # What each run showed, with the artifacts absent when it ended: a command that
    # runs later can add or remove files, which says nothing about this one.
    observed: dict[
        tuple[str, str],
        tuple[VerifyRun | str, dict[tuple[str, ...], tuple[str, ...]]],
    ] = {}
    evidence: list[tuple[CheckResult, ...]] = []
    for spec in contracts:
        if spec is None or not spec.verify_command:
            evidence.append(())
            continue
        # Each criterion's own directory has to be usable. Another path to the same
        # place, such as a refused link, must not borrow the result found there.
        try:
            bound = bind_verify_command_cwd(root, spec)
            bound.close()
            directory = None if bound.error is not None else str(Path(bound.cwd).resolve())
        except _UNRESOLVABLE:
            directory = None
        if directory is None:
            evidence.append((_undecided("its directory cannot be used"),))
            continue
        key = (spec.verify_command, directory)
        if key not in observed:
            run = (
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
            observed[key] = (
                run,
                {
                    names: _absent(root, names)
                    for names in {other.expected_artifacts for other in declared}
                },
            )
        run, missing = observed[key]
        evidence.append((_judge(spec, run, missing[spec.expected_artifacts], hidden),))
    return tuple(evidence)
