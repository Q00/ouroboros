"""The project folder's git state, and preparing a folder for a hand-off."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ouroboros.gui import workspace


@pytest.fixture(autouse=True)
def no_ambient_git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No identity from the machine running the tests: an empty global config, no system one."""
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
        "GIT_DIR",
        "GIT_WORK_TREE",
    ):
        monkeypatch.delenv(name, raising=False)
    return config


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


def _commit(cwd: Path, message: str = "init") -> None:
    _git(cwd, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)


def _folder(tmp_path: Path, name: str = "project") -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


def test_states_are_read_without_changing_the_folder(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    assert workspace.git_state(str(folder)).kind == "not_repo"
    assert list(folder.iterdir()) == []  # reading created nothing
    _git(folder, "init", "-q")
    assert workspace.git_state(str(folder)).kind == "no_commits"
    (folder / "a.txt").write_text("a")
    _git(folder, "add", "a.txt")
    _commit(folder)
    assert workspace.git_state(str(folder)).kind == "ready"


@pytest.fixture
def legacy_code_page(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Decode text output as CP949 unless the console names an encoding, as Korean Windows does.

    The real git still runs, so this also covers hosts whose own locale is
    UTF-8. Returns the encoding each call asked for.
    """
    real = subprocess.run
    requested: list[object] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        requested.append(kwargs.get("encoding"))
        return real(argv, **{"encoding": "cp949", **kwargs})  # type: ignore[call-overload]

    monkeypatch.setattr(
        workspace,
        "subprocess",
        SimpleNamespace(
            run=run, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired
        ),
    )
    return requested


@pytest.mark.parametrize("name", ["project", "문서", "한글", "My 프로젝트"])
def test_states_do_not_depend_on_the_code_page(
    tmp_path: Path, legacy_code_page: list[object], name: str
) -> None:
    folder = _folder(tmp_path, name)
    _git(folder, "init", "-q")
    assert workspace.git_state(str(folder)).kind == "no_commits"
    (folder / "a.txt").write_text("a")
    _git(folder, "add", "a.txt")
    _commit(folder)

    state = workspace.git_state(str(folder))

    assert state.kind == "ready"
    assert workspace.workspace_problem(state) is None  # a hand-off may start here
    assert set(legacy_code_page) == {"utf-8"}


@pytest.mark.usefixtures("legacy_code_page")
def test_a_broken_git_entry_under_a_korean_path_is_still_unreadable(tmp_path: Path) -> None:
    parent = _folder(tmp_path, "문서")
    _git(parent, "init", "-q")
    folder = _folder(parent, "프로젝트")
    (folder / ".git").mkdir()  # git skips it and resolves the parent repository

    state = workspace.git_state(str(folder))

    assert state.kind == "unreadable"
    assert state.detail == f"{folder.resolve() / '.git'} is not a git repository git can use."


@pytest.mark.parametrize("name", ["문서", "한글"])
def test_git_state_under_a_korean_path_with_a_cp949_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    folder = _folder(tmp_path, name)
    _git(folder, "init", "-q")
    # Exercise real Git pipes with the Korean Windows default even on UTF-8 hosts.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp949")

    assert workspace.git_state(str(folder)).kind == "no_commits"
    assert workspace.prepare_git(str(folder)) == "committed"
    assert workspace.git_state(str(folder)).kind == "ready"


@pytest.mark.skipif(sys.platform != "linux", reason="requires byte-oriented filenames")
def test_git_state_preserves_non_utf8_root_bytes(tmp_path: Path) -> None:
    folder = _folder(tmp_path, os.fsdecode(b"repo-\xff"))
    _git(folder, "init", "-q")

    assert workspace.git_state(str(folder)).kind == "no_commits"


def test_a_plain_folder_becomes_a_repository_with_one_empty_commit(
    tmp_path: Path, no_ambient_git_identity: Path
) -> None:
    folder = _folder(tmp_path)
    (folder / "notes.txt").write_text("mine")

    assert workspace.prepare_git(str(folder)) == "initialized"

    assert workspace.git_state(str(folder)).kind == "ready"
    log = _git(folder, "log", "--format=%an <%ae>|%s").strip().splitlines()
    # No identity resolved: the fallback, on that one commit.
    assert log == ["Ouroboros <ouroboros@localhost>|Start Ouroboros project"]
    assert _git(folder, "show", "--name-only", "--format=", "HEAD").strip() == ""
    assert _git(folder, "status", "--porcelain").strip() == "?? notes.txt"
    # The fallback identity was never written to any git config.
    local = subprocess.run(
        ["git", "-C", str(folder), "config", "--local", "--get", "user.email"],
        capture_output=True,
        text=True,
    )
    assert local.returncode == 1
    assert no_ambient_git_identity.read_text(encoding="utf-8") == ""


def test_the_users_own_identity_is_kept(tmp_path: Path, no_ambient_git_identity: Path) -> None:
    no_ambient_git_identity.write_text(
        "[user]\n\tname = Dev\n\temail = dev@example.invalid\n", encoding="utf-8"
    )
    folder = _folder(tmp_path)
    assert workspace.prepare_git(str(folder)) == "initialized"
    assert _git(folder, "log", "--format=%an <%ae>").strip() == "Dev <dev@example.invalid>"


def test_only_the_missing_identity_key_falls_back(
    tmp_path: Path, no_ambient_git_identity: Path
) -> None:
    no_ambient_git_identity.write_text("[user]\n\temail = dev@example.invalid\n", encoding="utf-8")
    folder = _folder(tmp_path)
    workspace.prepare_git(str(folder))
    assert _git(folder, "log", "--format=%an <%ae>").strip() == "Ouroboros <dev@example.invalid>"


def test_a_repository_without_commits_gets_an_empty_commit_and_keeps_what_is_staged(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    (folder / "staged.txt").write_text("staged")
    _git(folder, "add", "staged.txt")

    assert workspace.prepare_git(str(folder)) == "committed"

    assert _git(folder, "show", "--name-only", "--format=", "HEAD").strip() == ""
    assert _git(folder, "status", "--porcelain").strip() == "A  staged.txt"


def test_a_repository_with_commits_is_never_touched(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    (folder / "a.txt").write_text("a")
    _git(folder, "add", "a.txt")
    _commit(folder)
    (folder / "a.txt").write_text("changed")
    head = _git(folder, "rev-parse", "HEAD")
    status = _git(folder, "status", "--porcelain")

    assert workspace.prepare_git(str(folder)) == "unchanged"

    assert _git(folder, "rev-parse", "HEAD") == head
    assert _git(folder, "status", "--porcelain") == status


def test_a_repository_git_cannot_read_is_never_initialized_over(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    (folder / ".git").write_text("gitdir: /nonexistent/elsewhere\n")

    state = workspace.git_state(str(folder))
    assert state.kind == "unreadable"
    assert not state.needs_prepare
    with pytest.raises(workspace.GitPrepareError, match="cannot use this folder"):
        workspace.prepare_git(str(folder))
    assert (folder / ".git").is_file()  # still the file: no `git init` ran


def _broken_git_entry(folder: Path, kind: str) -> None:
    if kind == "dangling_symlink":
        (folder / ".git").symlink_to("/nonexistent/ouroboros-gitdir")
    elif kind == "missing_gitdir_file":
        (folder / ".git").write_text("gitdir: /nonexistent/ouroboros-gitdir\n")
    else:  # an empty directory git does not recognize
        (folder / ".git").mkdir()


def _git_entry_kind(path: Path) -> str:
    entry = path / ".git"
    if entry.is_symlink():
        return f"symlink->{entry.readlink()}"
    if entry.is_file():
        return f"file:{entry.read_text()}"
    return f"dir:{sorted(child.name for child in entry.iterdir())}"


@pytest.mark.parametrize("kind", ["dangling_symlink", "missing_gitdir_file", "empty_dir"])
@pytest.mark.parametrize("inside_a_repository", [False, True])
def test_a_git_entry_git_cannot_use_is_unreadable_and_never_initialized(
    tmp_path: Path, kind: str, inside_a_repository: bool
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    if inside_a_repository:
        # git silently falls back to this repository for a .git entry it skips.
        _git(parent, "init", "-q")
        _commit_empty = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        _git(parent, *_commit_empty, "commit", "-q", "--allow-empty", "-m", "init")
        head = _git(parent, "rev-parse", "HEAD")
    folder = parent / "project"
    folder.mkdir()
    _broken_git_entry(folder, kind)
    before = _git_entry_kind(folder)

    state = workspace.git_state(str(folder))

    assert state.kind == "unreadable"
    assert not state.needs_prepare
    with pytest.raises(workspace.GitPrepareError, match="cannot use this folder"):
        workspace.prepare_git(str(folder))
    assert _git_entry_kind(folder) == before  # no `git init` ran over it
    assert workspace.folder_changes(str(folder)) is None
    if inside_a_repository:
        assert _git(parent, "rev-parse", "HEAD") == head  # nothing committed above it


def test_a_readable_git_file_is_not_mistaken_for_a_broken_one(tmp_path: Path) -> None:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(
        main,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@x.invalid",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "i",
    )
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", str(linked))  # its .git is a file
    assert (linked / ".git").is_file()
    assert workspace.git_state(str(linked)).kind == "ready"
    sub = linked / "pkg"
    sub.mkdir()
    assert workspace.git_state(str(sub)).kind == "ready"


def test_a_failed_commit_is_reported_not_hidden(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    hook = folder / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho refused by hook >&2\nexit 1\n")
    hook.chmod(0o755)

    with pytest.raises(workspace.GitPrepareError, match="git commit failed: refused by hook"):
        workspace.prepare_git(str(folder))
    assert workspace.git_state(str(folder)).kind == "no_commits"


def test_a_git_that_hangs_is_bounded_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    real = workspace._git

    def hanging(cwd: str, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "commit" in args:
            assert kwargs["timeout"] == workspace._COMMIT_TIMEOUT
            raise subprocess.TimeoutExpired(["git", *args], workspace._COMMIT_TIMEOUT)
        return real(cwd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(workspace, "_git", hanging)
    with pytest.raises(workspace.GitPrepareError, match="did not finish within 20 seconds"):
        workspace.prepare_git(str(folder))


def test_folder_changes_lists_every_path_git_status_reports(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    assert workspace.folder_changes(str(folder)) is None
    _git(folder, "init", "-q")
    _commit_empty = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    _git(folder, *_commit_empty, "commit", "-q", "--allow-empty", "-m", "init")
    (folder / "palindrome.py").write_text("x")
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "p.cpython-312.pyc").write_bytes(b"")

    changes = workspace.folder_changes(str(folder))
    # Nothing is hidden: bytecode is a change git reports, and it is counted,
    # in its own group so the project's count is the project's.
    assert changes == workspace.FolderChanges(("palindrome.py",), 1, ("__pycache__/",), 1)


def test_ouroboros_state_and_bytecode_are_grouped_apart_and_still_counted(
    tmp_path: Path,
) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    (folder / "tests").mkdir()
    (folder / "tests" / "test_md2csv.py").write_text("x")
    _git(folder, "add", "tests")
    _commit(folder, "t")
    (folder / "md2csv.py").write_text("x")
    (folder / "tests" / "test_md2csv.py").write_text("y")
    (folder / ".ouroboros").mkdir()
    (folder / ".ouroboros" / "state.json").write_text("{}")
    (folder / "tests" / "__pycache__").mkdir()
    (folder / "tests" / "__pycache__" / "t.cpython-312.pyc").write_bytes(b"")

    changes = workspace.folder_changes(str(folder))

    assert changes == workspace.FolderChanges(
        ("tests/test_md2csv.py", "md2csv.py"), 2, (".ouroboros/", "tests/__pycache__/"), 2
    )
    # Every path git reports is in exactly one group.
    assert changes.count + changes.internal_count == len(
        workspace.status_paths(_git(folder, "status", "--porcelain"))
    )


def test_a_bytecode_path_is_shown_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    real = workspace._git

    def status(cwd: str, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("status",):
            return subprocess.CompletedProcess(args, 0, "?? __pycache__/custom.pyc\n", "")
        return real(cwd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(workspace, "_git", status)
    changes = workspace.folder_changes(str(folder))
    assert changes == workspace.FolderChanges((), 0, ("__pycache__/custom.pyc",), 1)


@pytest.mark.parametrize(
    ("path", "internal"),
    [
        (".ouroboros/", True),
        (".ouroboros/seeds/seed.yaml", True),
        ("app/.ouroboros/", True),
        ("__pycache__/", True),
        ("src/pkg/__pycache__/m.cpython-312.pyc", True),
        ("stray.pyc", True),
        ("old.pyo", True),
        ('"__pycache__/caf\\303\\251.pyc"', True),
        ("src/m.py -> __pycache__/m.pyc", True),
        ("__pycache__/m.pyc -> src/m.py", False),
        ("md2csv.py", False),
        ("tests/", False),
        (".ouroboros.md", False),
        ("docs/pycache.md", False),
        ("ouroboros/", False),
        ("", False),
    ],
)
def test_internal_paths_are_ouroboros_state_and_python_bytecode_only(
    path: str, internal: bool
) -> None:
    assert workspace.is_internal_path(path) is internal


def test_split_changes_keeps_git_order_and_bounds_each_group() -> None:
    project = [f"f{index:03}.py" for index in range(workspace.MAX_FILES + 3)]
    internal = [f"pkg{index}/__pycache__/" for index in range(workspace.MAX_FILES + 2)]
    mixed = [item for pair in zip(project, internal, strict=False) for item in pair] + project[
        len(internal) :
    ]

    changes = workspace.split_changes(mixed)

    assert changes.files == tuple(project[: workspace.MAX_FILES])
    assert changes.count == len(project)
    assert changes.internal == tuple(internal[: workspace.MAX_FILES])
    assert changes.internal_count == len(internal)


def test_status_paths_keeps_every_line_in_git_order() -> None:
    porcelain = " M b.py\n?? __pycache__/\nR  old.py -> new.py\n?? a.pyc\n"
    assert workspace.status_paths(porcelain) == [
        "b.py",
        "__pycache__/",
        "old.py -> new.py",
        "a.pyc",
    ]


def test_folder_changes_is_bounded_but_counts_everything(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _git(folder, "init", "-q")
    for index in range(workspace.MAX_FILES + 5):
        (folder / f"f{index:03}.txt").write_text("x")
    changes = workspace.folder_changes(str(folder))
    assert changes is not None
    assert len(changes.files) == workspace.MAX_FILES
    assert changes.count == workspace.MAX_FILES + 5
