"""Self-contained tar bundle export/import with no network or daemon use."""

from __future__ import annotations

from pathlib import Path
import tarfile
import tempfile

from ouroboros.cloud.state import CloudStateStore


def export_bundle(workspace: str | Path, destination: str | Path) -> Path:
    """Export portable state and a dependency-free bootstrap helper.

    The bundle intentionally contains no project files, credentials, sockets,
    or absolute paths. It is safe to hand to a later cloud turn or copy to a
    different workspace.
    """
    store = CloudStateStore(workspace)
    store.initialize()
    destination_path = Path(destination).expanduser().resolve()
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(destination_path, "w:gz") as archive:
        archive.add(store.path, arcname=".ouroboros-cloud/state.json")
        bootstrap = """#!/bin/sh
# Portable Ouroboros cloud bundle; no daemon, network, or auth required.
set -eu
workspace=${1:-.}
state="$workspace/.ouroboros-cloud/state.json"
if [ ! -f "$state" ]; then
  echo "missing cloud state: $state" >&2
  exit 1
fi
echo "Ouroboros cloud state: $state"
exec ${OUROBOROS_CLOUD_CLI:-ouroboros} cloud verify --workspace "$workspace"
"""
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as stream:
            stream.write(bootstrap)
            marker = Path(stream.name)
        try:
            marker.chmod(0o755)
            archive.add(marker, arcname="bootstrap.sh")
        finally:
            marker.unlink(missing_ok=True)
    return destination_path


def import_bundle(bundle: str | Path, workspace: str | Path) -> Path:
    """Safely restore a bundle into a workspace-local state directory."""
    destination = Path(workspace).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / ".ouroboros-cloud"
    if target.is_symlink():
        raise ValueError("cloud import directory must not be a symlink")
    target.mkdir(exist_ok=True)
    with tarfile.open(Path(bundle).expanduser().resolve(), "r:gz") as archive:
        members = archive.getmembers()
        allowed = {".ouroboros-cloud/state.json", "bootstrap.sh"}
        if len({member.name for member in members}) != len(members) or any(
            member.name not in allowed
            or not member.isfile()
            or member.issym()
            or member.islnk()
            or member.size > 2 * 1024 * 1024
            for member in members
        ):
            raise ValueError("bundle contains an unsupported or unsafe member")
        for member in members:
            target_path = destination / member.name
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.is_symlink() or (target_path.exists() and not target_path.is_file()):
                raise ValueError("bundle target must be a regular file")
            with archive.extractfile(member) as source, target_path.open("wb") as sink:
                if source is None:
                    raise ValueError("bundle member has no content")
                sink.write(source.read())
    # Validate the restored state before returning success. This keeps a
    # hand-edited bundle from becoming a later-turn crash.
    CloudStateStore(destination).load()
    return target / "state.json"
