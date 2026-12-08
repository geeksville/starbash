# Plan: import (stage 1)  pre-stacked FITS folders as processed targets (I1)

**Status:** Core + CLI implemented 2026-12-06 (`sb import <dir>`, `--list`,
`--force`); rewritten from the original rough notes (commit `9cb7da7`,
`doc/plans/import.md`) plus the follow-up requirement: *"doing an import should
implicitly mean 'do an import and the initial auto processing run'; we need a
way to ask for a previously imported dir (already carrying `.starbash`) to be
reprocessed"*. Review decisions recorded in §4 (D2 rename-in-place and §10
collision handling were settled during implementation).

## 1. Goal / summary

`sb import <dir>` turns a folder of **pre-stacked** FITS (an internet download,
a friend's share, an archive — anything that looks like what our `stack_*`
recipes would have produced) into a normal Starbash processed target, **and
immediately runs the initial auto-processing pipeline** on that target. The
folder becomes self-contained — exactly the shape the future *export* feature
wants to share:

```
imports/ngc281/
├── stacked_Ha.fits        # canonicalised channel (renamed from "NGC 281 Ha.fit")
├── stacked_OIII.fits
├── stacked_Sii.fits
├── crop_stacked_Ha.fits   # …and every later final product, as on any processed target
├── bk_crop_stacked_Ha.fits
├── SHO.fits   HOO.fits
├── merged_SHO.fits  merged_HOO.fits
├── SHO.jpg  HOO.jpg
└── .starbash/
    ├── main.toml          # kind = "processed-target"
    ├── about.toml
    ├── sessions.toml
    ├── run-log.toml
    └── starbash.log
```

- **Import ⇒ first run.** One command does the canonicalisation *and* the auto
  run (the draft's headline requirement, re-confirmed by the follow-up).
- **Reprocess.** Re-running `sb import --dir <dir>` on a dir that already has
  `.starbash/` is a reprocess: it re-verifies the canonical files, then lets the
  ordinary doit up-to-date machinery skip whatever hasn't changed (`--force`
  rebuilds everything, as elsewhere). **Honoured by the CLI as of 2026-12-07**:
  `commands/imports.py::_import_from_dir` asks `importing.has_imported_block()`
  (a `.starbash/main.toml` with a non-empty `[imported].channels` map) and, if it
  is an import, calls `Processing.run_import(dir)` directly — no `detect_channels()`
  scan, no copy, no `disambiguate_target_name()`. That matters because a finished
  folder also holds generated outputs (`HOO.fits` has `FILTER='mixed'`,
  `crop_stacked_Ha.fits` duplicates the `Ha` channel), which a scan would prompt
  on and then fail over. The reprocess happens **in place** (as `run_import()` in
  the discovery path already does), so a target living outside the `processed`
  repo is reprocessed where it is. A plain processed target (no `[imported]`
  block) still takes the scan/copy path — that is what a fresh import folder is.
- **Recipes trigger unchanged.** `palette/sho.toml`, `hoo.toml`,
  `broadband.toml` and the whole crop → background → deblur/denoise → palette →
  starnet → veralux → merge_stars → thumbnail chain fire off the imported files
  with **zero recipe edits** (that is the point of the design, §3).
- **CLI-only for now.** No GUI (draft's "later stages"). Export (zip / github
  publish) stays out of scope (§11), but the on-disk layout is chosen so it
  slots in later with no migration.

## 2. What the example data tells us

I read the headers of all three files in `private/import/` (2798 × 2838,
float32, 31 MB each):

| file | `OBJECT` | `FILTER` | `IMAGETYP` | date-obs | `INSTRUME` / `TELESCOP` | `EXPTIME` |
|---|---|---|---|---|---|---|
| `NGC 281 Ha.fit` | `NGC 281W` | `H` | `Master Light` | 2026-10-29T00:14:21.645 | ZWO ASI533MM Pro / EQMod Mount | 300.0 |
| `NGC 281 Oiii.fit` | `NGC 281W` | `O` | `Master Light` | 2026-11-06T00:14:48.920 | same | 300.0 |
| `NGC 281 Sii.fit` | `NGC 281W` | `S` | `Master Light` | 2026-11-03T23:54:26.522 | same | 300.0 |

Three consequences for the design:

1. **Usable metadata is present.** `OBJECT`, RA/DEC, per-channel `FILTER`,
   `DATE-OBS`, `EXPTIME`, camera/telescope — enough to name the target
   (`normalize_target_name("NGC 281W") == "ngc281w"`), build `about.toml` and
   give the run a sensible label. We should *not* ask the user to retype any of
   it; only genuinely ambiguous cases prompt (§4 D3).
2. **The `FILTER` values don't match our dialled-in vocabulary.** The recipes
   gate on `metadata filter ∈ [HaOiii, SiiOiii]` (e.g. `palette/sho.toml:96-99`)
   and `get_aliases().normalize()` has no mapping for `H`/`O`/`S` (`aliases.py`:
   the only narrowband filters are `SiiOiii`, `HaOiii`, `None`, `SiiHb`). Raw
   headers alone will **not** trigger the palettes.
3. **The filenames don't match either.** The palette scripts select channels by
   filename (`_Ha` / `_OIII` / `_Sii`, `sho.toml:32-43`) and the `crop` stage
   follows `after = "stack_.*"` (`common/crop.toml:26-28`). `NGC 281 Ha.fit`
   contains neither `_Ha` nor any `stack_*` marker.

So both triggers — the filename-based `job` resolution *and* the metadata
filters — need the imported files to *look like stack outputs*. That is the
canonicalisation step (§5.1).

## 3. Key insight: no pipeline refactor needed

Reading `processing.py`, `stages.py` and `processed_target.py` with the draft's
"big refactoring" question in mind, the opposite turns out to be true. The
post-stack chain consumes **prior-task outputs**, not the database:

- `_resolve_input_files` (kind `job`) → `_import_from_prior_stages()`
  (`processing.py:1404`) gathers output rows from the tasks named by `after`
  and runs the `requires` filters on them;
- sparse rows are completed with the producing task's `default_metadata` by
  `_with_defaults()` (`processing.py:1386`) — `make_imagerow()` (`stages.py:409`)
  already builds rows with just `{abspath, path}`;
