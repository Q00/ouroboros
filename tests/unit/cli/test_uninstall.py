"""Unit tests for the uninstall command."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import tomllib
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from ouroboros.cli.commands.uninstall import (
    _remove_claude_mcp,
    _remove_claude_md_block,
    _remove_codex_artifacts,
    _remove_codex_mcp,
    _remove_data_dir,
    _remove_opencode_bridge_plugin,
    app,
)

runner = CliRunner()


# ── _remove_claude_mcp ──────────────────────────────────────────


class TestRemoveClaudeMcp:
    """Tests for _remove_claude_mcp helper."""

    def test_removes_ouroboros_entry(self, tmp_path: Path) -> None:
        mcp_json = tmp_path / ".claude" / "mcp.json"
        mcp_json.parent.mkdir(parents=True)
        mcp_json.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "ouroboros": {"command": "uvx", "args": ["ouroboros", "mcp", "serve"]},
                        "other": {"command": "other"},
                    }
                }
            )
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_claude_mcp(dry_run=False)

        assert result is True
        data = json.loads(mcp_json.read_text())
        assert "ouroboros" not in data["mcpServers"]
        assert "other" in data["mcpServers"]

    def test_dry_run_does_not_modify(self, tmp_path: Path) -> None:
        mcp_json = tmp_path / ".claude" / "mcp.json"
        mcp_json.parent.mkdir(parents=True)
        original = json.dumps({"mcpServers": {"ouroboros": {"command": "uvx"}}})
        mcp_json.write_text(original)

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_claude_mcp(dry_run=True)

        assert result is True
        assert mcp_json.read_text() == original

    def test_missing_file_returns_false(self, tmp_path: Path) -> None:
        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_claude_mcp(dry_run=False)
        assert result is False

    def test_no_ouroboros_entry_returns_false(self, tmp_path: Path) -> None:
        mcp_json = tmp_path / ".claude" / "mcp.json"
        mcp_json.parent.mkdir(parents=True)
        mcp_json.write_text(json.dumps({"mcpServers": {"other": {}}}))

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_claude_mcp(dry_run=False)
        assert result is False

    def test_malformed_json_returns_false(self, tmp_path: Path) -> None:
        mcp_json = tmp_path / ".claude" / "mcp.json"
        mcp_json.parent.mkdir(parents=True)
        mcp_json.write_text("{broken json")

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_claude_mcp(dry_run=False)
        assert result is False


# ── _remove_codex_mcp ────────────────────────────────────────────


class TestRemoveCodexMcp:
    """Tests for _remove_codex_mcp helper."""

    def test_removes_ouroboros_section(self, tmp_path: Path) -> None:
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            'model = "gpt-5"\n\n'
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n\n'
            'args = ["ouroboros", "mcp", "serve"]\n\n'
            "[mcp_servers.ouroboros.env]\n"
            'OUROBOROS_AGENT_RUNTIME = "codex"\n\n'
            'OUROBOROS_LLM_BACKEND = "codex"\n\n'
            "[other]\nfoo = 1\n"
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text()
        assert "[mcp_servers.ouroboros]" not in content
        assert "[other]" in content
        assert 'model = "gpt-5"' in content

    def test_preserves_concurrent_codex_edit_before_atomic_removal(self, tmp_path: Path) -> None:
        """Uninstall must reject a stale transform rather than lose an operator edit."""
        from ouroboros.cli.commands import setup as setup_cmd

        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            'model = "gpt-5"\n\n'
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n'
            'args = ["ouroboros", "mcp", "serve"]\n',
            encoding="utf-8",
        )
        operator_toml = 'model = "operator-edit"\n'
        original_write = setup_cmd._atomic_write_text_if_current_matches

        def _write(
            path: Path,
            content: str,
            expected_current: setup_cmd._PathSnapshot,
            *,
            mode: int | None = None,
        ) -> setup_cmd._PathSnapshot:
            codex_config.write_text(operator_toml, encoding="utf-8")
            return original_write(
                path,
                content,
                expected_current,
                mode=mode,
            )

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch(
                "ouroboros.cli.commands.setup._atomic_write_text_if_current_matches",
                side_effect=_write,
            ),
        ):
            result = _remove_codex_mcp(dry_run=False)

        assert result is False
        assert codex_config.read_text(encoding="utf-8") == operator_toml

    def test_preserves_user_comments_outside_managed_block(self, tmp_path: Path) -> None:
        """User comments outside the ouroboros section are preserved."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "# My custom comment at top\n"
            'model = "gpt-5"\n\n'
            "# Ouroboros MCP hookup for Codex CLI.\n"
            "# Keep Ouroboros runtime settings.\n"
            "\n"
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n\n'
            'args = ["ouroboros", "mcp", "serve"]\n\n'
            "# Comment inside other section\n"
            "[other]\nfoo = 1\n"
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text()
        assert "[mcp_servers.ouroboros]" not in content
        assert "Ouroboros MCP hookup" not in content
        assert "# My custom comment at top" in content
        assert "[other]" in content

    def test_preserves_following_table_with_trailing_comment_header(
        self,
        tmp_path: Path,
    ) -> None:
        """A valid following table header with a trailing comment stops MCP removal."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n'
            'args = ["ouroboros", "mcp", "serve"]\n'
            "\n"
            "[operator] # keep this table\n"
            'value = "preserved"\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)

        assert "ouroboros" not in parsed.get("mcp_servers", {})
        assert parsed["operator"]["value"] == "preserved"
        assert "[operator] # keep this table" in content

    def test_removes_managed_inline_mcp_entry(
        self,
        tmp_path: Path,
    ) -> None:
        """Semantic ownership must remove inline parent-table MCP entries too."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "[mcp_servers]\n"
            'other = { command = "other" }\n'
            'ouroboros = { command = "uvx", args = ["--from", '
            '"ouroboros-ai", "ouroboros", "mcp", "serve"] }\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        content = codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)

        assert result is True
        assert "ouroboros" not in parsed.get("mcp_servers", {})
        assert parsed["mcp_servers"]["other"]["command"] == "other"
        assert "ouroboros = {" not in content

    def test_removes_managed_root_dotted_mcp_entry(self, tmp_path: Path) -> None:
        """Semantic ownership must remove root dotted MCP assignments too."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            'mcp_servers.other = { command = "other" }\n'
            'mcp_servers.ouroboros = { command = "uvx", args = ["--from", '
            '"ouroboros-ai", "ouroboros", "mcp", "serve"] }\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        content = codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)

        assert result is True
        assert "ouroboros" not in parsed.get("mcp_servers", {})
        assert parsed["mcp_servers"]["other"]["command"] == "other"
        assert "mcp_servers.ouroboros =" not in content

    def test_removes_managed_multiline_root_dotted_mcp_entry(self, tmp_path: Path) -> None:
        """Semantic ownership must remove whole multiline dotted MCP assignments."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            'mcp_servers.other = { command = "other" }\n'
            'mcp_servers.ouroboros.command = "uvx"\n'
            "mcp_servers.ouroboros.args = [\n"
            '  "--from",\n'
            '  "ouroboros-ai",\n'
            '  "ouroboros",\n'
            '  "mcp",\n'
            '  "serve",\n'
            "]\n",
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        content = codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)

        assert result is True
        assert "ouroboros" not in parsed.get("mcp_servers", {})
        assert parsed["mcp_servers"]["other"]["command"] == "other"
        assert "--from" not in content

    def test_removes_managed_root_inline_mcp_entry(self, tmp_path: Path) -> None:
        """Semantic ownership must remove root inline MCP mappings too."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            'mcp_servers = { other = { command = "other" }, ouroboros = { command = "uvx", '
            'args = ["--from", "ouroboros-ai", "ouroboros", "mcp", "serve"] } }\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        content = codex_config.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)

        assert result is True
        assert "ouroboros" not in parsed.get("mcp_servers", {})
        assert parsed["mcp_servers"]["other"]["command"] == "other"
        assert "mcp_servers = {" not in content

    def test_removal_preserves_mcp_like_multiline_text(self, tmp_path: Path) -> None:
        """Uninstall removes the real entry without rewriting string contents."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        instructions = (
            'operator notes\n[mcp_servers]\nouroboros = { command = "do-not-remove", args = [] }'
        )
        codex_config.write_text(
            'instructions = """operator notes\n[mcp_servers]\n'
            'ouroboros = { command = "do-not-remove", args = [] }"""\n\n'
            '[mcp_servers.ouroboros]\ncommand = "uvx"\n'
            'args = ["--from", "ouroboros-ai", "ouroboros", "mcp", "serve"]\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        parsed = tomllib.loads(codex_config.read_text(encoding="utf-8"))

        assert result is True
        assert parsed["instructions"] == instructions
        assert "ouroboros" not in parsed.get("mcp_servers", {})

    def test_removal_preserves_repeated_newlines_inside_multiline_text(
        self, tmp_path: Path
    ) -> None:
        """Formatting cleanup must not normalize newlines inside TOML values."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        instructions = "first\n\n\nsecond\n"
        codex_config.write_text(
            'instructions = """\nfirst\n\n\nsecond\n"""\n\n'
            '[mcp_servers.ouroboros]\ncommand = "uvx"\n'
            'args = ["--from", "ouroboros-ai", "ouroboros", "mcp", "serve"]\n',
            encoding="utf-8",
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            assert _remove_codex_mcp(dry_run=False) is True

        parsed = tomllib.loads(codex_config.read_text(encoding="utf-8"))

        assert parsed["instructions"] == instructions

    def test_managed_comment_block_only_removes_known_prefix(self, tmp_path: Path) -> None:
        """Comment block removal stops at blank lines (non-# lines)."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "# Ouroboros MCP hookup for Codex CLI.\n"
            "# Managed line 2\n"
            "\n"  # blank line breaks comment block
            "# Unrelated user comment\n"
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n\n'
            'args = ["ouroboros", "mcp", "serve"]\n\n'
            "[other]\nfoo = 1\n"
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text()
        assert "[mcp_servers.ouroboros]" not in content
        # Blank line broke the comment block, so this user comment is preserved
        assert "# Unrelated user comment" in content

    def test_preserves_trailing_comments_after_ouroboros_section(self, tmp_path: Path) -> None:
        """User comments placed after the ouroboros table should not be deleted."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n'
            'args = ["ouroboros", "mcp", "serve"]\n'
            "\n"
            "# User note about the next section\n"
            "[other]\nfoo = 1\n"
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text()
        assert "[mcp_servers.ouroboros]" not in content
        assert "# User note about the next section" in content
        assert "[other]" in content

    def test_removes_managed_table_structurally_around_inner_comments(self, tmp_path: Path) -> None:
        """Comments inside the managed table must not leave orphaned TOML keys."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text(
            "[mcp_servers.ouroboros]\n"
            'command = "uvx"\n'
            "# keep local context\n"
            'args = ["ouroboros", "mcp", "serve"]\n'
            "\n"
            "[other]\nfoo = 1\n"
        )

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is True
        content = codex_config.read_text()
        assert "[mcp_servers.ouroboros]" not in content
        assert 'args = ["ouroboros", "mcp", "serve"]' not in content
        assert "# keep local context" in content
        assert "[other]" in content
        tomllib.loads(content)

    def test_preserves_user_managed_url_entry(self, tmp_path: Path) -> None:
        """Uninstall must not delete a custom MCP entry setup auto would preserve."""
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        original = (
            '[mcp_servers.ouroboros]\nurl = "http://127.0.0.1:12000/mcp"\n\n[other]\nfoo = 1\n'
        )
        codex_config.write_text(original)

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)

        assert result is False
        assert codex_config.read_text() == original

    def test_no_ouroboros_returns_false(self, tmp_path: Path) -> None:
        codex_config = tmp_path / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text("[other]\nfoo = 1\n")

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_mcp(dry_run=False)
        assert result is False


