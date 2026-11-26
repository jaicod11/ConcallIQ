"""Command-line entry point: `python -m concalliq <command>` (or just `concalliq <command>`)."""

import typer

from concalliq import __version__

app = typer.Typer(name="concalliq", no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """ConcallIQ: watch NSE/BSE for concall transcripts and summarise them."""
    # WHY an empty callback: without it Typer collapses an app with a single command into
    # that command, so `concalliq version` would not work. The callback forces "group" mode,
    # which also lets later phases add `run`, `serve`, ... without changing how the CLI is used.


@app.command()
def version() -> None:
    """Print the ConcallIQ version."""
    typer.echo(__version__)


if __name__ == "__main__":
    app()
