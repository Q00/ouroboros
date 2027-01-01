from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from ouroboros.cli.main import app


def test_cloud_cli_drives_a_host_turn(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)

    result = runner.invoke(app, ["cloud", "init", "--workspace", workspace, "--seed", "smoke"])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["seed"] == "smoke"

    result = runner.invoke(
        app,
        ["cloud", "plan", "true", "--workspace", workspace],
    )
    assert result.exit_code == 0, result.stdout

    result = runner.invoke(app, ["cloud", "next", "--workspace", workspace])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["returncode"] == 0

    result = runner.invoke(
        app,
        [
            "cloud",
            "record-evidence",
            "smoke",
            "passed",
            "--step",
            "0",
            "--workspace",
            workspace,
        ],
    )
    assert result.exit_code == 0, result.stdout

    result = runner.invoke(app, ["cloud", "verify", "--workspace", workspace])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["complete"] is True


def test_cloud_cli_status_is_json(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["cloud", "status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["state"]["next_step"] == 0
    assert payload["environment"]["state_root"].endswith(".ouroboros-cloud")


def test_cloud_cli_verify_rejects_uninitialized_workflow(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)

    result = runner.invoke(app, ["cloud", "init", "--workspace", workspace])
    assert result.exit_code == 0, result.stdout

    result = runner.invoke(app, ["cloud", "verify", "--workspace", workspace])
    assert result.exit_code == 1, result.stdout
    assert json.loads(result.stdout)["complete"] is False


def test_cloud_cli_replanning_requires_new_evidence(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)

    assert runner.invoke(app, ["cloud", "plan", "true", "--workspace", workspace]).exit_code == 0
    assert runner.invoke(app, ["cloud", "next", "--workspace", workspace]).exit_code == 0
    assert (
        runner.invoke(
            app,
            ["cloud", "record-evidence", "run", "observed", "--workspace", workspace],
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["cloud", "verify", "--workspace", workspace]).exit_code == 0

    assert runner.invoke(app, ["cloud", "plan", "true", "--workspace", workspace]).exit_code == 0
    assert runner.invoke(app, ["cloud", "next", "--workspace", workspace]).exit_code == 0
    result = runner.invoke(app, ["cloud", "verify", "--workspace", workspace])

    assert result.exit_code == 1, result.stdout
    assert json.loads(result.stdout)["missing_evidence_steps"] == [0]


def test_cloud_cli_recovers_an_interrupted_step(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)
    state_path = tmp_path / ".ouroboros-cloud" / "state.json"
    state_path.parent.mkdir()
    state_path.write_text(
        json.dumps(
            {
                "plan": ["true"],
                "next_step": 0,
                "in_flight": {"index": 0, "command": "true"},
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["cloud", "recover", "0", "--workspace", workspace])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["index"] == 0


def test_cloud_cli_verify_rejects_failed_step(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)
    assert runner.invoke(app, ["cloud", "plan", "false", "--workspace", workspace]).exit_code == 0
    assert runner.invoke(app, ["cloud", "next", "--workspace", workspace]).exit_code == 0
    assert (
        runner.invoke(
            app,
            ["cloud", "record-evidence", "run", "observed", "--workspace", workspace],
        ).exit_code
        == 0
    )

    result = runner.invoke(app, ["cloud", "verify", "--workspace", workspace])
    assert result.exit_code == 1, result.stdout
    assert json.loads(result.stdout)["complete"] is False


def test_cloud_cli_verify_rejects_whitespace_evidence(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = str(tmp_path)
    assert runner.invoke(app, ["cloud", "plan", "true", "--workspace", workspace]).exit_code == 0
    assert runner.invoke(app, ["cloud", "next", "--workspace", workspace]).exit_code == 0
    assert (
        runner.invoke(
            app,
            ["cloud", "record-evidence", "run", " \t ", "--workspace", workspace],
        ).exit_code
        == 0
    )

    result = runner.invoke(app, ["cloud", "verify", "--workspace", workspace])
    assert result.exit_code == 1, result.stdout
    assert json.loads(result.stdout)["complete"] is False
