"""Formal evaluation runs the verification command each criterion declares."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from ouroboros.core.seed import AcceptanceCriterionSpec
from ouroboros.core.types import Result
from ouroboros.evaluation.consensus import _review_artifact
from ouroboros.evaluation.executed_evidence import render_executed_evidence
from ouroboros.evaluation.models import (
    CheckResult,
    CheckType,
    EvaluationContext,
    MechanicalDisposition,
    MechanicalResult,
    SemanticResult,
)
from ouroboros.mcp.tools.evaluation_handlers import EvaluateHandler
from ouroboros.mcp.tools.evaluation_seed_commands import seed_command_evidence

_PROJECT_TESTS = CheckResult(CheckType.TEST, passed=True, message="ok", executed=True)


def _spec(command: str, **fields: object) -> AcceptanceCriterionSpec:
    return AcceptanceCriterionSpec(description="works", verify_command=command, **fields)


async def _check(spec: AcceptanceCriterionSpec, root: Path) -> CheckResult:
    ((check,),) = await seed_command_evidence((spec,), root)
    return check


async def test_the_exit_status_and_the_declared_output_decide(tmp_path: Path) -> None:
    passed = await _check(_spec("echo total 42", output_assertion="total 42"), tmp_path)
    wrong_output = await _check(_spec("echo total 41", output_assertion="total 42"), tmp_path)
    failed = await _check(_spec("echo broken; exit 3"), tmp_path)

    no_file = await _check(_spec("exit 0", expected_artifacts=("report.md",)), tmp_path)

    assert (no_file.passed, no_file.executed) == (False, True)
    assert "report.md" in no_file.message
    assert (passed.passed, passed.executed) == (True, True)
    assert (wrong_output.passed, wrong_output.executed) == (False, True)
    assert (failed.passed, failed.executed) == (False, True)
    assert "broken" in failed.details["stdout_tail"]


async def test_the_report_never_carries_the_command_or_the_expected_output(tmp_path: Path) -> None:
    check = await _check(_spec("echo total 42", output_assertion="total 42"), tmp_path)

    assert "total 42" not in repr(check)

    # The cut would fall inside the expected value.
    spec = _spec("cat out.txt", output_assertion="answer-" + "42" * 20)
    (tmp_path / "out.txt").write_text(spec.output_assertion + "x" * 480, encoding="utf-8")
    assert "4242" not in repr(await _check(spec, tmp_path))


@pytest.mark.parametrize(
    "command", ["no-such-command-here", "touch created-by-check", "sleep 30"], ids=str
)
async def test_a_command_that_cannot_judge_leaves_other_evidence_alone(
    tmp_path: Path, command: str
) -> None:
    config = AsyncMock()
    config.execution.run_verify_commands = True
    config.execution.verify_command_timeout_seconds = 1
    with patch("ouroboros.mcp.tools.evaluation_seed_commands.load_config", return_value=config):
        check = await _check(_spec(command), tmp_path)

    assert not check.executed
    alone = MechanicalResult(passed=True, checks=()).with_recorded((check,))
    assert alone.disposition is MechanicalDisposition.NO_EVIDENCE
    beside_tests = MechanicalResult(passed=True, checks=(_PROJECT_TESTS,)).with_recorded((check,))
    assert beside_tests.disposition is MechanicalDisposition.EXECUTED_PASS


async def test_one_run_answers_every_criterion_and_shows_none_of_their_values(
    tmp_path: Path,
) -> None:
    log = tmp_path / "log"
    root = tmp_path / "project"
    root.mkdir()
    command = f"echo run >> {log}; echo total-42 count-19"
    specs = [_spec(command, output_assertion=text) for text in ("total-42", "count-19", "lost-7")]

    checks = [check for (check,) in await seed_command_evidence(specs, root)]

    assert log.read_text() == "run\n"
    assert [check.passed for check in checks] == [True, True, False]
    assert not any(value in repr(checks) for value in ("total-42", "count-19", "lost-7"))


@pytest.mark.parametrize("unusable", ["absent", "alias"])
@pytest.mark.parametrize("missing_first", [False, True])
async def test_an_unusable_directory_never_borrows_another_result(
    tmp_path: Path, missing_first: bool, unusable: str
) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to("real", target_is_directory=True)
    usable = {"verify_cwd": "real"} if unusable == "alias" else {}
    specs = [_spec("echo good", **usable), _spec("echo good", verify_cwd=unusable)]
    if missing_first:
        specs.reverse()

    executed = [check.executed for (check,) in await seed_command_evidence(specs, tmp_path)]

    assert executed == ([False, True] if missing_first else [True, False])


async def test_overlapping_hidden_values_leave_no_part_behind(tmp_path: Path) -> None:
    specs = [
        _spec("cat out.txt", output_assertion="status READY"),
        _spec("cat out.txt", output_assertion="READY SECRET-42"),
    ]
    (tmp_path / "out.txt").write_text("status READY SECRET-42", encoding="utf-8")

    checks = await seed_command_evidence(specs, tmp_path)

    assert all(check.passed for (check,) in checks)
    assert "SECRET" not in repr(checks)


async def test_a_seed_command_that_crashes_fails(tmp_path: Path) -> None:
    ((check,),) = await seed_command_evidence((_spec("kill -TERM $$"),), tmp_path)

    assert check.executed and not check.passed


async def test_a_missing_artifact_named_like_a_hidden_value_is_not_repeated(
    tmp_path: Path,
) -> None:
    ((check,),) = await seed_command_evidence(
        (_spec("exit 0", expected_artifacts=("result-547.txt",)),),
        tmp_path,
        hidden=("result-547.txt",),
    )

    assert not check.passed and "artifacts are missing" in check.message
    assert "547" not in repr(check)


async def test_values_of_criteria_not_evaluated_here_stay_hidden(tmp_path: Path) -> None:
    ((check,),) = await seed_command_evidence(
        (_spec("echo SECRET-42"),), tmp_path, hidden=("SECRET-42",)
    )

    assert check.passed and "SECRET-42" not in repr(check)


async def test_criteria_that_share_a_command_run_it_once(tmp_path: Path) -> None:
    log = tmp_path / "log"
    root = tmp_path / "project"
    root.mkdir()
    spec = _spec(f"echo run >> {log}")

    evidence = await seed_command_evidence((spec, None, spec), root)

    assert log.read_text() == "run\n"
    assert evidence[0] == evidence[2] and evidence[0][0].executed
    assert evidence[1] == ()


@pytest.mark.parametrize("between", ["touch result.txt", "rm -f result.txt"])
async def test_a_command_in_between_does_not_change_an_earlier_result(
    tmp_path: Path, between: str
) -> None:
    present = between.startswith("rm")
    if present:
        (tmp_path / "result.txt").touch()
    needs = {"expected_artifacts": ("result.txt",)}

    (first,), (middle,), (last,) = await seed_command_evidence(
        (_spec("echo ok", **needs), _spec(between, **needs), _spec("echo ok", **needs)), tmp_path
    )

    assert not middle.executed
    assert first.executed and last.executed
    assert first.passed is last.passed is present


@pytest.mark.parametrize("target", ["loop", "x" * 256])
async def test_a_link_that_leads_nowhere_affects_only_its_own_criterion(
    tmp_path: Path, target: str
) -> None:
    (tmp_path / "loop").symlink_to(target)

    (good,), (nowhere,), (absent,) = await seed_command_evidence(
        (
            _spec("echo ok"),
            _spec("true", verify_cwd="loop"),
            _spec("echo ok", expected_artifacts=("loop",)),
        ),
        tmp_path,
    )

    assert good.executed and good.passed
    assert not nowhere.executed
    assert absent.executed and not absent.passed


@pytest.mark.parametrize("target", ["loop", "x" * 256])
@pytest.mark.parametrize("ending", ["", "; exit 127"])
async def test_a_command_that_makes_a_link_to_nowhere_affects_only_its_criterion(
    tmp_path: Path, ending: str, target: str
) -> None:
    (made,), (good,), (later,) = await seed_command_evidence(
        (
            _spec(f"ln -s {target} loop{ending}", expected_artifacts=("loop",)),
            _spec("echo ok"),
            _spec("true", verify_cwd="loop"),
        ),
        tmp_path,
    )

    assert not made.executed and not later.executed
    assert good.executed and good.passed


async def test_turning_verify_commands_off_runs_nothing(tmp_path: Path) -> None:
    config = AsyncMock()
    config.execution.run_verify_commands = False
    log = tmp_path / "log"
    with patch("ouroboros.mcp.tools.evaluation_seed_commands.load_config", return_value=config):
        assert await seed_command_evidence((_spec(f"touch {log}"),), tmp_path) == ((),)
    assert not log.exists()


def test_seed_evidence_belongs_to_its_criterion_and_reaches_the_reviewers() -> None:
    check = CheckResult(CheckType.SEED_COMMAND, False, "failed", {"return_code": 1}, executed=True)
    stage1 = MechanicalResult(passed=True, checks=(_PROJECT_TESTS,)).with_recorded((check,))
    assert stage1.disposition is MechanicalDisposition.EXECUTED_FAIL
    assert stage1.command_checks().disposition is MechanicalDisposition.EXECUTED_PASS
    assert "verify_command of this criterion" in render_executed_evidence(stage1)

    context = EvaluationContext(
        execution_id="e", seed_id="s", current_ac="ac", artifact="a", recorded_checks=(check,)
    )
    assert "Seed verification command for this criterion: failed" in _review_artifact(context)


async def test_a_project_without_tests_is_judged_by_its_seed_commands(tmp_path: Path) -> None:
    """The reproduced defect: every working criterion was reported as unverified."""
    (tmp_path / "greeting.txt").write_text("hello\n", encoding="utf-8")
    seed = {
        "goal": "A greeting",
        "constraints": [],
        "acceptance_criteria": [
            {"description": "greets", "verify_command": "grep hello greeting.txt"},
            {"description": "says bye", "verify_command": "grep bye greeting.txt"},
        ],
        "ontology_schema": {"name": "Greeting", "description": "A greeting", "fields": []},
        "metadata": {"seed_id": "seed-greeting", "ambiguity_score": 0.1},
    }
    review = SemanticResult(
        score=0.95,
        ac_compliance=True,
        goal_alignment=0.9,
        drift_score=0.1,
        uncertainty=0.1,
        reasoning="Looks complete.",
    )
    with (
        patch("ouroboros.evaluation.ensure_mechanical_toml", AsyncMock()),
        patch(
            "ouroboros.evaluation.pipeline.SemanticEvaluator.evaluate",
            AsyncMock(return_value=Result.ok((review, []))),
        ),
    ):
        outcome = await EvaluateHandler(event_store=AsyncMock()).handle(
            {
                "session_id": "run-1",
                "artifact": "done",
                "seed_content": yaml.safe_dump(seed),
                "working_dir": str(tmp_path),
            }
        )

    meta = outcome.unwrap().meta
    assert [item["passed"] for item in meta["checklist"]] == [True, False]
    assert meta["acceptance_state"] == "rejected"


@pytest.mark.parametrize(
    ("selected", "siblings"),
    [
        (["greets"], [("waves", "never shouts")]),
        (["greets", "never shouts"], [("waves", "never shouts"), ("greets", "waves")]),
        (["greets", "added by hand"], [("waves", "never shouts"), ("greets",)]),
    ],
)
async def test_a_judge_sees_the_whole_seed_when_only_part_of_it_is_evaluated(
    tmp_path: Path, selected: list[str], siblings: list[tuple[str, ...]]
) -> None:
    seed = {
        "goal": "A greeting",
        "constraints": [],
        "acceptance_criteria": ["greets", "waves", "never shouts"],
        "ontology_schema": {"name": "Greeting", "description": "A greeting", "fields": []},
        "metadata": {"seed_id": "seed-greeting", "ambiguity_score": 0.1},
    }
    seen: dict[str, tuple[str, ...]] = {}

    review = SemanticResult(
        score=0.95,
        ac_compliance=True,
        goal_alignment=0.9,
        drift_score=0.1,
        uncertainty=0.1,
        reasoning="ok",
    )

    async def evaluate(_self: object, context: EvaluationContext, *_: object) -> Result:
        seen[context.current_ac] = context.other_criteria
        return Result.ok((review, []))

    with (
        patch("ouroboros.evaluation.ensure_mechanical_toml", AsyncMock()),
        patch("ouroboros.evaluation.pipeline.SemanticEvaluator.evaluate", evaluate),
        patch("ouroboros.evaluation.pipeline.author_check", AsyncMock(return_value=None)),
    ):
        await EvaluateHandler(event_store=AsyncMock()).handle(
            {
                "session_id": "run-1",
                "artifact": "done",
                "seed_content": yaml.safe_dump(seed),
                "acceptance_criteria": selected,
                "working_dir": str(tmp_path),
            }
        )

    assert [seen[text] for text in selected] == siblings
