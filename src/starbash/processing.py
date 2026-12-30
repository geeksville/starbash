"""Base class for processing operations in starbash."""

import copy
import hashlib
import logging
import os
import re
import textwrap
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import tomlkit
from doit.tools import config_changed
from multidict import MultiDict
from toml_repo import Repo
from tomlkit.items import AoT

import starbash
from starbash import InputDef, Metadata, OutputDef, RequireDef, StageDict, events
from starbash.aliases import get_aliases, normalize_target_name
from starbash.app import Starbash
from starbash.cancel import CancelToken, job_cancelled_cause
from starbash.database import (
    Database,
    ImageRow,
    SessionRow,
    get_column_name,
    metadata_to_camera_id,
    metadata_to_instrument_id,
)
from starbash.doit import (
    FileInfo,
    ProcessingResult,
    StarbashDoit,
    doit_do_copy,
    doit_post_process,
)
from starbash.doit_types import TaskDict, cleanup_old_contexts
from starbash.exception import (
    DiskFullError,
    NonFatalException,
    NoSuitableMastersException,
    NotEnoughFilesError,
    UserHandledError,
    disk_error_cause,
    raise_missing_repo,
)
from starbash.filtering import FallbackToImageException, filter_by_requires
from starbash.fits import canonical_fits_path, resolve_declared_outputs
from starbash.paths import get_user_cache_dir
from starbash.plan import DiskEstimate, TargetPlan, disk_warning, summarise_selection
from starbash.preferences import auto_reindex_enabled
from starbash.processed_target import ProcessedTarget
from starbash.processing_like import ProcessingLike
from starbash.rich import to_rich_string, to_tree
from starbash.safety import get_list_of_strings, get_safe
from starbash.score import ScoredCandidate, score_candidates
from starbash.stages import (
    StageSelection,
    create_default_task,
    inputs_by_kind,
    inputs_with_key,
    is_excluded,
    make_imagerow,
    mark_excluded,
    remove_excluded_tasks,
    select_stages,
    set_used_stages_from_tasks,
    sort_stages,
    stage_to_doc,
    task_to_session,
    task_to_stage,
    tasks_to_stages,
)
from starbash.tool import tools
from starbash.tool.context import expand_context_dict, expand_context_list, expand_context_unsafe

__all__ = [
    "Processing",
]


class NoPriorTaskException(NonFatalException):
    """Exception raised when a prior task specified in 'after' cannot be found."""


def _prior_master_selection(session: Any, imagetyp: str) -> Mapping[str, Any] | None:
    """Return the prior ``[sessions.masters.<type>]`` entry for a session, if any."""
    masters = session.get("masters") if session else None
    if not isinstance(masters, Mapping):
        return None
    entry = masters.get(imagetyp)
    return entry if isinstance(entry, Mapping) else None


def _pick_master(
    imagetyp: str, scored: list[ScoredCandidate], session: Any
) -> tuple[ScoredCandidate, str]:
    """Pick the master to use, honouring a prior explicit (``user``) choice.

    A selection recorded with ``selected_by = "user"`` (e.g. from the GUI, see
    ``doc/plans/session-masters.md``) is authoritative as long as that master is
    still among the candidates.  Otherwise the highest-scoring candidate wins.
    """
    prior = _prior_master_selection(session, imagetyp)
    if prior is not None and str(prior.get("selected_by") or "auto") == "user":
        wanted = str(prior.get("selected") or "")
        for candidate in scored:
            if str(candidate.candidate.get("path") or "") == wanted:
                return candidate, "user"
        logging.warning(
            "User-selected %s master %s is no longer a candidate; using the best match instead",
            imagetyp,
            wanted,
        )
    return scored[0], "auto"


def _master_selection_table(
    chosen: ScoredCandidate, chosen_by: str, scored: list[ScoredCandidate]
) -> Any:
    """Build the structured ``[sessions.masters.<type>]`` table for ``sessions.toml``.

    See ``doc/plans/session-masters.md``: ``selected``/``selected_by`` name the pick
    and one ``[[…candidates]]`` table per scored candidate carries the structured
    evidence (no comment-scraping required).
    """
    table = tomlkit.table()
    table["selected"] = str(chosen.candidate.get("path", ""))
    table["selected_by"] = chosen_by
    candidates = tomlkit.aot()
    for candidate in scored:
        candidates.append(candidate.to_toml_table())
    table["candidates"] = candidates
    return table


def _clone_context(context: dict[str, Any]) -> dict[str, Any]:
    """Create a deep copy of the current processing context.

    Returns:
        A deep copy of the current context dictionary.
    """
    shared = {key: context[key] for key in ["session", "update_image_metadata"] if key in context}
    r = copy.deepcopy({key: value for key, value in context.items() if key not in shared})

    # A few fields (if populated) we want SHARED between all contexts, so that if two contexts were initially pointing
    # at the same session row (for insance), changes in one context are reflected in the other.
    r.update(shared)

    return r


def _stage_fingerprint(stage: StageDict, context: dict[str, Any]) -> dict[str, Any]:
    """Build a stable fingerprint for ``config_changed`` invalidation.

    Includes effective parameter values (defaults + overrides), expanded
    ``tool.parameters``, tool name and a hash of the stage script so that
    recipe or override edits force a rebuild. Volatile context (process_dir,
    session, absolute paths) is intentionally excluded.
    """
    # Effective params for this stage (already resolved into context["parameters"])
    params_obj = context.get("parameters")
    if params_obj is not None:
        try:
            params = {k: v for k, v in vars(params_obj).items() if not k.startswith("_")}
        except TypeError:
            params = {}
        # Ensure JSON-serializable (Path -> str etc.)
        params = {k: str(v) if isinstance(v, Path) else v for k, v in params.items()}
    else:
        params = {}

    tool_dict = stage.get("tool", {}) if isinstance(stage.get("tool"), dict) else {}
    tool_name = tool_dict.get("name") if isinstance(tool_dict, dict) else None
    # Expanded tool parameters stashed by _stage_to_action (or fallback to raw)
    tool_params = context.get("_tool_params_expanded")
    if tool_params is None:
        # Fallback: expand raw tool.parameters now (covers fallback/copy tasks)
        raw = tool_dict.get("parameters", {}) if isinstance(tool_dict, dict) else {}
        try:
            tool_params = expand_context_dict(raw, context) if isinstance(raw, dict) else {}
        except Exception:
            tool_params = raw if isinstance(raw, dict) else {}
    # Normalise Path values for JSON stability
    if isinstance(tool_params, dict):
        tool_params = {k: str(v) if isinstance(v, Path) else v for k, v in tool_params.items()}
    else:
        tool_params = {}

    # Hash of inline script or script-file content
    script: str | list[str] | None = stage.get("script")
    if script is None:
        script_file = stage.get("script-file")
        if script_file:
            try:
                source: Repo = stage.source  # type: ignore[attr-defined]
                script = source.read(str(script_file))
            except Exception:
                script = None
    if isinstance(script, list):
        script = "\n".join(script)
    script_sha: str | None = None
    if isinstance(script, str) and script:
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()[:12]

    return {
        "stage": stage.get("name"),
        "params": params,
        "tool": tool_name,
        "tool_params": tool_params,
        "script_sha": script_sha,
    }


def masters_needed_by(
    target_tasks: list[TaskDict],
    master_tasks: list[TaskDict],
) -> set[str]:
    """Set of master output paths (normalised) that the given targets depend on.

    Seeds from every ``file_dep`` of ``target_tasks`` (a target's light stages
    depend on the master files they consume), then walks the master→master edges
    — a needed flat master consumes a bias/dark master — so a *transitive*
    dependency is never mistaken for an unneeded one.

    Args:
        target_tasks: Task dicts for the selected targets.
        master_tasks: Task dicts for the master runs (each with ``file_dep`` and
            ``targets``).

    Returns:
        The set of needed master output paths, normalised with
        :func:`os.path.realpath` so symlinked/relative spellings still match,
        then :func:`canonical_fits_path` so ``.fit``/``.fits`` spellings match.
    """
    needed: set[str] = set()
    for task in target_tasks:
        for dep in task.get("file_dep", None) or []:
            needed.add(canonical_fits_path(os.path.realpath(str(dep))))

    # Map every produced master path to the task that produces it, so the
    # closure below can follow a needed output back to its own inputs.
    producers: dict[str, TaskDict] = {}
    for task in master_tasks:
        for output in task.get("targets", None) or []:
            producers[canonical_fits_path(os.path.realpath(str(output)))] = task

    frontier = list(needed)
    while frontier:
        task = producers.get(frontier.pop())
        if task is None:
            continue
        for dep in task.get("file_dep", None) or []:
            normalised = canonical_fits_path(os.path.realpath(str(dep)))
            if normalised not in needed:
                needed.add(normalised)
                frontier.append(normalised)

    return needed


