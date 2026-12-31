"""CLI Seed readers use the same encoding as persisted Seed files."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest
from rich.text import Text
import typer

from ouroboros.cli.commands import init, run


def _assert_encoding_error(output: str, seed: Path) -> None:
    # Rich can fold a long CI path across panel rows, even inside the basename.
    plain = Text.from_ansi(output).plain
    message = "".join(line.strip("│| ") for line in plain.splitlines())
    assert seed.name in message
    assert "UTF-8" in message
    assert "Traceback" not in plain


@pytest.mark.parametrize("codepage", ["cp949", "cp1252"])
def test_run_loads_utf8_seed_independent_of_default_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codepage: str
) -> None:
    seed = tmp_path / "seed.yaml"
    seed.write_text("goal: 파일 시스템 만들기\n", encoding="utf-8")

    def legacy_open(file: object, *args: object, **kwargs: object):
        if "encoding" not in kwargs:
            kwargs["encoding"] = codepage
        return builtins.open(file, *args, **kwargs)

    monkeypatch.setattr(run, "open", legacy_open, raising=False)
    assert run._load_seed_from_yaml(seed)["goal"] == "파일 시스템 만들기"


@pytest.mark.parametrize("codepage", ["cp949", "cp1252"])
def test_init_reads_utf8_pm_seed_summary_independent_of_default_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codepage: str
) -> None:
    seed = tmp_path / "pm_seed_sample.yaml"
    seed.write_text(
        "product_name: 파일 도구\ngoal: 한글 문서 관리\npm_id: pm-1\n", encoding="utf-8"
    )

    def legacy_open(file: object, *args: object, **kwargs: object):
        if "encoding" not in kwargs:
            kwargs["encoding"] = codepage
        return builtins.open(file, *args, **kwargs)

    monkeypatch.setattr(init, "open", legacy_open, raising=False)
    assert init._display_pm_seed_info(seed) == {
        "name": "파일 도구",
        "goal": "한글 문서 관리",
        "pm_id": "pm-1",
    }


def test_invalid_utf8_seed_remains_a_cli_error(tmp_path: Path) -> None:
    seed = tmp_path / "seed.yaml"
    seed.write_bytes(b"goal: \xff\n")
    with pytest.raises(typer.Exit):
        run._load_seed_from_yaml(seed)


@pytest.fixture(params=["broken.yaml", "초안.yaml", "pm_seed_[draft].yaml", "pm_seed_[rev2].yaml"])
def invalid_seed_path(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    return tmp_path / request.param


def test_workflow_ir_invalid_utf8_is_actionable_and_does_not_project(
    invalid_seed_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from ouroboros.cli.commands import workflow_ir

    seed = invalid_seed_path
    seed.write_bytes(b"acceptance_criteria: \xff\n")
    called = False

    def project(*args: object, **kwargs: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(workflow_ir, "workflow_spec_from_seed", project)
    result = CliRunner().invoke(workflow_ir.app, [str(seed)])
    assert result.exit_code != 0
    _assert_encoding_error(result.output, seed)
    assert not called


@pytest.mark.parametrize("name", ["pm_seed_broken.yaml", "pm_seed_[draft].yaml"])
def test_initial_context_invalid_utf8_is_actionable(tmp_path: Path, name: str) -> None:
    from ouroboros.core.initial_context import resolve_initial_context_input

    seed = tmp_path / name
    seed.write_bytes(b"acceptance_criteria: \xff\n")
    result = resolve_initial_context_input(str(seed))
    assert result.is_err
    assert seed.name in result.error.message
    assert "UTF-8" in result.error.message


@pytest.mark.parametrize("reader", [init._load_pm_seed_as_context, run._load_seed_from_yaml])
def test_invalid_seed_readers_report_utf8_and_stop(
    invalid_seed_path: Path, capsys: pytest.CaptureFixture[str], reader: object
) -> None:
    seed = invalid_seed_path
    seed.write_bytes(b"goal: \xff\n")
    with pytest.raises(typer.Exit) as exc:
        reader(seed)  # type: ignore[operator]
    assert exc.value.exit_code != 0
    output = capsys.readouterr().out
    _assert_encoding_error(output, seed)


@pytest.mark.parametrize("select_broken", [False, True])
def test_discovered_invalid_pm_seed_only_fails_when_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, select_broken: bool
) -> None:
    from typer.testing import CliRunner

    monkeypatch.chdir(tmp_path)
    broken = Path("pm_seed_broken.yaml")
    broken.write_bytes(b"goal: \xff\n")
    valid = Path("pm_seed_valid.yaml")
    valid.write_text("product_name: Valid Product\ngoal: A valid goal\n", encoding="utf-8")
    monkeypatch.setattr(init, "_has_dev_seed", lambda _: False)
    monkeypatch.setattr(init, "_find_pm_seeds", lambda _: [broken, valid])
    monkeypatch.setattr(init.Confirm, "ask", lambda *_args, **_kwargs: select_broken)
    monkeypatch.setattr(init.Prompt, "ask", lambda *_args, **_kwargs: "1")
    contexts: list[str] = []

    async def interview(context: str, *args: object, **kwargs: object) -> None:
        contexts.append(context)

    monkeypatch.setattr(init, "_run_interview", interview)
    result = CliRunner().invoke(init.app, ["start", "Build a useful application"])

    assert "Valid Product" in result.output
    if select_broken:
        assert result.exit_code != 0
        _assert_encoding_error(result.output, broken)
        assert contexts == []
    else:
        assert result.exit_code == 0, result.output
        assert contexts == ["Build a useful application"]


def test_init_rejects_invalid_context_before_interview(
    invalid_seed_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    seed = invalid_seed_path
    seed.write_bytes(b"goal: \xff\n")
    monkeypatch.setattr(init, "_has_dev_seed", lambda _: True)
    called = False

    async def interview(*args: object, **kwargs: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(init, "_run_interview", interview)
    result = CliRunner().invoke(init.app, ["start", str(seed)])
    assert result.exit_code != 0
    _assert_encoding_error(result.output, seed)
    assert not called
