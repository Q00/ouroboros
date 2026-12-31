"""Bounded conflict file projections for execution and checkpoint replay."""

from __future__ import annotations

from collections.abc import Mapping

from ouroboros.orchestrator.parallel_executor_models import ACExecutionResult

DURABLE_CONFLICT_PATH_CHARS = 32_768


def _collect_result_conflict_files(result: ACExecutionResult) -> tuple[str, ...]:
    """Project one result node's exact local file set for recursive replay."""

    if result.conflict_files is not None:
        files = result.conflict_files
    else:
        collected: set[str] = set()
        for message in result.messages:
            if message.tool_name not in {"Write", "Edit"}:
                continue
            tool_input = message.data.get("tool_input")
            if not isinstance(tool_input, Mapping):
                continue
            file_path = tool_input.get("file_path")
            if isinstance(file_path, str) and file_path:
                collected.add(file_path)
        files = tuple(sorted(collected))
    if (
        not isinstance(files, tuple)
        or tuple(sorted(set(files))) != files
        or any(
            not isinstance(path, str) or not path or len(path) > DURABLE_CONFLICT_PATH_CHARS
            for path in files
        )
    ):
        raise RuntimeError("durable conflict projection exceeds its bounds")
    return files


def _deserialize_conflict_files(value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not all(
            isinstance(path, str) and 0 < len(path) <= DURABLE_CONFLICT_PATH_CHARS for path in value
        )
        or value != sorted(set(value))
    ):
        raise RuntimeError("durable conflict projection is malformed")
    return tuple(value)


def integration_checkpoint_fields(
    results: list[ACExecutionResult], *, enabled: bool
) -> dict[str, dict[str, list[str]]]:
    """Persist each root's complete file projection, including nested work."""

    if not enabled:
        return {}

    def collect(result: ACExecutionResult) -> set[str]:
        paths = set(_collect_result_conflict_files(result))
        for child in result.sub_results:
            paths.update(collect(child))
        return paths

    return {
        "integration_conflict_files": {
            str(result.ac_index): sorted(collect(result)) for result in results
        }
    }


def restore_checkpoint_conflict_files(
    state: Mapping[str, object], ac_index: int
) -> tuple[str, ...] | None:
    """Restore a validated projection; older checkpoints have no projection."""
    if "integration_conflict_files" not in state:
        return None
    projection = state["integration_conflict_files"]
    if not isinstance(projection, Mapping) or str(ac_index) not in projection:
        raise RuntimeError("checkpoint conflict projection is incomplete")
    return _deserialize_conflict_files(projection[str(ac_index)])
