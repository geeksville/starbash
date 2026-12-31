# Plans

Implementation and design plans live in `doc/plans/*.md` and are tracked in git.

## Rules

- When I create or edit a plan, I MUST save it as `doc/plans/<topic>.md`
  (kebab-case, e.g. `gui.md`).
- Always persist plans to that directory so they can eventually be committed —
  never leave a plan only in chat or in a temporary location.
- One plan per file. Update the existing file for the topic instead of creating
  a near-duplicate; use dated filenames only when an explicit supersession is
  intended.
- Plans are implementation-oriented. Each should include: goal/summary,
  approach, library/technology choices with rationale, file & component layout,
  a phased implementation sequence, testing strategy, and risks/open questions.
- When a plan drives active work, reference it from the memory bank
  (`activeContext.md`).
- Do not delete a plan; mark it superseded and link the replacement.

## Existing plans

- `doc/plans/gui.md` — PySide6 desktop GUI launched via `sb gui`.
- `doc/plans/processed-target-model.md` — `ProcessedTarget` as the single model
  for a target's `.starbash` files + the live run tree.
- `doc/plans/master-cull.md` — cull unneeded master runs from the displayed
  pipeline before phase 2.
- `doc/plans/session-masters.md` — structured, machine-parseable per-session
  master selection in `sessions.toml` (replaces the comment-carried reasons),
  consumed by the GUI Targets screen.
- `doc/plans/targets-redesign.md` — the sequenced execution plan for the Targets
  screen redesign (narrow target picker + grouped explorer tree + session/master
  detail pane); implemented, kept as the build record. Design: `gui.md` §5.5.
- `doc/plans/stage-roles.md` — optional `role` on `[[stages]]` so interchangeable
  implementations (GraXpert vs RC-Astro deconvolution/denoise) auto-select by
  `priority`, plus generalizing the `after` clause to accept role names.
  **Phase 1 implemented 2026-09-14**; the test/code map is the table at the top of
  the file. Both blocking questions were **decided** the same day — §7.1: a *higher*
  `priority` wins (the code's existing rule), §7.2: `exclude_by_default` is dropped,
  not honoured. Phase 2 (GUI grouping, per-session role resolution) remains open.
- `doc/plans/qt-object-lifetimes.md` — the two Qt-lifetime crashes (the
  `test_every_page_refreshes_without_error` SIGSEGV and the CI `RecursionError`) and
  their fix: a pool drain in `tests/conftest.py`, `Worker.run` dropping a report whose
  signals are gone, `setAutoDelete(False)`, a self-detaching `EventBusBridge`, and a
  recursion-proof `events.publish` failure path. **Implemented 2026-09-15**; its
  *Open question* (should closing the GUI cancel-and-wait for in-flight jobs?) is
  **undecided** and deliberately left out of the fix.
- `doc/plans/gui-setup-wizard.md` — the GUI's first run end to end: the setup
  dialog becomes a six-page **`QWizard`** (welcome → you → output folders →
  raw-image folder picker → tools → checklist), page 2 requires a **username**
  (page 2 is blocking; the start-up test is *not* the name — see below), page 5
  **blocks on a missing required tool** (Siril) and needs a new
  `Tool.invalidate_availability()` for its *Re-check* button, and the last page's
  two closing actions (*Process all my targets* / *Pick a target*) stay disabled
  until the folders, the images and the required tools are in place. Also makes
  bare `sb` open the GUI when a desktop session exists. **Implemented
  2026-09-16**; the start-up test was revised the same day from "no username" to
  `is_wizard_complete(sb)` — the closing page's own checklist (name, output
  folders, raw-image folder, required tools) folded into one bool, so a tick and a
  re-opening wizard cannot disagree (plan §5.4). Design record: `gui.md` §5.9.
- `doc/plans/gui-widget-teardown.md` — the *third* crash in that area (the xdist-only
  SIGSEGV that the Masters-tree tests made likely): a test's widgets were never
  destroyed, so a later cyclic collection destroyed them off the GUI thread. Fix: the
  teardown hook flushes the pending `DeferredDelete` events and collects widget garbage
  on the GUI thread, plus `workers.guard_callback` for job callbacks PySide cannot tie
  to a receiver (`partial`/lambda). **Implemented 2026-09-15.**
