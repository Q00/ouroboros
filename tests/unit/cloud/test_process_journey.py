"""End-to-end cloud journeys across fresh CLI processes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def _host_env(workspace: Path) -> dict[str, str]:
    """Model a cloud host whose HOME and XDG locations do not persist."""
    environment = os.environ.copy()
    environment.update(
        {
            "CHATGPT_WORK": "1",
            "CODEX_CLOUD": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": str(workspace.parent / "missing-home"),
            "OUROBOROS_NO_SOCKETS": "1",
            "OUROBOROS_TELEMETRY": "0",
            "XDG_CONFIG_HOME": str(workspace.parent / "missing-config"),
            "XDG_DATA_HOME": str(workspace.parent / "missing-data"),
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(REPOSITORY_ROOT / "src"), environment.get("PYTHONPATH")])
            ),
        }
    )
    return environment


def _run(workspace: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ouroboros", *arguments],
        cwd=workspace,
        env=_host_env(workspace),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _json(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    return json.loads(result.stdout)


def test_cloud_journey_survives_process_turns_recovery_and_bundle_transfer(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()

    result = _run(source, "cloud", "init", "--workspace", str(source), "--seed", "smoke")
    assert result.returncode == 0, result.stderr
    assert _json(result)["seed"] == "smoke"

    result = _run(
        source,
        "cloud",
        "plan",
        'test "$GIT_TERMINAL_PROMPT" = 0',
        "printf second > second.txt",
        "--workspace",
        str(source),
    )
    assert result.returncode == 0, result.stderr

    state_path = source / ".ouroboros-cloud" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["in_flight"] = {"index": 0, "command": state["plan"][0]}
    state_path.write_text(json.dumps(state), encoding="utf-8")

    result = _run(source, "cloud", "next", "--workspace", str(source))
    assert result.returncode == 2
    recovery = _json(result)
    assert recovery["error"] == "recovery_required"
    assert recovery["in_flight"] == {"index": 0, "command": state["plan"][0]}

    result = _run(
        source,
        "cloud",
        "recover",
        "0",
        "--stdout",
        "first turn was observed",
        "--stderr",
        "",
        "--workspace",
        str(source),
    )
    assert result.returncode == 0, result.stderr
    assert _json(result)["index"] == 0

    result = _run(source, "cloud", "next", "--workspace", str(source))
    assert result.returncode == 0, result.stderr
    assert _json(result)["returncode"] == 0
    assert (source / "second.txt").read_text(encoding="utf-8") == "second"

    for step, value in ((0, "first turn was observed"), (1, "second turn was observed")):
        result = _run(
            source,
            "cloud",
            "record-evidence",
            "smoke",
            value,
            "--step",
            str(step),
            "--workspace",
            str(source),
        )
        assert result.returncode == 0, result.stderr

    result = _run(source, "cloud", "verify", "--workspace", str(source))
    assert result.returncode == 0, result.stderr
    assert _json(result)["complete"] is True

    result = _run(source, "cloud", "status", "--workspace", str(source))
    assert result.returncode == 0, result.stderr
    status = _json(result)
    assert status["environment"]["zero_daemon"] is True
    assert status["environment"]["home_restricted"] is True
    assert status["environment"]["xdg_restricted"] is True

    bundle = tmp_path / "cloud-run.tar.gz"
    result = _run(
        source,
        "cloud",
        "bundle",
        "export",
        str(bundle),
        "--workspace",
        str(source),
    )
    assert result.returncode == 0, result.stderr
    assert bundle.is_file()

    result = _run(
        destination,
        "cloud",
        "bundle",
        "import",
        str(bundle),
        "--workspace",
        str(destination),
    )
    assert result.returncode == 0, result.stderr

    result = _run(destination, "cloud", "verify", "--workspace", str(destination))
    assert result.returncode == 0, result.stderr
    assert _json(result)["complete"] is True
    assert (destination / "bootstrap.sh").is_file()


def test_cloud_process_verification_fails_for_a_failed_step(tmp_path: Path) -> None:
    workspace = tmp_path / "failed"
    workspace.mkdir()

    result = _run(workspace, "cloud", "plan", "false", "--workspace", str(workspace))
    assert result.returncode == 0, result.stderr

    result = _run(workspace, "cloud", "next", "--workspace", str(workspace))
    assert result.returncode == 0, result.stderr
    assert _json(result)["returncode"] != 0

    result = _run(
        workspace,
        "cloud",
        "record-evidence",
        "observed",
        "failure",
        "--step",
        "0",
        "--workspace",
        str(workspace),
    )
    assert result.returncode == 0, result.stderr

    result = _run(workspace, "cloud", "verify", "--workspace", str(workspace))
    assert result.returncode == 1
    receipt = _json(result)
    assert receipt["complete"] is False
    assert receipt["failed_steps"] == [0]


def test_cloud_process_replanning_requires_new_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "replan"
    workspace.mkdir()

    for command in (
        ("cloud", "plan", "true", "--workspace", str(workspace)),
        ("cloud", "next", "--workspace", str(workspace)),
        (
            "cloud",
            "record-evidence",
            "run",
            "observed",
            "--step",
            "0",
            "--workspace",
            str(workspace),
        ),
    ):
        result = _run(workspace, *command)
        assert result.returncode == 0, result.stderr

    result = _run(workspace, "cloud", "verify", "--workspace", str(workspace))
    assert result.returncode == 0, result.stderr

    result = _run(workspace, "cloud", "plan", "true", "--workspace", str(workspace))
    assert result.returncode == 0, result.stderr
    result = _run(workspace, "cloud", "next", "--workspace", str(workspace))
    assert result.returncode == 0, result.stderr
    result = _run(workspace, "cloud", "verify", "--workspace", str(workspace))
    assert result.returncode == 1
    assert _json(result)["missing_evidence_steps"] == [0]
