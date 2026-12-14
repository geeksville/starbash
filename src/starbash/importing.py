"""Helpers for ``sb import``: turn a folder of pre-stacked FITS into a processed target.

Pure functions only — no ``Processing`` coupling — so the channel detection,
canonical renaming and session synthesis are unit-testable in isolation.  The
pipeline integration lives in :meth:`starbash.processing.Processing.run_import`
(see ``doc/plans/import.md``).

Design notes (doc/plans/import.md §3-§4): the post-stack recipes consume
"stack outputs as image rows carrying ``default_metadata``".  Importing builds
exactly that: each channel file is renamed to its canonical ``stacked_<CH>.fits``
name (so ``after = "stack_.*"`` and the ``_Ha``/``_OIII``/``_Sii`` filename
filters match), and the seed rows carry the duo ``FILTER`` the palettes gate on.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from starbash.aliases import normalize_target_name, pre_normalize
from starbash.citation import (
    build_citation,
    citation_from_fits_header,
    write_fits_attribution,
)
from starbash.exception import UserHandledError
from starbash.fits import read_fits_header, sanitize_site_coordinates

__all__ = [
    "CHANNELS",
    "ImportedChannel",
    "canonicalize",
    "channel_from_header",
    "channel_from_name",
    "channels_from_imported",
    "copy_channels_to_target",
    "default_metadata",
    "detect_channels",
    "disambiguate_target_name",
    "download_export_zip",
    "extract_export_zip",
    "has_imported_block",
    "resolve_dataset_citation",
    "seed_rows",
    "synthetic_sessions",
]

#: Canonical channel names, in the order the SHO/HOO palettes select them.
#: ``broadband`` is the single-image catch-all (no narrowband channels to combine).
CHANNELS: tuple[str, ...] = ("Ha", "OIII", "Sii", "broadband")

#: FITS ``FILTER`` values -> canonical channel.  Keys are ``pre_normalize``d
#: (lowercase, punctuation/whitespace stripped), so "H-Alpha" and "halpha" both
#: match.  A pre-stacked mono Ha channel carries ``FILTER=H`` on disk.
_NARROWBAND_FILTERS: dict[str, str] = {
    "ha": "Ha",
    "h": "Ha",
    "halpha": "Ha",
    "hydrogen": "Ha",
    "oiii": "OIII",
    "o3": "OIII",
    "o": "OIII",
    "sii": "Sii",
    "s2": "Sii",
    "s": "Sii",
}

#: FILTER values that mean "no narrowband channel" -> treat the file as a
#: broadband plate (single-image import).
_BROADBAND_FILTERS = frozenset(
    {
        "",
        "none",
        "clear",
        "luminance",
        "lum",
        "l",
        "r",
        "g",
        "b",
        "vis",
        "ircut",
        "lp",
        "tri",
    }
)

#: Basename word -> canonical channel, the fallback for files with no usable
#: FILTER header (internet posts often rename the files).  Case-insensitive.
_NAME_RE = re.compile(r"(?<![a-z])(ha|halpha|hydrogen|oiii|o3|sii|s2)(?![a-z])", re.IGNORECASE)

#: FITS header keys that are noise for seeds/reports (dimensions, commentary,
#: internal pointers), or plain wrong for a copy (path-ish keys).
_HEADER_SKIP = frozenset(
    {
        "SIMPLE",
        "BITPIX",
        "NAXIS",
        "BZERO",
        "BSCALE",
        "EXTEND",
        "HISTORY",
        "COMMENT",
        "path",
        "id",
        "repo_id",
    }
)

#: The simulated duo-filter the palettes gate on (``FILTER in [HaOiii, SiiOiii]``).
#: One value for every narrowband channel, exactly as the real ``stack_dual_duo``
#: lineage presents them downstream (see doc/plans/import.md §4 D4).
_NARROWBAND_FILTER_META = "HaOiii"


@dataclass
class ImportedChannel:
    """One imported FITS file and the canonical channel it fills."""

    channel: str  #: one of CHANNELS
    source: Path  #: the on-disk file as found (before canonicalisation)
    header: dict[str, Any]  #: cleaned FITS header (reporting + seed metadata)
    filter: str | None  #: the original ``FILTER`` header value
    filter_meta: str  #: pipeline-facing FILTER value (a known alias, for the palettes)


def _report_filter(channel: ImportedChannel) -> str:
    """The ``FILTER`` value a synthetic session should *report*.

    This is deliberately not :attr:`ImportedChannel.filter_meta`: ``HaOiii`` is a
    recipe gate (``palette/*.toml`` requires a duo filter), not a capture fact.
    Reporting it made the equipment catalog resolve a real vendor product that
    was never used for the frames — e.g. an imported folder of mono H/O/S masters
    was published as an "Optolong L-Ultimate" target, because that entry's
    ``fits.filter`` is the generic ``HaOiii`` alias (doc/plans/import.md §4 D5).

    A narrowband channel therefore reports the channel it is (``Ha``/``OIII``/
    ``Sii``); a broadband plate reports its own ``FILTER`` header when it has one,
    else ``None`` (the alias for "no narrowband filter").
    """
    if channel.channel != "broadband":
        return channel.channel
    original = str(channel.filter).strip() if channel.filter is not None else ""
    return original or "None"


def channel_from_header(filter_value: str | None) -> str | None:
    """The canonical channel named by a ``FILTER`` header, or None if ambiguous.

    ``H``/``Ha``/``H-Alpha`` -> ``Ha``; ``O``/``OIII``/``O3`` -> ``OIII``;
    ``S``/``SII``/``S2`` -> ``Sii``; ``L``/``R``/``G``/``B``/``None``/missing ->
    ``broadband``.  Anything else is ambiguous (returns None).
    """
    key = pre_normalize(str(filter_value)) if filter_value else ""
    if key in _NARROWBAND_FILTERS:
        return _NARROWBAND_FILTERS[key]
    if key in _BROADBAND_FILTERS:
        return "broadband"
    return None


def channel_from_name(file_name: str) -> str | None:
    """The canonical channel named by a filename (``"NGC 281 Oiii.fit"`` -> OIII)."""
    match = _NAME_RE.search(file_name)
    if match is None:
        return None
    return {
        "ha": "Ha",
        "halpha": "Ha",
        "hydrogen": "Ha",
        "oiii": "OIII",
        "o3": "OIII",
        "sii": "Sii",
        "s2": "Sii",
    }[match.group(1).lower()]


def _clean_header(header: dict[str, Any]) -> dict[str, Any]:
    """Drop noisy/empty keys from a raw FITS header for seeds and reports."""
    cleaned: dict[str, Any] = {}
    for key, value in header.items():
        if key in _HEADER_SKIP or key.startswith("HISTORY"):
            continue
        if value is None or value == "":
            continue
        cleaned[key] = value
    return cleaned


def _default_ask(file: Path, filter_value: str | None) -> str | None:
    """Ask the user which channel an unclassifiable file is (interactive)."""
    from starbash.interaction import get_interaction

    answer = get_interaction().text(
        f"Unknown channel for {file.name} (FILTER={filter_value!r}). "
        "Enter Ha, OIII, Sii, broadband, or skip:",
        default="skip",
    )
    answer = (answer or "").strip().lower()
    if answer in ("skip", "s", ""):
        return None
    for channel in CHANNELS:
        if answer == channel.lower():
            return channel
    # Loosen once: "ha" -> "Ha", "o3"/"oiii" -> "OIII", "s2"/"sii" -> "Sii".
    return channel_from_header(answer) or channel_from_name(answer)


def detect_channels(
    import_dir: Path | str,
    *,
    ask: Callable[[Path, str | None], str | None] | None = _default_ask,
) -> list[ImportedChannel]:
    """Identify each FITS file's canonical channel.

    Resolution order per file (doc/plans/import.md §4 D3): ``FILTER`` header,
    then filename, then ``ask`` (an interactive prompt by default; ``ask=None``
    fails on an unclassifiable file instead of prompting).

    Raises:
        UserHandledError: no FITS files; two files claiming the same channel;
            files with different ``OBJECT`` values; narrowband and broadband
            files mixed in one folder; a file that cannot be classified.
    """
    import_dir = Path(import_dir)
    files = sorted([*import_dir.glob("*.fit"), *import_dir.glob("*.fits")])
    if not files:
        raise UserHandledError(
            f"No FITS files found in {import_dir}. Point 'sb import' at a folder "
            "of pre-stacked frames."
        )

    result: list[ImportedChannel] = []
    claimed: dict[str, Path] = {}
    objects: set[str] = set()

    for f in files:
        try:
            header = _clean_header(read_fits_header(f))
        except Exception as e:  # noqa: BLE001 - a corrupt file is a user-facing error
            raise UserHandledError(f"Could not read FITS header of {f}: {e}") from e

        obj = header.get("OBJECT")
        if obj:
            objects.add(str(obj))

        raw_filter = header.get("FILTER")
        # Header first ... a *missing* FILTER header is ambiguous, so prefer the
        # filename hint over the broadband default in that case.
        channel = channel_from_header(str(raw_filter)) if raw_filter is not None else None
        if channel is None:
            channel = channel_from_name(f.name)
        if channel is None:
            if raw_filter is None:
                # No FILTER and no filename hint: a bare unlabeled plate.
                channel = "broadband"
            elif ask is None:
                raise UserHandledError(
                    f"Could not tell what channel {f.name} is (FILTER="
                    f"{raw_filter!r}). Rename it to include Ha, OIII "
                    "or Sii, or add an alias."
                )
            else:
                channel = ask(f, raw_filter)
        if channel is None:  # the user skipped this file
            logging.warning("Skipping unclassifiable file %s", f.name)
            continue
        if channel not in CHANNELS:
            raise UserHandledError(
                f"Unknown channel {channel!r} for {f.name} (expected one of {', '.join(CHANNELS)})"
            )
        if channel in claimed:
            raise UserHandledError(
                f"Both {claimed[channel].name} and {f.name} look like the "
                f"'{channel}' channel. Each channel may only be imported once; "
                "rename one of them or split the folder."
            )
        claimed[channel] = f
        result.append(
            ImportedChannel(
                channel=channel,
                source=f,
                header=header,
                filter=header.get("FILTER"),
                filter_meta=_NARROWBAND_FILTER_META if channel != "broadband" else "None",
            )
        )

    if not result:
        raise UserHandledError(f"No classifiable FITS files in {import_dir}")

    if len(objects) > 1:
        raise UserHandledError(
            f"Files in {import_dir} name different objects ({sorted(objects)}). "
            "Import one target per folder."
        )

    channels_present = [ch.channel for ch in result]
    has_broadband = "broadband" in channels_present
    has_narrowband = any(ch != "broadband" for ch in channels_present)
    if has_narrowband and has_broadband:
        names = ", ".join(ch.source.name for ch in result if ch.channel == "broadband")
        raise UserHandledError(
            f"{names} look like broadband plates, but the folder also has "
            "narrowband (Ha/OIII/Sii) channels. Keep each import to one kind."
        )

    return result


def channels_from_imported(
    import_dir: Path | str,
) -> tuple[list[ImportedChannel], dict[str, str]] | None:
    """Rebuild the import channels from a previously written ``[imported]`` block.

    A reprocess must not re-scan the whole folder: it now also holds the
    generated outputs (``SHO.fits``, ``merged_*``, ...) which are not channels.
    The recorded channel map is authoritative (doc/plans/import.md §4 D6).

    Returns:
        ``(channels, original_name_by_channel)``, or None when the target has
        no ``[imported]`` block (a fresh import should scan instead).

    Raises:
        UserHandledError: a recorded channel file is missing, or a file's
            ``FILTER`` no longer matches the channel it was imported as.
    """
    import_dir = Path(import_dir)
    main_toml = import_dir / ".starbash" / "main.toml"
    if not main_toml.exists():
        return None
    import tomlkit

    try:
        document = tomlkit.parse(main_toml.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a broken config falls back to a fresh scan
        return None
    block = document.get("imported")
    if not isinstance(block, dict):
        return None
    recorded: dict[Any, Any] = block.get("channels") or {}

    channels: list[ImportedChannel] = []
    original_map: dict[str, str] = {}
    for raw_channel, original in recorded.items():
        channel = str(raw_channel)
        canonical = import_dir / f"stacked_{channel}.fits"
        if not canonical.exists():
            raise UserHandledError(
                f"Missing imported channel {canonical.name} (recorded from "
                f"'{original}'). Re-import the folder from a fresh copy."
            )
        header = _clean_header(read_fits_header(canonical))
        detected = channel_from_header(header.get("FILTER"))
        if detected is None:
            detected = channel_from_name(canonical.name)
        if detected and detected != channel:
            raise UserHandledError(
                f"{canonical.name} now looks like channel '{detected}' but was "
                f"imported as '{channel}'. Refusing to reprocess a changed file."
            )
        channels.append(
            ImportedChannel(
                channel=channel,
                source=canonical,
                header=header,
                filter=header.get("FILTER"),
                filter_meta=_NARROWBAND_FILTER_META if channel != "broadband" else "None",
            )
        )
        original_map[channel] = str(original)

    return (channels, original_map) if channels else None


def has_imported_block(import_dir: Path | str) -> bool:
    """True when ``import_dir`` already *is* an imported target (ready to reprocess).

    The authoritative marker is a ``.starbash/main.toml`` whose ``[imported]`` block
    carries a channel map (doc/plans/import.md §4 D6).  ``sb import --dir`` uses this
    to choose the reprocess path instead of re-scanning: a finished target folder
    also holds generated outputs (``SHO.fits``, ``crop_stacked_Ha.fits``, ...) that
    are not channels (§1).

    A block without a channel map is *not* a reprocess: :meth:`channels_from_imported`
    returns None for it and ``run_import`` falls back to a folder scan.
    """
    main_toml = Path(import_dir) / ".starbash" / "main.toml"
    if not main_toml.exists():
        return False
    import tomlkit

    try:
        document = tomlkit.parse(main_toml.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a broken config is not a usable reprocess
        return False
    block = document.get("imported")
    if not isinstance(block, dict):
        return False
    channels = block.get("channels")
    return isinstance(channels, dict) and bool(channels)


def canonicalize(
    import_dir: Path | str, channels: list[ImportedChannel]
) -> tuple[list[Path], dict[str, str]]:
    """Rename each channel's file to its canonical ``stacked_<CH>.fits`` name.

    Renaming in place (rather than copying/linking) keeps the folder
    self-contained; the original download name is preserved in the target's
    ``[imported].channels`` block for provenance (doc/plans/import.md §4 D2).

    Returns:
        The canonical ``(paths, channel -> final filename)`` mapping.
        Idempotent: calling again on already-canonicalised files is a no-op.
    """
    import_dir = Path(import_dir)
    canonical_paths: list[Path] = []
    channel_map: dict[str, str] = {}
    for ch in channels:
        dest = import_dir / f"stacked_{ch.channel}.fits"
        if dest.exists() and dest.resolve() != ch.source.resolve():
            raise UserHandledError(
                f"Canonical name {dest.name} already exists as a different file. "
                f"Refusing to rename {ch.source.name} over it."
            )
        if dest.resolve() != ch.source.resolve():
            logging.info("Renaming %s -> %s (channel %s)", ch.source.name, dest.name, ch.channel)
            ch.source.rename(dest)
            ch.source = dest
        canonical_paths.append(dest)
        channel_map[ch.channel] = dest.name
    return canonical_paths, channel_map


def default_metadata(channels: list[ImportedChannel]) -> dict[str, Any]:
    """Shared seed metadata every downstream task inherits via context clones.

    ``FILTER`` is the crucial key: the palettes gate on it, and - exactly like a
    real duo stack lineage - one value propagates to every channel's files
    (doc/plans/import.md §4 D4, §8).
    """
    reference = channels[0]
    metadata = dict(reference.header)
    metadata["FILTER"] = reference.filter_meta
    metadata["IMAGETYP"] = "light"
    return metadata


def seed_rows(canonical_paths: list[Path], shared_metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """The seed task's output rows: canonical files completed with shared metadata."""
    return [
        {**shared_metadata, "abspath": str(path), "path": path.name} for path in canonical_paths
    ]


def synthetic_sessions(
    channels: list[ImportedChannel],
    *,
    citation: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """One reporting-only session per channel, shaped like a ``search_session`` row.

    These feed ``about.toml`` / ``sessions.toml`` only; the pipeline itself runs
    with no sessions (doc/plans/import.md §4 D5).  Sessions without a usable
    ``DATE-OBS`` are omitted (reporting needs a sortable start).

    ``filter`` / ``metadata["FILTER"]`` describe what was actually captured (see
    :func:`_report_filter`), never the pipeline's synthetic duo gate — the seed's
    ``default_metadata`` carries that separately.
    """
    sessions: list[dict[str, Any]] = []
    for ch in channels:
        header = ch.header
        date_obs = header.get("DATE-OBS")
        if not date_obs:
            continue
        exptime = header.get("EXPTIME")
        try:
            exptime = float(exptime) if exptime is not None else 0.0
        except (TypeError, ValueError):
            exptime = 0.0
        metadata = dict(header)
        filter_name = _report_filter(ch)
        metadata["FILTER"] = filter_name
        metadata["IMAGETYP"] = "light"
        session_row: dict[str, Any] = {
            "start": date_obs,
            "end": date_obs,
            "filter": filter_name,
            "imagetyp": "light",
            "object": header.get("OBJECT"),
            "telescop": header.get("TELESCOP") or "",
            "num_images": 1,
            "exptime_total": exptime,
            "exptime": exptime,
            "metadata": metadata,
        }
        if citation:
            session_row["citation"] = dict(citation)
        sessions.append(session_row)
    return sessions


def disambiguate_target_name(processed_root: Path, base_name: str) -> str:
    """Return a unique directory name under ``processed_root``.

    If ``<processed_root>/<base_name>`` does not exist, returns ``base_name``.
    Otherwise returns ``<base_name>_import1``, ``<base_name>_import2``, etc.
    """
    clean = normalize_target_name(base_name) or "import"
    if not (processed_root / clean).exists():
        return clean
    index = 1
    while (processed_root / f"{clean}_import{index}").exists():
        index += 1
    return f"{clean}_import{index}"


def resolve_dataset_citation(
    channels: list[ImportedChannel],
    *,
    target_name: str | None = None,
    existing_sessions_toml: Path | None = None,
    prompt_user: bool = True,
) -> dict[str, Any]:
    """Resolve dataset attribution from existing sessions, FITS headers, or user prompt.

    Search order:
    1. Existing ``sessions.toml`` ``[[sessions]].citation`` (e.g. from an exported zip).
    2. FITS headers on any channel (``ATTRSESS`` JSON, then ``OBSERVER`` / ``AUTHOR``).
    3. Interactive prompt via ``get_interaction().text(...)`` for name, email,
       website, and license (empty answers leave each field unset).
    """
    if existing_sessions_toml is not None and existing_sessions_toml.exists():
        import tomlkit

        try:
            doc = tomlkit.parse(existing_sessions_toml.read_text(encoding="utf-8"))
            for sess in doc.get("sessions", []) or []:
                cit = sess.get("citation") if isinstance(sess, dict) else None
                if isinstance(cit, dict) and cit:
                    return {str(k): v for k, v in cit.items()}
        except Exception:  # noqa: BLE001 - fall back to FITS headers
            pass

    for ch in channels:
        found = citation_from_fits_header(ch.header, target_name=target_name)
        if found:
            return found

    if not prompt_user:
        return {}

    from starbash.interaction import get_interaction

    interaction = get_interaction()
    name = interaction.text(
        "Dataset author name (optional, press Enter to skip)",
        default="",
        show_default=False,
    ).strip()
    email = interaction.text(
        "Dataset author email (optional, press Enter to skip)",
        default="",
        show_default=False,
    ).strip()
    website = interaction.text(
        "Dataset author website URL (optional, press Enter to skip)",
        default="",
        show_default=False,
    ).strip()
    license_name = interaction.text(
        "Dataset license (e.g. CC-BY-4.0, optional, press Enter to skip)",
        default="",
        show_default=False,
    ).strip()

    return build_citation(
        name=name or None,
        email=email or None,
        website=website or None,
        license_name=license_name or None,
        title=target_name,
        message="If you use this dataset, please cite it using these metadata.",
    )


def copy_channels_to_target(
    channels: list[ImportedChannel],
    dest_dir: Path,
    *,
    attrsess: dict[str, Any] | None = None,
) -> tuple[list[Path], dict[str, str]]:
    """Copy imported channel FITS files into ``dest_dir/stacked_<CH>.fits``.

    Leaves the source directory completely untouched. If ``attrsess`` is
    provided, writes the ``ATTRSESS`` header onto each copied FITS file.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    canonical_paths: list[Path] = []
    channel_map: dict[str, str] = {}
    for ch in channels:
        dest = dest_dir / f"stacked_{ch.channel}.fits"
        if dest.exists() and dest.resolve() == ch.source.resolve():
            canonical_paths.append(dest)
            channel_map[ch.channel] = dest.name
            continue
        if dest.exists():
            raise UserHandledError(
                f"Canonical name {dest.name} already exists in {dest_dir}. "
                f"Refusing to overwrite with {ch.source.name}."
            )
        logging.info("Copying %s -> %s (channel %s)", ch.source.name, dest, ch.channel)
        shutil.copy2(ch.source, dest)
        ch.source = dest
        # The source is someone else's stacked frame: scrub its observer site
        # coordinates (PII) before it joins our processed tree and gets exported.
        try:
            sanitize_site_coordinates(dest)
        except Exception as exc:  # noqa: BLE001 - best-effort PII scrub
            logging.debug("Could not round site coordinates in %s: %s", dest, exc)
        if attrsess:
            try:
                write_fits_attribution(dest, attrsess=attrsess)
            except Exception as exc:  # noqa: BLE001 - best-effort FITS header update
                logging.debug("Could not write ATTRSESS to %s: %s", dest, exc)
        canonical_paths.append(dest)
        channel_map[ch.channel] = dest.name
    return canonical_paths, channel_map


def _export_zip_url(url: str) -> str:
    """Resolve a target page or archive URL to its ``export.zip`` URL."""
    cleaned = url.strip()
    if not cleaned:
        raise UserHandledError("Import URL must not be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserHandledError(f"Import URL must be an http(s) URL: {url}")
    if parsed.path.lower().endswith(".zip"):
        return cleaned
    return cleaned.rstrip("/") + "/export.zip"


def _export_json_url(url: str) -> str:
    """Resolve a target page URL to its ``export.json`` manifest URL."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UserHandledError(f"Import URL must be an http(s) URL: {url}")
    return cleaned.rstrip("/") + "/export.json"


def _sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of ``path``."""
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_export_zip(url: str, dest_zip: Path, *, timeout: float = 60.0) -> Path:
    """Download ``<url>/export.zip``, ``<url>/export.json`` target, or direct ``.zip`` URL."""
    zip_url = _export_zip_url(url)
    expected_sha256: str | None = None
    response: requests.Response | None = None
    try:
        candidate = requests.get(
            zip_url,
            headers={"User-Agent": "starbash"},
            timeout=timeout,
            stream=True,
        )
        if getattr(candidate, "status_code", 200) == 404 and not urlparse(
            url.strip()
        ).path.lower().endswith(".zip"):
            candidate.close()
            manifest_url = _export_json_url(url)
            manifest_resp = requests.get(
                manifest_url,
                headers={"User-Agent": "starbash"},
                timeout=timeout,
            )
            manifest_resp.raise_for_status()
            manifest = manifest_resp.json()
            resolved_url = (
                str(manifest.get("url") or "").strip() if isinstance(manifest, dict) else ""
            )
            parsed_resolved = urlparse(resolved_url)
            if parsed_resolved.scheme not in ("http", "https") or not parsed_resolved.netloc:
                raise UserHandledError(
                    f"Export manifest at {manifest_url} is missing a valid download URL."
                )
            raw_sha = manifest.get("sha256")
            if isinstance(raw_sha, str) and raw_sha.strip():
                expected_sha256 = raw_sha.strip().lower()
            zip_url = resolved_url
            response = requests.get(
                zip_url,
                headers={"User-Agent": "starbash"},
                timeout=timeout,
                stream=True,
            )
        else:
            response = candidate
        response.raise_for_status()
    except UserHandledError:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise UserHandledError(f"Could not download export archive from {zip_url}: {exc}") from exc

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with dest_zip.open("wb") as handle:
        for chunk in response.iter_content(chunk_size=65536):
            if chunk:
                handle.write(chunk)
    if expected_sha256 is not None:
        actual_sha256 = _sha256_file(dest_zip)
        if actual_sha256 != expected_sha256:
            dest_zip.unlink(missing_ok=True)
            raise UserHandledError(
                f"Downloaded export archive from {zip_url} failed SHA-256 verification "
                f"(expected {expected_sha256}, got {actual_sha256})."
            )
    return dest_zip


def _safe_zip_member(name: str) -> Path | None:
    """Return a safe relative Path for a zip entry, or None for directories."""
    if name.endswith("/"):
        return None
    rel = Path(name)
    if rel.is_absolute() or ".." in rel.parts or any(":" in part for part in rel.parts):
        raise UserHandledError(f"Unsafe path in export archive: {name!r}")
    return rel


def extract_export_zip(zip_path: Path, processed_root: Path) -> tuple[Path, str, list[Path]]:
    """Validate and extract a fat ``export.zip`` into ``processed_root/<target>/``.

    Returns ``(target_dir, target_name, fits_files)``.
    Raises ``UserHandledError`` when the zip is invalid or not a fat export
    (contains no FITS files for reprocessing).
    """
    import tomlkit

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members: list[tuple[zipfile.ZipInfo, Path]] = []
            for info in zf.infolist():
                rel = _safe_zip_member(info.filename)
                if rel is not None:
                    members.append((info, rel))

            rel_strings = {rel.as_posix() for _, rel in members}
            if ".starbash/main.toml" not in rel_strings:
                raise UserHandledError(
                    f"Export archive {zip_path.name} is missing .starbash/main.toml."
                )

            fits_members = [
                rel
                for _, rel in members
                if len(rel.parts) == 1 and rel.suffix.lower() in {".fit", ".fits"}
            ]
            if not fits_members:
                raise UserHandledError(
                    "This export archive does not contain FITS files (it was exported with "
                    "fat = false) and cannot be imported for reprocessing."
                )

            # Determine target name from about.toml / main.toml inside the archive.
            base_name: str | None = None
            if ".starbash/about.toml" in rel_strings:
                try:
                    about_doc = tomlkit.parse(zf.read(".starbash/about.toml").decode("utf-8"))
                    target_tbl = about_doc.get("target") or about_doc.get("about", {}).get(
                        "target", {}
                    )
                    if isinstance(target_tbl, dict):
                        raw_id = str(target_tbl.get("id") or "").strip()
                        if raw_id and raw_id not in ("N/A", "$target"):
                            base_name = raw_id
                except Exception:
                    pass
            if not base_name:
                try:
                    main_doc = tomlkit.parse(zf.read(".starbash/main.toml").decode("utf-8"))
                    imported_tbl = main_doc.get("imported")
                    if isinstance(imported_tbl, dict) and imported_tbl.get("target"):
                        base_name = str(imported_tbl["target"])
                except Exception:
                    pass

            target_name = disambiguate_target_name(processed_root, base_name or zip_path.stem)
            target_dir = processed_root / target_name
            with tempfile.TemporaryDirectory(dir=processed_root) as tmp_stage:
                stage_path = Path(tmp_stage)
                for info, rel in members:
                    out = stage_path / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, out.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                shutil.move(str(stage_path), str(target_dir))
    except zipfile.BadZipFile as exc:
        raise UserHandledError(f"Downloaded file is not a valid zip archive: {exc}") from exc

    extracted_fits = sorted(target_dir / rel for rel in fits_members)
    return target_dir, target_name, extracted_fits
