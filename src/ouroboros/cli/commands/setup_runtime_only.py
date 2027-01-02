"""Setup for runtimes that do not imply a completion provider."""

from pathlib import Path

import typer
import yaml

from ouroboros.backends import llm_backend_choices
from ouroboros.cli.formatters.panels import print_info, print_success
from ouroboros.config import loader
from ouroboros.config.models import fresh_config_data


def _choose_completion(existing: str | None, requested: str | None, non_interactive: bool) -> str:
    choices = ("deferred", *llm_backend_choices(), "claude_code")
    print_info(
        "Interview, seed generation, semantic evaluation and reflection need a separate "
        "completion provider. Choose deferred for execution only. Provider usage may incur charges."
    )
    if requested is None and not non_interactive:
        requested = typer.prompt(
            "Completion provider (" + ", ".join(choices) + ")", default=existing or "deferred"
        )
    selected = requested if requested is not None else existing or "deferred"
    if selected not in choices:
        raise typer.BadParameter("Choose --llm-backend from " + ", ".join(choices))
    return selected


def setup_runtime_only_backend(
    backend: str,
    cli_path: str | None,
    cli_config_key: str | None,
    *,
    llm_backend: str | None = None,
    non_interactive: bool = True,
) -> None:
    """Resolve choices before creating defaults so an aborted prompt leaves no Claude selection."""
    config_dir = loader.ensure_config_dir()
    config_path = config_dir / "config.yaml"
    fresh = not config_path.exists()
    config_dict = {} if fresh else yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(config_dict, dict):
        raise typer.BadParameter(
            f"~/.ouroboros/config.yaml top-level is not a mapping — aborting {backend} setup."
        )

    if backend in ("vibe", "grok", "antigravity"):
        llm = config_dict.get("llm", {})
        if not isinstance(llm, dict):
            raise typer.BadParameter("Expected a mapping for llm in config.yaml.")
        llm_backend = _choose_completion(llm.get("backend"), llm_backend, non_interactive)
        print_info(
            f"Completion selection: {llm_backend}. To change it, run "
            f"ouroboros setup --runtime {backend} --llm-backend PROVIDER (for example codex or gemini)."
        )
        print_info(
            "Use ouroboros mcp serve to inherit config. Explicit --runtime and --llm-backend "
            "flags in your MCP launcher override it."
        )

    if fresh and (config_dir / "credentials.yaml").is_file():
        # Restore only the missing configuration without rewriting saved credentials.
        config_dict = fresh_config_data()
    elif fresh:
        loader.create_default_config(config_dir)
        config_dict = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if llm_backend is not None:
        config_dict.setdefault("llm", {})["backend"] = llm_backend

    orch = config_dict.get("orchestrator")
    if not isinstance(orch, dict):
        orch = {}
        config_dict["orchestrator"] = orch
    orch["runtime_backend"] = backend
    if cli_path is not None and cli_config_key is not None:
        orch[cli_config_key] = cli_path

    with config_path.open("w", encoding="utf-8") as f:
        yaml.dump(config_dict, f, default_flow_style=False, sort_keys=False)

    if cli_path is not None:
        print_success(f"Configured {backend} runtime (CLI: {cli_path})")
    else:
        print_success(f"Configured {backend} runtime (no CLI — host-driven dispatch)")
    print_info(f"Config saved to: {config_path}")


def setup_antigravity(
    antigravity_path: str, *, llm_backend: str | None = None, non_interactive: bool = True
) -> None:
    """Configure Ouroboros for the Antigravity CLI (``agy``) runtime."""
    setup_runtime_only_backend(
        "antigravity",
        antigravity_path,
        "antigravity_cli_path",
        llm_backend=llm_backend,
        non_interactive=non_interactive,
    )


def setup_vibe(
    vibe_path: str, *, llm_backend: str | None = None, non_interactive: bool = True
) -> None:
    """Configure Ouroboros for the Mistral Vibe CLI (``vibe``) runtime."""
    setup_runtime_only_backend(
        "vibe",
        str(Path(vibe_path).absolute()),
        "vibe_cli_path",
        llm_backend=llm_backend,
        non_interactive=non_interactive,
    )


def setup_grok(
    grok_path: str, *, llm_backend: str | None = None, non_interactive: bool = True
) -> None:
    """Configure Ouroboros for the Grok Build CLI (``grok``) runtime."""
    setup_runtime_only_backend(
        "grok", grok_path, "grok_cli_path", llm_backend=llm_backend, non_interactive=non_interactive
    )
