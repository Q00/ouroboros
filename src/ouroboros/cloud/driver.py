"""Deterministic host-shell execution over the portable cloud state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
from typing import Any

from ouroboros.cloud.limits import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    DEFAULT_STEP_TIMEOUT_SECONDS,
    MAX_COMMAND_BYTES,
    MAX_EVIDENCE_NAME_BYTES,
    MAX_EVIDENCE_RECORDS,
    MAX_EVIDENCE_VALUE_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_PLAN_STEPS,
    MAX_RECEIPTS,
)
from ouroboros.cloud.state import CloudState, CloudStateStore
from ouroboros.runtime.child_env import build_child_env

_MAX_VERIFICATION_RECEIPTS = MAX_RECEIPTS
_TIMEOUT_RETURN_CODE = 124
_OUTPUT_LIMIT_RETURN_CODE = 125
_CLOUD_ENV_ALLOWLIST = frozenset(
    {
        "CI",
        "COLORTERM",
        "COMSPEC",
        "GIT_TERMINAL_PROMPT",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "NO_COLOR",
        "PATH",
        "PATHEXT",
        "SystemRoot",
        "TERM",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TZ",
        "WINDIR",
    }
)


class CloudRecoveryRequired(RuntimeError):
    """A host turn ended with a command whose outcome must be acknowledged."""


class CloudApprovalRequired(RuntimeError):
    """An imported plan must be explicitly approved before execution."""


@dataclass(frozen=True, slots=True)
class StepResult:
    index: int
    command: str
    returncode: int
    stdout: str
    stderr: str

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "command": self.command,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


class CloudDriver:
    """Stateful facade for init, planning, execution, evidence, and verify."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        step_timeout: float | None = DEFAULT_STEP_TIMEOUT_SECONDS,
        lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        if step_timeout is not None and step_timeout <= 0:
            raise ValueError("cloud step timeout must be positive or None")
        self.store = CloudStateStore(workspace, lock_timeout=lock_timeout)
        self.step_timeout = step_timeout

    @property
    def state(self) -> CloudState:
        with self.store.lock():
            return self.store.load()

    def init(self, seed: str = "") -> CloudState:
        with self.store.lock():
            state = self.store.initialize()
            self._record_git_baseline(state)
            if seed:
                state.seed = seed
            self.store.save(state)
            return state

    def plan(self, steps: list[str]) -> CloudState:
        if len(steps) > MAX_PLAN_STEPS:
            raise ValueError(f"cloud plan must contain at most {MAX_PLAN_STEPS} steps")
        if not all(isinstance(step, str) and step.strip() for step in steps):
            raise ValueError("cloud plan steps must be non-empty strings")
        if any(len(step.encode("utf-8")) > MAX_COMMAND_BYTES for step in steps):
            raise ValueError(f"cloud command exceeds the {MAX_COMMAND_BYTES}-byte resource ceiling")
        with self.store.lock():
            state = self.store.initialize()
            if state.in_flight is not None:
                index = state.in_flight["index"]
                raise CloudRecoveryRequired(
                    f"cloud step {index} has an unresolved execution; "
                    "inspect its external effects and call cloud recover before replanning"
                )
            state.git_base_revision = None
            state.git_branch = None
            state.git_untracked_paths.clear()
            self._record_git_baseline(state)
            state.plan = list(steps)
            state.next_step = 0
            state.checkpoints.clear()
            state.evidence.clear()
            state.in_flight = None
            state.verification_receipts.clear()
            state.execution_approved = True
            self.store.save(state)
            return state

    def approve(self) -> CloudState:
        """Approve an imported plan for host execution."""
        with self.store.lock():
            state = self.store.load()
            state.execution_approved = True
            self.store.save(state)
            return state

    def _record_git_baseline(self, state: CloudState) -> None:
        """Remember the immutable revision to which a cloud patch belongs."""
        if state.git_base_revision is not None:
            return
        try:
            revision = subprocess.run(
                ["git", "rev-parse", "--verify", "HEAD"],
                cwd=self.store.workspace,
                capture_output=True,
                text=True,
                env=build_child_env(
                    base_env=os.environ,
                    max_depth=1_000_000,
                    depth_error_factory=RuntimeError,
                    post_build=_force_noninteractive_git,
                ),
                check=False,
            )
            if revision.returncode != 0:
                return
            branch = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=self.store.workspace,
                capture_output=True,
                text=True,
                env=build_child_env(
                    base_env=os.environ,
                    max_depth=1_000_000,
                    depth_error_factory=RuntimeError,
                    post_build=_force_noninteractive_git,
                ),
                check=False,
            )
        except OSError:
            return
        state.git_base_revision = revision.stdout.strip() or None
        state.git_branch = branch.stdout.strip() or None
        state.git_untracked_paths = _git_untracked_paths(self.store.workspace)

    def next(self, *, env: Mapping[str, str] | None = None) -> StepResult | None:
        with self.store.lock():
            state = self.store.load()
            if not state.execution_approved:
                raise CloudApprovalRequired(
                    "cloud plan came from an imported bundle; approve it before execution"
                )
            if state.in_flight is not None:
                index = state.in_flight["index"]
                raise CloudRecoveryRequired(
                    f"cloud step {index} has an unresolved execution; "
                    "inspect its external effects and call cloud recover"
                )
            checkpoint_errors = _checkpoint_errors(state)
            if checkpoint_errors:
                raise ValueError(
                    "cloud state has invalid completed checkpoints: "
                    + ", ".join(str(position) for position in checkpoint_errors)
                )
            if state.next_step >= len(state.plan):
                return None
            index = state.next_step
            command = state.plan[index]
            state.in_flight = {"index": index, "command": command}
            self.store.save(state)
            try:
                returncode, raw_stdout, raw_stderr, timed_out = _run_host_turn(
                    command,
                    cwd=self.store.workspace,
                    env=_cloud_child_env(self.store.workspace, env),
                    timeout=self.step_timeout,
                )
                returncode, stdout, stderr = _normalize_step_result(
                    returncode, raw_stdout, raw_stderr
                )
                if timed_out:
                    returncode = _TIMEOUT_RETURN_CODE
                    stderr = _append_failure(
                        stderr,
                        f"cloud step exceeded the {self.step_timeout:g}-second timeout",
                    )
            except subprocess.TimeoutExpired as exc:
                stdout = _bounded_text(_timeout_output(exc.stdout))
                stderr = _bounded_text(_timeout_output(exc.stderr))
                returncode = _TIMEOUT_RETURN_CODE
                stderr = _append_failure(
                    stderr,
                    f"cloud step exceeded the {self.step_timeout:g}-second timeout",
                )
            state.next_step += 1
            state.checkpoints.append(
                {
                    **StepResult(index, command, returncode, stdout, stderr).to_dict(),
                    "next_step": state.next_step,
                }
            )
            state.in_flight = None
            self.store.save(state)
            return StepResult(index, command, returncode, stdout, stderr)

    def recover(
        self,
        *,
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        step: int | None = None,
    ) -> StepResult:
        """Acknowledge an interrupted step without executing it again.

        The caller supplies the observed result after inspecting the host. This
        is deliberately explicit because a disconnected process cannot prove
        whether its child finished before the disconnect.
        """
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            raise ValueError("cloud recovery returncode must be an integer")
        if not isinstance(stdout, str) or not isinstance(stderr, str):
            raise ValueError("cloud recovery output must be strings")
        if step is not None and (isinstance(step, bool) or not isinstance(step, int) or step < 0):
            raise ValueError("cloud recovery step must be a non-negative integer")
        returncode, stdout, stderr = _normalize_step_result(returncode, stdout, stderr)
        with self.store.lock():
            state = self.store.load()
            if state.in_flight is None:
                if state.checkpoints and step is None:
                    raise ValueError(
                        "cloud state has no interrupted step; recovery step identity is "
                        "required after an earlier checkpoint"
                    )
                matches = [
                    checkpoint
                    for checkpoint in state.checkpoints
                    if step is None or checkpoint.get("index") == step
                    if _checkpoint_matches_recovery(
                        checkpoint,
                        returncode=returncode,
                        stdout=stdout,
                        stderr=stderr,
                    )
                ]
                if len(matches) > 1:
                    raise ValueError(
                        "cloud recovery replay is ambiguous; provide the step identity"
                    )
                if matches:
                    checkpoint = matches[0]
                    return StepResult(
                        checkpoint["index"],
                        checkpoint["command"],
                        checkpoint["returncode"],
                        checkpoint["stdout"],
                        checkpoint["stderr"],
                    )
                raise ValueError("cloud state has no interrupted step to recover")
            index = state.in_flight["index"]
            command = state.in_flight["command"]
            if step is not None and step != index:
                raise ValueError(f"cloud recovery step does not match active step {index}")
            if step is None and state.checkpoints:
                raise ValueError(
                    "cloud state has no interrupted step; recovery step identity is "
                    "required after an earlier checkpoint"
                )
            if len(state.checkpoints) != index:
                raise ValueError(
                    "cloud state has invalid completed checkpoints: "
                    f"expected {index}, found {len(state.checkpoints)}"
                )
            checkpoint_errors = [
                position for position in _checkpoint_errors(state) if position != index
            ]
            if checkpoint_errors:
                raise ValueError(
                    "cloud state has invalid completed checkpoints: "
                    + ", ".join(str(position) for position in checkpoint_errors)
                )
            result = StepResult(index, command, returncode, stdout, stderr)
            state.next_step = index + 1
            state.checkpoints.append(
                {**result.to_dict(), "next_step": state.next_step, "recovered": True}
            )
            state.in_flight = None
            self.store.save(state)
            return result

    def record_evidence(self, name: str, value: Any, step: int | None = None) -> CloudState:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("cloud evidence name must not be empty")
        if len(name.encode("utf-8")) > MAX_EVIDENCE_NAME_BYTES:
            raise ValueError(
                f"cloud evidence name exceeds the {MAX_EVIDENCE_NAME_BYTES}-byte resource ceiling"
            )
        if step is not None and (isinstance(step, bool) or not isinstance(step, int) or step < 0):
            raise ValueError("cloud evidence step must be a non-negative integer")
        try:
            json_value = _json_value(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("cloud evidence must be JSON serializable") from exc
        with self.store.lock():
            state = self.store.load()
            if len(state.evidence) >= MAX_EVIDENCE_RECORDS:
                raise ValueError(
                    f"cloud evidence must contain at most {MAX_EVIDENCE_RECORDS} records"
                )
            if (
                len(json.dumps(json_value, ensure_ascii=False).encode("utf-8"))
                > MAX_EVIDENCE_VALUE_BYTES
            ):
                raise ValueError(
                    f"cloud evidence value exceeds the {MAX_EVIDENCE_VALUE_BYTES}-byte resource ceiling"
                )
            if step is not None and step >= len(state.plan):
                raise ValueError("cloud evidence step is outside the planned steps")
            if step is not None and step >= state.next_step:
                raise ValueError("cloud evidence step has not completed")
            evidence_step = step
            if evidence_step is None and state.next_step > 0:
                evidence_step = state.next_step - 1
            record: dict[str, Any] = {"name": name, "value": json_value}
            if evidence_step is not None:
                record["step"] = evidence_step
            state.evidence.append(record)
            self.store.save(state)
            return state

    def verify(self) -> bool:
        """Return whether the persisted verification receipt is complete."""
        return bool(self.verify_receipt()["complete"])

    def verify_receipt(self) -> dict[str, Any]:
        """Persist and return one receipt from the same locked state snapshot."""
        with self.store.lock():
            state = self.store.load()
            checkpoints_complete = len(state.checkpoints) == len(state.plan)
            steps_succeeded = all(
                checkpoint.get("returncode") == 0 for checkpoint in state.checkpoints
            )
            checkpoint_errors = _checkpoint_errors(state)
            required_steps = set(range(len(state.plan)))
            evidence_steps = {
                item.get("step")
                for item in state.evidence
                if isinstance(item.get("step"), int) and _has_evidence(item.get("value"))
            }
            evidence_complete = evidence_steps >= required_steps
            complete = (
                bool(state.plan)
                and bool(state.checkpoints)
                and bool(evidence_steps)
                and state.next_step == len(state.plan)
                and state.in_flight is None
                and checkpoints_complete
                and steps_succeeded
                and not checkpoint_errors
                and evidence_complete
            )
            receipt = {
                "complete": complete,
                "next_step": state.next_step,
                "planned_steps": len(state.plan),
                "checkpoint_count": len(state.checkpoints),
                "evidence_count": len(state.evidence),
                "failed_steps": [
                    checkpoint.get("index")
                    for checkpoint in state.checkpoints
                    if checkpoint.get("returncode") != 0
                ],
                "invalid_checkpoints": checkpoint_errors,
                "missing_evidence_steps": sorted(required_steps - evidence_steps),
                "recovery_required": state.in_flight is not None,
            }
            state.verification_receipts.append(receipt)
            del state.verification_receipts[:-_MAX_VERIFICATION_RECEIPTS]
            self.store.save(state)
            return receipt


def _json_value(value: Any) -> Any:
    """Return a JSON-safe copy without importing a project serializer."""
    import json

    encoded = json.dumps(value, allow_nan=False)
    return json.loads(encoded)


def _force_noninteractive_git(child_env: dict[str, str]) -> None:
    """Keep cloud host turns from prompting for unavailable Git credentials."""
    child_env["GIT_TERMINAL_PROMPT"] = "0"


def _cloud_child_env(workspace: Path, overrides: Mapping[str, str] | None) -> dict[str, str]:
    """Build a workspace-local environment for untrusted planned commands."""
    child_env = {key: value for key, value in os.environ.items() if key in _CLOUD_ENV_ALLOWLIST}
    if overrides:
        child_env.update(
            {key: value for key, value in overrides.items() if key in _CLOUD_ENV_ALLOWLIST}
        )
    state_root = workspace / ".ouroboros-cloud"
    local_dirs = tuple(
        state_root / name for name in ("home", "cache", "config", "data", "state", "tmp")
    )
    for directory in local_dirs:
        directory.mkdir(exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError(f"cloud child directory must be a regular directory: {directory}")
    child_env.update(
        {
            "HOME": str(state_root / "home"),
            "XDG_CACHE_HOME": str(state_root / "cache"),
            "XDG_CONFIG_HOME": str(state_root / "config"),
            "XDG_DATA_HOME": str(state_root / "data"),
            "XDG_STATE_HOME": str(state_root / "state"),
            "TMPDIR": str(state_root / "tmp"),
            "TEMP": str(state_root / "tmp"),
            "TMP": str(state_root / "tmp"),
        }
    )
    return build_child_env(
        base_env=child_env,
        max_depth=1_000_000,
        depth_error_factory=RuntimeError,
        post_build=_force_noninteractive_git,
    )


def _has_evidence(value: object) -> bool:
    """Return whether a recorded value contains an observable result."""
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value != [] and value != {}


def _bounded_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    encoded = value.encode("utf-8")
    if len(encoded) <= MAX_OUTPUT_BYTES:
        return value
    return encoded[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")


def _timeout_output(value: str | bytes | None) -> str:
    return _bounded_text(value)


def _append_failure(stderr: str, message: str) -> str:
    suffix = f"{message}\n"
    available = max(0, MAX_OUTPUT_BYTES - len(suffix.encode("utf-8")))
    prefix = stderr.encode("utf-8")[:available].decode("utf-8", errors="ignore")
    return prefix + suffix


def _normalize_step_result(
    returncode: int, stdout: str | bytes | None, stderr: str | bytes | None
) -> tuple[int, str, str]:
    """Apply the same bounded-output contract to execution and recovery paths."""
    bounded_stdout = _bounded_text(stdout)
    bounded_stderr = _bounded_text(stderr)
    if _output_exceeds_limit(stdout) or _output_exceeds_limit(stderr):
        bounded_stderr = _append_failure(
            bounded_stderr,
            f"cloud step output exceeded the {MAX_OUTPUT_BYTES}-byte resource ceiling",
        )
        return _OUTPUT_LIMIT_RETURN_CODE, bounded_stdout, bounded_stderr
    return returncode, bounded_stdout, bounded_stderr


def _output_exceeds_limit(value: str | bytes | None) -> bool:
    """Detect truncation without confusing equivalent bytes and text values."""
    if value is None:
        return False
    if isinstance(value, bytes):
        return len(value) > MAX_OUTPUT_BYTES
    return len(value.encode("utf-8")) > MAX_OUTPUT_BYTES


def _checkpoint_matches_recovery(
    checkpoint: dict[str, Any], *, returncode: int, stdout: str, stderr: str
) -> bool:
    """Recognize a retry after recovery was durably committed."""
    return (
        checkpoint.get("recovered") is True
        and checkpoint.get("returncode") == returncode
        and checkpoint.get("stdout") == stdout
        and checkpoint.get("stderr") == stderr
    )


def _run_host_turn(
    command: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float | None,
) -> tuple[int, bytes, bytes, bool]:
    """Run one host turn with bounded capture and descendant cleanup.

    ``subprocess.run(capture_output=True)`` buffers an untrusted command's
    complete output before the cloud limit can truncate it.  Dedicated reader
    threads retain only one output limit plus one sentinel byte while draining
    the pipes, so a noisy command cannot deadlock the child or grow memory
    without bound.  A new POSIX session lets a timeout terminate descendants
    before the checkpoint is committed.
    """
    command_argv = _host_turn_argv(command, env)
    if os.name == "nt":  # pragma: no cover - exercised by the Windows CI job
        process = subprocess.Popen(
            command_argv,
            cwd=cwd,
            env=build_child_env(
                base_env=env,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    else:
        process = subprocess.Popen(
            command_argv,
            cwd=cwd,
            env=build_child_env(
                base_env=env,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=True,
        )
    assert process.stdout is not None
    assert process.stderr is not None
    output: list[bytes] = [b"", b""]
    stdout_reader = threading.Thread(
        target=_read_bounded_pipe, args=(process.stdout, output, 0), daemon=True
    )
    stderr_reader = threading.Thread(
        target=_read_bounded_pipe, args=(process.stderr, output, 1), daemon=True
    )
    stdout_reader.start()
    stderr_reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_host_turn(process)
        process.wait()
    readers = (stdout_reader, stderr_reader)
    if any(reader.is_alive() for reader in readers):
        # A detached descendant can retain the inherited pipe after the shell
        # exits. Kill the process group before waiting so a host turn cannot
        # outlive the command's own deadline while draining its output.
        _terminate_host_turn(process)
    # A detached descendant can keep a pipe open after the process group has
    # exited. Keep the normal drain window short so cleanup cannot outlive a
    # host turn just because that descendant ignores the group termination.
    for reader in readers:
        reader.join(timeout=0.05)
    if any(reader.is_alive() for reader in readers):
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        for reader in readers:
            reader.join(timeout=0.05)
    return process.returncode, output[0], output[1], timed_out


def _host_turn_argv(command: str, env: Mapping[str, str]) -> list[str]:
    """Select a native shell while keeping command execution deterministic."""
    if os.name == "nt":
        return [env.get("COMSPEC") or "cmd.exe", "/d", "/s", "/c", command]
    return ["/bin/sh", "-c", command]


def _read_bounded_pipe(stream: Any, output: list[bytes], index: int) -> None:
    chunks = bytearray()
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if len(chunks) <= MAX_OUTPUT_BYTES:
                chunks.extend(chunk[: MAX_OUTPUT_BYTES + 1 - len(chunks)])
    except (OSError, ValueError):
        pass
    output[index] = bytes(chunks)


def _terminate_host_turn(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "nt":  # pragma: no cover - exercised by the Windows CI job
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                env=build_child_env(
                    base_env={
                        key: value
                        for key, value in os.environ.items()
                        if key in _CLOUD_ENV_ALLOWLIST
                    },
                    max_depth=1_000_000,
                    depth_error_factory=RuntimeError,
                    post_build=_force_noninteractive_git,
                ),
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _git_untracked_paths(workspace: Path) -> list[str]:
    try:
        result = subprocess.run(
            [
                "git",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                ".",
                ":(exclude).ouroboros-cloud",
                ":(exclude).ouroboros-cloud/**",
            ],
            cwd=workspace,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot record cloud untracked baseline: {exc}") from exc
    if result.returncode != 0:
        raise ValueError("cannot record cloud untracked baseline")
    paths: list[str] = []
    for raw_path in result.stdout.split(b"\0"):
        if not raw_path:
            continue
        try:
            paths.append(raw_path.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ValueError("cloud untracked paths must be UTF-8") from exc
    return paths


def _checkpoint_errors(state: CloudState) -> list[int]:
    """Reject forged, duplicated, skipped, or plan-mismatched checkpoints."""
    errors: list[int] = []
    if state.in_flight is not None:
        errors.append(state.in_flight["index"])
    if state.next_step != len(state.checkpoints):
        errors.append(min(state.next_step, len(state.checkpoints)))
    for position, checkpoint in enumerate(state.checkpoints):
        index = checkpoint.get("index")
        command = checkpoint.get("command")
        if (
            index != position
            or isinstance(index, bool)
            or not isinstance(index, int)
            or index < 0
            or index >= len(state.plan)
            or command != state.plan[index]
            or checkpoint.get("next_step") != position + 1
        ):
            errors.append(position)
    return sorted(set(errors))
