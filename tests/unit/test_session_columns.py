"""The Sessions table's *Start* and *Frames* columns (issue #38).

Kept out of ``test_gui.py`` on purpose: that module is appended to by unrelated work, and a whole
new module can never collide with it.
"""

import pytest

pytestmark = pytest.mark.gui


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
