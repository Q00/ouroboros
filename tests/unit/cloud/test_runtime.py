from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import random
import stat
import subprocess
import sys
import tarfile
import tempfile
from time import monotonic

import pytest

from ouroboros.cloud.bootstrap import bootstrap_bundle
import ouroboros.cloud.bundle as bundle_module
from ouroboros.cloud.bundle import _bootstrap_payload, export_bundle, import_bundle
import ouroboros.cloud.driver as driver_module
from ouroboros.cloud.driver import (
    _MAX_VERIFICATION_RECEIPTS,
    CloudApprovalRequired,
    CloudDriver,
    CloudRecoveryRequired,
)
from ouroboros.cloud.environment import detect_environment
from ouroboros.cloud.limits import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    MAX_COMMAND_BYTES,
    MAX_EVIDENCE_NAME_BYTES,
    MAX_EVIDENCE_RECORDS,
    MAX_EVIDENCE_VALUE_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_PLAN_STEPS,
    MAX_STATE_BYTES,
)
from ouroboros.cloud.state import CloudState, CloudStateStore


def test_detects_cloud_mount_and_restricted_runtime(monkeypatch, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    environment = {
        "CODEX_CLOUD": "1",
        "HOME": str(tmp_path / "missing-home"),
        "XDG_CONFIG_HOME": str(tmp_path / "missing-xdg"),
        "GIT_TERMINAL_PROMPT": "0",
        "OUROBOROS_NO_SOCKETS": "1",
    }
    monkeypatch.chdir(workspace)
    facts = detect_environment(workspace, environment)
    assert facts.is_cloud
    assert facts.home_restricted
    assert facts.xdg_restricted
    assert facts.git_noninteractive
    assert facts.daemon_limited and facts.socket_limited
    assert facts.state_root == workspace / ".ouroboros-cloud"
    assert facts.zero_daemon


def test_workspace_mount_is_a_cloud_signal(tmp_path: Path) -> None:
    facts = detect_environment("/workspace", {"HOME": str(tmp_path / "home")})
    assert facts.is_cloud
    assert facts.workspace_mount
    assert facts.state_root == Path("/workspace/.ouroboros-cloud")


def test_detects_explicit_runtime_limits(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    facts = detect_environment(
        workspace,
        {
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "OUROBOROS_DAEMON_LIMITED": "yes",
            "OUROBOROS_SOCKET_LIMITED": "true",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )
    assert not facts.is_cloud
    assert facts.git_noninteractive
    assert facts.daemon_limited and facts.socket_limited
    assert facts.home_restricted and facts.xdg_restricted


def test_missing_home_and_xdg_are_restricted(tmp_path: Path) -> None:
    facts = detect_environment(tmp_path / "project", {"CODEX_CLOUD": "0"})
    assert facts.home_restricted and facts.xdg_restricted
    assert facts.home_ephemeral and facts.xdg_ephemeral
    assert facts.state_root == (tmp_path / "project").resolve() / ".ouroboros-cloud"


def test_restricted_xdg_data_home_is_detected_when_config_home_is_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    config = home / ".config"
    config.mkdir(parents=True)
    blocked_parent = tmp_path / "not-a-directory"
    blocked_parent.write_text("file", encoding="utf-8")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "host-tmp"))

    facts = detect_environment(
        tmp_path / "project",
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config),
            "XDG_DATA_HOME": str(blocked_parent / "data"),
            "XDG_RUNTIME_DIR": str(home / ".runtime"),
        },
    )

    assert facts.home_restricted is False
    assert facts.xdg_restricted


def test_local_host_with_portable_runtime_dir_is_not_marked_limited(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "portable-home"
    xdg = home / ".config"
    runtime = home / ".runtime"
    home.mkdir()
    xdg.mkdir()
    runtime.mkdir()
    host_tmp = tmp_path / "host-tmp"
    host_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(host_tmp))
    facts = detect_environment(
        tmp_path / "project",
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "XDG_RUNTIME_DIR": str(runtime),
        },
    )
    assert not facts.home_restricted
    assert not facts.xdg_restricted
    assert not facts.daemon_limited
    assert not facts.socket_limited


