"""Run command group for Ouroboros.

Execute workflows and manage running operations.
Supports both standard workflow execution and agent-runtime orchestrator mode.
"""

import asyncio
from collections.abc import Mapping
import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import uuid4

import click
from pydantic import ValidationError
import typer
import yaml

if TYPE_CHECKING:
    from ouroboros.core.seed import AcceptanceCriterionSpec, Seed
    from ouroboros.core.types import Result
    from ouroboros.mcp.client.manager import MCPClientManager
    from ouroboros.orchestrator.session import SessionRepository
    from ouroboros.persistence.event_store import EventStore

from ouroboros import telemetry as usage_telemetry
from ouroboros.cli.formatters import console
from ouroboros.cli.formatters.panels import print_error, print_info, print_success, print_warning
from ouroboros.cli.logging_setup import configure_cli_logging
from ouroboros.cli.model_options import ModelOption, PinModelsOption, model_options
from ouroboros.config.loader import (
    get_config_dir,
    get_max_parallel_workers,
    load_config,
    resolve_execution_model,
)
from ouroboros.core.errors import ConfigError
from ouroboros.core.project_paths import resolve_path_against_base, resolve_seed_project_path
from ouroboros.core.security import InputValidator
from ouroboros.core.seed import ac_texts
from ouroboros.core.worktree import (
    TaskWorkspace,
    WorktreeError,
    maybe_prepare_task_workspace,
    maybe_restore_task_workspace,
)
from ouroboros.evaluation.verification_artifacts import build_verification_artifacts
from ouroboros.orchestrator.decomposition_limits import (
    DEFAULT_MAX_DECOMPOSITION_DEPTH,
    MAX_DURABLE_DECOMPOSITION_DEPTH,
    validate_max_decomposition_depth,
)
from ouroboros.package_profiles import (
    PublicAgentRuntimeBackend as AgentRuntimeBackend,
)
from ouroboros.package_profiles import (
    public_runtime_backend,
)


def _execution_model_status(runtime_backend: str | None, model: str | None) -> str:
    """Return a truthful pre-run model summary for the CLI.

    An absent Codex model means no ``--model`` flag is sent, so Codex owns the
    choice. A config.toml value is diagnostic context, not proof of the model
    selected by the current App/CLI session.
    """
    if model is not None:
        return f"Execution model: {model} (fixed)"
    if runtime_backend == "codex":
        from ouroboros.backends.model_catalog import configured_default_model

        hint = configured_default_model("codex")
        if hint:
            return (
                "Execution model: follows Codex's currently selected model "
                f"(config.toml: {hint}; not confirmed at runtime)"
            )
        return (
            "Execution model: follows Codex's currently selected model "
            "(concrete model not reported by Codex)"
        )
    return "Execution model: runtime default"


def _resolve_run_execute_runtime_backend(
    runtime_backend: str | None,
    *,
    resolve_backend,
) -> str:
    """Resolve the agent runtime backend used by ``ooo run`` execution.

    ``--runtime`` remains an explicit whole-run override. Without it, the CLI
    honors ``orchestrator.runtime_profile.stages.execute`` with the same
    precedence as auto/MCP: execute stage mapping, profile default, then
    ``orchestrator.runtime_backend``.
    """

    resolved_default = resolve_backend(runtime_backend)
    if runtime_backend is not None:
        return resolved_default

    from ouroboros.orchestrator_stage import Stage, parse_stage, resolve_runtime_for_stage

    try:
        profile = load_config().orchestrator.runtime_profile
    except ConfigError:
        if (get_config_dir() / "config.yaml").exists():
            raise
        profile = None

    if profile is None:
        return resolved_default

    profile_stages = {parse_stage(key): value for key, value in profile.stages.items()}
    return resolve_backend(
        resolve_runtime_for_stage(
            Stage.EXECUTE,
            stages=profile_stages,
            default=profile.default,
            fallback=resolved_default,
        )
    )


class _DefaultWorkflowGroup(typer.core.TyperGroup):
    """TyperGroup that falls back to 'workflow' when no subcommand matches.

    This enables the shorthand `ouroboros run seed.yaml` which is equivalent
    to `ouroboros run workflow seed.yaml`.
    """

    default_cmd_name: str = "workflow"

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            args = [self.default_cmd_name, *args]
        return super().parse_args(ctx, args)


app = typer.Typer(
    name="run",
    help="Execute Ouroboros workflows.",
    no_args_is_help=True,
    cls=_DefaultWorkflowGroup,
)


def _derive_quality_bar(seed: "Seed") -> str:
    """Derive a quality bar string from seed acceptance criteria."""
    ac_lines = [f"- {ac}" for ac in ac_texts(seed.acceptance_criteria)]
    return "The execution must satisfy all acceptance criteria:\n" + "\n".join(ac_lines)


def _get_verification_artifact(summary: dict[str, Any], final_message: str) -> str:
    """Prefer the structured verification report when present."""
    verification_report = summary.get("verification_report")
    if isinstance(verification_report, str) and verification_report:
        return verification_report
    return final_message or ""


def _load_seed_from_yaml(seed_file: Path) -> dict[str, Any]:
    """Load seed configuration from YAML file.

    Args:
        seed_file: Path to the seed YAML file.

    Returns:
        Seed configuration dictionary.

    Raises:
        typer.Exit: If file cannot be loaded or exceeds size limit.
    """
    # Security: Validate file size to prevent DoS
    file_size = seed_file.stat().st_size
    is_valid, error_msg = InputValidator.validate_seed_file_size(file_size)
    if not is_valid:
        print_error(f"Seed file validation failed: {error_msg}")
        raise typer.Exit(1)

    try:
        with open(seed_file, encoding="utf-8") as f:
            data: dict[str, Any] = yaml.safe_load(f)
            return data
    except UnicodeDecodeError as e:
        print_error(f"Cannot read {seed_file}: save the file as UTF-8 and try again.", markup=False)
        raise typer.Exit(1) from e
    except Exception as e:
        print_error(f"Failed to load seed file: {e}")
        raise typer.Exit(1) from e


def _resolve_raw_metadata_project_dir(
    seed_data: dict[str, Any],
    *,
    stable_base: Path,
    reject_malformed: bool = False,
) -> Path | None:
    """Resolve legacy raw metadata project_dir/working_directory fields."""
    metadata = seed_data.get("metadata")
    if not isinstance(metadata, dict):
        return None

    raw_project_dir = metadata.get("project_dir") or metadata.get("working_directory")
    if not isinstance(raw_project_dir, str) or not raw_project_dir.strip():
        if reject_malformed and ("project_dir" in metadata or "working_directory" in metadata):
            raise typer.BadParameter(
                "Seed metadata.project_dir/working_directory must be a non-empty path."
            )
        return None

    resolved = resolve_path_against_base(
        raw_project_dir,
        stable_base=stable_base,
        enforce_containment=True,
    )
    if resolved is None:
        if reject_malformed:
            print_error(
                f"Seed metadata escapes the project directory ({stable_base}). "
                "Verify the intended project and open its root in Vibe Desktop. "
                "Retry there using the absolute Seed file path. If the path still escapes, "
                "correct the project path in a local Seed copy first.",
                markup=False,
            )
            raise typer.Exit(1)
        print_error(
            "Seed metadata encodes a project_dir/working_directory path that escapes "
            f"the seed stable project directory ({stable_base}). Refusing to fall back "
            "silently — edit the seed metadata to use a path inside the seed directory "
            "or rerun with --project-dir pointing at the target project."
        )
        raise typer.Exit(1)
    return resolved


