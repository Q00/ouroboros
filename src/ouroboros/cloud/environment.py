"""Side-effect-light detection of the capabilities of a cloud host."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import tempfile


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _writable(path: Path) -> bool:
    # Detection must not create files in HOME/XDG.  Those locations are only
    # advisory; portable state is created separately under the workspace.
    try:
        if path.exists():
            return path.is_dir() and os.access(path, os.W_OK | os.X_OK)
        if path.parent == path:
            return False
        return _writable(path.parent)
    except OSError:
        return False


def _ephemeral(path: Path | None) -> bool:
    """Return whether a path is in the host's temporary scratch area."""
    if path is None:
        return True
    try:
        temporary = Path(tempfile.gettempdir()).resolve()
        resolved = path.resolve()
        return resolved == temporary or resolved.is_relative_to(temporary)
    except OSError:
        return True


@dataclass(frozen=True, slots=True)
class CloudEnvironment:
    """Observed runtime constraints, suitable for JSON diagnostics."""

    workspace: Path
    is_cloud: bool
    workspace_mount: bool
    home_restricted: bool
    xdg_restricted: bool
    home_ephemeral: bool
    xdg_ephemeral: bool
    git_noninteractive: bool
    daemon_limited: bool
    socket_limited: bool
    state_root: Path
    reasons: tuple[str, ...] = ()

    @property
    def zero_daemon(self) -> bool:
        return self.daemon_limited or self.socket_limited or self.is_cloud

    def to_dict(self) -> dict[str, object]:
        result = asdict(self)
        result["workspace"] = str(self.workspace)
        result["state_root"] = str(self.state_root)
        result["reasons"] = list(self.reasons)
        result["zero_daemon"] = self.zero_daemon
        return result


def detect_environment(
    workspace: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> CloudEnvironment:
    """Detect cloud and restricted-host facts without starting a daemon.

    ``workspace`` is preferred, then ``OUROBOROS_WORKSPACE``, and finally the
    current directory.  A cloud mount is detected from that selected path,
    while each project keeps its state in its own workspace directory.  All
    writes are limited to the eventual workspace state directory.
    """
    env = os.environ if environ is None else environ
    requested = workspace or env.get("OUROBOROS_WORKSPACE")
    if requested:
        root = Path(requested).expanduser()
    else:
        root = Path.cwd()
    root = root.resolve()
    home_value = env.get("HOME")
    home = Path(home_value).expanduser() if home_value else None
    xdg_values = (
        env.get("XDG_CONFIG_HOME"),
        env.get("XDG_DATA_HOME"),
    )
    xdg_paths = tuple(Path(value).expanduser() if value else None for value in xdg_values)
    xdg_defaults = (home / ".config" if home else None, home / ".local/share" if home else None)
    xdg_paths = tuple(
        path if path is not None else default
        for path, default in zip(xdg_paths, xdg_defaults, strict=True)
    )
    home_ephemeral = _ephemeral(home)
    xdg_ephemeral = any(_ephemeral(path) for path in xdg_paths)
    home_restricted = home is None or home_ephemeral or not _writable(home)
    xdg_restricted = any(path is None or not _writable(path) for path in xdg_paths) or xdg_ephemeral
    cloud = (
        _truthy(env.get("CODEX_CLOUD"))
        or _truthy(env.get("CHATGPT_WORK"))
        or _truthy(env.get("DOT_MANAGED_CLOUD"))
        or root == Path("/workspace")
        or root.is_relative_to(Path("/workspace"))
    )
    git_noninteractive = env.get("GIT_TERMINAL_PROMPT") == "0"
    runtime_dir = Path(env.get("XDG_RUNTIME_DIR", "/tmp")).expanduser()
    socket_limited = (
        _truthy(env.get("OUROBOROS_NO_SOCKETS"))
        or _truthy(env.get("OUROBOROS_SOCKET_LIMITED"))
        or runtime_dir is None
        or not _writable(runtime_dir)
    )
    daemon_limited = (
        cloud
        or _truthy(env.get("OUROBOROS_NO_DAEMON"))
        or _truthy(env.get("OUROBOROS_DAEMON_LIMITED"))
        or socket_limited
    )
    reasons: list[str] = []
    if cloud:
        reasons.append("cloud workspace or CODEX_CLOUD")
    if home_restricted:
        reasons.append("HOME unavailable or unwritable")
    if home_ephemeral:
        reasons.append("HOME is ephemeral")
    if xdg_restricted:
        reasons.append("XDG directory unavailable or unwritable")
    if xdg_ephemeral:
        reasons.append("XDG directory is ephemeral")
    if git_noninteractive:
        reasons.append("GIT_TERMINAL_PROMPT=0")
    if daemon_limited:
        reasons.append("background daemons disabled")
    if socket_limited:
        reasons.append("runtime sockets unavailable")
    return CloudEnvironment(
        workspace=root,
        is_cloud=cloud,
        workspace_mount=root == Path("/workspace") or root.is_relative_to(Path("/workspace")),
        home_restricted=home_restricted,
        xdg_restricted=xdg_restricted,
        home_ephemeral=home_ephemeral,
        xdg_ephemeral=xdg_ephemeral,
        git_noninteractive=git_noninteractive,
        daemon_limited=daemon_limited,
        socket_limited=socket_limited,
        state_root=root / ".ouroboros-cloud",
        reasons=tuple(reasons),
    )
