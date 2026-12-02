"""Stage 1: Mechanical Verification.

Zero-cost verification through automated checks:
- Lint: Code style and formatting
- Build: Compilation validation
- Test: Unit/integration test execution
- Static: Static analysis (type checking)
- Coverage: Test coverage threshold (NFR9 >= 0.7)

The MechanicalVerifier is stateless and produces immutable results.
"""

import asyncio
import contextlib
from dataclasses import dataclass
import os
from pathlib import Path
import signal
from typing import Any

from ouroboros.core.errors import ValidationError
from ouroboros.core.project_env import with_project_venv
from ouroboros.core.types import Result
from ouroboros.evaluation.command_dispatch import prepare_command
from ouroboros.evaluation.models import (
    COMMAND_CHECK_TYPES,
    CheckResult,
    CheckType,
    MechanicalResult,
)
from ouroboros.events.base import BaseEvent
from ouroboros.events.evaluation import (
    create_stage1_completed_event,
    create_stage1_started_event,
)

_COMMAND_OUTPUT_PREVIEW_CHARS = 500


def _output_preview(text: str) -> str:
    """Return a compact preview from the leading portion of command output.

    The diagnostically useful tail is captured separately by ``_output_tail``.
    """
    if not text:
        return ""
    if len(text) <= _COMMAND_OUTPUT_PREVIEW_CHARS:
        return text
    return text[:_COMMAND_OUTPUT_PREVIEW_CHARS]


def _output_tail(text: str) -> str:
    """Return the tail of command output where test failures usually appear."""
    if not text:
        return ""
    if len(text) <= _COMMAND_OUTPUT_PREVIEW_CHARS:
        return text
    return text[-_COMMAND_OUTPUT_PREVIEW_CHARS:]


