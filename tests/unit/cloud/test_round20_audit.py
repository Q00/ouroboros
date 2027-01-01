"""Round 20 regressions for portable cloud runtime boundary conditions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import export_bundle, import_bundle
from ouroboros.cloud.driver import CloudDriver
from ouroboros.cloud.limits import MAX_COMMAND_BYTES


def test_invalid_bundle_does_not_create_a_new_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    export_bundle(source, tmp_path / "valid.tar.gz")
    invalid = tmp_path / "invalid.tar.gz"
    invalid.write_bytes(b"not a gzip archive")
    destination = tmp_path / "new-destination"

    with pytest.raises(ValueError, match="cannot read cloud bundle"):
        import_bundle(invalid, destination)

    assert not destination.exists()


def test_checkpoint_command_obeys_plan_command_ceiling_on_load(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    payload = driver.state.to_dict()
    payload["next_step"] = 1
    payload["checkpoints"] = [
        {
            "index": 0,
            "command": "x" * (MAX_COMMAND_BYTES + 1),
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "next_step": 1,
        }
    ]
    driver.store.path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="cloud checkpoint command"):
        driver.store.load()


def test_next_rejects_checkpoint_cursor_mismatch_before_side_effect(
    tmp_path: Path,
) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["printf x >> repeated.txt"])
    state = driver.state
    state.checkpoints = [
        {
            "index": 0,
            "command": state.plan[0],
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "next_step": 1,
        }
    ]
    state.next_step = 0
    driver.store.save(state)

    with pytest.raises(ValueError, match="invalid completed checkpoints"):
        driver.next()

    assert not (tmp_path / "repeated.txt").exists()


def test_import_rejects_option_injected_git_base_revision(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    payload = driver.init().to_dict()
    payload["git_base_revision"] = "--output=/tmp/escaped.patch"

    with pytest.raises(ValueError, match="full object ID"):
        type(driver.state).from_dict(payload)


def test_unicode_evidence_uses_utf8_state_size_math(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("observation", "한" * 20_000, step=0)

    restored = driver.store.load()
    assert restored.evidence[0]["value"] == "한" * 20_000
    assert len(driver.store.path.read_bytes()) < 100_000


@pytest.mark.parametrize(
    "path",
    [
        b"..\\outside.txt",
        b"C:\\outside.txt",
        b"\\\\server\\share",
        b".ouroboros-cloud\\state.json",
        b"CON",
        b"foo:bar",
    ],
)
def test_patch_paths_reject_windows_escape_forms(path: bytes) -> None:
    with pytest.raises(ValueError, match="unsafe path"):
        bundle_module._validate_patch_payload(b"diff --git a/" + path + b" b/" + path + b"\n")


def test_windows_worker_evidence_runs_after_cancellation_and_fails_closed() -> None:
    workflow = (Path(__file__).resolve().parents[3] / ".github/workflows/test.yml").read_text(
        encoding="utf-8"
    )

    worker_step = workflow.split(
        "      - name: Run targeted Windows detached worker regressions", 1
    )[1]
    worker_step, report_step = worker_step.split(
        "      - name: Report detached worker verification scope", 1
    )

    assert "if: ${{ always() }}" in worker_step
    assert "!cancelled()" not in worker_step
    assert "OOO_WORKER_TEST_OUTCOME: ${{ steps.detached-worker-tests.outcome }}" in report_step
    assert 'os.environ["OOO_WORKER_TEST_OUTCOME"] != "success"' in report_step
    assert "NOT VERIFIED: no JUnit report was produced." in report_step
