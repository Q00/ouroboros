"""Vibe Desktop's worker contract and project selection at the CLI boundary."""

import json
from pathlib import Path

import pytest
from rich.text import Text
from typer.testing import CliRunner
import yaml

from ouroboros.auto.ledger import (
    REQUESTER_KEY_SUFFIX,
    LedgerEntry,
    LedgerSource,
    LedgerStatus,
    SeedDraftLedger,
)
from ouroboros.auto.ledger_seed import with_ledger_carryover
from ouroboros.cli.main import app
from ouroboros.core.seed import Seed
from ouroboros.core.seed_contract import GOAL_OBJECTIVE_CRITERION, SeedContract

FIXTURE = Path(__file__).parents[1] / "fixtures/seeds/legacy-seed-minimal.json"


@pytest.fixture
def seed_data(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return json.loads(FIXTURE.read_text())


def _handoff(data, path=Path("seed.yaml")):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return CliRunner().invoke(app, ["run", "vibe-desktop", str(path)])


def test_desktop_uses_sourced_worker_contract(seed_data):
    goal = (
        "Add a json flag to the export command. Constraints are keep the CSV output "
        "unchanged. Acceptance criteria are export --json prints one JSON object per row."
    )
    ledger = SeedDraftLedger.from_goal(goal)
    ledger.add_entry(
        "constraints",
        LedgerEntry(
            key=f"constraints.encoding{REQUESTER_KEY_SUFFIX}",
            question="Which encoding?",
            value="Keep UTF-8, including 한글.",
            source=LedgerSource.USER_PREFERENCE,
            confidence=0.83,
            status=LedgerStatus.CONFIRMED,
        ),
    )
    seed_data["constraints"] = ["Replace CSV entirely"]
    seed_data["acceptance_criteria"] = [
        {"description": "Check the rewrite", "verify_command": "private-check"}
    ]
    seed_data["metadata"]["interview_id"] = "private-interview"
    seed_data["evaluation_principles"] = [{"name": "quality", "description": "private rubric"}]
    seed = with_ledger_carryover(Seed.from_dict(seed_data), ledger)
    contract = SeedContract.from_seed(seed)
    assert contract.sourced_only and contract.goal == goal
    assert contract.constraints == ("keep the CSV output unchanged",)
    assert contract.acceptance_criteria == ("export --json prints one JSON object per row",)

    result = _handoff(seed.to_dict())
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.split("\n", 1)[1]) == {
        "workspace": str(Path.cwd()),
        "seed_id": seed.metadata.seed_id,
        "goal": contract.goal,
        "constraints": list(contract.constraints),
        "acceptance_criteria": list(contract.acceptance_criteria),
        "requester_answers": [
            {"question": "Which encoding?", "answer": "Keep UTF-8, including 한글."}
        ],
    }
    for value in ("private-check", "private-interview", "private rubric"):
        assert value not in result.output


def test_desktop_uses_goal_when_no_criterion_binds(seed_data):
    ledger = SeedDraftLedger.from_goal("Add JSON export.")
    seed = with_ledger_carryover(Seed.from_dict(seed_data), ledger)
    result = _handoff(seed.to_dict())
    assert result.exit_code == 0, result.output
    task = json.loads(result.stdout.split("\n", 1)[1])
    assert task["acceptance_criteria"] == [GOAL_OBJECTIVE_CRITERION]
    assert task["constraints"] == []


@pytest.fixture
def directory_seed(seed_data):
    (Path.cwd() / "src").mkdir()
    seed_data["brownfield_context"] = {
        "project_type": "brownfield",
        "context_references": [{"path": "src", "role": "primary"}],
    }
    return seed_data


def test_desktop_retry_keeps_primary_directory(directory_seed, monkeypatch):
    seed = Path.cwd() / "seed.yaml"
    target = Path.cwd() / "src"
    nested = target / "src"
    nested.mkdir()
    first = _handoff(directory_seed, seed)
    assert first.exit_code == 2
    assert "Open the Seed project" in first.output

    monkeypatch.chdir(target)
    retry = CliRunner().invoke(app, ["run", "vibe-desktop", str(seed)])
    assert retry.exit_code == 0, retry.output
    assert json.loads(retry.stdout.split("\n", 1)[1])["workspace"] == str(target)

    monkeypatch.chdir(nested)
    wrong = CliRunner().invoke(app, ["run", "vibe-desktop", str(seed)])
    assert wrong.exit_code == 2
    assert "Execute this Ouroboros Seed" not in wrong.stdout


@pytest.mark.parametrize("nested", [False, True])
def test_desktop_unrelated_seed_folder_does_not_select_workspace(directory_seed, nested):
    if nested:
        (Path.cwd() / "src/src").mkdir()
    archive = Path.cwd().parent / "archive"
    (archive / "src").mkdir(parents=True)
    result = _handoff(directory_seed, archive / "seed.yaml")
    assert result.exit_code == 2
    visible = "".join(Text.from_ansi(result.output).plain.replace("│", "").split())
    assert f"({Path.cwd() / 'src'})" in visible
    assert ("absolutepath" in visible) == nested


@pytest.mark.parametrize("root", ["global", "target"])
def test_desktop_keeps_project_root_over_directory_reference(directory_seed, root):
    path = Path("seed.yaml")
    if root == "global":
        path = Path.home() / ".ouroboros/seeds/export/seed.yaml"
    else:
        directory_seed["brownfield_context"]["target_dir"] = str(Path.cwd())

    result = _handoff(directory_seed, path)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.split("\n", 1)[1])["workspace"] == str(Path.cwd())


