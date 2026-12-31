"""Deterministic tar bundles for portable cloud state and Git patches."""

from __future__ import annotations

import base64
import binascii
from hashlib import sha256
import io
import json
import os
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import tarfile
import tempfile

from ouroboros.cloud.limits import MAX_STATE_BYTES
from ouroboros.cloud.state import CloudState, CloudStateStore, _reject_nonstandard_json
from ouroboros.runtime.child_env import build_child_env

_MAX_MEMBER_SIZE = 2 * 1024 * 1024
_STATE_NAME = ".ouroboros-cloud/state.json"
_PATCH_NAME = ".ouroboros-cloud/execution.patch"
_MANIFEST_NAME = ".ouroboros-cloud/manifest.json"
_IMPORT_JOURNAL_NAME = ".ouroboros-cloud/import-recovery.json"
_BOOTSTRAP_NAME = "bootstrap.sh"
_MAX_MEMBER_COUNT = 4


def export_bundle(workspace: str | Path, destination: str | Path) -> Path:
    """Export a reproducible state bundle, including a Git execution patch.

    The patch is relative to the revision recorded when the cloud run was
    initialized. It excludes the portable state directory itself. Every
    payload is listed in a manifest so imports can reject corruption before
    writing anything to the destination.
    """
    store = CloudStateStore(workspace)
    with store.lock():
        state = store.initialize()
        state_payload = _json_bytes(state.to_dict())
        patch_payload = _git_patch(store.workspace, state)
        files = {_STATE_NAME: state_payload}
        if patch_payload:
            files[_PATCH_NAME] = patch_payload
        files[_BOOTSTRAP_NAME] = _bootstrap_payload()
        if any(len(payload) > _MAX_MEMBER_SIZE for payload in files.values()):
            raise ValueError(f"cloud bundle member exceeds {_MAX_MEMBER_SIZE} bytes")
        files[_MANIFEST_NAME] = _json_bytes(_manifest(files, state))

        destination_path = Path(destination).expanduser().resolve()
        if destination_path == store.root or store.root in destination_path.parents:
            raise ValueError("cloud bundle destination must be outside the state directory")
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        _write_deterministic_tar(destination_path, files)
        return destination_path


