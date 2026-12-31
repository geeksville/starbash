"""The VeraLux stretch no longer flattens bright extended objects (issue #31).

The reporter measured a 19x19 pixel box on M51's core: 40% of it came out at pure
white even though the stack's brightest core pixel is only about 5% of full scale, and
0% clipped when the last scaling step was skipped.

The math is loaded **out of the shipped script** (AST-selected definitions, no PyQt or
sirilpy needed) so this test cannot drift from the recipe that actually runs.  The
script is fetched live from the ``siril-scripts`` repo, so these definitions are the
production code, not a copy of it.
"""

import ast
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

SCRIPT = (
    Path(__file__).parents[2] / "siril-scripts" / "processing" / "VeraLux_HyperMetric_Stretch.py"
)
TOML = SCRIPT.with_suffix(".toml")
MERGE_STARS = Path(__file__).parents[2] / "starbash-recipes" / "post" / "merge_stars.toml"

#: The definitions the tests below drive.  A rename in the script must fail loudly here
#: rather than silently skipping (the point is to test the shipped code).
_FUNCTIONS = (
    "soft_shoulder",
    "adaptive_output_scaling",
    "apply_ready_to_use_soft_clip",
    "process_veralux_v6",
    "auto_solver_impl",
    "box_blur",
    "tile_components",
    "large_objects",
    "restore_cores",
    "parameter_number",
    "starmask_path",
    "read_starmask",
    "write_starmask",
)
_NAMES = (
    "SENSOR_PROFILES",
    "DEFAULT_PROFILE",
    "SHOULDER_KNEE_DEFAULT",
    "CORE_PROTECTION_DEFAULT",
    "CORE_TILE",
    "CORE_MIN_TILES",
    "CORE_THRESHOLD_MADS",
)

#: The stage defaults in VeraLux_HyperMetric_Stretch.toml, as starbash_main() reads them.
WORKING_SPACE = "ZWO Seestar S50"
BACKGROUND = 0.10
PROTECT_B = 6.0
STAR_RECOVERY = 3.5
COLOR_GRIP = 1.0


def load_script_definitions() -> dict:
    """Load the shipped stretch math without importing the script (it needs PyQt6)."""
    source = SCRIPT.read_text(encoding="utf-8")
    keep = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and {
            target.id for target in node.targets if isinstance(target, ast.Name)
        } & set(_NAMES):
            keep.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "VeraLuxCore":
            keep.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in _FUNCTIONS:
            keep.append(node)

    namespace: dict = {"np": np}
    exec(  # noqa: S102 - our own repository file, selected definitions only
        compile(ast.Module(body=keep, type_ignores=[]), str(SCRIPT), "exec"), namespace
    )
    missing = [name for name in (*_NAMES, *_FUNCTIONS, "VeraLuxCore") if name not in namespace]
    assert not missing, (
        f"{SCRIPT} no longer defines {missing} - update this test (and "
        f"doc/plans/veralux-core-clipping.md) with whatever replaced them"
    )
    return namespace


def make_frame(with_stars: bool = False, hot_pixel: bool = False) -> np.ndarray:
    """A synthetic M51-like linear frame, mirroring the issue's numbers.

    Sky 0.003, an extended galaxy (sigma 60) with a compact core (sigma 5) peaking at
    5% of full scale - the issue's measurement - and, for the starless variant, only a
    third of that core peak, because the reporter measured that StarNet moved about two
    thirds of it into the star layer.
    """
    rng = np.random.default_rng(42)
    size = 512
    y, x = np.mgrid[0:size, 0:size].astype(float)
    radius2 = (y - size / 2) ** 2 + (x - size / 2) ** 2
    plane = (
        0.0030
        + rng.normal(0.0, 0.0004, (size, size))
        + np.exp(-radius2 / (2 * 60.0**2)) * 0.020
        + np.exp(-radius2 / (2 * 5.0**2)) * (0.05 / (1.0 if with_stars else 3.0))
    )
    frame = np.stack([plane] * 3).astype(np.float32)
    if with_stars:
        for _ in range(140):
            star_y, star_x = rng.uniform(8, size - 8, 2)
            sigma = rng.uniform(1.2, 2.2)
            peak = rng.uniform(0.05, 1.0)
            frame += (
                np.exp(-(((y - star_y) ** 2 + (x - star_x) ** 2) / (2 * sigma**2))) * peak
            ).astype(np.float32)
    if hot_pixel:
        frame[0, 3, 7] = 50.0
    return frame


