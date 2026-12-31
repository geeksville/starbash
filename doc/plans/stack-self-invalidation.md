# The stack stage invalidated itself, so every run re-stacked

Status: **fixed 2026-12-30.** Found when a second `sb process auto` on an up-to-date target
re-stacked and reprocessed everything downstream instead of skipping it.

## Symptom

After a successful run, running `sb process auto` again re-ran the stack and the whole
downstream chain. `sb process doit list --status` showed exactly one task needing to run -
`stack_single_duo_lbn354` - with every other task `U`.

## Root cause (measured)

**The task declared a target that was never produced.** `stack_single_duo.toml` declares
`r_all_ha_.seq` as a job output (deliberately: the comment explains it keeps the registered
sequence alive in the shared process directory for the report stage, and lets doit regenerate it
if it is missing). `make_stacked()` only runs `merge … all_ha` when there are **two or more**
sequences - Siril's `merge` needs two - so for a single-session target nothing ever created that
name. A declared target that does not exist makes doit treat the task as out of date **forever**,
so the stage re-ran on every single run and took everything downstream with it.

Asking doit for the task's own dependency list made it plain:

```
targets:
   MISSING: /home/vscode/.cache/starbash/processing/lbn354/r_all_ha_.seq
   1798687695: .../stacked_Ha.fits
   1798687695: .../stacked_OIII.fits
file_dep:
   1798688246: .../r_Ha_bkg_pp_light_s80_.seq
   1798687669: .../r_OIII_bkg_pp_light_s80_.seq
```

Proven both ways: with that file present and the dependency older than the outputs,
`sb process doit list --status` reports **every** task - including `stack_single_duo_lbn354` -
as `U`.

**A second, real cause: the stage rewrote its own dependency.** Siril's `seqapplyreg` stores the
applied registration data in the sequence it is given, and that sequence file is this task's
`file_dep`. `make_stacked()` ran `register`/`seqapplyreg`/`stack` in one `siril.run()`, so the
stage rewrote its dependency *after* writing its outputs - which would have kept the task stale
even once the missing target was fixed. Measured on a three-frame synthetic sequence: after
`seqapplyreg light`, `light_.seq` has "now" as its mtime; running `stack r_light …` afterwards
leaves it at the *identical* nanosecond (the `stack` command bumps only the applied
`r_light_.seq`). So the fix touches the sequence between the two halves.

Ruled out along the way, with measurements:

- **Task fingerprints** - building the graph twice and comparing all 24 tasks gave **0
  differences**; `context["parameters"]` is per-stage (`as_obj_for_stage` filters by stage), so a
  recipe change cannot invalidate the stack.
- **The target config** - `main.toml` is correctly *not* rewritten when its content is unchanged
  (the #34 fix), and `_collect_input_files` only returns a stage's *input files*, so
  `about.toml`/`sessions.toml` being rewritten every run (the latter grows by two trailing
  newlines) cannot invalidate anything.

## Fix

1. `make_stacked()` copies the applied sequence to the declared name when a single sequence was
   not merged, so the recipe's declaration is honoured and the task can go up to date.
2. It runs the script as two halves, bumping the sequence's mtime in between (`_age_sequences`),
   so the manifest always looks older than the picture it produced. The frames themselves are
   untouched: the manifest is a derived index, not the data. The split marker is the one the
   broadband path already relies on.

## Tests

`tests/unit/test_osc.py` was an empty stub - which is why nothing caught this. It now asserts:

- the sequence is bumped *between* the two halves (fails before the fix: `assert 1 == 2`),
- the frames keep their real mtime,
- the declared `r_all_ha_.seq` is created for a single-sequence target (fails before the fix:
  the file is never written),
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
