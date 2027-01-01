import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import MagicMock, patch
import venv

import pytest
from rich.console import Console

from ouroboros.cli.windows_codex_mcp import (
    apply_windows_codex_mcp_mode,
    resolve_windows_codex_mcp_mode,
)


def test_http_mode_rejects_launcher_that_cannot_start_mcp(tmp_path: Path) -> None:
    with patch("ouroboros.cli.windows_codex_mcp._launcher_is_usable", return_value=False):
        decision = resolve_windows_codex_mcp_mode(
            "http",
            codex_config=tmp_path / "config.toml",
            launcher=("uvx", ["--from", "ouroboros-ai[mcp]", "ouroboros", "mcp", "serve"]),
        )

    assert decision.success is False
    assert decision.rendered_section is None


def test_http_mode_prints_one_literal_powershell_command(tmp_path: Path) -> None:
    console = Console(width=48, color_system=None)
    with (
        patch("ouroboros.cli.windows_codex_mcp._launcher_is_usable", return_value=True),
        patch("ouroboros.cli.windows_codex_mcp.console", console),
        console.capture() as output,
    ):
        handled, success, section = apply_windows_codex_mcp_mode(
            "http",
            codex_config=tmp_path / "config.toml",
            launcher=(
                r"C:\Program Files\O'Brien\$uv\uvx.exe",
                ["--from", "ouroboros-ai[mcp]", "ouroboros", "mcp", "serve"],
            ),
            print_error=MagicMock(),
            print_info=MagicMock(),
        )

    assert handled is True
    assert success is True
    assert section is not None and 'url = "http://127.0.0.1:8765/mcp"' in section
    label, command = output.get().strip().split("Desktop: ")
    assert "PowerShell" in label
    assert command == (
        r"& 'C:\Program Files\O''Brien\$uv\uvx.exe' '--from' 'ouroboros-ai[mcp]' "
        "'ouroboros' 'mcp' 'serve' '--transport' 'streamable-http' '--host' '127.0.0.1' "
        "'--port' '8765'"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows launcher")
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_powershell_invokes_spaced_launcher_with_original_arguments(
    tmp_path: Path, shell: str
) -> None:
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} is not installed")

    env = tmp_path / "Program Files" / "O'Brien"
    venv.EnvBuilder(with_pip=False).create(env)
    recorder = tmp_path / "record arguments.py"
    recorder.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    args = ["--from", "ouroboros-ai[mcp]", "ouroboros", "mcp", "serve"]
    decision = resolve_windows_codex_mcp_mode(
        "http",
        codex_config=tmp_path / "config.toml",
        launcher=(str(env / "Scripts" / "python.exe"), [str(recorder), *args]),
    )
    assert decision.success and decision.message
    command = decision.message.split("Desktop: ")[1]
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert json.loads(result.stdout) == [
        *args,
        "--transport",
        "streamable-http",
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
    ]
