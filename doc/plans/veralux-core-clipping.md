# VeraLux flattens galaxy cores to white (issue #31)

Status: **Phases 1 and 2b implemented 2026-12-30.** The owner chose Phase 1 + 2b, and
for 2b chose new-style-only (`merge_stars` reads only the corrected mask; users may need
to reprocess).  The starbash side is committed on `fix/veralux-core-clipping` (`9686fbb`);
the `siril-scripts` and `starbash-recipes` changes are **modified in those submodules' working
trees and their owner must commit + push them** before this repo's pointers can be bumped
(`just lint` clean, full suite 1788 passed / 1 skipped).

## Goal

Stop VeraLux's star-safe expansion from flattening bright **extended** objects (a galaxy
core) to pure white when it runs on the starless picture, without changing how stars are
rendered.

## Symptom (issue #31, reported on 0.3.13)

Seestar S50 data, M51: galaxy cores come out pure white although the stack has detail
there - the brightest core pixel is only about 5% of full scale. The reporter measured a
19x19 pixel box on each core:

| | M51's core clipped | companion's core clipped |
|---|---|---|
| as it runs now | 40% | 22% |
| without the last scaling step | 0% | 0% |

Their second observation: StarNet took M51's core for a star and moved about two thirds of
its peak light into the star layer, which then got the strong star stretch.

## Root cause 1 - verified, in `siril-scripts`

`siril-scripts/processing/VeraLux_HyperMetric_Stretch.py` -> `adaptive_output_scaling()`
(lines 510-584). It computes

```python
scale_contrast = (TARGET_SOFT - PEDESTAL) / (P99.0  - global_floor)   # TARGET_SOFT = 0.98
scale_safety   = (TARGET_HARD - PEDESTAL) / (P99.99 - global_floor)   # TARGET_HARD = 1.0
final_scale    = min(scale_contrast, scale_safety)
```

and then `expand_channel()` does
`np.clip((c - global_floor) * final_scale + PEDESTAL, 0.0, 1.0)`.

So **the 99.99th-percentile pixel is mapped exactly onto white and everything above it is
flattened** by the clip. That is deliberate for *point* sources - with stars present the
top 0.01% is the saturated star cores, a handful of pixels, and this is the "Star-Safe /
Anti-Bloat" feature. But starbash runs this stage on **starless** input by design (the
stage is `after = "(starnet|palette_broadband).*"` and its `filename` rule excludes
`starmask` files), so the brightest 0.01% left in the picture is the galaxy core - and a
large part of the core is pushed onto a flat white plateau.

Why it is a *large* part: 0.01% of a 1080x1920 Seestar frame is ~207 pixels, while the
reporter's 19x19 box holds 361 - so a core whose top 0.01% lies inside the box clips
roughly half of it. That is consistent with their measured 40%.

