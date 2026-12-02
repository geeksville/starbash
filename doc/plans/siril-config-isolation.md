# Isolate Siril's config per test process (Windows-only CI flake)

## Status

**Diagnosed 2026-12-02.** The Windows CI unit run failed one test —
`tests/unit/test_sho_palette.py::test_red_suppression_reduces_violet_without_dimming_ha_only_nebula[real-sii]`
(second `_run_sho` invocation, `red_suppression=0.5`) with
`starbash.tool.base.ToolError: siril-cli -d <tmp>\softened -s - failed with exit code 1`.
Linux and macOS CI pass, and the same test passes locally on Siril 1.4.4.
**Fixed** in `tests/conftest.py` (per-test-process Siril config home). A
production hardening remains open (§7).

## Symptoms

- Only the Windows CI job fails; 1510 passed / 10 skipped, one failed.
- The failing test spawns real Siril (`tools["siril"].run(...)` →
  `siril-cli -d <cwd> -s -`), as do `test_merge_stars.py` and the rest of
  `test_sho_palette.py` (11 other real-Siril invocations in the same file
  passed on that run).
- Failure is `exit code 1` from Siril, i.e. `execute_script()` returned
  non-zero and `main-cli.c` called `exit(EXIT_FAILURE)`.

## What is NOT the cause

The only textual difference between the passing `neutral` run and the failing
`softened` run is `red_suppression` `0` → `0.5` in one `pm` line. There is no
platform-dependent mechanism for that: the PixelMath engine is `tinyexpr`
(`strtod` with `LC_NUMERIC` forced to `"C"` in `main-cli.c`), the command
tokenizer (`parse_line` in `command_line_processor.c`) treats backslashes in
Windows paths as literal characters, and the `load`/`save`/`rgbcomp`/`pm`
commands are otherwise identical between the two runs and between platforms.
The failure is therefore environmental, not content-based.

## Root cause (most probable)

Every `siril-cli` invocation:

1. **reads** the user's Siril config at startup — `checkinitfile()` →
   `g_key_file_load_from_file(<config dir>/siril/config.1.4.ini)`; a parse
   failure returns 1 and `main-cli.c` exits `EXIT_FAILURE` (= 1) before any
   command runs;
2. **rewrites** it at the end of the script — `execute_script()` calls
   `writeinitfile()`, which persists `com.pref.wd`, i.e. the `-d` working
   directory each run was given (`main-cli.c` comments "make it persistent").

The unit suite runs 4 xdist workers, and the real-Siril tests land on several
of them, so up to four `siril-cli` processes read+rewrite that one shared file
concurrently. POSIX tolerates this (GLib writes via temp + atomic rename, so
readers see a complete old or new file), which is why Linux/macOS never fail.
On Windows the file-locking semantics are stricter, so a startup read can hit
the file mid-rewrite; `readinitfile()` fails; `checkinitfile()` returns 1; and
Siril exits 1.

Verified mechanisms (all on Siril 1.4.4):

- The config file is at `~/.config/siril/config.1.4.ini` (Linux) /
  `%APPDATA%\siril\config.1.4.ini` (Windows) —
  `search_for_config_dir()` = `g_get_user_config_dir()`.
- Every `-d` run rewrites it: after 40 concurrent `siril -d <tmp> -s -` runs
  the file's `wd=` was one of the tmp dirs.
- `g_get_user_config_dir()` honours `XDG_CONFIG_HOME` on Linux, macOS and
  Windows (GLib docs), falling back to APPDATA/LOCALAPPDATA on older Windows
  builds.
- 40 concurrent runs on Linux all pass (atomic-rename tolerance), consistent
  with the failure being Windows-only.

## Fix (implemented)

`tests/conftest.py` now sets `XDG_CONFIG_HOME`, `APPDATA` and `LOCALAPPDATA`
to a fresh per-test-process directory (`tempfile.mkdtemp`) before anything
else imports. Every `siril-cli` this test session spawns therefore reads and
writes its own private config:

- each xdist worker is a separate pytest process → its own config home → no
  cross-worker contention;
- within a worker tests are sequential → no self-contention;
- the real-Siril tests no longer depend on the developer's ambient Siril
  preferences (CI already ran them against a fresh default config on the
  Linux flatpak, and the default FITS extension `.fit` is handled everywhere
  via `resolve_fits_variant`).

## Validation

- `just lint` clean.
- `tests/unit/test_sho_palette.py` + `tests/unit/test_merge_stars.py`: 11
  passed, plain and with `-n 4`.
- Env-sensitive units (`test_tool.py`, `test_cli_headless.py`,
  `test_desktop_entry.py`, `test_qt_environment_guard.py`,
  `test_github_publish.py`, `test_publish_github*.py`, `test_preferences.py`,
  `test_graxpert_background.py`): 207 passed with `-n 4`.
- Full unit suite with `-n 4`: green (see run log).

## Open follow-up: production has the same race

`sb process` can run Siril stages concurrently (e.g. `palette_sho` and
`palette_hoo` overlap — see `doc/plans/duo-palette-orange.md` §7), so the
shared-config read/rewrite also races in production, and every run persists
its processing dir into the user's real Siril config (`wd=`). A production
fix would give each Siril invocation its own `-i <run-dir>/config.ini` copy
of the user's config (preserving preferences such as the FITS extension and
the StarNet path that `starnet.toml` reads back), so the real config is
never read/written concurrently and never polluted. Undecided; not part of
this CI fix.
