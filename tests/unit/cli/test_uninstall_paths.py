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


@pytest.mark.parametrize("home_link", [False, True], ids=["project-link", "home-link"])
@pytest.mark.parametrize("route", ["skill", "parent", "chain", "parents"])
@pytest.mark.parametrize("mode", ["keep", "remove", "denied"])
def test_shared_routes_survive_retention_and_failure(
    tmp_path: Path, home_link: bool, route: str, mode: str
) -> None:
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    alias, real = (home, project) if home_link else (project, home)
    real.mkdir()
    (real / "state").write_bytes(b"saved")
    skill = Path.home() / ".codex/skills/ouroboros"
    bridge = tmp_path / "opencode/plugins/ouroboros-bridge"
    chain = [skill, bridge] if route in {"chain", "parents"} else [skill]
    nested = route in {"parent", "parents"}
    target = real
    for directory in chain:
        hop = directory / "route" if nested else directory
        _link(hop, target)
        target = hop
    _link(alias, target)
    # The rule is independent even when the skill's parent has to survive.
    rule = Path.home() / ".codex/rules/ouroboros.md"
    rule.parent.mkdir()
    rule.write_bytes(b"independent")

    runner = CliRunner()
    flags = ["--keep-data"] if mode == "keep" else []
    preview = runner.invoke(app, [*flags, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert home.samefile(project) and rule.is_file()
    assert ("Data directory" in preview.output) == (mode != "keep")
    assert ("Codex skill" in preview.output) == (not nested and mode != "keep")
    assert ("OpenCode bridge plugin" in preview.output) == (bridge in chain and mode != "keep")

    removed = []
    rmtree = shutil.rmtree

    def remove(path: Path) -> None:
        removed.append(path)
        if mode == "denied" and path == real:
            raise PermissionError("busy")
        rmtree(path)

    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree", side_effect=remove):
        result = runner.invoke(app, [*flags, "--yes"])
    assert result.exit_code == (1 if mode == "denied" else 0), result.output
    assert not rule.exists()
    if mode == "remove":
        assert removed[0] == real
        assert removed.count(real) == 1
        assert not any(os.path.lexists(path) for path in [home, project, *chain])
    else:
        assert removed == ([] if mode == "keep" else [real])
        assert home.samefile(project)
        assert (alias / "state").read_bytes() == b"saved"


@pytest.mark.parametrize("layout", ["nested", "from-home", "two-links"])
@pytest.mark.parametrize("denied", [False, True])
def test_managed_tree_covering_shared_data(layout: str, denied: bool) -> None:
    skill = Path.home() / ".codex/skills/ouroboros"
    home = Path.home() / ".ouroboros"
    cwd = {"nested": skill, "from-home": Path.home(), "two-links": Path.cwd()}[layout]
    project = cwd / ".ouroboros"
    target = project if layout == "nested" else skill
    target.mkdir(parents=True)
    _link(home, target)
    if layout == "two-links":
        _link(project, target)
    assert home.samefile(project)
    with (
        patch.object(Path, "cwd", return_value=cwd),
        patch("ouroboros.cli.commands.uninstall.shutil.rmtree", wraps=shutil.rmtree) as remove,
    ):
        if denied:
            remove.side_effect = PermissionError("busy")
        result = CliRunner().invoke(app, ["--yes"])
    assert result.exit_code == (1 if denied else 0), result.output
    remove.assert_called_once_with(skill)
    if denied:
        assert home.samefile(project)
    else:
        assert not any(os.path.lexists(path) for path in (home, project, skill))


@pytest.mark.parametrize("owner", ["skill", "bridge"])
@pytest.mark.parametrize("route", ["common", "one-sided", "nested"])
@pytest.mark.parametrize("mode", ["keep", "remove", "data-failure", "parent-failure"])
def test_partial_removal_with_a_route_inside_the_cover(
    tmp_path: Path, owner: str, route: str, mode: str
) -> None:
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    cover = (
        Path.home() / ".codex/skills/ouroboros"
        if owner == "skill"
        else tmp_path / "opencode/plugins/ouroboros-bridge"
    )
    saved = cover / "saved"
    saved.mkdir(parents=True)
    marker = saved / "state"
    marker.write_bytes(b"survivor")
    first = saved / "first"
    first.touch()
    hop = cover / "hop"
    _link(hop, saved)
    if route == "nested":
        _link(cover / "sub/entry", hop)
        _link(home, cover / "sub/entry")
    else:
        _link(home, saved if route == "one-sided" else hop)
    _link(project, hop)
    rule = Path.home() / ".codex/rules/ouroboros.md"
    rule.parent.mkdir(parents=True)
    rule.touch()

    # Force the unsafe traversal order independently of readdir order or UID.
    attempts = []
    rmtree = shutil.rmtree

    def remove(path: Path) -> None:
        attempts.append(path)
        if mode == "data-failure":
            if path == cover and os.path.lexists(hop):
                if hop.is_junction():
                    hop.rmdir()
                else:
                    hop.unlink()
            first.unlink(missing_ok=True)
            raise PermissionError("cannot delete state")
        if mode == "parent-failure" and path == cover:
            raise PermissionError("cannot delete parent")
        rmtree(path)

    flags = ["--keep-data"] if mode == "keep" else []
    runner = CliRunner()
    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree", side_effect=remove):
        preview = runner.invoke(app, [*flags, "--dry-run"])
        assert preview.exit_code == 0, preview.output
        assert not attempts and home.samefile(project) and rule.exists() and first.exists()
        result = runner.invoke(app, [*flags, "--yes"])

    assert result.exit_code == int(mode.endswith("failure")), result.output
    assert ("partially removed" in result.output) == mode.endswith("failure")
    assert not rule.exists()
    if mode in {"keep", "data-failure"}:
        assert attempts == ([] if mode == "keep" else [saved])
        assert home.samefile(saved) and project.samefile(saved)
        assert marker.read_bytes() == b"survivor"
        assert first.exists() == (mode == "keep")
    else:
        assert attempts == [saved, cover]
        assert not saved.exists()
        assert cover.exists() == (mode == "parent-failure")
        assert not os.path.lexists(home) and not os.path.lexists(project)


@pytest.mark.parametrize("split", [False, True])
def test_failure_skips_targets_inside_the_attempted_tree(
    monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    skill = Path.home() / ".codex/skills/ouroboros"
    saved = skill / "saved"
    saved.mkdir(parents=True)
    bridge = skill / "plugins/ouroboros-bridge"
    bridge.mkdir(parents=True)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(skill))
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    if split:
        _link(skill / "hop", saved)
    _link(home, skill / "hop" if split else saved)
    _link(project, saved)
    attempts = []
    rmtree = shutil.rmtree

    def remove(path: Path) -> None:
        attempts.append(path)
        if path == bridge:
            rmtree(path)
            return
        raise PermissionError("busy")

    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree", side_effect=remove):
        result = CliRunner().invoke(app, ["--yes"])
    assert result.exit_code == 1, result.output
    # The bridge is independent only if the failed operation was confined to saved.
    assert attempts == ([saved, bridge] if split else [skill])
    assert bridge.exists() == (not split)
    assert home.samefile(saved) and project.samefile(saved)


@pytest.mark.parametrize("internal_hop", [False, True])
def test_shared_destination_outside_a_managed_cover_is_never_deleted(
    tmp_path: Path, internal_hop: bool
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    marker = external / "state"
    marker.write_bytes(b"unmanaged")
    skill = Path.home() / ".codex/skills/ouroboros"
    skill.mkdir(parents=True)
    hop = (external if internal_hop else skill) / "hop"
    _link(hop, external)
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    _link(home, hop)
    _link(project, hop)
    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree", wraps=shutil.rmtree) as remove:
        result = CliRunner().invoke(app, ["--yes"])
    assert result.exit_code == 0, result.output
    remove.assert_called_once_with(skill)
    assert marker.read_bytes() == b"unmanaged"
    assert os.path.lexists(hop) == internal_hop
    assert not any(os.path.lexists(path) for path in (home, project, skill))


@pytest.mark.parametrize("nested", [False, True])
def test_shared_data_containing_its_own_access_link_is_reported(nested: bool) -> None:
    skill = Path.home() / ".codex/skills/ouroboros"
    saved = skill / "saved" if nested else skill
    saved.mkdir(parents=True)
    hop = saved / "hop"
    _link(hop, saved)
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    _link(home, hop)
    _link(project, hop)
    rule = Path.home() / ".codex/rules/ouroboros.md"
    rule.parent.mkdir()
    rule.touch()
    runner = CliRunner()
    with patch("ouroboros.cli.commands.uninstall.shutil.rmtree") as remove:
        preview = runner.invoke(app, ["--dry-run"])
        assert preview.exit_code == 0 and "Manual cleanup" in preview.output
        assert rule.exists()
        result = runner.invoke(app, ["--yes"])
    assert result.exit_code == 1 and "partially removed" in result.output
    remove.assert_not_called()
    assert home.samefile(saved) and project.samefile(saved)
    assert not rule.exists()


@pytest.mark.parametrize("invalid", [False, True], ids=["write-failure", "malformed"])
def test_retained_config_keeps_shared_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: bool
) -> None:
    home = Path.home() / ".ouroboros"
    project = Path.cwd() / ".ouroboros"
    skill = Path.home() / ".codex/skills/ouroboros"
    bridge = home / "plugins/ouroboros-bridge"
    bridge.mkdir(parents=True)
    _link(skill, home)
    _link(project, skill)
    config = tmp_path / "opencode.json"
    original = b"{" if invalid else json.dumps({"plugins": [str(bridge)]}).encode()
    config.write_bytes(original)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(home))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config))
    with patch(
        "ouroboros.cli.commands.uninstall._write_opencode_uninstall_config", return_value=False
    ):
        result = CliRunner().invoke(app, ["--yes"])
    assert result.exit_code == 1, result.output
    assert config.read_bytes() == original and bridge.is_dir()
    assert home.samefile(project)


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
