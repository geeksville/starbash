"""Tests for the PySide6 desktop GUI.

PySide6 is a normal dependency, so these tests run as part of the default suite.
They build real widgets, which needs a Qt platform plugin: ``tests/conftest.py``
sets ``QT_QPA_PLATFORM=offscreen`` so they work headless.  If Qt cannot start at
all on this machine the whole module skips instead of failing.
"""

import os
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:  # Probe Qt startup once, so an unusable Qt skips rather than erroring.
    from PySide6.QtWidgets import QApplication as _QApplication

    if _QApplication.instance() is None:
        _QApplication([])
except Exception as _qt_error:  # pragma: no cover - environment dependent
    pytest.skip(f"Qt cannot start here: {_qt_error}", allow_module_level=True)

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor, QPixmap  # noqa: E402
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem, QWidget  # noqa: E402

from starbash import events  # noqa: E402
from starbash.ui.qt import QTSIDE6_IMPORT_HINT, GuiUnavailableError, qt_available  # noqa: E402

pytestmark = pytest.mark.gui


@pytest.fixture
def app_context(setup_test_environment, mock_analytics):
    """A real (isolated) Starbash context for GUI tests."""
    from starbash.app import Starbash

    with Starbash("test.gui") as sb:
        yield sb


@pytest.fixture(autouse=True)
def _clean_bus():
    """Give each test a pristine event bus."""
    events.clear_subscribers()
    yield
    events.clear_subscribers()


# --- availability ----------------------------------------------------------


def test_qt_available_matches_import():
    """qt_available() reflects whether PySide6 can actually be imported."""
    assert qt_available() is True


def test_gui_unavailable_error_explains_reinstall():
    """The hint names PySide6 and tells the user to reinstall."""
    assert "PySide6" in QTSIDE6_IMPORT_HINT
    assert "reinstall" in QTSIDE6_IMPORT_HINT.lower()
    assert issubclass(GuiUnavailableError, RuntimeError)


# --- event bridge ----------------------------------------------------------


def test_bridge_forwards_core_events_to_qt_signals(qtbot):
    """Publishing on the core bus re-emits the event as a Qt signal."""
    from starbash.ui.qt.bridge import EventBusBridge

    bridge = EventBusBridge()
    with qtbot.waitSignal(bridge.received, timeout=1000) as blocker:
        events.publish(events.EVENT_TASK_STARTED, {"task": "stack", "title": "Stack"})

    assert blocker.args == [events.EVENT_TASK_STARTED, {"task": "stack", "title": "Stack"}]
    bridge.close()


def test_bridge_close_stops_delivery(qtbot):
    """After close(), the bridge no longer forwards events."""
    from starbash.ui.qt.bridge import EventBusBridge

    bridge = EventBusBridge()
    received = []
    bridge.received.connect(lambda kind, data: received.append(kind))

    bridge.close()
    events.publish("whatever")

    assert received == []


def test_a_destroyed_bridge_detaches_itself_from_the_bus(qapp):
    """Qt deleting the bridge must remove its bus subscription too.

    A window can be destroyed without ``close()`` ever running - Qt deleting it, or
    ``closeEvent`` returning early because a page refused to leave - yet a subscription
    is a plain Python reference, so it used to outlive the QObject.  The next publish
    from anywhere in the process then called into the deleted object (``RuntimeError:
    Signal source has been deleted``), which became a ``RecursionError`` in an
    unrelated test on CI once a tool's log forwarder republished that error.
    """
    import shiboken6
    from PySide6.QtWidgets import QWidget

    from starbash.ui.qt.bridge import EventBusBridge

    parent = QWidget()
    bridge = EventBusBridge(parent)
    assert events.subscriber_count() == 1

    del bridge  # only Qt's parent/child ownership still refers to the bridge...
    shiboken6.delete(parent)  # ...and now that is gone too

    # Going away drops the subscription eagerly (the ``destroyed`` handler) - and the
    # next publish must not reach a deleted QObject either way.
    assert events.subscriber_count() == 0
    events.publish("after.the.bridge.was.deleted")


# --- worker lifetimes ------------------------------------------------------


def test_a_worker_whose_qt_objects_died_drops_its_report(qapp):
    """A job that outlives the Qt objects it reports to must not emit into them.

    This is the crash behind ``test_every_page_refreshes_without_error``: the identity
    job was still scanning the keyring when the session ended and Python dropped the
    ``WorkerSignals`` it emits from.  The late emit then raised ``Signal source has
    been deleted`` (and, once the freed memory had been reused, segfaulted instead),
    so the outcome is now dropped rather than delivered.
    """
    import shiboken6

    from starbash.ui.qt.workers import Worker

    worker = Worker(lambda report, token: "result")
    report = worker._report

    shiboken6.delete(worker.signals)  # what teardown/shutdown does under a running job
    assert shiboken6.isValid(worker.signals) is False

    report({"percent": 50})  # progress after the signals died: a no-op
    worker.run()  # and the outcome is dropped, not emitted


def test_a_worker_is_still_usable_by_its_caller_after_it_finishes(qtbot, qapp):
    """``github_login._stop_worker`` cancels a worker that may already have finished.

    Qt must therefore not delete the runnable from under the Python reference its
    caller holds: with auto-delete on, that left a dangling wrapper (the object
    Python kept was no longer valid) as soon as the job returned.
    """
    import shiboken6

    from starbash.ui.qt.workers import run_async

    finished: list[object] = []
    worker = run_async(lambda report, token: "ok", on_finished=finished.append)
    qtbot.waitUntil(lambda: len(finished) == 1, timeout=5000)

    assert shiboken6.isValid(worker) is True
    worker.token.cancel()  # what _stop_worker does, on a worker that has already finished
    assert worker.token.is_cancelled() is True


def test_a_late_report_is_dropped_for_an_opaque_callback(qtbot):
    """A report must not reach a ``partial``/lambda callback after its widget died.

    PySide ties a connection to the receiver QObject only when the slot *is* one of its
    bound methods, so the Targets page's ``partial(self._on_sessions_loaded, path)``
    stays connected to a destroyed page - and the late report then raised
    ``RuntimeError: Internal C++ object ... already deleted`` from inside the event
    loop (a teardown error once the suite destroys its widgets).  ``guard_callback``
    drops it, mirroring ``Worker.run`` for the report side.
    """
    import shiboken6
    from PySide6.QtCore import QObject

    from starbash.ui.qt.workers import guard_callback

    received: list[object] = []
    receiver = QObject()
    guarded = guard_callback(receiver, received.append)
    assert guarded is not None

    guarded("while the receiver lives")
    assert received == ["while the receiver lives"]

    shiboken6.delete(receiver)  # what teardown does to a test's widgets
    guarded("after the receiver died")

    assert received == ["while the receiver lives"]
    assert guard_callback(receiver, None) is None


# --- widget lifetimes ------------------------------------------------------


def test_a_tests_widgets_are_destroyed_here_not_by_another_threads_gc(qtbot):
    """A test's widgets must die with the test, on the GUI thread.

    Qt delivers a ``DeferredDelete`` event only from a *running* event loop, and a
    pytest session never enters one - so the ``deleteLater()`` pytest-qt calls for
    ``qtbot.addWidget()`` did nothing on its own: the widget stayed alive in C++
    while the Python wrapper became garbage.  Whichever thread next ran a cyclic
    collection then dropped the wrapper (a ``QThreadPool`` thread running a later
    test's job was the one that did it under xdist), and shiboken destroyed the
    still-live widget tree off the GUI thread - the sporadic SIGSEGV inside
    ``QAbstractItemView``'s destructor.  ``tests/conftest.py``'s teardown flush is
    what deletes them; this pins it.
    """
    import shiboken6
    from PySide6.QtWidgets import QWidget

    from tests.conftest import _destroy_pending_gui_widgets

    widget = QWidget()
    widget.deleteLater()
    # Deferred, and a pytest session never delivers it: still alive in C++.
    assert shiboken6.isValid(widget) is True

    _destroy_pending_gui_widgets()  # what the teardown hook calls

    assert shiboken6.isValid(widget) is False


# --- table models ----------------------------------------------------------


def test_dict_table_model_renders_and_sorts(qtbot):
    """The model formats column values and orders rows on sort()."""
    from PySide6.QtCore import Qt

    from starbash.ui.qt.models import SESSION_COLUMNS, DictTableModel

    model = DictTableModel(SESSION_COLUMNS)
    model.set_rows(
        [
            {"object": "m31", "filter": "Ha", "num_images": 3},
            {"object": "m42", "filter": "OIII", "num_images": 9},
        ]
    )

    assert model.rowCount() == 2
    assert model.columnCount() == len(SESSION_COLUMNS)
    first = model.index(0, 0)
    assert model.data(first, Qt.ItemDataRole.DisplayRole) == "m31"

    model.sort(0, Qt.SortOrder.DescendingOrder)
    assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "m42"


