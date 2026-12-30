# An unreachable cache folder must not make *Run* a silent no-op (issue #36)

Issue [#36](https://github.com/geeksville/starbash/issues/36), on Windows with
`STARBASH_CACHE_DIR` on an external drive: with the drive unplugged, clicking **Run auto
pipeline** did nothing at all — no message, so the button looked broken. Plugging the drive
back in "fixed" it.

## Root cause

`ProcessingPage.start_run()` (`ui/qt/pages/processing.py`) asks `disk_warning(self.sb)` for the
pre-run disk check. That reaches `plan._disk_roots()` → `paths.get_user_cache_dir()`, whose
`os.makedirs(..., exist_ok=True)` raises when the folder cannot be created (the drive letter is
gone, the path is a dangling symlink, the parent is a file, permissions…). *Nothing caught
it*: the exception escaped the Qt slot, PySide printed it to a console a GUI user does not
have, and the page never changed. `Processing._publish_disk_warning()` wraps the same call in
`try/except`, which is why only the button was affected.

Two separate faults, so two fixes:

1. **A bare `OSError` is a useless message** — and the run genuinely cannot work without its
   cache, so "skip the disk check and carry on" is not enough (the issue says so too).
2. **A click must never die silently** — the same class of bug applies to any other exception
   raised by the pre-run work.

## Fix

- **`paths.py`**: one shared `_ensure_dir(path, what)` used by all four user-directory getters
  wraps `os.makedirs` and re-raises `FilesystemUnavailableError` — the taxonomy that already
  exists for "the filesystem let us down" — with an `operation` that names the folder, e.g.
  *"The filesystem became unavailable while creating the cache folder `/gone/cache`. Check that
  the drive is connected (and it is not out of space), then retry."* The CLI gets the same
  message through its existing `NonSoftwareError` handling (`UserFacingExit`), and a GUI job
  reports it through `Worker.run` → the page caption.
- **`ProcessingPage.start_run()`**: the pre-run work is guarded; a failure is logged (with the
  traceback, like `Worker.run`), shown with `Page.show_error` (the convention `start_job`
  already uses), put in the caption, and the run is **not** started — a run that cannot reach
  its cache cannot work.

Rejected: making only `disk_warning()` swallow the error. That hides a genuine "your cache is
unreachable" from the user, and the run would then fail later with the same message it could
have shown immediately.

## Tests

`tests/unit/test_paths.py` (new): each getter, given a folder it cannot create (its parent is a
file), raises `FilesystemUnavailableError` naming that folder — a parametrised test, since the
helper is shared. Before the fix a bare `NotADirectoryError` escaped.

`tests/unit/test_gui.py`: clicking *Run* when the pre-run check fails reports the reason
(`show_error` + caption) and starts nothing — with the old page the click was a silent no-op.

## Known limitation

The page still only tells the user *after* they click: it does not proactively warn on
`refresh()` that the cache folder is unreachable (the way it shows a low-disk warning). A
"cache unreachable" banner would be the next step if users want it early.

