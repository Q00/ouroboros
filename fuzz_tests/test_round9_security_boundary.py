"""Round 9 regressions for execution authority, evidence ordering, and probe input."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import signal
import sys
import threading

import pytest

import ouroboros.cloud.driver as driver_module
from ouroboros.cloud.driver import CloudDriver
from ouroboros.cloud.state import CloudStateStore
from ouroboros.runtime import exec_sandbox


def test_replanning_cannot_discard_an_interrupted_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["the outcome is uncertain"])

    def interrupted(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated disconnect")

    monkeypatch.setattr(driver_module, "_run_shell_command", interrupted)
    with pytest.raises(RuntimeError, match="simulated disconnect"):
        driver.next()

    with pytest.raises(RuntimeError, match="uncertain outcome"):
        driver.plan(["true"])
    assert driver.state.active_step == {"index": 0, "command": "the outcome is uncertain"}


def test_evidence_must_follow_the_executed_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    with pytest.raises(ValueError, match="has not executed"):
        driver.record_evidence("future", "observed", step=0)

    state = driver.store.load().to_dict()
    state["evidence"] = [{"name": "forged", "value": "observed", "step": 0}]
    driver.store.path.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="has not executed"):
        CloudStateStore(tmp_path).load()


@pytest.mark.skipif(os.name == "nt", reason="detached POSIX sessions are used by this regression")
def test_detached_descendants_do_not_leave_capture_threads(
    tmp_path: Path,
) -> None:
    child_pid_path = tmp_path / "detached.pid"
    child_code = (
        "import pathlib, subprocess, sys, time; "
        f"pid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], "
        "start_new_session=True).pid; "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(pid)); "
        "time.sleep(1)"
    )
    command = shlex.join([sys.executable, "-c", child_code])
    driver = CloudDriver(tmp_path, step_timeout_seconds=0.08)
    driver.plan([command])

    try:
        result = driver.next()
        assert result is not None and result.returncode == 124
        assert not any(
            thread.is_alive()
            and getattr(getattr(thread, "_target", None), "__name__", "") == "_capture"
            for thread in threading.enumerate()
        )
    finally:
        if child_pid_path.exists():
            try:
                os.kill(int(child_pid_path.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass


def test_partial_probe_report_fails_closed() -> None:
    baseline = {
        "outside": dict.fromkeys(exec_sandbox.probe_module.REQUIRED, "ok"),
        "inside": dict.fromkeys(("create", "mkdir", "rename", "unlink"), "ok"),
        "unchanged": True,
    }
    partial = {
        "outside": dict.fromkeys(exec_sandbox.probe_module.REQUIRED, "denied"),
        "inside": {},
        "unchanged": True,
    }

    assert not exec_sandbox._matrix_confines(baseline, partial)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("runtime-v1/exec_sandbox.py", "ouroboros/runtime/exec_sandbox.py"),
        ("cloud-v1/process.py", "ouroboros/cloud/process.py"),
        ("cloud-v1/state.py", "ouroboros/cloud/state.py"),
        ("cloud-v1/driver.py", "ouroboros/cloud/driver.py"),
    ],
)
def test_round9_snapshot_copies_are_identical(first: str, second: str) -> None:
    root = Path(__file__).parents[1] / "snapshot"
    assert (root / first).read_bytes() == (root / second).read_bytes()
