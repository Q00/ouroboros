"""Local Desktop handoff and CLI programmatic contract."""

import json
from pathlib import Path
import sys
from unittest.mock import patch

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


def test_desktop_projects_only_verification_fields(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = json.loads(FIXTURE.read_text())
    data["requester_answers"] = [{"question": "Keep the trailing newline?", "answer": "YES"}]
    contract = {
        "description": "Print the greeting",
        "verify_command": "fixture-check --greeting",
        "verify_cwd": "app",
        "expected_artifacts": ["app/hello.py", "app/tests"],
        "output_assertion": "Hello, world!",
    }
    data["acceptance_criteria"] = [
        "CLI exits 0",
        {
            **contract,
            "verify_command": "  fixture-check --greeting  ",
            "semantic_ac_key": "ac_0123456789abcdef",
            "investment": {"stakes": "high"},
            "private_notes": "private review",
        },
        {
            "criterion": "Document usage",
            "expected_artifacts": ["README.md"],
            "verify_exemption_reason": "private rationale",
        },
    ]
    data["evaluation_principles"] = [
        {"name": "quality", "description": "private rubric", "weight": 1.0}
    ]
    path = tmp_path / "seed.yaml"
    path.write_text(yaml.safe_dump(data))

    with patch("subprocess.Popen") as spawn:
        result = CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])
    spawn.assert_not_called()
    assert result.exit_code == 0, result.output
    assert "private rubric" not in result.output
    task = json.loads(result.stdout.split("\n", 1)[1])
    assert task["requester_answers"] == data["requester_answers"]
    assert task["acceptance_criteria"] == [
        "CLI exits 0",
        contract,
        {"description": "Document usage", "expected_artifacts": ["README.md"]},
    ]


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("missing", "target_dir"),
        ("src/hello.py", "target_dir"),
        ("../other", "Open the Seed project"),
        (None, None),
        (".", None),
        ("~/project", None),
    ],
)
def test_desktop_nested_brownfield_target(tmp_path, monkeypatch, target, error):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    path = project / ".ouroboros/seeds/hello/v1/seed.yaml"
    path.parent.mkdir(parents=True)
    (project / "src").mkdir()
    (project / "src/hello.py").touch()
    (tmp_path / "other").mkdir()
    monkeypatch.chdir(project)
    data = json.loads(FIXTURE.read_text())
    data["brownfield_context"] = {
        "project_type": "brownfield",
        "context_references": [{"path": "src/hello.py", "role": "primary"}],
    }
    if target is not None:
        data["brownfield_context"]["target_dir"] = target
    path.write_text(yaml.safe_dump(data))

    result = CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])
    if error:
        assert result.exit_code != 0
        assert error in result.output
        assert "Execute this Ouroboros Seed" not in result.stdout
    else:
        assert result.exit_code == 0, result.output
        task = json.loads(result.stdout.split("\n", 1)[1])
        assert task["workspace"] == str(project.resolve())


