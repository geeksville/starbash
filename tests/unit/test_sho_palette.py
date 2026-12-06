"""End-to-end checks for Siril's optional background-anchored SHO colour controls."""

import tomllib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

from starbash.doit import FileInfo
from starbash.fits import resolve_fits_variant
from starbash.tool import tools

RECIPE = Path(__file__).resolve().parents[2] / "starbash-recipes" / "palette" / "sho.toml"


def _channel(base: float, *, channel: str) -> np.ndarray:
    """Sky, shared/isolated emission regions and a white star.

    Patch layout (32x32):
    - [4:12, 4:12]   shared faint nebula (Ha + Sii + OIII)
    - [15:23, 15:23] shared brighter nebula (Ha + Sii + OIII)
    - [24:29, 4:9]   Ha-only patch
    - [24:29, 12:17] Sii-only patch
    - [24:29, 20:25] OIII-only patch
    - [2:5, 27:31]   star halo (sets P99 above nebula patches)
    - [-1, -1]       white star core (clamps at 1.0 in every channel)
    """
    pixels = np.full((32, 32), base, dtype=np.float32)
    pixels[4:12, 4:12] = base + 0.04
    pixels[15:23, 15:23] = base + 0.12
    if channel == "Ha":
        pixels[24:29, 4:9] = base + 0.10  # Ha-only
    elif channel == "Sii":
        pixels[24:29, 12:17] = base + 0.10  # Sii-only
    elif channel == "OIII":
        pixels[24:29, 20:25] = base + 0.10  # OIII-only
    pixels[0, 0] = 0.0
    pixels[-1, -1] = 10.0  # a white star: bright enough to clamp at 1 in the palette
    # A star halo above every nebula patch: the palette's P99 reference must
    # land above the features under test, or they would clip at 1.
    pixels[2:5, 27:31] = base + 0.5
    return pixels


