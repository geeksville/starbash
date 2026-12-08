"""Tests for the generated ``[about].summary`` in a processed target's ``about.toml``.

The summary is assembled by ``ProcessedTarget._generate_report()``.  A locally
stacked target knows its frames' exposure times, but an imported target (created
by ``sb import``) is a set of pre-stacked masters whose headers need not carry a
usable exposure time, so its summary must not assert a total-exposure figure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from starbash.processed_target import ProcessedTarget
from starbash.processing import Processing


def _session(num_images: int, exptime: float, *, filter: str = "Ha") -> dict[str, Any]:
    return {
        "id": 1,
        "start": "2026-10-29T22:00:00",
        "end": "2026-10-29T23:00:00",
        "num_images": num_images,
        "exptime": exptime,
        "filter": filter,
        "imagetyp": "light",
        "metadata": {"OBJECT": "NGC 281W"},
    }


def _generate(sb, name: str, session: dict[str, Any]) -> None:
    """Run a one-session target through the real report generation and close it."""
    with Processing(sb) as proc:
        proc.init_context()
        proc.sessions = [dict(session)]
        with ProcessedTarget(proc, name) as pt:
            pt.config_valid = True


def _summary(target_dir: Path) -> tuple[Any, str]:
    about: Any = ProcessedTarget.open(target_dir).about
    return about["about"], about["about"]["summary"]


def test_locally_stacked_summary_lists_total_exposure(
    setup_test_environment, mock_analytics, tmp_path
):
    """A local stack knows its exposure, so the summary reports the total."""
    from starbash.app import Starbash

    proc_dir = tmp_path / "processed"
    proc_dir.mkdir()
    with Starbash() as sb:
        sb.add_local_repo(str(proc_dir), repo_type="processed")
        # 10 x 90 s = 900 s = 0.25 hours.
        _generate(sb, "ngc281w", _session(num_images=10, exptime=90.0))

    about, summary = _summary(proc_dir / "ngc281w")
    assert about["imported"] is False
    assert "- **Sessions:** 1" in summary
    assert "- **Total exposure:** 0.25 hours" in summary
    assert "- **Filters used:** Ha" in summary
    assert "- **Observation dates:** 2026-10-29" in summary


def test_imported_summary_omits_total_exposure(setup_test_environment, mock_analytics, tmp_path):
    """An imported target has no guaranteed exposure time, so the line is dropped."""
    from starbash.app import Starbash

    proc_dir = tmp_path / "processed"
    proc_dir.mkdir()
    # Mark the target as imported, exactly as `sb import` writes about.toml.
    metadata = proc_dir / "ngc281w" / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "about.toml").write_text("[about]\nimported = true\n", encoding="utf-8")

    with Starbash() as sb:
        sb.add_local_repo(str(proc_dir), repo_type="processed")
        # A single master whose own EXPTIME (900 s) is *not* a dataset total.
        _generate(sb, "ngc281w", _session(num_images=1, exptime=900.0))

    about, summary = _summary(proc_dir / "ngc281w")
    assert about["imported"] is True
    assert "- **Total exposure:**" not in summary
    # The rest of the summary is unaffected by the omission.
    assert "- **Sessions:** 1" in summary
    assert "- **Filters used:** Ha" in summary
    assert "- **Observation dates:** 2026-10-29" in summary
