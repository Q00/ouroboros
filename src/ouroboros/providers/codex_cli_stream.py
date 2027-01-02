"""Stream and subprocess management helpers for CLI provider adapters.

This module provides low-level async utilities for reading subprocess
output streams and performing graceful process termination.  They are
extracted from :mod:`ouroboros.providers.codex_cli_adapter` to keep
that module focused on the LLM adapter logic, and are backend-neutral:
each caller threads its own ``provider`` tag so the emitted
:class:`~ouroboros.core.errors.ProviderError` instances carry the
correct backend label (codex, copilot, opencode, gemini, ...).
"""

from __future__ import annotations

import asyncio
import codecs
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
import json
import os
import signal
from typing import Any, Protocol

from ouroboros.core.errors import ProviderError
from ouroboros.providers.worker_process_tree import (
    capture_worker_tree,
    finish_worker_tree,
    signal_worker_tree,
    terminate_frozen_tree,
    watch_worker_tree,
)

_MAX_STREAM_LINE_BUFFER_BYTES = 50 * 1024 * 1024
_MAX_STREAM_CAPTURE_BYTES = 50 * 1024 * 1024
# CLI-backed completion adapters take an optional ``timeout`` that defaults to
# ``None``.  No production call site sets it, so the unbounded
# ``await process.wait()`` branch was the *default* path: a wedged CLI (auth
# prompt, hung network call, orphaned child holding the pipe) blocked the whole
# generation forever with no diagnostic.  This ceiling bounds that wait.  It
# matches the 1800s per-iteration bound the Ralph loop already enforces, so a
# single completion can never outlive the iteration that owns it.
DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS = 1800.0
# Orchestrator runtimes parse JSONL stdout; cap the line buffer so newline-free
# output (or a stuck stream) cannot grow memory without bound.  Matches the
# value the codex/opencode/pi runtimes already enforced inline.
_MAX_RUNTIME_LINE_BUFFER_BYTES = 50 * 1024 * 1024


class _StructLogger(Protocol):
    """Minimal structured-logger surface used by the runtime helpers."""

    def warning(self, event: str, **kwargs: Any) -> Any: ...

    def error(self, event: str, **kwargs: Any) -> Any: ...


async def iter_stream_lines(
    stream: asyncio.StreamReader | None,
    *,
    chunk_size: int = 16384,
    max_buffer_bytes: int = _MAX_STREAM_LINE_BUFFER_BYTES,
    provider: str = "codex_cli",
) -> AsyncIterator[str]:
    """Yield decoded lines from an asyncio stream without readline().

    The function reads raw bytes in *chunk_size* chunks, feeds them
    through an incremental UTF-8 decoder, and splits on newline
    boundaries.  Trailing ``\\r`` characters are stripped.

    *provider* tags any :class:`ProviderError` raised on buffer overflow
    with the calling backend so the error is attributable.
    """
    if stream is None:
        return

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    buffer_byte_estimate = 0

    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            break

        decoded = decoder.decode(chunk)
        buffer += decoded
        buffer_byte_estimate += len(decoded) * 4
        if buffer_byte_estimate > max_buffer_bytes:
            raise ProviderError(
                message=(f"CLI stream line buffer exceeded {max_buffer_bytes} bytes"),
                provider=provider,
                details={
                    "buffer_limit_bytes": max_buffer_bytes,
                    "overflow_stage": "line_buffer",
                },
            )

        while True:
            newline_index = buffer.find("\n")
            if newline_index < 0:
                break

            line = buffer[:newline_index]
            buffer = buffer[newline_index + 1 :]
            buffer_byte_estimate = len(buffer) * 4
            yield line.rstrip("\r")

    buffer += decoder.decode(b"", final=True)
    if buffer:
        yield buffer.rstrip("\r")