def core_box(image: np.ndarray) -> np.ndarray:
    """The reporter's 19x19 box on the core, as a flat array."""
    middle = int(image.shape[1] / 2)
    return image[:, middle - 9 : middle + 10, middle - 9 : middle + 10].ravel()


def stretch(namespace: dict, frame: np.ndarray, mode: str = "ready_to_use", knee=None):
    """Run the shipped stretch exactly as starbash_main() does."""
    if knee is None:
        knee = namespace["SHOULDER_KNEE_DEFAULT"]
    log_d = namespace["auto_solver_impl"](
        frame, BACKGROUND, PROTECT_B, namespace["SENSOR_PROFILES"][WORKING_SPACE]["weights"]
    )
    return namespace["process_veralux_v6"](
        frame.copy(),
        log_d,
        PROTECT_B,
        STAR_RECOVERY,
        WORKING_SPACE,
        mode,
        BACKGROUND,
        COLOR_GRIP,
        None,
        knee,
    )


class TestTheClippingFix:
    """The behaviour the reporter measured, on the shipped math."""

    def test_a_starless_galaxy_core_is_not_flattened_to_white(self):
        """The issue itself: with stars removed, the core *is* the brightest 0.01%.

        The expansion used to map the 99.99th percentile - now the core - exactly onto
        white and clip everything above it flat.  The reporter measured 40% of a 19x19
        box clipped on M51 and 22% on its companion; on this synthetic core the same
        code clipped 7.5% of the box before the fix.
        """
        namespace = load_script_definitions()
        box = core_box(stretch(namespace, make_frame()))

        clipped = float((box >= 0.9999).mean())
        assert clipped == 0.0, f"{clipped:.1%} of the core box is still clipped to white"
        assert box.max() < 1.0

    def test_the_core_is_not_one_flat_white_plateau(self):
        """Detail, not just "not clipped": the bright end must not be one flat step.

        Before the fix 7.5% of the box sat at exactly the same value - the clip's
        plateau - so the core read as a white blob.  Those pixels must now occupy
        distinct levels with real spread between them.
        """
        namespace = load_script_definitions()
        box = core_box(stretch(namespace, make_frame()))

        plateau = float((box >= box.max() - 1e-6).mean())
        assert plateau < 0.02, f"{plateau:.1%} of the core box sits at one flat level"
        spread = np.percentile(box, 75) - np.percentile(box, 25)
        assert spread > 0.01, "the core's highlights have collapsed into a single level"

    def test_the_fix_keeps_working_when_stars_are_present(self):
        """VeraLux's original case: still no clipping, and nothing else moves.

        With stars present the top 0.01% used to be the star cores, which is why the
        hard clip was harmless there - it must stay harmless.
        """
        namespace = load_script_definitions()
        box = core_box(stretch(namespace, make_frame(with_stars=True)))

        assert float((box >= 0.9999).mean()) == 0.0

    def test_stars_still_converge_to_white(self):
        """The guard against over-darkening (the rejected "scale to the true max" idea).

        A star field's brightest pixels must still reach near white; scaling the whole
        picture so the true maximum fits under 1.0 leaves them at ~0.88 instead.
        """
        namespace = load_script_definitions()
        out = stretch(namespace, make_frame(with_stars=True))

        assert out.max() >= 0.95

    def test_one_hot_pixel_cannot_darken_the_picture(self):
        """The percentile-driven ceiling is deliberately outlier-proof.

        A single residual hot pixel must not drag the highlights down - that is why the
        scale stays percentile-based rather than max-based.
        """
        namespace = load_script_definitions()
        normal = core_box(stretch(namespace, make_frame(with_stars=True))).max()
        with_hot_pixel = core_box(
            stretch(namespace, make_frame(with_stars=True, hot_pixel=True))
        ).max()

        assert with_hot_pixel >= 0.99 * normal

    def test_the_old_hard_clip_is_still_available(self):
        """`highlight_knee = 1.0` restores the behaviour, which is the point of the knob."""
        namespace = load_script_definitions()
        box = core_box(stretch(namespace, make_frame(), knee=1.0))

        assert float((box >= 0.9999).mean()) > 0.0
        assert box.max() == 1.0


class TestTheRecipeKnob:
    """`highlight_knee` must be declared where starbash_main() reads it."""

    def test_the_parameter_is_declared_and_read(self):
        import tomllib

        with TOML.open("rb") as handle:
            doc = tomllib.load(handle)
        declared = {
            param.get("name"): param.get("default") for param in doc["stages"][0]["parameters"]
        }

        assert "highlight_knee" in declared, (
            f"{TOML.name} no longer declares highlight_knee - the script's "
            f"getattr(params, 'highlight_knee') fallback would be used instead"
        )
        assert 0.0 < float(declared["highlight_knee"]) <= 1.0
        assert "highlight_knee" in SCRIPT.read_text(encoding="utf-8")


