"""Helpers for reading FITS metadata."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
from astropy.io import fits

__all__ = [
    "SITE_COORD_KEYS",
    "canonical_fits_path",
    "is_processed_frame",
    "read_dimensions",
    "read_fits_header",
    "resolve_declared_outputs",
    "resolve_fits_variant",
    "round_site_coordinates",
    "sanitize_site_coordinates",
    "signal_scale",
    "sky_floor",
    "starmask_compression",
]

#: Siril appends its *saved* extension (``.fit`` or ``.fits``, per the user's
#: ``config.1.4.ini``) to an extension-less ``-out`` path. A recipe that names
#: ``master_bias_gain100.fit`` therefore gets ``...gain100.fits`` on a machine
#: whose preference is ``.fits`` -- and recording the declared path would point
#: doit and the DB at a file that was never created. We deliberately do *not*
#: pin this with ``setext``: it calls ``writeinitfile()``, persisting the
#: preference into Siril's shared user config, so parallel runs race on that
#: file (Windows CI: ``save`` failing with "already exists?"). Instead every
#: lookup treats the two spellings as the same file.
FITS_VARIANT_SUFFIXES = (".fit", ".fits")

#: FITS keywords carrying the observer's site coordinates. These are PII -- a
#: precise pair points at a person's home -- so Starbash rounds them (see
#: :func:`sanitize_site_coordinates`) on every FITS file it writes, which keeps
#: shared/exported stacks (``stacked_*.fits`` in a ``fat`` export, final
#: products) from leaking the observing location.
SITE_COORD_KEYS = ("SITELAT", "SITELONG")


def resolve_fits_variant(path: str | Path) -> Path:
    """Return the on-disk spelling of a FITS path, trying ``.fit``/``.fits``.

    Returns ``path`` itself when it exists (or has no FITS suffix); otherwise
    returns the existing sibling with the other spelling, or ``path`` unchanged
    when neither exists.
    """
    candidate = Path(path)
    if candidate.exists() or candidate.suffix.lower() not in FITS_VARIANT_SUFFIXES:
        return candidate
    sibling = candidate.with_suffix(".fits" if candidate.suffix.lower() == ".fit" else ".fit")
    return sibling if sibling.exists() else candidate


def canonical_fits_path(path: str | Path) -> str:
    """Canonical key for comparing FITS paths: collapses ``.fit``/``.fits``.

    Dict lookups keyed on ``abspath`` (producers, image_rows, doit
    file_dep/target matching) must agree whether Siril wrote ``.fit`` or
    ``.fits``. Non-FITS paths pass through unchanged.
    """
    text = str(path)
    lower = text.lower()
    for suffix in FITS_VARIANT_SUFFIXES:
        if lower.endswith(suffix):
            return text[: -len(suffix)] + ".fit"
    return text


def resolve_declared_outputs(paths: list[str]) -> list[str]:
    """Map declared output paths onto whichever FITS spelling exists on disk.

    Siril appends its *saved* extension (``.fit`` or ``.fits``, per its
    config) to extension-less ``-out`` paths, so a repo/recipe that declares
    ``...master_flat_None_gain100.fit`` may find Siril wrote
    ``...master_flat_None_gain100.fits``. Doit checks its ``targets`` by exact
    path, so a spelling mismatch makes every run look out-of-date -- and, for
    a master flat, the flat (then light calibration, then stacking) is
    regenerated with each run. Resolving each declared target to the spelling
    that actually exists lets doit treat either suffix as the output being
    present; when neither exists (a genuine first generation) the declared
    path is kept so the task still runs.

    Args:
        paths: Declared (already context-expanded) output paths.

    Returns:
        The declared paths, each replaced by its on-disk variant when the
        other spelling of the file exists.  Non-FITS paths pass through.
    """
    return [str(resolve_fits_variant(p)) for p in paths]


def _json_safe(value: Any) -> Any:
    """Convert an astropy header value into a plain JSON-serializable Python value.

    Commentary cards (COMMENT/HISTORY/blank keyword) come back as
    ``_HeaderCommentaryCards`` (a list-like of strings) and other cards can be
    ``bool``, numpy scalars etc. None of those serialize via ``json.dumps``.
    """
    # Commentary cards: list-like container of strings; join into one string
    if isinstance(value, fits.header._HeaderCommentaryCards):
        return "\n".join(value)
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, bool):  # must precede int check (bool is an int subclass)
        return value
    if isinstance(value, (int, float, str)) or value is None:
        return value
    # numpy scalars and anything else: fall back to str()
    return str(value)


def read_fits_header(file_path: str | Path) -> dict[str, Any]:
    """Read and return the primary FITS header from ``file_path``.

    All values are converted to plain JSON-serializable Python types.
    """
    with fits.open(str(file_path), memmap=False) as hdul:
        hdu0: Any = hdul[0]
        return {key: _json_safe(value) for key, value in hdu0.header.items()}


def round_site_coordinates(header: fits.Header, *, decimals: int = 0) -> bool:
    """Round the observer site-coordinate keywords in ``header`` in place.

    ``SITELAT`` / ``SITELONG`` (see :data:`SITE_COORD_KEYS`) identify where the
    observer was, so they are treated as PII and reduced to ``decimals`` places
    (the default ``0`` = nearest whole degree, roughly a 100 km grid). Each
    card's comment is preserved. Values that are missing, non-numeric, or
    already rounded are left alone.

    Returns:
        ``True`` when at least one coordinate value was changed.
    """
    changed = False
    for key in SITE_COORD_KEYS:
        if key not in header:
            continue
        raw: Any = header[key]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        rounded = round(value, decimals)
        if rounded != value:
            header[key] = (rounded, header.comments[key])
            changed = True
    return changed


def sanitize_site_coordinates(file_path: str | Path, *, decimals: int = 0) -> bool:
    """Round the observer site coordinates in a FITS file's primary header.

    See :func:`round_site_coordinates`. The file is opened in update mode so only
    the header block is rewritten (never the pixel data); it is flushed only when
    a value actually changed.

    Returns:
        ``True`` when the file was rewritten.

    Raises:
        OSError: If the file cannot be opened for update.
    """
    with fits.open(str(file_path), mode="update", memmap=False) as hdul:
        header: Any = hdul[0].header  # type: ignore[union-attr]
        changed = round_site_coordinates(header, decimals=decimals)
        if changed:
            hdul.flush()
        return changed


def is_processed_frame(metadata: Mapping[str, Any]) -> bool:
    """True when a frame looks like a processed product, not a raw sub-frame.

    Processing tools add ``HISTORY`` cards (Siril writes one on every file it
    saves) and stacking adds ``STACKCNT``; a cube (``NAXIS`` > 2) is how some
    tooling records time as a third axis.  Such a file must never be consumed as a
    light frame, so the pipeline skips it (:meth:`Starbash.get_session_images`) and
    the disk estimate must not size a session of raw sub-frames from one
    (issue #37) - hence one shared predicate.
    """
    if metadata.get("HISTORY") or metadata.get("STACKCNT"):
        return True
    try:
        planes = int(metadata.get("NAXIS", 0))
    except (TypeError, ValueError):
        return False
    return planes > 2


def read_dimensions(file_path: str | Path) -> tuple[int, int]:
    """Return the primary FITS image dimensions as ``(width, height)``.

    Raises:
        ValueError: If the primary header has missing or invalid dimensions.
    """
    header = read_fits_header(file_path)
    try:
        width = int(header["NAXIS1"])
        height = int(header["NAXIS2"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"FITS image '{file_path}' is missing valid NAXIS1/NAXIS2 dimensions"
        ) from exc

    if width <= 0 or height <= 0:
        raise ValueError(f"FITS image '{file_path}' has invalid dimensions: {width}x{height}")

    return width, height


def _load_float_fits_data(file_path: str | Path) -> np.ndarray:
    """Load and validate a finite floating-point primary FITS image."""
    with fits.open(str(file_path), memmap=True) as hdul:
        primary: Any = hdul[0]
        data = primary.data
        if data is None or data.dtype.kind != "f":
            raise ValueError(f"Palette channel must be a floating-point FITS image: {file_path}")
        if not np.isfinite(data).all():
            raise ValueError(f"Palette channel contains non-finite pixels: {file_path}")
        return np.asarray(data)


def _estimate_sky_floor(data: np.ndarray, grid: int = 16, q: float = 5.0) -> float:
    """Estimate the dark sky/dust floor of a 2D channel without clipping extended nebula.

    Computes the median of each tile in an interior ``grid x grid`` grid and returns
    the ``q``-th percentile of those tile medians, capped at the global median.

    Why tile medians instead of the global median:
    - On wide-field targets (mostly empty sky), most tiles are sky so the tile
      percentile agrees with the global median.
    - On zoomed-in, nebula-filled targets (e.g. close-ups where Ha covers >50% of
      the frame), the global median lands inside the nebula and subtracting it
      clips half the frame to pure black; the darkest interior tiles still find
      the dark dust/sky floor and preserve faint outer nebulosity.
    - Taking tile medians (and ignoring the outermost 1-tile border when ``grid >= 4``)
      makes the estimate immune to isolated dead pixels or thin dark stack-overlap
      borders.
    """
    global_median = float(np.median(data))
    if data.ndim != 2:
        return global_median
    height, width = data.shape
    g = min(grid, height, width)
    if g < 2:
        return global_median
    tile_h = height // g
    tile_w = width // g
    trimmed = data[: tile_h * g, : tile_w * g]
    blocks = trimmed.reshape(g, tile_h, g, tile_w).transpose(0, 2, 1, 3)
    tile_medians = np.median(blocks, axis=(2, 3))
    interior = tile_medians[1:-1, 1:-1].ravel() if g >= 4 else tile_medians.ravel()
    return min(float(np.percentile(interior, q)), global_median)


def sky_floor(file_path: str | Path, q: float = 5.0) -> float:
    """Return the dark sky-floor estimate for a floating-point FITS palette channel.

    Uses the ``q``-th percentile of interior tile medians (capped at the global
    median) so wide-field sky targets stay anchored at their sky pedestal while
    nebula-filled close-ups do not clip faint nebulosity below the frame median.

    Raises:
        ValueError: If the image is not a finite float FITS.
    """
    data = _load_float_fits_data(file_path)
    return _estimate_sky_floor(data, q=q)


def signal_scale(file_path: str | Path, q: float = 99) -> float:
    """Return ``1 / (Pq - sky_floor)`` for a palette channel, its bright reference.

    The SHO/HOO palettes rescale each channel by this inverse span so that a
    duo-stack OIII/Sii channel's nebulosity is not crushed by a star-pinned
    global max: ``(x - sky_floor) * scale`` maps the channel's own Pq onto 1
    while leaving the sky (at/below ``sky_floor``) at zero.  ``q`` is the
    percentile of the reference (default 99), which lands above the nebula but
    below the few saturated star cores (see doc/plans/duo-palette-orange.md).

    Raises:
        ValueError: If the image is not a finite float FITS, or has no signal
            above its sky floor (everything within [sky_floor, sky_floor]).
    """
    data = _load_float_fits_data(file_path)
    floor = _estimate_sky_floor(data)
    reference = float(np.percentile(data, q))
    span = reference - floor
    if span <= 0:
        raise ValueError(f"Palette channel has no above-sky signal: {file_path}")
    return 1.0 / span


def starmask_compression(file_path: str | Path, target: float = 0.0025, q: float = 99.9) -> float:
    """Return a highlight-preserving rational compression factor ``k >= 1`` for a starmask.

    ``palette_sho`` scales each channel by ``signal_scale * signal_reference`` (often
    100x-500x) before StarNet extracts the star mask, so an SHO starmask arrives at
    ``merge_stars`` with star halos 100x+ brighter than an HOO or broadband starmask
    (``p99.9 ~ 0.60`` vs ``~0.002``). Stretching that directly with ``asinh 1000``
    bloats the stars into bright discs.

    Applying ``x / (x + k * (1 - x))`` in Siril PixelMath before ``asinh``:
    - keeps sky at 0 and saturated star cores at 1 (crisp pinpoint peaks),
    - maps the starmask's ``q``-th luminance percentile down to ``target`` whenever
      it exceeds ``target``, putting SHO, HOO, and broadband starmasks on one
      consistent linear scale, and
    - returns ``1.0`` (exact identity) when ``Pq <= target``.

    Raises:
        ValueError: If the image is not a finite float FITS.
    """
    data = _load_float_fits_data(file_path)
    luma = np.clip(data.mean(axis=0) if data.ndim == 3 else data, 0.0, 1.0)
    percentile = float(np.percentile(luma, q))
    if percentile <= target:
        return 1.0
    # Clamp below 1 so saturated frames stay finite while still strongly compressing halos.
    clamped = min(percentile, 0.999)
    return (clamped * (1.0 - target)) / (target * (1.0 - clamped))
