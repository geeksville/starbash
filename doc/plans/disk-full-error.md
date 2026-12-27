# A full disk is a message, not a crash (Sentry STARBASH-4K)

Goal: when the machine is out of disk space, tell the user what happened and what
to do about it -- never file it as a software bug and never show them a blank
"Exit".

## Symptom

Sentry **STARBASH-4K** (release 0.3.13, Windows, `op: gui.process`):

```text
sqlite3.OperationalError: disk I/O error
  dbm\sqlite3.py:83  _execute   <- REPLACE INTO Dict (key, value) VALUES (...)
  doit\dependency.py:179  dump
RuntimeError: doit processing failed with exit code 3: disk I/O error
  starbash\processing.py:1146  _run_jobs
```

The run's own log line was just `doit processing failed with exit code 3`. In the
GUI the failure also surfaced as the useless caption **"Failed: Exit"**.

**STARBASH-4J** is the same failure from the other side: the disk filled *while the
run was executing*. StarNet could not write its TIFF (`Cannot write TIFF file` /
`IO error writing tag data`), that task failed, and then doit's own bookkeeping hit
the full disk too — `DbmDB.remove()` from `_handle_task_error` and `DbmDB.dump()`
from `Runner.finish()` both write through `_dbm[...]`. Same exit code 3, same
`RuntimeError`, same "Failed: Exit". The difference that matters here is the *shape*
of the captured error: 4K gets a bare `OperationalError`, 4J a **wrapped** `dbm`
error, which is why `disk_error_cause` walks the chain.

## Root cause

Three separate layers, each hiding the one below it:

1. **doit's dependency DB cannot be written.** It lives in the cache directory
   (`paths.get_user_cache_dir() / "doit.db"`, backend `dbm`) and SQLite reports a
   full disk / unavailable volume as the *string* `disk I/O error`. `dbm.sqlite3`
   re-raises it as a plain `dbm.error` (not an `OSError`).
2. **doit swallows it.** `DoitMain.run()` catches everything, prints it to stderr
   and returns exit code 3. `Processing._run_jobs` only sees the number, and (since
   the STARBASH-4F work) the captured `last_error`; it raised a bare
   `RuntimeError: doit processing failed with exit code 3: disk I/O error`.
3. **`Starbash.__exit__` reports it as a bug and loses the message.** A
   `RuntimeError` is neither an `OSError` nor an `OperationalError`, so
   `remap_expected_errors()` passed it through, `analytics_exception()` filed it as
   a crash, and the exit raised `typer.Exit(code=1)` -- whose `str()` is `""`. The
   CLI prints the message itself, but the GUI's job worker only has `str(exc)`, so
   its error dialog read **"Failed: Exit"**.

## Fix

1. **`src/starbash/exception.py`** -- two additions:
   - `DiskFullError(NonSoftwareError)`: the disk/volume could not accept more
     writes. It is *not* our bug, so `Starbash.__exit__` takes the
     `NonSoftwareError` branch (print the message, no crash report) -- the same
     treatment `OSError`/`OperationalError` already get.
   - `disk_error_cause(exc) -> str | None`: walks `__cause__`/`__context__` and
     returns the first disk/IO-looking message (SQLite's `disk I/O error`,
     `database or disk is full`, `No space left on device`, a bare `OSError`, ...).
     The chain walk is the point: the useful error is always wrapped.
2. **`src/starbash/processing.py::_run_jobs`** -- on any exit code other than 0/1,
   run `disk_error_cause(last_error)` first. A hit raises `DiskFullError` naming the
   cache directory and what to do; anything else keeps today's `RuntimeError`
   (a task-graph conflict is a *bug* -- STARBASH-4F -- and must still be reported).
3. **`src/starbash/app.py`** -- new `UserFacingExit(typer.Exit)` carrying the
   message, plus `_plain_text()` to strip Rich markup for a plain-text dialog.
   `__exit__` raises it instead of a bare `typer.Exit(1)`. Click reads only
   `exit_code` and prints nothing for an `Exit`, so the CLI is unchanged; the GUI's
   `Worker.run` (which reports `str(exc)`) now shows the real message. This fixes
   *every* `NonSoftwareError` in a GUI job (missing repo, OS error, ...), not just
   the disk case.

## Testing

- `tests/unit/test_exception.py::TestDiskFullError` / `TestDiskErrorCause` -- the
  taxonomy, and the wrapped/OSError/unrelated/cyclic chain cases.
- `tests/unit/test_processing.py::TestRunJobsReportsDoitError` -- an exit-3 with an
  `OperationalError("disk I/O error")` cause raises `DiskFullError` (a
  `NonSoftwareError`, cause preserved); **the mid-run STARBASH-4J shape** (a wrapped
  `dbm` error whose context is the `OperationalError`) does too; an unrelated exit-3
  stays a `RuntimeError`.
- `tests/unit/test_app.py::TestStarbashLifecycle` -- `__exit__` raises a
  `UserFacingExit` whose `str()` is the message, with markup stripped, and never
  calls `analytics_exception`.
- `tests/unit/test_gui.py::test_a_disk_full_run_shows_the_message_not_just_exit` --
  end to end through a real `Starbash` + `Worker` + `Page.start_job`: the dialog
  gets "the disk is full", not "Exit". Verified to fail with the old
  `raise typer.Exit(code=1)`.

## Risks / open questions

- **Detection is textual** for the SQLite/dbm case (the exception type carries no
  information). The marker list is deliberately small and specific; a false
  positive only downgrades a message, it cannot hide a failure.
- **The message is a best guess.** A `disk I/O error` is *usually* a full disk but
  can be a dropped network volume or a corrupt DB, so the wording says "full or
  unavailable" and keeps the raw error in parentheses.
- **Not addressed here:** the pre-run disk warning (`ui-fixes-plan.md` §5) is still
  warning-only, and `doit.db` is not moved or recreated on failure. A run that
  fails this way has to be started again by the user once space is freed.