async def collect_stream_lines(
    stream: asyncio.StreamReader | None,
    *,
    max_total_bytes: int = _MAX_STREAM_CAPTURE_BYTES,
    provider: str = "codex_cli",
) -> list[str]:
    """Drain a subprocess stream into a list of non-empty lines.

    The collector enforces a cumulative byte cap so stderr/stdout capture cannot
    grow without bound under noisy or malicious subprocess output.  *provider*
    tags any :class:`ProviderError` raised on overflow with the calling backend.
    """
    if stream is None:
        return []

    lines: list[str] = []
    total_bytes = 0
    async for line in iter_stream_lines(stream, provider=provider):
        if not line:
            continue

        total_bytes += len(line.encode("utf-8", errors="replace")) + 1
        if total_bytes > max_total_bytes:
            raise ProviderError(
                message=(f"CLI stream capture exceeded {max_total_bytes} bytes"),
                provider=provider,
                details={
                    "capture_limit_bytes": max_total_bytes,
                    "overflow_stage": "stream_capture",
                },
            )
        lines.append(line)
    return lines


def parse_json_event(line: str) -> dict[str, Any] | None:
    """Parse a JSONL event line into a dict, or ``None`` for non-JSON/non-dict.

    Shared by the orchestrator CLI runtimes (codex, opencode, pi, gjc) whose
    stdout is newline-delimited JSON.  Callers that must *raise* on malformed
    output (e.g. gjc) wrap this at the call site:
    ``if parse_json_event(line) is None: raise ...``.
    """
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def malformed_event_message(line: str, *, display_name: str) -> str:
    """Build a bounded diagnostic message for a malformed JSONL event line.

    Truncates the offending line to a 240-char preview so a pathological
    stdout line cannot bloat logs or error payloads.
    """
    preview = line.strip()
    if len(preview) > 240:
        preview = f"{preview[:237]}..."
    return f"Malformed {display_name} JSON event: {preview}"


async def start_runtime_prompt(
    stream: asyncio.StreamWriter | None, prompt: str, backend: str, budget: float | None
) -> tuple[asyncio.Task[None] | None, str | None]:
    """Preserve synchronous delivery for other adapters. Vibe may emit events first."""
    if not prompt or stream is None:
        return None, None
    if backend == "vibe":
        return asyncio.create_task(_write_vibe_prompt(stream, prompt, budget)), None
    try:
        stream.write(prompt.encode("utf-8"))
        await stream.drain()
        stream.close()
    except (BrokenPipeError, ConnectionResetError) as exc:
        if backend != "codex":
            raise
        return None, type(exc).__name__
    return None, None


async def codex_close_error(stream: asyncio.StreamWriter | None) -> str | None:
    """Check buffered writes after draining stdout, before settling a zero exit."""
    if isinstance(stream, asyncio.StreamWriter) and stream.is_closing():
        try:
            await asyncio.shield(stream.wait_closed())
        except (BrokenPipeError, ConnectionResetError) as exc:
            return type(exc).__name__
    return None


async def _write_vibe_prompt(
    stream: asyncio.StreamWriter, prompt: str, budget: float | None
) -> None:
    try:
        async with asyncio.timeout(budget):
            try:
                stream.write(prompt.encode("utf-8"))
                await stream.drain()
            finally:
                stream.close()
            # drain() may return below the high-water mark with bytes still
            # queued. Closing flushes them. Keep the protocol's close future
            # alive for subprocess cleanup if this deadline fires first.
            if isinstance(stream, asyncio.StreamWriter):
                await asyncio.shield(stream.wait_closed())
    except (BrokenPipeError, ConnectionResetError):
        # An answer may already be waiting on stdout.
        pass
    except TimeoutError as exc:
        raise TimeoutError("Vibe startup deadline expired during prompt delivery") from exc


