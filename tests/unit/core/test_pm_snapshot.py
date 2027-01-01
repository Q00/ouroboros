"""Tests for persistent PM brownfield snapshot worktrees."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from ouroboros.core.pm_snapshot import _resolve_repo_root, refresh_pm_snapshot_worktrees


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, name: str, content: str, message: str) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", message)


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _commit(repo, "a.txt", "v1\n", "initial")


def _make_remote_and_stale_clone(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create upstream repo, bare remote, and a local clone that goes stale.

    After cloning ``local``, the upstream pushes a second commit to the
    remote, so ``local`` is one commit behind ``origin/main``.
    """
    upstream = tmp_path / "upstream"
    _init_repo(upstream)

    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(upstream), str(remote))
    _git(upstream, "remote", "add", "origin", str(remote))

    local = tmp_path / "local"
    _git(tmp_path, "clone", str(remote), str(local))
    _git(local, "config", "user.email", "test@example.com")
    _git(local, "config", "user.name", "Test User")

    # Remote advances after the clone — local main is now stale.
    _commit(upstream, "a.txt", "v2\n", "second")
    _git(upstream, "push", "origin", "main")
    return upstream, remote, local


def _patched_env(tmp_path: Path):
    return (
        patch(
            "ouroboros.core.pm_snapshot.snapshot_root",
            return_value=tmp_path / "snapshots",
        ),
        patch("ouroboros.core.pm_snapshot.pm_snapshots_enabled", return_value=True),
    )


