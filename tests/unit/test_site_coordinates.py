"""Tests for scrubbing observer site coordinates (SITELAT/SITELONG) out of FITS output.

A precise ``SITELAT``/``SITELONG`` pair points at the observer's location, so every
FITS file Starbash writes (stacked frames, masters, final products, imported
stacks) has them rounded to the nearest whole degree.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

from starbash.doit import _sanitize_output_headers
from starbash.fits import (
    read_dimensions,
    round_site_coordinates,
    sanitize_site_coordinates,
)


def _write_fits(path: Path, **cards) -> Path:
    """Write a tiny FITS image with the given primary-header cards."""
    header = fits.Header()
    for key, value in cards.items():
        header[key] = value
    data = np.arange(16, dtype=np.float32).reshape(4, 4)
    fits.PrimaryHDU(data=data, header=header).writeto(path, overwrite=True)
    return path


def test_round_site_coordinates_rounds_values_and_keeps_comments():
    header = fits.Header()
    header["SITELAT"] = (37.5209711666667, "[deg] Observation site latitude")
    header["SITELONG"] = (-122.309140833333, "[deg] Observation site longitude")
    header["OBJECT"] = "M42"

    assert round_site_coordinates(header) is True

    assert header["SITELAT"] == 38.0
    assert header["SITELONG"] == -122.0
    assert header.comments["SITELAT"] == "[deg] Observation site latitude"
    assert header.comments["SITELONG"] == "[deg] Observation site longitude"
    # Unrelated cards are untouched.
    assert header["OBJECT"] == "M42"


def test_round_site_coordinates_noop_when_missing_or_already_rounded():
    header = fits.Header()
    header["OBJECT"] = "M42"
    assert round_site_coordinates(header) is False

    header["SITELAT"] = 38.0
    header["SITELONG"] = -122.0
    assert round_site_coordinates(header) is False


def test_round_site_coordinates_ignores_non_numeric_values():
    header = fits.Header()
    header["SITELAT"] = "37:31:15.5"
    assert round_site_coordinates(header) is False
    assert header["SITELAT"] == "37:31:15.5"


def test_round_site_coordinates_honours_decimal_precision():
    header = fits.Header()
    header["SITELAT"] = 37.5209711666667
    header["SITELONG"] = -122.309140833333

    assert round_site_coordinates(header, decimals=2) is True
    assert header["SITELAT"] == pytest.approx(37.52)
    assert header["SITELONG"] == pytest.approx(-122.31)


def test_sanitize_site_coordinates_rewrites_file_and_keeps_pixels(tmp_path):
    path = _write_fits(
        tmp_path / "stacked_Ha.fits",
        SITELAT=(37.5209711666667, "[deg] Observation site latitude"),
        SITELONG=(-122.309140833333, "[deg] Observation site longitude"),
        OBJECT="NGC 281",
    )

    assert sanitize_site_coordinates(path) is True

    header = fits.getheader(path)
    assert header["SITELAT"] == 38.0
    assert header["SITELONG"] == -122.0
    assert header["OBJECT"] == "NGC 281"
    # Only the header block was touched; the image data survives intact.
    assert read_dimensions(path) == (4, 4)


def test_sanitize_site_coordinates_returns_false_without_coordinates(tmp_path):
    path = _write_fits(tmp_path / "stacked_Ha.fits", OBJECT="M42")
    assert sanitize_site_coordinates(path) is False
    assert "SITELAT" not in fits.getheader(path)


def test_sanitize_output_headers_scrubs_every_fits_target(tmp_path):
    stacked = _write_fits(tmp_path / "stacked_Ha.fits", SITELAT=37.52, SITELONG=-122.31)
    final = _write_fits(tmp_path / "SHO.fits", SITELAT=12.6)
    non_fits = tmp_path / "notes.txt"
    non_fits.write_text("hello", encoding="utf-8")

    task = SimpleNamespace(targets=[str(stacked), str(final), str(non_fits)])
    _sanitize_output_headers(task)  # type: ignore[arg-type]

    assert fits.getheader(stacked)["SITELAT"] == 38.0
    assert fits.getheader(stacked)["SITELONG"] == -122.0
    assert fits.getheader(final)["SITELAT"] == 13.0
    assert non_fits.read_text(encoding="utf-8") == "hello"


def test_sanitize_output_headers_ignores_missing_targets(tmp_path):
    missing = tmp_path / "gone.fits"
    task = SimpleNamespace(targets=[str(missing)])
    # Must not raise even though the target does not exist.
    _sanitize_output_headers(task)  # type: ignore[arg-type]


def test_copy_channels_to_target_rounds_imported_site_coordinates(tmp_path):
    from starbash.importing import ImportedChannel, copy_channels_to_target

    source = _write_fits(tmp_path / "src_Ha.fits", SITELAT=37.52, SITELONG=-122.31)
    channel = ImportedChannel(
        channel="Ha",
        source=source,
        header={},
        filter="Ha",
        filter_meta="HaOiii",
    )

    paths, mapping = copy_channels_to_target([channel], tmp_path / "target")

    assert mapping == {"Ha": "stacked_Ha.fits"}
    copied = fits.getheader(paths[0])
    assert copied["SITELAT"] == 38.0
    assert copied["SITELONG"] == -122.0
    # The user's original source file is never modified.
    assert fits.getheader(source)["SITELAT"] == 37.52
