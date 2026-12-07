"""CLI for the portable zero-daemon cloud runtime."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from typing import Annotated

import typer

from ouroboros.cloud.bundle import export_bundle, import_bundle
from ouroboros.cloud.driver import CloudApprovalRequired, CloudDriver, CloudRecoveryRequired
from ouroboros.cloud.environment import detect_environment
from ouroboros.cloud.state import CloudStateLockTimeout

app = typer.Typer(name="cloud", help="Run a workspace-local zero-daemon cloud workflow.")
record_app = typer.Typer(help="Record portable workflow evidence.")
bundle_app = typer.Typer(help="Export or import a portable workflow bundle.")


def _driver(workspace: Path | None) -> CloudDriver:
    return CloudDriver(detect_environment(workspace).workspace)


@app.command()
def init(
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None, seed: str = ""
) -> None:
    state = _driver(workspace).init(seed)
    typer.echo(json.dumps(state.to_dict(), indent=2, sort_keys=True))


@app.command()
def plan(
    steps: Annotated[list[str], typer.Argument()],
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    state = _driver(workspace).plan(steps)
    typer.echo(json.dumps(state.to_dict(), indent=2, sort_keys=True))


@app.command(name="seed")
def seed_plan(
    seed: str, workspace: Annotated[Path | None, typer.Option("--workspace")] = None
) -> None:
    state = _driver(workspace).init(seed)
    typer.echo(json.dumps(state.to_dict(), indent=2, sort_keys=True))


@app.command()
def next(workspace: Annotated[Path | None, typer.Option("--workspace")] = None) -> None:
    driver = _driver(workspace)
    try:
        result = driver.next()
    except CloudStateLockTimeout as exc:
        typer.echo(json.dumps({"error": "state_lock_timeout", "message": str(exc)}))
        raise typer.Exit(code=2) from exc
    except CloudRecoveryRequired as exc:
        typer.echo(
            json.dumps(
                {
                    "error": "recovery_required",
                    "in_flight": driver.state.in_flight,
                    "message": str(exc),
                },
                sort_keys=True,
            )
        )
        raise typer.Exit(code=2) from exc
    except CloudApprovalRequired as exc:
        typer.echo(json.dumps({"error": "approval_required", "message": str(exc)}))
        raise typer.Exit(code=2) from exc
    typer.echo("no pending step" if result is None else json.dumps(asdict(result), sort_keys=True))


@app.command()
def recover(
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    step: Annotated[int | None, typer.Option("--step")] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Acknowledge an interrupted step after inspecting its host-side effects."""
    result = _driver(workspace).recover(
        returncode=returncode, stdout=stdout, stderr=stderr, step=step
    )
    typer.echo(json.dumps(asdict(result), sort_keys=True))


@app.command()
def approve(workspace: Annotated[Path | None, typer.Option("--workspace")] = None) -> None:
    """Approve an imported plan for host execution."""
    typer.echo(json.dumps(_driver(workspace).approve().to_dict(), sort_keys=True))


@record_app.command("evidence")
def record_evidence(
    name: str,
    value: str,
    step: Annotated[int | None, typer.Option("--step")] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    typer.echo(
        json.dumps(
            _driver(workspace).record_evidence(name, value, step).to_dict(),
            indent=2,
            sort_keys=True,
        )
    )


@app.command()
def verify(workspace: Annotated[Path | None, typer.Option("--workspace")] = None) -> None:
    driver = _driver(workspace)
    valid = driver.verify()
    typer.echo(json.dumps(driver.state.verification_receipts[-1], sort_keys=True))
    raise typer.Exit(code=0 if valid else 1)


@app.command()
def status(workspace: Annotated[Path | None, typer.Option("--workspace")] = None) -> None:
    """Print the current portable state and detected host constraints."""
    driver = _driver(workspace)
    environment = detect_environment(driver.store.workspace)
    typer.echo(
        json.dumps(
            {"environment": environment.to_dict(), "state": driver.state.to_dict()},
            indent=2,
            sort_keys=True,
        )
    )


@bundle_app.command("export")
def bundle_export(
    destination: Path, workspace: Annotated[Path | None, typer.Option("--workspace")] = None
) -> None:
    typer.echo(str(export_bundle(_driver(workspace).store.workspace, destination)))


@bundle_app.command("import")
def bundle_import(
    bundle: Path, workspace: Annotated[Path | None, typer.Option("--workspace")] = None
) -> None:
    typer.echo(str(import_bundle(bundle, _driver(workspace).store.workspace)))


# Keep single-command spellings stable for scripts while supporting readable
# ``cloud record evidence`` and ``cloud bundle export`` forms.
app.command(name="record-evidence")(record_evidence)
app.command(name="bundle-export")(bundle_export)
app.command(name="bundle-import")(bundle_import)
app.command(name="next-step")(next)
app.add_typer(record_app, name="record")
app.add_typer(bundle_app, name="bundle")


# Long-form spellings read naturally in host-turn instructions. Keep the
# original bundle-* names for compatibility with the first cloud prototype.
app.command(name="export-bundle")(bundle_export)
app.command(name="import-bundle")(bundle_import)
