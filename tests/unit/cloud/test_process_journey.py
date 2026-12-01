"""End-to-end cloud journeys across fresh CLI processes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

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


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL process-group test requires POSIX")
def test_cloud_process_crash_fails_closed_then_recovers_and_imports(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    sandbox = tmp_path / "sandbox"
    destination = tmp_path / "destination"
    source.mkdir()
    sandbox.mkdir()
    destination.mkdir()

    result = _run(source, "cloud", "init", "--workspace", str(source), "--seed", "crash")
    assert result.returncode == 0, result.stderr
    result = _run(
        source,
        "cloud",
        "plan",
        "printf started > crash.started; printf '%s' \"$$\" > crash.pid; sleep 30",
        "--workspace",
        str(source),
    )
    assert result.returncode == 0, result.stderr

    planned_bundle = tmp_path / "planned.tar.gz"
    result = _run(
        source,
        "cloud",
        "bundle",
        "export",
        str(planned_bundle),
        "--workspace",
        str(source),
    )
    assert result.returncode == 0, result.stderr
    result = _run(
        sandbox,
        "cloud",
        "bundle",
        "import",
        str(planned_bundle),
        "--workspace",
        str(sandbox),
    )
    assert result.returncode == 0, result.stderr
    result = _run(sandbox, "cloud", "approve", "--workspace", str(sandbox))
    assert result.returncode == 0, result.stderr

    crashed = subprocess.Popen(
        [sys.executable, "-m", "ouroboros", "cloud", "next", "--workspace", str(sandbox)],
        cwd=sandbox,
        env=_host_env(sandbox),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    host_pid: int | None = None
    try:
        deadline = time.monotonic() + 10
        started = sandbox / "crash.started"
        pid_path = sandbox / "crash.pid"
        while time.monotonic() < deadline and not pid_path.exists():
            time.sleep(0.02)
        assert started.exists()
        host_pid = int(pid_path.read_text(encoding="utf-8"))
        crashed.send_signal(signal.SIGKILL)
        assert crashed.wait(timeout=10) == -signal.SIGKILL
        os.killpg(host_pid, signal.SIGKILL)

        state = json.loads(
            (sandbox / ".ouroboros-cloud" / "state.json").read_text(encoding="utf-8")
        )
        assert state["active_step"] == {"command": state["plan"][0], "index": 0}

        result = _run(sandbox, "cloud", "verify", "--workspace", str(sandbox))
        assert result.returncode == 1
        assert _json(result)["recovery_required"] is True

        result = _run(
            sandbox,
            "cloud",
            "recover",
            "137",
            "--stdout",
            "crash observed",
            "--workspace",
            str(sandbox),
        )
        assert result.returncode == 0, result.stderr
        result = _run(
            sandbox,
            "cloud",
            "record-evidence",
            "crash",
            "recovered",
            "--step",
            "0",
            "--workspace",
            str(sandbox),
        )
        assert result.returncode == 0, result.stderr
        result = _run(sandbox, "cloud", "verify", "--workspace", str(sandbox))
        assert result.returncode == 1

        recovered_bundle = tmp_path / "recovered.tar.gz"
        result = _run(
            sandbox,
            "cloud",
            "bundle",
            "export",
            str(recovered_bundle),
            "--workspace",
            str(sandbox),
        )
        assert result.returncode == 0, result.stderr
        result = _run(
            destination,
            "cloud",
            "bundle",
            "import",
            str(recovered_bundle),
            "--workspace",
            str(destination),
        )
        assert result.returncode == 0, result.stderr
        result = _run(destination, "cloud", "verify", "--workspace", str(destination))
        assert result.returncode == 1
        assert _json(result)["failed_steps"] == [0]
    finally:
        if crashed.poll() is None:
            crashed.kill()
            crashed.wait()
        if host_pid is not None:
            try:
                os.killpg(host_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        crashed.communicate(timeout=10)
