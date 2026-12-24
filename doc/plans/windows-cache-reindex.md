# Windows: the cache directory was re-indexed as light frames (issue #26)

Goal: stop `sb repo reindex` (and therefore the automatic pre-run re-index) from
indexing Starbash's **own working files** as light frames. Reported as
[geeksville/starbash#26](https://github.com/geeksville/starbash/issues/26).

## Symptom

On Windows, processing the same target again made the stack grow every run: the
Sessions view listed `mixed` / `LP_Starless` / `LP_StarMask_R` entries that do not
exist, runs got slower, used more disk, and never reused the existing stack.

## Root cause

`Starbash.reindex_repos()` walks **every** managed repo, and `reindex_repo()`
skipped only the `recipe` kind:

```python
if path and repo.is_scheme("file") and repo_kind != "recipe":
```

The user's **preferences** repo *is* the config directory. On Windows platformdirs
puts the cache **inside** that directory:

```text
Config: %LOCALAPPDATA%\geeksville\starbash
Cache:  %LOCALAPPDATA%\geeksville\starbash\Cache   <- a subdirectory of Config
```

So the scan found `Cache\processing\**\*.fit` (the calibrated/registered work
copies of earlier runs) and added them as lights. On Linux the two directories are
separate (`~/.config` vs `~/.cache`), which is why it looked Windows-specific --
setting `XDG_CACHE_HOME` to a folder inside the config dir reproduces it anywhere.

## Fix

`src/starbash/app.py`:

1. New module constant `_NON_IMAGE_SCAN_KINDS = {"recipe", "std-recipe",
   "preferences"}` and the guard now uses `repo_kind not in _NON_IMAGE_SCAN_KINDS`.
   `std-recipe` matters because the *local* recipe checkout (the git submodule,
   used with `force_local_recipes`) is a `file://` repo of that kind and was
   likewise being scanned (harmlessly -- recipes hold no FITS -- but pointless).
   `master`/`processed` are deliberately **not** in the set: they *are* scanned,
   just into the images table / not at all.
2. Defence in depth: after globbing, drop any frame under `get_user_cache_dir()`.
   This holds even when the cache is *not* inside the preferences repo (e.g. a user
   pointing `STARBASH_CACHE_DIR` at an image folder), and it makes "never index our
   own working copies" the stated invariant rather than a side effect of the kind
   check. The filter only runs when the cache dir is inside the scanned path, so a
   normal image repo pays nothing.

## Existing users

The bad rows are already in the database. The fix stops new ones; clearing the old
ones needs the workaround from the issue -- set `STARBASH_CACHE_DIR` outside the
config dir (or just upgrade), delete the stale `Cache` folder, then
`sb repo reindex --clean` (which drops each repo's rows before rescanning).

## Tests

`tests/unit/test_app.py::TestReindexRepo`:

- `test_reindex_repo_skips_repos_that_never_hold_images` (parametrized over
  `recipe` / `std-recipe` / `preferences`): a FITS file in such a repo is not
  indexed.
- `test_reindex_repos_does_not_index_a_cache_inside_the_config_dir`: the exact
  Windows layout -- cache nested in the config (preferences) dir -- and
  `reindex_repos()` leaves the images table empty.
- `test_reindex_repo_excludes_a_cache_dir_inside_an_image_repo`: an image repo that
  *contains* the cache keeps its real frames and drops the work copies.

Two pre-existing tests relied on the bug (they expected the preferences repo's scan
to report progress/emit events) and now add a real image repo so they still test the
intended behaviour: `TestReindexRepos::test_reindex_repos_reports_progress_on_the_event_bus`
and `tests/unit/test_cli.py::test_repo_reindex_reports_each_repo`.

## Not done

The stale rows on an affected machine are not cleaned automatically -- a migration
that deletes images under the cache dir would be a bigger change (and the DB rows
are per-repo, so it would have to reason about which repo held them).
