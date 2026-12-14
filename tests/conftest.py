"""Shared fixtures for all tests (unit and integration)."""

import gc
import logging
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from starbash import doit_types, paths

logger = logging.getLogger(__name__)

# --- Siril config isolation -------------------------------------------------
#
# Every `siril-cli` invocation reads the user's Siril config at startup
# (`checkinitfile()`) and rewrites it at exit (`writeinitfile()`), persisting
# the `-d` working directory it was given.  Under pytest-xdist several workers
# run real-Siril tests (test_sho_palette.py, test_merge_stars.py) at the same
# time, so up to four processes read+rewrite that one shared file
# concurrently.  POSIX tolerates the collision (GLib writes via an atomic
# temp+rename), but Windows' file-locking semantics do not: a worker can hit
# the file mid-rewrite, `checkinitfile()` fails, and Siril exits 1 with
# "Could not load or create settings file" - the Windows-only
# `siril-cli ... failed with exit code 1` CI failure.
#
# Point every Siril this test session spawns at a private config home instead.
# GLib's `g_get_user_config_dir()` honours XDG_CONFIG_HOME on Linux, macOS and
# Windows (falling back to APPDATA/LOCALAPPDATA on older Windows builds), so
# setting all three per test *process* gives each xdist worker its own Siril
# config.  Within a worker the tests are sequential, so no worker ever races
# itself.  As a bonus the real-Siril tests no longer depend on the
# developer's ambient Siril preferences (CI already runs them against a fresh
# default config on the Linux flatpak, so a default config is proven fine).
#
# `REAL_CONFIG_HOME_ENV` remembers the values being replaced.  A test that needs
# the machine's *own* tool configuration - the `sb import --url` integration test,
# which drives the full Siril/StarNet/rc-astro toolchain - puts them back with
# `monkeypatch`; everything else keeps the private Siril config.  (Siril's
# `starnet_exe` setting and the rc-astro licence both live under the config home,
# so hiding it would drop the star-removal stage and break `merge_stars`.)
REAL_CONFIG_HOME_ENV: dict[str, str | None] = {
    name: os.environ.get(name) for name in ("XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA")
}
_SIRIL_CONFIG_HOME = Path(tempfile.mkdtemp(prefix="starbash-tests-siril-config-"))
for _config_home_var in REAL_CONFIG_HOME_ENV:
    os.environ[_config_home_var] = str(_SIRIL_CONFIG_HOME)

#: Tools whose *availability* is decided by something inside the config home:
#: StarNet is a Siril plugin configured through Siril's ``starnet_exe`` setting, and
#: rc-astro keeps its licence (and models) in ``$XDG_CONFIG_HOME/RC-Astro/``.  A test
#: that swaps the config home must re-probe them, because availability is cached per
#: process: a stale "available" answer outlives the environment it was probed in, and
#: a later test then plans a stage against a tool that cannot actually run there.
CONFIG_HOME_TOOLS: tuple[str, ...] = ("starnet", "rc-astro")


def invalidate_config_home_tools() -> None:
    """Re-probe the tools whose configuration lives under the config home.

    Call this both after putting the machine's real config home back *and* after
    restoring the isolated one, so the cached answer always describes the environment
    the next test will actually run in.  Imported lazily: this module is imported
    before pytest configures, and must not pull the app in early.
    """
    from starbash.tool import tools

    for key in CONFIG_HOME_TOOLS:
        tools[key].invalidate_availability()


# Qt tests (marked `gui`) must never need a display.  Set this before any
# QApplication is created so `pytest -m gui` works on headless CI runners.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