@pytest.mark.parametrize("field", ["project_dir", "working_directory"])
def test_desktop_legacy_metadata_precedes_brownfield_target(tmp_path, monkeypatch, field):
    monkeypatch.chdir(tmp_path)
    data = json.loads(FIXTURE.read_text())
    data["metadata"][field] = "."
    data["brownfield_context"] = {"project_type": "brownfield", "target_dir": "gone"}
    path = tmp_path / "archive/seed.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(data))
    result = CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.split("\n", 1)[1])["workspace"] == str(tmp_path.resolve())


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
    steps = result.stdout.split("Next steps:")[1]
    assert "ouroboros run workflow seed.yaml --runtime vibe --orchestrator --dry-run" in steps
    assert "ouroboros mcp serve" not in steps
    assert "--no-qa" not in steps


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
    from ouroboros.cli.commands.config import _resolve_cli_path
    from ouroboros.config import loader
    from ouroboros.config.models import OuroborosConfig

    assert model_choices("vibe")[0] == "default"
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", str(tmp_path / "removed"))
    config = OuroborosConfig.model_validate({"orchestrator": {"vibe_cli_path": sys.executable}})
    monkeypatch.setattr(loader, "load_config", lambda: config)
    assert loader.get_vibe_cli_path() == sys.executable
    assert _resolve_cli_path({"orchestrator": {"runtime_backend": "vibe"}}) == sys.executable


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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
@pytest.mark.parametrize("replace_cli", [True, False], ids=["changed", "stable"])
@pytest.mark.parametrize("rebuild", [False, True])
async def test_cli_resume_after_executable_check(tmp_path, replace_cli, rebuild):
    exe = tmp_path / "vibe"

    def write_cli(version):
        exe.write_text(f"""#!{sys.executable}
import json, sys
if sys.argv[1:] == ["--version"]:
    print("vibe {version}")
    sys.exit(0)
sys.stdin.read()
print(json.dumps(dict(type="message", role="assistant", sessionId="session-{version}",
                      content=[dict(type="text", text=json.dumps(sys.argv[1:]))])))
""")
        exe.chmod(0o700)

    write_cli(1)
    runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, model="initial")
    first = [m async for m in runtime.execute_task("first turn")]
    assert not first[-1].is_error
    handle = first[-1].resume_handle
    assert handle is not None and handle.backend == "vibe_cli"
    assert runtime._resolve_resume_session_id(handle) == "session-1"
    if replace_cli:
        write_cli(2)
    if rebuild:
        runtime = VibeCliRuntime(cli_path=exe, cwd=tmp_path, model="initial")

    second = [
        m async for m in runtime.execute_task("second turn", resume_handle=handle, model="override")
    ]
    assert not second[-1].is_error
    args = json.loads(second[-1].content)
    selection = [arg for arg in args if arg.startswith(("--resume", "--model"))]
    assert selection == (["--model=override"] if replace_cli else ["--resume=session-1"])
    assert runtime._resolve_resume_session_id(handle) == (None if replace_cli else "session-1")
    assert runtime._resolve_resume_session_id(second[-1].resume_handle) == (
        "session-2" if replace_cli else "session-1"
    )


def test_cli_workflow_dry_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app,
        ["run", "workflow", str(FIXTURE), "--runtime", "vibe", "--orchestrator", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "Dry run mode" in result.stdout
    assert not list(tmp_path.iterdir())


def test_vibe_runner_approval_is_scoped_to_worker(tmp_path):
    from ouroboros.orchestrator.runner import OrchestratorRunner

    worker = VibeCliRuntime(cli_path=sys.executable, cwd=tmp_path, permission_mode="default")
    assert worker._build_permission_args() == ["--approval-policy", "ask"]
    OrchestratorRunner._force_adapter_permission_mode(worker)
    assert worker._build_permission_args() == ["--approval-policy", "auto-approve"]
    direct = VibeCliRuntime(cli_path=sys.executable, cwd=tmp_path)
    assert direct._build_permission_args() == ["--approval-policy", "accept-edits"]


@pytest.mark.parametrize("provider", [None, "deferred", "gemini", "claude_code"])
def test_vibe_only_config_defers_completion(tmp_path, monkeypatch, provider):
    from ouroboros.cli.commands.init import _resolve_init_llm_backend
    from ouroboros.config import loader

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for key in ("OUROBOROS_LLM_BACKEND", "OUROBOROS_RUNTIME", "OUROBOROS_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / ".ouroboros/config.yaml"
    config.parent.mkdir(exist_ok=True)
    settings = {"orchestrator": {"runtime_backend": "vibe"}}
    if provider:
        settings["llm"] = {"backend": provider}
    config.write_text(yaml.safe_dump(settings))
    expected = provider or "deferred"
    assert loader.get_llm_backend() == _resolve_init_llm_backend(False) == expected
    for role in ("interview", "seed_generation"):
        assert loader.get_llm_backend_for_role(role, fallback_runtime_backend="vibe") == expected
    runtime = create_agent_runtime(backend="vibe", cwd=tmp_path, cli_path=tmp_path / "vibe")
    assert runtime.llm_backend == expected
    assert yaml.safe_load(config.read_text()) == settings
    monkeypatch.setenv("OUROBOROS_LLM_BACKEND", "codex")
    assert loader.get_llm_backend() == "codex"