def test_plain_row_accepts_sqlite_row(tmp_path):
    """plain_row() converts a sqlite3.Row into an ordinary dict."""
    import sqlite3

    from starbash.ui.qt.models import plain_row

    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT 1 AS a, 'x' AS b").fetchone()

        assert plain_row(row) == {"a": 1, "b": "x"}


def test_integration_column_renders_approximately_whole_minutes(qapp):
    """The sessions table shows integration as compact whole minutes, not seconds."""
    from starbash.ui.qt.models import SESSION_COLUMNS

    column = next(c for c in SESSION_COLUMNS if c.key == "exptime_total")

    assert column.render({"exptime_total": 25440.0}) == "424"
    assert column.render({"exptime_total": 60}) == "1"
    assert column.render({"exptime_total": 4.333699999999999}) == "0"
    assert column.render({"exptime_total": None}) == ""
    assert column.render({}) == ""


def _seed_session(
    sb,
    *,
    target: str,
    start: str,
    end: str,
    num_images: int,
    exptime_total: float,
) -> None:
    """Insert one image plus its session, so stats have real numbers to report.

    Keys go through ``get_column_name`` exactly like the real indexing path, so the
    session row is keyed by SQL column name (``num_images``/``exptime_total``).
    """
    from starbash.database import Database, get_column_name

    repo_url = "file:///tmp/gui_test_repo"
    sb.db.upsert_repo(repo_url)
    image_id = sb.db.upsert_image(
        {
            "path": f"{target}-{start}.fits",
            "DATE-OBS": start,
            "DATE": start[:10],
            "IMAGETYP": "LIGHT",
            "FILTER": "Ha",
            "OBJECT": target,
            "TELESCOP": "Test Scope",
            "EXPTIME": 120.0,
        },
        repo_url,
    )
    sb.db.upsert_session(
        {
            get_column_name(Database.START_KEY): start,
            get_column_name(Database.END_KEY): end,
            get_column_name(Database.FILTER_KEY): "Ha",
            get_column_name(Database.IMAGETYP_KEY): "LIGHT",
            get_column_name(Database.OBJECT_KEY): target,
            get_column_name(Database.TELESCOP_KEY): "Test Scope",
            get_column_name(Database.NUM_IMAGES_KEY): num_images,
            get_column_name(Database.EXPTIME_TOTAL_KEY): exptime_total,
            get_column_name(Database.EXPTIME_KEY): 120.0,
            get_column_name(Database.IMAGE_DOC_KEY): image_id,
        }
    )


def test_dashboard_stats_counts_frames_and_integration(app_context):
    """Dashboard totals come from real session rows.

    Regression guard: session rows are keyed by SQL column name, so reading the
    metadata-style ``Database.*_KEY`` constants directly silently yields 0.
    """
    from starbash.ui.qt.services import dashboard_stats, load_sessions

    _seed_session(
        app_context,
        target="sh2126",
        start="2026-09-01T22:00:00",
        end="2026-09-01T23:00:00",
        num_images=10,
        exptime_total=3600.0,
    )
    _seed_session(
        app_context,
        target="sh2126",
        start="2026-09-02T22:00:00",
        end="2026-09-02T23:00:00",
        num_images=5,
        exptime_total=1800.0,
    )

    stats = dashboard_stats(app_context)

    assert stats["sessions"] == 2
    assert stats["frames"] == 15  # 10 + 5
    assert stats["integration_hours"] == 1.5  # (3600 + 1800) / 3600

    # And the rows the table receives carry the raw SQL-keyed values.
    rows = load_sessions(app_context)
    totals = sorted(row["exptime_total"] for row in rows)
    assert totals == [1800.0, 3600.0]


def test_dashboard_table_does_not_stretch_last_column(qtbot, app_context):
    """The last column keeps its declared width, so integration stays compact."""
    from starbash.ui.qt.models import SESSION_COLUMNS
    from starbash.ui.qt.pages import DashboardPage

    page = DashboardPage(app_context, None)
    qtbot.addWidget(page)

    header = page._table.horizontalHeader()
    assert header.stretchLastSection() is False

    last = len(SESSION_COLUMNS) - 1
    assert page._table.columnWidth(last) == SESSION_COLUMNS[last].width


# --- services --------------------------------------------------------------


def test_load_sessions_and_selection_shape(app_context):
    """load_sessions/load_selection return plain, model-ready data."""
    from starbash.ui.qt.services import load_selection, load_sessions

    rows = load_sessions(app_context)
    assert isinstance(rows, list)
    for row in rows:
        assert isinstance(row, dict)

    selection = load_selection(app_context)
    assert selection["summary"]["status"] == "all"
    assert selection["targets"] == []


def test_dashboard_stats_on_empty_db(app_context):
    """Headline counts are zero (not an error) for a freshly created database."""
    from starbash.ui.qt.services import dashboard_stats

    stats = dashboard_stats(app_context)
    assert stats["sessions"] == 0
    assert stats["frames"] == 0
    assert stats["integration_hours"] == 0.0


def test_load_masters_without_master_repo_is_empty(app_context):
    """A missing master repo yields an empty list rather than raising."""
    from starbash.ui.qt.services import load_masters

    assert load_masters(app_context) == []


def test_load_targets_without_processed_repo_is_empty(app_context):
    """A missing processed repo yields an empty target list."""
    from starbash.ui.qt.services import load_targets

    assert load_targets(app_context) == []


def test_load_masters_resolves_absolute_paths_for_preview(app_context, tmp_path, qapp):
    """Master rows must resolve to a real file, so their preview can open it.

    Regression guard: ``get_master_images()`` returned repo-relative paths only, so
    every master/flat preview failed with "No such file or directory".
    """
    from astropy.io import fits

    from starbash.ui.qt.services import load_masters
    from starbash.ui.qt.widgets.image_viewer import load_image_file

    repo_dir = tmp_path / "master_repo"
    repo_dir.mkdir()
    hdu = fits.PrimaryHDU(np.zeros((8, 8), dtype=np.float32))
    hdu.header["DATE-OBS"] = "2026-07-11T05:10:08"
    hdu.header["IMAGETYP"] = "FLAT"
    hdu.header["FILTER"] = "Ha"
    master_file = repo_dir / "master_flat_Ha.fits"
    hdu.writeto(master_file)

    # Index it through the real path, so the row is keyed like production data.
    app_context.add_local_repo(str(repo_dir), repo_type="master")

    rows = load_masters(app_context)
    assert len(rows) == 1, f"expected the indexed master, got {rows}"

    row = rows[0]
    assert row["abspath"] == str(master_file)
    assert Path(row["abspath"]).is_file()
    assert row["basename"] == "master_flat_Ha.fits"

    # And the row really is previewable (the thing the user sees).
    assert not load_image_file(row["abspath"]).isNull()


# --- application icon ------------------------------------------------------


def test_app_icon_is_packaged_and_decodes(qapp):
    """The window icon asset ships inside the package and decodes to a pixmap."""
    from importlib import resources

    from starbash.ui.qt.theme import APP_ICON_NAME, load_app_icon

    asset = resources.files("starbash.assets").joinpath(APP_ICON_NAME)
    assert asset.is_file(), f"icon not packaged: starbash/assets/{APP_ICON_NAME}"

    icon = load_app_icon()
    assert not icon.isNull()
    assert not icon.pixmap(64, 64).isNull()


def test_create_application_sets_the_window_icon(qapp):
    """The QApplication carries an icon, which is what the title bar shows."""
    from starbash.ui.qt.app import create_application

    app = create_application([])
    assert not app.windowIcon().isNull()


def test_load_app_icon_tolerates_a_missing_asset(monkeypatch, qapp):
    """A packaging mistake yields no icon rather than crashing start-up."""
    from starbash.ui.qt import theme

    monkeypatch.setattr(theme, "APP_ICON_NAME", "definitely-not-a-real-icon.png")
    assert theme.load_app_icon().isNull()


# --- FITS rendering --------------------------------------------------------


def test_fits_to_qimage_renders_grayscale(qapp, tmp_path):
    """A FITS frame is stretched into a non-null QImage of the right size."""
    from astropy.io import fits

    from starbash.ui.qt.widgets.image_viewer import fits_to_qimage

    data = np.zeros((32, 48), dtype=np.float32)
    data[8:24, 8:40] = 1000.0
    path = tmp_path / "frame.fits"
    fits.PrimaryHDU(data).writeto(path)

    image = fits_to_qimage(path)

    assert not image.isNull()
    assert (image.width(), image.height()) == (48, 32)