class TestRefreshPMSnapshotWorktrees:
    def test_disabled_returns_repos_unchanged(self, tmp_path: Path) -> None:
        repos = [{"path": str(tmp_path), "name": "x"}]
        with patch("ouroboros.core.pm_snapshot.pm_snapshots_enabled", return_value=False):
            assert refresh_pm_snapshot_worktrees(repos) == repos

    def test_non_git_path_falls_back_to_original(self, tmp_path: Path) -> None:
        plain = tmp_path / "not-a-repo"
        plain.mkdir()
        repos = [{"path": str(plain), "name": "plain"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with root_patch, enabled_patch:
            result = refresh_pm_snapshot_worktrees(repos)
        assert result == repos

    def test_missing_path_key_is_passed_through(self, tmp_path: Path) -> None:
        repos = [{"name": "no-path"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with root_patch, enabled_patch:
            assert refresh_pm_snapshot_worktrees(repos) == repos

    def test_filesystem_error_falls_back_to_original(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repos = [{"path": str(repo), "name": "repo"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with (
            root_patch,
            enabled_patch,
            patch("ouroboros.core.pm_snapshot._resolve_repo_root", return_value=repo),
            patch("ouroboros.core.pm_snapshot._refresh_one", side_effect=OSError("disk full")),
        ):
            assert refresh_pm_snapshot_worktrees(repos) == repos

    def test_refresh_uses_stable_per_repo_lock(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        snapshot = tmp_path / "snapshots" / "repo-snapshot"
        lock_paths: list[Path] = []

        @contextmanager
        def capture_lock(path: Path) -> Iterator[None]:
            lock_paths.append(path)
            yield

        repos = [{"path": str(repo), "name": "repo"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with (
            root_patch,
            enabled_patch,
            patch("ouroboros.core.pm_snapshot._resolve_repo_root", return_value=repo),
            patch("ouroboros.core.pm_snapshot._refresh_one", return_value=snapshot),
            patch("ouroboros.core.pm_snapshot.file_lock", side_effect=capture_lock),
        ):
            result = refresh_pm_snapshot_worktrees(repos)

        assert result[0]["path"] == str(snapshot)
        assert len(lock_paths) == 1
        assert lock_paths[0].parent == tmp_path / "snapshots" / ".locks"

    def test_creates_snapshot_pinned_to_remote_main(self, tmp_path: Path) -> None:
        """A stale local clone must snapshot origin/main, not local HEAD."""
        _, _, local = _make_remote_and_stale_clone(tmp_path)
        assert (local / "a.txt").read_text() == "v1\n"  # local is stale

        repos = [{"path": str(local), "name": "local", "role": "main"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with root_patch, enabled_patch:
            result = refresh_pm_snapshot_worktrees(repos)

        entry = result[0]
        snapshot = Path(entry["path"])
        assert snapshot != local
        assert entry["source_path"] == str(local)
        assert entry["name"] == "local"
        assert entry["role"] == "main"
        # Snapshot carries the remote's newer commit …
        assert (snapshot / "a.txt").read_text() == "v2\n"
        # … while the developer's checkout stays untouched.
        assert (local / "a.txt").read_text() == "v1\n"

    def test_refresh_reuses_existing_worktree(self, tmp_path: Path) -> None:
        upstream, _, local = _make_remote_and_stale_clone(tmp_path)
        repos = [{"path": str(local), "name": "local"}]
        root_patch, enabled_patch = _patched_env(tmp_path)

        with root_patch, enabled_patch:
            first = refresh_pm_snapshot_worktrees(repos)
        snapshot = Path(first[0]["path"])
        assert (snapshot / "a.txt").read_text() == "v2\n"

        # Remote advances again; snapshot also accumulates local noise.
        _commit(upstream, "a.txt", "v3\n", "third")
        _git(upstream, "push", "origin", "main")
        (snapshot / "a.txt").write_text("dirty\n", encoding="utf-8")
        (snapshot / "untracked.txt").write_text("junk\n", encoding="utf-8")

        with root_patch, enabled_patch:
            second = refresh_pm_snapshot_worktrees(repos)

        assert Path(second[0]["path"]) == snapshot  # same worktree, no re-create
        assert (snapshot / "a.txt").read_text() == "v3\n"
        assert not (snapshot / "untracked.txt").exists()
        # Only one snapshot dir exists for the repo.
        entries = [
            p for p in (tmp_path / "snapshots").iterdir() if p.is_dir() and p.name != ".locks"
        ]
        assert len(entries) == 1

    def test_repo_without_remote_snapshots_local_head(self, tmp_path: Path) -> None:
        repo = tmp_path / "standalone"
        _init_repo(repo)

        repos = [{"path": str(repo), "name": "standalone"}]
        root_patch, enabled_patch = _patched_env(tmp_path)
        with root_patch, enabled_patch:
            result = refresh_pm_snapshot_worktrees(repos)

        snapshot = Path(result[0]["path"])
        assert snapshot != repo
        assert (snapshot / "a.txt").read_text() == "v1\n"

    def test_trailing_space_keeps_sibling_snapshots_distinct(self, tmp_path: Path) -> None:
        plain = tmp_path / "repo"
        other = tmp_path / "other"
        _init_repo(plain)
        _init_repo(other)
        _commit(other, "a.txt", "other\n", "different repository")
        # An ideographic space is a valid final character on Windows too.
        spaced = other.rename(tmp_path / "repo\u3000")
        repos = [{"path": str(spaced)}, {"path": str(plain)}]

        root_patch, enabled_patch = _patched_env(tmp_path)
        with root_patch, enabled_patch:
            result = refresh_pm_snapshot_worktrees(repos)

        assert [entry["source_path"] for entry in result] == [str(spaced), str(plain)]
        first, second = (Path(entry["path"]) for entry in result)
        assert first != second
        assert (first / "a.txt").read_text() == "other\n"
        assert (second / "a.txt").read_text() == "v1\n"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot create this directory name")
    def test_non_utf8_checkout_snapshots_and_non_repo_falls_back(self, tmp_path: Path) -> None:
        """A non-UTF-8 checkout path must snapshot, not abort the whole refresh.

        The path is renamed after init so the helpers above never decode the
        raw bytes themselves. The second entry is a non-git directory with a
        non-UTF-8 name: the documented fallback must return it unchanged.
        """
        _init_repo(tmp_path / "repo")
        raw_repo = Path(os.fsdecode(os.path.join(os.fsencode(tmp_path), b"pm-\xff-repo")))
        os.rename(tmp_path / "repo", raw_repo)
        raw_plain = Path(os.fsdecode(os.path.join(os.fsencode(tmp_path), b"pm-\xff-plain")))
        os.mkdir(raw_plain)
        repos = [
            {"path": str(raw_repo), "name": "raw"},
            {"path": str(raw_plain), "name": "plain"},
        ]
        root_patch, enabled_patch = _patched_env(tmp_path)

        with root_patch, enabled_patch:
            result = refresh_pm_snapshot_worktrees(repos)

        snapshot = Path(result[0]["path"])
        assert snapshot != raw_repo
        assert result[0]["source_path"] == str(raw_repo)
        assert (snapshot / "a.txt").read_text() == "v1\n"
        assert result[1] == repos[1]

    def test_stale_snapshot_dir_is_recreated(self, tmp_path: Path) -> None:
        """A leftover plain directory at the snapshot path is replaced."""
        _, _, local = _make_remote_and_stale_clone(tmp_path)
        repos = [{"path": str(local), "name": "local"}]
        root_patch, enabled_patch = _patched_env(tmp_path)

        with root_patch, enabled_patch:
            first = refresh_pm_snapshot_worktrees(repos)
        snapshot = Path(first[0]["path"])

        # Simulate external deletion that leaves a stale registration plus
        # a plain directory reappearing at the same path.
        _git(local, "worktree", "remove", "--force", str(snapshot))
        snapshot.mkdir()
        (snapshot / "leftover.txt").write_text("x\n", encoding="utf-8")

        with root_patch, enabled_patch:
            second = refresh_pm_snapshot_worktrees(repos)

        assert Path(second[0]["path"]) == snapshot
        assert (snapshot / "a.txt").read_text() == "v2\n"
        assert not (snapshot / "leftover.txt").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot create these directory names")
@pytest.mark.parametrize("suffix", [" ", "\r", "\n"])
def test_resolve_repo_root_preserves_trailing_whitespace(tmp_path: Path, suffix: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    renamed = repo.rename(tmp_path / f"repo{suffix}")

    assert _resolve_repo_root(renamed) == renamed.resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot create this file name")
def test_resolve_repo_root_keeps_a_path_git_reports_as_raw_bytes(tmp_path: Path) -> None:
    """A checkout path that is not valid UTF-8 must resolve, not raise.

    ``git rev-parse --show-toplevel`` prints the path verbatim, so decoding it
    with the process code page raised ``UnicodeDecodeError`` and the snapshot
    refresh fell back to the original path for that repository.
    """
    _init_repo(tmp_path / "repo")
    # Rename after init so the test helpers never decode the raw path themselves.
    repo = Path(os.fsdecode(os.path.join(os.fsencode(tmp_path), b"pm-\xff-repo")))
    os.rename(tmp_path / "repo", repo)

    assert _resolve_repo_root(repo) == repo.resolve()
