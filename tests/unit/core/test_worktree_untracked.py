from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any
from unittest.mock import patch

import pytest

from ouroboros.core import worktree as worktree_module
from ouroboros.core.worktree import WorktreeError, prepare_task_workspace, release_lock


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "product.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(path, "add", "product.py")
    _git(path, "commit", "-m", "initial")


def test_prepare_task_workspace_allows_only_untracked_source_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    evidence = repo / "evidence"
    evidence.mkdir()
    (evidence / "readback.md").write_text("verified\n", encoding="utf-8")

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_test", allow_untracked_evidence=True)

    try:
        assert (evidence / "readback.md").read_text(encoding="utf-8") == "verified\n"
        assert not (Path(workspace.worktree_path) / "evidence").exists()
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)


def test_prepare_task_workspace_rejects_tracked_changes_when_untracked_allowed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "product.py").write_text("VALUE = 2\n", encoding="utf-8")

    with (
        patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"),
        pytest.raises(WorktreeError, match="dirty checkout"),
    ):
        prepare_task_workspace(repo, "orch_test", allow_untracked_evidence=True)


def test_prepare_task_workspace_rejects_untracked_files_outside_evidence(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "unrelated.txt").write_text("not evidence\n", encoding="utf-8")

    with (
        patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"),
        pytest.raises(WorktreeError, match="dirty checkout"),
    ):
        prepare_task_workspace(repo, "orch_test", allow_untracked_evidence=True)


def test_prepare_task_workspace_rejects_root_file_named_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "evidence").write_text("not a directory\n", encoding="utf-8")

    with (
        patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"),
        pytest.raises(WorktreeError, match="dirty checkout"),
    ):
        prepare_task_workspace(repo, "orch_test", allow_untracked_evidence=True)


def test_prepare_task_workspace_accepts_non_utf8_untracked_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    with (
        patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"),
        patch(
            "ouroboros.core.worktree._run_git_bytes",
            return_value=b"evidence/non-utf8-\xff.txt\0",
        ),
    ):
        workspace = prepare_task_workspace(repo, "orch_test", allow_untracked_evidence=True)

    release_lock(workspace.lock_path, workspace.lock_owner)


def _ignore_ouroboros_dir(repo: Path) -> None:
    (repo / ".gitignore").write_text(".ouroboros/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore ouroboros state")


def test_prepare_task_workspace_carries_ignored_mechanical_toml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _ignore_ouroboros_dir(repo)
    config = repo / ".ouroboros" / "mechanical.toml"
    config.parent.mkdir()
    config.write_text('test = "python3 -m pytest -q"\n', encoding="utf-8")
    (repo / ".ouroboros" / "context_pack.json").write_text("{}\n", encoding="utf-8")

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_carry")

    try:
        worktree = Path(workspace.worktree_path)
        carried = worktree / ".ouroboros" / "mechanical.toml"
        assert carried.read_text(encoding="utf-8") == 'test = "python3 -m pytest -q"\n'
        # Private whatever the source allows: a worktree root may be traversable.
        assert carried.stat().st_mode & 0o077 == 0
        assert carried.parent.stat().st_mode & 0o077 == 0
        # Only the evaluate config is carried, and the worktree stays clean.
        assert not (worktree / ".ouroboros" / "context_pack.json").exists()
        assert _git(worktree, "status", "--porcelain") == ""
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)


def test_prepare_task_workspace_keeps_existing_worktree_mechanical_toml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _ignore_ouroboros_dir(repo)
    config = repo / ".ouroboros" / "mechanical.toml"
    config.parent.mkdir()
    config.write_text('test = "source"\n', encoding="utf-8")

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_keep")
        release_lock(workspace.lock_path, workspace.lock_owner)
        carried = Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml"
        carried.write_text('test = "task-owned"\n', encoding="utf-8")
        config.write_text('test = "changed in source"\n', encoding="utf-8")
        reused = prepare_task_workspace(repo, "orch_keep")

    try:
        assert carried.read_text(encoding="utf-8") == 'test = "task-owned"\n'
    finally:
        release_lock(reused.lock_path, reused.lock_owner)


def test_prepare_task_workspace_does_not_carry_unignored_mechanical_toml(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    config = repo / ".ouroboros" / "mechanical.toml"
    config.parent.mkdir()
    config.write_text('test = "untracked, not ignored"\n', encoding="utf-8")

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_unignored", allow_dirty=True)

    try:
        assert not (Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml").exists()
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)


def test_prepare_task_workspace_does_not_follow_symlinked_mechanical_toml(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _ignore_ouroboros_dir(repo)
    outside = tmp_path / "outside.toml"
    outside.write_text('test = "outside"\n', encoding="utf-8")
    (repo / ".ouroboros").mkdir()
    (repo / ".ouroboros" / "mechanical.toml").symlink_to(outside)

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_symlink")

    try:
        assert not (Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml").exists()
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)


def test_prepare_task_workspace_does_not_follow_symlinked_config_directory(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".gitignore").write_text(".ouroboros\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore ouroboros state")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mechanical.toml").write_text('test = "outside"\n', encoding="utf-8")
    (repo / ".ouroboros").symlink_to(outside, target_is_directory=True)

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        workspace = prepare_task_workspace(repo, "orch_symlink_dir")

    try:
        assert not (Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml").exists()
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)


def test_failed_config_carry_leaves_no_partial_file_and_recovers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _ignore_ouroboros_dir(repo)
    config = repo / ".ouroboros" / "mechanical.toml"
    config.parent.mkdir()
    config.write_text('test = "python3 -m pytest -q"\n', encoding="utf-8")

    with patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"):
        # The bytes are written, then the disk refuses to keep them.
        with patch(
            "ouroboros.core.filesystem_capability.os.fsync", side_effect=OSError("disk full")
        ):
            workspace = prepare_task_workspace(repo, "orch_partial")
        release_lock(workspace.lock_path, workspace.lock_owner)
        carried = Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml"
        assert not carried.exists()

        retried = prepare_task_workspace(repo, "orch_partial")

    try:
        assert carried.read_text(encoding="utf-8") == config.read_text(encoding="utf-8")
    finally:
        release_lock(retried.lock_path, retried.lock_owner)


@pytest.mark.parametrize("failure", ["raises", "exits_128"])
def test_failed_ignore_check_is_logged_and_does_not_stop_the_run(
    tmp_path: Path, failure: str
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _ignore_ouroboros_dir(repo)
    config = repo / ".ouroboros" / "mechanical.toml"
    config.parent.mkdir()
    config.write_text('test = "python3 -m pytest -q"\n', encoding="utf-8")
    run_git = worktree_module._run_git_process

    def broken_check_ignore(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] != "check-ignore":
            return run_git(args, *rest, **kwargs)
        if failure == "raises":
            raise WorktreeError("git timed out")
        return subprocess.CompletedProcess(args, 128, "", "fatal: broken")

    with (
        patch("ouroboros.core.worktree._worktree_root", return_value=tmp_path / "worktrees"),
        patch.object(worktree_module, "_run_git_process", broken_check_ignore),
        patch.object(worktree_module, "log") as log,
    ):
        workspace = prepare_task_workspace(repo, "orch_git_error")

    try:
        assert not (Path(workspace.worktree_path) / ".ouroboros" / "mechanical.toml").exists()
        warned = [call.args[0] for call in log.warning.call_args_list]
        assert "worktree.ignored_project_config_carry_failed" in warned
    finally:
        release_lock(workspace.lock_path, workspace.lock_owner)