- a stage whose inputs cannot resolve is simply skipped (`NotEnoughFilesError`
  / empty-session multiplex in `_stage_to_tasks` / `_create_task_dicts`), which
  is how a master never runs `dark`/`stack` stages today.

That means the whole chain is a *pure function of "the stack outputs, as image
rows carrying `default_metadata`"*. The normal flow gets those rows because
doit ran `stack_*` first; nothing else in the chain cares where they came from.

**Import = synthesise that one missing piece.** If, before `crop` resolves its
inputs, a real doit task named `stack_import_<target>` exists whose output rows
are the imported files with the right filenames *and* the right `FILTER`
metadata, then every downstream stage resolves exactly as it does for a normal
duo target — `crop` matches `stack_.*` via `_get_prior_tasks()`
(`processing.py:1040`, the name-prefix regex), and the seeded `default_metadata`
propagates through every `_set_context_from_prior_stage()` clone
(`processing.py:1129`).

What actually fires for the example (`FILTER=H/O/S`, canonicalised to
`stacked_Ha/OIII/Sii.fits`, seeded rows with `FILTER=HaOiii` for Ha/OIII and
`SiiOiii` for Sii):

| stage | after | sees (from the seed / prior outputs) |
|---|---|---|
| `crop` | `stack_.*` | 3 rows whose files are `stacked_Ha/OIII/Sii.fits` |
| `background` | `crop` | per-file, multiplexed |
| `deblur` / `denoise` (role) | `background.*` | per-file |
| `palette_sho` | `denoise` | `_Ha`/`_OIII` rows with `FILTER ∈ {HaOiii, SiiOiii}`, optional `_Sii` ✓ |
| `palette_hoo` | `denoise` | `_Ha`/`_OIII` rows ✓ |
| `starnet` → `veralux` → `merge_stars` → `thumbnail` | `palette.*` etc. | as today |
| `light_*`, `seqextract_*`, `stack_*`, `report_*` | (sessions / prior tasks) | **skipped** — no sessions, no `.seq`, no prior tasks |

Light/stack/report stages vanish on their own: `light_*` multiplex over
`self.sessions` (empty for an import), `stack_*` follow `seqextract_haoiii` (no
prior task), `report_*` need the stacker's `.seq`. No recipe edits, no explicit
exclusion list. `palette_broadband` fires instead when the import is a
*broadband* mono image (its `invert`-metadata gate keeps non-duo filters, and
`after = "(starnet|palette_broadband).*"` keeps the later chain joined).

So the actual surface area is tiny: (a) point the "processed" output repo at the
user's folder, (b) seed the graph with the `stack_import` task, (c) build
synthetic sessions for reporting. §§4–5.

## 4. Decisions (for review)

### D1 — The imported folder *is* the processed target dir (no repo registration)

Outputs of kind `processed` resolve today through `_get_output_by_repo("processed")`
(`processing.py:2101`), which looks up the *first* repo of that kind and applies
its `relative` pattern (`templates/repo/processed.toml`: `"{target}/*"`), i.e.
into `<processed-repo>/<target>/`. For an import we want the user's folder
instead. Implement an **import mode** on `Processing` (`self.import_dir`):
`_get_output_by_repo` returns a `FileInfo` rooted at `import_dir` for
`kind == "processed"` when `import_dir` is set. `ProcessedTarget.__init__`
(`processed_target.py:451`) needs no change — it already takes its target dir
from `p.context["output"].base` and writes `.starbash/{main,about,sessions,
run-log}.toml` + `starbash.log` there.

Rejected alternatives:

- **Register each import dir as a `processed`-kind repo.** `get_repo_by_kind`
  returns the *first* match, so a second processed repo changes which repo the
  normal target flow writes into; the dirs would also pollute `sb repo list`,
  the DB's repo table and reindex scanning. Worse, not more discoverable.
- **Require the folder to live under the processed repo.** Kills the
  "self-contained download folder" property the export feature wants.

### D2 — Canonicalise by renaming the file in place (decided)

For each recognised channel, **rename** the file to `stacked_<CH>.fits` in the
import dir root. The *name* is all the recipes see — the SHO/HOO scripts and the
`_Ha`/`_OIII`/`_Sii` filename filters match the canonical path, and the folder
stays self-contained (no symlinks that can dangle, no duplicated data; the
future zip export just works). The original download name is preserved for
provenance in the target's `[import].channels` block (D6). On reprocess the
rename is a no-op (files already canonical); if a canonical name already exists
as a *different* file, fail with a clear message rather than overwrite.

### D3 — Channel detection: FITS header first, filename fallback, then prompt

Channel = which canonical `_Ha` / `_OIII` / `_Sii` (or `broadband`) slot a file
fills. Resolution order, per file:

1. **`FILTER` header** (normalised): `H`/`HA`/`H-alpha` → Ha,
   `O`/`OIII`/`O3` → OIII, `S`/`SII`/`S2` → Sii; `L`/`R`/`G`/`B`/`None`/missing
   → broadband (single-image import).
2. **Basename regex** when the header is absent *or* names something unknown
   (`ha`, `oiii`/`o3`, `sii`/`s2`, case-insensitive, ignoring spaces/dashes).
   A *missing* header prefers the filename hint over the broadband default.
3. **Broadband default** when neither the header nor the name gives a hint
   (a bare unlabeled plate); a present-but-unknown `FILTER` value prompts
   (`get_interaction()`; headless environments fail loudly instead).

More than one file claiming the same canonical name, mixed narrowband +
broadband files, or files with different `OBJECT` values in one folder are
errors ("split the folder or rename").

### D4 — The duo `FILTER` rides in `default_metadata` (corrected at implementation)