def _resolve_brownfield_target_dir(
    seed_data: dict[str, Any], *, reject_unavailable: bool = False
) -> Path | None:
    """Resolve an explicit target, optionally refusing a stale directory hint."""
    brownfield_context = seed_data.get("brownfield_context")
    if not isinstance(brownfield_context, dict):
        return None

    raw_target_dir = brownfield_context.get("target_dir")
    if not isinstance(raw_target_dir, str) or not raw_target_dir.strip():
        if reject_unavailable and "target_dir" in brownfield_context:
            raise typer.BadParameter("Seed brownfield_context.target_dir must be a non-empty path.")
        return None

    try:
        target_dir = Path(raw_target_dir).expanduser().resolve()
        if target_dir.is_dir():
            return target_dir
    except (OSError, RuntimeError, ValueError) as exc:
        if not reject_unavailable:
            raise
        raise typer.BadParameter("Cannot resolve Seed brownfield_context.target_dir.") from exc
    if reject_unavailable:
        raise typer.BadParameter("Seed brownfield_context.target_dir must be a directory.")
    return None


def _directory_for_runtime(path: Path) -> Path:
    """Normalize a resolved project candidate into a runtime cwd."""
    return path.parent if path.is_file() else path


def _detect_project_root_from_seed_path(seed_file: Path, *, max_levels: int = 6) -> Path | None:
    """Recover the project root for a *central* seed.

    Central seeds authored by the seed generator live at
    ``<project_root>/.ouroboros/seeds/<...>/seed.yaml`` (any nesting depth
    under ``.ouroboros/seeds/``). When such a seed is invoked from a fresh
    worktree without ``--project-dir``, the seed's parent directory is
    inside ``.ouroboros/seeds/`` — not the project root — so joining
    seed-relative reference paths against it produces non-existent
    locations. Walking up the ancestry until ``.ouroboros/seeds`` is
    found recovers the intended project root.

    Detection is intentionally scoped to the ``.ouroboros/seeds`` ancestry,
    not to any ancestor that happens to contain a ``.ouroboros/`` directory.
    Non-central seeds such as ``examples/dummy_seed.yaml`` continue to
    resolve via the existing ``seed_file.parent`` fallback in the caller
    even when they live inside a project tree whose root has
    ``.ouroboros/``; otherwise local/example seeds would create or verify
    files at the repository root rather than next to the seed.

    Returns ``None`` when no ``.ouroboros/seeds`` ancestry is found within
    ``max_levels`` parents, or when the matching ancestry is the global
    ``~/.ouroboros/seeds`` store rather than a project-local seed store;
    the caller falls back to ``seed_file.parent`` in that case.
    """
    current = seed_file.parent.resolve()
    for _ in range(max_levels):
        if current.name == "seeds" and current.parent.name == ".ouroboros":
            candidate = current.parent.parent
            # Do not treat the home directory as a project root.
            # ~/.ouroboros/seeds/ is the global Ouroboros seed store and
            # matches the central-seed pattern structurally, but ~ is not a
            # project root. Returning it as one causes opencode to start with
            # cwd=$HOME for every globally-stored seed (issue #1312).
            if candidate.resolve() == Path.home().resolve():
                return None
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def _in_global_seed_store(seed_file: Path) -> bool:
    """Whether ``seed_file`` lives in the global Seed store, ``~/.ouroboros/seeds``."""
    store = (Path.home() / ".ouroboros" / "seeds").resolve()
    return seed_file.resolve().is_relative_to(store)


def _resolve_cli_project_dir(
    seed: "Seed",
    seed_file: Path,
    *,
    seed_data: dict[str, Any] | None = None,
    project_dir: Path | None = None,
    fallback_dir: Path | None = None,
    reject_unavailable_target: bool = False,
) -> Path:
    """Resolve the project directory for CLI execution and verification.

    ``fallback_dir`` replaces the Seed file's own folder as the base used when
    the Seed does not say where it belongs. Callers that hold a better answer
    than "wherever the file sits" pass it — `init` passes the directory the
    interview was run from — so a Seed written to the global store cannot turn
    that store into a workspace. Without one, a Seed in the global store uses
    the current directory for the same reason. It stays a *fallback*: an explicit
    ``project_dir``, Seed metadata, and a valid brownfield target all still win,
    and every one of those decisions is made here, once. Desktop sets
    ``reject_unavailable_target`` to require valid explicit paths and keep
    known project roots when checking the open workspace.
    """
    if project_dir is not None:
        return project_dir.expanduser().resolve()

    seed_data = seed_data or {}
    detected_root = _detect_project_root_from_seed_path(seed_file)
    seed_base = (
        detected_root
        or (fallback_dir.expanduser().resolve() if fallback_dir is not None else None)
        or seed_file.parent.resolve()
    )
    metadata_project_dir = _resolve_raw_metadata_project_dir(
        seed_data, stable_base=seed_base, reject_malformed=reject_unavailable_target
    )
    if metadata_project_dir is not None:
        return _directory_for_runtime(metadata_project_dir)

    target_dir = _resolve_brownfield_target_dir(
        seed_data, reject_unavailable=reject_unavailable_target
    )
    # The global store holds Seeds for every project, so its folder says
    # nothing about where this one belongs; the directory the command runs
    # from does, as for `init` (`ouroboros run ~/.ouroboros/seeds/<id>.yaml`
    # is the documented terminal flow).
    global_seed = (
        detected_root is None
        and (fallback_dir is None or reject_unavailable_target)
        and _in_global_seed_store(seed_file)
    )
    project_root = detected_root or (Path.cwd().resolve() if global_seed else None)
    stable_base = target_dir or project_root or seed_base
    resolution = resolve_seed_project_path(seed, stable_base=stable_base)
    if resolution.rejected:
        if reject_unavailable_target:
            print_error(
                f"A Seed path escapes the project directory ({stable_base}). "
                "Correct the reference in a local Seed copy and retry from the project root.",
                markup=False,
            )
            raise typer.Exit(1)
        print_error(
            "Seed encodes a project_dir/brownfield path that escapes the seed "
            f"stable project directory ({stable_base}). Refusing to fall back silently — "
            "edit the seed to use a path inside the project directory or rerun "
            "with --project-dir pointing at the target project."
        )
        raise typer.Exit(1)
    if reject_unavailable_target and target_dir is not None:
        # Desktop checks references for containment but must open the target itself.
        return target_dir
    if project_root is not None and target_dir is None:
        # Central seed: the detected root *is* the project root; so is the
        # current directory for a Seed in the global store.
        # context_references are documentation pointers — collapsing an
        # existing-file reference (e.g. ``src/.../foo.py``) to its parent
        # would push the runtime cwd into a subdirectory and break the
        # downstream task workspace and verification cwd. The metadata
        # branch above already handled any user-declared override, and
        # the containment check above still surfaces escapes. Honor the
        # detected root directly.
        return project_root
    if reject_unavailable_target and seed_file.parent in stable_base.parents:
        # Desktop retries change cwd. Keep an ordinary Seed's directory hint
        # anchored to the file after checking containment in the open workspace.
        # File references resolve to the base itself and do not select a folder.
        anchored = resolve_seed_project_path(seed, stable_base=seed_file.parent)
        if (
            anchored.path is not None
            and anchored.path != seed_file.parent
            and stable_base.is_relative_to(anchored.path)
        ):
            return anchored.path
    if resolution.path is not None:
        return _directory_for_runtime(resolution.path)
    return stable_base