# ── _remove_codex_artifacts ──────────────────────────────────────


class TestRemoveCodexArtifacts:
    """Tests for _remove_codex_artifacts helper."""

    def test_removes_namespaced_codex_artifacts(self, tmp_path: Path) -> None:
        rules_dir = tmp_path / ".codex" / "rules"
        skills_dir = tmp_path / ".codex" / "skills"
        rules_dir.mkdir(parents=True)
        skills_dir.mkdir(parents=True)
        (rules_dir / "ouroboros.md").write_text("rules", encoding="utf-8")
        (rules_dir / "ouroboros-extra.md").write_text("extra", encoding="utf-8")
        (rules_dir / "other.md").write_text("other", encoding="utf-8")
        (skills_dir / "ouroboros-interview").mkdir()
        (skills_dir / "ouroboros-run").mkdir()
        (skills_dir / "other").mkdir()

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_codex_artifacts(dry_run=False)

        assert result is True
        assert not (rules_dir / "ouroboros.md").exists()
        assert (rules_dir / "ouroboros-extra.md").exists()
        assert (rules_dir / "other.md").exists()
        assert not (skills_dir / "ouroboros-interview").exists()
        assert not (skills_dir / "ouroboros-run").exists()
        assert (skills_dir / "other").exists()


# ── _remove_claude_md_block ──────────────────────────────────────


class TestRemoveClaudeMdBlock:
    """Tests for _remove_claude_md_block helper."""

    def test_removes_ooo_block(self, tmp_path: Path) -> None:
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text(
            "# My Project\n\n"
            "<!-- ooo:START -->\nOuroboros stuff\n<!-- ooo:END -->\n\n"
            "Other content\n"
        )

        result = _remove_claude_md_block(tmp_path, dry_run=False)

        assert result is True
        content = claude_md.read_text()
        assert "ooo:START" not in content
        assert "Other content" in content
        assert "My Project" in content

    def test_no_block_returns_false(self, tmp_path: Path) -> None:
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# My Project\n")

        result = _remove_claude_md_block(tmp_path, dry_run=False)
        assert result is False

    def test_no_file_returns_false(self, tmp_path: Path) -> None:
        result = _remove_claude_md_block(tmp_path, dry_run=False)
        assert result is False


# ── _remove_data_dir ─────────────────────────────────────────────


class TestRemoveDataDir:
    """Tests for _remove_data_dir helper."""

    def test_removes_directory(self, tmp_path: Path) -> None:
        data_dir = tmp_path / ".ouroboros"
        data_dir.mkdir()
        (data_dir / "config.yaml").write_text("test")

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_data_dir(dry_run=False)

        assert result is True
        assert not data_dir.exists()

    def test_dry_run_preserves(self, tmp_path: Path) -> None:
        data_dir = tmp_path / ".ouroboros"
        data_dir.mkdir()

        with patch("pathlib.Path.home", return_value=tmp_path):
            result = _remove_data_dir(dry_run=True)

        assert result is True
        assert data_dir.exists()


