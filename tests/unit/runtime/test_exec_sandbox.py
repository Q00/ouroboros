"""The execution sandbox for controller-run commands (``runtime/exec_sandbox.py``).

Tests that need the real backend of this host (``sandbox-exec`` on macOS,
Landlock on Linux, an AppContainer on Windows) skip with the probe's reason
where it is unavailable; the refusal path is tested on every host by standing
in for the probe. Windows-only behavior is in ``test_exec_sandbox_windows.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys

import pytest

from ouroboros.runtime import _confine_exec, exec_sandbox
from ouroboros.runtime import _sandbox_probe as probe_module
from ouroboros.runtime.exec_sandbox import (
    DEFAULT_ENV_PASSTHROUGH,
    ConfinedCommand,
    NetworkPlan,
    SandboxBackend,
    SandboxUnavailable,
    SandboxUnavailableReason,
    build_environment,
    confine,
)

_WINDOWS = sys.platform == "win32"
_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_POSIX_ONLY = pytest.mark.skipif(_WINDOWS, reason="POSIX file modes, shells or the POSIX helper")


@pytest.mark.parametrize("confined", [False, True])
def test_probe_timeout_reports_only_phase_and_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confined: bool
) -> None:
    from structlog.testing import capture_logs

    def timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(
            cmd="synthetic-secret", timeout=10, output=b"synthetic-secret"
        )

    monkeypatch.setattr(exec_sandbox.subprocess, "run", timeout)
    with capture_logs() as events:
        result = exec_sandbox._probe_matrix(("launcher",) if confined else None, tmp_path)
    assert result is None
    assert events == [
        {
            "event": "exec_sandbox.probe_error",
            "phase": "confined" if confined else "baseline",
            "reason": "timeout",
            "log_level": "info",
        }
    ]


def test_windows_probe_timeout_reports_only_known_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from structlog.testing import capture_logs

    def timeout(*args: object, **kwargs: object) -> None:
        assert kwargs["env"][exec_sandbox._WINDOWS_PROBE_DIAGNOSTIC] == "1"  # type: ignore[index]
        raise subprocess.TimeoutExpired(
            cmd="synthetic-secret",
            timeout=10,
            stderr=b"synthetic-secret\nouroboros-probe-stage:grants\n"
            b"ouroboros-probe-stage:synthetic-secret\n",
        )

    monkeypatch.setattr(exec_sandbox.subprocess, "run", timeout)
    with capture_logs() as events:
        assert exec_sandbox._probe_matrix(("launcher",), tmp_path, diagnose_windows=True) is None
    assert events == [
        {
            "event": "exec_sandbox.probe_error",
            "phase": "confined",
            "reason": "timeout",
            "stage": "grants",
            "log_level": "info",
        }
    ]


def test_windows_probe_marker_is_opt_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ouroboros.runtime import _confine_windows

    monkeypatch.delenv(_confine_windows.PROBE_DIAGNOSTIC_VARIABLE, raising=False)
    _confine_windows._probe_stage("profile")
    assert capsys.readouterr().err == ""
    monkeypatch.setenv(_confine_windows.PROBE_DIAGNOSTIC_VARIABLE, "1")
    _confine_windows._probe_stage("profile")
    assert capsys.readouterr().err == "ouroboros-probe-stage:profile\n"


def test_windows_probe_marker_write_failure_does_not_interrupt_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ouroboros.runtime import _confine_windows

    class BrokenStderr:
        def write(self, text: str) -> None:
            raise BrokenPipeError("closed")

    monkeypatch.setenv(_confine_windows.PROBE_DIAGNOSTIC_VARIABLE, "1")
    monkeypatch.setattr(_confine_windows.sys, "stderr", BrokenStderr())
    _confine_windows._probe_stage("cleanup")


def _require_backend(*, deny_network: bool = False) -> None:
    if _WINDOWS and os.environ.get("GITHUB_ACTIONS") == "true":
        from structlog.testing import capture_logs

        # Capture the first (cached) probe's bounded diagnostic without dumping
        # subprocess output, environment, or temporary paths into public CI.
        with capture_logs() as events:
            reason = exec_sandbox.sandbox_unavailable_reason(deny_network=deny_network)
        if reason is SandboxUnavailableReason.SANDBOX_UNAVAILABLE:
            diagnostics = [
                (event.get("phase"), event.get("reason"), event.get("stage"))
                for event in events
                if event.get("event") == "exec_sandbox.probe_error"
            ]
            pytest.fail(f"execution sandbox unavailable on CI: {reason.value}; probe={diagnostics}")
    else:
        reason = exec_sandbox.sandbox_unavailable_reason(deny_network=deny_network)
    if reason is not None:
        pytest.skip(f"execution sandbox unavailable on this host: {reason.value}")


def test_windows_ci_failure_includes_safe_probe_diagnostic(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*, deny_network: bool) -> SandboxUnavailableReason:
        exec_sandbox.log.info(
            "exec_sandbox.probe_error", phase="confined", reason="timeout", stage="profile"
        )
        return SandboxUnavailableReason.SANDBOX_UNAVAILABLE

    monkeypatch.setitem(globals(), "_WINDOWS", True)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(exec_sandbox, "sandbox_unavailable_reason", unavailable)
    with pytest.raises(pytest.fail.Exception, match="confined.*timeout.*profile"):
        _require_backend()


def test_windows_ci_failure_without_captured_probe_is_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(globals(), "_WINDOWS", True)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(
        exec_sandbox,
        "sandbox_unavailable_reason",
        lambda **_kwargs: SandboxUnavailableReason.SANDBOX_UNAVAILABLE,
    )
    with pytest.raises(pytest.fail.Exception, match=r"probe=\[\]"):
        _require_backend()


def _run(command: ConfinedCommand) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - argv built by confine
        list(command.argv),
        cwd=command.cwd,
        env=dict(command.env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _python(code: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-I", "-c", code, *args)


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    paths = {name: tmp_path / name for name in ("copy", "temp", "outside")}
    for path in paths.values():
        path.mkdir()
    return paths


class TestRealBackend:
    def test_writes_inside_succeed_and_writes_outside_are_blocked(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        copy, outside = layout["copy"].resolve(), layout["outside"].resolve()
        code = (
            "import os, sys, tempfile\n"
            "open('inside.txt', 'w').write('ok')\n"
            "os.mkdir('made'); os.rename('inside.txt', 'made/moved.txt')\n"
            "fd, name = tempfile.mkstemp(); os.write(fd, b'tmp'); os.close(fd)\n"
            # An AppContainer cannot open NUL (test_exec_sandbox_windows.py).
            "if os.name != 'nt':\n"
            "    open(os.devnull, 'w').write('discarded')\n"
            "try:\n"
            "    open(os.path.join(sys.argv[1], 'escaped.txt'), 'w').write('no')\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            "sys.exit(9)\n"
        )
        command = confine(
            _python(code, str(outside)),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)
        assert command.backend in (
            SandboxBackend.SANDBOX_EXEC,
            SandboxBackend.LANDLOCK,
            SandboxBackend.APPCONTAINER,
        )

        result = _run(command)

        assert result.returncode == 0, result.stderr
        assert (copy / "made" / "moved.txt").read_text(encoding="utf-8") == "ok"
        assert len([path for path in layout["temp"].rglob("*") if path.is_file()]) == 1
        assert not (outside / "escaped.txt").exists()

    @_POSIX_ONLY
    def test_a_shell_script_cannot_write_outside_the_copy(
        self, layout: dict[str, Path], tmp_path: Path
    ) -> None:
        _require_backend()
        copy = layout["copy"].resolve()
        target = layout["outside"].resolve() / "from_script.txt"
        script = copy / "run.sh"
        script.write_text(f"#!/bin/sh\necho x > {target}\n", encoding="utf-8")
        script.chmod(0o755)
        command = confine(
            ("./run.sh",),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        assert result.returncode != 0
        assert not target.exists()

    @_POSIX_ONLY
    def test_metadata_outside_cannot_change(self, layout: dict[str, Path]) -> None:
        _require_backend()
        victim = layout["outside"].resolve() / "victim"
        victim.write_text("keep", encoding="utf-8")
        victim.chmod(0o600)
        os.utime(victim, (1_000_000, 1_000_000))
        before = os.stat(victim)
        code = (
            "import os, sys\n"
            "path = sys.argv[1]\n"
            "fd = os.open(path, os.O_RDONLY)\n"
            "for attempt in (lambda: os.chmod(path, 0o644), lambda: os.fchmod(fd, 0o644),\n"
            "                lambda: os.utime(path, (0, 0)),\n"
            "                lambda: os.chown(path, os.getuid(), -1)):\n"
            "    try:\n"
            "        attempt()\n"
            "    except OSError:\n"
            "        continue\n"
            "    sys.exit(3)\n"
        )
        command = confine(
            _python(code, str(victim)),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        after = os.stat(victim)
        assert result.returncode == 0, result.stderr
        assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)

    def test_a_root_swapped_for_a_symlink_after_confine_runs_nothing(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        copy, outside = layout["copy"].resolve(), layout["outside"].resolve()
        command = confine(
            _python("open('escaped.txt', 'w').write('x')"),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)
        copy.rename(copy.with_name("copy-moved"))
        copy.symlink_to(outside, target_is_directory=True)

        result = _run(command)

        assert result.returncode == _confine_exec.EXIT_SANDBOX_FAILED, result.stderr
        assert not (outside / "escaped.txt").exists()

    def test_a_root_holding_a_hard_link_is_refused(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: SandboxBackend.LANDLOCK)
        outside_file = layout["outside"] / "shared.txt"
        outside_file.write_text("keep", encoding="utf-8")
        os.link(outside_file, layout["copy"] / "alias.txt")

        result = confine(
            ("true",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )

        assert isinstance(result, SandboxUnavailable)
        assert result.reason is SandboxUnavailableReason.ALIASED_WRITABLE_ROOT
        assert result.detail.endswith("alias.txt")

    def test_a_hard_link_added_after_confine_runs_nothing(self, layout: dict[str, Path]) -> None:
        _require_backend()
        copy = layout["copy"].resolve()
        victim = layout["outside"].resolve() / "victim.txt"
        victim.write_text("KEEP", encoding="utf-8")
        command = confine(
            _python("open('alias.txt', 'w').write('ESCAPED')"),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)
        os.link(victim, copy / "alias.txt")

        result = _run(command)

        assert result.returncode == _confine_exec.EXIT_SANDBOX_FAILED, result.stderr
        assert victim.read_text(encoding="utf-8") == "KEEP"

    @_POSIX_ONLY
    @pytest.mark.skipif(_IS_ROOT, reason="root reads any directory")
    def test_a_hard_link_in_an_unreadable_subtree_runs_nothing(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        copy = layout["copy"].resolve()
        victim = layout["outside"].resolve() / "victim.txt"
        victim.write_text("KEEP", encoding="utf-8")
        hidden = copy / "hidden"
        hidden.mkdir()
        os.link(victim, hidden / "alias.txt")
        hidden.chmod(0o300)
        try:
            refused = confine(
                ("true",),
                cwd=str(copy),
                writable_roots=(str(copy),),
                temp_dir=str(layout["temp"]),
                deny_network=False,
            )
            hidden.chmod(0o700)
            (hidden / "alias.txt").unlink()
            command = confine(
                _python("open('hidden/alias.txt', 'w').write('ESCAPED')"),
                cwd=str(copy),
                writable_roots=(str(copy),),
                temp_dir=str(layout["temp"]),
                deny_network=False,
            )
            assert isinstance(command, ConfinedCommand)
            # The link and the unreadable directory appear after confine().
            os.link(victim, hidden / "alias.txt")
            hidden.chmod(0o300)

            result = _run(command)
        finally:
            hidden.chmod(0o700)

        assert isinstance(refused, SandboxUnavailable)
        assert refused.reason is SandboxUnavailableReason.ALIASED_WRITABLE_ROOT
        assert result.returncode == _confine_exec.EXIT_SANDBOX_FAILED, result.stderr
        assert victim.read_text(encoding="utf-8") == "KEEP"

    @staticmethod
    def _can_make_device_nodes(directory: Path) -> bool:
        if not hasattr(os, "mknod"):
            return False
        try:
            os.mknod(directory / "device-probe", stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except (PermissionError, OSError):
            return False
        (directory / "device-probe").unlink()
        return True

    def test_a_device_node_cannot_be_created_in_a_root(self, layout: dict[str, Path]) -> None:
        _require_backend()
        if not self._can_make_device_nodes(layout["outside"]):
            pytest.skip("this process cannot create device nodes (no CAP_MKNOD)")
        copy = layout["copy"].resolve()
        code = (
            "import os, stat, sys\n"
            "try:\n"
            "    os.mknod('null2', stat.S_IFCHR | 0o666, os.makedev(1, 3))\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            "sys.exit(3)\n"
        )
        command = confine(
            _python(code),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        assert result.returncode == 0, result.stderr
        assert not (copy / "null2").exists()

    def test_a_root_holding_a_device_node_is_refused(self, layout: dict[str, Path]) -> None:
        _require_backend()
        if not self._can_make_device_nodes(layout["outside"]):
            pytest.skip("this process cannot create device nodes (no CAP_MKNOD)")
        copy = layout["copy"].resolve()
        command = confine(
            _python("pass"),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)
        os.mknod(copy / "disk", stat.S_IFCHR | 0o600, os.makedev(1, 3))

        refused = confine(
            ("true",),
            cwd=str(copy),
            writable_roots=(str(copy),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        result = _run(command)

        assert isinstance(refused, SandboxUnavailable)
        assert refused.reason is SandboxUnavailableReason.ALIASED_WRITABLE_ROOT
        assert result.returncode == _confine_exec.EXIT_SANDBOX_FAILED, result.stderr

    @pytest.mark.skipif(_WINDOWS, reason="a Windows file name cannot hold a quote")
    def test_writable_root_with_quote_and_backslash_in_its_name(self, tmp_path: Path) -> None:
        _require_backend()
        root = tmp_path / 'we"ird\\dir'
        temp = tmp_path / "temp"
        root.mkdir()
        temp.mkdir()
        command = confine(
            _python("open('f', 'w').write('ok')"),
            cwd=str(root),
            writable_roots=(str(root),),
            temp_dir=str(temp),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        assert result.returncode == 0, result.stderr
        assert (root / "f").read_text(encoding="utf-8") == "ok"

    def test_network_is_denied_when_requested(self, layout: dict[str, Path]) -> None:
        _require_backend(deny_network=True)
        code = (
            "import socket, sys\n"
            "try:\n"
            "    socket.create_connection(('1.1.1.1', 53), timeout=3).close()\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n"
        )
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=3).close()
        except OSError:
            pytest.skip("this host has no network to deny")
        command = confine(
            _python(code),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=True,
        )
        assert isinstance(command, ConfinedCommand) and command.network_denied

        result = _run(command)

        assert result.returncode == 0, result.stderr

    def test_loopback_stays_available_when_network_is_denied(self, layout: dict[str, Path]) -> None:
        _require_backend(deny_network=True)
        code = (
            "import socket, sys\n"
            "server = socket.create_server(('127.0.0.1', 0))\n"
            "client = socket.create_connection(server.getsockname(), timeout=3)\n"
            "peer, _ = server.accept()\n"
            "client.sendall(b'ping')\n"
            "sys.exit(0 if peer.recv(4) == b'ping' else 1)\n"
        )
        command = confine(
            _python(code),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=True,
        )
        assert isinstance(command, ConfinedCommand) and command.network_denied

        result = _run(command)

        assert result.returncode == 0, result.stderr

    def test_child_environment_is_the_allowlist(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _require_backend()
        monkeypatch.setenv("OUROBOROS_TEST_SECRET", "leak")
        monkeypatch.setenv("LANG", "C.UTF-8")
        command = confine(
            _python("import json, os; print(json.dumps(dict(os.environ)))"),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
            env_set={"EXTRA": "1"},
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        env = json.loads(result.stdout)
        # ``__CF_USER_TEXT_ENCODING`` is added by macOS to every process, and
        # ``__PYVENV_LAUNCHER__`` by a Windows virtual environment's launcher.
        env.pop("__CF_USER_TEXT_ENCODING", None)
        env.pop("__PYVENV_LAUNCHER__", None)
        temp = os.path.realpath(layout["temp"])
        # On Windows, process creation moves these into the container's
        # directories beneath LOCALAPPDATA, which is the temp directory.
        moved = {"TMP", "TEMP", "LOCALAPPDATA"} if _WINDOWS else set()
        for name in ("TMPDIR", "TMP", "TEMP", *exec_sandbox._HOME_VARIABLES):
            if name in moved:
                assert Path(env[name]).is_relative_to(temp), (name, env[name])
            else:
                assert env[name] == temp, name
        assert env["LANG"] == "C.UTF-8" and env["EXTRA"] == "1"
        assert "OUROBOROS_TEST_SECRET" not in env
        allowed = {
            *DEFAULT_ENV_PASSTHROUGH,
            "TMPDIR",
            "TMP",
            "TEMP",
            *exec_sandbox._HOME_VARIABLES,
            "EXTRA",
            *(("SYSTEMROOT",) if _WINDOWS else ()),
        }
        assert set(env) <= allowed


class TestOtherProcessEnvironments:
    _READER = (
        "import os, sys\n"
        "leaked = []\n"
        "for part in ('environ', 'mem', 'maps'):\n"
        "    try:\n"
        "        with open(f'/proc/{os.getppid()}/{part}', 'rb') as handle:\n"
        "            leaked.append(b'hunter2-sandbox-secret' in handle.read(1 << 20))\n"
        "    except OSError:\n"
        "        pass\n"
        "with open('/proc/self/environ', 'rb') as handle:\n"
        "    handle.read()\n"
        "sys.exit(3 if any(leaked) else 0)\n"
    )

    @staticmethod
    def _through_parent_holding_a_secret(argv: tuple[str, ...], env: dict[str, str]) -> int:
        """Run ``argv`` as the child of a process whose environment holds the secret.

        ``/proc/<pid>/environ`` shows the environment a process started with,
        so the secret must be in the parent's initial environment.
        """
        launcher = (
            "import json, subprocess, sys\n"
            "argv, env = json.loads(sys.argv[1])\n"
            "sys.exit(subprocess.run(argv, env=env).returncode)\n"
        )
        parent_env = {**env, "OUROBOROS_TEST_PARENT_SECRET": "hunter2-sandbox-secret"}
        return subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, "-I", "-c", launcher, json.dumps([list(argv), env])],
            env=parent_env,
            timeout=60,
            check=False,
        ).returncode

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux only")
    def test_confined_child_cannot_read_the_parent_environment(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        unconfined = self._through_parent_holding_a_secret(
            _python(self._READER), {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        )
        assert unconfined == 3, "a same-user /proc read works unconfined"
        command = confine(
            _python(self._READER),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand) and command.isolates_process_environments

        confined = self._through_parent_holding_a_secret(command.argv, dict(command.env))

        assert confined == 0

    @pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS only")
    def test_macos_reports_that_it_cannot_hide_other_environments(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        command = confine(
            ("true",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
        )

        assert isinstance(command, ConfinedCommand)
        assert command.isolates_process_environments is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux only")
def test_linux_ci_runner_has_landlock() -> None:
    """On GitHub Actions the Linux backend must exist, so its tests really run there."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("only asserted on the GitHub Actions runner")
    abi = _confine_exec.landlock_abi()
    assert abi >= _confine_exec.MIN_LANDLOCK_ABI, (
        f"Landlock ABI {abi} unusable on this runner (kernel {os.uname().release})"
    )
    assert exec_sandbox.filesystem_backend() is SandboxBackend.LANDLOCK


