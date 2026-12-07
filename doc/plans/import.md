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
- **Reprocess.** Re-running `sb import <dir>` on a dir that already has
  `.starbash/` is a reprocess: it re-verifies the canonical files, then lets the
  ordinary doit up-to-date machinery skip whatever hasn't changed (`--force`
  rebuilds everything, as elsewhere).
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
read headers: `start=end=DATE-OBS`, `filter=HaOiii/SiiOiii`, `imagetyp="light"`,
`object=OBJECT`, `num_images=1`, `exptime=EXPTIME`, `telescop/instrument`,
plus `metadata` carrying the rest). These rows feed **reporting only** —
`self.p.sessions` stays `[]` for the pipeline itself, so no `light_*` stage
schedules a task and nothing queries the DB. One cosmetic gap: `frames` lists in
`sessions.toml` stay empty (no `get_session_images` rows exist); acceptable for
v1, noted in §10.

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

# plan: import stage 2 (I2)

main goals of this plan:
* add export support (by generating zip files in the published github repo)
* respecting attribution - by importing attribution data and marking generated fits/jpg/html with attribution info
* cleanup import model - by making 'import --dir xxx' or 'import --url xxx' required usage
* populate [processing.citation]  in about.toml instead of main.toml

more details follow - try to reword this i2 plan to be through and call out questions that should be answered before implementation. during implementation it is important to update  documentation on usage and document the toml schema of the files in .starbash target dirs.

## add export support

we now want to add export support.  when publishing to github (or any other eventual publish target) - we generate a directory of markdown/html/jpg files for each target.  we now want to add a 'export.zip' file in that directory.

some exports are 'fat' - containing all fits files from the processed target (enough so that someone who had this zip file could reprocess if necessary).  non fat exports only have the .starbash dir.  propose how to control this via a bool.  perhaps: in about.toml add an [export] node.  with a bool 'fat'.  if populated and true, do fat exports for this target.  

when importing targets and generating about.toml default fat as true.  otherwise default false

that zip file should contain at least:
* .starbash - a directory of our toml config files for that target

if fat it should also contain:
* all the fits files from that processed target dir

## respect attribution

* when publishing to github have the templates include pretty markdown for processing and dataset attribution - with links if possible

### processing attribution

* when processing generate [processing.citation] in about.toml (not in main.toml - that was a mistake) based on the configured user info see @/doc/toml/example/processed-repo/example-ngc281.toml for example and link to the standards doc
* add 'sb user website/licence' commands (similar to sb user email) to allow populating those user settings.  use this info in the processing citation
* if the user has not set a website url, default to using the github publish url (if configured) would be used for that particular target. example: [dhttps://geeksville.github.io/starbash-public/targets/ic-1318b](https://geeksville.github.io/starbash-public/targets/ic-1318b/)
* late in the processing for a target add a 'add attribution' operation that iterates through all fits and jpg files in the processed directory and adds ATTRPROC metadata.

### dataset attribution

we also want to credit whoever collected the raw images.

* in the case of stacks generated locally by stack_* workflows - the attribution is the configured local user. add this data to [sessions.citation] in sessions.toml per the example provided.  also add this data to the stacked fits files as a ATTRSESS header.
* in the dase of fits files that came in via 'import --dir/--url' try to look for metadata in the fits headers on any of the input files. if not found prompt the user to enter it (if the user provides an empty entry for a field don't populate it).  add this data to [sessions.citation] in sessions.toml per the example provided.

### new metadata

ATTRSESS and ATTRPROC is the packed json representation of [sessions.citation] and [processing.citation].  added as fits headers whenever possible.  

for jpg files we add a single JSON UserComment exif header.  that json should be approximately { starbash = { version = x }, attribution = { session = ATTRSESS, processing = ATTRPROC }}

## cleanup import model

we currently treat 'imported' targets as kinda different from targets based on locally stacked data.  can we treat them more uniformly?  ie: during the initial import create a new directory in the processed repo.  that would allow imported targets to be reprocessed/published via our existing user flows.  no need for a special persisted list of imported targets.  thoughts on this?

also i think we should change 'sb import <dirname>':
* to 'sb import --dir <dirname>'.  this version of import looks in the specified dir for fits files for an import
* 'sb import --url xxx' tries to do an http get of xxx/export.zip (ie to fetch an exported target from someone else).  the contents of that zio (if it is fat) can be used to create a new imported target on the local machine.  btw when generating the github markdown for a 'fat' target include pretty verbage saying approximately 'you can reprocess this target as you wish by running 'starbash import --url xxx'