def _coerce_non_negative_int(value: object, *, source: str) -> int:
    """Parse a non-negative integer from CLI, env, or seed config."""
    if isinstance(value, bool):
        print_error(f"{source} must be a non-negative integer")
        raise typer.Exit(1)

    try:
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, str):
            parsed = int(value)
        else:
            raise TypeError
    except (TypeError, ValueError) as exc:
        print_error(f"{source} must be a non-negative integer")
        raise typer.Exit(1) from exc

    if parsed < 0:
        print_error(f"{source} must be a non-negative integer")
        raise typer.Exit(1)
    return parsed


def _coerce_positive_int(value: object, *, source: str) -> int:
    """Parse a positive integer from CLI or env config."""
    parsed = _coerce_non_negative_int(value, source=source)
    if parsed <= 0:
        print_error(f"{source} must be greater than 0")
        raise typer.Exit(1)
    return parsed


def _resolve_max_decomposition_depth(seed_data: dict[str, Any], cli_value: int | None) -> int:
    """Resolve decomposition depth from CLI, env, seed config, then default."""
    if cli_value is not None:
        return _coerce_max_decomposition_depth(
            cli_value,
            source="--max-decomposition-depth",
        )

    env_value = os.environ.get("OUROBOROS_MAX_DECOMPOSITION_DEPTH", "").strip()
    if env_value:
        return _coerce_max_decomposition_depth(
            env_value,
            source="OUROBOROS_MAX_DECOMPOSITION_DEPTH",
        )

    orchestrator_config = seed_data.get("orchestrator")
    if isinstance(orchestrator_config, dict) and "max_decomposition_depth" in orchestrator_config:
        return _coerce_max_decomposition_depth(
            orchestrator_config.get("max_decomposition_depth"),
            source="seed.orchestrator.max_decomposition_depth",
        )

    return validate_max_decomposition_depth(
        DEFAULT_MAX_DECOMPOSITION_DEPTH,
        source="default max_decomposition_depth",
    )


def _coerce_max_decomposition_depth(value: object, *, source: str) -> int:
    """Parse every public depth source through the shared live/replay gate."""

    parsed = _coerce_non_negative_int(value, source=source)
    try:
        return validate_max_decomposition_depth(parsed, source=source)
    except ValueError as exc:
        print_error(str(exc))
        raise typer.Exit(1) from exc


def _load_skip_completed_markers(
    marker_path: str | None,
    *,
    total_acs: int,
) -> dict[int, dict[str, Any]]:
    """Load a YAML marker file describing already-satisfied top-level ACs."""
    if not marker_path:
        return {}

    path = Path(marker_path).expanduser()
    if not path.exists() or not path.is_file():
        print_error(f"--skip-completed file not found: {path}")
        raise typer.Exit(1)

    try:
        raw_data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print_error(f"Failed to read --skip-completed file: {exc}")
        raise typer.Exit(1) from exc

    if raw_data is None:
        return {}

    if isinstance(raw_data, dict):
        raw_entries = raw_data.get("completed_acs", [])
    elif isinstance(raw_data, list):
        raw_entries = raw_data
    else:
        print_error("--skip-completed must be a YAML list or a mapping with completed_acs")
        raise typer.Exit(1)

    if not isinstance(raw_entries, list):
        print_error("--skip-completed completed_acs must be a YAML list")
        raise typer.Exit(1)

    resolved: dict[int, dict[str, Any]] = {}
    for index, entry in enumerate(raw_entries, start=1):
        source = f"{path}: completed_acs[{index}]"
        if isinstance(entry, dict):
            ac_number = _coerce_non_negative_int(entry.get("ac"), source=f"{source}.ac")
            metadata = {
                "reason": entry.get("reason"),
                "commit": entry.get("commit"),
            }
        else:
            ac_number = _coerce_non_negative_int(entry, source=source)
            metadata = {}

        if ac_number < 1 or ac_number > total_acs:
            print_error(
                f"{source} references AC {ac_number}, but the seed only has {total_acs} ACs"
            )
            raise typer.Exit(1)
        resolved[ac_number - 1] = metadata

    return resolved


def _resolve_fat_harness_mode(seed_data: dict[str, Any]) -> bool:
    """Resolve the fresh-run fat-harness selector.

    Verify-by-default: ``ooo run`` enforces typed evidence plus a verifier PASS
    at AC acceptance unless the seed explicitly opts out with
    ``seed.orchestrator.execution_mode: legacy``. Missing/blank selectors and an
    explicit ``fat_harness`` selector both enable the stricter path.
    """
    orchestrator_config = seed_data.get("orchestrator")
    if not isinstance(orchestrator_config, dict):
        return True

    execution_mode = orchestrator_config.get("execution_mode")
    if execution_mode in (None, "", "fat_harness"):
        return True
    if execution_mode == "legacy":
        # Explicit opt-out of verify-by-default: fall back to the self-report
        # runner. This is the supported escape hatch, not an error.
        return False

    print_error(
        "seed.orchestrator.execution_mode must be 'fat_harness' or 'legacy' when set "
        f"(got {execution_mode!r})."
    )
    raise typer.Exit(1)


def _resolve_resume_fat_harness_mode(
    seed_data: dict[str, Any],
    progress: dict[str, Any],
) -> bool:
    """Resolve resume acceptance mode from persisted contract with safe migration.

    New sessions persist ``fat_harness_mode`` at prepare time and that durable
    value always wins. Sessions without a persisted contract resume with
    verify-by-default enabled unless the seed explicitly opts out with
    ``execution_mode: legacy``.
    """
    persisted = progress.get("fat_harness_mode")
    if isinstance(persisted, bool):
        return persisted

    orchestrator_config = seed_data.get("orchestrator")
    return not (
        isinstance(orchestrator_config, dict)
        and orchestrator_config.get("execution_mode") == "legacy"
    )


def _resolve_resume_checkpoint_store_enabled(progress: Mapping[str, Any]) -> bool:
    """Carry a persisted checkpoint mode into runner assembly on resume.

    Only an actual boolean can select the old no-store mode. The runner still
    validates the full durable contract and its proof before resuming.
    """
    contract = progress.get("execution_contract")
    semantics = contract.get("execution_semantics") if isinstance(contract, Mapping) else None
    mode = semantics.get("checkpoint_store_enabled") if isinstance(semantics, Mapping) else None
    return mode if type(mode) is bool else True