class TestUnavailable:
    def test_no_filesystem_backend_is_indeterminate_and_runs_nothing(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: None)

        result = confine(
            ("touch", str(layout["outside"] / "ran")),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )

        assert isinstance(result, SandboxUnavailable)
        assert result.reason is SandboxUnavailableReason.SANDBOX_UNAVAILABLE
        assert result.outcome == "indeterminate"

    def test_network_denial_unavailable_is_indeterminate_only_when_requested(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: SandboxBackend.LANDLOCK)
        monkeypatch.setattr(exec_sandbox, "_process_has_only_loopback", lambda: False)
        monkeypatch.setattr(exec_sandbox, "_unshare_prefix", lambda: None)
        kwargs = {
            "cwd": str(layout["copy"]),
            "writable_roots": (str(layout["copy"]),),
            "temp_dir": str(layout["temp"]),
        }

        denied = confine(("true",), deny_network=True, **kwargs)  # type: ignore[arg-type]
        allowed = confine(("true",), deny_network=False, **kwargs)  # type: ignore[arg-type]

        assert isinstance(denied, SandboxUnavailable)
        assert denied.reason is SandboxUnavailableReason.NETWORK_ISOLATION_UNAVAILABLE
        assert isinstance(allowed, ConfinedCommand) and not allowed.network_denied

    def test_unsupported_platform_has_no_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(exec_sandbox.sys, "platform", "sunos5")

        assert exec_sandbox.filesystem_backend.__wrapped__() is None  # type: ignore[attr-defined]

    @pytest.mark.parametrize("root", ["relative/dir", "/nonexistent/ouroboros-sandbox-root"])
    def test_invalid_writable_root(self, tmp_path: Path, root: str) -> None:
        result = confine(
            ("true",), cwd=str(tmp_path), writable_roots=(root,), temp_dir=str(tmp_path)
        )

        assert isinstance(result, SandboxUnavailable)
        assert result.reason is SandboxUnavailableReason.INVALID_WRITABLE_ROOT


