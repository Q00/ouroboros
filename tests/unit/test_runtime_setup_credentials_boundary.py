"""Runtime-only setup must not require replacing completion credentials."""

from unittest.mock import patch

import pytest
import yaml

from ouroboros.cli.commands import setup
from ouroboros.config.models import fresh_config_data


@pytest.mark.parametrize(
    "runtime,key",
    [
        ("vibe", "vibe_cli_path"),
        ("grok", "grok_cli_path"),
        ("antigravity", "antigravity_cli_path"),
        ("zcode", "zcode_cli_path"),
    ],
)
def test_runtime_setup_with_existing_completion_credentials(tmp_path, runtime, key):
    credentials = tmp_path / "credentials.yaml"
    credentials.write_text(
        "providers:\n  anthropic:\n    api_key: synthetic-placeholder\n", encoding="utf-8"
    )
    before = credentials.read_bytes()
    with patch("ouroboros.config.loader.ensure_config_dir", return_value=tmp_path):
        setup._setup_runtime_only_backend(runtime, "/synthetic/runtime", key)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert config["orchestrator"]["runtime_backend"] == runtime
    assert config["orchestrator"][key] == "/synthetic/runtime"
    expected = (
        "deferred"
        if runtime in ("vibe", "grok", "antigravity")
        else fresh_config_data()["llm"]["backend"]
    )
    assert config["llm"]["backend"] == expected
    assert credentials.read_bytes() == before


@pytest.mark.parametrize(
    "runtime,key",
    [
        ("vibe", "vibe_cli_path"),
        ("grok", "grok_cli_path"),
        ("antigravity", "antigravity_cli_path"),
        ("zcode", "zcode_cli_path"),
    ],
)
@pytest.mark.parametrize("provider", ["claude_code", "codex"])
def test_runtime_setup_preserves_saved_completion(tmp_path, runtime, key, provider):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"llm": {"backend": provider}}))
    with patch("ouroboros.config.loader.ensure_config_dir", return_value=tmp_path):
        setup._setup_runtime_only_backend(runtime, "/synthetic/runtime", key)
    config = yaml.safe_load(config_path.read_text())
    assert config["orchestrator"]["runtime_backend"] == runtime
    assert config["llm"]["backend"] == provider


@pytest.mark.parametrize(
    "runtime,key",
    [
        ("vibe", "vibe_cli_path"),
        ("grok", "grok_cli_path"),
        ("antigravity", "antigravity_cli_path"),
        ("zcode", "zcode_cli_path"),
    ],
)
def test_runtime_setup_rejects_credentials_directory(tmp_path, runtime, key):
    from ouroboros.core.errors import ConfigError

    credentials = tmp_path / "credentials.yaml"
    credentials.mkdir()
    marker = credentials / "synthetic-marker"
    marker.write_text("preserved")
    with patch("ouroboros.config.loader.ensure_config_dir", return_value=tmp_path):
        with pytest.raises(ConfigError):
            setup._setup_runtime_only_backend(runtime, "/synthetic/runtime", key)
    assert not (tmp_path / "config.yaml").exists()
    assert credentials.is_dir()
    assert marker.read_text() == "preserved"


@pytest.mark.parametrize(
    "runtime,key",
    [
        ("vibe", "vibe_cli_path"),
        ("grok", "grok_cli_path"),
        ("antigravity", "antigravity_cli_path"),
        ("zcode", "zcode_cli_path"),
    ],
)
def test_runtime_setup_creates_fresh_config_and_credentials(tmp_path, runtime, key):
    with patch("ouroboros.config.loader.ensure_config_dir", return_value=tmp_path):
        setup._setup_runtime_only_backend(runtime, "/synthetic/runtime", key)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert config["orchestrator"]["runtime_backend"] == runtime
    assert config["orchestrator"][key] == "/synthetic/runtime"
    expected = (
        "deferred"
        if runtime in ("vibe", "grok", "antigravity")
        else fresh_config_data()["llm"]["backend"]
    )
    assert config["llm"]["backend"] == expected
    assert (tmp_path / "credentials.yaml").is_file()


@pytest.mark.parametrize(
    "runtime,key",
    [
        ("vibe", "vibe_cli_path"),
        ("grok", "grok_cli_path"),
        ("antigravity", "antigravity_cli_path"),
        ("zcode", "zcode_cli_path"),
    ],
)
def test_runtime_setup_preserves_credentials_file_mode(tmp_path, runtime, key):
    import stat

    credentials = tmp_path / "credentials.yaml"
    credentials.write_bytes(b"synthetic credentials\n")
    credentials.chmod(0o640)
    before = credentials.read_bytes()
    with patch("ouroboros.config.loader.ensure_config_dir", return_value=tmp_path):
        setup._setup_runtime_only_backend(runtime, "/synthetic/runtime", key)
    assert credentials.read_bytes() == before
    assert stat.S_IMODE(credentials.stat().st_mode) == 0o640
