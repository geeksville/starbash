# The pre-run disk warning compares the right bytes against the right drive (issue #37)

Issue [#37](https://github.com/geeksville/starbash/issues/37): with
`STARBASH_CACHE_DIR` pointing at an external drive, starting a run warned

```text
Low disk space: this run may need about 44.7 GB, but only 41.9 GB is free on C:\.
```

though the cache drive (where the work actually happens) had 156 GB free.  The
estimate was also several times the ~7.3 GB the target's cache folder actually held
after a stack-only run.

## Root causes

Two independent faults, both in `src/starbash/plan.py`.

1. **The wrong drive.** `check_disk_space()` measured the cache and the two output
   repos (`processed`, `master`), then compared the *whole* estimate with whichever
   volume had the *least* free space.  Almost all of a run's bytes are cache working
   copies, so an output drive on another (fuller) volume was compared against a
   number that was never going to land there — naming the wrong drive.
2. **Sizing from the wrong frame.** `estimate_run_bytes()` sized every frame of a
   session from the session's *representative* image (the first frame that created
   the session, `image_doc_id`).  A processed product that happens to sit in the raw
   folder can be that representative — a 32-bit RGB stack standing in for 16-bit raw
   sub-frames — so one finished file inflated the whole session.

## Fix

- **Per-volume need.** `_disk_roots()` now returns `(directory, share)`: the cache
  takes the whole working set, the output repos take only the final products
  (`_OUTPUT_SPACE_SHARE`).  Each volume is checked against *its own* share, and
  `_worse_off()` reports the volume a user should hear about — the biggest
  shortfall when any volume is short, else the least free space.
- **Raw frames only.** `estimate_run_bytes()` keeps the cheap path (the
  representative's headers, no file touched) but only when that frame really is a
  raw sub-frame.  A processed/stacked representative — or one whose headers are
  gone — is sized from the session's own raw frames via
  `Starbash.get_session_images()`, the same call the pipeline makes, so the estimate
  counts what the run will actually stack.  The raw/processed test is now one shared
  predicate, `fits.is_processed_frame()`, used by both `plan.py` and
  `Starbash.get_session_images()`.

## Known limitation

The estimate is still an upper bound that assumes a first full run: it does not look
at which doit tasks are already up to date, so re-running only a finished target's
later stages still reports the whole working set.  The warning is advisory, never a
gate (issue #27), and the GUI lets the user continue.

## Tests

`tests/unit/test_plan.py`:

- a short **cache** drive names the cache, checked against the whole estimate;
- an output drive on another volume is only checked against the products, so the
  issue's 44.7 GB need / 41.9 GB output free / 156 GB cache free layout produces
  **no** warning;
- a session whose representative is a processed frame estimates the same as an
  otherwise identical all-raw session (this fails before the fix).

`tests/unit/test_fits.py`: `is_processed_frame()` (HISTORY, STACKCNT, a cube, a raw
frame, an unparsable NAXIS).
