"""Uninstall command for Ouroboros.

Cleanly reverses everything `ouroboros setup` did:
  1. MCP server registration  (~/.claude/mcp.json, ~/.codex/config.toml)
  2. CLAUDE.md integration block (<!-- ooo:START --> … <!-- ooo:END -->)
  3. Codex artifacts          (current packaged rules/skills plus legacy ~/.codex/skills/ouroboros/)
  4. Data directory           (~/.ouroboros/)

Does NOT remove:
  - The Python package itself (user runs pip/uv/pipx uninstall separately)
  - The Claude Code plugin   (user runs `claude plugin uninstall ouroboros`)
  - Project source code or git history
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import tomllib
from typing import Annotated, Literal

import typer

from ouroboros.cli.formatters import console
from ouroboros.cli.formatters.panels import (
    print_info,
    print_success,
    print_warning,
)
from ouroboros.cli.opencode_config import (
    bridge_plugin_path,
    find_opencode_config,
    is_bridge_plugin_entry,
    is_v2_bridge_plugin_entry,
    opencode_config_dir,
)
from ouroboros.codex import CODEX_RULE_FILENAME, resolve_codex_home, resolve_packaged_codex_assets

app = typer.Typer(
    name="uninstall",
    help="Cleanly remove Ouroboros from your system.",
)


def _write_claude_text(path: Path, content: str, *, keep_data: bool) -> None:
    """Edit only the external file when a hard link may share kept data."""
    info = path.stat() if keep_data else None
    if info is None or info.st_nlink == 1:
        path.write_text(content, encoding="utf-8")
        return

    # The atomic writer copies the mode. Windows cannot remove a read-only temp on failure.
    if not info.st_mode & 0o222:
        raise PermissionError(path)

    from ouroboros.cli.commands.setup import _atomic_write_text

    _atomic_write_text(path, content)


# ── Removal helpers ──────────────────────────────────────────────
# Each returns True on success, False on skip/failure.
# Failures are reported via print_warning — never raise.


def _remove_claude_mcp(dry_run: bool, *, keep_data: bool = False) -> bool:
    """Remove ouroboros entry from ~/.claude/mcp.json."""
    mcp_path = Path.home() / ".claude" / "mcp.json"
    if not mcp_path.exists():
        return False

    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        print_warning("~/.claude/mcp.json is malformed — skipping.")
        return False
    servers = data.get("mcpServers", {})
    if "ouroboros" not in servers:
        return False

    if dry_run:
        print_info("[dry-run] Would remove ouroboros from ~/.claude/mcp.json")
        return True

    del servers["ouroboros"]
    try:
        _write_claude_text(mcp_path, json.dumps(data, indent=2) + "\n", keep_data=keep_data)
    except OSError:
        print_warning("Could not write ~/.claude/mcp.json — skipping.")
        return False
    print_success("Removed ouroboros from ~/.claude/mcp.json")
    return True


def _remove_codex_mcp(dry_run: bool) -> bool:
    """Remove ouroboros MCP section from ~/.codex/config.toml."""
    from ouroboros.cli.commands.setup import (
        _atomic_write_text_if_current_matches,
        _codex_mcp_entry_from_toml,
        _has_managed_codex_mcp_comment,
        _is_setup_managed_codex_mcp_entry,
        _remove_codex_mcp_section,
        _snapshot_path,
    )

    codex_config = resolve_codex_home() / "config.toml"
    if not codex_config.exists():
        return False

    config_snapshot = _snapshot_path(codex_config)
    try:
        raw = codex_config.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print_warning("~/.codex/config.toml is unreadable — skipping.")
        return False
    try:
        parsed = tomllib.loads(raw)
    except tomllib.TOMLDecodeError:
        print_warning("~/.codex/config.toml is malformed — skipping Codex MCP removal.")
        return False
    entry = _codex_mcp_entry_from_toml(parsed)
    if entry is None:
        return False
    if not _is_setup_managed_codex_mcp_entry(
        entry,
        has_managed_comment=_has_managed_codex_mcp_comment(raw),
    ):
        print_info("Preserved user-managed Ouroboros MCP config in ~/.codex/config.toml")
        return False

    if dry_run:
        print_info("[dry-run] Would remove ouroboros from ~/.codex/config.toml")
        return True

    cleaned, removed = _remove_codex_mcp_section(raw)
    if not removed:
        print_warning("Codex MCP ownership was detected but no removable TOML entry was found.")
        return False
    try:
        tomllib.loads(cleaned)
    except tomllib.TOMLDecodeError:
        print_warning("Codex MCP removal would create malformed TOML — skipping.")
        return False
    try:
        _atomic_write_text_if_current_matches(
            codex_config,
            cleaned,
            config_snapshot,
        )
    except OSError:
        print_warning("Could not write ~/.codex/config.toml — skipping.")
        return False
    print_success("Removed ouroboros from ~/.codex/config.toml")
    return True


def _codex_artifact_paths() -> tuple[list[Path], list[Path]]:
    """Find the existing rule files and skill directories managed by setup."""
    codex_dir = resolve_codex_home()
    try:
        with resolve_packaged_codex_assets() as assets:
            managed_relative_paths = set(assets.managed_relative_install_paths)
    except FileNotFoundError:
        managed_relative_paths = {Path("rules") / CODEX_RULE_FILENAME}
    managed_relative_paths.add(Path("skills") / "ouroboros")  # legacy setup path

    rule_paths = [
        codex_dir / relative_path
        for relative_path in managed_relative_paths
        if relative_path.parts[:1] == ("rules",) and (codex_dir / relative_path).exists()
    ]
    skill_paths = [
        codex_dir / relative_path
        for relative_path in managed_relative_paths
        if relative_path.parts[:1] == ("skills",) and (codex_dir / relative_path).exists()
    ]
    return rule_paths, skill_paths


def _remove_codex_artifacts(
    dry_run: bool, *, paths: tuple[list[Path], list[Path]] | None = None
) -> bool:
    """Remove only the selected rules and skills, reporting partial failures."""
    rule_paths, skill_paths = paths if paths is not None else _codex_artifact_paths()
    had_work = False
    all_ok = True

    for rules_path in rule_paths:
        had_work = True
        if dry_run:
            print_info(f"[dry-run] Would remove {rules_path}")
        else:
            try:
                rules_path.unlink()
                print_success(f"Removed {rules_path}")
            except OSError:
                print_warning(f"Could not remove {rules_path} — skipping.")
                all_ok = False

    for skills_path in skill_paths:
        had_work = True
        if dry_run:
            print_info(f"[dry-run] Would remove {skills_path}/")
        else:
            try:
                shutil.rmtree(skills_path)
                print_success(f"Removed {skills_path}/")
            except OSError:
                print_warning(f"Could not remove {skills_path}/ — skipping.")
                all_ok = False

    return had_work and all_ok


def _strip_jsonc(text: str) -> str:
    """Strip JSONC features (comments, trailing commas) to produce valid JSON.

    .. deprecated::
        Forwards to :func:`ouroboros.cli.jsonc.strip_jsonc` which handles
        quoted strings correctly.
    """
    from ouroboros.cli.jsonc import strip_jsonc

    return strip_jsonc(text)


def _find_opencode_config() -> Path | None:
    """Locate existing OpenCode config (``opencode.jsonc`` or ``opencode.json``).

    Delegates to :func:`ouroboros.cli.opencode_config.find_opencode_config`
    with ``allow_default=False`` so that uninstall skips cleanly when no
    config file exists.
    """
    return find_opencode_config(allow_default=False)


def _opencode_unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _load_opencode_uninstall_config(config_path: Path) -> tuple[str, dict, object] | None:
    """Read a stable editable config, refusing ambiguous V2 JSONC rewrites."""
    from ouroboros.cli.commands.setup import _snapshot_path

    try:
        snapshot = _snapshot_path(config_path)
        raw = config_path.read_text(encoding="utf-8")
        parsed = json.loads(_strip_jsonc(raw), object_pairs_hook=_opencode_unique_keys)
        if not isinstance(parsed, dict):
            raise ValueError("expected config object")
        # JSONC-to-JSON rewriting erases user comments. Retain legacy V1
        # behavior, but never expand that data loss to V2 configurations.
        if "plugins" in parsed:
            json.loads(raw, object_pairs_hook=_opencode_unique_keys)
        return raw, parsed, snapshot
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        print_warning(
            f"Cannot safely edit {config_path}; remove the Ouroboros entries manually "
            "to preserve comments and ambiguous settings."
        )
        return None


def _write_opencode_uninstall_config(config_path: Path, data: dict, snapshot: object) -> bool:
    from ouroboros.cli.commands.setup import _atomic_write_text_if_current_matches

    try:
        _atomic_write_text_if_current_matches(
            config_path, json.dumps(data, indent=2) + "\n", snapshot
        )
    except OSError:
        print_warning(f"Could not safely write {config_path} — skipping.")
        return False
    return True


def _remove_opencode_mcp(dry_run: bool, *, config_path: Path | None = None) -> bool:
    """Remove ouroboros entry from OpenCode config (opencode.jsonc or opencode.json)."""
    if config_path is None:
        config_path = _find_opencode_config()
    if config_path is None:
        return False

    loaded = _load_opencode_uninstall_config(config_path)
    if loaded is None:
        return False
    original_text, data, snapshot = loaded
    mcp = data.get("mcp")
    if not isinstance(mcp, dict) or "ouroboros" not in mcp:
        return False

    if dry_run:
        print_info(f"[dry-run] Would remove ouroboros from {config_path}")
        return True

    del mcp["ouroboros"]

    from ouroboros.cli.commands.setup import _warn_if_opencode_jsonc_comments_removed

    _warn_if_opencode_jsonc_comments_removed(config_path, original_text)

    if not _write_opencode_uninstall_config(config_path, data, snapshot):
        return False
    print_success(f"Removed ouroboros from {config_path}")
    return True


def _remove_claude_md_block(project_dir: Path, dry_run: bool, *, keep_data: bool = False) -> bool:
    """Remove <!-- ooo:START --> … <!-- ooo:END --> block from CLAUDE.md."""
    claude_md = project_dir / "CLAUDE.md"
    if not claude_md.exists():
        return False

    try:
        content = claude_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print_warning(f"Could not read {claude_md} — skipping.")
        return False
    if "<!-- ooo:START -->" not in content:
        return False

    if dry_run:
        print_info(f"[dry-run] Would remove ooo block from {claude_md}")
        return True

    cleaned = re.sub(
        r"<!-- ooo:START -->.*?<!-- ooo:END -->\n?",
        "",
        content,
        flags=re.DOTALL,
    )
    try:
        _write_claude_text(claude_md, cleaned, keep_data=keep_data)
    except OSError:
        print_warning(f"Could not write {claude_md} — skipping.")
        return False
    print_success(f"Removed Ouroboros block from {claude_md}")
    return True


def _remove_data_dir(dry_run: bool, *, data_dir: Path | None = None) -> bool:
    """Remove ~/.ouroboros/ directory."""
    if data_dir is None:
        data_dir = Path.home() / ".ouroboros"
    if not data_dir.exists():
        return False

    if dry_run:
        print_info("[dry-run] Would remove ~/.ouroboros/")
        return True

    from ouroboros.observability.logging import release_file_logging_under

    try:
        # CLI startup can open our own log, which blocks deletion on Windows.
        release_file_logging_under(data_dir)
        shutil.rmtree(data_dir)
    except OSError:
        print_warning("Could not fully remove ~/.ouroboros/ — partial cleanup.")
        return False
    print_success("Removed ~/.ouroboros/")
    return True


@dataclass(frozen=True)
class _BridgeTargets:
    """The registration file and plugin directory can be selected independently."""

    config_dir: Path
    config_path: Path | None
    plugin_dir: Path | None


def _remove_opencode_bridge_plugin(dry_run: bool, *, targets: _BridgeTargets | None = None) -> bool:
    """Remove the installed bridge and its V1 or V2 config registration."""
    if targets is None:
        config_dir = opencode_config_dir()
        targets = _BridgeTargets(
            config_dir, _find_opencode_config(), config_dir / "plugins" / "ouroboros-bridge"
        )
    config_dir = targets.config_dir
    plugin_dir = targets.plugin_dir
    config_path = targets.config_path
    removed = False
    if config_path is not None:
        loaded = _load_opencode_uninstall_config(config_path)
        if loaded is None:
            return False
        raw, data, snapshot = loaded
        count = 0
        for key, matcher in (
            ("plugin", is_bridge_plugin_entry),
            (
                "plugins",
                lambda entry: is_v2_bridge_plugin_entry(entry, config_dir, config_path.parent),
            ),
        ):
            entries = data.get(key, [])
            if isinstance(entries, list):
                kept = [entry for entry in entries if not matcher(entry)]
                count += len(entries) - len(kept)
                if len(kept) != len(entries):
                    data[key] = kept
        if count:
            if dry_run:
                print_info(f"[dry-run] Would remove bridge plugin from {config_path}")
                removed = True
            else:
                from ouroboros.cli.commands.setup import _warn_if_opencode_jsonc_comments_removed

                _warn_if_opencode_jsonc_comments_removed(config_path, raw)
                if not _write_opencode_uninstall_config(config_path, data, snapshot):
                    return False
                print_success(f"Removed bridge plugin entry from {config_path}")
                removed = True
    if plugin_dir is not None and plugin_dir.exists():
        if dry_run:
            print_info(f"[dry-run] Would remove {plugin_dir}/")
            return True
        try:
            shutil.rmtree(plugin_dir)
        except OSError:
            print_warning(f"Could not remove {plugin_dir}/ — skipping.")
            return False
        print_success(f"Removed OpenCode bridge plugin ({plugin_dir}/)")
        removed = True
    return removed


def _remove_project_dir(project_dir: Path, dry_run: bool) -> bool:
    """Remove .ouroboros/ directory in the current project."""
    ooo_dir = project_dir / ".ouroboros"
    if not ooo_dir.exists():
        return False

    if dry_run:
        print_info(f"[dry-run] Would remove {ooo_dir}/")
        return True

    try:
        shutil.rmtree(ooo_dir)
    except OSError:
        print_warning(f"Could not remove {ooo_dir}/ — skipping.")
        return False
    print_success(f"Removed {ooo_dir}/")
    return True


@dataclass(frozen=True)
class _Removal:
    """The entry to remove and the operation permitted on that entry."""

    entry: Path
    operation: Literal["rmtree", "unlink_file", "unlink_symlink", "rmdir"]

    @property
    def is_directory_link(self) -> bool:
        return self.operation in {"unlink_symlink", "rmdir"}

    def describe(self, label: str, display: str) -> str:
        if self.is_directory_link:
            return f"{label} (directory link only, {display})"
        return f"{label} ({display}/)"


class _RemovalPlan:
    """Keep retained paths reachable and select each recursive removal once."""

    def __init__(self, data: Path, project: Path, *, keep_data: bool) -> None:
        self.manual_cleanup: list[str] = []
        self._roots: set[Path] = set()
        self._required: set[tuple[int, int]] = set()
        self._candidates: dict[Path, _Removal] = {}
        self.data_routes: tuple[Path, ...] = (data,)
        self._shared_root: Path | None = None
        self._shared_dependencies: set[tuple[int, int]] = set()

        # Classify the project before discovering any integration targets.
        # When both names reach home data, only the home policy owns them.
        if project.exists():
            try:
                if project.samefile(data):
                    self._shared_root = data.resolve(strict=True)
                    if project != data:
                        self.data_routes = (data, project)
                else:
                    self.add(project)
            except FileNotFoundError:
                # A project can exist without a home data directory.
                self.add(project)
            except (OSError, RuntimeError, ValueError):
                self.manual_cleanup.append(
                    f"Project config ({project} — could not verify directory identity)"
                )

        if self._shared_root is not None:
            # Capture both routes while every intermediate entry still exists.
            try:
                for route in self.data_routes:
                    self._record_dependencies(route, self._shared_dependencies)
            except (OSError, RuntimeError, ValueError) as exc:
                print_warning("Could not verify shared data routes — skipping uninstall.")
                raise typer.Exit(1) from exc

        if keep_data:
            self.retain_data()
        elif data.exists():
            for route in self.data_routes:
                self.add(route)

    def retain_data(self) -> None:
        """Keep the entire route through each name, including managed ancestors."""
        if self._shared_root is None:
            self.protect(self.data_routes[0])
            return
        self._roots.update(self.data_routes)
        self._roots.add(self._shared_root)
        self._required.update(self._shared_dependencies)

    @staticmethod
    def _entry_id(path: Path) -> tuple[int, int]:
        # Junction targets can use a different spelling (Windows extended paths).
        info = path.lstat()
        return info.st_dev, info.st_ino

    def protect(self, path: Path) -> None:
        """Retain a root and the directory entries needed to reach it."""
        try:
            self._protect_route(path.absolute())
        except (OSError, RuntimeError, ValueError) as exc:
            print_warning(f"Could not verify the location of {path} — skipping uninstall.")
            raise typer.Exit(1) from exc

    def _protect_route(self, path: Path) -> None:
        try:
            destination = path.resolve(strict=True)
        except FileNotFoundError:
            return  # A stale registration has no live destination.
        self._roots.update((path, destination))
        self._record_dependencies(path, self._required)

    def _record_dependencies(self, path: Path, required: set[tuple[int, int]]) -> None:
        pending = [path]
        while pending:
            current = pending.pop()
            for step in (current, *current.parents):
                if step.name == "..":
                    # On POSIX a path through dir/.. still requires dir to exist.
                    parent = step.parent.resolve(strict=True)
                elif step.is_symlink() or step.is_junction():
                    entry = self._entry_id(step)
                    if entry in required:
                        continue
                    required.add(entry)
                    parent = step.parent.resolve(strict=True)
                    # Follow one hop at a time. resolve() alone hides intermediate links.
                    pending.append(parent / step.readlink())
                else:
                    continue
                # These ancestors must survive, but their siblings and other
                # children are still eligible for cleanup.
                required.update(self._entry_id(p) for p in (parent, *parent.parents))

    def _overlaps(self, path: Path) -> bool:
        return any(path.is_relative_to(root) or root.is_relative_to(path) for root in self._roots)

    def can_remove(self, path: Path, *, entry_only: bool = False) -> bool:
        """Editing a file can affect its referent. Unlinking only affects its entry."""
        if not self._roots:
            return True
        if ".." not in path.parts and self._overlaps(path.absolute()):
            return False
        try:
            if self._required and self._entry_id(path) in self._required:
                return False
            parent = path.parent.resolve(strict=True)
            if any(parent.is_relative_to(root) for root in self._roots):
                return False
            target = parent / path.name if entry_only else path.resolve(strict=True)
            return not self._overlaps(target)
        except (OSError, RuntimeError, ValueError):
            self.manual_cleanup.append(f"{path} — could not verify location")
            return False

    def add(self, path: Path, *, rule: bool = False) -> None:
        """Resolve traversal links, but never authorize recursion through the leaf."""
        try:
            entry = path.parent.resolve(strict=True) / path.name
            if rule:
                removal = _Removal(entry, "unlink_file")
            elif entry.is_symlink():
                removal = _Removal(entry, "unlink_symlink")
            elif entry.is_junction():
                removal = _Removal(entry, "rmdir")
            else:
                removal = _Removal(entry, "rmtree")
            self._candidates[path] = removal
        except (OSError, RuntimeError, ValueError):
            self.manual_cleanup.append(f"{path} — could not verify location")

    def select(self) -> dict[Path, _Removal]:
        """Select the same authorized entries for preview and confirmation."""
        # A retained registration can also prevent removal of the shared tree.
        if self._shared_root is not None and not self.can_remove(self._shared_root):
            self.retain_data()
        selected = self._select_entries()
        if (
            self._shared_root is not None
            and self._home_tree(selected) is not None
            and self._entry_id(self._shared_root) in self._shared_dependencies
        ):
            # There is no safe split if the data itself contains a required
            # hop. This does not apply to links to an unmanaged external tree.
            self.manual_cleanup.append(
                f"Shared data ({self._shared_root} contains its own access route)"
            )
            self.retain_data()
            return self._select_entries()
        return selected

    def _select_entries(self, *, exclude: Path | None = None) -> dict[Path, _Removal]:
        """Only a recursive removal covers entries below it."""
        entries: dict[Path, Path] = {}
        for path, removal in self._candidates.items():
            if exclude is not None and removal.entry.is_relative_to(exclude):
                continue
            if self.can_remove(path, entry_only=True):
                entries.setdefault(removal.entry, path)
        trees = {
            entry for entry, path in entries.items() if self._candidates[path].operation == "rmtree"
        }
        return {
            path: self._candidates[path]
            for entry, path in entries.items()
            if not trees.intersection(entry.parents)
        }

    def _home_tree(self, selected: dict[Path, _Removal]) -> Path | None:
        """Identify the selected recursive operation that owns the data removal."""
        for path, removal in selected.items():
            if removal.operation != "rmtree":
                continue
            if path in self.data_routes:
                return path
            # A managed parent may already cover the shared directory. Its
            # resolved location identifies coverage, never a new deletion target.
            if self._shared_root is not None and self._shared_root.is_relative_to(removal.entry):
                return path
        return None

    def remove_home(self, selected: dict[Path, _Removal]) -> bool:
        """Consume the data operation once and leave only safe work for the caller."""
        owner = self._home_tree(selected)
        if owner is None:
            return True

        cover = selected[owner].entry
        target = cover
        # Only split an authorized tree when removing it could cut off a
        # surviving data directory. An external link grants no such authority.
        if (
            self._shared_root is not None
            and cover in self._shared_root.parents
            and self._entry_id(cover) in self._shared_dependencies
        ):
            target = self._shared_root
        else:
            del selected[owner]

        # A failed rmtree may already have removed entries. Decide the fallback
        # now, excluding the attempted subtree even if it contained other targets.
        self.retain_data()
        independent = self._select_entries(exclude=target)
        if _remove_data_dir(dry_run=False, data_dir=target):
            return True
        selected.clear()
        selected.update(independent)
        return False


# ── CLI Command ──────────────────────────────────────────────────


@app.callback(invoke_without_command=True)
def uninstall(
    keep_data: Annotated[
        bool,
        typer.Option(
            "--keep-data",
            help="Keep entire ~/.ouroboros/ directory (config, credentials, seeds, logs, DB).",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be removed without actually deleting.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Skip confirmation prompt.",
        ),
    ] = False,
) -> None:
    """Cleanly remove all Ouroboros configuration from your system.

    Reverses everything `ouroboros setup` did. Does NOT remove the
    Python package itself — run `pip uninstall ouroboros-ai` separately.

    [dim]Examples:[/dim]
    [dim]    ouroboros uninstall              # interactive[/dim]
    [dim]    ouroboros uninstall -y           # no prompts[/dim]
    [dim]    ouroboros uninstall --dry-run    # preview only[/dim]
    [dim]    ouroboros uninstall --keep-data  # preserve ~/.ouroboros/[/dim]
    """
    console.print("\n[bold red]Ouroboros Uninstall[/bold red]\n")

    targets: list[str] = []
    data_dir = Path.home() / ".ouroboros"
    cwd = Path.cwd()
    ooo_dir = cwd / ".ouroboros"
    plan = _RemovalPlan(data_dir, ooo_dir, keep_data=keep_data)
    manual_cleanup = plan.manual_cleanup

    # OPENCODE_CONFIG and OPENCODE_CONFIG_DIR need not share an ancestor.
    config_dir = opencode_config_dir()
    bridge_dir = config_dir / "plugins" / "ouroboros-bridge"
    opencode_config = _find_opencode_config()
    edit_config = opencode_config is not None and plan.can_remove(opencode_config)
    remove_bridge_dir = bridge_dir.exists() and plan.can_remove(bridge_dir, entry_only=True)
    remove_opencode_mcp = False
    remove_bridge_entry = False
    registrations: list[Path] = []

    def retain_registrations() -> None:
        # V1 suffix matching also recognizes stale entries from other installs.
        # Only the registered routes and their live destinations need protection.
        for path in registrations:
            plan.protect(path)

    if opencode_config is not None:
        try:
            preview_data = json.loads(
                _strip_jsonc(opencode_config.read_text(encoding="utf-8")),
                object_pairs_hook=_opencode_unique_keys,
            )
            if not isinstance(preview_data, dict):
                raise ValueError("expected config object")
            v1 = preview_data.get("plugin", [])
            v2 = preview_data.get("plugins", [])
            mcp = preview_data.get("mcp", {})
            parent = opencode_config.parent
            matching = [e for e in v1 if is_bridge_plugin_entry(e)] if isinstance(v1, list) else []
            if isinstance(v2, list):
                matching.extend(e for e in v2 if is_v2_bridge_plugin_entry(e, config_dir, parent))
            # Two entries may resolve to the same plugin through different links.
            registrations = [
                path
                for entry in matching
                if (path := bridge_plugin_path(entry, parent)) is not None
            ]
            if edit_config and (
                remove_bridge_dir or matching or (isinstance(mcp, dict) and "ouroboros" in mcp)
            ):
                loaded = _load_opencode_uninstall_config(opencode_config)
                if loaded is None:
                    edit_config = remove_bridge_dir = False
                    manual_cleanup.append(
                        f"OpenCode config ({opencode_config}) and bridge directory"
                    )
                else:
                    remove_bridge_entry = bool(matching)
                    loaded_mcp = loaded[1].get("mcp", {})
                    if isinstance(loaded_mcp, dict) and "ouroboros" in loaded_mcp:
                        remove_opencode_mcp = True
                        targets.append(f"OpenCode MCP config ({opencode_config})")
        except (OSError, UnicodeDecodeError, ValueError):
            if edit_config or remove_bridge_dir:
                manual_cleanup.append(
                    f"OpenCode config ({opencode_config} — may be malformed or unreadable) "
                    "and bridge directory"
                )
            edit_config = remove_bridge_dir = False
        if not edit_config:
            plan.protect(opencode_config)
            retain_registrations()
            if not remove_bridge_dir:
                # An unreadable config may still depend on the configured bridge.
                plan.protect(bridge_dir)

    mcp_path = Path.home() / ".claude" / "mcp.json"
    remove_claude_mcp = mcp_path.exists() and plan.can_remove(mcp_path)
    if remove_claude_mcp:
        try:
            mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
            if "ouroboros" in mcp_data.get("mcpServers", {}):
                targets.append("MCP server registration (~/.claude/mcp.json)")
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            targets.append("MCP server registration (~/.claude/mcp.json — may be malformed)")

    codex_config = resolve_codex_home() / "config.toml"
    remove_codex_mcp = False
    try:
        remove_codex_mcp = codex_config.exists() and plan.can_remove(codex_config)
        if remove_codex_mcp:
            raw_codex_config = codex_config.read_text(encoding="utf-8")
            try:
                parsed_codex_config = tomllib.loads(raw_codex_config)
            except tomllib.TOMLDecodeError:
                targets.append("Codex MCP config (~/.codex/config.toml — may be malformed)")
            else:
                from ouroboros.cli.commands.setup import (
                    _codex_mcp_entry_from_toml,
                    _has_managed_codex_mcp_comment,
                    _is_setup_managed_codex_mcp_entry,
                )

                entry = _codex_mcp_entry_from_toml(parsed_codex_config)
                if isinstance(entry, dict) and _is_setup_managed_codex_mcp_entry(
                    entry,
                    has_managed_comment=_has_managed_codex_mcp_comment(raw_codex_config),
                ):
                    targets.append("Codex MCP config (~/.codex/config.toml)")
    except (OSError, UnicodeDecodeError):
        targets.append("Codex MCP config (~/.codex/config.toml — may be unreadable)")

    rules, skills = _codex_artifact_paths()
    claude_md = cwd / "CLAUDE.md"
    remove_claude_md = False
    try:
        remove_claude_md = claude_md.exists() and plan.can_remove(claude_md)
        if remove_claude_md and "<!-- ooo:START -->" in claude_md.read_text(encoding="utf-8"):
            targets.append(f"CLAUDE.md integration block ({claude_md})")
    except UnicodeDecodeError:
        print_warning(f"Could not read {claude_md} — skipping.")
    except OSError:
        pass

    for path in rules:
        plan.add(path, rule=True)
    for path in skills:
        plan.add(path)
    if remove_bridge_dir:
        plan.add(bridge_dir)
    selected = plan.select()

    if any(path in selected and not selected[path].is_directory_link for path in rules + skills):
        targets.append("Codex rules and skills (~/.codex/)")
    for skill in skills:
        if skill in selected and selected[skill].is_directory_link:
            targets.append(selected[skill].describe("Codex skill", str(skill)))
    if ooo_dir in selected and ooo_dir != data_dir:
        label = "Shared data" if ooo_dir in plan.data_routes else "Project config"
        targets.append(selected[ooo_dir].describe(label, str(ooo_dir)))

    if bridge_dir in selected:
        targets.append(selected[bridge_dir].describe("OpenCode bridge plugin", str(bridge_dir)))
    elif remove_bridge_entry:
        targets.append(f"OpenCode bridge plugin entry in {opencode_config}")

    if data_dir in selected and not keep_data:
        targets.append(selected[data_dir].describe("Data directory", "~/.ouroboros"))

    if not targets and not manual_cleanup:
        if keep_data and data_dir.exists():
            console.print(
                "[green]Nothing to remove — keeping ~/.ouroboros/ (--keep-data).[/green]\n"
            )
        else:
            console.print("[green]Nothing to remove — Ouroboros is not installed.[/green]\n")
        raise typer.Exit()

    if targets:
        console.print("[bold]Will remove:[/bold]")
        for t in targets:
            console.print(f"  [red]-[/red] {t}")
        console.print()
    if manual_cleanup:
        console.print("[bold yellow]Manual cleanup required; will be preserved:[/bold yellow]")
        for item in manual_cleanup:
            console.print(f"  [yellow]-[/yellow] {item}")
        console.print()

    console.print("[bold]Will NOT remove:[/bold]")
    console.print("  [dim]- Python package (run: pip uninstall ouroboros-ai)[/dim]")
    console.print("  [dim]- Claude Code plugin (run: claude plugin uninstall ouroboros)[/dim]")
    console.print("  [dim]- Your project source code or git history[/dim]")
    if keep_data:
        console.print("  [dim]- ~/.ouroboros/ (--keep-data)[/dim]")
    console.print()

    if dry_run:
        console.print("[yellow]Dry run — no changes made.[/yellow]\n")
        raise typer.Exit()

    if not yes:
        confirm = typer.confirm("Proceed with uninstall?", default=False)
        if not confirm:
            print_info("Cancelled.")
            raise typer.Exit()

    # Execute removal — track failures only for items we expected to remove.
    # Each helper returns True on success, False on skip/failure.
    console.print()
    failed: list[str] = list(manual_cleanup)

    if remove_claude_mcp and not _remove_claude_mcp(dry_run=False, keep_data=keep_data):
        # Only record as failed if we expected to clean it (was in targets)
        if any("mcp.json" in t for t in targets):
            failed.append("~/.claude/mcp.json")

    if remove_codex_mcp and not _remove_codex_mcp(dry_run=False):
        if any("codex/config.toml" in t for t in targets):
            failed.append("~/.codex/config.toml")

    if remove_opencode_mcp and not _remove_opencode_mcp(dry_run=False, config_path=opencode_config):
        failed.append("OpenCode MCP config")

    # Edit the registration before deleting any directory that might contain
    # the plugin. Retaining an ancestor can uncover independent children.
    if remove_bridge_entry:
        registration = _BridgeTargets(config_dir, opencode_config, None)
        if not _remove_opencode_bridge_plugin(dry_run=False, targets=registration):
            failed.append("OpenCode bridge plugin entry")
            retain_registrations()
            if opencode_config is not None:
                plan.protect(opencode_config)
            selected = plan.select()

    if remove_claude_md and not _remove_claude_md_block(cwd, dry_run=False, keep_data=keep_data):
        if any("CLAUDE.md" in t for t in targets):
            failed.append("CLAUDE.md block")

    if not plan.remove_home(selected):
        failed.append("~/.ouroboros/")

    # Leave links in place until the real directories have been processed.
    paths = {path: item.entry for path, item in selected.items() if not item.is_directory_link}
    if bridge_dir in paths:
        directory = _BridgeTargets(config_dir, None, paths[bridge_dir])
        if not _remove_opencode_bridge_plugin(dry_run=False, targets=directory):
            failed.append("OpenCode bridge plugin")

    rules = [paths[path] for path in rules if path in paths]
    skills = [paths[path] for path in skills if path in paths]
    if (rules or skills) and not _remove_codex_artifacts(dry_run=False, paths=(rules, skills)):
        failed.append("~/.codex/ rules/skills")

    if ooo_dir not in plan.data_routes and ooo_dir in paths:
        if not _remove_project_dir(paths[ooo_dir].parent, dry_run=False):
            failed.append(f"{ooo_dir}/")

    for path, item in selected.items():
        if not item.is_directory_link:
            continue
        try:
            if item.operation == "rmdir":
                item.entry.rmdir()
            else:
                item.entry.unlink()
            print_success(f"Removed directory link {path}")
        except OSError:
            failed.append(f"Directory link ({path})")

    # Final summary
    console.print()
    if failed:
        console.print("[bold yellow]Ouroboros partially removed.[/bold yellow]")
        console.print("[yellow]Could not clean:[/yellow]")
        for s in failed:
            console.print(f"  [yellow]![/yellow] {s}")
        console.print()
    else:
        console.print("[bold green]Ouroboros has been removed.[/bold green]")
    console.print()
    console.print("[dim]To finish cleanup:[/dim]")
    console.print(
        "  uv tool uninstall ouroboros-ai     [dim]# or: pip uninstall ouroboros-ai[/dim]"
    )
    console.print("  claude plugin uninstall ouroboros   [dim]# if using Claude Code plugin[/dim]")
    console.print()
    if failed:
        raise typer.Exit(1)
