# A selection that goes A -> B -> A must not leave B on disk (issue #34)

Issue [#34](https://github.com/geeksville/starbash/issues/34) (0.3.14, Windows, toml-repo
0.1.8): open Starbash with target A already selected, click B on *Targets*, click A again, then
*Run* on *Processing*. The page says *"Will process: A"* — but the run processes **B**. If B's
settings or frames had changed, B's results could have been replaced.

## Root cause

`toml_repo.Repo.write_config()` skips the write when the current config text equals
`self._as_read` — **the text as originally read from disk** (set in `Repo.__init__`). That cache
is *never refreshed after a write*, so:

1. the file says A when the process starts, so `_as_read` is A's text;
2. selecting B changes the text, so it is written — the file now says B;
3. selecting A brings the text back to *exactly* what was read, so the comparison says
   "unchanged" and **nothing is written** — the file still says B.

The page renders its in-memory `Selection` (A). The run builds its **own** `Starbash` (that is
the threading rule — a worker never shares the GUI's SQLite connection) and reads the file, so
it sees B. The same trap applies to "add a repo, remove it, add it again".

## Fix

The durable fix belongs upstream in toml-repo: `Repo.write_config()` should set
`self._as_read = self.config.as_string()` after a successful write. It is **prepared in the
`toml-repo` submodule** (release 0.1.9 pending), but it cannot ship from this repository: the
runtime dependency is the **PyPI wheel** (`toml-repo = "^0.1.7"` in `pyproject.toml`; the local
submodule is only on `basedpyright`'s `extraPaths`).

So starbash also protects itself: `starbash/toml.py` gains `write_config_fully(repo)`, which
calls `repo.write_config()` and then re-syncs toml-repo's read-cache to what is now on disk. All
three write sites use it — `Starbash.add_local_repo`, `Starbash.remove_repo_ref` and
`Selection._save` — so every persisted-config path benefits. Once toml-repo 0.1.9 is released
and pinned this call is a harmless no-op, and the follow-up *removes* it.

## Follow-up: the workaround is gone (2026-12-30)

toml-repo **0.1.9** shipped the upstream fix, the pin moved, and `write_config_fully()` was deleted:
`Starbash.add_local_repo`, `Starbash.remove_repo_ref` and `Selection._save` call
`repo.write_config()` directly again.

Verified that the guard still bites *without* the library fix: with 0.1.8's behaviour restored (a
throwaway pytest plugin that puts the stale `_as_read` back after each write),
`tests/unit/test_selection.py::TestTheConfigFileMatchesMemory` fails with
`assert ['ngc7000'] == ['m42']` — B left on disk, exactly issue #34.

Rejected: `Repo` exposes no public "reload"/"forget the cache" API, and writing the config
ourselves (bypassing `write_config`) would duplicate toml-repo's own path resolution and
parent-directory handling — a maintenance hazard for a one-line upstream bug.

## Tests

`tests/unit/test_app.py`: two `Starbash` instances, the way the page and the run use them — A on
disk, then select B, then select A again; the *run*'s instance must still see A (before the fix
it saw B, exactly the reporter's repro).

## Known limitation

Until toml-repo 0.1.9 is released and pinned, the cache re-sync in starbash is what makes this
correct; removing it is a follow-up once the pin moves (see `.clinerules/plans.md`).

