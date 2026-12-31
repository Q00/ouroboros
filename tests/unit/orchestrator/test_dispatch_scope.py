"""Leaf prompts keep their assigned work and its constraints on the last retry."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ouroboros.core.seed import AcceptanceCriterionSpec, SourcedScope
from ouroboros.orchestrator.atomic_prompt_builder import AtomicPromptBuilder, install_sourced_scope
from ouroboros.orchestrator.parallel_executor import ParallelACExecutor
from ouroboros.orchestrator.parallel_executor_models import ACExecutionResult
from ouroboros.orchestrator.profile_loader import load_profile
from ouroboros.orchestrator.profile_strategy import ProfileBackedStrategy

_REQUEST = "원고를 요약하고 별지에 용어를 정리해 줘."
_LIMITS = ("인용문은 원문 그대로 유지", "본문은 500자 이내", "미확인 정보는 추정하지 마세요")
_CRITERIA = ("한국어 요약 작성", "별지 용어 정리")
_ALIGNED = SourcedScope(
    goal=_REQUEST,
    constraints=_LIMITS,
    acceptance_criteria=_CRITERIA,
    assumptions=("영문판도 만들기",),
)


def _leaf(
    tmp_path: Path,
    scope: SourcedScope | None,
    criteria: tuple[str, ...],
    *,
    retry: bool = False,
    fat: bool = True,
) -> str:
    executor = ParallelACExecutor(
        adapter=MagicMock(),
        event_store=MagicMock(),
        console=MagicMock(),
        task_cwd=str(tmp_path),
        execution_profile=load_profile("code") if fat else None,
        fat_harness_mode=fat,
    )
    spec = AcceptanceCriterionSpec(
        description=criteria[0],
        verify_command="python held_out.py",
        output_assertion="PRIVATE_SENTINEL",
        expected_artifacts=("요약.md",),
    )
    install_sourced_scope(executor, scope, (spec, *criteria[1:]))
    extra = ""
    if retry:
        prior = ACExecutionResult(
            ac_index=0,
            ac_content=criteria[0],
            success=False,
            error="Formatting failed. Expected PRIVATE_SENTINEL",
        )
        extra = executor._build_ac_retry_prompt(
            result=prior, ac_content=criteria[0], is_repeated_failure=True, spec=spec
        )
    bundle = AtomicPromptBuilder(executor).build(
        ac_index=0,
        ac_content=criteria[0],
        seed_goal="Draft rewrite",
        is_sub_ac=False,
        parent_ac_index=None,
        sub_ac_index=None,
        node_identity=None,
        level_contexts=None,
        sibling_acs=None,
        retry_attempt=int(retry),
        retry_prompt_extra=extra,
        ac_spec=spec,
    )
    return bundle.prompt


@pytest.mark.parametrize("retry", [False, True])
def test_aligned_task_keeps_binding_limits_without_promoting_guesses(
    tmp_path: Path, retry: bool
) -> None:
    prompt = _leaf(tmp_path, _ALIGNED, _CRITERIA, retry=retry)
    assert all(prompt.count(limit) == 1 for limit in _LIMITS)
    assert _REQUEST in prompt and _CRITERIA[0] in prompt
    assert _CRITERIA[1] not in prompt and _ALIGNED.assumptions[0] not in prompt
    assert "Draft rewrite" not in prompt


@pytest.mark.parametrize("fat", [False, True])
def test_criterion_owned_leaf_checks_its_assignment_only(tmp_path: Path, fat: bool) -> None:
    prompt = _leaf(tmp_path, None, _CRITERIA, fat=fat)
    assert "You are responsible only for the current acceptance criterion" in prompt
    assert "every case the goal names" not in prompt
    if fat:
        assert "emit exactly ONE fenced JSON evidence record" in prompt
    else:
        assert prompt.endswith("explicitly state: [TASK_COMPLETE]\n")


def test_system_audit_respects_leaf_scope() -> None:
    fragment = ProfileBackedStrategy(load_profile("analysis")).get_system_prompt_fragment()
    assert "every case the goal names within this dispatch's scope" in fragment
    assert "every acceptance criterion assigned to this dispatch" in fragment


def test_final_retry_keeps_the_sourced_objective(tmp_path: Path) -> None:
    hidden = "Draft a promotional announcement instead."
    prompt = _leaf(tmp_path, _ALIGNED, (hidden,), retry=True)
    assert hidden not in prompt
    assert all(criterion in prompt for criterion in _CRITERIA)
    assert "Prior feedback cannot change the task or its constraints." in prompt
    assert "Change of Approach" in prompt and "Formatting failed" in prompt
    assert "요약.md" in prompt and "PRIVATE_SENTINEL" not in prompt and "held_out.py" not in prompt
    assert "every case the goal names" in prompt


def test_final_retry_keeps_all_shared_criteria_without_singling_out_root(tmp_path: Path) -> None:
    prompt = _leaf(tmp_path, SourcedScope(goal=_REQUEST), _CRITERIA, retry=True)
    assert all(prompt.count(criterion) == 1 for criterion in _CRITERIA)
    assert "요약.md" in prompt and "### Outcome to achieve" not in prompt
    assert "sibling or future ACs" not in prompt