def test_fits_to_qimage_rejects_empty_file(qapp, tmp_path):
    """A FITS file with no data raises a clear error rather than crashing."""
    from astropy.io import fits

    from starbash.ui.qt.widgets.image_viewer import fits_to_qimage

    path = tmp_path / "empty.fits"
    fits.PrimaryHDU().writeto(path)

    with pytest.raises(ValueError, match="no image data"):
        fits_to_qimage(path)


# --- theme -----------------------------------------------------------------


def test_create_application_applies_theme(qapp):
    """create_application() installs the dark stylesheet."""
    from starbash.ui.qt.app import create_application

    app = create_application([])
    assert "NavRail" in app.styleSheet()


# --- checkboxes ------------------------------------------------------------


def _indicator_pixels(box: QWidget) -> list[QColor]:
    """Colours of the checkbox's indicator area (its leftmost ~18 columns).

    The stylesheet pins the indicator to the left edge and the label starts after
    ``spacing``, so this window contains the box and none of the text.
    """
    image = box.grab().toImage()
    return [
        image.pixelColor(x, y) for x in range(min(18, image.width())) for y in range(image.height())
    ]


def _luminance(colour: QColor) -> float:
    """Rough perceived brightness (0-255), enough to answer "can I see it?"."""
    return (colour.red() + colour.green() + colour.blue()) / 3


def _is_near(colour: QColor, other: QColor, tolerance: int = 40) -> bool:
    return (
        abs(colour.red() - other.red()) < tolerance
        and abs(colour.green() - other.green()) < tolerance
        and abs(colour.blue() - other.blue()) < tolerance
    )


def test_an_unchecked_box_draws_a_visible_outline(qtbot, qapp):
    """Regression: the indicator was a dark box on a dark panel - invisible.

    The dark palette makes Fusion's native indicator use ``Base`` (#171d22) plus a
    black border, so it vanished into the page.  It is now drawn explicitly, and
    this renders a real checkbox to prove the outline is actually there.
    """
    from PySide6.QtWidgets import QCheckBox

    from starbash.ui.qt import theme

    theme.apply_theme(qapp)
    box = QCheckBox("Send anonymous crash reports and usage data")
    qtbot.addWidget(box)
    box.resize(320, 28)
    box.show()
    qtbot.waitExposed(box)

    assert box.isChecked() is False
    # An outline must be noticeably lighter than the #10161b fill behind it.
    assert max(_luminance(colour) for colour in _indicator_pixels(box)) > 70


def test_a_checked_box_is_filled_with_the_accent_and_a_tick(qtbot, qapp):
    """A checked box shows the accent colour and a light tick, not an empty hole."""
    from PySide6.QtWidgets import QCheckBox

    from starbash.ui.qt import theme

    theme.apply_theme(qapp)
    box = QCheckBox("Send anonymous crash reports and usage data")
    qtbot.addWidget(box)
    box.resize(320, 28)
    box.show()
    qtbot.waitExposed(box)

    box.setChecked(True)
    pixels = _indicator_pixels(box)

    accent = QColor(theme.ACCENT)
    assert sum(1 for colour in pixels if _is_near(colour, accent)) > 50
    # ...plus the tick glyph itself, which is white.
    assert (
        sum(1 for colour in pixels if min(colour.red(), colour.green(), colour.blue()) > 200) >= 5
    )


def test_the_checkmark_is_packaged_and_referenced_by_the_stylesheet(qapp):
    """The tick is a real, packaged asset and the QSS points at it by path."""
    from starbash.ui.qt import theme

    path = theme.checkmark_path()
    assert path is not None, "checkmark asset not found next to the app icon"
    assert Path(path).is_file()
    assert not QPixmap(path).isNull()
    assert f'image: url("{path}")' in theme.STYLESHEET


def test_a_missing_checkmark_only_drops_the_tick(monkeypatch, qapp):
    """Best effort: no glyph means a solid accent box, not a broken stylesheet."""
    from starbash.ui.qt import theme

    monkeypatch.setattr(theme, "CHECKMARK_NAME", "definitely-not-a-real-check.png")
    assert theme.checkmark_path() is None


# --- styled (id-selector) buttons ------------------------------------------


def _button_fill(button: QWidget) -> QColor:
    """The most common colour on the button's face.

    The fill dominates the interior (the label glyphs and the border are a small
    minority of the pixels), so the mode is a stable read of the background the
    stylesheet resolved for the button's current state.
    """
    image = button.grab().toImage()
    counts = Counter(
        image.pixelColor(x, y).name()
        for x in range(2, image.width() - 2)
        for y in range(2, image.height() - 2)
    )
    return QColor(counts.most_common(1)[0][0])


@pytest.mark.parametrize("object_name", ["Primary", "Danger"])
def test_a_styled_button_looks_disabled_when_it_is_disabled(qtbot, qapp, object_name):
    """Regression: a disabled Primary/Danger button looked exactly like an enabled one.

    Qt uses CSS2 specificity, where an id selector outranks a pseudo-class, so
    ``QPushButton#Primary`` beat ``QPushButton:disabled`` and kept its full accent
    fill in every state.  Render both states and require the face to actually dim.
    """
    from PySide6.QtWidgets import QPushButton

    from starbash.ui.qt import theme

    theme.apply_theme(qapp)
    button = QPushButton("Run auto pipeline")
    button.setObjectName(object_name)
    qtbot.addWidget(button)
    button.resize(160, 30)
    button.show()
    qtbot.waitExposed(button)

    enabled = _button_fill(button)
    assert button.isEnabled() is True

    button.setEnabled(False)
    disabled = _button_fill(button)

    assert disabled.name() != enabled.name()
    assert _luminance(disabled) < _luminance(enabled)


def test_a_plain_button_still_looks_disabled_when_it_is_disabled(qtbot, qapp):
    """The unnamed buttons ("Cancel") keep their own, dimmer disabled styling."""
    from PySide6.QtWidgets import QPushButton

    from starbash.ui.qt import theme

    theme.apply_theme(qapp)
    button = QPushButton("Cancel")
    qtbot.addWidget(button)
    button.resize(120, 30)
    button.show()
    qtbot.waitExposed(button)

    enabled = _button_fill(button)
    button.setEnabled(False)
    disabled = _button_fill(button)

    assert disabled.name() != enabled.name()
    assert _luminance(disabled) < _luminance(enabled)


# --- main window and pages -------------------------------------------------


@pytest.fixture
def bus():
    """A live event bridge, closed after the test."""
    from starbash.ui.qt.bridge import EventBusBridge

    bridge = EventBusBridge()
    yield bridge
    bridge.close()


def test_main_window_builds_every_page(qtbot, app_context):
    """The window shows one nav entry and one page per configured page."""
    from starbash.ui.qt.main_window import PAGE_CLASSES, MainWindow
    from starbash.ui.qt.pages import DashboardPage

    window = MainWindow(app_context)
    qtbot.addWidget(window)

    pages: list[Any] = window.pages()
    assert [page.nav_title for page in pages] == [c.nav_title for c in PAGE_CLASSES]
    assert isinstance(window.current_page(), DashboardPage)


def test_every_page_refreshes_without_error(qtbot, app_context, monkeypatch):
    """Switching to each page reloads it against the real database cleanly."""
    from starbash.ui.qt import workers
    from starbash.ui.qt.main_window import MainWindow
    from starbash.ui.qt.pages import publish

    def identity_job(_report, _token):
        return {"signed_in": False, "login": ""}

    monkeypatch.setattr(publish, "github_identity_job", identity_job)

    window = MainWindow(app_context)
    qtbot.addWidget(window)

    for index in range(len(window.pages())):
        window.show_page(index)
        assert window.current_page() is window.pages()[index]

    qtbot.waitUntil(lambda: not workers._live_workers, timeout=5000)


def test_main_window_warns_about_missing_tools(qtbot, app_context, monkeypatch):
    """A missing tool gets a warning bar above the pages, most important first."""
    from starbash.tool import Tool
    from starbash.tool.rcastro import RCAstroTool
    from starbash.tool.siril import SirilTool
    from starbash.ui.qt.main_window import MainWindow

    monkeypatch.setattr(Tool, "Preferences", {})
    monkeypatch.setattr(SirilTool, "is_available", property(lambda self: False))
    monkeypatch.setattr(RCAstroTool, "is_available", property(lambda self: False))

    window = MainWindow(app_context)
    qtbot.addWidget(window)

    keys = [bar.tool_status.key for bar in window.warnings.bars()]
    assert keys[0] == "siril"  # required tools come first
    assert "rc-astro" in keys
    central = window.centralWidget()
    assert central is not None
    assert window.warnings.isVisibleTo(central)


