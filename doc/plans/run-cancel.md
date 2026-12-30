# Stopping a run that has already started (issue #28)

## Goal

Make the GUI's **Cancel** button end a processing run that is already under way — including the
recipe running at that moment — and let every front end report a user's cancellation as
*"Cancelled."* rather than as a failure.

## Symptom

Issue [#28](https://github.com/geeksville/starbash/issues/28) (0.3.13, Windows; same code in 0.3.14):
a run was started against the wrong target.  Clicking **Cancel** did nothing — the caption said
"Cancelling at the next phase boundary…" and the run kept stacking.  The only way out was to end
`starbash` and `siril-cli` in Task Manager.

## Root cause

Two independent gaps, both real:

1. **Nothing checked the token during a run.**  `ui/qt/jobs.py::process_job` called
   `token.raise_if_cancelled()` before `reindex_if_needed()` and again just before
   `proc.run_all_stages()` — and that was the last look at it for the whole run.  Neither
   `processing.py` nor `doit.py` ever checked one, so a Cancel arriving while a recipe ran changed
   nothing at all (`run_all_stages()` is a single long call).
2. **Nothing killed a running tool.**  `tool_run_streaming` had a *timeout* path that killed the
   child, but no cancel path — and that timeout path was itself incomplete: with `shell=True` the
   direct child is a **shell** that forks the real tool, so `process.kill()` killed only the shell.
   The tool kept running, kept the output pipes open, and so blocked the reader threads (and the
   `process.stdout.close()` in the `finally`) until the tool finished on its own.

## Fix

- **One core token, no Qt.**  `CancelToken`/`JobCancelled` moved out of `ui/qt/workers.py` into a
  new dependency-free `src/starbash/cancel.py`; the GUI module re-exports them, so every existing
  import site (GUI modules *and* tests) is unchanged.  The core must be able to stop a run when a
  front end asks, and must never import Qt — `tests/unit/test_cli_headless.py` locks that in.
- **`Processing(sb, cancel_token=…)`** keeps the token, and `init_context()` publishes it as
  `context["cancel_token"]`, so a stage's tool can read it.  `process_job` passes the job's token;
  the CLI passes none, so nothing ever interrupts it.
- **`MyReporter.execute_task`** — doit's "about to run a task" hook — checks the token, so a
  cancelled run stops before the *next* task.  It reads the token off the `Processing` instance in
  `task.meta["processing"]` (falling back to the reporter's own reference), so a standalone doit run
  with no token is unaffected.
- **The running tool is killed.**  `tool_run_streaming` takes `cancel=` and the tools pass
  `context.get("cancel_token")`; a cancelled tool is killed and raises `JobCancelled`.  The child now
  starts in its own process group/session and `kill_process_tree()` takes the *whole* tree down
  (`taskkill /T` on Windows) — which also repairs the timeout path, where killing the shell alone
  used to leave the tool alive.
- **`_run_jobs` tells a cancellation from a crash.**  `JobCancelled` reaches it as doit's swallowed
  exit code 3 (the same shape as a broken task graph), so `job_cancelled_cause()` walks the
  `__cause__`/`__context__` chain — the technique `disk_error_cause()` already uses for a full disk —
  and the original exception is re-raised.  `Worker.run` already reports `JobCancelled` as
  "Cancelled.", so the GUI shows a user's decision instead of "doit processing failed with exit code
  3", and nothing is filed to Sentry.
- **`Starbash.__exit__` lets a cancellation through.**  It turns everything else that leaves a run
  into a crash report (`analytics_exception`) plus a `UserFacingExit`; without this guard the
  `JobCancelled` was remapped on its way out, so the GUI reported a failure *and* filed it —
  the very symptom the issue describes.  Verified before the guard existed: raising
  `JobCancelled` inside `with Starbash(...)` came out as `UserFacingExit`.

## Tests

| Test | What it pins |
| --- | --- |
| `tests/unit/test_doit.py::TestCancelStopsTheRun::test_the_next_task_never_starts` | a real doit run: task 1 cancels the token, task 2 never runs, `last_error` is `JobCancelled`. Pre-fix the run finished with exit code **0** (nothing stopped). |
| `tests/unit/test_tool.py::TestToolRun::test_a_cancelled_tool_is_killed_and_reported_as_cancelled` | a real 30 s `python -c sleep` child is killed and `JobCancelled` raised in ~0.25 s. Pre-fix there was no `cancel=` argument at all, and killing the shell alone left the tool alive for the full 30 s. |
| `tests/unit/test_processing.py::TestRunJobsReportsDoitError::test_a_cancelled_run_is_not_reported_as_a_doit_failure` | exit code 3 whose cause chain holds `JobCancelled` re-raises `JobCancelled`. Pre-fix: `RuntimeError: doit processing failed with exit code 3`. |
| `tests/unit/test_processing.py::TestContextCarriesTheCancelToken` | the token (or its absence, for the CLI) reaches the stage context. |
| `tests/unit/test_app.py::TestCancelIsNotAFailure` | a `JobCancelled` leaving `with Starbash(...)` stays a `JobCancelled`, and nothing is handed to `analytics_exception` (pre-fix it came out as `UserFacingExit` *and* was reported). |

Both behavioural tests were confirmed to fail against the pre-fix code before being kept.

## Deliberately not done: a forced stop still loses finished steps

The issue's second half is a *different* failure mode.  doit's `dbm` dependency backend keeps each
successful task in memory and writes it to `doit.db` only in `Dump()` — which also **closes** the
handle, with no reopen — so a process killed mid-run (Task Manager, power cut) forgets the tasks that
had already finished, and the next run repeats them (stacking included).  Making that durable means
flushing doit's *private* DB after every task (dump + reopen).  Now that **Cancel** works there is no
longer a reason to force-kill a run, so this half was left out by decision and stays documented here
for a future follow-up.

Also out of scope: the in-process Python tool (RestrictedPython) cannot be interrupted mid-action —
it is only stopped between tasks — and a reindex that is already scanning is not interrupted either.

## Rejected alternatives

- *Check the token only in `Processing._run_jobs`* — one look around the whole doit run is precisely
  the bug being fixed.
- *A watchdog thread that kills reads from the token* — cancellation is a front-end policy; the core
  stays thread- and display-agnostic, and the reporter hook gives the same effect with no extra thread.
- *Kill only `process.pid`* — measurably insufficient: the tool is a grandchild of the shell that
  `shell=True` starts, so it survived the kill (measured, see *Root cause*).
