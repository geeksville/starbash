# AGENTS.md

Quick orientation for AI agents. For deep details see `.github/copilot-instructions.md`.

## What this is

Starbash automates astrophotography workflows: it indexes FITS image metadata,
organizes imaging sessions, and runs processing "recipes" (Siril/GraXpert/Python)
to calibrate and stack images per target. CLI-first (Typer), commands `sb` / `starbash`.

## Architecture (the parts you'll touch most)

- **Entry**: `src/starbash/main.py` — Typer app; subcommands registered from `src/starbash/commands/`
  (`select`, `info`, `process`, `repo`, `user`, `publish`, `gui`).
- **App context**: `src/starbash/app.py` (`Starbash`) — wires up database, repo manager,
  selection state, analytics. Context manager.
- **Data layer**: `src/starbash/database.py` — SQLite. `images` table (FITS metadata as JSON),
  `sessions` table (aggregated by target/filter/imagetyp/date).
- **Selection**: `src/starbash/selection.py` — persistent JSON filter state (target, telescope,
  date range, filter, image type). Feeds `Database.search_session()`.
- **Repos/config**: `src/repo` (aka `toml_repo`) — loads/merges TOML "repos" with precedence
  (last wins). `union()` returns a MultiDict; `get(key, default)` reads highest-precedence value.
  Repo URLs: `file:///...` and `pkg://defaults`. Supports `[import]` for TOML reuse. **Persist the
  user's config with `Repo.write_config()`** (plain): toml-repo ≥ 0.1.9 refreshes the read-cache it
  compares against to skip an unchanged write, so a value that returns to what was read (select
  target A, then B, then A) *is* persisted. Before 0.1.9 it was not, and starbash re-synced that
  cache by hand (`write_config_fully`, removed with the 0.1.9 pin — issue #34;
  `tests/unit/test_selection.py::TestTheConfigFileMatchesMemory` is the guard).
- **Processing pipeline**: `src/starbash/processing.py` + `src/starbash/stages.py` +
  `src/starbash/doit.py`. Stages defined via `[[stage]]` TOML entries (`tool`, `when`, `script`/
  `script-file`, `context`, `input`, `temporaries`). Context expansion uses `str.format_map`
  with a safe formatter that preserves unexpanded `{vars}` (see `expand_context`).
  Input `requires` filters live in `src/starbash/filtering.py` (`_apply_filter`): kinds
  `metadata`, `camera`, `unprocessed`, `filename`, `min_count`. `filename` keeps candidates whose
  basename matches a regex `value`, with `mode = "include"` (default) or `"exclude"` (used by
  VeraLux to skip `starmask` files, and by `merge_stars` to keep only `hms_starless` files when
  blending the linear starmask back into the stretched starless). Any boolean-match `requires`
  node may add `invert = true` to keep
  the non-matching candidates (used by `palette/broadband.toml` to select non-narrowband sessions).
- **Per-target config**: `src/starbash/processed_target.py` (`ProcessedTarget`). Backed by a
  `starbash.toml` in each target's output dir (e.g. `images/processed/<target>/starbash.toml`).
  Holds `[stages]` `used`/`excluded` lists that control which recipes run. `_init_from_toml()`
  reads them into `self.default_stages`; `remove_excluded_tasks()` (in `stages.py`) applies them.
  The split `.starbash/{main,about,sessions}.toml` layout also carries the per-session
  calibration choice: `[sessions.masters.<type>]` holds `selected` + `selected_by`
  (`"auto"`/`"user"`) and a `[[…candidates]]` table per scored master with typed evidence
  (gain/temp/time/instrument/camera/dimensions/filter). `ProcessedTarget.session_options()` /
  `save_master_selections()` read/write it, and `Processing._resolve_input_master()` **honours a
  `selected_by = "user"` pick on the next run** (falling back to the top scorer if that master
  is gone). Legacy `used`/`excluded` string arrays still parse. See `doc/plans/session-masters.md`.
