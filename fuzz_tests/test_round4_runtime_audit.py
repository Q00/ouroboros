from __future__ import annotations

import os
from pathlib import Path
import stat

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import export_bundle, import_bundle
from ouroboros.cloud.driver import CloudDriver
from ouroboros.cloud.state import CloudStateStore
from ouroboros.runtime.child_env import build_child_env
from ouroboros.runtime.controls import RuntimeControls, load_runtime_controls


def test_bundle_import_fsyncs_payload_and_directory_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init()
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    fsync_modes: list[int] = []
    original_fsync = bundle_module.os.fsync

    def record_fsync(descriptor: int) -> None:
        fsync_modes.append(os.fstat(descriptor).st_mode)
        original_fsync(descriptor)

    monkeypatch.setattr(bundle_module.os, "fsync", record_fsync)
    import_bundle(bundle, destination)

    assert any(not stat.S_ISDIR(mode) for mode in fsync_modes)
    assert any(stat.S_ISDIR(mode) for mode in fsync_modes)


def test_negative_recursion_depth_cannot_reset_the_guard() -> None:
    child = build_child_env(
        base_env={"_OUROBOROS_DEPTH": "-100"},
        max_depth=5,
        depth_error_factory=RuntimeError,
    )

    assert child["_OUROBOROS_DEPTH"] == "1"


def test_runtime_controls_reject_boolean_seconds(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be an integer"):
        RuntimeControls(session_wall_clock_seconds=True)  # type: ignore[arg-type]

    config = tmp_path / "controls.yaml"
    config.write_text("runtime_controls:\n  session_wall_clock_seconds: true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be an integer"):
        load_runtime_controls(config)


def test_record_evidence_rejects_non_string_names(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    with pytest.raises(ValueError, match="name must not be empty"):
        driver.record_evidence(None, "observed")  # type: ignore[arg-type]


def test_state_parser_rejects_non_string_seed(tmp_path: Path) -> None:
    root = tmp_path / ".ouroboros-cloud"
    root.mkdir()
    (root / "state.json").write_text('{"version": 1, "seed": {}}', encoding="utf-8")

    with pytest.raises(ValueError, match="seed must be a string"):
        CloudStateStore(tmp_path).load()
