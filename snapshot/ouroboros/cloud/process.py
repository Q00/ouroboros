"""Bounded subprocess execution for the portable cloud runtime."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import os
import signal
import subprocess
from typing import BinaryIO

_READ_CHUNK_BYTES = 64 * 1024
_KILL_GRACE_SECONDS = 1.0
_TIMEOUT_RETURN_CODE = 124


@dataclass(frozen=True, slots=True)
class BoundedProcessResult:
    """Captured process result with explicit output and timeout status."""

    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    stdout_limit: int,
    stderr_limit: int,
    timeout_seconds: float,
) -> BoundedProcessResult:
    """Run a child with bounded captures and a process-group timeout."""
    _validate_limit(stdout_limit, "stdout_limit")
    _validate_limit(stderr_limit, "stderr_limit")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
    ):
        raise ValueError("timeout_seconds must be a finite positive number")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a finite positive number")

    options: dict[str, object] = {
        "cwd": cwd,
        "env": dict(env),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(tuple(argv), **options)
    assert process.stdout is not None
    assert process.stderr is not None

    executor = ThreadPoolExecutor(max_workers=2)
    stdout_future = executor.submit(_drain, process.stdout, stdout_limit)
    stderr_future = executor.submit(_drain, process.stderr, stderr_limit)
    timed_out = False
    try:
        try:
            returncode = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(process)
            returncode = _wait_after_kill(process)
            # Closing the parent-side descriptors also wakes a drainer if a
            # detached child inherited a pipe before the process-group kill.
            process.stdout.close()
            process.stderr.close()
        stdout, stdout_truncated = stdout_future.result(timeout=_KILL_GRACE_SECONDS)
        stderr, stderr_truncated = stderr_future.result(timeout=_KILL_GRACE_SECONDS)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    return BoundedProcessResult(
        returncode=_TIMEOUT_RETURN_CODE if timed_out else returncode,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        timed_out=timed_out,
    )


def _validate_limit(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _drain(stream: BinaryIO, limit: int) -> tuple[bytes, bool]:
    retained = bytearray()
    truncated = False
    try:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            remaining = limit - len(retained)
            if remaining > 0:
                retained.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
    except (OSError, ValueError):
        truncated = True
    return bytes(retained), truncated


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        try:
            process.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        process.kill()
    except OSError:
        pass


def _wait_after_kill(process: subprocess.Popen[bytes]) -> int:
    try:
        return process.wait(timeout=_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


__all__ = ["BoundedProcessResult", "run_bounded_process"]
