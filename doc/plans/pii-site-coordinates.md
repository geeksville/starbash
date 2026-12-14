# Round observer site coordinates out of generated FITS files

**Status:** implemented 2026-12-14.

## Goal

Starbash-generated FITS files (e.g. `stacked_Ha.fits`, and final products) copy the
observer's `SITELAT`/`SITELONG` from the source frames. A precise pair pins the
observing location — effectively a home address — so it is PII that leaks whenever a
processed target (a `fat` `export.zip`, a shared output folder) leaves the machine.
Round those two header cards to the nearest whole degree (≈100 km grid) on every FITS
file Starbash writes.

The existing `repo.metadata_blacklist` (`src/starbash/defaults/starbash.toml`) already
drops `SITELAT`/`SITELONG` from reports and the `.starbash/*.toml` session metadata;
this closes the remaining FITS-header hole.

## Approach

1. **`src/starbash/fits.py`** — the single place that knows about FITS headers:
   - `SITE_COORD_KEYS = ("SITELAT", "SITELONG")`.
   - `round_site_coordinates(header, *, decimals=0) -> bool` rounds the cards in an
     astropy `Header` in place, preserving each card's comment, skipping missing /
     non-numeric / already-rounded values, and returning whether anything changed.
   - `sanitize_site_coordinates(file_path, *, decimals=0) -> bool` opens the file in
     `mode="update"` and flushes **only when a value changed**, so the pixel data is
     never rewritten (the header block alone is, and the card width is unchanged).
2. **`src/starbash/doit.py`** — `_sanitize_output_headers(task)` rounds every FITS
   target of a tool action, called from `ToolAction.execute` right after
   `_normalize_declared_outputs` and before `_stamp_task_attribution`. Because it runs
   *inside* the producing task, doit snapshots the already-rounded file: incremental
   builds are unaffected (the same invariant that lets `ATTRSESS` be written onto
   `stacked*.fits`, see `doc/plans/import.md` §12.4.3 / Q4a). It is independent of
   whether a citation is configured, and it covers masters and intermediates as well as
   the published `stacked*.fits` / final products.
3. **`src/starbash/importing.py`** — `copy_channels_to_target` rounds the copied
   `stacked_<CH>.fits`. An imported stack carries *another* observer's coordinates and
   is exactly the payload of a `fat` export, so it is scrubbed on the way in (the user's
   original source file is never touched).

## Decisions

- **Nearest whole degree** (the reporter's suggestion). `decimals` is a parameter so a
  finer or coarser grid is a one-line change; nothing is configurable today.
- **Every generated FITS**, not just `stacked*.fits`: the cheapest correct mental model
  is "Starbash never writes your exact observing coordinates into a header it creates".
  No recipe reads `SITELAT`/`SITELONG` (checked in `starbash-recipes`), so rounding is
  behaviour-neutral downstream.
- **Best-effort**: a file that cannot be rewritten is logged and skipped, never failing
  the run.
- **Not applied to source frames**: only task targets (Starbash outputs) and imported
  copies are touched.

## Testing

`tests/unit/test_site_coordinates.py`: header rounding + comment preservation,
no-op paths (missing / non-numeric / already rounded), decimal precision, file rewrite
with pixel data intact, `_sanitize_output_headers` over FITS + non-FITS + missing
targets, and the `copy_channels_to_target` import path leaving the source untouched.
