"""Round 8 regressions for bounded execution, archive limits, and snapshot parity."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import signal
import sys
import tarfile
import time

import pytest

import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.driver import CloudDriver


@pytest.mark.skipif(os.name == "nt", reason="detached POSIX sessions are used by this regression")
def test_timeout_returns_while_detached_descendant_holds_pipes(tmp_path: Path) -> None:
    child_pid_path = tmp_path / "detached.pid"
    child_code = (
        "import pathlib, subprocess, sys, time; "
        f"pid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], "
        "start_new_session=True).pid; "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(pid)); "
        "time.sleep(1)"
    )
    command = shlex.join([sys.executable, "-c", child_code])
    driver = CloudDriver(tmp_path, step_timeout_seconds=0.08)
    driver.plan([command])

    try:
        started = time.perf_counter()
        result = driver.next()
        elapsed = time.perf_counter() - started

        assert result is not None
        assert result.returncode == 124
        assert elapsed < 1.5
        assert "timed out" in result.stderr
    finally:
        if child_pid_path.exists():
            try:
                os.kill(int(child_pid_path.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass


def test_bundle_rejects_excess_members_before_extracting_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StreamingArchive:
        def __enter__(self) -> StreamingArchive:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def next(self) -> tarfile.TarInfo | None:
            if not hasattr(self, "count"):
                self.count = 0
            if self.count == 5:
                return None
            member = tarfile.TarInfo(f"unexpected-{self.count}")
            self.count += 1
            return member

        def extractfile(self, _member: tarfile.TarInfo) -> None:
            raise AssertionError("member payload must not be extracted")

    monkeypatch.setattr(bundle_module.tarfile, "open", lambda *_args, **_kwargs: StreamingArchive())

    with pytest.raises(ValueError, match="too many members"):
        bundle_module._read_and_validate_bundle(Path("ignored.tar.gz"))


@pytest.mark.parametrize(
    "filename",
    ["bootstrap.py", "bundle.py", "driver.py", "environment.py", "process.py", "state.py"],
)
def test_cloud_snapshot_copies_are_kept_in_lockstep(filename: str) -> None:
    packaged = Path(__file__).parents[1] / "snapshot" / "cloud-v1" / filename
    importable = Path(__file__).parents[1] / "snapshot" / "ouroboros" / "cloud" / filename

    assert packaged.read_bytes() == importable.read_bytes()