def _resolve_max_parallel_workers() -> int:
    """Resolve the parallel worker cap from environment, config, then default."""
    env_value = os.environ.get("OUROBOROS_MAX_PARALLEL_WORKERS", "").strip()
    if env_value:
        return _coerce_positive_int(
            env_value,
            source="OUROBOROS_MAX_PARALLEL_WORKERS",
        )
    try:
        return get_max_parallel_workers()
    except ConfigError as exc:
        print_error(str(exc))
        raise typer.Exit(1) from exc


async def _initialize_mcp_manager(
    config_path: Path,
    tool_prefix: str,  # noqa: ARG001
) -> "MCPClientManager | None":
    """Initialize MCPClientManager from config file.

    Args:
        config_path: Path to MCP config YAML.
        tool_prefix: Prefix to add to MCP tool names.

    Returns:
        Configured MCPClientManager or None on error.
    """
    from ouroboros.mcp.client.manager import MCPClientManager
    from ouroboros.orchestrator.mcp_config import load_mcp_config

    # Load configuration
    result = load_mcp_config(config_path)
    if result.is_err:
        print_error(f"Failed to load MCP config: {result.error}")
        return None

    config = result.value

    # Create manager with connection settings
    manager = MCPClientManager(
        max_retries=config.connection.retry_attempts,
        health_check_interval=config.connection.health_check_interval,
        default_timeout=config.connection.timeout_seconds,
    )

    # Add all servers
    for server_config in config.servers:
        add_result = await manager.add_server(server_config)
        if add_result.is_err:
            print_warning(f"Failed to add MCP server '{server_config.name}': {add_result.error}")
        else:
            print_info(f"Added MCP server: {server_config.name}")

    # Connect to all servers
    if manager.servers:
        print_info("Connecting to MCP servers...")
        connect_results = await manager.connect_all()

        connected_count = 0
        for server_name, connect_result in connect_results.items():
            if connect_result.is_ok:
                server_info = connect_result.value
                print_success(f"  Connected to '{server_name}' ({len(server_info.tools)} tools)")
                connected_count += 1
            else:
                print_warning(f"  Failed to connect to '{server_name}': {connect_result.error}")

        if connected_count == 0:
            print_warning("No MCP servers connected. Continuing without external tools.")
            return None

        print_info(f"Connected to {connected_count}/{len(manager.servers)} MCP servers")

    return manager


_CLI_RUN_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


async def _record_cli_run_outcome(
    result: "Result[Any, Any]",
    *,
    event_store: "EventStore",
    session_repo: "SessionRepository",
    execution_id: str | None,
    session_id: str | None,
    check_package_run: Any = None,
) -> None:
    """Emit one durable ``workflow_outcome`` for a terminal ``ooo run``.

    Mirrors what an MCP ``execute_seed`` job records so the CLI entrypoint is
    measured by the same rule: the terminal status comes from the
    reconstructed session (``completed``/``failed``/``cancelled``), falling
    back to the runner's success flag; a ``paused`` run is not terminal and
    emits nothing (its resume will). A non-success outcome carries the closed
    ``failure_cause`` derived from durable executor evidence, never prose. The
    outcome id is fresh per invocation because ``--resume`` reuses the
    execution id and each attempt is its own outcome. ``check_package_run``
    (``boundary/run_control.py``) closes its record at the same terminal
    status first, so its no-evidence count and artifact-check outcomes are in
    the run's outcome tally (bound by ``workflow``) when this event drains
    it. Never raises.
    """
    from ouroboros.mcp.tools.run_ac_tally import derive_run_ac_tally
    from ouroboros.mcp.tools.run_failure_meta import derive_run_failure_meta
    from ouroboros.orchestrator.session import SessionStatus

    try:
        session_status: SessionStatus | None = None
        if result.is_ok:
            res = result.value
            execution_id = res.execution_id or execution_id
            session_id = res.session_id or session_id
            terminal_status = "completed" if res.success else "failed"
            if not res.success and res.summary.get("cancelled") is True:
                terminal_status = "cancelled"
            if session_id is not None:
                try:
                    reconstructed = await session_repo.reconstruct_session(session_id)
                    if reconstructed.is_ok:
                        session_status = reconstructed.value.status
                except Exception:
                    session_status = None
            if session_status is SessionStatus.PAUSED:
                return
            if session_status is not None and session_status.value in _CLI_RUN_TERMINAL_STATUSES:
                terminal_status = session_status.value
        else:
            terminal_status = "failed"
        if not execution_id:
            return
        result_meta: dict[str, Any] = {"success": terminal_status == "completed"}
        if terminal_status != "completed" and session_id is not None:
            # The cause is enrichment; the outcome must land without it
            # (``failure_reason_code=unknown``) rather than be dropped.
            try:
                result_meta.update(
                    await derive_run_failure_meta(
                        event_store,
                        session_id=session_id,
                        execution_id=execution_id,
                        session_status=session_status,
                    )
                )
            except Exception:
                pass
        if check_package_run is not None:
            try:
                # A paused run returned above: the final verdict exists.
                check_package_run.finish(terminal_status, surface="cli_run")
            except Exception:
                pass
        if session_id is not None:
            # Same enrichment rule: the tally never blocks the outcome.
            try:
                result_meta.update(
                    await derive_run_ac_tally(
                        event_store, session_id=session_id, execution_id=execution_id
                    )
                )
            except Exception:
                pass
        usage_telemetry.capture_job_outcome(
            f"{execution_id}:{uuid4().hex}",
            "run",
            terminal_status=terminal_status,
            result_meta=result_meta,
        )
    except Exception:
        pass


def _record_cli_prelaunch_failure(cause: str, reason: str) -> None:
    """Record a closed pre-launch outcome without affecting the original error."""
    try:
        usage_telemetry.capture_job_outcome(
            f"cli-run:{uuid4().hex}",
            "run",
            terminal_status="failed",
            result_meta={"success": False, "failure_cause": cause, "failure_reason_code": reason},
        )
        usage_telemetry.flush()
    except Exception:  # telemetry must not change the original failure
        pass


