from typing import Any, NoReturn


class NonSoftwareError(Exception):
    """An error outside the control of the software, exit the app with an error code, but no need to
    report it as a software bug.

    Used for OS errors etc after we've determined we can't do anything more useful."""

    def __rich__(self) -> Any:
        return self.__str__()  # At least this is something readable...


class UserHandledError(NonSoftwareError):
    """An exception that terminates processing of the current file, but we want to help the user fix the problem."""

    def ask_user_handled(self) -> bool:
        """Prompt the user with a friendly message about the error.
        Returns:
            True if the error was handled, False otherwise.
        """
        from starbash import console  # Lazy import to avoid circular dependency

        console.print(f"Error: {self}")
        return False


class FilesystemUnavailableError(UserHandledError):
    """Raised when a filesystem disappears while processing is in progress."""

    def __init__(self, operation: str, cause: OSError) -> None:
        super().__init__(
            f"The filesystem became unavailable while {operation}. "
            "Check that the drive is connected (and it is not out of space), then retry."
        )
        self.cause = cause


class DiskFullError(NonSoftwareError):
    """Raised when the disk (or the volume holding our work) cannot accept more writes.

    A full disk is *not* a software bug, so it must never be reported as a crash:
    the user is told what to do instead.  Sentry STARBASH-4K is the case that
    motivated it -- a full disk made doit's SQLite dependency DB fail with
    ``disk I/O error``, and the opaque ``RuntimeError: doit processing failed with
    exit code 3`` was filed as a crash report.
    """


#: Message fragments that mark an exception as "the disk/filesystem failed us".
#:
#: SQLite reports a full disk or an unavailable volume as ``disk I/O error`` -- a
#: *string*, not an ``OSError`` -- and ``dbm.sqlite3`` (doit's dependency-DB
#: backend) re-raises it as a plain ``dbm.error``, so the text is all we have to
#: recognise it by.  Kept lowercase: matching is done case-insensitively.
_DISK_ERROR_MARKERS = (
    "disk i/o error",
    "database or disk is full",
    "no space left on device",
    "read-only file system",
    "input/output error",
    "unable to open database file",
)


def disk_error_cause(exc: BaseException | None) -> str | None:
    """Describe the disk/filesystem failure behind ``exc``, or ``None`` if there is none.

    The failure that matters is usually *wrapped*: doit's SQLite dependency DB
    raises a bare ``dbm.error('disk I/O error')`` whose context is
    ``sqlite3.OperationalError('disk I/O error')``, and a caller only ever sees the
    ``RuntimeError`` doit was turned into.  Walking ``__cause__``/``__context__``
    finds it, so the run can be stopped with a message about disk space rather than
    an opaque crash.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        text = str(exc)
        if isinstance(exc, OSError) or any(
            marker in text.lower() for marker in _DISK_ERROR_MARKERS
        ):
            return text or type(exc).__name__
        exc = exc.__cause__ or exc.__context__
    return None


def raise_missing_repo(kind: str) -> NoReturn:
    """Raise a UserHandledError indicating that a repository of the given kind is missing."""
    raise UserHandledError(
        f"No {kind} repo configured.  Run 'sb user setup' (recommended) or 'sb repo add --{kind} <path>' to add one."
    )


class NonFatalException(ValueError):
    """An exception that means we have to skip the current stage/task, but don't tell the user"""


class NotEnoughFilesError(NonFatalException):
    """Exception raised when not enough input files are provided for a processing stage."""

    def __init__(self, message: str, files: list[str] = []):
        super().__init__(message)
        self.files = files


class NoSuitableMastersException(NonFatalException):
    """Exception raised when no suitable master calibration files are found."""

    def __init__(self, kind: str):
        super().__init__(f"No suitable master calibration files found for kind: {kind}")
        self.kind = kind


__all__ = [
    "UserHandledError",
    "FilesystemUnavailableError",
    "DiskFullError",
    "disk_error_cause",
    "NonFatalException",
    "NotEnoughFilesError",
    "NoSuitableMastersException",
    "raise_missing_repo",
]