def test_main_window_ignore_persists_to_the_user_config(qtbot, app_context, monkeypatch):
    """*Ignore* writes ``tool.<key>.ignored`` and drops that bar for good."""
    import tomllib

    from starbash import paths
    from starbash.tool import Tool, missing_tool_statuses
    from starbash.tool.rcastro import RCAstroTool
    from starbash.ui.qt.main_window import MainWindow

    monkeypatch.setattr(Tool, "Preferences", {})
    monkeypatch.setattr(RCAstroTool, "is_available", property(lambda self: False))

    window = MainWindow(app_context)
    qtbot.addWidget(window)
    bar = next(b for b in window.warnings.bars() if b.tool_status.key == "rc-astro")
    assert bar._ignore_button is not None

    qtbot.mouseClick(bar._ignore_button, Qt.MouseButton.LeftButton)

    # The choice is on disk (so it survives a restart) ...
    config = tomllib.loads(paths.get_user_config_path().read_text())
    assert config["tool"]["rc-astro"]["ignored"] is True
    # ... and the bar is gone from this window and from the core's own report.
    assert "rc-astro" not in [b.tool_status.key for b in window.warnings.bars()]
    assert "rc-astro" not in [s.key for s in missing_tool_statuses()]


def test_selection_panel_writes_selection(qtbot, app_context):
    """Applying the panel persists the same Selection the CLI writes."""
    from PySide6.QtCore import Qt

    from starbash.ui.qt.widgets import SelectionPanel

    panel = SelectionPanel()
    qtbot.addWidget(panel)
    panel.load(app_context)

    # The panel exposes no setter API, so drive its widgets directly and assert
    # the *persisted selection* - the behaviour that actually matters.
    panel._targets.setText("m31, m42")
    panel._filters.setText("Ha")

    with qtbot.waitSignal(panel.selectionChanged, timeout=1000):
        qtbot.mouseClick(panel._apply, Qt.MouseButton.LeftButton)

    assert app_context.selection.targets == ["m31", "m42"]
    assert app_context.selection.filters == ["Ha"]


def test_selection_panel_clear_resets_everything(qtbot, app_context):
    """Clear empties the criteria, matching `sb select any`."""
    from PySide6.QtCore import Qt

    from starbash.ui.qt.widgets import SelectionPanel

    panel = SelectionPanel()
    qtbot.addWidget(panel)
    panel.load(app_context)
    panel._targets.setText("m31")
    qtbot.mouseClick(panel._apply, Qt.MouseButton.LeftButton)
    assert app_context.selection.targets == ["m31"]

    with qtbot.waitSignal(panel.selectionChanged, timeout=1000):
        qtbot.mouseClick(panel._clear, Qt.MouseButton.LeftButton)

    assert app_context.selection.is_empty()


def _child_of_kind(parent, kind):
    """First child of ``parent`` whose ``UserRole`` kind matches (or None)."""
    for index in range(parent.childCount()):
        child = parent.child(index)
        if child.data(0, Qt.ItemDataRole.UserRole) == kind:
            return child
    return None


def _child_named(parent, kind, name):
    """Child of ``parent`` matching both its kind and its stored name (or None)."""
    for index in range(parent.childCount()):
        child = parent.child(index)
        if (
            child.data(0, Qt.ItemDataRole.UserRole) == kind
            and child.data(0, Qt.ItemDataRole.UserRole + 1) == name
        ):
            return child
    return None


def _top(tree: QTreeWidget, index: int = 0) -> QTreeWidgetItem:
    """Return a tree's top-level item (Qt types it Optional)."""
    item = tree.topLevelItem(index)
    assert item is not None
    return item


def _row(item: QTreeWidgetItem | None, index: int = 0) -> QTreeWidgetItem:
    """Return a child item, asserting both the parent and the child exist."""
    assert item is not None
    child = item.child(index)
    assert child is not None
    return child


def test_processing_page_renders_core_events(qtbot, app_context, bus):
    """Core events drive the nested run tree, progress bar and per-task log."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    run = {
        "target": "M31",
        "output_url": "file:///out",
        "is_master": False,
        "stages": [
            {
                "name": "stack",
                "status": "running",
                "excluded": False,
                "dependencies": [],
                "outputs": [{"label": "stack.fits", "url": "file:///out/stack.fits"}],
                "logs": [],
                "tasks": [],
            }
        ],
    }
    events.publish(events.EVENT_RUN_STARTED, {"target": "M31"})
    events.publish(events.EVENT_STAGE_RESULT, {"result": None, "run": run})
    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "stack", "title": "Stack lights", "target": "M31", "stage": "stack"},
    )
    events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stdout", "line": "working 42%"})
    events.publish(events.EVENT_TOOL_PROGRESS, {"percent": 42})

    assert page._tasks.topLevelItemCount() == 1
    target_item = _top(page._tasks, 0)
    assert target_item.text(0) == "M31"
    assert target_item.isExpanded()
    assert target_item.childCount() == 1
    stage_item = _row(target_item, 0)
    assert "stack" in stage_item.text(0)

    # The task row (created by TASK_STARTED) has a collapsible Log node, and the
    # streamed tool line lands *inside it* - not loose under the stage.
    task_item = _child_of_kind(stage_item, "task")
    assert task_item is not None
    assert "Stack lights" in task_item.text(0)
    log_node = _child_of_kind(task_item, "log")
    assert log_node is not None
    assert log_node.isExpanded()  # open while the task runs
    lines = [_row(log_node, i).text(0) for i in range(log_node.childCount())]
    assert any("working 42%" in line for line in lines)

    assert page._progress.value() == 42


def test_processing_page_tool_phase_does_not_reset_progress(qtbot, app_context, bus):
    """A message-only tool progress event shows the phase but keeps the bar value."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "bxt", "title": "BlurX", "target": "M31", "stage": "deconvolution"},
    )
    events.publish(events.EVENT_TOOL_PROGRESS, {"percent": 60})
    events.publish(events.EVENT_TOOL_PROGRESS, {"message": "Saving"})

    assert page._progress.value() == 60
    stage_item = _row(_top(page._tasks, 0), 0)
    task_item = _child_of_kind(stage_item, "task")
    assert task_item is not None
    assert task_item.text(1) == "Saving"


def test_processing_page_skips_structured_tool_stream_lines(qtbot, app_context, bus):
    """Protocol frames on a structured stream (``stdout.json``) never reach the Log node."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "bxt", "title": "BlurX", "target": "M31", "stage": "deconvolution"},
    )
    events.publish(
        events.EVENT_TOOL_OUTPUT,
        {"stream": "stdout.json", "line": '{"event":"progress","done":42}'},
    )
    events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stdout", "line": "human line"})
    events.publish(events.EVENT_TOOL_PROGRESS, {"percent": 42})

    stage_item = _row(_top(page._tasks, 0), 0)
    task_item = _child_of_kind(stage_item, "task")
    assert task_item is not None
    log_node = _child_of_kind(task_item, "log")
    assert log_node is not None
    lines = [_row(log_node, i).text(0) for i in range(log_node.childCount())]
    assert any("human line" in line for line in lines)
    assert not any("event" in line for line in lines)

    # The parsed progress still drove the bar.
    assert page._progress.value() == 42


def test_processing_page_labels_unused_stages(qtbot, app_context, bus):
    """A stage that never ran reads as 'unused' rather than 'pending'."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    run = {
        "target": "M31",
        "is_master": False,
        "stages": [{"name": "noise_exterminator", "status": "pending", "excluded": False}],
    }
    events.publish(events.EVENT_STAGE_RESULT, {"result": None, "run": run})

    stage_item = _row(_top(page._tasks, 0), 0)
    assert stage_item.text(1) == "unused"


