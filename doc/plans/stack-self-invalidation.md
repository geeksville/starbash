# The stack stage invalidated itself, so every run re-stacked

Status: **fixed 2026-12-30.** Found when a second `sb process auto` on an up-to-date target
re-stacked and reprocessed everything downstream instead of skipping it.

## Symptom

After a successful run, running `sb process auto` again re-ran the stack and the whole
downstream chain. `sb process doit list --status` showed exactly one task needing to run -
`stack_single_duo_lbn354` - with every other task `U`.

## Root cause (measured)

Siril's `seqapplyreg` stores the applied registration data **in the sequence it is given**, and
that sequence file is the stack task's `file_dep`. `make_stacked()` ran the whole script -
`register` / `seqapplyreg` / `stack` - in one `siril.run()`, so the stage rewrote its own
dependency *after* writing its outputs. doit compares mtimes, so the dependency ended up newer
than the target and the stage was stale on the very next run; its rewritten outputs then made
everything downstream stale too.

The mtimes on a real target tell the whole story:

| file | mtime |
|---|---|
| `r_Ha_bkg_pp_light_s80_*.fits` (the frames) | 15:06 - never touched |
| `stacked_Ha.fits` (the task's target) | 18:47 |
| `r_Ha_bkg_pp_light_s80_.seq` (its `file_dep`) | **18:57** |

The interrupted run had run the stack's `seqapplyreg` (it wrote `r_r_Ha_bkg_pp_light_s80_.seq`)
and been killed before `stack` - and the input `.seq` was *also* 18:57 while `seqextract`'s own
frames were still 15:06, so `seqextract` had not run: the stack rewrote its own input.

Ruled out along the way, with measurements:

- **Task fingerprints** - building the graph twice and comparing all 24 tasks gave **0
  differences**; `context["parameters"]` is per-stage (`as_obj_for_stage` filters by stage), so a
  recipe change cannot invalidate the stack.
- **The target config** - `main.toml` is correctly *not* rewritten when its content is unchanged
  (the #34 fix), and `_collect_input_files` only returns a stage's *input files*, so
  `about.toml`/`sessions.toml` being rewritten every run (the latter grows by two trailing
  newlines) cannot invalidate anything.

## Fix

`make_stacked()` splits the script at the `stack` command and runs it as two halves, bumping the
sequence's mtime in between (`_age_sequences`), so the manifest always looks older than the
picture it produced. The frames themselves are untouched: the manifest is a derived index, not
the data. The split marker is the one the broadband path already relies on.

## Tests

`tests/unit/test_osc.py` was an empty stub - which is why nothing caught this. It now asserts:

- the sequence is bumped *between* the two halves (fails before the fix: `assert 1 == 2`),
- the frames keep their real mtime,
- the plain `stack_osc` path (`variant is None`) also runs as two halves - basedpyright caught an
  unbound `seqs_to_merge` there, which would have broken every non-duo target.

## Alternatives considered

- **Register a scratch copy** of the sequence so the stage never modifies its input: cleaner in
  principle, but it changes the Siril command sequence in the part of the pipeline with the most
  hard-won comments.
- **Declare the frames as the stage's outputs** so the dependency is the data, not the manifest:
  the "real" fix, but it needs wildcard output support - the recipe itself notes the gap
  ("TBD: is it possible to allow wildcards in this string? so that doit 'clean' operations would
  automatically know all of the output files (including the subframes)").