- `doc/plans/stage-conflict-exclusion.md` — a stage conflict (two stages writing the
  same target file, e.g. `stack_single_duo` vs `stack_dual_duo`) was resolved in
  `preflight_tasks()` *after* the task graph was built, so the losing stage's
  consumers survived — `crop` multiplexes over every `stack_.*` output, so a
  first-run target got a `crop` task on a file nobody would create, failed, and the
  whole target was abandoned. Fix: `_exclude_conflicting_stages()` returns "newly
  excluded" and `_build_target_tasks()` rebuilds the graph until it is clean.
  **Implemented 2026-09-30**; the integration auto-workflow test now also fails on any
  `Failed` row in the summary table.
- `doc/plans/duo-palette-orange.md` — why duo (HaOiii/SiiOiii) `SHO.fits` / `HOO.fits`
  come out orange. **Diagnosed 2026-10-14, not implemented.** GraXpert's FITS loader
  min/max-rescales out-of-range images *before* background subtraction; it performs
  background extraction for images already inside `[0,1]` too (the initial no-op
  diagnosis was disproved by per-pixel measurements). Ha enters with max 1, OIII with
  max 2.08, so only OIII changes scale. `palette/*.toml`'s `-rescale 0.0 1.0` is
  global min→max pinned by stars and cannot undo this. The inverted `rmgreen` step
  floors synthetic green at `(R+B)/2` and with default lightness preservation also
  alters R/B; SHO/HOO additionally race on shared scratch names. **User decisions:**
  use existing `just use-local-recipes` (already configured), fix scale *inside*
  `background.toml`, keep background removal for all workflows including duo, and
  keep today's `palette_sho` naming/mapping. The user approved removing inverted
  `rmgreen` and no automatic channel matching. On request, `palette/sho.toml` now
  offers optional median-anchored, highlight-tapered `green_strength`/`blue_strength`
  (defaults 1.0 originally; user tried 2/8, then tuned recipe defaults to
  green=2/blue=4). `red_suppression` (user default 0.5) deweights Ha signal in
  proportion to the stronger above-median boosted OIII or **real Sii** signal;
  synthetic green is ignored as a mask because it includes Ha. Real-Siril tests
  cover green-only and blue-only emission, overlap, and the synthetic fallback.
  The separate BXT channel scale loss remains unresolved.
- `doc/plans/github-large-exports.md` — offload `fat = true` `export.zip` archives
  (100–200+ MB) from `git/blobs` + GitHub Pages to **GitHub Releases** assets
  (explaining why Git LFS fails with GitHub Pages and free quotas), skip
  unchanged Pages blobs (`git_blob_sha1()` + `GET /git/trees/gh-pages`) and
  Release assets (`sha256` digest), and emit `export.json` for `sb import --url`.
  **Approved 2026-12-07.**
- `doc/plans/report-file-tree.md` — each per-target published page ends with a
  **pretty HTML tree** of the files in that processed target's output directory
  (new **Files** section), via `file_tree_html()` in `publish/github.py`, mirroring
  the existing stage tree. **Implemented 2026-12-13.**
- `doc/plans/pii-site-coordinates.md` — generated FITS files (`stacked_Ha.fits`,
  final products, imported stacks) copied the observer's `SITELAT`/`SITELONG` from
  the source frames, leaking the observing location. Fix: `round_site_coordinates()`
  / `sanitize_site_coordinates()` in `fits.py` round both cards to the nearest whole
  degree, called from `doit._sanitize_output_headers()` on every FITS target (inside
  the producing task, so incremental builds are unaffected) and from
  `importing.copy_channels_to_target()`. **Implemented 2026-12-14.**
