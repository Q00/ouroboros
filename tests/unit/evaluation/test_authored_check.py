"""A criterion nothing else checked gets a check that Ouroboros writes and runs."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ouroboros.boundary.admission import _Completed
from ouroboros.core.errors import ProviderError
from ouroboros.core.types import Result
from ouroboros.evaluation import EvaluationPipeline, PipelineConfig, SemanticConfig
from ouroboros.evaluation.authored_check import MAX_ATTEMPTS, _Run, author_check
from ouroboros.evaluation.consensus import build_consensus_prompt
from ouroboros.evaluation.models import (
    AcceptanceState,
    CheckResult,
    CheckType,
    EvaluationContext,
    SemanticResult,
)
from ouroboros.evaluation.semantic import build_evaluation_prompt
from ouroboros.orchestrator.verify_shell import resolve_verify_shell
from ouroboros.runtime.exec_sandbox import sandbox_unavailable_reason

needs_sandbox = pytest.mark.skipif(
    sandbox_unavailable_reason() is not None, reason="checks run only inside the sandbox"
)

needs_shell = pytest.mark.skipif(resolve_verify_shell() is None, reason="needs a POSIX shell")

CONTEXT = EvaluationContext(
    execution_id="e",
    seed_id="s",
    current_ac="greets",
    artifact="done",
    other_criteria=("never shouts",),
    hidden_values=("hello",),
)
APPROVING = SemanticResult(
    score=0.95,
    ac_compliance=True,
    goal_alignment=0.9,
    drift_score=0.0,
    uncertainty=0.0,
    reasoning="ok",
)


class _Author:
    """Replies with each script in turn; ``!`` in front confirms a broken product."""

    def __init__(self, *scripts: str) -> None:
        self.scripts = list(scripts)
        self.seen: list[str] = []

    async def complete(self, messages: Any, config: Any) -> Any:
        self.seen.append(messages[-1].content)
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]
        content = json.dumps(
            {
                "script": script.removeprefix("!"),
                "observes": "the greeting",
                "product_is_broken": script.startswith("!"),
            }
        )
        return Result.ok(SimpleNamespace(content=content, usage=None))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "greeting.txt").write_text("hello\n", encoding="utf-8")
    return root


async def _check(author: _Author, project: Path) -> CheckResult | None:
    return await author_check(author, "judge", CONTEXT, project)


@needs_sandbox
async def test_a_passing_check_is_evidence_and_leaves_the_project_alone(project: Path) -> None:
    check = await _check(_Author("grep hello greeting.txt && echo x > greeting.txt"), project)

    assert check is not None and check.passed and check.executed
    assert (project / "greeting.txt").read_text() == "hello\n"


@needs_sandbox
async def test_a_check_that_passes_without_the_product_is_refused(project: Path) -> None:
    author = _Author("true", "grep hello greeting.txt")
    check = await _check(author, project)

    assert check is not None and check.passed and check.details["attempts"] == 2
    assert "empty directory" in author.seen[1]
    assert await _check(_Author("true"), project) is None


@needs_sandbox
async def test_a_faulty_check_is_repaired_instead_of_failing_the_product(project: Path) -> None:
    author = _Author("grep Hello greeting.txt || { echo no match; exit 1; }", "grep hello *.txt")
    check = await _check(author, project)

    assert check is not None and check.passed
    assert "no match" in author.seen[1]


@needs_sandbox
async def test_only_the_same_script_failing_again_confirms_a_defect(project: Path) -> None:
    # Another script that fails is a first failure, whatever its author claims.
    other = _Author("grep bye *.txt", "!grep ciao *.txt", "grep hello *.txt")
    check = await _check(other, project)
    assert check is not None and check.passed

    # An empty script stands for the one that failed.
    check = await _check(_Author("grep bye *.txt", "!"), project)
    assert check is not None and check.executed and not check.passed


@needs_shell
async def test_a_result_that_changes_between_runs_decides_nothing(project: Path) -> None:
    runs = AsyncMock(side_effect=[_Run(1, "no"), _Run(0, "yes"), _Run(1, "no"), _Run(1, "no")])
    with patch("ouroboros.evaluation.authored_check._run", runs):
        assert await _check(_Author("flaky", "!", "flaky"), project) is None


@needs_shell
@pytest.mark.parametrize("cut_short", ["timed_out", "output_overflow", "signal"])
async def test_a_run_that_was_stopped_is_neither_a_control_nor_a_failure(
    project: Path, cut_short: str
) -> None:
    def done(code: int, **flags: bool) -> _Completed:
        return replace(_Completed(code, b"", b"", False, None, 0.0), **flags)

    stopped = done(-15) if cut_short == "signal" else done(1, **{cut_short: True})
    for runs, script in (([done(0), stopped], "wait"), ([done(1), stopped], "!wait")):
        run = AsyncMock(side_effect=runs * MAX_ATTEMPTS)
        with patch("ouroboros.boundary.admission._run_argv", run):
            assert await _check(_Author("wait", script), project) is None


@needs_shell
async def test_a_project_that_cannot_be_copied_leaves_the_criterion_undecided(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    monkeypatch.chdir(project)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("dev.sock")
        assert await _check(_Author("test -f greeting.txt"), project) is None
    assert list(scratch.iterdir()) == []


@needs_shell
async def test_no_scratch_directory_leaves_the_criterion_undecided(project: Path) -> None:
    with patch("tempfile.mkdtemp", side_effect=OSError("disk full")):
        assert await _check(_Author("test -f greeting.txt"), project) is None


@needs_shell
async def test_nothing_runs_when_the_sandbox_is_switched_off(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OUROBOROS_EXEC_SANDBOX", "off")
    run = AsyncMock()
    with patch("ouroboros.boundary.admission._run_argv", run):
        assert await _check(_Author("grep hello greeting.txt"), project) is None
    run.assert_not_awaited()


@needs_shell
async def test_a_control_that_never_finishes_proves_nothing(project: Path) -> None:
    runs = AsyncMock(side_effect=[_Run(0, ""), _Run(None, "timeout")] * MAX_ATTEMPTS)
    with patch("ouroboros.evaluation.authored_check._run", runs):
        assert await _check(_Author("wait"), project) is None


@needs_sandbox
async def test_the_evidence_repeats_no_hidden_value_of_the_seed(project: Path) -> None:
    check = await _check(_Author("cat greeting.txt; grep -q hello greeting.txt"), project)

    assert check is not None and check.passed
    assert "hello" not in repr(check)


@needs_sandbox
async def test_only_a_confirmed_failure_rejects(project: Path) -> None:
    confirmed = await _check(_Author("grep bye *.txt", "!grep bye *.txt"), project)
    doubtful = _Author("grep bye *.txt")

    assert confirmed is not None and confirmed.executed and not confirmed.passed
    assert await _check(doubtful, project) is None
    assert len(doubtful.seen) == MAX_ATTEMPTS
    # A first script cannot condemn the product before its output was read.
    claimed = await _check(_Author("!grep Hello *.txt", "grep hello *.txt"), project)
    assert claimed is not None and claimed.passed


@needs_sandbox
async def test_one_failed_model_call_does_not_leave_the_criterion_unverified(
    project: Path,
) -> None:
    author = _Author("grep hello *.txt")
    answer = author.complete
    replies = [Result.err(ProviderError("overloaded"))]

    async def complete(messages: Any, config: Any) -> Any:
        # Providers receive the schema itself: Codex rejects a named wrapper.
        assert config.response_format["json_schema"]["type"] == "object"
        return replies.pop() if replies else await answer(messages, config)

    author.complete = complete  # type: ignore[method-assign]
    check = await _check(author, project)

    assert check is not None and check.passed


@needs_sandbox
@pytest.mark.parametrize(
    ("scripts", "state"),
    [
        (("grep hello greeting.txt",), AcceptanceState.APPROVED),
        (("grep bye *.txt", "!grep bye *.txt"), AcceptanceState.REJECTED),
    ],
)
async def test_the_pipeline_decides_instead_of_reporting_unverified(
    project: Path, scripts: tuple[str, ...], state: AcceptanceState
) -> None:
    pipeline = EvaluationPipeline(
        _Author(*scripts),
        PipelineConfig(semantic=SemanticConfig(model="judge"), project_dir=project),
    )
    with patch(
        "ouroboros.evaluation.pipeline.SemanticEvaluator.evaluate",
        AsyncMock(return_value=Result.ok((APPROVING, []))),
    ):
        result = (await pipeline.evaluate(CONTEXT)).unwrap()

    assert result.acceptance_state is state


@needs_sandbox
async def test_executed_evidence_needs_no_written_check(project: Path) -> None:
    author = _Author("false")
    pipeline = EvaluationPipeline(
        author, PipelineConfig(semantic=SemanticConfig(model="judge"), project_dir=project)
    )
    known = CheckResult(CheckType.SEED_COMMAND, True, "ok", executed=True)
    with patch(
        "ouroboros.evaluation.pipeline.SemanticEvaluator.evaluate",
        AsyncMock(return_value=Result.ok((APPROVING, []))),
    ):
        result = await pipeline.evaluate(replace(CONTEXT, recorded_checks=(known,)))

    assert result.unwrap().final_approved and not author.seen


def test_every_judge_reads_a_criterion_together_with_the_others() -> None:
    for prompt in (build_evaluation_prompt(CONTEXT), build_consensus_prompt(CONTEXT)):
        assert "- never shouts" in prompt and "All criteria hold together" in prompt