def test_processing_page_labels_up_to_date_tasks(qtbot, app_context, bus):
    """A task doit skipped as current reads as 'up-to-date', never as 'skipped'."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    run = {
        "target": "M31",
        "is_master": False,
        "stages": [
            {
                "name": "stack",
                "status": "skipped",
                "excluded": False,
                "tasks": [
                    {
                        "name": "stack_m31_s1",
                        "title": "stack_m31_s1",
                        "status": "skipped",
                        "session": "2025-07-18:light_IRCUT_gain80",
                        "outputs": [],
                        "logs": [],
                    }
                ],
            }
        ],
    }
    events.publish(events.EVENT_STAGE_RESULT, {"result": None, "run": run})

    stage_item = _row(_top(page._tasks, 0), 0)
    assert stage_item.text(1) == "up-to-date"
    task_item = _row(stage_item, 0)
    assert task_item.text(1) == "2025-07-18:light_IRCUT_gain80 — up-to-date"


def test_processing_page_groups_masters_under_a_collapsed_node(qtbot, app_context, bus):
    """Master runs nest under one collapsed ``Masters`` node, not at the top level.

    There are usually many master (calibration) runs, and they used to crowd out
    the targets the user came to watch.
    """
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    def master_run(label: str) -> dict:
        return {
            "target": label,
            "is_master": True,
            "stages": [{"name": "stack_bias", "status": "ok", "excluded": False}],
        }

    events.publish(
        events.EVENT_STAGE_RESULT,
        {"result": None, "run": master_run("Master flat_Ha · 2024-01-01 · canon")},
    )
    events.publish(
        events.EVENT_STAGE_RESULT,
        {"result": None, "run": master_run("Master dark · 2024-01-01 · canon")},
    )

    assert page._tasks.topLevelItemCount() == 1
    group = _top(page._tasks, 0)
    assert group.text(0) == "Masters"
    assert not group.isExpanded()  # collapsed by default
    assert [_row(group, i).text(0) for i in range(group.childCount())] == [
        "Master flat_Ha · 2024-01-01 · canon",
        "Master dark · 2024-01-01 · canon",
    ]
    # Each run row is still itself collapsed, as it was before.
    assert not _row(group, 0).isExpanded()


def test_processing_page_keeps_real_targets_out_of_the_masters_group(qtbot, app_context, bus):
    """Only master runs are grouped; a target stays a top-level row."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_STAGE_RESULT,
        {
            "result": None,
            "run": {
                "target": "Master dark · 2024-01-01 · canon",
                "is_master": True,
                "stages": [{"name": "stack_dark", "status": "ok", "excluded": False}],
            },
        },
    )
    events.publish(
        events.EVENT_RUN_STARTED,
        {"target": "M31", "is_master": False},
    )
    events.publish(
        events.EVENT_STAGE_RESULT,
        {
            "result": None,
            "run": {
                "target": "M31",
                "is_master": False,
                "stages": [{"name": "stack", "status": "ok", "excluded": False}],
            },
        },
    )

    assert page._tasks.topLevelItemCount() == 2
    group = _top(page._tasks, 0)
    assert group.text(0) == "Masters"
    assert group.childCount() == 1
    target_item = _top(page._tasks, 1)
    assert target_item.text(0) == "M31"
    assert target_item.isExpanded()  # a real target still opens


def test_processing_page_groups_a_master_task_reported_live(qtbot, app_context, bus):
    """A master task's live row (``is_master`` on the event) is grouped too.

    Regression guard: TASK_STARTED for a master used to create a *top-level* row.
    The group must also stay collapsed while its run works, even though the page
    scrolls to the running task (Qt's ``scrollToItem`` expands collapsed parents,
    which would have popped the group open on the first log line).
    """
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_TASK_STARTED,
        {
            "task": "stack_bias_s1",
            "title": "Stack bias",
            "target": "Master bias_gain100 · 2024-01-01 · canon",
            "stage": "stack_bias",
            "is_master": True,
        },
    )
    events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stdout", "line": "working"})

    assert page._tasks.topLevelItemCount() == 1
    group = _top(page._tasks, 0)
    assert group.text(0) == "Masters"
    assert not group.isExpanded()
    run_row = _row(group, 0)
    assert run_row.text(0) == "Master bias_gain100 · 2024-01-01 · canon"
    assert _child_of_kind(run_row, "stage") is not None


def test_processing_page_drops_unneeded_master_runs(qtbot, app_context, bus):
    """PREFLIGHT_FINISHED removes the master runs no target depends on."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    def master_run(label: str) -> dict:
        return {
            "target": label,
            "is_master": True,
            "stages": [{"name": "stack_bias", "status": "ok", "excluded": False}],
        }

    events.publish(
        events.EVENT_STAGE_RESULT,
        {"result": None, "run": master_run("Master flat_Ha · 2024-01-01 · canon")},
    )
    events.publish(
        events.EVENT_STAGE_RESULT,
        {"result": None, "run": master_run("Master dark · 2024-01-01 · canon")},
    )
    assert page._tasks.topLevelItemCount() == 1  # just the Masters group
    group = _top(page._tasks, 0)
    assert group.childCount() == 2

    events.publish(
        events.EVENT_PREFLIGHT_FINISHED,
        {"drop": ["Master dark · 2024-01-01 · canon"]},
    )

    assert group.childCount() == 1
    assert _row(group, 0).text(0) == "Master flat_Ha · 2024-01-01 · canon"
    assert "Master dark · 2024-01-01 · canon" not in page._targets

    # Removing the last master run takes the now-empty group away with it, rather
    # than leaving an empty container behind.
    events.publish(
        events.EVENT_PREFLIGHT_FINISHED,
        {"drop": ["Master flat_Ha · 2024-01-01 · canon"]},
    )
    assert page._tasks.topLevelItemCount() == 0
    assert page._masters_group is None


def test_processing_page_groups_logs_under_each_task(qtbot, app_context, bus):
    """Each task gets its own Log node plus flat output rows; finished logs close."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    run = {
        "target": "M31",
        "is_master": False,
        "stages": [
            {
                "name": "lightvbias",
                "status": "ok",
                "excluded": False,
                "dependencies": [],
                "outputs": [],
                "logs": ["stage-level noise"],
                "tasks": [
                    {
                        "name": "lightvbias_s123",
                        "title": "lightvbias_s123",
                        "status": "ok",
                        "outputs": [{"label": "bkg_pp_light_s123.fits", "url": "file:///o"}],
                        "logs": ["line a", "line b"],
                    },
                    {
                        "name": "lightvbias_s555",
                        "title": "lightvbias_s555",
                        "status": "ok",
                        "outputs": [],
                        "logs": [],
                    },
                ],
            }
        ],
    }
    events.publish(events.EVENT_STAGE_RESULT, {"result": None, "run": run})

    stage_item = _row(_top(page._tasks, 0), 0)
    assert "lightvbias" in stage_item.text(0)

    first = _child_named(stage_item, "task", "lightvbias_s123")
    assert first is not None
    log_node = _child_of_kind(first, "log")
    assert log_node is not None
    assert not log_node.isExpanded()  # finished ok -> closed
    assert [_row(log_node, i).text(0).strip() for i in range(log_node.childCount())] == [
        "line a",
        "line b",
    ]
    # Outputs are flat rows sitting next to the Log node, not wrapped in their
    # own "Out" node: the file row is a sibling of the log, one level up.
    assert _child_of_kind(first, "out") is None
    assert first.childCount() == 2  # the Log node + the single output row
    assert _row(first, 1).text(0).strip() == "bkg_pp_light_s123.fits"

    # With tasks present the stage's flat log tail is *not* rendered: the lines
    # live under the tasks instead.
    assert not any(
        "stage-level noise" in _row(stage_item, i).text(0) for i in range(stage_item.childCount())
    )
    assert _child_named(stage_item, "task", "lightvbias_s555") is not None


def test_processing_page_caps_running_log_at_the_tail(qtbot, app_context, bus):
    """A running task's Log keeps only the last LOG_TAIL_LINES lines."""
    from starbash.run_state import LOG_TAIL_LINES
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(events.EVENT_RUN_STARTED, {"target": "M31"})
    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "stack", "title": "Stack", "target": "M31", "stage": "stack"},
    )
    for i in range(LOG_TAIL_LINES + 4):
        events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stdout", "line": f"line {i}"})

    stage_item = _row(_top(page._tasks, 0), 0)
    log_node = _child_of_kind(_child_of_kind(stage_item, "task"), "log")
    assert log_node is not None
    assert log_node.childCount() == LOG_TAIL_LINES
    assert log_node.isExpanded()
    assert "line 0" not in _row(log_node, 0).text(0)
    assert f"line {LOG_TAIL_LINES + 3}" in _row(log_node, log_node.childCount() - 1).text(0)