@dataclass(frozen=True, slots=True)
class MechanicalConfig:
    """Configuration for mechanical verification.

    Attributes:
        coverage_threshold: Minimum coverage required (default 0.7 per NFR9)
        lint_command: Command to run linting
        build_command: Command to run build
        test_command: Command to run tests
        static_command: Command to run static analysis
        timeout_seconds: Timeout for each command
        working_dir: Working directory for commands
    """

    coverage_threshold: float = 0.7
    lint_command: tuple[str, ...] | None = None
    build_command: tuple[str, ...] | None = None
    test_command: tuple[str, ...] | None = None
    static_command: tuple[str, ...] | None = None
    coverage_command: tuple[str, ...] | None = None
    timeout_seconds: int = 300
    working_dir: Path | None = None


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result of running a shell command.

    Attributes:
        return_code: Exit code of the command
        stdout: Standard output
        stderr: Standard error
        timed_out: Whether the command timed out
        executed_command: Arguments passed to the subprocess launcher, when attempted
    """

    return_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    executed_command: tuple[str, ...] | None = None


# How long cleanup waits for a killed command to be reaped. asyncio resolves
# ``Process.wait()`` only once every pipe the command was given has closed, so
# a descendant that escaped the kill and still holds one would otherwise block
# the caller forever.
_KILL_REAP_SECONDS = 5.0


def _running_on_windows() -> bool:
    return os.name == "nt"


def _spawn_kwargs() -> dict[str, Any]:
    """Make a POSIX command the leader of its own session and process group.

    A test runner can leave descendants behind, such as a server a test never
    closed, that keep the stdout/stderr pipes open. As a group leader the
    command and every such descendant can be signalled at once.
    """
    if _running_on_windows():
        return {}
    return {"start_new_session": True}


async def _kill_and_reap(process: asyncio.subprocess.Process) -> None:
    """Kill the command and its process group, then reap it within a bound."""
    if _running_on_windows():
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
    else:
        # Signal the group even when the command itself already exited: its
        # descendants keep the group alive and may still hold the pipes.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    try:
        await asyncio.wait_for(process.wait(), timeout=_KILL_REAP_SECONDS)
    except TimeoutError:
        # A descendant left the group and still holds a pipe. Make sure the
        # command itself is dead, then stop waiting instead of hanging.
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=1.0)


async def run_command(
    command: tuple[str, ...],
    timeout: int,
    working_dir: Path | None = None,
) -> CommandResult:
    """Run a shell command asynchronously.

    Args:
        command: Command and arguments to run
        timeout: Timeout in seconds
        working_dir: Working directory

    Returns:
        CommandResult with output and status
    """
    # The detector accepts a tool the project's virtualenv provides, which a
    # task worktree reaches only through the main working tree's, so the
    # command resolves it the same way.
    env = os.environ.copy() if working_dir is None else with_project_venv(os.environ, working_dir)
    # The MCP server sets this sentinel to prevent recursive server spawning.
    # Mechanical verification must test the repository as a fresh process would;
    # leaking the sentinel makes CLI tests take the nested-server early exit.
    env.pop("_OUROBOROS_NESTED", None)
    try:
        prepared_command = prepare_command(command, env)
    except ValueError as e:
        return CommandResult(return_code=-1, stdout="", stderr=str(e))
    try:
        # Shield process creation so cancellation cannot cancel the spawn after
        # the OS has created the child but before this coroutine receives its
        # Process handle. The cancellation path then collects and cleans up the
        # handle instead of orphaning a child it cannot signal.
        spawn_task = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *prepared_command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=working_dir,
                env=env,
                **_spawn_kwargs(),
            )
        )
        cancellation: asyncio.CancelledError | None = None
        spawn_error: BaseException | None = None
        while not spawn_task.done():
            try:
                await asyncio.shield(spawn_task)
            except asyncio.CancelledError as error:
                # A caller may cancel us repeatedly while the OS spawn is in
                # flight. Keep waiting for the outcome so a created process
                # can never lose its owner.
                cancellation = error
                continue
            except BaseException as error:
                # The task may finish with a spawn error between the loop
                # condition and this await. Read its outcome below, while
                # preserving a caller cancellation if one was already seen.
                spawn_error = error
                break

        if spawn_error is None:
            try:
                process = spawn_task.result()
            except BaseException as error:
                spawn_error = error

        if spawn_error is not None:
            if cancellation is not None:
                raise cancellation from spawn_error
            raise spawn_error

        if cancellation is not None:
            reap_task = asyncio.create_task(_kill_and_reap(process))
            while not reap_task.done():
                try:
                    await asyncio.shield(reap_task)
                except asyncio.CancelledError:
                    continue
            raise cancellation

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout,
            )
            return CommandResult(
                return_code=process.returncode or 0,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
                executed_command=prepared_command,
            )
        except TimeoutError:
            await _kill_and_reap(process)
            return CommandResult(
                return_code=-1,
                stdout="",
                stderr="Command timed out",
                timed_out=True,
                executed_command=prepared_command,
            )
        except asyncio.CancelledError:
            reap_task = asyncio.create_task(_kill_and_reap(process))
            while not reap_task.done():
                try:
                    await asyncio.shield(reap_task)
                except asyncio.CancelledError:
                    continue
            raise
    except FileNotFoundError as e:
        return CommandResult(
            return_code=-1,
            stdout="",
            stderr=f"Command not found: {e}",
            executed_command=prepared_command,
        )
    except OSError as e:
        return CommandResult(
            return_code=-1,
            stdout="",
            stderr=f"OS error: {e}",
            executed_command=prepared_command,
        )


def parse_coverage_from_output(output: str) -> float | None:
    """Extract coverage percentage from pytest-cov output.

    Args:
        output: stdout from coverage command

    Returns:
        Coverage as float (0.0-1.0) or None if not found
    """
    # Look for "TOTAL ... XX%" pattern
    import re
    import unicodedata

    # C1 control characters include the single-character CSI (U+009B).
    # Do not interpret terminal control semantics when approving evidence.
    # Check before splitlines, which itself consumes some C1 characters.
    if any("\x80" <= char <= "\x9f" for char in output):
        return None

    # Pattern matches lines like "TOTAL   1234   123  90%"
    pattern = r"[ \t]*TOTAL[ \t]+\d+[ \t]+\d+[ \t]+(\d+)%[ \t]*"
    # Alternative pattern: a line that starts with "Coverage: XX%". Anchored so
    # a requirement such as "Required Coverage: 70%" is not read as a result.
    alt_pattern = r"[ \t]*Coverage:[ \t]*(\d+(?:\.\d+)?)%[ \t]*"

    # Every TOTAL row is a figure from the report. One in a shape the pattern
    # cannot read (decimals, branch columns) makes the report ambiguous, so no
    # other row or "Coverage:" line may stand in for it.
    total_rows = [row for row in output.splitlines() if re.match(r"[ \t]*TOTAL\b", row)]
    # A numeric, punctuation-led or empty Coverage body is a measurement candidate,
    # even with missing/malformed separators, numbers or units. Alphabetic prose
    # remains nonmeasurement; only alt_pattern can grant a supported reading.
    candidate_pattern = r"[ \t]*Coverage[ \t]*(?:$|\d|[^\w\s]|(?i:nan|inf(?:inity)?|percent)\b)"
    coverage_rows = [
        row for row in output.splitlines() if re.match(candidate_pattern, row, re.IGNORECASE)
    ]
    # Go test appends its coverage figure to the package result line. This is
    # not a supported measurement dialect, but it must not be ignored beside
    # a different supported figure.
    go_coverage = r"[ \t]*ok[ \t]+\S+[ \t]+\S+[ \t]+coverage:"
    if any(re.match(go_coverage, row, re.IGNORECASE) for row in output.splitlines()):
        return None
    # Detect Jest's aggregate and Node's spec/TAP-prefixed coverage rows
    # without interpreting their values as supported measurements.
    jest_coverage = r"[ \t]*(?:[ℹ#][ \t]*)?All[ \t]+files[ \t]*\|"
    # Tarpaulin reports a percentage before its line-count summary. It is
    # not a supported dialect and must not be masked by a separate TOTAL.
    tarpaulin_coverage = (
        r"[ \t]*\d+(?:\.\d+)?%[ \t]+coverage[ \t]*,[ \t]*"
        r"\d+[ \t]*/[ \t]*\d+[ \t]+lines[ \t]+covered\b"
    )
    # `coverage report --format=total` emits a bare number, optionally with
    # decimal precision. It cannot safely be assigned to a report when mixed
    # with another result; the same applies to a bare percentage.
    bare_coverage = r"[ \t]*\d+(?:\.\d+)?%?[ \t]*"
    # LCOV contains per-file records rather than a supported aggregate. Treat
    # recognizable partial records as ambiguous too; their values need not be
    # complete for a separate TOTAL to mask an unreadable report.
    lcov = r"[ \t]*(?:(?:TN|SF|VER|FN|FNDA|FNF|FNH|BRDA|BRF|BRH|DA|LF|LH):.*|end_of_record)[ \t]*"
    # Cobertura XML is not interpreted as a supported aggregate.
    xml_coverage = r"<(?:[^\s<>/:]+:)?coverage(?:[ \t/>]|$)"

    def detection_text(row: str) -> str:
        # Remove decoration only for refusal detection, never positive proof.
        uncolored = re.sub(r"\x1b\[[0-9;]{0,32}m", "", row)
        return "".join(
            char
            for char in uncolored
            if char in "\t\x1b"
            or (unicodedata.category(char) not in {"Cc", "Cf"} and char != "\ufffd")
        )

    for row in output.splitlines():
        uncolored = detection_text(row)
        if uncolored != row and (
            re.match(r"[ \t]*TOTAL\b", uncolored)
            or re.match(candidate_pattern, uncolored, re.IGNORECASE)
            or re.match(go_coverage, uncolored, re.IGNORECASE)
            or uncolored.lstrip().startswith("{")
        ):
            return None
        if (
            re.match(jest_coverage, uncolored, re.IGNORECASE)
            or re.match(tarpaulin_coverage, uncolored, re.IGNORECASE)
            or re.fullmatch(bare_coverage, uncolored)
            or re.fullmatch(lcov, uncolored)
            or re.search(xml_coverage, uncolored, re.IGNORECASE)
        ):
            return None
        # An unknown control sequence can conceal a measurement in any row,
        # including a Go package result with no table separator. Do not guess
        # at its terminal semantics when using output as approval evidence.
        if "\x1b" in uncolored:
            return None

    # go test -json wraps the same text in line-delimited output events. Do
    # not let an unrelated supported row stand in for a wrapped Go report.
    import json

    streams: dict[str, str] = {}
    stream_size = 0
    event_count = 0
    for row in output.splitlines():
        if not row.lstrip().startswith("{"):
            continue
        # Unparseable or oversized JSON-shaped output must not hide another
        # coverage dialect beside a seemingly supported measurement.
        if len(row) > 65536:
            return None
        try:
            event = json.loads(row)
        except (ValueError, TypeError, RecursionError):
            return None
        if not isinstance(event, dict) or event.get("Action") != "output":
            continue
        package = event.get("Package")
        if not isinstance(package, str):
            # An output event without a package cannot be safely joined to a
            # stream; it may contain part of a conflicting measurement.
            return None
        text = event.get("Output")
        if not isinstance(text, str):
            return None
        # JSON escapes can hide C1 controls until decoding.
        if any("\x80" <= char <= "\x9f" for char in text):
            return None
        event_count += 1
        stream_size += len(text)
        if (
            event_count > 256
            or stream_size > 65536
            or (package not in streams and len(streams) >= 64)
        ):
            return None
        streams[package] = streams.get(package, "") + text
        # Escapes can also conceal Cc/Cf or replacement characters until decoding.
        if any(
            "\x1b" in line
            or re.match(r"[ \t]*TOTAL\b", line)
            or re.match(candidate_pattern, line, re.IGNORECASE)
            or re.match(go_coverage, line, re.IGNORECASE)
            or re.match(jest_coverage, line, re.IGNORECASE)
            or re.match(tarpaulin_coverage, line, re.IGNORECASE)
            or re.fullmatch(bare_coverage, line)
            or re.fullmatch(lcov, line)
            or re.search(xml_coverage, line, re.IGNORECASE)
            for row in streams[package].splitlines()
            for line in (re.sub(r"\x1b\[[0-9;]{0,32}m", "", row), detection_text(row))
        ):
            return None
    matches = [re.fullmatch(pattern, row) for row in total_rows]
    matches += [re.fullmatch(alt_pattern, row) for row in coverage_rows]
    if not all(matches):
        return None
    readings = [match.group(1) for match in matches if match]
    values = {float(reading) for reading in readings}
    # More than one distinct figure, or a figure no tool can report, is not a
    # measurement: return None so the threshold stays undecided.
    if len(values) != 1:
        return None
    (value,) = values
    if value > 100.0:
        return None
    return value / 100.0


class MechanicalVerifier:
    """Stage 1 mechanical verification executor.

    Runs zero-cost automated checks on artifacts.
    Stateless - all state passed via parameters.

    Example:
        verifier = MechanicalVerifier(config)
        result = await verifier.verify(execution_id, checks=[CheckType.LINT, CheckType.TEST])
    """

    def __init__(self, config: MechanicalConfig | None = None) -> None:
        """Initialize verifier with configuration.

        Args:
            config: Verification configuration, uses defaults if None
        """
        self.config = config or MechanicalConfig()

    async def verify(
        self,
        execution_id: str,
        checks: list[CheckType] | None = None,
    ) -> Result[tuple[MechanicalResult, list[BaseEvent]], ValidationError]:
        """Run mechanical verification checks.

        Args:
            execution_id: Execution identifier for events
            checks: List of checks to run, defaults to all

        Returns:
            Result containing MechanicalResult and events, or error
        """
        if checks is None:
            checks = list(COMMAND_CHECK_TYPES)

        events: list[BaseEvent] = []
        check_results: list[CheckResult] = []
        coverage_score: float | None = None

        # Emit start event
        events.append(
            create_stage1_started_event(
                execution_id=execution_id,
                checks_to_run=[c.value for c in checks],
            )
        )

        # Run each check
        for check_type in checks:
            result = await self._run_check(check_type)
            check_results.append(result)

            # Track coverage if it was a coverage check
            if check_type == CheckType.COVERAGE and result.passed:
                coverage_score = result.details.get("coverage_score")

        # Determine overall pass/fail
        all_passed = all(c.passed for c in check_results)

        # Verify coverage threshold if coverage was checked
        if coverage_score is not None and coverage_score < self.config.coverage_threshold:
            # Find and update coverage check to failed
            updated_results = []
            for cr in check_results:
                if cr.check_type == CheckType.COVERAGE:
                    updated_results.append(
                        CheckResult(
                            check_type=CheckType.COVERAGE,
                            passed=False,
                            message=f"Coverage {coverage_score:.1%} below threshold {self.config.coverage_threshold:.1%}",
                            details=cr.details,
                            executed=cr.executed,
                        )
                    )
                else:
                    updated_results.append(cr)
            check_results = updated_results
            all_passed = False

        mechanical_result = MechanicalResult(
            passed=all_passed,
            checks=tuple(check_results),
            coverage_score=coverage_score,
        )

        # Emit completion event
        events.append(
            create_stage1_completed_event(
                execution_id=execution_id,
                passed=all_passed,
                checks=[
                    {
                        "check_type": c.check_type.value,
                        "passed": c.passed,
                        "message": c.message,
                    }
                    for c in check_results
                ],
                coverage_score=coverage_score,
            )
        )

        return Result.ok((mechanical_result, events))

    async def _run_check(self, check_type: CheckType) -> CheckResult:
        """Run a single check.

        Args:
            check_type: Type of check to run

        Returns:
            CheckResult with pass/fail status
        """
        command = self._get_command_for_check(check_type)
        if command is None:
            return CheckResult(
                check_type=check_type,
                passed=True,
                message=f"Check {check_type.value} skipped (no command configured)",
                details={"skipped": True},
                executed=False,
            )

        cmd_result = await run_command(
            command,
            timeout=self.config.timeout_seconds,
            working_dir=self.config.working_dir,
        )

        if cmd_result.timed_out:
            return CheckResult(
                check_type=check_type,
                passed=False,
                message=f"Check {check_type.value} timed out after {self.config.timeout_seconds}s",
                executed=True,
                details={
                    "timed_out": True,
                    "command": list(command),
                    **(
                        {"executed_command": list(cmd_result.executed_command)}
                        if cmd_result.executed_command is not None
                        else {}
                    ),
                    "working_dir": str(self.config.working_dir)
                    if self.config.working_dir
                    else None,
                },
            )

        passed = cmd_result.return_code == 0
        details: dict[str, Any] = {
            "command": list(command),
            "working_dir": str(self.config.working_dir) if self.config.working_dir else None,
            "return_code": cmd_result.return_code,
            "stdout_preview": _output_preview(cmd_result.stdout),
            "stderr_preview": _output_preview(cmd_result.stderr),
            "stdout_tail": _output_tail(cmd_result.stdout),
            "stderr_tail": _output_tail(cmd_result.stderr),
        }
        if cmd_result.executed_command is not None:
            details["executed_command"] = list(cmd_result.executed_command)

        # Extract coverage if this was a coverage check
        if check_type == CheckType.COVERAGE and passed:
            coverage = parse_coverage_from_output(cmd_result.stdout)
            # Do not let a trusted-looking stdout row mask a conflicting or
            # unreadable coverage report emitted on stderr. A stderr-only row
            # does not become new positive evidence through this cross-check.
            if coverage is not None and cmd_result.stderr:
                combined = parse_coverage_from_output(cmd_result.stdout + "\n" + cmd_result.stderr)
                if combined != coverage:
                    coverage = None
            if coverage is None and self.config.coverage_threshold != 0.0:
                # The exit code says the command ran, not that coverage met the
                # threshold. Without a figure the threshold is undecided: not a
                # pass, and not an executed failure that would claim a measurement.
                return CheckResult(
                    check_type=check_type,
                    passed=False,
                    message=(
                        "Coverage command exited 0 but no coverage figure could be read "
                        f"from its output; threshold {self.config.coverage_threshold:.1%} "
                        "not verified"
                    ),
                    details={**details, "coverage_unparsed": True},
                    executed=False,
                )
            if coverage is not None:
                details["coverage_score"] = coverage

        message = (
            f"Check {check_type.value} passed"
            if passed
            else f"Check {check_type.value} failed (exit code {cmd_result.return_code})"
        )

        return CheckResult(
            check_type=check_type,
            passed=passed,
            message=message,
            details=details,
            executed=True,
        )

    def _get_command_for_check(self, check_type: CheckType) -> tuple[str, ...] | None:
        """Get the command for a specific check type.

        Args:
            check_type: Type of check

        Returns:
            Command tuple or None if not configured
        """
        commands = {
            CheckType.LINT: self.config.lint_command,
            CheckType.BUILD: self.config.build_command,
            CheckType.TEST: self.config.test_command,
            CheckType.STATIC: self.config.static_command,
            CheckType.COVERAGE: self.config.coverage_command,
        }
        return commands.get(check_type)


async def run_mechanical_verification(
    execution_id: str,
    config: MechanicalConfig | None = None,
    checks: list[CheckType] | None = None,
) -> Result[tuple[MechanicalResult, list[BaseEvent]], ValidationError]:
    """Convenience function for running mechanical verification.

    Args:
        execution_id: Execution identifier
        config: Optional configuration
        checks: Optional list of checks to run

    Returns:
        Result with MechanicalResult and events
    """
    verifier = MechanicalVerifier(config)
    return await verifier.verify(execution_id, checks)
