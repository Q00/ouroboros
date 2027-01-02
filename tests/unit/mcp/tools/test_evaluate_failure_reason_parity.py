"""Typed evaluation failures keep their reason across AC and job boundaries."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ouroboros.core.errors import ConfigError, ProviderError, ValidationError
from ouroboros.core.types import Result
from ouroboros.evaluation.mechanical import MechanicalConfig
from ouroboros.mcp.errors import JobWorkError, MCPAuthError, MCPTimeoutError
from ouroboros.mcp.tools.evaluation_handlers import EvaluateHandler
from ouroboros.mcp.tools.evaluation_job import run_evaluation_job


@pytest.fixture
def evaluation_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, Mock]:
    """Replace providers, persistence, config and telemetry with isolated doubles."""
    prefix = "ouroboros.mcp.tools.evaluation_handlers"
    pipeline = AsyncMock()
    outcome = Mock()
    monkeypatch.setattr(f"{prefix}.record_direct_evaluation_outcome", outcome)
    monkeypatch.setattr(f"{prefix}._resolve_executor_backend", AsyncMock(return_value=None))
    monkeypatch.setattr(f"{prefix}.get_llm_backend_for_role", lambda *_a, **_k: "claude")
    monkeypatch.setattr(f"{prefix}.get_llm_model_for_role", lambda *_a, **_k: "synthetic-model")
    monkeypatch.setattr(f"{prefix}.create_llm_adapter", lambda **_k: object())
    monkeypatch.setattr("ouroboros.evaluation.EvaluationPipeline", lambda *_a: pipeline)
    monkeypatch.setattr("ouroboros.evaluation.has_mechanical_toml", lambda *_a: True)
    monkeypatch.setattr(
        "ouroboros.evaluation.build_mechanical_config",
        lambda *_a: MechanicalConfig(lint_command=("true",)),
    )
    monkeypatch.setattr(
        "ouroboros.evaluation.artifact_collector.eval_artifact_path",
        lambda *_a: tmp_path / "artifact.txt",
    )
    return pipeline, outcome


@pytest.mark.parametrize("path", ["single", "first_ac", "later_result", "later_exception"])
@pytest.mark.parametrize("background", [False, True], ids=["direct", "background"])
@pytest.mark.parametrize(
    ("error_type", "reason"),
    [
        (ConfigError, "config"),
        (ValidationError, "validation"),
        (MCPAuthError, "auth"),
        (MCPTimeoutError, "timeout"),
        (TimeoutError, "timeout"),
        (ProviderError, "model"),
        (RuntimeError, None),
    ],
)
async def test_evaluation_failure_reason_survives_all_ac_paths(
    tmp_path: Path,
    evaluation_runtime: tuple[AsyncMock, Mock],
    path: str,
    background: bool,
    error_type: type[Exception],
    reason: str | None,
) -> None:
    pipeline, outcome = evaluation_runtime
    error = error_type("SYNTHETIC_FAILURE")
    failure = Result.err(error)
    pipeline.evaluate.side_effect = (
        [failure]
        if path in {"single", "first_ac"}
        else [
            Result.ok(SimpleNamespace(stage1_result=None)),
            error if path == "later_exception" else failure,
        ]
    )
    handler = EvaluateHandler(
        event_store=AsyncMock(), llm_backend="claude", agent_runtime_backend="claude"
    )
    arguments = {
        "session_id": "synthetic-evaluation",
        "artifact": "synthetic artifact",
        "working_dir": str(tmp_path),
        "acceptance_criteria": ["criterion one"]
        if path == "single"
        else ["criterion one", "criterion two"],
    }
    expected = {"failure_reason_code": reason} if reason else {}

    if background:
        # Exercise the real job runner, including its call with direct telemetry off
        # and the handler-error -> JobWorkError carrier used by JobManager.
        with pytest.raises(JobWorkError) as raised:
            await run_evaluation_job(
                evaluate_handler=handler,
                arguments=arguments,
                session_id="synthetic-evaluation",
                deadline_seconds=0,
                force_in_process=True,
                auto_evolve=False,
                event_store=None,
                job_manager=None,
                start_ralph_handler=None,
            )
        assert raised.value.result_meta == expected
        outcome.assert_not_called()
    else:
        result = await handler.handle(arguments)
        assert result.is_err
        assert result.error.failure_meta == expected
        outcome.assert_called_once_with(
            final_approved=None, failed=True, failure_reason_code=reason
        )
        rendered = error.format_details() if hasattr(error, "format_details") else str(error)
        message = (
            f"Evaluation failed during multi-AC run: {error}"
            if path == "later_exception"
            else f"Evaluation failed: {rendered}"
        )
        assert result.error.message == message

    assert pipeline.evaluate.await_count == (1 if path in {"single", "first_ac"} else 2)
