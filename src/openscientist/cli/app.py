"""The openscientist CLI: set up, start and stop the stack."""

from __future__ import annotations

import sys
from pathlib import Path

import click
import typer
from rich.console import Console

from openscientist.cli import envfiles, preflight, stack, wizard
from openscientist.cli import updater as host_updater

app = typer.Typer(help="Set up and run OpenScientist.", no_args_is_help=False, add_completion=False)
console = Console()


@app.command()
def setup(
    answers: Path | None = typer.Option(
        None,
        "--answers",
        help="TOML answers file: one table per step, then the step's question keys.",
    ),
    write_answers: Path | None = typer.Option(
        None,
        "--write-answers",
        help="Write the run's answers to this TOML file, never the secrets.",
    ),
) -> None:
    """Run the setup wizard, keeping the generated secrets."""
    if answers is not None:
        exit_code = wizard.run_setup_from_answers(Path.cwd(), answers, write_answers)
        if exit_code:
            raise typer.Exit(exit_code)
        console.print("Wrote .env, .env.db and .env.owner. Run `uv run openscientist` to start.")
        return
    wizard.run_setup(Path.cwd(), write_answers)
    console.print("Wrote .env, .env.db and .env.owner. Run `uv run openscientist` to start.")


@app.command()
def stop() -> None:
    """Stop the stack, keeping the data volume."""
    _require(preflight.docker_findings(preflight.HOST))
    exit_code = stack.stop(Path.cwd(), stack.run_command)
    if exit_code:
        raise typer.Exit(exit_code)


@app.command()
def deploy(
    tag: str = typer.Argument(help="Registry tag of the images, such as sha-<commit> or v1.2.3."),
) -> None:
    """Run the configured stack on the registry images tagged TAG, dumping the database first."""
    root = Path.cwd()
    _require(preflight.docker_findings(preflight.HOST))
    envfiles.migrate_owner_launcher_keys(root)
    if not envfiles.is_configured(root):
        console.print(
            "[red]This checkout is not configured. Run `uv run openscientist setup` first.[/red]"
        )
        raise typer.Exit(1)
    _require(preflight.start_findings(root, preflight.HOST))
    exit_code = stack.deploy(root, tag, stack.run_command)
    if exit_code:
        raise typer.Exit(exit_code)


@app.command()
def updater(
    install: bool = typer.Option(False, help="Install the host updater service."),
    uninstall: bool = typer.Option(False, help="Uninstall the host updater service."),
) -> None:
    """Run the host updater in this checkout."""
    if install and uninstall:
        raise typer.BadParameter("Choose either --install or --uninstall.")
    root = Path.cwd()
    if install or uninstall:
        raise typer.Exit(host_updater.install(root, uninstall=uninstall))
    if sys.platform not in ("linux", "darwin"):
        console.print("The updater supports Linux and macOS only.")
        raise typer.Exit(1)
    raise typer.Exit(host_updater.run(root))


@app.callback(invoke_without_command=True)
def default_command(ctx: click.Context) -> None:
    """Set up when the checkout is not configured, then start the stack."""
    root = Path.cwd()
    # Before setup too, which would otherwise replace the superuser password the volume holds.
    for change in envfiles.split_legacy_env(root):
        console.print(change)
    if ctx.invoked_subcommand is not None:
        return
    # Before the wizard, so a host without Docker learns it before answering every question.
    _require(preflight.docker_findings(preflight.HOST))
    # Move the launcher keys older checkouts keep in .env.owner, so a configured checkout is not sent to the wizard.
    envfiles.migrate_owner_launcher_keys(root)
    if envfiles.is_configured(root):
        _start(root)
    else:
        console.print("Not configured yet, running the setup wizard.")
        wizard.run_setup(root)
        _start(root)


def _start(root: Path) -> None:
    _require(preflight.start_findings(root, preflight.HOST))
    exit_code = stack.start(root, stack.run_command)
    if exit_code:
        raise typer.Exit(exit_code)


def _require(findings: list[preflight.Finding]) -> None:
    """Print the host findings and stop when one of them blocks."""
    if not preflight.report(findings, console):
        raise typer.Exit(1)


def main() -> None:
    """Console script entry point."""
    app()
