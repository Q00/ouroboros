from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import export_bundle, import_bundle
import ouroboros.cloud.driver as driver_module
from ouroboros.cloud.driver import CloudDriver
from ouroboros.cloud.state import CloudStateStore
from ouroboros.runtime import exec_sandbox


def test_realistic_journey_recovers_and_round_trips_bundle(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()

    driver = CloudDriver(source)
    driver.init("recover a failed run")
    driver.plan(["false"])
    failed = driver.next()
    assert failed is not None and failed.returncode != 0
    assert not driver.verify()

    driver.plan(["printf recovered > result.txt"])
    recovered = driver.next()
    assert recovered is not None and recovered.returncode == 0
    driver.record_evidence("recovery", {"returncode": recovered.returncode}, step=0)
    assert driver.verify()

    bundle = export_bundle(source, tmp_path / "recovered.tar.gz")
    imported_state = import_bundle(bundle, destination)
    assert imported_state == destination / ".ouroboros-cloud" / "state.json"
    assert CloudDriver(destination).verify()
    assert (source / "result.txt").read_text(encoding="utf-8") == "recovered"


def test_persisted_evidence_cannot_target_a_future_or_unknown_step(tmp_path: Path) -> None:
    state_root = tmp_path / ".ouroboros-cloud"
    state_root.mkdir()
    state_path = state_root / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "plan": ["true"],
                "next_step": 0,
                "evidence": [{"name": "forged", "value": "observed", "step": 99}],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="outside the planned steps"):
        CloudStateStore(tmp_path).load()
    assert state_path.exists()


def test_export_rejects_a_patch_the_importer_cannot_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    CloudDriver(workspace).init()
    destination = tmp_path / "oversized.tar.gz"
    monkeypatch.setattr(
        bundle_module,
        "_git_patch",
        lambda _workspace, _state: b"x" * (bundle_module._MAX_MEMBER_SIZE + 1),
    )

    with pytest.raises(ValueError, match="member exceeds"):
        export_bundle(workspace, destination)
    assert not destination.exists()


def test_malformed_sandbox_probe_is_treated_as_unavailable() -> None:
    assert (
        exec_sandbox._matrix_confines(
            {"outside": []}, {"outside": {}, "inside": {}, "unchanged": True}
        )
        is False
    )
    assert (
        exec_sandbox._matrix_confines(
            {"outside": {}, "inside": {}, "unchanged": True}, {"outside": {}}
        )
        is False
    )


def test_cloud_steps_use_the_native_windows_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver_module.os, "name", "nt")

    assert driver_module._shell_argv(
        "echo recovered", {"COMSPEC": r"C:\\Windows\\System32\\cmd.exe"}
    ) == (
        r"C:\\Windows\\System32\\cmd.exe",
        "/d",
        "/s",
        "/c",
        "echo recovered",
    )


def test_live_confined_child_recovers_inside_root_without_host_escape(tmp_path: Path) -> None:
    inside = tmp_path / "inside"
    outside = tmp_path / "outside"
    temporary = tmp_path / "temporary"
    inside.mkdir()
    outside.mkdir()
    temporary.mkdir()
    script = "\n".join(
        (
            "import pathlib, sys",
            "pathlib.Path('inside.txt').write_text('ok', encoding='utf-8')",
            "outside = pathlib.Path(sys.argv[1])",
            "try:",
            "    outside.write_text('escaped', encoding='utf-8')",
            "except OSError as exc:",
            "    print(type(exc).__name__)",
            "else:",
            "    raise SystemExit(9)",
        )
    )
    confined = exec_sandbox.confine(
        [sys.executable, "-c", script, str(outside / "escape.txt")],
        cwd=str(inside),
        writable_roots=[str(inside)],
        temp_dir=str(temporary),
    )
    if isinstance(confined, exec_sandbox.SandboxUnavailable):
        pytest.skip(f"sandbox backend unavailable: {confined.reason.value}")

    result = subprocess.run(
        confined.argv,
        cwd=confined.cwd,
        env=dict(confined.env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "PermissionError"
    assert (inside / "inside.txt").read_text(encoding="utf-8") == "ok"
    assert not (outside / "escape.txt").exists()
