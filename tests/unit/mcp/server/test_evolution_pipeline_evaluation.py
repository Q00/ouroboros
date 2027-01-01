"""Evolve fallback evaluation: executed Stage 1 grants, semantic review is feedback.

Issue #2449. When the worker output has no ``### Task N`` markers, one semantic
verdict over every acceptance criterion used to set ``final_approved``. It is
now advisory: approval requires executed Stage 1 checks, and an unverified or
rejected generation carries the semantic review as ``feedback_metadata`` that
Wonder and Reflect render for the next generation.
"""

from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ouroboros.core.types import Result
from ouroboros.evaluation.mechanical import MechanicalConfig
from ouroboros.evaluation.models import SemanticResult
from ouroboros.mcp.server import evolution_pipeline_evaluation as module
from ouroboros.mcp.server.adapter import _parse_legacy_execution_task_summary
from ouroboros.mcp.server.evolution_pipeline_evaluation import (
    EVOLVE_STAGE1_ENV,
    evaluate_generation_with_pipeline,
    evolve_stage1_enabled,
)
from ouroboros.mcp.server.spec_verification_adapter import (
    evaluation_summary_for_unavailable_spec_verification,
)

SEMANTIC_PATH = "ouroboros.evaluation.semantic.SemanticEvaluator.evaluate"


def _seed() -> Any:
    return SimpleNamespace(
        metadata=SimpleNamespace(seed_id="seed-evolve"),
        goal="Ship a CLI that prints its version",
        constraints=("Python 3.12",),
        acceptance_criteria=("`cli --version` prints 1.0", "Tests cover the flag"),
    )


def _semantic(*, approve: bool) -> SemanticResult:
    return SemanticResult(
        score=0.95 if approve else 0.3,
        ac_compliance=approve,
        goal_alignment=0.9,
        drift_score=0.1,
        uncertainty=0.1,
        reasoning="The version flag is wired but no test exercises it."
        if not approve
        else "All criteria appear satisfied.",
        evidence=("cli.py: parser.add_argument('--version')",),
    )


def _config(command: tuple[str, ...] | None, working_dir: Path) -> MechanicalConfig:
    return MechanicalConfig(test_command=command, working_dir=working_dir)


async def _run(
    tmp_path: Path,
    *,
    approve: bool,
    command: tuple[str, ...] | None,
    stage1_enabled: bool = True,
    project_dir: str | None = "set",
) -> tuple[Any, AsyncMock, AsyncMock]:
    resolved_dir = str(tmp_path) if project_dir == "set" else project_dir
    semantic = AsyncMock(return_value=Result.ok((_semantic(approve=approve), [])))
    mechanical = AsyncMock(return_value=_config(command, tmp_path))
    with (
        patch(SEMANTIC_PATH, semantic),
        patch.object(module, "_project_mechanical_config", mechanical),
    ):
        summary = await evaluate_generation_with_pipeline(
            seed=_seed(),
            artifact="Implemented cli.py",
            project_dir=resolved_dir,
            llm_adapter=AsyncMock(),
            semantic_model="semantic-model",
            detector_backend=None,
            stage1_enabled=stage1_enabled,
        )
    return summary, semantic, mechanical


def _feedback(summary: Any) -> dict[str, Any]:
    return {entry.code: entry for entry in summary.feedback_metadata}


PASSING = (sys.executable, "-c", "pass")
FAILING = (sys.executable, "-c", "raise SystemExit(1)")