#: What to tell the user when Qt's shared libraries cannot be loaded.  On Linux the
#: wheel links against OS packages it does not ship; on macOS/Windows Qt is bundled,
#: so a load failure there means a broken install.
_QT_SYSTEM_LIBRARY_HINTS = {
    "linux": (
        "These are OS packages, not pip packages:\n"
        "    Debian/Ubuntu: sudo apt-get install -y libegl1 libgl1 libxcb-cursor0 "
        "libxkbcommon-x11-0 libdbus-1-3 libfontconfig1\n"
        "    Fedora/RHEL:   sudo dnf install mesa-libEGL libglvnd-glx libxkbcommon-x11 "
        "libxcb dbus-libs fontconfig\n"
        "    Arch:          sudo pacman -S libgl libxcb libxkbcommon dbus fontconfig"
    ),
    "darwin": (
        "Qt ships inside the PySide6 wheel on macOS, so this looks like a broken\n"
        "install:\n"
        "    poetry install --with dev"
    ),
    "win32": (
        "Qt ships inside the PySide6 wheel on Windows, so this looks like a broken\n"
        "install:\n"
        "    poetry install --with dev"
    ),
}


def _qt_import_failure_hint(error: ImportError) -> str:
    """Explain an ``import PySide6.QtGui`` failure in terms the user can act on."""
    message = str(error)
    looks_like_missing_library = ".so" in message or "cannot open shared object" in message

    if not looks_like_missing_library:
        return (
            f"PySide6 is installed but cannot be imported ({message}).\n"
            "Reinstall the development dependencies:\n"
            "    poetry install --with dev"
        )

    platform_hint = _QT_SYSTEM_LIBRARY_HINTS.get(sys.platform, "")
    return (
        f"PySide6 is installed, but Qt cannot load its system libraries ({message}).\n"
        f"{platform_hint}\n"
        "Why this matters even for non-GUI tests: pytest-qt imports QtGui while\n"
        "pytest is still configuring, so a missing library aborts the whole run\n"
        "(INTERNALERROR) before any test is collected."
    )


def _fail_early_if_qt_cannot_load() -> None:
    """Turn Qt's "missing system library" crash into an actionable message.

    This conftest is imported before pytest-qt's ``pytest_configure`` hook runs, so
    raising here replaces that opaque INTERNALERROR traceback with the fix.
    """
    try:
        import PySide6.QtGui  # noqa: F401
    except ImportError as error:
        raise pytest.UsageError(_qt_import_failure_hint(error)) from error


if os.environ.get("STARBASH_SKIP_QT_LOAD_CHECK") != "1":
    _fail_early_if_qt_cannot_load()


def _restore_pyside6_version_attribute() -> None:
    """Give pytest-qt the ``PySide6.__version__`` it reads at session start.

    PySide6 6.12 dropped the top-level ``PySide6.__version__`` attribute (the
    version now lives only on ``shiboken6.__version__``), but pytest-qt 4.5.0
    still reads ``PySide6.__version__`` in its ``pytest_report_header`` hook -
    which runs during ``pytest_sessionstart``, before a single test is
    collected - so the whole run died with an INTERNALERROR.  Patch the
    attribute back when it is missing; harmless on PySide6 releases that still
    ship it.
    """
    try:
        import PySide6
        import shiboken6
    except ImportError:  # PySide6 not installed at all; pytest-qt handles that
        return
    if not hasattr(PySide6, "__version__"):
        PySide6.__version__ = shiboken6.__version__


_restore_pyside6_version_attribute()


def pytest_configure(config):
    """Enable tracemalloc so ResourceWarnings carry an allocation traceback.

    A leaked resource (an unclosed SQLite connection, say) only surfaces as a
    ``ResourceWarning``, and by default that warning says nothing about *where* the
    object was created - just "Enable tracemalloc to get traceback where the object
    was allocated".  That is useless for chasing a leak that only reproduces on a
    CI runner (Windows GC timing, say).  Turning tracemalloc on here means the next
    such warning prints the allocation site directly.
    """
    import tracemalloc

    tracemalloc.start()


@pytest.fixture(scope="session", autouse=True)
def force_local_recipes_for_all_tests():
    """Force all tests to use local recipe submodule instead of remote recipes.

    This session-scoped autouse fixture runs once at the beginning of the test session
    and ensures that all Starbash instances created during testing will use the local
    starbash-recipes submodule rather than fetching recipes from GitHub.
    """
    from starbash import app

    # Save original value
    original_value = app.force_local_recipes

    # Force use of local recipes for all tests
    app.force_local_recipes = True

    yield

    # Restore original value after all tests complete
    app.force_local_recipes = original_value


