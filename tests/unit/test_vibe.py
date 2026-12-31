"""Local Desktop handoff and CLI programmatic contract."""

import json
from pathlib import Path
import sys

import pytest
from typer.testing import CliRunner
import yaml

from ouroboros.cli.main import app
from ouroboros.orchestrator.runtime_factory import create_agent_runtime
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

FIXTURE = Path(__file__).parents[1] / "fixtures/seeds/legacy-seed-minimal.json"


def test_desktop_local_seed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = json.loads(FIXTURE.read_text())
    data["constraints"] = ["no network"]
    data["private_notes"] = "omit me"
    path = tmp_path / "work item.yaml"
    path.write_text(yaml.safe_dump(data))
    result = CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])
    assert result.exit_code == 0, result.output
    task = json.loads(result.stdout.split("\n", 1)[1])
    assert task == {
        "workspace": str(tmp_path.resolve()),
        "seed_id": data["metadata"]["seed_id"],
        "goal": data["goal"],
        "constraints": data["constraints"],
        "acceptance_criteria": data["acceptance_criteria"],
    }
    assert "omit me" not in result.output
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("invalid", [True, False])
def test_desktop_rejects_invalid_or_wrong_workspace(tmp_path, monkeypatch, invalid):
    monkeypatch.chdir(tmp_path)
    data = json.loads(FIXTURE.read_text())
    (tmp_path / "other").mkdir()
    data["metadata"]["project_dir"] = "other"
    path = tmp_path / "seed.yaml"
    path.write_text("{}" if invalid else yaml.safe_dump(data))
    result = CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])
    assert result.exit_code != 0
    assert "Execute this Ouroboros Seed" not in result.stdout


def test_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", sys.executable)
    monkeypatch.setattr("ouroboros.config.loader.ensure_config_dir", lambda: tmp_path)
    result = CliRunner().invoke(
        app, ["setup", "--runtime", "vibe", "--llm-backend", "codex", "--non-interactive"]
    )
    assert result.exit_code == 0, result.output
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert config["orchestrator"]["runtime_backend"] == "vibe"
    assert config["orchestrator"]["vibe_cli_path"] == sys.executable
    assert config["llm"]["backend"] == "codex"


@pytest.mark.parametrize(
    ("mode", "policy"),
    [(None, "accept-edits"), ("default", "ask"), ("bypassPermissions", "auto-approve")],
)
def test_cli_policies_and_model(mode, policy, tmp_path):
    runtime = VibeCliRuntime(
        cli_path=sys.executable, cwd=tmp_path, permission_mode=mode, model="default"
    )
    assert runtime._build_command("unused")[1:] == [
        "--output",
        "streaming",
        "--approval-policy",
        policy,
        "-p",
    ]
    assert "--model=fixture" in runtime._build_command("", model="fixture")
    assert "--enabled-tools=read_file" in runtime._build_command("", tools=["Read"])
    assert runtime._build_command("", tools=[])[-3:] == ["--disabled-tools", "*", "-p"]
    with pytest.raises(ValueError):
        runtime._build_command("", tools=["*"])
    resume = runtime._build_command("", resume_session_id="abc", model="fixture")
    assert "--resume=abc" in resume and "--model=fixture" not in resume
    with pytest.raises(ValueError):
        VibeCliRuntime(cli_path=sys.executable, permission_mode="unsafe")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
@pytest.mark.parametrize("exit_code", [0, 3])
async def test_cli_subprocess(tmp_path, exit_code):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json,sys,pathlib
assert sys.argv[-1]=='-p' and '--enabled-tools=read_file' in sys.argv
assert 'test prompt' in sys.stdin.read()
pathlib.Path('ran').touch()
def emit(**kw):
    print(json.dumps(dict(sessionId='demo',**kw)))