def _run_sho(
    tmp_path: Path,
    green_strength: float = 1.0,
    blue_strength: float = 1.0,
    *,
    has_sii: bool,
    red_strength: float = 1.0,
    red_suppression: float = 0.0,
    green_suppression: float = 0.0,
    saturation: float = 1.0,
    ha_in_red: float = 0.25,
    sii_green_blend: float = 0.35,
) -> np.ndarray:
    tmp_path.mkdir(parents=True)
    with RECIPE.open("rb") as recipe:
        stage = tomllib.load(recipe)["stages"][0]
    defaults = {p["name"]: p["default"] for p in stage["parameters"]}
    # Defaults are recipe/user choices; each test explicitly sets its controls.
    assert {
        "ha_weight",
        "oiii_weight",
        "ha_in_red",
        "sii_green_blend",
        "red_strength",
        "green_strength",
        "blue_strength",
        "red_suppression",
        "green_suppression",
        "saturation",
        "signal_reference",
    } <= defaults.keys()
    inputs: dict[str, FileInfo] = {}
    for name, base in (("ha", 0.3), ("oiii", 0.08), ("sii", 0.12)):
        if name == "sii" and not has_sii:
            inputs[name] = FileInfo(image_rows=[])
            continue
        channel = {"ha": "Ha", "oiii": "OIII", "sii": "Sii"}[name]
        path = tmp_path / f"nx_bx_bk_crop_stacked_{channel}.fits"
        fits.PrimaryHDU(_channel(base, channel=channel)).writeto(path)
        inputs[name] = FileInfo(image_rows=[{"abspath": str(path), "path": path.name}])

    output = tmp_path / "SHO.fits"
    context = {
        "input": inputs,
        "output": FileInfo(image_rows=[{"abspath": str(output), "path": output.name}]),
        "parameters": SimpleNamespace(
            ha_weight=0.4,
            oiii_weight=0.6,
            ha_in_red=ha_in_red,
            sii_green_blend=sii_green_blend,
            red_strength=red_strength,
            green_strength=green_strength,
            blue_strength=blue_strength,
            red_suppression=red_suppression,
            green_suppression=green_suppression,
            saturation=saturation,
            signal_reference=0.1,
        ),
    }
    tools["siril"].run(stage["script"], context=context, cwd=str(tmp_path))
    return np.asarray(fits.getdata(output)).copy()


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_sho_boost_is_sky_anchored_and_white_preserving(tmp_path: Path, has_sii: bool) -> None:
    """Exercise the real recipe with Siril, not a duplicate numpy-only formula."""
    baseline = _run_sho(tmp_path / "neutral", 1.0, 1.0, has_sii=has_sii)
    raised = _run_sho(tmp_path / "boosted", 1.5, 2.0, has_sii=has_sii)

    np.testing.assert_allclose(raised[0], baseline[0], atol=1e-6)
    for index in (1, 2):
        old = baseline[index]
        new = raised[index]
        sky = float(np.median(old))
        # Pixels at or below the channel median, including the darkest pixel,
        # should not be brightened just to fix colour in the nebulosity.
        np.testing.assert_allclose(new[old <= sky], old[old <= sky], atol=1e-6)
        assert new[6, 6] > old[6, 6]
        assert new[19, 19] > old[19, 19]
        assert new.max() <= 1.0
        np.testing.assert_allclose(new[-1, -1], old[-1, -1], atol=1e-6)
    green_sky = float(np.median(baseline[1]))
    blue_sky = float(np.median(baseline[2]))
    green_relative_boost = (raised[1, 6, 6] - green_sky) / (baseline[1, 6, 6] - green_sky)
    blue_relative_boost = (raised[2, 6, 6] - blue_sky) / (baseline[2, 6, 6] - blue_sky)
    assert blue_relative_boost > green_relative_boost > 1


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_sho_blue_strength_does_not_change_green(tmp_path: Path, has_sii: bool) -> None:
    """A synthetic green blend must use OIII before its blue-only boost."""
    neutral = _run_sho(tmp_path / "neutral", 1.0, 1.0, has_sii=has_sii)
    blue_only = _run_sho(tmp_path / "blue-only", 1.0, 2.0, has_sii=has_sii)
    np.testing.assert_allclose(blue_only[:2], neutral[:2], atol=1e-6)
    assert blue_only[2, 6, 6] > neutral[2, 6, 6]


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_red_suppression_reduces_violet_without_dimming_red_only_nebula(
    tmp_path: Path, has_sii: bool
) -> None:
    """OIII-gated red suppression cools OIII cores without dimming Sii/Ha-only shells."""
    neutral = _run_sho(tmp_path / "neutral", 1.0, 2.0, has_sii=has_sii)
    softened = _run_sho(tmp_path / "softened", 1.0, 2.0, has_sii=has_sii, red_suppression=0.5)
    strongest = _run_sho(tmp_path / "strongest", 1.0, 2.0, has_sii=has_sii, red_suppression=1.0)

    # Red suppression must not touch green or blue (with green_suppression=0).
    np.testing.assert_array_equal(softened[1:], neutral[1:])
    np.testing.assert_array_equal(strongest[1:], neutral[1:])
    # Shared nebula (with OIII) drops its red progressively with strength.
    assert neutral[0, 6, 6] > softened[0, 6, 6] > strongest[0, 6, 6] >= 0
    assert neutral[0, 19, 19] > softened[0, 19, 19] > strongest[0, 19, 19]
    # Inspect Siril's saved companion mask: always equals boosted OIII so red
    # suppression never dims Sii+Ha golden shells.
    companion_path = resolve_fits_variant(tmp_path / "softened" / "SHO_Companion.fit")
    companion_data = fits.getdata(companion_path)
    assert companion_data is not None
    companion = np.asarray(companion_data)
    np.testing.assert_allclose(companion, neutral[2], atol=1e-6)
    # Sky, Ha-only patch (26, 6), and Sii-only patch (26, 14) have zero OIII so
    # their red channel stays untouched.
    np.testing.assert_allclose(softened[0, 2, 2], neutral[0, 2, 2], atol=1e-6)
    np.testing.assert_allclose(strongest[0, 26, 6], neutral[0, 26, 6], atol=1e-6)
    np.testing.assert_allclose(strongest[0, 26, 14], neutral[0, 26, 14], atol=1e-6)
    # White star cores must not turn blue or dark, even at maximum suppression.
    np.testing.assert_allclose(strongest[:, -1, -1], neutral[:, -1, -1], atol=1e-6)
    assert np.isfinite(strongest).all()
    assert 0 <= strongest.min() <= strongest.max() <= 1


