"""Grok and Antigravity execution must not implicitly select Claude (#3168)."""

import asyncio
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import pytest
from typer.testing import CliRunner
import yaml

from ouroboros.cli.commands import mcp, setup, status
from ouroboros.config import get_llm_backend_for_role
from ouroboros.mcp.server.adapter import create_ouroboros_server
from ouroboros.orchestrator.command_dispatcher import CodexCommandDispatcher
from ouroboros.orchestrator.runtime_factory import create_agent_runtime


@pytest.fixture(params=["grok", "antigravity"])
def runtime(request, monkeypatch):
    for key in (
        "OUROBOROS_LLM_BACKEND",
        "OUROBOROS_RUNTIME",
        "OUROBOROS_AGENT_RUNTIME",
        "OUROBOROS_GROK_CLI_PATH",
        "OUROBOROS_ANTIGRAVITY_CLI_PATH",
        "_OUROBOROS_NESTED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(setup, "_detect_runtimes", lambda: {request.param: sys.executable})
    return request.param


def configure(runtime, *args, answer=None):
    result = CliRunner().invoke(setup.app, ["--runtime", runtime, *args], input=answer)
    assert result.exit_code == 0, result.output
    return result.output


def saved():
    return yaml.safe_load((Path.home() / ".ouroboros/config.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("answer,expected", [("\n", "deferred"), ("codex\n", "codex")])
def test_interactive_choice(runtime, answer, expected):
    output = configure(runtime, answer=answer)
    assert "Completion provider" in output
    assert "semantic evaluation" in output
    assert saved()["llm"]["backend"] == expected


@pytest.mark.parametrize("provider", ["claude_code", "gemini"])
def test_explicit_mixed_selection_survives_refresh(runtime, provider):
    configure(runtime, "--non-interactive", "--llm-backend", provider)
    configure(runtime, "--non-interactive")
    assert saved()["llm"]["backend"] == provider
    assert get_llm_backend_for_role("interview") == provider
    assert get_llm_backend_for_role("semantic_evaluation", explicit_backend=runtime) == provider
    assert create_agent_runtime().llm_backend == provider


def test_health_explains_deferred_without_reading_credentials(runtime, monkeypatch):
    configure(runtime, "--non-interactive")
    credentials = Path.home() / ".ouroboros/credentials.yaml"
    credentials.write_bytes(b"\xff")
    result = CliRunner().invoke(status.app, ["health"])
    assert result.exit_code == 0, result.output
    assert f"Runtime backend: ok - {runtime}" in result.output
    detail = next(line for line in result.output.splitlines() if line.startswith("Credentials:"))
    assert "warning" in detail and "deferred" in detail
    assert "llm.backend" in detail and "OUROBOROS_LLM_BACKEND" in detail
    assert "claude" not in detail.lower()
    assert "Unsupported backend" not in result.output

    # A real provider override must still run its own credential check.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OUROBOROS_LLM_BACKEND", "claude_code")
    explicit = CliRunner().invoke(status.app, ["health"])
    assert explicit.exit_code == 1
    assert "credentials.yaml is not valid UTF-8" in explicit.output


def test_deferred_health_still_fails_for_missing_runtime_cli(runtime, tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "_detect_runtimes", lambda: {runtime: str(tmp_path / "missing")})
    configure(runtime, "--non-interactive")
    result = CliRunner().invoke(status.app, ["health"])
    assert result.exit_code == 1
    assert f"Runtime backend: error - {runtime} CLI not found" in result.output
    assert "Credentials: warning - " in result.output


def test_deferred_preserves_explicit_stage_environment_and_launch_precedence(runtime, monkeypatch):
    configure(runtime, "--non-interactive")
    config = saved()
    config["orchestrator"]["runtime_profile"] = {
        "stages": {"evaluate": "gemini", "reflect": runtime}
    }
    (Path.home() / ".ouroboros/config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    assert get_llm_backend_for_role("reflect") == "deferred"
    assert get_llm_backend_for_role("qa") == "gemini"
    monkeypatch.setenv("OUROBOROS_LLM_BACKEND", "codex")
    assert get_llm_backend_for_role("interview") == "codex"
    assert get_llm_backend_for_role("qa") == "gemini"
    assert get_llm_backend_for_role("qa", explicit_backend="claude_code") == "claude_code"
    assert saved()["llm"]["backend"] == "deferred"


def test_invalid_provider_never_writes_defaults(runtime):
    result = CliRunner().invoke(setup.app, ["--runtime", runtime, "--llm-backend", runtime])
    assert result.exit_code != 0
    assert not (Path.home() / ".ouroboros/config.yaml").exists()


def test_serve_inherits_setup_without_pinning_a_provider(runtime, monkeypatch):
    configure(runtime, "--non-interactive")
    monkeypatch.setenv("_OUROBOROS_NESTED", "")
    with patch.object(mcp, "_ensure_shell_env"), patch.object(mcp, "_run_mcp_server") as run:
        result = CliRunner().invoke(mcp.app, ["serve"])
    assert result.exit_code == 0, result.output
    assert run.await_args.args[4:6] == (runtime, None)


@pytest.mark.asyncio
async def test_runtime_executes_and_interview_stops_locally(runtime, tmp_path, monkeypatch):
    output = configure(runtime, "--non-interactive")
    assert "--llm-backend" in output
    assert saved()["llm"]["backend"] == "deferred"
    assert get_llm_backend_for_role("interview", explicit_backend="codex") == "codex"
    original_which = shutil.which
    lookups = []

    def which(name, *args, **kwargs):
        lookups.append(name)
        return original_which(name, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
    agent = create_agent_runtime(cwd=tmp_path)
    assert agent.runtime_backend == f"{runtime}_cli"
    assert agent.llm_backend == "deferred"
    # Use the real stream reader and a local stand-in, never a provider CLI.
    spawn = asyncio.create_subprocess_exec
    response = '{"type":"text","data":"hello"}' if runtime == "grok" else "hello"

    async def stand_in(executable, *args, **kwargs):
        assert Path(executable).resolve() == Path(sys.executable).resolve()
        return await spawn(sys.executable, "-c", f"print({response!r})", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stand_in)
    result = await agent.execute_task_to_result("say hello")
    assert result.is_ok, result
    assert result.value.final_message == "hello"
    server = create_ouroboros_server(project_dir=tmp_path)
    assert await server.list_tools()
    call = await server.call_tool("ouroboros_interview", {"initial_context": "Build a todo app"})
    assert call.is_ok and call.value.is_error
    assert "llm.backend" in call.value.content[0].text
    assert "claude" not in lookups


@pytest.mark.asyncio
async def test_nested_dispatch_defers_runtime_only_selector(runtime, tmp_path):
    configure(runtime, "--non-interactive")
    # The evolve executor passes its runtime name as both selectors to the dispatcher.
    server = CodexCommandDispatcher(
        cwd=tmp_path, runtime_backend=runtime, llm_backend=runtime
    )._get_server()
    call = await server.call_tool("ouroboros_interview", {"initial_context": "Build a todo app"})
    assert call.is_ok and call.value.is_error
    text = call.value.content[0].text
    assert "clarification" in text and "llm.backend" in text
