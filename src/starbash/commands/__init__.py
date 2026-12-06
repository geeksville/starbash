"""Shared utilities for starbash commands."""

import functools
from collections.abc import Callable

import typer
from rich.style import Style

from starbash.exception import NonSoftwareError

# Define reusable table styles
TABLE_COLUMN_STYLE = Style(color="cyan")
TABLE_VALUE_STYLE = Style(color="green")
TABLE_HEADER_STYLE = Style(color="magenta", bold=True)
SPINNER_STYLE = Style(color="magenta", bold=True)

__all__ = [
    "TABLE_COLUMN_STYLE",
    "TABLE_VALUE_STYLE",
    "TABLE_HEADER_STYLE",
    "SPINNER_STYLE",
    "cli_command",
    "format_duration",
]


def cli_command[**P, T](func: Callable[P, T]) -> Callable[P, T]:
    """Wrap a typer command callback so a user-facing error prints and exits 1.

    ``Starbash.__exit__`` already converts a :class:`NonSoftwareError` raised
    *inside* ``with Starbash()`` into ``Error: ...`` + exit code 1.  This
    decorator covers the ones raised before or around that context -- argument
    validation, registry lookups, ... -- so a user mistake never surfaces as a
    traceback.  Any other exception still propagates unchanged.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return func(*args, **kwargs)
        except NonSoftwareError as e:
            from starbash import console  # Lazy: avoids an import cycle

            console.print(f"Error: {e}")
            raise typer.Exit(code=1) from None

    return wrapper


def format_duration(seconds: int | float) -> str:
    """Format seconds as a human-readable duration string."""
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 120:
        minutes = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    else:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