def test_real_sii_maps_sii_to_golden_red_and_oiii_to_sky_blue(tmp_path: Path) -> None:
    """Hubble SHO with real Sii puts Sii-dominant shells in golden-orange, not neon green."""
    sho = _run_sho(
        tmp_path / "sho",
        green_strength=1.0,
        blue_strength=1.0,
        has_sii=True,
        red_suppression=0.5,
        green_suppression=1.0,
    )
    # Sii-only shell (26, 14): R > G > B (warm golden-orange, never green-dominant).
    r_sii, g_sii, b_sii = sho[:, 26, 14]
    assert r_sii > g_sii > b_sii
    assert b_sii == pytest.approx(0.0, abs=1e-6)

    # OIII-only core (26, 22): B > G > R (sky-blue, never purple).
    r_oiii, g_oiii, b_oiii = sho[:, 26, 22]
    assert b_oiii > g_oiii > r_oiii
    assert r_oiii == pytest.approx(0.0, abs=1e-6)

    # Ha-only patch (26, 6): green suppression prevents a neon-green cast (G <= (R+B)/2).
    r_ha, g_ha, b_ha = sho[:, 26, 6]
    assert g_ha <= 0.5 * (r_ha + b_ha) + 1e-6
    assert r_ha > 0

    # White star core stays pure white (1, 1, 1) and sky stays (0, 0, 0).
    np.testing.assert_allclose(sho[:, -1, -1], [1.0, 1.0, 1.0], atol=1e-6)
    np.testing.assert_allclose(sho[:, 2, 2], [0.0, 0.0, 0.0], atol=1e-6)


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_green_suppression_caps_excess_green_without_altering_red_or_blue(
    tmp_path: Path, has_sii: bool
) -> None:
    """Average-neutral green suppression touches only G and leaves R, B, sky and stars intact."""
    unsuppressed = _run_sho(
        tmp_path / "unsup",
        green_strength=1.5,
        blue_strength=1.0,
        has_sii=has_sii,
        red_suppression=0.5,
        green_suppression=0.0,
    )
    suppressed = _run_sho(
        tmp_path / "sup",
        green_strength=1.5,
        blue_strength=1.0,
        has_sii=has_sii,
        red_suppression=0.5,
        green_suppression=1.0,
    )
    # R and B must be bit-for-bit identical.
    np.testing.assert_allclose(suppressed[0], unsuppressed[0], atol=1e-6)
    np.testing.assert_allclose(suppressed[2], unsuppressed[2], atol=1e-6)
    # Nowhere in the frame may G exceed (R + B) / 2 at full suppression.
    avg_rb = 0.5 * (suppressed[0] + suppressed[2])
    assert float((suppressed[1] - avg_rb).max()) <= 1e-6
    # Where green originally exceeded (R+B)/2 (the Ha-only patch), G was reduced.
    assert suppressed[1, 26, 6] < unsuppressed[1, 26, 6]
    # Sky and white star core stay identical.
    np.testing.assert_allclose(suppressed[:, 2, 2], unsuppressed[:, 2, 2], atol=1e-6)
    np.testing.assert_allclose(suppressed[:, -1, -1], [1.0, 1.0, 1.0], atol=1e-6)


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_sho_red_strength_boosts_red_only_and_preserves_sky_and_white(
    tmp_path: Path, has_sii: bool
) -> None:
    """red_strength lifts above-sky red without touching G/B, sky, or white stars."""
    neutral = _run_sho(tmp_path / "neutral", 1.0, 1.0, has_sii=has_sii, red_strength=1.0)
    boosted = _run_sho(tmp_path / "boosted", 1.0, 1.0, has_sii=has_sii, red_strength=1.6)
    np.testing.assert_allclose(boosted[1:], neutral[1:], atol=1e-6)
    assert boosted[0, 6, 6] > neutral[0, 6, 6]
    assert boosted[0, 19, 19] > neutral[0, 19, 19]
    np.testing.assert_allclose(boosted[0, 2, 2], neutral[0, 2, 2], atol=1e-6)
    np.testing.assert_allclose(boosted[:, -1, -1], [1.0, 1.0, 1.0], atol=1e-6)


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_sho_saturation_tones_down_chroma_while_preserving_sky_and_white(
    tmp_path: Path, has_sii: bool
) -> None:
    """saturation < 1 softens color intensity while leaving sky, white stars, and R/B ordering intact."""
    full = _run_sho(
        tmp_path / "full",
        1.05,
        1.1,
        has_sii=has_sii,
        red_strength=1.15,
        red_suppression=0.5,
        green_suppression=0.95,
        saturation=1.0,
    )
    soft = _run_sho(
        tmp_path / "soft",
        1.05,
        1.1,
        has_sii=has_sii,
        red_strength=1.15,
        red_suppression=0.5,
        green_suppression=0.95,
        saturation=0.75,
    )
    # Sky and white star core stay unchanged.
    np.testing.assert_allclose(soft[:, 2, 2], [0.0, 0.0, 0.0], atol=1e-6)
    np.testing.assert_allclose(soft[:, -1, -1], [1.0, 1.0, 1.0], atol=1e-6)
    # Channel spread (chroma = max - min) is strictly smaller in both colored patches.
    full_chroma = float(full[:, 26, 22].max() - full[:, 26, 22].min())
    soft_chroma = float(soft[:, 26, 22].max() - soft[:, 26, 22].min())
    assert soft_chroma == pytest.approx(0.75 * full_chroma, abs=1e-4)
    assert soft[2, 26, 22] > soft[1, 26, 22] > soft[0, 26, 22]