def test_processing_page_closes_log_on_finish_keeps_failure_open(qtbot, app_context, bus):
    """A Log closes when its task finishes ok, but stays open on failure."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    def running_log(task_name):
        stage_item = _row(_top(page._tasks, 0), 0)
        task_item = _child_named(stage_item, "task", task_name)
        return _child_of_kind(task_item, "log")

    events.publish(events.EVENT_RUN_STARTED, {"target": "M31"})
    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "ok_task", "title": "Ok task", "target": "M31", "stage": "stack"},
    )
    events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stdout", "line": "fine"})
    log_node = running_log("ok_task")
    assert log_node is not None and log_node.isExpanded()

    events.publish(
        events.EVENT_TASK_FINISHED,
        {
            "task": "ok_task",
            "title": "Ok task",
            "target": "M31",
            "stage": "stack",
            "success": True,
        },
    )
    assert not log_node.isExpanded()

    events.publish(
        events.EVENT_TASK_STARTED,
        {"task": "bad_task", "title": "Bad task", "target": "M31", "stage": "stack"},
    )
    events.publish(events.EVENT_TOOL_OUTPUT, {"stream": "stderr", "line": "kaboom"})
    failed_log = running_log("bad_task")
    assert failed_log is not None
    events.publish(
        events.EVENT_TASK_FINISHED,
        {
            "task": "bad_task",
            "title": "Bad task",
            "target": "M31",
            "stage": "stack",
            "success": False,
        },
    )
    assert failed_log.isExpanded()


def test_run_tree_starts_with_an_even_column_split(qtbot):
    """The run tree gives its first column half the viewport on first show."""
    from starbash.ui.qt.pages.processing import _RunTree

    tree = _RunTree()
    qtbot.addWidget(tree)
    tree.setHeaderLabels(["Target / stage / task", "Status / details"])
    tree.resize(1000, 400)
    tree.show()
    qtbot.waitExposed(tree)

    tree._split_applied = False  # as if shown for the first time
    tree._apply_initial_split()

    assert tree.columnWidth(0) == tree.viewport().width() // 2


def test_processing_page_marks_links_and_opens_them(qtbot, app_context, bus, monkeypatch):
    """Stage/output cells are underlined links that open with the OS handler."""
    from starbash.ui.qt.models import LINK_ROLE
    from starbash.ui.qt.pages.processing import ProcessingPage
    from starbash.ui.qt.widgets import file_links

    opened: list[str] = []
    monkeypatch.setattr(file_links, "open_link", lambda url: opened.append(url) or True)

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    run = {
        "target": "M31",
        "output_url": "file:///out",
        "is_master": False,
        "stages": [
            {
                "name": "stack",
                "status": "ok",
                "excluded": False,
                "recipe_url": "https://example.com/stack.toml",
                "dependencies": [],
                "outputs": [],
                "tasks": [
                    {
                        "name": "stack_s1",
                        "title": "stack_s1",
                        "status": "ok",
                        "outputs": [{"label": "stack.fits", "url": "file:///out/stack.fits"}],
                        "logs": [],
                    }
                ],
            }
        ],
    }
    events.publish(events.EVENT_STAGE_RESULT, {"result": None, "run": run})

    root = _top(page._tasks, 0)
    assert root.data(1, LINK_ROLE) == "file:///out"

    stage_item = _row(root, 0)
    assert stage_item.data(0, LINK_ROLE) == "https://example.com/stack.toml"
    assert stage_item.font(0).underline() is True
    # A remote recipe cannot be previewed, so its URL stays discoverable.
    assert stage_item.toolTip(0) == "https://example.com/stack.toml"

    task_item = _row(stage_item, 0)
    # The output file is a direct child of the task (no wrapping "Out" node).
    file_row = _row(task_item, 0)
    assert file_row.data(0, LINK_ROLE) == "file:///out/stack.fits"
    assert file_row.data(1, LINK_ROLE) == "file:///out/stack.fits"
    assert file_row.font(0).underline() is True
    assert file_row.font(1).underline() is True

    # Clicking the link cell opens it (the decorator listens on view.clicked).
    page._tasks.clicked.emit(page._tasks.indexFromItem(file_row, 1))
    assert opened == ["file:///out/stack.fits"]


def test_processing_page_disables_buttons_and_shows_spinner(
    qtbot, app_context, bus, monkeypatch, setup_test_environment
):
    """Starting a run disables Run, enables Cancel and shows the inline spinner.

    The job itself runs on a worker and is exercised elsewhere; here we stub
    ``start_job`` so we can observe the page's immediate feedback - which is the
    whole point: the user must see *something* is happening right away.

    The selection needs something to process: since issue #27 a run that would do
    nothing leaves the button off (see
    ``test_processing_page_says_what_will_run``).
    """
    from starbash.ui.qt.pages.processing import ProcessingPage

    repo_dir = setup_test_environment["tmp_path"] / "images"
    repo_dir.mkdir()
    _write_light_frame(repo_dir)
    app_context.add_local_repo(str(repo_dir))

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)
    page.refresh()
    assert page._run.isEnabled() is True

    started: list[object] = []

    class FakeWorker:
        """Stands in for the real Worker; only ``.token`` is ever touched."""

        class token:
            @staticmethod
            def cancel() -> None:
                pass

    def fake_start_job(job, **kwargs):
        started.append(job)
        return FakeWorker()

    monkeypatch.setattr(page, "start_job", fake_start_job)

    page.start_run()

    assert started  # the job was handed off to the (stubbed) worker pool
    assert page._run.isEnabled() is False
    assert page._cancel.isEnabled() is True
    assert page._spinner.is_running() is True

    page._on_finished({"message": "done"})

    assert page._run.isEnabled() is True
    assert page._cancel.isEnabled() is False
    assert page._spinner.is_running() is False


def test_processing_page_run_button_starts_a_job(qtbot, app_context, bus, monkeypatch):
    """Clicking the button itself starts a run (the signal passes no stray args)."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    started: list[object] = []
    monkeypatch.setattr(page, "start_job", lambda job, **kwargs: started.append(job))

    page._run.click()

    assert started
    assert page._spinner.is_running() is True


def test_a_disk_full_run_shows_the_message_not_just_exit(qtbot, app_context, bus, monkeypatch):
    """A full disk must reach the user as a message, never as "Failed: Exit".

    Regression (Sentry STARBASH-4K): the run failed inside its ``Starbash`` context,
    which printed "the disk is full" to a console the GUI does not have and then
    raised a bare ``typer.Exit(1)`` -- whose ``str()`` is empty, so the worker's
    dialog said "Failed: Exit".
    """
    from starbash.app import Starbash
    from starbash.exception import DiskFullError
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    shown: list[str] = []

    def record(message: str, title: str = "Starbash") -> None:
        shown.append(message)

    monkeypatch.setattr(page, "show_error", record)

    def job(report, token):
        # The shape a real job has: it owns its Starbash, so the error passes
        # through Starbash.__exit__ before the worker ever sees it.
        with Starbash("test.gui.diskfull"):
            raise DiskFullError(
                "Starbash could not write its processing database: the disk is full."
            )

    page.start_job(job)

    qtbot.waitUntil(lambda: bool(shown), timeout=5000)
    assert "disk is full" in shown[0]
    assert "Exit" not in shown[0]


def test_processing_page_offers_no_masters_only_button(qtbot, app_context, bus):
    """Masters-only processing is CLI-only (``sb process masters``)."""
    from PySide6.QtWidgets import QPushButton

    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    labels = {button.text() for button in page.findChildren(QPushButton)}
    assert "Run auto pipeline" in labels
    assert "Cancel" in labels
    # ...and nothing offered masters on its own (the decorator's "✕" is fine).
    assert not [label for label in labels if "master" in label.lower()]


def test_processing_page_button_row_does_not_shift_when_a_run_starts(
    qtbot, qapp, app_context, bus, monkeypatch
):
    """The spinner reserves its slot, so the buttons stay put during a run.

    Regression: the spinner was *hidden* while idle, so its layout slot collapsed
    and the buttons after it slid ~27px left the instant the job began - they moved
    out from under the cursor that had just clicked them.
    """
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)
    page.resize(900, 600)
    page.show()
    qtbot.waitExposed(page)

    class FakeWorker:
        """Stands in for the real Worker; only ``.token`` is ever touched."""

        class token:
            @staticmethod
            def cancel() -> None:
                pass

    monkeypatch.setattr(page, "start_job", lambda job, **kwargs: FakeWorker())

    def positions() -> tuple[int, int]:
        """Where the buttons sit right now, after letting the layout settle."""
        qapp.processEvents()
        layout = page.layout()
        assert layout is not None
        layout.activate()
        return page._run.x(), page._cancel.x()

    idle = positions()
    assert idle[0] > 0  # the row really is laid out
    assert page._spinner.isHidden() is False  # its slot is reserved from the start

    page.start_run()
    assert positions() == idle

    page._on_finished({"message": "done"})
    assert positions() == idle


def test_repositories_page_reports_indexing_progress(qtbot, app_context, bus):
    """Re-index progress events update the page's progress bar."""
    from starbash.ui.qt.pages.repositories import RepositoriesPage

    page = RepositoriesPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_REINDEX_PROGRESS,
        {"repo": "file:///tmp/img", "done": 3, "total": 10},
    )

    assert page._progress.maximum() == 10
    assert page._progress.value() == 3


# --- the movie script's handles (doc/plans/gui-integration-video.md §6) -----


def test_main_window_has_the_movie_script_name(qtbot, app_context):
    """The recorder latches the window by ``objectName`` — 'MainWindow'."""
    from starbash.ui.qt.main_window import MainWindow

    window = MainWindow(app_context)
    qtbot.addWidget(window)
    assert window.objectName() == "MainWindow"