async def duplex_lines(
    lines: AsyncIterator[str], delivery: asyncio.Task[None]
) -> AsyncIterator[str]:
    """Race each pending read with input failure without buffering extra output."""
    while not delivery.done():
        read = asyncio.ensure_future(anext(lines))
        try:
            await asyncio.wait((read, delivery), return_when=asyncio.FIRST_COMPLETED)
            if delivery.done():
                delivery.result()
            line = await read
        except StopAsyncIteration:
            return
        except BaseException:
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
            raise
        yield line
    delivery.result()
    async for line in lines:
        yield line


async def finish_runtime_stderr(
    task: asyncio.Task[list[str]], captured: deque[str], bounded: bool, idle: float | None
) -> list[str]:
    """Limit the final drain for Vibe and timed-out Codex writes with inherited stderr."""
    if bounded and not task.done():
        await asyncio.wait({task}, timeout=min(idle or 0.1, 0.1))
        if not task.done():
            task.cancel()
            return list(captured)
    return await task


async def finish_vibe_output(
    process: Any, delivery: asyncio.Task[None] | None, idle: float | None
) -> int:
    """EOF alone does not establish a successful worker exit."""
    exit_at_cancel = None
    window = asyncio.timeout(idle)
    try:
        async with window:
            if delivery is not None:
                await delivery
            # asyncio can hold wait() until inherited pipes close even after
            # the child watcher has recorded the worker's exit.
            waiter = asyncio.create_task(process.wait())
            try:
                while not waiter.done():
                    await asyncio.wait({waiter}, timeout=0.05)
                    if not waiter.done() and isinstance(process.returncode, int):
                        return process.returncode
                return await waiter
            except asyncio.CancelledError:
                # The idle deadline can precede the next poll. Snapshot the
                # exit before cleanup yields, without swallowing caller cancellation.
                exit_at_cancel = process.returncode
                raise
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
    except TimeoutError as exc:
        if not window.expired():
            raise
        if isinstance(exit_at_cancel, int):
            return exit_at_cancel
        raise TimeoutError("Vibe exceeded its idle window after stdout closed") from exc


async def iter_runtime_stream_lines(
    stream: asyncio.StreamReader | None,
    *,
    display_name: str,
    chunk_size: int = 16384,
    first_chunk_timeout_seconds: float | None = None,
    chunk_timeout_seconds: float | None = None,
    max_buffer_bytes: int = _MAX_RUNTIME_LINE_BUFFER_BYTES,
    logger: _StructLogger | None = None,
    log_namespace: str | None = None,
) -> AsyncIterator[str]:
    """Yield decoded lines from a runtime subprocess stdout/stderr stream.

    This is the orchestrator-runtime superset of :func:`iter_stream_lines`:
    in addition to the incremental UTF-8 decode and the line-buffer cap, it
    enforces per-chunk timeouts so a runtime that produces no output during a
    startup or idle window fails fast.

    Args:
        stream: Async stream reader, or ``None`` (returns immediately).
        display_name: Human-readable backend label used in the timeout message.
        chunk_size: Bytes to read per iteration.
        first_chunk_timeout_seconds: Maximum wait for the first chunk (startup
            guard).  ``None`` disables the guard.
        chunk_timeout_seconds: Maximum wait between subsequent chunks (idle
            guard).  ``None`` disables the guard.
        max_buffer_bytes: Line-buffer ceiling.  Prevents unbounded memory
            growth on newline-free output.
        logger: Optional structured logger; when supplied an overflow logs
            ``{log_namespace}.line_buffer_overflow`` before raising.
        log_namespace: Namespace prefix for the overflow log event.

    Yields:
        Newline-delimited strings with trailing ``\\r`` stripped.

    Raises:
        TimeoutError: If a startup/idle timeout is exceeded.
        ProviderError: If the line buffer overflows ``max_buffer_bytes``.
    """
    if stream is None:
        return

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    buffer_byte_estimate = 0
    saw_chunk = False

    while True:
        timeout_seconds: float | None = None
        if not saw_chunk:
            timeout_seconds = first_chunk_timeout_seconds
        elif chunk_timeout_seconds is not None:
            timeout_seconds = chunk_timeout_seconds

        try:
            if timeout_seconds is None:
                chunk = await stream.read(chunk_size)
            else:
                chunk = await asyncio.wait_for(
                    stream.read(chunk_size),
                    timeout=timeout_seconds,
                )
        except TimeoutError as exc:
            phase = "startup" if not saw_chunk else "idle"
            raise TimeoutError(
                f"{display_name} produced no stdout during {phase} window ({timeout_seconds:.0f}s)"
            ) from exc
        if not chunk:
            break

        saw_chunk = True
        decoded = decoder.decode(chunk)
        buffer += decoded
        # Track byte size incrementally: worst-case 4 bytes per char (UTF-8).
        buffer_byte_estimate += len(decoded) * 4
        if buffer_byte_estimate > max_buffer_bytes:
            if logger is not None:
                logger.error(
                    f"{log_namespace}.line_buffer_overflow",
                    buffer_size=len(buffer),
                    limit=max_buffer_bytes,
                )
            raise ProviderError(f"JSONL line buffer exceeded {max_buffer_bytes} bytes")
        while True:
            newline_index = buffer.find("\n")
            if newline_index < 0:
                break

            line = buffer[:newline_index]
            buffer = buffer[newline_index + 1 :]
            # Recalculate estimate after draining consumed lines.
            buffer_byte_estimate = len(buffer) * 4
            yield line.rstrip("\r")

    buffer += decoder.decode(b"", final=True)
    if buffer:
        yield buffer.rstrip("\r")