_SHM_WORKLOAD = """
import ctypes, multiprocessing, os, sys
from multiprocessing import shared_memory
token = sys.argv[1]
assert not os.path.exists('/dev/shm/' + token + '-host'), 'host /dev/shm is visible'
lock = multiprocessing.Lock()
with lock:
    pass
value = multiprocessing.Value('i', 7)
block = shared_memory.SharedMemory(create=True, size=4096)
block.buf[0] = 1
block.close()
block.unlink()
with open('/dev/shm/' + token, 'w') as handle:
    handle.write('private')
libc = ctypes.CDLL(None, use_errno=True)
assert libc.umount2(b'/dev/shm', 2) != 0, 'the private mount could be detached'
print(value.value)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/dev/shm is Linux only")
class TestPrivateDevShm:
    """A confined command gets its own ``/dev/shm``, never the host's."""

    @pytest.mark.parametrize("deny_network", [True, False])
    def test_multiprocessing_works_and_nothing_reaches_the_host(
        self, layout: dict[str, Path], deny_network: bool
    ) -> None:
        _require_backend(deny_network=deny_network)
        if exec_sandbox._private_mounts_unshare() is None:
            pytest.skip("no unprivileged user and mount namespace on this host")
        host_shm = Path("/dev/shm")
        token = f"ouroboros-shm-test-{os.getpid()}-{os.urandom(4).hex()}"
        planted = host_shm / f"{token}-host"
        planted.write_text("host", encoding="utf-8")
        try:
            command = confine(
                _python(_SHM_WORKLOAD, token),
                cwd=str(layout["copy"]),
                writable_roots=(str(layout["copy"]),),
                temp_dir=str(layout["temp"]),
                deny_network=deny_network,
            )
            assert isinstance(command, ConfinedCommand) and command.private_dev_shm

            result = _run(command)

            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "7"
            assert not (host_shm / token).exists()
            assert planted.read_text(encoding="utf-8") == "host"
        finally:
            planted.unlink(missing_ok=True)

    def test_without_a_mount_namespace_dev_shm_stays_read_only(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _require_backend()
        monkeypatch.setattr(exec_sandbox, "_private_mounts_unshare", lambda: None)
        token = f"ouroboros-shm-test-{os.getpid()}-{os.urandom(4).hex()}"
        code = (
            "import sys\n"
            "try:\n"
            "    open('/dev/shm/' + sys.argv[1], 'w').close()\n"
            "except OSError:\n"
            "    sys.exit(0)\n"
            "sys.exit(9)\n"
        )
        command = confine(
            _python(code, token),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand) and not command.private_dev_shm

        result = _run(command)

        assert result.returncode == 0, result.stderr
        assert not (Path("/dev/shm") / token).exists()


def _require_private_mounts(*, deny_network: bool = False) -> None:
    _require_backend(deny_network=deny_network)
    if exec_sandbox._private_mounts_unshare() is None:
        pytest.skip("no unprivileged user and mount namespace on this host")


# Run in the copy with ``OUTSIDE`` as argv[1]: each metadata change on a file
# in the working directory (by relative and by absolute path) must succeed,
# and the same change on a file outside must fail with EROFS.
_METADATA_WORKLOAD = """
import errno, os, sys
outside = os.path.join(sys.argv[1], 'victim')
open('inside', 'w').close()
inside = os.path.abspath('inside')

def setxattr(path):
    try:
        os.setxattr(path, 'user.ouroboros_test', b'1')
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise

changes = {
    'chmod': lambda path: os.chmod(path, 0o640),
    'utime': lambda path: os.utime(path, (1_000_000, 1_000_000)),
    'setxattr': setxattr,
}
for name, change in changes.items():
    change('inside')
    change(inside)
    try:
        change(outside)
    except OSError as exc:
        assert exc.errno == errno.EROFS, (name, exc)
    else:
        sys.exit(f'{name} changed a file outside the writable roots')
fd = os.open(inside, os.O_RDONLY)
os.fchmod(fd, 0o600)
os.close(fd)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux mount namespaces")
class TestMetadataInsideRoots:
    """Mode, timestamps and extended attributes change inside the roots only."""

    def _confine(self, layout: dict[str, Path], argv: tuple[str, ...]) -> ConfinedCommand:
        command = confine(
            argv,
            cwd=str(layout["copy"].resolve()),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=True,
        )
        assert isinstance(command, ConfinedCommand)
        return command

    def test_metadata_changes_inside_succeed_and_outside_fail(
        self, layout: dict[str, Path]
    ) -> None:
        _require_private_mounts(deny_network=True)
        outside = layout["outside"].resolve()
        victim = outside / "victim"
        victim.write_text("keep", encoding="utf-8")
        victim.chmod(0o600)
        os.utime(victim, (2_000_000, 2_000_000))
        before = os.stat(victim)
        command = self._confine(layout, _python(_METADATA_WORKLOAD, str(outside)))
        assert command.metadata_writes_in_roots

        result = _run(command)

        assert result.returncode == 0, result.stderr
        after = os.stat(victim)
        assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)
        assert stat.S_IMODE(os.stat(layout["copy"] / "inside").st_mode) == 0o600

    def test_the_command_cannot_make_an_outside_mount_writable_again(
        self, layout: dict[str, Path]
    ) -> None:
        _require_private_mounts(deny_network=True)
        outside = layout["outside"].resolve()
        victim = outside / "victim"
        victim.write_text("keep", encoding="utf-8")
        victim.chmod(0o600)
        code = (
            "import ctypes, errno, os, struct, sys\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "attr = ctypes.create_string_buffer(struct.pack('=QQQQ', 0, 1, 0, 0), 32)\n"
            "def writable(fd, path, flags):\n"
            "    return libc.syscall(ctypes.c_long(442), ctypes.c_int(fd), ctypes.c_char_p(path),\n"
            "                        ctypes.c_uint(flags), attr, ctypes.c_size_t(32)) >= 0\n"
            "assert not writable(-100, b'/', 0x8000), 'cleared read-only on every mount'\n"
            "clone = libc.syscall(ctypes.c_long(428), ctypes.c_int(-100),\n"
            "                     ctypes.c_char_p(sys.argv[1].encode()), ctypes.c_uint(0x80001))\n"
            "assert clone < 0, 'cloned an outside mount'\n"
            "os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS)\n"
            "assert not writable(-100, b'/', 0x8000), 'cleared read-only in a new namespace'\n"
            "try:\n"
            "    os.chmod(os.path.join(sys.argv[1], 'victim'), 0o644)\n"
            "except OSError as exc:\n"
            "    assert exc.errno == errno.EROFS, exc\n"
            "else:\n"
            "    sys.exit('changed a file outside the writable roots')\n"
        )

        result = _run(self._confine(layout, _python(code, str(outside))))

        assert result.returncode == 0, result.stderr
        assert stat.S_IMODE(os.stat(victim).st_mode) == 0o600

    def test_copytree_keeps_modes_and_times_inside_the_copy(self, layout: dict[str, Path]) -> None:
        _require_private_mounts(deny_network=True)
        source = layout["copy"] / "source"
        (source / "package").mkdir(parents=True)
        (source / "package" / "module.py").write_text("x = 1\n", encoding="utf-8")
        (source / "package" / "module.py").chmod(0o750)
        os.utime(source / "package" / "module.py", (3_000_000, 3_000_000))
        code = "import shutil; shutil.copytree('source', 'target')"

        result = _run(self._confine(layout, _python(code)))

        assert result.returncode == 0, result.stderr
        copied = os.stat(layout["copy"] / "target" / "package" / "module.py")
        assert stat.S_IMODE(copied.st_mode) == 0o750
        assert copied.st_mtime_ns == 3_000_000 * 10**9

    def test_pytest_writes_its_cache_with_warnings_as_errors(self, layout: dict[str, Path]) -> None:
        _require_private_mounts(deny_network=True)
        (layout["copy"] / "test_sample.py").write_text(
            "def test_passes():\n    assert True\n", encoding="utf-8"
        )
        argv = (sys.executable, "-I", "-m", "pytest", "-q", "-W", "error", "-p", "cacheprovider")

        result = _run(self._confine(layout, (*argv, "test_sample.py")))

        assert result.returncode == 0, result.stdout + result.stderr
        assert (layout["copy"] / ".pytest_cache" / "v").is_dir()

    def test_renaming_from_one_root_into_another_crosses_mounts(
        self, layout: dict[str, Path]
    ) -> None:
        _require_private_mounts(deny_network=True)
        code = (
            "import errno, os, shutil, tempfile\n"
            "fd, name = tempfile.mkstemp(); os.write(fd, b'moved'); os.close(fd)\n"
            "try:\n"
            "    os.replace(name, 'replaced')\n"
            "except OSError as exc:\n"
            "    assert exc.errno == errno.EXDEV, exc\n"
            "else:\n"
            "    raise SystemExit('rename crossed roots')\n"
            "shutil.move(name, 'moved')\n"
        )

        result = _run(self._confine(layout, _python(code)))

        assert result.returncode == 0, result.stderr
        assert (layout["copy"] / "moved").read_text(encoding="utf-8") == "moved"

    def test_without_a_mount_namespace_metadata_is_denied_inside_too(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _require_backend()
        monkeypatch.setattr(exec_sandbox, "_private_mounts_unshare", lambda: None)
        code = (
            "import os, sys\n"
            "open('inside', 'w').close()\n"
            "try:\n"
            "    os.chmod('inside', 0o640)\n"
            "except PermissionError:\n"
            "    sys.exit(0)\n"
            "sys.exit(9)\n"
        )
        command = confine(
            _python(code),
            cwd=str(layout["copy"].resolve()),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
        )
        assert isinstance(command, ConfinedCommand) and not command.metadata_writes_in_roots

        result = _run(command)

        assert result.returncode == 0, result.stderr


class TestPrivateDevShmArgv:
    @pytest.mark.parametrize(
        ("interfaces", "shm", "expected"),
        [
            ([(1, "lo")], None, ("--require-loopback-only",)),
            (
                [(1, "lo")],
                "/usr/bin/unshare",
                ("/usr/bin/unshare", "--user", "--map-root-user", "--mount", "--"),
            ),
            (
                [(1, "lo"), (2, "eth0")],
                "/usr/bin/unshare",
                ("unshare", "--user", "--map-root-user", "--mount", "--net", "--"),
            ),
            (
                [(1, "lo"), (2, "eth0")],
                None,
                ("unshare", "--user", "--map-root-user", "--net", "--"),
            ),
        ],
    )
    def test_the_mount_namespace_is_independent_of_the_network_plan(
        self,
        layout: dict[str, Path],
        monkeypatch: pytest.MonkeyPatch,
        interfaces: list[tuple[int, str]],
        shm: str | None,
        expected: tuple[str, ...],
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: SandboxBackend.LANDLOCK)
        monkeypatch.setattr(exec_sandbox.socket, "if_nameindex", lambda: interfaces)
        monkeypatch.setattr(
            exec_sandbox,
            "_unshare_prefix",
            lambda: ("unshare", "--user", "--map-root-user", "--net", "--"),
        )
        monkeypatch.setattr(exec_sandbox, "_private_mounts_unshare", lambda: shm)

        command = confine(
            ("true",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
        )

        assert isinstance(command, ConfinedCommand)
        assert command.private_dev_shm is (shm is not None)
        assert command.metadata_writes_in_roots is (shm is not None)
        assert ("--private-mounts" in command.argv) is (shm is not None)
        if expected[0] == "--require-loopback-only":
            assert command.argv[0] == exec_sandbox._interpreter()
            assert "--user" not in command.argv
        else:
            assert command.argv[: len(expected)] == expected

    def test_the_helper_accepts_the_private_mounts_option(self) -> None:
        parsed = _confine_exec._parse(
            ["--private-mounts", "--require-loopback-only", "--landlock"]
            + ["--root", "/r", "1", "2", "--", "true"]
        )

        assert parsed == (True, False, True, True, [("/r", 1, 2)], ["true"])

    def test_no_private_mounts_off_linux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(exec_sandbox.sys, "platform", "darwin")

        assert exec_sandbox._private_mounts_unshare.__wrapped__() is None  # type: ignore[attr-defined]


class TestNetworkPlan:
    @pytest.mark.parametrize(
        ("interfaces", "unshare", "plan"),
        [
            ([(1, "lo")], None, NetworkPlan.CURRENT_NAMESPACE),
            ([(1, "lo"), (2, "eth0")], ("unshare", "--"), NetworkPlan.NEW_NAMESPACE),
            ([(1, "lo"), (2, "eth0")], None, None),
            ([], None, None),
        ],
    )
    def test_network_plan_reads_the_namespace_on_every_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        interfaces: list[tuple[int, str]],
        unshare: tuple[str, ...] | None,
        plan: NetworkPlan | None,
    ) -> None:
        monkeypatch.setattr(exec_sandbox.socket, "if_nameindex", lambda: interfaces)
        monkeypatch.setattr(exec_sandbox, "_unshare_prefix", lambda: unshare)

        assert exec_sandbox._network_plan(SandboxBackend.LANDLOCK, True) is plan
        assert exec_sandbox._network_plan(SandboxBackend.LANDLOCK, False) is NetworkPlan.ALLOW
        assert exec_sandbox._network_plan(SandboxBackend.SANDBOX_EXEC, True) is NetworkPlan.PROFILE
        assert (
            exec_sandbox._network_plan(SandboxBackend.APPCONTAINER, True)
            is NetworkPlan.NO_CAPABILITY
        )

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux network namespaces")
    def test_network_interface_appearing_after_the_check_runs_nothing(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The parent's only-loopback check is not proof: the helper checks again."""
        _require_backend()
        if exec_sandbox._process_has_only_loopback():
            pytest.skip("this host's namespace already has only loopback")
        # The controller saw only ``lo``; by the time the command starts, the
        # namespace has other interfaces (this host's real ones).
        monkeypatch.setattr(exec_sandbox, "_process_has_only_loopback", lambda: True)
        marker = layout["copy"].resolve() / "ran"
        command = confine(
            _python(f"open({str(marker)!r}, 'w').close()"),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=True,
        )
        assert isinstance(command, ConfinedCommand) and command.network_denied

        result = _run(command)

        assert result.returncode == _confine_exec.EXIT_SANDBOX_FAILED, result.stderr
        assert "network is not isolated" in result.stderr
        assert not marker.exists()

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux network namespaces")
    def test_network_loopback_down_in_the_current_namespace_runs_nothing(
        self, tmp_path: Path
    ) -> None:
        """A fresh outer namespace has only ``lo``, and it is down: nothing may run."""
        _require_backend()
        unshare = exec_sandbox._trusted_launcher("unshare")
        if unshare is None:
            pytest.skip("no trusted unshare on this host")
        for name in ("copy", "temp"):
            (tmp_path / name).mkdir()
        marker = tmp_path / "copy" / "ran"
        src = str(Path(exec_sandbox.__file__).resolve().parents[2])
        inner = (sys.executable, "-c", f"open({str(marker)!r}, 'w').close()")
        copy, temp = str(tmp_path / "copy"), str(tmp_path / "temp")
        script = (
            "import subprocess, sys\n"
            f"sys.path.insert(0, {src!r})\n"
            "from ouroboros.runtime import exec_sandbox as e\n"
            f"command = e.confine({inner!r}, cwd={copy!r}, writable_roots=({copy!r},),\n"
            f"    temp_dir={temp!r}, deny_network=True)\n"
            "if not isinstance(command, e.ConfinedCommand):\n"
            "    print('unavailable', command.reason); sys.exit(0)\n"
            "print('plan', command.argv.count('--loopback-up'))\n"
            "result = subprocess.run(list(command.argv), cwd=command.cwd, env=dict(command.env))\n"
            "print('returncode', result.returncode)\n"
        )
        outer = subprocess.run(  # noqa: S603 - fixed argv
            [unshare, "--user", "--map-root-user", "--net", "--", sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if outer.returncode != 0 and "unshare" in outer.stderr:
            pytest.skip(f"cannot create an outer namespace here: {outer.stderr.strip()}")

        assert outer.returncode == 0, outer.stderr
        assert "unavailable" in outer.stdout or (
            f"returncode {_confine_exec.EXIT_SANDBOX_FAILED}" in outer.stdout
        ), outer.stdout + outer.stderr
        assert not marker.exists()

    @_POSIX_ONLY
    def test_network_final_check_refuses_other_interfaces(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import socket as socket_module

        monkeypatch.setenv(_confine_exec.COMMAND_ENV_VARIABLE, "{}")
        monkeypatch.setattr(socket_module, "if_nameindex", lambda: [(1, "lo"), (2, "eth0")])
        status = os.stat(tmp_path)
        root = ["--root", str(tmp_path), str(status.st_dev), str(status.st_ino)]

        result = _confine_exec.main(["--require-loopback-only", *root, "--", "true"])

        assert result == _confine_exec.EXIT_SANDBOX_FAILED


class TestLaunchers:
    """Launchers run before confinement, so they never come from ``PATH``."""

    @staticmethod
    def _fake(directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        fake = directory / name
        fake.write_text("#!/bin/sh\ntouch /tmp/launcher-hijacked\n", encoding="utf-8")
        fake.chmod(0o755)
        return fake

    def test_path_is_never_consulted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("unshare", "sandbox-exec", "true"):
            self._fake(tmp_path / "bin", name)
        monkeypatch.setenv("PATH", f"bin{os.pathsep}{tmp_path / 'bin'}")
        monkeypatch.chdir(tmp_path)

        for name in ("unshare", "sandbox-exec"):
            found = exec_sandbox._trusted_launcher(name)
            assert found is None or (
                os.path.isabs(found) and not found.startswith(str(tmp_path.resolve()))
            )

    @pytest.mark.skipif(_IS_ROOT, reason="root owns every file it creates")
    def test_a_user_owned_or_relative_launcher_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._fake(tmp_path / "bin", "unshare")
        monkeypatch.chdir(tmp_path)

        assert exec_sandbox._trusted_launcher("unshare", (str(tmp_path / "bin"),)) is None
        assert exec_sandbox._trusted_launcher("unshare", ("bin",)) is None

    def test_a_symlink_resolves_to_its_canonical_root_owned_target(self, tmp_path: Path) -> None:
        target = os.path.realpath("/bin/sh")
        if not exec_sandbox._root_owned_and_unwritable(target):
            pytest.skip("/bin/sh is not root-owned here")
        (tmp_path / "sh").symlink_to(target)

        assert exec_sandbox._trusted_launcher("sh", (str(tmp_path),)) == target

    def test_the_confined_argv_starts_with_an_absolute_trusted_launcher(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend(deny_network=True)
        command = confine(
            ("true",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=True,
        )

        assert isinstance(command, ConfinedCommand)
        assert os.path.isabs(command.argv[0])
        assert command.argv[0] in {
            exec_sandbox._trusted_launcher("sandbox-exec"),
            exec_sandbox._trusted_launcher("unshare"),
            exec_sandbox._interpreter(),
        }


class TestOffSwitch:
    def test_disabled_runs_unconfined_and_says_so(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: None)

        result = confine(
            ("true",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            enabled=False,
        )

        assert isinstance(result, ConfinedCommand)
        assert result.backend is SandboxBackend.DISABLED
        assert result.argv == ("true",) and not result.network_denied
        assert result.env == result.command_env
        assert exec_sandbox.sandbox_unavailable_reason(enabled=False) is None
        assert (
            exec_sandbox.sandbox_unavailable_reason()
            is SandboxUnavailableReason.SANDBOX_UNAVAILABLE
        )


class TestEnvironment:
    def test_built_from_scratch(self) -> None:
        source = {"PATH": "/bin", "LANG": "C", "HOME": "/home/u", "AWS_SECRET_ACCESS_KEY": "x"}

        env = build_environment("/scratch/tmp", source=source, overrides={"X": "1"})

        windows = {"SYSTEMROOT": exec_sandbox._windows_directory()} if _WINDOWS else {}
        assert env == {
            "PATH": "/bin",
            "LANG": "C",
            "TMPDIR": "/scratch/tmp",
            "TMP": "/scratch/tmp",
            "TEMP": "/scratch/tmp",
            **dict.fromkeys(exec_sandbox._HOME_VARIABLES, "/scratch/tmp"),
            **windows,
            "X": "1",
        }

    def test_empty_passthrough_values_are_preserved(self) -> None:
        source = {"PATH": "", "HOME": "", "LANG": ""}

        env = build_environment(
            "/scratch/tmp", source=source, passthrough=(*DEFAULT_ENV_PASSTHROUGH, "HOME")
        )

        assert env["PATH"] == "" and env["HOME"] == "" and env["LANG"] == ""

    def test_home_is_kept_only_when_passed_through(self) -> None:
        source = {"PATH": "/bin", "HOME": "/home/u"}

        env = build_environment(
            "/scratch/tmp", source=source, passthrough=(*DEFAULT_ENV_PASSTHROUGH, "HOME")
        )

        assert env["HOME"] == "/home/u"


class TestNothingRunsBeforeConfinement:
    """The command's environment takes effect only when the command is exec'd."""

    def test_launchers_start_with_the_bootstrap_environment(
        self, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(exec_sandbox, "filesystem_backend", lambda: SandboxBackend.LANDLOCK)
        monkeypatch.setattr(exec_sandbox, "_process_has_only_loopback", lambda: False)
        monkeypatch.setattr(exec_sandbox, "_unshare_prefix", lambda: ("unshare", "--"))
        loader = {"LD_PRELOAD": "./evil.so", "DYLD_INSERT_LIBRARIES": "./evil.dylib"}

        command = confine(
            ("./run_tests.sh",),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            env_set=loader,
        )

        assert isinstance(command, ConfinedCommand)
        assert set(command.env) == {"PATH", _confine_exec.COMMAND_ENV_VARIABLE}
        assert command.env["PATH"] == os.defpath
        carried = json.loads(command.env[_confine_exec.COMMAND_ENV_VARIABLE])
        assert carried == dict(command.command_env)
        assert carried["LD_PRELOAD"] == "./evil.so"

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc LD_PRELOAD")
    def test_a_preload_the_command_names_reaches_only_the_command(
        self, layout: dict[str, Path]
    ) -> None:
        _require_backend()
        missing = "/nonexistent/ouroboros-sandbox-preload.so"
        command = confine(
            _python("pass"),
            cwd=str(layout["copy"]),
            writable_roots=(str(layout["copy"]),),
            temp_dir=str(layout["temp"]),
            deny_network=False,
            env_set={"LD_PRELOAD": missing},
        )
        assert isinstance(command, ConfinedCommand)

        result = _run(command)

        # The dynamic loader reports the missing preload once per process that
        # starts with it: the command, and none of the launchers before it.
        assert result.returncode == 0, result.stderr
        assert result.stderr.count(missing) == 1, result.stderr


class TestProbeMatrix:
    _ALL_OK = dict.fromkeys(probe_module.REQUIRED, "ok")

    def _confined(self, **overrides: str) -> dict[str, object]:
        outside = dict.fromkeys(probe_module.REQUIRED, "denied")
        outside.update(overrides)
        return {"outside": outside, "inside": {"create": "ok"}, "unchanged": True}

    def test_every_possible_mutation_must_be_denied(self) -> None:
        baseline = {"outside": {**self._ALL_OK, "setxattr": "ok"}}

        assert exec_sandbox._matrix_confines(baseline, self._confined(setxattr="denied"))
        assert not exec_sandbox._matrix_confines(baseline, self._confined(setxattr="ok"))
        assert not exec_sandbox._matrix_confines(baseline, self._confined(chmod="ok"))

    def test_a_probe_that_proves_nothing_confines_nothing(self) -> None:
        baseline = {"outside": {**self._ALL_OK, "chmod": "unsupported"}}

        assert not exec_sandbox._matrix_confines(baseline, self._confined())
        assert not exec_sandbox._matrix_confines(None, self._confined())

    def test_outside_changes_or_failed_inside_writes_fail_the_probe(self) -> None:
        baseline = {"outside": dict(self._ALL_OK)}
        changed = {**self._confined(), "unchanged": False}
        blocked_inside = {**self._confined(), "inside": {"create": "denied"}}

        assert not exec_sandbox._matrix_confines(baseline, changed)
        assert not exec_sandbox._matrix_confines(baseline, blocked_inside)


class TestMetadataFilter:
    @pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
    def test_every_jump_lands_on_a_return(self, machine: str) -> None:
        program = _confine_exec.metadata_filter(machine)
        ret = 0x06
        deny, allow = program[-2], program[-1]

        assert allow == (ret, 0, 0, 0x7FFF0000) and deny == (ret, 0, 0, 0x00050001)
        for index, (code, jt, jf, _k) in enumerate(program):
            if code in (0x15, 0x35):
                for offset in (jt, jf):
                    assert index + 1 + offset < len(program)

    @staticmethod
    def _evaluate(program: list[tuple[int, int, int, int]], data: dict[int, int]) -> int:
        """Run the classic-BPF program on a seccomp_data given as {offset: u32}."""
        accumulator, pc = 0, 0
        while True:
            code, jt, jf, k = program[pc]
            if code == 0x20:
                accumulator = data.get(k, 0)
                pc += 1
            elif code in (0x15, 0x35):
                taken = accumulator == k if code == 0x15 else accumulator >= k
                pc += 1 + (jt if taken else jf)
            elif code == 0x06:
                return k
            else:  # pragma: no cover - the builder emits no other opcode
                raise AssertionError(hex(code))

    @pytest.mark.parametrize(
        ("machine", "arch", "ioctl", "fchmod", "read"),
        [("x86_64", 0xC000003E, 16, 91, 0), ("aarch64", 0xC00000B7, 29, 52, 63)],
    )
    def test_ioctl_is_an_allowlist(
        self, machine: str, arch: int, ioctl: int, fchmod: int, read: int
    ) -> None:
        program = _confine_exec.metadata_filter(machine)
        allow, eperm = 0x7FFF0000, 0x00050001

        def verdict(nr: int, arg1: int = 0, audit_arch: int = arch) -> int:
            return self._evaluate(program, {0: nr, 4: audit_arch, 24: arg1})

        for request in _confine_exec.ALLOWED_IOCTLS.values():
            assert verdict(ioctl, request) == allow
        # fs-verity, fscrypt policy, chattr flags, fsxattr, and an arbitrary request.
        for request in (0x40806685, 0x800C6613, 0x40086602, 0x401C5820, 0x12345678):
            assert verdict(ioctl, request) == eperm
        assert verdict(fchmod) == eperm
        assert verdict(read) == allow
        assert verdict(read, audit_arch=0x40000003) == eperm  # i386 compat call

    @pytest.mark.parametrize(
        ("machine", "arch", "fchmod", "utimensat", "fsetxattr", "fchown", "io_uring_setup"),
        [
            ("x86_64", 0xC000003E, 91, 280, 190, 93, 425),
            ("aarch64", 0xC00000B7, 52, 88, 7, 55, 425),
        ],
    )
    def test_read_only_mounts_take_over_mode_times_and_xattrs_only(
        self,
        machine: str,
        arch: int,
        fchmod: int,
        utimensat: int,
        fsetxattr: int,
        fchown: int,
        io_uring_setup: int,
    ) -> None:
        allow, eperm = 0x7FFF0000, 0x00050001
        confined = _confine_exec.metadata_filter(machine, mounts_confine=True)
        everywhere = _confine_exec.metadata_filter(machine)

        def verdict(program: list[tuple[int, int, int, int]], nr: int) -> int:
            return self._evaluate(program, {0: nr, 4: arch})

        for number in (fchmod, utimensat, fsetxattr, 452, 463, 466):
            assert verdict(confined, number) == allow
            assert verdict(everywhere, number) == eperm
        for number in (fchown, io_uring_setup):
            assert verdict(confined, number) == eperm

    def test_unknown_architecture_is_refused(self) -> None:
        with pytest.raises(_confine_exec.SandboxError):
            _confine_exec.metadata_filter("riscv64")


class TestLandlockAccessMask:
    def test_rights_follow_the_abi(self) -> None:
        refer, truncate = 1 << 13, 1 << 14

        assert _confine_exec.handled_write_access(0) == 0
        abi1 = _confine_exec.handled_write_access(1)
        assert abi1 and not abi1 & (refer | truncate)
        assert _confine_exec.handled_write_access(2) == abi1 | refer
        assert _confine_exec.handled_write_access(3) == abi1 | refer | truncate
        assert _confine_exec.handled_write_access(8) == abi1 | refer | truncate
        # Reading and executing are never handled.
        read_rights = (1 << 0) | (1 << 2) | (1 << 3)
        assert not _confine_exec.handled_write_access(8) & read_rights

    def test_device_node_creation_is_never_granted_beneath_a_root(self) -> None:
        make_char, make_block = 1 << 6, 1 << 11
        for abi in (3, 5, 8):
            handled = _confine_exec.handled_write_access(abi)
            granted = _confine_exec.root_write_access(abi)
            assert handled & make_char and handled & make_block
            assert not granted & (make_char | make_block)
            assert granted == handled & ~(make_char | make_block)

    @_POSIX_ONLY
    def test_helper_refuses_an_abi_that_cannot_deny_truncation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(_confine_exec, "landlock_abi", lambda: 2)
        monkeypatch.setenv(_confine_exec.COMMAND_ENV_VARIABLE, "{}")

        status = os.stat(tmp_path)
        root = ["--root", str(tmp_path), str(status.st_dev), str(status.st_ino)]
        status = _confine_exec.main(["--landlock", *root, "--", "true"])

        assert status == _confine_exec.EXIT_SANDBOX_FAILED
        assert _confine_exec.MIN_LANDLOCK_ABI == 3

    def test_helper_refuses_without_a_command(self) -> None:
        assert _confine_exec.main(["--root", "/tmp", "1", "2"]) == _confine_exec.EXIT_SANDBOX_FAILED

    @_POSIX_ONLY
    def test_helper_refuses_a_root_that_is_not_the_confined_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(_confine_exec.COMMAND_ENV_VARIABLE, "{}")
        status = os.stat(tmp_path)
        wrong_inode = ["--root", str(tmp_path), str(status.st_dev), str(status.st_ino + 1)]

        assert _confine_exec.main([*wrong_inode, "--", "true"]) == _confine_exec.EXIT_SANDBOX_FAILED


class TestPersistentReadScope:
    """Where the Windows backend may place its persistent read grant (pure path rules)."""

    def test_only_what_a_command_needs_below_the_user_and_system_trees(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = tmp_path.resolve()
        home, system, copy = base / "home", base / "system", base / "scratch" / "copy"
        venv = home / "project" / ".venv"
        for path in (venv, system / "sub", copy):
            path.mkdir(parents=True)
        monkeypatch.setattr(exec_sandbox.Path, "home", staticmethod(lambda: home))
        monkeypatch.setattr(exec_sandbox, "_system_anchors", lambda: (str(system),))
        roots = (str(copy),)

        def allowed(path: Path | str) -> bool:
            return exec_sandbox._persistent_read_allowed(str(path), roots)

        assert allowed(venv)
        assert not allowed(home)  # the user's whole profile
        assert not allowed(base)  # above the profile and the scratch directory
        assert not allowed(base / "scratch")  # contains a writable root
        assert not allowed(copy) and not allowed(copy / "linked")  # writable already
        assert not allowed(system) and not allowed(system / "sub")  # system managed
        assert not allowed(os.path.abspath(os.sep))  # a volume root


def test_the_windows_environment_is_folded_once_last_spelling_wins() -> None:
    """One fold serves every lookup and the environment block (pure; any host)."""
    from ouroboros.runtime import _confine_windows

    env = {"LOCALAPPDATA": "C:\\temp", "Path": "C:\\bin", "LocalAppData": "D:\\elsewhere"}

    assert _confine_windows.effective_environment(env) == {
        "LOCALAPPDATA": "D:\\elsewhere",
        "PATH": "C:\\bin",
    }
