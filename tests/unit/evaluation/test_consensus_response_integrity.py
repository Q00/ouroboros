"""Ambiguous model answers cannot supply a decision to Stage 3."""

from unittest.mock import AsyncMock

import pytest

from ouroboros.core.types import Result
from ouroboros.evaluation.consensus import (
    ConsensusConfig,
    ConsensusEvaluator,
    _parse_judgment_response,
    parse_vote_response,
)
from ouroboros.evaluation.models import EvaluationContext
from ouroboros.providers.base import CompletionResponse, UsageInfo

_DUPLICATE_VOTE = '{"approved":false,"approved":true}'


@pytest.mark.parametrize("payload", [_DUPLICATE_VOTE, '["approved"]'])
def test_vote_requires_one_unambiguous_object(payload: str) -> None:
    assert parse_vote_response(payload, "voter").is_err


@pytest.mark.parametrize(
    "payload",
    [r'{"verdict":"rejected","ver\u0064ict":"approved"}', '["verdict"]'],
)
def test_fenced_judgment_requires_one_unambiguous_object(payload: str) -> None:
    assert _parse_judgment_response(f"```json\n{payload}\n```", "judge").is_err


@pytest.mark.asyncio
@pytest.mark.parametrize("single_model", [False, True])
@pytest.mark.parametrize(
    ("ambiguous", "field"),
    [
        (_DUPLICATE_VOTE, "duplicate_key"),
        ('{"approved":false,"confidence":0.9,"confidence":0.2}', "duplicate_key"),
        ('{"approved":false}\n{"approved":true}', "response"),
        ('["approved"]', "response"),
        (r'{"approved":false,"approv\u0065d":true}', "duplicate_key"),
        ("No decision", "response"),
    ],
)
async def test_ambiguous_dissent_cannot_be_discarded_to_reach_quorum(
    ambiguous: str, field: str, single_model: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = AsyncMock()
    adapter.complete.side_effect = [
        Result.ok(CompletionResponse(content=payload, model="m", usage=UsageInfo(0, 0, 0)))
        for payload in ('{"approved":true}', '{"approved":true}', ambiguous)
    ]
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    models = ("openrouter/a", "openrouter/b", "openrouter/c") if single_model else ("a", "b", "c")
    config = ConsensusConfig(models=models, majority_threshold=0.75)
    evaluator = ConsensusEvaluator(adapter, config)
    context = EvaluationContext(execution_id="e", seed_id="s", current_ac="확인", artifact="결과")
    result = await evaluator.evaluate(context)

    assert result.is_err
    assert result.error.field == field
