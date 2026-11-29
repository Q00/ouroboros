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
