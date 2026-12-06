"""The ``sb import`` command: turn folders of pre-stacked FITS into processed targets.

``sb import <folder>`` canonicalises the folder's channel files, writes a
``.starbash`` config inside it and runs the initial auto-processing pipeline;
re-running on a folder that already has ``.starbash`` reprocesses it.  ``sb
import --list`` shows the folders recorded in the user preferences (the
``[imports]`` registry), which doubles as label lookup for reprocessing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from starbash import console
from starbash.aliases import normalize_target_name
from starbash.app import Starbash
from starbash.commands import (
    TABLE_COLUMN_STYLE,
    TABLE_HEADER_STYLE,
    TABLE_VALUE_STYLE,
    cli_command,
)
from starbash.commands.process import ProcessingView
from starbash.exception import UserHandledError
from starbash.processed_target import ProcessedTarget
from starbash.processing import Processing

app = typer.Typer()

#: The user-preferences key holding known import folders.
_IMPORTS_KEY = "imports.dirs"


def _registry_dirs(sb: Starbash) -> list[str]:
    """The ``[imports].dirs`` list from the user preferences (best-effort)."""
    try:
        dirs = sb.user_repo.get(_IMPORTS_KEY, default=[])
    except Exception:  # noqa: BLE001 - a broken prefs file must not crash commands
        return []
    return [str(d) for d in dirs] if isinstance(dirs, list) else []


def _register_import_dir(sb: Starbash, import_dir: Path) -> None:
    """Record an import folder in the user preferences (deduplicated)."""
    dirs = _registry_dirs(sb)
    key = str(import_dir.resolve())
    if key not in dirs:
        dirs.append(key)
        sb.user_repo.set(_IMPORTS_KEY, dirs)
        sb.user_repo.write_config()


def _dir_import_info(import_dir: Path) -> dict[str, Any]:
    """Read a previously imported folder's ``[import]`` block (or {})."""
    marker = import_dir / ".starbash" / "main.toml"
    if not marker.exists():
        return {}
    try:
        return ProcessedTarget.open(import_dir).import_info()
    except Exception:  # noqa: BLE001 - one bad target must not break the listing
        return {}


def _resolve_import_arg(sb: Starbash, what: str) -> Path:
    """Resolve a command argument to an import folder.

    Accepts an existing folder path, or a label from ``sb import --list`` (a
    recorded folder's basename or its ``[import].target``) for reprocessing.
    """
    p = Path(what).expanduser()
    if p.is_dir():
        return p

    wanted = normalize_target_name(what)
    for entry in _registry_dirs(sb):
        d = Path(entry)
        if not d.is_dir():
            continue
        info = _dir_import_info(d)
        if wanted and (
            normalize_target_name(d.name) == wanted
            or normalize_target_name(str(info.get("target") or "")) == wanted
        ):
            return d
    raise UserHandledError(
        f"'{what}' is neither a folder nor a known import label (see 'sb import --list')."
    )


@app.callback(invoke_without_command=True)
@cli_command
def import_callback(
    path: Annotated[
        str | None,
        typer.Argument(
            help="Folder of pre-stacked FITS, or an import label from 'sb import --list'."
        ),
    ] = None,
    list_imports: Annotated[
        bool,
        typer.Option(
            "--list",
            help="List the folders previously imported, without importing anything.",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Regenerate outputs even when they are unchanged."),
    ] = False,
) -> None:
    """Import a folder of pre-stacked FITS and run the initial auto-processing pipeline.

    Re-running on a folder that already has a .starbash directory reprocesses it
    (doit skips whatever is already up to date).
    """
    if list_imports:
        _list_imports()
        return
    if not path:
        raise UserHandledError(
            "sb import needs a folder or a label, or --list (see 'sb import --help')."
        )

    with Starbash("import") as sb:
        target = _resolve_import_arg(sb, path)
        _register_import_dir(sb, target)

        view = ProcessingView.for_console("Import", console)
        with view, Processing(sb) as proc:
            proc.run_import(target, force=force)
            view.finish()


def _list_imports() -> None:
    """Print the folders previously imported with 'sb import'."""
    with Starbash("import.list") as sb:
        dirs = _registry_dirs(sb)
        if not dirs:
            console.print(
                "[cyan]No imported targets yet. Use 'sb import <folder-of-stacked-fits>'.[/cyan]"
            )
            return

        table = Table(title="Imported targets")
        table.add_column("Target", style=TABLE_HEADER_STYLE)
        table.add_column("Source folder", style=TABLE_VALUE_STYLE)
        table.add_column("Channels", style=TABLE_COLUMN_STYLE)
        for entry in dirs:
            d = Path(entry)
            if not d.is_dir():
                table.add_row("[red]missing[/red]", entry, "")
                continue
            info = _dir_import_info(d)
            target = str(info.get("target") or d.name)
            channels = ", ".join(str(v) for v in (info.get("channels") or {}).values())
            table.add_row(target, str(d), channels)
        console.print(table)