@pytest.fixture(scope="session", autouse=True)
def force_no_gui_for_all_tests():
    """Force all tests to run without GUI windows.

    This session-scoped autouse fixture runs once at the beginning of the test session
    and ensures that external tools (Siril, GraXpert, etc.) will not attempt to open
    GUI windows during testing. This is essential for headless CI environments.
    """
    from starbash.tool import base

    # Save original value
    original_value = base.force_no_gui

    # Force no GUI for all tests
    base.force_no_gui = True

    yield

    # Restore original value after all tests complete
    base.force_no_gui = original_value


@pytest.fixture
def setup_test_environment(tmp_path):
    """Setup a test environment with isolated config and data directories.

    This fixture is used by both unit and integration tests to provide
    isolated temporary directories for config and data, preventing tests
    from interfering with real user data or with each other.

    Also saves and restores global starbash state variables
    (verbose_output, force_regen, log_filter_level) to prevent test pollution.
    """
    import starbash
    from starbash.dwarf3 import _reset_monotonic_datetime

    # Reset dwarf3 monotonic counter to prevent test pollution
    _reset_monotonic_datetime()

    # Save original global state
    original_verbose = starbash.verbose_output
    original_force_regen = starbash.force_regen
    original_log_level = starbash.log_filter_level
    original_max_contexts = doit_types.max_contexts

    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    cache_dir = tmp_path / "cache"
    documents_dir = tmp_path / "documents"
    state_dir = tmp_path / "state"
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    documents_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    # Set the override directories for this test (including cache_dir and documents_dir to prevent writing to real user directories)
    paths.set_test_directories(
        config_dir,
        data_dir,
        cache_dir_override=cache_dir,
        documents_dir_override=documents_dir,
        state_dir_override=state_dir,
    )

    yield {
        "config_dir": config_dir,
        "data_dir": data_dir,
        "cache_dir": cache_dir,
        "documents_dir": documents_dir,
        "state_dir": state_dir,
        "tmp_path": tmp_path,
    }

    # Clean up: reset to None after test
    paths.set_test_directories(None, None, None, None, None)

    # Restore original global state to prevent test pollution
    starbash.verbose_output = original_verbose
    starbash.force_regen = original_force_regen
    starbash.log_filter_level = original_log_level
    doit_types.max_contexts = original_max_contexts


@pytest.fixture
def mock_analytics():
    """Mock analytics functions to avoid Sentry calls during testing.

    This fixture mocks all analytics-related functions to prevent external
    calls to Sentry during test execution. It provides a complete mock context
    that behaves like the real analytics context manager.
    """
    with (
        patch("starbash.app.analytics_setup") as mock_setup,
        patch("starbash.app.analytics_shutdown") as mock_shutdown,
        patch("starbash.app.analytics_start_transaction") as mock_transaction,
        patch("starbash.app.analytics_exception") as mock_exception,
    ):
        # Make transaction return a NopAnalytics-like mock
        mock_context = MagicMock()
        mock_context.__enter__ = MagicMock(return_value=mock_context)
        mock_context.__exit__ = MagicMock(return_value=False)
        mock_transaction.return_value = mock_context

        yield {
            "setup": mock_setup,
            "shutdown": mock_shutdown,
            "transaction": mock_transaction,
            "exception": mock_exception,
            "context": mock_context,
        }


# --- Qt background jobs ------------------------------------------------------
#
# The GUI runs slow work on Qt's global thread pool (``ui/qt/workers.py``).  Nothing
# waited for those jobs, so a job could still be running while pytest tore down the
# app context and the widgets it reports to - and, more painfully, while the
# interpreter shut down and dropped the ``WorkerSignals`` it emits from.  The pool
# thread then called into Qt objects Python had already freed: normally a
# ``RuntimeError: Signal source has been deleted``, but a sporadic SIGSEGV (freed
# memory reused) or a hang at interpreter exit (the job held the import lock) when
# the timing fell the other way.  Slow CI runners widen that window, which is why it
# showed up there.  Waiting for the pool before fixtures are finalized removes the
# race at its source.