def test_state_persists_without_home_or_xdg(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "unwritable-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "unwritable-xdg"))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    driver = CloudDriver(workspace)
    driver.init("build a tool")
    driver.plan(["printf cloud > result.txt"])
    result = driver.next()
    assert result is not None and result.returncode == 0
    assert (workspace / "result.txt").read_text() == "cloud"
    restored = CloudStateStore(workspace).load()
    assert restored.seed == "build a tool"
    assert restored.next_step == 1
    assert restored.checkpoints[0]["returncode"] == 0


def test_git_prompt_cannot_be_reenabled_by_step_environment(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(['test "$GIT_TERMINAL_PROMPT" = 0'])
    result = driver.next(env={"GIT_TERMINAL_PROMPT": "1"})
    assert result is not None and result.returncode == 0


def test_host_turn_does_not_inherit_controller_secrets_or_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLOUD_RUNTIME_TEST_SECRET", "must-not-leak")
    driver = CloudDriver(tmp_path)
    driver.plan(
        [
            'test -z "${CLOUD_RUNTIME_TEST_SECRET-}"',
            f'test "$HOME" = "{tmp_path / ".ouroboros-cloud" / "home"}"',
        ]
    )

    first = driver.next(env={"CLOUD_RUNTIME_TEST_SECRET": "explicit-secret"})
    second = driver.next()

    assert first is not None and first.returncode == 0
    assert second is not None and second.returncode == 0


def test_bundle_roundtrip_is_self_contained(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    CloudDriver(source).plan(["true"])
    bundle = export_bundle(source, tmp_path / "run.tar.gz")
    assert bundle.exists()
    imported = import_bundle(bundle, destination)
    assert imported == destination / ".ouroboros-cloud" / "state.json"
    assert json.loads(imported.read_text())["plan"] == ["true"]
    assert json.loads(imported.read_text())["execution_approved"] is False
    CloudDriver(destination).init()
    with pytest.raises(CloudApprovalRequired):
        CloudDriver(destination).next()
    CloudDriver(destination).approve()
    assert CloudDriver(destination).next() is not None
    assert not list(destination.glob("**/*.sock"))
    bootstrapped = bootstrap_bundle(bundle, destination / "bootstrapped")
    assert json.loads(bootstrapped.read_text())["plan"] == ["true"]


def test_bundle_import_preserves_bootstrap_executable_mode(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    CloudDriver(source).init("safe")
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    import_bundle(bundle, destination)

    assert stat.S_IMODE((destination / "bootstrap.sh").stat().st_mode) == 0o755


def test_bundle_import_rejects_path_traversal(tmp_path: Path) -> None:
    bundle = tmp_path / "unsafe.tar.gz"
    with tarfile.open(bundle, "w:gz") as archive:
        info = tarfile.TarInfo("../outside.txt")
        payload = b"unsafe"
        info.size = len(payload)
        import io

        archive.addfile(info, io.BytesIO(payload))
    try:
        import_bundle(bundle, tmp_path / "restored")
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("unsafe bundle was accepted")


def test_bundle_import_rejects_member_flood_before_restoring_workspace(tmp_path: Path) -> None:
    bundle = tmp_path / "member-flood.tar.gz"
    names = [
        bundle_module._STATE_NAME,
        bundle_module._BOOTSTRAP_NAME,
        bundle_module._MANIFEST_NAME,
        bundle_module._PATCH_NAME,
        bundle_module._PATCH_NAME,
    ]
    with tarfile.open(bundle, "w:gz") as archive:
        for name in names:
            payload = b"{}\n"
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="too many members"):
        import_bundle(bundle, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_bundle_import_rejects_symlink_target(tmp_path: Path) -> None:
    bundle = tmp_path / "state.tar.gz"
    source = tmp_path / "source"
    source.mkdir()
    CloudDriver(source).init("safe")
    export_bundle(source, bundle)

    destination = tmp_path / "destination"
    destination.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("leave me", encoding="utf-8")
    state_dir = destination / ".ouroboros-cloud"
    state_dir.mkdir()
    (state_dir / "state.json").symlink_to(outside)

    try:
        import_bundle(bundle, destination)
    except ValueError as exc:
        assert "regular file" in str(exc)
    else:
        raise AssertionError("symlink target was accepted")
    assert outside.read_text(encoding="utf-8") == "leave me"


def test_bundle_export_is_byte_for_byte_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    CloudDriver(source).plan(["true"])

    first = export_bundle(source, tmp_path / "first.tar.gz")
    second = export_bundle(source, tmp_path / "second.tar.gz")

    assert first.read_bytes() == second.read_bytes()


def test_bundle_export_preserves_an_existing_destination_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    CloudDriver(source).init()
    destination = tmp_path / "existing.tar.gz"
    destination.write_bytes(b"previous bundle")

    def fail_archive(*_args: object, **_kwargs: object) -> object:
        raise OSError("simulated archive failure")

    monkeypatch.setattr(bundle_module.tarfile, "open", fail_archive)
    with pytest.raises(OSError, match="simulated archive failure"):
        export_bundle(source, destination)

    assert destination.read_bytes() == b"previous bundle"


def test_bundle_export_rejects_state_directory_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    driver = CloudDriver(source)
    driver.init("safe")
    state_before = driver.store.path.read_bytes()

    with pytest.raises(ValueError, match="outside the state directory"):
        export_bundle(source, driver.store.path)

    assert driver.store.path.read_bytes() == state_before


def test_patch_import_does_not_create_failed_absent_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _git_repo(source)
    CloudDriver(source).init("patch")
    (source / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(source, tmp_path / "patch.tar.gz")
    destination = tmp_path / "absent"

    with pytest.raises(ValueError, match="cloud patch conflict"):
        import_bundle(bundle, destination)

    assert not destination.exists()


def test_corrupt_bundle_does_not_replace_valid_checkpoint(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("good")
    valid = export_bundle(source, tmp_path / "valid.tar.gz")
    import_bundle(valid, destination)
    expected = (destination / ".ouroboros-cloud/state.json").read_bytes()

    corrupted = tmp_path / "corrupted.tar.gz"
    with tarfile.open(valid, "r:gz") as reader, tarfile.open(corrupted, "w:gz") as writer:
        for member in reader.getmembers():
            payload = reader.extractfile(member)
            assert payload is not None
            data = payload.read()
            if member.name == ".ouroboros-cloud/state.json":
                data = b'{"checkpoints": [null]}\n'
                member.size = len(data)
            writer.addfile(member, io.BytesIO(data))

    with pytest.raises(ValueError, match="checksum mismatch"):
        import_bundle(corrupted, destination)
    assert (destination / ".ouroboros-cloud/state.json").read_bytes() == expected


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _git_repo(path: Path) -> None:
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "config", "user.email", "cloud-test@example.invalid")
    _git(path, "config", "user.name", "Cloud Test")
    (path / "result.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "result.txt")
    _git(path, "commit", "--quiet", "-m", "base")


def test_bundle_patch_roundtrip_applies_on_recorded_git_base(tmp_path: Path) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("patch")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "patch.tar.gz")

    import_bundle(bundle, local)

    assert (local / "result.txt").read_text(encoding="utf-8") == "cloud result\n"


def test_bundle_patch_import_is_idempotent_after_a_committed_patch(tmp_path: Path) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("patch")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "patch.tar.gz")

    import_bundle(bundle, local)
    import_bundle(bundle, local)

    assert (local / "result.txt").read_text(encoding="utf-8") == "cloud result\n"
    assert CloudStateStore(local).load().seed == "patch"


def test_bundle_import_recovers_when_patch_was_applied_before_a_crash(
    tmp_path: Path,
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("patch")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "patch.tar.gz")

    with tarfile.open(bundle, "r:gz") as archive:
        member = archive.extractfile(".ouroboros-cloud/execution.patch")
        assert member is not None
        bundle_module._apply_patch(local, member.read())

    import_bundle(bundle, local)

    assert (local / "result.txt").read_text(encoding="utf-8") == "cloud result\n"
    assert CloudStateStore(local).load().seed == "patch"


def test_replanning_refreshes_the_git_patch_base(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _git_repo(workspace)
    driver = CloudDriver(workspace)

    first = driver.plan(["true"])
    first_revision = first.git_base_revision
    (workspace / "result.txt").write_text("committed between plans\n", encoding="utf-8")
    _git(workspace, "add", "result.txt")
    _git(workspace, "commit", "--quiet", "-m", "between plans")

    second = driver.plan(["true"])

    assert first_revision is not None
    assert second.git_base_revision == _git(workspace, "rev-parse", "HEAD")
    assert second.git_base_revision != first_revision


def test_bundle_patch_roundtrip_includes_untracked_files(tmp_path: Path) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    (cloud / "preexisting.txt").write_text("keep local\n", encoding="utf-8")
    CloudDriver(cloud).init("new file")
    (cloud / "generated.txt").write_text("generated by cloud\n", encoding="utf-8")

    bundle = export_bundle(cloud, tmp_path / "untracked.tar.gz")
    import_bundle(bundle, local)

    assert (local / "generated.txt").read_text(encoding="utf-8") == "generated by cloud\n"
    assert not (local / "preexisting.txt").exists()


def test_bundle_import_rejects_patch_that_would_create_a_symlink(tmp_path: Path) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("symlink")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (cloud / "result.txt").unlink()
    (cloud / "result.txt").symlink_to(outside)

    bundle = export_bundle(cloud, tmp_path / "symlink.tar.gz")

    with pytest.raises(ValueError, match="symbolic links"):
        import_bundle(bundle, local)
    assert (local / "result.txt").is_file()
    assert not (local / "result.txt").is_symlink()
    assert outside.read_text(encoding="utf-8") == "outside\n"


@pytest.mark.parametrize(
    "metadata",
    [
        b"rename to ",
        b"copy to ",
        b'diff --git "a/\\056ouroboros-cloud/state.json" "b/\\056ouroboros-cloud/state.json" ',
    ],
)
def test_patch_metadata_cannot_target_cloud_state_directory(metadata: bytes) -> None:
    with pytest.raises(ValueError, match="internal state directory"):
        bundle_module._validate_patch_payload(metadata + b".ouroboros-cloud/state.json\n")


def test_patch_journal_keeps_spaces_in_mode_only_and_rename_headers() -> None:
    patch = (
        b"diff --git a/src b/read me b/src b/read me\n"
        b"old mode 100644\nnew mode 100755\n"
        b"diff --git a/a/old b/one file b/b/new name\n"
        b"similarity index 100%\nrename from a/old b/one file\nrename to b/new name\n"
    )
    assert bundle_module._patch_paths(patch) == [
        "src b/read me",
        "a/old b/one file",
        "b/new name",
    ]


def test_patch_hunk_line_resembling_file_header_is_ignored() -> None:
    patch = b"""diff --git a/result.txt b/result.txt
index df967b9..f2d5c8f 100644
--- a/result.txt
+++ b/result.txt
@@ -1 +1,2 @@
 base
+++ /tmp/legal-source-text
"""

    bundle_module._validate_patch_payload(patch)

    assert bundle_module._patch_paths(patch) == ["result.txt"]


def test_bundle_import_keeps_checkpoint_when_patch_application_fails(
    tmp_path: Path, monkeypatch
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("new")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "failure.tar.gz")
    old_state = CloudDriver(local).init("old").to_dict()

    def fail_patch(*_args, **_kwargs) -> None:
        raise ValueError("injected patch failure")

    monkeypatch.setattr(bundle_module, "_apply_patch", fail_patch)
    with pytest.raises(ValueError, match="injected patch failure"):
        import_bundle(bundle, local)

    assert CloudStateStore(local).load().to_dict() == old_state


@pytest.mark.parametrize("replay", [False, True], ids=["first-import", "replay"])
def test_bundle_import_rolls_back_patch_when_target_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: bool
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("new")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "failure-after-patch.tar.gz")
    if replay:
        import_bundle(bundle, local)
    else:
        CloudDriver(local).init("old")
    old_state = CloudStateStore(local).load().to_dict()
    before = (local / "result.txt").read_bytes()
    original_write = bundle_module._write_regular_file

    def fail_bootstrap(path: Path, payload: bytes, **kwargs: object) -> None:
        if path.name == "bootstrap.sh" and "mode" not in kwargs:
            assert (local / "result.txt").read_text(encoding="utf-8") == "cloud result\n"
            raise ValueError("injected target write failure")
        original_write(path, payload, **kwargs)

    monkeypatch.setattr(bundle_module, "_write_regular_file", fail_bootstrap)
    with pytest.raises(ValueError, match="injected target write failure"):
        import_bundle(bundle, local)

    assert (local / "result.txt").read_bytes() == before
    assert CloudStateStore(local).load().to_dict() == old_state
    assert (local / "bootstrap.sh").exists() == replay


def test_bundle_import_rolls_back_patch_when_apply_raises_after_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("new")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "failure-after-apply.tar.gz")
    original_apply = bundle_module._apply_patch

    def apply_then_crash(path: Path, payload: bytes) -> None:
        original_apply(path, payload)
        raise KeyboardInterrupt

    monkeypatch.setattr(bundle_module, "_apply_patch", apply_then_crash)
    with pytest.raises(KeyboardInterrupt):
        import_bundle(bundle, local)

    assert (local / "result.txt").read_text(encoding="utf-8") == "base\n"
    assert not (local / ".ouroboros-cloud" / "state.json").exists()
    assert not (local / "bootstrap.sh").exists()


@pytest.mark.parametrize("prefix_setting", ["diff.mnemonicPrefix", "diff.noprefix"])
@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "new-file"])
@pytest.mark.parametrize(
    "filename",
    ["é.txt", "report draft.txt", "nul", "NUL", pytest.param("r" * 245, id="245-byte-name")],
)
def test_bundle_import_recovers_path_after_target_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefix_setting: str,
    tracked: bool,
    filename: str,
) -> None:
    if os.name == "nt" and filename.lower() == "nul":
        pytest.skip("NUL is a reserved device on Windows")
    if len(filename) == 245:
        if os.name != "posix":
            pytest.skip("Near-limit filename test requires POSIX path limits")
        limit = os.pathconf(tmp_path, "PC_NAME_MAX")
        if 0 < limit < len(filename):
            pytest.skip("Filesystem does not support a 245-byte filename")

    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(cloud, "config", prefix_setting, "true")
    _git(cloud, "config", "core.quotePath", "true")
    if tracked:
        (cloud / filename).write_text("base\n", encoding="utf-8")
        _git(cloud, "add", filename)
        _git(cloud, "commit", "--quiet", "-m", "base")
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")

    CloudDriver(cloud).init("rollback")
    (cloud / filename).write_text("cloud\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "failure-path.tar.gz")
    files = bundle_module._read_and_validate_bundle(bundle)
    patch = files[bundle_module._PATCH_NAME]
    if filename == "é.txt":
        assert b'"a/\\303\\251.txt"' in patch
    else:
        assert f"diff --git a/{filename} b/{filename}".encode() in patch
    if not tracked:
        assert b"--- /dev/null" in patch

    original_write = bundle_module._write_regular_file

    def fail_bootstrap(path: Path, payload: bytes, **kwargs: object) -> None:
        if path.name == "bootstrap.sh":
            assert (local / filename).read_text(encoding="utf-8") == "cloud\n"
            raise ValueError("injected target write failure")
        original_write(path, payload, **kwargs)

    monkeypatch.setattr(bundle_module, "_write_regular_file", fail_bootstrap)
    with pytest.raises(ValueError, match="injected target write failure"):
        import_bundle(bundle, local)

    if tracked:
        assert (local / filename).read_text(encoding="utf-8") == "base\n"
    else:
        assert not (local / filename).exists()
    if filename == "é.txt":
        assert not (local / "Ã©.txt").exists()
    assert bundle_module._patch_paths(patch) == [filename]


@pytest.mark.parametrize("prefix_setting", ["diff.mnemonicPrefix", "diff.noprefix"])
@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "new-file"])
@pytest.mark.parametrize("dirty_target", [False, True], ids=["clean", "dirty-conflict"])
def test_bundle_import_non_ascii_paths_with_configured_git_prefixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefix_setting: str,
    tracked: bool,
    dirty_target: bool,
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    filename = "é.txt"
    _git_repo(cloud)
    _git(cloud, "config", prefix_setting, "true")
    _git(cloud, "config", "core.quotePath", "true")
    if tracked:
        (cloud / filename).write_text("base\n", encoding="utf-8")
        _git(cloud, "add", filename)
        _git(cloud, "commit", "--quiet", "-m", "base")
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")

    CloudDriver(cloud).init("non-ascii")
    (cloud / filename).write_text("cloud\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "success-non-ascii.tar.gz")
    files = bundle_module._read_and_validate_bundle(bundle)
    assert b'"a/\\303\\251.txt"' in files[bundle_module._PATCH_NAME]

    if dirty_target:
        (local / filename).write_text("local changes\n", encoding="utf-8")
        with pytest.raises(ValueError, match="cloud patch conflict"):
            import_bundle(bundle, local)
        assert (local / filename).read_text(encoding="utf-8") == "local changes\n"
        assert not (local / ".ouroboros-cloud" / "state.json").exists()
        return

    applied_paths: list[str] = []
    original_apply = bundle_module._apply_patch

    def record_apply(path: Path, payload: bytes) -> None:
        applied_paths.extend(bundle_module._patch_paths(payload))
        original_apply(path, payload)

    monkeypatch.setattr(bundle_module, "_apply_patch", record_apply)
    import_bundle(bundle, local)

    assert (local / filename).read_text(encoding="utf-8") == "cloud\n"
    assert not (local / "Ã©.txt").exists()
    assert filename in applied_paths


def test_bundle_import_recovers_a_stale_patch_journal_before_replay(
    tmp_path: Path,
) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    (cloud / "one.txt").write_text("base one\n", encoding="utf-8")
    (cloud / "two.txt").write_text("base two\n", encoding="utf-8")
    _git(cloud, "add", "one.txt", "two.txt")
    _git(cloud, "commit", "--quiet", "-m", "base")
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")

    CloudDriver(cloud).init("patch")
    (cloud / "one.txt").write_text("cloud one\n", encoding="utf-8")
    (cloud / "two.txt").write_text("cloud two\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "stale-journal.tar.gz")
    files = bundle_module._read_and_validate_bundle(bundle)
    patch = files[bundle_module._PATCH_NAME]
    target = local / ".ouroboros-cloud"
    target.mkdir()

    bundle_module._write_import_journal(local, target, patch)
    bundle_module._apply_patch(local, patch)
    (local / "two.txt").unlink()

    import_bundle(bundle, local)

    assert (local / "one.txt").read_text(encoding="utf-8") == "cloud one\n"
    assert (local / "two.txt").read_text(encoding="utf-8") == "cloud two\n"
    assert not (local / ".ouroboros-cloud" / "import-recovery.json").exists()


def test_import_recovery_rejects_symlinked_parent_before_external_delete(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / ".ouroboros-cloud"
    outside = tmp_path / "outside"
    workspace.mkdir()
    target.mkdir()
    outside.mkdir()
    outside_file = outside / "result.txt"
    outside_file.write_text("preserve\n", encoding="utf-8")
    (workspace / "nested").symlink_to(outside, target_is_directory=True)

    journal = {
        "format": 1,
        "paths": [{"path": "nested/result.txt", "exists": False}],
        "created_directories": [],
    }
    (target / "import-recovery.json").write_bytes(bundle_module._json_bytes(journal))

    with pytest.raises(ValueError, match="unsafe path"):
        bundle_module._recover_import_journal(workspace, target)

    assert outside_file.read_text(encoding="utf-8") == "preserve\n"
    assert (target / "import-recovery.json").exists()


def test_bundle_import_removes_new_workspace_after_target_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    CloudDriver(source).init("safe")
    bundle = export_bundle(source, tmp_path / "failure-new-workspace.tar.gz")
    destination = tmp_path / "destination"
    original_write = bundle_module._write_regular_file

    def fail_bootstrap(path: Path, payload: bytes, **kwargs: object) -> None:
        if path.name == "bootstrap.sh":
            raise ValueError("injected target write failure")
        original_write(path, payload, **kwargs)

    monkeypatch.setattr(bundle_module, "_write_regular_file", fail_bootstrap)
    with pytest.raises(ValueError, match="injected target write failure"):
        import_bundle(bundle, destination)

    assert not destination.exists()


def test_imported_bootstrap_quotes_cli_override() -> None:
    payload = _bootstrap_payload().decode("utf-8")

    assert "cli=${OUROBOROS_CLOUD_CLI:-ouroboros}" in payload
    assert 'exec "$cli" cloud verify' in payload


def test_bundle_patch_rejects_local_branch_that_moved(tmp_path: Path) -> None:
    cloud = tmp_path / "cloud"
    local = tmp_path / "local"
    _git_repo(cloud)
    _git(tmp_path, "clone", "--quiet", str(cloud), str(local))
    _git(local, "config", "user.email", "cloud-test@example.invalid")
    _git(local, "config", "user.name", "Cloud Test")
    CloudDriver(cloud).init("patch")
    (cloud / "result.txt").write_text("cloud result\n", encoding="utf-8")
    bundle = export_bundle(cloud, tmp_path / "patch.tar.gz")

    (local / "result.txt").write_text("local result\n", encoding="utf-8")
    _git(local, "add", "result.txt")
    _git(local, "commit", "--quiet", "-m", "local move")

    with pytest.raises(ValueError, match="cloud patch conflict"):
        import_bundle(bundle, local)
    assert not (local / ".ouroboros-cloud" / "state.json").exists()


def test_driver_evidence_and_verify(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("tests", "passed")
    assert driver.verify()
    assert driver.state.verification_receipts[-1]["complete"] is True


def test_verify_rejects_init_only_state(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()

    assert not driver.verify()


def test_replanning_discards_evidence_from_the_previous_plan(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("old-plan", "observed")
    assert driver.verify()

    driver.plan(["true"])
    assert driver.state.evidence == []
    assert driver.next() is not None
    assert not driver.verify()


def test_replanning_requires_recovery_before_discarding_in_flight_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    state = driver.state
    state.in_flight = {"index": 0, "command": "true"}
    driver.store.save(state)

    with pytest.raises(CloudRecoveryRequired, match="before replanning"):
        driver.plan(["false"])

    assert driver.state.in_flight == {"index": 0, "command": "true"}
    assert driver.state.plan == ["true"]


def test_verify_rejects_empty_plan(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan([])
    driver.record_evidence("run", "observed")

    assert not driver.verify()


def test_completed_step_is_restart_idempotent(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["printf x >> side-effect.txt"])
    assert driver.next() is not None

    for _ in range(3):
        restarted = CloudDriver(tmp_path)
        assert restarted.next() is None
    assert (tmp_path / "side-effect.txt").read_text(encoding="utf-8") == "x"


def test_interrupted_step_is_not_replayed_and_can_be_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["printf x >> side-effect.txt"])

    def crash_after_side_effect(*_args: object, **_kwargs: object) -> object:
        (tmp_path / "side-effect.txt").write_text("x", encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(driver_module, "_run_host_turn", crash_after_side_effect)
    with pytest.raises(KeyboardInterrupt):
        driver.next()

    restarted = CloudDriver(tmp_path)
    assert restarted.state.in_flight == {"index": 0, "command": "printf x >> side-effect.txt"}
    with pytest.raises(CloudRecoveryRequired, match="unresolved execution"):
        restarted.next()

    recovered = restarted.recover(returncode=0, stdout="observed")
    assert recovered.index == 0
    retried = restarted.recover(returncode=0, stdout="observed", step=0)
    assert retried == recovered
    with pytest.raises(ValueError, match="step identity is required"):
        restarted.recover(returncode=0)
    restarted.record_evidence("command", "observed")
    assert restarted.verify()
    assert (tmp_path / "side-effect.txt").read_text(encoding="utf-8") == "x"


def test_recovery_does_not_match_an_ordinary_completed_checkpoint(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    driver.next()

    with pytest.raises(ValueError, match="no interrupted step"):
        driver.recover(returncode=0)


def test_recovery_replay_requires_step_identity_after_progress(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "true"])
    for index in range(2):
        state = driver.state
        state.in_flight = {"index": state.next_step, "command": state.plan[state.next_step]}
        driver.store.save(state)
        driver.recover(
            returncode=0,
            stdout="same",
            stderr="same",
            step=index if index else None,
        )

    with pytest.raises(ValueError, match="step identity is required"):
        driver.recover(returncode=0, stdout="same", stderr="same")


def test_recovery_rejects_stale_unique_result_after_progress(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "false"])
    first = driver.state
    first.in_flight = {"index": 0, "command": "true"}
    driver.store.save(first)
    driver.recover(returncode=0, stdout="first")

    second = driver.state
    second.in_flight = {"index": 1, "command": "false"}
    driver.store.save(second)
    with pytest.raises(ValueError, match="step identity is required"):
        driver.recover(returncode=0, stdout="stale")

    recovered = driver.recover(returncode=0, stdout="stale", step=1)
    assert recovered.index == 1


def test_recovery_rejects_inconsistent_completed_checkpoints(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "true"])
    state = driver.state
    state.next_step = 1
    state.in_flight = {"index": 1, "command": "true"}
    driver.store.save(state)

    with pytest.raises(ValueError, match="invalid completed checkpoints"):
        driver.recover(returncode=0)


def test_launch_failure_preserves_recovery_intent_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["printf x >> side-effect.txt"])

    def fail_to_launch(*_args: object, **_kwargs: object) -> object:
        raise OSError("host shell unavailable")

    monkeypatch.setattr(driver_module, "_run_host_turn", fail_to_launch)
    with pytest.raises(OSError, match="host shell unavailable"):
        driver.next()

    restarted = CloudDriver(tmp_path)
    assert restarted.state.in_flight == {"index": 0, "command": "printf x >> side-effect.txt"}
    restarted.recover(returncode=1, stderr="launch failed")
    assert CloudDriver(tmp_path).next() is None
    assert not (tmp_path / "side-effect.txt").exists()


def test_host_turn_accepts_empty_and_exact_limit_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "true"])
    results = iter(
        [
            (0, b"", b"", False),
            (0, b"x" * MAX_OUTPUT_BYTES, b"", False),
        ]
    )
    monkeypatch.setattr(driver_module, "_run_host_turn", lambda *_args, **_kwargs: next(results))

    empty = driver.next()
    exact = driver.next()

    assert empty is not None and empty.returncode == 0
    assert exact is not None and exact.returncode == 0
    assert len(exact.stdout.encode("utf-8")) == MAX_OUTPUT_BYTES


def test_recovery_applies_the_same_output_ceiling_as_execution(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    state = driver.state
    state.in_flight = {"index": 0, "command": "true"}
    driver.store.save(state)

    recovered = driver.recover(returncode=0, stdout="x" * (MAX_OUTPUT_BYTES + 1))

    assert recovered.returncode == 125
    assert len(recovered.stdout.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert "resource ceiling" in recovered.stderr
    driver.record_evidence("observed", "recovered", step=0)
    assert not driver.verify()


@pytest.mark.parametrize("crash_index", [0, 1, 2])
def test_recovery_preserves_exactly_once_cursor_across_each_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_index: int
) -> None:
    driver = CloudDriver(tmp_path)
    commands = [f"printf {index} >> steps.txt" for index in range(3)]
    driver.plan(commands)
    for _ in range(crash_index):
        assert driver.next() is not None

    def crash_after_side_effect(*_args: object, **_kwargs: object) -> object:
        with (tmp_path / "steps.txt").open("a", encoding="utf-8") as stream:
            stream.write(str(crash_index))
        raise KeyboardInterrupt

    monkeypatch.setattr(driver_module, "_run_host_turn", crash_after_side_effect)
    with pytest.raises(KeyboardInterrupt):
        driver.next()
    monkeypatch.undo()

    restarted = CloudDriver(tmp_path)
    restarted.recover(returncode=0, step=crash_index)
    while restarted.next() is not None:
        pass
    assert (tmp_path / "steps.txt").read_text(encoding="utf-8") == "012"


def test_state_rejects_in_flight_step_that_does_not_match_cursor(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    driver.store.path.write_text(
        json.dumps(
            {
                "plan": ["true"],
                "next_step": 0,
                "in_flight": {"index": 1, "command": "true"},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="in-flight step index"):
        driver.store.load()


def test_verify_rejects_whitespace_only_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("command", " \n\t ")

    assert not driver.verify()


def test_verify_rejects_empty_required_step_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    result = driver.next()
    assert result is not None and result.returncode == 0

    assert not driver.verify()
    receipt = driver.state.verification_receipts[-1]
    assert receipt["missing_evidence_steps"] == [0]


def test_verify_rejects_evidence_without_required_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    driver.record_evidence("unscoped", "observed", step=None)
    result = driver.next()
    assert result is not None and result.returncode == 0

    assert not driver.verify()
    assert driver.state.verification_receipts[-1]["missing_evidence_steps"] == [0]


def test_verify_rejects_failed_step_even_with_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["false"])
    result = driver.next()
    assert result is not None and result.returncode != 0
    driver.record_evidence("command", "observed failure")

    assert not driver.verify()
    receipt = driver.state.verification_receipts[-1]
    assert receipt["failed_steps"] == [0]


def test_verify_rejects_empty_step_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    result = driver.next()
    assert result is not None and result.returncode == 0
    driver.record_evidence("command", "")

    assert not driver.verify()
    assert driver.state.verification_receipts[-1]["missing_evidence_steps"] == [0]


def test_verify_rejects_forged_checkpoint_index(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    state = driver.state
    state.checkpoints[0]["index"] = 99
    driver.store.save(state)
    driver.record_evidence("command", "observed", step=0)

    assert not driver.verify()
    assert driver.state.verification_receipts[-1]["invalid_checkpoints"] == [0]


def test_verify_rejects_forged_checkpoint_next_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    state = driver.state
    state.checkpoints[0]["next_step"] = 99
    driver.store.save(state)
    driver.record_evidence("command", "observed", step=0)

    assert not driver.verify()
    assert driver.state.verification_receipts[-1]["invalid_checkpoints"] == [0]


def test_state_rejects_malformed_version_and_empty_plan_command(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()
    state_path = driver.store.path

    state_path.write_text(json.dumps({"version": "1"}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported cloud state version"):
        driver.store.load()

    state_path.write_text(json.dumps({"plan": ["  "]}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty strings"):
        driver.store.load()


def test_state_rejects_non_list_evidence(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()
    driver.store.path.write_text(
        json.dumps({"plan": ["true"], "evidence": {"name": "bad"}}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="evidence must be a list"):
        driver.store.load()


def test_record_evidence_rejects_step_outside_plan(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    with pytest.raises(ValueError, match="outside the planned steps"):
        driver.record_evidence("command", "observed", step=1)


def test_state_directory_checkpoint_must_be_a_regular_file(tmp_path: Path) -> None:
    root = tmp_path / ".ouroboros-cloud"
    root.mkdir()
    (root / "state.json").mkdir()

    with pytest.raises(ValueError, match="regular file"):
        CloudStateStore(tmp_path).load()


def test_state_store_does_not_persist_an_invalid_mutated_state(tmp_path: Path) -> None:
    store = CloudStateStore(tmp_path)
    store.initialize()
    state = store.load()
    state.plan = [1]  # type: ignore[list-item]

    with pytest.raises(ValueError, match="cloud plan"):
        store.save(state)
    assert store.load().plan == []


def test_state_decoder_fuzz_keeps_malformed_inputs_bounded() -> None:
    """Random field corruption must reject cleanly or round-trip stably."""
    randomizer = random.Random(3129)
    baseline = {
        "version": 1,
        "seed": "seed",
        "git_base_revision": None,
        "git_branch": None,
        "git_untracked_paths": [],
        "plan": ["true"],
        "next_step": 0,
        "evidence": [],
        "checkpoints": [],
        "active_step": None,
        "execution_approved": True,
        "verification_receipts": [],
    }
    values: tuple[object, ...] = (
        None,
        True,
        False,
        -1,
        2**80,
        "",
        "mutated",
        [],
        ["true"],
        {},
        {"nested": [True, None]},
    )

    for _ in range(256):
        candidate = dict(baseline)
        candidate[randomizer.choice(tuple(baseline))] = randomizer.choice(values)
        try:
            restored = CloudState.from_dict(candidate)
        except ValueError:
            continue
        assert restored.to_dict() == candidate


def test_bundle_import_rejects_bootstrap_symlink_before_replacing_state(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("new")
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    old_state = CloudDriver(destination).init("old")
    expected = old_state.to_dict()
    outside = tmp_path / "outside.sh"
    outside.write_text("leave me", encoding="utf-8")
    (destination / "bootstrap.sh").symlink_to(outside)

    with pytest.raises(ValueError, match="regular file"):
        import_bundle(bundle, destination)
    assert CloudStateStore(destination).load().to_dict() == expected
    assert outside.read_text(encoding="utf-8") == "leave me"


def test_bundle_import_rejects_dangling_state_directory_symlink(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("safe")
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    (destination / ".ouroboros-cloud").symlink_to(tmp_path / "missing-state")

    with pytest.raises(ValueError, match="symlink"):
        import_bundle(bundle, destination)


def test_bundle_import_rejects_tampered_bootstrap_payload(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    CloudDriver(source).init("safe")
    bundle = export_bundle(source, tmp_path / "run.tar.gz")

    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(bundle, "r:gz") as reader, tarfile.open(tampered, "w:gz") as writer:
        members: dict[str, bytes] = {}
        for member in reader.getmembers():
            payload = reader.extractfile(member)
            assert payload is not None
            members[member.name] = payload.read()
        members["bootstrap.sh"] = b"#!/bin/sh\necho tampered\n"
        manifest = json.loads(members[".ouroboros-cloud/manifest.json"])
        manifest["files"]["bootstrap.sh"] = {
            "sha256": bundle_module._checksum(members["bootstrap.sh"]),
            "size": len(members["bootstrap.sh"]),
        }
        members[".ouroboros-cloud/manifest.json"] = (
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            writer.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="bootstrap payload"):
        import_bundle(tampered, destination)
    assert not (destination / ".ouroboros-cloud" / "state.json").exists()


def test_record_evidence_rejects_non_integer_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()

    try:
        driver.record_evidence("command", "observed", step="0")  # type: ignore[arg-type]
    except ValueError as exc:
        assert "non-negative integer" in str(exc)
    else:
        raise AssertionError("non-integer evidence step was accepted")


def test_record_evidence_rejects_non_string_name(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()

    with pytest.raises(ValueError, match="name must not be empty"):
        driver.record_evidence(None, "observed")  # type: ignore[arg-type]


def test_record_evidence_rejects_non_standard_json_numbers(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()

    with pytest.raises(ValueError, match="JSON serializable"):
        driver.record_evidence("nan", float("nan"))


def test_state_file_has_a_bounded_read_size(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.init()
    driver.store.path.write_bytes(b"{" + b"x" * MAX_STATE_BYTES + b"}")

    with pytest.raises(ValueError, match=f"{MAX_STATE_BYTES}-byte resource ceiling"):
        driver.store.load()


def test_record_evidence_can_target_a_specific_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "true"])
    assert driver.next() is not None
    assert driver.next() is not None
    driver.record_evidence("first", "ok", step=0)
    driver.record_evidence("second", "ok", step=1)

    assert driver.verify()


def test_record_evidence_name_has_a_resource_ceiling(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    driver.next()

    with pytest.raises(ValueError, match=f"{MAX_EVIDENCE_NAME_BYTES}-byte resource ceiling"):
        driver.record_evidence("n" * (MAX_EVIDENCE_NAME_BYTES + 1), "observed", step=0)


def test_record_evidence_rejects_uncompleted_step(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true", "true"])
    assert driver.next() is not None

    with pytest.raises(ValueError, match="has not completed"):
        driver.record_evidence("future", "observed", step=1)


def test_concurrent_next_calls_serialize_the_state_cursor(tmp_path: Path) -> None:
    if not Path("/bin/sh").exists():
        pytest.skip("cloud host-turn execution requires /bin/sh")
    driver = CloudDriver(tmp_path)
    step_count = 24
    driver.plan(["sleep 0.01; printf x >> output.txt"] * step_count)

    def drain() -> list[int]:
        worker = CloudDriver(tmp_path)
        indexes: list[int] = []
        while True:
            result = worker.next()
            if result is None:
                return indexes
            indexes.append(result.index)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [future.result() for future in (pool.submit(drain) for _ in range(4))]

    indexes = [index for worker_indexes in results for index in worker_indexes]
    assert sorted(indexes) == list(range(step_count))
    assert CloudDriver(tmp_path).state.next_step == step_count
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "x" * step_count


def test_verify_retains_bounded_receipt_history(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    assert driver.next() is not None
    driver.record_evidence("command", "observed")

    for _ in range(_MAX_VERIFICATION_RECEIPTS + 8):
        assert driver.verify()

    state = driver.state
    assert len(state.verification_receipts) == _MAX_VERIFICATION_RECEIPTS


def test_default_workspace_is_current_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    facts = detect_environment(environ={"HOME": str(tmp_path)})
    assert facts.workspace == tmp_path


def test_plan_and_evidence_have_explicit_resource_ceilings(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)

    with pytest.raises(ValueError, match=f"at most {MAX_PLAN_STEPS}"):
        driver.plan(["true"] * (MAX_PLAN_STEPS + 1))
    with pytest.raises(ValueError, match=f"{MAX_COMMAND_BYTES}-byte resource ceiling"):
        driver.plan(["x" * (MAX_COMMAND_BYTES + 1)])

    driver.plan(["true"])
    with pytest.raises(ValueError, match=f"{MAX_EVIDENCE_VALUE_BYTES}-byte resource ceiling"):
        driver.record_evidence("large", "x" * MAX_EVIDENCE_VALUE_BYTES)
    driver.next()
    for index in range(MAX_EVIDENCE_RECORDS):
        driver.record_evidence(f"evidence-{index}", "ok", step=0)
    with pytest.raises(ValueError, match=f"at most {MAX_EVIDENCE_RECORDS}"):
        driver.record_evidence("overflow", "ok", step=0)


def test_step_output_is_bounded_and_verification_fails(tmp_path: Path, monkeypatch) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])

    monkeypatch.setattr(
        driver_module,
        "_run_host_turn",
        lambda *_args, **_kwargs: (0, b"x" * (MAX_OUTPUT_BYTES + 1), b"", False),
    )
    result = driver.next()

    assert result is not None
    assert result.returncode == 125
    assert len(result.stdout.encode()) <= MAX_OUTPUT_BYTES
    assert "resource ceiling" in result.stderr
    driver.record_evidence("output", "observed", step=0)
    assert not driver.verify()


def test_step_timeout_is_recorded_as_a_failed_checkpoint(tmp_path: Path, monkeypatch) -> None:
    driver = CloudDriver(tmp_path, step_timeout=0.01)
    driver.plan(["sleep 1"])

    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("/bin/sh", 0.01, output="partial", stderr="waiting")

    monkeypatch.setattr(driver_module, "_run_host_turn", timed_out)
    result = driver.next()

    assert result is not None
    assert result.returncode == 124
    assert "0.01-second timeout" in result.stderr
    driver.record_evidence("timeout", "observed", step=0)
    assert not driver.verify()


def test_windows_host_turn_uses_comspec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(driver_module.os, "name", "nt")

    assert driver_module._host_turn_argv(
        "echo hello", {"COMSPEC": r"C:\\Windows\\System32\\cmd.exe"}
    ) == [r"C:\\Windows\\System32\\cmd.exe", "/d", "/s", "/c", "echo hello"]


@pytest.mark.skipif(
    not Path("/bin/sh").exists(), reason="cloud host-turn execution requires /bin/sh"
)
def test_host_turn_does_not_wait_for_detached_pipe_holders(tmp_path: Path) -> None:
    # Leave enough scheduling margin for process creation on loaded CI hosts;
    # the assertion below still proves the detached holder is not awaited.
    driver = CloudDriver(tmp_path, step_timeout=0.2)
    driver.plan(["sleep 0.5 &"])

    started = monotonic()
    result = driver.next()
    elapsed = monotonic() - started

    assert result is not None and result.returncode == 0
    assert elapsed < 0.5


def test_cloud_child_environment_rejects_symlinked_local_directory(tmp_path: Path) -> None:
    driver = CloudDriver(tmp_path)
    driver.plan(["true"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".ouroboros-cloud" / "home").symlink_to(outside, target_is_directory=True)

    with pytest.raises(RuntimeError, match="cloud child directory"):
        driver.next()


def test_lock_backpressure_has_a_bounded_wait(tmp_path: Path) -> None:
    store = CloudStateStore(tmp_path, lock_timeout=0.01)
    with store.lock():
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from ouroboros.cloud.state import CloudStateStore\n"
                    "import sys\n"
                    "store = CloudStateStore(sys.argv[1], lock_timeout=0.01)\n"
                    "with store.lock():\n"
                    "    store.load()\n"
                ),
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    assert probe.returncode != 0
    assert "CloudStateLockTimeout" in probe.stderr
    assert DEFAULT_LOCK_TIMEOUT_SECONDS > 0
