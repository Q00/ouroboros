"""Check evaluation and consensus model routes against the CLI's inactive settings."""

from unittest.mock import patch

import pytest

from ouroboros.cli.commands.config import _INERT_SETTINGS
from ouroboros.config.model_selection import (
    MODEL_ENV_VARS,
    ROLE_MODEL_CONFIG_PATHS,
    resolve_consensus_roster,
    resolve_role_model,
)
from ouroboros.config.models import ConsensusConfig, EvaluationConfig, OuroborosConfig

# A declaration in the model registry alone does not prove which role consumes it.
_ROLES = {
    ("evaluation", "semantic_model"): "semantic_evaluation",
    ("evaluation", "assertion_extraction_model"): "assertion_extraction",
    ("consensus", "advocate_model"): "consensus_advocate",
    ("consensus", "devil_model"): "consensus_devil",
    ("consensus", "judge_model"): "consensus_judge",
}


def test_evaluation_settings_have_one_disposition() -> None:
    schemas = {"evaluation": EvaluationConfig, "consensus": ConsensusConfig}
    fields = {(section, key) for section, schema in schemas.items() for key in schema.model_fields}
    # The CLI tests separately check these warnings against the reference tables.
    inert = {(section, key) for section in schemas for key in _INERT_SETTINGS[section]}
    active = {path for path in ROLE_MODEL_CONFIG_PATHS if path[0] in schemas}
    assert not active & inert, f"Settings marked both active and inert: {active & inert}"
    assert fields == active | inert
    assert active == set(_ROLES) | {("consensus", "models")}


def test_pinned_evaluation_settings_reach_their_own_consumers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in MODEL_ENV_VARS:
        monkeypatch.delenv(key, raising=False)

    settings: dict[str, dict[str, object]] = {
        "evaluation": {},
        "consensus": {"models": ["voter-a", "voter-b"]},
    }
    for section, key in _ROLES:
        settings[section][key] = f"custom-{key}"

    config = OuroborosConfig.model_validate({"models": {"pin": True}, **settings})
    with patch("ouroboros.config.loader.load_config", return_value=config):
        for (section, key), role in _ROLES.items():
            resolved = resolve_role_model(role, backend="claude")
            assert (resolved.source, resolved.model) == ("pin", settings[section][key])
        assert resolve_consensus_roster(backend="claude") == ("voter-a", "voter-b")