def _run_sho_with_low_sky(
    tmp_path: Path,
    *,
    has_sii: bool,
    red_suppression: float,
    ha_patch: float = 0.70,
    oiii_patch: float = 0.30,
    base: float = 0.01,
) -> np.ndarray:
    """Like _run_sho, but on sky-like bases so signal excess over sky floor is
    the dominant term (the regime the actual palette operates in)."""
    tmp_path.mkdir(parents=True)
    with RECIPE.open("rb") as recipe:
        stage = tomllib.load(recipe)["stages"][0]
    inputs: dict[str, FileInfo] = {}
    for name, above in (("ha", ha_patch), ("oiii", oiii_patch), ("sii", ha_patch)):
        if name == "sii" and not has_sii:
            inputs[name] = FileInfo(image_rows=[])
            continue
        pixels = np.full((32, 32), base, dtype=np.float32)
        pixels[4:12, 4:12] = base + above  # shared bright patch
        if name in ("ha", "sii"):
            pixels[24:29, 4:9] = base + ha_patch  # red-only patch, OIII is zero
        pixels[0, 0] = 0.0
        pixels[-1, -1] = 10.0  # white star: clamps to 1 under the normalization
        # Star halo above the test patch, so the P99 reference does not clip it.
        pixels[25:29, 25:29] = base + 0.8
        suffix = {"ha": "Ha", "oiii": "OIII", "sii": "Sii"}[name]
        path = tmp_path / f"nx_bx_bk_crop_stacked_{suffix}.fits"
        fits.PrimaryHDU(pixels).writeto(path)
        inputs[name] = FileInfo(image_rows=[{"abspath": str(path), "path": path.name}])

    output = tmp_path / "SHO.fits"
    context = {
        "input": inputs,
        "output": FileInfo(image_rows=[{"abspath": str(output), "path": output.name}]),
        "parameters": SimpleNamespace(
            ha_weight=0.4,
            oiii_weight=0.6,
            ha_in_red=0.25,
            sii_green_blend=0.35,
            red_strength=1.15,
            green_strength=1.05,
            blue_strength=4.0,
            red_suppression=red_suppression,
            green_suppression=1.0,
            saturation=1.0,
            signal_reference=0.1,
        ),
    }
    tools["siril"].run(stage["script"], context=context, cwd=str(tmp_path))
    return np.asarray(fits.getdata(output)).copy()


@pytest.mark.parametrize("has_sii", [True, False], ids=["real-sii", "synthetic-green"])
def test_red_suppression_turns_bright_ha_patches_blue(tmp_path: Path, has_sii: bool) -> None:
    """A bright Ha patch with strong boosted blue loses its red at full strength.

    The old ``(1 - Ha)`` star mask throttled exactly this regime: the brighter
    Ha was, the less the companion could suppress it.  The all-channel
    ``(1 - min(R, G, B))`` mask only shields pixels bright in *every* channel,
    so Ha-bright/blue-bright cloudy regions can finally go blue.
    """
    neutral = _run_sho_with_low_sky(tmp_path / "neutral", has_sii=has_sii, red_suppression=0.0)
    half = _run_sho_with_low_sky(tmp_path / "half", has_sii=has_sii, red_suppression=0.5)
    strong = _run_sho_with_low_sky(tmp_path / "strong", has_sii=has_sii, red_suppression=1.0)

    pixel = (4 + (12 - 4) // 2, 4 + (12 - 4) // 2)
    # Red drops monotonically with strength and falls below the boosted blue.
    assert neutral[0, *pixel] > half[0, *pixel] > strong[0, *pixel] >= 0
    assert strong[0, *pixel] < strong[2, *pixel]
    assert np.isfinite(strong).all()
    assert 0 <= strong.min() <= strong.max() <= 1
    # The sky, the Ha-only patch (no companion) and the white corner stay put.
    np.testing.assert_allclose(strong[0, 2, 2], neutral[0, 2, 2], atol=1e-6)
    np.testing.assert_allclose(strong[0, 0, 0], neutral[0, 0, 0], atol=1e-6)
    np.testing.assert_allclose(strong[0, 26, 6], neutral[0, 26, 6], atol=1e-6)
    np.testing.assert_allclose(strong[:, -1, -1], neutral[:, -1, -1], atol=1e-6)