def test_the_processing_page_script_handles_exist(qtbot, app_context, bus):
    """The run tree is named; the two ``#Primary``/``#PageSubtitle`` widgets are
    reached by accessor, since their one ``objectName`` is already the theme's."""
    from PySide6.QtWidgets import QPushButton

    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    assert page.findChild(QTreeWidget, "processingTree") is not None
    # The accessors hand back the very widgets the theme already styles by id, so a
    # second objectName (which would have broken that styling) was never needed.
    assert page.run_button is page.findChild(QPushButton, "Primary")

    # ``#PageSubtitle`` is *not* unique inside a page: ``base.heading`` gives every page a
    # subtitle carrying the same name, so ``findChild`` for it can return that one instead
    # (asserting identity with ``findChild`` was the bug this replaces).  Assert the
    # accessor by what it *does* instead - it is the label the page writes run status into.
    assert page.caption_label.objectName() == "PageSubtitle"  # keeps the theme's styling
    assert page.caption_label.text() == "Idle."

    events.publish(events.EVENT_PROCESS_TARGET, {"target": "m13", "index": 1, "total": 2})

    assert page.caption_label.text() == "Target 1/2: m13"


# --- background workers -----------------------------------------------------


def test_run_async_callbacks_fire_even_when_the_worker_is_dropped(qtbot):
    """Regression: run_async must retain its Worker until it finishes.

    A Worker is a QRunnable with ``autoDelete`` set, so a dropped Python reference
    let C++ delete it - and its signal object - before the queued ``finished``
    signal was delivered.  Measured here: only 7 of 60 callbacks arrived.  Since
    ignoring the return value of ``run_async`` is the natural thing to do, the
    worker is now kept alive internally, which makes it 60 of 60.
    """
    from starbash.ui.qt.workers import run_async

    results: list[int] = []
    for index in range(40):
        run_async(lambda _report, _token, i=index: i, on_finished=results.append)

    qtbot.waitUntil(lambda: len(results) == 40, timeout=10000)
    assert sorted(results) == list(range(40))


def test_run_async_releases_finished_workers(qtbot):
    """The internal keep-alive set must not grow without bound."""
    from starbash.ui.qt import workers
    from starbash.ui.qt.workers import run_async

    before = len(workers._live_workers)
    finished: list[object] = []
    run_async(lambda _report, _token: "done", on_finished=finished.append)

    qtbot.waitUntil(lambda: bool(finished), timeout=5000)
    qtbot.waitUntil(lambda: len(workers._live_workers) <= before, timeout=5000)
    assert len(workers._live_workers) <= before


# --- settings --------------------------------------------------------------


def test_settings_page_shows_analytics_defaults(qtbot, app_context):
    """The Settings page agrees with the core about the analytics defaults."""
    from starbash.ui.qt.pages.settings import SettingsPage

    page = SettingsPage(app_context)
    qtbot.addWidget(page)
    page.refresh()

    assert page._analytics.isChecked() is True
    assert page._include_email.isChecked() is False
    # ...and about indexing before a run, which is on unless opted out.
    assert page._auto_reindex.isChecked() is True


def test_settings_page_persists_the_reindex_preference(qtbot, app_context):
    """Turning the pre-run scan off is written as `reindex.auto`."""
    from starbash.preferences import auto_reindex_enabled
    from starbash.ui.qt.pages.settings import SettingsPage

    page = SettingsPage(app_context)
    qtbot.addWidget(page)
    page.refresh()

    page._auto_reindex.setChecked(False)
    page._on_save()

    assert app_context.user_repo.get("reindex.auto") is False
    assert auto_reindex_enabled(app_context.user_repo) is False


def test_processing_page_reports_the_pre_run_index_pass(qtbot, app_context, bus):
    """Indexing progress reaches the page's bar and caption, then gives way."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_REINDEX_PROGRESS,
        {"repo": "file:///tmp/img", "done": 3, "total": 10},
    )
    assert page._progress.maximum() == 10
    assert page._progress.value() == 3
    assert "file:///tmp/img" in page._caption.text()

    events.publish(
        events.EVENT_REINDEX_FINISHED,
        {"repo": "file:///tmp/img", "indexed": 10},
    )
    assert "Indexed 10" in page._caption.text()

    # A target starting takes the bar back to indeterminate: the scan is over and
    # the run has not reported a percentage yet.
    events.publish(events.EVENT_PROCESS_TARGET, {"target": "M31", "index": 1, "total": 2})
    assert page._progress.maximum() == 0


def _write_frame(
    repo_dir, name: str, *, obj: str, filter_name: str, when: str, imagetyp: str = "Light"
) -> None:
    """One tiny FITS frame, for tests that need more than one session."""
    from astropy.io import fits as astropy_fits

    hdu = astropy_fits.PrimaryHDU(data=[[1, 2], [3, 4]])
    hdu.header["DATE-OBS"] = when
    hdu.header["IMAGETYP"] = imagetyp
    hdu.header["FILTER"] = filter_name
    hdu.header["OBJECT"] = obj
    hdu.header["TELESCOP"] = "Rig One"
    astropy_fits.HDUList([hdu]).writeto(repo_dir / name, overwrite=True)


def _session_repo(setup_test_environment):
    """A repo holding two M42 nights plus an NGC7000 night (three sessions)."""
    repo_dir = setup_test_environment["tmp_path"] / "images"
    repo_dir.mkdir()
    _write_frame(repo_dir, "a1.fit", obj="M42", filter_name="Ha", when="2025-01-01T20:00:00")
    _write_frame(repo_dir, "a2.fit", obj="M42", filter_name="Ha", when="2025-01-01T20:10:00")
    _write_frame(repo_dir, "b1.fit", obj="M42", filter_name="OIII", when="2025-01-02T20:00:00")
    _write_frame(repo_dir, "c1.fit", obj="NGC7000", filter_name="Ha", when="2025-01-01T21:00:00")
    return repo_dir


def test_select_session_narrows_the_selection_to_one_night(app_context, setup_test_environment):
    """Issue #27: "process this session" is a selection write, not a new scope.

    The plan's decision: there is exactly one selection model, so a single-session
    run is expressed by *narrowing* it (target + night + filter + type + rig) - the
    same thing `sb select` would do by hand.
    """
    from starbash.plan import summarise_selection
    from starbash.ui.qt.services import select_session

    app_context.add_local_repo(str(_session_repo(setup_test_environment)))
    assert "ngc7000" in summarise_selection(app_context).describe()

    nights = {row["start"]: row for row in app_context.search_session()}
    select_session(app_context, nights["2025-01-01T20:00:00"])

    narrowed = app_context.search_session()
    assert len(narrowed) == 1
    assert narrowed[0]["object"] == "m42"
    assert narrowed[0]["num_images"] == 2
    assert summarise_selection(app_context).describe() == (
        "Will process: m42 (1 session, 2 frames)"
    )


def test_sessions_page_writes_the_selection_for_a_session(
    qtbot, app_context, setup_test_environment
):
    """Issue #27: the Sessions page joins the one selection model.

    A row highlight used to change nothing, so "Run auto pipeline" could process
    every session while the user believed they had picked one.
    """
    from starbash.ui.qt.pages.sessions import SessionsPage

    app_context.add_local_repo(str(_session_repo(setup_test_environment)))

    page = SessionsPage(app_context, None)
    qtbot.addWidget(page)
    page.refresh()

    # Nothing highlighted: the session-scoped actions are off.
    assert page._use_as_selection.isEnabled() is False
    assert page._process_session.isEnabled() is False

    row = next(
        index
        for index, item in enumerate(page._session_model.rows())
        if item.get("object") == "m42" and item.get("filter") == "Ha"
    )
    page._session_table.selectRow(row)
    assert page._use_as_selection.isEnabled() is True

    page._on_use_as_selection()

    assert app_context.selection.targets == ["m42"]
    assert app_context.selection.filters == ["Ha"]
    assert app_context.selection.image_types == ["Light"]
    assert app_context.selection.telescopes == ["Rig One"]
    assert len(app_context.search_session()) == 1


def test_sessions_page_process_only_this_session_asks_first(
    qtbot, app_context, setup_test_environment, monkeypatch
):
    """The single-session run is confirmed, and only then narrows + requests it."""
    from starbash.ui.qt.pages.sessions import SessionsPage

    app_context.add_local_repo(str(_session_repo(setup_test_environment)))

    page = SessionsPage(app_context, None)
    qtbot.addWidget(page)
    page.refresh()
    page._session_table.selectRow(0)

    requested: list[bool] = []
    page.processRequested.connect(lambda: requested.append(True))

    # Declining changes nothing at all.
    monkeypatch.setattr(page, "_confirm_single_session", lambda message: False)
    page._on_process_session()
    assert requested == []
    assert app_context.selection.targets == []

    # Accepting narrows the selection and asks the window for a run.
    monkeypatch.setattr(page, "_confirm_single_session", lambda message: True)
    page._on_process_session()
    assert requested == [True]
    assert app_context.selection.targets != []
    assert len(app_context.search_session()) == 1


def _write_light_frame(repo_dir) -> None:
    """One tiny light frame, so a repo has something to index."""
    from astropy.io import fits as astropy_fits

    hdu = astropy_fits.PrimaryHDU()
    hdu.header["DATE-OBS"] = "2025-01-01T20:00:00"
    hdu.header["IMAGETYP"] = "Light"
    hdu.header["FILTER"] = "Ha"
    hdu.header["OBJECT"] = "M42"
    hdu.header["TELESCOP"] = "rig-one"
    hdu.header["EXPTIME"] = 120.0
    astropy_fits.HDUList([hdu]).writeto(repo_dir / "light0.fit", overwrite=True)


def test_processing_page_says_what_will_run(qtbot, app_context, bus, setup_test_environment):
    """Issue #27: the run follows the selection, so the page states it out loud."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    # Nothing indexed yet: nothing to run, and the button says so by being off.
    page.refresh()
    assert "Nothing to process" in page.summary_label.text()
    assert page.run_button.isEnabled() is False

    # One light session of one target: the summary names it and the run is armed.
    repo_dir = setup_test_environment["tmp_path"] / "images"
    repo_dir.mkdir()
    _write_light_frame(repo_dir)
    app_context.add_local_repo(str(repo_dir))
    page.refresh()

    assert page.summary_label.text() == "Will process: m42 (1 session, 1 frame)"
    assert page.run_button.isEnabled() is True


