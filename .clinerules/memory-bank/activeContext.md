# Active Context

## Current work focus — the stack stage re-ran on every run (**fixed 2026-12-30**)

A second `sb process auto` on an up-to-date target re-stacked and reprocessed everything
downstream; `sb process doit list --status` showed exactly one task needing to run
(`stack_single_duo_lbn354`) with every other task `U`.

- **Root cause 1 - a declared target that was never produced.**  The recipe declares
  `r_all_ha_.seq` as a job output (to keep the registered sequence alive for the report stage), but
  `make_stacked()` only runs `merge … all_ha` for two or more sequences - Siril's `merge` needs two
  - so a single-session target never created it.  A declared target that does not exist makes doit
  treat the task as out of date **forever**.  Asking doit for the task's own dependency list showed
  it directly (`MISSING: .../r_all_ha_.seq` beside the two `stacked_*.fits`), and with that file
  present and the dependency older than the outputs, `doit list --status` reports **every** task
  `U`.  This was the dominant cause, and the first fix missed it.
- **Root cause 2 - the stage rewrote its own dependency.**  Siril's `seqapplyreg` stores the
  applied registration data in the sequence it is given, and that sequence file is the task's
  `file_dep`; run as one script, the stage rewrote it *after* writing its outputs, which would have
  kept the task stale even once the missing target was fixed.  Measured on a three-frame synthetic
  sequence: after `seqapplyreg light`, `light_.seq` is "now"; running `stack r_light …` afterwards
  leaves it at the identical nanosecond (only the applied `r_light_.seq` is bumped).
- **Ruled out, with measurements.**  Task fingerprints are stable (building the graph twice gave 0
  differences of 24; `context["parameters"]` is per-stage via `as_obj_for_stage`), and the target
  config is not the culprit (`main.toml` is correctly not rewritten when unchanged; only a stage's
  *input files* become `file_dep`, so `about.toml`/`sessions.toml` being rewritten every run - the
  latter grows by two trailing newlines - cannot invalidate anything).
- **Fix.**  (1) `make_stacked()` copies the applied sequence to the declared name when nothing was
  merged, so the recipe's declaration is honoured.  (2) It runs the script as two halves, bumping
  the sequence's mtime in between (`_age_sequences`), so the manifest always looks older than the
  picture it produced.  The frames are untouched: the manifest is a derived index, not the data.
  The split marker is the one the broadband path already relies on.  Plan:
  `doc/plans/stack-self-invalidation.md`; PR #50.
- **Tests.**  `tests/unit/test_osc.py` was an empty stub - which is why nothing caught this.  It now
  covers the declared `r_all_ha_.seq` being created for a single-sequence target (fails before the
  fix - the file is never written), the bump between the halves (also fails before the fix:
  `assert 1 == 2`), that the frames keep their mtime, and that the plain `stack_osc` path
  (`variant is None`) also runs as two halves - basedpyright caught an unbound `seqs_to_merge`
  there, which would have broken every non-duo target, so a test now guards it.  `just lint` clean;
  full suite 1795 passed, 1 skipped.
- **Lesson.**  Ask doit for a task's real `targets` and `file_dep` before reasoning about why it
  re-runs: the first diagnosis here named a real but secondary cause and cost the user two runs.



## Current work focus — a floating recipe URL was cached forever (found via #31, **fixed 2026-12-30**)

While verifying issue #31 the recipe fix was pushed to `siril-scripts` and the next `sb process auto`
still used the old recipe.  `toml_repo`'s shared session is
`requests_cache.CachedSession(stale_if_error=True, use_cache_dir=True)` with the library default
**`expire_after = -1` (never expire)**, so every fetched recipe file is pinned to whatever was
downloaded first.  Proven directly: through the session `from_cache = True` and no `hms_starmask`,
while a request straight to GitHub already had it.  Harmless for the version-tagged standard recipes
(a new release is a new URL) but not for the floating `.../refs/heads/main/...` URL VeraLux is
fetched from - a recipe fix could stay invisible indefinitely, and it made the "a push reaches users
immediately" claim in `doc/plans/veralux-core-clipping.md` false.

- **Fix.**  `starbash/toml.py`'s `configure_http_cache()`, called from `Starbash._init_repos()`
  before any repo loads, sets `expire_after` to 5 minutes; `stale_if_error=True` still keeps a
  downloaded repo working offline - measured by expiring an entry and failing every request: the
  session tried the network (`Request for URL ... failed; using cached response`) and then served
  the cached copy (`served=200 from_cache=True`), so offline use is unaffected.
  `tests/unit/test_toml.py::TestTheRecipeHttpCache` asserts the relationship that was broken (not
  `None`, not `-1`, a positive interval).  Plan: `doc/plans/recipe-http-cache.md`.
- **Not done.**  The durable fix belongs in `toml_repo` itself (a released PyPI dependency, so it
  needs its own release and a pin bump, like the 0.1.9 config-write fix); and an already-stale entry
  still has to be deleted by hand (`http_session.cache.delete(urls=[...])`), because the expiry only
  applies from the next fetch.



## Current work focus — VeraLux flattened galaxy cores to white (issue #31, **fixed 2026-12-30**)

Issue [#31](https://github.com/geeksville/starbash/issues/31) (0.3.13/0.3.15, Seestar S50 data,
M51): galaxy cores came out pure white although the stack's brightest core pixel is only about
5% of full scale.  The reporter (M.J. Johnson, diagnosis written with an AI assistant) measured
a 19x19 box on each core: **40% of it clipped** as the pipeline runs, **0%** with the last
scaling step skipped - and 22%/0% on the companion.

- **Root cause 1 (verified, in the recipe repo - not in starbash).**
  `adaptive_output_scaling()` in `siril-scripts/processing/VeraLux_HyperMetric_Stretch.py`
  computes `scale_safety = (TARGET_HARD=1.0 - PEDESTAL) / (P99.99 - global_floor)` and then
  `np.clip((c - floor) * final_scale + PEDESTAL, 0, 1)`, so **the 99.99th-percentile pixel lands
  exactly on white and everything above it is flattened**.  That is deliberate "Star-Safe /
  Anti-Bloat" behaviour for *point* sources - but starbash runs the stage on the **starless**
  picture (its `after`/`filename` rules), so the brightest 0.01% *is* the galaxy core.  It is a
  big fraction because 0.01% of a 1080x1920 frame is ~207 pixels while a 19x19 box holds 361.
  Reproduced against the shipped functions (AST-extracted, no PyQt needed, synthetic M51-like
  frame): starless 7.5% of the box clipped, with stars present 0.6%, `scientific` mode 0.0% -
  the issue's three claims in order.
