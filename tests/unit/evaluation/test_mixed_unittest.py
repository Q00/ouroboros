"""Stage 1 must execute the complete supported suite or decline it."""

from pathlib import Path

import pytest

from ouroboros.evaluation.detector import ensure_mechanical_toml, toml_path
from ouroboros.evaluation.languages import build_mechanical_config
from ouroboros.evaluation.mechanical import MechanicalVerifier
from ouroboros.evaluation.models import CheckType, MechanicalDisposition
from ouroboros.evaluation.verification_artifacts import build_verification_artifacts


def _case(path: Path, *, fail: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import unittest\n"
        "class Case(unittest.TestCase):\n"
        f"    def test_value(self): self.assertTrue({not fail})\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["test-broken.py", "test_broken.py"])
async def test_complete_suite_is_resolved_again_for_each_evaluation(
    tmp_path: Path, name: str
) -> None:
    root = tmp_path / "project with spaces"
    tests = root / "tests"
    _case(tests / "test_top.py")
    nested = tests / "nested" / name
    _case(nested, fail=True)
    assert await ensure_mechanical_toml(root, None)
    saved = toml_path(root).read_text()
    assert name not in saved

    async def verify(count: int, expected: MechanicalDisposition) -> None:
        config = build_mechanical_config(root)
        result = await MechanicalVerifier(config).verify("mixed", checks=[CheckType.TEST])
        assert result.is_ok
        mechanical, _ = result.value
        assert mechanical.disposition is expected
        details = mechanical.checks[0].details
        assert f"Ran {count} tests" in details["stderr_tail"]
        assert "test_top" in details["stderr_preview"]
        assert nested.stem in details["stderr_preview"]

    await verify(2, MechanicalDisposition.EXECUTED_FAIL)
    _case(nested)
    await verify(2, MechanicalDisposition.EXECUTED_PASS)
    _case(tests / "test_new.py", fail=True)
    await verify(3, MechanicalDisposition.EXECUTED_FAIL)
    assert toml_path(root).read_text() == saved

    nested.write_text("raise RuntimeError('not a TestCase')\n")
    assert build_mechanical_config(root).test_command is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        "unittest.py",
        "tests.py",
        "tests/nested.py",
        "tests/__init__.py",
        "tests/test.extra.py",
        "tests/nested/test helper.py",
        "tests/nested/test-broken.so",
        "tests/test_hook.py",
        "tests/test_helper.py",
    ],
)
async def test_ambiguous_suite_stays_unverified(tmp_path: Path, extra: str) -> None:
    _case(tmp_path / "tests/test_top.py")
    _case(tmp_path / "tests/nested/test-broken.py", fail=True)
    path = tmp_path / extra
    _case(path)
    if extra.endswith("hook.py"):
        with path.open("a") as f:
            f.write("def load_tests(loader, tests, pattern): return tests\n")
    elif extra.endswith("helper.py"):
        path.write_text("raise RuntimeError('do not import me')\n")
    assert not await ensure_mechanical_toml(tmp_path, None)
    assert not toml_path(tmp_path).exists()


@pytest.mark.asyncio
async def test_explicit_command_wins_over_dynamic_selection(tmp_path: Path) -> None:
    _case(tmp_path / "tests/test_top.py")
    _case(tmp_path / "tests/nested/test-broken.py")
    assert await ensure_mechanical_toml(tmp_path, None)
    explicit = "python3 -m unittest discover -s tests"
    assert build_mechanical_config(tmp_path, {"test": explicit}).test_command == tuple(
        explicit.split()
    )
    with toml_path(tmp_path).open("a") as f:
        f.write(f'test = "{explicit}"\n')
    assert await ensure_mechanical_toml(tmp_path, None)
    assert build_mechanical_config(tmp_path).test_command == tuple(explicit.split())


@pytest.mark.asyncio
async def test_mixed_suite_artifacts_record_the_nested_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _case(tmp_path / "tests/test_top.py")
    _case(tmp_path / "tests/nested/test-broken.py", fail=True)
    monkeypatch.setattr(
        "ouroboros.evaluation.verification_artifacts._ARTIFACT_BASE_DIR", tmp_path / "artifacts"
    )
    artifacts = await build_verification_artifacts("mixed", "done", tmp_path)
    (run,) = artifacts.runs
    assert run.check_type == "test"
    assert not run.passed and run.exit_code == 1
    assert "Ran 2 tests" in run.stderr_excerpt
    assert "test-broken" in run.stderr_excerpt
    assert "FAILED (failures=1)" in run.stderr_excerpt


@pytest.mark.asyncio
async def test_refresh_declines_changed_layout(tmp_path: Path) -> None:
    _case(tmp_path / "tests/test_top.py")
    _case(tmp_path / "tests/nested/test-broken.py")
    assert await ensure_mechanical_toml(tmp_path, None)
    manifest = tmp_path / "pyproject.toml"
    manifest.touch()
    assert build_mechanical_config(tmp_path).test_command is None
    manifest.unlink()
    (tmp_path / "tests/nested/__init__.py").touch()
    assert build_mechanical_config(tmp_path).test_command is None


@pytest.mark.asyncio
async def test_unsupported_nested_source_reports_path_without_importing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from ouroboros.evaluation import stdlib_unittest_discovery as discovery

    logger = Mock()
    monkeypatch.setattr(discovery, "_log", logger)
    _case(tmp_path / "tests/test_top.py")
    nested = tmp_path / "tests/nested/test-broken.py"
    nested.parent.mkdir()
    nested.write_text("raise AssertionError('must not import this module')\n")
    assert not await ensure_mechanical_toml(tmp_path, None)
    assert logger.warning.call_args.kwargs["path"] == str(nested)
    assert "unittest case" in logger.warning.call_args.kwargs["reason"]
    assert build_mechanical_config(tmp_path).test_command is None
