"""Health reports the Claude runtime's local SDK prerequisite."""

import importlib.util

import pytest
from typer.testing import CliRunner

from ouroboros.cli.commands import status
from ouroboros.orchestrator.adapter import ClaudeAgentAdapter


def test_health_command_exits_nonzero_when_claude_sdk_is_missing(monkeypatch, tmp_path):
    for name in ("OUROBOROS_AGENT_RUNTIME", "OUROBOROS_RUNTIME", "OUROBOROS_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(
        status,
        "_load_config",
        lambda: ({"orchestrator": {"runtime_backend": "claude"}}, tmp_path / "config.yaml"),
    )
    monkeypatch.setattr(status, "load_config", lambda _path: None)
    monkeypatch.setattr(
        status, "_check_credentials", lambda *_args: status._health_row("Credentials", "ok")
    )

    result = CliRunner().invoke(status.app, ["health"])
    assert result.exit_code == 1
    assert "Claude Agent SDK is not installed" in result.output


@pytest.mark.parametrize("cli_path", [None, "synthetic-claude"])
def test_claude_health_fails_when_runtime_preflight_lacks_sdk(monkeypatch, cli_path):
    for name in ("OUROBOROS_AGENT_RUNTIME", "OUROBOROS_RUNTIME", "OUROBOROS_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(status.shutil, "which", lambda _name: "/synthetic/claude")
    data = {"orchestrator": {"runtime_backend": "claude", "cli_path": cli_path}}

    assert ClaudeAgentAdapter.__new__(ClaudeAgentAdapter).preflight() is not None
    row = status._check_runtime_backend(data)
    assert row["status"] == "error"
    assert "Claude Agent SDK" in row["detail"]


def test_claude_default_health_accepts_available_sdk(monkeypatch):
    for name in ("OUROBOROS_AGENT_RUNTIME", "OUROBOROS_RUNTIME", "OUROBOROS_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    row = status._check_runtime_backend({"orchestrator": {"runtime_backend": "claude"}})
    assert row["status"] == "ok"
    assert "SDK default" in row["detail"]


def test_claude_health_handles_unresolvable_sdk(monkeypatch):
    for name in ("OUROBOROS_AGENT_RUNTIME", "OUROBOROS_RUNTIME", "OUROBOROS_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)

    def broken_spec(_name):
        raise ValueError("unavailable spec")

    monkeypatch.setattr(importlib.util, "find_spec", broken_spec)
    row = status._check_runtime_backend({"orchestrator": {"runtime_backend": "claude"}})
    assert row["status"] == "error"
    assert "unavailable spec" not in row["detail"]


def test_cli_worker_does_not_require_claude_sdk(monkeypatch):
    for name in ("OUROBOROS_AGENT_RUNTIME", "OUROBOROS_RUNTIME", "OUROBOROS_CLI_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(status.shutil, "which", lambda _name: "/synthetic/claude")
    row = status._check_runtime_backend({"orchestrator": {"runtime_backend": "claude_mcp"}})
    assert row["status"] == "ok"
