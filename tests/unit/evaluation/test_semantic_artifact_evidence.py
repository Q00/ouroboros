"""Stage 2 must distinguish the submitted artifact from collected source files."""

from pathlib import Path

from ouroboros.evaluation.artifact_collector import (
    EVAL_ARTIFACT_FILENAME,
    MAX_FILE_SIZE,
    with_artifact_file,
)
from ouroboros.evaluation.models import ArtifactBundle, EvaluationContext, FileArtifact
from ouroboros.evaluation.semantic import build_evaluation_prompt

_REPORT_PATH = Path("/data") / EVAL_ARTIFACT_FILENAME
_SOURCE = FileArtifact("/work/data.txt", "A\nB")


def _prompt(artifact: str, bundle: ArtifactBundle) -> str:
    return build_evaluation_prompt(
        EvaluationContext(
            execution_id="e",
            seed_id="s",
            current_ac="정정된 합계를 기재",
            artifact=artifact,
            artifact_type="document",
            constraints=("추정 금지",),
            artifact_bundle=bundle,
        )
    )


def test_source_only_bundle_keeps_distinct_report_and_unknowns() -> None:
    report = "결과 3건\n정정: 2건만 확인\n나머지 1건 미검증"
    prompt = _prompt(report, ArtifactBundle(files=(_SOURCE,), text_summary=report))

    assert prompt.count(report) == 1
    assert prompt.count(_SOURCE.content) == 1
    assert "추정 금지" in prompt
    assert prompt.index(report) < prompt.index("## Source Files") < prompt.index(_SOURCE.content)


def test_saved_report_is_separate_from_source_and_keeps_late_corrections() -> None:
    report = "결과 3건\n" + "가" * MAX_FILE_SIZE + "\n정정: 2건만 확인\n나머지 1건 미검증"
    bundle = ArtifactBundle(files=(_SOURCE,), text_summary=report)
    saved = with_artifact_file(bundle, _REPORT_PATH, report)

    for files in (bundle, saved):
        prompt = _prompt(report, files)
        assert prompt.count("결과 3건") == 1
        assert prompt.count("정정: 2건만 확인\n나머지 1건 미검증") == 1
        assert prompt.index("결과 3건") < prompt.index("## Source Files")
        assert "[TRUNCATED]" in prompt
        assert "middle omitted" in prompt
        assert len(prompt) <= MAX_FILE_SIZE + 1600


def test_file_name_and_whitespace_normalization_cannot_hide_distinct_artifact() -> None:
    report = "  A\nB "
    collision = FileArtifact(str(_REPORT_PATH), _SOURCE.content)
    prompt = _prompt(report, ArtifactBundle(files=(collision,), text_summary=report))
    assert f"\n{report}\n" in prompt
    assert f"\n{_SOURCE.content}\n" in prompt


def test_identical_source_content_is_not_repeated() -> None:
    prompt = _prompt(_SOURCE.content, ArtifactBundle(files=(_SOURCE,)))
    assert prompt.count(_SOURCE.content) == 1
    assert _SOURCE.file_path in prompt


def test_legacy_saved_summary_precedence_discloses_mismatched_inline_omission() -> None:
    bundle = ArtifactBundle(files=(_SOURCE,), text_summary="saved report")
    saved = with_artifact_file(bundle, _REPORT_PATH, bundle.text_summary)
    prompt = _prompt("conflicting report", saved)

    assert "conflicting report" not in prompt
    assert "different inline artifact omitted" in prompt
    assert prompt.count("saved report") == 1
    assert prompt.index("saved report") < prompt.index("## Source Files")


def test_saved_report_identical_to_source_keeps_the_omission_notice() -> None:
    text = "saved copy\n" + "x" * 50000
    source = FileArtifact("/work/report.txt", text)
    saved = with_artifact_file(
        ArtifactBundle(files=(source,), text_summary=text), _REPORT_PATH, text
    )
    prompt = _prompt("conflicting report", saved)

    assert prompt.count(text) == 1
    assert "different inline artifact omitted" in prompt
    assert str(_REPORT_PATH) in prompt
    assert source.file_path in prompt


def test_saved_summary_keeps_both_ends_when_inline_submission_differs() -> None:
    prefix = "Report start\n" + "x" * MAX_FILE_SIZE
    summary = prefix + "\nCorrection: one result remains unverified."
    saved = with_artifact_file(
        ArtifactBundle(files=(_SOURCE,), text_summary=summary), _REPORT_PATH, summary
    )
    assert saved.files[0].truncated

    for inline in ("stale claim", prefix + "\nstale claim"):
        prompt = _prompt(inline, saved)
        report, sources = prompt.split("## Source Files")
        assert "stale claim" not in prompt
        assert "different inline artifact omitted" in report
        assert report.count("[TRUNCATED]") == 1
        assert report.count("Report start") == 1
        assert report.count("Correction: one result remains unverified.") == 1
        assert "middle omitted" in report
        assert _SOURCE.content in sources
        assert len(prompt) <= MAX_FILE_SIZE + 1600


def test_unrelated_summary_cannot_override_the_matching_inline_report() -> None:
    report = "Actual submission\n" + "x" * MAX_FILE_SIZE + "\nFinal correction"
    saved = with_artifact_file(
        ArtifactBundle(files=(_SOURCE,), text_summary="Unrelated summary"), _REPORT_PATH, report
    )
    prompt = _prompt(report, saved)
    assert "Actual submission" in prompt and "Final correction" in prompt
    assert "Unrelated summary" not in prompt
    assert "different inline artifact omitted" not in prompt
