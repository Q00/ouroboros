"""The same Vibe executable must be selected in health, update and actual launch."""

import os
from pathlib import Path
import sys

import pytest

from ouroboros.cli.commands.status import _check_runtime_backend
from ouroboros.cli.commands.update import _runtime_executable_identity
from ouroboros.config.loader import get_vibe_cli_path
from ouroboros.core.errors import ConfigError


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
@pytest.mark.parametrize("consumer", ["health", "update"])
@pytest.mark.parametrize("style", ["dot", "relative", "absolute", "name", "home"])
def test_same_selection_across_commands(tmp_path, monkeypatch, consumer, style):
    project = tmp_path / "project"
    fallback = tmp_path / "fallback"
    for root in project, fallback:
        root.mkdir()
        path = root / "vibe"
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
    monkeypatch.chdir(project)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(fallback))
    monkeypatch.setenv("OUROBOROS_AGENT_RUNTIME", "vibe")
    override = {
        "dot": "./vibe",
        "relative": "../project/vibe",
        "absolute": str(project / "vibe"),
        "name": "vibe",
        "home": "~/project/vibe",
    }[style]
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", override)
    expected = (fallback if style == "name" else project) / "vibe"
    assert os.path.samefile(get_vibe_cli_path(), expected)
    if consumer == "health":
        row = _check_runtime_backend({})
        assert row["status"] == "ok"
        observed = row["detail"].removeprefix("vibe: ")
    else:
        observed, key = _runtime_executable_identity("vibe", None)
        assert key == "OUROBOROS_VIBE_CLI_PATH"
        assert Path(observed).is_absolute()
    assert os.path.samefile(observed, expected)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
def test_update_rejects_missing_explicit_vibe_even_with_path_match(tmp_path, monkeypatch):
    fallback = tmp_path / "bin"
    fallback.mkdir()
    (fallback / "vibe").touch(mode=0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(fallback))
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", "./vibe")
    with pytest.raises(ConfigError, match="not runnable"):
        _runtime_executable_identity("vibe", None)