def import_bundle(bundle: str | Path, workspace: str | Path) -> Path:
    """Validate and restore a bundle, applying its patch only on its base.

    Validation is performed entirely in memory first. A malformed state or
    checksum therefore cannot replace a previously good checkpoint. A patch
    is applied only when the destination repository's ``HEAD`` exactly equals
    the cloud run's recorded base revision; this prevents silently applying a
    cloud result to a local ``main`` that moved meanwhile.
    """
    destination = Path(workspace).expanduser().resolve()
    destination_existed = destination.exists()
    target = destination / ".ouroboros-cloud"
    target_existed = target.exists()
    if target.is_symlink():
        raise ValueError("cloud import directory must not be a symlink")
    # Decode and authenticate the archive before creating the destination's
    # state directory. An invalid transfer must leave a new workspace absent,
    # just as it leaves an existing checkpoint untouched.
    files = _read_and_validate_bundle(Path(bundle).expanduser().resolve())
    manifest = _decode_manifest(files.get(_MANIFEST_NAME))
    _verify_manifest(manifest, files)
    state = _decode_state(files[_STATE_NAME])
    if files[_BOOTSTRAP_NAME] != _bootstrap_payload():
        raise ValueError("cloud bundle bootstrap payload is not trusted")
    patch = files.get(_PATCH_NAME)
    state.execution_approved = False
    files[_STATE_NAME] = _json_bytes(state.to_dict())
    # Revoking approval can grow the encoded checkpoint by one byte.
    if len(files[_STATE_NAME]) > MAX_STATE_BYTES:
        raise ValueError(f"cloud state exceeds the {MAX_STATE_BYTES}-byte resource ceiling")

    if destination.exists() and not destination.is_dir():
        raise ValueError("cloud import workspace must be a directory")
    if patch and not destination.exists():
        _check_patch_base(destination, state)
    store = CloudStateStore(destination)
    try:
        with store.lock():
            # Recheck after acquiring the workspace lock in case another process
            # created or replaced the target between archive validation and lock.
            if target.is_symlink():
                raise ValueError("cloud import directory must not be a symlink")
            _recover_import_journal(destination, target)
            patch_already_applied = False
            if patch:
                _check_patch_base(destination, state)
                try:
                    _check_patch(destination, patch)
                except ValueError as forward_error:
                    if _check_patch_applied(destination, patch):
                        patch_already_applied = True
                    else:
                        raise forward_error

            _validate_import_targets(destination)
            targets = {
                target / "state.json": files[_STATE_NAME],
                destination / "bootstrap.sh": files[_BOOTSTRAP_NAME],
            }
            previous = {path: _existing_file(path) for path in targets}
            patch_applied = False
            journal_path = destination / _IMPORT_JOURNAL_NAME
            try:
                if patch and not patch_already_applied:
                    _write_import_journal(destination, target, patch)
                    _apply_patch(destination, patch)
                    patch_applied = True
                target.mkdir(parents=True, exist_ok=True)
                for path, payload in targets.items():
                    _write_regular_file(path, payload)
                # Final validation is part of the import transaction.
                store.load()
            except BaseException as exc:
                if journal_path.is_file() or journal_path.is_symlink():
                    try:
                        _recover_import_journal(destination, target)
                    except BaseException as rollback_error:
                        exc.add_note(f"cloud import journal recovery failed: {rollback_error}")
                elif patch and patch_applied:
                    # Reverse only our own write. A successful reverse check on
                    # entry means the patch was already present before import.
                    try:
                        _reverse_patch(destination, patch)
                    except BaseException as rollback_error:
                        exc.add_note(f"cloud patch rollback failed: {rollback_error}")
                try:
                    for path, payload in previous.items():
                        _restore_file(path, payload)
                except BaseException as restore_error:
                    exc.add_note(f"cloud import target rollback failed: {restore_error}")
                raise
            if journal_path.exists():
                journal_path.unlink()
                _fsync_directory(journal_path.parent)
            return target / "state.json"
    except BaseException:
        _remove_import_scaffold(
            destination,
            target,
            destination_existed=destination_existed,
            target_existed=target_existed,
        )
        raise


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _bootstrap_payload() -> bytes:
    return b"""#!/bin/sh
# Portable Ouroboros cloud bundle; no daemon, network, or auth required.
set -eu
workspace=${1:-.}
state="$workspace/.ouroboros-cloud/state.json"
if [ ! -f "$state" ]; then
  echo "missing cloud state: $state" >&2
  exit 1
fi
echo "Ouroboros cloud state: $state"
cli=${OUROBOROS_CLOUD_CLI:-ouroboros}
exec "$cli" cloud verify --workspace "$workspace"
"""