class Processing(ProcessingLike):
    """Abstract base class for processing operations.

    Implementations must provide:
    - run_all_stages(): Process all stages for selected sessions
    - run_master_stages(): Generate master calibration frames
    """

    #: When set, this run is an *import* of a pre-stacked FITS folder
    #: (doc/plans/import.md): "processed" outputs resolve to this folder and
    #: a synthetic ``stack_import`` task seeds the graph.  Class-level so
    #: ``__new__``-constructed test doubles still see it.
    import_dir: Path | None = None
    #: The seed task's payload for the current import run (set by run_import).
    _import_seed: dict[str, Any] | None = None

    def __init__(self, sb: Starbash, cancel_token: CancelToken | None = None) -> None:
        """Wire up a processing run.

        Args:
            sb: The application context to process through.
            cancel_token: When a front end wants to be able to *stop* this run it passes a
                token: the core then checks it before every doit task and kills the tool
                that is running if it is triggered (issue #28).  ``None`` (what the CLI
                passes) means the run is never cancelled cooperatively.
        """
        self.sb: Starbash = sb
        #: Checked before each task (the doit reporter hook) and by a running tool.
        self.cancel_token: CancelToken | None = cancel_token
        self.context: dict[str, Any] = {}

        self.sessions: list[SessionRow] = []  # The list of sessions we are currently processing

        self.doit: StarbashDoit = StarbashDoit()

        # Normally we will use the "process_dir", but if we are importing new images from a session we place those images
        self.use_temp_cwd = False

        self.processed_target: ProcessedTarget | None = (
            None  # The target we are currently processing (with extra runtime metadata)
        )
        self.stage: StageDict | None = None  # the stage we are currently processing

        #: True while only *planning* (see :func:`plan_target`): the graph is built
        #: and the configs are written, but nothing runs - so a target must not be
        #: stamped as processed (issue #27).
        self.planning = False

        self.results: list[ProcessingResult] = []

        self._stages_cache: list[StageDict] | None = None  # Cache for stages property
        self._built_tasks: list[TaskDict] = []
        #: What role selection decided for the current job (see doc/plans/stage-roles.md).
        self._stage_selection: StageSelection | None = None
        #: The target whose tasks are currently executing (for live log attribution).
        self._active_target: ProcessedTarget | None = None
        # Attribute streamed tool/log lines to the currently-running stage.
        self._run_log_subscriber = self._on_log_event
        events.subscribe(self._run_log_subscriber)

    # --- Lifecycle ---
    def close(self) -> None:
        """Stop observing the bus.  Nothing here draws: the core owns no display."""
        events.unsubscribe(self._run_log_subscriber)

    # Context manager support
    def __enter__(self) -> "Processing":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> bool:
        self.close()
        return False

    def init_context(self) -> None:
        """Do common session init"""

        # Context is preserved through all stages, so each stage can add new symbols to it for use by later stages
        self.context = {}

        # A tool reads the cancel token from the context, so an external process that is
        # running when the user hits *Cancel* can be killed (issue #28).
        self.context["cancel_token"] = self.cancel_token

        # Update the context with runtime values.
        runtime_context = {}
        self.context.update(runtime_context)

    def add_result(self, result: ProcessingResult) -> None:
        """Add a processing result to the list of results."""
        self.results.append(result)

        # Fold the result into the owning target's live run state, and publish a
        # plain-data snapshot so observers (CLI tree / GUI tree) can update live.
        pt = (result.task.meta or {}).get("processed_target") if result.task.meta else None
        run_plain: dict[str, Any] | None = None
        if pt is not None:
            try:
                pt.record_result(result)
                tree = pt.run_tree()
                run_plain = tree.to_plain() if tree is not None else None
            except Exception as e:  # noqa: BLE001 - bookkeeping must not break a run
                logging.debug(f"run-state record_result failed: {e}")

        events.publish(events.EVENT_STAGE_RESULT, {"result": result, "run": run_plain})

    def set_active_target(self, pt: ProcessedTarget | None) -> None:
        """Note which target's tasks are executing (used for log attribution)."""
        self._active_target = pt

    def _on_log_event(self, event: events.Event) -> None:
        """Forward streamed tool/log lines to the running target's log tail."""
        pt = self._active_target
        if pt is None:
            return
        data = event.data
        if not isinstance(data, dict):
            return
        # Skip machine-readable protocol frames (e.g. rc-astro's --json events):
        # they are not log text, and are republished as EVENT_TOOL_PROGRESS.
        if event.kind == events.EVENT_TOOL_OUTPUT and events.is_structured_stream(
            str(data.get("stream") or "")
        ):
            return
        line = data.get("line") or data.get("message")
        if line:
            pt.record_log(str(line))

    @staticmethod
    def _targets_in_results(results: list[ProcessingResult]) -> list[ProcessedTarget]:
        """Distinct processed targets referenced by a batch of results (in order)."""
        targets: list[ProcessedTarget] = []
        seen: set[int] = set()
        for result in results:
            meta = result.task.meta or {}
            pt = meta.get("processed_target")
            if pt is not None and id(pt) not in seen:
                seen.add(id(pt))
                targets.append(pt)
        return targets

    def _finish_runs(self, results: list[ProcessingResult]) -> None:
        """Persist and announce the run(s) for a batch of just-finished results."""
        for pt in self._targets_in_results(results):
            pt.save_run_log()
            tree = pt.run_tree()
            events.publish(
                events.EVENT_RUN_FINISHED,
                {
                    "target": tree.target if tree is not None else pt.run_label(),
                    "run": tree.to_plain() if tree is not None else None,
                },
            )

    def _run_all_tasks(self, tasks: list[TaskDict], prune: bool = True) -> list[ProcessingResult]:
        """Run a batch of doit tasks and return their results.

        Args:
            tasks: The doit task dictionaries to execute.
            prune: When true (the default) shed the oldest processing contexts
                once the batch finishes, honouring ``max_contexts``.  The auto
                pipeline passes ``False`` while running pre-built targets: the
                preflight phase created every target's processing directory up
                front, so a mid-run prune could delete the (reusable) cache of a
                target that has not run yet.  That caller prunes once at the end
                of the whole run instead.
        """
        tasks = self._resolve_batch_conflicts(tasks)
        self.doit.set_tasks(tasks)
        self.results.clear()
        self._run_jobs()
        if prune:
            cleanup_old_contexts()
        return self.results

    @staticmethod
    def _resolve_batch_conflicts(tasks: list[TaskDict]) -> list[TaskDict]:
        """Drop tasks that lose an output-file conflict across a whole batch.

        ``_build_target_tasks`` already resolves a conflict *within* one
        target/session graph: it excludes the losing stage and rebuilds, so only
        the winner's branch is ever created.  Masters, however, are built one
        session at a time and then executed as a *single* doit invocation
        (``run_master_stages`` aggregates every session of a type), so two
        different sessions can still claim the same output file.  doit refuses to
        run such a graph at all -- "Two different tasks can't have a common
        target" -- which aborted the entire run (Sentry STARBASH-4F).

        Apply the same rule the per-graph resolver uses, now across the batch: a
        file is produced by the first task that claims it (the batch is in
        priority order) and any later claimant is dropped.  A task that consumes
        a file which only a dropped task would have produced is dropped too, so
        nothing is left waiting on a file that will never appear.  A file the
        loser shared with the winner is still produced by the winner, so its
        consumers keep running.
        """
        if not tasks:
            return tasks

        # The first producer of each output file wins (tasks are in priority order).
        winner: dict[str, str] = {}
        for task in tasks:
            for target in task.get("targets", []):
                winner.setdefault(target, task["name"])

        kept: dict[str, TaskDict] = {task["name"]: task for task in tasks}
        for task in tasks:
            if any(winner[target] != task["name"] for target in task.get("targets", [])):
                del kept[task["name"]]

        # Cascade: a dropped producer may have had an output no survivor makes, so
        # anything consuming such a file has to go as well.  Only files this batch
        # itself produces can become orphaned -- a dependency on an input or a
        # master from another batch is untouched.
        all_targets = {target for task in tasks for target in task.get("targets", [])}
        produced = {target for task in kept.values() for target in task.get("targets", [])}
        orphaned = all_targets - produced
        while orphaned:
            losers = [
                name
                for name, task in kept.items()
                if any(dep in orphaned for dep in (task.get("file_dep") or []))
            ]
            if not losers:
                break
            for name in losers:
                del kept[name]
            produced = {t for task in kept.values() for t in task.get("targets", [])}
            orphaned = all_targets - produced

        if len(kept) == len(tasks):
            return tasks

        dropped = [task["name"] for task in tasks if task["name"] not in kept]
        logging.warning(
            "Skipping %d task(s) that would rewrite a file another task in this run "
            "already produces: %s",
            len(dropped),
            ", ".join(dropped),
        )
        return [task for task in tasks if task["name"] in kept]

    def _create_tasks(
        self, sessions: list[SessionRow], targets: list[str | None]
    ) -> list[TaskDict]:
        """Create all processing tasks for the indicated targets.

        Args:
            targets: List of target names (normalized) to process, or None to process
            all the master frames."""

        all_tasks: list[
            TaskDict
        ] = []  # We merge all the tasks into this list - because we regenerate sb.doit.dicts each iteration
        for target in targets:
            if target:
                # we only want sessions with light frames, because other session types (bias, dark, flat) are already
                # included in our list of masters auto dependencies
                sessions_this_target = self.sb.filter_by_imagetyp(sessions, "light")

                # select sessions for this target
                sessions_this_target = self.sb.filter_sessions_by_target(
                    sessions_this_target, target
                )

                # We are processing a single target, so build the context around that, and process
                # all sessions for that target as a group
                self.init_context()
                self.sessions = sessions_this_target
                self._job_to_tasks(target, target)
                all_tasks.extend(self.tasks)
                self.doit.set_tasks([])
            else:
                for s in sessions:
                    # For masters we process each session individually
                    self.init_context()
                    self._set_session_in_context(s)
                    # Note: We need to do this early because we need to get camera_id etc... from session

                    self.sessions = [s]
                    job_desc = f"master_{s.get('id', 'unknown')}"
                    self._job_to_tasks(job_desc, None)
                    all_tasks.extend(self.tasks)
                    self.doit.set_tasks([])

        return all_tasks

    def _get_sessions_by_imagetyp(self, imagetyp: str) -> list[SessionRow]:
        """Get all sessions that are relevant for master frame generation.

        Returns:
            List of SessionRow objects for master frame sessions.
        """
        sessions = self.sb.search_session([])  # for masters we always search everything

        # Don't return any light frame sessions

        sessions = [
            s for s in sessions if get_aliases().normalize(s.get("imagetyp", "light")) == imagetyp
        ]

        return sessions

    def _remove_duplicates(self, sessions: list[SessionRow], to_check: list[SessionRow]) -> None:
        """Remove sessions from 'sessions' that are already in 'to_check' based on session ID."""
        existing_ids = {s.get("id") for s in to_check if s.get("id") is not None}
        sessions[:] = [s for s in sessions if s.get("id") not in existing_ids]

    def reindex_if_needed(self) -> bool:
        """Re-index every repo before this run, unless the user turned that off.

        Frames added to an image folder since the last index pass are invisible to
        ``search_session()``, so a stale index quietly drops a session's newest
        lights.  The ``reindex.auto`` user preference (on by default) decides
        whether a run pays for that scan.  The scan only *reports* what it is
        doing (``EVENT_REINDEX_PROGRESS`` / ``EVENT_REINDEX_FINISHED``, published
        by :meth:`Starbash.reindex_repos`) and this run's live view (CLI) or page
        (GUI) renders it, so no second Rich display is involved.

        Returns:
            True when an index pass ran.
        """
        if not auto_reindex_enabled(self.sb.user_repo):
            logging.debug("Skipping the pre-run re-index (reindex.auto = false).")
            return False

        logging.info("Re-indexing image folders before processing...")
        self.sb.reindex_repos()
        return True

    def _discover_imported_targets(self) -> dict[str, Path]:
        """Return ``{target_key: target_dir}`` for imported targets in the processed repo."""
        repo_manager = getattr(self.sb, "repo_manager", None)
        if repo_manager is None:
            return {}
        processed_repo = repo_manager.get_repo_by_kind("processed")
        if processed_repo is None:
            return {}
        root = processed_repo.get_path()
        if root is None or not root.is_dir():
            return {}

        selection = getattr(self.sb, "selection", None)
        selected_targets = {
            normalize_target_name(t) for t in (getattr(selection, "targets", None) or []) if t
        }
        discovered: dict[str, Path] = {}
        for pt in ProcessedTarget.discover(root):
            about_sec = pt.about.get("about", {}) if isinstance(pt.about, dict) else {}
            is_imported = bool(
                (isinstance(about_sec, dict) and about_sec.get("imported")) or pt.import_info()
            )
            if not is_imported:
                continue
            key = normalize_target_name(pt.name.name) or pt.name.name
            if selected_targets and key not in selected_targets:
                imp_target = normalize_target_name(str(pt.import_info().get("target") or ""))
                target_tbl = pt.about.get("target", {}) if isinstance(pt.about, dict) else {}
                about_id = (
                    normalize_target_name(str(target_tbl.get("id") or ""))
                    if isinstance(target_tbl, dict)
                    else ""
                )
                if imp_target not in selected_targets and about_id not in selected_targets:
                    continue
            discovered[key] = pt.name
        return discovered

    def run_all_stages(self) -> list[ProcessingResult]:
        """On the currently active session, run all processing stages

        * for each target in the current selection:
        *   select ONE recipe for processing that target (check recipe.auto.require.* conditions)
        *   init session context (it will be shared for all following steps) - via ProcessingContext
        *   create a temporary processing directory (for intermediate files - shared by all stages)
        *   create a processed output directory (for high value final files) - via run_stage()
        *   iterate over all light frame sessions in the current selection
        *     for each session:
        *       update context input and output files
        *       run session.light stages
        *   after all sessions are processed, run final.stack stages (using the shared context and temp dir)

        The work is split into three phases:

        1. **Masters** — generate the calibration masters (they must exist before
           the targets can select which ones to use).
        2. **Preflight** — build every target's task graph without running any
           tool.  This resolves each target's recipes and input ``requires``,
           creates its processing/output directories and writes its config, and
           tells us which master runs nothing actually needs.
        3. **Run** — execute the pre-built target tasks.  Each target keeps its
           processing directory: that directory is the *reuse cache* (see
           ``ProcessedTarget._init_processing_dir``), so deleting it after a run
           would make the next run redo every stage from scratch.  The cache is
           bounded instead by a single ``cleanup_old_contexts()`` at the very end
           of the run, which honours ``max_contexts``.

        """
        sessions = self.sb.search_session()
        # Preserve the order targets first appear in the selection (deduped), so a
        # run processes them in a stable, predictable order.
        targets: dict[str, None] = {}

        for s in sessions:
            target = s.get(get_column_name(Database.OBJECT_KEY))
            if target:
                targets[normalize_target_name(target)] = None

        imported_targets = self._discover_imported_targets()
        targets_list: list[str | None] = list(targets)
        for imp_key in imported_targets:
            if imp_key not in targets:
                targets_list.append(imp_key)

        import starbash

        results: list[ProcessingResult] = []
        auto_process_masters = starbash.process_masters and bool(sessions)
        master_results: list[ProcessingResult] = []
        if auto_process_masters:
            master_results = self.run_master_stages()
            results.extend(master_results)

        # Warn (never block) when the selected frames look too big to fit: the
        # front ends decide how to say so (issue #27).
        self._publish_disk_warning(sessions)

        # --- preflight: build the task graph for every target, run nothing ---
        # Targets run one at a time (rather than as one big doit run) so each gets
        # its own run boundary (run.started / run.finished) and the cull can be
        # published before any target task starts.
        prebuilt: dict[str | None, list[TaskDict]] = {}
        try:
            for index, t in enumerate(targets_list, start=1):
                if t is not None and t in imported_targets and t not in targets:
                    continue
                events.publish(
                    events.EVENT_PROCESS_TARGET,
                    {"target": t, "index": index, "total": len(targets_list)},
                )
                prebuilt[t] = self._create_tasks(sessions, [t])

            # Now that we know what every target needs, tell observers which
            # master runs are unneeded so they can drop them from the displayed
            # pipeline before the target runs start.
            self._publish_master_cull(
                master_results, [task for tasks in prebuilt.values() for task in tasks]
            )

            # --- run: execute the pre-built target tasks ---
            for index, t in enumerate(targets_list, start=1):
                if t is not None and t in imported_targets and t not in targets:
                    imp_dir = imported_targets[t]
                    imp_results = self.run_import(
                        imp_dir,
                        force=starbash.force_regen,
                        prompt_attribution=False,
                        index=index,
                        total=len(targets_list),
                        prune=False,
                    )
                    results.extend(imp_results)
                    continue
                events.publish(
                    events.EVENT_RUN_STARTED,
                    {"target": t or "masters", "index": index, "total": len(targets_list)},
                )
                tasks = prebuilt.get(t) or self._create_tasks(sessions, [t])
                self.processed_target = self._processed_target_of(tasks)
                # Don't prune mid-run: preflight created every target's processing
                # dir up front, so a prune here could delete the reusable cache of
                # a target we have not run yet.  One prune at the end of the run
                # applies the max_contexts bound instead.
                target_results = self._run_all_tasks(tasks, prune=False)
                results.extend(target_results)
                self._finish_runs(target_results)
                self.processed_target = None
        finally:
            self.processed_target = None
            # Apply the normal cache bound now that the whole run is over (this is
            # the run's only prune).  Runs even if a target failed, so an
            # interrupted run still bounds the cache afterwards.
            cleanup_old_contexts()

        return results

    def run_import(
        self,
        target_dir: str | Path,
        *,
        force: bool = False,
        channels_override: tuple[list[Any], dict[str, str]] | None = None,
        dataset_citation: dict[str, Any] | None = None,
        source_dir: str | None = None,
        source_url: str | None = None,
        prompt_attribution: bool = True,
        index: int = 1,
        total: int = 1,
        prune: bool = True,
    ) -> list[ProcessingResult]:
        """Import or reprocess a target folder of pre-stacked FITS and run it.

        ``sb import`` (doc/plans/import.md): ensure the channel files are in
        canonical ``stacked_<CH>.fits`` form inside ``target_dir`` (which lives
        in the ``processed`` repo for new imports), seed the graph with a
        synthetic ``stack_import`` task, and run the ordinary post-stack pipeline
        (crop -> background -> deblur/denoise -> palette -> starnet -> veralux ->
        merge_stars -> thumbnail).
        """
        import starbash
        from starbash.importing import (
            canonicalize,
            channels_from_imported,
            default_metadata,
            detect_channels,
            resolve_dataset_citation,
            seed_rows,
        )

        target_dir = Path(target_dir).expanduser().resolve()
        if not target_dir.is_dir():
            raise UserHandledError(f"Import folder does not exist: {target_dir}")

        if channels_override is not None:
            channels, original_map = channels_override
            canonical_paths = [ch.source for ch in channels]
        else:
            # A folder that already has a .starbash config is a *reprocess*: rebuild
            # the channels from the recorded block instead of re-scanning (the folder
            # now also holds generated outputs like SHO.fits, which are not channels).
            recorded = (
                channels_from_imported(target_dir)
                if (target_dir / ".starbash" / "main.toml").exists()
                else None
            )
            if recorded is not None:
                channels, original_map = recorded
                canonical_paths = [ch.source for ch in channels]
            else:
                channels = detect_channels(target_dir)
                original_map = {ch.channel: ch.source.name for ch in channels}
                canonical_paths, _ = canonicalize(target_dir, channels)

        target_hint = str(channels[0].header.get("OBJECT") or target_dir.name or "import")
        if dataset_citation is None:
            dataset_citation = resolve_dataset_citation(
                channels,
                target_name=target_hint,
                existing_sessions_toml=target_dir / ".starbash" / "sessions.toml",
                prompt_user=prompt_attribution,
            )

        shared_metadata = default_metadata(channels)
        self.import_dir = target_dir
        self._import_seed = {
            "canonical_paths": canonical_paths,
            "rows": seed_rows(canonical_paths, shared_metadata),
            "default_metadata": shared_metadata,
        }

        key = self._import_process_key(target_dir, target_dir.name or target_hint)

        saved_force = starbash.force_regen
        if force:
            starbash.force_regen = True
        try:
            events.publish(
                events.EVENT_PROCESS_TARGET,
                {"target": key, "index": index, "total": total},
            )
            pt, tasks = self._import_job(
                key,
                target_dir,
                channels,
                original_map,
                dataset_citation=dataset_citation,
                source_dir=source_dir,
                source_url=source_url,
            )

            self.processed_target = pt
            events.publish(
                events.EVENT_RUN_STARTED,
                {"target": key, "index": index, "total": total},
            )
            results = self._run_all_tasks(tasks, prune=False)
            self._finish_runs(results)
            return results
        finally:
            starbash.force_regen = saved_force
            self.import_dir = None
            self._import_seed = None
            self.processed_target = None
            if prune:
                cleanup_old_contexts()

    def _processed_target_of(self, tasks: list[TaskDict]) -> ProcessedTarget | None:
        """The :class:`ProcessedTarget` that owns a batch of tasks (or None)."""
        for task in tasks:
            pt = (task.get("meta") or {}).get("processed_target")
            if pt is not None:
                return pt
        return None

    def _publish_disk_warning(self, sessions: list[SessionRow]) -> DiskEstimate | None:
        """Warn when the selected frames look too big for the free disk space.

        A *warning*, never a gate (issue #27): the run proceeds either way, and
        the front ends decide how to say so (the CLI's run view prints it, the GUI
        puts it beside the run button and confirms before starting).

        Returns:
            The estimate when it was short of space, else ``None``.
        """
        try:
            estimate = disk_warning(self.sb, sessions)
        except Exception as exc:  # noqa: BLE001 - a warning must never break a run
            logging.debug("Could not estimate the run's disk use: %s", exc)
            return None
        if estimate is None:
            return None
        events.publish(
            events.EVENT_DISK_WARNING,
            {
                "needed": estimate.needed_bytes,
                "free": estimate.free_bytes,
                "path": str(estimate.path),
                "message": estimate.describe(),
            },
        )
        return estimate

    def _publish_master_cull(
        self,
        master_results: list[ProcessingResult],
        target_tasks: list[TaskDict],
    ) -> list[str]:
        """Announce which master runs the selected targets do not need.

        Derives, for each master run, the output files it produced, then asks
        :func:`masters_needed_by` which of those any target depends on (directly
        or transitively).  Runs whose outputs are all unneeded end up in the
        ``drop`` list of an :data:`starbash.events.EVENT_PREFLIGHT_FINISHED`.

        Returns:
            The dropped run labels (empty when everything is needed).
        """
        master_graphs: list[TaskDict] = []
        outputs_by_label: dict[str, set[str]] = {}
        for result in master_results:
            task = getattr(result, "task", None)
            if task is None:
                continue
            file_dep = list(getattr(task, "file_dep", None) or [])
            targets = list(getattr(task, "targets", None) or [])
            master_graphs.append({"file_dep": file_dep, "targets": targets})

            meta = getattr(task, "meta", None) or {}
            pt = meta.get("processed_target")
            if pt is None:
                continue
            label = pt.run_label(meta.get("context") or {})
            outputs_by_label.setdefault(label, set()).update(
                canonical_fits_path(os.path.realpath(str(p))) for p in targets
            )

        # Culling can only help when there is more than one master run to choose
        # between and at least one target whose dependencies we can match against.
        if not target_tasks or len(outputs_by_label) <= 1:
            return []

        needed = masters_needed_by(target_tasks, master_graphs)
        drop = sorted(
            label
            for label, outputs in outputs_by_label.items()
            if outputs and not (outputs & needed)
        )
        if drop:
            events.publish(events.EVENT_PREFLIGHT_FINISHED, {"drop": drop})
        return drop

    def build_all_tasks(self) -> list[TaskDict]:
        """Build the full task tree for every selected target without running it.

        Used by developer inspection commands (``sb process doit graph/list/info``) so
        those doit subcommands have the complete dependency graph to report on.
        """
        sessions = self.sb.search_session()
        targets: set[str] = set()
        for s in sessions:
            target = s.get(get_column_name(Database.OBJECT_KEY))
            if target:
                targets.add(normalize_target_name(target))

        all_tasks: list[TaskDict] = []
        if starbash.process_masters:
            all_tasks.extend(self._create_master_tasks())
        for t in targets:
            all_tasks.extend(self._create_tasks(sessions, [t]))
        return all_tasks

    def load_tasks_for_inspection(self) -> None:
        """Populate doit with the full task tree (plus the ``process_all`` aggregate task).

        Leaves the tasks loaded but unexecuted so a following doit passthrough command
        (graph, list, info, ...) can inspect them.
        """
        tasks = self.build_all_tasks()
        tasks.append(create_default_task(tasks))
        self.doit.set_tasks(tasks)

    def _set_session_in_context(self, session: SessionRow) -> None:
        """adds to context from the indicated session:

        Sets the following context variables based on the provided session:
        * target - the normalized target name of the session
        * instrument - the telescope ID for this session
        * camera_id - the camera ID for this session (cameras might be moved between telescopes by users)
        * date - the localtimezone date of the session
        * imagetyp - the imagetyp of the session
        * session - the current session row (joined with a typical image) (can be used to
        find things like telescope, temperature ...)
        * session_config - a short human readable description of the session - suitable for logs or filenames
        """
        # it is okay to give them the actual session row, because we're never using it again
        self.context["session"] = session

        target = session.get(get_column_name(Database.OBJECT_KEY))
        if target:
            self.context["target"] = normalize_target_name(target)

        metadata = session.get("metadata", {})
        # the telescope name is our instrument id
        instrument = metadata_to_instrument_id(metadata)
        if instrument:
            self.context["instrument"] = instrument

        # the FITS INSTRUMEN keyword is the closest thing we have to a default camera ID.  FIXME, let user override
        # if needed?
        # It isn't in the main session columns, so we look in metadata blob

        camera_id = metadata_to_camera_id(metadata)
        if camera_id:
            self.context["camera_id"] = camera_id

        logging.debug(f"Using camera_id={camera_id}")

        # The type of images in this session
        imagetyp = session.get(get_column_name(Database.IMAGETYP_KEY))
        if imagetyp:
            imagetyp = get_aliases().normalize(imagetyp)
            self.context["imagetyp"] = imagetyp

            # add a short human readable description of the session - suitable for logs or in filenames
            session_config = f"{imagetyp}"

            metadata = session.get("metadata", {})
            filter = metadata.get(Database.FILTER_KEY)
            if (imagetyp == "flat" or imagetyp == "light") and filter:
                # we only care about filters in these cases
                session_config += f"_{filter}"
            if imagetyp == "dark":
                exptime = session.get(get_column_name(Database.EXPTIME_KEY))
                if exptime:
                    session_config += f"_{int(float(exptime))}s"
            gain = metadata.get(Database.GAIN_KEY)
            if gain is not None:  # gain values can be zero
                session_config += f"_gain{gain}"

            self.context["session_config"] = session_config

        # a short user friendly date for this session
        date = session.get(get_column_name(Database.START_KEY))
        if date:
            # Convert ISO date to yyyy-mm-dd_hh-mm-ss format for guaranteed filename uniqueness
            from datetime import datetime

            from starbash import (
                to_shortdate,
            )  # Lazy import to avoid circular dependency

            dt = datetime.fromisoformat(date)
            self.context["datetime"] = dt.strftime("%Y-%m-%d_%H-%M-%S")

            self.context["date"] = to_shortdate(date)

    @property
    def target(self) -> dict[str, Any] | None:
        """Get the current target from the context."""
        return self.context.get("target")

    @property
    def session(self) -> dict[str, Any]:
        """Get the current session from the context."""
        return self.context["session"]

    @property
    def job_dir(self) -> Path:
        """Get the current job directory (for working/temp files) from the context."""
        d = self.context["process_dir"]  # FIXME change this to be named "job".base
        return Path(d)

    @property
    def output_file_info(self) -> FileInfo:
        """Get the current output directory (for working/temp files) from the context."""
        d = self.context["final_output"]
        return d

    def _create_master_tasks(self) -> list[TaskDict]:
        """Generate master calibration frames (bias, dark, flat).

        Returns:
            List of ProcessingResult objects, one per master frame generated.
        """
        # it is important that we make bias/dark **before** flats because we don't yet do all the task execution in one go
        results: list[TaskDict] = []
        results.extend(self._create_masters_by_type("bias"))
        results.extend(self._create_masters_by_type("dark"))
        results.extend(self._create_masters_by_type("flat"))

        return results

    def _create_masters_by_type(self, imagetyp: str) -> list[TaskDict]:
        """Generate master calibration frames (bias, dark, flat).

        Returns:
            List of ProcessingResult objects, one per master frame generated.
        """
        sessions = self._get_sessions_by_imagetyp(imagetyp)
        results = self._create_tasks(sessions, [None])

        for t in results:
            t["meta"]["is_master"] = True  # mark these as possibly uninteresting

        return results

    def run_master_stages(self) -> list[ProcessingResult]:
        """Generate master calibration frames (bias, dark, flat).

        Returns:
            List of ProcessingResult objects, one per master frame generated.
        """
        # it is important that we make bias/dark **before** flats because we don't yet do all the task execution in one go

        types = ["bias", "dark", "flat"]
        results: list[ProcessingResult] = []
        for t in types:
            # run each of the master gens sepearately - because flats might need bias/dark to be present
            batch = self._run_all_tasks(self._create_masters_by_type(t))
            results.extend(batch)
            self._finish_runs(batch)
        return results

    @property
    def tasks(self) -> list[TaskDict]:
        """Get the list of tasks generated for the current processing run."""
        return list[TaskDict](self.doit.dicts.values())

    def _add_task(self, task: TaskDict) -> None:
        """Add a task to the doit task list."""
        self.doit.add_task(task)
        self._built_tasks.append(task)

    def _run_jobs(self) -> None:
        # add a default task to run all the other tasks
        self._add_task(create_default_task(self.tasks))

        tree = to_rich_string(to_tree(self.tasks))

        logging.debug(f"Tasks:\n{tree}")

        # fire up doit to run the tasks
        # FIXME, perhaps we could run doit one level higher, so that all targets are processed by doit
        # for parallism etc...?
        # self.doit.run(["list", "--all", "--status"])

        logging.debug("Running doit tasks...")
        doit_args: list[str] = []
        if starbash.force_regen:
            doit_args.append("-a")  # force rebuild
        doit_args.append("process_all")
        result_code = self.doit.run(doit_args)  # light_{self.target}_s35

        # Start with a blank task list next time
        self.doit.dicts.clear()

        # 0 means success; 1 means a task failed, and we just include that failure in
        # our list of results.  Anything else (2 = error while running a task, 3 =
        # error before execution started) means doit rejected the graph and ran
        # nothing.  ``DoitMain`` swallows the exception that caused that, so the
        # ``last_error`` our StarbashDoit now captures is the only description of
        # *why* -- e.g. "Two different tasks can't have a common target" when two
        # stages claim the same output file.
        if result_code != 0 and result_code != 1:
            cause = getattr(self.doit, "last_error", None)
            # The user's *Cancel* reaches us as a JobCancelled raised in the task reporter,
            # which doit swallowed and reported as exit code 3.  Re-raise it so every front
            # end shows a user's decision as "Cancelled." rather than a crash (issue #28).
            cancelled = job_cancelled_cause(cause)
            if cancelled is not None:
                raise cancelled
            # A full (or vanished) disk reaches us here as doit's SQLite dependency
            # DB failing to write: doit reports exit code 3 and all we get back is a
            # bare "disk I/O error".  That is not a software bug, so say what the
            # user can actually do about it instead of filing a crash report
            # (Sentry STARBASH-4K).
            disk = disk_error_cause(cause)
            if disk is not None:
                raise DiskFullError(
                    "Starbash could not write its processing database: the disk is "
                    f"full or unavailable ({disk}).  Free up space on "
                    f"{get_user_cache_dir()} (or point the cache at a drive with "
                    "room) and run again."
                ) from cause
            detail = f": {cause}" if cause is not None else ""
            raise RuntimeError(
                f"doit processing failed with exit code {result_code}{detail}"
            ) from cause

    def _job_to_tasks(self, job_name: str, target: str | None) -> None:
        """Do processing for a particular target/master
        (i.e. all selected sessions for a particular complete processing run)."""

        with ProcessedTarget(self, target) as pt:
            pt.config_valid = False  # assume our config is not worth writing
            tasks = self._build_target_tasks(pt)
            self.doit.set_tasks(tasks)
            # self.doit.run(
            #     [
            #         "info",
            #         "process_all",  # "stack_m20",  # seqextract_haoiii_m20_s35
            #     ]
            # )
            # self.doit.run(["dumpdb"])
            pt.config_valid = True  # our config is probably worth keeping

    def _build_target_tasks(self, pt: ProcessedTarget) -> list[TaskDict]:
        """Build a target's task graph, rebuilding it when a stage conflict appears.

        Role selection happens *before* any task is created (so the branch of the
        losing implementation never materialises), but a conflict over an output
        *file* can only be seen once the tasks - and therefore the files they
        claim - exist.  When the first pass has to exclude a stage, consumers
        built in that pass were already given outputs it will never produce:
        ``crop`` multiplexes over every ``stack_.*`` output, so a stacking recipe
        that loses a conflict still shows up as a ``crop`` task on a file nobody
        will create.  doit treats the missing file as "needs running", the task
        runs and fails, and the rest of the target is abandoned.  So re-select
        with the exclusion just recorded and build again - that second pass is
        exactly the graph a subsequent run would produce.

        Every pass excludes at least one more stage, so this terminates.
        """
        for _ in range(len(self.stages) + 1):
            # Pick one implementation per stage 'role' *before* any task is created,
            # so the branch of the losing implementation never materialises and
            # downstream stages follow the winner.  This is also what lets a recipe
            # fall back to another tool when one is not installed (see
            # doc/plans/stage-roles.md).
            selection = select_stages(
                self.stages,
                is_available=self._tool_available,
                is_excluded=lambda s: is_excluded(pt.default_stages, s.get("name", "")),
            )

            # Sort what survived: a consumer's 'after' may now name a role, or a
            # dropped role member (which redirects onto the winner).
            if self.import_dir is not None:
                # Import mode: the synthetic 'stack_import' task stands in for
                # the stacker, so 'after = "stack_.*"' (and friends) must be able
                # to resolve to it.  It joins the selection for *resolution* only
                # -- it is a task, not a stage, so it must never be built here.
                selection = StageSelection(
                    stages=[*selection.stages, self._import_stage_dict()],
                    roles=selection.roles,
                    dropped=selection.dropped,
                    roles_by_stage=selection.roles_by_stage,
                )
            self._stage_selection = selection
            stages = sort_stages(selection.stages, resolve=selection.resolve)
            self.doit.set_tasks([])  # a rebuild must not keep the previous pass's tasks
            self._add_import_seed_task(pt)  # no-op outside import mode
            self._stages_to_tasks([s for s in stages if s.get("name") != "stack_import"])

            # Every stage in the merged recipe catalog gets a candidate task, but
            # only the ones whose inputs resolved do (see _create_task_dicts, which
            # skips stages with insufficient inputs).  Record the relevant ones so
            # the live run tree lists only what applies to *this* target.
            candidate_tasks = self.tasks
            if self._exclude_conflicting_stages(pt, candidate_tasks):
                continue  # that pass still consumed the excluded stage; build again

            pt.set_run_stages(tasks_to_stages(candidate_tasks))
            return self.preflight_tasks(candidate_tasks)

        raise RuntimeError(  # pragma: no cover - each pass excludes at least one stage
            "stage conflict resolution never converged"
        )

    def _import_stage_dict(self) -> StageDict:
        """The synthetic stage the seed task is tagged with (import mode only)."""
        return {
            "name": "stack_import",
            "description": "Import pre-stacked channels (this target was imported with 'sb import')",
            "outputs": [{"kind": "job"}],
        }

    def _add_import_seed_task(self, pt: ProcessedTarget) -> None:
        """Add a real doit task whose outputs are the imported channels.

        The task's name matches ``after = "stack_.*"`` (doc/plans/import.md
        §5.4), its output rows carry the seeded metadata, and its context is the
        current one plus ``final_output`` -> the import folder, so every
        downstream stage resolves exactly as after a real stack.  The seed is
        never executed: it contributes no high-value output, so ``process_all``
        does not depend on it.
        """
        if self.import_dir is None or self._import_seed is None:
            return
        from starbash.doit import FileInfo

        target = self.target or pt.name.name
        name = f"stack_import_{target}"
        base = str(self.import_dir)
        info = FileInfo(base=base, image_rows=self._import_seed["rows"])
        context = dict(self.context)
        context["input"] = {0: info}
        context["output"] = info
        context["final_output"] = info
        context["default_metadata"] = self._import_seed["default_metadata"]
        context.pop("input_files", None)
        task: TaskDict = {
            "name": name,
            # No file_dep: the canonical files are its *targets*, so listing them
            # as deps too makes doit see a self-dependency (targets claimed by
            # the task its own deps resolve to).  It is never executed anyway.
            "file_dep": [],
            "targets": [str(p) for p in self._import_seed["canonical_paths"]],
            "actions": None,
            "meta": {
                "context": context,
                "stage": self._import_stage_dict(),
                "processing": self,
                "processed_target": pt,
                "is_master": False,
            },
        }
        self.doit.add_task(task)
        self._built_tasks.append(task)

    def _import_process_key(self, import_dir: Path, target_hint: str) -> str:
        """The processing-dir key for an import: a clean target-ish name.

        Falls back to a short hash of the source path when the would-be key
        already belongs to a *different* import dir (doc/plans/import.md §10),
        so two same-basename folders never share a cache.
        """
        import hashlib

        from starbash.doit_types import get_processing_dir

        key = normalize_target_name(target_hint)
        if not key:
            key = normalize_target_name(import_dir.name) or "import"
        proc = get_processing_dir() / key
        recorded = ""
        if proc.exists():
            marker = proc / ".import-source"
            try:
                if marker.exists():
                    recorded = marker.read_text(encoding="utf-8").strip()
            except OSError:
                recorded = ""
            if recorded and Path(recorded).resolve() != import_dir.resolve():
                digest = hashlib.sha1(str(import_dir.resolve()).encode("utf-8")).hexdigest()[:8]
                logging.warning(
                    "Processing dir '%s' belongs to %s; using '%s-%s' for %s",
                    key,
                    recorded,
                    key,
                    digest,
                    import_dir,
                )
                key = f"{key}-{digest}"
        return key

    def _import_job(
        self,
        key: str,
        target_dir: Path,
        channels: list[Any],
        channel_map: dict[str, str],
        *,
        dataset_citation: dict[str, Any] | None = None,
        source_dir: str | None = None,
        source_url: str | None = None,
    ) -> tuple[ProcessedTarget, list[TaskDict]]:
        """Build the import's ProcessedTarget and full task graph (no execution)."""
        from starbash.importing import synthetic_sessions

        pt = ProcessedTarget(self, key)
        try:
            existing_info = pt.import_info()
            effective_source_dir = source_dir or (
                str(existing_info["source_dir"])
                if existing_info.get("source_dir")
                else str(target_dir)
            )
            effective_source_url = source_url or (
                str(existing_info["source_url"]) if existing_info.get("source_url") else None
            )
            pt.set_import_info(
                source_dir=effective_source_dir,
                source_url=effective_source_url,
                target=key,
                channels=channel_map,
            )
            marker = pt.name / ".import-source"
            marker.write_text(f"{target_dir}\n", encoding="utf-8")
            pt.config_valid = False

            tasks = self._build_target_tasks(pt)
            for task in tasks:
                meta = task.get("meta")
                if isinstance(meta, dict):
                    meta["is_imported"] = True
            pt.config_valid = True
        finally:
            # The pipeline multiplexed over zero sessions; install the
            # reporting-only sessions before the config is finalised (also on
            # failure, so a build error is not masked by a report-template miss).
            self.sessions = synthetic_sessions(channels, citation=dataset_citation)
            pt.close()
        return pt, tasks

    @property
    def stages(
        self,
    ) -> list[StageDict]:
        """Get all pipeline stages defined in the merged configuration.

        Results are cached after the first call for performance.
        """
        if self._stages_cache is not None:
            return self._stages_cache

        name = "stages"

        # 1. Get all pipeline definitions (the `[[stages]]` tables with name and priority).

        # FIXME this is kinda yucky.  The 'merged' repo_manage doesn't know how to merge AoT types, so we get back a list of AoT
        # we need to flatten that out into one list of dict like objects
        stages: list[AoT] = self.sb.repo_manager.merged.getall(name)
        s_unwrapped: list[StageDict] = []
        for stage in stages:
            # .unwrap() - I'm trying an experiment of not unwrapping stage - which would be nice because
            # stage has a useful 'source' backpointer.
            s_unwrapped.extend(stage)

        result = sort_stages(s_unwrapped)
        self._stages_cache = result
        return result

    def _stage_to_action(self, task: TaskDict, stage: StageDict) -> None:
        """Given a stage definition, populate the "actions" list of the task dictionary.

        Creates instances of ToolAction for the specified tool and commands.

        Args:
            task: The doit task dictionary to populate
            stage: The stage definition from TOML containing tool and script info
        """
        from starbash.doit import ToolAction

        tool_dict = get_safe(stage, "tool")
        tool_name = get_safe(tool_dict, "name")
        tool_parameters_in: dict[str, str] = tool_dict.get("parameters", {})
        tool_parameters = expand_context_dict(tool_parameters_in, self.context)
        # Stash expanded tool params for fingerprinting (config_changed)
        self.context["_tool_params_expanded"] = tool_parameters
        tool = tools.get(tool_name)
        if not tool:
            raise ValueError(f"Tool '{tool_name}' for stage '{stage.get('name')}' not found.")
        logging.debug(f"Using tool: {tool_name}")
        tool.set_defaults()

        # Allow stage to override tool timeout if specified
        tool_timeout = tool_dict.get("timeout")
        if tool_timeout is not None:
            tool.timeout = float(tool_timeout)
            logging.debug(f"Using tool timeout: {tool.timeout} seconds")

        # is the script included inline?
        script: str | list[str] | None = stage.get("script")
        if script:
            if isinstance(script, str):
                script = textwrap.dedent(script)  # it might be indented in the toml
        else:
            # try to load it from a file
            script_filename = stage.get("script-file", tool.default_script_file)
            if script_filename:
                source: Repo = stage.source  # type: ignore (was monkeypatched by repo)
                try:
                    script = source.read(script_filename)
                    try:
                        script_filename = source.resolve_path(
                            script_filename
                        )  # Try to let the tool give the full filepath in error messages
                    except Exception:
                        pass  # some repos might not be on a local disk.  In that case just use the base name
                    tool_parameters["script_file"] = str(script_filename)

                except OSError as e:
                    raise ValueError(f"Error reading script file '{script_filename}'") from e

        if script is None:
            raise ValueError(
                f"Stage '{stage.get('name')}' is missing a 'script' or 'script-file' definition."
            )

        # Need to determine the working directory (cwd)
        # If we are 'importing' session files, use None so that the script is initially in a disposable temp dir
        # otherwise use process_dir
        cwd = self.context.get("process_dir") if not self.use_temp_cwd else None

        # Create the ToolAction and add to task
        action = ToolAction(tool, commands=script, cwd=cwd, parameters=tool_parameters)
        task["actions"] = [action]

    def _add_stage_context_defs(self, stage: StageDict) -> None:
        """Add any context definitions specified in the stage to our processing context.

        Args:
            stage: The stage definition from TOML
        """
        context_defs: dict[str, Any] = stage.get("context", {})
        for key, value in context_defs.items():
            self.context[key] = value

    def _clear_context(self) -> None:
        """Clear out any session-specific context variables."""
        # since 'inputs' are session specific we erase them here, so that _create_task_dict can reinit with
        # the correct session specific files
        self.context.pop("input", None)

    def _get_prior_tasks(
        self, stage: StageDict, input: InputDef | None = None
    ) -> TaskDict | list[TaskDict] | None:
        """Get the prior tasks for the given stage based on the 'after' input definition.

        Args:
            stage: The stage definition from TOML
            input: The input whose ``after`` to follow.  A stage may consume several
                producers (the plate from ``stack_dual_duo``, the lights from
                ``light.*``); without this, every input follows the first ``after``
                and a later block is filtered against the wrong files.
        Returns:
            Note: this function will return a single TaskDict if the prior stage was not
            multiplexed, otherwise a list of TaskDicts for each multiplexed task.
            Or None if no "after" keyword was found."""
        inputs: list[InputDef] = stage.get("inputs", [])
        input_with_after = (
            input
            if input is not None and "after" in input
            else next((inp for inp in inputs if "after" in inp), None)
        )

        if not input_with_after:
            return None

        after = get_safe(input_with_after, "after")
        # ``after`` is a regex over task/stage names, and since roles exist it may
        # also name a *role* ("denoise") or a role member that did not win.  Resolve
        # it to the stages that will actually run first (doc/plans/stage-roles.md
        # §6); the resolved names are literals, so the target/session suffix can be
        # appended directly and no alternation slicing is needed.
        providers = self._stage_selection.resolve(after) if self._stage_selection else []

        if providers:
            alternation = "|".join(re.escape(name) for name in providers)
            prior_task_name = f"(?:{alternation}){self._get_unique_task_name('')}"
        else:
            # No selection available, or the pattern named nothing that will run:
            # fall back to preserving ``after`` as a regex.  Passing it through
            # ``_get_unique_task_name()`` is intended for literal task names and
            # would turn e.g. ``stack_(single|dual)_duo`` into a non-matching
            # literal prefix, so wrap the regex and keep the suffix outside the
            # alternation (``stack_(single|dual)_duo_sh2126`` must match both
            # concrete stage names).
            prior_task_name = self._get_unique_task_name(after)
            if "(" in after or "[" in after or "|" in after:
                suffix = prior_task_name[len(after) :]
                prior_task_name = f"(?:{after}){suffix}"

        # Compile the prior_task_name into a regex pattern for prefix matching.
        # The pattern from TOML may contain wildcards like "light.*" which should match
        # task names like "light_m20_s35". We anchor the pattern to match the start of the task name.
        prior_starting_pattern = re.compile(f"^{prior_task_name}")
        prior_exact_pattern = re.compile(f"^{prior_task_name}$")

        # Handle the easier 'non-multiplexed' case - the name will exactly match
        keys = self.doit.dicts.keys()
        matching_keys = [k for k in keys if prior_exact_pattern.match(k)]
        if len(matching_keys) == 1:
            return self.doit.dicts[matching_keys[0]]

        # collect all the tasks that match prior_task_pattern, in case of multiplexing
        prior_tasks = []
        cur_session_id = self.context.get("session", {}).get("id")
        matching_keys = [k for k in keys if prior_starting_pattern.match(k)]
        for key in matching_keys:
            # Checking task names is a good filter, but to prevent being confused by things like:
            # prior_task_name is 'light_m20_s3' but the key is 'light_m20_s35' we also need to
            # confirm that the session IDs match
            if (
                not cur_session_id
                or self.doit.dicts[key]["meta"]["context"].get("session", {}).get("id")
                == cur_session_id
            ):
                prior_tasks.append(self.doit.dicts[key])

        if not prior_tasks:
            hint = ""
            if self._stage_selection is not None:
                # A role nobody can implement silently removes its consumers, which
                # is otherwise invisible; say which role was expected.
                unimplemented = self._stage_selection.unimplemented_role(after)
                if unimplemented:
                    hint = f" No available stage implements role '{unimplemented}'."
            raise NoPriorTaskException(
                f"Could not find prior task '{prior_task_name}' for 'after' input.{hint}"
            )
        return prior_tasks

    def _set_context_from_prior_stage(self, stage: StageDict) -> None:
        """If we have an input section marked to be "after" some other session, try to respect that."""
        prior_tasks = self._get_prior_tasks(stage)
        if not prior_tasks:
            # We aren't after anything - just plug in some correct defaults
            self._clear_context()
        else:
            # old_session = self.context.get("session")
            # FIXME this is kinda nasty, but if the prior stage was multiplexed we just need a context from any of
            # tasks in that stage (as if we were in in stage_to_tasks just after them).  So look for one by name
            # Use the last task in the list
            multiplexed = isinstance(prior_tasks, list)
            if multiplexed:
                prior_task = prior_tasks[-1]
            else:
                prior_task = prior_tasks

            context = prior_task["meta"]["context"]
            old_session = self.context.get("session")
            self.context = _clone_context(context)

            # Don't accidentially try to copy in the prior stages input files
            self.context.pop("input_files", None)

            # We don't want downstream tasks to be confused by our transient multiplex and current stage inputs
            self.context.pop("multiplex_index", None)
            self.context.pop("stage_input", None)

            if multiplexed:
                # since we just did a nasty thing, we don't want to inadvertently think our current
                # (possibly non multiplexed) stage is tied to the prior stage's session
                self.context.pop("session", None)  # remove the just added session
                if old_session:
                    self.context["session"] = old_session  # restore our old session

    def _stage_to_tasks(self, stage: StageDict) -> None:
        """Convert the given stage to doit task(s) and add them to our doit task list.

        This method handles both single and multiplexed (per-session) stages.
        For multiplexed stages, creates one task per session with unique names.
        """
        self.stage = stage

        # Find what kinds of inputs the stage is REQUESTING
        # masters_in = inputs_by_kind(stage, "master")  # TODO: Use for input resolution
        has_session_in = len(inputs_by_kind(stage, "session")) > 0
        has_session_extra_in = len(inputs_by_kind(stage, "session-extra")) > 0

        assert (not has_session_in) or (not has_session_extra_in), (
            "Stage cannot have both 'session' and 'session-extra' inputs simultaneously."
        )

        self._add_stage_context_defs(stage)

        # If we have any session inputs, this stage is multiplexed (one task per session)
        multiplex_by_session = has_session_in or has_session_extra_in
        if multiplex_by_session:
            # Create one task per session
            for s in self.sessions:
                # Note we have a single context instance and we set session inside it
                # later when we go to actually RUN the tasks we need to make sure each task is using a clone
                # from _clone_context().  So that task will be seeing the correct context data we are building here.
                # Note: we do this even in the "session_extra" case because that code needs to know the current
                # session to find the 'previous' stage.
                self._set_session_in_context(s)

                self._create_task_dicts(stage)
        else:
            # no session for non-session-multiplex stages
            self.context.pop("session", None)

            # Single task (no multiplexing) - e.g., final stacking or post-processing
            self._create_task_dicts(stage)

    def _get_unique_task_name(self, task_name: str) -> str:
        """Generate a unique task name for the given stage and current session."""

        # include target name in the task (if we have one)
        if self.target:
            task_name += f"_{self.target}"

        # NOTE: we intentially don't use self.session because session might be None here and thats okay
        session = self.context.get("session")
        if session:
            session_id = session["id"]

            # Make unique task name by combining stage name and session ID
            task_name += f"_s{session_id}"

        # handle input by single file multiplexing
        multiplex = self.context.get("multiplex_index")
        if multiplex is not None:
            task_name += f"_i{multiplex}"

        return task_name

    def _create_task_dict(self, stage: StageDict) -> None:
        """Create a doit task dictionary for a single session in a stage.

        Args:
            stage: The stage definition from TOML
            session: The session row from the database

        Returns:
            Task dictionary suitable for doit (or None if stage cannot be processed).
        """

        task_name = self._get_unique_task_name(stage.get("name", "unnamed_stage"))

        # Add our parameters to the context (stage.repo was monkey patched by the repo manager)
        # FIXME, perhaps it makes more sense to put parameters at the 'stage' level so we don't need to do this?
        assert self.processed_target, "ProcessedTarget is guaraneed to be set here"
        # Recipes may update metadata through the application's existing database
        # connection. Keep the bound method shared across cloned task contexts.
        self.context["update_image_metadata"] = self.sb.db.update_images_metadata
        param_store = self.processed_target.parameter_store
        param_store.add_parameters_from_stage(stage.source, stage)  # pyright: ignore[reportAttributeAccessIssue]
        self.context["parameters"] = param_store.as_obj_for_stage(stage.get("name"))
        # Clear any stale expanded tool params from previous task
        self.context.pop("_tool_params_expanded", None)

        self.use_temp_cwd = False

        fallback_output: None | ImageRow = None
        try:
            # in the multiplexed case we will have already resolved the input files _once_ for
            # the various subtasks.  Otherwise do that here
            if "multiplex_index" not in self.context:
                self._resolve_all_input_files(stage)  # resolve all inputs to current stage

            file_deps = self._collect_input_files(
                stage
            )  # convert current inputs into a list of doit dependencies
        except FallbackToImageException as e:
            logging.debug(
                f"Skipping '{stage.get('name')}' using fallback file {e.image.get('path', 'unknown')}"
            )
            fallback_output = e.image
            metadata = e.image.copy()
            metadata.pop(
                "repo", None
            )  # Repo is not serializable and for some reason doit serializes this
            self.context["metadata"] = (
                metadata  # Store the image metadata so it can be used in doit_post_process
            )
            file_deps = [e.image["abspath"]]  # abspath is guaranteed to be present

        targets = self._stage_output_files(stage)

        # Resolve declared output paths to the on-disk FITS variant so doit's
        # exact-path target check accepts either ".fit" or ".fits" (Siril
        # appends its saved extension to extension-less -out paths, so a repo
        # declaring master_flat_None_gain100.fit may be written as
        # master_flat_None_gain100.fits by the installed Siril).  Without this,
        # an existing master in the other spelling looks "missing" and the
        # stage -- then everything that consumes its output (light
        # calibration, stacking, ...) -- is regenerated on every run.
        declared_targets = resolve_declared_outputs(expand_context_list(targets, self.context))

        task_dict: TaskDict = {
            "name": task_name,
            "file_dep": expand_context_list(file_deps, self.context),
            # FIXME, we should probably be using something more structured than bare filenames - so we can pass base source and confidence scores
            "targets": declared_targets,
            "meta": {
                "context": _clone_context(self.context),
                "stage": stage,  # The stage we came from - used later in culling/handling conflicts
                "processing": self,  # so doit_post_process can update progress/write-to-db etc...
                "processed_target": self.processed_target,  # so the tasks can access saved toml metadata
            },
            "clean": True,  # Let the doit "clean" command auto-delete any targets we listed
        }

        if fallback_output:
            doit_do_copy(task_dict)
            task_dict["doc"] = "Simple copy of singleton input file"
        else:
            # add the actions THIS will store a SNAPSHOT of the context AT THIS TIME for use if the task/action is later executed
            self._stage_to_action(task_dict, stage)
            stage_to_doc(task_dict, stage)  # add the doc string

        # Value-based invalidation: rebuild when effective params / tool params / script change.
        # Stored in doit.db via config_changed; downstream tasks rebuild transitively via file_dep mtimes.
        try:
            fingerprint = _stage_fingerprint(stage, self.context)
            task_dict["uptodate"] = [config_changed(fingerprint)]
        except Exception as e:
            logging.debug(f"Failed to compute fingerprint for stage '{stage.get('name')}': {e}")

        doit_post_process(task_dict)

        self._add_task(task_dict)

    def _create_task_dicts(self, stage: StageDict) -> None:
        """Create a doit task dictionaries for a possibly multiplexed input stage.

        Args:
            stage: The stage definition from TOML"""
        has_job_multiplex_in = len(inputs_with_key(stage, "multiplex")) > 0

        try:
            # We need to init our context from whatever the prior stage was using.
            self._set_context_from_prior_stage(stage)

            if not has_job_multiplex_in:
                self.context.pop("stage_input", None)  # Force new stage inputs to be resolved
                logging.debug(f"Stage '{stage.get('name')}' is not multiplexed (single task)")
                self._create_task_dict(stage)
            else:
                self._resolve_all_input_files(
                    stage
                )  # resolve all inputs to current stage (to find out inputs to multiplex)

                # This should be already defined by this point
                job_inputs: dict[Any, FileInfo] = self.context["stage_input"]
                # FIXME, we currently assume this feature is only used with the default '0' input
                multiplexed_inputs = get_safe(job_inputs, 0)
                rows = multiplexed_inputs.image_rows
                assert rows, "I think always guaranteed have image rows here?"
                logging.debug(
                    f"Stage '{stage.get('name')}' is multiplexed over {len(rows)} input file(s): "
                    f"{[r.get('path') for r in rows]}"
                )
                for index, image_row in enumerate(rows):
                    fi = FileInfo(
                        base=multiplexed_inputs.base, image_rows=[image_row]
                    )  # one image row at a time
                    job_inputs[0] = fi  # For this task we are telling it just this one file
                    self.context["multiplex_index"] = (
                        index  # let the task know we are multiplexing inputs
                    )
                    self._create_task_dict(stage)

        except NotEnoughFilesError as e:
            # if the session was empty that probably just means it was completely filtered as a bad match
            level = logging.DEBUG if len(e.files) == 0 else logging.WARNING
            logging.log(
                level,
                f"Skipping stage '{stage.get('name')}' - insufficient input files: {e}",
            )
        except NonFatalException as e:
            # A role nobody can implement removes its consumers silently, so say it
            # at INFO rather than hiding it in the debug log.
            level = (
                logging.INFO
                if isinstance(e, NoPriorTaskException) and "implements role" in str(e)
                else logging.DEBUG
            )
            logging.log(level, f"Skipping stage '{stage.get('name')}' - {e}")
        except UserHandledError as e:
            logging.warning(f"Skipping stage '{stage.get('name')}' - {e}")

        finally:
            # clean things up for any future runs
            self.context.pop("stage_input", None)
            self.context.pop("multiplex_index", None)

    def _with_defaults(self, img: ImageRow, defaults: Metadata | None = None) -> ImageRow:
        """Try to provide missing metadata for image rows.  Some imagerows are 'sparse'
        with just a filename and minor other info.  In that case try to assume the metadata matches
        the input metadata for this single pipeline of images.

        Args:
            img: The image row to complete.
            defaults: Metadata belonging to the task that produced ``img``.
                When omitted, use the current processing context.
        """
        r = (defaults if defaults is not None else self.context.get("default_metadata", {})).copy()

        # values from the passed in img override our defaults
        for key, value in img.items():
            r[key] = value

        return r

    def _import_from_prior_stages(self, input: InputDef) -> FileInfo:
        """Import and filter image data from prior stage outputs.

        This function collects image rows from the outputs of previous stages in the pipeline,
        applies any filtering requirements specified in the input definition.  If that prior stage
        had matching unfiltered inputs, we assume that stage generated **outputs** that we want.

        Args:
            input: The input definition from the stage TOML, which may contain 'requires'
                   filters to apply to the collected image rows.

        Returns:
            The FileInfo object we found a matching stage.  (from task["meta"]["context"]["output"])

        Raises:
            ValueError: If no prior tasks have image_rows in their context, or if the
                       input definition is missing required fields.
        """
        image_rows: dict[
            str, ImageRow
        ] = {}  # We use a dict[abspath -> imagerow] because there might be duplicate outputs from prior stages
        producers: dict[str, str] = {}

        assert self.stage
        prior_tasks = self._get_prior_tasks(self.stage, input=input)
        if not prior_tasks:
            raise ValueError("Input definition with 'after' must refer to a valid prior stage.")

        if not isinstance(prior_tasks, list):
            prior_tasks = [prior_tasks]

        # Skip outputs from prior stages the user excluded. Otherwise a downstream
        # multiplex (e.g. starnet after "palette.*") would create a task consuming a
        # file that will never be produced (excluding palette_sho must not schedule a
        # starnet task on SHO.fits). Filtering here also stops orphaned inputs from
        # propagating down multi-file chains, keeping the doit task graph consistent.
        pt = self.processed_target
        prior_tasks = [
            t
            for t in prior_tasks
            if not is_excluded(
                task_to_session(t) or (pt.default_stages if pt else {}),
                task_to_stage(t).get("name", ""),
            )
        ]
        if not prior_tasks:
            raise NotEnoughFilesError("All prior stages for this input were excluded", [])

        # Collect all image rows from prior stage outputs
        child_exception: Exception | None = None
        matching_input_rows: list[ImageRow] = []

        # `filename` requires match the actual files we consume (the prior stage's
        # OUTPUT names), which differ from its inputs; every other requires kind
        # (metadata/camera/unprocessed/min_count) gates on the prior stage's rich
        # INPUT rows. So split them and apply each to the correct row set.
        all_requires: list[RequireDef] = input.get("requires", [])
        filename_requires = [r for r in all_requires if r.get("kind") == "filename"]
        min_count_requires = [r for r in all_requires if r.get("kind") == "min_count"]
        gating_input: InputDef = (
            {
                **input,
                "requires": [
                    r for r in all_requires if r.get("kind") not in ("filename", "min_count")
                ],
            }
            if filename_requires or min_count_requires
            else input
        )

        base: str | None = None  # We will set base from the first matching prior task output
        for task in prior_tasks:
            task_context: dict[str, Any] = task["meta"]["context"]  # type: ignore
            task_inputs = task_context.get("input", {})

            # Look through all input types in the task context for image_rows
            for _input_type, file_info in task_inputs.items():
                if isinstance(file_info, FileInfo) and file_info.image_rows:
                    images = file_info.image_rows
                    # A multiplexed upstream stage has one task per channel.
                    # Use that task's metadata, rather than the current
                    # context's metadata (which is usually copied from the
                    # last multiplexed task), when applying metadata filters.
                    task_defaults = task_context.get("default_metadata", {})
                    images = [self._with_defaults(img, task_defaults) for img in images]
                    try:
                        task_filtered_input = filter_by_requires(gating_input, images)
                        if (
                            task_filtered_input
                        ):  # This task had matching inputs for us, so therefore we want its outputs
                            matching_input_rows.extend(task_filtered_input)
                            task_output = task_context.get("output")
                            if (
                                task_output
                                and isinstance(task_output, FileInfo)
                                and task_output.image_rows
                            ):
                                base = task_output.base
                                # filename filters select which produced files we want.
                                output_rows = task_output.image_rows
                                if filename_requires:
                                    output_rows = filter_by_requires(
                                        {"requires": filename_requires}, output_rows
                                    )
                                for img in output_rows:
                                    # Key on the canonical spelling so a consumer
                                    # asking for ``.fit`` still matches when Siril
                                    # wrote ``.fits`` (or vice versa).
                                    key = canonical_fits_path(img["abspath"])
                                    image_rows[key] = img
                                    producers[key] = task["name"]
                    except NotEnoughFilesError as e:
                        child_exception = e  # In case we need to raise later
                        # just because one prior task doesn't have what we need, we shouldn't stop looking
                        logging.debug(f"Prior task '{task['name']}' skipped, still looking... {e}")

        if child_exception and len(image_rows) == 0 and not input.get("optional", False):
            # we failed on every child, give up
            raise child_exception

        if filename_requires and len(image_rows) == 0 and not input.get("optional", False):
            # Prior outputs existed but none matched the filename filter; skip this stage.
            raise NotEnoughFilesError(
                "No prior stage outputs matched the input filename filter", []
            )

        image_rows = {
            path: row
            for path, row in image_rows.items()
            if not self._light_was_extracted(producers.get(path, ""), prior_tasks, input)
        }
        earlier = prior_tasks if isinstance(prior_tasks, list) else [prior_tasks]
        graph = [
            task
            for task in [*earlier, *getattr(self, "_built_tasks", [])]
            if isinstance(task, dict) and isinstance(task.get("meta"), dict)
        ]
        produced_by = {
            canonical_fits_path(row["abspath"]): task["name"]
            for task in graph
            if isinstance(output := task["meta"]["context"].get("output"), FileInfo)
            for row in output.image_rows or []
        }
        image_rows = self._prefer_later_matches(image_rows, produced_by, graph)
        if filename_requires and len(image_rows) == 0 and not input.get("optional", False):
            # Prior outputs existed but none matched the filename filter, or
            # every match belonged to a night channel extraction rewrote.
            raise NotEnoughFilesError(
                "No prior stage outputs matched the input filename filter", []
            )

        if min_count_requires:
            # Apply min_count to this input group's aggregate, rather than to
            # each multiplexed upstream task.  This keeps the requirement
            # scoped to one [[stages.inputs]] block, so separate input groups
            # can have independent counts.
            try:
                filter_by_requires({"requires": min_count_requires}, matching_input_rows)
            except NotEnoughFilesError:
                if not input.get("optional", False):
                    raise

        if not image_rows and input.get("optional", False):
            return FileInfo(image_rows=[], definition=input)

        sequence_provenance: dict[str, list[int]] = {}
        provenance: dict[str, int] = {}
        for task in prior_tasks:
            task_context = task["meta"]["context"]
            task_inputs = task_context.get("input", {})
            for file_info in task_inputs.values():
                if isinstance(file_info, FileInfo) and file_info.sequence_provenance:
                    sequence_provenance.update(file_info.sequence_provenance)
                if isinstance(file_info, FileInfo) and file_info.provenance:
                    provenance.update(file_info.provenance)
            task_output = task_context.get("output")
            if isinstance(task_output, FileInfo) and task_output.sequence_provenance:
                sequence_provenance.update(task_output.sequence_provenance)
            if isinstance(task_output, FileInfo) and task_output.provenance:
                provenance.update(task_output.provenance)

        return FileInfo(
            base=base,
            image_rows=list(image_rows.values()),
            definition=input,
            provenance=provenance,
            sequence_provenance=sequence_provenance or None,
            producers=producers,
        )

    @staticmethod
    def _prefer_later_matches(
        image_rows: dict[str, ImageRow],
        producers: dict[str, str],
        prior_tasks: list[TaskDict],
    ) -> dict[str, ImageRow]:
        """Drop a match only when a later match was produced from it.

        ``after = "(denoise|crop)"`` matches both. Denoise consumes blur, and
        blur consumes the crop, so the chain has to be walked: the blend wants
        the processed file. A named reference (the Ha plate ``stack_broadband``
        reads) is not input 0, so it is not a file this output replaces.
        """
        by_name = {task["name"]: task for task in prior_tasks}

        def transformed_by(task_name: str) -> set[str]:
            task = by_name.get(task_name)
            if task is None:
                return set()
            task_inputs = task["meta"]["context"].get("input", {})
            return {
                canonical_fits_path(row["abspath"])
                for key in (0, "0")
                if isinstance(file_info := task_inputs.get(key), FileInfo)
                for row in file_info.image_rows or []
            }

        earlier: set[str] = set()
        for path, task_name in producers.items():
            if path not in image_rows:
                continue
            pending = transformed_by(task_name) - {path}
            seen: set[str] = set()
            while pending:
                candidate = pending.pop()
                if candidate in seen:
                    continue
                seen.add(candidate)
                if candidate in image_rows:
                    earlier.add(candidate)
                    continue
                producer = producers.get(candidate)
                if producer:
                    pending.update(transformed_by(producer) - {candidate})
        if earlier and set(image_rows) - earlier:
            return {path: row for path, row in image_rows.items() if path not in earlier}
        return image_rows

    def _light_was_extracted(
        self, task_name: str, prior_tasks: list[TaskDict], input: InputDef
    ) -> bool:
        """Whether channel extraction rewrote the session that produced this file.

        A light stage declares ``bkg_pp_light`` for every night. Extraction
        rewrites a duo night but publishes only the new names, so the original
        is still a light output. An input that follows both stages and asks for
        the original name means the nights extraction left alone.
        """
        if not task_name.startswith("light") or "seqextract_haoiii" not in str(
            input.get("after", "")
        ):
            return False
        session_id = next(
            (
                task["meta"]["context"].get("session", {}).get("id")
                for task in prior_tasks
                if task["name"] == task_name
            ),
            None,
        )
        return any(
            task_to_stage(task).get("name") == "seqextract_haoiii"
            and task["meta"]["context"].get("session", {}).get("id") == session_id
            for task in prior_tasks
        )

    @staticmethod
    def _tool_available(tool_name: str) -> bool:
        """Whether a stage's tool is installed on this machine.

        Mirrors ``_remove_missing_tool_tasks``: a tool not in the registry counts as
        unavailable, so a stage naming an unknown tool is dropped here rather than
        failing later in ``_create_tool_action``.
        """
        if not tool_name:
            return True
        tool = tools.get(tool_name)
        return tool is not None and bool(tool.is_available)

    def _remove_missing_tool_tasks(self, tasks: list[TaskDict]) -> list[TaskDict]:
        """Drop tasks whose stage requires a tool that isn't installed.

        Tools are probed at app startup; here we reject candidate recipes whose tool is
        unavailable so processing doesn't fail mid-run. A warning is logged once per stage.
        """
        warned: set[str] = set()

        def tool_available(task: TaskDict) -> bool:
            stage = task_to_stage(task)
            tool = stage.get("tool") if hasattr(stage, "get") else None
            tool_name = tool.get("name") if isinstance(tool, dict) else None
            if not tool_name:
                # A stage with no tool (the import 'stack_import' seed) runs
                # unconditionally - mirroring _tool_available.
                return True
            tool = tools.get(tool_name)
            if tool is not None and tool.is_available:
                return True

            stage_name = stage.get("name", "unknown")
            if stage_name not in warned:
                warned.add(stage_name)
                logging.warning(
                    f"Ignoring recipe '{stage_name}' because tool '{tool_name}' is missing"
                )
            return False

        return [t for t in tasks if tool_available(t)]

    def _exclude_conflicting_stages(self, pt: ProcessedTarget, tasks: list[TaskDict]) -> bool:
        """Exclude all but one producer of each target file.

        A file may only be written by one stage.  When several stages claim the
        same one (two stacking recipes that both produce ``stacked_Ha.fits``, say)
        the first task - the list arrives in priority order - keeps it and every
        other claimant is recorded as excluded in the target's (or the session's)
        ``[[stages]]`` config, exactly as a user exclusion would be.

        Returns True when a stage was newly excluded, because the task graph the
        caller just built still contains *consumers* of that stage and has to be
        rebuilt (see ``_build_target_tasks``).
        """
        # multimap from target file to tasks that produce it
        target_to_tasks = MultiDict[TaskDict]()
        for task in tasks:
            for target in task.get("targets", []):
                target_to_tasks.add(target, task)

        newly_excluded = False
        # check for tasks that are writing to the same target (which is not allowed).  If we
        # find such tasks we'll have to pick ONE based on priority and let the user know in the future
        # they could pick something else.
        for target in target_to_tasks.keys():
            producing_tasks = target_to_tasks.getall(target)
            if len(producing_tasks) > 1:
                conflicting_stages = tasks_to_stages(producing_tasks)
                assert len(conflicting_stages) > 1, (
                    "Multiple conflicting tasks must imply multiple conflicting stages?"
                )

                names = [t["name"] for t in conflicting_stages]
                logging.debug(
                    f"Multiple stages could produce the same target '{target}': {names}, picking a default for now..."
                )
                # exclude all but the first one (highest priority)
                stages_to_exclude = conflicting_stages[1:]

                # If the producing_tasks are generating conflicting outputs, all of those tasks must be associated with the
                # same session.  Therefore we only need to update one session row (which is shared by all of them)
                session = task_to_session(producing_tasks[0])
                if not session:
                    session = pt.default_stages
                if any(
                    not is_excluded(session, stage.get("name", "")) for stage in stages_to_exclude
                ):
                    newly_excluded = True
                mark_excluded(session, stages_to_exclude)

        return newly_excluded

    @staticmethod
    def _mark_terminal_outputs(tasks: list[TaskDict]) -> None:
        """Mark tasks whose outputs are never consumed as ``file_dep`` by any later task.

        Used by :func:`starbash.doit._stamp_task_attribution` so ``ATTRPROC`` and
        JPEG EXIF ``UserComment`` are written only onto terminal target products,
        keeping intermediate ``file_dep`` FITS untouched for incremental doit runs.
        """
        all_deps = {
            canonical_fits_path(os.path.realpath(str(dep)))
            for task in tasks
            for dep in (task.get("file_dep") or [])
        }
        for task in tasks:
            meta = task.get("meta")
            if not isinstance(meta, dict):
                continue
            targets = task.get("targets") or []
            if not targets:
                meta["is_terminal_output"] = False
                continue
            terminal = {
                canonical_fits_path(os.path.realpath(str(t)))
                for t in targets
                if canonical_fits_path(os.path.realpath(str(t))) not in all_deps
            }
            meta["terminal_targets"] = terminal
            meta["is_terminal_output"] = bool(terminal)

    def preflight_tasks(self, tasks: list[TaskDict]) -> list[TaskDict]:
        """Apply the target's exclusions and tool availability to a built graph.

        A stage that loses a conflict over an output file is handled earlier, by
        ``_build_target_tasks``: that exclusion must be known *before* consumers
        are built (see ``_exclude_conflicting_stages``).
        """
        # if user has excluded any stages, we need to respect that (remove matching stages)
        tasks = remove_excluded_tasks(tasks)

        # drop any stages whose required tool isn't installed on this machine
        tasks = self._remove_missing_tool_tasks(tasks)

        self._mark_terminal_outputs(tasks)

        set_used_stages_from_tasks(tasks)

        return tasks

    def _resolve_input_files(self, input: InputDef, index: int) -> None:
        """Resolve input file paths for a stage.

        Args:
            stage: The stage definition from TOML

        """
        # FIXME: Implement input file resolution
        # - Extract inputs from stage["inputs"]
        # - For each input, based on its "kind":
        #   - "session": get session light frames from database
        #   - "master": look up master frame path (bias/dark/flat)
        #   - "job": construct path from previous stage outputs
        # - Apply input.requires filters (metadata, min_count, camera)
        # - Return list of actual file paths

        # Note: at the time of staging, we store the inputs from _this stage_ in new_input
        # later (after staging) we merge this into the prior stages inputs in commit_inputs().
        # This allows us do staging at an earlier point in the pipeline.
        ci: dict = self.context["stage_input"]

        def _resolve_input_job() -> None:
            """Resolve job-type inputs by importing data from prior stage outputs.

            For each input name specified in the input definition, this function:
            1. Imports and filters image rows from prior stages using _import_from_prior_stages
            2. Stores the resulting FileInfo in the context under context["input"][name]
            3. Collects all file paths from all imported FileInfos

            Returns:
                List of Path objects for all files imported from prior stages.
            """

            # name is optional - if missing we use the integer index as the name
            input_names: list[str] | list[int] = (
                get_list_of_strings(input, "name") if "name" in input else [index]
            )

            # Import and filter data from prior stages
            file_info = self._import_from_prior_stages(input)
            for name in input_names:
                # Store in context for script access
                ci[name] = file_info

        def _resolve_session_extra() -> None:
            # In this case our context was preinited by cloning from the stage that preceeded us in processing
            # To clean things up (before importing our real imports) we could clobber the old input section
            # ci.clear()
            # HOWEVER, I think it is useful to let later stages optionally refer to prior stage inputs (because inputs have names we can
            # use to prevent colisions).
            # In particular the "lights" input is useful to find our raw source files.

            # currently our 'output' is really just the FileInfo from the prior stage output.  Repurpose that as
            # our new input.
            file_info: FileInfo = get_safe(self.context, "output")
            file_info.definition = input  # update definition to current input

            # We don't actually use this return value, but we want an exception raised if we are missing suitable
            # prior inputs (i.e. if the current requires filters don't match anything).
            self._import_from_prior_stages(input)

            ci["extra"] = (
                file_info  # FIXME, change inputs to optionally use incrementing numeric keys instead of "default""
            )
            self.context.pop("output", None)  # remove the bogus output

        def _resolve_input_session() -> None:
            images = self.sb.get_session_images(self.session)

            # FIXME Move elsewhere. It really just just be another "requires" clause
            imagetyp = get_safe(input, "type")
            images = self.sb.filter_by_imagetyp(images, imagetyp)

            filter_by_requires(input, images)

            logging.debug(f"Using {len(images)} files as input_files")
            self.use_temp_cwd = True

            repo: Repo | None = None
            if len(images) > 0:
                ref_image = images[0]
                repo = ref_image.get("repo")  # all images will be from the same repo
                self.context["default_metadata"] = (
                    ref_image  # To allow later stage scripts info about the current script pipeline
                )

            fi = FileInfo(
                image_rows=images,
                repo=repo,
                base=f"{imagetyp}_s{self.session['id']}",  # it is VERY important that the base name include the session ID, because it is used to construct unique filenames
                definition=input,
            )
            source_images = [image for image in images if image.get("id") is not None]
            fi.sequence_provenance = {f"{fi.base}_.seq": [image["id"] for image in source_images]}
            fi.provenance = {
                image["path"]: image["id"] for image in source_images if image.get("path")
            }
            ci[imagetyp] = fi

            # The tool invocation will automatically copy any files listed in input_files
            # into the local working directory - which is what we want for 'session' inputs
            self.context["input_files"] = fi.full_paths

        def _resolve_input_master() -> None:
            imagetyp = get_safe(input, "type")
            masters = self.sb.get_master_images(imagetyp=imagetyp, reference_session=self.session)
            if not masters:
                raise UserHandledError(
                    f"No master frames of type '{imagetyp}' found for stage.  Have you already run 'sb process masters'?"
                )

            # Try to rank the images by desirability
            scored_masters = score_candidates(masters, self.session)

            if len(scored_masters) == 0:
                raise NoSuitableMastersException(imagetyp)

            # Honour a prior explicit (user) choice; otherwise take the top scorer.
            chosen, chosen_by = _pick_master(imagetyp, scored_masters, self.session)

            self.sb._add_image_abspath(
                chosen.candidate
            )  # make sure abspath is populated, we need it

            selected = chosen.candidate
            selected_master = selected["abspath"]
            path = Path(selected["path"])  # to get just the filename portion
            logging.debug(
                f"For master '{imagetyp}', using: {path.name} (score={chosen.score:.1f}, {chosen.reason})"
            )

            # so scripts can find input["bias"].base etc...
            info = FileInfo(full=selected_master, definition=input)
            # Store the candidates we considered as structured data in sessions.toml
            # (see doc/plans/session-masters.md).
            session_masters = self.session.setdefault("masters", {})
            session_masters[imagetyp] = _master_selection_table(chosen, chosen_by, scored_masters)
            ci[imagetyp] = info

        resolvers = {
            "job": _resolve_input_job,
            "session": _resolve_input_session,
            "master": _resolve_input_master,
            "session-extra": _resolve_session_extra,
        }
        kind: str = get_safe(input, "kind")
        resolver = get_safe(resolvers, kind)
        resolver()

    def _resolve_all_input_files(self, stage: StageDict) -> None:
        """Resolve input file paths for the given stage.
        This populates context["stage_input"] with all the inputs for the current stage.

        Args:
            stage: The stage definition from TOML"""
        inputs: list[InputDef] = stage.get("inputs", [])

        # Prepare for a new staging run by initing the generated inputs
        new_inputs: dict[str, FileInfo] = {}
        self.context["stage_input"] = new_inputs  # inputs for just the current stage

        for index, inp in enumerate(inputs):
            self._resolve_input_files(inp, index)

    def _collect_input_files(self, stage: StageDict) -> list[Path]:
        """Get all input file paths for the given stage.

        Args:
            stage: The stage definition from TOML"""

        # Collect all the generate inputs into a single list of files for doit
        all_input_files: list[Path] = []
        new_inputs: dict[str, FileInfo] = self.context["stage_input"]
        for inp in new_inputs.values():
            all_input_files.extend(inp.full_paths)

        # Merge the new inputs into the existing inputs in context
        existing_inputs: dict[str, FileInfo] = self.context.setdefault("input", {})
        existing_inputs.update(new_inputs)

        return all_input_files

    def _resolve_output_files(self, output: OutputDef) -> list[Path]:
        """Resolve output file paths for a stage.

        Args:
            stage: The stage definition from TOML

        Returns:
            List of absolute file paths that are outputs/targets of this stage
        """
        # FIXME: Implement output file resolution
        # - Extract outputs from stage["outputs"]
        # - For each output, based on its "kind":
        #   - "job": construct path in shared processing temp dir
        #   - "processed": construct path in target-specific results dir
        # - Return list of actual file paths

        def _resolve_files(dir: Path, output_file_info: FileInfo | None = None) -> FileInfo:
            """combine the directory with the input/output name(s) to get paths."""
            filenames: list[str] = []

            auto_prefix = output.get("auto", {}).get("prefix", "")
            auto_suffix = output.get("auto", {}).get("suffix")
            repo: Repo | None = None  # the repo for our output (assume none)
            if output_file_info:
                repo = (
                    output_file_info.repo
                )  # preserve the same repo we were using for output (if possible)

            # Note: we allow auto.suffix to be an empty string to remove suffixes
            if auto_prefix or auto_suffix is not None:
                # automatically generate filenames based on input files
                my_input = self.context["input"]  # Guaranteed to be present by now
                input_file_info: FileInfo = get_safe(
                    my_input, 0
                )  # FIXME, currently we only work with the 'default' input for this feature

                for filename in input_file_info.short_paths:
                    # change suffix: if filename already has a suffix, replace it otherwise add it
                    if auto_suffix is not None:
                        stem = Path(filename).stem
                        filename = f"{stem}{auto_suffix}"

                    generated_name = f"{auto_prefix}{filename}"
                    filenames.append(generated_name)
            else:
                # normal case - get the list of filenames from the output definition
                filenames = get_list_of_strings(output, "name")

            # filenames might have had {} variables, we must expand them before going to the actual file
            filenames = [expand_context_unsafe(f, self.context) for f in filenames]

            if not filenames:
                raise ValueError("Output definition must specify at least one file.")

            # Carry source-image identity through generated sequence outputs.
            # Intermediate Siril stages may drop frames, so merge_to() later
            # reconciles this ordered list with the preserved frame suffixes.
            source_ids: list[int] = []
            for input_info in self.context.get("input", {}).values():
                if not isinstance(input_info, FileInfo):
                    continue
                if input_info.sequence_provenance:
                    for ids in input_info.sequence_provenance.values():
                        for source_id in ids:
                            if source_id not in source_ids:
                                source_ids.append(source_id)
                elif input_info.provenance:
                    for source_id in input_info.provenance.values():
                        if source_id not in source_ids:
                            source_ids.append(source_id)

            sequence_provenance: dict[str, list[int]] = {}
            generated_provenance: dict[str, int] = {}
            for filename in filenames:
                if not filename.endswith(".seq") or not source_ids:
                    continue
                sequence_provenance[filename] = source_ids.copy()
                stem = (
                    filename[: -len("_.seq")] if filename.endswith("_.seq") else Path(filename).stem
                )
                generated_provenance.update(
                    {
                        f"{stem}_{index:05d}.fit": source_id
                        for index, source_id in enumerate(source_ids, start=1)
                    }
                )

            return FileInfo(
                repo=repo,
                base=str(dir),
                image_rows=[make_imagerow(dir, f) for f in filenames],
                provenance=generated_provenance or None,
                sequence_provenance=sequence_provenance or None,
            )

        def _resolve_output_job() -> FileInfo:
            return _resolve_files(self.job_dir)

        def _resolve_processed() -> FileInfo:
            fi = self.output_file_info
            assert fi.base, "Output FileInfo must have a base for processed output"
            return _resolve_files(Path(fi.base), fi)

        def _resolve_master() -> FileInfo:
            """Master frames and such - just a single output file in the output dir."""
            fi = self._get_output_by_repo("master")
            assert fi.base, "Output FileInfo must have a base for master output"
            assert fi.full, "Should be inited by now"
            assert fi.relative
            imagerow = {"abspath": str(fi.full), "path": fi.relative}
            fi.image_rows = [imagerow]
            return fi

        resolvers = {
            "job": _resolve_output_job,
            "processed": _resolve_processed,
            "master": _resolve_master,
        }
        kind: str = get_safe(output, "kind")
        resolver = get_safe(resolvers, kind)
        r: FileInfo = resolver()

        r.definition = output
        self.context["output"] = r
        return r.full_paths

    def _stage_output_files(self, stage: StageDict) -> list[Path]:
        """Get all output file paths for the given stage.

        Args:
            stage: The stage definition from TOML"""
        outputs: list[OutputDef] = stage.get("outputs", [])
        all_output_files: list[Path] = []
        for outp in outputs:
            output_files = self._resolve_output_files(outp)
            all_output_files.extend(output_files)
        return all_output_files

    def _stages_to_tasks(self, stages: list[StageDict]) -> None:
        """Convert the given stages to doit tasks and add them to our doit task list."""
        for stage in stages:
            self._stage_to_tasks(stage)

    def _get_output_by_repo(self, kind: str) -> FileInfo:
        """Get output paths in the context based on their kind.

        Args:
            kind: The kind of output ("job", "processed", etc.)
            paths: List of Path objects for the outputs
        """
        # Import mode (doc/plans/import.md §4 D1): the user's folder IS the
        # processed target dir, so "processed" outputs land beside the imported
        # channels and the .starbash config goes inside it.
        if kind == "processed" and self.import_dir is not None:
            import_dir = Path(self.import_dir)
            os.makedirs(import_dir, exist_ok=True)
            return FileInfo(base=str(import_dir), relative=".", repo=None)

        # Find the repo with matching kind
        dest_repo = self.sb.repo_manager.get_repo_by_kind(kind)
        if not dest_repo:
            raise_missing_repo(kind)

        repo_base = dest_repo.get_path()
        if not repo_base:
            raise ValueError(f"Repository '{dest_repo.url}' has no filesystem path")

        # try to find repo.relative.<imagetyp> first, fallback to repo.relative.default
        # Note: we are guaranteed imagetyp is already normalized
        imagetyp = self.context.get("imagetyp", "unspecified")
        repo_relative: str | None = dest_repo.get(
            f"repo.relative.{imagetyp}", dest_repo.get("repo.relative.default")
        )
        if not repo_relative:
            raise ValueError(
                f"Repository '{dest_repo.url}' is missing 'repo.relative.default' configuration"
            )

        # We support context variables in the relative path.  Only the part Starbash
        # *generates* is kept free of spaces: Siril's script parser splits arguments on
        # whitespace, so an unquoted path containing a space breaks the command (our
        # recipes quote theirs - see doc/plans/output-path-spaces.md).  The repository
        # root is the folder the **user** chose, so rewriting that would silently move
        # their outputs to a folder they did not ask for - and, with a space higher up
        # (e.g. ``C:\Users\Jane Smith``), it tried to create a directory they cannot
        # even write to (issue #33).
        repo_relative = expand_context_unsafe(repo_relative, self.context)
        repo_relative = repo_relative.replace(" ", "_")
        full_path = repo_base / repo_relative

        base_path = full_path.parent / full_path.stem
        if str(base_path).endswith("*"):
            # The relative path must be of the form foo/blah/*.fits or somesuch.  In that case we want the base
            # path to just point to that directory prefix.
            base_path = Path(str(base_path)[:-1])

        # create output directory if needed
        os.makedirs(base_path.parent, exist_ok=True)

        # Set context variables as documented in the TOML
        return FileInfo(base=str(base_path), full=full_path, relative=repo_relative, repo=dest_repo)

    def _set_output_to_repo(self, kind: str) -> None:
        """Set output paths in the context based on their kind.

        Args:
            kind: The kind of output ("job", "processed", etc.)
            paths: List of Path objects for the outputs
        """
        # Set context variables as documented in the TOML
        # FIXME, change this type from a dict to a dataclass?!? so foo.base works in the context expanson strings
        self.context["output"] = self._get_output_by_repo(kind)

    def _set_output_by_kind(self, kind: str) -> None:
        """Set output paths in the context based on their kind.

        Args:
            kind: The kind of output ("job", "processed", "master" etc...)
            paths: List of Path objects for the outputs
        """
        if kind == "job":
            raise NotImplementedError("Setting 'job' output kind is not yet implemented")
        else:
            # look up the repo by kind
            self._set_output_to_repo(kind)

            # Store that FileInfo so that any task that needs to know our final output dir can find it.  This is useful
            # so we can read/write our per-target .starbash/main.toml file...
            self.context["final_output"] = self.context["output"]


