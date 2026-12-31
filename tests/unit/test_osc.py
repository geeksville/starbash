"""Tests for the OSC recipe helpers."""

import logging
import os
from pathlib import Path
from unittest.mock import MagicMock

from starbash.recipes import osc


class TestTheStackStageDoesNotInvalidateItself:
    """``seqapplyreg`` rewrites the sequence that is this stage's own ``file_dep``.

    Siril stores the applied registration data in the sequence it is given, so after the
    stage ran that file was newer than the stacked picture doit compares it against - and
    the stage, with everything downstream, re-ran on every single run.  The fix bumps the
    sequence's mtime between the two halves of the script.
    """

    def _prepare(self, monkeypatch, tmp_path: Path):
        sequence = tmp_path / "r_Ha_bkg_pp_light_s80_.seq"
        sequence.write_text("I 1\n", encoding="utf-8")
        old = 1_600_000_000.0
        os.utime(sequence, (old, old))

        runs: list[str] = []
        seen_mtimes: list[float] = []

        def run(commands, **kwargs):
            runs.append(commands)
            seen_mtimes.append(sequence.stat().st_mtime)

        monkeypatch.setattr(osc.siril, "run", run)
        monkeypatch.setattr(osc, "logger", logging.getLogger("test"))
        monkeypatch.setattr(
            osc,
            "context",
            {
                "process_dir": str(tmp_path),
                "output": MagicMock(base=str(tmp_path)),
                "input": {"ha": MagicMock(short_paths=[sequence.name])},
                "parameters": MagicMock(),
            },
        )
        return sequence, runs, seen_mtimes

    def test_the_sequence_is_bumped_between_registering_and_stacking(self, monkeypatch, tmp_path):
        sequence, runs, seen_mtimes = self._prepare(monkeypatch, tmp_path)

        osc.make_stacked(["ha"], "Ha", "stacked_Ha", "Ha")

        assert len(runs) == 2, "the script must run as two halves, with the bump between"
        assert "seqapplyreg" in runs[0]
        # The command line, not the word: the first half still carries the comments that
        # explain why the stack consumes the applied sequence.
        assert "\n        stack r_" not in runs[0], "the stack must be in the second half"
        assert "\n        stack r_" in runs[1]
        # The point: the sequence was older than the stack when the first half ran, and
        # newer (bumped) by the time the second half did - so the picture it produced is
        # newer than the dependency doit compares it against.
        assert seen_mtimes[1] > seen_mtimes[0]
        assert sequence.stat().st_mtime > seen_mtimes[0]

    def test_the_frames_themselves_are_not_touched(self, monkeypatch, tmp_path):
        """Only the manifest is bumped: the data must keep its real mtime."""
        frame = tmp_path / "r_Ha_bkg_pp_light_s80_00001.fits"
        frame.write_text("", encoding="utf-8")
        old = 1_600_000_000.0
        os.utime(frame, (old, old))
        self._prepare(monkeypatch, tmp_path)

        osc.make_stacked(["ha"], "Ha", "stacked_Ha", "Ha")

        assert frame.stat().st_mtime == old

    def test_the_declared_merged_sequence_is_created_for_a_single_sequence(
        self, monkeypatch, tmp_path
    ):
        """The recipe declares ``r_all_<band>.seq``, but one sequence is never merged.

        Siril's ``merge`` needs two sequences, so nothing created that declared output for
        a single-session target - and a declared output that is never produced makes doit
        treat the task as out of date *forever*, which is why the stage re-stacked on
        every single run.  The applied sequence is copied to the declared name instead.
        """
        _, _, _ = self._prepare(monkeypatch, tmp_path)
        applied = tmp_path / "r_r_Ha_bkg_pp_light_s80_.seq"
        applied.write_text("I 1\n", encoding="utf-8")

        osc.make_stacked(["ha"], "Ha", "stacked_Ha", "ha")

        declared = tmp_path / "r_all_ha_.seq"
        assert declared.exists(), "the recipe's declared output was never created"
        assert declared.read_text(encoding="utf-8") == applied.read_text(encoding="utf-8")

    def test_the_simple_osc_path_also_runs_as_two_halves(self, monkeypatch, tmp_path):
        """``variant is None`` (the plain ``stack_osc`` stage) never builds a merge list.

        That path has no sequences to bump, so an unbound name there would break every
        non-duo target - which is exactly what basedpyright caught in the first version
        of this fix.
        """
        _, runs, _ = self._prepare(monkeypatch, tmp_path)

        osc.make_stacked(["in"], None, "stacked", "any")

        assert len(runs) == 2
        assert "\n        stack r_" in runs[1]
