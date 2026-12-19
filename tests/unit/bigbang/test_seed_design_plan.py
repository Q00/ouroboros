"""Design ideas may guide a worker without changing the requested outcomes."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ouroboros.bigbang.interview import InterviewState
from ouroboros.bigbang.seed_generator import SeedGenerator
from ouroboros.core.seed import SeedMetadata
from ouroboros.core.seed_contract import SeedContract
from ouroboros.core.seed_contract_prompt import render_seed_contract_for_execution
from ouroboros.core.types import Result
from tests.unit.bigbang.test_seed_generator import (
    create_low_ambiguity_score,
    create_mock_completion_response,
    create_valid_extraction_response,
)

_GOAL = "Create and list tasks offline"
_BASE = create_valid_extraction_response(
    goal=_GOAL, constraints='["Offline only"]', acceptance_criteria="Create tasks | List tasks"
)
_OPTION = {"criterion": 2, "approach": "Group by day", "tradeoff": "More scrolling"}


@pytest.fixture
def generator(tmp_path: Path) -> SeedGenerator:
    return SeedGenerator(llm_adapter=AsyncMock(), output_dir=tmp_path)


def test_both_extraction_prompts_describe_the_plan(generator: SeedGenerator) -> None:
    for prompt in (
        generator._build_extraction_user_prompt(_GOAL),
        generator._build_retry_prompt(_GOAL, "invalid output", "parse error"),
    ):
        assert "DESIGN_PLAN:" in prompt
        for key in _OPTION:
            assert f'"{key}"' in prompt


@pytest.mark.parametrize("suffix", ["", "\nDESIGN_PLAN: []"])
def test_absent_or_empty_plan_preserves_legacy_seed(generator: SeedGenerator, suffix: str) -> None:
    parsed = generator._parse_extraction_response(_BASE + suffix)
    seed = generator._build_seed(parsed, SeedMetadata(interview_id="legacy"))
    assert "assumptions" not in seed.to_dict()
    assert "design_plan" not in seed.to_dict()


@pytest.mark.parametrize(
    "plan",
    [
        *(json.dumps([{**_OPTION, "criterion": i}]) for i in (0, -1, 3, True, 1.0, "1")),
        json.dumps([{**_OPTION, "verify": "extra"}]),
        json.dumps([{**_OPTION, "approach": "a\nb"}]),
        json.dumps([{**_OPTION, "tradeoff": "a\rb"}]),
        json.dumps([{**_OPTION, "approach": "  "}]),
        json.dumps([{**_OPTION, "tradeoff": ""}]),
        json.dumps([{**_OPTION, "approach": 42}]),
        json.dumps([{**_OPTION, "tradeoff": None}]),
        json.dumps([_OPTION, {**_OPTION, "criterion": 3}]),
        '[{"criterion":1,"approach":"a"}]',
        '[{"criterion":1,"criterion":2,"approach":"a","tradeoff":"b"}]',
        "[]\nDESIGN_PLAN: []",
        "{}",
        "[null]",
        "not JSON",
    ],
)
def test_rejects_invalid_plan_before_building_seed(generator: SeedGenerator, plan: str) -> None:
    with pytest.raises(ValueError, match="DESIGN_PLAN"):
        generator._parse_extraction_response(f"{_BASE}\nDESIGN_PLAN: {plan}")


async def test_retry_keeps_design_only_in_non_binding_assumptions(tmp_path: Path) -> None:
    adapter = AsyncMock()
    generator = SeedGenerator(llm_adapter=adapter, output_dir=tmp_path)
    base = _BASE + '\nASSUMPTIONS: ["Single user"]'
    adapter.complete.side_effect = [
        Result.ok(create_mock_completion_response(f"{base}\nDESIGN_PLAN: {json.dumps([item])}"))
        for item in ({**_OPTION, "criterion": 3}, _OPTION)
    ]
    state = InterviewState(interview_id="delegated-list", initial_context=_GOAL)
    state.record_answer("How should tasks be organized?", "Choose the layout for me.")
    result = await generator.generate(state, create_low_ambiguity_score())
    assert result.is_ok, result.error
    assert adapter.complete.await_count == 2
    seed = result.value
    contract = SeedContract.from_seed(seed)
    option = "Design option for AC 2 — Group by day (trade-off: More scrolling)"
    assert contract.assumptions == ("Single user", option)
    prompt = render_seed_contract_for_execution(contract)
    assert prompt.count(option) == 1
    _, section = prompt.split("## Assumptions (non-binding)")
    assert option in section.split("\n## ", 1)[0]
    assert "Discard any option that conflicts with the goal" in section
    assert contract.goal == _GOAL
    assert contract.constraints == ("Offline only",)
    assert contract.acceptance_criteria == ("Create tasks", "List tasks")
    assert "design_plan" not in seed.to_dict()