- **Auto re-index before a run**: `Processing.reindex_if_needed()` is called by
  `sb process auto` / `sb process masters` and the GUI's `process_job` before any planning,
  so frames added since the last run are picked up. It honours the `reindex.auto` user
  preference (default true; helper + default in `src/starbash/preferences.py`, checkbox on
  the GUI Settings page) and the scan then emits the same `EVENT_REINDEX_PROGRESS` /
  `EVENT_REINDEX_FINISHED` events as `sb repo reindex`, which every front end renders
  (the run's own view/page, the GUI Repositories page, and `ui/cli.py::ReindexView` for
  `sb repo reindex` / `sb repo add`). The core owns no display at all: `reindex_repos()`
  reports through the bus and nothing else, so a run's live view cannot be torn by a
  second `track()` bar (see `doc/plans/cli-live-display.md`). `sb repo reindex --clean`
  additionally drops that repo's indexed images and sessions *before* scanning
  (`Database.reset_repo()`, which shares `_drop_repo_index()` with `remove_repo()` but
  keeps the repo row): a scan skips any frame it already has and builds a session only
  on a frame's *first* index, so this is the only way to rebuild stale sessions.
- **Tools**: `src/starbash/tool/` — runners for Siril (Flatpak, stdin script), GraXpert (in-process
  `api_run`; `GraxpertBuiltinTool._run_api` resets GraXpert's module-global denoise cache before every
  call, because the cmdline/API path skips the GUI events that would clear it — a stale cache from an
  earlier target's differently-sized frame is a cross-target numpy broadcast error),
  Python (RestrictedPython sandbox), and rc-astro (BlurXTerminator `bxt` + NoiseXTerminator `nxt`
  CLI; always passes `--json` and streams JSON progress events onto the event bus via
  `tool_run_streaming`). When a tool's stdout is a *machine-readable* protocol
  (rc-astro declares `stdout_mime="json"`), `tool_run_streaming` names its
  `EVENT_TOOL_OUTPUT` stream `stdout.<mime>` (e.g. `stdout.json`); log renderers
  (`Processing._on_log_event` → the CLI/GUI run tree, and the GUI Log node) skip
  those frames via `events.is_structured_stream()`, since the useful content is
  already republished as `EVENT_TOOL_PROGRESS`. `log_out` still gets the raw lines.
- **Tool availability**: each tool declares a `severity`
  (`ToolSeverity.REQUIRED`/`RECOMMENDED`/`OPTIONAL`); `Tool.status()` (and
  `missing_tool_statuses()`) reports availability, `install_url` and the fix-up
  message to both front ends. At startup `init_tools()` calls `Tool.preflight()`,
  which logs at a severity-matched level (error/warning/debug), and the GUI adds a
  dismissible warning bar per missing tool (`ui/qt/widgets/tool_warning.py`). A
  `tool.<key>.ignored = true` entry in the user config (written by the GUI's
  *Ignore* button) silences both. See `doc/plans/tool-warnings.md`. StarNet is the
  special case: it has no executable of its own, so `StarnetTool` reports what Siril
  is configured to run and scans **both** of Siril's config homes — platformdirs'
  `~/.config/siril` and the flatpak sandbox's
  `~/.var/app/org.siril.Siril/config/siril` (`_siril_config_dirs()`, the install
  Starbash would run first). A `starnet2` found on the PATH is written into the live
  directory's newest `config.<version>.ini`; a non-blank `starnet_exe` is never
  rewritten, and a dangling one counts as missing. rc-astro is the other honest
  probe: the paid CLI can be *installed but unlicensed*, so `RCAstroTool.is_available`
  also requires its products (`bxt`/`nxt`) to be licensed — `rc-astro --no-banner
  --json <product>` reports `license.valid` (no model load, no network) — and any
  product it cannot run makes the whole tool unavailable, so the free GraXpert
  `deblur`/`denoise` alternatives are selected instead of failing mid-run.
- **Paths**: `src/starbash/paths.py` — platformdirs-based; override in tests via
  `paths.set_test_directories(...)`.
- **Events**: `src/starbash/events.py` — dependency-free pub/sub bus. The core
  *publishes* (tool output, task transitions, stage results, reindex/target
  progress); observers render from it — the CLI's `ProcessingView` is the single
  live widget for a run, and the GUI bridges the same events to Qt. Nothing in
  the core (or in a tool) draws to the terminal itself; see
  `doc/plans/cli-live-display.md`. Also see *Desktop GUI* below.
- **CLI observers**: `src/starbash/ui/cli_events.py` — every CLI handler of that bus is a
  `CliEventHandler` (lifecycle, the "live frame only on a real terminal" policy via
  `_make_live()`, and the run model `_runs`/`_order` behind `print_summary()`). The
  commands construct them through `CliEventHandler.for_console()`: on a sink that cannot
  animate (a pipe, `> run.log`, a dumb terminal, a test harness) a Rich `Live` renders
  *nothing*, so the factory hands back `SimpleLoggingEventHandler` instead, which reports
  the same run as plain greppable lines (tool stdout/stderr included, structured
  `stdout.json` frames skipped) and still ends with `<title>: done` plus the flat
  `runs_to_table()` summary. Only a terminal gets the live view (`ReindexView` = a scan's
  bar, `ProcessingView` = a run's tree).
- **Interaction**: `src/starbash/interaction.py` — `UserInteraction` protocol
  (`confirm`/`text`/`notify`/`open_url`) with a Rich default (identical CLI
  behaviour), an `AutoAccept` headless impl, and a process-wide accessor. Guided
  prompts go through `get_interaction()` rather than reading stdin directly.
- **GUI**: `src/starbash/ui/qt/**` — the PySide6 desktop app, launched by
  `sb gui`. Never imported by the CLI unless the command is used.
  `src/starbash/ui/cli.py` is the CLI's counterpart: the terminal views that
  observe the event bus (`ReindexView`, used by `sb repo reindex` / `sb repo add`).
- `src/starbash/ui/cli_events.py` is the base those views share: `CliEventHandler`
  (lifecycle, `_make_live()`, the run model + `print_summary()`) and
  `SimpleLoggingEventHandler`, the plain-line handler `for_console()` picks for a sink
  that cannot animate.

## Stage exclusion flow (common source of bugs)

Recipe `[[stage]]` entries have a `name`. A target's `starbash.toml` `[stages].excluded`
list holds stage names to skip. `ProcessedTarget.__init__` populates `self.default_stages`
from that TOML; `remove_excluded_tasks()` filters tasks by matching `stage["name"]` against
the excluded list. If exclusions "don't take", check that `default_stages` is actually
populated (not reset) before the filter runs.

## Build / test / run

- **This project uses Poetry, NOT uv/uvx.** If a skill, doc, or habit suggests
  `uvx <tool>` or `uv run <cmd>`, use the Poetry equivalent instead:
  - `uvx <tool>` → `poetry run <tool>` (run a tool in the project venv)
  - `uv run <cmd>` → `poetry run <cmd>`
  - `uv add <pkg>` / `uv pip install <pkg>` → `poetry add <pkg>`
  - `uv sync` → `poetry install --with dev`
- Install: `poetry install --with dev`
- Test: `poetry run pytest` (tests in `tests/`, isolated via `paths.set_test_directories`)
- Run: `sb <command>` (via poetry venv)
- Handy workflows live in `justfile` (e.g. `just process`, `just reinit`, `just select-*`).

## Windows exe packaging (PyInstaller)

CI builds a Windows installer (`Starbash-Setup-<version>.exe`) with PyInstaller +
Inno Setup: the *Build Windows desktop installer* step in
`.github/workflows/ci.yml`, the hooks in `packaging/pyinstaller/` (passed via
`--additional-hooks-dir`), and `packaging/windows/starbash.iss`.

- **Anything only a *recipe script* imports must be declared in
  `packaging/pyinstaller/hook-starbash.py`.** Recipe stages are text inside the
  recipe repos' TOML, so PyInstaller's analysis never sees their imports, and
  `collect_data_files("starbash")` collects only *non*-Python files: it ships
  `recipes/README.md`, which is enough for `starbash.recipes` to resolve as an
  *empty namespace package* in the bundle. The python stage then dies with
  `cannot import name 'report_registration' from 'starbash.recipes' (unknown
  location)`. The hook therefore declares
  `collect_submodules("starbash.recipes")` (+ `starbash.siril`, which only those
  helpers import) as `hiddenimports`, and
  `tests/unit/test_packaging_hooks.py` runs the hook and fails if a recipe helper
  falls off that list.
- Keep additions narrow: the hook deliberately avoids `--collect-all starbash`
  (it imports every optional feature — see its docstring).
- A bundling bug reproduces on Linux without building the GUI: bundle a tiny entry
  script that imports the modules in question *dynamically* (so analysis cannot
  see them) with `poetry run pyinstaller --onedir --additional-hooks-dir
  packaging/pyinstaller <entry.py>`, then run the binary it produced.

## Interactive debugging (debugmcp MCP)

This dev container ships the `debugmcp` MCP server, so a live bug can be chased
with a real debugger (breakpoints, logpoints, stepping, stack/variable
inspection) instead of print statements or guesswork:

- Invoke the **`debug-live` skill first** (required by the tool contract), then
  `start_debugging`. Pass one of the existing `.vscode/launch.json`
  configuration names (e.g. `Python Debugger: starbash process auto`) to reuse
  the Poetry interpreter (`get_poetry_python.sh`) and the right args — or pass
  `fileFullPath` (+ optional `testName`) to debug a single test.
- While paused: `add_breakpoint` / `add_logpoint`, `get_debug_status` (with
  `waitForPauseSeconds` to wait for the hit), `list_variable_names`,
  `get_variables_values`, `evaluate_expression`, `step_over`/`step_into`/`step_out`,
  `continue_execution`, then `stop_debugging`.
- Additive to the normal loop, not a replacement: `just lint` and
  `poetry run pytest` are still the gate before reporting a fix.
- **The configs drift.** They were last audited 2026-09-13 and two were dead
  (a removed `poc/process.py` and a removed Textual `src/starbash/ui/main.py`);
  they are now `current file` and `starbash gui`. Before trusting an entry's
  args, check `sb <cmd> --help`, and edit `.vscode/launch.json` if it is stale —
  do not assume a config still matches the CLI.
- **Check `list_breakpoints` before starting a session.** The workspace had ~27
  lingering breakpoints from earlier sessions (`app.py`, `processing.py`, …),
  which would pause a fresh run in unexpected places; they were **cleared
  2026-09-13**. They are workspace state, not `launch.json` — re-check and
  `clear_all_breakpoints` when done (ask first if unsure whose they are).
  Verified working: breakpoint → `start_debugging` (test) →
  `get_variables_values` → `continue_execution` → `remove_breakpoint`.

## Desktop GUI (`sb gui`)

A PySide6 desktop app. PySide6 is a **normal dependency** — "optional" here only
means that users may keep driving Starbash entirely from the CLI instead. The CLI
never imports Qt (every Qt import is lazy), so CLI start-up is unaffected.

- **Install**: nothing extra to do — PySide6 ships with Starbash.
  (Dev: `poetry install --with dev`.)
- **Entry**: `src/starbash/commands/gui.py` → `starbash.ui.qt.run_gui()` →
  `starbash.ui.qt.app.run()`. `run_gui()` raises `GuiUnavailableError` when Qt
  cannot be imported, i.e. the install is incomplete or broken; the command prints
  it as a reinstall hint instead of an `ImportError` traceback.
- **Layout**: `ui/qt/main_window.py` (nav rail + `QStackedWidget`), `ui/qt/pages/**`
  (one page per nav entry), `ui/qt/widgets/**` (reusable widgets — `image_viewer.py`
  for FITS/raster previews, `busy_indicator.py` for the loading arc, `log_view.py`,
  `selection_panel.py`, `stat_card.py`, `tool_warning.py` for the missing-tool
  warning bars), `ui/qt/models.py`
  (dict-backed `QAbstractTableModel`s), `ui/qt/services.py` (GUI-thread reads),
  `ui/qt/jobs.py` (long operations), `ui/qt/workers.py` (`QThreadPool` +
  cooperative `CancelToken`), `ui/qt/bridge.py` (event bus → Qt signals),
  `ui/qt/interaction.py` (Qt `UserInteraction`), `ui/qt/theme.py` (QSS + the app
  icon), `ui/qt/desktop.py` (Linux `.desktop` entry + hicolor icons). Binary/assets
  (icon, favicon, checkmark, `.desktop` template) live in the packaged
  `src/starbash/assets/`.
- **Theme gotcha**: `theme.py`'s dark palette makes Qt's *native* control indicators
  invisible (Fusion draws a dark checkbox on the dark panel), so `QCheckBox::indicator`
  and the item-view indicators are drawn explicitly in the QSS — a visible outline off,
  the accent plus `assets/check.png` on. Keep new styled controls away from
  palette-derived colours, which have no contrast against this theme.
- **Theme gotcha (specificity)**: Qt applies CSS2 specificity, so an id selector
  outranks a pseudo-class — a button given `setObjectName("Primary")` kept its accent
  fill even when disabled, because `QPushButton#Primary` beat the generic
  `QPushButton:disabled`. Any id-styled control (`#Primary`, `#Danger`) therefore needs
  its **own** `...:disabled` rule placed *after* the `:hover` rules (equal specificity →
  later wins). `test_a_styled_button_looks_disabled_when_it_is_disabled` renders both
  states and fails if the face colour stops changing.
- **Threading rule (important)**: the shared `Starbash`/SQLite connection belongs
  to the GUI thread. Every long operation runs in a worker that builds its **own**
  `Starbash` (hence its own SQLite connection) and reports through the event bus.
  Never use one SQLite connection from two threads.
- **Cancellation is real, and it belongs to the core — not to Qt.** `CancelToken`/`JobCancelled`
  live in `src/starbash/cancel.py` (a Qt-free core module; `ui/qt/workers.py` re-exports them, so
  the CLI can never load Qt through them). A front end hands a token to
  `Processing(sb, cancel_token=…)`; the core checks it *before every doit task*
  (`MyReporter.execute_task`) and publishes it as `context["cancel_token"]`, where
  `tool_run_streaming(cancel=…)` uses it to kill a recipe that is already running and raise
  `JobCancelled`. `_run_jobs` re-raises that exception (doit hides it behind exit code 3), so
  `Worker.run` reports "Cancelled." — a user's decision, never a failure, never a Sentry report.
  Kill the whole process **tree**, not `process.pid`: with `shell=True` the tool is a grandchild of
  the shell (`kill_process_tree()`). A new front end gets all of this by passing a token and nothing
  else. See `doc/plans/run-cancel.md`.
- **`run_async` rules (important)**: anything slow — including image decoding, which
  is why `ImageViewer.show_file()` is asynchronous — goes through
  `workers.run_async()`. Two invariants make it safe:
  - *Callbacks are delivered on the GUI thread*, so a callback may touch widgets;
    the job itself must only compute and **return data** (a `QImage` is fine, a
    `QPixmap` is not — it needs the GUI thread).
  - *`run_async` retains the `Worker` until it finishes*, so callers may ignore its
    return value. This matters: with no reference kept only **7 of 60** callbacks
    arrived. Don't remove `_live_workers` from `workers.py`.
  - *A late report is dropped, never emitted into a dead object.* A job can outlive
    the Qt objects it reports to (the window was closed, or the interpreter is
    shutting down while the job still runs in the keyring), and PySide keeps the
    wrapper of a deleted C++ object while raising `RuntimeError: Signal source has
    been deleted` — or **segfaulting** — on `emit`. `Worker.run` therefore checks
    `shiboken6.isValid(self.signals)` first, and `WorkerSignals` is Python-owned
    (`setAutoDelete(False)`) so a worker its caller keeps stays valid.
  - *The same guard on the receiving side is `workers.guard_callback`.* PySide ties a
    connection to the receiver object only when the slot **is** one of its bound
    methods; a `partial(self._on_loaded, path)` or a `lambda result: self._…(result)`
    is opaque to it, so Qt cannot drop the connection when that widget dies and a late
    report raises `RuntimeError: Internal C++ object ... already deleted` from inside
    the event loop. Wrap those (as `Page.start_job` and the preview/Targets pages do),
    not the bound methods — Qt disconnects those for us.
  - *`EventBusBridge` detaches itself when Qt deletes it.* Its bus subscription is a
    plain Python reference, so it used to outlive the QObject: the next publish from
    anywhere then called into the deleted object, and — with an in-process tool's log
    forwarder republishing that error record — recursed into a `RecursionError` in an
    unrelated test. The `destroyed` handler must be a lambda/plain callable: PySide
    does not deliver `destroyed` to a slot defined on the dying object.
- **A table cell that summarises several fields gets `Column.row_fmt`, and dates shown to the user
  are local.** `Column.render()` hands the *whole row* to `row_fmt` — that is how the *Frames* column
  shows "318 raw + 22 finished" (the stored `num_images` also counts stacks an earlier run wrote
  back, which a run never stacks), while `ui/qt/services.py` keeps returning plain data. Session
  `start` values are UTC, so a display formatter converts through `to_local_datetime()` and shows
  `YYYY-MM-DD HH:MM`: two evenings that straddle midnight UTC must never print as the same date
  (issue #38). `to_shortdate()` is deliberately *not* used for that — its value becomes part of
  output *filenames*, so changing it would rename products and redo work.
- **Busy states**: long work in a view shows
  `ui/qt/widgets/busy_indicator.py` (`BusyIndicator`), an understated arc plus
  caption that centres itself over any parent widget and only animates while
  visible. Use `BusyIndicator(widget)` + `start()`/`stop()` rather than a frozen
  window or a modal dialog.
- **Live updates**: the core publishes on `starbash.events`; `EventBusBridge`
  re-emits each event as one Qt signal delivered on the GUI thread, so pages can
  update widgets directly. To add live feedback, publish an event in the core and
  handle it in the relevant page — do not poll.
- **Unsaved edits**: a page with editable state implements `Page.can_leave()`.
  `MainWindow` calls it before switching pages (and on close); returning `False`
  cancels the navigation. The Targets page uses this for its stage/option editor
  (Save/Undo appear only when dirty; see `pages/targets.py`).
- **Linux desktop integration**: `ui/qt/desktop.py` writes
  `~/.local/share/applications/starbash.desktop` plus hicolor icons
  (`~/.local/share/icons/hicolor/{512x512,scalable}/apps/starbash.{png,svg}`) on
  GUI start-up. It is idempotent (rewrites only on change, which repairs the entry
  after a pipx upgrade moves the executable) and best-effort
  (`QGuiApplication.setDesktopFileName("starbash")` makes the window join the
  entry; failures are logged, never raised). Opt out with
  `STARBASH_NO_DESKTOP_INSTALL=1`. The template is
  `src/starbash/assets/starbash.desktop.in`.
- **Tests**: Qt tests live in `tests/unit/test_gui.py`, are marked `gui`, and run
  as part of the default suite (deselect with `-m "not gui"`). They use
  `QT_QPA_PLATFORM=offscreen` (set in `tests/conftest.py`) so they pass headless,
  and the module skips cleanly if Qt cannot start at all.
  `tests/unit/test_targets_page.py` and `tests/unit/test_image_viewer.py` cover the
  Targets option editor and the preview/busy-arc paths respectively (the latter
  stubs the decoder with a `threading.Event` so a load can be held open and the
  "GUI stays responsive" / "stale result is dropped" behaviours are testable).
  `tests/unit/test_gui_command.py` covers the broken-install path, and
  `tests/unit/test_desktop_entry.py` (Qt-free, so it always runs) covers the
  `.desktop` install.
  `tests/conftest.py` also **drains Qt's global thread pool** before a `gui` test's
  fixtures are finalized and again at session end (`pytest_runtest_teardown` with
  `tryfirst`, `pytest_sessionfinish`): a `run_async` job left in flight while the app
  context, the widgets and finally the interpreter were torn down is what produced
  the sporadic `test_every_page_refreshes_without_error` SIGSEGV — the job emitted
  into Qt objects Python had already freed. Keep the drain: it is the cheap half of
  the fix (the other half is `Worker.run` dropping a report whose signals are gone).
  The same hook then **destroys the test's widgets on the GUI thread**
  (`_destroy_pending_gui_widgets`: deliver pending events, `sendPostedEvents(None,
  DeferredDelete)`, `gc.collect()`). Qt delivers a `DeferredDelete` event only from a
  *running* event loop, which a pytest session never enters, so pytest-qt's
  `deleteLater()` left every `qtbot.addWidget()` widget alive in C++ while its Python
  wrapper became garbage — and whoever ran the next cyclic collection (a `QThreadPool`
  thread under xdist) destroyed that live widget tree off the GUI thread, which is a
  SIGSEGV inside `QAbstractItemView`'s destructor ("`QBasicTimer::stop: Failed.
  Possibly trying to stop from a different thread`" is its calling card). Keep that
  too — see `doc/plans/gui-widget-teardown.md`.
  `tests/unit/test_cli_headless.py` **locks in the headless guarantee**: it runs
  `sb info` in a subprocess with `DISPLAY` stripped and `PySide6` made
  unimportable, and asserts the CLI never loads Qt or the GUI package. If you ever
  make the CLI import Qt (even transitively), that test will fail — that is the
  point, since SSH users must keep working.
  `tests/unit/test_qt_environment_guard.py` covers the same for the *suite*: PySide6
  wheels bundle Qt but not the OS libraries it links against (libEGL/...), and
  pytest-qt imports `QtGui` while pytest is still configuring — so a missing library
  used to kill the whole run with an `INTERNALERROR` before collection. Both
  `tests/conftest.py` (which refuses to run with the fix printed; see
  `doc/development.md` → *Running the tests*) and `.github/workflows/ci.yml`
  (which installs `libegl1 libgl1 libxcb-cursor0 ...` on the Linux runner) deal with
  this; keep the CI package list in sync with `integration.yml`.
  Two suites are **platform-sensitive**, so keep it that way: `test_desktop_entry.py`
  is skipped off Linux (the `.desktop`/XDG installer no-ops there by design) and the
  guard test asserts the Linux advice only on Linux. Both run on the
  ubuntu/macos/windows matrix.

## Terminal commands (never block on a prompt)

An agent cannot press `q`, answer `y`, or edit a commit message, so any command
that prompts will hang until it times out. This environment sets `PAGER=less`, so
**every unpiped `git` command that pages will stall at `(END)` forever**.

- **Always pass `git --no-pager <subcommand>`** for `log`, `diff`, `show`,
  `branch -v`, `stash list`, `tag`, etc.
  Verified here: `git log --oneline -3` hangs (exit 124 under `timeout`), while
  `git --no-pager log --oneline -3` returns cleanly. Piping (`| cat`, `| head`)
  also suppresses the pager, but `--no-pager` is explicit and preferred — note
  that piping also hides decorations such as `(HEAD -> main)`.
- Prefer non-interactive flags everywhere: `git commit --no-edit`,
  `--non-interactive`, `-y`/`--yes`, `DEBIAN_FRONTEND=noninteractive`.
- Never launch an editor or pager (`less`, `vi`, `nano`, `man`) directly; redirect
  stdout or pass the tool's own no-pager flag.
- When unsure a command terminates, run it as `timeout <seconds> <cmd>`.
- **Keep each command a single simple statement.** Do not bolt backgrounding
  (`nohup ... &`, `& echo $!`) onto a long `&&` chain: a single mis-escaped quote
  drops bash to its `dquote>`/`quote>` secondary prompt, which hangs forever and
  the intended command never starts. For long work, write a temp script and run
  it, or use `timeout` in the foreground and poll a redirected log — never
  background a composite line. If a command appears to hang, first check whether
  it actually started (`ps aux | grep -c '[p]ytest'`) and consult its log before
  retrying. Multi-line scripts belong in a correctly terminated heredoc
  (`python - <<'EOF' ... EOF`).

## Conventions

- **After editing _python_ code, run `just lint` and confirm it builds clean**
  (`format` + `ruff check` + `basedpyright`; it rewrites files, so re-run the tests
  after it). `ruff` alone is not enough — see `.clinerules/collaboration.md`.
- Keep typing hints and docstrings on code you change; don't introduce new linter warnings.
- Add/adjust unit tests for behavior changes. Tests that only assert a mock "was called"
  don't verify real behavior — assert on actual resulting state.
- **Never assert a recipe/config *default value*.** `assert params["stretch"]["default"]
  == 500.0` breaks on every recipe tweak and proves nothing about behaviour. Assert the
  behaviour, or a *relationship* (e.g. "every `{parameters.x}` a script references is
  declared" — see `TestRecipeParameterDefaults`), never a literal number read out of a
  TOML file.
- **A recipe's Siril script must quote every path argument as one token** —
  `link frames "-out={process_dir}"`, `cd "{process_dir}"`, `"-bias={input["bias"].full}"`.
  Siril's parser splits arguments on whitespace and only honours a quote that *starts* the
  token (`-out="/a b"` fails, `"-out=/a b"` works — measured with siril 1.4.4), and the
  paths include the folder the **user** chose, which may contain a space. Never "fix" a
  space by renaming the user's folder: `Processing._get_output_by_repo()` rewrites only the
  part Starbash *generates*. Guarded by `tests/unit/test_output_path_spaces.py` — see
  `doc/plans/output-path-spaces.md`.
- **A session only ever holds its own target's frames.** `Starbash.get_session_images()` filters
  through `Database.matches_session_target(session, image)`: a frame naming a *different* target
  never joined that session (`Database.get_session()` compares `object`), while a frame with no
  `OBJECT` may have, so it is kept. This matters because a session's `start`/`end` range (extended
  by `upsert_session()` to its newest frame) spans another target's frames on an A/B/A night —
  exactly how B's frames reached A's stack (issue #35). The predicate is also used by the disk
  estimate in `plan.py`, so the pipeline and the estimate share one definition
  (`tests/unit/test_app.py::TestGetSessionImages`, `tests/unit/test_database.py::TestMatchesSessionTarget`).
- **A user folder Starbash cannot create must say so, not raise a bare `OSError`.** Every
  `paths.get_user_*_dir()` now goes through `paths._ensure_dir()`, which re-raises
  `FilesystemUnavailableError` naming the folder ("The filesystem became unavailable while
  creating the cache folder `/x`. Check that the drive is connected…"). That is what a GUI
  click, a CLI run and a background job all surface (issue #36:
  `disk_warning()`'s `get_user_cache_dir()` used to kill the *Run* button silently).
- **A GUI click must never die silently.** PySide sends an exception escaping a slot to a
  console a GUI user does not have, so the page simply does nothing. `Worker.run` only covers
  a *job*; the Processing page's pre-run work is guarded in the slot and reported with
  `Page.show_error()` + the caption (and logged with its traceback) — see
  `tests/unit/test_gui.py::test_a_failed_pre_run_check_is_reported_not_silently_ignored`.
- Rich markup mode is on for the Typer app; SQLite row factory is `sqlite3.Row`.
- **Every text file Starbash reads or writes must name `encoding="utf-8"`.** A bare
  `Path.write_text(...)`/`read_text()` uses the platform default — cp1252 on Windows — so the
  published pages came out as invalid UTF-8 (`·` written as the lone byte `0xb7`), which GitHub names
  as a cause of failed Pages builds (issue #29). `tests/unit/test_publish_github.py` guards the
  publish path with an `ast` walk; name the encoding wherever you add text I/O.
- **The two halves of a star-layer handoff must agree on the filename, and a new stage output
  quietly gains consumers.** VeraLux writes a corrected star layer for `merge_stars` to blend
  (`hms_starmask_<palette>.fits`, issue #31); the two recipes derive that name independently - one
  declares it, the other string-replaces `hms_starless_` - so
  `tests/unit/test_veralux_stretch.py::TestTheRecipeWiring` expands the declaration and asserts it
  equals what `merge_stars` looks for. Adding a second output to a stage also adds a consumer:
  `thumbnail` follows `(veralux|merge_stars).*` with no filename filter, so it needs a
  `filename`/`exclude` entry or it renders the mask as if it were a picture.
- **A recipe script must not define module-level names starting with `_`.** `PythonTool` compiles
  scripts with the permissive policy in `src/starbash/tool/python.py`, which rejects `_`-prefixed
  names unless they are indented (locals are fine), so module-level helpers must be named plainly
  (`box_blur`, not `_box_blur`).
- **A fetched recipe script may only import what starbash actually depends on.** `scipy` is not a
  starbash dependency - it is present transitively at most - so the VeraLux core-detection port is
  numpy-only; importing scipy from a fetched script would fail for users. The sandbox allows
  numpy/astropy/tifffile/PIL and `starbash.*`, and denies `open()`, so write files through
  astropy/PIL.
- **A recipe script runs under RestrictedPython, which offers far fewer builtins than Python.**
  `getattr`, `tuple`, `zip`, `enumerate`, `sorted`, `map`, `filter` and `format` are all absent,
  and `for a, b in <sequence of pairs>` fails with `NameError: _iter_unpack_sequence_` (a plain
  `a, b = x` assignment works). A *missing attribute* does not raise either: the attribute guard
  substitutes `None`, so a stage parameter a cached toml has not declared reads as `None` rather
  than raising `AttributeError` - test `is None`, never falsiness, so a deliberate `0` survives.
  `tests/unit/test_veralux_stretch.py::TestTheScriptInTheSandbox` compiles the shipped script with
  the real policy and drives `starbash_main()` against a fake context; direct calls to the script's
  functions cannot catch any of this (four such bugs were found that way - `getattr`, `tuple`,
  `zip`, for-unpacking - after `just lint` and the whole suite were green). A recipe fetched from
  a floating URL must keep working on *released* starbash, so fix the script rather than widening
  the sandbox.
