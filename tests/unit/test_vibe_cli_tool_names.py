"""Compare the literal CLI flags with the prompt actually received by the child."""

import json
import sys

import pytest

from ouroboros.orchestrator.runtime_factory import create_agent_runtime


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable fixture")
@pytest.mark.parametrize(
    "tools,expected",
    [
        (["Read"], ["read_file"]),
        (
            ["Read", "Write", "Edit", "Bash", "WebFetch"],
            ["read_file", "write_file", "edit", "bash", "web_fetch"],
        ),
        (["Read", "custom.query"], ["read_file", "custom.query"]),
        (["read_file", "custom.query"], ["read_file", "custom.query"]),
        ([], []),
        (None, None),
    ],
)
async def test_tool_names_in_stdin_and_argv_agree(tmp_path, tools, expected):
    exe = tmp_path / "vibe"
    exe.write_text(f"""#!{sys.executable}
import json, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("vibe 1.0.0")
    sys.exit(0)
assert sys.argv[-1] == "-p"
pathlib.Path(__file__).with_name("request.json").write_text(json.dumps([sys.argv, sys.stdin.read()]))
print(json.dumps(dict(type='message',role='assistant',content=[dict(type='text',text='ok')])))
""")
    exe.chmod(0o700)
    runtime = create_agent_runtime(backend="vibe_cli", cli_path=exe, cwd=tmp_path)
    prior = None if tools is None else list(tools)
    messages = [m async for m in runtime.execute_task("Read input verbatim", tools=tools)]
    assert messages
    argv, body = json.loads((tmp_path / "request.json").read_text())
    assert "Read input verbatim" in body
    assert tools == prior
    flags = [arg.split("=", 1)[1] for arg in argv if arg.startswith("--enabled-tools=")]
    assert flags == (expected or [])
    if expected is None:
        assert "<tooling-guidance>" not in body
        assert "--disabled-tools" not in argv
        return
    block = body.split("<tooling-guidance>")[1].split("</tooling-guidance>")[0]
    assert [s[2:] for s in block.splitlines() if s.startswith("- ")] == flags
    if not expected:
        assert "Do not use any tools" in block
        assert argv[-3:] == ["--disabled-tools", "*", "-p"]
