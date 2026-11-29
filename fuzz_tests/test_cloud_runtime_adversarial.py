from __future__ import annotations

import io
import json
import os
from pathlib import Path
import random
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import (
    _MAX_MEMBER_SIZE,
    export_bundle,
    import_bundle,
)
import ouroboros.cloud.driver as driver_module
from ouroboros.cloud.driver import (
    _MAX_OUTPUT_BYTES,
    _MAX_VERIFICATION_RECEIPTS,
    CloudDriver,
)
from ouroboros.cloud.environment import detect_environment
import ouroboros.cloud.state as state_module
from ouroboros.cloud.state import CloudStateStore


def _safe_archive(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for info, payload in members:
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))


def _valid_payloads() -> tuple[bytes, bytes]:
    state = json.dumps({"version": 1, "plan": [], "next_step": 0}).encode()
    bootstrap = b"#!/bin/sh\nexit 0\n"
    return state, bootstrap


def _typed_member(name: str, member_type: bytes) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = member_type
    return info


def test_corrupted_state_corpus_fails_closed_without_repair(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    root = workspace / ".ouroboros-cloud"
    root.mkdir(parents=True)
    state_path = root / "state.json"
    corruptions = [
        b"",
        b"{",
        b"[]",
        b"null",
        b'{"plan": "not-a-list"}',
        b'{"plan": [], "next_step": true}',
        b'{"plan": ["true"], "next_step": 2}',
        b'{"plan": [], "checkpoints": [null]}',
        b'{"plan": [], "evidence": [{"name": ""}]}',
    ]
    for payload in corruptions:
        state_path.write_bytes(payload)
        with pytest.raises((ValueError, json.JSONDecodeError)):
            CloudStateStore(workspace).load()
        assert state_path.read_bytes() == payload


def test_bundle_import_rejects_adversarial_members_before_mutation(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("known-good")
    valid = export_bundle(source, tmp_path / "valid.tar.gz")
    expected = destination / ".ouroboros-cloud" / "state.json"
    import_bundle(valid, destination)
    before = expected.read_bytes()
    state_payload, bootstrap_payload = _valid_payloads()

    cases: list[tuple[str, list[tuple[tarfile.TarInfo, bytes]]]] = [
        ("path traversal", [(tarfile.TarInfo("../outside"), b"x")]),
        ("absolute path", [(tarfile.TarInfo("/outside"), b"x")]),
        ("symlink", [(_typed_member(".ouroboros-cloud/state.json", tarfile.SYMTYPE), b"outside")]),
        ("hardlink", [(_typed_member(".ouroboros-cloud/state.json", tarfile.LNKTYPE), b"")]),
        ("duplicate", [(tarfile.TarInfo("bootstrap.sh"), bootstrap_payload)]),
        ("oversize", [(tarfile.TarInfo("bootstrap.sh"), b"x" * (_MAX_MEMBER_SIZE + 1))]),
    ]
    for label, members in cases:
        bundle = tmp_path / f"{label.replace(' ', '-')}.tar.gz"
        if label in {"path traversal", "absolute path", "symlink", "hardlink", "oversize"}:
            # Add required-looking members where needed; the adversarial member must still be rejected.
            required = [
                (tarfile.TarInfo(".ouroboros-cloud/state.json"), state_payload),
                (tarfile.TarInfo("bootstrap.sh"), bootstrap_payload),
            ]
            if label == "duplicate":
                _safe_archive(bundle, required + members)
                with tarfile.open(bundle, "r:gz") as reader:
                    duplicate = [
                        (member, reader.extractfile(member).read())
                        for member in reader.getmembers()
                    ]
                _safe_archive(
                    bundle, duplicate + [(tarfile.TarInfo("bootstrap.sh"), bootstrap_payload)]
                )
            else:
                _safe_archive(bundle, required + members)
        with pytest.raises(ValueError):
            import_bundle(bundle, destination)
        assert expected.read_bytes() == before


def test_bundle_import_rejects_existing_symlink_and_preserves_outside(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("new")
    bundle = export_bundle(source, tmp_path / "run.tar.gz")
    outside = tmp_path / "outside.json"
    outside.write_text("leave me", encoding="utf-8")
    root = destination / ".ouroboros-cloud"
    root.mkdir()
    (root / "state.json").symlink_to(outside)

    with pytest.raises(ValueError, match="regular file"):
        import_bundle(bundle, destination)
    assert outside.read_text(encoding="utf-8") == "leave me"


def test_nonzero_step_is_recorded_and_never_verifies(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["exit 37"])
    result = driver.next()
    assert result is not None
    assert result.returncode == 37
    driver.record_evidence("step", {"returncode": result.returncode}, step=0)
    assert driver.verify() is False
    assert driver.state.verification_receipts[-1]["failed_steps"] == [0]


def test_verify_rejects_vacuous_runs_and_whitespace_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()
    assert driver.verify() is False

    driver.plan([])
    assert driver.verify() is False

    driver.plan(["true"])
    result = driver.next()
    assert result is not None and result.returncode == 0
    driver.record_evidence("step", " \t\n", step=0)
    assert driver.verify() is False
    assert driver.state.verification_receipts[-1]["missing_evidence_steps"] == [0]


def test_evidence_rejects_nonfinite_json_values(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    with pytest.raises(ValueError, match="JSON serializable"):
        driver.record_evidence("nonfinite", float("nan"), step=0)


def test_step_output_is_bounded_without_blocking_large_producer(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    command = shlex.join([sys.executable, "-c", "import sys; sys.stdout.write('x' * 3000000)"])
    driver.plan([command])

    result = driver.next()

    assert result is not None and result.returncode == 0
    assert len(result.stdout.encode()) <= _MAX_OUTPUT_BYTES + 80
    assert "output truncated" in result.stdout
    assert driver.store.path.stat().st_size < 2 * _MAX_OUTPUT_BYTES


def test_repeated_verify_keeps_receipts_bounded(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("step", "observed", step=0)

    for _ in range(_MAX_VERIFICATION_RECEIPTS * 3):
        assert driver.verify() is True

    state = driver.state
    assert len(state.verification_receipts) == _MAX_VERIFICATION_RECEIPTS
    assert state.verification_receipts[-1]["complete"] is True


def test_bundle_export_serializes_against_step_execution(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    driver = CloudDriver(workspace)
    driver.plan(["printf x > result.txt"])
    export_started = threading.Event()
    release_export = threading.Event()
    export_errors: list[Exception] = []
    next_result: list[object] = []
    next_done = threading.Event()
    original_git_patch = bundle_module._git_patch

    def blocked_git_patch(workspace_path: Path, state) -> bytes:
        export_started.set()
        assert release_export.wait(10)
        return original_git_patch(workspace_path, state)

    monkeypatch.setattr(bundle_module, "_git_patch", blocked_git_patch)

    def export() -> None:
        try:
            bundle_module.export_bundle(workspace, tmp_path / "run.tar.gz")
        except (AssertionError, OSError, RuntimeError, ValueError) as exc:
            export_errors.append(exc)

    def execute() -> None:
        next_result.append(driver.next())
        next_done.set()

    export_thread = threading.Thread(target=export)
    export_thread.start()
    assert export_started.wait(10)
    next_thread = threading.Thread(target=execute)
    next_thread.start()
    assert not next_done.wait(0.25)
    release_export.set()
    export_thread.join(10)
    next_thread.join(10)

    assert not export_errors
    assert next_done.is_set()
    assert next_result and next_result[0] is not None


def test_read_only_home_and_xdg_are_detected_without_writes(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "readonly-home"
    xdg = tmp_path / "readonly-xdg"
    home.mkdir()
    xdg.mkdir()
    home.chmod(0o555)
    xdg.chmod(0o555)
    try:
        facts = detect_environment(
            workspace,
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(xdg),
                "XDG_RUNTIME_DIR": str(tmp_path / "missing-runtime"),
                "CODEX_CLOUD": "0",
            },
        )
        if os.access(home, os.W_OK) or os.access(xdg, os.W_OK):
            pytest.skip("test host grants the current user write access to mode-0555 directories")
        assert facts.home_restricted
        assert facts.xdg_restricted
        assert not (home / ".config").exists()
        assert not (xdg / "probe").exists()
    finally:
        home.chmod(0o755)
        xdg.chmod(0o755)


def test_state_parser_fuzz_corpus_has_no_unexpected_exception(tmp_path: Path) -> None:
    rng = random.Random(3129)
    root = tmp_path / "workspace" / ".ouroboros-cloud"
    root.mkdir(parents=True)
    path = root / "state.json"
    atoms: list[object] = [None, True, False, 0, -1, 2**80, "", "x", [], {}]
    for _ in range(200):
        value: object = {
            "version": rng.choice(atoms),
            "seed": rng.choice(atoms),
            "plan": rng.choice(atoms + [[rng.choice(atoms)]]),
            "next_step": rng.choice(atoms),
            "evidence": rng.choice(atoms + [[{}], [{"name": "x", "step": 0}]]),
            "checkpoints": rng.choice(atoms + [[{}], [{"returncode": 0}]]),
            "verification_receipts": rng.choice(atoms + [[{}]]),
        }
        path.write_text(json.dumps(value), encoding="utf-8")
        try:
            state = CloudStateStore(root.parent).load()
        except (TypeError, ValueError, UnicodeError, OverflowError):
            continue
        assert isinstance(state.plan, list)
        assert all(isinstance(step, str) for step in state.plan)


def test_import_preserves_bootstrap_executable_mode(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init()
    bundle = export_bundle(source, tmp_path / "run.tar.gz")
    import_bundle(bundle, destination)
    assert (destination / "bootstrap.sh").stat().st_mode & 0o111


def test_replanning_cannot_reuse_previous_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("old", "observed", step=0)
    assert driver.verify() is True

    driver.plan(["true"])
    assert driver.next() is not None
    assert driver.verify() is False


def test_concurrent_next_runs_one_planned_step_once(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    driver = CloudDriver(workspace)
    counter = workspace / "counter"
    driver.plan([f"sleep 0.25; printf x >> {counter}"])
    code = f"from ouroboros.cloud.driver import CloudDriver; CloudDriver(r'''{workspace}''').next()"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "snapshot")
    processes = [
        subprocess.Popen([sys.executable, "-c", code], env=env, cwd=workspace) for _ in range(2)
    ]
    assert all(process.wait(timeout=10) == 0 for process in processes)
    assert counter.read_text(encoding="utf-8") == "x"
    state = CloudStateStore(workspace).load()
    assert state.next_step == 1
    assert len(state.checkpoints) == 1


def test_concurrent_next_stress_assigns_each_step_once(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    counter = workspace / "counter"
    driver = CloudDriver(workspace)
    steps = [f"sleep 0.02; printf {index} >> {shlex.quote(str(counter))}" for index in range(8)]
    driver.plan(steps)
    code = f"from ouroboros.cloud.driver import CloudDriver; CloudDriver(r'''{workspace}''').next()"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "snapshot")
    processes = [
        subprocess.Popen([sys.executable, "-c", code], env=env, cwd=workspace) for _ in steps
    ]

    assert all(process.wait(timeout=10) == 0 for process in processes)
    state = CloudStateStore(workspace).load()
    assert counter.read_text(encoding="utf-8") == "01234567"
    assert state.next_step == len(steps)
    assert [checkpoint["index"] for checkpoint in state.checkpoints] == list(range(8))


def test_state_lock_rejects_symlink_targets(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    root = workspace / ".ouroboros-cloud"
    root.mkdir(parents=True)
    outside = tmp_path / "outside.lock"
    outside.write_text("keep", encoding="utf-8")
    (root / ".lock").symlink_to(outside)

    with pytest.raises(ValueError, match="lock"):
        CloudDriver(workspace).plan(["true"])
    assert outside.read_text(encoding="utf-8") == "keep"


def test_interrupted_step_is_not_replayed_after_restart(tmp_path: Path, monkeypatch) -> None:
    counter = tmp_path / "counter"
    driver = CloudDriver(tmp_path)
    driver.plan(["the command outcome is uncertain"])

    def interrupted(*_args, **_kwargs):
        counter.write_text("x", encoding="utf-8")
        raise RuntimeError("simulated disconnect")

    monkeypatch.setattr(driver_module, "_run_shell_command", interrupted)
    with pytest.raises(RuntimeError, match="simulated disconnect"):
        driver.next()

    restarted = CloudDriver(tmp_path)
    with pytest.raises(RuntimeError, match="uncertain outcome"):
        restarted.next()
    state = restarted.state
    assert state.active_step == {"index": 0, "command": "the command outcome is uncertain"}
    assert state.checkpoints == []
    assert counter.read_text(encoding="utf-8") == "x"
    assert not restarted.verify()
    assert restarted.state.verification_receipts[-1]["interrupted_steps"] == [0]


@pytest.mark.skipif(os.name == "nt", reason="SIGSTOP is POSIX-only")
def test_process_crash_does_not_replay_an_uncertain_step(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    counter = workspace / "counter"
    child_pid = workspace / "child.pid"
    script = (
        "import os, pathlib, signal; "
        f"pathlib.Path({str(counter)!r}).write_text('x', encoding='utf-8'); "
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()), encoding='ascii'); "
        "os.kill(os.getpid(), signal.SIGSTOP)"
    )
    CloudDriver(workspace).plan([shlex.join([sys.executable, "-c", script])])
    worker_code = (
        f"from ouroboros.cloud.driver import CloudDriver; CloudDriver({str(workspace)!r}).next()"
    )
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "snapshot")
    worker = subprocess.Popen([sys.executable, "-c", worker_code], env=environment, cwd=workspace)
    child = None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if child_pid.exists() and (workspace / ".ouroboros-cloud" / "state.json").exists():
                child = int(child_pid.read_text(encoding="ascii"))
                state = CloudStateStore(workspace).load()
                if state.active_step is not None:
                    break
            if worker.poll() is not None:
                raise AssertionError(f"crash fixture exited early: {worker.returncode}")
            time.sleep(0.01)
        else:
            raise AssertionError("crash fixture did not persist an active step")

        assert counter.read_text(encoding="utf-8") == "x"
        worker.kill()
        worker.wait(timeout=10)
        assert child is not None
        os.kill(child, signal.SIGKILL)

        with pytest.raises(RuntimeError, match="uncertain outcome"):
            CloudDriver(workspace).next()
        assert counter.read_text(encoding="utf-8") == "x"
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_state_save_fsyncs_the_parent_directory(tmp_path: Path, monkeypatch) -> None:
    fsync_modes: list[int] = []
    original_fsync = state_module.os.fsync

    def record_fsync(descriptor: int) -> None:
        fsync_modes.append(os.fstat(descriptor).st_mode)
        original_fsync(descriptor)

    monkeypatch.setattr(state_module.os, "fsync", record_fsync)
    CloudDriver(tmp_path).plan(["true"])

    assert any(stat.S_ISDIR(mode) for mode in fsync_modes)


def test_bundle_import_serializes_against_step_execution(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init()
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    destination_driver = CloudDriver(destination)
    destination_driver.plan(["printf x > result.txt"])
    import_started = threading.Event()
    release_import = threading.Event()
    import_errors: list[Exception] = []
    next_result: list[object] = []
    next_done = threading.Event()
    original_write = bundle_module._write_regular_file

    def blocked_bootstrap_write(path: Path, payload: bytes, *, mode: int) -> None:
        if path.name == "bootstrap.sh":
            import_started.set()
            assert release_import.wait(10)
        original_write(path, payload, mode=mode)

    monkeypatch.setattr(bundle_module, "_write_regular_file", blocked_bootstrap_write)

    def import_run() -> None:
        try:
            import_bundle(bundle, destination)
        except (AssertionError, OSError, RuntimeError, ValueError) as exc:
            import_errors.append(exc)

    def execute() -> None:
        next_result.append(destination_driver.next())
        next_done.set()

    import_thread = threading.Thread(target=import_run)
    import_thread.start()
    assert import_started.wait(10)
    next_thread = threading.Thread(target=execute)
    next_thread.start()
    assert not next_done.wait(0.25)
    release_import.set()
    import_thread.join(10)
    next_thread.join(10)

    assert not import_errors
    assert next_done.is_set()
    assert next_result == [None]
    assert not (destination / "result.txt").exists()


def test_state_parser_rejects_malformed_version_plan_and_active_step(tmp_path: Path) -> None:
    root = tmp_path / ".ouroboros-cloud"
    root.mkdir()
    state_path = root / "state.json"
    invalid_states = [
        {"version": True, "plan": [], "next_step": 0},
        {"version": 1.5, "plan": [], "next_step": 0},
        {"version": 1, "plan": [""], "next_step": 0},
        {
            "version": 1,
            "plan": ["true"],
            "next_step": 0,
            "active_step": {"index": 1, "command": "true"},
        },
    ]
    for value in invalid_states:
        state_path.write_text(json.dumps(value), encoding="utf-8")
        with pytest.raises(ValueError):
            CloudStateStore(tmp_path).load()
