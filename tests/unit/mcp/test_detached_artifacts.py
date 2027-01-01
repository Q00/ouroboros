"""Synthetic defensive checks for held detached-artifact directory authority."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ouroboros.mcp import _detached_artifacts as artifacts
from ouroboros.mcp import detached_jobs, detached_worker


def _fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    return home, outside


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory-replacement fixture")
def test_private_directory_creation_refuses_replaced_state_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, outside = _fixture(tmp_path, monkeypatch)
    original = artifacts._mkdir

    def replaced_root(name, *args, **kwargs):
        if name == ".ouroboros":
            (home / ".ouroboros").symlink_to(outside, target_is_directory=True)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(artifacts, "_mkdir", replaced_root)
    with pytest.raises(RuntimeError, match="safe private directory"):
        detached_jobs.detached_jobs_dir()
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory-replacement fixture")
@pytest.mark.parametrize("operation", ["create", "replace", "read", "load", "cleanup"])
def test_replaced_artifact_parent_cannot_redirect_private_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    _home, outside = _fixture(tmp_path, monkeypatch)
    state = detached_jobs.detached_jobs_dir()
    request = state / "job.json"
    status = detached_jobs.status_path_for(request)
    request.write_text('{"original":"request"}')
    status.write_text('{"original":"status"}')
    for path in (request, status):
        (outside / path.name).write_text('{"unrelated":"preserve"}')
    original = artifacts._validate
    saved = state.with_name("held-original")
    swapped = False

    def replace_parent(chain):
        nonlocal swapped
        if not swapped:
            swapped = True
            state.rename(saved)
            state.symlink_to(outside, target_is_directory=True)
        original(chain)

    monkeypatch.setattr(artifacts, "_validate", replace_parent)
    descriptors = Path("/proc/self/fd")
    before = len(list(descriptors.iterdir())) if descriptors.is_dir() else None
    if operation == "read":
        assert detached_jobs.read_status(status) is None
    elif operation == "cleanup":
        detached_jobs.cleanup_worker_artifacts(request)
    elif operation == "load":
        with pytest.raises(ValueError, match="Unable to open"):
            detached_worker._load_request(request)
    else:
        with pytest.raises(OSError):
            detached_jobs.write_private_json(
                state / "new.json" if operation == "create" else status,
                {"private": "new"},
                exclusive=operation == "create",
            )
    assert swapped
    assert sorted(path.name for path in outside.iterdir()) == [request.name, status.name]
    assert all(
        json.loads(path.read_text()) == {"unrelated": "preserve"} for path in outside.iterdir()
    )
    assert json.loads((saved / request.name).read_text()) == {"original": "request"}
    assert json.loads((saved / status.name).read_text()) == {"original": "status"}
    if before is not None:
        assert len(list(descriptors.iterdir())) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory-replacement fixture")
@pytest.mark.parametrize("exclusive", [False, True])
def test_directory_replacement_during_write_never_follows_new_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exclusive: bool
) -> None:
    _home, outside = _fixture(tmp_path, monkeypatch)
    state = detached_jobs.detached_jobs_dir()
    path = state / "artifact.json"
    (outside / path.name).write_text("unrelated")
    saved = state.with_name("held-original")
    original = detached_jobs._write_all

    def replace_while_writing(fd, data):
        state.rename(saved)
        state.symlink_to(outside, target_is_directory=True)
        original(fd, data)

    monkeypatch.setattr(detached_jobs, "_write_all", replace_while_writing)
    with pytest.raises(OSError, match="directory changed"):
        detached_jobs.write_private_json(path, {"private": "new"}, exclusive=exclusive)
    assert (outside / path.name).read_text() == "unrelated"
    assert list(saved.iterdir()) == []


def test_unavailable_directory_capability_has_no_path_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "artifact.json"
    path.write_text('{"unrelated":"preserve"}')
    monkeypatch.setattr(artifacts, "nofollow_directory_capabilities_available", lambda: False)
    if os.name == "nt":
        pytest.skip("Windows uses held native directory leases")
    with pytest.raises(OSError, match="unavailable"):
        detached_jobs.write_private_json(path, {"private": "new"}, exclusive=False)
    assert detached_jobs.read_status(path) is None
    detached_jobs.cleanup_worker_artifacts(path)
    assert json.loads(path.read_text()) == {"unrelated": "preserve"}


def test_windows_lease_failure_has_no_path_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "artifact.json"
    path.write_text('{"unrelated":"preserve"}')
    monkeypatch.setattr(artifacts, "os", SimpleNamespace(name="nt", path=os.path))

    def unavailable(_path):
        raise OSError("native directory lease unavailable")

    monkeypatch.setattr(artifacts, "_windows_directory_lease", unavailable)
    with pytest.raises(OSError, match="lease unavailable"):
        detached_jobs.write_private_json(path, {"private": "new"}, exclusive=False)
    assert detached_jobs.read_status(path) is None
    detached_jobs.cleanup_worker_artifacts(path)
    assert json.loads(path.read_text()) == {"unrelated": "preserve"}


@pytest.mark.skipif(os.name != "nt", reason="native Windows non-reparse file handles")
def test_native_windows_private_artifact_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "artifact.json"
    detached_jobs.write_private_json(path, {"state": "pending"}, exclusive=True)
    assert detached_jobs.read_status(path) == {"state": "pending"}
    detached_jobs.write_private_json(path, {"state": "rejected"}, exclusive=False)
    assert detached_jobs.read_private_json(path, consume=True) == {"state": "rejected"}
    assert not path.exists()


def test_request_validation_precedes_consumption(tmp_path: Path) -> None:
    path = tmp_path / "request.json"
    path.write_text('{"job_id":"incomplete"}')
    with pytest.raises(ValueError):
        detached_worker._load_request(path)
    assert json.loads(path.read_text()) == {"job_id": "incomplete"}


@pytest.mark.parametrize("error_number", [errno.EPERM, errno.EACCES])
def test_native_lease_refusal_mapping_preserves_permission_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int
) -> None:
    _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(artifacts, "os", SimpleNamespace(name="nt", path=os.path))
    failure = PermissionError(error_number, "synthetic native lease error")

    @contextmanager
    def refused(_path):
        raise failure
        yield

    monkeypatch.setattr(artifacts, "_windows_directory_lease", refused)
    if error_number == errno.EPERM:
        with pytest.raises(RuntimeError, match="safe private directory") as caught:
            detached_jobs.detached_jobs_dir()
        assert isinstance(caught.value.__cause__, artifacts._DirectoryLeaseRefusal)
        assert caught.value.__cause__.__cause__ is failure
    else:
        with pytest.raises(PermissionError) as caught:
            detached_jobs.detached_jobs_dir()
        assert caught.value is failure


def test_directory_creation_eperm_is_not_a_native_lease_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(artifacts, "os", SimpleNamespace(name="nt", path=os.path))

    @contextmanager
    def permitted(_path):
        yield

    failure = PermissionError(errno.EPERM, "directory creation denied")

    def denied(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(artifacts, "_windows_directory_lease", permitted)
    monkeypatch.setattr(Path, "mkdir", denied)
    with pytest.raises(PermissionError) as caught:
        detached_jobs.detached_jobs_dir()
    assert caught.value is failure