**Reproduced** with the shipped functions (the probe AST-loads `VeraLuxCore`,
`adaptive_output_scaling`, `apply_ready_to_use_soft_clip`, `process_veralux_v6` and
`auto_solver_impl` out of the real file, so no PyQt/sirilpy is needed), on a synthetic
M51-like frame (sky 0.003, extended galaxy, compact core peaking at 0.05 of full scale,
the starless variant at 1/3 of that per the reporter's "two thirds moved to the star
layer"), Seestar S50 weights, stage defaults bg=0.10 / protect_b=6.0 / star_recovery=3.5 /
color_grip=1.0:

| input | box clipped | box max |
|---|---|---|
| starless, `ready_to_use` (as it runs now) | **7.5%** | 1.0000 |
| same code, stars present | 0.6% | 1.0000 |
| starless, `scientific` (no adaptive scaling) | **0.0%** | 0.4986 |

All three of the issue's claims, in order: the starless run clips, stars absorb the
clipping, and removing that last step gives 0%.

## Root cause 2 - the reporter's measurement, not yet reproduced here

StarNet classified M51's core as a star and moved ~2/3 of its peak light into the
starmask; `starbash-recipes/post/merge_stars.toml` then stretches that layer hard
(`asinh -human 500`) and screen-blends it back over the starless picture, so the core is
washed out even if root cause 1 is fixed. Their `galaxy_finish` recipe addresses this with
`return_cores()`: find large objects on an 8x-downsampled image, take their smoothed
peaks, and move a radial share (24 px) of the mask's light back into the starless image
before stretching. They offered the recipe under GPL-3, the same licence as the recipes
here.

## Fix (recommended) - an exponential highlight shoulder

Keep `TARGET_SOFT`, `TARGET_HARD` and the percentile-driven `final_scale` exactly as they
are (the star-safe behaviour and every midtone are unchanged), and replace the hard clip
with a monotone shoulder above a knee:

```python
SHOULDER_KNEE = 0.90   # where the linear expansion stops - expose as a stage parameter

def expand_channel(c):
    v = (c - global_floor) * final_scale + PEDESTAL
    width = 1.0 - SHOULDER_KNEE
    return np.where(
        v <= SHOULDER_KNEE,
        v,
        SHOULDER_KNEE + width * (1.0 - np.exp(-(v - SHOULDER_KNEE) / width)),
    )
```

It is continuous with slope 1 at the knee (nothing below the knee changes at all), and
asymptotic to 1.0 above it - so an extended bright object keeps relative detail instead of
flat-lining, while stars still converge to white. Measured, same probe, patch applied to
the real source text:

| input | today | with the shoulder |
|---|---|---|
| starless (the issue's case) | 7.5% clipped, box max 1.0000, box IQR 0.1391 | **0.0%**, 0.9348, 0.1117 |
| star field present | 0.6% clipped, image max 1.0000, box IQR 0.0993 | 0.0%, max 0.9687 (stars still white), IQR 0.0993 (unchanged) |
| one 50.0 hot pixel | box 0.6% clipped | 0.0%, box unaffected (percentiles ignore it) |

Note the third row: the percentile-driven scale is *not* perturbed by an outlier, which is
what makes this approach preferable to the alternatives below.

### Rejected alternatives

- **Scale to the true maximum plus headroom** (the reporter's first suggestion). Measured
  0% clipped as well, but it darkens highlights generally (stars 1.0000 -> 0.8849, i.e. the
  picture loses its "sparkle") and **one hot pixel drags the whole image down** (box max
  0.8842 -> 0.8557). Their own recipe uses a shoulder, not this.
- **Default the stage to `processing_mode="scientific"`** (skip `adaptive_output_scaling`).
  Also 0% clipped, but it discards the ready-to-use tonal design wholesale - measured box
  IQR 0.0350 vs 0.1117, i.e. much darker and flatter. A bigger change than the issue asks
  for.
- **Only lower `TARGET_HARD`** (e.g. to 0.9) and keep the clip: the P99.99 pixels still map
  onto the *new* top level and everything above them still clips flat, just slightly
  darker. Does not fix the plateau.


## Where the fix lands (this determines who gets it)

`starbash-recipes/starbash.toml` fetches the VeraLux recipe **live**:

```toml
[[repo-ref]]
url = "https://raw.githubusercontent.com/geeksville/siril-scripts/refs/heads/main/processing/VeraLux_HyperMetric_Stretch.toml"
```

and `Processing` reads the recipe's `script-file` sibling over HTTP as well
(`processing.py`: `source.read(script_filename)`; `Repo._read_http` builds the sibling URL
from a direct-`.toml` URL and `resolve_path`'s failure for non-local repos is caught and
tolerated). Consequences:

- The fix belongs in the **`siril-scripts` repo** (the `siril-scripts` submodule here) and
  reaches users once it is pushed to that repo's `main` - **no starbash release needed** -
  *subject to the HTTP cache below*: `toml_repo`'s shared `requests_cache` session has
  `expire_after = -1` (**never expire**), so a floating `.../refs/heads/main/...` URL is pinned
  to whatever was first downloaded.  That is harmless for the version-tagged standard recipes (a
  new release is a new URL) but means a recipe fix can stay invisible indefinitely.  Fixed
  separately - `configure_http_cache()` gives the session a short expiry while keeping
  `stale_if_error=True` for offline use - and until that ships, a stale entry needs
  `http_session.cache.delete(urls=[...])` or a cache clear.
- The script's content is part of a task's identity (`processing.py` hashes the inline
  script or the `script-file` text into `script_sha`), so a changed stretch script re-runs
  the affected tasks: no "incremental build silently kept my clipped core".
- The submodule pointer is bumped here **only** so this repo's tests read the new
  toml/script (they glob `siril-scripts/processing/*.toml`, e.g.
  `test_tool.py::TestRecipeParameterDefaults`). Same hand-over pattern as
  `starbash-recipes`: submodule commit + push by the repo owner, then the pointer bump.
- **Observed the hard way (2026-12-30).**  A run that used the *local* `starbash-recipes`
  checkout - whose `starbash.toml` fetches VeraLux from the floating remote, still the
  single-output recipe because the fix was not pushed - failed in `merge_stars` with **no logs at
  all**: expansion evaluates `starmask_compression(<the hms_starmask_ file>)`, that file does not
  exist yet, and the task dies before Siril runs, so the per-target log records nothing.  The
  `siril-scripts` push therefore has to land **before** anything relies on the new mask name, in
  a development checkout just as much as for a user.  The run *after* that push failed for a
  second, independent reason: the fetched recipe was still the cached copy
  (`from_cache = True`, no `hms_starmask`) while a direct request to GitHub already had it - the
  permanent HTTP cache above.  Deleting those two cached URLs made the next run pick the new
  recipe up.

## Phased implementation

- **Phase 1 (this PR, pending the decisions below).** The shoulder in
  `adaptive_output_scaling` + the stage parameter (if wanted) + the tests below. Files:
  `siril-scripts/processing/VeraLux_HyperMetric_Stretch.py` (submodule),
  `siril-scripts/processing/VeraLux_HyperMetric_Stretch.toml` (only if a parameter is
  added), `tests/unit/test_veralux_stretch.py` (new), plus the submodule pointer bump here.
- **Phase 2b (root cause 2) — IMPLEMENTED 2026-12-30, as option 2b with the owner's
  new-style-only wiring.**  The detector and the corrected-mask handling live in the
  VeraLux script (numpy-only), `merge_stars` reads only `hms_starmask_<palette>.fits`, and
  `thumbnail` excludes it.  Options 2a and 2c were not chosen; 2d (follow-up) is moot.
  Files: `siril-scripts/processing/VeraLux_HyperMetric_Stretch.{py,toml}`,
  `starbash-recipes/post/merge_stars.toml`, `starbash-recipes/common/thumbnail.toml`,
  `tests/unit/test_veralux_stretch.py`, plus the fixture renames in
  `tests/unit/test_merge_stars.py` and `tests/unit/test_broadband.py`.
  - Option **2a** (a new stage that rewrites the starless/starmask under new names, having
    to re-point the veralux and merge_stars recipes at them) was rejected as more pipeline
    churn than the outcome needs: two stages cannot write the same target file (see
    `doc/plans/stage-conflict-exclusion.md`).
  - Option **2c** (shipping the reporter's own `galaxy_finish` recipe as an optional
    finishing branch) was not chosen.  It remains available: they offered it under GPL-3,
    its Seestar luma weights are the only thing that would need parameterising, and it
    duplicates the stretch path.
- **Phase 3 (decision).** The reporter notes their recipe breaks when Siril's "force 16-bit"
  setting is on. A grep found no 16-bit forcing in starbash or the recipes, so this is
  probably their script's assumption - worth one confirmation on a real run, not a code
  change yet.

## Testing strategy

New `tests/unit/test_veralux_stretch.py`:

- Loads the shipped math **from the file** (AST-extract `VeraLuxCore`,
  `adaptive_output_scaling`, `apply_ready_to_use_soft_clip`, `process_veralux_v6`,
  `auto_solver_impl`, `SENSOR_PROFILES`) so the test cannot drift from the recipe and needs
  no PyQt/sirilpy. Guard with a clear failure if those definitions disappear.
- Reproduces the issue: a synthetic frame (sky + extended galaxy + compact core at the
  issue's 5%-of-full-scale, and a starless variant at 1/3 of that) run through
  `process_veralux_v6(..., "ready_to_use", ...)`; asserts the 19x19 core box has **no
  clipped pixels** (pre-fix: 7.5%, so it fails).
- Asserts the highlight keeps *detail*, not merely "not clipped": the share of the box
  sitting within 1e-6 of its own maximum must stay under 2% - that plateau *is* the
  defect (7.5% of the box sat at one level before the fix, 0.3% after).  A rank
  correlation against the unclipped `scientific` output was tried and **dropped**: it
  read 0.9998 pre-fix, so it passed both ways and proved nothing.
- Asserts `highlight_knee = 1.0` still reproduces the old clipping - the knob's escape
  hatch, and the evidence that the other assertions fail without the fix.
- Asserts one residual hot pixel cannot drag the highlights down (measured: 0.37% drop
  with the fix, 3.2% for the rejected true-max alternative) - the reason the ceiling
  stays percentile-driven.
- Asserts **stars still reach (near) white** (image max >= 0.95 with a star field) - the
  guard against over-darkening, i.e. against the rejected alternative.
- If a parameter is added: a TOML-level test that it is declared in the VeraLux toml and
  read by the script, so the two cannot drift.
- Phase 2b adds: a galaxy core recognised as a large object and a lone star not; the light
  actually moving out of the star layer, with the conservation invariant that the two files
  still sum to the same picture (`share + (1 - share) == 1`); a quiet star field left
  byte-identical; a dim large object beside a brighter one left alone (the `peaks` guard);
  the `.fits`/`.fit` sibling derivation; an astropy write/read round trip; and the recipe
  wiring - the two recipes must expand to the *same* mask filename, `merge_stars` must not
  name the raw mask any more, the VeraLux recipe must declare both outputs and
  `core_protection`, and `thumbnail` must exclude `hms_starmask`.
- `just lint` (0 basedpyright errors) and the full suite green before the PR.

## Phase 1 as built (2026-12-30)

- `siril-scripts/processing/VeraLux_HyperMetric_Stretch.py`: adds
  `SHOULDER_KNEE_DEFAULT = 0.90` and `soft_shoulder()`, wired through
  `adaptive_output_scaling(..., shoulder_knee=...)` and
  `process_veralux_v6(..., shoulder_knee=...)` (appended **after** `progress_callback`
  so no existing positional call site, including the GUI's `ProcessingThread`, shifts),
  and read in `starbash_main()` as
  `float(getattr(params, "highlight_knee", SHOULDER_KNEE_DEFAULT))` - the `getattr`
  fallback matters because a cached recipe toml may not declare the parameter yet
  (`ParameterObject` raises plain `AttributeError` for a missing name, so this is safe).
- `siril-scripts/processing/VeraLux_HyperMetric_Stretch.toml`: declares `highlight_knee`
  (0.90).  Nothing in starbash had to change: the parameter arrives in
  `context["parameters"]` like the stage's other five.
- `tests/unit/test_veralux_stretch.py`: loads the script's math by AST-selecting the
  definitions (no PyQt6/sirilpy) and drives it as `starbash_main()` does.
- Verified numbers (19x19 core box on the synthetic frame): clipped 7.5% -> **0.0%**,
  plateau 7.5% -> 0.3%; with stars present the image maximum stays 0.9688 (was 1.0000) so
  stars still reach white; one 50.0 hot pixel moves the box max by 0.37% (the rejected
  true-max alternative: 3.2%).
- Only `scipy`-free numpy is used in the script and tests: **scipy is not a starbash
  dependency** (it is only present transitively), so the recovery work in phase 2b must
  stay numpy-only too - which also keeps it out of the PyInstaller hook's blast radius.
  The sandbox *does* permit `numpy`/`astropy`/`tifffile`/`PIL`/`starbash.*` imports (only
  `open()` is denied - file writing must go through astropy/PIL), verified with a probe.

## Phase 2b as built (2026-12-30)

- `siril-scripts/processing/VeraLux_HyperMetric_Stretch.py` gains a **numpy-only** port of
  the reporter's detector (scipy is not a starbash dependency - it is only present
  transitively - so it must not be imported by a fetched script; the sandbox *does* allow
  numpy/astropy/tifffile/PIL/`starbash.*`, and denies `open()`, so files are written
  through astropy):
  `box_blur` (separable cumulative-sum mean, standing in for scipy's gaussian/median
  filters), `tile_components` (4-connected components of the coarse tile grid),
  `large_objects` (8-pixel mean tiles, blurred, thresholded at median + 5 MAD, keeping
  components of >= 80 tiles = >= 5120 px - a star cannot survive that, which is the whole
  point), and `restore_cores` (the peaks of the combined light inside those objects, and a
  radial share of the mask's light moved back into the starless image).  `starmask_path`,
  `read_starmask` and `write_starmask` do the sibling-file I/O.
- `starbash_main()` reads the **sibling** star layer via `starmask_path` (probing both
  `.fits` and `.fit`, since by now the file exists), calls `restore_cores` *before*
  auto-solving the stretch, and writes the corrected layer to the recipe's second output.
  An absent sibling (star removal never ran) becomes a zero mask, so the declared output
  always exists and `merge_stars` has nothing to blend.
- Parameters: `core_protection` (radius in px, 24, `0` disables - the reporter's own note
  was that 24 is too small for a core like M31's, so it is a knob).  The luma weights are
  *not* sensor-specific here: the reporter's Seestar constants only fed their own stretch
  path, and the detector works on a neutral mean.
- **The wiring decision (owner: new-style only):** `starbash-recipes/post/merge_stars.toml`
  now reads `hms_starmask_<palette>.fits` in both places it names the mask (the `load`, and
  the `starmask_compression(...)` operand), with no fallback to starnet's raw
  `starmask_<palette>.fits`.  `common/thumbnail.toml` gained a `filename`/`exclude` filter
  for `hms_starmask`, because it follows `(veralux|merge_stars).*` with no filename filter
  and would otherwise thumbnail the mask as if it were a picture (it also becomes a
  declared consumer, which is wrong).
- A real bug the new test caught: the detector's threshold is `median + 5 * MAD`, and on a
  noiseless (or heavily denoised) frame the MAD is exactly **0**, which made every tile
  above zero a candidate - so a single star's blur halo formed a 222-tile "large object".
  Fixed with a relative floor under the spread
  (`spread = max(spread, 1e-3 * (grid.max() - floor))`), which changes nothing on a real
  noisy frame.  `test_a_galaxy_core_is_a_large_object_and_a_star_is_not` fails without it.
- Tests (17 in `tests/unit/test_veralux_stretch.py`): the Phase-1 clipping tests above, plus the recovery - a galaxy core recognised and a star not, the light
  actually moving out of the star layer *with the invariant that the two files still sum to
  the same picture* (`share + (1 - share) == 1`), a quiet star field left byte-identical, a
  dim large object next to a brighter one left alone (the `peaks` guard), the `.fits`/`.fit`
  path derivation, an astropy write/read round trip, and the recipe wiring: the two recipes
  must expand to the *same* mask filename, `merge_stars` must not name the raw mask, the
  recipe must declare both outputs and `core_protection`, and `thumbnail` must exclude the
  mask.
- The `siril-scripts` script must not define module-level names starting with `_`: the
  RestrictedPython policy `PermissiveNodeTransformer` rejects them (only *indented* names
  may start with `_`).  The new helpers are named accordingly.
- **The sandbox is not Python.**  `starbash_main()` runs under RestrictedPython (its
  `import sirilpy as s` is remapped to `starbash.sim_siril`), which provides no `getattr`,
  `tuple` or `zip`, no for-loop unpacking (`NameError: _iter_unpack_sequence_`), and - the
  subtle one - *substitutes `None` for a missing attribute* instead of raising, so a parameter a
  cached toml has not declared reads as `None`, not `AttributeError`.  **Four real bugs came from
  that** and none of them is visible to a test that calls the script's functions directly, which
  is why the first version passed `just lint` and the whole suite: `getattr(params, ...,
  default)`, `tuple(upper)`, `zip(*np.nonzero(...))` and two `for row, col in <pairs>` loops all
  fail at run time.  All fixed, and the fallback now lives in
  `parameter_number(value, default)` (`is None`, never falsiness, so an explicit
  `core_protection = 0` is not mistaken for "unset").
  `tests/unit/test_veralux_stretch.py::TestTheScriptInTheSandbox` compiles the shipped script
  with the real policy and drives `starbash_main()` against a fake context, asserting both
  outputs appear, the core's light moved out of the star layer, and a context whose toml lacks
  both new parameters still runs.  A script fetched from a floating URL must work on *released*
  starbash, so the script was fixed rather than the sandbox widened.
- Existing tests updated honestly (the recipe's input genuinely changed):
  `test_merge_stars.py` and `test_broadband.py` fixtures now write `hms_starmask_SHO.fits`.

## Risks / open questions (owner's call)

1. **Scope.** Fix only the clipping (Phase 1, the issue's first bullet), or also the
   star-layer core recovery (Phase 2, their second bullet + the GPL recipe they offered)?
   If Phase 2: 2a, 2b or 2c?
2. **Touching third-party code.** Is it acceptable to change `adaptive_output_scaling` in
   `siril-scripts@main` (the toml already documents starbash tweaks to that py), rather
   than adding a starbash-side pre/post step that would fight the same design?
3. **Parameter.** Expose the shoulder knee as a stage parameter (default 0.90 = fix on;
   1.0 = today's hard clip), or hard-code the fix? Their "make the ceiling a parameter"
   suggestion points at the second bullet of their suggested fix, but the shoulder is the
   part that actually removes the plateau.
4. **Their recipe.** Do we want `galaxy_finish` shipped at all (2c)? It is GPL-compatible,
   but its sensor weights are Seestar-specific and it duplicates the stretch path.
5. **The ordering assumption.** The fix assumes VeraLux keeps running on the starless
   picture (that is the deliberate `after`/`filename` design). If the intent ever changes to
   stretching before star removal, this changes shape.
6. **How phase 2b's corrected mask reaches `merge_stars` — DECIDED (new-style only).**
   The owner's answer: `merge_stars` should accept *only* the new name, and users having to
   reprocess is acceptable if that keeps the code cleaner - so there is no tolerant
   "prefer new, else old" reader, and no in-place rewrite of starnet's output.  The mask
   that `merge_stars` blends is therefore `hms_starmask_<palette>.fits`, derived from
   `hms_starless_<palette>.fits` by the same `.replace('hms_starless_', 'hms_starmask_')`
   idiom it already used, and starnet's raw `starmask_<palette>.fits` is left on disk
   untouched as the input the recovery reads.
   **Accepted consequence (recorded deliberately).** The two repos ship very differently:
   `siril-scripts` is fetched from a floating `.../refs/heads/main` URL so a push there
   reaches every user on their next run, while the standard recipes come from a
   version-tagged URL (`repo.recipe_default =
   https://raw.githubusercontent.com/geeksville/starbash-recipes/v${version}`), so the
   `merge_stars` change reaches a user only when a new starbash release ships.  For anyone
   on the current release, the script (live) moves the core light back into the starless
   picture while the released `merge_stars` still blends the raw mask - which counts that
   light twice, so the core comes out brighter than today until they upgrade **and
   reprocess**.  The owner accepted exactly this, and the PR body says so.