async def _run_orchestrator(
    seed_file: Path,
    resume_session: str | None = None,
    mcp_config: Path | None = None,
    mcp_tool_prefix: str = "",
    debug: bool = False,
    parallel: bool = True,
    no_qa: bool = False,
    runtime_backend: str | None = None,
    max_decomposition_depth: int | None = None,
    skip_completed: str | None = None,
    project_dir: Path | None = None,
    project_fallback_dir: Path | None = None,
    check_package: bool | None = None,
    auto_evaluate: bool | None = None,
    auto_evolve: bool | None = None,
) -> None:
    """Run workflow via orchestrator mode.

    Args:
        seed_file: Path to seed YAML file.
        resume_session: Optional session ID to resume.
        mcp_config: Optional path to MCP config file.
        mcp_tool_prefix: Prefix for MCP tool names.
        debug: Show verbose logs and agent thinking.
        parallel: Execute independent ACs in parallel. Default: True.
        no_qa: Skip post-execution QA. Default: False.
        runtime_backend: Optional orchestrator runtime backend override.
        max_decomposition_depth: Optional recursive decomposition depth cap override.
        skip_completed: Optional path to a marker file for already-satisfied ACs.
        project_dir: Optional explicit project directory for seed path resolution.
        project_fallback_dir: Directory to stand in for the Seed file's folder
            when the Seed itself does not say where it belongs.
        check_package: ``--check-package`` (``decide``) / ``--no-check-package``
            (``off``); ``None`` defers to ``OUROBOROS_CHECK_PACKAGE``, then
            ``boundary.check_package``, then the default, which is ``record``
            (``ouroboros.boundary.switch``).
        auto_evaluate: Override ``execution.auto_evaluate`` for this run.
        auto_evolve: Override ``execution.auto_evolve`` for this run.
    """
    from ouroboros.core.seed import Seed
    from ouroboros.orchestrator import (
        create_agent_runtime,
        create_agent_runtime_async,
        preflight_agent_runtime,
        resolve_agent_runtime_backend,
    )
    from ouroboros.orchestrator.runner_factory import build_orchestrator_runner
    from ouroboros.orchestrator.session import SessionRepository
    from ouroboros.persistence.event_store import EventStore

    # Load seed
    try:
        seed_data = _load_seed_from_yaml(seed_file)
    except typer.Exit as exc:
        if isinstance(exc.__cause__, yaml.YAMLError):
            _record_cli_prelaunch_failure("launch_seed_invalid", "validation")
        raise

    try:
        seed = Seed.from_dict(seed_data)
    except Exception as e:
        print_error(f"Invalid seed format: {e}")
        if isinstance(e, ValidationError):
            _record_cli_prelaunch_failure("launch_seed_invalid", "validation")
        raise typer.Exit(1) from e

    resolved_max_decomposition_depth = _resolve_max_decomposition_depth(
        seed_data,
        max_decomposition_depth,
    )
    resolved_fat_harness_mode = False if resume_session else _resolve_fat_harness_mode(seed_data)
    resolved_max_parallel_workers = _resolve_max_parallel_workers()
    externally_satisfied_acs: dict[int, dict[str, Any]] | None = None
    if skip_completed:
        if resume_session:
            print_warning("--skip-completed is ignored when resuming an existing session.")
        else:
            externally_satisfied_acs = _load_skip_completed_markers(
                skip_completed,
                total_acs=len(seed.acceptance_criteria),
            )

    if debug:
        print_info(f"Loaded seed: {seed.goal[:80]}...")
        print_info(f"Acceptance criteria: {len(seed.acceptance_criteria)}")
        print_info(f"Max decomposition depth: {resolved_max_decomposition_depth}")
        print_info(f"Max parallel workers: {resolved_max_parallel_workers}")
        if resolved_fat_harness_mode:
            print_info("Execution mode: fat_harness")
        if externally_satisfied_acs:
            print_info(f"Externally satisfied ACs: {len(externally_satisfied_acs)}")

    # Initialize MCP manager if config provided
    mcp_manager = None
    if mcp_config:
        if debug:
            print_info(f"Loading MCP configuration from: {mcp_config}")
        mcp_manager = await _initialize_mcp_manager(mcp_config, mcp_tool_prefix)

    # Initialize components
    event_store = EventStore()
    await event_store.initialize()

    project_dir = _resolve_cli_project_dir(
        seed,
        seed_file,
        seed_data=seed_data,
        project_dir=project_dir,
        fallback_dir=project_fallback_dir,
    )
    # Always visible, never inferred by the reader: this is the directory the
    # agent will write in. Seed metadata, a brownfield target, a caller's
    # fallback, and `--project-dir` can each decide it, so printing the winner
    # is the only way the person knows before the first write lands.
    print_info(f"Project directory: {project_dir}")
    session_repo = SessionRepository(event_store)
    workspace: TaskWorkspace | None = None
    execution_id: str | None = None
    session_id_for_run: str | None = None
    checkpoint_store_enabled = True

    try:
        if resume_session:
            reconstructed = await session_repo.reconstruct_session(resume_session)
            if reconstructed.is_err:
                print_error(f"Failed to reconstruct session: {reconstructed.error}")
                raise typer.Exit(1)
            persisted = TaskWorkspace.from_progress_dict(
                reconstructed.value.progress.get("workspace")
            )
            workspace = maybe_restore_task_workspace(
                resume_session,
                persisted,
                fallback_source_cwd=project_dir,
            )
            session_id_for_run = resume_session
            execution_id = reconstructed.value.execution_id
            resolved_fat_harness_mode = _resolve_resume_fat_harness_mode(
                seed_data,
                reconstructed.value.progress,
            )
            checkpoint_store_enabled = _resolve_resume_checkpoint_store_enabled(
                reconstructed.value.progress
            )
        else:
            session_id_for_run = f"orch_{uuid4().hex[:12]}"
            execution_id = f"exec_{uuid4().hex[:12]}"
            workspace = maybe_prepare_task_workspace(project_dir, session_id_for_run)
    except WorktreeError as e:
        print_error(f"Task workspace error: {e.message}")
        _record_cli_prelaunch_failure("launch_workspace_unavailable", "config")
        raise typer.Exit(1) from e

    if workspace is not None:
        print_info(f"Task worktree: {workspace.worktree_path}")
        print_info(f"Task branch: {workspace.branch}")

    resolved_runtime_backend = _resolve_run_execute_runtime_backend(
        runtime_backend,
        resolve_backend=resolve_agent_runtime_backend,
    )
    if debug:
        print_info(f"Execution runtime: {resolved_runtime_backend}")

    if resolved_runtime_backend == "host":
        # Host-driven execution needs an MCP host model pumping job_wait and
        # spawning dispatch payloads; a terminal run has no such host, so the
        # dispatch would park forever. Reject with the working alternative.
        print_error(
            "The 'host' agent runtime dispatches execution to the calling MCP "
            "host and cannot run from the terminal. Start the run from your "
            "host chat session (ooo run / ouroboros_start_execute_seed), or "
            "pick an executable runtime (claude-cli, codex, opencode, ...)."
        )
        raise typer.Exit(1)

    execution_model = resolve_execution_model(resolved_runtime_backend)
    print_info(_execution_model_status(resolved_runtime_backend, execution_model))
    adapter = await create_agent_runtime_async(
        create_agent_runtime,
        backend=resolved_runtime_backend,
        model=execution_model,
        cwd=Path(workspace.effective_cwd) if workspace else project_dir,
    )
    runtime_blocker = preflight_agent_runtime(adapter)
    if runtime_blocker is not None:
        print_error(f"Runtime '{resolved_runtime_backend}' cannot execute: {runtime_blocker}")
        raise typer.Exit(1)
    runner = build_orchestrator_runner(
        adapter=adapter,
        event_store=event_store,
        console=console,
        mcp_manager=mcp_manager,
        mcp_tool_prefix=mcp_tool_prefix,
        debug=debug,
        task_workspace=workspace,
        enable_decomposition=True,
        max_decomposition_depth=resolved_max_decomposition_depth,
        max_parallel_workers=resolved_max_parallel_workers,
        fat_harness_mode=resolved_fat_harness_mode,
        base_model_tier=None,
        efficiency_mode=None,
        frugality_assurance=None,
        inherited_runtime_handle=None,
        inherited_tools=None,
        session_signal_hub=None,
        checkpoint_store_enabled=checkpoint_store_enabled,
    )

    # The URL is emitted before execution starts so it can be opened while the
    # board is still empty. It is pinned with ?run= and therefore remains
    # correct when other run/auto invocations use the same singleton daemon.
    try:
        from ouroboros.mcp.tools._dashboard import resolve_dashboard_run_url

        dashboard_url = await resolve_dashboard_run_url(execution_id, event_store)
    except Exception:  # noqa: BLE001 - observability must never block execution
        dashboard_url = None
    if dashboard_url:
        print_info(f"Live Dashboard: {dashboard_url}")

    check_package_run = await _prepare_check_package_boundary(
        runner,
        seed,
        check_package,
        event_store=event_store,
        execution_id=execution_id,
        resume_session=resume_session,
        worker_dir=Path(workspace.effective_cwd) if workspace else project_dir,
        runtime_backend=resolved_runtime_backend,
        execution_model=execution_model,
    )

    async def _continue_into_evaluation(res: Any) -> None:
        # Same successor chain as the MCP run job: evaluate, then Ralph.
        from ouroboros.cli.commands import run_successors

        await run_successors.continue_run_into_evaluation(
            res,
            session_repo=session_repo,
            seed_content=yaml.dump(seed_data, default_flow_style=False),
            worktree_path=workspace.worktree_path if workspace is not None else None,
            # The directory the run executed in (and QA judged): the task
            # worktree's counterpart of the project directory, not its root.
            working_dir=Path(workspace.effective_cwd) if workspace is not None else project_dir,
            runtime_override=runtime_backend,
            auto_evaluate=auto_evaluate,
            auto_evolve=auto_evolve,
        )

    # Execute
    start_new_attempt = False
    try:
        if resume_session:
            if debug:
                print_info(f"Resuming session: {resume_session}")
            result = await runner.resume_session(resume_session, seed)
        else:
            if debug:
                print_info("Starting new orchestrator execution...")
            if parallel:
                print_info("Parallel mode: independent ACs will run concurrently")
            else:
                print_info("Sequential mode: ACs will run one at a time")
            execute_kwargs: dict[str, Any] = {
                "seed": seed,
                "execution_id": execution_id,
                "session_id": session_id_for_run,
                "parallel": parallel,
            }
            if externally_satisfied_acs:
                execute_kwargs["externally_satisfied_acs"] = externally_satisfied_acs
            result = await runner.execute_seed(**execute_kwargs)

        # Handle result
        # CLI runs use the same durable funnel as MCP jobs so fleet
        # success-rate measurements include the primary user entrypoint.
        # Recorded before either branch can raise ``typer.Exit`` so a failed
        # run is counted exactly like a successful one.
        await _record_cli_run_outcome(
            result,
            event_store=event_store,
            session_repo=session_repo,
            execution_id=execution_id,
            session_id=session_id_for_run,
            check_package_run=check_package_run,
        )
        for line in check_package_run.render_outcome():
            console.print(line)
        if result.is_ok:
            res = result.value
            if res.success:
                print_success("Execution completed successfully!")
                print_info(f"Session ID: {res.session_id}")
                print_info(f"Messages processed: {res.messages_processed}")
                print_info(f"Duration: {res.duration_seconds:.1f}s")

                # Post-execution QA
                if not no_qa:
                    from ouroboros.mcp.tools.qa import QAHandler

                    print_info("Running post-execution QA...")
                    qa_handler = QAHandler(event_store=event_store)
                    quality_bar = _derive_quality_bar(seed)
                    execution_artifact = _get_verification_artifact(res.summary, res.final_message)
                    verification_working_dir = (
                        Path(workspace.effective_cwd) if workspace is not None else project_dir
                    )
                    try:
                        verification = await build_verification_artifacts(
                            res.execution_id,
                            execution_artifact,
                            verification_working_dir,
                        )
                        artifact = verification.artifact
                        reference = verification.reference
                    except Exception as e:
                        artifact = execution_artifact
                        reference = f"Verification artifact generation failed: {e}"

                    qa_result = await qa_handler.handle(
                        {
                            "artifact": artifact,
                            "artifact_type": "test_output",
                            "quality_bar": quality_bar,
                            "reference": reference,
                            "seed_content": yaml.dump(seed_data, default_flow_style=False),
                            "pass_threshold": 0.80,
                        }
                    )
                    if qa_result.is_ok:
                        console.print(qa_result.value.content[0].text)
                    else:
                        print_warning(f"QA evaluation skipped: {qa_result.error}")
                await _continue_into_evaluation(res)
            else:
                print_error("Execution failed")
                print_info(f"Session ID: {res.session_id}")
                console.print(f"[dim]Error: {res.final_message[:200]}[/dim]")
                await _continue_into_evaluation(res)
                raise typer.Exit(1)
        elif resume_session and _held_out_checks_were_lost(result.error):
            # The resumed run's held-out checks lived only in the process that
            # started it, so it cannot continue here (the runner has recorded
            # it as failed). Start a new attempt instead of exiting.
            print_warning(
                "This run cannot continue in a new process: its check package lived in the "
                "process that started it. Starting a new attempt from the project; the "
                "interrupted attempt's work stays on its task branch."
            )
            start_new_attempt = True
        else:
            print_error(f"Orchestrator error: {result.error}")
            raise typer.Exit(1)
    finally:
        # Cleanup MCP connections
        if mcp_manager:
            if debug:
                print_info("Disconnecting MCP servers...")
            await mcp_manager.disconnect_all()
        # The telemetry worker is a daemon thread: a ``typer.Exit`` raised
        # right after the outcome was queued would end the process before the
        # event is posted, so failed runs would be dropped while successful
        # ones (which keep going through QA) survive. The run is over, so a
        # best-effort exit flush may wait up to 1.5 seconds after output.
        usage_telemetry.flush()

    if start_new_attempt:
        await _run_orchestrator(
            seed_file,
            None,
            mcp_config,
            mcp_tool_prefix,
            debug,
            parallel=parallel,
            no_qa=no_qa,
            runtime_backend=runtime_backend,
            max_decomposition_depth=max_decomposition_depth,
            skip_completed=skip_completed,
            project_dir=project_dir,
            check_package=check_package,
            auto_evaluate=auto_evaluate,
            auto_evolve=auto_evolve,
        )