def make_starless_and_mask():
    """A galaxy whose core star removal took for a star, plus the layer it moved it to.

    Mirrors the issue's measurement: the core peaks at 5% of full scale in the stack,
    and two thirds of that light ended up in the star mask.
    """
    size = 512
    y, x = np.mgrid[0:size, 0:size].astype(float)
    radius2 = (y - size / 2) ** 2 + (x - size / 2) ** 2
    core = np.exp(-radius2 / (2 * 5.0**2))
    starless = np.stack(
        [0.003 + np.exp(-radius2 / (2 * 60.0**2)) * 0.020 + core * (0.05 / 3.0)] * 3
    ).astype(np.float64)
    stars = np.stack([core * (0.05 * 2.0 / 3.0)] * 3).astype(np.float64)
    return starless, stars


class TestTheCoreRecovery:
    """Moving back the core light star removal mistook for a star (issue #31, part 2)."""

    def test_a_galaxy_core_is_a_large_object_and_a_star_is_not(self):
        namespace = load_script_definitions()
        starless, _ = make_starless_and_mask()
        middle = starless.shape[1] // 2

        found = namespace["large_objects"](starless.mean(axis=0))
        assert found.any(), "the galaxy itself was not recognised"
        assert found[middle, middle], "the galaxy's core was not inside the object"
        assert found.mean() < 0.5, "half the frame cannot be one object"

        # A real star is a few pixels - it must never be mistaken for a core.
        size = starless.shape[1]
        y, x = np.mgrid[0:size, 0:size].astype(float)
        star = np.zeros((size, size))
        star += np.exp(-(((y - 100) ** 2 + (x - 100) ** 2) / (2 * 2.0**2)))
        assert not namespace["large_objects"](star).any()

    def test_the_core_light_moves_out_of_the_star_layer(self):
        namespace = load_script_definitions()
        starless, stars = make_starless_and_mask()
        middle = starless.shape[1] // 2

        moved, remaining = namespace["restore_cores"](starless, stars)

        assert moved[0, middle, middle] > starless[0, middle, middle] * 1.5
        assert remaining[0, middle, middle] < stars[0, middle, middle] * 0.2
        # Light is moved, never invented or lost: the two files still sum to the same
        # picture (share + (1 - share) == 1 for every pixel).
        assert np.allclose(moved + remaining, starless + stars)

    def test_a_star_field_on_a_quiet_frame_is_left_completely_alone(self):
        namespace = load_script_definitions()
        size = 512
        y, x = np.mgrid[0:size, 0:size].astype(float)
        starless = np.full((3, size, size), 0.003)
        stars = np.zeros_like(starless)
        for offset in (60, 140, 220, 300, 380, 460):
            stars += np.stack(
                [np.exp(-(((y - offset) ** 2 + (x - (size - offset)) ** 2) / (2 * 1.8**2))) * 0.8]
                * 3
            )

        moved, remaining = namespace["restore_cores"](starless, stars)

        assert np.array_equal(moved, starless)
        assert np.array_equal(remaining, stars)

    def test_a_dim_object_next_to_a_brighter_one_loses_nothing(self):
        """The peak test is relative to the whole frame, so a faint big object is safe.

        A large dim blob plus a much brighter compact nebula: the blob is a large object
        (it passes the tile threshold) but nothing in it is a bright *core*, so no light
        is moved.  That is the ``peaks`` guard, and it is what keeps a plain faint galaxy
        from being pointlessly rewritten.
        """
        namespace = load_script_definitions()
        size = 512
        y, x = np.mgrid[0:size, 0:size].astype(float)
        plane = 0.003 + np.exp(-(((y - 120) ** 2 + (x - 120) ** 2) / (2 * 80.0**2))) * 0.02
        plane += np.exp(-(((y - 400) ** 2 + (x - 400) ** 2) / (2 * 6.0**2))) * 1.0
        starless = np.stack([plane] * 3)
        stars = np.zeros_like(starless)

        moved, remaining = namespace["restore_cores"](starless, stars, 24)

        assert np.array_equal(moved, starless)
        assert np.array_equal(remaining, stars)

    def test_a_parameter_left_out_falls_back_to_its_default_not_zero(self):
        """The sandbox gives None for an attribute the cached toml never declared.

        ``is None`` and not falsiness: an explicit 0 (e.g. `core_protection = 0`, the
        documented way to switch the recovery off) must survive.
        """
        namespace = load_script_definitions()
        settled = namespace["parameter_number"]

        assert settled(None, 0.9) == 0.9
        assert settled(0, 0.9) == 0.0
        assert settled("0.5", 0.9) == 0.5

    def test_the_starmask_path_is_derived_like_merge_stars_does(self, tmp_path):
        namespace = load_script_definitions()
        starless = tmp_path / "starless_broadband.fits"
        mask = tmp_path / "starmask_broadband.fits"
        starless.write_bytes(b"")
        mask.write_bytes(b"")

        assert namespace["starmask_path"](starless) == mask
        # Siril may be configured for the .fit spelling instead - both are probed.
        (tmp_path / "starless_m42.fit").write_bytes(b"")
        (tmp_path / "starmask_m42.fit").write_bytes(b"")
        assert namespace["starmask_path"](tmp_path / "starless_m42.fit").suffix == ".fit"
        # A palette_broadband input has no star layer at all.
        assert namespace["starmask_path"](tmp_path / "broadband.fits") is None

    def test_a_corrected_star_layer_survives_a_write_and_a_read(self, tmp_path):
        from astropy.io import fits

        namespace = load_script_definitions()
        data = np.full((3, 4, 5), 0.25, dtype=np.float32)
        namespace["write_starmask"](tmp_path / "starmask_broadband.fits", data, fits.Header())

        read, header = namespace["read_starmask"](tmp_path / "starless_broadband.fits")

        assert read is not None and header is not None
        assert np.allclose(read, data)
        # Nothing to read when the star layer was never written.
        assert namespace["read_starmask"](tmp_path / "starless_missing.fits") == (None, None)