class TestEvolveFallbackAuthority:
    @pytest.mark.asyncio
    async def test_semantic_approve_without_executed_checks_is_unverified(
        self, tmp_path: Path
    ) -> None:
        summary, semantic, _ = await _run(tmp_path, approve=True, command=None)

        assert summary.final_approved is False
        assert summary.approval_status == "not_evaluated"
        assert summary.run_verdict_passed is False
        assert (summary.failure_reason or "").startswith("Not approved: unverified.")
        semantic.assert_awaited_once()

        feedback = _feedback(summary)
        assert feedback["acceptance_unverified"].severity == "warning"
        assert feedback["acceptance_unverified"].details["executed_checks"] == 0
        review = feedback["semantic_review"]
        assert review.message == "All criteria appear satisfied."
        assert review.details["advisory"] is True
        assert review.details["withheld"] is None

    @pytest.mark.asyncio
    async def test_semantic_reject_without_executed_checks_carries_feedback(
        self, tmp_path: Path
    ) -> None:
        summary, _, _ = await _run(tmp_path, approve=False, command=None)

        assert summary.final_approved is False
        assert summary.approval_status == "not_evaluated"
        review = _feedback(summary)["semantic_review"]
        assert review.severity == "warning"
        assert review.message == "The version flag is wired but no test exercises it."
        assert "AC non-compliance" in review.details["withheld"]

    @pytest.mark.asyncio
    async def test_executed_pass_and_semantic_approve_is_approved(self, tmp_path: Path) -> None:
        summary, _, mechanical = await _run(tmp_path, approve=True, command=PASSING)

        assert summary.final_approved is True
        assert summary.approval_status == "approved"
        assert summary.failure_reason is None
        assert "acceptance_unverified" not in _feedback(summary)
        mechanical.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_executed_pass_and_semantic_reject_is_rejected(self, tmp_path: Path) -> None:
        summary, _, _ = await _run(tmp_path, approve=False, command=PASSING)

        assert summary.final_approved is False
        assert summary.approval_status == "rejected"
        assert "AC non-compliance" in (summary.failure_reason or "")
        assert "semantic_review" in _feedback(summary)

    @pytest.mark.asyncio
    async def test_failed_executed_check_rejects_without_semantic_review(
        self, tmp_path: Path
    ) -> None:
        summary, semantic, _ = await _run(tmp_path, approve=True, command=FAILING)

        assert summary.final_approved is False
        assert summary.approval_status == "rejected"
        assert (summary.failure_reason or "").startswith("Stage 1 failed")
        semantic.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stage1_disabled_is_unverified_and_says_why(self, tmp_path: Path) -> None:
        summary, _, mechanical = await _run(
            tmp_path, approve=True, command=PASSING, stage1_enabled=False
        )

        assert summary.final_approved is False
        assert summary.approval_status == "not_evaluated"
        assert EVOLVE_STAGE1_ENV in _feedback(summary)["acceptance_unverified"].message
        mechanical.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unresolved_project_dir_is_unverified_and_says_why(self, tmp_path: Path) -> None:
        summary, _, mechanical = await _run(
            tmp_path, approve=True, command=PASSING, project_dir=None
        )

        assert summary.final_approved is False
        message = _feedback(summary)["acceptance_unverified"].message
        assert "project directory could not be resolved" in message
        mechanical.assert_not_awaited()


class TestProjectMechanicalConfig:
    @pytest.mark.asyncio
    async def test_failed_detection_leaves_stage1_empty(self, tmp_path: Path) -> None:
        """A detector exception is logged; Stage 1 then has no configured check."""
        with patch(
            "ouroboros.evaluation.detector.ensure_mechanical_toml",
            AsyncMock(side_effect=RuntimeError("provider down")),
        ) as ensure:
            config = await module._project_mechanical_config(tmp_path, AsyncMock(), None)

        ensure.assert_awaited_once()
        assert config.test_command is None
        assert config.working_dir == tmp_path

    @pytest.mark.asyncio
    async def test_existing_toml_is_read_without_detection(self, tmp_path: Path) -> None:
        toml = tmp_path / ".ouroboros" / "mechanical.toml"
        toml.parent.mkdir()
        toml.write_text('test = "cargo test"\n', encoding="utf-8")
        (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
        with patch("ouroboros.evaluation.detector.ensure_mechanical_toml", AsyncMock()) as ensure:
            config = await module._project_mechanical_config(tmp_path, AsyncMock(), None)

        ensure.assert_not_awaited()
        assert config.test_command == ("cargo", "test")


class TestStage1Environment:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, True),
            ("", True),
            ("true", True),
            ("TRUE", True),
            ("1", True),
            ("false", False),
            (" False ", False),
            ("0", False),
        ],
    )
    def test_documented_values(self, raw: str | None, expected: bool) -> None:
        environ = {} if raw is None else {EVOLVE_STAGE1_ENV: raw}
        assert evolve_stage1_enabled(environ) is expected

    def test_unrecognized_value_keeps_stage1_enabled(self) -> None:
        """A malformed value never silently disables the only evidence source."""
        assert evolve_stage1_enabled({EVOLVE_STAGE1_ENV: "flase"}) is True


def test_worker_self_report_alone_never_approves() -> None:
    """Every task reported COMPLETED is still not an approval (G19)."""
    seed = SimpleNamespace(acceptance_criteria=("Implement feature", "Add tests"))
    artifact = "### Task 1: [COMPLETED] Implement feature\n### Task 2: [COMPLETED] Add tests"

    summary = _parse_legacy_execution_task_summary(artifact, seed)
    assert summary is not None
    assert summary.execution_completion_status == "completed"
    assert summary.final_approved is False

    unavailable = evaluation_summary_for_unavailable_spec_verification(
        summary, seed, "Spec assertion extraction produced no independently usable assertions."
    )
    assert unavailable.final_approved is False
    assert unavailable.run_verdict_passed is False