# ---------------------------------------------------------------------------
# Planning one target (issue #27)
# ---------------------------------------------------------------------------


def _context_target_dir(proc: Processing) -> str:
    """The output directory the planner resolved for its target.

    ``Processing`` records it in the context while planning (``_set_output_by_kind``
    -> ``_get_output_by_repo``), so this is the target's real directory even when
    the graph came out empty (e.g. no calibration frames yet).
    """
    base = getattr(proc.context.get("output"), "base", None)
    return str(base) if base else ""


def plan_target(sb: Starbash, target: str) -> TargetPlan:
    """Work out what a run of ``target`` would do, running no tool.

    Builds the target's task graph - the same preflight a run performs - which
    materializes its ``.starbash`` config (where the Targets screen keeps its
    options) and then reports the stages and size.

    Safe for a target that has never been processed: that is the point (issue
    #27) - it lets the options be set *before* the first run.  It lives here, not
    in :mod:`starbash.plan`, because building the graph is what ``Processing``
    does (and ``plan`` must stay importable without ``doit``).
    """
    name = normalize_target_name(target)
    target_dir = ""
    with Processing(sb) as proc:
        proc.planning = True
        try:
            proc._create_tasks(sb.search_session(), [name])
        except Exception as exc:  # noqa: BLE001 - a partial plan is still useful
            # Planning is best-effort.  ``ProcessedTarget.__init__`` writes the
            # target's config (with every stage) before anything can fail, and
            # that config is all the explorer needs - so a target with no indexed
            # sessions, or no calibration yet, still gets editable options.
            logging.debug("Planning %s was partial: %s", name, exc)
        target_dir = _context_target_dir(proc)

    match = next((t for t in summarise_selection(sb).targets if t.name == name), None)
    stages: list[str] = []
    processed = False
    path = Path(target_dir) if target_dir else None
    if path is not None and path.is_dir():
        opened = ProcessedTarget.open(path)
        stages = [stage for stage, _excluded in opened.stage_entries()]
        processed = opened.has_run

    return TargetPlan(
        target=name,
        path=target_dir,
        stages=stages,
        sessions=match.sessions if match else 0,
        frames=match.frames if match else 0,
        processed=processed,
    )
