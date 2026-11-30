"""Deterministic host-shell execution over the portable cloud state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import subprocess
from typing import Any

from ouroboros.cloud.process import run_bounded_process
from ouroboros.cloud.state import (
    _DEFAULT_LOCK_TIMEOUT_SECONDS,
    _MAX_PLAN_BYTES,
    _MAX_PLAN_STEPS,
    CloudState,
    CloudStateStore,
)
from ouroboros.runtime.child_env import build_child_env

_MAX_OUTPUT_BYTES = 1024 * 1024
_MAX_VERIFICATION_RECEIPTS = 128
_MAX_EVIDENCE_BYTES = 256 * 1024
_DEFAULT_STEP_TIMEOUT_SECONDS = 30.0
_STEP_TIMEOUT_RETURN_CODE = 124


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
        lock_timeout_seconds: float = _DEFAULT_LOCK_TIMEOUT_SECONDS,
        step_timeout_seconds: float = _DEFAULT_STEP_TIMEOUT_SECONDS,
    ) -> None:
        self.store = CloudStateStore(workspace)
        if (
            isinstance(step_timeout_seconds, bool)
            or not isinstance(step_timeout_seconds, (int, float))
            or not math.isfinite(step_timeout_seconds)
        ):
            raise ValueError("step timeout must be a finite positive number")
        if step_timeout_seconds <= 0:
            raise ValueError("step timeout must be a finite positive number")
        self._lock_timeout_seconds = lock_timeout_seconds
        self._step_timeout_seconds = step_timeout_seconds

    @property
    def state(self) -> CloudState:
        return self.store.load()

    def init(self, seed: str = "") -> CloudState:
        with self.store.lock(timeout_seconds=self._lock_timeout_seconds):
            state = self.store.initialize()
            self._record_git_baseline(state)
            if seed:
                state.seed = seed
            self.store.save(state)
            return state

    def plan(self, steps: list[str]) -> CloudState:
        if not isinstance(steps, list) or not all(
            isinstance(step, str) and step.strip() for step in steps
        ):
            raise ValueError("cloud plan steps must be non-empty strings")
        if len(steps) > _MAX_PLAN_STEPS:
            raise ValueError(f"cloud plan exceeds the {_MAX_PLAN_STEPS}-step limit")
        if sum(len(step.encode("utf-8")) for step in steps) > _MAX_PLAN_BYTES:
            raise ValueError(f"cloud plan exceeds the {_MAX_PLAN_BYTES}-byte limit")
        with self.store.lock(timeout_seconds=self._lock_timeout_seconds):
            state = self.store.initialize()
            self._record_git_baseline(state)
            if state.active_step is not None:
                index = state.active_step["index"]
                raise RuntimeError(
                    f"cloud step {index} has an uncertain outcome; "
                    "inspect the workspace before replanning"
                )
            state.plan = list(steps)
            state.next_step = 0
            state.active_step = None
            state.evidence.clear()
            state.checkpoints.clear()
            state.verification_receipts.clear()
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

    def next(
        self,
        *,
        env: Mapping[str, str] | None = None,
        retry_interrupted: bool = False,
    ) -> StepResult | None:
        with self.store.lock(timeout_seconds=self._lock_timeout_seconds):
            state = self.store.load()
            if state.active_step is not None:
                if not retry_interrupted:
                    index = state.active_step["index"]
                    raise RuntimeError(
                        f"cloud step {index} has an uncertain outcome; "
                        "inspect the workspace before retrying"
                    )
                state.active_step = None
                self.store.save(state)
            if state.next_step >= len(state.plan):
                return None
            index = state.next_step
            command = state.plan[index]
            state.active_step = {"index": index, "command": command}
            self.store.save(state)
            child_env = build_child_env(
                base_env={**os.environ, **(env or {})},
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            )
            returncode, stdout, stderr = _run_shell_command(
                command,
                cwd=self.store.workspace,
                env=child_env,
                timeout_seconds=self._step_timeout_seconds,
            )
            state.next_step += 1
            state.active_step = None
            state.checkpoints.append(
                {
                    **StepResult(index, command, returncode, stdout, stderr).to_dict(),
                    "next_step": state.next_step,
                }
            )
            self.store.save(state)
            return StepResult(index, command, returncode, stdout, stderr)

    def record_evidence(self, name: str, value: Any, step: int | None = None) -> CloudState:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("cloud evidence name must not be empty")
        if step is not None and (isinstance(step, bool) or not isinstance(step, int) or step < 0):
            raise ValueError("cloud evidence step must be a non-negative integer")
        try:
            json_value = _json_value(value)
        except (TypeError, ValueError) as exc:
            if str(exc).startswith("cloud evidence exceeds"):
                raise
            raise ValueError("cloud evidence must be JSON serializable") from exc
        with self.store.lock(timeout_seconds=self._lock_timeout_seconds):
            state = self.store.load()
            if step is not None and step >= len(state.plan):
                raise ValueError("cloud evidence step is outside the planned steps")
            if step is not None and step >= state.next_step:
                raise ValueError("cloud evidence step has not executed")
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
        with self.store.lock(timeout_seconds=self._lock_timeout_seconds):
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
                if type(item.get("step")) is int and _has_evidence(item.get("value"))
            }
            evidence_complete = evidence_steps >= required_steps
            complete = (
                bool(state.plan)
                and bool(state.checkpoints)
                and state.active_step is None
                and state.next_step == len(state.plan)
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
                "interrupted_steps": (
                    [state.active_step["index"]] if state.active_step is not None else []
                ),
                "failed_steps": [
                    checkpoint.get("index")
                    for checkpoint in state.checkpoints
                    if checkpoint.get("returncode") != 0
                ],
                "invalid_checkpoints": checkpoint_errors,
                "missing_evidence_steps": sorted(required_steps - evidence_steps),
            }
            state.verification_receipts.append(receipt)
            if len(state.verification_receipts) > _MAX_VERIFICATION_RECEIPTS:
                del state.verification_receipts[:-_MAX_VERIFICATION_RECEIPTS]
            self.store.save(state)
            return complete


def _json_value(value: Any) -> Any:
    """Return a JSON-safe copy without importing a project serializer."""
    import json

    encoded = json.dumps(value, allow_nan=False)
    if len(encoded.encode("utf-8")) > _MAX_EVIDENCE_BYTES:
        raise ValueError(f"cloud evidence exceeds the {_MAX_EVIDENCE_BYTES}-byte limit")
    return json.loads(encoded)


def _force_noninteractive_git(child_env: dict[str, str]) -> None:
    """Keep cloud host turns from prompting for unavailable Git credentials."""
    child_env["GIT_TERMINAL_PROMPT"] = "0"


def _has_evidence(value: object) -> bool:
    """Return whether a recorded value contains an observable result."""
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value != [] and value != {}


def _run_shell_command(
    command: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float = _DEFAULT_STEP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run a step while draining both pipes and retaining bounded output."""
    result = run_bounded_process(
        _shell_argv(command, env),
        cwd=cwd,
        env=env,
        stdout_limit=_MAX_OUTPUT_BYTES,
        stderr_limit=_MAX_OUTPUT_BYTES,
        timeout_seconds=timeout_seconds,
    )
    stderr = _decode_output(result.stderr, result.stderr_truncated)
    if result.timed_out:
        stderr += f"\n[step timed out after {timeout_seconds:g} seconds]\n"
    return (
        _STEP_TIMEOUT_RETURN_CODE if result.timed_out else result.returncode,
        _decode_output(result.stdout, result.stdout_truncated),
        stderr,
    )


def _shell_argv(command: str, env: Mapping[str, str]) -> tuple[str, ...]:
    """Select the host command interpreter without assuming a POSIX path."""
    if os.name == "nt":
        return (env.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command)
    return ("/bin/sh", "-c", command)


def _decode_output(payload: bytes, truncated: bool) -> str:
    text = payload.decode("utf-8", errors="replace")
    if truncated:
        text += f"\n[output truncated after {_MAX_OUTPUT_BYTES} bytes]\n"
    return text


def _checkpoint_errors(state: CloudState) -> list[int]:
    """Reject forged, duplicated, skipped, or plan-mismatched checkpoints."""
    errors: list[int] = []
    if state.next_step != len(state.checkpoints):
        errors.extend(range(len(state.checkpoints)))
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
        ):
            errors.append(position)
    return sorted(set(errors))
