"""Unit tests for the FITS-header predicates in :mod:`starbash.fits`."""

from __future__ import annotations

from typing import Any

from starbash.fits import is_processed_frame


class TestIsProcessedFrame:
    """A frame a pipeline must never read back in as a light sub-frame (issue #37)."""

    def test_a_raw_sub_frame_is_not_processed(self) -> None:
        assert is_processed_frame({"NAXIS": 2, "BITPIX": 16}) is False

    def test_a_history_card_means_a_tool_has_touched_it(self) -> None:
        assert is_processed_frame({"NAXIS": 2, "HISTORY": "Siril processing"}) is True

    def test_a_stack_count_means_it_was_stacked(self) -> None:
        assert is_processed_frame({"NAXIS": 2, "STACKCNT": 120}) is True

    def test_a_cube_means_it_was_processed(self) -> None:
        """A third axis is how some tooling records time, not raw sub-frames."""
        assert is_processed_frame({"NAXIS": 3}) is True

    def test_an_unparsable_naxis_is_not_processed(self) -> None:
        header: dict[str, Any] = {"NAXIS": "not-a-number"}
        assert is_processed_frame(header) is False
