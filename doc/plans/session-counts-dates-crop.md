# Raw/finished frame counts, honest session dates, and off-centre crops (issue #38)

## Goal

Three small improvements from a user's recent runs, all in one release: count raw and finished
frames separately on **Sessions**, show a session's real (local) start so two evenings can never
look like the same night, and let `crop` be pushed off-centre.

## The three items

### 1. Raw and finished frames were counted together

Reported: two nights of the Pacman Nebula showed 340 and 668 frames, when 318 and 667 were raw.
Starbash's pipeline already refuses to *consume* a processed file as a light frame
(`fits.is_processed_frame()`, applied by `Starbash.get_session_images(processed_ok=False)`), but
the session row's `num_images` is an index-time aggregate — every indexed light frame of that
target, finished stacks included — and the Sessions table printed it verbatim.

**Fix.** One shared counter, `Starbash.session_frame_counts(session)` → `(raw, finished)`, built
on the same query and the same predicate the pipeline uses, so what the page reports and what a
run stacks cannot drift apart. `load_sessions()` puts `raw_frames`/`finished_frames` in each row
(plain data), and the *Frames* column renders them (`Column.row_fmt`, which sees the whole row).

### 2. Session dates did not match the evening they were shot

Reported: sessions from December 21 and 22 both read `2026-12-22`. The `start` column printed the
stored ISO timestamp verbatim, so a UTC time late in the evening reads as the *next* day — and two
different nights can print identically.

**Fix.** `to_local_datetime()` (a shared helper beside `to_shortdate`) and a *Start* column that
shows `YYYY-MM-DD HH:MM` in the observer's local time. The date and the time are shown together,
so a session can always be told apart from its neighbour, and the date is the one the user lived
through rather than the UTC rollover. `to_shortdate()` itself is deliberately left alone: its value
ends up in output *filenames* (`context["date"]`), so changing it would rename products and redo
work on every incremental run.

### 3. Crops were always centred

Reported: with two nights aimed slightly differently, the object and the cleanest part of the stack
can sit off-centre, and `crop` always keeps the middle.

**Fix.** `crop_rectangle()` gains `offset_x`/`offset_y` (pixels, signed, clamped so the crop stays
inside the image) and `crop_files()` passes them through. The `crop` stage grows two new
parameters, `offset_x` and `offset_y`, both defaulting to 0 — i.e. today's behaviour — so existing
targets are unchanged until someone asks for an offset.

## Files

- `src/starbash/app.py` — `session_frame_counts()`.
- `src/starbash/__init__.py` — `to_local_datetime()`.
- `src/starbash/ui/qt/models.py` — `Column.row_fmt`, the *Start* formatter, the *Frames* column.
- `src/starbash/ui/qt/services.py` — `load_sessions()` carries the counts.
- `src/starbash/recipes/crop.py` — `crop_rectangle(offset_x=, offset_y=)`, `crop_files(...)`.
- `starbash-recipes/common/crop.toml` — the two new parameters (submodule: needs a push + tag).
- Tests: `tests/unit/test_app.py`, `tests/unit/test_crop.py`, `tests/unit/test_targets_page.py`
  or `tests/unit/test_gui.py` for the columns.

## Design notes / rejected alternatives

- **Storing a processed count on the session row** (a new column + migration) would make the count
  cheap to read but freeze the predicate at index time: a re-index would be needed whenever the
  rule for "looks processed" changes, and the database would carry a second, older definition.
  Counting on demand reuses one predicate and one query.
- **Reusing `to_shortdate` for the display** would have dragged output filenames along with it.
- **Offsets as percentages** would need the source dimensions to mean anything; pixels are what the
  crop maths already works in, and the size parameters accept either.

## Not done

- The *dashboard* headline totals still sum `num_images` (they answer "how much did I shoot", where
  a finished stack is arguably also a file that exists). Changing them is a separate decision.
- The CLI's session tables are left as they are; the shared helper makes it a small follow-up.
