"""Vibe must launch and check the same executable after a symlink switch."""

import json
import sys

import pytest

from ouroboros.config import loader
from ouroboros.config.models import OuroborosConfig
from ouroboros.orchestrator.vibe_cli_runtime import VibeCliRuntime

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")


def _install(path, version):
    path.write_text(f"""#!{sys.executable}
import json, sys
if sys.argv[1:] == ["--version"]:
    print("vibe {version}")
    sys.exit(0)
sys.stdin.read()
args = [arg for arg in sys.argv[1:] if arg.startswith(("--resume", "--model"))]
print(json.dumps(dict(type="message", role="assistant", sessionId="session-{version}",
                      content=[dict(type="text", text=json.dumps(args))])))
""")
    path.chmod(0o700)


@pytest.mark.parametrize("source", ["env", "explicit", "absolute", "path"])
async def test_vibe_link_switch_in_same_runtime(tmp_path, monkeypatch, source):
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install(tmp_path / "vibe-1", 1)
    _install(tmp_path / "vibe-2", 2)
    link = tmp_path / "vibe"
    link.symlink_to("vibe-1")

    monkeypatch.setenv("PATH", "." if source == "path" else str(workspace))
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", "./vibe" if source == "env" else "./vibe-1")
    cli_path = {"env": None, "explicit": "./vibe", "absolute": link, "path": "vibe"}[source]
    runtime = VibeCliRuntime(cli_path=cli_path, cwd=workspace, model="fixture")
    first = (await runtime.execute_task_to_result("first")).unwrap()
    assert first.session_id == "session-1"

    # Leave both programs in place so a cached target would still run successfully.
    link.unlink()
    link.symlink_to("vibe-2")
    second = (
        await runtime.execute_task_to_result("second", resume_handle=first.resume_handle)
    ).unwrap()
    assert second.session_id == "session-2"
    assert json.loads(second.final_message) == ["--model=fixture"]
    assert runtime.cli_path == str(link)

    third = (
        await runtime.execute_task_to_result("third", resume_handle=second.resume_handle)
    ).unwrap()
    assert json.loads(third.final_message) == ["--resume=session-2"]


@pytest.mark.parametrize(
    ("override", "saved", "expected"),
    [
        ("./override", "./saved", "override"),
        ("./gone", "./saved", "saved"),
        ("./gone", "./gone", "bin/vibe"),
    ],
)
def test_vibe_executable_precedence(tmp_path, monkeypatch, override, saved, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    monkeypatch.setenv("OUROBOROS_VIBE_CLI_PATH", override)
    config = OuroborosConfig.model_validate({"orchestrator": {"vibe_cli_path": saved}})
    monkeypatch.setattr(loader, "load_config", lambda: config)
    (tmp_path / "bin").mkdir()
    _install(tmp_path / "program", 1)
    for name in ("override", "saved", "bin/vibe"):
        (tmp_path / name).symlink_to(tmp_path / "program")

    assert VibeCliRuntime(cwd=tmp_path).cli_path == str(tmp_path / expected)


@pytest.mark.parametrize("cli_path", [None, "custom-vibe", "./vibe"])
async def test_vibe_missing_executable(tmp_path, monkeypatch, cli_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr("ouroboros.config.get_vibe_cli_path", lambda: None)
    expected = cli_path or "vibe"
    if cli_path == "./vibe":
        # A missing explicit file must not fall back to a same-named PATH hit.
        (tmp_path / "bin").mkdir()
        _install(tmp_path / "bin/vibe", 1)
        expected = str(tmp_path / "vibe")

    runtime = VibeCliRuntime(cli_path=cli_path, cwd=tmp_path)
    assert runtime.cli_path == expected
    messages = [message async for message in runtime.execute_task("missing")]
    assert messages[-1].is_error and messages[-1].data["error_type"] == "FileNotFoundError"