def _git_patch(workspace: Path, state: CloudState) -> bytes:
    base = state.git_base_revision
    if not base:
        return b""
    try:
        result = subprocess.run(
            [
                "git",
                "diff",
                "--binary",
                "--no-ext-diff",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--end-of-options",
                base,
                "--",
                ".",
                ":(exclude).ouroboros-cloud/**",
            ],
            cwd=workspace,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot capture cloud execution patch: {exc}") from exc
    if result.returncode != 0:
        raise ValueError("cannot capture cloud execution patch")
    untracked = _untracked_patch(workspace, state.git_untracked_paths)
    return result.stdout + untracked


def _untracked_patch(workspace: Path, baseline_paths: list[str]) -> bytes:
    """Encode safe, non-ignored files created by the cloud run as Git patches."""
    try:
        listed = subprocess.run(
            [
                "git",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                ".",
                ":(exclude).ouroboros-cloud",
                ":(exclude).ouroboros-cloud/**",
            ],
            cwd=workspace,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot enumerate cloud execution files: {exc}") from exc
    if listed.returncode != 0:
        raise ValueError("cannot enumerate cloud execution files")

    patches: list[bytes] = []
    baseline = set(baseline_paths)
    paths = sorted(
        (os.fsdecode(raw) for raw in listed.stdout.split(b"\0") if raw),
        key=lambda path: os.fsencode(path),
    )
    for relative in paths:
        if relative in baseline:
            continue
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ValueError("cannot capture an unsafe untracked cloud path")
        if relative_path.parts[:1] == (".ouroboros-cloud",):
            continue
        candidate = workspace / relative_path
        try:
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError("cannot capture an untracked symlink or non-file")
            if not candidate.resolve().is_relative_to(workspace):
                raise ValueError("cannot capture an untracked path outside the workspace")
            result = subprocess.run(
                [
                    "git",
                    "diff",
                    "--no-index",
                    "--binary",
                    "--no-ext-diff",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    "--",
                    "/dev/null",
                    relative,
                ],
                cwd=workspace,
                capture_output=True,
                env=build_child_env(
                    base_env=os.environ,
                    max_depth=1_000_000,
                    depth_error_factory=RuntimeError,
                    post_build=_force_noninteractive_git,
                ),
                check=False,
            )
        except OSError as exc:
            raise ValueError(f"cannot capture cloud execution file: {relative}") from exc
        if result.returncode not in {0, 1}:
            raise ValueError(f"cannot capture cloud execution file: {relative}")
        if result.stdout:
            patches.append(result.stdout)
    return b"".join(patches)


def _manifest(files: dict[str, bytes], state: CloudState) -> dict[str, object]:
    return {
        "format": 2,
        "files": {
            name: {"sha256": _checksum(payload), "size": len(payload)}
            for name, payload in sorted(files.items())
        },
        "git": {
            "base_revision": state.git_base_revision,
            "branch": state.git_branch,
            "patch": _PATCH_NAME if _PATCH_NAME in files else None,
        },
    }


def _checksum(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def _write_deterministic_tar(destination: Path, files: dict[str, bytes]) -> None:
    fd, temporary = tempfile.mkstemp(
        prefix=f"{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "wb") as raw:
            # Fix gzip's timestamp as well as tar's metadata. This makes two
            # exports of the same workspace byte-for-byte identical.
            import gzip

            with gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w") as archive:
                    for name in sorted(files):
                        info = tarfile.TarInfo(name)
                        info.size = len(files[name])
                        info.mode = 0o755 if name == _BOOTSTRAP_NAME else 0o644
                        info.mtime = 0
                        archive.addfile(info, io.BytesIO(files[name]))
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_and_validate_bundle(bundle: Path) -> dict[str, bytes]:
    allowed = {_STATE_NAME, _PATCH_NAME, _MANIFEST_NAME, _BOOTSTRAP_NAME}
    try:
        with tarfile.open(bundle, "r:gz") as archive:
            files: dict[str, bytes] = {}
            for member_count, member in enumerate(archive, start=1):
                if member_count > _MAX_MEMBER_COUNT:
                    raise ValueError("bundle contains too many members")
                if member.name in files:
                    raise ValueError("bundle contains duplicate members")
                if (
                    member.name not in allowed
                    or not member.isfile()
                    or member.issym()
                    or member.islnk()
                    or member.size > _MAX_MEMBER_SIZE
                ):
                    raise ValueError("bundle contains an unsupported or unsafe member")
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError("bundle member has no content")
                payload = source.read()
                if len(payload) > _MAX_MEMBER_SIZE:
                    raise ValueError(f"bundle member exceeds {_MAX_MEMBER_SIZE} bytes")
                files[member.name] = payload
    except (tarfile.TarError, OSError) as exc:
        raise ValueError(f"cannot read cloud bundle: {exc}") from exc
    required = {_STATE_NAME, _BOOTSTRAP_NAME}
    if not required <= files.keys():
        raise ValueError("bundle is missing required members")
    return files


def _decode_state(payload: bytes) -> CloudState:
    try:
        value = json.loads(payload.decode("utf-8"), parse_constant=_reject_nonstandard_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("cloud checkpoint is corrupted") from exc
    if not isinstance(value, dict):
        raise ValueError("cloud checkpoint is corrupted")
    try:
        return CloudState.from_dict(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("cloud checkpoint is corrupted") from exc


def _decode_manifest(payload: bytes | None) -> dict[str, object]:
    if payload is None:
        # Bundles from the first prototype had no manifest. They remain
        # importable, but cannot carry a patch and receive no checksum claim.
        return {}
    try:
        value = json.loads(payload.decode("utf-8"), parse_constant=_reject_nonstandard_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("cloud bundle manifest is corrupted") from exc
    if not isinstance(value, dict) or value.get("format") != 2:
        raise ValueError("unsupported cloud bundle manifest")
    return value


def _verify_manifest(manifest: dict[str, object], files: dict[str, bytes]) -> None:
    if not manifest:
        if _PATCH_NAME in files:
            raise ValueError("cloud patch requires a checksum manifest")
        return
    entries = manifest.get("files")
    if not isinstance(entries, dict):
        raise ValueError("cloud bundle manifest is corrupted")
    expected = set(entries)
    actual = set(files) - {_MANIFEST_NAME}
    if expected != actual:
        raise ValueError("cloud bundle manifest does not match its members")
    for name, entry in entries.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise ValueError("cloud bundle manifest is corrupted")
        checksum = entry.get("sha256")
        size = entry.get("size")
        if checksum != _checksum(files[name]) or size != len(files[name]):
            raise ValueError(f"cloud bundle checksum mismatch: {name}")


def _git_head(workspace: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=workspace,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            text=True,
            check=False,
        )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _check_patch_base(workspace: Path, state: CloudState) -> None:
    current = _git_head(workspace)
    if current != state.git_base_revision:
        raise ValueError(
            "cloud patch conflict: local HEAD moved since the cloud run "
            f"(expected {state.git_base_revision}, found {current or 'none'})"
        )


def _check_patch(workspace: Path, patch: bytes) -> None:
    _check_patch_direction(workspace, patch, reverse=False)


def _check_patch_applied(workspace: Path, patch: bytes) -> bool:
    """Return whether a previously interrupted import already applied patch."""
    try:
        _check_patch_direction(workspace, patch, reverse=True)
    except ValueError:
        return False
    return True


def _check_patch_direction(workspace: Path, patch: bytes, *, reverse: bool) -> None:
    _validate_patch_payload(patch)
    command = ["git", "apply", "--check", "--whitespace=nowarn"]
    if reverse:
        command.append("--reverse")
    command.append("-")
    try:
        result = subprocess.run(
            command,
            cwd=workspace,
            input=patch,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot validate cloud execution patch: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"cloud patch conflict: {detail or 'git apply --check failed'}")


def _validate_patch_payload(patch: bytes) -> None:
    """Reject patch operations that can escape the workspace trust boundary."""
    for line in _patch_header_lines(patch):
        if line.startswith((b"old mode ", b"new mode ", b"new file mode ")):
            if line.rstrip().endswith(b"120000"):
                raise ValueError("cloud patch cannot create or modify symbolic links")
            continue
        for path in _patch_header_paths(line):
            windows_path = PureWindowsPath(path)
            if (
                Path(path).is_absolute()
                or Path(path).drive
                or windows_path.drive
                or windows_path.root
                or ".." in Path(path).parts
                or ".." in windows_path.parts
                or any(":" in part for part in windows_path.parts)
                or any(
                    PureWindowsPath(part).is_reserved()
                    and not (os.name == "posix" and part.casefold() == "nul")
                    for part in windows_path.parts
                )
            ):
                raise ValueError("cloud patch contains an unsafe path")
            if windows_path.parts and windows_path.parts[0].casefold() == ".ouroboros-cloud":
                raise ValueError(
                    "cloud patch contains an unsafe path in the internal state directory"
                )


def _patch_paths(patch: bytes) -> list[str]:
    """Return every workspace path that a validated patch may touch."""
    _validate_patch_payload(patch)
    paths: list[str] = []
    fallback: tuple[str, ...] = ()
    for line in _patch_header_lines(patch):
        if line.startswith(b"diff --git "):
            paths.extend(fallback)
            fallback = _patch_header_paths(line)
        elif names := _patch_header_paths(line):
            # Single-path headers are authoritative. A rename can have
            # multiple literal " b/" sequences in its two-path summary.
            fallback = ()
            paths.extend(names)
    paths.extend(fallback)  # Binary and mode-only changes lack ---/+++.
    return list(dict.fromkeys(paths))


def _patch_header_lines(patch: bytes) -> tuple[bytes, ...]:
    """Return patch header lines outside unified-diff hunks.

    A hunk's added line has one leading ``+``. Consequently, a legitimate
    source line beginning with ``++ `` is serialized as ``+++ `` and must not
    be mistaken for a file header. Git's ``diff --git`` marker starts each
    file section, so the hunk state can be reset without interpreting hunk
    body text as metadata.
    """
    header_prefixes = (
        b"diff --git ",
        b"--- ",
        b"+++ ",
        b"rename from ",
        b"rename to ",
        b"copy from ",
        b"copy to ",
        b"old mode ",
        b"new mode ",
        b"new file mode ",
    )
    in_hunk = False
    lines: list[bytes] = []
    for line in patch.splitlines():
        if line.startswith(b"diff --git "):
            in_hunk = False
        elif line.startswith(b"@@"):
            in_hunk = True
        if not in_hunk and line.startswith(header_prefixes):
            lines.append(line)
    return tuple(lines)


def _patch_header_paths(line: bytes) -> tuple[str, ...]:
    """Read Git path fields without splitting filenames on ordinary spaces."""
    if line.startswith(b"diff --git "):
        tokens = _diff_path_pair(line.removeprefix(b"diff --git "))
    elif line.startswith((b"--- ", b"+++ ")):
        # Git terminates an unquoted filename containing spaces with a tab.
        token = line[4:].partition(b"\t")[0]
        # Only the unprefixed Git sentinel denotes a missing file. On
        # POSIX, a/nul and b/NUL are real entries that need pre-images.
        if token == b"/dev/null":
            return ()
        tokens = (token,)
    else:
        for prefix in (b"rename from ", b"rename to ", b"copy from ", b"copy to "):
            if line.startswith(prefix):
                # Extended headers already use workspace-relative names.
                return (_decode_patch_path(line[len(prefix) :]),)
        return ()
    paths = tuple(_decode_patch_path(token) for token in tokens)
    return tuple(path[2:] if path.startswith(("a/", "b/")) else path for path in paths)


def _diff_path_pair(metadata: bytes) -> tuple[bytes, bytes]:
    """Parse canonical a/ and b/ names, including binary and mode-only diffs."""
    # The same unquoted name can itself contain ' b/'. Prefer the exact
    # repeated name rather than guessing which space separates the fields.
    middle = len(metadata) // 2
    if (
        metadata.startswith(b"a/")
        and metadata[middle : middle + 3] == b" b/"
        and metadata[2:middle] == metadata[middle + 3 :]
    ):
        return metadata[:middle], metadata[middle + 1 :]
    # A literal double quote in a Git path is C-escaped. Either path can
    # be quoted independently, e.g. when a rename changes a Unicode name.
    boundary = metadata.find(b' "b/')
    if boundary < 0:
        if metadata.startswith(b'"'):
            end = metadata.find(b'" b/')
            boundary = end + 1 if end >= 0 else -1
        else:
            boundary = metadata.find(b" b/")
    if boundary < 0:
        raise ValueError("cloud patch contains an unsafe path header")
    return metadata[:boundary], metadata[boundary + 1 :]


def _write_import_journal(workspace: Path, target: Path, patch: bytes) -> None:
    """Persist patch pre-images before a multi-file Git apply begins."""
    snapshots: list[dict[str, object]] = []
    created_directories: set[str] = set()
    for relative in _patch_paths(patch):
        relative_path = Path(relative)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or relative_path.parts[:1] == (".ouroboros-cloud",)
        ):
            raise ValueError("cloud patch contains an unsafe path")
        candidate = workspace / relative_path
        if candidate.is_symlink():
            raise ValueError("cloud patch target must not be a symbolic link")
        if not candidate.resolve(strict=False).is_relative_to(workspace):
            raise ValueError("cloud patch target escapes the workspace")
        if candidate.exists() and not candidate.is_file():
            raise ValueError("cloud patch target must be a regular file")
        if candidate.exists():
            snapshots.append(
                {
                    "path": relative,
                    "exists": True,
                    "mode": stat.S_IMODE(candidate.stat().st_mode),
                    "payload": base64.b64encode(candidate.read_bytes()).decode("ascii"),
                }
            )
        else:
            snapshots.append({"path": relative, "exists": False})
        parent = candidate.parent
        while parent != workspace and workspace in parent.parents:
            if not parent.exists():
                created_directories.add(str(parent.relative_to(workspace)))
            parent = parent.parent
    journal = {
        "format": 1,
        "paths": snapshots,
        "created_directories": sorted(
            created_directories, key=lambda value: (value.count(os.sep), value), reverse=True
        ),
    }
    _write_regular_file(
        target / Path(_IMPORT_JOURNAL_NAME).name,
        _json_bytes(journal),
        mode=0o600,
    )


def _recover_import_journal(workspace: Path, target: Path) -> None:
    """Restore a patch pre-image left by an importer that lost its process."""
    journal_path = target / Path(_IMPORT_JOURNAL_NAME).name
    if not journal_path.exists() and not journal_path.is_symlink():
        return
    if journal_path.is_symlink() or not journal_path.is_file():
        raise ValueError("cloud import recovery journal must be a regular file")
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("cloud import recovery journal is corrupted") from exc
    if not isinstance(journal, dict) or journal.get("format") != 1:
        raise ValueError("unsupported cloud import recovery journal")
    paths = journal.get("paths")
    directories = journal.get("created_directories", [])
    if not isinstance(paths, list) or not isinstance(directories, list):
        raise ValueError("cloud import recovery journal is corrupted")
    for record in paths:
        if not isinstance(record, dict):
            raise ValueError("cloud import recovery journal is corrupted")
        relative = record.get("path")
        if not isinstance(relative, str):
            raise ValueError("cloud import recovery journal is corrupted")
        path = _recovery_path(workspace, relative)
        if record.get("exists") is True:
            payload = record.get("payload")
            mode = record.get("mode")
            if not isinstance(payload, str) or not isinstance(mode, int):
                raise ValueError("cloud import recovery journal is corrupted")
            try:
                restored = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("cloud import recovery journal is corrupted") from exc
            _write_regular_file(path, restored, mode=mode)
        elif record.get("exists") is False:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.exists():
                raise ValueError("cloud import recovery target is not a regular file")
        else:
            raise ValueError("cloud import recovery journal is corrupted")
    for relative in directories:
        if not isinstance(relative, str):
            raise ValueError("cloud import recovery journal is corrupted")
        path = _recovery_path(workspace, relative)
        if path.is_symlink():
            raise ValueError("cloud import recovery directory must not be a symbolic link")
        try:
            path.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            continue
    journal_path.unlink()
    _fsync_directory(journal_path.parent)


def _recovery_path(workspace: Path, relative: str) -> Path:
    """Resolve a recovery path without following outside-workspace parents."""
    relative_path = Path(relative)
    if (
        relative_path.is_absolute()
        or ".." in relative_path.parts
        or relative_path.parts[:1] == (".ouroboros-cloud",)
    ):
        raise ValueError("cloud import recovery journal contains an unsafe path")
    path = workspace / relative_path
    try:
        inside_workspace = path.resolve(strict=False).is_relative_to(workspace)
    except (OSError, RuntimeError) as exc:
        raise ValueError("cloud import recovery journal contains an unsafe path") from exc
    if not inside_workspace:
        raise ValueError("cloud import recovery journal contains an unsafe path")
    return path


def _decode_patch_path(token: bytes) -> str:
    if not token.startswith(b'"'):
        return os.fsdecode(token)
    if len(token) < 2 or token[-1] != ord('"'):
        return os.fsdecode(token)
    decoded = bytearray()
    index = 1
    end = len(token) - 1
    escapes = {
        ord("a"): b"\a",
        ord("b"): b"\b",
        ord("f"): b"\f",
        ord("n"): b"\n",
        ord("r"): b"\r",
        ord("t"): b"\t",
        ord("v"): b"\v",
        ord("\\"): b"\\",
        ord('"'): b'"',
    }
    while index < end:
        char = token[index]
        index += 1
        if char != ord("\\"):
            decoded.append(char)
            continue
        if index >= end:
            return os.fsdecode(token)
        escaped = token[index]
        index += 1
        if escaped in escapes:
            decoded.extend(escapes[escaped])
            continue
        if ord("0") <= escaped <= ord("7"):
            octal = bytearray((escaped,))
            while len(octal) < 3 and index < end and ord("0") <= token[index] <= ord("7"):
                octal.append(token[index])
                index += 1
            decoded.append(int(octal, 8))
            continue
        return os.fsdecode(token)
    return os.fsdecode(bytes(decoded))


def _apply_patch(workspace: Path, patch: bytes) -> None:
    try:
        result = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=workspace,
            input=patch,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot apply cloud execution patch: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"cloud patch conflict: {detail or 'git apply failed'}")


def _reverse_patch(workspace: Path, patch: bytes) -> None:
    try:
        result = subprocess.run(
            ["git", "apply", "--reverse", "--whitespace=nowarn", "-"],
            cwd=workspace,
            input=patch,
            capture_output=True,
            env=build_child_env(
                base_env=os.environ,
                max_depth=1_000_000,
                depth_error_factory=RuntimeError,
                post_build=_force_noninteractive_git,
            ),
            check=False,
        )
    except OSError as exc:
        raise ValueError(f"cannot roll back cloud execution patch: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"cannot roll back cloud execution patch: {detail or 'git apply failed'}")


def _write_regular_file(path: Path, payload: bytes, *, mode: int | None = None) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("bundle target must be a regular file")
    if mode is None:
        mode = 0o755 if path.name == _BOOTSTRAP_NAME else 0o600
    fd, temporary = tempfile.mkstemp(prefix=".ooo-", suffix=".tmp", dir=path.parent)
    try:
        with open(fd, "wb", closefd=True) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode & 0o777)
        Path(temporary).replace(path)
        _fsync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _existing_file(path: Path) -> tuple[bytes, int] | None:
    if not path.exists():
        return None
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def _restore_file(path: Path, snapshot: tuple[bytes, int] | None) -> None:
    if snapshot is None:
        path.unlink(missing_ok=True)
    else:
        payload, mode = snapshot
        _write_regular_file(path, payload, mode=mode)


def _remove_import_scaffold(
    destination: Path,
    target: Path,
    *,
    destination_existed: bool,
    target_existed: bool,
) -> None:
    """Remove only directories created by a failed import when they are empty."""
    if target_existed:
        return
    try:
        (target / "state.json.lock").unlink(missing_ok=True)
        target.rmdir()
    except OSError:
        return
    if not destination_existed:
        try:
            destination.rmdir()
        except OSError:
            pass


def _validate_import_targets(destination: Path) -> None:
    """Reject unsafe targets before any state or patch mutation occurs."""
    target = destination / ".ouroboros-cloud"
    if target.exists() and (target.is_symlink() or not target.is_dir()):
        raise ValueError("bundle cloud state directory must be a regular directory")
    for path in (target / "state.json", destination / "bootstrap.sh"):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("bundle target must be a regular file")


def _force_noninteractive_git(child_env: dict[str, str]) -> None:
    child_env["GIT_TERMINAL_PROMPT"] = "0"


def _fsync_directory(directory: Path) -> None:
    if os.name != "posix":
        return
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


__all__ = ["export_bundle", "import_bundle"]
