"""Shared zero-GPU Typer helpers for Foundry CLI entry points."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any, Final, Never

import typer

FORWARD_CTX: Final[dict[str, Any]] = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    "help_option_names": [],
}


def make_typer(help_text: str | None = None, *, group: bool = False) -> typer.Typer:
    """Construct a Typer app with plain `-h/--help` and non-collapsing groups."""
    app = typer.Typer(
        help=help_text,
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
        no_args_is_help=False,
        context_settings={"help_option_names": ["-h", "--help"]},
    )
    if group:
        @app.callback()
        def _group() -> None:
            pass
    return app


def cli_error(message: str, *, code: int = 2) -> Never:
    """Print an error message to stderr and exit with `code`."""
    typer.echo(message, err=True)
    raise typer.Exit(code=code)


def run_cli(
    fn_or_app: Any,
    argv: Sequence[str] | None = None,
    *,
    prog: str,
    obj: Any = None,
    help_text: str | None = None,
) -> int:
    """Invoke a Typer app or command callback and map Typer exits to `SystemExit`."""
    app = fn_or_app if isinstance(fn_or_app, typer.Typer) else make_typer(help_text)
    if app is not fn_or_app:
        app.command()(fn_or_app)
    cmd = typer.main.get_command(app)
    raw_args = list(sys.argv[1:] if argv is None else argv)
    try:
        with cmd.make_context(prog, raw_args, obj=obj) as ctx:
            res = cmd.invoke(ctx)
    except typer.Exit as exc:
        raise SystemExit(exc.exit_code) from None
    except typer.exceptions.TyperException as exc:
        if show := getattr(exc, "show", None):
            show()
        raise SystemExit(int(getattr(exc, "exit_code", 1))) from None
    return int(res) if isinstance(res, int) else 0