#: Longest a `gui` test waits for in-flight jobs at teardown.
_TEST_JOB_DRAIN_SECONDS = 10.0
#: Longest the session waits for in-flight jobs before the interpreter exits.
_SESSION_JOB_DRAIN_SECONDS = 30.0


def _drain_qt_thread_pool(seconds: float, where: str) -> None:
    """Wait for Qt background jobs to finish (a no-op when Qt never started)."""
    try:
        from PySide6.QtCore import QThreadPool
        from PySide6.QtWidgets import QApplication
    except ImportError:  # Qt is not installed at all
        return
    if QApplication.instance() is None:  # no GUI session in this process
        return

    pool = QThreadPool.globalInstance()
    if pool.activeThreadCount() == 0:
        return
    if not pool.waitForDone(int(seconds * 1000)):
        logger.warning(
            "%s: a background job was still running after %.0fs (%d thread(s) busy); "
            "the GUI's own jobs finish in milliseconds, so this one looks stuck",
            where,
            seconds,
            pool.activeThreadCount(),
        )


# --- Qt widget destruction ---------------------------------------------------
#
# Waiting for the pool is only half of it: a finished test must also be free of
# widgets, because *which thread* destroys a widget matters to Qt.
#
# ``qtbot.addWidget()`` makes pytest-qt call ``close()`` and then ``deleteLater()``
# on the widget when the test ends, but Qt only delivers a ``DeferredDelete`` event
# from a *running* event loop - the event remembers the loop level it was posted at
# and is skipped while no loop runs.  A pytest session never enters one, so the
# deletion never actually happened: the widget stayed alive in C++ while the Python
# wrapper around it became garbage.  The wrapper was then dropped by *whichever
# thread next ran a cyclic collection*, and shiboken destroyed the still-live C++
# widget tree from there.  When that thread was a ``QThreadPool`` thread running a
# later test's job, Qt's item views were destroyed off the GUI thread: their
# destructors stop seven timers (``QBasicTimer::stop: Failed. Possibly trying to
# stop from a different thread`` is the calling card) and walk connections whose
# owners the concurrently busy GUI thread had already freed, and the worker died with
# a SIGSEGV inside ``QAbstractItemView::~QAbstractItemView``.  Under xdist every
# worker has a pool of threads racing its main thread, which is why only that mode
# ever crashed, and only ever in a worker running a page test with a live job.
#
# So deliver the pending deletes ourselves - on the GUI thread, before the test's
# fixtures go - and then collect the widget cycles a test left behind (widgets it
# made but never registered) here as well.  Both steps destroy widgets while
# destroying widgets is legal, which is the whole point.
def _destroy_pending_gui_widgets() -> None:
    """Delete a finished test's widgets here, and collect its widget garbage."""
    try:
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication
    except ImportError:  # Qt is not installed at all
        return
    if QApplication.instance() is None:  # no GUI session in this process
        return

    # What the event loop Qt never got would have done: pending reports first (so a
    # job that finished during the drain still reaches its - still alive - widget),
    # then the deletes pytest-qt queued, then whatever those queued in turn (a page
    # unsubscribing from the bus on ``destroyed``, say).
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    # Only unreachable objects go, so a widget a still-running job refers to is safe.
    gc.collect()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item, nextitem) -> None:
    """Wind a `gui` test down: its jobs first, then its widgets - here, on this thread.

    pytest-qt's own teardown does the ``close()``/``deleteLater()`` for the widgets
    the test registered, and it wraps every ``pytest_runtest_teardown`` implementation,
    so it has already run by the time this hook's body does - the widgets to flush are
    queued and waiting.  Fixture teardown happens *after* this, so the app context and
    the ``QApplication`` are both still alive.
    """
    if "gui" in item.keywords:
        _drain_qt_thread_pool(_TEST_JOB_DRAIN_SECONDS, item.nodeid)
        _destroy_pending_gui_widgets()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus) -> None:
    """Let background jobs finish before the interpreter starts tearing down.

    Session-scoped fixtures - including pytest-qt's ``QApplication`` - are finalized
    after this hook runs, so the thread pool is still usable here.
    """
    _drain_qt_thread_pool(_SESSION_JOB_DRAIN_SECONDS, "end of test session")