- `doc/plans/windows-cache-reindex.md` — on Windows the cache directory lives
  *inside* the config (preferences) repo, so the pre-run re-index indexed
  `Cache/processing/**/*.fit` working copies as light frames and every run stacked
  its own earlier output (issue #26). Fix: skip the `recipe`/`std-recipe`/
  `preferences` repo kinds and never index a frame under the cache dir.
  **Implemented 2026-12-24.**
- `doc/plans/run-cancel.md` — issue #28: the GUI's **Cancel** did nothing once processing had
  started (`process_job` checked its token only *before* `run_all_stages()`, and no core code
  checked one at all), and nothing killed a tool that was already running. Fix:
  `CancelToken`/`JobCancelled` moved into a Qt-free `src/starbash/cancel.py`, `Processing`
  carries the token and publishes it in the stage context, the doit reporter checks it before
  every task, `tool_run_streaming(cancel=…)` kills the running child through
  `kill_process_tree()` — the whole tree, because `shell=True` makes the tool a grandchild of
  the shell, which also repairs the timeout path — and `_run_jobs` re-raises the
  `JobCancelled` doit swallows behind exit code 3, so the GUI says "Cancelled." instead of
  reporting a crash. The issue's other half — a *forced* kill still losing finished steps
  (doit's `dbm` backend writes only in `Dump()`, which closes the handle) — was deliberately
  left out. **Implemented 2026-12-30.**
- `doc/plans/ui-fixes-plan.md` — my assessment of the three GUI suggestions in
  issue #27 (options before a target's first run; show what is about to run; a
  pre-run disk-space check), plus the cross-cutting work any of them needs: a core
  **planning API** (`summarise_selection()` / `plan_target()`), a real
  "processed vs planned" test, the Sessions page joining the one `Selection` model,
  and a display-free `EVENT_DISK_WARNING`. **Phases A–E implemented 2026-12-24**
  (run caption, disk warning, `src/starbash/plan.py`, `Processing.plan_target`,
  `ProcessedTarget.has_run`, indexed-target listing + on-demand planning on the
  Targets screen, and the Sessions page's *Use as selection* / *Process only this
  session* write-back).
- `doc/plans/publish-utf8.md` — issue #29: `sb publish github` wrote the per-target pages and
  `index.md` with `Path.write_text()` and **no encoding**, so on Windows they came out in cp1252
  and `·` became the single byte `0xb7` — invalid UTF-8, which GitHub names as a cause of failed
  Pages builds. Fix: an explicit `encoding="utf-8"` on every text read/write the publish path
  performs (the two pages, the README template, the TOML-template loader, the credentials file),
  an `ast` guard that fails when a new call omits it, and a behavioural test that simulates a
  Windows code page (pre-fix it fails with `UnicodeDecodeError: ... byte 0xb7`).
  **Implemented 2026-12-30.**
- `doc/plans/console-encoding.md` — a Windows console on a cp1252 code page gave
  Python a `strict` text stream, so the startup banner's 🚀 raised
  `UnicodeEncodeError` and `sb repo add` died before doing anything — twice, since
  the failure *reporting* hit it too (Sentry STARBASH-4G). Fix:
  `make_output_encoding_safe()` in `starbash/os.py` (`errors="replace"`, encoding
  untouched) called from `Starbash.__init__`, plus a `UnicodeEncodeError` →
  `NonSoftwareError` remap with an ASCII-only, actionable message.
  **Implemented 2026-12-27.**

- `doc/plans/disk-full-error.md` — a full disk made doit's SQLite dependency DB
  fail with `disk I/O error`; doit returned exit code 3, `_run_jobs` raised an
  opaque `RuntimeError` (reported to Sentry as STARBASH-4K), and the GUI's dialog
  read `Failed: Exit` (the message had gone to a console it does not have). Fix:
  `DiskFullError` + `disk_error_cause()` in `exception.py`, detected in
  `_run_jobs`, and a message-carrying `UserFacingExit` raised by
  `Starbash.__exit__`. **Implemented 2026-12-27.** Covers **STARBASH-4J** too — the
  same failure when the disk fills *mid-run* (StarNet cannot write its TIFF, then
  doit's `DbmDB.remove()`/`dump()` hit it as well); that shape arrives wrapped, which
  is why `disk_error_cause()` walks the `__cause__`/`__context__` chain.
- `doc/plans/disk-space-estimate.md` — issue #37: the pre-run disk warning named the
  wrong drive when `STARBASH_CACHE_DIR` was on another volume, and its estimate could
  be many times too high. `check_disk_space()` compared the *whole* estimate against
  whichever volume had the least free space, and `estimate_run_bytes()` sized every
  frame of a session from the session's representative image — which can be a
  *processed* file sitting in the raw folder. Fix: each volume is checked against its
  own share of the estimate (the cache takes the working set, the output repos only
  the products, `_OUTPUT_SPACE_SHARE`), and a session whose representative is not a
  raw sub-frame is sized from its own raw frames. The raw/processed test became one
  shared predicate, `fits.is_processed_frame()`, used by `app.py` and `plan.py`.
  **Implemented 2026-12-30.**
- `doc/plans/output-path-spaces.md` — issue #33: the output folder the user chose was renamed
  (`Starbash Output` → `Starbash_Output`, and a space above it produced an uncreatable
  `C:\Users\Jane_Smith`), because `Processing._get_output_by_repo()` rewrote spaces in the whole
  resolved path. Measured with siril 1.4.4: a path is only safe when the **whole argument** is one
  quoted token (`"-out=/a b"` works; `-out="/a b"` fails), so the rewrite was masking unquoted path
  arguments in the recipes. Fix: the core rewrites only the *generated* part of the path, `tool/siril.py`
  quotes `-d <dir>`, and 8 recipe files in the `starbash-recipes` submodule quote their path arguments.
  **Implemented 2026-12-30** (submodule push + tag required, see the plan).
- `doc/plans/config-write-cache.md` — issue #34: with target A already selected, clicking B and then
  A again on *Targets* left **B** on disk, so *Run* processed B while the page said A (`toml_repo`'s
  `Repo.write_config()` skips a write whose text equals `_as_read` — the text it last *read*, set at
  load and never refreshed — so A → B → A looked unchanged). Fix: `starbash/toml.py`'s
  `write_config_fully()` re-syncs that cache after the write, and is used by
  `Starbash.add_local_repo`, `Starbash.remove_repo_ref` and `Selection._save`. The durable fix —
  updating `_as_read` inside `write_config()` — is prepared in the `toml-repo` submodule for release
  0.1.9 (with its own regression test); bumping the pin and dropping this workaround is a follow-up.
  **Implemented 2026-12-30.** *Follow-up done 2026-12-30:* 0.1.9 is released and pinned, so
  `write_config_fully()` is deleted and the three sites call `repo.write_config()`; with 0.1.8's
  behaviour restored the guard test fails again (`['ngc7000'] == ['m42']`).
- `doc/plans/session-counts-dates-crop.md` — issue #38: three suggestions from a user's runs.
  (1) Sessions counted raw and finished frames together (the stored `num_images` is an index-time
  aggregate that includes the stacks an earlier run wrote back), so 318 raw frames + 22 finished
  showed as "340"; a shared `Starbash.session_frame_counts()` uses the same query and the same
  predicate the pipeline uses, and the *Frames* column renders "318 raw + 22 finished".
  (2) A session's `start` was printed verbatim, so a UTC evening read as the next day and two
  nights looked identical; `to_local_datetime()` + a *Start* column show local `YYYY-MM-DD HH:MM`
  (while `to_shortdate` stays as-is — its value ends up in output *filenames*).
  (3) `crop` always kept the centre; `crop_rectangle()`/`crop_files()` take `offset_x`/`offset_y`
  pixels (clamped to stay inside the image), and `starbash-recipes/common/crop.toml` grows the two
  parameters — the submodule commit is prepared for the recipe repo's owner to push.
  **Implemented 2026-12-30.**
- `doc/plans/session-frame-target.md` — issue #35: one night shot A, then B, then A gave session
  A ten frames but handed the pipeline **fourteen** (all of B's), because
  `Starbash.get_session_images()` selected by the session's `start`/`end` range (which
  `upsert_session()` extends to the newest frame), filter and telescope while the target check
  was commented out. Fix: `Database.matches_session_target(session, image)` encodes
  `get_session()`'s own rule (a frame with no `OBJECT` is kept; a frame naming a different
  target is dropped); `get_session_images()` uses it and `plan.py`'s private
  `_is_session_frame()` (#37) is replaced by it, so the pipeline and the estimator share one
  definition. **Implemented 2026-12-30.**
- `doc/plans/unreachable-cache.md` — issue #36: with `STARBASH_CACHE_DIR` on an unplugged
  external drive, the GUI's *Run auto pipeline* did nothing and said nothing. `start_run`
  calls `disk_warning()` → `paths.get_user_cache_dir()`, whose `os.makedirs` raised a bare
  `OSError` straight out of the Qt slot (PySide printed it to a console a GUI user does not
  have). Fix: `paths._ensure_dir()` wraps every `get_user_*_dir()` and re-raises
  `FilesystemUnavailableError` naming the folder ("…while creating the cache folder /x. Check
  that the drive is connected…"), and `ProcessingPage.start_run()` guards its pre-run work and
  reports through `Page.show_error()` (plus the caption and a log line) instead of leaving the
  click a silent no-op. **Implemented 2026-12-30.**



- `doc/plans/veralux-core-clipping.md` — issue #31: VeraLux's star-safe expansion mapped the
  99.99th percentile **exactly onto white** and clipped everything above it, which is harmless
  when those pixels are star cores but flattens an *extended* object - and starbash runs the
  stage on the starless picture, so the core **is** the brightest 0.01%.  The reporter measured
  40% of a 19x19 core box clipped and 0% with that last step skipped.  **Phases 1 and 2b
  implemented 2026-12-30**: a `soft_shoulder()` exponential highlight knee (`highlight_knee`,
  0.90; 1.0 = the old hard clip) in the `siril-scripts` script, plus a numpy-only
  `restore_cores()`/`large_objects()` that moves the light star removal stole from a galaxy
  core back out of the star layer, written to a second veralux output
  (`hms_starmask_<palette>.fits`) that `merge_stars` now reads **only** (owner's choice - users
  may need to reprocess) and `thumbnail` excludes.  Submodule pushes pending.
- `doc/plans/recipe-http-cache.md` — found while verifying issue #31: `toml_repo`'s shared
  `requests_cache.CachedSession` has the library default `expire_after = -1` (**never expire**), so
  every fetched recipe file is pinned to whatever was downloaded first.  Harmless for the
  version-tagged standard recipes (a new release is a new URL) but not for the floating
  `.../refs/heads/main/...` URL VeraLux comes from - a pushed recipe fix stayed invisible, and the
  next `sb process auto` still failed in `merge_stars` with no logs.  **Fixed 2026-12-30**:
  `configure_http_cache()` in `starbash/toml.py` (called from `Starbash._init_repos()`) gives the
  session a 5-minute expiry, keeping `stale_if_error=True` for offline use.  The durable fix
  belongs in `toml_repo` itself (needs its own release + pin bump).
- `doc/plans/stack-self-invalidation.md` — a second `sb process auto` on an up-to-date target
  re-stacked and reprocessed everything downstream.  **Two causes.**  (1) The recipe declares
  `r_all_ha_.seq` as a job output, but `make_stacked()` only runs `merge … all_ha` for two or more
  sequences (Siril's `merge` needs two), so a single-session target never created it - and a
  declared target that does not exist makes doit treat the task as out of date **forever** (proven:
  with that file present and the dependency older than the outputs, `doit list --status` reports
  every task `U`).  (2) Siril's `seqapplyreg` rewrites the sequence it is given, which is the
  task's `file_dep`, so the stage also rewrote its own dependency after writing its outputs
  (measured on a synthetic sequence: `stack` leaves it at the identical nanosecond).  **Fixed
  2026-12-30**: `make_stacked()` copies the applied sequence to the declared name when nothing was
  merged, and runs the script as two halves with the sequence's mtime bumped in between
  (`_age_sequences`).  Task fingerprints were measured stable (0 of 24 differ) and the config
  writes ruled out.  Tests in `tests/unit/test_osc.py` (previously an empty stub); the first
  version of the fix had an unbound `seqs_to_merge` in the non-duo path, which basedpyright caught
  and a test now covers.