emit(type='message',role='user',content=[dict(type='text',text='ignored')])
emit(type='effect',detail=dict(toolName='file_system.read_file',input=dict(filePath='a')),state=dict(status='completed'),toolCallId='tool1')
emit(type='message',role='assistant',content=[dict(type='thinking',text='hidden'),dict(type='text',text='answer')])
sys.exit({exit_code})
""")
    exe.chmod(0o700)
    runtime = create_agent_runtime(backend="vibe_cli", cli_path=exe, cwd=tmp_path)
    assert isinstance(runtime, VibeCliRuntime)
    messages = [m async for m in runtime.execute_task("test prompt", tools=["Read"])]
    assert (tmp_path / "ran").exists()
    assert messages[0].tool_name == "file_system.read_file"
    assert messages[0].data["tool_input"] == {"filePath": "a"}
    assert messages[1].data["subtype"] == "tool_result"
    assert messages[1].data["tool_call_id"] == messages[0].data["tool_call_id"] == "tool1"
    assert "is_error" not in messages[1].data
    assert messages[-1].data["session_id"] == "demo"
    assert messages[-1].type == "result"
    assert messages[-1].content == "answer"
    assert messages[-1].is_error == bool(exit_code)


@pytest.mark.parametrize(
    ("status", "success", "error"),
    [
        ("completed", True, False),
        ("failed", True, True),
        ("completed", False, True),
        ("completed", None, None),
    ],
)
def test_shell_evidence(status, success, error, tmp_path):
    runtime = VibeCliRuntime(cli_path=sys.executable, cwd=tmp_path)
    start, result = runtime._convert_event(
        {
            "type": "effect",
            "toolCallId": "demo",
            "detail": {"toolName": "file_system.bash", "input": {"command": "printf fixture"}},
            "state": {
                "decision": "execute",
                "status": status,
                "display": {"success": success},
                "outputText": "fixture",
            },
        },
        None,
    )
    assert start.tool_name == "Bash"
    assert start.data["tool_input"]["command"] == "printf fixture"
    assert result.content == "fixture"
    assert result.data.get("is_error") is error


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
async def test_no_assistant_answer_is_failure(tmp_path):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import sys
sys.stdin.read()
print('unexpected format')
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path)
    messages = [m async for m in runtime.execute_task("test prompt")]
    assert messages[-1].is_error
    assert messages[-1].data["error_type"] == "MissingAssistantResponse"


def test_health_follows_executable_precedence(tmp_path, monkeypatch):
    from ouroboros.cli.commands.status import _candidate_cli_paths

    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", sys.executable)
    saved = str(tmp_path / "vibe")
    assert _candidate_cli_paths("vibe", {"orchestrator": {"vibe_cli_path": saved}}) == [
        sys.executable,
        saved,
        "vibe",
    ]


def test_saved_cli_fallback_and_catalog(tmp_path, monkeypatch):
    from ouroboros.backends.model_catalog import model_choices
    from ouroboros.config import loader
    from ouroboros.config.models import OuroborosConfig

    assert model_choices("vibe")[0] == "default"
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", str(tmp_path / "removed"))
    config = OuroborosConfig.model_validate({"orchestrator": {"vibe_cli_path": sys.executable}})
    monkeypatch.setattr(loader, "load_config", lambda: config)
    assert loader.get_vibe_cli_path() == sys.executable


async def test_cli_packaged_skill(tmp_path):
    from unittest.mock import AsyncMock

    from ouroboros.orchestrator.adapter import AgentMessage

    dispatch = AsyncMock(return_value=(AgentMessage(type="result", content="handled"),))
    runtime = VibeCliRuntime(cli_path=sys.executable, cwd=tmp_path, skill_dispatcher=dispatch)
    messages = [m async for m in runtime.execute_task("ooo run seed.yaml")]
    dispatch.assert_awaited_once()
    request = dispatch.await_args.args[0]
    assert request.mcp_tool == "ouroboros_start_execute_seed"
    assert request.mcp_args["seed_path"] == "seed.yaml"
    assert messages[-1].content == "handled"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
async def test_cli_resume_handle_and_system_prompt(tmp_path):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import sys
prompt = sys.stdin.read()
if "follow-up" in prompt:
    assert "--resume=demo" in sys.argv
    assert not any(arg.startswith("--model=") for arg in sys.argv)
else:
    assert "workspace instructions" in prompt and "initial task" in prompt
    assert "--model=fixture" in sys.argv
print('{{"type":"message","role":"assistant","sessionId":"demo","content":[{{"type":"text","text":"ok"}}]}}')
""")
    exe.chmod(0o700)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, model="fixture")
    first = [
        m
        async for m in runtime.execute_task("initial task", system_prompt="workspace instructions")
    ]
    assert not first[-1].is_error
    handle = first[-1].resume_handle
    assert handle is not None
    second = [m async for m in runtime.execute_task("follow-up", resume_handle=handle)]
    assert not second[-1].is_error
    assert second[-1].data["session_id"] == "demo"


def test_cli_workflow_dry_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app,
        ["run", "workflow", str(FIXTURE), "--runtime", "vibe", "--orchestrator", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "Dry run mode" in result.stdout
    assert not list(tmp_path.iterdir())