- **Root cause 2 (the reporter's measurement).** StarNet classified M51's core as a star and
  moved ~2/3 of its peak light into the star mask, which `merge_stars` then stretches hard and
  screen-blends back, washing the core out even with root cause 1 fixed.  Their own
  `galaxy_finish` recipe fixes it with `return_cores()`; they offered it under GPL-3.
- **Fix, phase 1.** A monotone exponential shoulder replaces the hard clip: below
  `highlight_knee` (a new stage parameter, default 0.90; **1.0 restores the old hard clip**)
  nothing changes at all, above it the output converges to white asymptotically, so an extended
  bright object keeps relative detail while stars still reach white.  Verified: box clipped
  7.5% -> 0.0%, flat plateau 7.5% -> 0.3%, with-stars image max 0.9688 (was 1.0000), one 50.0 hot
  pixel moves the box max by 0.37% (the reporter's "scale to the true maximum" alternative: 3.2%,
  which is why the ceiling stays percentile-driven - and it also drops stars to ~0.885).
- **Fix, phase 2b (the owner chose this over a new stage or shipping their recipe).**  The
  veralux script itself gained a **numpy-only** port of the detector (`large_objects` on an
  8-px tile grid: blur, median + 5 MAD, components >= 80 tiles = 5120 px; `restore_cores` moves
  a radial share - `core_protection`, default 24 px, 0 = off - of the mask's light back into the
  starless picture *before* the stretch).  It writes the corrected layer to a **second output**
  (`hms_starmask_<palette>.fits`), and `merge_stars` now reads **only** that name (the owner's
  call: users may need to reprocess), while `thumbnail` excludes it - it follows
  `(veralux|merge_stars).*` with no filename filter and would otherwise thumbnail the mask.
  scipy is deliberately not used: it is not a starbash dependency, only transitive.
- **A real bug the new test found.**  The detector's threshold is `median + 5 * MAD`; on a
  noiseless frame the MAD is exactly 0, so *every* tile above zero qualified and a single star's
  blur halo became a 222-tile "large object".  Fixed with a relative floor under the spread.
- **The sandbox found four more real bugs - the sandbox is not Python.**  `starbash_main()`
  runs under RestrictedPython (`import sirilpy` is remapped to `starbash.sim_siril`), which
  provides no `getattr`, `tuple` or `zip`, no for-loop unpacking (
  `NameError: _iter_unpack_sequence_`), and returns **`None` for a missing attribute** rather
  than raising.  The first version used the first three and two `for row, col in <pairs>`
  loops; all five failed at run time *while `just lint` and the whole suite were green*, since
  a test that calls the script's functions directly cannot see a missing builtin.  Fixed - the
  fallback is now `parameter_number(value, default)`, testing `is None` and never falsiness so
  an explicit `core_protection = 0` is not mistaken for 'unset' - and
  `TestTheScriptInTheSandbox` compiles the shipped script with the real policy and drives
  `starbash_main()` against a fake context: both outputs written, the core's light moved out of
  the star layer, and a context whose toml lacks both new parameters still runs.
- **Tests.**  New `tests/unit/test_veralux_stretch.py` (20 tests) loads the shipped script's
  math by AST-selecting its definitions, so a rename fails loudly instead of silently skipping;
  it covers the clipping (0% box clipping, no flat plateau, stars still white, hot-pixel
  robustness, the `1.0` escape hatch) and the recovery (a core is an object and a star is not;
  light moves with the conservation invariant `moved + remaining == starless + stars`; a quiet
  star field is byte-identical; a dim object beside a brighter one is left alone; `.fits`/`.fit`
  derivation; an astropy write/read round trip; and the wiring - the two recipes must expand to
  the *same* mask filename, `merge_stars` must not name the raw mask, and `thumbnail` must
  exclude it).  Fixtures in `test_merge_stars.py`/`test_broadband.py` were renamed to
  `hms_starmask_SHO.fits` (an honest update: the recipe's input genuinely changed).
  `just lint` clean (0 basedpyright errors); full suite **1791 passed, 1 skipped**.
- **Delivery (both halves matter).**  `siril-scripts` is fetched from a floating
  `.../refs/heads/main` URL, so a push there reaches every user's next run with no starbash
  release; the standard recipes come from a **version-tagged** URL, so the `merge_stars` change
  only reaches a user when a new starbash release ships.  In between, a released `merge_stars`
  still blends the *raw* mask while the live script has already moved that light back into the
  starless picture - counting it twice, so the core comes out brighter than today until the user
  upgrades *and* reprocesses.  The owner accepted exactly this, and it bit immediately in
  development: with the *local* `starbash-recipes` checkout and VeraLux still fetched from the
  unpushed remote, `merge_stars` failed with **no logs at all** (its expansion reads the new
  mask file, which the old recipe never wrote - the per-target log records nothing at all), so
  the `siril-scripts` push must land before anything relies on the new mask name.
- **Not done.**  Phase 2c (shipping their `galaxy_finish` as an optional finishing recipe) was not
  taken; phase 2a (a new core-recovery stage) was rejected as more churn than the outcome needs.
  The recipe repo's `starbash-recipes`/`siril-scripts` commits still need pushing by their owner
  before the starbash PR's submodule pointers can reference them.



## Current work focus — an unreachable cache folder made *Run* a silent no-op (issue #36, **fixed 2026-12-30**)

Issue [#36](https://github.com/geeksville/starbash/issues/36): on Windows with `STARBASH_CACHE_DIR`
on an external drive, clicking **Run auto pipeline** with the drive unplugged did nothing at all —
no message, so the button looked broken (plugging the drive back in "fixed" it).

- **Root cause.** `ProcessingPage.start_run()` asks `disk_warning(self.sb)` before starting a run,
  which reaches `plan._disk_roots()` → `paths.get_user_cache_dir()`, whose
  `os.makedirs(..., exist_ok=True)` raises when the folder cannot be created (the drive letter is
  gone, the path is a dangling symlink, the parent is a file). **Nothing caught it**: the exception
  escaped the Qt slot, PySide printed it to a console a GUI user does not have, and the page never
  changed. `Processing._publish_disk_warning()` wraps the same call in `try/except`, which is why
  only the button was affected.
- **Fix.** Two parts, because a bare `OSError` is a useless message *and* a run genuinely cannot work
  without its cache (so "skip the disk check and carry on" is not enough — the issue says so too):
  `paths._ensure_dir()` — one shared helper behind all four `get_user_*_dir()` getters — re-raises
  `FilesystemUnavailableError` naming the folder: *"The filesystem became unavailable while creating
  the cache folder `/x`. Check that the drive is connected (and it is not out of space), then
  retry."* The CLI already surfaces that through its `NonSoftwareError` handling and a GUI job through
  `Worker.run` → the page caption. And `start_run()`'s pre-run work is now guarded: the reason is
  logged with its traceback, shown with `Page.show_error()` (the convention `start_job` already uses)
  plus the caption, and the run is **not** started.
- **Rejected.** Making only `disk_warning()` swallow the error: it would hide a real "your cache is
  unreachable" from the user, and the run would then fail later with the same message it could have
  shown immediately.
- **Tests.** New `tests/unit/test_paths.py` — parametrised over all four getters, asserting the error
  names the folder and says to check the drive (pre-fix a bare `NotADirectoryError` escaped); and
  `tests/unit/test_gui.py::test_a_failed_pre_run_check_is_reported_not_silently_ignored` — the click
  reports the reason and starts nothing (pre-fix the exception escaped the slot: the reported silent
  no-op). `just lint` clean (0 basedpyright errors); full suite **1747 passed, 1 skipped**.
- **Not done.** The page still only explains *after* the click; it does not proactively warn on
  `refresh()` that the cache folder is unreachable (the way it shows a low-disk warning).


## Current work focus — a session only holds its own target's frames (issue #35, **fixed 2026-12-30**)

Issue [#35](https://github.com/geeksville/starbash/issues/35): one night indexed as A×5, B×4, A×5
(same filter, telescope, gain) gave session A ten frames but handed the pipeline **fourteen** — all
four of B's included. Nothing before registration filtered them out.

- **Root cause.** `Starbash.get_session_images()` selected a session's frames by `date_obs` between the
  session's `start`/`end`, plus `imagetyp`/`filter`/`telescop`; the target check was commented out
  ("might not be set anyway"). The **time range** is what makes that wrong: `upsert_session()` extends
  a session's `end` to its newest frame, so an A/B/A night gives A a range spanning B's frames. The
  session *row* was already correct (`num_images` = 10) because `Database.get_session()` **does**
  compare `object` when the frame names one — only the frame selection over-reached, and every
  consumer inherited it: the pipeline (`_resolve_input_session`), the report's per-frame stats
  (`ProcessedTarget._collect_sessions_info`), the GUI frames table, `sb select` and `sb process`.
- **Fix (one shared predicate).** `Database.matches_session_target(session, image)` encodes
  `get_session()`'s own rule: a frame naming a **different** target never joined that session, while a
  frame with **no** `OBJECT` may have (no `object` clause is applied for it) so it is kept.
  `get_session_images()` uses it, and `plan.py`'s private `_is_session_frame()` — added for #37 and
  until now the only copy of the rule — now calls it, so the pipeline and the disk estimate cannot
  drift apart.
- **Rejected.** Filtering by target in SQL: `OBJECT` lives in the metadata JSON, not a column, so it
  is not queryable the way `filter`/`telescop` are (the reason the check was done in Python at all).
- **Tests.** `test_app.py::TestGetSessionImages::test_an_ab_a_night_keeps_each_session_to_its_own_target`
  reproduces the issue exactly (14 frames in one repo: A must yield 10 of its own and B its 4) — with
  the old `app.py` it fails with **`assert 14 == 10`**, the issue's own number. New
  `test_database.py::TestMatchesSessionTarget` covers the predicate directly (match, normalised
  case/spacing/hyphens, a different target, a target-less frame, a target-less session). `just lint`
  clean (0 basedpyright errors); full suite **1742 passed, 1 skipped**.
- **Not done.** A frame with no `OBJECT` is still accepted by every session whose filter/rig/night
  matches, so a target-less frame shot between two targets can land in either — deliberate, because
  `get_session()` really does let such frames join those sessions; dropping them would lose frames
  from a legitimate session.


## Current work focus — raw vs finished frame counts, honest session dates, off-centre crops (issue #38, **implemented 2026-12-30**)

Issue [#38](https://github.com/geeksville/starbash/issues/38) (0.3.14): three small things from a
user's runs, all taken.

- **(1) Sessions counted raw and finished frames together.** Two nights of the Pacman Nebula showed
  340 and 668 frames when 318 and 667 were raw. The stored `num_images` is an *index-time*
  aggregate: it counts every indexed light frame of that target, including the stacks an earlier run
  wrote back into the output folder — while the pipeline never consumes those
  (`get_session_images(processed_ok=False)`). **Fix:** `Starbash.session_frame_counts()` returns
  `(raw, finished)` from the same query and the same `fits.is_processed_frame()` predicate the
  pipeline uses, `load_sessions()` puts them in the row, and the *Frames* column renders
  "318 raw + 22 finished" (via the new `Column.row_fmt`, which sees the whole row so the services can
  keep returning plain data).
- **(2) Session dates did not match the evening they were shot.** Sessions from December 21 and 22
  both read `2026-12-22`: the *Start* column printed the stored UTC stamp verbatim. **Fix:**
  `to_local_datetime()` (shared with `to_shortdate`) and a *Start* column showing local
  `YYYY-MM-DD HH:MM`. `to_shortdate()` itself is deliberately unchanged — its value goes into output
  *filenames* (`context["date"]`), so changing it would rename products and redo work.
- **(3) Crops were always centred.** **Fix:** `crop_rectangle()`/`crop_files()` take
  `offset_x`/`offset_y` in pixels (positive is right/down), clamped so the crop stays inside the
  image, and `starbash-recipes/common/crop.toml` declares both (default 0 = today's behaviour). The
  recipe file is edited in the submodule and **handed over staged** — the recipe repo's owner pushes
  it, then `starbash-recipes` is bumped (issue #33's pattern).
- **Tests** (the two behavioural ones were shown to fail pre-fix): `test_crop.py`'s offset/clamp/
  validation cases, `test_app.py::TestSessionFrameCounts` (a raw frame + a `STACKCNT` stack count as
  `(1, 1)`), and the GUI column tests — with the old columns in place the page renders "340" for the
  row that now reads "318 raw + 22 finished".
- **Not done:** the dashboard headline totals still sum `num_images` (they answer "how much did I
  shoot"), and the CLI's session tables are unchanged — the shared helper makes both small follow-ups.

## Current work focus — a selection that goes A → B → A left B on disk (issue #34, **fixed 2026-12-30**)

Issue [#34](https://github.com/geeksville/starbash/issues/34) (0.3.14, Windows, toml-repo 0.1.8): with target
A already selected, clicking B on *Targets* and then A again left the page saying *"Will process: A"* while the
**run processed B** — which could have replaced B's results.

- **Root cause (upstream).** `toml_repo.Repo.write_config()` skips the write when the config text equals
  `Repo._as_read` — the text as *originally read from disk* (set in `__init__`, never refreshed after a write).
  So A → B → A looked like "unchanged": the third write was dropped and the file kept B. The page renders its
  in-memory `Selection`; the run builds its **own** `Starbash` (the threading rule — a worker never shares the
  GUI's SQLite connection) and reads the file, so it saw B. Verified in toml-repo 0.1.8 *and* on its
  `origin/main`; there is no public API that refreshes that cache.
- **Fix.** `starbash/toml.py` gains `write_config_fully(repo)`: it calls `repo.write_config()` and then re-syncs
  `_as_read` to what is now on disk. All three write sites use it — `Starbash.add_local_repo`,
  `Starbash.remove_repo_ref` and `Selection._save` — so every persisted-config path is covered.
- **Upstream (prepared, handed over).** The durable fix is `write_config()` updating `self._as_read` after the
  write; that change sits in the **`toml-repo` submodule working tree** (`src/toml_repo/repo.py`, plus its own
  regression test `tests/test_repo_write_config.py`) for the maintainer to commit/push as **0.1.9**. Once the
  pin moves, `write_config_fully`'s re-sync is a no-op and gets removed. (The upstream test is deliberately
  *not* in the tree yet: starbash's suite collects `toml-repo/tests/` and runs it against the **installed 0.1.8
  wheel**, so it would fail here until the release lands.)
- **Tests.** `tests/unit/test_selection.py::TestTheConfigFileMatchesMemory` — two `Repo` objects over one file,
  the way the page and the run use them: A on disk, then B, then A again; the run must still see A. With the old
  `selection.py` it fails with **`assert ['ngc7000'] == ['m42']`**, exactly the reported bug. The upstream test
  fails the same way without the `_as_read` line (validated against the submodule source: 40 passed, 1 skipped,
  plus the new test green).
- **Note for future test authors.** toml-repo *discards* a directory config with no `[repo]` table (it returns
  the default instead), so a `Repo` over a fixture's empty `starbash.toml` loads as "no config at all" — write a
  `[repo]` table when a test needs a config to survive a reload.
- **Follow-up done (2026-12-30).** toml-repo **0.1.9** shipped the durable fix and the pin moved, so
  `write_config_fully()` is **gone**: the three call sites use `repo.write_config()` again. The guard
  still bites without the library fix — with 0.1.8's behaviour restored (a throwaway pytest plugin
  that puts the stale `_as_read` back after each write), `TestTheConfigFileMatchesMemory` fails with
  `assert ['ngc7000'] == ['m42']`, i.e. B left on disk.


## Current work focus — a space in the output folder moved the outputs (issue #33, **fixed 2026-12-30**)

Issue [#33](https://github.com/geeksville/starbash/issues/33): with the output folder set to
`…\Starbash Output\processed`, the results went to `…\Starbash_Output\processed` — a folder the user
never chose (their own folder held only `starbash.toml`) — and a space *higher* in the path
(`C:\Users\Jane Smith`) made Starbash try to create `C:\Users\Jane_Smith`, which a standard user
cannot create, so the run could not start. Two layers:

1. `Processing._get_output_by_repo()` rewrote spaces in the **whole** resolved path, the repository
   root (the folder the user picked, or its parent) included. Only the part Starbash *generates* is
   ours to rewrite.
2. **Why the rewrite existed:** Siril's script parser splits arguments on whitespace and only honours
   a quote that **starts** a token. Measured with siril **1.4.4**: `cd "/tmp/a b"` ✅,
   `save "/tmp/a b/out"` ✅, `link light -out=/tmp/a b` ❌ exit 1 (nothing written),
   `link light -out="/tmp/a b"` ❌ (`Unknown parameter b", aborting`),
   `link light "-out=/tmp/a b"` ✅ (**3 links written**). So a path must be **one quoted token** — and
   our master/OSC recipes handed Siril several unquoted ones (`-out={output.base}`,
   `-out={process_dir}`, `cd {process_dir}`, `-bias=`/`-dark=`/`-flat=`, and an unquoted
   `load {…}` in both palettes). `tool/siril.py` additionally passed `-d {temp_dir}` — a *cache* path,
   and a Windows username can contain a space — to the **shell** unquoted.

**Fix.** `_get_output_by_repo()` now strips spaces only from the generated relative path, so the repo
root is used exactly as configured; `tool/siril.py` quotes `-d <dir>` (`quote_executable`); and the
recipes quote every path argument as one token (8 files in the **`starbash-recipes` submodule**):
`link frames "-out={process_dir}"`, `cd "{process_dir}"`, `stack … "-out={output.base}"`,
`calibrate … "-bias={input["bias"].full}"`, `load "{[…][0]}"`.

**Tests.** `tests/unit/test_output_path_spaces.py`: the chosen folder keeps its spaces and no renamed
sibling appears; a space *above* the repo is not rewritten; a static guard asserts every path
placeholder in every recipe's Siril script is a quoted token (Siril's own tokenising rule); and a
**real Siril** run of `master/bias.toml` with a space in *both* `process_dir` and the master output
directory. Each half was proven separately — restoring the old `processing.py` fails the two core
tests, restoring the unquoted recipe fails the guard + the real-Siril test. `just lint` clean
(0 basedpyright errors); full suite **1736 passed, 1 skipped**.

**Delivery note.** The recipes live in a submodule: `geeksville/starbash-recipes` must be committed and
pushed before this branch's pointer bump is valid (a dangling gitlink makes CI's recursive checkout
fail), and *released* users get the fix with the next recipes **tag** — the recipes URL is
`…/starbash-recipes/v${version}` and the submodule is only the fallback.

**Not done.** A third-party or user-authored recipe that hands Siril an unquoted path is still
space-unsafe: the core cannot quote inside someone else's script text (it would double-quote the
already-quoted `save "{…}"` uses). The guard test covers our recipes only.


## Current work focus — the pre-run disk warning named the wrong drive (issue #37, **fixed 2026-12-30**)

Issue [#37](https://github.com/geeksville/starbash/issues/37): with
`STARBASH_CACHE_DIR` on an external drive, starting a run warned *"this run may need
about 44.7 GB, but only 41.9 GB is free on C:"* — the cache drive had 156 GB free — and
the estimate was several times the ~7.3 GB the target's cache folder actually held after
a stack-only run. Two independent faults, both in `src/starbash/plan.py`:

- **The wrong drive.** `check_disk_space()` measured the cache and both output repos, then
  compared the *whole* estimate with whichever volume had the *least* free space. Almost
  all of a run's bytes are cache working copies, so an output drive on another (fuller)
  volume was compared against a number that was never going to land there.
- **Sizing from the wrong frame.** `estimate_run_bytes()` sized every frame of a session
  from the session's *representative* image (`image_doc_id`, the first frame that created
  it). A processed product that happens to sit in the raw folder can be that representative
  — a 32-bit RGB stack standing in for 16-bit raw sub-frames — so one finished file
  inflated the whole session.

**Fix.** `_disk_roots()` now returns `(directory, share)`: the cache takes the whole working
set, the output repos only the final products (`_OUTPUT_SPACE_SHARE = 0.1`). Each volume is
checked against its own share, and `_worse_off()` reports the one a user should hear about
(biggest shortfall when any is short, else the least free space);
`DiskEstimate.describe()` now names the volume its numbers are about. For the size, the
cheap path (the representative's headers, no file touched) is kept only when that frame
really is a raw sub-frame — otherwise the session is sized from its own raw frames via
`Starbash.get_session_images()`, the same selection the pipeline uses. Because
`get_session_images()` matches one filter/telescope/night rather than one target, `plan.py`
also drops frames carrying a *different* `OBJECT` (`_is_session_frame`) — the new cube test
caught another target's same-night frame being counted. The raw/processed test
(`HISTORY` / `STACKCNT` / `NAXIS` > 2) is now one shared predicate,
`fits.is_processed_frame()`, used by **both** `app.py` and `plan.py` so they cannot drift.

**Tests.** `test_plan.py`: `TestDiskSpacePerVolume` (a short cache is checked against the
whole estimate; the issue's 44.7 GB need / 41.9 GB output free / 156 GB cache free layout
gives **no** warning), `TestEstimateRunBytesSizesRawFrames` (a session whose representative
is a processed cube estimates the same as the equivalent all-raw session), `TestFrameBytes`
(the planes formula, moved off the old end-to-end colour test), and
`test_a_processed_cube_does_not_size_a_session` (replaces
`test_a_color_frame_costs_more_than_a_mono_one`, which encoded the old
"a cube counts as raw" behaviour — the pipeline already skipped cubes as light inputs). New
`test_fits.py` covers `is_processed_frame()`. Design record:
`doc/plans/disk-space-estimate.md`.

**Verified.** `just lint` clean (basedpyright 0 errors); full suite **1732 passed, 1 skipped**.
(The 3 local failures and 32 `private/` collection errors were the dev container's broken
`/mnt/fast_stick` mount — `/home/vscode/.cache/starbash` is a dangling symlink into it; every
one passes with `STARBASH_CACHE_DIR` pointed at a working directory.)

**Not done.** The estimate is still an upper bound that assumes a first full run: it does not
look at which doit tasks are already up to date, so re-running only a finished target's later
stages still reports the whole working set (issue #37's third suggestion). The GUI-triggered
warning still runs `get_session_images()` per session on the GUI thread, so a very large
selection can add a short pause before a run starts. A new **`fix-issue` skill**
(`.agents/skills/fix-issue/SKILL.md`) records the report→merged-PR flow used here.

**Merged without CI (a one-time exception, 2026-12-30).** PR
[#39](https://github.com/geeksville/starbash/pull/39) landed as `4ff4353` and closed issue
#37, but **no CI check ran**: GitHub Actions was `degraded_performance` (incident *"Delays
in Actions runner group updates"*, open since 12:13 UTC) and every job sat at *"Waiting for
a runner to pick up this job…"* with `runner_name: null`, `steps: 0`. The trigger was **not**
at fault — `ci.yml` already had `pull_request:` (whose `branches` filter matches the
*base*, so `['**']` covers all PRs; the queued `pull_request` run is the proof), the repo is
public (so no minutes limit), `environment: ci` has `protectionRules: []`, and there are 0
self-hosted runners. Evidence stood in for CI: lint clean, 1732 passed, and the 3 new test
assertions fail on the pre-fix `plan.py`. The outage exposed a real waste — every branch push
fired the three-OS matrix **twice** (once for `push: branches: ['**']`, once for the PR) — so a
follow-up commit (`659b28f`, unpushed, on this branch) limits `push` to `main`, adds
`concurrency: ci-${{ github.workflow }}-${{ github.ref }}` with `cancel-in-progress:`, and a
`workflow_dispatch:` escape hatch. It needs its own PR: `gh pr merge` was deliberately run
**without** `--delete-branch` so that commit would not be discarded with the branch.


## Current work focus — published pages must be valid UTF-8 (issue #29, **fixed 2026-12-30**)

Issue [#29](https://github.com/geeksville/starbash/issues/29) (0.3.14, Windows, Python 3.13):
`sb publish github` wrote the target pages in the **Windows system encoding** (cp1252), not UTF-8, and
GitHub names non-UTF-8 files as a cause of failed Pages builds.

- **Root cause.** `Path.write_text()` without `encoding=` uses the platform default. Two calls in
  `publish/github.py` did exactly that — `(posts / page_name).write_text(post)` (the per-target page) and
  `(self.site_dir / "index.md").write_text(index)` — and every target page contains `·` (the citation line
  in `templates/report/target.md.jinja` joins its parts with `' · '`), which cp1252 writes as the single
  byte `0xb7`. The same omission sat in `github_service.py` (reading `README.md.jinja`, which contains `…`,
  so the bootstrapped repository's README was mojibake on Windows), in `toml.py`'s TOML-template loader
  (latent: no TOML template has non-ASCII yet) and in the credentials file.
- **Fix.** An explicit `encoding="utf-8"` at each of those six sites. Everything else on that path was
  already correct: the other site files (`_config.yml`, `Gemfile`, `default.html`, `export.json`, the
  release manifest) pass it, Jinja's `PackageLoader` decodes templates as UTF-8, and tomlkit's `TOMLFile`
  always opens with UTF-8.
- **Rejected.** The issue's `PYTHONUTF8=1` workaround (every user would have to remember it) and
  ASCII-only output (the report deliberately uses `·`/`—`).
- **Tests.** `tests/unit/test_publish_github.py`: a behavioural test publishes a target with
  `Path.write_text` patched so an *un-encoded* write falls back to cp1252 — the way Windows behaves — and
  requires every published text file to decode as strict UTF-8 (pre-fix it fails with
  **`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb7`** — the reporter's exact finding); plus an
  `ast` guard that every `read_text`/`write_text`/text-mode `open()` in `src/starbash/publish/*.py` and
  `starbash/toml.py` names its encoding (also fails pre-fix). The helper records why patching `locale`
  cannot drive this test: CPython's `open()` reads the *C* module's `_locale.getpreferredencoding`.
  `just lint` clean (0 basedpyright errors); full suite **1750 passed, 1 skipped**.
- **Not done.** Only the publish path and `toml.py` are guarded; the rest of `src/` is unaudited (a
  repo-wide guard needs the remaining sites fixed first).


## Current work focus — a console that cannot encode our output must not kill the command (Sentry STARBASH-4G, **fixed 2026-12-27**)

`sb repo add <path>` on a Windows console whose code page is cp1252 died before
adding anything with `UnicodeEncodeError: 'charmap' codec can't encode character
'\U0001f680'` — the startup banner's 🚀 — and then died *again* while reporting it
(`ReindexView.__exit__` → `finish()` → `_line` → `console.print`), so that error was
all the user ever saw.

Two facts together: our output is full of non-ASCII (🚀, `✅`/`❌`, the run tree's
`✓`/`⊘`/`✕`, `…`/`→`/`—`), and a non-UTF-8 console hands Python a **`strict`**
`TextIOWrapper`, so *any* unrepresentable character raises. Rich's legacy-Windows
renderer writes unstyled segments straight to that stream
(`LegacyWindowsTerm.__init__` does `self.write = file.write`), so one emoji in a
*buffered* log line is fatal — which is why it surfaced inside `add_local_repo`
rather than at the banner. Reproduced in the container with
`PYTHONIOENCODING=cp1252:strict` (control write raises; after the fix the banner
prints as `? Starbash 0.3.13 starting!` and the run completes).

**Fix.** `src/starbash/os.py` gains `make_output_encoding_safe()` — `reconfigure(
errors="replace")` on `sys.stdout`/`sys.stderr` (duck-typed via `getattr`, so a test
double or `None` under `pythonw` is skipped), called from `Starbash.__init__` before
anything is printed. The *encoding* is untouched, so a modern terminal is unaffected
and nothing becomes mojibake; an unrepresentable character becomes `?`. Doing it on
all platforms also covers a POSIX shell under `LC_ALL=C`. Additionally,
`remap_expected_errors()` now maps `UnicodeEncodeError` → `NonSoftwareError` with an
**ASCII-only** message (`ascii()` escapes the offending character) that names the
encoding and suggests `chcp 65001` — it has to be printable on the terminal that
just failed. Rejected: ASCII-only output (the run tree's glyphs *are* the UI) and
`SetConsoleOutputCP(65001)` (global console state, and mojibake unless the stream's
encoding changes in lockstep).

**Tests.** `test_os.py::TestMakeOutputEncodingSafe` (raises before / writes
`b"? Starbash"` after; encoding kept; `StringIO`/`None`/closed stream left alone);
`test_app.py::TestRemapExpectedErrors` (the remap, ASCII-only, `chcp 65001`; an
unrelated error passes through) and a `TestStarbashLifecycle` case asserting
`__exit__` never calls `analytics_exception` for it. Design record:
`doc/plans/console-encoding.md`.

## Current work focus — clicking **Cancel** now really stops a run (issue #28, **fixed 2026-12-30**)

Issue [#28](https://github.com/geeksville/starbash/issues/28) (0.3.13, Windows): a run started on the
wrong target could not be stopped from the GUI — **Cancel** only relabelled the caption, and the user
had to kill `starbash` and `siril-cli`.  Confirmed in the code: `jobs.process_job()` checked its token
*before* `run_all_stages()` and never again, no core code checked one at all, and nothing killed a
tool that was already running.

- **Root cause (two gaps).** (1) The token was only ever a *pre-run* check, and `run_all_stages()` is
  one long call, so a Cancel during it had no effect.  (2) `tool_run_streaming` had no cancel path,
  and its *timeout* path was itself incomplete: `shell=True` makes the direct child a **shell** that
  forks the real tool, so `process.kill()` killed only the shell and left the tool (and its output
  pipes) alive — measured, not assumed.
- **Fix.** `CancelToken`/`JobCancelled` now live in a Qt-free `src/starbash/cancel.py`, re-exported by
  `ui/qt/workers.py` so no import site changed.  `Processing(sb, cancel_token=…)` keeps the token and
  publishes it as `context["cancel_token"]`; `MyReporter.execute_task` (doit's "about to run a task"
  hook) checks it, so the *next* task never starts; `tool_run_streaming(cancel=…)` kills the running
  child through `kill_process_tree()` (own process group/session; `taskkill /T` on Windows) and raises
  `JobCancelled`; `_run_jobs` re-raises the `JobCancelled` doit swallows behind exit code 3, so
  `Worker.run` reports "Cancelled." and nothing is filed to Sentry.
- **Tests** (both behavioural ones were confirmed to fail pre-fix):
  `test_doit.py::TestCancelStopsTheRun` (a real doit run stops before the second task; pre-fix it
  finished with exit code **0**),
  `test_tool.py::TestToolRun::test_a_cancelled_tool_is_killed_and_reported_as_cancelled` (a real 30 s
  child killed in ~0.25 s), plus `test_processing.py::TestRunJobsReportsDoitError`'s cancellation case
  and `TestContextCarriesTheCancelToken`.
- **Not done, by decision:** the issue's second half — a *forced* kill (Task Manager, power cut) still
  loses the finished steps, because doit's `dbm` backend writes its DB only in `Dump()`, which closes
  the handle.  With Cancel working there is no longer a reason to force-kill a run; the dump-and-reopen
  fix is written up in the plan for a future follow-up.  The in-process Python tool also cannot be
  interrupted mid-action (it stops between tasks), and an in-flight reindex is not interrupted either.

## Current work focus — a full disk is a message, not a crash (Sentry STARBASH-4K **and** STARBASH-4J, **fixed 2026-12-27**)

Two reports, one bug. STARBASH-4K (`op: gui.process`, 0.3.13, Windows) is the disk
already being full *before* the run: doit's **dependency DB**
(`<cache>/doit.db`, `dbm` backend) cannot be written, and SQLite reports it as the
*string* `disk I/O error` — `dbm.sqlite3` re-raises that as a plain `dbm.error`
(not an `OSError`). STARBASH-4J is the same thing *mid-run*: StarNet could not
write its TIFF (`Cannot write TIFF file` / `IO error writing tag data`), that task
failed, and then doit's own bookkeeping hit the full disk too (`DbmDB.remove()` from
`_handle_task_error`, `DbmDB.dump()` from `Runner.finish()`). Both end the same way:

- `DoitMain` swallowed the exception and returned exit code 3; `_run_jobs` raised
  the opaque `RuntimeError: doit processing failed with exit code 3: disk I/O
  error` (the STARBASH-4F `last_error` capture already got us the cause).
- `remap_expected_errors()` passed the `RuntimeError` through (it is not an
  `OSError`/`OperationalError`), so `analytics_exception()` **filed it as a crash**
  and `__exit__` raised a bare `typer.Exit(1)` — whose `str()` is `""`. The CLI
  prints the message itself; the GUI's job worker only has `str(exc)`, so the
  dialog read **`Failed: Exit`** (verified live: reverting the fix makes the new
  GUI test fail with `assert 'disk is full' in 'Exit'`).

The 4J/4K difference that matters is the *shape* of the captured error — bare
`OperationalError` vs. a **wrapped** `dbm` error — which is why `disk_error_cause()`
walks the chain.

**Fix.** `src/starbash/exception.py` gains `DiskFullError(NonSoftwareError)` and
`disk_error_cause(exc)` — the latter walks `__cause__`/`__context__` for the first
disk/IO-looking message (SQLite's `disk I/O error`, `database or disk is full`,
`No space left on device`, a bare `OSError`, …), because the useful error is always
wrapped. `_run_jobs` calls it on any exit code other than 0/1 and raises
`DiskFullError` (message names the cache dir and what to do); an unrelated exit-3
stays a `RuntimeError` — a task-graph conflict is a *bug* and must still be
reported. `src/starbash/app.py` gains `UserFacingExit(typer.Exit)` (carries the
message; `_plain_text()` strips Rich markup) and `__exit__` raises it instead of a
bare `typer.Exit(1)` — Click reads only `exit_code`, so the CLI is unchanged, while
the GUI's `Worker.run` (which reports `str(exc)`) now shows the real message. That
fixes *every* `NonSoftwareError` in a GUI job (missing repo, OS error, …).

**Tests.** `test_exception.py::TestDiskFullError`/`TestDiskErrorCause` (taxonomy;
wrapped chain, OSError, unrelated, cyclic); `test_processing.py::TestRunJobsReportsDoitError`
(disk cause → `DiskFullError`, unrelated exit-3 → `RuntimeError`);
`test_app.py::TestStarbashLifecycle` (the Exit carries the message, markup stripped,
no `analytics_exception`); `test_gui.py::test_a_disk_full_run_shows_the_message_not_just_exit`
(end to end through a real `Starbash` + `Worker` + `Page.start_job`). Design record:
`doc/plans/disk-full-error.md`.

**Not done.** The pre-run disk warning is still warning-only, and `doit.db` is not
moved/recreated on failure — the user restarts the run once space is freed.

## Current work focus — issue #27 GUI feedback: run caption, disk warning, and options before the first run (**Phases A–E implemented 2026-12-24**)

Issue [#27](https://github.com/geeksville/starbash/issues/27) asked for three GUI
things: set options before a target's first run, show what is about to run, and warn
about disk space. Plan (with my assessment + the user's decisions):
`doc/plans/ui-fixes-plan.md`. **All five phases are built.**

- **New core module `src/starbash/plan.py`** (display-free — the `cli-live-display.md`
  rule): `summarise_selection(sb) -> SelectionSummary` (per-target session/frame
  counts + the `describe()` one-liner, mirroring `run_all_stages`: light sessions
  only, no-`OBJECT` skipped, names normalised), `estimate_run_bytes()` (sizes frames
  from the stored `NAXIS`/`BITPIX` headers — no file I/O — × a documented
  multiplier), `check_disk_space()` / `disk_warning()` / `DiskEstimate`, and the
  light `TargetPlan` dataclass.  `plan.py` must stay importable without `doit`
  (importing `processing` there was a cycle basedpyright rejected).
- **`Processing.plan_target(sb, target)`** lives in `processing.py` (where the graph
  builder is).  It builds the target's *preflight* graph — the same code path a run
  uses — which materializes its `.starbash` config, then reports stages/size.  A new
  `Processing.planning` flag makes `ProcessedTarget.close()` **skip
  `_generate_report()`**, so a plan never stamps `about.generated_at` — which is what
  `ProcessedTarget.has_run` keys on.  (The first attempt did stamp it, which is how
  this was caught.)
- **`ProcessedTarget.has_run`** = `about.generated_at` present → the "processed, not
  merely planned" marker.  `services.load_targets()` now merges the processed repo's
  dirs with every *indexed* target, tagging rows `processed` and giving them a
  `label` (`m42 (not yet processed)`); `TARGET_COLUMNS` shows that label.
- **Targets page**: selecting an unprocessed target plans it off the GUI thread (its
  own `Starbash`, `BusyIndicator`) and then loads its options through the ordinary
  `stage_options()` path — so the first run honours what the user set.  Planning is
  best-effort: a partial plan still leaves a usable config.
- **Disk warning** (`EVENT_DISK_WARNING`, published at preflight, *warning only* —
  never a gate): the Processing page confirms before a run that looks too big and
  shows the message beside the button; both CLI handlers print the line.  It is
  wrapped in try/except — a warning must never break a run (the `FakeSb` preflight
  tests proved that).
- **Tests**: new `tests/unit/test_plan.py` (summary wording, estimate
  proportionality/planes, disk short/roomy, the warning event, `plan_target`, the
  planned-vs-processed marker), new Processing-page tests (caption, disabled when
  empty, disk confirm), a new Targets-page test (an indexed target is listed, marked,
  and planned on selection), and `test_targets_page.py`'s `_make_target` fixture now
  writes `about.toml` with `generated_at` (a real processed target always has one).
- **Phase E — the Sessions write-back**: `services.select_session(sb, session)`
  narrows the *one* `Selection` (target + night + filter + image type + rig), so
  "process this session" needed no second scoping concept.  The Sessions page gains
  **Use as selection** (re-reads just the filter panel, so the write is visible
  without dropping the row highlight) and **Process only this session…** — which
  confirms first, saying outright that this is a *single-night* stack, then narrows
  and emits `processRequested`.  `MainWindow` connects that generically (like
  `contextChanged`) and routes it to `ProcessingPage.start_run()` — the same path
  the wizard's *Process all my targets* uses.
- **Large-run confirm** (user decision): the Processing page asks before starting a
  run **only above 50 sessions** — `process.confirm_above_sessions` /
  `preferences.DEFAULT_CONFIRM_ABOVE_SESSIONS`, `0` = never ask, exposed as a
  spinbox on the Settings page.  A small run is quick, so asking is friction.
- **Not done**: the `disk.space_multiplier` preference and the `gui.md` §5 glossary.
- **Lint harness fix (same day)**: `just format` no longer runs a bare
  `sed -i 's/[[:space:]]*$//' src/**/*.py tests/**/*.py`.  It was redundant
  (`ruff check --fix` fixes W291/W293 and `ruff format` normalises the rest — proven
  by injecting trailing whitespace into `tests/gui_integration/qtmovie.py` and
  watching `just lint` strip it), it globbed only one level deep (125 files vs
  ruff's 203), it was a no-op on a clean tree, and GNU sed's `-i` left `sedXXXXXX`
  temp files behind in `tests/gui_integration/` whenever the run was interrupted —
  three times during this work.

## Current work focus — Windows: the cache directory was re-indexed as light frames (**fixed 2026-12-24**)

Issue [#26](https://github.com/geeksville/starbash/issues/26): processing a target
again on Windows made the stack grow every run (slower, more disk, Sessions
listing `mixed`/`LP_Starless`/`LP_StarMask_R` entries that do not exist).

- **Root cause.** `Starbash.reindex_repo()` skipped only the `recipe` kind.  The
  user's **preferences** repo *is* the config directory, and on Windows platformdirs
  puts the cache **inside** it (`%LOCALAPPDATA%\geeksville\starbash\Cache`), so the
  pre-run re-index globbed `Cache\processing\**\*.fit` (earlier runs' work copies)
  and added them as lights.  Linux keeps `~/.config` and `~/.cache` apart, which is
  why it looked Windows-only (setting `XDG_CACHE_HOME` inside the config dir
  reproduces it).  Reproduced locally with a nested cache dir before fixing.
- **Fix** (`src/starbash/app.py`).  New module constant
  `_NON_IMAGE_SCAN_KINDS = {"recipe", "std-recipe", "preferences"}`; the guard is now
  `repo_kind not in _NON_IMAGE_SCAN_KINDS` (`std-recipe` covers the local submodule
  recipes, also `file://`).  Defence in depth: after globbing, frames under
  `get_user_cache_dir()` are dropped -- only when the cache dir is inside the scanned
  path, so a normal image repo pays nothing -- so "never index our own work copies"
  holds even if `STARBASH_CACHE_DIR` points into an image folder.
- **Tests** (`tests/unit/test_app.py::TestReindexRepo`): a parametrized
  "skips repos that never hold images" (recipe/std-recipe/preferences), the exact
  Windows layout (cache nested in the config dir) asserting the images table stays
  empty, and an image repo containing the cache keeping only its real frames.  All
  four fail on the old code.  Two existing tests relied on the bug (they expected the
  preferences repo's scan to report progress) and now add a real image repo:
  `TestReindexRepos::test_reindex_repos_reports_progress_on_the_event_bus` and
  `tests/unit/test_cli.py::test_repo_reindex_reports_each_repo`.
- **Verified.** `just lint` clean (basedpyright 0 errors); full suite **1669 passed,
  1 skipped**.  Design record: `doc/plans/windows-cache-reindex.md`.
- **Not done.** Existing users' bad rows are not cleaned automatically -- the issue's
  workaround (`STARBASH_CACHE_DIR` outside the config dir, delete the stale `Cache`,
  `sb repo reindex --clean`) still applies.

## Current work focus — observer site coordinates (`SITELAT`/`SITELONG`) leaked in generated FITS (**implemented 2026-12-14**)

Shared/exported FITS files (`stacked_Ha.fits` in a `fat` `export.zip`, final
products) copied the observer's `SITELAT`/`SITELONG` from the source frames, so a
precise pair — effectively a home address — leaked with every shared target.

- **Fix.** `src/starbash/fits.py` gains `SITE_COORD_KEYS`, `round_site_coordinates()`
  (rounds the two cards in an astropy `Header` in place, preserving comments) and
  `sanitize_site_coordinates()` (update-mode file rewrite, flush only when changed —
  pixel data never touched). Default is the **nearest whole degree** (~100 km).
- **Where it runs.** `doit._sanitize_output_headers(task)` (called from
  `ToolAction.execute`, right after `_normalize_declared_outputs`, before
  `_stamp_task_attribution`) rounds every FITS target of a tool action — stacked
  frames, masters, intermediates and finals — inside the producing task, so doit
  snapshots the already-rounded file and incremental builds are unaffected (same
  invariant as `ATTRSESS` on `stacked*.fits`, `doc/plans/import.md` §12.4.3 / Q4a).
  `importing.copy_channels_to_target()` also scrubs the imported `stacked_<CH>.fits`
  (another observer's coords) without touching the user's source file.
- **Not applied** to source frames, and no recipe reads the two keys (checked in
  `starbash-recipes`), so rounding is behaviour-neutral downstream. This complements
  the existing `repo.metadata_blacklist` (which already drops the pair from reports
  and `.starbash/*.toml`).
- **Tests / docs.** `tests/unit/test_site_coordinates.py` (rounding, comment
  preservation, no-op paths, precision, pixel-data survival, `_sanitize_output_headers`
  over FITS/non-FITS/missing targets, import path). Plan:
  `doc/plans/pii-site-coordinates.md`. `just lint` clean; full suite green
  (1665 passed, 1 skipped).

## Current work focus — `test_editor_pane_is_hidden_until_a_row_is_selected` flake: the async sessions rebuild (**fixed 2026-12-14**)

`just test` failed once under xdist (`gw28`) at
`tests/unit/test_targets_page.py::test_editor_pane_is_hidden_until_a_row_is_selected`:
`assert page._editor.isVisible() is True` → `assert False is True`.  It passes in
isolation, and it is *not* related to the config-home leak above (that is
`test_workflow.py`).

- **Root cause: a race in the *test*, not in the page.**  `TargetsPage.refresh()` shows
  the stage list synchronously but parses `sessions.toml` off the GUI thread
  (`_request_sessions` → `run_async`); its completion calls `_on_sessions_loaded` →
  `_rebuild_tree()`, which *replaces the tree items and clears the selection*.  The test
  selected the `crop` row and then asserted visibility: if the rebuild landed in the
  `qtbot.wait(20)` between them the selection was wiped, `_clear_editor()` ran and
  `_detail` was hidden.  On an idle machine the file read wins the race; on a loaded
  xdist worker it does not.
- **Reproduced deterministically.**  Delaying `_load_session_options_job` (monkeypatch,
  `time.sleep(0.3)`) fixes the ordering: select, then let the load land → the editor is
  hidden even though the row was selected.
- **Fix (test-side).**  New `_settle_sessions(page, qtbot)` helper
  (`waitUntil(page._pending_sessions_path is None)`) — the wait `_refresh_and_wait`
  already used inline, now shared — called after `refresh()` in the five tests that then
  *touch* the tree: the two editor-tab/tall-enough tests, the failing one,
  `test_overridden_values_are_bright_and_defaults_dim` (holds an item reference across a
  `_refresh_param_row`) and `test_target_link_opens_on_activate_not_on_click` (holds an
  index across two emitted signals).  Tests that only *re-read* `_stage_items` /
  `_param_items` after the rebuild are safe — it re-renders from `_current`.
- **Regression test.**  `test_a_selection_survives_a_late_session_load` is the
  delayed-job scenario above; verified it fails with the `_settle_sessions` call removed.
- **Verified.**  `tests/unit/test_targets_page.py` × 5 under xdist: 38 passed each run;
  `just lint` clean.

## Current work focus — `test-integration` selected an unlicensed rc-astro instead of the GraXpert fallback (**fixed 2026-12-14**)

`just test-integration` failed on the user's machine at
`tests/integration/test_workflow.py::TestProcessAutoWorkflow::test_verify_process_auto_executes`
with `Failed` rows for every `blur_exterminator` (`rc-astro` bxt): "BlurXTerminator is not
licensed on this computer".  The run *should* have fallen back to the free GraXpert
implementations of the `deblur`/`denoise` roles (`deconv-obj` / `grax-denoise`) — and it
does, but only when the tool is known to be unavailable.

- **Root cause: a cross-test cache leak, not a product bug.**  `Tool.is_available` caches
  its answer per process, and `tests/integration/test_import_url.py`'s
  `real_tool_config_home` fixture deliberately restores the machine's real config home for
  its one test (so StarNet + the rc-astro licence are visible) — but re-probed the tools
  only on the way *in*.  When it handed the isolated config home back, the cached
  "licensed"/"configured" answers stayed, so `test_workflow.py` (which collects and runs
  *after* it, alphabetically, and never touches the real home) planned against an rc-astro
  it cannot run.  `tests/conftest.py` hides `XDG_CONFIG_HOME`, which is exactly why the
  real probe says *licensed* while the real run says *not licensed*.
- **Fix.**  New `tests/conftest.py::invalidate_config_home_tools()` (+ `CONFIG_HOME_TOOLS`)
  re-probes `starnet`/`rc-astro`; `real_tool_config_home` now swaps the env with
  `monkeypatch.context()` and calls it both before the run *and* after the isolated home is
  restored; `test_workflow.py::workflow_environment` calls it too, so the module always
  plans against its own (isolated) environment.  Availability is a per-process cache, so a
  config-home swap has to invalidate it in *both* directions.
- **Regression test.**  `test_import_url.py::test_real_tool_config_home_does_not_leak_tool_availability`
  (runs right after the import test, same module) asserts the cached answer still matches a
  *fresh* probe rather than a literal value, so it holds whether or not the machine has
  these tools at all.  Verified it fails ("starnet leaked True") with the teardown
  invalidation removed.
- **Verified.**  `just test-integration`: **15 passed in 2775.99s (0:46:15)** — the fallback
  does real GraXpert deconvolution/denoise, so it is ~7x slower than the old instant
  rc-astro failure.  Live evidence in the run's `processed/<target>/`:
  `dco_bk_crop_stacked*.fits` + `denoise_dco_*.fits` present, no `bx_*`/`nx_*`;
  `ic434/.starbash/run-log.toml` records `deconv-obj`/`grax-denoise` and no
  `blur_exterminator`.  `just lint` clean; `test_stage_roles.py` + `test_tool.py` 189 passed.
- **Note.**  This is the integration suite exercising the 2026-12-13 rc-astro licence probe
  on a *licensed* dev machine: without the leak fix the probe's own correctness is masked.

## Current work focus — doit's swallowed "exit code 3" surfaced, and batch-level stage conflicts auto-resolved (**fixed 2026-12-14**)

Sentry **STARBASH-4F** (`RuntimeError: doit processing failed with exit code 3`,
release 0.3.11, Windows/conda) was the *opaque* face of a real problem. Reproduced,
exit code 3 is doit's own task-graph validation (`TaskControl.__init__` →
`set_implicit_deps`):

```
ERROR: Two different tasks can't have a common target.
       '…/master_bias_gain0.fit' is a target for master_bias_s43 and master_bias_s41.
```

- **Root cause.** A file may only be written by one stage. `_build_target_tasks`
  resolves that **within one target/session graph** (see
  `doc/plans/stage-conflict-exclusion.md`), but **masters are built one session at a
  time and then run as ONE doit invocation** (`run_master_stages` →
  `_create_masters_by_type` → `_create_tasks(sessions, [None])`). Two different
  sessions claiming the same master file were never compared, so doit rejected the
  whole graph — *before any task ran* — and the actual cause went to stderr.
- **Why it looked like a crash.** `doit.doit_cmd.DoitMain.run` catches every
  exception, prints it and returns `3`; `_run_jobs` only saw the bare number (the
  code even carried a `FIXME` about it) and raised a message-less `RuntimeError`,
  which `analytics_exception` reports to Sentry.
- **Fix 1 — capture what doit swallows** (`src/starbash/doit.py`,
  `src/starbash/processing.py`). New private `_CapturingRun(Run)` (registered under
  `name = "run"` via `_StarbashDoitMain(DoitMain).DOIT_CMDS`) records the exception
  on the task loader (`StarbashDoit.last_error`, reset each `run()`) before
  re-raising; `_run_jobs` appends it to the `RuntimeError` and chains it with
  `from cause`. The message now names the file and both tasks.
- **Fix 2 — extend the priority rule to the whole batch**
  (`Processing._resolve_batch_conflicts`, called from `_run_all_tasks` before
  `doit.set_tasks`). First producer of each output file wins (batch is in priority
  order); later claimants are dropped with a warning. A task consuming a file only a
  dropped task would have made is dropped too; a file the loser *shared* with the
  winner is still produced by the winner, so its consumers keep running. So the run
  self-heals instead of aborting. This is deliberately a *batch* prune: every lost
  file has a surviving producer, so the per-graph caveat ("can't tell 'file is gone'
  from 'file is now produced by the survivor'") does not apply.
- **Tests.** `tests/unit/test_doit.py::TestDoitIntegration` (duplicate target → 3,
  `last_error` is `InvalidTask` naming file + both tasks; a run clears a stale
  error); `tests/unit/test_processing.py::TestRunAllTasksResolvesBatchConflicts`
  (dedupe, pass-through, lost-unique-output cascades, shared output keeps consumers,
  `_run_all_tasks` dedupes before doit, STARBASH-4F shape runs) and
  `TestRunJobsReportsDoitError` (cause included + chained).
- **Verified.** `just lint` clean (basedpyright 0 errors); 1349 unit tests pass
  (`-m "not gui"`), 283 gui tests pass. Design record:
  `doc/plans/stage-conflict-exclusion.md` → *Follow-up (2026-12-14)*.
- **Not done.** The conflicting sessions themselves are untouched — the first session
  in selection order wins the master file; the drop is logged, not persisted to the
  session's `[stages]` config.

## Current work focus — broadband stack's `.fits` members self-linked, `setref` failed (**fixed 2026-12-13**)

The first real `sb process auto` on ngc7822 — the whole point of
`doc/plans/multistar.md` — died in `stack_broadband` at `setref`:

```text
FITS error: failed to find or open the following file: (ffopen)
FITS error: bkg_pp_light_s233_00001.fits
Error in line 6 ('setref'): invalid input sequence.
```

- **Root cause.** `src/starbash/recipes/osc.py::_prepare_broadband_sequence()`
  copied each sequence member preserving its source suffix (`{frame.suffix}`). The
  calibrated broadband lights are **`.fits`** (e.g.
  `~/.cache/starbash/processing/ngc7822/bkg_pp_light_s233_00001.fits`), and Siril's
  `convert` names its output `<name>.fits`; given a source already named that, Siril
  **replaces the file with a link to itself**. Every `.fits` member became an ELOOP
  symlink (`cat` → "Too many levels of symbolic links"), so the sequence `setref`
  loads had no readable image 0. The plate was already copied as `.fit` — the
  original comment's "the lights are .fit, so they survive" was an unenforced
  assumption — which is why only the lights broke.
- **Fix** (`src/starbash/recipes/osc.py`): members are now always copied as `.fit`,
  whatever the source suffix, so `convert`'s output name always differs. Same reason
  the plate is `.fit`.
- **Test** (`tests/unit/test_broadband.py::TestBroadbandWorkDirectory::test_fits_members_are_copied_as_fit`):
  a `.fits` member is copied as `.fit`; it fails before the fix (output kept `.fits`).
  The two existing work-dir tests used `.fit` fixtures, so they never caught it.
- **Verified live.** A full `sb process auto` on ngc7822: `stack_broadband` and every
  downstream stage (`crop`/`background`/`blur_exterminator`/`noise_exterminator`/
  `palette_sho`/`starnet`/`veralux`/`merge_stars`/`thumbnail`) → Success;
  `stacked_bb.fits` (104 MB) and a regenerated `merged_SHO.jpg` produced. `just lint`
  clean; focused suites (test_broadband + test_doit + test_tool + test_processing)
  294 passed.
- **Design record:** `doc/plans/multistar.md` → *2026-12-13 follow-up*.

## Current work focus — Windows CI: Siril `save` over an open scratch file (**fixed 2026-12-13**)

`tests/unit/test_sho_palette.py` failed on the **Windows** runner only
(Python 3.14, `gw1`): Siril aborted the `palette_sho` script at `save SHO_OIII`
(rendered line 45) with `FITS error: failed to create new file (already exists?):
SHO_OIII.fit`, then `Error in line 45 ('save'): generic error` — for both the
`real-sii` (`save SHO_OIII`) and `synthetic-green` (`save SHO_SynGreen`) params.
Passed on Linux/macOS and locally (real Siril 1.4.4).

- **Root cause (in Siril, not the maths).**  `savefits()` in
  `src/io/image_format_fits.c` does `g_unlink(filename)` and *then*
  `siril_fits_create_diskfile()`.  On POSIX, unlinking a file still open as a
  PixelMath `$name$` operand works; on Windows the unlink fails (only a debug
  log), the file survives, and cfitsio then returns `FILE_ALREADY_OPENED`
  ("already exists?").  The recipe re-saved `SHO_Ha`/`SHO_SynGreen`/`SHO_OIII`
  on every boost/suppress/saturate step, so each second write hit a file Siril
  still held open.  (Which name trips first is Siril's per-name open-file state,
  hence it can look intermittent.)  This is the same `save ... "already
  exists?"` family already documented in `src/starbash/fits.py:20-29`
  (there, parallel runs racing Siril's shared config).
- **Fix** (submodule `starbash-recipes`).  Every intermediate after the base
  channels now has a distinct name — so no scratch file is ever written twice —
  and the maths/output names are unchanged.  `palette/sho.toml` uses `_b` boost /
  `_s` suppressed / `_f` final; `palette/hoo.toml` renames the rescaled copies
  `HOO_Ha_r`/`HOO_OIII_r`; `post/merge_stars.toml` renames the dimmed starless
  `starless_clean` and the broadband star layer `starmask_stars`.  Validated:
  render shows **0 duplicate saves** in all three (both palette variants, both
  `merge_stars` branches) and `tests/unit/test_sho_palette.py` → **15 passed**
  (real Siril).  This is the plan's Phase 3 "make palette scratch names unique".
  Tests pinning the old names were updated: `test_graxpert_background.py`,
  `test_tool.py`, `test_broadband.py`, `test_merge_stars.py`.  Design record:
  `doc/plans/duo-palette-orange.md` → *2026-12-13 follow-up*.
- **Commit note.**  The recipe lives in the `starbash-recipes` **submodule**, so
  the fix is a change in that working tree plus a main-repo submodule-pointer
  bump — both the user's to commit (`just lint` does not cover the TOML).

## Current work focus — a Ctrl+C (KeyboardInterrupt) is a clean stop, not a crash (**fixed 2026-12-13**)

Sentry reported `KeyboardInterrupt: null` from two traces, both inside
interpreter *shutdown*: one in `concurrent.futures.thread._python_exit`'s `t.join()`,
one starting `threading._shutdown`.  Reported by the user (correctly) as happening
during `sb publish github`.

- **Why it happened.**  `sb publish github` uploads Git blobs through a
  `ThreadPoolExecutor` (`publish/github_publish.py::upload_blobs`).  Since Python 3.9
  those workers are **non-daemon** and are joined at interpreter exit by
  `concurrent.futures.thread._python_exit`, which is registered via
  `threading._register_atexit` — hence the `threading._shutdown` →
  `t.join()` frames.  A Ctrl+C delivered around then raises `KeyboardInterrupt` in
  that join.  It reached Sentry through the **Typer integration**, which wraps
  `typer.main.except_hook` (the effective `sys.excepthook`); `ExcepthookIntegration`
  is already disabled, so `disabled_integrations` did not cover it.
- **Fix** (`src/starbash/analytics.py`).  `analytics_setup()` now passes
  `ignore_errors=[KeyboardInterrupt]` to `sentry_sdk.init`, so no integration can ever
  send a user interrupt as a crash (verified against the real sentry-sdk 3.0.2: a
  `KeyboardInterrupt` produces 0 envelopes, a `ValueError` 1).  `analytics_exception()`
  also gained a leading guard that returns `False` (do **not** suppress — the app still
  stops) for a `KeyboardInterrupt`.  `Starbash.__exit__` already ran `close()` on a
  `KeyboardInterrupt` (it is excluded from the report/`typer.Exit` branch), so the app
  still shuts down cleanly; only the reporting changed.
- **Tests** (`tests/unit/test_analytics.py`, 2): the setup test asserts our init
  options carry `KeyboardInterrupt` in `ignore_errors`; the exception test asserts
  `analytics_exception(KeyboardInterrupt())` returns `False` and never calls
  `sentry_sdk.capture_exception`.  `just lint` clean; full suite 1644 passed / 1 skipped.
- **Not done / left open.**  The non-daemon upload pool is inherent to
  `ThreadPoolExecutor`; no supported API makes its threads daemonic.  Exit code stays
  click's `1` for an abort (POSIX would be `130`) — not changed here.

## Current work focus — end of input skips a guided prompt instead of crashing (**fixed 2026-12-13**)

A Sentry report showed `sb user setup` (and bare `sb`'s first-run path) dying with
`EOFError: EOF when reading a line` out of `RichUserInteraction.text()` →
Rich `Prompt.ask` → `console.input()` → built-in `input()`.  This happens whenever
stdin is not readable: a pipe with no data, `sb ... </dev/null`, a closed stdin, or
a terminal that went away mid-question.  The traceback escaped the whole guided flow.

- **Fix** (`src/starbash/interaction.py`).  `RichUserInteraction.confirm()` and
  `.text()` now catch `EOFError` and return the prompt's `default` — exactly what
  pressing Enter (the documented "skip any question") already returns.  Each logs
  at info.  This is the *one* choke point every guided flow goes through, so it fixes
  `sb user setup`, bare `sb`'s `do_reinit`, `sb import`'s unclassifiable-channel
  prompt (`importing._default_ask`) and `resolve_dataset_citation`'s attribution
  prompts at once.  Terminal usage is otherwise byte-identical (the class docstring
  was updated to say so).  The Qt (`ui/qt/interaction.py`) and `AutoAccept`
  implementations never read stdin, so they were left alone.
- **Tests** (`tests/unit/test_events.py::test_rich_interaction_treats_end_of_input_as_skipping_the_prompt`):
  monkeypatches Rich's `Confirm.ask`/`Prompt.ask` to raise `EOFError` and asserts the
  default is returned for both bools and strings.  Verified the *real* path too, with
  an empty piped stdin: `text(... default='Ada')` → `'Ada'`, `confirm(... default=False)`
  → `False`.  `just lint` clean; full suite 1642 passed / 1 skipped.

## Current work focus — per-target report pages gain a pretty file tree (**implemented 2026-12-13**)

Each per-target markdown page (`site/targets/<slug>.md`, generated by
`GitHubPublisher.publish()` and uploaded to GitHub Pages) now ends with a **pretty
HTML tree of the files in that processed target's output directory**, under a new
**Files** section (after *Sessions*).

- **Renderer**: `file_tree_html(directory)` in `src/starbash/publish/github.py`
  (plus `_file_tree_rows`, `_iter_tree_children`, `_human_size`, and the scoped
  `_FILE_TREE_CSS`), mirroring the existing `stage_tree_html` pattern — a
  self-contained `<div class="sb-files">` with an embedded `<style>`, nested
  `<ul>`/`<li>`, flush-left so kramdown passes it through raw. Directories are
  listed **before** files at every level (both name-sorted case-insensitively),
  folder names bold with a trailing `/`, each file with a compact size (`2.4 MB`),
  and a `<count> folder(s) · <count> file(s)` legend. Names are `html.escape`d; a
  symlinked directory is listed but never descended into (no walk loops); a
  missing/empty directory returns `""` so the section is simply omitted.
- **Wiring**: `GitHubPublisher.publish()` calls `file_tree_html(directory)`
  alongside `stage_tree_html(...)` and passes `file_tree` to `target.md.jinja`,
  which adds the trailing `{% if file_tree %}## Files …{% endif %}` block.
- **Scope decision**: everything in the directory is listed, including `.starbash/`
  (provenance metadata). Only *names/sizes* are published — the local FITS products
  are not uploaded to the site, so files are plain text rather than links, and the
  log files' contents never leave the machine. If `.starbash/` proves noisy, a
  skip list in `_iter_tree_children` is a one-line change.
- **Tests** (`tests/unit/test_publish_github.py`, 4 new): dir-before-file ordering
  + sizes + `.starbash/` nesting, HTML escaping, empty/missing → `""`, and a
  published-page test asserting the **Files** section is last and names the files.
  Full focused run green (21 passed); `just lint` → 0 errors, 0 warnings, 0 notes.
- **Design record**: `doc/plans/report-file-tree.md`.

## Current work focus — `sb import --url` end-to-end test, and rc-astro's licence probe (**implemented 2026-12-13**)

A new integration test runs the command the published pages advertise,
`sb import --url https://geeksville.github.io/starbash-public/targets/ngc-281w/`,
and asserts the final `merged_SHO.jpg` lands in the temporary `processed` repo.
Writing it surfaced a real bug.

- **Bug.** `RCAstroTool.is_available` only checked that the `rc-astro` *executable*
  existed.  `blur_exterminator`/`noise_exterminator` are the priority-350 members of
  the `deblur`/`denoise` roles, so a present-but-**unlicensed** CLI was selected over
  the free GraXpert alternatives (`deconv-obj`/`grax-denoise`) and then failed at run
  time — doit abandoned the whole target, so no `merged_SHO.jpg`.  The user asked for
  the fallback; chose **whole-tool** granularity.
- **Why it showed up under test.** `tests/conftest.py` redirects `XDG_CONFIG_HOME`
  (to isolate Siril's config for the parallel real-Siril unit tests), and rc-astro
  keeps its licence + models in `$XDG_CONFIG_HOME/RC-Astro/` — so every test process
  saw an unlicensed CLI even though this machine is licensed
  (`~/.config/RC-Astro/rc-astro.cfg`).  The suite's redirect also hides Siril's
  `starnet_exe`, so StarNet looked uninstalled and `merge_stars` (which blends
  StarNet's star layer back in) had nothing to run on — a *second* reason the import
  produced no JPEG.
- **Fix** (`src/starbash/tool/rcastro.py`).  `is_available` now also requires the
  products Starbash drives (`PRODUCTS = ("bxt", "nxt")`) to be licensed.  The probe is
  `rc-astro --no-banner --json <product>` with no input file: it only reads the stored
  licence (no model load, no network, ~0.03 s) and prints a JSON report whose
  `license.valid` is the answer; any failure to get a positive answer counts as
  unlicensed (fallback is the safe direction).  If *any* product is unlicensed the
  whole tool reports unavailable → the free GraXpert role winners are selected, exactly
  as when the CLI is absent.  `invalidate_availability()` drops the licence cache too
  (GUI *Re-check* after activating a licence), and `missing_message()` says
  "installed, but … not licensed … `rc-astro license`" instead of "not found".
  One flag per tool is all the role system can express today; splitting bxt/nxt needs
  a per-stage product key.
- **Tests.** `tests/unit/test_tool.py::TestRCAstroLicenceProbe` (7): licensed → available
  (one probe per product, exact argv), one unlicensed product → whole tool unavailable +
  message, result cached, broken probe → unavailable, missing executable skips the probe,
  `invalidate_availability` re-probes, `_first_json_object` tolerates a banner.
  `tests/integration/test_import_url.py` (new, marked `integration`): a module autouse
  guard refuses xdist (it swaps global paths), and a `real_tool_config_home` fixture
  restores the machine's own config home — `tests/conftest.py` now remembers the values
  it replaces in `REAL_CONFIG_HOME_ENV` — then `invalidate_availability()`s `starnet` and
  `rc-astro`.  Without that, the redirect hides StarNet + the rc-astro licence and the run
  can never reach `merge_stars`.
- **Verified live.** The integration test passes (274.83 s): it follows `export.json`
  to the GitHub Release asset, verifies the SHA-256, extracts, and runs the real
  pipeline — `rc-astro blur_exterminator`/`noise_exterminator` (licensed path, ~33 s
  each), `palette_sho`/`palette_hoo`, `starnet`, `veralux`, `merge_stars`, `thumbnail` —
  writing `merged_SHO.jpg` and `merged_HOO.jpg`.  `just lint` clean.
- **Stale merge_stars tests fixed (2026-12-13).** The `starbash-recipes` submodule bump
  (`7edf3f7` "make star merge more subtle" + the `starmask_compression` helper commits)
  changed `post/merge_stars.toml`: the final blend gained
  `min($stars$ * star_amount, 1)`, the stencil is normalized (`save luma_norm`;
  `rgbcomp luma_norm …`), and the script now reads the sibling
  `starmask_<palette>.fits` at *expansion* time (`starmask_compression`).
  `test_tool.py::TestMergeStarsRecipe` was already updated for the new script;
  `test_broadband.py::TestMergeStarsBroadband` still asserted the old script. Fixed the
  **tests** (not the recipe): `test_optional_input_is_the_cropped_plate` now checks the
  new blend, and `_merge_context` takes a `tmp_path`, writes a real (all-zero →
  identity `k`) sibling `starmask_SHO.fits` so `starmask_compression` resolves, and
  gained the `star_amount` parameter (it had expanded to `None`).
- **Config-default assertions removed (2026-12-13, user directive).** Tests asserting a
  recipe's literal TOML defaults are fragile and meaningless (they change whenever a
  recipe is tuned). Deleted `TestMergeStarsRecipe::test_parameter_default`,
  `TestBlurExterminatorRecipe::test_parameters_have_defaults` and
  `TestStarnetRecipe::test_parameters_have_defaults` outright, and trimmed the
  `crop_width`/`crop_height`/`rotate_deg`/`flip_*` default lines out of
  `TestCropRecipe::test_stage_parameters_and_output` (its script-reference,
  output-prefix and `"crop_percent" not in params` checks stay). The generic
  `TestRecipeParameterDefaults::test_referenced_parameters_are_declared` still covers the
  real invariant (every `{parameters.x}` a script uses is declared). The two remaining
  `["default"]` reads (`test_sho_palette.py`, `test_broadband.py`) *feed* the pipeline
  rather than assert the values, so they stay.
  **Convention now recorded in `AGENTS.md` + `systemPatterns.md`:** never assert a
  recipe/config *default value*; assert behaviour or a relationship instead.
- **Docs:** `doc/plans/tool-warnings.md` → *Honest probes* gained the rc-astro
  subsection; `AGENTS.md` → *Tool availability* mentions it.

## Current work focus — imported targets no longer publish a fabricated total exposure (**fixed 2026-12-08**)

The `ngc281w` page (created with `sb import`) listed **Total exposure: 0.25 hours** —
a number the dataset cannot support. An imported target is a set of *pre-stacked*
masters, and `importing.synthetic_sessions()` seeds each reporting-only session's
`exptime` from that master's own `EXPTIME` with `num_images = 1`, so `num_images *
exptime` is a single-frame header value, not a dataset total (that is where `0.25`
came from).

- **Fix.** `ProcessedTarget._generate_report()` now assembles `[about].summary`
  itself (the `about.toml` template is down to one `$summary` placeholder) and
  **omits the `- **Total exposure:** … hours` bullet when the target is imported**
  (`is_imported`, previously computed *after* the overrides, moved above the summary
  so the decision is available). Locally stacked targets are unchanged. The old
  per-field template placeholders (`$num_sessions`, `$total_exposure_hours`,
  `$filters_used`, `$observation_dates`) and the already-dead
  `$earliest_date`/`$latest_date`/`total_num_images` were dropped.
  Gotcha: a `$summary` written inside a template *comment* is substituted too, so
  the template comment says "injected below" instead of naming the placeholder.
- **Tests** (`tests/unit/test_about_summary.py`, 2, modelled on
  `test_citation.py`'s real `Starbash`/`Processing` run): a local stack keeps
  `- **Total exposure:** 0.25 hours`; an imported target (pre-written
  `about.toml` `imported = true`) has no total-exposure line while Sessions,
  Filters and Observation dates remain. `just lint` clean; 86 focused tests pass.
- **Not done:** existing imported targets keep their current `about.toml` until
  reprocessed (`sb import --dir <target>`, or `sb process auto` on the target).
- **Unrelated, pre-existing:** `src/starbash/publish/github_service.py` was already
  dirty in the working tree (rate-limiter log messages drop their `reason`
  argument); untouched here.

## Current work focus — imported targets published a fabricated filter product (**fixed 2026-12-07**)

The published page for `ngc281w` (created with `sb import`) claimed the sessions
used an *"Optolong L-Ultimate 2-inch Dual-Band 3nm Ha+Oiii Filter"*, though the
folder held three mono masters whose headers say `FILTER = 'H'`, `'O'`, `'S'`.

- **Two layers.** (1) `sb import` cannot know the physical glass, so
  `importing.py`'s `_NARROWBAND_FILTER_META = "HaOiii"` (a *recipe gate* for
  `palette/*.toml`) was also written into each synthetic session's `filter` and
  `metadata["FILTER"]`. (2) `defaults/starbash.toml`'s equipment catalog uses the
  same generic alias as `fits.filter` for specific products — **two** Optolong
  entries claim `HaOiii` — so `processed_target._collect_sessions_info()` →
  `match_equipment()` (first-on-tie) resolved the fake value to the L-Ultimate
  entry, vendor link and all. `about.toml`'s "Filters used" follows the same
  field, so the summary read `HaOiii`.
- **Fix (import-only, user's choice).** New `importing._report_filter()`:
  a narrowband channel reports the channel itself (`Ha`/`OIII`/`Sii`); a
  broadband plate reports its own `FILTER` header, else `None`.
  `synthetic_sessions()` uses it for both `filter` and `metadata["FILTER"]`.
  No catalog entry carries those values, so the equipment row falls back to the
  plain `fits` value (`equipment_rows()`) with no vendor URL, and the summary now
  reads `Filters used: Ha, OIII, Sii`. **The seed's
  `default_metadata.FILTER = "HaOiii"` is untouched** — synthetic sessions are
  reporting-only (`processing.py::_import_job` installs them in `finally`, after
  the task graph is built), so processing behaviour is identical.
- **Tests** (`tests/unit/test_importing.py`): the shape test now expects `Ha`;
  new `test_synthetic_sessions_report_the_imported_channel` (trio →
  `Ha/OIII/Sii` *and* the seed still `HaOiii`),
  `test_reported_filter_does_not_claim_a_vendor_product` (loads the shipped
  `starbash/defaults/starbash.toml`, asserts `match_equipment` yields no `url`),
  plus broadband cases (`L` → `L`, missing header → `None`). `just lint` clean;
  full suite 1621 passed / 1 skipped, with 4 **pre-existing** failures from the
  uncommitted `starbash-recipes` bump (`d9d9359..7edf3f7 "make star merge more
  subtle"`, which changed `post/merge_stars.toml`'s `stretch` default to 500 —
  `test_tool.py::TestMergeStarsRecipe::test_parameter_default` and three
  `test_broadband.py::TestMergeStarsBroadband` cases assert the old
  `d9d9359` behaviour; neither test imports `starbash.importing`).
- **Not done / left open.** The catalog ambiguity itself remains: a *real* duo
  capture still resolves a generic `HaOiii`/`SiiOiii` metadata value to one
  specific vendor product (m20/sh2-91 pages still link Optolong/Sharpstar) — the
  user chose import-only scope. Existing imported targets keep their old
  `sessions.toml`/`about.toml` until reprocessed. Reprocess is
  `sb import --dir <target>` — **now honoured by the CLI** (fixed 2026-12-07):
  `commands/imports.py::_import_from_dir` asks the new
  `importing.has_imported_block()` (`.starbash/main.toml` with a non-empty
  `[imported].channels`) and calls `Processing.run_import(dir)` directly, so a
  finished folder is reprocessed **in place** — never re-scanned (`HOO.fits` has
  `FILTER='mixed'`, `crop_stacked_Ha.fits` duplicates the `Ha` channel) and never
  copied/disambiguated into a `_import1` duplicate. (`sb process auto` after
  `sb select target <name>` reaches the same `run_import()` reprocess branch via
  `_discover_imported_targets()`, and still works.)
- **main.toml edits survive a reprocess** (verified on `ngc281w` by applying the
  exact close-time writes to a parsed copy: **0 removed/changed lines**, 67 added
  lines, all commented `[[stages.overrides]]` scaffolds for recipe parameters not
  present when that file was written). Mechanisms: `ProcessedTarget._init_from_toml`
  mutates the *loaded* document and toml_repo round-trips it byte-identically
  (`write_config` skips the write when unchanged); `_set_default_stages` appends
  only missing stages; `write_stage_overrides` skips any override `name` already
  present (so an uncommented `value =` is never rewritten); `prune_empty_stages`
  drops only nameless entries; `mark_used`'s `excluded=False` only reaches stages
  that produced a task, and `select_stages`/`_stage_drop_reason` drop excluded
  stages first — so user exclusions are never cleared. `mark_excluded` can only
  *add* an `excluded = true` (output-file conflict loser). The import reprocess key
  is stable (`ngc281w-2a13000b`), so the processing cache is reused rather than a
  forced re-stack. Design record: `doc/plans/import.md` §4 D5.

## Current work focus — GraXpert in-process denoise cache leaks across targets (**fixed 2026-10-31**)

The integration workflow's `sb process auto` failed a `grax-denoise` stage with
`operands could not be broadcast together with shapes (3328,4992,1) (1824,3104,3)
(3328,4992,1)` — a numpy `ValueError` caught by `doit.py` and logged as "Skipping
run due to:…". Not an onnxruntime shape bug: the three shapes are exactly
`np.where(input, cached, input)` inside GraXpert's
`blend_images()` (`GraXpert/graxpert/denoising.py:157`).

- **Root cause.** `denoise()` keeps the last result in the module-global
  `cached_denoised_image` (added for the GUI, so moving the strength slider
  re-blends without re-running the model) and resets it only on GUI events
  (`LOAD_IMAGE_REQUEST`/`CALCULATE_REQUEST`/`APPLY_CROP_REQUEST`/
  `DENOISE_AI_VERSION_CHANGED`). The cmdline/API path (`DenoiseCmdlineTool` →
  `api_run`, which is exactly what Starbash's `GraxpertBuiltinTool` uses) emits
  none of them, so the cache survives across tasks in one process. The first
  `grax-denoise` task caches its frame (dwarf3/IC 434 is RGB → `(1824,3104,3)`);
  the next task on a differently-sized frame (M 20 mono → `(3328,4992,1)`)
  short-circuits into `blend_images(input, cached, …)` and the broadcast fails.
  Reproduced with two `denoise()` calls of different sizes in one process.
- **Why it "used to work".** Starbash ran GraXpert as a subprocess until
  `b2f32d5` (2025-12-04, "use local graxpert while in dev") switched to in-process
  `api_run`; a fresh interpreter per call isolated the cache. Nothing else in
  GraXpert's 3.x switch is involved — the `3.0.2` model (`gen_input_image`
  `(batch,256,256,3)`, dynamic `output` `Transposeoutput_dim_*`) is correct for
  the tile loop.
- **Fix** (`src/starbash/tool/graxpert.py`): `GraxpertBuiltinTool._run_api` —
  the single choke point every in-process GraXpert call passes through — calls
  `graxpert.denoising.reset_cached_denoised_image(None)` before `api_run`. A
  one-shot tool invocation gains nothing from the cross-call cache, so this is
  free. Covers the CLI and the GUI (both run the same in-process path).
- **Test** (`tests/unit/test_graxpert_background.py`):
  `test_each_run_resets_graxpert_denoise_cache` fakes `graxpert` +
  `graxpert.denoising` in `sys.modules` and asserts the reset fires before
  `api_run`; the file's other fakes moved to a shared `_fake_graxpert()` helper
  that also provides the `denoising` submodule (their bare `graxpert` fakes would
  otherwise now fail on the import). Verified with the **real model**: two
  `GraxpertBuiltinTool().run(…)` denoise calls (RGB 400×300, then mono 250×350)
  in one process both succeed; the second previously raised the broadcast error.
- **Not done**: no upstream GraXpert fix (the vendored submodule would deserve a
  `DenoiseCmdlineTool` reset too), and BGE has no such cache (`background_extraction.py`
  is clean), so `bk_*` stages were never affected.

## Current work focus — GitHub token refresh double-uses the refresh token (**fixed 2026-10-31**)

`sb publish github` failed with `GitHubError: GitHub returned an unexpected
token refresh response` carrying `{'error': 'incorrect_client_credentials',
'error_description': 'The client_id and/or client_secret passed are incorrect.'}`
after the access token expired. **Not** a missing `client_secret`: the app is a
GitHub App using the device flow, and GitHub's docs
(`refreshing-user-access-tokens`) make `client_secret` "Required **unless** the
user access token was generated using the device flow" — verified live, the exact
no-secret refresh request succeeds. The mechanism, confirmed by repro:

- 401 auto-refresh consumes the refresh token. `GitHubService._request_once`
  refreshes on a 401 and `apply_token_response` **rotates** the pair, so the
  stored refresh token is single-use (GitHub rotates it on every refresh).
- Reusing a consumed refresh token makes GitHub answer
  `incorrect_client_credentials`, not `bad_refresh_token` — that confusing
  mapping is the reason the git history is littered with "improve GitHub token
  refresh logging" commits.
- The CLI called `service.user()` (line 215) **before** `refresh_if_needed()`:
  an expired access token made `user()` 401 → auto-refresh (persisting a new
  pair) → the explicit refresh then reused the dead token → the error. The GUI
  job (`publish_github_job`) already used the safe order.

Fix (3 parts, all `just lint`-clean, all github tests + full suite green):

1. `commands/publish.py::_publish_github` — call `refresh_if_needed` *before*
   `service.user()`, matching the GUI job.
2. `github_publish.py::refresh_if_needed` — defence in depth: if the service
   already holds a newer token (`service.token != credential.access_token`, i.e.
   a 401 auto-refresh already happened), return the credential rebuilt from
   `service.last_token_response` instead of refreshing again.
3. `github_service.py` — `apply_token_response` now records the raw response as
   `self.last_token_response` so (2) can reconstruct it.

New/updated tests: `test_refresh_if_needed_uses_a_rotation_a_request_already_made`,
`test_github_publish_refreshes_the_token_before_the_first_api_call` (orders the
calls), and the existing refresh test now pins `service.token` so the mock
matches the guard. Diagnostics consumed the stored refresh token; the rotated
pair was restored through `GitHubCredentialStore` afterwards (keyring
unavailable → `~/.config/starbash/github-creds.toml`, `ghu_`/`ghr_` pair, ~8h /
~181d).

## Current work focus — broadband stars on a narrowband plate (**implemented 2026-10-28, not run on a real target**)

`doc/plans/multistar.md` phases 1–3 are in the tree. A new `stack_broadband`
stage (no `role = "stack"`, or `select_stages` drops it) registers broadband
lights to the existing `_Ha` plate and writes `stacked_bb.fits`. `merge_stars`
optionally projects `crop_stacked_bb.fits` through the existing starnet mask;
`background` and `palette_broadband` exclude `stacked_bb` by filename.

The Siril order is not the one the plan first guessed, and each deviation was
measured against Siril 1.4.4. Do not collapse it back into one script:

- `convert`, not `link`, writes the sequence `setref` can load. It reads every
  FITS file in the working directory, so the plate is copied into the broadband
  directory and Siril is started with `-d` there. A scripted `cd` does not move
  the sequence lookup.
- `setref` precedes `register`. Doing it after rewrites the reference member's
  registration data. A bare `register <name>` is rejected, so the pin case uses
  `-noclamp` instead of `-2pass`.
- The script stops after `register`. `seqapplyreg` aborts while the reference
  index is unset, and `unselect` clears it, so the second script unselects the
  plate and pins it again before applying. `write_reference_identity()` records
  the reference's own identity in the last `R0` row first.
- The plate is then unselected in the *applied* sequence and the stack uses
  `-filter-included`. `setref` forced it included, so filtering the original
  sequence would stack it.
- The plate input follows `stack_(dual_duo|single_duo|osc)`, not `stack_.*`.
  The broad pattern matches `stack_broadband` itself, and `crop` follows this
  stage, so the graph becomes a cycle that also strands every later stage.

`just lint` is clean and `tests/unit/test_broadband.py` (20 tests, including a
real Siril run) passes. **Not yet run on `ngc7822`**, which was the point of
keeping this off the dual-duo stage: a full `sb process auto` would redo that
stack. The next step is a run that builds only the new stage.

The first real `sb process auto` did not create the task at all. Two planning
bugs, both fixed 2026-10-28:

- `_import_from_prior_stages()` followed the stage's first `after` for every
  input. The plate is first, so the lights filter ran against
  `stacked_Ha.fits` and the stage was skipped. Each input now follows its own
  `after`.
- `light.*` declares `bkg_pp_light` for a duo night too. Extraction rewrites
  that night but publishes only the new names, so the lights input follows
  both stages and drops a light output whose session has a
  `seqextract_haoiii` task. On `ngc7822` the rebuilt task depends only on the
  existing `stacked_Ha.fits` and `bkg_pp_light_s233_.seq`. The plate's
  producing task is recorded on the input, which replaced the separate `duo`
  input.

A later clean run failed in **`stack_osc`**, not `stack_broadband` (that stage
stayed pending). `merge_to()` globbed `<stem>*`, and the earlier broadband
convert had written 4832 `bkg_pp_light_s233_*.fits` beside the 89 `.fit`
members and rewritten the `.seq` to claim them. `stack_osc` then converted
5367 frames from every night and Siril rejected the empty `osc_.seq`. Fixed
2026-10-28: `_sequence_member_files()` collects numbered members of one
extension and, when both exist, the smaller set. `stack_osc` now follows
`(?:seqextract_haoiii|light.*)` with a `^bkg_pp_light` filter, so an extracted
night is not stacked as colour. The leftover frames are still in
`~/.cache/starbash/processing/ngc7822` and are no longer inputs; a rerun of
`stack_osc` (then `stack_broadband`) is still required.

## Current work focus — crop `rotate_deg` now keeps quarter turns whole (**implemented 2026-10-14**)

The user reported that `rotate_deg = 90` in `private/processed/ngc7822/.starbash/main.toml`
left the `crop_...` output at the crop dimensions. Cause: Siril's `rotate` is
*crop-to-fit* by default (it fits the rotated image back into the source
rectangle via `GetMatrixReframe(cropped=1)`), and Starbash never passed `-nocrop`,
so a rotation could never change the canvas. Measured on the local Siril 1.4.4:
`rotate 90` keeps 640x360; `rotate 90 -nocrop` gives 360x640, and passing
`-nocrop` for an exact quarter turn is a **pixel-exact** permutation (matches
`numpy.rot90` for odd/even dims and sums; 180 and 270 too). Also measured: Siril
accepts only `[0, 360)` and **aborts the whole script** on negative angles or 360 --
so the old `rotate -7 -interp=lanczos4` (and `rotate_deg = -90`) broke the crop
completely. Fix in `src/starbash/recipes/crop.py`: `normalize_rotation()`
(`% 360`; a full turn is a no-op, logged at info when the user's value changed),
`is_quarter_turn()`, `rotation_command()` (adds `-nocrop` only for exact
multiples of 90). Arbitrary angles still crop-to-fit -- the stage must not grow
the canvas with black corners. Tests: command-builder units plus
`TestCropFilesWithSiril` (real Siril, skipped when absent) asserting dimensions and
lossless pixels. Docs: `doc/design/crop.md` §C3, `doc/toml/guide.md`, and the
`rotate_deg` description in `starbash-recipes/common/crop.toml`. `just lint`
clean; 255 focused tests pass. **Existing targets need their `crop_...` outputs
deleted** to regenerate (`_stage_fingerprint` hashes the recipe script/params, not
the Python helper the script calls, so the old crop task still looks up to date).

## Current work focus — real-Sii and OIII gated red suppression in SHO (**implemented 2026-10-14**)

In the local `starbash-recipes/palette/sho.toml`, the user experimented with
`green_strength=2` / `blue_strength=8` and saw violet OIII-rich areas. The user
subsequently adjusted the recipe defaults to **green=2, blue=4.0,
red_suppression=0.5**; do not revert them. Previous ngc7822 sample at blue=8
had R≈4.80e-4 and B≈5.57e-4 in blue-bright pixels, so overlap causes violet.
`red_suppression` now weights against `max(b, g)` where
`b=max(B-median(B),0)` and `g=max(G-median(G),0)` **only for real Sii**.
Without real Sii, synthetic green includes Ha and must not suppress Ha-only
nebula: g=0. Red subtraction is
`strength * max(R-median(R),0) * max(b,g)/(red_signal+max(b,g)+1e-6) * (1-R)`.
The optional strength 0 disables this; default 0.5 was set by the user.
Real-Siril tests cover green-only Sii, OIII-only, overlap without double-counting,
Ha-only, sky, white stars, and synthetic green, at explicitly set strengths
(including the former blue=8 experiment) rather than pinning user defaults.
`just lint` and focused tests pass. No live target was regenerated for this
adjustment. See `doc/plans/duo-palette-orange.md`; BXT scale loss is separate.

## Current work focus — optional sky-anchored SHO channel strengths (**implemented 2026-10-14**)

`starbash-recipes/palette/sho.toml` now has `green_strength` (Sii or synthetic)
and `blue_strength` (OIII), each defaulting to 1.0 for no change. Only pixels
above the channel median are boosted with a highlight-tapered rational curve
(`t=max(x-b,0)/(1-b)`, `boost = x+(1-b)*(k*t/(1+(k-1)*t)-t)`), *after* the
existing `-rescale`. For single-duo targets blue boost happens **after** green
was synthesized, so it cannot change the green blend. R is unchanged. For
ngc7822, recommend per-target green=1.5/blue=2.0 as a starting point only;
do not set universal boost defaults or rerun the big target without request.
`tests/unit/test_sho_palette.py` drives the actual Siril recipe on tiny real
Sii and synthetic-green fixtures, testing sky/nebula/white and independent
controls. `just lint` and 109 focused tests passed; no live processing done for
this new feature. Details in `doc/plans/duo-palette-orange.md`. The ~2x OIII/Sii
BXT scale loss found below remains unresolved; palette boost is not its repair.

## Current work focus — duo SHO/HOO palette comes out orange (**live follow-up 2026-10-14**)

**New finding from the user's 12:23 `sb process auto`:** the target now has
SiiOiii sessions and all four channel pipelines (`stacked_Sii.fits`,
`nx_bx_bk_crop_stacked_Sii.fits`, etc.). The palette's channel mapping is
**R=Ha, G=Sii or synthetic, B=OIII**, so blue is OIII, not Sii. The run-log
showed `palette_sho` input only Ha/OIII despite the `_Sii` file. In
`starbash-recipes/palette/sho.toml` the optional Sii input's `FILTER=SiiOiii`
metadata requirement inspected inherited *HaOiii* from the shared dual-duo
upstream task, excluding its actual `_Sii` output. Removed that gate; only
`filename = "_Sii"` remains. Added regression in
`tests/unit/test_processing.py`. Live task graph now includes all three
`nx_bx_bk_crop_stacked_{Ha,OIII,Sii}.fits` as `palette_sho` dependencies.
Scoped `sb process doit run -s` rebuilt only SHO + starnet/VeraLux/merge/SHO
JPEGs; completed. `SHO.fits`'s R/G/B match scratch SHO_Ha/SHO_SynGreen/SHO_OIII
exactly; green uses real Sii now. **Blue is still weak**: BXT changes OIII
median ~3.23e-4 → 1.60e-4, Sii ~3.34e-4 → 1.50e-4, Ha ~3.47e-4 → 3.43e-4.
Faint-pixel BXT output/input ratios ≈0.4987 OIII (input max 1.9996), ≈0.4542
Sii (max 2.1870), ≈0.9978 Ha (max 0.98): suggests a second max-dependent
normalisation at BXT. Siril palette `-rescale` then subtracts each channel's
minimum; blue ends up p50 ~2.23e-5 vs red 8.83e-5. BXT has **not** been
changed; investigate loader/controlled sample and ask user before expanding
scope. Details and measurements recorded in `doc/plans/duo-palette-orange.md`.



`doc/plans/duo-palette-orange.md` holds the full evidence, corrections and
implementation plan. The user chose: `just use-local-recipes` (and `sb repo list`
confirms `file:///workspaces/starbash/starbash-recipes` already active); fix
`graxpert/background.toml` instead of the stack; background subtraction runs on
**every** workflow, including each duo channel; keep `palette_sho` and its current
mapping/output name. SCNR and extra palette balancing still await answers; the
plan explains them and recommends removing inverted SCNR and not adding a second
channel normalisation by default.

**Important correction to the previous diagnosis:** `max <= 1` does NOT mean
GraXpert background subtraction no-ops! Installed
`.venv/lib/python3.12/site-packages/graxpert/astroimage.py:67-73` conditionally
min/max-rescales data outside `[0,1]`; `graxpert/background_extraction.py:155-169`
subtracts a model and adds its mean back. Earlier near-zero *mean* input-output
difference was mistakenly read as no-op. Per-pixel standard deviation of the Ha
cut's difference is 5.43e-5, proving a real spatial correction. OIII has
max > 1 so GraXpert rescales its entire image before subtraction, breaking the
matched stacked-channel scale. Ha max=1/OIII max=2.08; `bk_` medians 3.02e-4 vs
1.10e-4. The original diagnosis of *where the colour skew appears* remains
correct, but the cause is GraXpert's conditional rescaling, not skipped work.

`-rescale 0.0 1.0` in the palette is global min-max pinned by stars and cannot
restore OIII's scale. `invert → rmgreen → invert` (SCNR average neutral with Lab
lightness preservation) mutates R/B and floors G at `(R+B)/2`, undoing the green
blend for this target. Also `palette_sho` and `palette_hoo` share `results.fit`,
`Ha.fit`, `OIII.fit` in one `process_dir` and can race. VeraLux preserves the
bad colour ratios. Implementation phases: isolate before/after measurements,
fix range-preserving background wrapper, defer any *extra* palette balance until
measured on corrected output, resolve SCNR, make palette scratch names unique,
add spatial-correction/scale-preservation tests. The user's `justfile` edits were
already present; do not change or revert them. No recipe code has been changed.

## Current work focus — the Windows integration job restored a `.venv` with no dev deps (**fixed 2026-09-30**)

`integration-test (windows-latest)` died on the step's first command: `poetry run pytest`
printed cmd.exe's `'pytest' is not recognized as an internal or external command` and exited 1
before any test ran (so the log-artifact upload then warned "No files were found with the
provided path").

- **Root cause — a shared `.venv` cache key plus a skipped install.** `integration.yml` and
  `ci.yml` build the *same* `actions/cache` key
  (`venv-${{ matrix.os }}-${{ steps.setup-python.outputs.python-version }}-${{ hashFiles('**/poetry.lock') }}`)
  for `.venv`, and `poetry.toml` (tracked) pins the venv in-project
  (`[virtualenvs] in-project = true`), so the restored `.venv` *is* the venv poetry uses.
  `ci.yml`'s Windows job ends with `poetry sync --without dev` (to build the installer) and the
  cache post-step then saves that dev-less `.venv`; `integration.yml` still carried
  `if: steps.cached-poetry-dependencies.outputs.cache-hit != 'true'` on its
  `poetry install --with dev`, so a cache hit skipped the install and pytest was simply absent.
  **Only Windows failed**: that `sync --without dev` step is Windows-only, so the Linux/macOS
  caches stayed complete. The poisoned key appeared on 2026-09-21, when `82d0968` bumped
  3.12→3.14: a fresh key meant a ci.yml Windows cache *miss*, and the first save wrote the
  stripped venv. (`integration.yml` is `workflow_dispatch`-only, so it sat waiting for the next
  manual run.)
- **Fix (three parts).** (1) Drop the `if:` from `integration.yml` → *Install dependencies* —
  exactly what `c90180b` had already done to `ci.yml` for the same reason — with a comment
  naming the shared key and the packaging step. (2) Stop the poisoning at the source: `ci.yml`'s
  Windows job now runs `poetry install --with dev` *after* the installer is built
  (`if: always()`, so it also runs when the build failed), which is the state the cache
  post-step saves — the shared key is trustworthy again for every consumer, so no second
  `venv-int-…` key was added (that would have meant three more ~450 MB caches instead of
  fixing the invariant). (3) The Windows integration step now runs
  `poetry run python -m pytest`, so a future missing dev group reports `No module named pytest`
  rather than cmd.exe's opaque message.
- **Why the error is so opaque.** poetry's `Env.execute()` sets `shell=True` on Windows, and
  `Env._bin()` falls back to the **bare** word when `<venv>/Scripts/<tool>.exe` is missing, so
  cmd.exe reports `'pytest'` (not a path) and poetry's own friendly `Command not found: pytest`
  never appears (that is the non-Windows `os.execvpe` branch). Both branches were reproduced
  locally with a scratch in-project venv that had no dev group — on Linux it silently ran
  *another* venv's pytest from PATH, which is precisely why the missing-dependency state is so
  easy to misread.
- Verified: the workflow YAML parses and `Install dependencies` now has no `if`; a scratch
  in-project venv reproduced the whole chain end to end (`poetry install --with dev` → the dev
  dep is present, `poetry sync --without dev` → it is *gone*, `poetry install --with dev` →
  back). No Python changed, so `just lint` was not run; confirming the Windows job itself needs
  a `workflow_dispatch` run.
- Also fixed while here: the Windows poetry bootstrap hardcoded
  `%APPDATA%\Python\Python312\Scripts` long after `setup-python` moved to 3.14. It now asks the
  interpreter (`sysconfig.get_path('scripts', 'nt_user')` — pip's own `--user` scheme on
  Windows: `pip/_internal/locations/_sysconfig.py::_infer_user` builds `f"{os.name}_user"`),
  falls back to finding `poetry.exe` under `%APPDATA%\Python` if it landed elsewhere
  (`PYTHONUSERBASE`), and fails the step loudly if it is nowhere. Applied to **both** workflows,
  which carry byte-identical copies of that step.

## Current work focus — a stage conflict excluded a stage *after* its consumers were built (**implemented 2026-09-30**)

The integration workflow's `sb process auto` was failing to process target **m20**
in a way nothing noticed: the run exited 0, the results table had >= 10 `Success`
rows, and only the raw log showed the damage —

```
Target 3/4: m20
Processing 37 task(s)
crop: crop_m20_i3
Python Script Error ... No such file or directory: .../processed/m20/stacked_Sii.fits
Success crop: crop_m20_i3        # the CLI log line; the doit task really failed
```

— after which every other m20 stage stayed `Pending` (the summary table's
`crop_m20_i3` row is the only non-`Success`/`Pending` one, and it reads `Failed`).

- **Root cause.** Two stages may claim the same output file
  (`stack_single_duo` and `stack_dual_duo` both write `stacked_Ha.fits` /
  `stacked_OIII.fits`).  `Processing.preflight_tasks()` kept the higher-priority
  one and persisted the rest as `excluded = true` — but it ran *after*
  `_stages_to_tasks()` had built the graph, and `common/crop.toml` multiplexes
  over **every** `stack_.*` output (`after = "stack_.*"`, `multiplex = true`), so
  the first pass had already created `crop_m20_i3` on `stacked_Sii.fits` — a file
  only the losing `stack_dual_duo` produces.  doit treats the missing `file_dep`
  as "needs running", the crop script dies on `FileNotFoundError`, the task fails
  and doit abandons the rest of the target.  A *second* run is fine (by then
  `select_stages()` drops the loser before any task exists) — the bug was
  **first-run-only**.
- **Fix.** The conflict code moved out of `preflight_tasks()` into
  `Processing._exclude_conflicting_stages(pt, tasks) -> bool` (the same logic, now
  also reporting whether it newly excluded anything), and `_job_to_tasks()` now
  builds through `Processing._build_target_tasks(pt)`: select -> sort -> build ->
  if a conflict excluded a stage, clear `doit.dicts` and build again.  Pass 2
  re-runs `select_stages()` with the exclusion just recorded, so neither the loser
  nor its consumers exist — exactly the graph a later run produces.  Each pass
  excludes >= 1 more stage, so the loop terminates.
- **Why not prune orphans instead.** Cascading a prune by `file_dep` cannot tell
  "gone" from "now produced by the winner" (the loser's `stacked_Ha.fits` *is*
  still produced), so it would have deleted the healthy `crop_m20_i1`/`i2` too; and
  a consumer needing only *some* of the loser's files (`report_duo` reads the
  shared `r_all_ha_.seq`) should keep running.  Excluding before the rebuild is
  precise.
- **Tests.** `tests/unit/test_processing.py::TestExcludeConflictingStages` (3) and
  `::TestBuildTargetTasksConflictRebuild` (1: the graph is built twice, the loser's
  consumer is gone, the winner's survive, nothing depends on `stacked_Sii.fits`).
  `tests/integration/test_workflow.py::test_verify_process_auto_executes` now
  asserts the summary table has **no** row matching `│ Failed │` — the failure was
  invisible without it.
- **Verified live** (no pytest, temp dirs + `/test-data/nina` + `repo add --master`
  / `--processed` + `sb --force process masters`): first-run graph before = 36
  tasks incl. the doomed `crop_m20_i3`, and running it executed *only* crop_i3
  (`success=False`); after = 32 tasks and m20 processes end to end — 31 results,
  **all** `success=True`, `SHO.fits`/`HOO.fits`/`merged_*`/thumbnails all written
  and no task left referencing `stacked_Sii.fits`.  The one task that did not run
  is `seqextract_haoiii_m20_s4`, whose only consumer was the excluded
  `stack_dual_duo` — correctly unneeded now.  Re-building the same dir again
  yields the same 32-task graph (idempotent).
- Plan/design record: `doc/plans/stage-conflict-exclusion.md`.

## Current work focus — StarNet says "not installed" when there is none (**implemented 2026-09-23**, not committed)

`StarnetTool.missing_message()` gained a third case, checked **right after** the Siril
one: when the live `_find_starnet_executable()` probe (`starnet2` on the PATH, or at
the Windows installer's default path) finds nothing, the warning now says
"StarNet is not installed … download and install it from <url>" instead of the old
"StarNet is not enabled in Siril", which told the user to configure a StarNet that is
not on the machine at all.

- **Why the check is a live probe, not the cached config reading.** `starnet_exe` is
  what Siril would *use*, not what is *installed*; a stale setting would otherwise be
  reported as a present-but-misconfigured install.  Ordering is now: Siril missing →
  StarNet missing → dangling `starnet_exe` → "not enabled in Siril".  With a stale
  setting *and* no findable StarNet the two are combined - it leads with "not
  installed" and still names the dead path, since that setting is what the user's next
  attempt trips over.
- **Tests** (`tests/unit/test_tool.py::TestStarnetTool`): the two existing
  `missing_message()` assertions moved to the new text, one new test for the case that
  must *not* say "not installed" (StarNet on the PATH, but no Siril config file to
  record it in - the fix there is Siril-side), plus message assertions for the
  StarNet-on-PATH-and-setting-stale case.  27 starnet tests green; full suite 1371
  passed / 1 skipped with `just lint` clean.  (448 collection errors under
  `private/processing/**` are this container's private-data I/O errors, not code.)
- **Docs**: `doc/plans/tool-warnings.md` §*Honest probes* documents the new case, and
  `doc/plans/gui-setup-wizard.md` §3.3/§4 the Re-check fix below.
- **Second half, same day — the stale cache behind *Re-check*.**  Fixing the message
  made the "still says missing after installing it" gap obvious, so it was fixed too:
  `StarnetTool` caches in its *own* `_starnet_available` (never `_is_available`), so it
  now overrides `invalidate_availability()` (dropping the cached answer *and*
  `_starnet_dangling`, which only describes the probe it was found in); and the
  wizard's per-row *Re-check* — which invalidated only `severity >= REQUIRED` tools,
  leaving StarNet's row (a *recommended* tool that has a button of its own) reading a
  cached answer for the rest of the session — now re-probes **its row's** tool:
  `ToolsPage._on_recheck(key)`, wired in `_add_row`, reporting "Found <name>."/"Still
  not found: <name>"; and leaving the page (`validatePage()` → `_reprobe_tools()`,
  renamed from `_recheck_required`) now drops **every** tool's cache, not just the
  gate's — the main window's warning bar re-reads those same cached answers the moment
  the wizard closes (`reload_context()` → `ToolWarningPanel.refresh()`), so *Next* has
  to be enough for a StarNet installed during the wizard, not just a click on that
  row's *Re-check*.  Probes are filesystem lookups (no tool is ever executed to test
  it), so re-running them on the GUI thread is cheap.
  Tests: 2 new in `TestStarnetTool` (re-probe after invalidate; dangling cleared by
  it), 3 new in `test_setup_wizard.py` (a *recommended* row re-probes its own tool and
  not the gate; a still-missing row says so; leaving the page re-probes a *recommended*
  tool so the warning bar cannot go stale) plus the existing Re-check test now passing
  the row's key.
- **Left alone** (not asked for; would be a UI addition): the main window's warning bar
  has *Install*/*Ignore* but no *Re-check*, so a tool installed with the wizard closed
  keeps its bar until the next `reload_context()` (a GUI restart, typically).  The
  wizard is now the reliable path.

## Previous work — the Windows exe must bundle the recipe helpers (**fixed 2026-09-22**, not committed)

A `report_stack_osc` python stage failed inside the Windows exe with
`ImportError: cannot import name 'report_registration' from 'starbash.recipes'
(unknown location)` (`private/sb.log`).

- **Cause.** `packaging/pyinstaller/hook-starbash.py` declared only
  `datas = collect_data_files("starbash")`, and `collect_data_files` collects
  *non*-Python files: the bundle got `starbash/recipes/README.md` and no modules
  (verified — that call returns exactly one `recipes` entry).  Nothing in `src/`
  imports `starbash.recipes` statically; only the recipe repos' TOML *script text*
  does (`from starbash.recipes import report_registration`, `crop`, `osc`), so
  PyInstaller's analysis could not see it.  Because the `recipes/` *directory*
  existed (the README), Python resolved `starbash.recipes` as an **empty
  namespace package** — which is what `(unknown location)` means.
- **Fix.** The hook now also declares
  `hiddenimports = collect_submodules("starbash.recipes") +
  collect_submodules("starbash.siril")` (`starbash.siril` is a PEP 420 namespace
  package with no `__init__.py` that only `recipes/report_registration.py`
  imports).  The CI PyInstaller command is unchanged — it already passes
  `--additional-hooks-dir packaging/pyinstaller`.  Wheel/pip installs were never
  affected: poetry ships both directories (checked by unpacking a built wheel).
- **Verified against a real frozen build** (Linux, ~30 s per build): a tiny entry
  script that imports those modules *dynamically* — invisible to analysis, exactly
  like the recipe text — dies with `ModuleNotFoundError` when bundled with the old
  hook and prints `OK` with the new one; `PYZ-00.toc` then carries all four recipe
  modules plus `starbash.siril.import_registration`.  They load from the PYZ:
  `_internal/starbash/recipes/` still holds only the README, and
  `_internal/starbash/siril/` does not exist at all.
- **Tests** (6 new, `tests/unit/test_packaging_hooks.py`): execute the hook the way
  PyInstaller does (`pytest.importorskip("PyInstaller")` — the `packaging` group is
  non-optional, so CI has it) and assert that every `starbash.recipes` module *and*
  every name the recipe TOMLs actually import is declared, that the declared names
  really import, and that the data files still carry defaults/templates/assets but
  no `.py`.  Four of them fail against the old hook.
- **Docs**: `AGENTS.md` gained a *Windows exe packaging (PyInstaller)* section
  (where the installer is built, the "declare what only a recipe script imports"
  rule, and how to reproduce a bundling bug on Linux).

## Previous work — `sb repo reindex --clean` (**implemented 2026-09-22**, not committed)

`sb repo reindex` gained an optional `--clean` that drops the named repo's (or, with
no argument, every repo's) indexed images and sessions *before* scanning, and prints
what it dropped.  No GUI equivalent was added — deliberately CLI-only.

- **Why it exists.** `Starbash.add_image()` skips any frame already in the `images`
  table, and returns headers (hence a session update) only when the frame was *not*
  found — `add_image_and_session()` comments this as "ONLY on first file scan
  (otherwise invariants will get messed up)".  So a plain re-index can never repair a
  session: a header corrected on disk updates the image row (with `--force`) while the
  session keeps describing the value it was first built from.  Wiping the repo's rows
  first makes every frame a first scan again.
- **`Database.reset_repo(url)`** is the new primitive: it clears a repo's images and
  the sessions those images built, but **keeps the `repos` row** so the scan can refill
  it.  It shares the two DELETEs with `remove_repo()` through the new private
  `_drop_repo_index(cursor, url) -> RepoRemoval`; `remove_repo()` then adds the repo-row
  delete.  Both return the same `RepoRemoval(images=…, sessions=…)` the removal work
  introduced, and `RepoRemoval.__add__` lets a multi-repo pass report one total.
- **Plumbing.** `Starbash.reindex_repo(repo, subdir=None, clean=False)` and
  `reindex_repos(clean=False)` both return a `RepoRemoval` (empty when not cleaning);
  the reset happens inside the file-repo branch, right after `repo_db_update()` and
  before the `rglob`.  `commands/repo.py::reindex` passes the flag through and prints
  `Cleared the index before scanning: <summary>` after the `ReindexView` closes.
  Existing callers (`Processing.reindex_if_needed()`, the GUI `reindex_job`) ignore the
  new return value and are unchanged.
- **Tests** (8 new; full suite 1363 passed / 1 skipped after `just lint`):
  `test_database.py` — reset keeps the repo row, leaves another repo alone, is a no-op
  for an unknown URL, and `RepoRemoval` totals add up; `test_app.py` —
  `test_reindex_repo_clean_rebuilds_the_sessions` (a `FILTER` corrected on disk stays
  `Ha` in the session after a *forced* re-index, becomes `OIII` after `clean=True`) and
  `test_reindex_repos_clean_rebuilds_every_repos_sessions`; `test_cli.py` — the
  single-repo and all-repo `--clean` invocations, plus an assertion that a plain
  reindex prints no "Cleared" line.

## Previous work — richer per-target report pages (**implemented 2026-09-16**)

The per-target markdown pages that `sb publish` / the GUI write to
`site/targets/<slug>.md` (then upload to GitHub Pages) now carry a **pretty HTML
tree of the processing stages with their parameters**:

- Renderer: `stage_tree_html()` in `src/starbash/publish/github.py` (plus
  `_param_row`/`_stage_row` helpers and the scoped `_STAGE_TREE_CSS`).  It turns
  `ProcessedTarget.stage_options()` into a `<div class="sb-stages">` block that
  embeds in the kramdown page (flush-left lines, no blank lines inside, so
  kramdown passes it through raw).  **Recipe defaults render in a grey class
  (`.sb-default`), per-target overrides in a bold amber accent
  (`.sb-override`)**, with the grey default shown beside the override it
  replaced; a legend explains the two.  Excluded stages stay visible but dimmed,
  struck through, with a dashed *skipped* pill — so the tree shows exactly which
  stages were used.  Stage headers also carry the recipe's declared `tool`
  (e.g. *siril*) and `role` as pills and the stage description.  **The stage
  name itself is a link to the recipe its TOML came from** whenever
  `recipe_url` is an http(s) URL (dotted underline, colour inherited); local or
  `pkg://` sources render as plain text.  All text is `html.escape`d.
- To feed it, `stage_declarations()` (`processed_target.py`) now also captures
  the recipe stage's `tool` (from `stage.tool.name`) and `role`, and
  `StageOption` gained additive `tool`/`role` fields that `stage_options()`
  populates (GUI consumers ignore unknown fields, so nothing else changed).
- `GitHubPublisher.publish()` builds the declarations **once** via the new
  guarded `_stage_declarations()` (`getattr(self.sb, "get_recipes", None)`; a
  context without it — the tests' `SimpleNamespace` — gets `{}` and the report
  just omits defaults), and `_targets()` now also returns the `ProcessedTarget`
  per target instead of dropping it.  The template `target.md.jinja` renders
  `{{ stage_tree }}` under the *Workflow* heading and also shows
  **Coordinates: RA / Dec** when `about.toml` carries them (skipping the `"N/A"`
  placeholder).
- CSS colours are tuned for the site's dark `jekyll-theme-midnight` theme
  (`_config.yml`): defaults `#9fb0c3`, overrides `#ffb454`.
- Tests: six new cases in `tests/unit/test_publish_github.py` (tree classes,
  escaping, empty-tree, publish with recipe declarations, publish without
  recipes, coordinates).  Full suite 1342 passed / 1 skipped after `just lint`.

## Previous work — GUI first-run setup wizard (**implemented 2026-09-16**, not committed)

`doc/plans/gui-setup-wizard.md` is done: the GUI's first run is a six-page
**`QWizard`** (welcome → you → output folders → raw-image folder picker → tools →
checklist) in `ui/qt/pages/wizard.py`, replacing the single-form `QDialog`.

- **Flow.** `Page` is an `IntEnum` of the six ids, and one `SetupWizard.nextId()` holds
  both dynamic edges (page 4 → 6 whenever no required tool is missing).
  `SetupPage.refresh()` re-reads the world and is called from `currentIdChanged` —
  *not* `initializePage()`, which `IndependentPages` only ever runs once.
- **Page 2 requires a username** (`isComplete()` computed from the field's own text,
  deliberately *not* a `user.name*` mandatory field, which Qt would count as
  "unfilled" for an already-configured user on a re-run). `validatePage()` writes the
  same keys as `sb user setup`, so each page saves as it is left.
- **Page 5 is the Siril gate:** `isComplete()` is False while a
  `ToolSeverity.REQUIRED` tool is missing (Qt turns that into a disabled
  *Next*/*Finish*), `validatePage()` re-checks and refuses, and *Re-check* calls the
  new `Tool.invalidate_availability()` — `ExternalTool.is_available` caches its probe,
  so a naive re-read kept reporting the old answer after the user installed Siril.
- **Page 6 is the checklist.** Only the *Tools* row gates *Finish*; the other three
  gate the two custom closing buttons — Qt does **not** gate custom buttons on
  `isComplete()`, so `SetupWizard` disables them at construction and again on every
  page change that is not the last, and `DonePage.refresh()` is the only thing
  allowed to arm them (see §3.6.3 of the plan).
- **Wiring:** `run_setup_dialog()` returns an action (`ACTION_PROCESS` /
  `ACTION_TARGETS` / `None`); `MainWindow.run_setup_wizard` + `_apply_setup_action`
  (reload context first, then `sb.selection.clear()` + `ProcessingPage.start_run()`)
  and `show_page_of_type()`; `ui/qt/app.py` schedules the wizard with
  `QTimer.singleShot(0, …)` after `window.show()`, guarded by
  **`is_wizard_complete(sb)`** — not by "is there a name" (revised 2026-09-16, §5.4
  of the plan): `wizard.setup_checklist(sb)` is the single list of setup minimums
  (`(title, complete, hint)` rows: your details / output folders / your raw images /
  tools), the closing page draws it and `is_wizard_complete()` folds it into one
  bool, so a tick and a re-opening wizard cannot disagree. The raw-image row wants a
  *folder*, not FITS inside it, and only a **required** tool blocks — both to match
  the pages and to avoid re-asking a user who is fine. Bare `sb` opens the GUI
  (Qt-free `desktop_session_available()` in `ui/qt/__init__.py`, honoured by
  `main.py`; `--no-gui` opts out), so an SSH box keeps the CLI path.
- **Tests:** `tests/unit/test_setup_wizard.py` (31 cases: the cached-probe *Re-check*
  regression, `nextId` skips, per-page saving, checklist gating, the watermark
  centring, the folders/images `validatePage` refusals, the closing-button gating,
  and three that pin `is_wizard_complete`/`setup_checklist` — each minimum in turn,
  the required-tool gate, and that `DonePage.blockers()` is the very same list),
  `tests/unit/test_gui_launch.py` (the bare-`sb` decision + three start-up triggers:
  first run, "has a name but no folders", and fully set up),
  the two old wizard tests removed from `test_gui.py`, `--no-gui` added to
  `test_cli.py`.
- **The three `attn ai` review notes were fixed the same day** (plan §3.6):
  - *Welcome watermark.* ModernStyle paints `WatermarkPixmap` top-left in a
    full-height label Qt builds *during* the first show, so
    `_centre_pane_mark(wizard)` (called from `SetupWizard.showEvent()`) finds that
    label by `QPixmap.cacheKey()` — the label's copy shares the watermark's key, the
    logo's differs — and sets only its alignment to `AlignCenter`.
  - *Output-folders page had a skip-an-answer path.* The checkbox's unticked state
    counted as "I keep them elsewhere", so the wizard walked on with nowhere to
    write. It is now two `QRadioButton`s (*the default folders*, pre-selected, or
    *somewhere else* + *Choose folder…*); `isComplete()`/`validatePage()` refuse the
    somewhere-else-with-no-folder answer, and picking a folder ticks the custom radio
    itself.
  - *Images page could be empty, and the closing buttons were live from page 1.*
    `ImagesPage.isComplete()`/`validatePage()` now require **a folder** (not FITS
    inside it — a folder of JPEGs only *warns*, since `raw/M31/lights` is normal),
    and `SetupWizard._disable_action_buttons()` runs at construction and on every
    non-`DONE` page change, because Qt creates custom buttons enabled and never
    consults `isComplete()` for them (hiding them does not work either — Qt re-shows
    them).
- **Two traps found while testing:** `setCurrentId()` is a no-op until the wizard is
  *shown* (the tests `show()` it offscreen first); and a raw-image repo is **not**
  simply "anything `regular_repos` returns" — that list hides only a plain `"recipe"`,
  while the default recipes Starbash installs for itself are `"std-recipe"`, so
  `_raw_image_repos()` filters an explicit kind set instead. A third, from the
  follow-ups: `tools_ok` must patch `tool_statuses` as well as
  `_required_tools_missing`, or a host without Siril fails the tools-page happy path.
- **Verified 2026-09-16:** `just lint` → *0 errors, 0 warnings, 0 notes*; full suite
  **1286 passed, 1 skipped**, the only failure being
  `test_tool.py::TestSirilToolRun::test_siril_tool_run_with_empty_script` — that test
  is deliberately mandatory (CI installs Siril) and this container has no `siril`
  binary, so it is environmental, not a regression.
- **Plan doc synced the same day:** `gui-setup-wizard.md` gained §3.6 (the three
  follow-ups above), §5.1 now opens with "what shipped is not this" (the images
  folder is added *synchronously* in `validatePage()` — no `add_repo_job`/worker), and
  §7's test table was rewritten with the real test names (the original list used
  working titles that never existed) plus a note listing what the plan promised but
  never shipped.
- **Next up:** nothing outstanding for this plan; the open questions elsewhere are the
  cancel-and-wait one in `qt-object-lifetimes.md` and phase 2 of `stage-roles.md`.

## Previously — StarNet detection inside Siril's flatpak sandbox

**Implemented 2026-09-15**, **not committed**.

- **The gap.** `StarnetTool` read Siril's settings from one place — platformdirs'
  `~/.config/siril` — so on Linux, where Siril is normally the flatpak app, the probe
  looked at a directory that Siril cannot see: flatpak gives its sandbox a private
  config home (`XDG_CONFIG_HOME=$HOME/.var/app/$FLATPAK_ID/config`), so
  `config.<version>.ini` really lives in
  `~/.var/app/org.siril.Siril/config/siril/`.  StarNet was therefore reported missing
  (and the star-removal stage skipped) on exactly the install most Linux users have,
  while macOS/Windows (native Siril) were fine — this closes the *Known issue* in
  `progress.md` and the *Open question* under *Integration CI* below.
- **`src/starbash/tool/starnet.py`** — `SIRIL_FLATPAK_APP_ID`;
  `_siril_flatpak_config_dir()` (the sandbox XDG path), `_siril_is_flatpak()` (the app
  id appears in the resolved `executable_path` — `SirilTool`'s candidate commands
  include it — or in a `siril.path` override, guarded by `MissingToolError`), and
  `_siril_config_dirs()`: **both** directories, the likely-live one first, de-duped,
  returned whether or not they exist (so a probe can say where it looked).
  `_starnet_configured()` scans every one of them — a dangling `starnet_exe` in one
  install must not hide a usable one in the other — and a newly found `starnet2` is
  written into the live directory's newest `config.*.ini` only
  (`_siril_config_to_write()`), rather than into whichever file happened to sort last
  in one directory's glob.  The miss path gained a `logger.debug` naming the
  directories scanned and whether `starnet2` was on the PATH, since "StarNet was not
  detected" was otherwise indistinguishable from "we looked in the wrong place".
- **The write's *timing* is unchanged.** The preference order only decides which
  existing file the auto-configuration fills in; a blank `starnet_exe` plus a
  `starnet2` on the PATH still fills it, and a non-blank one is still never rewritten
  (the deliberate side effect `tool-warnings.md` documents).
- **Tests** (`tests/unit/test_tool.py`, 10 new cases in `TestStarnetTool`): a
  flatpak-only config found (native dir present but empty), either directory's setting
  honoured, a flatpak dangling path not hiding a native usable one, the write landing
  in the flatpak file *and* inventing nothing in the other install's directory, only
  the live directory written when both hold a config, the newest `config.*.ini`
  version chosen, the diagnostic line, plus the search order itself (flatpak first for
  an app-id/`siril.path`-overridden Siril, native first otherwise, and identical
  directories not scanned twice).  `_make_tool()` now stubs `_siril_config_dirs`,
  which also keeps a real Siril config on the developer's machine out of the result.
- **Verified** (2026-09-15): `just lint` → *0 errors, 0 warnings, 0 notes*; full unit
  suite **1253 passed, 1 skipped**.  The *real* methods (nothing stubbed but
  `$HOME`) were also run against a temp home holding only the sandbox layout: both
  directories came back, the flatpak `config.1.4.ini` was found and filled with the
  `starnet2` from the PATH, and a value already set there was honoured.
- **Not done**: still unverified against a real flatpak run (this container has no
  flatpak), and the three-platform CI difference has not been re-measured.
  `just install-starnet` still installs 2.5.4 while the integration CI pins 2.6.2
  (pre-existing and unrelated — see the *Integration CI* note below).

## Current work focus — piped runs keep their log (`ui/cli_events.py`)

**Implemented 2026-09-15**, **not committed**.

- **The gap it closes.**  Fix 5/6 of the CLI-live-display thread gated the live display on
  `supports_live_display()` and, on a sink that cannot animate, printed only
  `runs_to_table()` at the end.  So `sb process auto > run.log` kept a table and *nothing
  else*: no `Target 1/3: M31` banner, no `Running: siril-cli -s -`, no tool stdout/stderr,
  no per-task status lines — the log you redirected the run for was the part that went
  missing.  Both `ReindexView` and `ProcessingView` also carried their own copy of the
  policy (`_interactive`, `Live(...) if ... else None`, `__enter__`/`__exit__`, `_finished`,
  `_refresh()`, `finish()`), and the choice of handler was invisible at the call site.
- **`src/starbash/ui/cli_events.py` (new)** — `CliEventHandler`: the lifecycle
  (subscribe/unsubscribe, at most one `Live`), the run model (`_note_run()`/`_drop_runs()`
  folding the bus's `run` snapshots into `_runs`/`_order`, `_run_caption()`/`_task_caption()`,
  `print_summary()` → `rich.runs_to_table`), and the policy as a hook:
  `_make_live()` returning `None` means "this sink cannot animate"; `interactive` reports a
  frame is owned; `__exit__` records `_aborted` and always calls `finish()` *before* the
  frame stops (so the settled frame is what remains).  `for_console(title, console)` is the
  one place the choice is made — a terminal gets `cls(...)`, anything else
  `SimpleLoggingEventHandler`.
- **`SimpleLoggingEventHandler`** — the fallback, and now a real log: one plain line per
  notable event (`Processing N task(s)`, run/target banners, `stage: title`,
  `Running: <cmd>`, tool stdout/stderr, `Success`/`Failed`/`Up-to-date`/`Ignored` per task,
  `Indexing <repo>` announced once + `Indexed N file(s) in <repo>`, rc-astro's status text),
  then `<title>: done` (or `: interrupted` when the block raised) and the flat summary.
  Tool lines print `markup=False, highlight=False` so a `[2024-01-01]` stays literal and the
  file greps; structured `stdout.<mime>` frames are skipped via
  `events.is_structured_stream()` (already republished as `tool.progress`); a bare `%`
  progress is skipped while its `message` is not; the table is omitted when no run was
  planned (an empty "No results" would read as a finding).  Reindex's sentence is
  deliberately identical to `ReindexView`'s, so one grep covers a bare scan and a run's
  pre-run scan.
- **Views keep only their painting.**  `ReindexView(CliEventHandler)`
  (`_make_live()` → `Live(self, ...)`, `REFRESH_PER_SECOND = 8`) and
  `ProcessingView(CliEventHandler)` (`_make_live()` → `Live(self, ...)`, 4).  `auto()` /
  `masters()` / `repo.py`'s three scan sites now build through `for_console()`.
  `ProcessingView._on_finish()` stays terminal-specific: it repaints the final frame with the
  run's verdict (`Failed: …`, `<title>: interrupted`, `<title>: done`) and prints the table
  only when it owns no `Live` (reachable only by constructing it directly on a dumb sink).
- **Tests**: `tests/unit/test_cli_events.py` (new) — `TestForConsole` (terminal → subclass,
  pipe → fallback), `TestSimpleLoggingEventHandler` (exact line lists for a run, stderr, a
  literal `[`, a skipped structured stream, a skipped percentage, the end-of-run table with
  its borders and status word, an interrupted run, a repo scan with no table, a run that
  planned nothing, stop-observing-after-exit) and `TestPrintSummary`.  One assertion added to
  the piped-scan test in `tests/unit/test_cli.py` (no empty table in a scan's output).
  Full unit suite: **1203 passed**.
- **Docs**: `doc/plans/cli-live-display.md` → new *Fix 8* section (+ Files/Risks updates);
  `AGENTS.md` → new *CLI observers* bullet; `.github/copilot-instructions.md` → the reindex
  paragraph; `systemPatterns.md` / `progress.md` → the factory + base-class pattern.
- **Verified** (2026-09-15): `just lint` → *0 errors, 0 warnings, 0 notes*; full unit suite
  **1203 passed**; `pytest tests/integration/test_workflow.py -m integration -n0` (the outside
  consumer — it runs `sb process masters`/`sb process auto` for real and scrapes stdout for
  ≥10 `Success` rows) → **13 passed in 650.84s**, so the fallback neither lost the table nor
  invented lines around it.
## Current work focus — Masters grouping, and the xdist SIGSEGV its tests triggered

**Implemented 2026-09-15**, both **not committed** (suggested split: the GUI grouping,
then the crash fix).

- **Masters grouping** in the Processing page's run tree (full map in the bullet further
  down): every master (calibration) run is nested under one lazily-created, collapsed
  `Masters` group, with `_scroll_to` replacing `QTreeWidget.scrollToItem` (Qt's
  `scrollToItem` expands collapsed ancestors — that would pop the group open on the
  first streamed log line).
- **The xdist-only SIGSEGV** the extra tests made likely is a *third* Qt-lifetime bug,
  written up in [`doc/plans/gui-widget-teardown.md`](../../doc/plans/gui-widget-teardown.md).
  Root cause: **nothing ever destroyed a test's widgets.** Qt delivers a
  `DeferredDelete` event only from a *running* event loop, and a pytest session never
  enters one — measured: `close() + deleteLater() + processEvents()` leaves the C++
  object alive, while an explicit `sendPostedEvents(None, DeferredDelete)` deletes it.
  So pytest-qt's `deleteLater()` for `qtbot.addWidget()` was a no-op: the widget stayed
  alive in C++ while its Python wrapper became garbage, and **whichever thread next ran
  a cyclic collection** destroyed that live widget tree there. Under xdist that was a
  `QThreadPool` thread running a later test's keyring job — hence
  `~QAbstractItemView` executing on a thread with no event dispatcher
  (`QBasicTimer::stop: Failed. Possibly trying to stop from a different thread` is its
  calling card, from the seven timer stops that destructor begins with) and a SIGSEGV
  in `QAbstractItemViewPrivate::disconnectAll()`; serially the same thing happened on
  the *main* thread, mid-`processEvents()` (`QTimerInfoList::activateTimers`).
  - Fix: `tests/conftest.py`'s teardown hook destroys them on the GUI thread
    (`_destroy_pending_gui_widgets`: deliver pending events → `sendPostedEvents(None,
    DeferredDelete)` → `processEvents()` → `gc.collect()`), after the pool drain and
    before fixture finalization.
  - The flush then exposed a *latent* bug it made deterministic: a job callback that
    PySide cannot tie to a receiver (`partial(self._on_sessions_loaded, path)`) is not
    auto-disconnected, so its report still ran against the deleted page and raised
    `RuntimeError: Internal C++ object ... already deleted` **from inside the event
    loop** — two teardown errors in `test_targets_page.py`, reproducibly. Fix: the new
    `workers.guard_callback` (same `shiboken6.isValid` idea as `Worker.run`), applied
    in `Page.start_job`, `TargetsPage._request_sessions` and the preview popup's two
    lambdas.
  - Evidence: with the flush disabled, `pytest tests/unit/test_gui.py -n0` segfaults
    (exit 139, 2 of 3 runs) and the new test fails; with it, 64 passed, and a
    page/window destruction log (the `/tmp` `qtdestroy` plugin) shows **58 destructions,
    all on `MainThread`** — previously *zero* widgets were destroyed during a run. The
    native stack (an `LD_PRELOAD` handler chained to faulthandler, plus
    `python3.12-dbg`) bottoms out in `QThreadPoolPrivate::stealAndRunRunnable` +
    `start_thread`, i.e. a pool thread.
  - Full suite **1228 passed / 1 skipped**; `just lint` 0 basedpyright errors.

## Current work focus — one event-driven CLI bar (Fix 7: `Processing.progress` removal)

**Implemented 2026-09-15**, recorded in `doc/plans/cli-live-display.md` (Fix 7).
The core no longer owns *any* Rich progress bar: every bar was the CLI's one live
widget or a second renderer fighting it (the Fix 5 bug class).

- **`Processing` has no `progress`**: the `progress=` parameter, `self.progress`,
  `_owns_progress` and `start()`/`stop()` are gone, as are the "Processing
  targets..." / "Processing: <target>" bars — `run_all_stages()` now enumerates its
  targets so the run boundaries can carry `index`.  `ProcessingLike.progress` is
  removed too; `test_processing.py::TestProcessingOwnsNoDisplay` asserts a real
  `Processing` has no `progress` attribute, so a GUI cannot pick up a stray display.
- **The run's size comes from the core, not a bar**: `doit.MyReporter.initialize()`
  publishes the new `EVENT_TASKS_PLANNED` (`tasks.planned`), and
  `EVENT_PROCESS_TARGET` / `EVENT_RUN_STARTED` now carry `index` (+ `total`).
- **`ProcessingView` owns the one bar**, aimed at a *phase*:
  `Starting...` (indeterminate) → `Indexing files` → `Planning` → `Processing tasks`
  → `Collecting inputs`.  `_set_bar()` resets only when the *phase* changes (one
  clock per phase), `_advance_bar()` never passes the total, and the run's task
  counts live in the view (`_tasks_done`/`_tasks_total`) because another phase may be
  holding the bar.
- **`EVENT_MERGE_PROGRESS` / `EVENT_MERGE_FINISHED`** (`merge.progress` /
  `merge.finished`, every 25 frames **and** always the last) replaced
  `rich.progress.track()` in **both** input collectors: `doit.merge_to()` and
  `tool/siril.py::link_or_copy_to_dir()` (the latter drew the identical bar on
  *every* Siril stage, and its "no symlinks here" hint is now a log line).  A
  collection *borrows* the bar mid-task and `merge.finished` hands it back to
  `tasks`, so the much longer tool run that follows keeps advancing.
- **Verified scope**: no `track(` call remains anywhere in `src/`, and the only
  `Progress` widgets left are the CLI's own (`commands/process.py`, `ui/cli.py`)
  plus one deliberate leftover — `publish/github.py::GitHubPublisher.publish()`
  opens a `Progress` on `starbash.console` and *is* called from the GUI's
  `publish_github_job` (same bug class, publish subsystem, out of Fix 7's scope;
  documented in the plan's *Risks / notes* with the fix sketch).
- **Tests**: `test_doit.py::TestMergeToReportsProgress` (a real 26-frame
  `merge_to()`), `test_tool.py::TestLinkOrCopyToDir` (the same contract for Siril's
  collector, including that a re-run meeting its own links still counts every
  frame), the merge-phase cases in `TestLiveStatusLine`, plus `test_emit_hooks`,
  `test_events`, `test_processing` and `test_run_tree_rich`.  Full suite
  **1224 passed / 1 skipped**, `just lint` 0 basedpyright errors.
- **Not committed** — the working tree holds the change for the developer to commit
  (suggested split: core/view change, then the two collector changes).

## Current work focus — Qt object lifetimes (the SIGSEGV and the CI RecursionError)

**Fixed 2026-09-15**, recorded in `doc/plans/qt-object-lifetimes.md`. Two
"unrelated" failures were one bug: a Python reference kept after Qt deleted the C++
object behind it (PySide then raises `Signal source has been deleted`, or — once the
freed memory is reused — segfaults).

- **Bug 1 (the SIGSEGV):** `run_async` jobs were never waited for. A thread dump in
  `pytest_runtest_teardown` shows `test_every_page_refreshes_without_error`'s identity
  job sitting in `keyring → get_all_keyring → entry_points()` **every single run**
  (`activeThreadCount() == 1` before teardown), so at interpreter shutdown Python
  dropped the `WorkerSignals` it emits from and the late emit hit freed memory.
  Fix: `tests/conftest.py` drains the global pool before `gui`-test fixture finalizers
  and at session end; `Worker.run` drops an outcome whose signals are gone
  (`shiboken6.isValid`) and `_report` is guarded; `Worker.setAutoDelete(False)` so Qt
  cannot delete the runnable under `_live_workers` (or a caller's `_stop_worker`).
  Measured: late-emit errors 2/2 per run before → **0/8** after, and the whole suite
  (xdist, as CI runs it) is 1206 passed / 0 late emits.
- **Bug 2 (the CI `RecursionError`):** `EventBusBridge`'s bus subscription is a plain
  Python reference, and `MainWindow.closeEvent` skips `_bus.close()` when a page
  refuses to leave — so a bridge outlives its window
  (`test_targets_page.py`'s navigation test leaks one; measured
  `subscriber_count() == 1` after it). Every later `publish` then called into the dead
  object, and because `publish`'s error path is `logger.exception` **and** an
  in-process tool's log forwarder republishes *every* record
  (`_ToolSourceFilter(None)` accepts all), the report published, failed again, and
  recursed. Fix: a `destroyed` → `close()` **lambda** (PySide does not deliver
  `destroyed` to a slot defined on the dying object — measured), a `shiboken6.isValid`
  self-heal in `_on_event`, and `events._report_subscriber_failure` refusing to log
  while a failure report is already in flight.
- Three new GUI/event regression tests, each verified to fail against the pre-fix code
  (e.g. the late emit raises `RuntimeError: Signal source has been deleted`; with
  `autoDelete(True)` a finished worker's wrapper is `isValid == False`).
- **Open (needs a decision, not implemented):** should `MainWindow.closeEvent` cancel
  and wait for in-flight jobs (`workers.shutdown(timeout)`)? Options and trade-offs
  are in the plan's *Open question*; the guards above already make the current
  behaviour safe, so this is purely about not silently losing work on quit.
- Debugging lesson worth keeping: a helper that swallowed `ImportError` hid a wrong
  import (`QApplication` from `QtCore`, not `QtWidgets`), which made a "validated"
  drain silently do nothing for several rounds. Check the probe, not just the result.

## Current work focus — stage roles (Phase 1 implemented)

`doc/plans/stage-roles.md` Phase 1 is **implemented** (2026-09-14): a stage may
declare an optional `role` and only the best-priority *available* implementation
runs, with `after` generalized to name a role. Both blocking questions were settled
2026-09-14 and are on record in the plan (§7.1, §7.2):

- **§7.1 — a *higher* `priority` wins** (the code's existing `reverse=True` rule), so
  no recipe renumbering and no risk to the conflicting-output resolver;
  `doc/toml/guide.md` ("lower runs earlier") was the doc that needed fixing, not the
  code.
- **§7.2 — `exclude_by_default` was dropped** rather than honoured: roles subsume it.
  The read in `ProcessedTarget._set_default_stages()` is gone (a stage the user has
  not touched is now enabled), the two GraXpert stages became ordinary role
  candidates (`priority = 300` vs rc-astro's `350`), and the flag was deleted from
  both recipes and from `doc/design/new-params.md`.

What landed, in one pass: `select_stages()` + `StageSelection`/`resolve()` in
`stages.py`, the `resolve=` hook on `sort_stages()`, the `select_stages()` call in
`Processing._job_to_tasks()` (before any task exists, so the losing branch never
materialises), role resolution in `_get_prior_tasks()` (providers become literals,
so the alternation-slicing hack is gone), and six palette `after` values switched
from `noise_exterminator` to the `denoise` role. New tests:
`tests/unit/test_stage_roles.py` (unit + recipe + pipeline fallback) and
`TestGetPriorTasksWithRoles` in `tests/unit/test_processing.py`.

Two facts verified while reviewing (written into the plan so they are not
re-derived): `sort_stages()` ties break by **earlier** catalog order (stable sort
over the default `0` — *not* later-wins), and the role name `denoise` **does**
collide with the GraXpert stage of the same name, which the union +
canonicalisation rule resolves to exactly one provider per branch.

Phase 2 (GUI grouping, per-session role resolution) and Phase 3 remain open; the
recipe edits live in the `starbash-recipes` submodule, which is committed separately
by the human.

## Current work focus — the Targets page drives `sb select`

The Targets page is now a second *editor* of the persistent session selection, so
its list, its single-target detail pane and `sb select` cannot disagree:

- **The list always shows every processed target** (it is a picker); the rows named
  by the selection are **pre-highlighted**, and with no target filter *every* row is
  highlighted, because "no filter" means every target is in effect — the same thing
  the CLI says. Reading and writing both go through the one `Selection` instance the
  GUI already shares with the CLI.
- **Qt's `ExtendedSelection` already implements the wanted click semantics**: a probe
  confirmed a plain click collapses the selection to the clicked row (even on an
  already-highlighted row) and Ctrl+click toggles, with `currentIndex()` already on
  the clicked row when `selectionChanged` fires. So no event filter or custom
  collapse logic — the page only adds the write-back (`_write_selection`) and, on a
  refresh, never rewrites a selection the user did not touch.
- **The explorer is shown only while exactly one row is highlighted**; otherwise the
  right column (`self._pane`, a `QStackedWidget` over the explorer and a hint label)
  explains itself and nothing stays loaded. A stack rather than hiding the pane keeps
  the splitter at its 22 % share instead of letting the list jump to the full width.
- Unsaved edits are settled *before* the highlight leaves a dirty target, and a
  cancelled prompt restores both the highlight and the in-memory edits (the pane
  skips reloading an already-loaded target).
- `services.preferred_target` became `services.selected_targets()` (the whole list),
  and the never-assigned `_desired_target` field is gone.
- Tests: 3 new GUI cases plus 2 rewritten ones in `tests/unit/test_targets_page.py`
  (37 pass) covering the pre-highlight, the empty-filter and unmatched-target hints,
  click/Ctrl+click toggling, and the dirty-target prompt. `just lint` clean
  (basedpyright 0 errors). Plan/design: `doc/plans/targets-selection-sync.md`,
  `doc/plans/gui.md` §5.5.
## Current work focus — up-to-date skips are not failures

A no-op re-run used to announce *"92 stage(s) run, 0 succeeded, 92 failed."* and
show every task as `skipped`, which reads like a broken run.  Both came from
treating doit's tri-state `success` as a boolean:

- **Caption** — `ui/qt/jobs.py::process_job` computed
  `failed = len(results) - succeeded`, so an up-to-date skip (`success=None`,
  published by `MyReporter.skip_uptodate` with `reason="Current"`) was counted as
  a failure.  The counting now lives in the dependency-free
  `run_state.ResultSummary` (`total` / `succeeded` / `up_to_date` / `failed` plus a
  `message` line), returned by `process_job` as `count` / `succeeded` /
  `up_to_date` / `failed` / `message` and rendered by the Processing page's
  caption.  The noun was corrected to `task(s)`: a `ProcessingResult` is one doit
  **task**, not a stage.
- **Status word** — `RunStatus.SKIPPED.label` is now `up-to-date`, via the new
  module-level `_LABELS` map (which also carries the pre-existing
  `PENDING → unused`), and `rich._STATUS_WORDS["skipped"]` is `Up-to-date` for the
  CLI's flat results table.  The **persisted value stays `"skipped"`**, so
  `run-log.toml` and older logs are untouched — only display words changed.  Stage
  rows roll up the same way (all tasks skipped → stage reads `up-to-date`), and
  `RunTree.success` already treated skips as non-failures.
- Deliberately unchanged: the `Ø` glyph and the amber styling for `SKIPPED` (still
  visually distinct from `✓`), and the `(Current)` reason the CLI live tree
  appends per task.  `skip_ignore` (reason `Ignored`) would now also read
  `up-to-date`, but starbash never calls `doit ignore`, so it is unreachable.
- Tests: `TestResultSummary` and the `SKIPPED` label case in
  `tests/unit/test_run_state.py`,
  `TestRunsToTable::test_up_to_date_skips_are_not_reported_as_failures`, and
  `test_processing_page_labels_up_to_date_tasks` in `test_gui.py`.  Also verified
  the real render path (`RunState.to_plain()` → `runs_to_table` → `Up-to-date`).
  `just lint` clean (basedpyright 0 errors); full suite **1090 passed**.

## Current work focus — auto re-index before each processing run

A run now scans the user's image folders first, so frames added since the last run
are not silently dropped by `search_session()`. It is a **user preference, on by
default**, and there is a GUI checkbox for it.

- **Core**: `src/starbash/preferences.py` (new) holds `DEFAULT_AUTO_REINDEX = True`
  and `auto_reindex_enabled(repo)` (reads `reindex.auto`), mirroring
  `analytics.py`'s canonical-defaults pattern. `Processing.reindex_if_needed()`
  (`processing.py`) consults it and calls `Starbash.reindex_repos()`, returning
  whether a pass ran. Documented as a commented `[reindex] auto = true` line in
  `templates/userconfig.toml`.
- **Call sites**: `sb process auto` (the non-`session_num` branch) and
  `sb process masters` call it inside the `with view, Processing(...)` block;
  the GUI calls it at the top of `jobs.process_job` (before
  `token.raise_if_cancelled()` / `run_all_stages()`).
- **Progress**: no new events — the pass reuses `reindex.progress` /
  `reindex.finished`, already published by `Starbash.reindex_repos()`, and every
  front end now renders them: `ProcessingView._on_event` (caption
  `Indexing <repo> — done/total`), `ProcessingPage._on_event` (bar range/value +
  caption) and the GUI's Repositories page. `ProcessingPage` also resets the bar to
  indeterminate on `EVENT_PROCESS_TARGET`, so a finished scan cannot leave a full
  bar looking done.
- **The core draws nothing** (follow-up to the tool migration in
  `doc/plans/cli-live-display.md`): `reindex_repos()` / `reindex_repo()` lost their
  `rich.progress.track()` bars *and* the `show_progress` flag that had been added to
  silence them, because a bar drawn from the core renders on Rich's *global* console
  while the CLI's live view runs on the separate `starbash.console` — and the GUI's
  re-index/add jobs were opening a display from a worker thread onto the process's
  stdout even though the page already drew the scan. `sb repo reindex` and
  `sb repo add` needed a replacement observer, so `ui/cli.py::ReindexView` (new) is
  it: a `Live` + a per-repo bar, plain `Indexed N file(s) in <repo>` lines when the
  sink cannot animate, and no `Live` at all on a pipe.
- **GUI settings**: `SettingsPage` gained `_auto_reindex` ("Scan my image folders
  before each processing run", form row *Indexing*), read in `refresh()` through
  `auto_reindex_enabled()` and written on save as `reindex.auto`.
- **Tests**: `tests/unit/test_preferences.py` (new), `TestAutoReindex` /
  `TestAutoReindexIntegration` in `test_processing.py` (default-on, opt-out,
  explicit-true; the integration pair drives a real `Starbash` so the preference is
  read from the real user config), `tests/unit/test_reindex_view.py` (new, 7 tests
  for the CLI view), the core's event-reporting test plus
  `test_the_core_draws_no_progress_bar` in `test_app.py` (replaces two tests that
  mocked `track()`), the reindex branches in `test_run_tree_rich.py` and the
  settings/processing-page cases in `test_gui.py`.

## Current work focus — Targets explorer + structured session masters

Implemented the Targets-screen redesign and the structured `sessions.masters`
schema (see `doc/plans/gui.md` §5.5 and the new `doc/plans/session-masters.md`;
the sequenced build order is recorded in `doc/plans/targets-redesign.md`).

- **Targets page** (`ui/qt/pages/targets.py`): the left list is now a **narrow
  picker** (`TARGET_COLUMNS` = Target only, `_TARGET_LIST_SHARE = 0.22`); the
  right pane is one tree with two top-level groups — `Stages` (unchanged
  checkable stage/param tree) and `Sessions` (only when `sessions.toml` records
  masters). Under each session are `Bias`/`Dark`/`Flat` rows showing the chosen
  master + `auto`/`user`. The detail pane is a `QStackedWidget` swapping the
  existing option editor with a new `MasterPicker`
  (`ui/qt/widgets/master_picker.py`): a radio list of scored candidates with
  score + reason, and *Reset to automatic*.
- **Async sessions load**: `services.load_session_options` parses the (possibly
  multi-MB) `sessions.toml` through `workers.run_async` with a `BusyIndicator`
  over the tree; a stale result is dropped by comparing the path. Stage-only
  edits never rewrite `sessions.toml`.
- **New `sessions.masters` schema**: `[sessions.masters.<type>]` now carries
  `selected` + `selected_by` (`"auto"`/`"user"`) and one `[[…candidates]]`
  table per scored candidate with structured evidence (`gain_match`,
  `temp_delta_c`, `time_delta_days`, `in_future`, `instrument_match`,
  `camera_match`, `dimensions_match`, `filter_match`, `reasons`). Legacy
  `used`/`excluded` string arrays still load — tomlkit drops inline-array
  comments, so legacy entries carry no `reasons`.
- **Processing honours a user pick**: `_resolve_input_master()` uses
  `_pick_master()` — a prior `selected_by = "user"` entry wins as long as that
  master is still a candidate, otherwise the top scorer — and writes the new
  shape via `_master_selection_table()`.
- Model accessors: `ProcessedTarget.session_options()` /
  `save_master_selections()` (+ `_parse_master_entry`), re-exported by
  `ui/qt/services.py`. `score.py`'s `ScoredCandidate` gained `reasons`/`details`
  and `to_toml_table()`.
- **Polish (2026-09-14)** — four follow-ups on the explorer:
  - **Sessions are listed above Stages** (`_rebuild_tree` calls
    `_build_sessions_group()` before building the stage group), because picking a
    session's calibration master is the more common edit and the stage list is long.
  - **The one-column target picker stretches** (`setStretchLastSection(True)` on
    `_table`): `make_table` deliberately leaves the last section fixed (right for the
    multi-column tables, where stretching gave a bare number a huge empty cell),
    which left the 180px Target column stranded ~40px short of the scrollbar.
  - **Master names are links** — in the tree (the *value* cell of a `Bias`/`Dark`
    row; the type cell is not a file) and in every `MasterPicker` row (its Master
    cell): hovering previews the frame, activating opens it. A plain click in the
    picker still only *chooses*, so the picker's `LinkDecorator` uses
    `open_on="activated"`. `services.master_url(sb, path)` resolves a recorded
    repo-relative master via `repo.resolve_path()` and returns `None` when there is
    no local master repo or no real file — so a dead name is never underlined.
    `widgets/file_links.set_link()` now takes a `QTableWidgetItem` too; the two Qt
    item APIs differ (a table item *is* one cell and takes no column argument).
  - **Hover previews are user-resizable**: `_PreviewGrip` is a small painted handle
    at the card's bottom-right that resizes the popup by hand — `QSizeGrip`
    asks the platform to run a resize loop, which a frameless `Qt.Tool` window does
    not reliably get (and the offscreen test platform has no equivalent for). It sits
    in its **own right-aligned layout row** below the body, not overlaid on the body's
    corner: an overlay swallowed the corner of the text view's own scrollbar (its
    down-arrow became undraggable), so `_CHROME_H` budgets the extra row instead.
    The dragged size is remembered process-wide (`_PreviewPopup._user_size`), clamped to
    `MIN_WIDTH`/`MIN_HEIGHT` and to the screen, re-placed beside the hovered cell,
    and a previewed image is re-scaled to the new size (debounced by
    `RESCALE_DELAY_MS`, re-rendered from the kept source `QImage` so growing stays
    sharp). Hugging is skipped once the user owns the size, so the next hover of a
    small thumbnail cannot shrink their window back down. Because `_user_size` is
    class-level state, `test_hover_preview.py` has an autouse fixture that resets it.
    The floor is really `_PreviewPopup._minimum_size()` — `max(MIN_WIDTH/MIN_HEIGHT,
    the window's own minimum)`. A top-level `QLayout` pins the window's `minimumSize`
    to its contents, and the text view's share of that is font/platform dependent:
    ~88px of height on Linux, ~194px on macOS, where Qt then refuses to shrink the
    popup to `MIN_HEIGHT`. Clamping only to the constants therefore recorded a
    `_user_size` the window could not take (fixed 2026-09-15, after the macOS CI run
    failed `test_dragging_the_grip_inwards_stops_at_the_minimums` with 280x194 vs
    280x180); the test now reads the floor back from the popup, with a second test
    covering the above-`MIN_HEIGHT` case.
  - **Hover previews are movable**: the title row is a `_TitleBar` widget
    (`SizeAllCursor`, own-row QSS-transparent widget) that translates a left-drag
    into `window().move()` — the same hand-rolled approach as the grip, because a
    frameless `Qt.Tool` window gets no window-manager titlebar and
    `QWindow.startSystemMove()` is not dependable for it. The title *label* is
    `WA_TransparentForMouseEvents` so dragging the file name itself moves the popup
    (not just the blank space beside it); the ✕ button is a sibling child and keeps
    working. Resizing no longer re-anchors to the hovered cell (that would teleport
    a popup the user moved) — `_on_grip_dragged` calls `_keep_on_screen()`, which
    only nudges the window back if growth pushed an edge off the screen; `_anchor`
    is gone.
- **Latent test bug exposed and fixed**: `test_targets_page.py`
  ::`test_master_picker_is_exclusive_and_resettable` constructed a `QWidget` with no
  `QApplication` alive and only passed when the xdist worker happened to run another
  Qt test first (Qt *aborts* — not raises — in that case). It now takes `qapp`;
  adding tests shifted xdist's load balancing and made the crash reproducible.
- Tests: `tests/unit/test_processed_target_sessions.py`,
  `tests/unit/test_processing_masters.py`, extended `test_score.py` and
  `test_targets_page.py`. Full suite **1049 passed**; `just lint` clean
  (0 basedpyright errors).

## Previous focus — GUI "Publish to GitHub"

Implemented [`doc/plans/gui-github-publish.md`](../../doc/plans/gui-github-publish.md):
the GUI Publish page can now publish for real, including the first-run sign-in +
App-install steps, sharing the publish sequence with the CLI.

- **Core extraction**: `src/starbash/publish/github_publish.py` (new) holds the
  whole sign-in → App-check → create-repo → upload-blobs → commit → configure-Pages
  sequence with **no** Rich/terminal/Qt imports.  Callers pass a `StepReporter`
  (`(description, completed, total)`) and do their own user-facing work.  It owns
  `CLIENT_ID` / `APP_SLUG` / `APP_INSTALLATION_URL` / `PUBLISH_REPOSITORY`
  (`"starbash-public"`) / `UPLOAD_PATH_BLACKLIST` / `MAX_BLOB_UPLOADS`,
  `PublishResult`, `GitHubAppNotInstalledError`, and `collect_site_files`,
  `upload_blobs`, `publish_site`, `finish_device_login`, `credential_service`,
  `refresh_if_needed`, `save_credential`, `pages_url_for`.
  `publish_site(..., require_app=True)` exists for front ends that already guided
  the user past installation (the GUI passes `False`); `finish_device_login(...,
  sleeper=...)` lets a cancellable front end interrupt GitHub's poll interval.
- **CLI**: `commands/publish.py`'s `_publish_github` is now only prompts + Rich
  rendering (its `_upload_blobs` and the rest of the sequence were deleted) —
  behaviour unchanged, existing command tests untouched and green.
- **GUI jobs** (`ui/qt/jobs.py`): `github_sign_in_job` (device flow; reports
  `{"user_code","verification_uri"}` early so the dialog can show/open it while
  polling, and **deliberately does not save** the credential — the App must be
  installed first), `github_install_job` (loads/checks the credential off the GUI
  thread and only then `save_credential`s — saving it **with** the account name
  GitHub reports; returns `{"signed_in","installed","login"}`, with
  `signed_in=False` meaning "start over"), `github_identity_job` (reads the stored
  credential off the GUI thread and returns `{"signed_in","login"}` for the page —
  no network call), `publish_github_job` (full publish for the account GitHub
  reports, so **no username argument**; reports `(description, completed, total)`
  tuples that drive the page's progress bar, and records the account name beside
  the token), and `_cancel_aware_sleeper`.  The dead `publish_job` (local
  generation, no upload) is gone.
- **Key decision — `needs_sign_in` / `needs_install` are *returned*, not raised.**
  Neither is an error; the page opens the setup dialog and then simply calls
  `_on_publish()` again (the credential is re-read from the store, so no state is
  threaded back).
- **Key decision — the GitHub account is never typed.**  `GitHubCredential` gained
  a persisted `login` (empty for credentials saved before it existed);
  `credential_service`'s rotate callback and `refresh_if_needed`'s **return value**
  both carry it across a token refresh, and `refresh_if_needed` now returns the
  credential in effect so a caller cannot save the expired one back over a rotated
  token.
- **Dialog** (`ui/qt/widgets/github_login.py`, new): `GitHubSetupDialog` runs
  `STEP_WELCOME → STEP_WAITING → STEP_INSTALL → STEP_DONE` off one widget set
  (`_show_step` + `_on_primary`/`_on_secondary` dispatch); its contract is just
  `ready`.  `run_github_setup(parent, *, start_at_install=False)` is the entry
  point (`start_at_install=True` skips straight to installing when a token exists
  but the App does not).  Closing the window is treated as Cancel — both call
  `_stop_worker()` and set `_closed`, and every callback early-returns on
  `_closed`, so a late result can never touch a dead window.  `theme.py` gained a
  `DeviceCode` rule (large monospace) because the code must be transcribed
  accurately.
- **Dialog re-fit after a step reveals text** (`_refit()`, called at the end of
  `_show_step`; `_set_status()` routes every `_status.setText(...)` through it).
  The dialog is shown once, on `STEP_WELCOME`, so each later step has to grow the
  window itself — without this the device code and the install step's
  instructions were **vertically clipped**.  `adjustSize()` alone does not fix it
  (a word-wrapped `QLabel.sizeHint()` under-reports height at the layout's real
  width), and `heightForWidth()` is accurate but **sticky**: `QLabel` clamps its
  hints by the minimum height it was last given, so a window that grew would never
  shrink again.  `_refit()` therefore zeroes the wrapped labels' minimums, lets
  the layout settle (`_box.activate()`), re-measures each with
  `heightForWidth(label.width())` (`max(0, …)` — an empty label reports `-1`),
  settles again, and only then calls `adjustSize()`.
  `test_github_setup_dialog.py::test_a_revealed_step_is_not_clipped` renders each
  step and asserts the text fits; it calls `theme.apply_theme(qapp)` first, because
  the metrics that expose the bug come from the themed fonts (the default test
  platform styles the `DeviceCode` label with a smaller font, hiding it).
- **Page** (`ui/qt/pages/publish.py`): a `#Primary` *Publish to GitHub* button, a
  compact `Spinner`, *Open in browser*, and a progress bar hidden unless a publish
  is in flight.  Buttons lock during the job and success emits the page's `status`
  signal.  Two follow-up behaviours (user request, same session):
  - the GitHub account box is **read-only** — `refresh()` runs
    `github_identity_job` and shows the account recorded with the credential
    (`"Signed in to GitHub"` placeholder when a pre-`login` credential has no
    name), and the publish job uses the account GitHub reports instead;
  - *Open in browser* **starts disabled** and is enabled only after a publish
    returns a `pages_url` (`https://<owner>.github.io/starbash-public/`), which it
    opens; a later failed publish keeps the link to the live site.  The
    *Generate report site* and *Open site folder* buttons were removed (generating
    without publishing was a dead end) — so `publish_job` is gone too;
  - the status line is **rich text** so the pages URL in the success message
    (`"Published N files to <url> ..."`) is a clickable link *in place* (user
    request): `_set_status()` HTML-escapes every message, then turns the message's
    own mention of `_pages_url` into an `<a href>` anchor (no URL → left plain;
    never appended, so a URL-less message stays unchanged).  `linkActivated` goes
    through `open_with_status` (the same helper Targets uses).
- **Tests**: `tests/unit/test_github_publish.py` (core sequence, plus the
  credential round trip / TOML fallback / pre-`login` back-compat and the
  login-preserving rotation), `tests/unit/test_github_jobs.py` (new: the identity
  readback and the account recorded by install/publish, with
  `credential_service`/`GitHubCredentialStore` stubbed),
  `tests/unit/test_github_setup_dialog.py` (every step transition, the two
  "return to an earlier step" paths, cancel/close cancelling the worker *and*
  ignoring a late result, `run_github_setup`'s return value, and
  `test_a_revealed_step_is_not_clipped` — it applies the real theme, renders each
  step and asserts no wrapped text is cut off, which is what pins `_refit()`) and
  `tests/unit/test_publish_page.py` (publish flow, the read-only account field,
  *Open in browser* gating/URL, the dialog handoff + re-run for both `needs_*`
  states, failure path).  Both GUI modules monkeypatch `run_async` with a
  **recorder** (`_RecordedJob` + `_FakeWorker`) that also captures the job
  callable, so tests can run the real job with a stub `report` and assert what was
  passed in — no network, callbacks invoked directly on the GUI thread.
  `test_publish_page.py` stubs `Page.show_error` autouse so a regression cannot
  raise a **modal dialog and hang a headless run**.
  Full suite: **1028 passed**; `just lint` clean.

## Current work focus — Repositories page uses the CLI's repo list

GUI fix for `ui/qt/pages/repositories.py` + `ui/qt/services.py`:

- **`load_repos(sb, *, show_all=False)`** now defaults to
  `RepoManager.regular_repos` — the exact set `sb repo list` shows (it goes
  through the same property, so the two cannot drift) — and returns
  `RepoManager.repos` (the CLI's verbose listing, incl. preferences / recipe /
  `pkg://`) only when `show_all=True`.
- **Page**: a *Show all repositories* `QCheckBox` toggles `refresh()` between the
  two; it is the only other caller of `load_repos`.
- **Add-kind limits**: `_update_add_kinds()` disables the *Master frames* /
  *Processed output* entries in the add-kind combo once
  `repo_manager.get_repo_by_kind(kind)` finds one — the same test
  `sb repo add` uses to refuse a second (`commands/repo.py`), so the GUI no longer
  offers an action the CLI rejects.  Raw input (`value=None`) is never disabled.
  If the *current* choice just became unselectable it falls back to an enabled
  entry, otherwise *Add folder…* would add a kind we already have.
  Qt detail: `QComboBox` entries are disabled via the model's
  `QStandardItemModel.item(i).setEnabled(False)` — hence the `_kind_enabled(i)`
  helper reading `item.isEnabled()` back.
- **Remove selected** starts disabled, follows `selectionChanged`, and is
  re-evaluated in `_busy()` via a `_busy_state` flag (the old code blanket-enabled
  it during a job) — so it is enabled only with a selection *and* no running job.
- **Managed repos are never removable**: the button is additionally gated on the
  new `Starbash.is_repo_removable(url)`, which answers "is there a `[[repo-ref]]`
  for this URL in the user config?" — the exact condition `remove_repo_ref()`
  needs, sharing a `_find_user_repo_ref()` helper with it so the two cannot
  drift.  The bundled `starbash-recipes` checkout is `kind = "std-recipe"`, which
  `regular_repos` does *not* filter out, so it really does appear in the default
  view (observed as row 0 in tests) — previously the button was enabled and the
  click produced an error toast (plus, before this change, deleted that repo's
  indexed DB rows and then refused).  A `toolTip` explains the disabled state.
  Also gated: preferences and `pkg://defaults`, which only appear with *Show all*.
- **`remove_repo_ref` validates before touching the DB** (it now resolves the
  ref first, then calls `db.remove_repo`), so refusing to remove a repo no longer
  silently drops its indexed rows/sessions.  Unreachable from the GUI (the
  page's `_on_remove` re-checks and emits a status instead) but it also fixes
  `sb repo remove <managed-url>`, which used to delete rows and then raise.
- **Tests**: `tests/unit/test_repositories_page.py` (9 tests, `gui`-marked)
  covering the default-vs-show-all listing, the master/processed kind limits
  (including the fallback), the remove-button rules for both removable and
  managed repos, and that a refused removal leaves the user config alone; the
  two new core tests live in `tests/unit/test_app.py::TestRemoveRepoRef`.  All
  three new behaviours were mutation-checked (reverting the page logic fails them
  cleanly).  Note the "refused removal" test stubs `show_error`, because a
  regression there would otherwise raise a **modal dialog and hang a headless
  run** — the first mutation run did exactly that.
- **Test hygiene**: `test_unavailable_when_configured_path_is_gone` used to
  hardcode `/usr/bin/starnet2` as its "gone" path, which failed on any host where
  StarNet is actually installed (this dev container installs it via
  `just install-starnet`).  It now uses a `tmp_path`-derived path that is
  guaranteed absent, so it no longer depends on the host's package state — the
  full suite is **981 passed** and `just lint` is clean (0 errors/warnings).

## Current work focus — missing-tool warnings (severity + ignore)

Implemented [`doc/plans/tool-warnings.md`](../../doc/plans/tool-warnings.md): one
core model for "a tool Starbash needs is missing", rendered by both front ends.

- **Core** (`tool/base.py`): `ToolSeverity` (`IntEnum`, so the ordering *is* the
  rule: `OPTIONAL < RECOMMENDED < REQUIRED`, and `severity < REQUIRED` means "may be
  dismissed") plus a frozen `ToolStatus` (`name`, `key`, `severity`, `available`,
  `install_url`, `ignored`, `detail`) with derived `needs_attention`,
  `can_be_ignored` and `summary` (first line of `detail`).  `plain_message()` turns
  Rich `[link=URL]x[/link]` into `x (URL)` so Qt labels/tooltips/log files never
  show markup.
- **Severities**: Siril `REQUIRED`; Starnet `RECOMMENDED`; GraXpert / rc-astro /
  Python `OPTIONAL` — the base default (`Tool.severity = ToolSeverity.OPTIONAL`), so
  a newly added tool is quiet until someone proves otherwise.
- **Registry** (`tool/__init__.py`): `tool_statuses()`, `tool_status(key)`,
  `missing_tool_statuses(*, include_ignored=False)` (missing ones, most important
  first), and `set_tool_ignored(key)` which only touches the in-memory preferences —
  persisting is the caller's job, keeping the tool module free of repo knowledge.
  `init_tools()` calls `Tool.preflight()`, which logs at a severity-matched level
  (error / warning / debug), so the CLI needed **no** front-end-specific code.
- **GUI**: `ui/qt/widgets/tool_warning.py` (`ToolWarningBar` + `ToolWarningPanel`)
  sits above the nav rail and page stack, so a warning is visible from any page and
  the panel hides itself when nothing needs attention.  One bar per missing tool:
  severity badge, `<Name> was not found`, the one-line `summary`, *How to install*
  (only when the tool has an `install_url`) and *Ignore* (only when
  `can_be_ignored`); the long explanation stays as the tooltip.  Severity colours
  come from a `severity` **dynamic property** set on *both* the frame and the badge,
  because a Qt selector cannot read the parent's property.
- **Ignore preference**: `Tool.is_ignored` reads the tool's own `[tool]` section of
  the user config, i.e. `tool.<key>.ignored` — the same key
  `MainWindow._on_ignore_tool` writes via `user_repo.set` + `write_config()`, which
  is why ignoring in the GUI also silences the CLI startup warning.  A failed write
  keeps the bar and reports it to the status bar instead of pretending it stuck.
  `src/starbash/templates/userconfig.toml` documents the key.
- **Detection must be honest**: `StarnetTool.is_available` validates the configured
  `starnet_exe` via `_starnet_exe_usable()` (bare name → `shutil.which`, explicit path
  → must still exist).  Before, *any* non-empty value counted as configured, and
  because Starbash itself writes that value when it finds `starnet2` on the PATH,
  deleting the binary left a dangling setting that reported StarNet as available —
  so neither front end warned.  A stale path now reports missing, and
  `missing_message()` names the dead path rather than telling the user to configure
  something Siril already has configured.  Starbash still never rewrites a non-blank
  `starnet_exe` (only a blank one is auto-filled).
- **Tests**: `tests/unit/test_tool_warning.py` (new), `TestToolSeverity` in
  `tests/unit/test_tool.py`, and a GUI end-to-end ignore test in
  `tests/unit/test_gui.py` that reads the written config back with `tomllib`.
  Those three files = 187 tests; full suite **970 passed**; `just lint` clean.

## Current work focus — one live CLI widget (event-driven)

Implementing [`doc/plans/cli-live-display.md`](../../doc/plans/cli-live-display.md):
the CLI now has **exactly one** live display, driven only by `starbash.events`.

- **Root cause of the "torn CLI output"** — Rich 15 *stacks* live displays per
  console (`Console.set_live` returns `len(stack) == 1`); a nested `Live.refresh()`
  calls `console._live_stack[0].refresh()`.  So the per-tool `ToolLiveDisplay`
  (`Tool.run` wrapped `Tool._run` in its own 8 Hz `Live`) force-repainted the
  `ProcessingView` tree 8×/s and then printed its block *over* the live region.
  rc-astro did the same thing with its own `Progress(...)` context manager.
- **Removed** — `ToolLiveDisplay`, `Tool._active_display`,
  `Tool.manages_own_progress`, the `Live`/`nullcontext` block in `Tool.run` and
  the rc-astro `Progress` bar.  Tools only publish events now (unchanged
  payloads: `tool.started/finished/output/progress`).
- **`ProcessingView`** (`commands/process.py`) is the single owner of the console
  `Live` and *is* the live renderable (`Live(self)`), so Rich's own 4 Hz refresh
  thread paints current state: no per-event `update()` storm (Siril emits
  thousands of lines) and nothing can outpace the terminal.  `__rich__` =
  `_render()`.
- **`_render()` returns a `rich.layout.Layout`, not a `Group`** (fix 2, see
  below).  A pinned header (title + spinner/caption/tool/percentage + progress
  bars) is sized to its content; the body below it is **two panes** (fix 3): the
  tool log on the left, the run tree on the right.
- **Status line** — `Spinner("arc", text=Text)` + a literal `Text` caption built
  from `process.target` / `run.started` / `task.started` / `task.finished` /
  `tool.started` / `tool.progress` / `tool.finished`, e.g.
  `stack: Stack lights · Siril 45%`.  `finish()` leaves `✓ <title>: done` on
  screen — or `✗ Failed: <task>` if anything failed (the final frame must not
  claim success).
- **`tool_label(cmd)`** (`commands/process.py`) shortens a command line
  (`flatpak run --command=siril-cli org.siril.Siril …` → `Siril`).
- **Hardening** — `rich.run_tree_to_rich` renders log lines as literal `Text`
  (a `[` in tool output used to raise `MarkupError` *inside the refresh thread*,
  which froze the display); task `reason` is `rich.markup.escape`d.
- **Verified** — PTY repro (`/tmp/sb_live_repro2.py` + a mini terminal emulator)
  shows one clean pane: tree, spinner/status, tool tail, progress bars, no
  orphans.  **Gotcha:** read `script`/pty recordings with `newline=""` — Python's
  universal newlines rewrite `\r` as `\n` and make a *correct* live display look
  like it drifts; this sandbox's pty layer also mangles termios.
- Tests: `tests/unit/test_run_tree_rich.py` (`TestToolLabel`,
  `TestLiveStatusLine`, bracketed-log-line case).  Docs updated: `AGENTS.md`,
  `events.py`, `.github/copilot-instructions.md`, `doc/design.md` (superseded
  notes).
- **Fix 2 — three red `...` everywhere and no spinner.**  Rich crops a live
  renderable that is too tall by keeping the *top* and appending its red
  `live.ellipsis` marker, so the old single `Group(header, *trees, status,
  progress)` did exactly the wrong thing: a real auto run has hundreds of
  `Master ...` runs (**212 lines median / 327 max** vs a 24-50 row terminal,
  **93-97% of frames overflowed**), so the status/tail/bars — being *last* —
  were cropped away and `...` was left.  The dots were not a progress indicator.
  **Fix:** split the screen with `rich.layout.Layout` — a top region sized to the
  status, run trees below — and make the tree region a small `_RunTail`
  renderable that takes the **newest runs** until the region is full and prints
  `… N earlier runs` (Rich's crop keeps the top, which is the wrong end for a
  live log).  Unfitted runs are never rendered, so cost tracks the screen, not
  the run count.  (Its always-show-the-bottom anchoring is superseded by fix 3's
  `_RunWindow`, which still measures newest-first but then scrolls *to the task
  that is building*.)
- **Verified after fix 2** (real PTY 100x30, 75 s of `sb process auto`): the
  live shape is *constant* (~29-30 rows) across all 266 frames instead of growing
  212→327; Rich's `...` count fell **245 → 13**, and all 13 are real text
  (`Starting...`, `Processing tasks...`, `Linking input files...`, a Siril log
  line).  Spinner + percentage + log tail + both progress bars are present in
  every sampled frame.  Regression tests: `TestLiveLayout` (renders at a given
  size and asserts the row count never exceeds it, no `...`, status on row 1
  with 200 runs).
- **`just lint` is the real gate** — `ruff check` + `ruff format` + `basedpyright`
  (Pylance's engine).  It caught what a ruff-only pass missed: Rich's
  `ConsoleOptions.update_height(None)` is typed `int` (`reset_height()` is the
  correct unbounded-height API), and `_RunTail` must take
  `Sequence[RenderableType]` because `list[Tree]` is invariant.  It also surfaced
  a pre-existing error in `tests/unit/test_processing.py` (a test assigning
  `remove_processing_dir` on a fake; the method exists nowhere in `src` any more),
  fixed by declaring it on `FakePt` as a raising tripwire.  **Rule added** to
  `.clinerules/collaboration.md`, with a pointer in `AGENTS.md` → *Conventions*:
  after editing code, run `just lint` and confirm it is clean (it rewrites files,
  so re-run the tests afterwards).
- **Fix 3 — the tool log came back, and the tree scrolls to the running task.**
  Fix 2 over-corrected: the only tool output was a **3-line tail**, and the tree
  pane always showed the **newest rows**.  A stack runs for minutes, so the line
  a user needs is rarely among the last three; and while a stage builds, the run
  being worked on is the newest one, so bottom-anchoring showed its *last* rows
  (the stages still to come) and could push the `⏳` row off the pane.  Now the
  body is two panes:
  - **Log (left)** — `_LogTail` over `deque(maxlen=LOG_LINES)` (500), fed by every
    non-structured `tool.output`.  It is the *run's* log, so it is **not** cleared
    per tool; `tool.started` appends a dim `──── <tool> ────` rule instead.
    `rich.log_line_to_text()` builds a literal `Text` (never markup — a `[` in
    output must not raise `MarkupError` in the refresh thread), stderr red, plain
    stdout untouched, and any `tool.base.BAD_WORDS` hit also red (Siril does not
    mark its own errors; compare case-insensitively — the list holds `"No image"`).
    Tail-anchored, `… N earlier lines`.
  - **Tree (right)** — `_RunWindow` (replaced `_RunTail`) measures runs from the
    newest backwards (still screen-proportional cost), then windows the text so
    the `RunStatus.RUNNING.glyph` (`⏳`) row of the run that is building is visible,
    keeping `ANCHOR_CONTEXT = 2` rows of context above it; `_building_index()`
    finds that run in the plain snapshots (no rendering).  If the run fits it is
    shown from its root so the **target name stays on screen**; with nothing
    building it falls back to the newest run.  Notes: `… N earlier runs` (above)
    and `… N more runs` (below).  *(Superseded by fix 4: with nothing running the
    pane now anchors on the newest run's **last finished** row, and the
    degenerate case (one run taller than its pane) shows that anchored region
    rather than the root — the header above still names the target.)*
  - **Sizing** — `< MIN_SIDE_BY_SIDE_WIDTH` (100 cols) **stacks** the panes rather
    than dropping one; `< MIN_SPLIT_HEIGHT` (6 rows) renders the header alone.
  - Tests (`tests/unit/test_run_tree_rich.py`): scrollback keeps 500 / drops the
    oldest, stderr + bad-word red, a new tool keeps history and adds a separator,
    wide layout is genuinely side by side (log separator and tree row share a
    row), narrow still shows both, tall run shows `⏳ Stack lights` +
    `… 3 earlier runs`.  Also verified under a real PTY `Live` (120x30): no
    traceback/Rich error, final frame `✓ Auto-processing: done`.
- **PTY-debugging kit** (kept in `/tmp`, per-session): `/tmp/pty_win.py` runs a
  command under a pty with a real `TIOCSWINSZ` size (a 0x0 pty makes Rich fall
  back to 80x24 and hides overflow), `/tmp/vt.py` is a mini VT screen emulator,
  `/tmp/check_cap.py` counts `...`/frames and prints the screen at several replay
  points.  Measure the live shape per frame by counting consecutive
  `\x1b[1A\x1b[2K` runs (Rich emits one per rendered line).
- **Fix 4 — the tree never saw a *running* task, so the pane looked frozen.**
  `EVENT_STAGE_RESULT` snapshots are published when a task has *just finished*
  (`Processing.add_result` → `pt.record_result()` then `run_tree().to_plain()`),
  and `MyReporter.execute_task()` published `task.started` **without** a snapshot
  — so the in-memory `RUNNING` placeholder from `pt.task_started()` never left the
  process.  Consequences: `run_tree_to_rich` drew no `⏳` at all,
  `_building_index()` always returned `None` (fix 3's anchoring was dead code), and
  the no-anchor fallback showed the newest run from its **top** — i.e. the frozen
  pane the user reported ("fills the screen once and never changes again").
  **Fix:** `task.started` now carries `"run"`, the fresh `run_tree().to_plain()`
  taken right after `pt.task_started(task)` — the only snapshot that can contain a
  running node.  On the view side `_building_index()` scans **newest-first** (a run
  whose last task was never recorded can hold a stale running node), the window
  follows that run (else the newest), and `_RunWindow._anchor_row()` anchors on the
  **last finished** row (`✓`/`Ø`/`✗`; never `⊘` — excluded stages are not progress
  and usually sit below the work) when nothing is running, so the gap between two
  tasks no longer snaps the pane back to the run's top.  Tests:
  `test_emit_hooks.py::test_my_reporter_publishes_the_started_task_as_running` and
  `test_run_tree_rich.py::TestLiveLayout::test_the_reporter_starting_a_task_lands_the_running_task_in_the_tree`
  (both verified to **fail** with the `run` key removed),
  `…::test_tree_pane_stays_where_progress_was_between_tasks`,
  `…::test_the_newest_running_run_wins_over_a_stale_one`; the degenerate-region
  test now asserts the anchored row instead of the root.  Live PTY (120x30, driven
  by the real reporter + the snapshot `add_result` publishes): `⏳` rows **0 → 28**,
  no traceback, final screen all `✓`.  Harness kept for re-runs:
  `/tmp/sb_e2e_child.py` (feeds the real producer path) + `/tmp/sb_e2e_pty.py`
  (runs it under a PTY and counts `⏳`/`✓`/tracebacks).

- **Fix 6 — a built-in tool's own lines never reached the bus (the last tear).**
  `tool_run_streaming` streams an *external* tool, but a tool implemented in Python
  inside Starbash logs through `logging` instead: GraXpert's built-in `api_run` uses the
  module-level helpers (so its records land on the **root logger**), which meant the GUI
  saw nothing and the root `RichHandler` drew the lines *beside* the live display.  Fix:
  **`tool_run_in_process(cmd, *, source, cwd, log_out)`** in `tool/base.py` — publishes
  `tool.started/finished`, installs a `_ToolLogForwarder` (root-logger handler) that
  republishes each record as `tool.output` (plus `tool.progress` for a percentage, and
  `stderr` for `WARNING`+), and silences the *existing* root handlers with an inverted
  `_ToolSourceFilter`.  `source` is the tool package's directory (GraXpert matching on
  `record.pathname` — a logger name is useless, the record is on root); **`source=None`
  means "every record in this window"**, which is what a `tool.name = "python"` stage
  needs because its output comes from *Starbash's own* modules (the sandbox's `print`
  goes through `MyPrinter` → `logger.info` in `starbash.tool.context`, and Siril commands
  log from `sim_siril`).  Hooking `print`/`MyPrinter` was therefore rejected: it would see
  only prints (missing the injected `logger` and `sim_siril`), fire on the TOML-expression
  path (`expand_context_unsafe` uses the same `make_safe_globals`), and duplicate what the
  record hook already covers.  Nested runs de-duplicate via `_active_forwarders` +
  `_owned_by_an_inner_run()`.  `python.py::_run` now wraps the sandbox (honouring the
  `log_out` its FIXME said it ignored) and `graxpert.py` wraps `api_run`.  Nine tests in
  `test_emit_hooks.py`, each half falsified by reverting it: a python stage goes from
  `tool.output lines=0, drawn-on-console=4` to `lines=4, drawn=0`, and live under a PTY
  the stage publishes `tool.started` + 4 × `tool.output` + `tool.finished` with
  root-handler frames `3 → 0` (GraXpert likewise: prompt pane lines, root draws `0`).

## Current work focus — `ProcessedTarget` model + live run tree

Implementing [`doc/plans/processed-target-model.md`](../../doc/plans/processed-target-model.md):
make `ProcessedTarget` the single model for a processed target's ``.starbash``
files, expose live doit run state, and drive a live tree in both the CLI and GUI.

Landed (all phases):

- **`src/starbash/run_state.py`** (new) — dependency-free dataclasses
  (`RunStatus`, `FileRef`, `TaskNode`, `StageNode`, `RunTree`) + `RunState`
  accumulator: per-task results, stage status aggregation, **dependencies from
  doit data only** (`file_dep` ∩ other stages' `targets`), a bounded per-stage
  log tail, and `to_document()` / `document_to_tree()` (``run-log.toml``).
- **`src/starbash/processed_target.py`** — read-only model view
  `ProcessedTarget.open(dir)` / `discover(root)` (never writes; `close()` is a
  no-op), accessors `config_url`/`output_dir`/`about`/`sessions`,
  `stage_entries()`/`stage_counts()`, `stage_options()`/`save_stage_options()`
  (moved here from `ui/qt/services.py`, with `StageOption`/`ParameterOption`/
  `coerce_override`/`stage_declarations`), and the run API
  `task_started()`/`record_log()`/`record_result()`/`run_tree()`/`save_run_log()`/
  `latest_run()` (persists ``.starbash/run-log.toml``).
- **Events** — `events.py` gains `EVENT_RUN_STARTED`/`EVENT_RUN_FINISHED`;
  `doit.py:MyReporter` enriches task events with `target`/`stage`/`is_master` and
  calls `pt.task_started`; `processing.py:add_result` folds results into the run
  state (`pt.record_result`), publishes a plain-data `run` snapshot, subscribes to
  `tool.output`/`log.message` to feed the per-stage log tail, and `_finish_runs()`
  persists + announces each target's run.
- **CLI** — `commands/process.py` replaces the end-of-run table with a live
  `ProcessingView` (one shared `rich.live.Live` hosting the `Progress` bar, the
  tree and the live status line — see the section above); `rich.run_tree_to_rich()`
  renders `target → stage → task` with status glyphs, clickable output/recipe/
  config links and the log tail. `Processing` now accepts an external `Progress`
  so there is only one render loop.
- **GUI** — `ui/qt/pages/processing.py` builds the same nested tree from the
  plain `run` snapshots (`_render_run`), coloured by status.  There is **no
  separate log pane**: the tree is `target → stage → task`, and each task carries
  two collapsible children — a `Log` node (its own bounded `TaskNode.logs` tail)
  and an `Out` node (its files).  Live tool lines attach to the *running task's*
  `Log` via `_on_task_started`/`_append_log_line`; the `Log` is auto-opened while
  the task runs and auto-closed when it finishes, except on failure (kept open so
  the error is visible).  `RunState` attributes each line to the current
  `_current_task` (and still keeps the stage's flat tail for the CLI).  Master
  (calibration) runs get a descriptive label
  (`ProcessedTarget.run_label`, e.g. `Master flat_Ha · 2024-01-01 · canon`) and
  their root is **collapsed by default** (`RunTree.is_master`).  Stage rows come
  from the doit task list, **not** the target's `[[stages]]` config:
  `Processing._job_to_tasks` calls `pt.set_run_stages(tasks_to_stages(tasks))`,
  so only stages that actually produced a doit task appear.
- **Consumers migrated** — `ui/qt/services.py` (`load_targets`,
  `load_stage_options`, `save_stage_options`) and `publish/github.py` (`_targets`)
  now go through the model.  `ProcessedTarget.open()` is **lazy**: `about`/
  `sessions` are properties and `parameter_store` is a cached property, so
  `discover()` (the GUI Targets page) only parses each target's small `main.toml`
  — parsing every `sessions.toml` there hung the GUI thread.
- Tests: `tests/unit/test_run_state.py`, `tests/unit/test_processed_target_model.py`,
  `tests/unit/test_run_tree_rich.py`; `test_emit_hooks.py`/`test_gui.py` updated.
- **Non-interactive output fallback** — a `rich.live.Live` renders *nothing* to a
  pipe/file/dumb terminal, so the live tree silently produced no CLI output for
  tools.  That broke
  `tests/integration/test_workflow.py::TestProcessMastersWorkflow::test_process_masters_executes`,
  which parses stdout for ≥10 rows containing `Success`.  `rich.supports_live_display(console)`
  gates the `Live`, and a sink that fails it gets no live frame.  Originally that meant
  `ProcessingView` skipped `Live` and printed only `rich.runs_to_table(...)` on `finish()`
  (a flat one-row-per-task table with plain status words
  (`Success`/`Failed`/`Up-to-date`/`Excluded`/…) plus a row for any task-less stage) — so a
  redirected run lost every line it produced *while* running.  **Superseded by Fix 8**
  (see the top of this file): the fallback is now
  `ui/cli_events.py::SimpleLoggingEventHandler`, chosen by
  `CliEventHandler.for_console()`, which prints those lines as they happen and then the
  same table.  Tests in `tests/unit/test_cli_events.py` (plus
  `test_run_tree_rich.py::TestSupportsLiveDisplay`/`TestRunsToTable`).

## Current work focus — Phase GUI (branch `feat-gui`)

Implementing [`doc/plans/gui.md`](../../doc/plans/gui.md): a **PySide6 desktop GUI**
launched by `sb gui`, and the removal of the Textual prototype.
Status (all phases 0–7 landed except GitHub upload from the GUI):

- **Phase 0 (core seams)** — added `src/starbash/events.py` (dependency-free
  pub/sub bus) with emit hooks in `tool/base.py` (`tool_run_streaming`:
  started/finished/output/progress%), `doit.py` (`MyReporter`: task
  started/finished), `processing.py` (`add_result` → stage.result; target loop →
  process.target) and `app.py` (`reindex_repo`: throttled progress + finished).
  Added `src/starbash/interaction.py` (`UserInteraction` protocol, Rich default,
  `AutoAccept`, `get/set_interaction`) and routed the guided prompts in
  `commands/user.py` through it. Tests: `tests/unit/test_events.py`,
  `tests/unit/test_emit_hooks.py`.
- **rc-astro JSON progress → events** — `tool/base.py` gained
  `publish_tool_progress(cmd, *, percent, message, line)` (the single shaper of
  `EVENT_TOOL_PROGRESS` payloads; clamps percent; `_publish_tool_line` reuses it).
  `tool/rcastro.py`'s `on_line` now publishes parsed `progress`/`status` info
  through it (status is message-only, so the GUI leaves the bar untouched and
  shows the phase on the running task's details column). Previously the CLI's
  Rich bar worked but the GUI never saw rc-astro progress. Tests:
  `test_emit_hooks.py::test_rc_astro_json_progress_is_published_as_tool_progress`,
  `test_gui.py::test_processing_page_tool_phase_does_not_reset_progress`.
- **Structured tool streams stay out of the log** — rc-astro's `--json` frames were
  being echoed verbatim into the run-tree log tails (and so into the GUI `Log`
  nodes, which are rebuilt from the core's run snapshots). Fix: `tool_run_streaming`
  gained `stdout_mime`; when a tool declares one (rc-astro passes `"json"`) its
  `EVENT_TOOL_OUTPUT` stream is named `stdout.<mime>` (e.g. `stdout.json`), and both
  log renderers — `Processing._on_log_event` (feeds the CLI *and* GUI trees plus the
  persisted `run-log.toml`) and `ProcessingPage._on_event` (live GUI append) — skip
  it via the new `events.is_structured_stream(stream)` helper
  (`STRUCTURED_STREAM_MIMES = {"json"}`; unknown mimes stay human log text). The raw
  lines still land in `log_out`, and the parsed progress still arrives as
  `EVENT_TOOL_PROGRESS`. Tests:
  `test_emit_hooks.py::test_tool_run_streaming_tags_structured_stdout_with_its_mime`,
  `::test_tool_run_streaming_leaves_plain_stdout_untagged`,
  `::test_rc_astro_declares_its_stdout_is_json`,
  `test_processing.py::TestRunLogAttribution::test_skips_structured_stream_frames`,
  `test_gui.py::test_processing_page_skips_structured_tool_stream_lines`,
  `test_events.py::test_is_structured_stream_recognises_known_mimes`.
- **Phase 1 (skeleton + Textual removal)** — `pyside6` is a **normal dependency**
  (no `gui` extra: the GUI is first-class, "optional" only meant users may keep using
  the CLI), `pytest-qt` dev dep, `gui` pytest marker (runs by default, deselect with
  `-m "not gui"`), `commands/gui.py`, `sb gui` registered. Deleted
  `src/starbash/ui/main.py` and the `textual` / `textual-dev` deps; removed the
  justfile `textual-*`/`ui`/`download-textual` recipes and added a `gui` recipe;
  marked `doc/textual.md` superseded.
- **Phases 2–6** — `ui/qt/**`: main window (nav rail + stacked pages), theme QSS,
  event bridge, workers (`QThreadPool` + `CancelToken`), jobs, services, dict table
  models, widgets (stat card, log view, FITS/raster image viewer, selection panel)
  and pages (dashboard, sessions+browse+export, masters, targets options tree,
  live processing, repositories w/ progress, publish, settings, setup wizard).
- **Phase 7 (polish/docs)** — `tests/unit/test_gui.py` (37 tests, `gui` marker,
  offscreen), `tests/unit/test_targets_page.py` (20 tests) and
  `tests/unit/test_gui_command.py` (graceful no-PySide6 path, runs in the default
  suite).

Targets page specifics (recent tweak round):

- The stage list is a **`QTreeWidget`**: top-level rows are stages (ticked = active),
  children are the parameters the recipe declares (`[[stages.parameters]]`), showing
  the recipe default, the description (tooltip) and any override. Overridden values
  are bright yellow, defaults dim; a stage's summary column lists its **overridden
  values** (e.g. `crop_width=85%, crop_height=4150`), not option counts.
- Selecting a parameter opens an editor with two tabs, **Use default** vs **Edit
  override** (no checkbox): the former clears the override, the latter adopts the
  default as the starting value. The editor is height-floored
  (`_EDITOR_MIN_HEIGHT`, grown when a description wraps) so the tab pane is never
  clipped by the tree above, and the output-directory label uses the padded
  `PathLabel` style. The stages column keeps a `_COLUMN_GAP` (12px) left margin so
  it is not flush against the target list's vertical scrollbar, and the option
  editor pane is hidden (not just disabled) until a row is selected.
- The targets/stages `QSplitter` defaults to **`_TARGET_LIST_SHARE` = 0.66**, i.e.
  the target list gets ~2/3 of the width (long output paths were truncated
  otherwise). Note the subtlety: `setStretchFactor` only divides *extra* space, so
  the proportion is set with an explicit `splitter.setSizes([660, 340])` (stretch
  factors 2:1 then keep that ratio on resize). `test_targets_page.py`
  ::`test_target_list_defaults_to_two_thirds_of_the_width` locks this in — without
  the `setSizes` call the measured share was 0.57.
  **Superseded (2026-09-13, Targets redesign):** the list is now a narrow picker —
  `_TARGET_LIST_SHARE = 0.22` with the Output link moved to the right pane's path
  label, and `test_target_list_is_a_narrow_picker` replaced the 2/3 test. The
  `setSizes`-plus-stretch-factor subtlety above still applies.
- **Image previews are asynchronous.** `widgets/image_viewer.py` decodes on a worker
  thread via `workers.run_async` and shows `widgets/busy_indicator.py`
  (`BusyIndicator` — a self-centring rotating arc + caption) over the image pane
  meanwhile; `show_file()` no longer raises, it reports a broken frame in the view.
  A `_request` counter drops stale loads. `Sessions` and `Masters` are the two
  pages that show JPEG/FITS previews.
- **`run_async` retains its `Worker`** (`workers._live_workers`) until it finishes.
  Without that, a dropped reference let C++ destroy the `QRunnable` and its signals
  before the queued callback was delivered — only **7 of 60** callbacks arrived.
  The unit test for this fails loudly if the retention is removed.
- **Checkbox indicators are drawn explicitly in `theme.STYLESHEET`** (visible
  outline off, accent + `assets/check.png` tick on). Qt's native indicator was a dark
  box on the dark panel — invisible. `theme.checkmark_path()` resolves the glyph with
  `importlib.resources`; if it cannot be found the tick is simply omitted (solid
  accent box), so a packaging slip degrades rather than breaks. The same rules cover
  the Targets/Processing tree indicators.
- **An id-styled button needs its own `:disabled` rule** (`theme.py`). Qt applies CSS2
  specificity, so `QPushButton#Primary` (id) outranked the generic
  `QPushButton:disabled` and the disabled "Run auto pipeline" button kept its full
  accent fill — pixel-identical to the enabled state (user-visible bug). `#Primary`
  and `#Danger` now declare `...:disabled` **after** their `:hover` rules (equal
  specificity, so later wins). Regression:
  `test_gui.py::test_a_styled_button_looks_disabled_when_it_is_disabled`, which grabs
  the rendered face colour in both states — it fails against the old stylesheet.
- **Tree rows carry their own vertical padding *and* a height floor**
  (`QTreeView::item { padding: 4px 0; min-height: 16px; }`). The indicator is 16px
  but an unpadded tree row was only ~16px tall, so the stage checkboxes in the
  Targets list touched each other. A row's *natural* height follows the font
  metrics, which are platform-dependent — on Windows (shorter Segoe UI rows) the
  padded row rendered at 22px, only 6px taller than the box, so `min-height` (set
  to the same 16px constant as the indicator, `theme.INDICATOR_SIZE`) floors the
  row's *content* box; padding is added on top, giving 24px on every platform.
  A test measures the *rendered* row height against the indicator size read out
  of `theme.STYLESHEET` and also asserts the theme declares the `min-height` floor
  (`test_stage_rows_are_tall_enough_to_separate_their_checkboxes`) — it fails if
  the rule is removed, and applies the theme itself (`theme.apply_theme(qapp)`),
  since `test_targets_page.py` otherwise runs unstyled. Horizontal padding stays 0
  so the indentation and checkbox inset are unchanged.
- **`QUrl.toLocalFile()` returns `/`-separated paths on Windows** while
  `str(Path)` uses `\`, so `test_file_links.py`'s `_FakeDesktop` (and its `fail`
  set) normalises both sides with `os.path.normpath`. Without that the Windows run
  recorded `C:/...` against expected `C:\...`, so the fake never failed the paths
  the tests asked it to and three tests failed (`assert True is False`).
- **Qt needs OS libraries the wheel does not ship.** CI failed with
  `INTERNALERROR> ImportError: libEGL.so.1: cannot open shared object file` because
  `pytest-qt` imports `QtGui` while pytest is still configuring, so a missing system
  library kills the session before collection — even for non-GUI tests.
  Fixed in `.github/workflows/ci.yml` (and `integration.yml`) by installing
  `libegl1 libgl1 libxcb-cursor0 libxkbcommon-x11-0 libdbus-1-3 libfontconfig1`;
  `tests/conftest.py` now detects it and prints the fix, and `doc/development.md`
  has the per-distro commands plus the no-Qt workaround
  (`STARBASH_SKIP_QT_LOAD_CHECK=1 pytest -p no:pytest-qt -m "not gui"`).
- **Platform-sensitive tests**: `test_desktop_entry.py` is skipped off Linux (the
  XDG `.desktop` installer no-ops there by design) and the Qt-load guard test only
  asserts the Linux `apt-get` advice on Linux (macOS/Windows get "reinstall" advice,
  since Qt ships in the wheel there). The CI matrix runs ubuntu + macos + windows.
- `services.load_stage_options()` merges recipe declarations with the target's
  `.starbash/main.toml` overrides; `save_stage_options()` rewrites only
  `[[stages]]` (round-trip idempotent, preserves other sections such as citation).
- **Save options / Undo changes** are visible only while the page is dirty. Leaving
  the page (or picking another target) with unsaved edits prompts Save/Discard/Cancel
  via `Page.can_leave()`, which `MainWindow` consults before switching pages and on
  close.
- The table row for the currently selected target (`sb select target …`) is
  pre-selected on load.
- The Targets list's **Target** column is 160px (target names are ~20 chars max).

Still open: uploading to GitHub Pages from the GUI (still needs the CLI's
interactive device flow; the GUI page builds the site locally and points at
`sb publish github --login`).

Decision made: **`pyside6` is a normal dependency, not an extra.** The GUI is a
first-class way to drive Starbash; "optional" only meant users may keep working from
the CLI. (An earlier `gui` extra was reverted.)

Decision made: **keep `pyqt6`**. `pyqt6` is only used by out-of-process
`siril-scripts/` experiments, not by Starbash itself, so the two bindings cannot
conflict in-process — dropping it would have broken that experiment for no benefit.

## Previous focus (report R3)

The codebase is on `main` at commit `21dac19` ("fix lint"), one commit past the `v0.3.1` release tag (`90529fe`). Recent commits center on:

- **Reporting (R3-style) work**: generalizing per-frame registration reporting across all OSC stacking variants. Landed commits include "fix duo stacking", "oops i was using the wrong duo channels", "crop fixes", "improve crop", "generalize reporting to all osc runs".
- A local branch `feat-report2` exists with additional unpublished WIP ("report2 plan", "wip") that has not been merged to `main`.

Open tabs / files being touched suggest active work in:
- `src/starbash/siril/import_registration.py` + `tests/unit/test_import_registration.py` — per-frame FWHM/registration metric parsing and DB updates.
- `starbash-recipes/osc/report_registration.toml`, `stack_osc.toml`, `stack_single_duo.toml`, `stack_dual_duo.toml` — TOML stages driving Siril registration reporting.
- `doc/design/report.md` — the end-to-end design covering target report metadata (R1), Jekyll publishing (R2), and per-frame registration TOML stages (R3).

## Recent changes
- **Fixed the two Windows-only unit-test failures (file URLs, site upload order)** —
  `starbash.url.make_file_url()` built its URL by hand as `file://` +
  `quote(str(path))`, which percent-encodes a Windows path's backslashes and drive
  colon into an unusable `file://C%3A%5C...` — very visible in the GUI, since
  `master_url()`/`load_targets()`/`_path_link()` feed it to `QUrl`, which cannot
  resolve that.  It now delegates to `Path.as_uri()` (making a relative path
  absolute first, because `as_uri()` *raises* on relative ones), so a drive path
  reads `file:///C:/dir/file` and POSIX output is unchanged.
  `FileInfo.rich_links` (`doit.py`) hand-built the same broken URL for the run
  tree's clickable outputs and now uses the helper.  Separately,
  `collect_site_files()` sorted the `Path` objects themselves, and `Path`
  comparison is case-*insensitive* on Windows — so the site upload order (and the
  test asserting it) differed per platform; it now sorts by the site-relative
  posix path.  New tests lock this in: two in `tests/unit/test_url.py`, a
  case-order one in `tests/unit/test_github_publish.py`, and
  `TestFileInfoRichLinks` in `tests/unit/test_doit.py`.
- **…and that grew into one canonical `file://` spelling across both repos** —
  see `doc/plans/canonical-file-urls.md` (implemented 2026-09-15).  `toml_repo`
  now *owns* the spelling (`toml_repo/urls.py`: `make_file_url()` ==
  `Path.as_uri()` and `path_from_file_url()`), `starbash.url` re-exports both, and
  every hand-built URL *and* every `url[len("file://"):]` slice is gone from both
  trees (5 sites in `toml_repo/repo.py`, plus `app.py`'s repo-URL producers,
  `doit.py`, `github_publish.py` and the GUI hover/link parsers).  The **legacy
  spelling is refused, not translated** (`ValueError`: `file://C:\dir` is
  indistinguishable from a URL host) — the owner recreates the databases instead
  of migrating them.  `_find_user_repo_ref()` now accepts the recorded dir *or*
  the canonical URL, since the CLI passes user input and the GUI passes `repo.url`.
  Because starbash must consume the *updated* parser, the dependency floor is
  `toml-repo = ">=0.1.7"`: **0.1.7 was released to PyPI on 2026-09-15** (Option B
  in plan §7 — the `develop = true` path dep is gone), so the lock pins 0.1.7 and
  a fresh resolve cannot fall back to 0.1.6, which has no helpers.  `starbash.url`
  is a **re-export** of both helpers (`from toml_repo import make_file_url as
  make_file_url`), pinned by `test_url.py`'s `is`-identity test, so Starbash's
  writer and toml_repo's reader cannot drift.  Gates: `just lint` clean, starbash
  **1202 passed**, toml-repo **39 passed**.
- **The Windows CI run exposed six platform-dependent *assertions* in those URL
  tests (2026-09-15) — the code was right, the tests were not.**  `path_from_file_url()`
  is deliberately platform-independent (it always yields a `/`-separated string to
  `Path()`), but `str(Path(...))` renders with the **platform's** separator, so
  `"/data"`, `"/C:/x"`, `"/a b/c&d"` and `"C:/Users/runner/data"` become `"\\data"`,
  `"\\C:\\x"`, `"\\a b\\c&d"` and `"C:\\Users\\runner\\data"` on Windows.  Those
  assertions now compare **`.as_posix()`** (`tests/unit/test_url.py` ×2,
  `toml-repo/tests/test_urls.py` ×4, including the submodule's own drive-letter,
  localhost, percent-decoding and `/C:`-looks-like-a-drive cases) — and
  `test_path_from_file_url_handles_a_windows_unc_share` was already safe because it
  compared `str()` against `str()`.  The seventh failure was worse than cosmetic:
  `test_hover_preview.py`'s parametrised fixture wrote a file named `q?mark.txt`,
  which **Windows cannot create at all** (`OSError [Errno 22]`), so `?` left that
  parametrisation and its real point — a `?` must be percent-encoded to `%3F` rather
  than starting a query — is now asserted on the URL itself, with no filesystem
  access, by `test_make_file_url_percent_encodes_a_question_mark` (so it guards
  Windows too).  Lesson worth keeping: **assert on `.as_posix()` (or compare like
  with like), never `str(Path)`, when the expected value is POSIX-spelled; and never
  name a fixture file after a character Windows forbids** (`? * : " < > |`).
  Gates: `just lint` clean, and the three touched test modules pass
  (`70 passed, 1 skipped`; the toml-repo tests run in-process against the installed
  0.1.7, which is byte-identical to the submodule's `urls.py`).
- **Integration CI runs the whole three-OS matrix, with StarNet2 installed on each** —
  see [`.github/workflows/integration.yml`](../../.github/workflows/integration.yml):
  the strategy is now `fail-fast: false` with `os: [ubuntu-latest, macos-latest,
  windows-latest]`, so one platform's breakage can no longer cancel the others'
  results.  All three install the *same* CLI release, pinned once in the job-level
  `STARNET2_VERSION: "2.6.2-0241"` env var (bumped from the `2.5.4-0214` that
  `just install-starnet` still gives the dev container) from
  https://download.starnetastro.com/: Linux `.deb` (drops `/usr/bin/starnet2` +
  `/usr/lib/starnet2`; `Depends: libc6, libstdc++6` only, installed exactly as
  `just install-starnet` does), macOS `.pkg` (`/usr/local/bin/starnet2` +
  `/usr/local/lib/starnet2`, the Apple-Silicon CoreML build via `sudo installer -pkg
  … -target /`, behind an `uname -m` guard for a future Intel image) and the Windows
  Inno Setup installer (`/VERYSILENT /NORESTART`; the binary lands in
  `C:\Program Files\StarNet2\bin`, which the step adds to `GITHUB_PATH` because
  Starbash resolves `starnet2` through the PATH).  Each step fails loudly if the
  install produced no usable binary — `command -v starnet2` + `starnet2 --version`
  on Linux/macOS, an exe search + `& starnet2 --version` on Windows.
  **Why the version pin is safe** (so it need not be re-derived): the recipe runs
  StarNet through Siril 1.4.x's deprecated C `starnet` command, and
  `starnet_executablecheck()` (`src/filters/starnet.c`) classifies the CLI purely
  from `starnet2 --version`: `"StarNet++ v2"` → `V2`, `" version:"` → `TORCH`.  Both
  2.5.4 and 2.6.2 alike print that marker (`starnet2  version: 2.5.4` /
  `starnet2  version: 2.6.2`), so we take the `TORCH` branch,
  which passes `-i/-o/-m/-s/-u/-w` — all still present in 2.6.x.  2.6.0 did remove
  `-e/--eight`, but Siril never passes it on that path.
  Verified without a runner: the `.deb` extracted to `/tmp` and its binary run; the
  `.pkg`'s XAR Payload listed with a small Python cpio scan (confirmed
  `/usr/local/bin/starnet2` + the CoreML `.mlpackage`); the Windows step body
  executed under PowerShell 7.6.6 with download/installer stubbed (URL string, exe
  discovery, `GITHUB_PATH` write, installer-failure branch, cleanup); test-step
  shell blocks through `bash -n`; and `actionlint` 1.7.7 clean on
  `.github/workflows/`.
  **Resolved 2026-09-15** (was an open question): flatpak Siril on Linux keeps its
  config *inside* its sandbox
  (`~/.var/app/org.siril.Siril/config/siril/config.1.4.ini`) while
  `StarnetTool._siril_config_dir()` read only `~/.config/siril`, so StarNet could be
  detected on macOS/Windows (native Siril; GLib's config dir matches platformdirs'
  on both — LocalAppData on Windows, `~/Library/Application Support` on macOS) and
  *skipped* on Linux.  Nothing asserts on star removal
  (`tests/integration/test_workflow.py` only wants exit 0 and ≥10 `Success` rows), so
  the run stayed green either way — but the three platforms exercised different
  stages.  `StarnetTool` now scans the flatpak directory as well, preferring whichever
  install Starbash would actually run, so the Linux job detects the `starnet2` it
  installs; see the newest *Current work focus* section at the top of this file.  Two
  things remain unmeasured: no flatpak exists in this dev container, so the fix is
  verified against a stubbed sandbox layout rather than a real flatpak Siril, and the
  three-platform stage difference has not been re-measured on a CI run.
- **Up-to-date skips are no longer reported as failures** — see the section at the
  top of this file: `ResultSummary` (new, `run_state.py`) buckets doit's tri-state
  `success`, so `success=None` counts as *up-to-date* instead of failed, and
  `RunStatus.SKIPPED.label` / `rich._STATUS_WORDS` now read `up-to-date` (the
  persisted `run-log.toml` value is unchanged).
- **Auto re-index preference** (default true) + GUI checkbox — see the section at
  the top of this file: runs now call `Processing.reindex_if_needed()` before
  planning, gated on `reindex.auto`, and both front ends render the existing
  `reindex.progress` / `reindex.finished` events (`preferences.py` is new).
- **Fixed the frozen run-tree pane in `sb process auto`** (fix 4 of
  [`doc/plans/cli-live-display.md`](../../doc/plans/cli-live-display.md)): the pane
  "filled the screen once and never changed again" because no event ever carried a
  *running* node -- `stage.result` snapshots are taken just after a task finished,
  and `MyReporter.execute_task()` published `task.started` with no snapshot, so
  `pt.task_started()`'s `RUNNING` placeholder never escaped the process.  So the
  tree drew no `⏳`, fix 3's anchoring was dead code, and the fallback parked the
  pane on the newest run's finished top.  `task.started` now carries the fresh
  `run_tree().to_plain()`; the view scans runs newest-first and anchors on the
  running task -- or, between tasks, on the run's last finished row -- instead of
  its root.  Verified by two new tests that fail without the payload key, plus a
  live PTY run of the real producer path (`⏳` rows `0 → 28`).
- **Fixed the `sessions.telescop` collation typo** (`src/starbash/database.py`): the
  column was declared `telescop TEXT COLLATENOCASE NOT NULL` — the missing space made
  SQLite treat `COLLATENOCASE` as part of the *type name*, so no `NOCASE` collation was
  applied and telescope matching was case-*sensitive* (unlike its `filter`/`imagetyp`
  neighbours, which are `COLLATE NOCASE`).  Now `telescop TEXT COLLATE NOCASE NOT NULL`.
  This only affects **newly created** databases: `CREATE TABLE IF NOT EXISTS` never
  alters an existing table and the project has no migration framework (`just reinit`
  rebuilds the DB).  Regression test:
  `tests/unit/test_database.py::test_session_telescop_matches_case_insensitively`
  (fails with the typo, passes with `COLLATE NOCASE`).
- **Fixed the latent `sessions.telescop` crash** (`src/starbash/app.py`): the
  `sessions` table declares `telescop TEXT COLLATENOCASE NOT NULL`, but
  `_add_session` only set the key when the FITS header carried `TELESCOP`.  A frame
  without it (legitimate - `_extend_image_header` even falls back to `CREATOR`) made
  `upsert_session` insert NULL and abort the **entire repo scan** with
  `sqlite3.IntegrityError`.  `_add_session` now always supplies a telescope, using
  `""` ("unknown") as the default; `get_session` already treats an empty telescope as
  "match any", so such frames still join the same rig's existing session when one
  exists and only create an empty-telescope session on their own.  This removed the
  `TELESCOP = "Test"` workarounds the earlier test-repair pass had added to the
  `test_app.py` fixtures, and a new regression test
  (`test_reindex_repo_handles_frames_without_telescop`) fails without the fix.  A
  follow-up then repaired the column's misspelled collation (see the entry above).
- **Type checking now covers the tests — and it immediately paid off**
  (`pyproject.toml`, `justfile`): `[tool.basedpyright] include` is now
  `["src", "tests"]` and `_typecheck` runs bare `basedpyright`.  Fixing the ~390
  errors it revealed uncovered a **real bug**: `Starbash.__exit__` returned
  `analytics_exception(exc)`, and under tests that name is a `MagicMock` (truthy),
  so *every* `with Starbash():` silently swallowed its exception.  That made
  `TestProcessing` / `TestAddOutputPath` vacuous — they called methods that no
  longer exist on `Starbash` (`start_session`, `run_stage`, `run_all_stages`,
  `init_context`, `add_output_path`) yet "passed".  `__exit__` now returns `False`
  explicitly in test env (production behaviour unchanged); the two stale classes
  were deleted (the behaviour lives in `Processing`, covered by
  `test_processing.py`) and `test_app.py`'s other stale tests were repaired to the
  current APIs: `_add_session(header)` needs `header["id"]` plus FITS-cased keys,
  session rows are read with lowercase `get_column_name(...)` keys,
  `get_session_images` takes a `SessionRow` (not an id) and no longer raises for an
  unknown id, `reindex_repo` has no `force` argument (force comes from
  `starbash.force_regen`), `db.get_image(repo_url, path)` takes two args, and
  `Repo.add_repo_ref(manager, dir)`.  Most of the remaining errors were tomlkit /
  Qt stub gaps, fixed in the tests with small local helpers (`_config(repo) -> Any`
  for `Repo.config`, `_top`/`_row` for `QTreeWidget` children, `_loaded`-style
  `assert isinstance(...)` narrowing) rather than blanket suppressions.
- **`ruff format` now actually formats the Python sources** (`pyproject.toml`): the
  `[tool.ruff.format]` `exclude` list contained `"*.py"`, which (ruff's globset
  treats `*` as crossing `/`) excluded **every** Python file - so `just lint`'s
  format step silently did nothing. Removed that entry and ran `ruff format src
  tests` once, normalising 53 files (all 154 are now format-clean; `just lint` is a
  no-op on a clean tree).  Note the format step reformatted a long call in
  `score.py` and detached an `# type: ignore[arg-type]` from the line it guarded;
  replaced it with a proper `"None"` default (matching the neighbouring filter
  lookups), which also removes a latent `normalize(None)` crash.  Also fixed 9
  pre-existing `basedpyright` errors in `processed_target.py` (unbound
  `metadata_dir`, undeclared `config_path`, annotated attribute assignments outside
  `__init__`, `Path | None` into `_read_or_template`, and a possibly-`None` task) so
  `basedpyright src/` is clean.
- **Hover previews stay open + Targets links** (`ui/qt/widgets/hover_preview.py`,
  new `ui/qt/widgets/file_links.py`, `ui/qt/pages/targets.py`, `ui/qt/models.py`,
  `ui/qt/services.py`, `processed_target.py`): the preview is now an interactive
  `Qt.Tool` window with its own **close adornment** (✕, plus Escape).  It **stays
  open** when the cursor leaves the link (so the popup's scrollbars are usable) -
  moving away only cancels a *pending* preview; a click/scroll in the view closes
  it, and it never reopens for a link the user just closed until the cursor leaves
  it.  **At most one** preview exists (a module-level `WeakSet` hides others, and
  `_safe_hide` tolerates already-destroyed windows).  Opening a file with no
  handler (`No applications found for mimetype`) now **falls back to the
  containing folder** in the file manager.
  Link handling moved into the shared `file_links.py` (`LINK_ROLE`, `set_link`,
  `open_link`, `LinkDecorator`), backed by `models.LINK_ROLE`/`Column.link_key`.
  `LinkDecorator(open_on=...)` picks the signal that opens a link: `"clicked"`
  (Processing) or `"activated"` (double-click/Enter).  The **Targets page** uses
  it: each `Stage / option` cell links to the recipe that declares it (via the new
  `StageOption.recipe_url`), so hovering previews the recipe and activating the row
  opens it - a plain click still just selects/toggles, so it never fights the stage
  checkbox or the option editor.  The target list's `Output` cell links to the
  folder and the path label is a clickable anchor.  Tests:
  `tests/unit/test_file_links.py` (8) + expanded
  `test_hover_preview.py`/`test_targets_page.py`.

- **Processing page: clickable links + hover previews** (`ui/qt/pages/processing.py`,
  new `ui/qt/widgets/hover_preview.py`): link cells (a stage's recipe, a task's
  output files, the target output) are underlined; clicking one opens it with the
  desktop default app (`QDesktopServices.openUrl`, external process) and resting
  the cursor on a *local* file pops up a frameless, shadowed preview (~25% of the
  owning window, placed beside — never over — the hovered cell). Text, FITS and
  raster are rendered; decoding runs off the GUI thread (`run_async` +
  `BusyIndicator`) and reuses `image_viewer.load_image_file`. HTTP(S) links keep a
  native tooltip instead. The run tree also splits its columns ~50/50 on first show
  (`_RunTree`). *Superseded details (mouse-transparent, auto-dismiss) replaced by
  the entry above.* Tests: `tests/unit/test_hover_preview.py` + `test_gui.py`.

- **Processing page run feedback** (`ui/qt/pages/processing.py`,
  `ui/qt/widgets/busy_indicator.py`): clicking "Run auto pipeline" now disables that
  button and shows a compact inline `Spinner` (21×21 px, `WA_TransparentForMouseEvents`)
  in the button row; `Cancel` becomes enabled and the spinner keeps turning until
  `_finish()` (which also runs on failure). Masters-only processing deliberately has
  **no GUI button** — it stays CLI-only (`sb process masters`, `Processing.run_master_stages()`),
  and `jobs.process_job()` no longer takes a `masters_only` flag; the GUI always runs the
  full pipeline. Unlike `BusyIndicator` (a self-centring overlay panel + caption),
  `Spinner` is laid out in the row and reuses the `BUSY_ACCENT`/`BUSY_TRACK` theme colours.
  It **always keeps its layout slot** — while idle it stays visible and paints nothing
  (`paintEvent` returns early), because hiding it collapsed the slot and slid `Cancel`
  27px left the instant a run began, i.e. the button moved out from under the cursor that
  had just clicked Run. Covered by
  `test_gui.py::test_processing_page_disables_buttons_and_shows_spinner`,
  `test_processing_page_run_button_starts_a_job`,
  `test_processing_page_offers_no_masters_only_button` and
  `test_processing_page_button_row_does_not_shift_when_a_run_starts` (measures real
  geometry; fails if the spinner hides again), plus `test_image_viewer.py`'s
  `test_spinner_only_animates_while_running` (`_accent_pixels` renders onto a solid
  image and counts only accent-coloured pixels — rendering always fills the palette
  background first, and a dark theme's panel colour sits within tolerance of
  `BUSY_TRACK`, so only the accent is a palette-independent signal).
- **Per-task log grouping in the Processing page** (`ui/qt/pages/processing.py`,
  `run_state.py`, `processed_target.py`): tool output is now attributed to the
  running *task* (`RunState.set_current_task`/`TaskNode.add_log`) and rendered
  under a per-task collapsible `Log` node (plus an `Out` node for its files) —
  instead of a flat list under the stage. Live lines are capped at
  `LOG_TAIL_LINES` (8), the running task's `Log` auto-opens and auto-closes on a
  clean finish (kept open on failure). Covered by four new
  `test_gui.py::test_processing_page_*` tests plus `test_run_state.py`/
  `test_processed_target_model.py` log-attribution tests.
- **Master runs are grouped under a collapsed `Masters` node in the Processing
  page** (`ui/qt/pages/processing.py`): every master (calibration) run — the rows
  whose label reads `Master <config> · <date> · <camera>`, i.e. `is_master` on the
  run snapshot / task event — is now nested under one lazily-created, **dim and
  bold** top-level `Masters` group that starts **collapsed**, instead of sitting
  at the top level beside the targets where a dozen of them crowded the tree out.
  `ProcessingPage._ensure_target(target, is_master=…)` files a row via `_file_run`
  (group or top level; master-ness is *sticky* per label), `_on_task_started`
  forwards the event's `is_master` so a master's live row is grouped from its
  first log line, and `_drop_run` removes a culled (preflight) row from whatever
  parent it has — taking the group away with the last master, so no empty
  container is left behind. Crucially the new `_scroll_to` helper replaces every
  `QTreeWidget.scrollToItem` call: Qt's `scrollToItem` **expands collapsed
  ancestors** on the way (verified against PySide6: a collapsed parent came back
  `isExpanded()`), which would have popped the group open behind the user's back
  on the first streamed log line, so a row with a collapsed ancestor is simply
  never scrolled to. Covered by
  `test_gui.py::test_processing_page_groups_masters_under_a_collapsed_node`,
  `test_processing_page_keeps_real_targets_out_of_the_masters_group`,
  `test_processing_page_groups_a_master_task_reported_live` (the regression
  guard for both the grouping and the auto-expand) and the updated
  `test_processing_page_drops_unneeded_master_runs`.


- **Targets page split defaults to a 66/34 layout** (`ui/qt/pages/targets.py`): the
  target list now starts at ~2/3 of the page width via `_TARGET_LIST_SHARE = 0.66`
  plus an explicit `QSplitter.setSizes(...)` (stretch factors 2:1). Regression
  covered by `tests/unit/test_targets_page.py`.
  *Superseded 2026-09-13 by the Targets redesign: `_TARGET_LIST_SHARE` is 0.22 (a
  narrow picker), and 2026-09-14 the picker's single column was made to stretch to
  the scrollbar.*
- **Analytics preference defaults centralized** (`src/starbash/analytics.py`): `DEFAULT_ANALYTICS_ENABLED = True` / `DEFAULT_ANALYTICS_INCLUDE_USER = False` plus `analytics_enabled(repo)` / `analytics_include_user(repo)` helpers. The core (`app.py`), GUI Settings page, first-run wizard and `sb user setup` all read through these now, so an unset preference is consistent. Fixes the GUI showing analytics *off* while the backend treated it as *on*.
- Split processed-target metadata into three files under `.starbash/`: `main.toml` (config/stages/masters/overrides), `about.toml` (generated report), `sessions.toml` (per-session processing state). See `src/starbash/processed_target.py`.
- Added `about.generated_at` / `schema_version` report metadata and `DATE-OBS` to persisted frame metadata (for publishing charts).
- Added publishing subsystem (`src/starbash/publish/`), `sb publish` command, Jekyll/Pygal templates for a GitHub Pages site.
- Added rc-astro (`bxt`/`nxt` JSON streaming), Starnet star removal, live Siril progress, automatic crop stage, and GitHub publishing with concurrent uploads (all in alpha 3).
- Added safe `config_changed` fingerprinting so recipe/parameter edits invalidate and rebuild dependent tasks.

## Next steps

- Done (this session): **the core owns no display at all** — the follow-up to
  `doc/plans/cli-live-display.md`, now written up there as *Fix 5*.
  `Starbash.reindex_repo()` / `reindex_repos()` lost their `rich.progress.track()`
  bars *and* the `show_progress` flag that had been added to quiet them, so the scan
  only publishes `reindex.progress` / `reindex.finished`. `sb repo reindex` would
  then have had no observer, so `src/starbash/ui/cli.py::ReindexView` (new) is it: one
  `Live` + a bar that resets per repo, `Indexed N file(s) in <repo>` lines kept as each
  repo finishes, and no `Live` at all on a pipe/redirect/dumb terminal (that mode is the
  whole output). Wired into both `sb repo reindex` branches and `sb repo add` in
  `commands/repo.py`, drawing on the console `Starbash.__init__` installs.  The GUI's
  re-index/add jobs (`ui/qt/jobs.py`, default `show_progress=True`) were opening a Rich
  display from a worker thread onto process stdout while the page drew the same scan —
  that class of bug is gone with the flag.
  Validated end-to-end under a PTY (120×N): result lines print *above* the live frame,
  the two-line bar frame is erased (`\r\x1b[2K\x1b[1A\x1b[2K`) and replaced by the
  single-line totals frame, cursor restored, no stray bar.  Note for prose: `console.print`
  applies Rich's default *highlighting*, so ANSI sits inside the URL/number —
  `test_the_core_draws_no_progress_bar` therefore asserts on the `━` glyph, not on a
  literal line.  Tests: `tests/unit/test_reindex_view.py` (7), the event-reporting +
  no-bar tests in `test_app.py`, and `test_cli.py::test_repo_reindex_reports_each_repo`
  (the output contract of the all-repos path, which the older smoke test only asserted
  as "exit code 0").  `just lint` clean; full suite **1084 passed**.
- Done: [`doc/plans/master-cull.md`](../../doc/plans/master-cull.md) — after
  phase 1 (master regeneration) cull the displayed master runs that no selected
  target depends on, via an explicit **preflight** (plan) phase. Approach **A** is
  implemented end-to-end: `cleanup_old_contexts()` moved out of
  `ProcessedTarget.close()` (pruning now only at the run boundary), and
  `Processing.run_all_stages()` now (1) runs masters, (2) builds **every** target's
  tasks without running anything, computes needed masters with
  `masters_needed_by()` and publishes `events.EVENT_PREFLIGHT_FINISHED`
  (`{"drop": [labels]}`), then (3) runs the prebuilt tasks with `prune=False` and
  prunes once at the end (`cleanup_old_contexts()`).
  **Correction (after an in-the-field regression):** a named target's
  `~/.cache/starbash/processing/<target>` dir is the *reuse cache* — deleting it
  after the run made the next `sb process` redo every stage from scratch. The
  initial implementation did exactly that via a since-removed
  `ProcessedTarget.remove_processing_dir()`; targets now keep their processing
  dir, and the single end-of-run prune honours `max_contexts` (the reference
  user config sets `80` so every target's cache survives). Regression tests:
  `TestRunAllStagesPreflight::test_target_processing_dir_is_kept_after_run`,
  `TestProcessedTarget::test_named_processing_dir_is_a_reuse_cache`.
  Front-ends: `ProcessingView` (CLI) and
  `ProcessingPage._on_preflight_finished` (GUI). Targets now run in stable
  session order (deduped dict, not a `set`). The full `tests/unit` suite passes.
- Complete the R3 migration: route all three OSC stacking variants through `report_registration.toml` stages, remove `_update_ha_registration_metrics()` from `src/starbash/recipes/osc.py`, and verify `.seq` basenames per stack variant (Phase 0 in `doc/design/report.md`).
- Decide whether to merge the in-progress `feat-report2` branch work into `main`.
- Long-term (from TODO.md, uncheckmarked): mono-camera workflow recipes, drizzle by default, recipe `[import]`/inheritance to reduce copy-paste, per-frame report regeneration, and a recipes writer's guide.

## Active decisions and considerations

- **Processed target layout has moved to split files** (`main.toml` / `about.toml` / `sessions.toml`). Code that assumes everything lives in a single `starbash.toml` is stale — prefer `ProcessedTarget.about_config` / `sessions_config` / `repo` (main.toml wrapper).
- **`[[stages]]` are AoT (array-of-tables)** and live in `main.toml`; `default_stages` on `ProcessedTarget` maps `"stages"` to that AoT for sessionless tasks.
- **Exclusion flow** remains the most common bug source: stage `name` in the recipe ↔ `[stages].excluded` in `main.toml`; if exclusions don't take, verify `default_stages` is populated before `remove_excluded_tasks()`.
- **Report schema versioning** exists (`schema_version = 1`), so future publishers should reject/adapt incompatible report data.

## Important patterns and preferences

- Follow AGENTS.md: keep type hints/docstrings, don't introduce new linter warnings, tests assert on real resulting state (not mocks).
- Rich markup is on for Typer; SQLite row factory is `sqlite3.Row`.
- Tests isolate filesystem via `paths.set_test_directories(...)`.
- **Interactive debugging is available** via the `debugmcp` MCP server added to
  this container (breakpoints, logpoints, stack/variable inspection, stepping on
  the running app). Invoke the `debug-live` skill, then `start_debugging` —
  ideally with one of the existing `.vscode/launch.json` configuration names so
  the Poetry interpreter/args are picked up automatically. Details in
  `techContext.md` → *Tool usage patterns*.
- Recipe `.seq` parsing lives in `src/starbash/siril/import_registration.py`; DB updates go through atomic `Database.update_images_metadata()`.

## Learnings and project insights

- `toml_repo` is an external/git-submodule package (`toml-repo/`); repo config suffix is `starbash.toml` (set in `starbash/__init__.py`).
- Recipes are versioned remote repos fetched from `https://raw.githubusercontent.com/geeksville/starbash-recipes/v${version}` with a local `starbash-recipes/` git submodule fallback during development.
- Session ↔ frame relation is NOT stored explicitly in the DB; frame lookup reconstructs from session criteria (date range, target, filter, telescope, imagetyp).
- **Never batch a "patch then restore" pair as two commands in one `run_commands`
  call.** The tool runs the commands in a call *concurrently* (its own guidance:
  batch commands "safe to run concurrently").  Restoring a temporarily-patched file
  in the same call as the patch is therefore a race: the restore ran first, the
  patch landed last, and `src/starbash/doit.py` was left silently broken (the
  `"run"` key I had just added was gone; the `git diff` in that same call even
  reported the *pre-race* line count).  Keep a mutation and its undo in **separate**
  calls — or better, verify a test fails without a change by *inspecting* the
  payload (`KeyError`) rather than by reverting the source at all.  A `&&`-chained
  single command string (e.g. `git diff ... && pytest ...`) is fine; it is one
  statement executed sequentially.
- **`sessions.telescop` is `NOT NULL`** while `filter`/`object` are nullable, so `_add_session` must always write a value (it uses `""` for "unknown").  `get_session()` only filters on a column when the candidate value is *truthy*, so an empty telescope means "match any" — that is what makes TELESCOP-less frames merge into the same rig's session instead of being split off.
- **Never let a shell command line end at a secondary prompt.** A composite one-liner
  that mixed `&&`, `nohup ... &` and a quoted `echo "$!"` left bash at its
  `dquote>` prompt, which blocks forever (the agent cannot type the closing
  quote) and the intended command never even starts — verified by `ps` showing no
  process and no redirected log being created. The fix is not to retry but to
  simplify: one simple statement per command, long work via a temp script or
  `timeout` in the foreground, multi-line via a correctly terminated heredoc.
  Captured as a standing rule in `.clinerules/terminal.md` and AGENTS.md →
  *Terminal commands (never block on a prompt)*.
- **pytest-qt tracks widgets by *weak* reference**, so a parentless test host is
  garbage-collected mid-test and takes its child widgets with it — the failure
  surfaces as `Internal C++ object (X) already deleted`, not as a test error you can
  read.  `test_tool_warning.py` keeps an explicit strong reference (`_KEEPALIVE`)
  to each host it creates.  (Also: a widget's `parentWidget()`/a window's
  `centralWidget()` is `QWidget | None` to the type checker even when it cannot be
  `None` at that point, so tests need an `assert ... is not None` helper rather than
  `# type: ignore`.)
- **`.clinerules/memory-bank/` is the memory bank's real location** (the six core
  files are git-tracked there); the rule file is `.clinerules/memory-bank.md`, a
  sibling of the directory — not the directory itself.  Looking for a bare
  `memory-bank/` at the repo root finds nothing, which is an easy way to conclude
  "this repo has no memory bank" and then edit the wrong (or a new) place.  The
  shared, cross-agent docs are `AGENTS.md` / `.github/copilot-instructions.md`
  plus `doc/`; `.clinerules/` is Cline-only.