def test_processing_page_shows_a_disk_warning(qtbot, app_context, bus):
    """Issue #27: the core's disk warning lands beside the run button."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    events.publish(
        events.EVENT_DISK_WARNING,
        {"message": "Low disk space: this run may need about 9.1 GB."},
    )

    assert page.summary_label.text() == "Low disk space: this run may need about 9.1 GB."


def test_processing_page_confirms_a_low_disk_run(
    qtbot, app_context, bus, monkeypatch, setup_test_environment
):
    """A run that looks too big asks first - and a *yes* still runs it (#27)."""
    from pathlib import Path

    import starbash.ui.qt.pages.processing as processing_page
    from starbash.plan import DiskEstimate
    from starbash.ui.qt.pages.processing import ProcessingPage

    repo_dir = setup_test_environment["tmp_path"] / "images"
    repo_dir.mkdir()
    _write_light_frame(repo_dir)
    app_context.add_local_repo(str(repo_dir))

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    started: list[object] = []
    monkeypatch.setattr(page, "start_job", lambda job, **kwargs: started.append(job))
    monkeypatch.setattr(
        processing_page,
        "disk_warning",
        lambda sb, sessions=None: DiskEstimate(
            needed_bytes=10**12, free_bytes=1, path=Path("/tmp")
        ),
    )

    monkeypatch.setattr(page, "_confirm_low_disk", lambda message: False)
    page.start_run()
    assert started == []  # the user said no, so nothing started

    monkeypatch.setattr(page, "_confirm_low_disk", lambda message: True)
    page.start_run()
    assert started  # ... and a yes still runs it (a warning, not a gate)


def test_a_failed_pre_run_check_is_reported_not_silently_ignored(
    qtbot, app_context, bus, monkeypatch
):
    """Issue #36: an unreachable cache folder must not make the click a silent no-op.

    The exception used to escape the Qt slot, so PySide printed it to a console a GUI
    user does not have and the page never changed - the button simply did nothing.
    """
    import starbash.ui.qt.pages.processing as processing_page
    from starbash.exception import FilesystemUnavailableError
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    started: list[object] = []
    monkeypatch.setattr(page, "start_job", lambda job, **kwargs: started.append(job))

    def _unreachable(sb, sessions=None):
        raise FilesystemUnavailableError("creating the cache folder /gone/cache", OSError("gone"))

    monkeypatch.setattr(processing_page, "disk_warning", _unreachable)
    shown: list[str] = []
    monkeypatch.setattr(page, "show_error", lambda message, title="Starbash": shown.append(message))

    page.start_run()

    # A run that cannot reach its cache is not started, and the user is told why.
    assert started == []
    assert shown and "/gone/cache" in shown[0]
    assert page.caption_label.text().startswith("Cannot start the run:")


def test_processing_page_confirms_only_big_runs(qtbot, app_context, bus, monkeypatch):
    """Issue #27: the large-run confirm fires only above the threshold.

    The threshold is ``process.confirm_above_sessions`` (default 50): a small run is
    quick, so stopping it to ask is friction.
    """
    import starbash.ui.qt.pages.processing as processing_page
    from starbash.plan import SelectionSummary, TargetSummary
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    asked: list[str] = []
    monkeypatch.setattr(page, "_confirm_big_run", lambda message: asked.append(message) or True)

    def _summary(sessions: int) -> SelectionSummary:
        return SelectionSummary(
            targets=[TargetSummary(name="m42", sessions=sessions, frames=sessions)]
        )

    # At the threshold: no prompt at all.
    monkeypatch.setattr(processing_page, "summarise_selection", lambda sb: _summary(50))
    assert page._confirm_large_run() is True
    assert asked == []

    # Above it: one prompt, which says how big the run is.
    monkeypatch.setattr(processing_page, "summarise_selection", lambda sb: _summary(51))
    assert page._confirm_large_run() is True
    assert len(asked) == 1
    assert "51 sessions" in asked[0]

    # Declining is honoured.
    monkeypatch.setattr(page, "_confirm_big_run", lambda message: False)
    assert page._confirm_large_run() is False

    # A threshold of 0 turns the prompt off entirely.
    monkeypatch.setattr(page, "_confirm_big_run", lambda message: asked.append(message) or True)
    monkeypatch.setattr(processing_page, "confirm_above_sessions", lambda repo: 0)
    assert page._confirm_large_run() is True
    assert len(asked) == 1


def test_processing_page_start_run_respects_the_large_run_prompt(
    qtbot, app_context, bus, monkeypatch
):
    """Declining the large-run prompt must not start anything (issue #27)."""
    from starbash.ui.qt.pages.processing import ProcessingPage

    page = ProcessingPage(app_context, bus)
    qtbot.addWidget(page)

    started: list[object] = []
    monkeypatch.setattr(page, "start_job", lambda job, **kwargs: started.append(job))
    monkeypatch.setattr(page, "_confirm_large_run", lambda: False)

    page.start_run()

    assert started == []
    assert page.run_button.isEnabled() is True  # nothing started, so nothing changed


def test_process_job_hands_its_token_to_the_processing_run(monkeypatch):
    """The run itself gets the job's cancel token, so *Cancel* can stop it (issue #28)."""
    from starbash.cancel import CancelToken

    from starbash.ui.qt import jobs

    seen: dict[str, object] = {}

    class _FakeProcessing:
        def __init__(self, sb, cancel_token=None):
            seen["token"] = cancel_token

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def reindex_if_needed(self):
            pass

        def run_all_stages(self):
            return []

    class _FakeStarbash:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr("starbash.app.Starbash", _FakeStarbash)
    monkeypatch.setattr("starbash.processing.Processing", _FakeProcessing)

    token = CancelToken()
    jobs.process_job(lambda _message: None, token)

    assert seen["token"] is token


def test_the_session_columns_show_both_counts_and_a_local_start():
    """#38: Sessions must not hide finished frames, nor print a UTC stamp verbatim.

    The stored ``num_images`` counts finished stacks, and the stored ``start`` is UTC - so a
    late evening reads as the next day and two nights can look identical.
    """
    from starbash.ui.qt.models import SESSION_COLUMNS

    frames = next(column for column in SESSION_COLUMNS if column.header == "Frames")
    start = next(column for column in SESSION_COLUMNS if column.header == "Start")
    row = {
        "num_images": 340,
        "raw_frames": 318,
        "finished_frames": 22,
        "start": "2026-12-21T23:30:00+00:00",
    }

    assert frames.render(row) == "318 raw + 22 finished"
    # The date *and* the time, in the observer's time zone rather than the raw stamp.
    assert start.render(row).startswith("2026-12-")
    assert ":" in start.render(row)
    assert start.render(row) != row["start"]


def test_a_row_without_counts_falls_back_to_the_stored_number():
    """A row that never went through ``load_sessions`` still shows something sensible."""
    from starbash.ui.qt.models import SESSION_COLUMNS

    frames = next(column for column in SESSION_COLUMNS if column.header == "Frames")

    assert frames.render({"num_images": 7}) == "7"


def test_an_unparseable_start_is_shown_as_it_is():
    """Junk in the database must not blank the cell (or raise)."""
    from starbash import to_local_datetime
    from starbash.ui.qt.models import SESSION_COLUMNS

    start = next(column for column in SESSION_COLUMNS if column.header == "Start")

    assert to_local_datetime("not a date") is None
    assert start.render({"start": "not a date"}) == "not a date"
