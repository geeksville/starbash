"""User preferences that are not tied to one feature area.

The canonical defaults live here rather than at the read sites (mirroring
:mod:`starbash.analytics`), so every front end - the core, the CLI and the GUI
settings page - treats an unset preference identically.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "DEFAULT_AUTO_REINDEX",
    "DEFAULT_CONFIRM_ABOVE_SESSIONS",
    "auto_reindex_enabled",
    "confirm_above_sessions",
]

#: Re-index the user's image folders at the start of every processing run, so
#: frames added since the last run are picked up.  Mirrors the commented default
#: in ``templates/userconfig.toml``.
DEFAULT_AUTO_REINDEX = True

#: Ask before starting a run that would process more than this many sessions.
#:
#: A small run is quick, so interrupting it to ask is pure friction; a big one can
#: run for hours and is worth a "are you sure?".  ``0`` (or less) means never ask.
#: Mirrors the commented default in ``templates/userconfig.toml``.
DEFAULT_CONFIRM_ABOVE_SESSIONS = 50


def auto_reindex_enabled(repo: Any) -> bool:
    """Return whether a processing run should re-index the repos before it starts.

    Args:
        repo: the user preferences repo (or any object with a ``get(key, default)``).
    """
    return bool(repo.get("reindex.auto", DEFAULT_AUTO_REINDEX))


def confirm_above_sessions(repo: Any) -> int:
    """Return the session count above which a run is confirmed before it starts.

    Args:
        repo: the user preferences repo (or any object with a ``get(key, default)``).

    Returns:
        The threshold, or ``0``/less when the user never wants to be asked.  A
        value that cannot be read as a number falls back to the default.
    """
    raw = repo.get("process.confirm_above_sessions", DEFAULT_CONFIRM_ABOVE_SESSIONS)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_CONFIRM_ABOVE_SESSIONS
