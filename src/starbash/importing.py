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
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starbash.aliases import pre_normalize
from starbash.exception import UserHandledError
from starbash.fits import read_fits_header

__all__ = [
    "CHANNELS",
    "ImportedChannel",
    "canonicalize",
    "channel_from_header",
    "channel_from_name",
    "default_metadata",
    "detect_channels",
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


def synthetic_sessions(channels: list[ImportedChannel]) -> list[dict[str, Any]]:
    """One reporting-only session per channel, shaped like a ``search_session`` row.

    These feed ``about.toml`` / ``sessions.toml`` only; the pipeline itself runs
    with no sessions (doc/plans/import.md §4 D5).  Sessions without a usable
    ``DATE-OBS`` are omitted (reporting needs a sortable start).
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
        metadata["FILTER"] = ch.filter_meta
        metadata["IMAGETYP"] = "light"
        sessions.append(
            {
                "start": date_obs,
                "end": date_obs,
                "filter": ch.filter_meta,
                "imagetyp": "light",
                "object": header.get("OBJECT"),
                "telescop": header.get("TELESCOP") or "",
                "num_images": 1,
                "exptime_total": exptime,
                "exptime": exptime,
                "metadata": metadata,
            }
        )
    return sessions
