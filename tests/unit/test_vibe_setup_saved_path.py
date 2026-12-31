"""Set up Vibe once, then re-read it after moving the working directory."""

import os
from pathlib import Path
import sys

import pytest
from typer.testing import CliRunner
import yaml

from ouroboros.cli.main import app
from ouroboros.config.loader import get_vibe_cli_path


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
@pytest.mark.parametrize("source", ["cwd", "subdir", "path", "absolute", "symlink"])
def test_vibe_saved_executable_survives_a_new_directory(tmp_path, monkeypatch, source):
    here = tmp_path / "workspace"
    here.mkdir()
    config = tmp_path / ".ouroboros"
    config.mkdir()
    other = tmp_path / "elsewhere"
    other.mkdir()
    tools = here / "tools"
    tools.mkdir()
    selected = here / "vibe" if source == "cwd" else tools / "vibe"
    sibling = other / "vibe"
    for p in selected, sibling:
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o700)
    if source == "symlink":
        named = here / "linked-vibe"
        named.symlink_to(selected)
        selected = named
    monkeypatch.chdir(here)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", ("tools" + os.pathsep if source == "path" else "") + str(other))
    monkeypatch.delenv("OUROBOROS_VIBE_CLI_PATH", raising=False)
    if source != "path":
        name = str(selected) if source == "absolute" else "./" + str(selected.relative_to(here))
        monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", name)
    result = CliRunner().invoke(
        app, ["setup", "--runtime", "vibe", "--llm-backend", "codex", "--non-interactive"]
    )
    assert result.exit_code == 0, result.output
    settings = yaml.safe_load((config / "config.yaml").read_text())
    assert settings["llm"]["backend"] == "codex"
    assert settings["orchestrator"]["runtime_backend"] == "vibe"
    saved = settings["orchestrator"]["vibe_cli_path"]
    monkeypatch.delenv("OUROBOROS_VIBE_CLI_PATH", raising=False)
    monkeypatch.setenv("PATH", str(other))
    monkeypatch.chdir(other)
    assert get_vibe_cli_path() == str(selected), saved
    assert Path(saved).is_absolute() and saved == str(selected)