# ── CLI integration ──────────────────────────────────────────────


class TestUninstallCLI:
    """Integration tests for the uninstall command."""

    @pytest.fixture(autouse=True)
    def _isolate_integrations(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Explicit paths and OpenCode's own path discovery bypass the mocked home.
        monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "opencode"))
        monkeypatch.delenv("CODEX_HOME", raising=False)

    def test_nothing_to_remove(self, tmp_path: Path) -> None:
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, [])
        assert result.exit_code == 0
        assert "Nothing to remove" in result.output

    def test_dry_run_no_changes(self, tmp_path: Path) -> None:
        # Create mcp.json with ouroboros
        mcp_dir = tmp_path / ".claude"
        mcp_dir.mkdir()
        mcp_json = mcp_dir / "mcp.json"
        mcp_json.write_text(json.dumps({"mcpServers": {"ouroboros": {}}}))

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output
        # File should still contain ouroboros
        data = json.loads(mcp_json.read_text())
        assert "ouroboros" in data["mcpServers"]

    def test_yes_flag_skips_prompt(self, tmp_path: Path) -> None:
        # Use separate dirs to avoid .ouroboros being both project and home
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        project_dir = tmp_path / "project"
        project_dir.mkdir()

        data_dir = home_dir / ".ouroboros"
        data_dir.mkdir()
        (data_dir / "config.yaml").write_text("test")

        with (
            patch("pathlib.Path.home", return_value=home_dir),
            patch("pathlib.Path.cwd", return_value=project_dir),
        ):
            result = runner.invoke(app, ["-y"])

        assert result.exit_code == 0
        assert "has been removed" in result.output
        assert not data_dir.exists()

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    def test_keep_data_preserves_data_dir(self, tmp_path: Path, option: str) -> None:
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        project_dir = tmp_path / "project"
        project_config = project_dir / ".ouroboros"
        project_config.mkdir(parents=True)

        data_dir = home_dir / ".ouroboros"
        data_dir.mkdir()
        config = data_dir / "config.yaml"
        config.write_bytes(b"{}\n")

        with (
            patch("pathlib.Path.home", return_value=home_dir),
            patch("pathlib.Path.cwd", return_value=project_dir),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "Project config" in result.output
        assert "Data directory" not in result.output
        assert config.read_bytes() == b"{}\n"
        assert project_config.exists() == (option == "--dry-run")

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    def test_keep_data_from_home_preserves_state(self, tmp_path: Path, option: str) -> None:
        data = tmp_path / ".ouroboros"
        state = data / "data" / "auto_example.json"
        state.parent.mkdir(parents=True)
        state.write_bytes(b'{"saved": true}\n')
        config = data / "config.yaml"
        config.write_bytes(b"{}\n")
        # Keep another target so execution cannot pass by exiting early.
        mcp = tmp_path / ".claude" / "mcp.json"
        mcp.parent.mkdir()
        mcp.write_text('{"mcpServers": {"ouroboros": {}}}', encoding="utf-8")

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "Project config" not in result.output
        assert "Data directory" not in result.output
        assert state.read_bytes() == b'{"saved": true}\n'
        assert config.read_bytes() == b"{}\n"
        servers = json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]
        assert ("ouroboros" in servers) == (option == "--dry-run")

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    def test_keep_data_preserves_hard_linked_claude_files(
        self, tmp_path: Path, option: str
    ) -> None:
        data = tmp_path / ".ouroboros"
        data.mkdir()
        mcp = tmp_path / ".claude" / "mcp.json"
        mcp.parent.mkdir()
        document = tmp_path / "CLAUDE.md"
        originals = {
            mcp: b'{"mcpServers":{"ouroboros":{},"other":{}}}\n',
            document: b"Keep me\n<!-- ooo:START -->managed<!-- ooo:END -->\n",
        }
        for path, content in originals.items():
            saved = data / path.name
            saved.write_bytes(content)
            path.hardlink_to(saved)

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "MCP server registration" in result.output
        assert "CLAUDE.md integration block" in result.output
        for path, content in originals.items():
            saved = data / path.name
            assert saved.read_bytes() == content
            assert path.samefile(saved) == (option == "--dry-run")
        if option == "--yes":
            assert json.loads(mcp.read_bytes()) == {"mcpServers": {"other": {}}}
            assert document.read_text(encoding="utf-8") == "Keep me\n"

    @pytest.mark.parametrize("failure", ["read-only", "replace"])
    def test_keep_data_reports_failed_hard_link_replacement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        saved = tmp_path / ".ouroboros" / "saved.md"
        saved.parent.mkdir()
        original = b"<!-- ooo:START -->managed<!-- ooo:END -->\n"
        saved.write_bytes(original)
        document = tmp_path / "CLAUDE.md"
        document.hardlink_to(saved)
        if failure == "read-only":
            saved.chmod(0o444)
        else:
            monkeypatch.setattr(os, "replace", Mock(side_effect=PermissionError))

        try:
            with (
                patch("pathlib.Path.home", return_value=tmp_path),
                patch("pathlib.Path.cwd", return_value=tmp_path),
            ):
                result = runner.invoke(app, ["--keep-data", "--yes"])
        finally:
            if failure == "read-only":
                saved.chmod(0o600)

        assert result.exit_code == 1, result.output
        assert "partially removed" in result.output
        assert document.samefile(saved)
        assert saved.read_bytes() == original
        assert not list(tmp_path.glob(".CLAUDE.md.*.tmp"))

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("location", ["shared", "config", "bridge", "external", "parent"])
    def test_keep_data_protects_opencode_targets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, location: str
    ) -> None:
        data = tmp_path / ".ouroboros"
        data.mkdir()
        external = tmp_path / ".ouroboros-other"
        config_dir = data if location in {"shared", "bridge"} else external
        if location == "parent":
            config_dir = data / ".." / external.name
        plugin = config_dir / "plugins" / "ouroboros-bridge"
        plugin.mkdir(parents=True)
        marker = plugin / "fixture.ts"
        marker.write_bytes(b"bridge\n")
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config_dir))
        config = config_dir / "opencode.json"
        if location in {"config", "bridge"}:
            config = (data if location == "config" else external) / "custom" / "opencode.json"
            config.parent.mkdir(parents=True)
            monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        original = (
            json.dumps(
                {"mcp": {"ouroboros": {}, "other": {}}, "plugins": [str(plugin), "other"]}
            ).encode()
            + b"\r\n"
        )
        config.write_bytes(original)
        # An unrelated target must still be cleaned when OpenCode is protected.
        mcp = tmp_path / ".claude" / "mcp.json"
        mcp.parent.mkdir()
        mcp.write_bytes(b'{"mcpServers":{"ouroboros":{}}}')

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        dry_run = option == "--dry-run"
        edit_config = location in {"bridge", "external", "parent"}
        assert ("OpenCode MCP config" in result.output) == edit_config
        assert ("OpenCode bridge plugin entry" in result.output) == (location == "bridge")
        assert ("OpenCode bridge plugin" in result.output) == edit_config
        if dry_run or not edit_config:
            assert config.read_bytes() == original
        else:
            assert json.loads(config.read_bytes()) == {"mcp": {"other": {}}, "plugins": ["other"]}
        # A retained registration must not be left pointing to a deleted plugin.
        if dry_run or location not in {"external", "parent"}:
            assert marker.read_bytes() == b"bridge\n"
        else:
            assert not plugin.exists()
        assert ("ouroboros" in json.loads(mcp.read_bytes())["mcpServers"]) == dry_run

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("location", ["project", "skill", "alias"])
    def test_keep_data_protects_bridge_from_recursive_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, location: str
    ) -> None:
        project = tmp_path / "project" / ".ouroboros"
        skill = tmp_path / ".codex" / "skills" / "ouroboros"
        project.mkdir(parents=True)
        skill.mkdir(parents=True)
        config_dir = project if location == "project" else skill
        if location == "alias":
            if os.name == "nt":
                pytest.skip("Symlinks require Windows developer mode")
            # Removing either the link's parent or its destination breaks the registration.
            config_dir = project / "opencode"
            config_dir.symlink_to(skill, target_is_directory=True)

        bridge = config_dir / "plugins" / "ouroboros-bridge"
        bridge.mkdir(parents=True)
        marker = bridge / "index.ts"
        marker.write_bytes(b"bridge")
        config = tmp_path / ".ouroboros" / "opencode.json"
        config.parent.mkdir()
        original = json.dumps({"plugins": [str(bridge)]}).encode()
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config_dir))

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project.parent),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert config.read_bytes() == original
        assert marker.read_bytes() == b"bridge"
        assert "OpenCode bridge plugin" not in result.output
        # Only the independent cleanup target should be listed and removed.
        assert ("Project config" in result.output) == (location == "skill")
        assert ("Codex rules and skills" in result.output) == (location == "project")
        assert project.exists() == (option == "--dry-run" or location != "skill")
        assert skill.exists() == (option == "--dry-run" or location != "project")

    @staticmethod
    def _link_directory(link: Path, target: Path) -> None:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("route", ["data", "config", "absolute", "relative", "uri", "legacy"])
    def test_keep_data_preserves_traversal_links(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, route: str
    ) -> None:
        project = tmp_path / "project" / ".ouroboros"
        skill = tmp_path / ".codex" / "skills" / "ouroboros"
        project.mkdir(parents=True)
        skill.mkdir(parents=True)
        owner, independent = (skill, project) if route == "uri" else (project, skill)
        data = tmp_path / ".ouroboros"
        hop = owner / "via link"
        if route == "data":
            saved = tmp_path / "saved"
            saved.mkdir()
            self._link_directory(hop, saved)
            self._link_directory(data, hop)
        else:
            data.mkdir()
        config = data / "opencode.json"
        entries: dict[str, list] = {}
        if route == "config":
            self._link_directory(hop, data)
            config = hop / config.name
        elif route != "data":
            # A second matching entry can depend on a different route, even
            # when the canonical installation is already inside kept data.
            install = data if route == "uri" else tmp_path / "runtime"
            bridge = install / "plugins" / "ouroboros-bridge"
            bridge.mkdir(parents=True)
            (bridge / "ouroboros-bridge.ts").write_bytes(b"bridge")
            monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(install))
            self._link_directory(hop, install)
            alias = hop / bridge.relative_to(install)
            entries = {"plugins": [str(bridge), str(alias)]}
            if route == "relative":
                self._link_directory(tmp_path / "entry", hop)
                alias = tmp_path / "entry" / bridge.relative_to(install)
                entries["plugins"][1] = os.path.relpath(alias, config.parent)
            elif route == "uri":
                entries["plugins"][1] = {"package": alias.as_uri()}
            elif route == "legacy":
                entries = {"plugin": [str(alias / "ouroboros-bridge.ts")]}

        original = json.dumps(entries).encode() + b"\r\n"
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project.parent),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert ("Project config" in result.output) == (independent == project)
        assert ("Codex rules and skills" in result.output) == (independent == skill)
        assert independent.exists() == (option == "--dry-run")
        assert config.read_bytes() == original
        if entries:
            assert (alias / "ouroboros-bridge.ts").read_bytes() == b"bridge"

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("owner", ["project", "skill", "home", "editable", "alias", "blocked"])
    def test_cleanup_plans_nested_bridge_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, owner: str
    ) -> None:
        data = tmp_path / ".ouroboros"
        project = tmp_path / "project" / ".ouroboros"
        skill = tmp_path / ".codex" / "skills" / "ouroboros"
        parent = {"skill": skill, "home": data}.get(owner, project)
        bridge = parent / "plugins" / "ouroboros-bridge"
        bridge.mkdir(parents=True)
        project.parent.mkdir(exist_ok=True)
        config = (tmp_path if owner in {"home", "editable"} else data) / "opencode.json"
        config.parent.mkdir(exist_ok=True)
        original = json.dumps({"plugins": [str(bridge)]} if owner == "editable" else {}).encode()
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        config_dir = parent
        if owner == "alias":
            config_dir = tmp_path / "alias"
            self._link_directory(config_dir, parent)
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config_dir))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project.parent),
            patch("ouroboros.cli.commands.uninstall.shutil.rmtree", wraps=shutil.rmtree) as remove,
        ):
            if owner == "blocked":
                remove.side_effect = PermissionError("busy")
            args = [option] if owner == "home" else ["--keep-data", option]
            result = runner.invoke(app, args)

        blocked = owner == "blocked" and option == "--yes"
        assert result.exit_code == (1 if blocked else 0), result.output
        assert ("partially removed" in result.output) == blocked
        assert ("OpenCode bridge plugin" in result.output) == (owner == "editable")
        assert ("OpenCode bridge plugin entry" in result.output) == (owner == "editable")
        if option == "--dry-run":
            remove.assert_not_called()
            assert bridge.exists()
        else:
            remove.assert_called_once_with(parent)
            assert parent.exists() == blocked
        if owner == "editable" and option == "--yes":
            assert json.loads(config.read_bytes()) == {"plugins": []}
        else:
            assert config.read_bytes() == original

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("reciprocal", [False, True])
    def test_codex_cleanup_survives_removal_of_bridge_link(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, reciprocal: bool
    ) -> None:
        bridge = tmp_path / "opencode" / "plugins" / "ouroboros-bridge"
        bridge.mkdir(parents=True)
        codex = tmp_path / ".codex"
        codex.mkdir()
        external = tmp_path / "external"
        skill = external / "ouroboros"
        skill.mkdir(parents=True)
        sentinel = external / "unrelated.md"
        sentinel.write_bytes(b"keep")
        rule = external / "ouroboros.md"
        if os.name == "nt":
            rule.write_bytes(b"rule")
        else:
            rule.symlink_to(sentinel)
        # Both paths go through a link that disappears with the bridge.
        self._link_directory(bridge / "hop", external)
        for name in ("skills", "rules"):
            self._link_directory(codex / name, bridge / "hop")
        if reciprocal:
            # Reversing deletion order would strand the bridge instead.
            self._link_directory(skill / "engine", tmp_path / "opencode")
            monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(skill / "engine"))

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "Codex rules and skills" in result.output
        assert "OpenCode bridge plugin" in result.output
        assert bridge.exists() == (option == "--dry-run")
        assert skill.exists() == (option == "--dry-run")
        assert rule.exists() == (option == "--dry-run")
        assert sentinel.read_bytes() == b"keep"

    @pytest.mark.parametrize("nested", [False, True])
    def test_failed_bridge_edit_blocks_ancestor_but_not_independent_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool
    ) -> None:
        project = tmp_path / "project" / ".ouroboros"
        codex = project if nested else tmp_path / ".codex"
        monkeypatch.setenv("CODEX_HOME", str(codex))
        rule = codex / "rules" / "ouroboros.md"
        rule.parent.mkdir(parents=True)
        rule.write_bytes(b"rule")
        skill = codex / "skills" / "ouroboros"
        skill.mkdir(parents=True)
        bridge = project / "plugins" / "ouroboros-bridge"
        bridge.mkdir(parents=True)
        config = tmp_path / "opencode.json"
        original = json.dumps({"plugins": [str(bridge)]}).encode()
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(project))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project.parent),
            patch(
                "ouroboros.cli.commands.uninstall._write_opencode_uninstall_config",
                return_value=False,
            ),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 1, result.output
        assert "partially removed" in result.output
        assert config.read_bytes() == original
        assert bridge.exists()
        # Only the original project target covers the nested items in preview.
        assert ("Codex rules and skills" in result.output) == (not nested)
        assert not skill.exists()
        assert not rule.exists()

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    @pytest.mark.parametrize("layout", ["external", "editable", "malformed", "codex"])
    def test_cleanup_distinguishes_covered_and_independent_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, layout: str
    ) -> None:
        project = tmp_path / "project" / ".ouroboros"
        project.mkdir(parents=True)
        data = tmp_path / ".ouroboros"
        data.mkdir()
        config = data / "opencode.json"
        if layout == "external":
            # A link in the removed tree does not cover its external destination.
            external = tmp_path / "external"
            external.mkdir()
            self._link_directory(project / "link", external)
            monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(project / "link"))
            bridge = external / "plugins" / "ouroboros-bridge"
            bridge.mkdir(parents=True)
            config.write_bytes(b"{}")
        elif layout == "editable":
            # The registration itself will be removed, so its alias can go too.
            bridge = data / "plugins" / "ouroboros-bridge"
            bridge.mkdir(parents=True)
            self._link_directory(project / "alias", data)
            config = tmp_path / "opencode.json"
            alias = project / "alias" / bridge.relative_to(data)
            config.write_bytes(json.dumps({"plugins": [str(alias)]}).encode())
            monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(data))
        elif layout == "malformed":
            config.write_bytes(b"{")
        else:
            monkeypatch.setenv("CODEX_HOME", str(project))
            (project / "skills" / "ouroboros").mkdir(parents=True)
            (project / "rules").mkdir()
            (project / "rules" / "ouroboros.md").write_bytes(b"rule")
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project.parent),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "Project config" in result.output
        assert "Codex rules and skills" not in result.output
        assert project.exists() == (option == "--dry-run")
        if layout == "external":
            assert "OpenCode bridge plugin" in result.output
            assert bridge.exists() == (option == "--dry-run")
        elif layout == "editable":
            assert bridge.is_dir()
            assert bool(json.loads(config.read_bytes())["plugins"]) == (option == "--dry-run")
        elif layout == "malformed":
            assert config.read_bytes() == b"{"
            assert "Manual cleanup" not in result.output

    def test_keep_data_removes_unreferenced_external_bridge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = tmp_path / ".ouroboros" / "opencode.json"
        config.parent.mkdir()
        original = b'{"mcp":{"ouroboros":{}}}'
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        bridge = tmp_path / "opencode" / "plugins" / "ouroboros-bridge"
        bridge.mkdir(parents=True)

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 0, result.output
        assert not bridge.exists()
        assert config.read_bytes() == original

    @pytest.mark.parametrize("option", ["--dry-run", "--yes"])
    def test_keep_data_protects_nested_cleanup_targets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
    ) -> None:
        data = tmp_path / ".ouroboros"
        project = data / "project"
        codex = data / "codex"
        monkeypatch.setenv("CODEX_HOME", str(codex))
        files = {
            codex / "config.toml": (
                b'[mcp_servers.ouroboros]\ncommand = "uvx"\nargs = ["ouroboros", "mcp", "serve"]\n'
            ),
            codex / "rules" / "ouroboros.md": b"rule",
            codex / "skills" / "ouroboros" / "SKILL.md": b"skill",
            project / "CLAUDE.md": b"<!-- ooo:START -->managed<!-- ooo:END -->",
            project / ".ouroboros" / "state": b"saved",
        }
        for path, contents in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        external = tmp_path / "opencode" / "opencode.json"
        external.parent.mkdir()
        external.write_bytes(b'{"mcp":{"ouroboros":{}}}')

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project),
        ):
            result = runner.invoke(app, ["--keep-data", option])

        assert result.exit_code == 0, result.output
        assert "Codex" not in result.output
        assert "CLAUDE.md" not in result.output
        assert "Project config" not in result.output
        assert {path: path.read_bytes() for path in files} == files
        assert ("ouroboros" in json.loads(external.read_bytes())["mcp"]) == (option == "--dry-run")

    @pytest.mark.skipif(os.name == "nt", reason="Symlinks require Windows developer mode")
    def test_keep_data_protects_aliased_targets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data = tmp_path / "dotfiles"
        data.mkdir()
        (tmp_path / ".ouroboros").symlink_to(data, target_is_directory=True)
        config = data / "settings.json"
        original = b'{"mcp":{"ouroboros":{}}}'
        config.write_bytes(original)
        monkeypatch.setenv("OPENCODE_CONFIG", str(config))
        claude = tmp_path / ".claude"
        claude.mkdir()
        mcp = data / "mcp.json"
        mcp.write_bytes(b'{"mcpServers":{"ouroboros":{}}}')
        (claude / "mcp.json").symlink_to(mcp)
        project = tmp_path / "project"
        (project / ".ouroboros").mkdir(parents=True)

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 0, result.output
        assert not (project / ".ouroboros").exists()
        assert config.read_bytes() == original
        assert mcp.read_bytes() == b'{"mcpServers":{"ouroboros":{}}}'

    @pytest.mark.skipif(os.name == "nt", reason="Symlinks require Windows developer mode")
    def test_keep_data_preserves_rule_link_under_aliased_directory(self, tmp_path: Path) -> None:
        rules = tmp_path / ".ouroboros" / "rules"
        rules.mkdir(parents=True)
        codex = tmp_path / ".codex"
        codex.mkdir()
        (codex / "rules").symlink_to(rules, target_is_directory=True)
        external = tmp_path / "external.md"
        external.write_bytes(b"rule")
        link = rules / "ouroboros.md"
        link.symlink_to(external)

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 0, result.output
        assert link.is_symlink()
        assert link.readlink() == external
        assert external.read_bytes() == b"rule"
        assert "Codex rules" not in result.output

    def test_keep_data_recognizes_an_alias_of_home(self, tmp_path: Path) -> None:
        (tmp_path / "child").mkdir()
        data = tmp_path / ".ouroboros"
        data.mkdir()

        with (
            patch("pathlib.Path.home", return_value=tmp_path / "child" / ".."),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 0, result.output
        assert "--keep-data" in result.output
        assert "not installed" not in result.output
        assert data.is_dir()

    @pytest.mark.parametrize("blocked", [False, True])
    def test_shared_directory_is_removed_once_as_home_data(
        self, tmp_path: Path, blocked: bool
    ) -> None:
        data = tmp_path / ".ouroboros"
        data.mkdir()
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.shutil.rmtree", wraps=shutil.rmtree) as remove,
        ):
            if blocked:
                remove.side_effect = PermissionError("busy")
            result = runner.invoke(app, ["--yes"])

        assert "Project config" not in result.output
        assert "Data directory" in result.output
        remove.assert_called_once_with(data)
        assert data.exists() == blocked
        assert result.exit_code == (1 if blocked else 0), result.output
        assert ("partially removed" in result.output) == blocked

    def test_project_cleanup_without_home_data(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        config = project / ".ouroboros"
        config.mkdir(parents=True)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 0, result.output
        assert not config.exists()

    def test_uncertain_project_identity_preserves_files(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        config = project / ".ouroboros"
        config.mkdir(parents=True)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=project),
            patch("pathlib.Path.samefile", side_effect=PermissionError("denied")),
        ):
            result = runner.invoke(app, ["--keep-data", "--yes"])

        assert result.exit_code == 1, result.output
        assert "Manual cleanup required" in result.output
        assert config.exists()

    def test_expected_cleanup_failure_exits_nonzero(self, tmp_path: Path) -> None:
        """Automation must distinguish partial uninstall from complete cleanup."""
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        codex_config = home_dir / ".codex" / "config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text("[mcp_servers.ouroboros]\ncommand = [\n", encoding="utf-8")

        with (
            patch("pathlib.Path.home", return_value=home_dir),
            patch("pathlib.Path.cwd", return_value=project_dir),
        ):
            result = runner.invoke(app, ["-y"])

        assert result.exit_code == 1
        assert "partially removed" in result.output
        assert "~/.codex/config.toml" in result.output


# ── _remove_opencode_bridge_plugin ──────────────────────────────


class TestRemoveOpencodeBridgePlugin:
    """Tests for _remove_opencode_bridge_plugin helper.

    Reviewer suggestion #2: lock the file-precedence behavior to the same
    contract used by setup (opencode_config.py: .jsonc before .json).
    """

    def test_dual_config_prefers_jsonc_over_json(self, tmp_path: Path) -> None:
        """When both opencode.json and opencode.jsonc exist, .jsonc wins.

        This mirrors the precedence in opencode_config.py:find_opencode_config
        which checks .jsonc first. The uninstall must use the same file the
        setup wrote to — otherwise the plugin entry survives uninstall.
        """
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        plugin_path = str(plugin_dir / "ouroboros-bridge.ts")
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        # .jsonc has the plugin entry (this is the one setup writes to)
        jsonc = config_dir / "opencode.jsonc"
        jsonc.write_text(json.dumps({"plugin": [plugin_path]}))

        # .json does NOT have the plugin entry (stale / user-managed)
        json_file = config_dir / "opencode.json"
        json_file.write_text(json.dumps({"plugin": []}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        # .jsonc should have the entry removed
        data = json.loads(jsonc.read_text())
        assert plugin_path not in data["plugin"]
        # .json should be untouched
        data_json = json.loads(json_file.read_text())
        assert data_json["plugin"] == []

    def test_only_json_present(self, tmp_path: Path) -> None:
        """When only opencode.json exists, use it."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        plugin_path = str(plugin_dir / "ouroboros-bridge.ts")
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        json_file = config_dir / "opencode.json"
        json_file.write_text(json.dumps({"plugin": [plugin_path]}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        data = json.loads(json_file.read_text())
        assert plugin_path not in data["plugin"]

    def test_no_config_files_returns_true_if_dir_removed(self, tmp_path: Path) -> None:
        """When no config file exists, still returns True if plugin dir was removed."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        assert not plugin_dir.exists()

    def test_jsonc_with_comments_parsed_correctly(self, tmp_path: Path) -> None:
        """JSONC files with single-line comments should be parsed."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        plugin_path = str(plugin_dir / "ouroboros-bridge.ts")

        jsonc = config_dir / "opencode.jsonc"
        jsonc.write_text(f'// OpenCode config\n{{\n  "plugin": ["{plugin_path}"]\n}}\n')

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        data = json.loads(jsonc.read_text())  # rewritten without comments
        assert plugin_path not in data.get("plugin", [])


# ── Tail-match removal (PR #442 round-3 follow-up) ───────────────


class TestBridgeTailMatchRemoval:
    """Uninstall must remove bridge entries by tail-match, not exact path.

    Mirrors setup's dedupe logic so uninstall actually cleans stale entries
    from XDG reshuffles, root/sudo migrations, or path drift across installs.
    """

    def test_removes_stale_bridge_entry_from_legacy_path(self, tmp_path: Path) -> None:
        """Config holds a bridge entry from a *different* install path.

        Current-machine canonical path is `<tmp>/opencode/plugins/ouroboros-bridge/ouroboros-bridge.ts`
        but config lists a stale `/root/.config/opencode/plugins/ouroboros-bridge/ouroboros-bridge.ts`.
        Pre-fix: entry stays. Post-fix: tail match sweeps it.
        """
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        stale = "/root/.config/opencode/plugins/ouroboros-bridge/ouroboros-bridge.ts"
        json_file = config_dir / "opencode.json"
        json_file.write_text(json.dumps({"plugin": [stale, "other-plugin"]}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        data = json.loads(json_file.read_text())
        assert data["plugin"] == ["other-plugin"]

    def test_removes_multiple_stale_entries(self, tmp_path: Path) -> None:
        """Several bridge entries across XDG/root paths all get swept."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        entries = [
            str(plugin_dir / "ouroboros-bridge.ts"),  # canonical
            "/home/x/.config/opencode/plugins/ouroboros-bridge/ouroboros-bridge.ts",
            "/root/.config/opencode/plugins/ouroboros-bridge/ouroboros-bridge.ts",
            "keep-me",
        ]
        json_file = config_dir / "opencode.json"
        json_file.write_text(json.dumps({"plugin": entries}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        data = json.loads(json_file.read_text())
        assert data["plugin"] == ["keep-me"]

    def test_removes_windows_separator_entry(self, tmp_path: Path) -> None:
        """Windows-style backslash path also tail-matches."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        win_entry = (
            r"C:\Users\x\AppData\Roaming\OpenCode\plugins\ouroboros-bridge\ouroboros-bridge.ts"
        )
        json_file = config_dir / "opencode.json"
        json_file.write_text(json.dumps({"plugin": [win_entry]}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = _remove_opencode_bridge_plugin(dry_run=False)

        assert result is True
        data = json.loads(json_file.read_text())
        assert data["plugin"] == []

    def test_preserves_unrelated_plugins(self, tmp_path: Path) -> None:
        """Non-bridge entries must not be touched."""
        config_dir = tmp_path / "opencode"
        config_dir.mkdir(parents=True)
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "ouroboros-bridge.ts").write_text("// bridge")

        json_file = config_dir / "opencode.json"
        unrelated = [
            "plugins/other-thing/index.ts",
            "plugins/ouroboros-bridge/something-else.ts",  # wrong filename
            "plugins/not-bridge/ouroboros-bridge.ts",  # wrong subdir
        ]
        json_file.write_text(json.dumps({"plugin": unrelated}))

        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            # Dir removal still returns True even if config unchanged.
            _remove_opencode_bridge_plugin(dry_run=False)

        data = json.loads(json_file.read_text())
        assert data["plugin"] == unrelated


# ── Locale independence ──────────────────────────────────────────


class TestConfigEncodingLocaleIndependence:
    """CLAUDE.md I/O must not depend on the process locale.

    ``ouroboros uninstall`` reads the project CLAUDE.md during its target scan
    and rewrites it when removing the managed block. Both used the platform
    default encoding, so on any non-UTF-8 ANSI code page (cp936, cp1252) a
    UTF-8 CLAUDE.md aborted the command with UnicodeDecodeError before
    anything was removed.
    """

    def test_documented_dry_run_survives_non_utf8_locale(self, tmp_path: Path) -> None:
        """`ouroboros uninstall --dry-run` must exit 0 under a non-UTF-8 default encoding."""
        script = textwrap.dedent(
            """
            import locale
            from pathlib import Path
            import subprocess
            import sys

            preferred = locale.getpreferredencoding(False)
            if "utf" in preferred.lower():
                print(f"BADENV preferred={preferred}")
                sys.exit(2)

            project = Path(sys.argv[1])
            (project / "CLAUDE.md").write_text(
                "\\n".join(
                    [
                        "# 项目说明",
                        "",
                        "<!-- ooo:START -->",
                        "## Ouroboros 集成",
                        "运行 `ouroboros init` 完成初始化。",
                        "<!-- ooo:END -->",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            completed = subprocess.run(
                [sys.executable, "-m", "ouroboros", "uninstall", "--dry-run"],
                cwd=project,
                capture_output=True,
            )
            sys.stderr.write(completed.stderr.decode("utf-8", "replace")[-2000:])
            print(f"RETURNCODE={completed.returncode}")
            print("OK" if completed.returncode == 0 else "FAIL")
            """
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PYTHON", "OUROBOROS", "LC_", "LANG"))
        }
        # The child must reach the CLAUDE.md encoding failure, not die while
        # drawing a Rich panel: under LC_ALL=C stdout is ASCII, and a box border
        # or the em dash in the final "Dry run — no changes made." line, cannot be encoded.
        # PYTHONIOENCODING only sets the console encoding, so
        # locale.getpreferredencoding() stays non-UTF-8 and file I/O keeps the
        # default encoding this test is about.
        env.update(
            {
                "PYTHONUTF8": "0",
                "PYTHONIOENCODING": "utf-8",
                "LC_ALL": "C",
                "LANG": "C",
                "HOME": str(tmp_path),
                "USERPROFILE": str(tmp_path),
                "OUROBOROS_TELEMETRY": "0",
                "OUROBOROS_DASHBOARD": "0",
            }
        )
        # The child must import the same package the parent is testing.
        if os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        # The program goes through a UTF-8 script file, not -c: under the C
        # locale the child cannot decode a non-ASCII command line, while
        # Python source files are UTF-8 by default regardless of locale.
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        script_path = tmp_path / "locale_uninstall_repro.py"
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(script_path), str(project_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        assert "BADENV" not in result.stdout, (
            f"could not force a non-UTF-8 default encoding: stdout={result.stdout!r}"
        )
        assert result.returncode == 0 and "OK" in result.stdout, (
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )

    def test_gbk_claude_md_is_skipped_and_left_byte_identical(self, tmp_path: Path) -> None:
        """A CLAUDE.md that is not valid UTF-8 is skipped, not rewritten."""
        claude_md = tmp_path / "CLAUDE.md"
        original = ("# 项目说明\n\n<!-- ooo:START -->\n## Ouroboros\n<!-- ooo:END -->\n").encode(
            "gbk"
        )
        claude_md.write_bytes(original)

        result = _remove_claude_md_block(tmp_path, dry_run=False)

        assert result is False
        assert claude_md.read_bytes() == original

    @pytest.mark.parametrize("arguments", [["--dry-run"], ["--yes"], []])
    def test_scan_warns_for_undecodable_claude_md(
        self, tmp_path: Path, arguments: list[str]
    ) -> None:
        """The pre-flight target scan must not abort on a CLAUDE.md it cannot decode."""
        (tmp_path / "CLAUDE.md").write_bytes(
            b"# \xff\xfe broken\n\n<!-- ooo:START -->\n<!-- ooo:END -->\n"
        )

        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            result = runner.invoke(app, arguments)

        assert result.exit_code == 0
        assert "UnicodeDecodeError" not in repr(result.exception)
        assert "Could not read" in result.output, result.output
        assert (tmp_path / "CLAUDE.md").read_bytes() == (
            b"# \xff\xfe broken\n\n<!-- ooo:START -->\n<!-- ooo:END -->\n"
        )


class TestOpenCodeV2BridgeRemoval:
    @pytest.mark.parametrize(
        "foreign",
        ["file://[x/y", "bad\x00path", {"package": "file://[x/y"}, {"package": "bad\x00path"}],
    )
    def test_malformed_foreign_entry_does_not_abort_removal(self, tmp_path: Path, foreign) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.json"
        target = str(config_dir / "plugins" / "ouroboros-bridge")
        config.write_text(json.dumps({"plugins": [foreign, target]}), encoding="utf-8")
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert _remove_opencode_bridge_plugin(dry_run=False)
        assert json.loads(config.read_text(encoding="utf-8"))["plugins"] == [foreign]

    def test_removes_v2_directory_entry_and_preserves_other_entries(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.json"
        target = str(config_dir / "plugins" / "ouroboros-bridge")
        config.write_text(json.dumps({"plugins": ["other", target, {"name": "foreign"}]}))
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert _remove_opencode_bridge_plugin(dry_run=False)
        assert json.loads(config.read_text())["plugins"] == ["other", {"name": "foreign"}]

    def test_v2_jsonc_comments_are_not_destroyed(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.jsonc"
        original = "// user comment\n" + json.dumps(
            {"plugins": [str(config_dir / "plugins" / "ouroboros-bridge")]}
        )
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert config.read_text() == original

    def test_v2_dry_run_does_not_change_files(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        original = json.dumps({"plugins": [str(plugin_dir)], "plugin": ["other"]})
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert _remove_opencode_bridge_plugin(dry_run=True)
        assert config.read_text() == original
        assert plugin_dir.is_dir()

    def test_v2_commented_config_keeps_bridge_directory(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.jsonc"
        original = "// preserve\n" + json.dumps({"plugins": [str(plugin_dir)]})
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert plugin_dir.is_dir()
        assert config.read_text() == original

    def test_v2_mixed_generations_are_removed_without_touching_other_keys(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.json"
        original = {
            "plugin": ["/x/plugins/ouroboros-bridge/ouroboros-bridge.ts", "v1-other"],
            "plugins": [
                str(config_dir / "plugins" / "ouroboros-bridge").replace("/", "\\"),
                "v2-other",
            ],
            "untouched": {"hello": "world"},
        }
        config.write_text(json.dumps(original))
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert _remove_opencode_bridge_plugin(dry_run=False)
        assert json.loads(config.read_text()) == {
            "plugin": ["v1-other"],
            "plugins": ["v2-other"] if os.name == "nt" else original["plugins"],
            "untouched": {"hello": "world"},
        }

    def test_public_cli_preserves_commented_v2_and_mcp_configuration(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.jsonc"
        original = "// keep user comment\n" + json.dumps(
            {
                "mcp": {"ouroboros": {"type": "local", "command": ["uvx"]}},
                "plugins": [str(plugin_dir), "unrelated"],
            }
        )
        config.write_text(original)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code != 0
        assert "Cannot safely edit" in result.output
        assert config.read_text() == original
        assert plugin_dir.is_dir()

    def test_config_write_failure_does_not_delete_bridge_directory(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        original = json.dumps({"plugins": [str(plugin_dir)]})
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
            patch(
                "ouroboros.cli.commands.uninstall._write_opencode_uninstall_config",
                return_value=False,
            ),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert config.read_text() == original
        assert plugin_dir.is_dir()

    def test_unrelated_directory_suffix_is_preserved(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.json"
        foreign = str(tmp_path / "foreign" / "plugins" / "ouroboros-bridge")
        config.write_text(json.dumps({"plugins": [foreign]}))
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert json.loads(config.read_text())["plugins"] == [foreign]

    def test_duplicate_keys_are_not_rewritten_or_deleted(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        original = '{"plugins": [' + json.dumps(str(plugin_dir)) + '], "plugins": ["other"]}'
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert config.read_text() == original
        assert plugin_dir.is_dir()

    def test_malformed_configuration_leaves_bridge_directory(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        original = '{ "plugins": ['
        config.write_text(original)
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert not _remove_opencode_bridge_plugin(dry_run=False)
        assert config.read_text() == original
        assert plugin_dir.is_dir()

    def test_public_cli_removes_mcp_and_v2_bridge_from_strict_json(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        config.write_text(
            json.dumps(
                {
                    "mcp": {"ouroboros": {"type": "local", "command": ["uvx"]}, "other": {}},
                    "plugins": [str(plugin_dir), "unrelated"],
                }
            )
        )
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text()) == {"mcp": {"other": {}}, "plugins": ["unrelated"]}
        assert not plugin_dir.exists()

    @pytest.mark.parametrize("kind", ["relative", "file_uri", "object_relative", "object_uri"])
    def test_public_cli_removes_v2_path_forms_from_explicit_config(
        self, tmp_path: Path, kind: str
    ) -> None:
        config_dir = tmp_path / "opencode space"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        custom = tmp_path / "custom"
        custom.mkdir()
        config = custom / "opencode.json"
        entry = plugin_dir.as_uri() if kind.endswith("uri") else os.path.relpath(plugin_dir, custom)
        plugin = {"package": entry, "options": {"x": 1}} if kind.startswith("object") else entry
        unrelated = {"package": "other-package", "options": {"x": 2}}
        config.write_text(json.dumps({"plugins": [plugin, unrelated]}))
        with (
            patch.dict(os.environ, {"OPENCODE_CONFIG": str(config)}),
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text())["plugins"] == [unrelated]
        assert not plugin_dir.exists()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permits literal backslashes in names")
    @pytest.mark.parametrize("kind", ["path", "uri", "object_path", "object_uri"])
    def test_public_cli_preserves_distinct_literal_backslash_plugin(
        self, tmp_path: Path, kind: str
    ) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        foreign_dir = config_dir / "plugins\\ouroboros-bridge"
        foreign_dir.mkdir()
        value = foreign_dir.as_uri() if kind.endswith("uri") else str(foreign_dir)
        foreign = {"package": value} if kind.startswith("object") else value
        config = config_dir / "opencode.json"
        config.write_text(json.dumps({"plugins": [plugin_dir.as_uri(), foreign]}))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text())["plugins"] == [foreign]
        assert foreign_dir.is_dir()
        assert not plugin_dir.exists()

    def test_file_uri_decodes_once_and_preserves_distinct_percent_path(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "opencode 한글"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        unrelated = (config_dir / "plugins" / "ouroboros%2dbridge").as_uri()
        config.write_text(json.dumps({"plugins": [plugin_dir.as_uri(), unrelated]}))
        with (
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            assert _remove_opencode_bridge_plugin(dry_run=False)
        assert json.loads(config.read_text())["plugins"] == [unrelated]

    def test_public_cli_handles_encoded_separator_and_preserves_external_uri(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "opencode 한글"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.json"
        target = plugin_dir.as_uri().replace("/plugins/", "%2Fplugins%2F")
        other = (tmp_path / "foreign" / "plugins" / "ouroboros-bridge").as_uri()
        percent = (config_dir / "plugins" / "ouroboros%2dbridge").as_uri()
        config.write_text(json.dumps({"plugins": [target, other, percent]}))
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text())["plugins"] == [other, percent]
        assert not plugin_dir.exists()

    @pytest.mark.parametrize("directory_exists", [False, True])
    @pytest.mark.parametrize("include_mcp", [False, True])
    def test_preview_marks_commented_v2_as_manual_without_promising_removal(
        self, tmp_path: Path, directory_exists: bool, include_mcp: bool
    ) -> None:
        config_dir = tmp_path / "opencode"
        plugin_dir = config_dir / "plugins" / "ouroboros-bridge"
        config_dir.mkdir(parents=True)
        if directory_exists:
            plugin_dir.mkdir(parents=True)
        config = config_dir / "opencode.jsonc"
        data: dict = {"plugins": [str(plugin_dir), "other"]}
        if include_mcp:
            data["mcp"] = {"ouroboros": {"type": "local", "command": ["uvx"]}}
        original = "// preserve user comment\n" + json.dumps(data)
        config.write_text(original)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            preview = runner.invoke(app, ["--dry-run", "--keep-data"])
            execute = runner.invoke(app, ["-y", "--keep-data"])
        assert preview.exit_code == 0, preview.output
        assert "Manual cleanup required" in preview.output
        assert "Will remove:" not in preview.output
        assert "Nothing to remove" not in preview.output
        assert execute.exit_code != 0
        assert "Manual cleanup required" in execute.output
        assert config.read_text() == original
        assert plugin_dir.exists() is directory_exists

    def test_preview_of_editable_v2_matches_actual_entry_removal(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.json"
        target = str(config_dir / "plugins" / "ouroboros-bridge")
        original = json.dumps({"plugins": [target, "other"]})
        config.write_text(original)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            preview = runner.invoke(app, ["--dry-run", "--keep-data"])
            assert config.read_text() == original
            execute = runner.invoke(app, ["-y", "--keep-data"])
        assert preview.exit_code == 0
        assert "Will remove:" in preview.output
        assert "OpenCode bridge plugin entry" in preview.output
        assert "Manual cleanup required" not in preview.output
        assert execute.exit_code == 0, execute.output
        assert json.loads(config.read_text())["plugins"] == ["other"]

    def test_unrelated_only_v2_jsonc_does_not_require_manual_cleanup(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.jsonc"
        original = '// unrelated\n{"plugins": ["other-plugin"]}\n'
        config.write_text(original)
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert "Nothing to remove" in result.output
        assert "Manual cleanup required" not in result.output
        assert config.read_text() == original

    def test_unrelated_v2_jsonc_remains_untouched_when_other_target_exists(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "opencode"
        config_dir.mkdir()
        config = config_dir / "opencode.jsonc"
        original = '// unrelated\n{"plugins": ["other-plugin"]}\n'
        config.write_text(original)
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# Keep\n<!-- ooo:START -->\nours\n<!-- ooo:END -->\n")
        with (
            patch("pathlib.Path.home", return_value=tmp_path),
            patch("pathlib.Path.cwd", return_value=tmp_path),
            patch("ouroboros.cli.commands.uninstall.opencode_config_dir", return_value=config_dir),
            patch("ouroboros.cli.opencode_config.opencode_config_dir", return_value=config_dir),
        ):
            result = runner.invoke(app, ["--keep-data", "-y"])
        assert result.exit_code == 0, result.output
        assert "Manual cleanup required" not in result.output
        assert "Cannot safely edit" not in result.output
        assert config.read_text() == original
        assert "ooo:START" not in claude_md.read_text()