async def wait_runtime_exit(
    process: Any,
    stderr_task: asyncio.Task[list[str]] | None,
    *,
    shutdown_timeout: float,
    display_name: str,
) -> tuple[int, list[str]]:
    """Bound the exit and pipe-drain phase after runtime stdout has completed."""

    async def collect() -> tuple[int, list[str]]:
        returncode = await process.wait()
        # The runtime owns and cancels the collector in its cleanup block.
        lines = await asyncio.shield(stderr_task) if stderr_task is not None else []
        return returncode, lines

    try:
        return await asyncio.wait_for(collect(), timeout=shutdown_timeout)
    except TimeoutError as exc:
        raise TimeoutError(
            f"{display_name} did not exit and close stderr within {shutdown_timeout} seconds."
        ) from exc


async def terminate_runtime_process(
    process: Any,
    *,
    shutdown_timeout: float = 5.0,
    logger: _StructLogger | None = None,
    log_namespace: str | None = None,
    close_stdin: Callable[[Any], Awaitable[None]] | None = None,
    terminate_process_group: bool = False,
    process_group_id: int | None = None,
    workspace: str | None = None,
    require_owned_tree: bool = False,
) -> bool:
    """Shut down a runtime subprocess and wait for its recorded process tree.

    The worker's descendants are recorded before any signal, because tool
    commands can run in their own sessions where a process group signal does
    not reach them. The tree is stopped and rescanned until no new descendant
    appears, then every member gets SIGTERM and SIGCONT together with the
    worker. After the worker is handled the helper waits for
    every recorded descendant within the same ``shutdown_timeout`` window, then
    sends SIGKILL to survivors and waits once more. With ``workspace`` set, a
    stale ``.git/index.lock`` that the tree held is removed after the tree
    exits; any other lock is left in place with a structured warning.

    With ``require_owned_tree``, success additionally requires a captured,
    owned leader and an observed leader return code. An unavailable process
    scan, non-child or PID-less process is not a termination receipt.
    """
    pgid = _resolve_process_group_id(process, terminate_process_group, process_group_id)
    # Capture stops every member and the next call resumes them with SIGTERM
    # pending; neither awaits, so no cancellation can land in between.
    tree = await capture_worker_tree(process, process_group_id=pgid, workspace=workspace)
    leader_pid = getattr(process, "pid", None)
    owned_tree_captured = (
        isinstance(leader_pid, int) and leader_pid in tree.members and not tree.scan_failed
    )
    terminate_frozen_tree(tree)
    started_at = asyncio.get_running_loop().time()
    cancelled: asyncio.CancelledError | None = None
    watcher = asyncio.create_task(watch_worker_tree(tree))
    try:
        await _terminate_runtime_leader(
            process,
            shutdown_timeout=shutdown_timeout,
            logger=logger,
            log_namespace=log_namespace,
            close_stdin=close_stdin,
            terminate_process_group=terminate_process_group,
            process_group_id=pgid,
        )
    except asyncio.CancelledError as exc:
        # A second cancel (for example the job task cancelling its runner
        # again) must not skip the tree wait: kill everything, wait, re-raise.
        cancelled = exc
        await signal_worker_tree(tree, signal.SIGKILL, exclude_leader_group=False)
    finally:
        # Not awaited, so a cancellation of this task is never swallowed here;
        # the tree's guard serializes any scan still running in its thread.
        watcher.cancel()
    tree_exited = await finish_worker_tree(
        tree,
        started_at=started_at,
        shutdown_timeout=shutdown_timeout,
        logger=logger,
        log_namespace=log_namespace,
    )
    if cancelled is not None:
        raise cancelled
    if require_owned_tree:
        return (
            tree_exited
            and owned_tree_captured
            and isinstance(getattr(process, "returncode", None), int)
        )
    return tree_exited


