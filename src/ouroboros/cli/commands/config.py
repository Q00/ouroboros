"""Config command group for Ouroboros.

Manage configuration settings and provider setup.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from typing import Annotated, get_args, get_origin

from pydantic import TypeAdapter, ValidationError
from rich.markup import escape
import typer
import yaml

from ouroboros.backends import (
    get_backend_capability,
    resolve_runtime_backend_name,
    runtime_backend_choices,
)
from ouroboros.cli.formatters import console
from ouroboros.cli.formatters.panels import print_error, print_info, print_success, print_warning
from ouroboros.cli.formatters.tables import create_key_value_table, create_table, print_table
from ouroboros.codex.cli_policy import resolve_codex_cli_path
from ouroboros.config.models import event_store_path_from_config

app = typer.Typer(
    name="config",
    help="Manage Ouroboros configuration.",
    no_args_is_help=False,
)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    web: Annotated[
        bool,
        typer.Option("--web", help="Force web mode even in an interactive terminal."),
    ] = False,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help="Web-mode bind address. Use 0.0.0.0 to reach the GUI from another "
            "machine when this host runs a remote agent (e.g. hermes).",
        ),
    ] = "localhost",
    port: Annotated[
        int | None,
        typer.Option("--port", help="Web-mode port (0 or omitted picks a free port)."),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option(
            "--no-browser",
            help="Never auto-open a browser; just print the URL (remote/SSH hosts).",
        ),
    ] = False,
) -> None:
    """Manage Ouroboros configuration.

    Without a subcommand, opens the interactive settings GUI: a full-screen
    TUI in a regular terminal, or a browser-served session inside an AI
    harness (#1414). On remote/agent hosts (SSH, chat gateways) web mode
    prints a reachable URL instead of opening a browser there. Subcommands
    keep the scriptable surface unchanged.
    """
    if ctx.invoked_subcommand is None:
        from ouroboros.config_tui.launcher import launch_settings

        launch_settings(
            force_web=web,
            host=host,
            port=port,
            open_browser=False if no_browser else None,
        )


_VALID_BACKENDS = runtime_backend_choices()


class _ConfigCliPathLogger:
    """No-op logger for shared resolver use inside user-facing config output."""

    def warning(self, *_args: object, **_kwargs: object) -> None:
        return

    def info(self, *_args: object, **_kwargs: object) -> None:
        return


_SWITCHABLE_BACKENDS = tuple(
    backend
    for backend in _VALID_BACKENDS
    if (capability := get_backend_capability(backend)) is not None and capability.switchable_runtime
)

_CLI_PATH_ENV_BY_BACKEND = {
    "claude": "OUROBOROS_CLI_PATH",
    "codex": "OUROBOROS_CODEX_CLI_PATH",
    "copilot": "OUROBOROS_COPILOT_CLI_PATH",
    "gemini": "OUROBOROS_GEMINI_CLI_PATH",
    "goose": "OUROBOROS_GOOSE_CLI_PATH",
    "gjc": "OUROBOROS_GJC_CLI_PATH",
    "hermes": "OUROBOROS_HERMES_CLI_PATH",
    "kiro": "OUROBOROS_KIRO_CLI_PATH",
    "opencode": "OUROBOROS_OPENCODE_CLI_PATH",
    "antigravity": "OUROBOROS_ANTIGRAVITY_CLI_PATH",
    "grok": "OUROBOROS_GROK_CLI_PATH",
    "ourocode": "OUROBOROS_OUROCODE_CLI_PATH",
    "dsh": "OUROBOROS_DSH_CLI_PATH",
    "pi": "OUROBOROS_PI_CLI_PATH",
    "omp": "OUROBOROS_OMP_CLI_PATH",
    "zcode": "OUROBOROS_ZCODE_CLI_PATH",
    "megacode": "OUROBOROS_MEGACODE_CLI_PATH",
}


@dataclass(frozen=True)
class _ConfigStageModelField:
    key: str
    label: str
    env_vars: tuple[str, ...] = ()
    empty_env_overrides: bool = False
    stage: str | None = None


def _load_config(*, validate_event_store: bool = True) -> tuple[dict, Path]:
    """Load config.yaml and return (dict, path).

    All top-level sections that should be mappings are validated to be dicts.
    Structurally invalid sections (e.g. ``orchestrator: []``) produce a
    controlled error instead of crashing downstream commands.
    """
    from ouroboros.config.models import get_config_dir

    config_path = get_config_dir() / "config.yaml"
    if not config_path.exists():
        print_error(f"Config not found: {config_path}\nRun [bold]ouroboros setup[/] first.")
        raise typer.Exit(1)
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError, UnicodeError):
        print_error("Invalid YAML in configuration file.")
        raise typer.Exit(1) from None
    if not isinstance(data, dict):
        print_error(f"Invalid config format (expected mapping, got {type(data).__name__})")
        raise typer.Exit(1)

    # Guard against sections that should be dicts but aren't (e.g. orchestrator: [])
    _MAPPING_SECTIONS = (
        "orchestrator",
        "llm",
        "logging",
        "persistence",
        "economics",
        "clarification",
        "execution",
        "resilience",
        "evaluation",
        "consensus",
        "drift",
        "models",
    )
    for section in _MAPPING_SECTIONS:
        val = data.get(section)
        if val is not None and not isinstance(val, dict):
            print_error(
                f"Invalid config section '{section}' (expected mapping, got {type(val).__name__})"
            )
            raise typer.Exit(1)

    if validate_event_store:
        try:
            event_store_path_from_config(data, config_path)
        except ValueError as exc:
            print_error(str(exc))
            raise typer.Exit(1) from None

    return data, config_path


def _database_file_path(data: dict, config_path: Path) -> Path:
    return event_store_path_from_config(data, config_path)


def _resolve_cli_path(data: dict) -> str | None:
    """Return the effective CLI path based on env-aware runtime selection."""
    from ouroboros.config_tui.fields import GLOBAL_RUNTIME_FIELD, get_value

    backend, _source = _effective_value(
        GLOBAL_RUNTIME_FIELD.env_vars,
        get_value(data, GLOBAL_RUNTIME_FIELD.key),
        "claude",
    )
    resolved_backend = _normalize_runtime_backend_for_display(backend)
    if resolved_backend == "codex":
        from ouroboros.config import get_codex_cli_path

        configured = get_codex_cli_path() or data.get("orchestrator", {}).get("codex_cli_path")
        resolution = resolve_codex_cli_path(
            explicit_cli_path=None,
            configured_cli_path=configured,
            logger=_ConfigCliPathLogger(),
            log_namespace="config",
        )
        return resolution.cli_path

    if resolved_backend == "vibe":
        from ouroboros.config import get_vibe_cli_path

        return get_vibe_cli_path() or shutil.which("vibe")

    env_var = _CLI_PATH_ENV_BY_BACKEND.get(resolved_backend)
    if env_var:
        env_path = os.environ.get(env_var, "").strip()
        if env_path:
            return env_path

    capability = get_backend_capability(resolved_backend)
    if capability is not None and capability.cli_config_key:
        return data.get("orchestrator", {}).get(capability.cli_config_key)
    return None


def _resolve_db_path(data: dict, config_path: Path) -> str:
    """Return a user-facing database path summary."""
    return str(_database_file_path(data, config_path))


def _effective_value(
    env_vars: tuple[str, ...],
    raw_value: object,
    default: object,
    *,
    empty_env_overrides: bool = False,
) -> tuple[str, str]:
    """Resolve the effective value and its source (env > config > default)."""
    import os

    for name in env_vars:
        raw_env_value = os.environ.get(name)
        if raw_env_value is None:
            continue
        env_value = raw_env_value.strip()
        if env_value:
            return env_value, f"env {name} ⚠"
        if empty_env_overrides:
            return str(default), f"env {name} (cleared) ⚠"
    if raw_value is not None:
        return str(raw_value), "config"
    return str(default), "default"


def _effective_llm_backend_value(
    raw_value: object,
    *,
    default_agent: object = None,
) -> tuple[str, str]:
    """Resolve the effective LLM backend using the loader's env fallback order."""
    import os

    env_backend = os.environ.get("OUROBOROS_LLM_BACKEND", "").strip()
    if env_backend:
        return env_backend, "env OUROBOROS_LLM_BACKEND ⚠"

    env_runtime = os.environ.get("OUROBOROS_RUNTIME", "").strip()
    capability = get_backend_capability(env_runtime)
    if capability is not None and capability.supports_llm:
        if env_runtime.strip().lower() == "claude_code":
            return "claude_code", "env OUROBOROS_RUNTIME ⚠"
        return capability.name, "env OUROBOROS_RUNTIME ⚠"

    if raw_value is not None:
        normalized = str(raw_value).strip().lower()
        if normalized:
            if normalized == "claude_code":
                return "claude_code", "config"
            return _normalize_runtime_backend_for_display(normalized), "config"
    default_backend = _normalize_runtime_backend_for_display(default_agent or "")
    capability = get_backend_capability(default_backend)
    if capability is not None and capability.supports_llm:
        return default_backend, "default"
    return "claude_code", "default"


def _agent_cell(backend: str, installed: dict[str, str | None]) -> str:
    """Render an agent name with an install marker."""
    resolved = _normalize_runtime_backend_for_display(backend)
    return resolved if installed.get(resolved) else f"{resolved} ⚠ not installed"


def _normalize_runtime_backend_for_display(backend: object) -> str:
    raw = str(backend)
    try:
        return resolve_runtime_backend_name(raw)
    except ValueError:
        return raw.strip().lower()


def _is_automatic_model_value(value: str) -> bool:
    """Whether an effective model value delegates choice to the runtime."""
    return value.strip().lower() in {"auto", "backend default", "default", "current"}


def _display_stage_model(model: str, source: str, runtime_backend: str) -> tuple[str, str]:
    """Describe a stage model without claiming an unobserved Codex model.

    Codex may use a model selected in the App or CLI rather than a model passed
    by Ouroboros. A config-file value is a useful hint, but not evidence that
    this invocation will use it.
    """
    capability = get_backend_capability(runtime_backend)
    if capability is None or capability.name != "codex" or not _is_automatic_model_value(model):
        return model, source

    from ouroboros.backends.model_catalog import configured_default_model

    configured_hint = configured_default_model("codex")
    if configured_hint:
        return (
            "Codex current selected model "
            f"(config.toml: {configured_hint}; not confirmed at runtime)",
            "automatic Codex selection",
        )
    return (
        "Codex current selected model (concrete model not reported by Codex)",
        "automatic Codex selection",
    )


def _stage_model_default_for_runtime(stage: object, runtime_backend: str) -> str | None:
    """Resolve shipped stage defaults the same way runtime model loaders do."""
    from ouroboros.backends.model_catalog import DEFAULT_MODEL_SENTINEL, uses_default_model_sentinel
    from ouroboros.orchestrator_stage import Stage

    if not uses_default_model_sentinel(runtime_backend):
        return None

    # These persisted fields ship with Claude Opus defaults. For Codex and the
    # other CLI-owned-model backends, the loader maps untouched shipped defaults
    # to the backend-owned "default" sentinel before execution.
    if stage in {Stage.INTERVIEW, Stage.EVALUATE, Stage.REFLECT}:
        return DEFAULT_MODEL_SENTINEL

    return None


def _normalize_stage_model_for_display(
    stage: object,
    model: str,
    source: str,
    runtime_backend: str,
) -> tuple[str, str]:
    """Render the model value that runtime loading would actually use."""
    from ouroboros.config._model_defaults import DEFAULT_OPUS_MODEL, recognized_shipped_defaults

    normalized_model = model
    normalized_source = source
    runtime_default = _stage_model_default_for_runtime(stage, runtime_backend)
    source_is_env_override = source.startswith("env ")
    if (
        runtime_default is not None
        and not source_is_env_override
        and model in recognized_shipped_defaults(DEFAULT_OPUS_MODEL)
    ):
        normalized_model = runtime_default
        normalized_source = f"{source} → backend default"
    return _display_stage_model(normalized_model, normalized_source, runtime_backend)


def _stage_model_backend_for_display(stage: object, data: dict, agent_backend: str) -> str:
    """Return the backend whose model resolver will interpret this stage's model."""
    from ouroboros.config_tui.fields import GLOBAL_LLM_BACKEND_FIELD, get_value
    from ouroboros.orchestrator_stage import Stage

    if stage is Stage.EXECUTE:
        return agent_backend
    stage_agent = get_value(data, f"orchestrator.runtime_profile.stages.{stage.value}")
    llm_value, llm_source = _effective_llm_backend_value(
        get_value(data, GLOBAL_LLM_BACKEND_FIELD.key),
        default_agent=agent_backend,
    )
    if stage_agent:
        stage_backend = _normalize_runtime_backend_for_display(stage_agent)
        capability = get_backend_capability(stage_backend)
        return stage_backend if capability is not None and capability.supports_llm else llm_value
    profile_default = get_value(data, "orchestrator.runtime_profile.default")
    if profile_default:
        default_backend = _normalize_runtime_backend_for_display(profile_default)
        capability = get_backend_capability(default_backend)
        return default_backend if capability is not None and capability.supports_llm else llm_value
    if llm_source.startswith("env OUROBOROS_LLM_BACKEND") or llm_value != "claude_code":
        return _normalize_runtime_backend_for_display(llm_value)
    agent_capability = get_backend_capability(agent_backend)
    if agent_capability is not None and agent_capability.supports_llm:
        return agent_backend
    return llm_value


def _resolved_stage_model_for_display(
    stage: object,
    model_value: str,
    model_source: str,
    model_backend: str,
) -> tuple[str, str]:
    """Render the model value using the same stage-specific loader semantics."""
    from ouroboros.config.loader import (
        get_clarification_model,
        get_reflect_model,
        get_semantic_model,
        resolve_execution_model,
    )
    from ouroboros.orchestrator_stage import Stage

    source_is_env_override = model_source.startswith("env ")
    normalized_source = model_source
    if stage is Stage.EXECUTE:
        resolved_model = resolve_execution_model(model_backend)
        normalized_model = resolved_model or "backend default"
        if _is_automatic_model_value(model_value) and not source_is_env_override:
            normalized_source = f"{model_source} → backend default"
        return _display_stage_model(normalized_model, normalized_source, model_backend)

    if not isinstance(stage, Stage):
        return _normalize_stage_model_for_display(stage, model_value, model_source, model_backend)

    getter_by_stage = {
        Stage.INTERVIEW: get_clarification_model,
        Stage.EVALUATE: get_semantic_model,
        Stage.REFLECT: get_reflect_model,
    }
    getter = getter_by_stage.get(stage)
    if getter is None:
        return _normalize_stage_model_for_display(stage, model_value, model_source, model_backend)
    normalized_model = getter(model_backend)
    if normalized_model != model_value and not source_is_env_override:
        normalized_source = f"{model_source} → backend default"
    return _display_stage_model(normalized_model, normalized_source, model_backend)


def _config_stage_model_fields() -> dict[object, _ConfigStageModelField]:
    """Model fields shown by `config show`, including script-only Execute state."""
    from ouroboros.config_tui.fields import STAGE_MODEL_FIELDS
    from ouroboros.orchestrator_stage import Stage

    fields = {
        stage: _ConfigStageModelField(
            key=field.key,
            label=field.label,
            env_vars=field.env_vars,
            stage=field.stage,
        )
        for stage, field in STAGE_MODEL_FIELDS.items()
    }
    fields[Stage.EXECUTE] = _ConfigStageModelField(
        key="execution.default_model",
        label="Execute model",
        env_vars=("OUROBOROS_EXECUTION_MODEL",),
        empty_env_overrides=True,
        stage=Stage.EXECUTE.value,
    )
    return fields


# Rows of the models table: (row name, resolver role, backend role). A ``None``
# backend role means the Execute runtime backend; the check package is built
# with the Execute model on that backend (``CheckPackageRun.bind``).
_MODEL_ROWS: tuple[tuple[str, str, str | None], ...] = (
    ("interview", "interview", "interview"),
    ("execute", "execute", None),
    ("check_package", "execute", None),
    ("decomposition", "decomposition", "decomposition"),
    ("validation", "validation", None),
    ("semantic_evaluation", "semantic_evaluation", "semantic_evaluation"),
    ("qa", "qa", "qa"),
    ("assertion_extraction", "assertion_extraction", "assertion_extraction"),
    ("mechanical_detection", "mechanical_detection", "mechanical_detection"),
    ("dependency_analysis", "dependency_analysis", "dependency_analysis"),
    ("ontology_analysis", "ontology_analysis", "ontology_analysis"),
    ("consensus", "consensus", "consensus"),
    ("consensus_advocate", "consensus_advocate", "consensus"),
    ("consensus_devil", "consensus_devil", "consensus"),
    ("consensus_judge", "consensus_judge", "consensus"),
    ("wonder", "wonder", "wonder"),
    ("reflect", "reflect", "reflect"),
    ("context_compression", "context_compression", "context_compression"),
    ("brownfield_scan", "brownfield_scan", "brownfield"),
)
_PIN_HINT = "set models.pin: true to use"


def _execute_runtime_backend(data: dict) -> str:
    """The runtime backend the Execute stage runs on, as the stage table shows it."""
    from ouroboros.config_tui.fields import GLOBAL_RUNTIME_FIELD, get_value

    agent_value, _source = _effective_value(
        GLOBAL_RUNTIME_FIELD.env_vars,
        get_value(data, GLOBAL_RUNTIME_FIELD.key),
        "claude",
    )
    return _normalize_runtime_backend_for_display(
        get_value(data, "orchestrator.runtime_profile.stages.execute")
        or get_value(data, "orchestrator.runtime_profile.default")
        or agent_value
    )


def _models_view_data(data: dict) -> dict:
    """Which model each role runs on, and persisted ids skipped because pin is off."""
    from ouroboros.config.loader import get_llm_backend_for_role
    from ouroboros.config.model_selection import (
        AUTO_MODEL,
        ignored_model_setting,
        pin_models_enabled,
        resolve_role_model,
    )
    from ouroboros.config_tui.fields import MODELS_DEFAULT_FIELD, get_value

    default, default_source = _effective_value(
        MODELS_DEFAULT_FIELD.env_vars, get_value(data, MODELS_DEFAULT_FIELD.key), AUTO_MODEL
    )
    default = default.strip() or AUTO_MODEL  # blank means unset, as in the resolver
    pin = pin_models_enabled()
    if default != AUTO_MODEL:
        header = f"models: {default} for every role ({default_source})"
    else:
        header = "models: pinned" if pin else "models: auto (pin off)"
    execute_backend = _execute_runtime_backend(data)
    roles: list[dict[str, str]] = []
    ignored: dict[tuple[str, str, str], dict] = {}
    for name, role, backend_role in _MODEL_ROWS:
        backend = (
            execute_backend if backend_role is None else get_llm_backend_for_role(backend_role)
        )
        resolved = resolve_role_model(role, backend=backend)
        roles.append(
            {
                "role": name,
                "tier": resolved.tier,
                "backend": resolved.backend,
                "model": resolved.model,
                "source": resolved.source,
            }
        )
        skipped = ignored_model_setting(role, backend=backend)
        if skipped is None:
            continue
        hint = _PIN_HINT
        if skipped.pinned_model != skipped.value:
            # An untouched older shipped default: pin runs the current shipped id.
            hint = f"{_PIN_HINT} (pin runs {skipped.pinned_model})"
        entry = ignored.setdefault(
            (skipped.setting, skipped.value, skipped.pinned_model),
            {
                "setting": skipped.setting,
                "value": skipped.value,
                "pinned_model": skipped.pinned_model,
                "hint": hint,
                "roles": [],
            },
        )
        entry["roles"].append(name)
    return {
        "default": {"value": default, "source": default_source},
        "pin": pin,
        "header": header,
        "roles": roles,
        "ignored": list(ignored.values()),
    }


def _render_models_view(data: dict) -> None:
    """Print the models header, the per-role table, and the ignored list."""
    view = _models_view_data(data)
    console.print(f"[bold]{escape(view['header'])}[/bold]", highlight=False)
    table = create_table("Models", show_lines=False)
    for column in ("Role", "Tier", "Backend", "Resolved model"):
        table.add_column(column, style="cyan" if column == "Role" else None)
    table.add_column("Source", style="dim")
    for row in view["roles"]:
        table.add_row(row["role"], row["tier"], row["backend"], escape(row["model"]), row["source"])
    print_table(table)
    if view["ignored"]:
        console.print("[yellow]ignored (pin off):[/yellow]", highlight=False)
        for entry in view["ignored"]:
            console.print(
                f"  {escape(entry['setting'])}: {escape(entry['value'])}, "
                f"{escape(entry['hint'])} [dim](roles: {', '.join(entry['roles'])})[/dim]",
                highlight=False,
            )
    console.print(
        "[dim]Change models: `ouroboros config set models.default "
        "<auto|frugal|standard|frontier|model id>`; `ouroboros config set models.pin true` "
        "runs the per-role ids saved in config.[/dim]",
        highlight=False,
    )


# These config.yaml fields are accepted by the schema but are not wired to the
# corresponding evaluation pipeline controls. Keep in sync with the field
# dispositions in docs/config-reference.md when wiring changes.
_INERT_SETTINGS = {
    "evaluation": frozenset(
        {
            "stage1_enabled",
            "stage2_enabled",
            "stage3_enabled",
            "satisfaction_threshold",
            "uncertainty_threshold",
        }
    ),
    "consensus": frozenset({"min_models", "threshold", "diversity_required"}),
}


def _inert_settings(data: dict, section: str | None = None) -> list[str]:
    """Identify only settings actually present in this config file."""
    return [
        f"{name}.{key}"
        for name, keys in _INERT_SETTINGS.items()
        if (section is None or name == section) and isinstance(data.get(name), dict)
        for key in sorted(keys.intersection(data[name]))
    ]


def _warn_inert_settings(keys: list[str]) -> None:
    if keys:
        print_warning(
            f"Saved {', '.join(keys)} does not affect runtime behavior. "
            "See docs/config-reference.md for effective controls."
        )


def _effective_view_data(data: dict, config_path: Path) -> dict:
    """Machine-readable effective view (what `show --json` emits)."""
    from ouroboros.backends.model_catalog import installed_backends
    from ouroboros.config_tui.fields import (
        GLOBAL_LLM_BACKEND_FIELD,
        GLOBAL_RUNTIME_FIELD,
        get_value,
    )
    from ouroboros.orchestrator_stage import Stage

    installed = installed_backends()
    stage_model_fields = _config_stage_model_fields()
    agent_value, agent_source = _effective_value(
        GLOBAL_RUNTIME_FIELD.env_vars,
        get_value(data, GLOBAL_RUNTIME_FIELD.key),
        "claude",
    )
    resolved_agent_value = _normalize_runtime_backend_for_display(agent_value)
    llm_value, llm_source = _effective_llm_backend_value(
        get_value(data, GLOBAL_LLM_BACKEND_FIELD.key),
        default_agent=resolved_agent_value,
    )
    profile_default = get_value(data, "orchestrator.runtime_profile.default")
    stages: dict[str, dict] = {}
    for stage in Stage:
        stage_agent = get_value(data, f"orchestrator.runtime_profile.stages.{stage.value}")
        resolved = _normalize_runtime_backend_for_display(
            stage_agent or profile_default or agent_value
        )
        model_field = stage_model_fields.get(stage)
        if model_field is None:
            model_value, model_source, model_key = None, "not configurable", None
        else:
            model_value, model_source = _effective_value(
                model_field.env_vars,
                get_value(data, model_field.key),
                "backend default",
                empty_env_overrides=getattr(model_field, "empty_env_overrides", False),
            )
            model_backend = _stage_model_backend_for_display(stage, data, resolved)
            model_value, model_source = _resolved_stage_model_for_display(
                stage, model_value, model_source, model_backend
            )
            model_key = model_field.key
        stages[stage.value] = {
            "agent": resolved,
            "inherited": stage_agent is None,
            "agent_installed": bool(installed.get(resolved)),
            "model": model_value,
            "model_source": model_source,
            "model_key": model_key,
        }
    return {
        "defaults": {
            "default_agent": {
                "value": resolved_agent_value,
                "source": agent_source,
                "installed": bool(installed.get(resolved_agent_value)),
            },
            "llm_backend": {"value": llm_value, "source": llm_source},
        },
        "stages": stages,
        "models": _models_view_data(data),
        "environment": {
            "config_path": str(config_path),
            "cli_path": _resolve_cli_path(data),
            "database": _resolve_db_path(data, config_path),
            "log_level": str(data.get("logging", {}).get("level", "info")),
        },
    }


def _render_effective_view(data: dict, config_path: Path) -> None:
    """GUI-equivalent effective view: defaults, per-stage agents/models, sources.

    This is the text surface chat-gateway agents (e.g. hermes via Discord)
    relay when no browser or TUI can reach the user, so it must carry the
    same information the settings GUI shows: resolved inheritance, env
    overrides, and install status (#1395's effective-view concern).
    """
    from ouroboros.backends.model_catalog import installed_backends
    from ouroboros.config_tui.fields import (
        GLOBAL_LLM_BACKEND_FIELD,
        GLOBAL_RUNTIME_FIELD,
        get_value,
    )
    from ouroboros.orchestrator_stage import Stage

    installed = installed_backends()
    stage_model_fields = _config_stage_model_fields()

    defaults_table = create_table("Defaults", show_lines=False)
    defaults_table.add_column("Setting", style="cyan")
    defaults_table.add_column("Value")
    defaults_table.add_column("Source", style="dim")
    agent_value, agent_source = _effective_value(
        GLOBAL_RUNTIME_FIELD.env_vars,
        get_value(data, GLOBAL_RUNTIME_FIELD.key),
        "claude",
    )
    defaults_table.add_row("Default agent", _agent_cell(agent_value, installed), agent_source)
    llm_value, llm_source = _effective_llm_backend_value(
        get_value(data, GLOBAL_LLM_BACKEND_FIELD.key),
        default_agent=agent_value,
    )
    defaults_table.add_row("LLM backend (internal calls)", llm_value, llm_source)
    print_table(defaults_table)
    _render_models_view(data)

    stages_table = create_table("Per-stage overrides", show_lines=False)
    stages_table.add_column("Stage", style="cyan")
    stages_table.add_column("Agent")
    stages_table.add_column("Model")
    stages_table.add_column("Model source", style="dim")
    profile_default = get_value(data, "orchestrator.runtime_profile.default")
    for stage in Stage:
        stage_agent = get_value(data, f"orchestrator.runtime_profile.stages.{stage.value}")
        resolved = _normalize_runtime_backend_for_display(
            stage_agent or profile_default or agent_value
        )
        if stage_agent:
            agent_cell = _agent_cell(str(stage_agent), installed)
        else:
            agent_cell = f"(inherit) → {_agent_cell(resolved, installed)}"
        model_field = stage_model_fields.get(stage)
        if model_field is None:
            model_value, model_source = "n/a", "not configurable"
        else:
            model_value, model_source = _effective_value(
                model_field.env_vars,
                get_value(data, model_field.key),
                "backend default",
                empty_env_overrides=getattr(model_field, "empty_env_overrides", False),
            )
            model_backend = _stage_model_backend_for_display(stage, data, resolved)
            model_value, model_source = _resolved_stage_model_for_display(
                stage, model_value, model_source, model_backend
            )
        stages_table.add_row(stage.value, agent_cell, model_value, model_source)
    print_table(stages_table)

    env_table = create_key_value_table(
        {
            "config_path": str(config_path),
            "cli_path": _resolve_cli_path(data) or "?",
            "database": _resolve_db_path(data, config_path),
            "log_level": str(data.get("logging", {}).get("level", "info")),
        },
        "Environment",
    )
    print_table(env_table)
    console.print(
        "[dim]Change values: settings GUI (`ouroboros config`) or "
        "`ouroboros config set <key> <value>`. "
        "⚠ env sources override saved config until unset.[/dim]"
    )


@app.command()
def show(
    section: Annotated[
        str | None,
        typer.Argument(help="Configuration section to display (e.g., 'orchestrator')."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit the effective view as JSON (for agents/scripts)."),
    ] = False,
) -> None:
    """Display the effective configuration.

    Without arguments, renders the GUI-equivalent effective view: defaults,
    per-stage agents and models with resolved inheritance, value sources
    (env override / config / default), and CLI install status. Pass a
    section name for the raw section contents, or --json for a
    machine-readable effective view.
    """
    data, config_path = _load_config()

    if json_output:
        import json

        typer.echo(json.dumps(_effective_view_data(data, config_path), indent=2))
        return

    if section:
        section_data = data.get(section)
        if section_data is None:
            print_error(f"Section '{section}' not found in config.")
            raise typer.Exit(1)
        if isinstance(section_data, dict):
            table = create_key_value_table(
                {k: str(v) for k, v in section_data.items()},
                f"Config: {section}",
            )
            print_table(table)
        else:
            console.print(f"[cyan]{section}[/] = {section_data}")
        _warn_inert_settings(_inert_settings(data, section))
    else:
        _render_effective_view(data, config_path)
        _warn_inert_settings(_inert_settings(data))


@app.command()
def backend(
    new_backend: Annotated[
        str | None,
        typer.Argument(help=f"Backend to switch to ({', '.join(_SWITCHABLE_BACKENDS)})."),
    ] = None,
) -> None:
    """Show or switch the runtime backend.

    Without arguments, shows the current backend.
    With an argument, switches to the specified backend.
    Delegates to the full setup flow to ensure all side effects
    (MCP registration, Codex artifacts) are applied consistently.

    [dim]Examples:[/dim]
    [dim]    ouroboros config backend           # show current[/dim]
    [dim]    ouroboros config backend codex     # switch to Codex[/dim]
    [dim]    ouroboros config backend claude    # switch to Claude Code[/dim]
    [dim]    ouroboros config backend hermes    # switch to Hermes[/dim]
    [dim]    ouroboros config backend gemini    # switch to Gemini CLI[/dim]
    [dim]    ouroboros config backend gjc       # switch to GJC[/dim]
    [dim]    ouroboros config backend goose     # switch to Goose[/dim]
    [dim]    ouroboros config backend pi        # switch to Pi CLI[/dim]
    [dim]    ouroboros config backend omp       # switch to Oh My Pi (omp)[/dim]
    [dim]    ouroboros config backend zcode     # switch to Zcode[/dim]
    """
    data, config_path = _load_config()
    current = data.get("orchestrator", {}).get("runtime_backend", "unknown")

    if new_backend is None:
        # Show current backend
        console.print(f"\n[bold]Current backend:[/bold] [cyan]{current}[/cyan]")
        cli_path = _resolve_cli_path(data)
        if cli_path:
            console.print(
                f"[bold]CLI path:[/bold]        [dim]{escape(cli_path)}[/dim]",
                highlight=False,
            )
        console.print(
            "\n[dim]Switch with: ouroboros config backend "
            "<claude|codex|hermes|gemini|gjc|goose|pi|omp|antigravity|vibe|grok|zcode>[/dim]\n"
        )
        return

    # Validate
    new_backend = new_backend.lower()
    if new_backend not in _SWITCHABLE_BACKENDS:
        print_error(
            f"Unsupported backend for switching: {new_backend}\n"
            f"Switchable backends: {', '.join(_SWITCHABLE_BACKENDS)}\n"
            "For opencode, edit config manually or run [bold]ouroboros setup[/]."
        )
        raise typer.Exit(1)

    if new_backend == current:
        print_info(f"Already using {new_backend}.")
        return

    # Detect CLI path. For backends that expose an env-var or persisted
    # config path, honor those before falling back to PATH so users with
    # explicit-path installs can still switch via the CLI.
    capability = get_backend_capability(new_backend)
    cli_name = capability.cli_name if capability and capability.cli_name else new_backend
    cli_path = None
    if new_backend == "gemini":
        from ouroboros.config import get_gemini_cli_path

        cli_path = get_gemini_cli_path()
    elif new_backend == "codex":
        from ouroboros.cli.commands.setup import _detect_runtimes

        cli_path = _detect_runtimes().get("codex")
    elif new_backend == "goose":
        from ouroboros.config import get_goose_cli_path

        cli_path = get_goose_cli_path()
    elif new_backend == "gjc":
        from ouroboros.config import get_gjc_cli_path

        cli_path = get_gjc_cli_path()
    elif new_backend == "pi":
        from ouroboros.config import get_pi_cli_path

        cli_path = get_pi_cli_path()
    elif new_backend == "omp":
        from ouroboros.cli.commands.setup import _detect_omp_runtime

        # Canonical OMP resolution (validated env/config candidate, then
        # PATH): a stale configured path must not shadow a valid PATH
        # installation (PR #2299 review round 4).
        cli_path = _detect_omp_runtime()
    elif new_backend == "antigravity":
        from ouroboros.config import get_antigravity_cli_path

        cli_path = get_antigravity_cli_path()
    elif new_backend == "vibe":
        from ouroboros.config import get_vibe_cli_path

        cli_path = get_vibe_cli_path()
    elif new_backend == "grok":
        from ouroboros.config import get_grok_cli_path

        cli_path = get_grok_cli_path()
    elif new_backend == "zcode":
        from ouroboros.config import get_zcode_cli_path

        cli_path = get_zcode_cli_path()
    if not cli_path:
        cli_path = shutil.which(cli_name)
    if not cli_path:
        if new_backend == "gemini":
            print_error(
                "gemini CLI not found.\n"
                "Set OUROBOROS_GEMINI_CLI_PATH, configure orchestrator.gemini_cli_path "
                "in config.yaml, or install gemini on PATH and retry."
            )
        elif new_backend == "goose":
            print_error(
                "goose CLI not found.\n"
                "Set OUROBOROS_GOOSE_CLI_PATH, configure orchestrator.goose_cli_path "
                "in config.yaml, or install goose on PATH and retry."
            )
        elif new_backend == "gjc":
            print_error(
                "gjc CLI not found.\n"
                "Set OUROBOROS_GJC_CLI_PATH, configure orchestrator.gjc_cli_path "
                "in config.yaml, or install gjc on PATH and retry."
            )
        elif new_backend == "pi":
            print_error(
                "pi CLI not found.\n"
                "Set OUROBOROS_PI_CLI_PATH, configure orchestrator.pi_cli_path "
                "in config.yaml, or install pi on PATH and retry."
            )
        elif new_backend == "omp":
            print_error(
                "omp CLI not found.\n"
                "Set OUROBOROS_OMP_CLI_PATH, configure orchestrator.omp_cli_path "
                "in config.yaml, or install omp on PATH and retry."
            )
        elif new_backend == "zcode":
            print_error(
                "zcode CLI not found.\n"
                "Set OUROBOROS_ZCODE_CLI_PATH, configure orchestrator.zcode_cli_path "
                "in config.yaml, install ZCode, or put zcode on PATH and retry."
            )
        else:
            print_error(f"{cli_name} CLI not found in PATH.\nInstall it first, then retry.")
        raise typer.Exit(1)

    # Delegate to the full setup flow for the chosen backend.
    # This ensures all side effects (MCP registration, Codex artifacts,
    # config writes) are applied consistently — no partial state.
    # Suppress setup output; detect non-exception failures by monkey-patching
    # print_error to set a flag.
    from ouroboros.cli.commands import setup as setup_mod
    from ouroboros.cli.commands.setup import (
        _setup_antigravity,
        _setup_claude,
        _setup_codex,
        _setup_gemini,
        _setup_gjc,
        _setup_goose,
        _setup_grok,
        _setup_hermes,
        _setup_omp,
        _setup_pi,
        _setup_vibe,
        _setup_zcode,
    )

    _setup_had_errors = False
    _orig_print_error = setup_mod.print_error

    def _tracking_print_error(msg: str, *args: object, **kwargs: object) -> None:
        nonlocal _setup_had_errors
        _setup_had_errors = True
        _orig_print_error(msg, *args, **kwargs)

    prev_quiet = console.quiet
    setup_failed = False
    try:
        console.quiet = True
        setup_mod.print_error = _tracking_print_error  # type: ignore[assignment]
        if new_backend == "claude":
            if _setup_claude(cli_path) is False:
                setup_failed = True
        elif new_backend == "codex":
            if _setup_codex(cli_path) is False:
                setup_failed = True
        elif new_backend == "hermes":
            _setup_hermes(cli_path)
        elif new_backend == "gemini":
            _setup_gemini(cli_path)
        elif new_backend == "gjc":
            if _setup_gjc(cli_path) is False:
                setup_failed = True
        elif new_backend == "goose":
            _setup_goose(cli_path)
        elif new_backend == "pi":
            _setup_pi(cli_path)
        elif new_backend == "omp":
            if _setup_omp(cli_path) is False:
                setup_failed = True
        elif new_backend == "antigravity":
            _setup_antigravity(cli_path)
        elif new_backend == "vibe":
            _setup_vibe(cli_path)
        elif new_backend == "grok":
            _setup_grok(cli_path)
        elif new_backend == "zcode":
            _setup_zcode(cli_path)
    except Exception as exc:
        setup_failed = True
        console.quiet = prev_quiet
        print_warning(f"Backend config updated but setup steps failed: {exc}")
        print_info("Run [bold]ouroboros setup[/] to complete configuration.")
    finally:
        console.quiet = prev_quiet
        setup_mod.print_error = _orig_print_error  # type: ignore[assignment]

    if setup_failed:
        print_error(f"Could not switch backend to {new_backend}; setup did not complete.")
        print_info("Existing configuration was left unchanged or restored.")
        raise typer.Exit(1)
    elif _setup_had_errors:
        print_warning("Backend switched but some setup steps had issues.")
        print_info("Run [bold]ouroboros setup[/] to verify configuration.")
    else:
        print_success(f"Switched backend: [bold]{current}[/] → [bold]{new_backend}[/]")
        console.print(f"[dim]CLI: {cli_path}[/dim]\n")


@app.command()
def init() -> None:
    """Initialize Ouroboros configuration.

    Creates default configuration files if they don't exist.
    Only creates missing files — never overwrites existing ones.
    """
    from ouroboros.config.loader import create_default_config, ensure_config_dir

    config_dir = ensure_config_dir()
    config_path = config_dir / "config.yaml"
    credentials_path = config_dir / "credentials.yaml"
    if config_path.exists() and credentials_path.exists():
        print_info(f"Config already initialized at {config_dir}")
        return

    has_config = config_path.exists()
    has_credentials = credentials_path.exists()

    if not has_config and not has_credentials:
        # Fresh init — create both files
        create_default_config(config_dir, overwrite=False)
    else:
        # Partial init — only create the missing file(s)
        from ouroboros.config.models import fresh_config_data, get_default_credentials

        if not has_config:
            config_dict = fresh_config_data()
            config_path.write_text(
                yaml.dump(config_dict, default_flow_style=False, sort_keys=False), encoding="utf-8"
            )
        if not has_credentials:
            default_credentials = get_default_credentials()
            cred_dict = default_credentials.model_dump(mode="json")
            credentials_path.write_text(
                yaml.dump(cred_dict, default_flow_style=False, sort_keys=False), encoding="utf-8"
            )
            import os
            import stat

            os.chmod(credentials_path, stat.S_IRUSR | stat.S_IWUSR)

    print_success(f"Initialized config at {config_dir}")


def _validate_key_path(keys: list[str]) -> str | None:
    """Validate that a dot-notation key path matches the config schema.

    Returns an error message if the key is invalid, or None if valid.
    """
    from ouroboros.config.models import OuroborosConfig

    model = OuroborosConfig
    for i, k in enumerate(keys):
        fields = model.model_fields
        if k not in fields:
            path = ".".join(keys[: i + 1])
            valid = ", ".join(sorted(fields.keys()))
            return f"Unknown config key '{path}'. Valid keys at this level: {valid}"
        field_info = fields[k]
        # If not the last key, drill into the sub-model
        if i < len(keys) - 1:
            annotation = field_info.annotation
            # Unwrap Optional[T] / T | None so nested model fields remain
            # schema-validated instead of falling through to Pydantic's
            # default extra-field handling.
            args = get_args(annotation)
            non_none_args = tuple(arg for arg in args if arg is not type(None))
            if len(non_none_args) == 1 and len(non_none_args) != len(args):
                annotation = non_none_args[0]
            # Generic containers have dynamic child keys; their value-level
            # validators and the post-write load check enforce those entries.
            if get_origin(annotation) is not None:
                break
            if isinstance(annotation, type) and hasattr(annotation, "model_fields"):
                model = annotation
            else:
                break
    return None


@app.command("set")
def set_value(
    key: Annotated[str, typer.Argument(help="Configuration key (dot notation).")],
    value: Annotated[str, typer.Argument(help="Value to set.")],
) -> None:
    """Set a configuration value.

    Use dot notation for nested keys (e.g., orchestrator.runtime_backend).
    Keys are validated against the config schema before writing.

    [dim]Examples:[/dim]
    [dim]    ouroboros config set logging.level debug[/dim]
    [dim]    ouroboros config set models.default frontier[/dim]
    [dim]    ouroboros config set models.pin true[/dim]
    [dim]    ouroboros config set orchestrator.runtime_backend codex[/dim]
    """
    repairing_event_store_path = key == "persistence.database_path"
    data, config_path = _load_config(validate_event_store=not repairing_event_store_path)

    # Validate key path against schema
    keys = key.split(".")
    error = _validate_key_path(keys)
    if error:
        print_error(error)
        raise typer.Exit(1)

    # Navigate dot notation
    target = data
    for k in keys[:-1]:
        target = target.setdefault(k, {})
        if not isinstance(target, dict):
            print_error(f"Cannot set nested key: {key} ('{k}' is not a section)")
            raise typer.Exit(1)

    old_value = target.get(keys[-1])

    # Infer type from the existing value, else from the schema default (a key
    # absent from the file, such as ``models.pin``), to avoid string/int/bool
    # mismatches.
    type_reference = old_value
    if type_reference is None:
        from ouroboros.config.models import get_default_config
        from ouroboros.config_tui.fields import get_value

        type_reference = get_value(get_default_config().model_dump(mode="json"), key)
    parsed_value: str | int | float | bool = value
    if type_reference is not None:
        if isinstance(type_reference, bool):
            try:
                parsed_value = TypeAdapter(bool).validate_python(value)
            except ValidationError:
                print_error(
                    f"Invalid boolean value for {key}. "
                    "Use true/false, 1/0, yes/no, on/off, t/f, or y/n."
                )
                raise typer.Exit(1) from None
        elif isinstance(type_reference, int):
            try:
                parsed_value = int(value)
            except ValueError:
                pass
        elif isinstance(type_reference, float):
            try:
                parsed_value = float(value)
            except ValueError:
                pass

    target[keys[-1]] = parsed_value

    try:
        event_store_path_from_config(data, config_path)
    except ValueError as exc:
        print_error(f"Invalid value — not saved.\n{exc}")
        raise typer.Exit(1) from None

    from ouroboros.config_tui.persistence import ConfigWriteError, save_config_with_backup
    from ouroboros.core.errors import ConfigError

    try:
        save_config_with_backup(data, config_path)
    except (ConfigWriteError, OSError) as exc:
        reason = "Invalid value." if isinstance(exc.__cause__, ConfigError) else "Save failed."
        print_error(f"{reason}\n{exc}")
        raise typer.Exit(1) from None

    if old_value is not None:
        print_success(f"{key}: {old_value} → {parsed_value}")
    else:
        print_success(f"{key}: {parsed_value}")
    if key in _inert_settings(data):
        _warn_inert_settings([key])


@app.command()
def undo() -> None:
    """Restore the configuration saved before the last settings change.

    Every successful settings GUI save or `config set`
    keeps the previous file as config.yaml.bak; undo swaps it back in,
    so running undo twice redoes the change.
    """
    from ouroboros.config.models import get_config_dir, resolve_event_store_path

    config_path = get_config_dir() / "config.yaml"
    backup_path = get_config_dir() / "config.yaml.bak"
    if not backup_path.exists():
        print_error("Nothing to undo: no config.yaml.bak found.")
        raise typer.Exit(1)
    if not config_path.exists():
        print_error(f"Config not found: {config_path}")
        raise typer.Exit(1)

    current_bytes = config_path.read_bytes()
    backup_bytes = backup_path.read_bytes()
    try:
        backup_bytes.decode("utf-8")
    except UnicodeError:
        print_error("Backup must be UTF-8 encoded — undo aborted.")
        raise typer.Exit(1) from None
    try:
        from ouroboros.config.loader import load_config

        load_config(backup_path)
        # Both files share the same base directory for relative database paths.
        resolve_event_store_path(backup_path)
    except Exception as exc:
        print_error(f"Backup is not a valid config — undo aborted.\n{exc}")
        raise typer.Exit(1) from None
    # Swap: the replaced config becomes the new backup, so undo ↔ redo.
    config_path.write_bytes(backup_bytes)
    backup_path.write_bytes(current_bytes)
    print_success("Restored previous configuration (run undo again to redo).")


@app.command()
def validate() -> None:
    """Validate current configuration.

    Checks configuration files for errors and missing required values.
    Exits with status 1 if issues are found (scriptable).
    """
    data, config_path = _load_config()

    issues: list[str] = []

    # Check runtime backend
    orchestrator = data.get("orchestrator") or {}
    backend_val = orchestrator.get("runtime_backend")
    if not backend_val:
        issues.append("orchestrator.runtime_backend is not set")
    else:
        try:
            resolve_runtime_backend_name(str(backend_val))
        except ValueError:
            issues.append("orchestrator.runtime_backend is not supported")

    # Check CLI path exists
    capability = get_backend_capability(str(backend_val or ""))
    if capability is not None and capability.cli_config_key:
        cli = orchestrator.get(capability.cli_config_key)
        field = f"orchestrator.{capability.cli_config_key}"
        if cli is not None and not isinstance(cli, str):
            issues.append(f"{field} must be a string")
        elif cli:
            try:
                exists = Path(cli).expanduser().exists()
            except (OSError, ValueError, RuntimeError):
                exists = False
            if not exists:
                issues.append(f"{field} does not exist")

    # Try loading config through the validated schema
    try:
        from ouroboros.config.loader import load_config

        load_config()
    except Exception as exc:
        issues.append(f"Schema validation failed: {exc}")

    if issues:
        console.print("\n[bold red]Issues found:[/bold red]")
        for issue in issues:
            console.print(f"  [red]![/red] {issue}")
        console.print()
        raise typer.Exit(1)

    print_success("Configuration is valid.")


__all__ = ["app"]
