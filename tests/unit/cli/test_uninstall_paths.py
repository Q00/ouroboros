"""Uninstall plans for directory entries and retained OpenCode registrations."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from ouroboros.cli.commands.uninstall import app


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    assert link.samefile(target)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    project = tmp_path / "work"
    home.mkdir()
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "opencode"))
    monkeypatch.setenv("OPENCODE_CONFIG", str(home / ".ouroboros" / "opencode.json"))
    assert Path.home() == home


@pytest.mark.parametrize("layout", ["home-link", "project-link", "both-links"])
@pytest.mark.parametrize("keep", [False, True])
def test_shared_directory_entries(tmp_path: Path, layout: str, keep: bool) -> None:
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    real = {"home-link": project, "project-link": home, "both-links": tmp_path / "other"}[layout]
    real.mkdir()
    marker = real / "state"
    marker.write_bytes(b"saved")
    for path in (home, project):
        if path != real:
            _link(path, real)

    flags = ["--keep-data"] if keep else []
    runner = CliRunner()
    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree", wraps=shutil.rmtree) as remove:
        preview = runner.invoke(app, [*flags, "--dry-run"])
        assert preview.exit_code == 0, preview.output
        assert ("Data directory" in preview.output) == (not keep)
        assert home.samefile(project)
        assert marker.read_bytes() == b"saved"
        remove.assert_not_called()

        result = runner.invoke(app, [*flags, "--yes"])
        assert result.exit_code == 0, result.output
        if keep or layout == "both-links":
            remove.assert_not_called()
            assert marker.read_bytes() == b"saved"
        else:
            remove.assert_called_once_with(real)
        # exists() alone would miss a dangling link left by deleting its target.
        for path in (home, project):
            assert os.path.lexists(path) == keep


@pytest.mark.parametrize("owner", ["home", "project", "skill", "bridge"])
def test_independent_directory_link_removes_only_the_entry(tmp_path: Path, owner: str) -> None:
    link = {
        "home": Path.home() / ".ouroboros",
        "project": Path.cwd() / ".ouroboros",
        "skill": Path.home() / ".codex/skills/ouroboros",
        "bridge": tmp_path / "opencode/plugins/ouroboros-bridge",
    }[owner]
    external = tmp_path / "external"
    external.mkdir()
    marker = external / "unmanaged"
    marker.write_bytes(b"keep")
    _link(link, external)
    flags = [] if owner == "home" else ["--keep-data"]
    runner = CliRunner()
    preview = runner.invoke(app, [*flags, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "directory link" in preview.output.lower()
    assert link.samefile(external)
    result = runner.invoke(app, [*flags, "--yes"])
    assert result.exit_code == 0, result.output
    assert not os.path.lexists(link)
    assert marker.read_bytes() == b"keep"


def test_failed_shared_removal_preserves_access_through_home_link() -> None:
    project = Path.cwd() / ".ouroboros"
    project.mkdir()
    home = Path.home() / ".ouroboros"
    _link(home, project)
    with patch(
        "ouroboros.cli.commands.uninstall.shutil.rmtree", side_effect=PermissionError("busy")
    ):
        result = CliRunner().invoke(app, ["--yes"])
    assert result.exit_code == 1, result.output
    assert home.samefile(project)


def test_only_remove_an_independent_link_to_a_parent_of_kept_data() -> None:
    data = Path.home() / ".ouroboros"
    data.mkdir()
    (data / "saved").write_bytes(b"state")
    link = Path.cwd() / ".ouroboros"
    _link(link, Path.home())
    result = CliRunner().invoke(app, ["--keep-data", "--yes"])
    assert result.exit_code == 0, result.output
    assert not os.path.lexists(link)
    assert (data / "saved").read_bytes() == b"state"


def test_directory_link_removal_failure_is_reported(tmp_path: Path) -> None:
    link = Path.cwd() / ".ouroboros"
    _link(link, tmp_path / "home")
    operation = "rmdir" if link.is_junction() else "unlink"
    with patch.object(Path, operation, side_effect=PermissionError("busy")) as remove:
        result = CliRunner().invoke(app, ["--keep-data", "--yes"])
    remove.assert_called_once_with()
    assert result.exit_code == 1, result.output
    assert "partially removed" in result.output
    assert link.is_dir()


@pytest.mark.parametrize(
    "registration", ["missing", "separate", "skill", "current", "alias", "mixed"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_retained_v1_protects_only_registered_installations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registration: str, nested: bool
) -> None:
    project = Path.cwd() / ".ouroboros"
    install = project if nested else tmp_path / "opencode"
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(install))
    entry = Path("plugins/ouroboros-bridge/ouroboros-bridge.ts")
    current = install / entry
    current.parent.mkdir(parents=True)
    current.write_bytes(b"current")
    old = tmp_path / "old"
    if registration == "skill":
        old = Path.home() / ".codex/skills/ouroboros"
    if registration in {"separate", "skill"}:
        (old / entry).parent.mkdir(parents=True)
        (old / entry).write_bytes(b"old")
    elif registration == "alias":
        _link(old, install)
    elif registration == "current":
        old = install
    config = Path.home() / ".ouroboros/opencode.json"
    config.parent.mkdir()
    entries = {"plugin": [str(old / entry)]}
    if registration == "mixed":
        entries["plugins"] = [str(current.parent)]
    original = json.dumps(entries).encode()
    config.write_bytes(original)

    keep_current = registration in {"current", "alias", "mixed"}
    runner = CliRunner()
    preview = runner.invoke(app, ["--keep-data", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert ("Project config" in preview.output) == (nested and not keep_current)
    assert ("OpenCode bridge plugin" in preview.output) == (not nested and not keep_current)
    assert current.read_bytes() == b"current"
    assert config.read_bytes() == original
    result = runner.invoke(app, ["--keep-data", "--yes"])
    assert result.exit_code == 0, result.output
    assert config.read_bytes() == original
    assert current.parent.exists() == keep_current
    if nested:
        assert project.exists() == keep_current
    if registration in {"separate", "skill"}:
        assert (old / entry).read_bytes() == b"old"
    elif registration in {"current", "alias"}:
        assert (old / entry).read_bytes() == b"current"