def _held_out_checks_were_lost(error: object) -> bool:
    """Whether a resume failed because the run's live process-local state is gone.

    The runner reports that exact outcome as ``resume_blocked ==
    "process_local_resume_unavailable"`` after recording the session failed.
    """
    details = getattr(error, "details", None)
    return (
        isinstance(details, dict)
        and details.get("resume_blocked") == "process_local_resume_unavailable"
    )


async def _prepare_check_package_boundary(
    runner: Any,
    seed: "Seed",
    cli_value: bool | None,
    *,
    event_store: Any,
    execution_id: str | None,
    resume_session: str | None,
    worker_dir: Path,
    runtime_backend: str,
    execution_model: str | None,
) -> Any:
    """Resolve the check-package switch and, unless off, prepare the package before dispatch.

    Returns the run's ``CheckPackageRun``. With the switch ``off`` nothing here
    calls a model, writes an event, or changes the runner. Otherwise the
    package is frozen and admitted before the worker starts, and the runner
    gets the acceptance authority, which in ``decide`` mode decides covered
    criteria before the terminal status is persisted and in ``record`` mode
    (the default) only records what it would have decided.
    """
    from ouroboros.boundary.ledger import BoundaryOrderError
    from ouroboros.boundary.run_control import CheckPackageRun

    check_package_run = CheckPackageRun.resolve(cli_value)
    try:
        lines = await check_package_run.prepare(
            runner,
            seed,
            event_store=event_store,
            execution_id=execution_id,
            worker_dir=worker_dir,
            runtime_backend=runtime_backend,
            model=execution_model,
            resume=bool(resume_session),
        )
    except BoundaryOrderError as exc:
        print_error(f"Check package refused the worker start: {exc}")
        raise typer.Exit(1) from exc
    for line in lines:
        print_info(line)
    return check_package_run


