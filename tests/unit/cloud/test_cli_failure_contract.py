"""Cloud CLI status and retry contracts with a deterministic local host turn."""

import json
from pathlib import Path
import shlex

import pytest
from typer.testing import CliRunner

from ouroboros.cli.commands import cloud as cloud_cli
from ouroboros.cloud import driver as driver_module
from ouroboros.cloud.driver import CloudDriver


@pytest.fixture
def local_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    driver = CloudDriver(tmp_path / "작업공간")
    calls: list[str] = []

    def host_turn(command: str, **_kwargs):
        calls.append(command)
        return 0, "측정값", "", False

    monkeypatch.setattr(CloudDriver, "_record_git_baseline", lambda *_a: None)
    monkeypatch.setattr(driver_module, "_run_host_turn", host_turn)
    monkeypatch.setattr(cloud_cli, "_driver", lambda _workspace: driver)
    return driver, calls


@pytest.mark.parametrize("guide", ["cli-reference.md", "guides/cloud-runtime.md"])
def test_documented_cloud_walkthrough_verifies_every_step(local_driver, guide: str) -> None:
    """Exercise the documented CLI sequence without executing commands from Markdown."""
    driver, calls = local_driver
    runner = CliRunner()
    doc = Path(__file__).resolve().parents[3] / "docs" / guide
    for line in doc.read_text(encoding="utf-8").splitlines():
        if not line.startswith(("ooo cloud ", "ouroboros cloud ")):
            continue
        args = shlex.split(line)[2:]
        assert args[0] in {"init", "plan", "next", "recover", "record-evidence", "verify"}
        result = runner.invoke(cloud_cli.app, args)
        assert result.exit_code == 0, (line, result.output, result.exception)
        if args[0] == "verify":
            assert json.loads(result.stdout)["complete"] is True
            assert calls == driver.state.plan
            return
    pytest.fail(f"No cloud verification example in {guide}")


def test_failed_child_is_recorded_once_and_verify_receipt_persists(local_driver, monkeypatch):
    driver, calls = local_driver
    driver.plan(["synthetic-turn"])

    def failed_turn(command: str, **_kwargs):
        calls.append(command)
        return 17, "", "synthetic failure", False

    monkeypatch.setattr(driver_module, "_run_host_turn", failed_turn)
    runner = CliRunner()
    result = runner.invoke(cloud_cli.app, ["next"])
    # CLI transport success reports the child result; it is not child success.
    assert result.exit_code == 0
    assert json.loads(result.stdout)["returncode"] == 17
    assert runner.invoke(cloud_cli.app, ["next"]).stdout.strip() == "no pending step"
    assert calls == ["synthetic-turn"]
    driver.record_evidence("결과", "observed", step=0)
    result = runner.invoke(cloud_cli.app, ["verify"])
    assert result.exit_code == 1
    receipt = json.loads(result.stdout)
    assert receipt["complete"] is False
    assert receipt["failed_steps"] == [0]
    assert CloudDriver(driver.store.workspace).state.verification_receipts[-1] == receipt


def test_checkpoint_write_failure_blocks_retry_without_reexecuting(local_driver, monkeypatch):
    driver, calls = local_driver
    driver.plan(["synthetic-turn"])
    original_save = driver.store.save
    fail_once = True

    def save(state):
        nonlocal fail_once
        if state.checkpoints and fail_once:
            fail_once = False
            raise OSError("synthetic checkpoint write failure")
        original_save(state)

    monkeypatch.setattr(driver.store, "save", save)
    runner = CliRunner()
    failed = runner.invoke(cloud_cli.app, ["next"])
    assert failed.exit_code != 0
    assert isinstance(failed.exception, OSError)
    blocked = runner.invoke(cloud_cli.app, ["next"])
    assert blocked.exit_code == 2
    assert json.loads(blocked.stdout)["error"] == "recovery_required"
    assert calls == ["synthetic-turn"]
    recovery = ["recover", "0", "--stdout", "측정값", "--step", "0"]
    first = runner.invoke(cloud_cli.app, recovery)
    repeated = runner.invoke(cloud_cli.app, recovery)
    assert first.exit_code == repeated.exit_code == 0
    assert json.loads(first.stdout) == json.loads(repeated.stdout)
    assert len(driver.state.checkpoints) == 1
    assert calls == ["synthetic-turn"]
    driver.record_evidence("결과", "observed", step=0)
    result = runner.invoke(cloud_cli.app, ["verify"])
    assert result.exit_code == 0
    receipt = json.loads(result.stdout)
    assert receipt["complete"] is True
    assert CloudDriver(driver.store.workspace).state.verification_receipts[-1] == receipt


def test_verify_renders_its_own_receipt_without_reading_a_newer_plan(local_driver, monkeypatch):
    driver, _calls = local_driver
    driver.plan(["synthetic-turn"])
    driver.next()
    driver.record_evidence("결과", "observed", step=0)
    original_state = CloudDriver.state

    def newer_plan_before_read(self):
        # Deterministically model another host turn replanning after verify
        # releases its lock but before the CLI performs a separate state read.
        self.plan(["successor-turn"])
        return original_state.fget(self)

    monkeypatch.setattr(CloudDriver, "state", property(newer_plan_before_read))
    result = CliRunner().invoke(cloud_cli.app, ["verify"])
    assert result.exit_code == 0, result.exception
    receipt = json.loads(result.stdout)
    assert receipt["complete"] is True
    assert receipt["planned_steps"] == receipt["checkpoint_count"] == 1


def test_verify_does_not_report_success_when_receipt_persistence_fails(local_driver, monkeypatch):
    driver, _calls = local_driver
    driver.plan(["synthetic-turn"])
    driver.next()
    driver.record_evidence("결과", "observed", step=0)
    original_save = driver.store.save

    def fail_receipt(state):
        if state.verification_receipts:
            raise OSError("synthetic receipt write failure")
        original_save(state)

    monkeypatch.setattr(driver.store, "save", fail_receipt)
    result = CliRunner().invoke(cloud_cli.app, ["verify"])
    assert result.exit_code != 0
    assert isinstance(result.exception, OSError)
    assert result.stdout == ""
    assert CloudDriver(driver.store.workspace).state.verification_receipts == []