class TestTheRecipeWiring:
    """The two recipes must agree on the corrected star layer's name."""

    def test_the_two_recipes_agree_on_the_corrected_mask_name(self):
        import tomllib

        from starbash.tool.context import expand_context_unsafe

        with TOML.open("rb") as handle:
            names = tomllib.load(handle)["stages"][0]["outputs"][0]["name"]
        context = {
            "input": [SimpleNamespace(full_paths=[SimpleNamespace(stem="starless_broadband")])]
        }
        # Expanded exactly as starbash expands a declared output.
        starless_name, mask_name = (expand_context_unsafe(name, context) for name in names)

        # veralux writes hms_starless_<palette>.fits, and merge_stars derives the mask it
        # blends from that name: the two expressions must land on the same file.
        stem = starless_name[: -len(".fits")]
        assert stem.replace("hms_starless_", "hms_starmask_") + ".fits" == mask_name

    def test_merge_stars_blends_only_the_corrected_mask(self):
        script = MERGE_STARS.read_text(encoding="utf-8")

        assert "stem.replace('hms_starless_', 'hms_starmask_')" in script
        assert "stem.replace('hms_starless_', 'starmask_')" not in script, (
            "merge_stars must blend VeraLux's corrected star layer (hms_starmask_*), not "
            "starnet's raw one - see doc/plans/veralux-core-clipping.md"
        )

    def test_the_recipe_declares_the_recovery_and_both_outputs(self):
        import tomllib

        with TOML.open("rb") as handle:
            stage = tomllib.load(handle)["stages"][0]
        declared = {param.get("name"): param.get("default") for param in stage["parameters"]}

        assert "core_protection" in declared
        # 0 is the documented way to switch the recovery off, so it must not be the
        # default; see the parameter's description in the recipe.
        assert float(declared["core_protection"]) > 0.0
        assert "core_protection" in SCRIPT.read_text(encoding="utf-8")
        assert len(stage["outputs"][0]["name"]) == 2

    def test_thumbnail_ignores_the_corrected_star_layer(self):
        """The mask is an intermediate, not a picture: it must not get a JPEG.

        thumbnail follows `(veralux|merge_stars).*` with no filename filter, so
        veralux's second output would otherwise be thumbnailed too.
        """
        import tomllib

        thumbnail = MERGE_STARS.parent.parent / "common" / "thumbnail.toml"
        with thumbnail.open("rb") as handle:
            inputs = tomllib.load(handle)["stages"][0]["inputs"]
        filters = {
            req["value"]: req.get("mode", "include")
            for req in inputs[0]["requires"]
            if "value" in req and req.get("kind") == "filename"
        }

        assert filters.get("hms_starmask") == "exclude"


