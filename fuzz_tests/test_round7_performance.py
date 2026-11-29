"""Round 7 tail-latency, backpressure, and resource-ceiling regressions."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time

import pytest

from ouroboros.cloud.bundle import export_bundle
from ouroboros.cloud.driver import CloudDriver
from ouroboros.cloud.state import (
    _MAX_PLAN_STEPS,
    _MAX_STATE_BYTES,
    CloudStateStore,
)


def test_step_timeout_records_a_failed_checkpoint_and_returns_promptly(tmp_path: Path) -> None:
    command = shlex.join([sys.executable, "-c", "import time; time.sleep(0.5)"])
    driver = CloudDriver(tmp_path, step_timeout_seconds=0.08)
    driver.plan([command])

    started = time.perf_counter()
    result = driver.next()
    elapsed = time.perf_counter() - started

    assert result is not None
    assert result.returncode == 124
    assert "timed out" in result.stderr
    assert elapsed < 0.4
    assert driver.state.active_step is None
    assert driver.state.next_step == 1
    assert not driver.verify()


def test_lock_backpressure_has_a_bounded_wait(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path, lock_timeout_seconds=0.08)
    driver.plan(["true"])
    store = CloudStateStore(tmp_path)
    outcome: list[BaseException] = []

    def contend() -> None:
        try:
            driver.next()
        except BaseException as exc:  # the assertion below checks the exact failure
            outcome.append(exc)

    with store.lock(timeout_seconds=1.0):
        worker = threading.Thread(target=contend)
        started = time.perf_counter()
        worker.start()
        worker.join(timeout=1.0)
        elapsed = time.perf_counter() - started

    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], TimeoutError)
    assert elapsed < 0.5


@pytest.mark.performance
def test_concurrent_short_steps_keep_the_p99_queue_tail_bounded(tmp_path: Path) -> None:
    command = shlex.join([sys.executable, "-c", "import time; time.sleep(0.01)"])
    driver = CloudDriver(tmp_path, lock_timeout_seconds=3.0)
    driver.plan([command] * 12)

    def execute_one() -> tuple[float, int]:
        started = time.perf_counter()
        result = driver.next()
        return time.perf_counter() - started, result.index if result else -1

    with ThreadPoolExecutor(max_workers=12) as executor:
        observations = list(executor.map(lambda _: execute_one(), range(12)))

    latencies = [elapsed for elapsed, _index in observations]
    indexes = {index for _elapsed, index in observations}
    p99 = max(latencies)
    assert indexes == set(range(12))
    assert p99 < 2.0


def test_large_evidence_is_rejected_before_state_growth(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    with pytest.raises(ValueError, match="evidence exceeds"):
        driver.record_evidence("large", "x" * (256 * 1024 + 1), step=0)

    assert CloudStateStore(tmp_path).path.stat().st_size < _MAX_STATE_BYTES
    assert driver.state.evidence == []


def test_oversized_persisted_state_is_rejected_before_full_read(tmp_path: Path) -> None:
    store = CloudStateStore(tmp_path)
    store.root.mkdir(parents=True)
    store.path.write_bytes(b"{" + (b"x" * (_MAX_STATE_BYTES + 1024)))

    with pytest.raises(ValueError, match="state exceeds"):
        store.load()


def test_plan_step_ceiling_rejects_unbounded_queue_work(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)

    with pytest.raises(ValueError, match="step limit"):
        driver.plan(["true"] * (_MAX_PLAN_STEPS + 1))


def test_large_git_patch_is_rejected_with_bounded_capture(tmp_path: Path) -> None:
    workspace = tmp_path / "git-workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "round7@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Round 7"], cwd=workspace, check=True)
    tracked = workspace / "large.bin"
    tracked.write_bytes(b"x" * (2 * 1024 * 1024 + 128))
    subprocess.run(["git", "add", "large.bin"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=workspace, check=True)
    CloudDriver(workspace).init()
    tracked.write_bytes(b"y" * (2 * 1024 * 1024 + 128))

    with pytest.raises(ValueError, match="execution patch exceeds"):
        export_bundle(workspace, workspace / "too-large.tar.gz")

    assert not (workspace / "too-large.tar.gz").exists()
