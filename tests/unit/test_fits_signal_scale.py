"""Unit tests for FITS palette-channel statistics."""

from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from starbash.fits import signal_scale, sky_floor, starmask_compression


def _write(path: Path, data: np.ndarray) -> None:
    fits.PrimaryHDU(data.astype(np.float32)).writeto(path)


def test_signal_scale_is_inverse_of_p99_minus_sky_floor(tmp_path: Path) -> None:
    source = tmp_path / "oiii.fits"
    data = np.full((64, 64), 1e-3, dtype=np.float32)
    data[10:20, 10:20] = 1.4e-3
    data[5, 5] = 4.0  # a hot star: must not pin the reference
    _write(source, data)
    expected = 1.0 / (np.percentile(data, 99) - np.median(data))
    assert sky_floor(source) == pytest.approx(1e-3)
    assert signal_scale(source) == pytest.approx(expected)


def test_sky_floor_preserves_faint_nebula_on_nebula_filled_frame(tmp_path: Path) -> None:
    """When >50% of the frame is nebula, sky_floor finds the dark dust/sky tiles."""
    source = tmp_path / "nebula_filled.fits"
    # 75% of the frame is filled with extended nebula at 0.0020..0.0040;
    # only a dark dust lane (~20% of interior tiles) sits at 0.0010.
    data = np.full((128, 128), 0.0025, dtype=np.float32)
    data[16:112, 16:40] = 0.0010  # dark dust lane (interior tiles)
    data[80:112, 80:112] = 0.0040  # bright core
    data[0, 0] = 0.0  # single dead border pixel: must not pull floor to 0
    _write(source, data)

    floor = sky_floor(source)
    assert floor == pytest.approx(0.0010)
    assert floor < float(np.median(data))
    expected_scale = 1.0 / (float(np.percentile(data, 99)) - floor)
    assert signal_scale(source) == pytest.approx(expected_scale)


def test_sky_floor_ignores_thin_dark_border_artifact(tmp_path: Path) -> None:
    """A thin dark registration border at the frame edge must not drag sky_floor down."""
    source = tmp_path / "bordered.fits"
    data = np.full((128, 128), 0.0020, dtype=np.float32)
    data[:4, :] = 0.0
    data[:, -4:] = 0.0
    data[40:60, 40:60] = 0.0050
    _write(source, data)
    assert sky_floor(source) == pytest.approx(0.0020)


def test_sky_anchored_normalization_ignores_star_max(tmp_path: Path) -> None:
    """The reference comes from the P99, not the star-pinned global max."""
    source = tmp_path / "star.fits"
    base = np.full((128, 128), 0.002, dtype=np.float32)
    base[4:36, 4:36] = 0.004  # a large star halo: this is where P99 lands
    base[3, 3] = 5.0  # one huge saturated star core
    _write(source, base)
    scale = signal_scale(source)
    # (x - sky_floor) * scale maps the P99 onto 1; the star core shoots far beyond
    # 1 and is clamped by the palette's min(..., 1).
    assert (np.percentile(base, 99) - sky_floor(source)) * scale == pytest.approx(1.0)
    assert base[3, 3] * scale > 1.0


def test_signal_scale_rejects_integer_images(tmp_path: Path) -> None:
    source = tmp_path / "int.fits"
    fits.PrimaryHDU(np.zeros((8, 8), dtype=np.int32)).writeto(source)
    with pytest.raises(ValueError, match="floating-point"):
        signal_scale(source)
    with pytest.raises(ValueError, match="floating-point"):
        sky_floor(source)


def test_signal_scale_rejects_non_finite_images(tmp_path: Path) -> None:
    source = tmp_path / "nan.fits"
    _write(source, np.array([[0.0, 1.0, np.nan, 2.0]], dtype=np.float32))
    with pytest.raises(ValueError, match="non-finite"):
        signal_scale(source)
    with pytest.raises(ValueError, match="non-finite"):
        sky_floor(source)


def test_signal_scale_rejects_constant_images(tmp_path: Path) -> None:
    source = tmp_path / "flat.fits"
    _write(source, np.full((8, 8), 0.5, dtype=np.float32))
    with pytest.raises(ValueError, match="no above-sky signal"):
        signal_scale(source)


def test_starmask_compression_is_identity_for_linear_starmask(tmp_path: Path) -> None:
    """HOO/broadband starmasks whose p99.9 <= target get k == 1.0 (unchanged)."""
    source = tmp_path / "starmask_hoo.fits"
    mask = np.zeros((3, 64, 64), dtype=np.float32)
    mask[:, 10, 10] = 1.0  # one bright star core
    mask[:, 20:22, 20:22] = 0.001  # faint linear star halo (p99.9 <= 0.0025)
    _write(source, mask)
    assert starmask_compression(source) == pytest.approx(1.0)


def test_starmask_compression_maps_bright_sho_halos_to_target(tmp_path: Path) -> None:
    """A bright P99-scaled SHO starmask gets k > 1 mapping its p99.9 to target."""
    source = tmp_path / "starmask_sho.fits"
    mask = np.zeros((3, 100, 100), dtype=np.float32)
    # 0.2% of pixels (20 pixels) carry bright bloated halos at 0.5, plus a saturated core.
    mask[:, 10:14, 10:15] = 0.5
    mask[:, 12, 12] = 1.0
    _write(source, mask)
    target = 0.0025
    k = starmask_compression(source, target=target)
    assert k > 100.0
    # Applying x / (x + k * (1 - x)) maps 0.5 -> target and keeps 0 -> 0, 1 -> 1.
    assert 0.5 / (0.5 + k * (1.0 - 0.5)) == pytest.approx(target, rel=1e-4)
    assert 1.0 / (1.0 + k * 0.0) == pytest.approx(1.0)


def test_starmask_compression_rejects_invalid_fits(tmp_path: Path) -> None:
    int_path = tmp_path / "int.fits"
    fits.PrimaryHDU(np.zeros((8, 8), dtype=np.int32)).writeto(int_path)
    with pytest.raises(ValueError, match="floating-point"):
        starmask_compression(int_path)

    nan_path = tmp_path / "nan.fits"
    _write(nan_path, np.array([[0.0, np.nan]], dtype=np.float32))
    with pytest.raises(ValueError, match="non-finite"):
        starmask_compression(nan_path)