def _resolve_process_group_id(
    process: Any,
    terminate_process_group: bool,
    process_group_id: int | None,
) -> int | None:
    if not terminate_process_group or process_group_id is not None:
        return process_group_id if terminate_process_group else None
    pid = getattr(process, "pid", None)
    if isinstance(pid, int):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            return os.getpgid(pid)
    return None


async def _terminate_runtime_leader(
    process: Any,
    *,
    shutdown_timeout: float = 5.0,
    logger: _StructLogger | None = None,
    log_namespace: str | None = None,
    close_stdin: Callable[[Any], Awaitable[None]] | None = None,
    terminate_process_group: bool = False,
    process_group_id: int | None = None,
) -> None:
    """Best-effort runtime subprocess shutdown (SIGTERM then SIGKILL).

    Orchestrator-runtime superset of :func:`terminate_process`.  In addition to
    the duck-typed terminate/kill escalation it optionally closes a writable
    stdin pipe first (for runtimes that feed prompts via stdin, e.g. Codex) and
    logs per-step failures under *log_namespace* when a *logger* is supplied.

    Args:
        process: Subprocess object exposing ``terminate``/``kill``/``wait``.
        shutdown_timeout: Grace period before escalating to SIGKILL.
        logger: Optional structured logger for per-step failure events.
        log_namespace: Namespace prefix for failure log events.
        close_stdin: Optional coroutine to close the process stdin before
            terminating (best-effort).
        terminate_process_group: When true, signal the subprocess process group
            instead of only the immediate process.
        process_group_id: Pre-resolved process group id. Useful after the
            immediate subprocess has exited but descendants may still be alive.
    """
    pgid = process_group_id if terminate_process_group else None
    if terminate_process_group:
        if pgid is None:
            pid = getattr(process, "pid", None)
            if isinstance(pid, int):
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    pgid = os.getpgid(pid)

    process_exited = getattr(process, "returncode", None) is not None
    if process_exited and pgid is None:
        return

    if close_stdin is not None:
        await close_stdin(process)

    terminate_fn = getattr(process, "terminate", None)
    kill_fn = getattr(process, "kill", None)

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        elif callable(terminate_fn):
            terminate_fn()
        elif callable(kill_fn):
            kill_fn()
        else:
            return
    except ProcessLookupError:
        return
    except Exception as exc:
        if logger is not None:
            logger.warning(
                f"{log_namespace}.process_terminate_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )
        return

    if process_exited:
        try:
            await asyncio.sleep(shutdown_timeout)
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
            raise

        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, signal.SIGKILL)
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=shutdown_timeout)
        return
    except (TimeoutError, ProcessLookupError):
        pass
    except Exception as exc:
        if logger is not None:
            logger.warning(
                f"{log_namespace}.process_wait_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )
        return

    if pgid is None and not callable(kill_fn):
        return

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            kill_fn()
    except ProcessLookupError:
        return
    except Exception as exc:
        if logger is not None:
            logger.warning(
                f"{log_namespace}.process_kill_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )
        return

    with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, Exception):
        await asyncio.wait_for(process.wait(), timeout=shutdown_timeout)


async def terminate_process(
    process: Any,
    *,
    shutdown_timeout: float = 5.0,
) -> None:
    """Best-effort subprocess shutdown for timeouts and cancellation.

    Attempts SIGTERM first, then escalates to SIGKILL if the process
    does not exit within *shutdown_timeout* seconds.
    """
    if getattr(process, "returncode", None) is not None:
        return

    terminate_fn = getattr(process, "terminate", None)
    kill_fn = getattr(process, "kill", None)

    try:
        if callable(terminate_fn):
            terminate_fn()
        elif callable(kill_fn):
            kill_fn()
        else:
            return
    except ProcessLookupError:
        return
    except Exception:
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=shutdown_timeout)
        return
    except (TimeoutError, ProcessLookupError):
        pass
    except Exception:
        return

    if not callable(kill_fn):
        return

    with contextlib.suppress(ProcessLookupError, Exception):
        kill_fn()

    with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, Exception):
        await asyncio.wait_for(process.wait(), timeout=shutdown_timeout)