@pytest.mark.asyncio
async def test_semantic_goal_alignment_is_preserved_separately_from_drift_score(
    tmp_path: Path,
) -> None:
    summary, semantic, _ = await _run(tmp_path, approve=True, command=None)

    semantic.assert_awaited_once()
    assert summary.goal_alignment == 0.9
    assert summary.drift_score == 0.1


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["generation", "criteria"])
@pytest.mark.parametrize("project_mode", ["source", "empty", "unresolved", "unresolved-existing"])
async def test_execution_report_survives_semantic_projection(
    tmp_path: Path, caller: str, project_mode: str
) -> None:
    """Native file hints must not suppress the accompanying command evidence."""
    from ouroboros.evaluation.semantic import build_evaluation_prompt

    source = tmp_path / "example.py"
    if project_mode in {"source", "unresolved-existing"}:
        source.write_text('print("source-evidence")\n')
    report = f"Write: {source}\nBash: python -m pytest\n"
    semantic = AsyncMock(return_value=Result.ok((_semantic(approve=True), [])))
    project_dir = None if project_mode.startswith("unresolved") else str(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    kwargs = {
        "artifact": report,
        "project_dir": project_dir,
        "llm_adapter": AsyncMock(),
        "semantic_model": "semantic-model",
        "detector_backend": None,
        "stage1_enabled": False,
    }
    with patch(SEMANTIC_PATH, semantic):
        if caller == "generation":
            await module.evaluate_generation_with_pipeline(seed=_seed(), **kwargs)
        else:
            await module.evaluate_criteria_with_pipeline(_seed(), (0, 1), **kwargs)

    assert semantic.await_count == (1 if caller == "generation" else 2)
    for call in semantic.await_args_list:
        context = call.args[0]
        prompt = build_evaluation_prompt(context)
        assert "Bash: python -m pytest" in prompt
        assert f"Write: {source}" in prompt
        if project_mode == "source":
            assert 'print("source-evidence")' in prompt
            assert len(context.artifact_bundle.files) == 2
            assert context.artifact_bundle.files[0].content == report
        else:
            assert not context.artifact_bundle.files
            assert "## Artifact Content" in prompt
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["generation", "criteria"])
@pytest.mark.parametrize("limit", ["depth", "entries"])
async def test_report_projection_keeps_incomplete_collection_guard(
    tmp_path, monkeypatch, caller, limit
):
    import ouroboros.evaluation.artifact_collector as collector

    (tmp_path / "shallow.py").write_text("shallow")
    deep = tmp_path / "nested" / "deeper"
    deep.mkdir(parents=True)
    (deep / "source.py").write_text("deep")
    if limit == "depth":
        monkeypatch.setattr(collector, "MAX_SCAN_DEPTH", 1)
    else:
        monkeypatch.setattr(collector, "MAX_SCAN_ENTRIES", 3)
    semantic = AsyncMock(return_value=Result.ok((_semantic(approve=True), [])))
    kwargs = {
        "artifact": "Bash: python -m pytest",
        "project_dir": str(tmp_path),
        "llm_adapter": AsyncMock(),
        "semantic_model": "semantic-model",
        "detector_backend": None,
        "stage1_enabled": False,
    }
    with patch(SEMANTIC_PATH, semantic):
        if caller == "generation":
            summary = await module.evaluate_generation_with_pipeline(seed=_seed(), **kwargs)
            assert not summary.final_approved
            assert "Artifact collection is incomplete" in summary.failure_reason
        else:
            rows = await module.evaluate_criteria_with_pipeline(_seed(), (0, 1), **kwargs)
            assert rows == {}
    semantic.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_criterion_is_decided_by_its_own_seed_command(tmp_path: Path) -> None:
    """A favorable review and written check must not replace a failing declared command."""
    from ouroboros.core.seed import AcceptanceCriterionSpec
    from ouroboros.evaluation.models import CheckResult, CheckType

    seed = _seed()
    seed.acceptance_criteria = (
        AcceptanceCriterionSpec(description="broken", verify_command="exit 1"),
        AcceptanceCriterionSpec(description="works", verify_command="exit 0"),
        "has no command",
    )
    author = AsyncMock(
        return_value=CheckResult(CheckType.AUTHORED_CHECK, True, "ok", executed=True)
    )
    kwargs = {
        "artifact": "done",
        "project_dir": str(tmp_path),
        "llm_adapter": AsyncMock(),
        "semantic_model": "semantic-model",
        "detector_backend": None,
    }
    with (
        patch.object(
            module, "_project_mechanical_config", AsyncMock(return_value=_config(None, tmp_path))
        ),
        patch(SEMANTIC_PATH, AsyncMock(return_value=Result.ok((_semantic(approve=True), [])))),
        patch("ouroboros.evaluation.pipeline.author_check", author),
    ):
        rows = await module.evaluate_criteria_with_pipeline(
            seed, (0, 1, 2), stage1_enabled=True, **kwargs
        )
        assert author.await_count == 1
        whole = await module.evaluate_generation_with_pipeline(
            seed=seed, stage1_enabled=True, **kwargs
        )
        off = await module.evaluate_criteria_with_pipeline(
            seed, (0, 1, 2), stage1_enabled=False, **kwargs
        )

    assert [rows[index].rendered_verdict for index in range(3)] == ["FAIL", "PASS", "PASS"]
    # The generation as a whole gets no written check, and a disabled Stage 1 runs nothing.
    assert not whole.final_approved and author.await_count == 1
    assert {row.rendered_verdict for row in off.values()} == {"NOT_EVALUATED"}
