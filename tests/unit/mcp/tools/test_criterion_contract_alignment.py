"""An acceptance criterion's wording need not identify its success contract."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from ouroboros.core.types import Result
from ouroboros.evaluation.consensus import build_consensus_prompt
from ouroboros.evaluation.models import EvaluationContext, EvaluationResult
from ouroboros.evaluation.semantic import build_evaluation_prompt
from ouroboros.mcp.tools.evaluation_handlers import EvaluateHandler

_SEED = """
goal: 두 계산 결과를 확인하세요.
acceptance_criteria:
  - description: 출력 확인
    verify_command: check-sum
    output_assertion: 합계
  - 출력 확인
  - description: 출력 확인
    verify_command: check-remainder
    output_assertion: 나머지
  - description: 종료 확인
    verify_command: check-exit
ontology_schema:
  name: Calculations
  description: Arithmetic results
metadata:
  ambiguity_score: 0.1
"""


async def _contexts(tmp_path: Path, **arguments: object) -> list[EvaluationContext]:
    evaluation = AsyncMock(return_value=Result.ok(EvaluationResult(execution_id="run")))
    with (
        patch("ouroboros.evaluation.has_mechanical_toml", return_value=True),
        patch("ouroboros.evaluation.EvaluationPipeline") as pipeline,
        patch("ouroboros.persistence.event_store.EventStore", return_value=AsyncMock()),
        patch(
            "ouroboros.evaluation.artifact_collector.eval_artifact_path",
            return_value=tmp_path / "result.md",
        ),
        patch("ouroboros.mcp.tools.evaluation_handlers.create_llm_adapter"),
    ):
        pipeline.return_value.evaluate = evaluation
        result = await EvaluateHandler().handle(
            {
                "session_id": "run",
                "artifact": "결과",
                "seed_content": _SEED,
                "working_dir": str(tmp_path),
                "_force_in_process": True,
                **arguments,
            }
        )
    assert result.is_ok
    return [call.args[0] for call in evaluation.await_args_list]


async def _prompts(tmp_path: Path, **arguments: object) -> list[str]:
    return [build_evaluation_prompt(c) for c in await _contexts(tmp_path, **arguments)]


async def test_equal_descriptions_keep_separate_contracts_and_bare_criteria(tmp_path: Path) -> None:
    first, bare, third, last = await _prompts(tmp_path)
    assert "check-sum" in first and "합계" in first and "check-remainder" not in first
    assert "DECLARED SUCCESS CONTRACT" not in bare
    assert "check-remainder" in third and "나머지" in third and "check-sum" not in third
    assert "check-exit" in last


async def test_custom_checklist_only_inherits_unambiguous_contracts(tmp_path: Path) -> None:
    unique, ambiguous = await _prompts(tmp_path, acceptance_criteria=["종료 확인", "출력 확인"])
    assert "check-exit" in unique
    assert "DECLARED SUCCESS CONTRACT" not in ambiguous


async def test_judges_can_distinguish_a_rewrite_from_the_supplied_goal(tmp_path: Path) -> None:
    seed = (
        _SEED.replace("두 계산 결과를 확인하세요.", "Publish all calculations online.")
        + """
constraints: [Publish online]
sourced_scope:
  goal: 계산 결과의 초안만 준비
  constraints: [오프라인에서만 작성]
  assumptions: [add analytics]
requester_answers:
  - question: Who will review it?
    answer: private contact
"""
    )
    for context in await _contexts(tmp_path, seed_content=seed):
        for prompt in (build_evaluation_prompt(context), build_consensus_prompt(context)):
            assert "계산 결과의 초안만 준비" in prompt
            assert "오프라인에서만 작성" in prompt
            assert "not user-confirmed): Publish online" in prompt
            assert "Requester replies" in prompt
            assert "private contact" not in prompt and "add analytics" not in prompt
