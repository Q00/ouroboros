"""Stage 1 reuse, the advisory prompt and displayed comparisons must match the gates."""

import pytest

from ouroboros.evaluation.executed_evidence import render_executed_evidence
from ouroboros.evaluation.models import (
    CheckResult,
    CheckType,
    EvaluationContext,
    EvaluationResult,
    MechanicalDisposition,
    MechanicalResult,
    SemanticResult,
    decide_final_approval,
)
from ouroboros.evaluation.semantic import build_evaluation_prompt
from ouroboros.evaluation.trigger import TriggerContext, check_consensus_trigger


def test_reusing_checks_cannot_turn_an_unexplained_aggregate_failure_into_approval() -> None:
    test = CheckResult(CheckType.TEST, True, "완료", executed=True)
    package = CheckResult(CheckType.CHECK_PACKAGE, True, "조건 확인", executed=True)
    stage1 = MechanicalResult(False, (test,))
    assert stage1.disposition is MechanicalDisposition.NO_EVIDENCE
    for reused in (stage1.command_checks(), stage1.with_recorded((package,))):
        assert not decide_final_approval(
            stage1_result=reused, stage2_result=None, stage3_result=None
        )
        assert reused.disposition is MechanicalDisposition.NO_EVIDENCE
        assert "aggregate" in (EvaluationResult("run", reused).failure_reason or "")


def test_reusing_checks_removes_only_the_previous_criterion_failure() -> None:
    test = CheckResult(CheckType.TEST, True, "완료", executed=True)
    failed = CheckResult(CheckType.CHECK_PACKAGE, False, "조건 미충족", executed=True)
    passed = CheckResult(CheckType.CHECK_PACKAGE, True, "조건 충족", executed=True)
    stage1 = MechanicalResult(False, (test, failed))
    assert stage1.disposition is MechanicalDisposition.EXECUTED_FAIL
    assert stage1.command_checks() == MechanicalResult(True, (test,))
    assert stage1.with_recorded((passed,)) == MechanicalResult(True, (test, passed))
    assert stage1.with_recorded((failed,)).disposition is MechanicalDisposition.EXECUTED_FAIL

    broken = CheckResult(CheckType.TEST, False, "실패", executed=True)
    mixed = MechanicalResult(False, (broken, failed))
    assert mixed.with_recorded((passed,)).disposition is MechanicalDisposition.EXECUTED_FAIL


def test_failed_package_cannot_mask_a_preexisting_unverified_aggregate_on_reuse() -> None:
    test = CheckResult(CheckType.TEST, True, "완료", executed=True)
    failed = CheckResult(CheckType.CHECK_PACKAGE, False, "조건 미충족", executed=True)
    passed = CheckResult(CheckType.CHECK_PACKAGE, True, "조건 충족", executed=True)
    original = MechanicalResult(False, (test,))
    rejected = original.with_recorded((failed,))
    assert rejected.disposition is MechanicalDisposition.EXECUTED_FAIL
    assert rejected.command_checks() == original
    for reused in (rejected, rejected.command_checks()):
        replaced = reused.with_recorded((passed,))
        assert replaced.disposition is MechanicalDisposition.NO_EVIDENCE
        assert not decide_final_approval(
            stage1_result=replaced, stage2_result=None, stage3_result=None
        )


def test_reuse_preserves_stage1_report_fields() -> None:
    from ouroboros.mcp.tools.evaluation_stage1_report import serialize_stage1_result

    stage1 = MechanicalResult(False, (CheckResult(CheckType.TEST, True, "완료", executed=True),))
    failed = CheckResult(CheckType.CHECK_PACKAGE, False, "조건 미충족", executed=True)
    report = serialize_stage1_result(stage1.with_recorded((failed,)))
    assert report is not None
    assert set(report) == {"passed", "executed_evidence", "coverage_score", "checks"}


def test_prompt_omits_unconfirmed_execution_even_beside_real_evidence() -> None:
    context = EvaluationContext("run", "seed", "두 조건을 확인", "보고서")
    unconfirmed = CheckResult(
        CheckType.TEST,
        True,
        "미실행",
        details={"command": ["check"], "stdout_tail": "확인되지 않은 결과"},
        executed="false",  # type: ignore[arg-type]
    )
    stage1 = MechanicalResult(True, (unconfirmed,))
    assert stage1.disposition is MechanicalDisposition.NO_EVIDENCE
    assert "## EXECUTED EVIDENCE" not in build_evaluation_prompt(context, stage1)

    recorded = CheckResult(CheckType.CHECK_PACKAGE, True, "두 번째 조건 확인", executed=True)
    prompt = build_evaluation_prompt(context, stage1.with_recorded((recorded,)))
    assert "두 번째 조건 확인" in prompt
    assert "확인되지 않은 결과" not in prompt


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(CheckType.TEST, "exit code 1, failed"), (CheckType.CHECK_PACKAGE, "- fail: 실패")],
)
def test_truthy_non_boolean_check_outcome_is_never_shown_as_passing(
    kind: CheckType, expected: str
) -> None:
    check = CheckResult(
        kind,
        "false",  # type: ignore[arg-type]
        "실패",
        details={"command": ["check"], "return_code": 1},
        executed=True,
    )
    stage1 = MechanicalResult(True, (check,))
    assert stage1.disposition is MechanicalDisposition.EXECUTED_FAIL
    assert expected in render_executed_evidence(stage1)


def test_missing_command_details_do_not_imply_an_observed_exit_code() -> None:
    stage1 = MechanicalResult(True, (CheckResult(CheckType.TEST, True, "완료", executed=True),))
    assert "command ran, exit code unknown, passed" in render_executed_evidence(stage1)


def test_non_boolean_timeout_does_not_hide_the_recorded_exit_code() -> None:
    check = CheckResult(
        CheckType.TEST,
        True,
        "완료",
        details={"command": ["검토"], "return_code": 0, "timed_out": "false"},
        executed=True,
    )
    evidence = render_executed_evidence(MechanicalResult(True, (check,)))
    assert "`검토` ran, exit code 0, passed" in evidence


def test_score_below_gate_is_not_displayed_as_equal_to_it() -> None:
    stage1 = MechanicalResult(True, (CheckResult(CheckType.TEST, True, "완료", executed=True),))
    stage2 = SemanticResult(0.799, True, 0.9, 0.1, 0.1, "검토")
    approved = decide_final_approval(stage1_result=stage1, stage2_result=stage2, stage3_result=None)
    assert not approved
    result = EvaluationResult("run", stage1, stage2, final_approved=approved)
    assert "semantic score 0.799 < 0.80" in (result.failure_reason or "")


@pytest.mark.parametrize(
    "context",
    [TriggerContext("run", drift_score=0.3001), TriggerContext("run", uncertainty_score=0.3001)],
)
def test_consensus_trigger_explains_the_strict_comparison(context: TriggerContext) -> None:
    decision, _ = check_consensus_trigger(context).value
    assert decision.should_trigger
    assert "0.3001 exceeds threshold 0.3" in decision.reason
