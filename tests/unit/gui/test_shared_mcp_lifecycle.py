"""Shutdown of the console's Shared MCP launcher and listener."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ouroboros.gui import daemon


def test_stop_releases_wrapped_listener_before_restart(monkeypatch) -> None:
    # A wrapper like uvx runs the listener in a child. Give the fixture a
    # finite lifetime even if the supervisor fails to stop it.
    listener = (
        "import socket, sys, time; "
        "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); "
        "s.listen(); time.sleep(30)"
    )
    wrapper = "import subprocess, sys; subprocess.run([sys.executable, '-c', *sys.argv[1:]])"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    daemon.save_settings(mcp_port=port)
    monkeypatch.setattr(
        daemon, "server_command", lambda p: [sys.executable, "-c", wrapper, listener, str(p)]
    )
    manager = daemon.SharedMcp()
    manager.stop()
    for _ in range(2):
        try:
            manager.start()
            deadline = time.monotonic() + 10
            while not daemon.port_open(port) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert manager.status()["listening"], manager.error
            proc = manager._proc
            assert proc is not None
        finally:
            manager.stop()
        assert proc.poll() is not None
        assert not daemon.port_open(port)
        assert not manager.status()["running"]


@pytest.mark.parametrize("failure", ["assign", "resume", None])
def test_windows_job_owns_launcher_before_resume(monkeypatch, failure) -> None:
    manager = daemon.SharedMcp()
    proc = Mock(pid=123)
    order = []
    job = daemon.windows_job.WindowsJob(1, lambda _: order.append("close"))

    def assign(pid):
        assert pid == proc.pid
        order.append("assign")
        if failure == "assign":
            raise OSError("assign")
        return job

    def resume(pid):
        assert pid == proc.pid
        order.append("resume")
        if failure == "resume":
            raise OSError("resume")

    spawn = Mock(return_value=proc)
    monkeypatch.setattr(daemon, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(daemon.subprocess, "Popen", spawn)
    monkeypatch.setattr(daemon.windows_job, "create_windows_job", assign)
    monkeypatch.setattr(daemon.windows_job, "resume_windows_process", resume)
    if failure:
        with pytest.raises(OSError, match=failure):
            daemon._launch_server(["uvx"])
        proc.wait.assert_called_once()
        assert proc.kill.called == (failure == "assign")
        assert order == (["assign"] if failure == "assign" else ["assign", "resume", "close"])
    else:
        manager._proc, manager._job = daemon._launch_server(["uvx"])
        proc.poll.return_value = 0  # The wrapper exited but its child is still alive.
        manager.stop()
        manager.stop()
        assert order == ["assign", "resume", "close"]
        proc.kill.assert_not_called()
    assert spawn.call_args.kwargs["creationflags"] & 0x00000004  # CREATE_SUSPENDED


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_posix_stop_escalates_after_timeout(monkeypatch) -> None:
    manager = daemon.SharedMcp()
    proc = Mock(pid=123)
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired("server", 1), 0]
    manager._proc = proc
    signals = []
    monkeypatch.setattr(daemon, "_signal_group", lambda child, sig: signals.append((child, sig)))
    manager.stop(timeout=1)
    assert signals == [(proc, signal.SIGTERM), (proc, signal.SIGKILL)]