The palettes' metadata gates run against the *input rows of the prior task*
completed by that task's `default_metadata` (`_import_from_prior_stages` →
`_with_defaults`). Every downstream stage's context is a clone of its producer's,
so **one `FILTER` value in the seed's `default_metadata` propagates through the
whole chain** — exactly how the real `stack_dual_duo` lineage presents a duo
target (each processed row's own `FILTER` is *not* carried; produced rows are
sparse, and completed by the context's `default_metadata` at each hop). The
seed therefore sets:

- `default_metadata.FILTER = "HaOiii"` (a known alias, so the strict alias
  normalisation in `_filter_metadata` accepts it) for narrowband imports, or
  `"None"` for a broadband import (any non-duo value passes
  `palette_broadband`'s `invert` gate — an arbitrary `"L"` would *raise* an
  unknown-alias error);
- `default_metadata.IMAGETYP = "light"`, plus `OBJECT`, `OBJCTRA`/`OBJCTDEC` or
  `RA`/`DEC`, `INSTRUME`, `TELESCOP`, `EXPTIME`, `DATE-OBS`, `NAXIS1/2`.

The seed's output rows are `{**default_metadata, abspath, path}` of each
canonical file (they double as its input rows, so `crop`'s gate and file
resolution both see them). Sii is optional to the recipes
(`optional = true` on `sho.toml:136`), so a Ha+OIII-only folder still triggers
HOO/SHO-synthetic-green correctly.

### D5 — Synthetic sessions for reporting, no DB rows

A normal run's `about.toml`/`sessions.toml` are generated from
`self.p.sessions` (`_collect_sessions_info`, `processed_target.py:812`). For an
import we build one synthetic `SessionRow` per canonical channel file (from the
read headers: `start=end=DATE-OBS`, `imagetyp="light"`, `object=OBJECT`,
`num_images=1`, `exptime=EXPTIME`, `telescop/instrument`, plus `metadata`
carrying the rest). These rows feed **reporting only** —
`self.p.sessions` stays `[]` for the pipeline itself, so no `light_*` stage
schedules a task and nothing queries the DB. One cosmetic gap: `frames` lists in
`sessions.toml` stay empty (no `get_session_images` rows exist); acceptable for
v1, noted in §10.

The reported `filter` is **not** the D4 duo gate. `HaOiii`/`None` exist only so
the palettes' `requires` filters accept the seed; a session reporting them claims
a capture fact the import cannot know. Worse, `HaOiii`/`SiiOiii` are the generic
alias *values* that `defaults/starbash.toml`'s equipment catalog uses as
`fits.filter` for specific products (two Optolong entries both claim `HaOiii`),
so `_collect_sessions_info` → `match_equipment()` resolved an imported folder of
mono H/O/S masters to an "Optolong L-Ultimate" target in the published page.
`_report_filter()` (corrected 2026-12-07) therefore reports the channel itself
(`Ha`/`OIII`/`Sii`) for a narrowband channel, and a broadband plate's own
`FILTER` header (else `None`). No catalog entry carries those channel values, so
the equipment row falls back to the plain value with no vendor link. `about.toml`'s
"Filters used" follows the same field, so an import now reads `Ha, OIII, Sii`.
The seed's `default_metadata.FILTER = "HaOiii"` (D4) is untouched.

### D6 — Registry + `[import]` block for reprocess/discovery

- The user prefs `starbash.toml` gains a small `[imports]` list (`dirs = [...]`)
  written by `sb import` and read by `sb import list`. This is how a
  previously imported dir is *findable* without scanning the disk (and the hook
  a future GUI Targets page needs). `.starbash/main.toml` presence remains the
  authoritative "already imported" marker.
- Each imported target's `main.toml` gains an `[imported]` block recording the
  source dir and the channel mapping, so a reprocess re-links deterministically
  even if the user renamed files. (Named `[imported]` — `[import]` is reserved
  by toml_repo for TOML imports.)

  ```toml
  [imported]
  source_dir = "/path/to/folder"
  target = "ngc281w"
  channels = { Ha = "NGC 281 Ha.fit", OIII = "NGC 281 Oiii.fit", Sii = "NGC 281 Sii.fit" }
  ```

### D7 — Import ⇒ auto-run; reprocess = re-run the import command

`sb import <dir>` always ends by running the pipeline (§5). When
`.starbash/main.toml` exists the canonicalise step is a no-op (links re-verified)
and the run is a normal doit pass: up-to-date stages are skipped (`config_changed`
fingerprints + file mtimes), changed ones rebuild. `--force` sets
`starbash.force_regen = True` (doit `-a`), exactly like `sb process auto`.
Masters are never generated for imports (nothing to calibrate), so the run is
the equivalent of `sb process auto --no-masters` scoped to the one target.

## 5. Design — how `Processing.run_import()` works

A new method on `Processing`, mirroring the per-target loop of `run_all_stages()`
(`processing.py:498`) minus sessions/masters:

1. **Validate & canonicalise** (pure helpers in a new `importing.py`, §7):
   read headers, detect channels (D3), create/verify the `stacked_*` files (D2),
   write the `[import]` block and the `[imports]` registry entry. Aborts cleanly
   on the D3 errors.
2. **Build the `ProcessedTarget`** with `import_dir` set. Unique processing-dir
   key: normally the dir basename, falling back to a short hash of the resolved
   path when that key already belongs to a *different* source dir (§10). Its
   `output.base` resolves to the import folder (D1), so `.starbash/` is written
   inside it as usual.
3. **Synthesise sessions** (D5) into `self.p.sessions` for reporting; keep
   `self.sessions = []` for the stage multiplexer.
4. **Seed the graph** — reusing `_build_target_tasks()` (`processing.py:879`)
   unchanged, with one hook: when `self.import_dir` is set, add the
   `stack_import` task **before each `_stages_to_tasks()` pass** (the conflict-
   resolution loop rebuilds from an empty task list, so the seed must be
   re-added per pass — it is the one loop iteration that must always see it).

   The seed task dict:

   ```python
   {
     "name": f"stack_import_{self.target}",          # matches crop's `stack_.*`
     "file_dep": [],                                 # targets only - a dep on them would be a self-cycle
     "targets": [canonical paths],                   # the stacked_Ha/OIII/Sii.fits files
     "actions": None,                                # never executed (not in process_all)
     "meta": {
       "stage": {"name": "stack_import", "description": "Import pre-stacked channels",
                 "outputs": [{"kind": "job"}]},      # job kind ⇒ never high-value
       "context": {**current context, "output": FileInfo(image_rows=seed_rows,
                                                          base=import_dir),
                   "default_metadata": {...}, "input": {}, "input_files": []},
       "processed_target": pt,
     },
   }
   ```

   `_stage_to_action` is bypassed (no tool); `file_dep`/`targets` are exact
   paths so doit's mtime check works. Output rows are `make_imagerow()`-style
   sparse rows carrying the D4 metadata.
5. **Run** exactly like a target: `self.doit.set_tasks(...)`, `_run_all_tasks()`
   (which appends `create_default_task`; the seed contributes no processed/
   master output, so `process_all` never depends on it and doit never executes
   it — it exists purely as a graph node for `_get_prior_tasks`), then
   `_finish_runs()`. Publish the same `EVENT_PROCESS_TARGET` /
   `EVENT_RUN_STARTED` / `EVENT_RUN_FINISHED` and progress events as
   `run_all_stages`, so the CLI's `ProcessingView` live tree works untouched
   (the seed shows as the first stage node "import").
6. **Reprocess path**: same method; step 1 detects `.starbash/` and only
   re-verifies.

The light `_create_tasks`/`run_all_stages` plumbing, `selection`, `reindex`,
master scoring and the DB are deliberately untouched.

## 6. CLI surface (`sb import`)

A single `typer` group in `src/starbash/commands/imports.py`, registered in
`main.py` next to the others:

```
sb import <dir> [--force]
    Import-or-reprocess: rename <dir>'s pre-stacked FITS to their canonical
    stacked_<CH>.fits names, write .starbash/ inside, and run the initial
    auto-processing pipeline.  Re-running on a dir with .starbash/ reprocesses
    it (--force rebuilds).
sb import --list
    List known imported dirs (from the [imports] registry) with their
    target name, source folder and channels.
```

- `sb import <dir>` also accepts a label that `--list` prints, so
  `sb import ngc281w` reprocesses by name when the label is unambiguous.
- Uses the standard `ProcessingView.for_console` live tree and the normal
  tool-availability checks (a missing required tool fails before anything
  runs, as with `sb process auto`).
- `sb process auto` is untouched: imported dirs are not raw repos, so they
  never enter `search_session()` and are never re-processed by accident.

## 7. Code layout

| File | Change |
|---|---|
| `src/starbash/importing.py` | **new** — pure helpers: `detect_channels(files)` (header/filename heuristics, D3), `canonicalize(dir, channels)` (rename in place, D2, idempotent), `default_metadata`/`seed_rows` (D4), `synthetic_sessions(files)` (D5). No `Processing` import (unit-testable in isolation). |
| `src/starbash/processing.py` | `run_import(dir, *, force=False)`; `import_dir` + `_import_seed` on `Processing`; `_get_output_by_repo` honours `import_dir` for `kind == "processed"` (D1); `_import_process_key` (process-dir collision, §10); seed injection in `_build_target_tasks` (D4/§5.4); `_remove_missing_tool_tasks` tolerates the tool-less seed stage. |
| `src/starbash/processed_target.py` | `set_import_info` / `import_info` for the `[import]` block (D6). Constructor untouched. |
| `src/starbash/commands/imports.py` | **new** — the single `sb import` command (import/reprocess + `--list`, wrapped in the shared `cli_command` error handler so a user-facing error prints and exits 1), registry read/write via `sb.user_repo`. |
| `src/starbash/main.py` | register the new group (`name="import"`). |
| `doc/toml/guide.md` | short "Importing pre-stacked data" section (the command, the folder layout, the heuristics). |

## 8. Testing strategy

- **`tests/unit/test_importing.py`** (pure): channel detection from real header
  values (`H`/`O`/`S` → Ha/OIII/Sii; `None`/`L` → broadband; basename fallback;
  ambiguity → prompt/fail), canonicalisation idempotence (link vs copy, an
  existing *different* file at the canonical name → error), synthetic session
  shape, and the D4 row/default metadata split.
- **Pipeline test** (a new `tests/unit/test_import_pipeline.py`, in the style of
  `test_stage_roles.py`'s isolated-`Processing` tests): with a tiny 3-file FITS
  fixture, build the graph and assert — on the *resulting task graph*, not
  mocks — that:
  - the only tasks are `stack_import` → `crop` → `background` → (role winner) →
    `palette_sho`/`palette_hoo` → `starnet` → `veralux` → `merge_stars` →
    `thumbnail`, i.e. no `light_*`/`seqextract_*`/`stack_*`/`report_*` tasks;
  - `palette_sho`'s `_Ha` input row carries `FILTER=HaOiii` and its `_Sii` row
    `FILTER=SiiOiii` (assert via the produced `FileInfo` rows);
  - the seed is not in `process_all`'s `task_dep`;
  - `process_all` runs the chain (files appear in `create_default_task`);
  - a single broadband file (no `_Ha`) selects `palette_broadband` instead and
    still reaches `thumbnail`.
- **CLI test** (`tests/unit/test_import_command.py`): `sb import <dir>` on a
  fixture (astropy-written tiny FITS) — asserts `.starbash/main.toml` exists,
  the canonical links exist, the `[imports]` registry entry was written, and the
  run produced `run-log.toml` with the chain; a **second** `sb import <dir>`
  call reprocesses without duplicating registry entries or links and leaves
  up-to-date stages skipped; `sb import list` shows the entry.
- **Guard test**: assert no `unprocessed`/`camera` `requires` reach the import
  chain (those kinds assume DB-shaped rows and would KeyError on our sparse
  rows) — or, better, harden `_filter_unprocessed`/`_filter_camera` to treat a
  missing key as "not matching", so a future recipe edit can't crash imports
  silently (small, in `filtering.py`, worth doing regardless).
- Gate as usual: `just lint` (it rewrites files — re-run tests after), then
  `poetry run pytest -q`; a manual `sb import private/import` run on a machine
  with the tools installed as the end-to-end check.

## 9. Phased sequence

1. ~~**Core (no CLI)**~~ — `importing.py` helpers + `run_import()` + seed hook +
   D1 output override; unit + pipeline tests. **Landed 2026-12-06.**
2. ~~**CLI**~~ — `commands/imports.py` (import/reprocess + `--list`) +
   registration + registry; command tests. **Landed 2026-12-06.** (`--list`
   replaced the draft's `sb import list` because a typer group callback that
   carries a positional argument does not dispatch named subcommands.)
3. **Polish / hardening (open):** end-to-end run on `private/import` and a real
   toolbox, broadband-import manual check, guide section (§7), `sb import` help
   wording.

## 10. Edge cases / open questions

- **Processing-dir cache collisions — handled.** Two different folders with the
  same basename (e.g. two `ngc281` downloads) would share the process_dir key
  (`get_processing_dir()/<key>`), which is the *reuse cache*. Each import writes
  a `.import-source` marker into its processing dir; `_import_process_key`
  detects a mismatch and falls back to `<key>-<hash8>` — decided during
  implementation (2026-12-06).
- **`about.toml` `frames` are empty** for synthetic sessions (D5) — cosmetic.
- **Same-channel duplicates / mixed `OBJECT`s** in one folder are errors (§D3);
  confirm the message wording during review.
- **`.seq`-dependent stages** (`report_*`, registration metrics) can't record
  for imports — they skip; acceptable and expected.
- **Should `sb import list` also enumerate the normal processed repo** so one
  listing covers both? (Nice-to-have; the registry is import-only for now.)
- **GUI integration** (later): Targets page discover + an import dialog. The
  registry (D6) and the self-contained layout were chosen so this is a lookup
  plus a command call — no pipeline change.

## 11. Out of scope (draft's "later stages")

- **Export**: zip / `publish github` of a processed target (imported or
  normal). The layout above (self-contained folder, `.starbash/`, canonical
  files) is the share unit; re-import on the other side is the same `sb import`
  on the extracted folder.
- **GUI** for import/export.
- Recipe changes, `selection`/`reindex`/DB changes, master handling.

# Plan: import stage 2 (I2) — export, attribution, and unified import model

**Status:** Approved / finalized 2026-12-07 (all §12.7 design questions answered; ready for implementation).

## 12.1 Goal / summary

Stage 2 completes the sharing and attribution loop around processed targets:

1. **Unified import model (`processed` repo + `--dir` / `--url`).** Imported targets are copied/unpacked into the configured `processed` repository (`<processed_repo>/<target>/`) rather than mutating an external folder and maintaining a separate `[imports].dirs` registry in user preferences. `about.toml` records `imported = true` (and `main.toml` records `[imported]` metadata), so imported targets are first-class processed targets that work uniformly with `sb select target`, `sb process auto`, the GUI Targets/Process pages, and `sb publish github`. `sb import` requires either `--dir <dirname>` or `--url <url>` (no bare positional form and no `--list`).
2. **Export support (`export.zip`).** Publishing (`sb publish github` / `sb publish github rewrite`) generates an `export.zip` per target containing the `.starbash/*.toml` config files and — when `[export].fat = true` in `about.toml` — the base `stacked*.fits` files needed to reprocess the target via `sb import --url <url>`.
3. **Attribution (`[processing.citation]`, `[sessions.citation]`, FITS headers, JPEG EXIF, Markdown).** Move `[processing.citation]` from `main.toml` to `about.toml` (CFF 1.2.0 format); add `sb user website` and `sb user license`; record dataset collector attribution in `[sessions.citation]` (`sessions.toml`); stamp `ATTRSESS` onto stacked FITS files and `ATTRPROC` / EXIF `UserComment` onto terminal output files (`.jpg` and terminal FITS); render processing & dataset attribution and re-import instructions on published target pages.
4. **Documentation & schema specification.** Update CLI/publishing/recipe user docs and document the `.starbash/` TOML schema (`main.toml`, `about.toml`, `sessions.toml`, `run-log.toml`).

---

## 12.2 Cleanup import model (uniform `processed` repo + `--dir` / `--url`)

### Why unify into the `processed` repo

In I1 (`doc/plans/import.md` §§4 D1/D6), imported targets lived in arbitrary directories listed in `user_repo` (`[imports].dirs`). Because `ProcessedTarget.discover()`, `GitHubPublisher._targets()`, and `starbash.ui.qt.services.load_targets()` only scan the `processed` repo, imported targets were invisible to `sb publish github`, `sb process auto`, `sb select target`, and the GUI Targets page.

Creating imported targets directly inside `<processed_repo>/<target>/` solves this cleanly:
- **No `[imports].dirs` registry** in user preferences (remove `[imports]` tracking from `commands/imports.py`).
- **Uniform discovery & selection:** `sb select target <NAME>` (plus autocompletion), `sb process auto`, GUI Targets/Process pages, and `sb publish github` all discover imported targets in the `processed` repo automatically.
- **Target identity marker:** `about.toml` records `imported = true` (preserved across regenerations) alongside `[imported]` in `main.toml` so Starbash knows the target originated as an import.
- **Name collision disambiguation:** When `sb import --dir` or `sb import --url` creates a new imported target whose normalized name `<NAME>` already exists in `<processed_repo>/`, automatically disambiguate to `<NAME>_import1`, `<NAME>_import2`, etc. (picking the lowest unused integer suffix; updating `target.id` / `[imported].target` accordingly so `sb select target <NAME>_import1` works).
- **Source folders stay untouched:** `sb import --dir` **copies** the selected channel files into `<processed_repo>/<target>/stacked_<CH>.fits` instead of renaming files in place in the user's folder.

### CLI surface (`sb import`)

Remove the positional argument and `--list` option from I1. Require either `--dir` or `--url` (mutually exclusive — passing neither or both raises `UserHandledError`):

```
sb import --dir <dirname> [--force]
sb import --url <url> [--force]
```

- **`sb import --dir <dirname>`:**
  1. Verify a `processed` repo exists (`sb.repo_manager.get_repo_by_kind("processed")`; fail with `UserHandledError` and hint to run `sb user setup` or `sb repo add --processed` if missing).
  2. Scan `<dirname>` with `detect_channels()` (without modifying `<dirname>`).
  3. Compute base target name from `normalize_target_name(OBJECT or dirname.name or "import")`; if `<processed_repo>/<name>` already exists, disambiguate to `<name>_import1`, `<name>_import2`, etc.
  4. Resolve dataset attribution (§12.4.2) from the input FITS headers (`ATTRSESS`, `OBSERVER`, `AUTHOR`), or prompt the user interactively (`name`, `email`, `website`, `license`) if none is found.
  5. Copy channel files into `<processed_repo>/<target>/stacked_<CH>.fits` and stamp `ATTRSESS` if dataset attribution is present.
  6. Write `[imported]` in `.starbash/main.toml` (`source_dir`, `target`, `channels`) and `[about] imported = true` + `[export] fat = true` in `.starbash/about.toml`.
  7. Run the post-stack pipeline (`Processing.run_import()`).

- **`sb import --url <url>`:**
  1. Normalize `<url>`: strip trailing `/`; if it does not already end with `.zip`, fetch `<url>/export.zip` via HTTP GET (`requests.get` with `User-Agent: starbash` and bounded timeout; clear `UserHandledError` on HTTP/network failure).
  2. Inspect the zip safely (rejecting path traversal / `..` / absolute paths) and require `.starbash/main.toml` plus at least one `.fit`/`.fits` file. If no FITS files are present (non-fat export), fail cleanly with a `UserHandledError` explaining that this export only contains configuration and cannot be reprocessed.
  3. Determine base target name from `about.toml` (`[about].target.id`) / `main.toml` (`[imported].target`) / URL slug, normalized via `normalize_target_name()`, disambiguating to `<name>_import1`, ... if `<processed_repo>/<name>` already exists.
  4. Unpack `.starbash/*.toml` and the FITS files into `<processed_repo>/<target>/`.
  5. Record `source_url = <url>` in `[imported]` (`main.toml`) and ensure `[about] imported = true` + `[export] fat = true` in `about.toml`.
  6. Preserve `[sessions.citation]` from the unpacked `sessions.toml` (falling back to `ATTRSESS` / `OBSERVER` / `AUTHOR` in the unpacked FITS headers, or prompting only if still missing), then run `Processing.run_import()`.

### Reprocessing imported targets (`sb process auto` / GUI / `sb select target`)

- `Processing.run_all_stages()` discovers imported targets in the `processed` repo (directories containing `.starbash/main.toml` + `.starbash/about.toml` where `about.imported == true` or `main.imported` exists), filtered by `self.sb.selection` (e.g. `sb select target <name>`).
- `sb select target <TAB>` autocompletion and `sb info target` include imported targets alongside DB targets.
- When `sb process auto` processes a selected imported target, it invokes `run_import()` (using the target's existing `.starbash/main.toml` `[imported]` channels, `sessions.toml` `[sessions.citation]`, and `about.toml` `[export].fat` / `imported = true`), so GUI stage/parameter edits and `sb process auto` reprocess imported targets seamlessly.

---

## 12.3 Export support (`export.zip` & `[export].fat`)

### `about.toml` `[export]` and `imported` fields

```toml
[about]
imported = false   # true when created via `sb import --dir/--url`
...

[export]
fat = false        # default true for imported targets, false for locally stacked targets
```

- **Preservation across runs:** `about.toml` and `main.toml` are treated as a persistent pair. `ProcessedTarget._generate_report()` reads existing `[export].fat` and `[about].imported` from `about.toml` (and checks `[imported]` in `main.toml` as fallback) so user edits to `fat` and `imported` survive every subsequent processing run.

### Zip generation during publishing

In `GitHubPublisher.publish()` (`src/starbash/publish/github.py`), generate `targets/<slug>/export.zip` for every target:

- **URL layout:** Written to `site/targets/<slug>/export.zip` so with Jekyll `permalink: pretty`, the target page `https://<owner>.github.io/starbash-public/targets/<slug>/` directly hosts `export.zip` at `<target_url>/export.zip` (matching `sb import --url <target_url>`).
- **Config files included:** `.starbash/main.toml`, `.starbash/about.toml`, and `.starbash/sessions.toml` only (excluding `starbash.log`, `run-log.toml`, and any other non-TOML runtime files).
- **When `[export].fat = true`:** also include only the base FITS files needed for reprocessing from scratch (`stacked*.fits` / `stacked*.fit` in the target root — excluding derived intermediate/output FITS such as `crop_*`, `bk_*`, `bx_*`, `nx_*`, `SHO.fits`, `HOO.fits`, `starless_*`, `starmask_*`, `hms_*`, `merged_*`). This keeps `export.zip` as compact as possible while still supporting full reprocessing via `sb import --url`.
- `collect_site_files()` picks up `targets/<slug>/export.zip` automatically for GitHub upload.

---

## 12.4 Respecting attribution

### 12.4.1 Processing attribution (`about.toml` `[processing.citation]`)

- **Move out of `main.toml`:** Remove `[processing.citation]` from `src/starbash/templates/target/processed/main.toml` (and update `doc/design/processed-toml.md`).
- **Generate in `about.toml`:** Populate `[processing.citation]` inside `ProcessedTarget._generate_report()` (`about.toml`) using [Citation File Format (CFF) 1.2.0](https://github.com/citation-file-format/citation-file-format/blob/main/schema-guide.md) fields, matching `doc/toml/example/processed-repo/example-ngc281.toml`:
  ```toml
  [processing.citation]
  message = "If you use this image please cite it below."
  cff-version = "1.2.0"
  title = "<target id / title>"
  version = "<starbash version>"
  date-released = "<YYYY-MM-DD>"
  url = "<user.website or GitHub Pages target URL>"
  license = "<user.license>"

  [processing.citation.contact]
  email = "<user.email>"

  [[processing.citation.authors]]
  family-names = "..."
  given-names = "..."
  ```
  (Empty/unset fields are omitted rather than written as blank strings.)
- **New user settings & CLI commands (`src/starbash/commands/user.py`):**
  - `sb user website <url>` → writes `user.website` to `user_repo`.
  - `sb user license <license>` → writes `user.license` to `user_repo` (matching existing commented `# license = ...` in `src/starbash/templates/userconfig.toml`; use `license` only).
  - Surface `website` and `license` (optional / skippable) in `sb user setup`, `sb info`, and GUI Settings (`SettingsPage`) / Setup Wizard (`YouPage`).
- **Default `url` fallback:** When `user.website` is unset, check `GitHubCredentialStore().load()` (offline read of stored `credential.login`). If a GitHub login is present, default `url` to:
  `https://<login>.github.io/starbash-public/targets/<slug>/`
  (matching `pages_url_for(login)` + `slugify(target_name)`). If neither `user.website` nor a saved GitHub login is configured, omit `url`.

### 12.4.2 Dataset attribution (`sessions.toml` `[sessions.citation]`)

Credit whoever captured the raw data, using the same CFF 1.2.0 schema under each `[[sessions]]` entry (`[sessions.citation]`):

- **Locally stacked workflows (`stack_*`):**
  - Dataset author is the configured local user (`user.name`, `user.email`, `user.website`, `user.license`).
  - Written into `[sessions.citation]` in `sessions.toml` and stamped onto the stacked FITS files (`stacked*.fits`) as `ATTRSESS` (single CFF object).
- **Imported targets (`sb import --dir` / `sb import --url`):**
  1. If `sessions.toml` already carries `[sessions.citation]` (reprocess or `--url` import), keep it.
  2. Otherwise check input FITS headers for `ATTRSESS` (JSON CFF) first, then standard keys (`OBSERVER`, `AUTHOR`).
  3. If no dataset attribution is found in the FITS headers, prompt via `get_interaction().text(...)` for `name`, `email`, `website`, and `license` (blank entries are omitted; non-interactive/auto-accept skips cleanly without failing).
  4. Persist into `synthetic_sessions` → `[sessions.citation]` in `sessions.toml`.

### 12.4.3 FITS headers (`ATTRSESS`, `ATTRPROC`) and JPEG EXIF (`UserComment`)

- **Packed JSON format:** `json.dumps(citation, separators=(",", ":"), ensure_ascii=True)`.
- **Single-object `ATTRSESS`:** Always use a single CFF JSON object for `ATTRSESS` (even across multi-session targets, assuming one dataset attribution per target).
- **FITS headers (`astropy.io.fits`):**
  - `ATTRSESS`: packed JSON of `[sessions.citation]`, stamped on stacked FITS files (`stacked*.fits`) at stack/import time. (Astropy automatically emits FITS `CONTINUE` cards when values exceed 68 chars and reads them back as one string.)
  - `ATTRPROC`: packed JSON of `[processing.citation]`.
- **JPEG EXIF (`Pillow`, `PIL.Image` + `ExifTags`):**
  - Add `pillow` as a direct dependency in `pyproject.toml` (already installed transitively).
  - Write `b"ASCII\x00\x00\x00" + json_bytes` (or `UNICODE\x00` UTF-16BE if non-ASCII) into `ExifTags.IFD.Exif` / `ExifTags.Base.UserComment` with:
    ```json
    {
      "starbash": { "version": "<starbash_version>" },
      "attribution": {
        "session": { ... },
        "processing": { ... }
      }
    }
    ```
- **Terminal-output stamping (preserving `doit` incremental builds):**
  - After tasks complete for a target, determine the **terminal** processed outputs (output files in the target dir that are **not** `file_dep` inputs of any task in the target's graph — i.e. `.jpg` files and final FITS such as `merged_*.fits`, `broadband.fits`, `SHO.fits`/`HOO.fits` when not further consumed, or any standalone terminal FITS).
  - Stamp `ATTRPROC` (and `ATTRSESS` if not already set) onto terminal FITS files, and write the EXIF `UserComment` JSON onto `.jpg` files. Because intermediate/consumed FITS files (`stacked_*.fits`, `crop_*.fits`, `bk_*.fits`, etc.) are not mutated post-task, `doit` never falsely invalidates downstream `file_dep` checksums on the next run.

### 12.4.4 Published GitHub Pages Markdown (`target.md.jinja`)

Update `GitHubPublisher.publish()` and `src/starbash/templates/report/target.md.jinja`:
- Render **Processing Attribution** (author(s), clickable website link, license, Starbash credit) from `about.toml` `[processing.citation]`.
- Render **Dataset Attribution** (collector author(s), clickable website link, license) from `sessions.toml` `[sessions.citation]` (omitted cleanly if unpopulated).
- Link to `export.zip` (at `export.zip` relative to the target page URL `/targets/<slug>/`), and when `[export].fat = true`, include a pretty reprocess callout:
  > You can reprocess this target as you wish by running:
  > ```
  > starbash import --url <target_page_url>
  > ```

---

## 12.5 Documentation & TOML schema deliverables

- **`.starbash/` TOML schema reference:** Create `doc/toml/processed-target.md` (and link from `doc/toml/guide.md` and `doc/design/processed-toml.md`) documenting every file in `<target>/.starbash/`:
  - `main.toml` (`[repo]`, `[[stages]]`, `[[stages.overrides]]`, `[imported]`)
  - `about.toml` (`[about]` incl. `imported`, `target.*`, `[export]`, `[processing.citation]`)
  - `sessions.toml` (`[[sessions]]`, `[sessions.metadata]`, `[sessions.equipment]`, `[[sessions.frames]]`, `[sessions.masters.*]`, `[sessions.citation]`)
  - `run-log.toml` (`[run]`, `[[run.stage]]`, `[[run.stage.task]]`)
- **Example updates:** Sync `doc/toml/example/processed-repo/example-ngc281.toml` (documenting `[export]`, `[sessions.citation]`, `[processing.citation]` in `about.toml`).
- **Usage docs:** Update `doc/toml/guide.md`, `doc/publish/github.md`, and `README.md` with `sb import --dir`, `sb import --url`, `sb user website`, `sb user license`, `export.zip`, and attribution metadata.

---

## 12.6 Phased implementation sequence

1. **Citation & metadata module (`src/starbash/citation.py` + `src/starbash/fits.py`):** CFF 1.2.0 builders, FITS `ATTRSESS`/`ATTRPROC` read/write, JPEG EXIF `UserComment` read/write, `pyproject.toml` (`pillow` direct dep).
2. **User settings (`sb user website` / `sb user license`):** CLI commands, `sb user setup`, `sb info`, GUI `SettingsPage` / `YouPage`.
3. **Target metadata & attribution pipeline (`ProcessedTarget`, `Processing`, `recipes/osc.py`):** move `[processing.citation]` to `about.toml`, preserve `[export].fat` & `about.imported`, populate `[sessions.citation]`, stamp `ATTRSESS` on stacked FITS and `ATTRPROC`/EXIF `UserComment` on terminal outputs.
4. **Unified import (`--dir` / `--url` into `processed` repo + `sb process auto` / `sb select target`):** update `importing.py`, `processing.py`, `commands/imports.py`, `commands/select.py`, `commands/info.py`; drop `[imports].dirs` registry; disambiguate colliding target names (`<name>_import1`, ...); add HTTP fetch + safe zip extraction + attribution prompt.
5. **Publisher & templates (`GitHubPublisher`, `target.md.jinja`):** build `targets/<slug>/export.zip` (TOMLs + `stacked*.fits` when `fat = true`), render attribution blocks + `starbash import --url` instructions.
6. **Docs & schema + verification:** write `doc/toml/processed-target.md`, update `doc/design/processed-toml.md`, `doc/toml/guide.md`, `doc/publish/github.md`, `doc/toml/example/processed-repo/example-ngc281.toml`, and `README.md`; add unit tests for every component; run `just lint` + `poetry run pytest`.

---

## 12.7 Resolved design decisions (2026-12-07)

### Q1. Unified import & reprocessing behavior
- **Q1a:** Once imported targets live in `<processed_repo>/<target>/`, should `sb process auto` (and the GUI *Process* button) also discover and reprocess targets that have `[imported]` in `.starbash/main.toml` (respecting `sb select target`)?
  - *Answer:* yes.  also the 'sb select target NAME' should work for those targets.  when importing a target if the name clashes with an existing target name change it to use NAME_importN or somesuch
- **Q1b:** Confirm removing the bare positional `sb import <dir>` form and requiring `--dir <dirname>` or `--url <url>`. Should `sb import --list` be removed (since targets now live in the `processed` repo) or kept to list `[imported]` targets?
  - *Answer:* yes remove both of those.  no need to keep [imported] in settings.  but good point: in about.toml add a imported=true flag so we can know that this target started as an import
- **Q1c:** If `<processed_repo>/<target>` already exists when running `sb import --dir` or `sb import --url`, should Starbash error unless `--force` is passed (or treat `--dir` on an existing target as a reprocess)?
  - *Answer:* see above - change the name of the new import slightly to disambiguate

### Q2. Export (`export.zip` & `[export].fat`)
- **Q2a:** `about.toml` is currently regenerated on every processing run by `ProcessedTarget._generate_report()`. Should `_generate_report()` preserve an existing `[export].fat` setting in `about.toml` (defaulting to `true` for imported targets and `false` otherwise), or should `fat` live in `main.toml` (where user edits already persist)?
  - *Answer:* yes it should be preserved.  conceptually about.toml and main.toml are quite similar and should be treated as a pair.  
- **Q2b:** For a **fat** export, should `export.zip` include *all* `*.fit`/`*.fits` files in `<processed_repo>/<target>/` (e.g. `stacked_*.fits`, `crop_*.fits`, `bk_*.fits`, `SHO.fits`, `starless_*.fits`, `merged_*`) or only the base `stacked*.fits` files needed to reprocess from scratch? *(Note: GitHub enforces a **100 MB max blob/file size**; bundling all intermediate/final FITS files in one `export.zip` can easily exceed 100 MB and fail `sb publish github`.)*
  - *Answer:* only those needed for reprocessing
- **Q2c:** Should `.starbash/` inside `export.zip` exclude `starbash.log` and `run-log.toml` (keeping only `main.toml`, `about.toml`, and `sessions.toml`) so local logs/paths are not leaked?
  - *Answer:* yes only keep the toml files in the zip
- **Q2d:** Where in the published site should `export.zip` live? Putting it at `targets/<slug>/export.zip` (matching Jekyll's pretty-permalink target URL `https://<user>.github.io/starbash-public/targets/<slug>/`) makes `<url>/export.zip` match the user-facing page URL directly (versus `assets/targets/<slug>/export.zip`). Which URL layout do you prefer?
  - *Answer:* whichever you prefer

### Q3. User settings & citation schema
- **Q3a:** `templates/userconfig.toml` uses `license` (American spelling), while the draft notes mentioned `sb user website/licence`. Should the command and config key be `sb user license` / `user.license` (with `licence` optionally accepted as a hidden alias)?
  - *Answer:* use only license
- **Q3b:** Should `sb user setup`, `sb info`, and the GUI Settings / Setup Wizard also prompt for / display `website` and `license`?
  - *Answer:* yes - but allow user to skip if they dont want to specify
- **Q3c:** When `user.website` is unset, is reading `GitHubCredentialStore().load().login` (offline, no API call) to synthesize `https://<login>.github.io/starbash-public/targets/<slug>/` acceptable? (And omit `url` when neither `user.website` nor a saved GitHub login is configured?)
  - *Answer:* yes
- **Q3d:** For CFF `authors`, how should a single `user.name` string be mapped (e.g., split `"First Last"` into `given-names` / `family-names` and fall back to `{ name = "..." }` for single/multi-part names), and what default `title` / `message` values do you want?
  - *Answer:* whatever you prefer

### Q4. Attribution stamping & `doit` rebuild semantics
- **Q4a:** `doit` tracks `file_dep` mtime/MD5 in `doit.db`. If a late "add attribution" step modifies every `.fits` file in `<processed_repo>/<target>/` *after* downstream tasks consumed them, `doit` will see those `file_dep` files as dirty on the next run and re-run the entire pipeline from `crop` onward. Two clean options avoid that:
  1. Stamp `ATTRSESS` onto `stacked*.fits` at stack/import time (before `crop`), and stamp `ATTRPROC` (and EXIF `UserComment`) inside `doit_post_process` as each task produces a `processed` `.fits`/`.jpg` (before `doit` snapshots target metadata); **or**
  2. Stamp `ATTRPROC` / EXIF only on terminal/non-dep outputs (`.jpg` and final `merged_*` / `broadband` / `SHO` / `HOO` FITS not consumed by another task).
  Which approach do you prefer?
  - *Answer:* only on terminal outputs
- **Q4b:** If a locally stacked target has multiple sessions (or future mixed contributors), should `ATTRSESS` be a single CFF object when all sessions share the same citation and a JSON array of objects when distinct citations exist (or always a list)?
  - *Answer:* always use just a single object - if there are multiple sessions (for now) assume a max of one attribution needed
- **Q4c:** When `sb import` finds no dataset attribution in input FITS headers, which fields should it prompt the user for (`name`, `email`, `website`, `license`)?
  - *Answer:* all of thosens


