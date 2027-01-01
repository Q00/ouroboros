"""Registration must lock the catalog across the entire read-modify-write."""

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ouroboros.cli.commands import plugin
from ouroboros.cli.commands.plugin import CatalogRegistry
from ouroboros.core.file_lock import file_lock


def test_catalog_lock_spans_read_and_replace(tmp_path: Path) -> None:
    state = tmp_path / "custom.json"

    def check_contention() -> None:
        # A second handle must not be able to take the lock at either boundary.
        with pytest.raises(BlockingIOError), file_lock(state, blocking=False):
            pass

    class CheckedRegistry(CatalogRegistry):
        def _load(self) -> dict:
            check_contention()
            return super()._load()

        def _save(self, payload: dict) -> None:
            check_contention()
            super()._save(payload)

    CheckedRegistry(state_path=state).register(
        source_type="local_path", source_identity=str(tmp_path), plugin_name="alpha"
    )
    with file_lock(state, blocking=False):
        assert state.is_file()
    assert CatalogRegistry(state_path=state).find_sources_for("alpha")


def test_catalog_lock_failure_does_not_allow_an_unlocked_write(tmp_path: Path) -> None:
    state = tmp_path / "custom.json"
    state.write_bytes(b'{"catalogs": []}')
    (tmp_path / "custom.json.lock").mkdir()

    with pytest.raises(OSError):
        CatalogRegistry(state_path=state).register(
            source_type="local_path", source_identity=str(tmp_path), plugin_name="alpha"
        )

    assert state.read_bytes() == b'{"catalogs": []}'


def test_windows_retries_only_lock_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the Windows branch on POSIX without changing the process-wide os.name.
    monkeypatch.setattr(plugin, "os", SimpleNamespace(name="nt"))
    state = tmp_path / "custom.json"
    registry = CatalogRegistry(state_path=state)
    denied = PermissionError(errno.EACCES, "another creator locked byte zero")
    with patch(
        "ouroboros.core.file_lock.file_lock", side_effect=[denied, file_lock(state)]
    ) as lock:
        with registry._file_lock():
            with pytest.raises(BlockingIOError), file_lock(state, blocking=False):
                pass
        assert lock.call_count == 2

    with patch("ouroboros.core.file_lock.file_lock", wraps=file_lock) as lock:
        with pytest.raises(PermissionError, match="save"), registry._file_lock():
            raise PermissionError(errno.EACCES, "save failed")
        assert lock.call_count == 1


@pytest.mark.parametrize(("code", "attempts"), [(errno.EACCES, 2), (errno.EPERM, 1)])
def test_windows_persistent_denial_never_enters_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, attempts: int
) -> None:
    monkeypatch.setattr(plugin, "os", SimpleNamespace(name="nt"))
    registry = CatalogRegistry(state_path=tmp_path / "custom.json")
    with patch(
        "ouroboros.core.file_lock.file_lock", side_effect=PermissionError(code, "denied")
    ) as lock:
        with pytest.raises(PermissionError, match="denied"), registry._file_lock():
            pytest.fail("entered the catalog without a lock")
        assert lock.call_count == attempts