class RuntimeStreamMixin:
    """Shared stream/process helpers for CLI-backed completion adapters."""

    _provider_name: str
    _process_shutdown_timeout_seconds: float
    _default_completion_timeout_seconds: float = DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS

    def _effective_timeout_seconds(self) -> float:
        """Resolve the completion timeout ceiling; never returns ``None``.

        An explicit positive ``timeout`` wins.  ``None`` (the constructor
        default) falls back to :data:`DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS`
        so no wait on a child CLI process is ever unbounded.
        """
        timeout = getattr(self, "_timeout", None)
        if timeout is not None and timeout > 0:
            return float(timeout)
        return self._default_completion_timeout_seconds

    def _timeout_is_default_ceiling(self) -> bool:
        """Whether the effective timeout came from the module default."""
        timeout = getattr(self, "_timeout", None)
        return not (timeout is not None and timeout > 0)

    def _stream_line_reader(self) -> Callable[..., AsyncIterator[str]]:
        return iter_stream_lines

    def _stream_line_collector(self) -> Callable[..., Awaitable[list[str]]]:
        return collect_stream_lines

    def _process_terminator(self) -> Callable[..., Awaitable[None]]:
        return terminate_process

    def _stream_provider_name(self) -> str:
        return self._provider_name

    async def _iter_stream_lines(
        self,
        stream: asyncio.StreamReader | None,
        *,
        chunk_size: int = 16384,
    ) -> AsyncIterator[str]:
        async for line in self._stream_line_reader()(
            stream,
            chunk_size=chunk_size,
            provider=self._stream_provider_name(),
        ):
            yield line

    async def _collect_stream_lines(
        self,
        stream: asyncio.StreamReader | None,
    ) -> list[str]:
        return await self._stream_line_collector()(stream, provider=self._stream_provider_name())

    async def _terminate_process(self, process: Any) -> None:
        await self._process_terminator()(
            process,
            shutdown_timeout=self._process_shutdown_timeout_seconds,
        )


__all__ = [
    "DEFAULT_CLI_COMPLETION_TIMEOUT_SECONDS",
    "RuntimeStreamMixin",
    "collect_stream_lines",
    "iter_runtime_stream_lines",
    "iter_stream_lines",
    "malformed_event_message",
    "parse_json_event",
    "terminate_process",
    "terminate_runtime_process",
    "wait_runtime_exit",
]