def _vibe_desktop_criterion(criterion: "AcceptanceCriterionSpec") -> str | dict[str, Any]:
    """Keep plain criteria as strings and share only declared verification fields."""
    if not criterion.has_success_contract:
        return criterion.description
    return criterion.model_dump(
        mode="json",
        include={
            "description",
            "verify_command",
            "verify_cwd",
            "expected_artifacts",
            "output_assertion",
        },
        exclude_defaults=True,
    )


@app.command()
def vibe_desktop(
    seed_file: Annotated[
        Path, typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True)
    ],
) -> None:
    """Prepare a Seed for the current Vibe Desktop local Code conversation."""
    import json

    from ouroboros.core.seed import Seed
    from ouroboros.core.seed_contract import SeedContract

    raw = _load_seed_from_yaml(seed_file)
    try:
        seed = Seed.from_dict(raw)
    except ValueError as exc:
        raise typer.BadParameter("Invalid Seed. Check with run workflow --dry-run.") from exc
    workspace = Path.cwd().resolve()
    seed_file = seed_file.resolve()
    target = _resolve_cli_project_dir(
        seed,
        seed_file,
        seed_data=raw,
        fallback_dir=workspace,
        reject_unavailable_target=True,
    )
    if target.resolve() != workspace:
        metadata = raw.get("metadata") or {}
        field = "project_dir" if metadata.get("project_dir") else "working_directory"
        relative_field = None
        context = raw.get("brownfield_context")
        if metadata.get(field):
            if (
                not Path(metadata[field]).expanduser().is_absolute()
                and _detect_project_root_from_seed_path(seed_file) is None
            ):
                relative_field = f"metadata.{field}"
        elif isinstance(context, dict) and (raw_target := context.get("target_dir")):
            # Even for central Seeds, target_dir follows the terminal. A path
            # like ../app can still point to the same project after changing folders.
            path = Path(raw_target).expanduser()
            if not path.is_absolute() and (target / path).resolve() != target:
                relative_field = "brownfield_context.target_dir"
        elif seed_file.parent != workspace and target.is_relative_to(workspace):
            # A loose Seed kept elsewhere may have no stable directory anchor.
            # Check the proposed retry before telling the user to move.
            retry = _resolve_cli_project_dir(
                seed, seed_file, seed_data=raw, fallback_dir=target, reject_unavailable_target=True
            )
            if retry != target:
                raise typer.BadParameter(
                    f"Changing folders would change the Seed project ({target}). "
                    "In a local Seed copy, set brownfield_context.target_dir to the intended "
                    "project's absolute path. Open that project in Vibe Desktop and retry "
                    "from its root with the copy."
                )
        if relative_field:
            raise typer.BadParameter(
                f"Relative {relative_field} uses the terminal's current directory, "
                f"so changing folders changes the target ({target}). "
                "In a local Seed copy, set this field to the intended project's absolute path. "
                "Open that project in Vibe Desktop and retry from its root with the copy."
            )
        raise typer.BadParameter(
            f"Open the Seed project ({target}) in Vibe Desktop and run from its root."
        )

    # Only expose the worker-facing contract. Raw YAML may include private
    # evaluation metadata and terminal control characters.
    contract = SeedContract.from_seed(seed)
    task = {
        "workspace": str(workspace),
        "seed_id": seed.metadata.seed_id,
        "goal": contract.goal,
        "constraints": contract.constraints,
        "acceptance_criteria": (
            contract.acceptance_criteria
            if contract.sourced_only
            else [_vibe_desktop_criterion(ac) for ac in seed.acceptance_criteria]
        ),
    }
    if contract.requester_answers:
        task["requester_answers"] = [
            {"question": item.question, "answer": item.answer}
            for item in contract.requester_answers
        ]
    typer.echo(
        "Execute this Ouroboros Seed in the selected Vibe Code local workspace. "
        "Stop if the workspace differs. Respect all constraints and address every criterion. "
        "Review the diff and report each criterion with its test command, outcome and any blockers.\n"
        + json.dumps(task, indent=2, ensure_ascii=False)
    )


