"""Cooperative cancellation, shared by the core and every front end.

Deliberately dependency-free (like :mod:`starbash.run_state`): the **core** has to be able
to stop a run when a front end asks it to, yet it must never import Qt (the CLI has to keep
working without PySide6 -- see ``tests/unit/test_cli_headless.py``).  The GUI's worker pool
uses the very same :class:`CancelToken`; ``starbash.ui.qt.workers`` re-exports it, so every
GUI module and test keeps importing it from the place it always did.
"""

from __future__ import annotations

__all__ = ["CancelToken", "JobCancelled", "job_cancelled_cause"]


class JobCancelled(Exception):
    """Raised inside a run when its :class:`CancelToken` was triggered.

    A front end presents it as *"Cancelled."* -- a user's decision, never a failure (the
    GUI's ``Worker.run`` already reports it that way, and the core must not file it as a
    crash).
    """


class CancelToken:
    """A tiny cooperative cancellation flag shared with a running job."""

    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        """Request cancellation."""
        self._cancelled = True

    def is_cancelled(self) -> bool:
        """Return ``True`` once :meth:`cancel` has been called."""
        return self._cancelled

    def raise_if_cancelled(self) -> None:
        """Raise :class:`JobCancelled` if cancellation was requested."""
        if self._cancelled:
            raise JobCancelled()


def job_cancelled_cause(exc: BaseException | None) -> JobCancelled | None:
    """Return the :class:`JobCancelled` hidden in ``exc``'s cause chain, if any.

    doit does not let a reporter's exception out as itself: ``DoitMain`` reports the failure
    as exit code 3 and keeps the original on the loader, sometimes wrapped in another error.
    Walking ``__cause__``/``__context__`` finds it anyway -- the same technique
    :func:`starbash.exception.disk_error_cause` uses for a full disk (issue #28).
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, JobCancelled):
            return exc
        cause: BaseException | None = exc.__cause__ or exc.__context__
        exc = cause
    return None
