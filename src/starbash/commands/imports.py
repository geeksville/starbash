"""The ``sb import`` command: turn pre-stacked FITS folders or exported URLs into processed targets.

``sb import --dir <dirname>`` scans ``<dirname>`` for pre-stacked channel FITS
files, copies them into a target folder inside the configured ``processed``
repository, writes ``.starbash/`` inside that target folder, and runs the
initial auto-processing pipeline.

Pointing ``--dir`` at a folder that already carries ``.starbash/main.toml`` with
its ``[imported]`` channel map is a **reprocess**: that folder *is* the processed
target, so it is neither re-scanned nor copied (a finished folder also holds
generated outputs such as ``SHO.fits``/``crop_stacked_Ha.fits``, which are not
channels) and the ordinary up-to-date machinery skips unchanged stages
(doc/plans/import.md §1).

``sb import --url <url>`` fetches ``<url>/export.zip`` from a published Starbash
target (if it is a fat export containing FITS data), unpacks it into the
``processed`` repository, and runs the pipeline locally.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Any

import typer

from starbash import console
from starbash.app import Starbash
from starbash.commands.process import ProcessingView
from starbash.exception import UserHandledError, raise_missing_repo
from starbash.importing import (
    copy_channels_to_target,
    detect_channels,
    disambiguate_target_name,
    download_export_zip,
    extract_export_zip,
    has_imported_block,
    resolve_dataset_citation,
)
from starbash.processing import Processing

app = typer.Typer()


def _processed_repo_root(sb: Starbash) -> Path:
    """Return the local ``processed`` repository root, or raise a clear error."""
    repo = sb.repo_manager.get_repo_by_kind("processed")
    if repo is None:
        raise_missing_repo("processed")
    root = repo.get_path()
    if root is None:
        raise UserHandledError(
            "The configured 'processed' repository has no local filesystem path."
        )
    root.mkdir(parents=True, exist_ok=True)
    return root


def _run_import(
    sb: Starbash,
    target_dir: Path,
    *,
    force: bool,
    channels_override: tuple[list[Any], dict[str, str]] | None = None,
    dataset_citation: dict[str, Any] | None = None,
    source_dir: str | None = None,
    source_url: str | None = None,
    prompt_attribution: bool = True,
) -> None:
    """Run the import/reprocess pipeline over ``target_dir`` under the live view."""
    view = ProcessingView.for_console("Import", console)
    with view, Processing(sb) as proc:
        proc.run_import(
            target_dir,
            force=force,
            channels_override=channels_override,
            dataset_citation=dataset_citation,
            source_dir=source_dir,
            source_url=source_url,
            prompt_attribution=prompt_attribution,
        )
        view.finish()


def _import_from_dir(sb: Starbash, source_dir: Path, *, force: bool) -> None:
    """Import pre-stacked FITS from ``source_dir`` into the ``processed`` repo.

    A folder that is already an imported target (``.starbash/main.toml`` with its
    ``[imported]`` channel map) is **reprocessed in place** rather than scanned and
    copied: ``Processing.run_import()`` rebuilds the channels from that recorded map,
    so the generated outputs a finished folder holds are never mistaken for channels
    (doc/plans/import.md §1, §4 D6).
    """
    source_dir = source_dir.expanduser().resolve()
    if not source_dir.is_dir():
        raise UserHandledError(f"Import folder does not exist: {source_dir}")

    if has_imported_block(source_dir):
        console.print(f"[green]Reprocessing imported target: {source_dir}[/green]")
        _run_import(sb, source_dir, force=force)
        return

    processed_root = _processed_repo_root(sb)
    channels = detect_channels(source_dir)
    base_name = str(channels[0].header.get("OBJECT") or source_dir.name or "import")
    target_name = disambiguate_target_name(processed_root, base_name)
    target_dir = processed_root / target_name

    dataset_citation = resolve_dataset_citation(
        channels,
        target_name=target_name,
        prompt_user=True,
    )

    original_map = {ch.channel: ch.source.name for ch in channels}
    copy_channels_to_target(channels, target_dir, attrsess=dataset_citation or None)

    _run_import(
        sb,
        target_dir,
        force=force,
        channels_override=(channels, original_map),
        dataset_citation=dataset_citation,
        source_dir=str(source_dir),
    )


def _import_from_url(sb: Starbash, url: str, *, force: bool) -> None:
    """Download ``<url>/export.zip`` into the ``processed`` repo and process it."""
    processed_root = _processed_repo_root(sb)
    with tempfile.TemporaryDirectory() as tmp_dir:
        zip_path = Path(tmp_dir) / "export.zip"
        download_export_zip(url, zip_path)
        target_dir, _target_name, _fits_files = extract_export_zip(zip_path, processed_root)

    _run_import(sb, target_dir, force=force, source_url=url, prompt_attribution=False)


@app.callback(invoke_without_command=True)
def import_callback(
    dir: Annotated[
        Path | None,
        typer.Option(
            "--dir",
            help="Folder of pre-stacked FITS files to copy and import into your processed repository.",
        ),
    ] = None,
    url: Annotated[
        str | None,
        typer.Option(
            "--url",
            help="Published Starbash target URL (fetches <url>/export.zip) to import locally.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Regenerate outputs even when they are unchanged."),
    ] = False,
) -> None:
    """Import pre-stacked FITS from --dir or an exported target from --url."""
    with Starbash("import") as sb:
        if (dir is None and url is None) or (dir is not None and url is not None):
            raise UserHandledError(
                "sb import requires exactly one of --dir <dirname> or --url <url> "
                "(see 'sb import --help')."
            )
        if dir is not None:
            _import_from_dir(sb, dir, force=force)
        elif url is not None:
            _import_from_url(sb, url, force=force)
