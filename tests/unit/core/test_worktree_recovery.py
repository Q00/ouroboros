"""Recovery must preserve uncertain paths and interrupted task work."""

from collections.abc import Iterator
from pathlib import Path
import subprocess

import pytest

from ouroboros.core import worktree


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def isolated_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, Path]]:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "tracked.txt").write_text("source\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "initial")
    root = tmp_path / "managed"
    monkeypatch.setattr(worktree, "_worktree_root", lambda: root)
    monkeypatch.setattr(worktree, "_worktree_cleanup_policy", lambda: "prune-merged")
    yield repo, root


@pytest.mark.parametrize("operation", ["prepare", "restore"])
@pytest.mark.parametrize("branch_elsewhere", [False, True])
def test_recovery_preserves_nonempty_unregistered_path(
    isolated_worktrees: tuple[Path, Path], branch_elsewhere: bool, operation: str
) -> None:
    repo, root = isolated_worktrees
    durable_id = "orch_interrupted"
    destination = root / repo.name / durable_id
    destination.mkdir(parents=True)
    saved_file = destination / "user-work.txt"
    saved_file.write_bytes(b"work that is not in Git\x00\xff\n")
    if branch_elsewhere:
        _git(repo, "worktree", "add", "-q", "-b", f"ooo/{durable_id}", str(root / "elsewhere"))

    workspace = None
    try:
        with pytest.raises(worktree.WorktreeError):
            if operation == "restore":
                workspace = worktree.restore_task_workspace(
                    durable_id, None, fallback_source_cwd=repo
                )
            else:
                workspace = worktree.prepare_task_workspace(repo, durable_id)
        assert saved_file.read_bytes() == b"work that is not in Git\x00\xff\n"
        assert not (root / ".locks" / repo.name / f"{durable_id}.json").exists()
        assert not (destination / ".git").exists()
    finally:
        worktree.release_task_workspace(workspace, cleanup=False)


def test_prepare_reuses_empty_unregistered_directory(
    isolated_worktrees: tuple[Path, Path],
) -> None:
    repo, root = isolated_worktrees
    destination = root / repo.name / "orch_empty"
    destination.mkdir(parents=True)
    workspace = worktree.prepare_task_workspace(repo, "orch_empty")
    try:
        assert Path(workspace.worktree_path) == destination
        assert (destination / "tracked.txt").read_text(encoding="utf-8") == "source\n"
    finally:
        worktree.release_task_workspace(workspace, cleanup=True)
    assert not destination.exists()
    assert not Path(workspace.lock_path).exists()
    assert _git(repo, "branch", "--list", workspace.branch) == ""


def test_prepare_recovers_registered_checkout_after_interruption(
    isolated_worktrees: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, root = isolated_worktrees
    durable_id = "orch_retry"
    original_record = worktree._record_task_provenance

    def interrupt_record(path: Path) -> None:
        original_record(path)
        raise KeyboardInterrupt("interrupted after checkout creation")

    monkeypatch.setattr(worktree, "_record_task_provenance", interrupt_record)
    with pytest.raises(KeyboardInterrupt):
        worktree.prepare_task_workspace(repo, durable_id)
    destination = root / repo.name / durable_id
    assert (destination / "tracked.txt").is_file()
    assert not (root / ".locks" / repo.name / f"{durable_id}.json").exists()

    monkeypatch.setattr(worktree, "_record_task_provenance", original_record)
    workspace = worktree.prepare_task_workspace(repo, durable_id)
    try:
        assert Path(workspace.worktree_path) == destination
        assert _git(destination, "status", "--porcelain") == ""
    finally:
        worktree.release_task_workspace(workspace, cleanup=True)
    assert not destination.exists()


@pytest.mark.parametrize("switch_args", [("-c", "personal"), ("--detach",)])
def test_release_keeps_changed_checkout_even_at_merged_tip(
    isolated_worktrees: tuple[Path, Path], switch_args: tuple[str, ...]
) -> None:
    repo, _ = isolated_worktrees
    workspace = worktree.prepare_task_workspace(repo, "orch_switched")
    checkout = Path(workspace.worktree_path)
    _git(checkout, "switch", *switch_args)
    tip = _git(repo, "rev-parse", "HEAD")

    worktree.release_task_workspace(workspace, cleanup=True)

    assert not Path(workspace.lock_path).exists()
    assert checkout.is_dir()
    assert _git(checkout, "rev-parse", "HEAD") == tip
    assert _git(repo, "rev-parse", f"refs/heads/{workspace.branch}") == tip


def test_prune_merged_checks_the_branch_even_with_a_matching_tag(
    isolated_worktrees: tuple[Path, Path],
) -> None:
    repo, _ = isolated_worktrees
    workspace = worktree.prepare_task_workspace(repo, "orch_tag")
    checkout = Path(workspace.worktree_path)
    _git(repo, "tag", workspace.branch, "main")
    _git(checkout, "commit", "--allow-empty", "-m", "unmerged")
    tip = _git(checkout, "rev-parse", "HEAD")

    worktree.release_task_workspace(workspace, cleanup=True)

    assert checkout.is_dir()
    assert _git(repo, "rev-parse", f"refs/heads/{workspace.branch}") == tip


def test_prune_merged_requires_a_verified_branch(
    isolated_worktrees: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = isolated_worktrees
    workspace = worktree.prepare_task_workspace(repo, "orch_unverified")
    monkeypatch.setattr(worktree, "_branch_exists", lambda *_: False)

    worktree.release_task_workspace(workspace, cleanup=True)

    assert not Path(workspace.lock_path).exists()
    assert Path(workspace.worktree_path).is_dir()


def test_restore_retains_dirty_work_after_interrupted_owner(
    isolated_worktrees: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _root = isolated_worktrees
    (repo / "tracked.txt").write_text("caller tracked edit\n", encoding="utf-8")
    (repo / "caller-work.bin").write_bytes(b"caller untracked work\x00\xff")
    workspace = worktree.prepare_task_workspace(repo, "orch_resume")
    persisted = worktree.TaskWorkspace.from_progress_dict(workspace.to_progress_dict())
    assert persisted is not None
    destination = Path(workspace.worktree_path)
    (destination / "tracked.txt").write_text("unfinished tracked edit\n", encoding="utf-8")
    (destination / "user-work.txt").write_bytes(b"unfinished untracked work\x00\xff")
    source_status = _git(repo, "status", "--porcelain")
    # Model an exited local owner without killing processes or changing another tree.
    monkeypatch.setattr(worktree, "_pid_is_alive", lambda _pid: False)
    restored = worktree.restore_task_workspace(workspace.durable_id, persisted)
    assert restored.lock_owner["lease_id"] != workspace.lock_owner["lease_id"]

    worktree.release_task_workspace(workspace, cleanup=True)
    assert Path(restored.lock_path).exists(), "old owner released the recovered lease"
    worktree.release_task_workspace(restored, cleanup=True)
    assert not Path(restored.lock_path).exists()
    assert (destination / "tracked.txt").read_text(encoding="utf-8") == "unfinished tracked edit\n"
    assert (destination / "user-work.txt").read_bytes() == b"unfinished untracked work\x00\xff"
    assert _git(repo, "status", "--porcelain") == source_status
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "caller tracked edit\n"
    assert (repo / "caller-work.bin").read_bytes() == b"caller untracked work\x00\xff"
    assert worktree.cleanup_task_workspace(restored, policy="prune-merged") is False
