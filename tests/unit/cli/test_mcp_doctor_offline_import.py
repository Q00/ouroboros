"""The local doctor probe must not fetch LiteLLM's remote cost map."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from ouroboros.cli.commands.mcp_doctor import check_litellm_import


def _fake_litellm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    package = tmp_path / "litellm"
    package.mkdir()
    (package / "__init__.py").write_text(code, encoding="utf-8")
    original_run = subprocess.run

    def run_with_fake_package(args, **kwargs):
        assert args[1] == "-I"
        assert "DOCTOR_TEST_SECRET" not in kwargs["env"]
        args = list(args)
        args[-1] = f"import sys; sys.path.insert(0, {str(tmp_path)!r})\n" + args[-1]
        return original_run(args, **kwargs)

    monkeypatch.setenv("DOCTOR_TEST_SECRET", "test-only")
    monkeypatch.setattr(subprocess, "run", run_with_fake_package)


def test_offline_check_imports_with_local_map_without_changing_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_litellm(
        tmp_path,
        monkeypatch,
        "import os\nassert os.environ['LITELLM_LOCAL_MODEL_COST_MAP'] == 'True'\n",
    )
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "False")
    assert check_litellm_import(offline=True).status == "pass"
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "False"


def test_offline_check_rejects_import_that_opens_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_litellm(tmp_path, monkeypatch, "import socket\nsocket.socket()\n")
    assert check_litellm_import(offline=True).status == "warn"