class TestTheScriptInTheSandbox:
    """The whole stage, driven exactly as starbash drives it.

    The tests above call the script's math directly, which cannot catch a name the
    RestrictedPython sandbox does not provide.  It provides far fewer builtins than
    Python does - ``getattr``, ``tuple``, ``zip``, ``enumerate`` and for-loop unpacking
    (``_iter_unpack_sequence_``) are all missing - and that is not theoretical: this test
    exists because the first version of the core recovery used all three of the first
    ones and would have failed for every user the moment the script was published.
    """

    def test_starbash_main_writes_both_outputs_in_the_sandbox(self, tmp_path):
        import warnings

        from astropy.io import fits
        from RestrictedPython.compile import compile_restricted

        from starbash.sim_siril.connection import SirilInterface
        from starbash.tool.context import make_safe_globals
        from starbash.tool.python import PermissiveNodeTransformer

        starless, stars = make_starless_and_mask()
        middle = starless.shape[1] // 2
        source = tmp_path / "starless_HOO.fits"
        fits.PrimaryHDU(starless.astype(np.float32)).writeto(source)
        fits.PrimaryHDU(stars.astype(np.float32)).writeto(tmp_path / "starmask_HOO.fits")
        written = [tmp_path / "hms_starless_HOO.fits", tmp_path / "hms_starmask_HOO.fits"]

        context = {
            "input": {0: SimpleNamespace(full_paths=[source])},
            # The sim Siril reads the frame it is asked to process from here.
            "stage_input": {0: SimpleNamespace(full_paths=[source])},
            "output": SimpleNamespace(full_paths=written),
            "parameters": SimpleNamespace(
                background=0.10,
                protect_b=6.0,
                star_recovery=3.5,
                color_grip=1.0,
                log_d=0.0,
                highlight_knee=0.90,
                core_protection=24,
            ),
            "default_metadata": {"INSTRUME": "ZWO Seestar S50"},
        }

        previous = SirilInterface.Context
        SirilInterface.Context = context
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                code = compile_restricted(
                    SCRIPT.read_text(encoding="utf-8"),
                    filename=str(SCRIPT),
                    mode="exec",
                    policy=PermissiveNodeTransformer,
                )
            exec(code, make_safe_globals({"context": context}), None)  # noqa: S102
        finally:
            SirilInterface.Context = previous

        assert written[0].exists(), "the stretched picture was not written"
        assert written[1].exists(), "the corrected star layer was not written"
        stretched_data = fits.getdata(written[0])
        mask_data = fits.getdata(written[1])
        assert stretched_data is not None and mask_data is not None
        stretched = np.asarray(stretched_data)
        remaining = np.asarray(mask_data)
        # The core's light left the star layer and went into the picture being stretched.
        assert float(remaining[0, middle, middle]) < float(stars[0, middle, middle]) * 0.2
        assert float(stretched[0, middle, middle]) > float(starless[0, middle, middle]) * 1.5

    def test_the_parameters_default_when_a_cached_toml_lacks_them(self, tmp_path):
        """A stage toml fetched before these parameters existed must still run.

        The sandbox substitutes None for an attribute the toml never declared
        (``getattr`` is not available to a sandboxed script at all), so the script has
        to treat None as 'not configured' - and a cached toml is how that arises.
        """
        import warnings

        from astropy.io import fits
        from RestrictedPython.compile import compile_restricted

        from starbash.sim_siril.connection import SirilInterface
        from starbash.tool.context import make_safe_globals
        from starbash.tool.python import PermissiveNodeTransformer

        starless, _ = make_starless_and_mask()
        source = tmp_path / "starless_broadband.fits"
        fits.PrimaryHDU(starless.astype(np.float32)).writeto(source)
        written = [tmp_path / "hms_starless_broadband.fits"]

        context = {
            "input": {0: SimpleNamespace(full_paths=[source])},
            "stage_input": {0: SimpleNamespace(full_paths=[source])},
            # Only one output, as the pre-change recipe declared - and no new parameters.
            "output": SimpleNamespace(full_paths=written),
            "parameters": SimpleNamespace(
                background=0.10,
                protect_b=6.0,
                star_recovery=3.5,
                color_grip=1.0,
                log_d=0.0,
            ),
            "default_metadata": {"INSTRUME": "ZWO Seestar S50"},
        }

        previous = SirilInterface.Context
        SirilInterface.Context = context
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                code = compile_restricted(
                    SCRIPT.read_text(encoding="utf-8"),
                    filename=str(SCRIPT),
                    mode="exec",
                    policy=PermissiveNodeTransformer,
                )
            exec(code, make_safe_globals({"context": context}), None)  # noqa: S102
        finally:
            SirilInterface.Context = previous

        assert written[0].exists()
