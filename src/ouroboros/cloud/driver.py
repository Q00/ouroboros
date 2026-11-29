"""Deterministic host-shell execution over the portable cloud state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Any

from ouroboros.cloud.state import CloudState, CloudStateStore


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

    def __init__(self, workspace: str | Path) -> None:
        self.store = CloudStateStore(workspace)

    @property
    def state(self) -> CloudState:
        return self.store.load()

    def init(self, seed: str = "") -> CloudState:
        state = self.store.initialize()
        if seed:
            state.seed = seed
            self.store.save(state)
        return state

    def plan(self, steps: list[str]) -> CloudState:
        state = self.store.initialize()
        if not all(isinstance(step, str) and step.strip() for step in steps):
            raise ValueError("cloud plan steps must be non-empty strings")
        state.plan = list(steps)
        state.next_step = 0
        state.checkpoints.clear()
        state.verification_receipts.clear()
        self.store.save(state)
        return state

    def next(self, *, env: Mapping[str, str] | None = None) -> StepResult | None:
        state = self.store.load()
        if state.next_step >= len(state.plan):
            return None
        index = state.next_step
        command = state.plan[index]
        child_env = dict(os.environ)
        if env:
            child_env.update(env)
        # A cloud host must never pause for an unavailable private GitHub
        # credential.  This assignment intentionally comes last so callers
        # cannot accidentally re-enable interactive Git authentication.
        child_env["GIT_TERMINAL_PROMPT"] = "0"
        completed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=self.store.workspace,
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
        state.next_step += 1
        state.checkpoints.append(
            {
                **StepResult(
                    index, command, completed.returncode, completed.stdout, completed.stderr
                ).to_dict(),
                "next_step": state.next_step,
            }
        )
        self.store.save(state)
        return StepResult(index, command, completed.returncode, completed.stdout, completed.stderr)

    def record_evidence(self, name: str, value: Any, step: int | None = None) -> CloudState:
        if not name.strip():
            raise ValueError("cloud evidence name must not be empty")
        if step is not None and (isinstance(step, bool) or not isinstance(step, int) or step < 0):
            raise ValueError("cloud evidence step must be a non-negative integer")
        try:
            json_value = _json_value(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("cloud evidence must be JSON serializable") from exc
        state = self.store.load()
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
        state = self.store.load()
        checkpoints_complete = len(state.checkpoints) == len(state.plan)
        steps_succeeded = all(checkpoint.get("returncode") == 0 for checkpoint in state.checkpoints)
        required_steps = set(range(len(state.plan)))
        evidence_steps = {
            item.get("step")
            for item in state.evidence
            if isinstance(item.get("step"), int) and _has_evidence(item.get("value"))
        }
        evidence_complete = evidence_steps >= required_steps
        complete = (
            state.next_step == len(state.plan)
            and checkpoints_complete
            and steps_succeeded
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
            "missing_evidence_steps": sorted(required_steps - evidence_steps),
        }
        state.verification_receipts.append(receipt)
        self.store.save(state)
        return complete


def _json_value(value: Any) -> Any:
    """Return a JSON-safe copy without importing a project serializer."""
    import json

    encoded = json.dumps(value)
    return json.loads(encoded)


def _has_evidence(value: object) -> bool:
    """Return whether a recorded value contains an observable result."""
    return value is not None and value != "" and value != [] and value != {}
