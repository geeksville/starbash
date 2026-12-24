# Plan: GUI feedback fixes (issue #27) — options before the first run, a run preview, a disk check

> **Status:** **Implemented 2026-12-24** (Phases A–E). This file records my
> assessment of the three suggestions in
> [geeksville/starbash#27](https://github.com/geeksville/starbash/issues/27)
> (reported by `threeeyedtoad`, found by M.J. Johnson) plus the general work any of
> them implies, and §10 is the implementation record. The screen *designs* live in
> `doc/plans/gui.md` §5.5 and `targets-selection-sync.md`.
>
> **Implementation status (2026-12-24):** Phases A–E are built and tested — the
> run caption, the pre-run disk warning, the core planning API, listing + planning
> unprocessed targets on the Targets screen, and the Sessions page writing the
> selection back (*Use as selection* / *Process only this session*). See §10.

## 0. The three proposals, and my read on them

| # | Proposal | My assessment | Size | Depends on |
|---|---|---|---|---|
| 1 | List **indexed but unprocessed** targets on Targets, with the stages/defaults that would apply, so options can be set before the first run | Worth doing, and mostly plumbing — the core already builds a target's task graph (and writes its config) *without running anything*. Needs a new **planning API** and a better "is this processed?" test. | Large | §2 |
| 2 | **Show what is about to run** beside the button, e.g. `Will process: m42 (1 session, 139 frames)`; a *Process this session* affordance on Sessions | **Do this first.** Cheapest, fixes a genuine mental-model bug, needs almost no new core code. | Small | — |
| 3 | **Estimate the disk space** a run needs and warn if there isn't enough | Worth doing, but as a **warning** from an honest heuristic, never a gate. Independent of 1/2 (a rough estimate needs no plan; a good one does). | Medium | §2 (for accuracy) |

The common thread: **the GUI never tells the user what the current selection
resolves to.** Proposal 2 wants it on the Processing screen; proposal 1 wants it on
the Targets screen *before any run has written a config*; proposal 3 wants a numeric
version of it (frames → bytes). One core "plan the selection" capability answers all
three, so I would build that first (§2) and hang the rest off it.

A note on the issue text: proposal 3 says "`#ISSUE_NUMBER` made this worse", which is
a template placeholder that did not expand — it almost certainly means
[#26](https://github.com/geeksville/starbash/issues/26), the runaway-cache bug fixed
in `doc/plans/windows-cache-reindex.md`. That fix already lowers the *baseline* disk
use a lot (every run used to stack its own earlier work copies), so the estimate in
§5 should be computed from the **selected frames**, never from whatever is already in
the cache.

## 1. How the GUI decides what to run today (shared context)

- There is **one selection model**: `Selection` (`src/starbash/selection.py`),
  persisted in the user config and read by `sb search_session()`. It holds targets,
  telescopes, filters, image types and a date range — **not session ids**.
- `Processing.run_all_stages()` (`src/starbash/processing.py`) calls
  `self.sb.search_session()`, groups those sessions by `OBJECT`, and processes one
  target at a time. The GUI's *Run auto pipeline* button
  (`ui/qt/pages/processing.py::start_run` → `jobs.py::process_job`) builds its **own**
  `Starbash` on a worker thread and calls exactly that — so the run follows the
  persisted selection, not anything the page holds.
- The **Targets** page already edits that selection: its highlighted rows *are*
  `Selection.targets` (`targets-selection-sync.md`). The **Sessions** page does not —
  its row highlight only drives the frame table and preview
  (`ui/qt/pages/sessions.py::_on_session_selected`). That is the mismatch behind
  proposal 2: the user highlights a session, walks to Processing, and the run
  processes the whole selection (all 8 sessions when no filter is set).
- The core **already has a "build the graph, run nothing" path**: `run_all_stages()`
  phase 2 (preflight) builds every target's tasks and *writes its config*, and
  `Processing.build_all_tasks()` exists for `sb process doit graph/list/info`. A
  preview/plan is essentially that phase exposed to a caller.

## 2. The piece all three share: a planning API in the core

New capability in `src/starbash/processing.py` (or a small new
`src/starbash/plan.py` that `Processing` delegates to):

```python
@dataclass
class TargetPlan:
    target: str                       # normalized name
    sessions: int                     # light sessions that would be processed
    frames: int                       # summed num_images
    processed: bool                   # has real output already
    stages: list[str]                 # stage names the recipe selection produced
    estimated_bytes: int | None       # §5, when computable

def plan_selection(self) -> list[TargetPlan]: ...
```

Implementation notes:

- Reuse the preflight path (`_create_tasks(sessions, [target])`) so the plan is the
  *same* graph a run would execute — never a second, drifting model. The plan must
  **run no tool**; preflight already guarantees that.
- `plan_selection()` must be **cheap enough for a list**: the target list and the
  session/frame counts come straight from `sb.search_session()` (a plain SQLite
  read), and only the *stages* need the graph. So split it: a cheap
  `summarise_selection()` (counts only) for the list and the Processing caption, and
  a per-target `plan_target()` for the explorer (proposal 1), called on demand.
- Planning is **not free** (recipe selection + master scoring + resolving inputs), so
  it belongs on a worker: `workers.run_async()` with a `BusyIndicator`, exactly like
  the existing async `sessions.toml` load in `TargetsPage` (`_request_sessions`).
  Anything off the GUI thread must build its own `Starbash`/SQLite connection, per
  the threading rule in `AGENTS.md`.
- **Side effect to design around.** Building a target's tasks constructs its
  `ProcessedTarget`, which creates the processed dir and writes
  `.starbash/{main,about,sessions}.toml`. That is fine (a run does it anyway) **but**
  `services.load_targets()` currently calls a target "processed" when
  `.starbash/main.toml` exists — so a merely *planned* target would instantly appear
  as processed. Proposal 1 therefore needs an explicit "planned, not yet run" marker
  (e.g. `[about].generated_at` missing, or a dedicated flag written by the planner)
  rather than the file's mere existence.

## 3. Proposal 1 — set options before a target's first run

**What the user wants.** Today Targets lists only targets that already have a
`.starbash/main.toml` under the processed repo, so changing a crop or palette
setting means running the whole pipeline once first (stacking included). They want
indexed-but-unprocessed targets listed too, showing the stages and defaults that
would apply.

**My read.** This is the right feature and the data model already supports it: a
target's options *are* `.starbash/main.toml`, and the planner can produce that file
without stacking. It also quietly delivers the long-deferred "Reprocess target"
affordance (`gui.md` §5.5 / §10 Phase 5 lists it as not added).

**Approach.**

1. **Enumerate candidates** — new `services.load_targets()` that merges
   (a) DB targets (`search_session()` → normalized `OBJECT`) with (b) the processed
   dirs it already scans, tagging each row `processed: bool`. The Targets table gains
   a subtle marker (e.g. a dim *not yet processed* suffix or a second narrow column).
   Keep the list a **picker over `Selection.targets`** exactly as now.
2. **Plan on selection** — highlighting an unprocessed target runs `plan_target()`
   (worker + busy arc), which writes its `.starbash/*` and returns the `StageOption`
   list. The explorer then behaves *identically* to a processed target, because it is
   the same `ProcessedTarget`/`stage_options()` path.
3. **Save = write the config** — `save_stage_options()` already writes
   `.starbash/main.toml`; a first run then honours the overrides because
   `_init_from_toml()` reads them. No new persistence format, no new CLI flag.
4. **Graceful degradation** — for a target whose masters don't exist yet the
   `Sessions` group is simply empty (the master candidates can't be scored); the
   `Stages` group still works. Planning must never raise for a missing master — the
   planner should swallow the same `NotEnoughFilesError`/`NoPriorTaskException` the
   run tolerates and return what it can.

**Risks / open questions.**

- Planning *creates the processed target directory*. If we mark it explicitly
  (§2) this is harmless, but it does mean the Targets screen can leave empty target
  dirs behind. Acceptable, but worth stating in the UI copy ("options saved; nothing
  stacked yet").
- Recipe selection can differ from what the user later runs if new frames are added
  between planning and the run (the run re-indexes first). The plan is a *preview*,
  not a promise.
- Imported targets and name normalization (`normalize_target_name`) must be handled
  the same way `run_all_stages()` handles them.

## 4. Proposal 2 — show what is about to run

**What the user wants.** On Sessions, clicking a row highlights it but does not
select it for processing; with one row highlighted and no filter active, *Run auto
pipeline* would have processed all 8 sessions. They want a summary beside the button
(`Will process: m42 (1 session, 139 frames)`), and ideally a *Process this session*
button on Sessions.

**My read — do this first.** It is the smallest change with the largest
correctness gain: it turns an invisible consequence of the selection into a visible
sentence, and it needs no new processing machinery. It also directly de-risks the
other two (the same summary is what proposal 1 shows per target and what proposal 3
turns into bytes).

**Approach.**

1. **The caption.** `summarise_selection(sb) -> str` in the core (or in
   `ui/qt/services.py` if we want it GUI-only) turning the current selection into
   `m42 (1 session, 139 frames), ngc7822 (3 sessions, 512 frames)` — or
   `Nothing selected.` / `All 12 targets.` The Processing page renders it beside the
   *Run auto pipeline* button and recomputes it in `refresh()` (the main window
   already calls `refresh()` on every page switch, so walking from Sessions to
   Processing shows the current truth).
2. **Make it honest about staleness.** The run re-indexes *before* planning, so the
   summary can under-count frames added since the last index. Either say so
   (`… 139 frames indexed`) or re-index on demand; do not silently imply exactness.
3. **Empty selection.** When the selection resolves to nothing, disable the run
   button with a caption explaining why ("No sessions match the current selection —
   adjust the filters on Sessions"). Today the button is always enabled.
4. **A large-run confirm.** With more than N sessions (a preference), confirm before
   starting: `About to process 8 sessions across 5 targets — continue?` This is the
   same insight as proposal 3 (the user should see the scale before committing) and
   fits naturally in the same dialog.

**"Process this session".** My recommendation is **not** to add a second scoping
concept. The architecture has exactly one selection model, and the Targets page
already proves the pattern: *the highlight is the selection*
(`targets-selection-sync.md`). So the Sessions page should gain the same write-back:

- Selecting a session offers **Use as selection** (and, as the issue asks, a
  **Process this session** button). Both write `Selection` — targets = that session's
  target, date range = that night, filters/image types = that session's — via the
  existing `Selection` setters, then *Process* simply runs the normal pipeline (or
  navigates to Processing so the new caption shows what it will do).
- **Important semantic caveat to surface in the UI:** narrowing the selection to one
  night changes what a stack *means*. Multi-session stacking is the default and the
  point of the tool (`projectbrief.md` goal 3); "process this session" is a different
  intent, not just a narrower run. The button should say so, or be labelled
  "Process only this session", so a user does not accidentally lose their
  multi-night integration.
- A session's identity includes date+filter+imagetyp+telescop, and `Selection` can
  express all of those, so this is expressible without new schema.

## 5. Proposal 3 — check disk space before running

**What the user wants.** A run can fill the disk partway through stacking. They want
the space needed estimated from the frame count and size, and a warning when there
isn't enough free.

**My read.** Worth doing, but the honest framing is **an order-of-magnitude guard,
not a prediction**. Starbash cannot know the final size of a stack in advance (it
depends on the recipe, drizzle, bit depth, and how many intermediates are kept), so
the value must be presented as "roughly N GB needed, M GB free" with a clear
*estimated* label. A hard block would be worse than the disease — the user may know
better than the heuristic.

**Where the numbers come from.**

- **Input size (exact, cheap):** the DB already stores each frame's headers as JSON,
  so `NAXIS1 × NAXIS2 × |BITPIX|/8 × NAXIS3` per light frame gives its bytes without
  touching the file. If a `config.fits-whitelist` has dropped those keys, fall back
  to `os.path.getsize()` on the indexed path (still one stat per frame).
- **Multiplier (heuristic):** work copies + registration + intermediate stacks +
  masters. The processing cache holds calibrated/registered copies of every light
  (`~1×` the input each), so a defensible first cut is a small constant multiple of
  the input (the work copies dominate) plus the final products. Make it **one named
  constant with a comment**, and let a `preferences` value override it.
- **Free space:** `shutil.disk_usage()` of the three directories that will grow — the
  cache dir (`paths.get_user_cache_dir()`, where the work copies live), the processed
  repo, and the master repo. They can be on different volumes, so check each.

**Where the check runs.**

- **In the core, at preflight** — after planning, `run_all_stages()` knows the task
  graph and therefore the real input set. Publish a new `EVENT_DISK_WARNING`
  (`{needed, free, path}`) so **both** front ends show it: the CLI's run view and the
  GUI's Processing caption/dialog. This keeps the core display-free (the
  `cli-live-display.md` rule) and gives `sb process auto` the same warning.
- **In the GUI, before starting** — a cheap `estimate_run_bytes(sb)` from the
  selection alone lets the Processing page warn *before* the user commits, which is
  what the issue asks for. This is the same summary as §4, with bytes instead of a
  sentence.
- **Never block.** Warn, and let the run proceed; the only hard failure should remain
  the OS's own ENOSPC, which `remap_expected_errors()` already turns into a clean
  message.

**Interaction with #26.** Before `windows-cache-reindex.md` every run re-indexed and
re-stacked its own work copies, so disk use grew without bound — that was a *bug*,
not a normal cost. With it fixed, the estimate above is the honest baseline.

## 6. General fixes needed if we do any of them

These are the cross-cutting items; each is needed by more than one proposal.

1. **A selection→plan summary in the core.** `summarise_selection(sb)` (counts) and
   `plan_target(sb, target)` (stages) are the shared substrate for §4, §3 and §5.
   Put them behind one small module so the GUI and the CLI both use them, and keep
   them **display-free** (they return data; the front ends render it).
2. **A real "processed" test.** `services.load_targets()` equates "processed" with
   "has `.starbash/main.toml`", which a *planner* would satisfy. Add an explicit
   signal — `[about].generated_at` exists, or a dedicated flag the planner writes —
   and use it in `load_targets()` and anywhere else that asks "has this target been
   run?".
3. **The Sessions page joins the selection model.** Today only Targets writes
   `Selection`. Giving Sessions the same write-back (Use as selection / Process this
   session) removes the exact confusion in proposal 2 and makes the two pages agree
   by construction, as `targets-selection-sync.md` already achieved for Targets.
4. **Terminology and copy.** "Highlight" (a Qt row) vs "selection" (`sb select`) are
   different things; the GUI should say *selection* only for the latter, and every
   destructive/large action should name what it will act on. Add a short glossary to
   `gui.md` §5.
5. **Threading.** Planning and byte-estimating must run off the GUI thread with a
   `BusyIndicator`, and any worker must build its **own** `Starbash` (own SQLite
   connection) — the rule in `AGENTS.md`. The existing async `sessions.toml` load in
   `TargetsPage` is the pattern to copy.
6. **A preference for the estimate/confirm.** `preferences.py` already hosts
   `reindex.auto`; the disk multiplier and the "confirm above N sessions" threshold
   belong there too, with the GUI Settings page exposing them (`ui/qt/pages/settings.py`).

## 7. Suggested sequencing

1. **Phase A — the caption (proposal 2).** `summarise_selection()` + the Processing
   caption + the disabled/empty state. Ships value on its own; no core processing
   change; easy to test.
2. **Phase B — the disk guard (proposal 3).** `estimate_run_bytes()` + the pre-run
   GUI warning + the preflight `EVENT_DISK_WARNING` (CLI parity). Independent of
   Phase C.
3. **Phase C — the planning API (§2).** `TargetPlan` / `plan_target()`, the
   "processed vs planned" marker, and the graceful-degradation rules. This is the
   only genuinely new core capability.
4. **Phase D — options before the first run (proposal 1).** The upgraded
   `load_targets()`, the planned-target marker in the table, and on-demand planning
   wired into the Targets explorer (worker + busy arc).
5. **Phase E — Sessions write-back (proposal 2, second half).** *Use as selection* /
   *Process only this session*, with the multi-session caveat in the copy.
6. **Phase F — docs + memory bank.** Update `gui.md` §5.5/§10, this file's status,
   and `.clinerules/memory-bank/{activeContext,progress}.md`.

A, B and E can each land independently. C gates D, and improves B's accuracy.

## 8. Testing strategy

- **Core (no Qt, no tools).** `summarise_selection()` / `plan_target()` /
  `estimate_run_bytes()` are pure-ish functions over a real (test) DB — assert on
  the *numbers* (target/session/frame counts, a byte estimate within a stated band),
  never on a hard-coded multiplier constant. Planning a target must be asserted to
  run **no tool** (the existing `build_all_tasks()` tests are the model).
- **"Processed vs planned".** A test that plans a target and then asserts
  `load_targets()` still reports it as *not yet processed* — this is the regression
  that keeps Phase C honest.
- **GUI (`gui` marker, `QT_QPA_PLATFORM=offscreen`).** The caption text for a
  filtered selection, the disabled state for an empty one, the confirm dialog above
  the threshold, and the Sessions write-back landing in `Selection`. Follow
  `tests/unit/test_targets_page.py`'s existing patterns (including the
  `_settle_sessions` async-load helper).
- **Gates.** `just lint` (format + `ruff check` + `basedpyright`) then
  `poetry run pytest -q`; re-run after lint if it reformatted.

## 9. Decisions (resolved 2026-12-24)

1. **"Process this session" semantics** — **decided:** explicitly single-session;
   the button is labelled so the user knows it is *not* the normal multi-night stack.
2. **Is writing `.starbash/*` for an unprocessed target acceptable?** — **decided by
   the user:** yes, it is fine to create the `.starbash` dirs for a not-yet-processed
   target. (So proposal 1 plans by materializing the config, and we still need the
   "planned vs processed" marker so the list stays honest.)
3. **Disk estimate: warn or gate?** — **decided by the user:** just warn.
4. **How exact must the pre-run summary be?** — **decided:** instant, from the current
   index, with "indexed" in the wording.
5. **Scope of proposal 1** — **decided:** always show planned targets in the list
   (no "show unprocessed" toggle).


## 10. Implementation status (2026-12-24)

**Built (Phases A–E).** `just lint` clean, full unit suite green.

- **New core module `src/starbash/plan.py`** — display-free answers to "what would a
  run do?":
  - `summarise_selection(sb)` → `SelectionSummary` (per-target session/frame counts
    and the `describe()` one-liner). Mirrors `run_all_stages`: light sessions only,
    sessions with no `OBJECT` skipped, names normalised.
  - `estimate_run_bytes(sb)` (from the stored `NAXIS`/`BITPIX` headers, no file I/O,
    × a documented multiplier), `check_disk_space`, `disk_warning`, `DiskEstimate`.
  - `TargetPlan` — the *light* half of the planning API (no `doit` import).
- **`Processing.plan_target(sb, target)`** (in `processing.py`, where the graph
  builder lives — keeping `plan.py` free of `doit` and so free of an import cycle)
  builds a target's preflight graph and returns its `TargetPlan`. A new
  `Processing.planning` flag makes `ProcessedTarget.close()` skip
  `_generate_report()`, so a *plan* never stamps `about.generated_at` — which is
  exactly what `ProcessedTarget.has_run` keys on.
- **`ProcessedTarget.has_run`** — the "processed, not merely planned" marker.
- **`services.load_targets`** now merges the processed repo's directories with every
  *indexed* target, tagging each row `processed` and giving it a `label`
  (`m42 (not yet processed)`); `TARGET_COLUMNS` shows that label.
- **Targets page** plans an unprocessed target off the GUI thread (its own
  `Starbash`, busy arc) and then loads its options through the ordinary
  `stage_options()` path — so a first run honours anything the user set.
- **GUI + CLI disk warning**: `EVENT_DISK_WARNING` is published at preflight
  (warning only, never a gate); the Processing page confirms before starting a run
  that looks too big, and both CLI handlers print the line.
- **Tests**: `tests/unit/test_plan.py` (summaries, estimates, disk checks, the
  warning event, `plan_target`, the planned-vs-processed marker) and new
  Processing/Targets/Sessions page tests.

**Phase E — the Sessions write-back.** `services.select_session(sb, session)` writes
the one `Selection` the CLI writes (target + night + filter + image type + rig), so
"process this session" needed no second scoping concept.  The Sessions page gains
**Use as selection** (narrows the selection, re-reads just the filter panel so the
write is visible without dropping the row highlight) and **Process only this
session…**, which confirms first — the prompt says outright that this is a
*single-night* stack, not the usual multi-session one — then narrows and emits a new
`processRequested` signal.  `MainWindow` connects that generically (like
`contextChanged`) and routes it to `ProcessingPage.start_run()`, the same path the
wizard's *Process all my targets* uses — deliberately not a second way to launch a
run.

**Large-run confirm (§4.4).** Built to the user's decision: the Processing page asks
before starting a run **only above 50 sessions** (`process.confirm_above_sessions`,
`preferences.DEFAULT_CONFIRM_ABOVE_SESSIONS`).  A small run is quick, so interrupting
it to ask is friction; a big one can take hours.  `0` turns the prompt off, and the
Settings page exposes the threshold (a spinbox reading *Never ask* at 0).

**Deviations from the plan above.** `plan_target()` ended up in `processing.py`, not
`plan.py` (the import-cycle note above). `estimate_run_bytes` has no
`disk.space_multiplier` preference yet (the constant is documented and central).
`load_targets` gained the `processed`/`label` keys rather than a second table column.

**Not done from §6.** The `disk.space_multiplier` preference (the constant is
documented and central), and the `gui.md` §5 glossary.


