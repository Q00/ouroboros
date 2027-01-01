"""Cloud import must validate its final checkpoint without losing the previous one."""

from pathlib import Path

import pytest

from ouroboros.cloud.bundle import _json_bytes, export_bundle, import_bundle
from ouroboros.cloud.limits import MAX_COMMAND_BYTES, MAX_STATE_BYTES
from ouroboros.cloud.state import CloudState, CloudStateStore


def _approved_bundle(tmp_path: Path, size: int) -> Path:
    # Fill the plan with valid commands, allowing for the serialized JSON overhead.
    state = CloudState(plan=["x" * MAX_COMMAND_BYTES] * (MAX_STATE_BYTES // MAX_COMMAND_BYTES))
    excess = len(_json_bytes(state.to_dict())) - size
    state.plan[-1] = state.plan[-1][excess:]
    payload = _json_bytes(state.to_dict())
    assert state.execution_approved and len(payload) == size
    source = CloudStateStore(tmp_path / "source")
    source.root.mkdir(parents=True)
    source.path.write_bytes(payload)
    return export_bundle(source.workspace, tmp_path / "approved.tar.gz")


def test_approval_reset_can_fill_the_last_available_byte(tmp_path: Path) -> None:
    bundle = _approved_bundle(tmp_path, MAX_STATE_BYTES - 1)
    destination = CloudStateStore(tmp_path / "destination")

    import_bundle(bundle, destination.workspace)

    assert destination.path.stat().st_size == MAX_STATE_BYTES
    assert not destination.load().execution_approved


@pytest.mark.parametrize("existing", [False, True])
def test_approval_reset_cannot_overflow_the_destination(tmp_path: Path, existing: bool) -> None:
    bundle = _approved_bundle(tmp_path, MAX_STATE_BYTES)
    destination = CloudStateStore(tmp_path / "destination")
    bootstrap = destination.workspace / "bootstrap.sh"
    if existing:
        destination.save(CloudState(seed="previous"))
        bootstrap.write_bytes(b"previous bootstrap")
        before = destination.path.read_bytes()

    # Resetting true to false makes the imported checkpoint one byte too large.
    with pytest.raises(ValueError, match="resource ceiling"):
        import_bundle(bundle, destination.workspace)

    if existing:
        assert destination.path.read_bytes() == before
        assert bootstrap.read_bytes() == b"previous bootstrap"
    else:
        assert not destination.workspace.exists()


def test_final_validation_failure_restores_both_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = export_bundle(tmp_path / "source", tmp_path / "bundle.tar.gz")
    destination = CloudStateStore(tmp_path / "destination")
    destination.save(CloudState(seed="previous"))
    before = destination.path.read_bytes()
    bootstrap = destination.workspace / "bootstrap.sh"
    bootstrap.write_bytes(b"previous bootstrap")

    def reject_replacement(store: CloudStateStore) -> CloudState:
        assert store.path == destination.path
        assert store.path.read_bytes() != before
        assert bootstrap.read_bytes() != b"previous bootstrap"
        raise ValueError("injected final validation failure")

    monkeypatch.setattr(CloudStateStore, "load", reject_replacement)
    with pytest.raises(ValueError, match="injected final validation failure"):
        import_bundle(bundle, destination.workspace)

    assert destination.path.read_bytes() == before
    assert bootstrap.read_bytes() == b"previous bootstrap"
