"""Bounded subprocess execution for the portable cloud runtime."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import os
import select
import signal
import subprocess
import threading
import time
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

    stdout_result: list[tuple[bytes, bool]] = []
    stderr_result: list[tuple[bytes, bool]] = []
    stop_capture = threading.Event()
    stdout_thread = threading.Thread(
        target=_capture,
        args=(process.stdout, stdout_limit, stdout_result, stop_capture),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_capture,
        args=(process.stderr, stderr_limit, stderr_result, stop_capture),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    timed_out = False
    try:
        returncode = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(process)
        returncode = _wait_after_kill(process)
    # The capture threads are daemon threads because a descendant can retain
    # an inherited pipe after the direct child has exited. A bounded command
    # must be able to return while that descendant lives.
    capture_deadline = time.monotonic() + _KILL_GRACE_SECONDS
    stdout, stdout_truncated = _finish_capture(
        stdout_thread, stdout_result, capture_deadline, stop_capture
    )
    stderr, stderr_truncated = _finish_capture(
        stderr_thread, stderr_result, capture_deadline, stop_capture
    )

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


def _drain(stream: BinaryIO, limit: int, stop_capture: threading.Event) -> tuple[bytes, bool]:
    retained = bytearray()
    truncated = False
    try:
        if os.name != "nt":
            descriptor = stream.fileno()
            os.set_blocking(descriptor, False)
            while not stop_capture.is_set():
                readable, _, _ = select.select([descriptor], [], [], 0.05)
                if not readable:
                    continue
                chunk = os.read(descriptor, _READ_CHUNK_BYTES)
                if not chunk:
                    return bytes(retained), truncated
                remaining = limit - len(retained)
                if remaining > 0:
                    retained.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated = True
            return bytes(retained), True
        while not stop_capture.is_set() and (chunk := stream.read(_READ_CHUNK_BYTES)):
            remaining = limit - len(retained)
            if remaining > 0:
                retained.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
    except (OSError, ValueError):
        truncated = True
    return bytes(retained), truncated


def _capture(
    stream: BinaryIO,
    limit: int,
    result: list[tuple[bytes, bool]],
    stop_capture: threading.Event,
) -> None:
    result.append(_drain(stream, limit, stop_capture))


def _finish_capture(
    thread: threading.Thread,
    result: list[tuple[bytes, bool]],
    deadline: float,
    stop_capture: threading.Event,
) -> tuple[bytes, bool]:
    thread.join(timeout=max(0.0, deadline - time.monotonic()))
    # A detached descendant can retain a pipe after the direct child exits.
    # Stop non-blocking drainers at the shared deadline so each command leaves
    # no long-lived daemon thread behind.
    if thread.is_alive():
        stop_capture.set()
        thread.join(timeout=0.2)
    return result[0] if result else (b"", True)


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
