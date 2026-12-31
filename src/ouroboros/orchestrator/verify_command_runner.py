"""Run an AC verify command through the resolved real POSIX shell.

The verifier deliberately does not emulate a shell. If the machine has no
real POSIX shell, the gate records an unavailable judgment instead of running
a subtly different command.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass
import os

from ouroboros.core.filesystem_capability import NoFollowDirectoryChain
from ouroboros.core.windows_job import SUSPENDED_GROUP_FLAGS
from ouroboros.core.windows_job import WindowsJob as _WindowsJob
from ouroboros.core.windows_job import create_windows_job as _create_windows_job
from ouroboros.core.windows_job import resume_windows_process as _resume_windows_process


@dataclass(frozen=True, slots=True)
class VerifyRun:
    """What running a verify command produced, before any judgment.

    ``start_error`` and ``timed_out`` are kept separate from ``returncode``
    because the gate must not read "could not start" or "ran too long" as an
    ordinary non-zero exit — they are different facts about the run.
    """

    returncode: int
    output: str
    timed_out: bool = False
    start_error: str | None = None


def _running_on_windows() -> bool:
    return os.name == "nt"


def _spawn_kwargs(cwd_capability: NoFollowDirectoryChain | None = None) -> dict[str, object]:
    """Create a verifier process that cannot execute before containment."""
    if _running_on_windows():
        return {"creationflags": SUSPENDED_GROUP_FLAGS}
    kwargs: dict[str, object] = {"start_new_session": True}
    if cwd_capability is not None:
        cwd_fd = cwd_capability.leaf_fd

        def enter_bound_cwd() -> None:
            os.fchdir(cwd_fd)

        kwargs["preexec_fn"] = enter_bound_cwd
        kwargs["pass_fds"] = (cwd_fd,)
    return kwargs


async def _terminate(proc: asyncio.subprocess.Process, job: _WindowsJob | None = None) -> None:
    if _running_on_windows():
        if job is not None:
            job.close()
        else:
            # Job assignment failed before ResumeThread, so this process is
            # still suspended and cannot have descendants to terminate.
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
    else:
        import signal

        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=1.0)


async def _terminate_shielded(
    proc: asyncio.subprocess.Process, job: _WindowsJob | None = None
) -> bool:
    """Reach a bounded terminal process state before propagating cancellation.

    Returns whether another cancellation arrived while cleanup was in flight.
    The cleanup task itself remains shielded so repeated cancellation cannot
    detach an owned verifier process.
    """
    cleanup = asyncio.create_task(_terminate(proc, job))
    cancelled_during_cleanup = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled_during_cleanup = True
    await cleanup
    return cancelled_during_cleanup


async def _run_process(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    cwd_capability: NoFollowDirectoryChain | None = None,
) -> VerifyRun:
    if cwd_capability is not None and not cwd_capability.postvalidate():
        return VerifyRun(
            returncode=1, output="", start_error="verify_command cwd binding changed before launch"
        )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=os.sep if cwd_capability is not None else cwd,
            env=dict(env),
            # Never the controller's own stdin: under an MCP host that is the
            # JSON-RPC stream, and a descriptor opened before any sandbox is
            # usable whatever the sandbox's path rules say.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **_spawn_kwargs(cwd_capability),  # type: ignore[arg-type]
        )
    except Exception as exc:  # pragma: no cover - spawn failure is environmental
        return VerifyRun(returncode=1, output="", start_error=str(exc))

    job: _WindowsJob | None = None
    if _running_on_windows():
        try:
            job = _create_windows_job(proc.pid)
            _resume_windows_process(proc.pid)
        except Exception as exc:
            if await _terminate_shielded(proc, job):
                raise asyncio.CancelledError
            return VerifyRun(returncode=1, output="", start_error=str(exc))

    try:
        stdout_bytes, _ = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except TimeoutError:
        if await _terminate_shielded(proc, job):
            raise asyncio.CancelledError
        return VerifyRun(returncode=1, output="", timed_out=True)
    except BaseException:
        await _terminate_shielded(proc, job)
        raise
    finally:
        if job is not None:
            job.close()

    if cwd_capability is not None and not cwd_capability.postvalidate():
        return VerifyRun(
            returncode=1,
            output=(stdout_bytes or b"").decode("utf-8", errors="replace"),
            start_error="verify_command cwd binding changed during run",
        )
    return VerifyRun(
        returncode=proc.returncode if proc.returncode is not None else 1,
        output=(stdout_bytes or b"").decode("utf-8", errors="replace"),
    )


async def run_with_shell(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    cwd_capability: NoFollowDirectoryChain | None = None,
) -> VerifyRun:
    """Run the command through a resolved POSIX shell, unmodified."""
    return await _run_process(
        argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds, cwd_capability=cwd_capability
    )