def test_desktop_rejects_target_subdirectory_as_workspace(directory_seed, monkeypatch):
    project = Path.cwd()
    directory_seed["brownfield_context"]["target_dir"] = str(project)
    monkeypatch.chdir(project / "src")
    result = _handoff(directory_seed, project / "seed.yaml")
    assert result.exit_code != 0
    assert "Open the Seed project" in result.output
    assert "Execute this Ouroboros Seed" not in result.stdout


@pytest.mark.parametrize(
    ("reference", "error"), [("../outside", "escapes"), ("src", "Open the Seed project")]
)
def test_desktop_still_checks_project_references(directory_seed, reference, error):
    context = directory_seed["brownfield_context"]
    if reference == "../outside":
        context["target_dir"] = "."
        context["context_references"][0]["path"] = reference
    result = _handoff(directory_seed)
    assert result.exit_code != 0
    assert "--project-dir" not in result.output
    assert error in result.output
    assert "Execute this Ouroboros Seed" not in result.stdout


@pytest.mark.parametrize("field", ["target_dir", "project_dir", "working_directory"])
@pytest.mark.parametrize(
    "value", [42, ["src"], "", "   ", None], ids=["number", "list", "empty", "blank", "null"]
)
def test_desktop_rejects_malformed_explicit_path(seed_data, field, value):
    section = "brownfield_context" if field == "target_dir" else "metadata"
    seed_data[section][field] = value
    result = _handoff(seed_data)
    assert result.exit_code != 0
    assert field in result.output
    assert "Execute this Ouroboros Seed" not in result.stdout


@pytest.mark.parametrize("field", ["project_dir", "working_directory"])
def test_relative_metadata_recovery_uses_absolute_copy(seed_data, monkeypatch, field):
    project = Path.cwd() / "app"
    project.mkdir()
    seed_data["metadata"][field] = "app"
    first = _handoff(seed_data)
    monkeypatch.chdir(project)
    retry = CliRunner().invoke(app, ["run", "vibe-desktop", "../seed.yaml"])
    for result, target in [(first, project), (retry, project / "app")]:
        assert result.exit_code != 0
        message = " ".join(result.output.replace("│", " ").split())
        assert f"metadata.{field}" in message
        assert "current directory" in message and "absolute path" in message
        assert "".join(f"({target})".split()) in "".join(message.split())
        assert "Execute this Ouroboros Seed" not in result.stdout

    seed_data["metadata"][field] = str(project)
    recovered = _handoff(seed_data, Path("../local.yaml"))
    assert recovered.exit_code == 0, recovered.output
    assert json.loads(recovered.stdout.split("\n", 1)[1])["workspace"] == str(project)


@pytest.mark.parametrize("detected", [False, True], ids=["absolute", "detected-root"])
def test_fixed_project_can_reuse_original_seed(seed_data, monkeypatch, detected):
    project = Path.cwd() / "app"
    project.mkdir()
    seed = Path.cwd() / (".ouroboros/seeds/seed.yaml" if detected else "seed.yaml")
    seed_data["metadata"]["project_dir"] = "app" if detected else str(project)
    first = _handoff(seed_data, seed)
    assert first.exit_code != 0 and "Open the Seed project" in first.output
    assert "absolute path" not in first.output
    monkeypatch.chdir(project)
    retry = CliRunner().invoke(app, ["run", "vibe-desktop", str(seed)])
    assert retry.exit_code == 0, retry.output


@pytest.mark.parametrize("path", [Path("seed.yaml"), Path(".ouroboros/seeds/seed.yaml")])
@pytest.mark.parametrize("nested", [True, False])
def test_relative_brownfield_recovery(seed_data, monkeypatch, path, nested):
    project = Path.cwd() / "app"
    project.mkdir()
    if nested:
        (project / "app").mkdir()
    seed_data["brownfield_context"] = {"project_type": "brownfield", "target_dir": "app"}
    first = _handoff(seed_data, path)
    assert first.exit_code == 2
    message = " ".join(first.output.replace("│", " ").split())
    assert "brownfield_context.target_dir" in message and "absolute path" in message
    monkeypatch.chdir(project)
    retry = CliRunner().invoke(app, ["run", "vibe-desktop", str(Path("..") / path)])
    assert retry.exit_code == 2
    seed_data["brownfield_context"]["target_dir"] = str(project)
    recovered = _handoff(seed_data, Path("../local.yaml"))
    assert recovered.exit_code == 0, recovered.output
    assert json.loads(recovered.stdout.split("\n", 1)[1])["workspace"] == str(project)


@pytest.mark.parametrize("layout", ["sibling", "store", "out_of_tree"])
def test_desktop_retry_from_another_project(seed_data, monkeypatch, layout):
    other = Path.cwd().parent / "work-a"
    other.mkdir()
    seed = other / "seed.yaml"
    if layout == "store":
        seed = other / ".ouroboros/seeds/seed.yaml"
    elif layout == "out_of_tree":
        seed = Path.cwd() / "seed.yaml"
    seed_data["metadata"]["project_dir"] = str(other)
    first = _handoff(seed_data, seed)
    assert first.exit_code != 0 and "Execute this Ouroboros Seed" not in first.stdout
    # Rich can wrap the label mid-phrase in a long workspace path.
    visible = Text.from_ansi(first.output).plain.replace("│", " ")
    assert "--project-dir" not in first.output
    assert "--project-dir" not in "".join(visible.split())
    assert "Vibe Desktop" in " ".join(visible.split())
    monkeypatch.chdir(other)
    retry = CliRunner().invoke(app, ["run", "vibe-desktop", str(seed)])
    assert retry.exit_code == 0, retry.output
    assert json.loads(retry.stdout.split("\n", 1)[1])["workspace"] == str(other)