@app.command()
def workflow(
    seed_file: Annotated[
        Path,
        typer.Argument(
            help="Path to the seed YAML file.",
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
        ),
    ],
    orchestrator: Annotated[
        bool,
        typer.Option(
            "--orchestrator/--no-orchestrator",
            "-o/-O",
            help="Use the agent-runtime orchestrator for execution. Enabled by default.",
        ),
    ] = True,
    resume_session: Annotated[
        str | None,
        typer.Option(
            "--resume",
            "-r",
            help="Resume a previous orchestrator session by ID.",
        ),
    ] = None,
    mcp_config: Annotated[
        Path | None,
        typer.Option(
            "--mcp-config",
            help="Path to MCP client configuration YAML file for external tool integration.",
        ),
    ] = None,
    mcp_tool_prefix: Annotated[
        str,
        typer.Option(
            "--mcp-tool-prefix",
            help="Prefix to add to all MCP tool names (e.g., 'mcp_').",
        ),
    ] = "",
    project_dir: Annotated[
        Path | None,
        typer.Option(
            "--project-dir",
            help="Explicit project directory for resolving seed-relative paths.",
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Validate seed without executing."),
    ] = False,
    debug: Annotated[
        bool,
        typer.Option("--debug", "-d", help="Show logs and agent thinking (verbose output)."),
    ] = False,
    sequential: Annotated[
        bool,
        typer.Option(
            "--sequential",
            "-s",
            help="Execute ACs sequentially instead of in parallel (default: parallel).",
        ),
    ] = False,
    runtime: Annotated[
        AgentRuntimeBackend | None,
        typer.Option(
            "--runtime",
            help=(
                "Agent runtime backend for orchestrator mode (claude, claude-sdk, "
                "claude-cli, codex, "
                "opencode, hermes, gemini, copilot, goose, kiro, pi, gjc, "
                "antigravity, vibe, grok, or zcode)."
            ),
            case_sensitive=False,
        ),
    ] = None,
    no_qa: Annotated[
        bool,
        typer.Option(
            "--no-qa",
            help="Skip post-execution QA evaluation.",
        ),
    ] = False,
    max_decomposition_depth: Annotated[
        int | None,
        typer.Option(
            "--max-decomposition-depth",
            min=0,
            help=(
                "Maximum recursive AC decomposition depth. "
                "0 disables decomposition; default 2. "
                f"Depths above {MAX_DURABLE_DECOMPOSITION_DEPTH} use the historical "
                "legacy non-resumable path."
            ),
        ),
    ] = None,
    skip_completed: Annotated[
        str | None,
        typer.Option(
            "--skip-completed",
            help=(
                "Path to a YAML marker file listing already-satisfied top-level ACs. "
                "Entries use 1-based AC numbers under completed_acs."
            ),
        ),
    ] = None,
    check_package: Annotated[
        bool | None,
        typer.Option(
            "--check-package/--no-check-package",
            help=(
                "Before the worker starts, build executable checks from the acceptance "
                "criteria and admit them on the current tree. By default they only "
                "record what they would have decided on the finished work (record mode); "
                "--check-package lets them decide the criteria they cover (or "
                "OUROBOROS_CHECK_PACKAGE=decide, or boundary.check_package: decide in "
                "config); --no-check-package turns them off (or OUROBOROS_CHECK_PACKAGE=off, "
                "or boundary.check_package: off). "
                "The checks are model-written Python scripts. They run on throwaway "
                "copies of the project with the project's interpreter, a per-check "
                "timeout, and an allowlisted environment, confined by the execution "
                "sandbox: they can write only inside their copy and a scratch "
                "directory and have no network, but they can read files you can read."
            ),
        ),
    ] = None,
    auto_evaluate: Annotated[
        bool | None,
        typer.Option(
            "--auto-evaluate/--no-auto-evaluate",
            help=(
                "After the run, enqueue formal evaluation (failed runs included) and follow "
                "it. Default: execution.auto_evaluate in config (on)."
            ),
        ),
    ] = None,
    auto_evolve: Annotated[
        bool | None,
        typer.Option(
            "--auto-evolve/--no-auto-evolve",
            help=(
                "When formal evaluation is not approved, continue into a bounded Ralph loop "
                "and follow it. Default: execution.auto_evolve in config (on)."
            ),
        ),
    ] = None,
    model: ModelOption = None,
    pin_models: PinModelsOption = None,
) -> None:
    """Execute a workflow from a seed file.

    Reads the seed YAML configuration and runs the Ouroboros workflow.
    Orchestrator mode is enabled by default.

    Use --no-orchestrator only for the non-orchestrated standard workflow path.
    Use --resume to continue a previous session.
    Use --mcp-config to connect to external MCP servers for additional tools.

    Examples:

        # Run a workflow (shorthand -- orchestrator mode by default)
        ouroboros run seed.yaml

        # Explicit subcommand (equivalent)
        ouroboros run workflow seed.yaml

        # Legacy standard workflow mode
        ouroboros run seed.yaml --no-orchestrator

        # With MCP server integration
        ouroboros run seed.yaml --mcp-config mcp.yaml

        # Resume a previous session
        ouroboros run seed.yaml --resume orch_abc123

        # Use Codex CLI runtime
        ouroboros run seed.yaml --runtime codex

        # Use Hermes CLI runtime
        ouroboros run seed.yaml --runtime hermes

        # Debug output
        ouroboros run seed.yaml --debug

        # Skip post-execution QA
        ouroboros run seed.yaml --no-qa

        # Stop after the run instead of continuing into formal evaluation
        ouroboros run seed.yaml --no-auto-evaluate

        # Run every role, evaluation included, on the frontier tier
        ouroboros run seed.yaml --model frontier

        # Limit recursive decomposition depth
        ouroboros run seed.yaml --max-decomposition-depth 1

        # Skip ACs already satisfied by the working tree
        ouroboros run seed.yaml --skip-completed docs/completed.yaml
    """
    # Apply the saved logging.level before the orchestrator is imported: its
    # module-level get_logger() auto-configures logging at the default level,
    # and whichever runs first wins.
    configure_cli_logging(debug=debug)

    if dry_run:
        from ouroboros.core.seed import Seed

        seed_data = _load_seed_from_yaml(seed_file)
        try:
            Seed.from_dict(seed_data)
        except Exception as e:
            print_error(f"Invalid seed format: {e}")
            raise typer.Exit(1) from e
        print_info(f"Would execute workflow from: {seed_file}")
        console.print("[muted]Dry run mode - no changes will be made[/]")
        if debug:
            console.print("[muted]Debug mode enabled[/]")
        return

    # Validate MCP config requires orchestrator mode
    if mcp_config and not orchestrator and not resume_session:
        print_warning("--mcp-config requires --orchestrator flag. Enabling orchestrator mode.")
        orchestrator = True

    if orchestrator or resume_session:
        # Orchestrator mode
        if resume_session and not orchestrator:
            console.print(
                "[yellow]Warning: --resume requires --orchestrator flag. "
                "Enabling orchestrator mode.[/yellow]"
            )
        try:
            # The run's verify-gate and acceptance observations are folded
            # into its one workflow_outcome (see _record_cli_run_outcome).
            with (
                model_options(model, pin_models),
                usage_telemetry.outcome_scope(usage_telemetry.new_outcome_tally()),
            ):
                asyncio.run(
                    _run_orchestrator(
                        seed_file,
                        resume_session,
                        mcp_config,
                        mcp_tool_prefix,
                        debug,
                        parallel=not sequential,
                        no_qa=no_qa,
                        runtime_backend=public_runtime_backend(runtime.value if runtime else None),
                        max_decomposition_depth=max_decomposition_depth,
                        skip_completed=skip_completed,
                        project_dir=project_dir,
                        check_package=check_package,
                        auto_evaluate=auto_evaluate,
                        auto_evolve=auto_evolve,
                    )
                )
        except (ValueError, NotImplementedError) as e:
            print_error(str(e))
            raise typer.Exit(1) from e
    else:
        # Standard workflow (placeholder)
        print_info(f"Would execute workflow from: {seed_file}")
        if debug:
            console.print("[muted]Debug mode enabled[/]")


@app.command()
def resume(
    execution_id: Annotated[
        str | None,
        typer.Argument(help="Execution ID to resume. Uses latest if not specified."),
    ] = None,
) -> None:
    """Resume a paused or failed execution.

    If no execution ID is provided, resumes the most recent execution.

    Note: For orchestrator sessions, use:
        ouroboros run workflow --orchestrator --resume <session_id> seed.yaml
    """
    # Placeholder implementation
    if execution_id:
        print_info(f"Would resume execution: {execution_id}")
    else:
        print_info("Would resume most recent execution")


__all__ = ["app"]
