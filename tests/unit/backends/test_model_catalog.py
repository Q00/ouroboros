"""Tests for the per-backend model catalog and installed-CLI detection (#1412)."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from ouroboros.backends import llm_backend_choices, runtime_backend_choices
from ouroboros.backends import model_catalog as mc
from ouroboros.config._model_defaults import (
    DEFAULT_HAIKU_MODEL,
    DEFAULT_OPUS_MODEL,
    DEFAULT_SONNET_MODEL,
)


@pytest.mark.parametrize("backend", runtime_backend_choices())
def test_every_runtime_backend_has_catalog_with_models(backend: str) -> None:
    catalog = mc.get_model_catalog(backend)
    assert catalog.backend == backend
    assert len(catalog.models) >= 1
    assert catalog.default_model == catalog.models[0]


@pytest.mark.parametrize("backend", sorted({*runtime_backend_choices(), *llm_backend_choices()}))
def test_every_backend_declares_model_selection(backend: str) -> None:
    """Model resolution reads this field; no backend may be left undeclared."""
    assert mc.get_model_catalog(backend).model_selection in {"alias", "sentinel", "explicit"}


def test_model_selection_per_backend() -> None:
    """Only the Claude CLI family takes tier aliases; only provider-owned ids stay explicit."""
    selections = {
        backend: mc.get_model_catalog(backend).model_selection
        for backend in {*runtime_backend_choices(), *llm_backend_choices()}
    }
    assert {name for name, value in selections.items() if value == "alias"} == {
        "claude",
        "claude_mcp",
    }
    assert {name for name, value in selections.items() if value == "explicit"} == {
        "litellm",
        "copilot",
    }


@pytest.mark.parametrize("backend", ["gemini", "goose", "host", "codex_mcp"])
def test_self_selecting_runtimes_offer_the_sentinel_not_claude_ids(backend: str) -> None:
    """These CLIs choose their own model; a Claude id would run as ``--model claude-...``."""
    catalog = mc.get_model_catalog(backend)
    assert catalog.default_model == mc.DEFAULT_MODEL_SENTINEL
    assert DEFAULT_OPUS_MODEL not in catalog.models
    assert mc.uses_default_model_sentinel(backend) is True


@pytest.mark.parametrize("backend", ["claude", "claude_code", "claude_mcp"])
def test_claude_catalog_lists_provider_resolved_aliases_first(backend: str) -> None:
    """Claude Code resolves the aliases per provider; concrete ids stay as exact pins."""
    catalog = mc.get_model_catalog(backend)
    assert catalog.models[:3] == ("opus", "sonnet", "haiku")
    assert catalog.default_model == "opus"
    # Persisted concrete ids remain valid selections after the aliases.
    assert catalog.models[3:5] == (DEFAULT_OPUS_MODEL, DEFAULT_SONNET_MODEL)
    assert len(set(catalog.models)) == len(catalog.models)
    assert "claude-haiku-4-5-20251001" not in catalog.models


def test_claude_catalog_keeps_the_concrete_haiku_pin() -> None:
    assert mc.model_choices("claude")[3:] == (
        DEFAULT_OPUS_MODEL,
        DEFAULT_SONNET_MODEL,
        DEFAULT_HAIKU_MODEL,
    )


def test_codex_catalog_offers_known_models_after_sentinel() -> None:
    choices = mc.model_choices("codex")
    assert choices[0] == mc.DEFAULT_MODEL_SENTINEL
    assert "gpt-6.1-sol" in choices


def test_default_model_sentinel_support_follows_backend_contract() -> None:
    assert mc.uses_default_model_sentinel("codex") is True
    assert mc.uses_default_model_sentinel("codex_cli") is True
    assert mc.uses_default_model_sentinel("zcode") is True
    assert mc.uses_default_model_sentinel("zcode_cli") is True
    assert mc.uses_default_model_sentinel("claude") is False
    assert mc.uses_default_model_sentinel("claude_code") is False


def test_alias_resolves_to_canonical_catalog() -> None:
    assert mc.get_model_catalog("claude_code") is mc.get_model_catalog("claude")
    assert mc.get_model_catalog("codex_cli") is mc.get_model_catalog("codex")


def test_litellm_catalog_is_custom_only() -> None:
    catalog = mc.get_model_catalog("litellm")
    assert catalog.models == ()
    assert catalog.default_model == mc.DEFAULT_MODEL_SENTINEL


def test_ourocode_catalog_lists_supported_acp_selectors() -> None:
    catalog = mc.get_model_catalog("ourocode")
    assert catalog.models == ("claude", "claude_api", "codex", "gemini")
    assert catalog.default_model == "claude"


def test_unknown_backend_raises() -> None:
    with pytest.raises(ValueError, match="No model catalog"):
        mc.get_model_catalog("not-a-backend")


@pytest.mark.parametrize(
    ("prefix", "flash", "m3"),
    [
        ("minimax/", "MiniMax-M3.1-Flash", "MiniMax-M3"),
        ("minimax-cn/", "MiniMax-M3.1-Flash", "MiniMax-M3"),
        ("openrouter/minimax/", "minimax-m3.1-flash:free", "minimax-m3"),
        ("opencode/", "minimax-m3.1-flash-free", "minimax-m3"),
    ],
)
def test_recommended_minimax_models_preserve_availability_and_other_routes(prefix, flash, m3):
    models = (
        "other/model",
        prefix + m3,
        prefix + "MiniMax-M2.7",
        prefix + "MiniMax-Text-01",
        prefix + "abab6.5s-chat",
        prefix + flash,
        "minimax/speech-02-hd",
        "opencode/minimax-music-01",
        "custom/MiniMax-M2.7",
    )
    assert mc.recommended_cli_models("opencode", models) == (
        "other/model",
        prefix + flash,
        prefix + m3,
        "minimax/speech-02-hd",
        "opencode/minimax-music-01",
        "custom/MiniMax-M2.7",
    )
    assert mc.recommended_cli_models("opencode", (prefix + m3,)) == (prefix + m3,)
    assert mc.recommended_cli_models("opencode", (prefix + "MiniMax-M2.7",)) == ()
    assert mc.recommended_cli_models("other", models) == models


@pytest.mark.parametrize("prefix", ["minimax/", "minimax-cn/"])
def test_recommended_minimax_models_keep_m4_when_listed(prefix):
    m4 = prefix + "MiniMax-M4"
    flash = prefix + "MiniMax-M3.1-Flash"
    assert mc.recommended_cli_models("opencode", (flash, m4)) == (m4, flash)
    assert mc.recommended_cli_models("opencode", (flash,)) == (flash,)


def test_gateway_flash_ids_are_not_interchangeable():
    models = (
        "openrouter/minimax/minimax-m3.1-flash",
        "opencode/minimax-m3.1-flash",
        "openrouter/minimax/minimax-m3.1-flash:free",
        "opencode/minimax-m3.1-flash-free",
    )
    assert mc.recommended_cli_models("opencode", models) == models[2:]


def test_refresh_models_without_list_args_degrades_to_none() -> None:
    for backend in runtime_backend_choices():
        if mc.get_model_catalog(backend).list_args is None:
            assert mc.refresh_models(backend) is None


def test_opencode_ships_verified_list_args() -> None:
    assert mc.get_model_catalog("opencode").list_args == ("models",)


def test_grok_ships_verified_list_args() -> None:
    assert mc.get_model_catalog("grok").list_args == ("models",)


def test_kiro_ships_verified_list_args() -> None:
    assert mc.get_model_catalog("kiro").list_args == ("chat", "--listmodels", "-f", "json")


def test_grok_static_catalog_lists_known_models_after_sentinel() -> None:
    choices = mc.model_choices("grok")
    assert choices[0] == mc.DEFAULT_MODEL_SENTINEL
    assert "grok-build" in choices
    assert "grok-composer-2.5-fast" in choices


def test_grok_models_parser_extracts_bulleted_ids() -> None:
    raw = (
        "You are logged in with grok.com.\n\n"
        "Default model: grok-composer-2.5-fast\n\n"
        "Available models:\n"
        "  - grok-build\n"
        "  * grok-composer-2.5-fast (default)\n"
    )
    assert mc._parse_grok_models(raw) == ("grok-build", "grok-composer-2.5-fast")


def test_grok_models_parser_ignores_headers_and_blanks() -> None:
    assert mc._parse_grok_models("You are logged in.\nDefault model: x\n") == ()


def test_kiro_models_parser_accepts_string_list() -> None:
    raw = '["auto", "claude-sonnet-4.6", "auto", "  "]'
    assert mc._parse_kiro_models(raw) == ("auto", "claude-sonnet-4.6")


def test_kiro_models_parser_accepts_record_payloads() -> None:
    raw = (
        '{"models": ['
        '{"id": "claude-opus-5", "name": "Claude Opus 5"},'
        '{"modelId": "claude-sonnet-4.6"},'
        '{"value": "auto"},'
        '{"name": "display-only"},'
        "7]}"
    )
    assert mc._parse_kiro_models(raw) == ("claude-opus-5", "claude-sonnet-4.6", "auto")


@pytest.mark.parametrize("raw", ["", "not-json", "{}", '{"models": {}}'])
def test_kiro_models_parser_rejects_unusable_payload(raw: str) -> None:
    assert mc._parse_kiro_models(raw) == ()


def test_refresh_models_grok_uses_custom_parser(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: "/bin/grok")

    class _Result:
        stdout = "Available models:\n  - grok-build\n  * grok-composer-2.5-fast (default)\n"

    monkeypatch.setattr(mc.subprocess, "run", lambda *_a, **_k: _Result())
    assert mc.refresh_models("grok") == ("grok-build", "grok-composer-2.5-fast")


def test_refresh_models_kiro_uses_json_parser(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: "/bin/kiro-cli")
    captured: dict[str, object] = {}

    class _Result:
        stdout = '{"models":[{"id":"auto"},{"id":"claude-opus-5"}]}'

    def _fake_run(argv, **kwargs):
        captured["argv"] = argv
        return _Result()

    monkeypatch.setattr(mc.subprocess, "run", _fake_run)
    assert mc.refresh_models("kiro") == ("auto", "claude-opus-5")
    assert captured["argv"] == ("/bin/kiro-cli", "chat", "--listmodels", "-f", "json")


def test_refresh_models_kiro_retries_newer_flag_spelling(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: "/bin/kiro-cli")
    calls: list[tuple[str, ...]] = []

    class _Result:
        stdout = '["auto", "claude-sonnet-4.6"]'

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(2, argv)
        return _Result()

    monkeypatch.setattr(mc.subprocess, "run", _fake_run)
    assert mc.refresh_models("kiro") == ("auto", "claude-sonnet-4.6")
    assert calls == [
        ("/bin/kiro-cli", "chat", "--listmodels", "-f", "json"),
        ("/bin/kiro-cli", "chat", "--list-models", "--format", "json"),
    ]


def test_refresh_models_uninstalled_cli_degrades_to_none(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: None)
    assert mc.refresh_models("opencode") is None


def test_refresh_models_failing_command_degrades_to_none(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: "/bin/opencode")

    def _boom(*args, **kwargs):
        raise subprocess.SubprocessError("listing failed")

    monkeypatch.setattr(mc.subprocess, "run", _boom)
    assert mc.refresh_models("opencode") is None


def test_refresh_models_parses_one_model_per_line(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda _name: "/bin/opencode")
    captured: dict[str, object] = {}

    class _Result:
        stdout = "model-a\n  model-b  \n\n"

    def _fake_run(argv, **kwargs):
        captured["argv"] = argv
        return _Result()

    monkeypatch.setattr(mc.subprocess, "run", _fake_run)
    assert mc.refresh_models("opencode") == ("model-a", "model-b")
    assert captured["argv"] == ("/bin/opencode", "models")


def test_detect_backend_cli_prefers_executable_configured_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from ouroboros.config import loader as config_loader

    cli = tmp_path / "codex"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setattr(config_loader, "get_codex_cli_path", lambda: str(cli))
    monkeypatch.setattr(mc.shutil, "which", lambda _name: "/usr/bin/should-not-win")
    assert mc.detect_backend_cli("codex") == str(cli)


def test_detect_backend_cli_ignores_stale_configured_path(monkeypatch) -> None:
    from ouroboros.config import loader as config_loader

    monkeypatch.setattr(config_loader, "get_codex_cli_path", lambda: "/opt/bin/missing-codex")
    monkeypatch.setattr(mc.shutil, "which", lambda _name: "/usr/bin/codex")
    assert mc.detect_backend_cli("codex") == "/usr/bin/codex"


def test_detect_backend_cli_uses_configured_ourocode_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from ouroboros.config import loader as config_loader

    cli = tmp_path / "ourocode"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setattr(config_loader, "get_ourocode_cli_path", lambda: str(cli))
    monkeypatch.setattr(mc.shutil, "which", lambda _name: "/usr/bin/should-not-win")
    assert mc.detect_backend_cli("ourocode") == str(cli)


def test_detect_backend_cli_falls_back_to_path_lookup(monkeypatch) -> None:
    from ouroboros.config import loader as config_loader

    monkeypatch.setattr(config_loader, "get_hermes_cli_path", lambda: None)
    monkeypatch.setattr(mc.shutil, "which", lambda _name: "/usr/local/bin/hermes")
    assert mc.detect_backend_cli("hermes") == "/usr/local/bin/hermes"


def test_detect_backend_cli_missing_everywhere_returns_none(monkeypatch) -> None:
    from ouroboros.config import loader as config_loader

    monkeypatch.setattr(config_loader, "get_pi_cli_path", lambda: None)
    monkeypatch.setattr(mc.shutil, "which", lambda _name: None)
    assert mc.detect_backend_cli("pi") is None


def test_detect_backend_cli_litellm_has_no_cli() -> None:
    assert mc.detect_backend_cli("litellm") is None


def test_installed_backends_covers_all_runtime_backends(monkeypatch) -> None:
    monkeypatch.setattr(mc, "detect_backend_cli", lambda name: f"/bin/{name}")
    result = mc.installed_backends()
    assert set(result) == set(runtime_backend_choices())


def test_configured_default_model_hermes(monkeypatch, tmp_path) -> None:
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / "config.yaml").write_text(
        "model:\n  default: gpt-9-hermes\n  provider: openai-codex\n"
    )
    monkeypatch.setattr(mc.Path, "home", classmethod(lambda _cls: tmp_path))
    assert mc.configured_default_model("hermes") == "gpt-9-hermes"


def test_configured_default_model_codex(monkeypatch, tmp_path) -> None:
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text('model = "gpt-9-codex"\n')
    monkeypatch.setattr(mc.Path, "home", classmethod(lambda _cls: tmp_path))
    assert mc.configured_default_model("codex") == "gpt-9-codex"


def test_configured_default_model_codex_uses_codex_home(monkeypatch, tmp_path) -> None:
    codex_home = tmp_path / "custom-codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-9-codex-home"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert mc.configured_default_model("codex") == "gpt-9-codex-home"


def test_configured_default_model_missing_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mc.Path, "home", classmethod(lambda _cls: tmp_path))
    assert mc.configured_default_model("hermes") is None
    assert mc.configured_default_model("codex") is None


def test_configured_default_model_malformed_never_raises(monkeypatch, tmp_path) -> None:
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / "config.yaml").write_text("model: [broken\n")
    monkeypatch.setattr(mc.Path, "home", classmethod(lambda _cls: tmp_path))
    assert mc.configured_default_model("hermes") is None


def test_configured_default_model_non_sentinel_backend() -> None:
    assert mc.configured_default_model("claude") is None
