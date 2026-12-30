"""Answer "what would a run do?" without running anything.

The GUI needs to tell the user what the current selection resolves to (issue #27):
a one-line summary beside *Run auto pipeline*, the disk a run is likely to need, and
- on the Targets screen - the stages an unprocessed target would run.  Those are the
same question at different resolutions, so they share this module.

Everything here is **display-free**: the functions return data and the front ends
render it.  (The same rule the event bus follows - see
``doc/plans/cli-live-display.md``.)
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starbash.aliases import normalize_target_name
from starbash.database import Database, ImageRow, SessionRow, get_column_name
from starbash.fits import is_processed_frame
from starbash.paths import get_user_cache_dir

if TYPE_CHECKING:
    from starbash.app import Starbash

__all__ = [
    "DiskEstimate",
    "SelectionSummary",
    "TargetPlan",
    "TargetSummary",
    "check_disk_space",
    "disk_warning",
    "estimate_run_bytes",
    "summarise_selection",
]

#: How many targets the one-line summary names before it says "and N more".
_MAX_NAMED_TARGETS = 3

#: Rough multiplier from "bytes of light frames" to "bytes the run will write".
#:
#: A run keeps calibrated/registered copies of every light frame in the cache
#: (about 1x the input) plus masters and intermediate stacks, and holds them until
#: the cache bound prunes them.  This is deliberately generous and **rough**: the
#: point is to catch a run that cannot possibly fit, not to predict the final size
#: (issue #27).  Override with the ``disk.space_multiplier`` preference if it is
#: wrong for your workflows.
_RUN_SPACE_MULTIPLIER = 3.0

#: Share of a run's bytes that lands on an *output* repo (``processed`` /
#: ``master``).
#:
#: The working set (:data:`_RUN_SPACE_MULTIPLIER`) lives in the cache; the output
#: repos only receive the final products — a stack per channel plus the downstream
#: stages — which is a small fraction of it.  Comparing the *whole* estimate with an
#: output drive is what made the warning name the wrong drive when the cache was on
#: another volume (issue #37).
_OUTPUT_SPACE_SHARE = 0.1

#: FITS header keys used to size a frame without touching the file.
_NAXIS1, _NAXIS2, _NAXIS3, _BITPIX = "NAXIS1", "NAXIS2", "NAXIS3", "BITPIX"


def _plural(count: int, noun: str) -> str:
    """``1 session`` / ``3 sessions``."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _as_int(value: Any) -> int:
    """Best-effort integer coercion for values coming back out of SQLite."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


@dataclass
class TargetSummary:
    """How much work one target represents in the current selection."""

    name: str
    sessions: int = 0
    frames: int = 0


@dataclass
class SelectionSummary:
    """What a run would process, grouped by target (in first-seen order)."""

    targets: list[TargetSummary] = field(default_factory=list)

    @property
    def sessions(self) -> int:
        """Total light sessions across every target."""
        return sum(target.sessions for target in self.targets)

    @property
    def frames(self) -> int:
        """Total indexed light frames across every target."""
        return sum(target.frames for target in self.targets)

    @property
    def is_empty(self) -> bool:
        """True when the selection resolves to nothing to process."""
        return not self.targets

    def describe(self) -> str:
        """A one-line, user-facing summary of the run (issue #27)."""
        if self.is_empty:
            return "Nothing to process - no light sessions match the current selection."

        named = [
            f"{target.name} ({_plural(target.sessions, 'session')}, "
            f"{_plural(target.frames, 'frame')})"
            for target in self.targets[:_MAX_NAMED_TARGETS]
        ]
        extra = len(self.targets) - len(named)
        tail = f", and {_plural(extra, 'more target')}" if extra else ""
        return "Will process: " + ", ".join(named) + tail


def summarise_selection(sb: Starbash) -> SelectionSummary:
    """Summarise what a run would process for the current selection.

    Mirrors :meth:`starbash.processing.Processing.run_all_stages`: only *light*
    sessions count, a session with no ``OBJECT`` is skipped, and target names are
    normalised so two spellings of one target are one row.

    The counts come from the current *index* - a run re-indexes first, so it may
    find a little more (issue #27).
    """
    sessions = sb.filter_by_imagetyp(sb.search_session(), "light")
    object_key = get_column_name(Database.OBJECT_KEY)
    frames_key = get_column_name(Database.NUM_IMAGES_KEY)

    order: dict[str, TargetSummary] = {}
    for session in sessions:
        target = session.get(object_key)
        if not target:
            continue
        name = normalize_target_name(str(target))
        summary = order.setdefault(name, TargetSummary(name=name))
        summary.sessions += 1
        summary.frames += _as_int(session.get(frames_key))
    return SelectionSummary(targets=list(order.values()))


# ---------------------------------------------------------------------------
# Disk space (issue #27)
# ---------------------------------------------------------------------------


def _human_bytes(count: int) -> str:
    """A compact size for a message (``2.4 GB``)."""
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover - the loop always returns


def _frame_bytes(metadata: Mapping[str, Any]) -> int:
    """Bytes one frame occupies, from its stored FITS headers.

    Returns ``0`` when the headers needed to size it are missing (e.g. a
    ``config.fits-whitelist`` dropped them) - callers fall back to the average of
    the frames they could size, rather than pretending the frame is free.
    """
    try:
        width = int(metadata[_NAXIS1])
        height = int(metadata[_NAXIS2])
        bitpix = int(metadata[_BITPIX])
    except (KeyError, TypeError, ValueError):
        return 0
    planes = _as_int(metadata.get(_NAXIS3, 1)) or 1
    return width * height * (abs(bitpix) // 8) * planes


def _is_session_frame(session: SessionRow, image: ImageRow) -> bool:
    """True when ``image`` could be one of ``session``'s own frames.

    :meth:`Starbash.get_session_images` matches one filter/telescope/night rather
    than one target (a frame may carry no ``OBJECT`` at all), so it can also return
    a same-night session of another target.  A frame with a *different* target never
    joined this session (``Database.get_session`` compares ``object``), so it is not
    this session's work (issue #37).
    """
    target = image.get(Database.OBJECT_KEY)
    if not target:
        return True
    wanted = session.get(get_column_name(Database.OBJECT_KEY))
    if not wanted:
        return False
    return normalize_target_name(str(target)) == normalize_target_name(str(wanted))


def _raw_frames_bytes(sb: Starbash, session: SessionRow) -> tuple[int, int]:
    """``(bytes, frame count)`` of the raw sub-frames of ``session``.

    Uses the same frame selection a run uses (:meth:`Starbash.get_session_images`,
    which drops processed/stacked files), so a finished product that happens to sit
    in the same folder cannot inflate the estimate (issue #37).  Frames whose
    headers are missing are left out of the count, so the caller's average covers
    them.  Returns ``(0, 0)`` when the frames cannot be read at all - an estimate
    must never break its caller.
    """
    try:
        images = sb.get_session_images(session)
    except Exception as exc:  # noqa: BLE001 - a warning must never break a run
        logging.debug("Could not size session %s from its frames: %s", session.get("id"), exc)
        return 0, 0
    total = 0
    counted = 0
    for image in images:
        if not _is_session_frame(session, image):
            continue
        per_frame = _frame_bytes(image)
        if per_frame > 0:
            total += per_frame
            counted += 1
    return total, counted


def estimate_run_bytes(sb: Starbash, sessions: list[SessionRow] | None = None) -> int:
    """Rough number of bytes a run of the current selection will write.

    Sizes the light frames a run will actually stack - from the stored headers, so
    no file is touched - and multiplies by :data:`_RUN_SPACE_MULTIPLIER`.  A session
    is normally sized from its representative frame, but that frame is not always a
    raw sub-frame: a processed product sitting in the same folder (or one whose
    headers are unknown) is not what the run will stack, so such a session is sized
    from its own raw frames instead (issue #37).  Frames whose size cannot be read
    are charged the average of those that could, so the estimate errs high rather
    than pretending they are free.

    Returns ``0`` when there is nothing to process or no frame could be sized.
    """
    if sessions is None:
        sessions = sb.search_session()
    lights = sb.filter_by_imagetyp(sessions, "light")
    object_key = get_column_name(Database.OBJECT_KEY)
    frames_key = get_column_name(Database.NUM_IMAGES_KEY)

    known_bytes = 0
    known_frames = 0
    unknown_frames = 0
    for session in lights:
        if not session.get(object_key):
            continue
        frames = _as_int(session.get(frames_key))
        if frames <= 0:
            continue
        metadata = session.get("metadata")
        per_frame = 0
        if isinstance(metadata, Mapping) and not is_processed_frame(metadata):
            per_frame = _frame_bytes(metadata)
        if per_frame > 0:
            known_bytes += per_frame * frames
            known_frames += frames
            continue
        # A processed representative (or one whose headers are gone) cannot size the
        # session's raw sub-frames - size the frames the run will actually stack.
        raw_bytes, raw_frames = _raw_frames_bytes(sb, session)
        if raw_frames > 0:
            known_bytes += raw_bytes
            known_frames += raw_frames
        else:
            unknown_frames += frames

    if known_frames == 0:
        return 0
    average = known_bytes / known_frames
    total = known_bytes + unknown_frames * average
    return int(total * _RUN_SPACE_MULTIPLIER)


@dataclass
class DiskEstimate:
    """A before-the-run disk check (issue #27)."""

    needed_bytes: int
    free_bytes: int
    #: The directory on the volume this estimate is about: the one that is short of
    #: space, or (when nothing is short) the one with the least free space.
    path: Path

    @property
    def short(self) -> bool:
        """True when the run looks like it will not fit on :attr:`path`'s volume."""
        return self.needed_bytes > self.free_bytes

    def describe(self) -> str:
        """A one-line message for a user (warning or reassurance).

        Names :attr:`path` as the volume the numbers are about, because a run can
        span several and they are not always on the same drive (issue #37).
        """
        needed = _human_bytes(self.needed_bytes)
        free = _human_bytes(self.free_bytes)
        if self.short:
            return (
                f"Low disk space: this run may need about {needed} on {self.path}, "
                f"but only {free} is free there."
            )
        return f"Estimated disk use: about {needed} on {self.path} ({free} free)."


def _disk_roots(sb: Starbash) -> list[tuple[Path, float]]:
    """The ``(directory, share of the estimate that lands there)`` a run grows.

    The work cache takes the whole working set; the output repos (``processed``,
    ``master``) take only the final products (issue #37).
    """
    roots: list[tuple[Path, float]] = [(get_user_cache_dir(), 1.0)]
    for kind in ("processed", "master"):
        repo = sb.repo_manager.get_repo_by_kind(kind)
        path = repo.get_path() if repo is not None else None
        if path is not None:
            roots.append((path, _OUTPUT_SPACE_SHARE))
    return roots


def _worse_off(candidate: DiskEstimate, current: DiskEstimate) -> bool:
    """True when ``candidate`` is the volume a user should be told about.

    A volume that is short beats one that is not; between two short volumes the
    bigger shortfall wins, and between two comfortable ones the least free space.
    """
    if candidate.short != current.short:
        return candidate.short
    if candidate.short:
        return (
            candidate.needed_bytes - candidate.free_bytes
            > current.needed_bytes - current.free_bytes
        )
    return candidate.free_bytes < current.free_bytes


def check_disk_space(sb: Starbash, needed_bytes: int) -> DiskEstimate | None:
    """Compare the bytes each volume a run writes against that volume's free space.

    A run's working set lands in the cache while the output repos receive only the
    final products, so each volume is checked against *its own* share of the
    estimate.  Comparing the whole estimate with whichever volume had the least free
    space is what named the wrong drive when the cache was on another one
    (issue #37).

    Returns the volume that is worst off - the biggest shortfall when any is short,
    else the least free space - or ``None`` when no directory could be measured
    (callers then say nothing rather than guessing).
    """
    best: DiskEstimate | None = None
    for root, share in _disk_roots(sb):
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        estimate = DiskEstimate(
            needed_bytes=int(needed_bytes * share), free_bytes=usage.free, path=root
        )
        if best is None or _worse_off(estimate, best):
            best = estimate
    return best


def disk_warning(sb: Starbash, sessions: list[SessionRow] | None = None) -> DiskEstimate | None:
    """The disk estimate, but only when it is actually short of space.

    The one call a front end needs before starting a run: ``None`` means "say
    nothing", and a :class:`DiskEstimate` means "warn the user" (never block -
    issue #27).
    """
    needed = estimate_run_bytes(sb, sessions)
    if needed <= 0:
        return None
    estimate = check_disk_space(sb, needed)
    if estimate is None or not estimate.short:
        return None
    return estimate


# ---------------------------------------------------------------------------
# Planning one target (issue #27)
# ---------------------------------------------------------------------------


@dataclass
class TargetPlan:
    """What a run of one target would do, without running it (issue #27)."""

    target: str
    #: The target's output directory; its options live in ``.starbash/`` there.
    path: str
    #: The stage names the recipe selection produced.
    stages: list[str]
    sessions: int
    frames: int
    #: True once a run has actually produced output (see ``ProcessedTarget.has_run``).
    processed: bool
