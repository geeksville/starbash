"""Unit tests for :mod:`starbash.plan` — "what would a run do?" (issue #27)."""

from __future__ import annotations

from pathlib import Path

import pytest

from starbash import events
from starbash.app import Starbash
from starbash.plan import (
    DiskEstimate,
    check_disk_space,
    disk_warning,
    estimate_run_bytes,
    summarise_selection,
)


def _fits(
    repo_dir: Path,
    name: str,
    *,
    imagetyp: str,
    target: str,
    filter_name: str = "Ha",
    planes: int | None = None,
    telescope: str = "rig-one",
) -> None:
    """Write one tiny FITS frame into ``repo_dir`` (``planes`` = an RGB cube)."""
    import numpy as np
    from astropy.io import fits as astropy_fits

    data = np.zeros((planes, 4, 3)) if planes else np.zeros((4, 3))
    hdu = astropy_fits.PrimaryHDU(data=data)
    hdu.header["DATE-OBS"] = "2025-01-01T20:00:00"
    hdu.header["IMAGETYP"] = imagetyp
    hdu.header["FILTER"] = filter_name
    hdu.header["OBJECT"] = target
    hdu.header["TELESCOP"] = telescope
    hdu.header["EXPTIME"] = 120.0
    astropy_fits.HDUList([hdu]).writeto(repo_dir / name, overwrite=True)


def _light_repo(tmp_path: Path, name: str, target: str, frames: int) -> str:
    """A repo holding ``frames`` light frames of one target, on one night."""
    repo_dir = tmp_path / name
    repo_dir.mkdir()
    for i in range(frames):
        _fits(repo_dir, f"light{i}.fit", imagetyp="Light", target=target)
    return str(repo_dir)


