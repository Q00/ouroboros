"""Per-backend model catalog and installed-CLI detection (#1412).

Settings surfaces (the ``ouroboros config`` GUI, ourocode) need to offer
model choices per runtime backend without hardcoding model ids in UI code.
This module owns that catalog as a sibling of the capability registry.

Each catalog also declares how its backend turns a model tier into a model
(``model_selection``), which ``ouroboros.config.model_selection`` reads to
resolve every role's model: ``alias`` backends accept the Claude tier aliases,
``sentinel`` backends receive ``"default"`` (the CLI's own configured model),
and ``explicit`` backends take provider-owned ids as configured.

Dynamic refresh is an explicit opt-in hook: a backend may declare a
``list_command`` argv whose stdout is parsed into callable model ids. OpenCode,
Kiro, and Grok are wired because their listing commands have been verified;
other backends degrade to ``None`` (use the static catalog) until their CLI
support is verified.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Literal

from ouroboros.backends.capabilities import (
    get_backend_capability,
    runtime_backend_choices,
)
from ouroboros.codex.home import resolve_codex_home
from ouroboros.config._model_defaults import (
    CLAUDE_TIER_ALIASES,
    CODEX_TIER_MODELS,
    DEFAULT_HAIKU_MODEL,
    DEFAULT_OPUS_MODEL,
    DEFAULT_SONNET_MODEL,
)

# How a backend turns a model tier into a model:
# - "alias": the Claude CLI accepts ``haiku``/``sonnet``/``opus`` and resolves
#   each to its newest model.
# - "sentinel": the backend picks its own model; it receives ``"default"``.
# - "explicit": model ids are provider-owned (litellm routes) or come from the
#   backend's own discovery catalog (copilot), so configured values are kept.
ModelSelection = Literal["alias", "sentinel", "explicit"]

_ALIAS_MODEL_BACKENDS = frozenset({"claude", "claude_mcp"})
_EXPLICIT_MODEL_BACKENDS = frozenset({"litellm", "copilot"})

# Backends whose catalog starts with the ``"default"`` sentinel: every backend
# that selects its own model, plus copilot, whose unset value has always been
# the sentinel.
_DEFAULT_FIRST_MODEL_BACKENDS = frozenset(
    {
        "codex",
        "codex_mcp",
        "opencode",
        "kiro",
        "copilot",
        "hermes",
        "pi",
        "omp",
        "gjc",
        "antigravity",
        "vibe",
        "grok",
        "zcode",
        "gemini",
        "goose",
        "megacode",
        "host",
    }
)

# The sentinel the loader maps Claude-incapable backends to.
DEFAULT_MODEL_SENTINEL = "default"

# Alias backends list the tier aliases first, strongest first: Claude Code
# resolves each to the newest model of that class for its provider, so they never
# go stale. Concrete ids follow for a user who wants an exact pin.
_CLAUDE_ALIAS_CHOICES: tuple[str, ...] = tuple(
    CLAUDE_TIER_ALIASES[tier] for tier in ("frontier", "standard", "frugal")
)

_LIST_COMMAND_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class BackendModelCatalog:
    """Known model choices for one canonical backend.

    Attributes:
        backend: Canonical backend name.
        models: Known model ids, best-default first. May be empty for
            backends whose model space is free-form (e.g. litellm provider
            routes) — UIs must always offer a free-text custom entry on top
            of this tuple regardless of its length.
        model_selection: How this backend turns a model tier into a model
            (see ``ModelSelection``).
        list_args: Optional primary CLI subcommand argv (appended to the
            resolved backend binary) whose stdout is parsed into available
            model ids. ``None`` means dynamic listing is unsupported and
            callers must use the static ``models``.
    """

    backend: str
    models: tuple[str, ...]
    model_selection: ModelSelection
    list_args: tuple[str, ...] | None = None

    @property
    def default_model(self) -> str:
        """First listed model id, or the sentinel for a custom-entry-only catalog."""
        return self.models[0] if self.models else DEFAULT_MODEL_SENTINEL


# Native catalog additions, appended after the CLI-owned default. The Codex
# candidates come from its official model guide, not another CLI's catalog;
# account/provider availability is still determined by the target runtime.
_EXTRA_KNOWN_MODELS: dict[str, tuple[str, ...]] = {
    "claude": (DEFAULT_HAIKU_MODEL,),
    "codex": tuple(CODEX_TIER_MODELS.values()),
    # Grok Build model slugs, after the CLI-owned "default" sentinel. Verified
    # against a live `grok models` listing (grok-build, grok-composer-2.5-fast).
    "grok": ("grok-build", "grok-composer-2.5-fast"),
}

# Verified model-listing subcommands. The resolved backend binary is invoked
# with these args and the stdout is parsed by the backend's entry in
# `_LIST_PARSERS` (default: one model id per line).
_LIST_ARGS: dict[str, tuple[str, ...]] = {
    "opencode": ("models",),
    "kiro": ("chat", "--listmodels", "-f", "json"),
    "grok": ("models",),
}

# Kiro renamed the long-form listing flags across CLI releases. Prefer the
# compact form verified by current users, then retry the newer spelling before
# degrading to the static catalog.
_LIST_ARG_FALLBACKS: dict[str, tuple[tuple[str, ...], ...]] = {
    "kiro": (("chat", "--list-models", "--format", "json"),),
}


def _parse_models_one_per_line(stdout: str) -> tuple[str, ...]:
    """Default listing parser: one model id per non-blank line."""
    return tuple(line.strip() for line in stdout.splitlines() if line.strip())


def _parse_kiro_models(stdout: str) -> tuple[str, ...]:
    """Parse Kiro's JSON model listing into callable model ids.

    Kiro releases have emitted either a top-level list or an object containing
    ``models``/``data``. Entries may be bare ids or records. Accept only narrow
    id-like fields so display names and descriptions can never become
    ``--model`` values. Invalid or unknown payloads degrade to an empty tuple.
    """
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return ()

    entries: object
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        entries = payload.get("models", payload.get("data"))
    else:
        return ()
    if not isinstance(entries, list):
        return ()

    models: list[str] = []
    for entry in entries:
        model_id: object = entry
        if isinstance(entry, dict):
            model_id = next(
                (
                    entry[key]
                    for key in ("id", "modelId", "model_id", "model", "value")
                    if isinstance(entry.get(key), str)
                ),
                None,
            )
        if isinstance(model_id, str) and (value := model_id.strip()):
            models.append(value)
    return tuple(dict.fromkeys(models))


def _parse_grok_models(stdout: str) -> tuple[str, ...]:
    """Parse ``grok models`` output into callable model ids.

    Grok prints auth / default-model headers and a bulleted "Available models"
    list rather than one id per line, e.g.::

        You are logged in with grok.com.

        Default model: grok-composer-2.5-fast

        Available models:
          - grok-build
          * grok-composer-2.5-fast (default)

    Extract the bulleted ids (dropping the ``-``/``*`` bullet and any trailing
    ``(default)`` marker), preserving order and de-duplicating, so the catalog
    reflects exactly what the user's Grok CLI can call.
    """
    models: list[str] = []
    in_list = False
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("available models"):
            in_list = True
            continue
        if in_list and stripped[0] in "-*":
            parts = stripped[1:].strip().split()
            if parts:
                models.append(parts[0])
    return tuple(dict.fromkeys(models))


# Backend-specific stdout parsers for `refresh_models`. Backends absent here use
# `_parse_models_one_per_line`.
_LIST_PARSERS: dict[str, Callable[[str], tuple[str, ...]]] = {
    "kiro": _parse_kiro_models,
    "grok": _parse_grok_models,
}


def _build_catalogs() -> dict[str, BackendModelCatalog]:
    catalogs: dict[str, BackendModelCatalog] = {}
    for name in runtime_backend_choices():
        if name in _DEFAULT_FIRST_MODEL_BACKENDS:
            models: tuple[str, ...] = (DEFAULT_MODEL_SENTINEL,)
        else:
            models = (DEFAULT_OPUS_MODEL, DEFAULT_SONNET_MODEL)
        if name in _ALIAS_MODEL_BACKENDS:
            models = _CLAUDE_ALIAS_CHOICES + models
        models = models + _EXTRA_KNOWN_MODELS.get(name, ())
        catalogs[name] = BackendModelCatalog(
            backend=name,
            models=models,
            model_selection=_model_selection(name),
            list_args=_LIST_ARGS.get(name),
        )
    # LLM-only backends: litellm model ids are provider/backend-owned
    # free-form strings, so the catalog is custom-entry-only. ourocode ACP maps
    # known backend selectors only; keep its catalog explicit so settings
    # surfaces do not imply arbitrary model-id support.
    # ourocode rejects raw model ids and aliases, so it resolves as a sentinel
    # backend (``"default"`` selects its OAuth Claude).
    catalogs["litellm"] = BackendModelCatalog(
        backend="litellm", models=(), model_selection="explicit"
    )
    catalogs["ourocode"] = BackendModelCatalog(
        backend="ourocode",
        models=("claude", "claude_api", "codex", "gemini"),
        model_selection="sentinel",
    )
    # dsh's model choice lives in its Cordis composition file; the ACP wire
    # has no per-session model parameter, so the catalog is custom-entry-only.
    catalogs["dsh"] = BackendModelCatalog(backend="dsh", models=(), model_selection="sentinel")
    return catalogs


def _model_selection(name: str) -> ModelSelection:
    if name in _ALIAS_MODEL_BACKENDS:
        return "alias"
    if name in _EXPLICIT_MODEL_BACKENDS:
        return "explicit"
    return "sentinel"


_CATALOGS: dict[str, BackendModelCatalog] = _build_catalogs()


def get_model_catalog(backend: str) -> BackendModelCatalog:
    """Return the model catalog for a backend name or alias.

    Raises:
        ValueError: If the backend is unknown.
    """
    capability = get_backend_capability(backend)
    if capability is None or capability.name not in _CATALOGS:
        msg = f"No model catalog for backend: {backend.strip().lower()}"
        raise ValueError(msg)
    return _CATALOGS[capability.name]


def recommended_cli_models(backend: str, models: tuple[str, ...]) -> tuple[str, ...]:
    """Curate ordinary choices without changing explicit or saved model ids.

    Only known OpenCode MiniMax text routes are curated. Keep CLI availability
    authoritative: never add a route that the installed CLI did not list.
    Media models and custom provider namespaces retain their original ordering.
    """
    if backend != "opencode":
        return models
    routes = {
        "minimax/": ("MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"),
        "minimax-cn/": ("MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"),
        "openrouter/minimax/": ("minimax-m3.1-flash:free", "minimax-m3"),
        "opencode/": ("minimax-m3.1-flash-free", "minimax-m3"),
    }
    available = set(models)
    emitted: set[str] = set()
    choices: list[str] = []
    for model in models:
        for prefix, current in routes.items():
            suffix = model.removeprefix(prefix).lower()
            is_text_model = (
                (suffix.startswith("minimax-m") and suffix[9:10].isdigit())
                or suffix == "minimax-text-01"
                or (suffix.startswith("abab") and suffix.endswith("-chat"))
            )
            if model.startswith(prefix) and is_text_model:
                if prefix not in emitted:
                    choices.extend(prefix + name for name in current if prefix + name in available)
                    emitted.add(prefix)
                break
        else:
            choices.append(model)
    return tuple(choices)


def model_choices(backend: str) -> tuple[str, ...]:
    """Known model choices for a backend (UIs append a custom entry)."""
    return get_model_catalog(backend).models


def uses_default_model_sentinel(backend: str) -> bool:
    """Whether ``"default"`` is a safe persisted model value for this backend."""
    capability = get_backend_capability(backend)
    return capability is not None and capability.name in _DEFAULT_FIRST_MODEL_BACKENDS


def refresh_models(
    backend: str,
    *,
    timeout_seconds: float = _LIST_COMMAND_TIMEOUT_SECONDS,
) -> tuple[str, ...] | None:
    """Dynamically list models for a backend, or ``None`` to use the static catalog.

    Runs the backend's verified listing subcommand against its resolved CLI
    binary (configured path first, then PATH). Backends may declare compatible
    fallback spellings for CLI-version transitions. Degrades to ``None`` (never
    raises) when listing is unsupported, the CLI is not installed, every
    command fails or times out, or every output is unparseable.
    """
    catalog = get_model_catalog(backend)
    if catalog.list_args is None:
        return None
    cli_path = detect_backend_cli(backend)
    if cli_path is None:
        return None

    parser = _LIST_PARSERS.get(catalog.backend, _parse_models_one_per_line)
    commands = (catalog.list_args, *_LIST_ARG_FALLBACKS.get(catalog.backend, ()))
    for list_args in commands:
        try:
            result = subprocess.run(  # noqa: S603 - resolved binary + code-owned args
                (cli_path, *list_args),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=True,
            )
        except OSError:
            return None
        except subprocess.SubprocessError:
            continue
        models = parser(result.stdout)
        if models:
            return models
    return None


# Maps canonical backend name → loader getter for its configured CLI path.
# claude's getter is get_cli_path (the SDK-bundled CLI override).
_CLI_PATH_GETTERS: dict[str, str] = {
    "claude": "get_cli_path",
    "codex": "get_codex_cli_path",
    "copilot": "get_copilot_cli_path",
    "gemini": "get_gemini_cli_path",
    "hermes": "get_hermes_cli_path",
    "kiro": "get_kiro_cli_path",
    "opencode": "get_opencode_cli_path",
    "goose": "get_goose_cli_path",
    "pi": "get_pi_cli_path",
    # omp resolves through the canonical validated resolver (independently
    # checked env > config > PATH), mirroring runtime construction exactly.
    "omp": "resolve_omp_cli_path",
    "gjc": "get_gjc_cli_path",
    "antigravity": "get_antigravity_cli_path",
    "vibe": "get_vibe_cli_path",
    "grok": "get_grok_cli_path",
    "ourocode": "get_ourocode_cli_path",
    # Zcode is runtime-only and Claude-incapable (runs Z.ai GLM-5). Its CLI
    # path is resolved exactly like the other runtime-only CLIs above: env
    # / config / macOS app-bundle default, via ``get_zcode_cli_path``.
    # Without this entry, ``detect_backend_cli("zcode")`` ignored the
    # configured path and Zcode was invisible to ``installed_backends()``.
    "zcode": "get_zcode_cli_path",
    "megacode": "resolve_megacode_cli_path",
    "dsh": "get_dsh_cli_path",
}


def detect_backend_cli(backend: str) -> str | None:
    """Return the resolved CLI path for a backend, or ``None`` if not installed.

    Resolution mirrors runtime construction: the explicitly configured path
    (env var / config.yaml, via the loader getter) wins, then ``PATH``
    lookup of the capability's ``cli_name``. Backends without a CLI surface
    (litellm) return ``None``.
    """
    capability = get_backend_capability(backend)
    if capability is None:
        msg = f"Unsupported backend: {backend.strip().lower()}"
        raise ValueError(msg)
    getter_name = _CLI_PATH_GETTERS.get(capability.name)
    if getter_name is not None:
        # Deferred import: config.loader imports ouroboros.backends, so a
        # module-level import here would be circular.
        from ouroboros.config import loader as config_loader

        configured = getattr(config_loader, getter_name)()
        if capability.name == "megacode":
            # The shared resolver already validated this path. Do not fall
            # back to catalog PATH lookup, which accepts relative entries.
            return configured
        if configured:
            configured_path = _resolve_executable_candidate(configured)
            if configured_path is not None:
                return configured_path
    if capability.cli_name:
        return shutil.which(capability.cli_name)
    return None


def _resolve_executable_candidate(candidate: str) -> str | None:
    """Return an executable path for a configured CLI candidate, if usable."""
    value = candidate.strip()
    if not value:
        return None
    if os.sep not in value and (os.altsep is None or os.altsep not in value):
        return shutil.which(value)
    path = Path(value).expanduser()
    if path.is_file() and os.access(path, os.X_OK):
        return str(path)
    return None


def installed_backends() -> dict[str, str | None]:
    """Map every runtime-capable backend to its CLI path (``None`` = not installed)."""
    return {name: detect_backend_cli(name) for name in runtime_backend_choices()}


def configured_default_model(backend: str) -> str | None:
    """Resolve what the ``"default"`` sentinel currently means for a backend.

    Sentinel backends defer model choice to the CLI's own user config; this
    reads only the model field from that file so settings UIs can render
    "default — currently <model>" instead of an opaque sentinel. Returns
    ``None`` when the backend keeps no such file, the file is missing, or
    parsing fails — never raises.
    """
    capability = get_backend_capability(backend)
    if capability is None:
        return None
    try:
        if capability.name == "hermes":
            import yaml

            config_path = Path.home() / ".hermes" / "config.yaml"
            if not config_path.exists():
                return None
            data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            model = data.get("model")
            if isinstance(model, dict):
                value = model.get("default")
                return str(value) if value else None
            return None
        if capability.name == "codex":
            import tomllib

            config_path = resolve_codex_home() / "config.toml"
            if not config_path.exists():
                return None
            data = tomllib.loads(config_path.read_text(encoding="utf-8"))
            value = data.get("model")
            return str(value) if value else None
    except Exception:  # noqa: BLE001 - a hint must never break the caller
        return None
    return None


# Codex keeps the model list its picker shows in ``<CODEX_HOME>/models_cache.json``.
_CODEX_MODELS_CACHE = "models_cache.json"
_MAX_MODELS_CACHE_BYTES = 4 * 1024 * 1024
_MAX_MODELS_CACHE_ENTRIES = 1000
_MAX_LISTED_MODELS = 100
_MAX_DISPLAY_NAME_CHARS = 120
# The ids the Codex adapter accepts for ``--model``, at most 128 characters.
_LISTED_MODEL_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@-]{0,127}$")


@dataclass(frozen=True, slots=True)
class ListedModel:
    """One model a CLI offers in its own model picker."""

    slug: str
    display_name: str | None = None


# (path, mtime_ns, size) of the cache file last read, and what it listed: the
# console asks for suggestions on every page refresh, the file rarely changes.
_codex_listed_memo: tuple[tuple[str, int, int], tuple[ListedModel, ...] | None] | None = None


def codex_listed_models(codex_home: str | Path | None = None) -> tuple[ListedModel, ...] | None:
    """The models Codex offers in its own picker, read from its model cache.

    Codex CLI saves the model list it fetches to ``models_cache.json`` in the
    Codex home (``resolve_codex_home``): an object whose ``models`` array holds
    one record per model with ``slug``, ``display_name`` and ``visibility``.
    The records whose ``visibility`` is ``"list"`` are what its picker shows;
    they are returned in file order, without duplicates, at most 100.

    The list says what Codex offers, not what a given account may use.
    Returns ``None``, so callers keep the static catalog, when the file is
    missing, not a regular file, larger than 4 MiB, not UTF-8 JSON of that
    shape, or lists no usable model. A record whose ``slug`` is not a model id
    the Codex adapter accepts is skipped. Never raises, and reads the file
    again only when its size or modification time changes.
    """
    global _codex_listed_memo
    try:
        path = resolve_codex_home(codex_home) / _CODEX_MODELS_CACHE
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_MODELS_CACHE_BYTES:
            return None
        key = (str(path), info.st_mtime_ns, info.st_size)
        memo = _codex_listed_memo
        if memo is not None and memo[0] == key:
            return memo[1]
        with path.open("rb") as handle:
            raw = handle.read(_MAX_MODELS_CACHE_BYTES + 1)
        if len(raw) > _MAX_MODELS_CACHE_BYTES:
            return None
        listed = _parse_codex_models_cache(json.loads(raw.decode("utf-8")))
        _codex_listed_memo = (key, listed)
        return listed
    except Exception:  # noqa: BLE001 - a suggestion list must never break the caller
        return None


def _parse_codex_models_cache(data: object) -> tuple[ListedModel, ...] | None:
    if not isinstance(data, dict):
        return None
    entries = data.get("models")
    if not isinstance(entries, list):
        return None
    listed: list[ListedModel] = []
    seen: set[str] = set()
    for entry in entries[:_MAX_MODELS_CACHE_ENTRIES]:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue
        slug = entry.get("slug")
        if (
            not isinstance(slug, str)
            or slug == DEFAULT_MODEL_SENTINEL
            or slug in seen
            or not _LISTED_MODEL_SLUG.match(slug)
        ):
            continue
        name = entry.get("display_name")
        display = name.strip() if isinstance(name, str) else ""
        if len(display) > _MAX_DISPLAY_NAME_CHARS or not display.isprintable():
            display = ""
        seen.add(slug)
        listed.append(ListedModel(slug=slug, display_name=display or None))
        if len(listed) >= _MAX_LISTED_MODELS:
            break
    return tuple(listed) or None


__all__ = [
    "DEFAULT_MODEL_SENTINEL",
    "BackendModelCatalog",
    "ListedModel",
    "ModelSelection",
    "codex_listed_models",
    "configured_default_model",
    "detect_backend_cli",
    "get_model_catalog",
    "installed_backends",
    "model_choices",
    "recommended_cli_models",
    "refresh_models",
    "uses_default_model_sentinel",
]
