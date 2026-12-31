"""Exercise uninstall with the file handlers opened by real CLI startup."""

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "home" / ".ouroboros"
    data.mkdir(parents=True)
    (data / "fixture.txt").write_bytes(b"fixture")
    return data


def _uninstall(data_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    home = data_dir.parent
    work = home.parent / "work"
    work.mkdir()
    # Keep the child away from the caller's home, project and provider configs.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "LANG") if k in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home / "roaming"),
        LOCALAPPDATA=str(home / "local"),
        CODEX_HOME=str(home / ".codex"),
        OPENCODE_CONFIG_DIR=str(home / "opencode"),
        XDG_CONFIG_HOME=str(home / "xdg"),
        PYTHONPATH=str(Path(__file__).resolve().parents[3] / "src"),
        PYTHONIOENCODING="utf-8",
        OUROBOROS_TELEMETRY="0",
        OUROBOROS_DASHBOARD="0",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
    )
    return subprocess.run(
        [sys.executable, "-m", "ouroboros", "uninstall", *args],
        cwd=work,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )


def test_uninstall_releases_its_own_log(data_dir: Path) -> None:
    result = _uninstall(data_dir, "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not data_dir.exists()


@pytest.mark.parametrize("args", [("--dry-run",), ("--keep-data", "--yes")])
def test_uninstall_preserves_data(data_dir: Path, args: tuple[str, ...]) -> None:
    result = _uninstall(data_dir, *args)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (data_dir / "fixture.txt").read_bytes() == b"fixture"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows prevents deleting open files")
def test_uninstall_reports_external_lock(data_dir: Path) -> None:
    fixture = data_dir / "fixture.txt"
    with fixture.open("rb"):
        result = _uninstall(data_dir, "--yes")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "partially removed" in " ".join(result.stdout.split())
    assert fixture.exists()