class TestSummariseSelection:
    """The one-line answer to "what will this run process?"."""

    def test_counts_sessions_and_frames_per_target(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            app.add_local_repo(_light_repo(setup_test_environment["tmp_path"], "m42", "M42", 3))
            summary = summarise_selection(app)

            assert [target.name for target in summary.targets] == ["m42"]
            assert summary.sessions == 1
            assert summary.frames == 3
            assert summary.is_empty is False
            assert summary.describe() == "Will process: m42 (1 session, 3 frames)"

    def test_empty_selection_says_so(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            summary = summarise_selection(app)

            assert summary.is_empty is True
            assert summary.describe().startswith("Nothing to process")

    def test_singular_frames_are_not_pluralised(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            app.add_local_repo(_light_repo(setup_test_environment["tmp_path"], "m42", "M42", 1))
            summary = summarise_selection(app)

            assert summary.describe() == "Will process: m42 (1 session, 1 frame)"

    def test_non_light_frames_do_not_count(self, setup_test_environment, mock_analytics):
        """A run only stacks light frames, so calibration frames are not work."""
        tmp_path = setup_test_environment["tmp_path"]
        repo_dir = tmp_path / "mixed"
        repo_dir.mkdir()
        _fits(repo_dir, "light0.fit", imagetyp="Light", target="M42")
        _fits(repo_dir, "light1.fit", imagetyp="Light", target="M42")
        _fits(repo_dir, "dark0.fit", imagetyp="Dark", target="M42")

        with Starbash() as app:
            app.add_local_repo(str(repo_dir))
            summary = summarise_selection(app)

            assert summary.sessions == 1
            assert summary.frames == 2

    def test_targets_keep_first_seen_order(self, setup_test_environment, mock_analytics):
        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            app.add_local_repo(_light_repo(tmp_path, "a", "M42", 1))
            app.add_local_repo(_light_repo(tmp_path, "b", "NGC7000", 1))
            summary = summarise_selection(app)

            assert [target.name for target in summary.targets] == ["m42", "ngc7000"]

    def test_long_lists_are_truncated(self, setup_test_environment, mock_analytics):
        """A one-line summary must stay one line, however many targets there are."""
        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            for i in range(5):
                app.add_local_repo(_light_repo(tmp_path, f"t{i}", f"M{i}", 1))
            summary = summarise_selection(app)

            text = summary.describe()
            assert len(summary.targets) == 5
            assert "m0" in text
            assert "and 2 more targets" in text
            # Only the first three are named.
            assert "m3" not in text

    def test_an_empty_object_is_ignored(self, setup_test_environment, mock_analytics):
        """``run_all_stages`` skips sessions with no OBJECT; so does the summary."""
        repo_dir = setup_test_environment["tmp_path"] / "noobject"
        repo_dir.mkdir()
        _fits(repo_dir, "light0.fit", imagetyp="Light", target="")

        with Starbash() as app:
            app.add_local_repo(str(repo_dir))
            summary = summarise_selection(app)

            assert summary.is_empty is True


class TestEstimateRunBytes:
    """A rough "will this fit?" size for the current selection (issue #27)."""

    def test_zero_when_nothing_is_selected(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            assert estimate_run_bytes(app) == 0

    def test_scales_with_the_frame_count(self, setup_test_environment, mock_analytics):
        """The estimate is proportional to what is selected, not a fixed number."""
        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            app.add_local_repo(_light_repo(tmp_path, "two", "M42", 2))
            app.add_local_repo(_light_repo(tmp_path, "four", "NGC7000", 4))

            app.selection.set_targets(["m42"])
            two = estimate_run_bytes(app)
            app.selection.set_targets(["ngc7000"])
            four = estimate_run_bytes(app)
            app.selection.set_targets(["m42", "ngc7000"])
            both = estimate_run_bytes(app)

            assert two > 0
            assert four == 2 * two
            assert both == two + four

    def test_a_processed_cube_does_not_size_a_session(self, setup_test_environment, mock_analytics):
        """A cube is a processed product, so it is not a frame the run will stack.

        The pipeline already skips ``NAXIS`` > 2 frames as light inputs (Siril's
        stacks are RGB cubes; DwarfLab tooling records time as a third axis), so the
        estimate must skip them too, or a finished file inflates the run (issue #37).
        Plane *counting* is covered by :class:`TestFrameBytes`.
        """
        tmp_path = setup_test_environment["tmp_path"]
        mono_dir = tmp_path / "mono"
        mono_dir.mkdir()
        _fits(mono_dir, "light0.fit", imagetyp="Light", target="Mono")

        cube_dir = tmp_path / "cube"
        cube_dir.mkdir()
        _fits(cube_dir, "light0.fit", imagetyp="Light", target="Cube", planes=3)

        with Starbash() as app:
            app.add_local_repo(str(mono_dir))
            app.add_local_repo(str(cube_dir))

            app.selection.set_targets(["mono"])
            mono = estimate_run_bytes(app)
            app.selection.set_targets(["cube"])
            cube = estimate_run_bytes(app)

            assert mono > 0
            # Nothing raw to size the session from, so there is no work to size.
            assert cube == 0


class TestFrameBytes:
    """The per-frame size formula, from the stored NAXIS/BITPIX headers."""

    def test_planes_multiply_the_frame_size(self) -> None:
        from starbash.plan import _frame_bytes

        mono = _frame_bytes({"NAXIS1": 100, "NAXIS2": 50, "BITPIX": 16})
        rgb = _frame_bytes({"NAXIS1": 100, "NAXIS2": 50, "BITPIX": 16, "NAXIS3": 3})

        assert mono > 0
        assert rgb == 3 * mono

    def test_missing_dimensions_size_nothing(self) -> None:
        from starbash.plan import _frame_bytes

        assert _frame_bytes({"BITPIX": 16}) == 0


class TestDiskSpace:
    """The before-the-run space check (issue #27) - a warning, never a gate."""

    def test_a_small_run_reports_the_free_space(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            estimate = check_disk_space(app, needed_bytes=1024)

            assert estimate is not None
            assert estimate.free_bytes > 0
            assert estimate.short is False
            assert estimate.describe().startswith("Estimated disk use")

    def test_a_need_bigger_than_the_disk_is_short(self, setup_test_environment, mock_analytics):
        with Starbash() as app:
            estimate = check_disk_space(app, needed_bytes=10**18)

            assert estimate is not None
            assert estimate.short is True
            assert estimate.describe().startswith("Low disk space")

    def test_no_warning_when_there_is_room(self, setup_test_environment, mock_analytics):
        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            app.add_local_repo(_light_repo(tmp_path, "m42", "M42", 2))
            assert disk_warning(app) is None

    def test_a_warning_when_the_need_exceeds_the_free(
        self, setup_test_environment, mock_analytics, monkeypatch
    ):
        """The wiring: a huge estimate against a real (small) free space warns."""
        import starbash.plan as plan_module

        monkeypatch.setattr(plan_module, "estimate_run_bytes", lambda sb, sessions=None: 10**18)
        with Starbash() as app:
            warning = disk_warning(app)

            assert warning is not None
            assert warning.short is True


class TestDiskWarningEvent:
    """``Processing`` announces the warning on the bus so every front end sees it."""

    def test_publishes_a_warning_when_short(
        self, setup_test_environment, mock_analytics, monkeypatch
    ):
        import starbash.processing as processing_module
        from starbash.processing import Processing

        published: list[tuple[str, dict | None]] = []
        monkeypatch.setattr(
            events, "publish", lambda kind, data=None: published.append((kind, data))
        )
        monkeypatch.setattr(
            processing_module,
            "disk_warning",
            lambda sb, sessions=None: DiskEstimate(
                needed_bytes=10**12, free_bytes=1, path=Path("/tmp")
            ),
        )

        with Starbash() as app:
            Processing(app)._publish_disk_warning(app.search_session())

        warnings = [data for kind, data in published if kind == events.EVENT_DISK_WARNING]
        assert len(warnings) == 1
        assert warnings[0] is not None
        assert str(warnings[0]["message"]).startswith("Low disk space")

    def test_says_nothing_when_there_is_room(
        self, setup_test_environment, mock_analytics, monkeypatch
    ):
        import starbash.processing as processing_module
        from starbash.processing import Processing

        published: list[str] = []
        monkeypatch.setattr(events, "publish", lambda kind, data=None: published.append(kind))
        monkeypatch.setattr(processing_module, "disk_warning", lambda sb, sessions=None: None)

        with Starbash() as app:
            Processing(app)._publish_disk_warning(app.search_session())

        assert events.EVENT_DISK_WARNING not in published


class TestPlanTarget:
    """Issue #27: what a run of one target would do, without running it."""

    def _processed_repo(self, tmp_path: Path) -> str:
        repo_dir = tmp_path / "processed"
        repo_dir.mkdir()
        return str(repo_dir)

    def test_plans_an_unprocessed_target(self, setup_test_environment, mock_analytics):
        from starbash.processing import plan_target

        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            app.add_local_repo(_light_repo(tmp_path, "m42", "M42", 2))
            app.add_local_repo(self._processed_repo(tmp_path), repo_type="processed")

            plan = plan_target(app, "M42")

            assert plan.target == "m42"
            assert plan.path
            # Planning materializes the config the Targets screen edits.
            assert (Path(plan.path) / ".starbash" / "main.toml").exists()
            assert plan.stages  # the recipe catalog's stages were written
            assert plan.sessions == 1
            assert plan.frames == 2
            assert plan.processed is False  # planned, not run

    def test_a_planned_target_is_still_not_processed(self, setup_test_environment, mock_analytics):
        """The whole point of the marker: planning must not fake a run (issue #27)."""
        from starbash.processing import plan_target
        from starbash.ui.qt.services import load_targets

        tmp_path = setup_test_environment["tmp_path"]
        with Starbash() as app:
            app.add_local_repo(_light_repo(tmp_path, "m42", "M42", 1))
            app.add_local_repo(self._processed_repo(tmp_path), repo_type="processed")

            before = {row["target"]: row for row in load_targets(app)}
            assert before["m42"]["processed"] is False
            assert before["m42"]["label"] == "m42 (not yet processed)"

            plan_target(app, "m42")

            after = {row["target"]: row for row in load_targets(app)}
            assert after["m42"]["processed"] is False
            assert after["m42"]["label"] == "m42 (not yet processed)"
            # ... but it now has a directory, so its options are readable.
            assert after["m42"]["path"] == plan_target(app, "m42").path


#: A gigabyte, for the issue-#37 disk-space arithmetic.
_GB = 1024**3


def _fake_disk_usage(
    monkeypatch: pytest.MonkeyPatch, free_by_text: dict[str, int], default: int = 10**12
) -> None:
    """Make ``shutil.disk_usage`` report per-directory free space (issue #37).

    The volumes are told apart by a substring of their path, so a test can put the
    cache and an output repo on drives with different free space.
    """
    import types

    import starbash.plan as plan_module

    def fake(path: object) -> object:
        for needle, free in free_by_text.items():
            if needle in str(path):
                return types.SimpleNamespace(free=free)
        return types.SimpleNamespace(free=default)

    monkeypatch.setattr(plan_module.shutil, "disk_usage", fake)


class TestDiskSpacePerVolume:
    """Issue #37: each volume is compared with the bytes that actually land on it."""

    def _add_processed_repo(self, app: Starbash, tmp_path: Path) -> Path:
        output = tmp_path / "processed"
        output.mkdir(exist_ok=True)
        app.add_local_repo(str(output), repo_type="processed")
        return output

    def test_a_short_cache_is_checked_against_the_whole_estimate(
        self, setup_test_environment, mock_analytics, monkeypatch
    ):
        """The work cache holds the whole working set, so that is what it needs."""
        from starbash.paths import get_user_cache_dir

        with Starbash() as app:
            self._add_processed_repo(app, setup_test_environment["tmp_path"])
            # A roomy output drive, but only 10 GB free where the work happens.
            _fake_disk_usage(monkeypatch, {"processed": 1000 * _GB}, default=10 * _GB)

            estimate = check_disk_space(app, needed_bytes=44 * _GB)

            assert estimate is not None
            assert estimate.path == get_user_cache_dir()
            assert estimate.needed_bytes == 44 * _GB
            assert estimate.short is True

    def test_an_output_drive_is_only_charged_the_finished_products(
        self, setup_test_environment, mock_analytics, monkeypatch
    ):
        """The issue's layout: 156 GB free on the cache drive, 41.9 GB on the output
        drive, a 44.7 GB run -- and *no* warning, because only the products (a small
        fraction of the working set) land on the output drive."""
        import starbash.plan as plan_module

        with Starbash() as app:
            output = self._add_processed_repo(app, setup_test_environment["tmp_path"])
            monkeypatch.setattr(
                plan_module, "estimate_run_bytes", lambda sb, sessions=None: int(44.7 * _GB)
            )
            _fake_disk_usage(monkeypatch, {"processed": int(41.9 * _GB)}, default=156 * _GB)

            assert disk_warning(app) is None

            # And the estimate still sees the drive, just at its own, smaller need.
            estimate = check_disk_space(app, needed_bytes=int(44.7 * _GB))
            assert estimate is not None
            assert estimate.path == output
            assert estimate.needed_bytes < int(44.7 * _GB)
            assert estimate.short is False


class TestEstimateRunBytesSizesRawFrames:
    """Issue #37: a finished file in the light folder must not size the session."""

    def test_a_processed_reference_does_not_inflate_the_estimate(
        self, setup_test_environment, mock_analytics
    ):
        tmp_path = setup_test_environment["tmp_path"]
        # The session's representative is the first frame indexed, so make that a
        # processed 32-bit RGB cube -- a finished product sitting in a light folder.
        finished = tmp_path / "with-finished"
        finished.mkdir()
        _fits(finished, "finished.fit", imagetyp="Light", target="M42", planes=3)

        # The raw sub-frames that join the same session, and that a run would stack.
        raw = tmp_path / "with-finished-raw"
        raw.mkdir()
        _fits(raw, "light0.fit", imagetyp="Light", target="M42")
        _fits(raw, "light1.fit", imagetyp="Light", target="M42")

        # The same two raw frames on their own rig: a separate, all-raw session.
        control = tmp_path / "control"
        control.mkdir()
        _fits(control, "light0.fit", imagetyp="Light", target="NGC7000", telescope="rig-two")
        _fits(control, "light1.fit", imagetyp="Light", target="NGC7000", telescope="rig-two")

        with Starbash() as app:
            app.add_local_repo(str(finished))
            app.add_local_repo(str(raw))
            app.add_local_repo(str(control))

            app.selection.set_targets(["m42"])
            mixed = estimate_run_bytes(app)
            app.selection.set_targets(["ngc7000"])
            reference = estimate_run_bytes(app)

            assert mixed > 0
            # Sized from its two raw frames, not from the finished cube: the finished
            # file contributes nothing.
            assert mixed == reference


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
