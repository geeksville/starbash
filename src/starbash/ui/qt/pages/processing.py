"""Run the automated pipeline with a live task tree and progress bar.

Nothing here polls: the core publishes tool output, task transitions and stage
results on the event bus, and this page renders them as they arrive.  Tool output
lands under the *task* node it belongs to, inside a collapsible ``Log`` node, so
the tree *is* the log.

Cells that point at a file (a stage's recipe, a task's outputs) are underlined
links: clicking one opens it with the desktop's default application, and resting
the cursor on it pops up an in-process preview (see
:mod:`starbash.ui.qt.widgets.hover_preview`).
"""

from __future__ import annotations

import logging
import traceback

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from starbash import events
from starbash.plan import disk_warning, summarise_selection
from starbash.preferences import confirm_above_sessions
from starbash.run_state import LOG_TAIL_LINES, RunStatus
from starbash.ui.qt.jobs import process_job
from starbash.ui.qt.pages.base import Page
from starbash.ui.qt.widgets.busy_indicator import Spinner
from starbash.ui.qt.widgets.file_links import LinkDecorator, set_link

__all__ = ["ProcessingPage"]

#: Status -> foreground colour for the run tree.
_STATUS_COLORS: dict[RunStatus, str] = {
    RunStatus.PENDING: "#8b949e",
    RunStatus.RUNNING: "#39c5cf",
    RunStatus.OK: "#3fb950",
    RunStatus.SKIPPED: "#d29922",
    RunStatus.FAILED: "#f85149",
    RunStatus.EXCLUDED: "#6e7681",
}

#: How many live tool-log lines to keep under one task's ``Log`` node.
_LOG_LIMIT = LOG_TAIL_LINES

_DIM = "#8b949e"

#: Item-data roles, so nodes can be found again after a tree rebuild.
_ROLE_KIND = Qt.ItemDataRole.UserRole
_ROLE_NAME = Qt.ItemDataRole.UserRole + 1

#: Label of the collapsed group that holds every master (calibration) run.
_MASTERS_LABEL = "Masters"

#: Node kinds stored in ``_ROLE_KIND``.
_KIND_GROUP = "group"
_KIND_STAGE = "stage"
_KIND_TASK = "task"
_KIND_LOG = "log"


class _RunTree(QTreeWidget):
    """A two-column run tree that starts with a ~50/50 column split.

    The first column holds target/stage/task names and is unreadable when it is
    squeezed, so it is given half the viewport the first time the tree is shown.
    After that the divider can be dragged freely (the last column then stretches
    to fill the remaining space).
    """

    def __init__(self) -> None:
        super().__init__()
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        self._split_applied = False

    def showEvent(self, event: object) -> None:  # noqa: N802 - Qt API
        """Apply the initial split once the tree is actually laid out."""
        super().showEvent(event)  # type: ignore[arg-type]
        if not self._split_applied:
            QTimer.singleShot(0, self._apply_initial_split)

    def _apply_initial_split(self) -> None:
        """Give the first column half the viewport (once)."""
        if self._split_applied:
            return
        width = self.viewport().width()
        if width < 200:  # not laid out yet; the next show will retry
            return
        self._split_applied = True
        self.setColumnWidth(0, int(width * 0.5))


class ProcessingPage(Page):
    """Trigger a processing run and watch it happen, live."""

    nav_title = "Processing"
    subtitle = "Run the automated pipeline and watch every stage, tool and log line."

    def _build(self) -> None:
        self._worker = None
        #: True while a run is in flight, so ``refresh`` never re-enables the
        #: run button underneath it.
        self._busy = False
        self._targets: dict[str, QTreeWidgetItem] = {}
        #: Labels known to be master (calibration) runs, i.e. rows under ``Masters``.
        self._masters: set[str] = set()
        #: The collapsed ``Masters`` group, created when the first master run appears.
        self._masters_group: QTreeWidgetItem | None = None
        #: (target, stage, task) of the doit task running right now.
        self._running: tuple[str, str, str] | None = None

        layout = QVBoxLayout(self)
        layout.addLayout(self.heading())

        self._run = QPushButton("Run auto pipeline")
        self._run.setObjectName("Primary")
        self._run.clicked.connect(self.start_run)

        # A compact arc shown while a run is in flight, so a long (or slow to
        # start) job is obviously "doing something" without freezing the row.  It
        # always keeps its slot (it just paints nothing when idle), so the buttons
        # beside it never jump when the run begins.
        self._spinner = Spinner()

        self._cancel = QPushButton("Cancel")
        self._cancel.setEnabled(False)
        self._cancel.clicked.connect(self._on_cancel)

        # Masters-only processing is deliberately CLI-only (`sb process masters`)
        # - there is no button for it here.
        # What the current selection resolves to (issue #27): a run follows
        # `sb select`, which a highlight on another page does not change, so the
        # page says out loud what it is about to do.
        self._summary = QLabel("")
        self._summary.setObjectName("PageSubtitle")
        self._summary.setWordWrap(True)

        bar = QHBoxLayout()
        bar.addWidget(self._run)
        bar.addWidget(self._spinner)
        bar.addWidget(self._cancel)
        bar.addWidget(self._summary, 1)
        layout.addLayout(bar)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        self._caption = QLabel("Idle.")
        self._caption.setObjectName("PageSubtitle")
        layout.addWidget(self._caption)

        self._tasks = _RunTree()
        self._tasks.setObjectName("processingTree")
        self._tasks.setHeaderLabels(["Target / stage / task", "Status / details"])
        self._tasks.setAlternatingRowColors(True)
        layout.addWidget(self._tasks, 1)

        #: Link cells open with the OS handler and preview in-process on hover.
        self._links = LinkDecorator(self._tasks, parent=self, on_status=self.status.emit)

        if self.bus is not None:
            self.bus.received.connect(self._on_event)  # type: ignore[attr-defined]

    # --- public handles ---------------------------------------------------
    @property
    def run_button(self) -> QPushButton:
        """The *Run auto pipeline* button — the movie script's handle for it.

        It cannot carry an ``objectName`` of its own (it is ``#Primary``, and a widget
        has one ``objectName``), so it is reached through this accessor instead — see
        ``doc/plans/gui-integration-video.md`` §6.
        """
        return self._run

    @property
    def cancel_button(self) -> QPushButton:
        """The *Cancel* button beside the run button — same §6 workaround as the
        run button (no ``objectName`` of its own)."""
        return self._cancel

    @property
    def caption_label(self) -> QLabel:
        """The one-line run caption (e.g. ``Idle.``) — same §6 workaround as above:
        it is ``#PageSubtitle``, so its ``objectName`` is spoken for."""
        return self._caption

    @property
    def summary_label(self) -> QLabel:
        """The *what will run* line beside the run button (issue #27) — same
        ``#PageSubtitle`` workaround as :attr:`caption_label`."""
        return self._summary

    def refresh(self) -> None:
        """Show what the current selection would process, and gate the run button.

        The run follows the *selection* (``sb select``), which a row highlight on
        another page does not change, so the page says out loud what it is about
        to do — and refuses to start a run that would do nothing (issue #27).
        """
        try:
            summary = summarise_selection(self.sb)
        except Exception as exc:  # noqa: BLE001 - a broken read must not break the page
            self._summary.setText(f"Could not summarise the selection: {exc}")
            return

        self._summary.setText(summary.describe())
        if not self._busy:
            self._run.setEnabled(not summary.is_empty)

    # --- actions ----------------------------------------------------------
    def start_run(self) -> None:
        """Clear the last run's view and start processing in the background.

        Public so the setup wizard can hand the user straight to a run ("Process
        all my targets") without them hunting for the button.
        """
        try:
            # Warn before committing to a run that looks too big for the disk, but
            # never block it (issue #27).
            warning = disk_warning(self.sb)
            if warning is not None and not self._confirm_low_disk(warning.describe()):
                return

            # A run big enough to take hours is worth an "are you sure?"; a small one
            # is not worth interrupting for (issue #27).
            if not self._confirm_large_run():
                return
        except Exception as exc:  # noqa: BLE001 - a click must never die silently
            self._report_start_failure(exc)
            return

        self._busy = True
        self._tasks.clear()
        self._targets.clear()
        self._masters.clear()
        self._masters_group = None
        self._running = None
        self._links.dismiss()
        self._progress.setRange(0, 0)  # indeterminate until a tool reports a percentage
        self._caption.setText("Starting…")

        self._run.setEnabled(False)
        self._cancel.setEnabled(True)
        self._spinner.start()

        self._worker = self.start_job(
            lambda report, token: process_job(report, token),
            on_progress=self._on_progress,
            on_finished=self._on_finished,
            on_failed=self._on_failed,
        )

    def _report_start_failure(self, exc: Exception) -> None:
        """Say why a run cannot start, instead of leaving the click looking broken.

        Issue #36: with the cache folder unreachable, ``disk_warning`` raised inside the
        click handler; PySide printed the traceback to a console a GUI user does not
        have, so the click did nothing at all and the button looked broken.  The run
        genuinely cannot work without its cache folder, so the reason is shown - and
        logged, so a genuine bug is not hidden - and no run is started.
        """
        logging.error("Could not start a run:\n%s", traceback.format_exc())
        message = str(exc) or exc.__class__.__name__
        self._caption.setText(f"Cannot start the run: {message}")
        self.status.emit(message)
        self.show_error(message, "Cannot start the run")

    def _confirm_low_disk(self, message: str) -> bool:
        """Ask before a run that looks too big for the free space (issue #27).

        A *warning*, not a gate: the default is to continue, so the user only has
        to click through if they really do not have the room.
        """
        answer = QMessageBox.warning(
            self,
            "Low disk space",
            f"{message}\n\nStart the run anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_big_run(self, message: str) -> bool:
        """Ask before a long run (issue #27).  The default is to continue."""
        answer = QMessageBox.question(
            self,
            "Start a large run?",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_large_run(self) -> bool:
        """Ask before a run big enough to be worth interrupting for (issue #27).

        ``process.confirm_above_sessions`` sets the threshold (default 50): a small
        run is quick, so stopping it to ask is pure friction, while a big one can
        take hours.  ``0`` disables the prompt entirely.

        Returns:
            ``True`` when the run should proceed - it is small enough, the prompt is
            off, or the user said yes.
        """
        threshold = confirm_above_sessions(self.sb.user_repo)
        if threshold <= 0:
            return True
        try:
            summary = summarise_selection(self.sb)
        except Exception as exc:  # noqa: BLE001 - a broken read must not block a run
            logging.debug("Could not summarise the selection: %s", exc)
            return True
        if summary.sessions <= threshold:
            return True
        return self._confirm_big_run(
            f"About to process {summary.sessions} sessions across "
            f"{len(summary.targets)} target(s) — this can take a long time.\n\n"
            "Start it anyway?"
        )

    def _on_cancel(self) -> None:
        if self._worker is not None:
            self._worker.token.cancel()  # type: ignore[attr-defined]
            self._caption.setText("Cancelling at the next phase boundary…")

    # --- job callbacks ----------------------------------------------------
    def _on_progress(self, payload: object) -> None:
        self._caption.setText(str(payload))

    def _on_finished(self, result: object) -> None:
        self._finish()
        if isinstance(result, dict):
            message = str(result.get("message", "Done."))
            self._caption.setText(message)
        self.status.emit("Processing finished.")

    def _on_failed(self, message: str) -> None:
        self._finish()
        self._caption.setText(f"Failed: {message}")
        self.status.emit("Processing failed.")

    def _finish(self) -> None:
        self._busy = False
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        self._cancel.setEnabled(False)
        self._spinner.stop()
        # Re-enable the button only if there is still something to run (issue #27).
        self.refresh()

    # --- core event rendering --------------------------------------------
    def _on_event(self, kind: str, data: dict) -> None:
        """Render one event published by the core."""
        if kind == events.EVENT_PROCESS_TARGET:
            label = data.get("target") or "masters"
            self._caption.setText(f"Target {data.get('index')}/{data.get('total')}: {label}")
            # A new target starts its own progress: the pre-run index pass (see
            # Processing.reindex_if_needed) may have left the bar full, and a stage
            # that reports no percentage must not then look finished.
            self._progress.setRange(0, 0)
        elif kind == events.EVENT_RUN_STARTED:
            target = str(data.get("target") or "masters")
            is_master = bool(data.get("is_master", False))
            self._ensure_target(target, is_master=is_master).setExpanded(True)
        elif kind == events.EVENT_TASK_STARTED:
            self._on_task_started(data)
        elif kind == events.EVENT_TASK_FINISHED:
            self._on_task_finished(data)
        elif kind == events.EVENT_TOOL_OUTPUT:
            stream = str(data.get("stream") or "")
            # Structured streams (e.g. "stdout.json") are protocol frames, not log
            # text; their useful content already arrives as EVENT_TOOL_PROGRESS.
            if not events.is_structured_stream(stream):
                self._append_log_line(str(data.get("line", "")), error=stream == "stderr")
        elif kind == events.EVENT_TOOL_PROGRESS:
            self._on_tool_progress(data)
        elif kind in (events.EVENT_STAGE_RESULT, events.EVENT_RUN_FINISHED):
            self._render_run(data.get("run"))
            notes = getattr(data.get("result"), "notes", None)
            if notes:
                self._caption.setText(str(notes))
        elif kind == events.EVENT_PREFLIGHT_FINISHED:
            self._on_preflight_finished(data)
        elif kind == events.EVENT_DISK_WARNING:
            # A warning, not a failure: the run carries on (issue #27).  It lands
            # beside the run button, where the *what will run* line lives.
            message = str(data.get("message") or "Low disk space.")
            self._summary.setText(message)
            self.status.emit(message)
        elif kind == events.EVENT_REINDEX_PROGRESS:
            # The pre-run index pass (see Processing.reindex_if_needed) reports the
            # same events as the Repositories page's re-index button.
            done = int(data.get("done") or 0)
            total = int(data.get("total") or 0)
            if total:
                self._progress.setRange(0, total)
                self._progress.setValue(done)
            self._caption.setText(f"Indexing {data.get('repo') or ''} — {done}/{total}")
        elif kind == events.EVENT_REINDEX_FINISHED:
            self._caption.setText(f"Indexed {data.get('indexed') or 0} file(s).")

    def _on_tool_progress(self, data: dict) -> None:
        """Reflect a tool's streamed progress (and phase message) live.

        ``percent`` is optional: rc-astro's ``status`` lines carry only a
        message, so a message-only update must not reset the bar to zero.
        """
        percent = data.get("percent")
        if percent is not None:
            self._progress.setRange(0, 100)
            self._progress.setValue(int(percent))
        message = data.get("message")
        if message and self._running is not None:
            item = self._task_item(*self._running)
            if item is not None:
                item.setText(1, str(message))

    def _on_preflight_finished(self, data: dict) -> None:
        """Drop master runs that planning found no target depends on."""
        dropped: list[str] = []
        for label in data.get("drop", []):
            self._drop_run(str(label))
            dropped.append(str(label))
        # If a removed run was somehow still the active one, stop attributing
        # further log lines to a row that no longer exists.
        if self._running is not None and self._running[0] in dropped:
            self._running = None

    def _drop_run(self, label: str) -> None:
        """Remove one run's row (dropping the ``Masters`` group if it empties)."""
        item = self._targets.pop(label, None)
        self._masters.discard(label)
        if item is None:
            return
        parent = item.parent()
        if parent is None:
            index = self._tasks.indexOfTopLevelItem(item)
            if index >= 0:
                self._tasks.takeTopLevelItem(index)
            return
        parent.removeChild(item)
        # A group with no runs left is an empty container, so it goes too.
        if parent.data(0, _ROLE_KIND) == _KIND_GROUP and parent.childCount() == 0:
            self._masters_group = None
            index = self._tasks.indexOfTopLevelItem(parent)
            if index >= 0:
                self._tasks.takeTopLevelItem(index)

    def _masters_item(self) -> QTreeWidgetItem:
        """Return (creating if needed) the collapsed top-level ``Masters`` group."""
        if self._masters_group is None:
            group = QTreeWidgetItem([_MASTERS_LABEL, ""])
            group.setData(0, _ROLE_KIND, _KIND_GROUP)
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            # Dim, so a container reads differently from a target's run row.
            group.setForeground(0, QBrush(QColor(_DIM)))
            self._tasks.addTopLevelItem(group)
            # Collapsed by default: master runs are many and rarely what the user
            # is watching, so the group opens only when asked to.
            group.setExpanded(False)
            self._masters_group = group
        return self._masters_group

    def _ensure_target(self, target: str, *, is_master: bool = False) -> QTreeWidgetItem:
        """Return (creating if needed) the row for a target or a master run.

        Master (calibration) runs are nested under the collapsed ``Masters``
        node instead of sitting at the top level beside the targets: there are
        usually many of them and they crowd out what the user came to watch.
        """
        if is_master:
            # Sticky: a task event can report master-ness before any run
            # snapshot does, and a row must never be grouped twice.
            self._masters.add(target)
        item = self._targets.get(target)
        if item is None:
            item = QTreeWidgetItem([target, ""])
            font = item.font(0)
            font.setBold(True)
            item.setFont(0, font)
            self._targets[target] = item
            self._file_run(target, item)
        elif item.parent() is None and target in self._masters:
            # Created earlier from an event that did not yet know it was a
            # master run; move it where it belongs.
            index = self._tasks.indexOfTopLevelItem(item)
            if index >= 0:
                self._tasks.takeTopLevelItem(index)
            self._file_run(target, item)
        return item

    def _file_run(self, target: str, item: QTreeWidgetItem) -> None:
        """File a run row under the ``Masters`` group, or at the top level."""
        if target in self._masters:
            self._masters_item().addChild(item)
        else:
            self._tasks.addTopLevelItem(item)

    def _scroll_to(self, item: QTreeWidgetItem) -> None:
        """Bring a row into view, unless the user has not opened its parents.

        Qt's ``scrollToItem`` *expands* collapsed parents on the way (its default
        ``EnsureVisible`` hint), which would pop the ``Masters`` group open behind
        the user's back on every live log line.  A row the user cannot see is
        simply not scrolled to.
        """
        parent = item.parent()
        while parent is not None:
            if not parent.isExpanded():
                return
            parent = parent.parent()
        self._tasks.scrollToItem(item)

    def _render_run(self, run: object) -> None:
        """Rebuild a target's subtree from a plain run-tree snapshot."""
        if not isinstance(run, dict):
            return
        # The items are about to be replaced, so any preview is now stale.
        self._links.dismiss()
        target = str(run.get("target") or "masters")
        is_master = bool(run.get("is_master", False))
        root = self._ensure_target(target, is_master=is_master)
        root.takeChildren()

        if run.get("output_url"):
            root.setText(1, "output →")
            set_link(root, 1, run.get("output_url"))

        for stage in run.get("stages", []):
            if not isinstance(stage, dict):
                continue
            status = RunStatus(stage.get("status", RunStatus.PENDING))
            stage_item = QTreeWidgetItem([self._stage_label(stage, status), status.label])
            stage_item.setData(0, _ROLE_KIND, _KIND_STAGE)
            stage_item.setData(0, _ROLE_NAME, str(stage.get("name") or ""))
            self._apply_status(stage_item, status)
            # A stage links to the recipe (or target config) that defines it.
            set_link(stage_item, 0, stage.get("recipe_url") or stage.get("config_url"))
            root.addChild(stage_item)
            # Keep stages open so their tasks (and each task's Log) are visible.
            stage_item.setExpanded(True)

            tasks = [task for task in stage.get("tasks", []) if isinstance(task, dict)]
            for task in tasks:
                self._add_task_rows(task, stage_item)

            # A stage with no tasks (rare) still shows its own flat logs/outputs.
            if not tasks:
                for line in stage.get("logs", []):
                    log_item = QTreeWidgetItem([f"    {line}", ""])
                    log_item.setForeground(0, QBrush(QColor(_DIM)))
                    stage_item.addChild(log_item)
                self._add_output_rows(stage.get("outputs"), stage_item)

        # Real targets open; master (calibration) runs stay collapsed — there are
        # usually many of them and they are rarely what the user is looking at.
        root.setExpanded(not is_master)
        self._scroll_to(root)

    def _add_task_rows(self, task: dict, stage_item: QTreeWidgetItem) -> None:
        """Add one task row, plus its collapsible ``Log`` and output rows.

        Output files are added as siblings of the ``Log`` node (one row each),
        rather than nested inside a wrapper ``Out`` node, so a task's outputs sit
        at the same level as its log.
        """
        tstatus = RunStatus(task.get("status", RunStatus.PENDING))
        label = str(task.get("title") or task.get("name") or "task")
        details = tstatus.label
        if task.get("session"):
            details = f"{task['session']} — {details}"
        task_item = QTreeWidgetItem([f"    {label}", details])
        task_item.setData(0, _ROLE_KIND, _KIND_TASK)
        task_item.setData(0, _ROLE_NAME, str(task.get("name") or label))
        self._apply_status(task_item, tstatus)
        stage_item.addChild(task_item)

        logs = [str(line) for line in task.get("logs", [])]
        if logs or tstatus in (RunStatus.RUNNING, RunStatus.FAILED):
            log_node = QTreeWidgetItem(["      Log", ""])
            log_node.setData(0, _ROLE_KIND, _KIND_LOG)
            log_node.setForeground(0, QBrush(QColor(_DIM)))
            for line in logs:
                row = QTreeWidgetItem([f"        {line}", ""])
                row.setForeground(0, QBrush(QColor(_DIM)))
                log_node.addChild(row)
            # The running task's log is open; a finished one is closed (unless it
            # failed, where the error should stay visible).  Set this *after*
            # attaching - an unattached item cannot hold expansion state.
            task_item.addChild(log_node)
            log_node.setExpanded(tstatus in (RunStatus.RUNNING, RunStatus.FAILED))

        outputs = task.get("outputs", [])
        self._add_output_rows(outputs, task_item)

        task_item.setExpanded(
            bool(logs or outputs or tstatus in (RunStatus.RUNNING, RunStatus.FAILED))
        )

    # --- links ------------------------------------------------------------
    def _add_output_rows(self, outputs: object, parent: QTreeWidgetItem) -> None:
        """Add one linkable row per output file, directly under ``parent``.

        Outputs are *not* wrapped in an ``Out`` node: each file is a sibling of
        the task's ``Log`` node, on the same level as it.
        """
        if not isinstance(outputs, list):
            return
        for ref in outputs:
            if isinstance(ref, dict):
                parent.addChild(self._file_row(ref))

    @staticmethod
    def _file_row(ref: dict) -> QTreeWidgetItem:
        """A linkable row (label + URL) for one output file ref."""
        url = ref.get("url")
        item = QTreeWidgetItem([f"      {ref.get('label', '')}", str(url or "")])
        set_link(item, 0, url)
        set_link(item, 1, url)
        return item

    def _stage_item(self, target: str, stage: str) -> QTreeWidgetItem | None:
        """Find a stage row under a target (used for live log attribution)."""
        root = self._targets.get(target)
        if root is None:
            return None
        for index in range(root.childCount()):
            child = root.child(index)
            if (
                child is not None
                and child.data(0, _ROLE_KIND) == _KIND_STAGE
                and child.data(0, _ROLE_NAME) == stage
            ):
                return child
        return None

    def _ensure_stage_item(
        self, target: str, stage: str, *, is_master: bool = False
    ) -> QTreeWidgetItem:
        """Return (creating if needed) a stage row, so live logs have a home."""
        root = self._ensure_target(target, is_master=is_master)
        item = self._stage_item(target, stage)
        if item is None:
            item = QTreeWidgetItem([f"{RunStatus.RUNNING.glyph} {stage}", ""])
            item.setData(0, _ROLE_KIND, _KIND_STAGE)
            item.setData(0, _ROLE_NAME, stage)
            self._apply_status(item, RunStatus.RUNNING)
            root.addChild(item)
            item.setExpanded(True)
        return item

    def _task_item(self, target: str, stage: str, task: str) -> QTreeWidgetItem | None:
        """Find a task row under a stage (used for live log attribution)."""
        stage_item = self._stage_item(target, stage)
        if stage_item is None:
            return None
        for index in range(stage_item.childCount()):
            child = stage_item.child(index)
            if (
                child is not None
                and child.data(0, _ROLE_KIND) == _KIND_TASK
                and child.data(0, _ROLE_NAME) == task
            ):
                return child
        return None

    def _log_item(self, target: str, stage: str, task: str) -> QTreeWidgetItem | None:
        """Find the ``Log`` node of a task (used for live log attribution)."""
        task_item = self._task_item(target, stage, task)
        if task_item is None:
            return None
        for index in range(task_item.childCount()):
            child = task_item.child(index)
            if child is not None and child.data(0, _ROLE_KIND) == _KIND_LOG:
                return child
        return None

    def _on_task_started(self, data: dict) -> None:
        """Create the running task's row (with an open ``Log``) so lines can land."""
        target = str(data.get("target") or "masters")
        stage = str(data.get("stage") or "")
        task = str(data.get("task") or "")
        title = str(data.get("title") or task or "task")
        is_master = bool(data.get("is_master", False))
        self._caption.setText(f"Running: {title}")

        if not stage or not task:
            self._running = None
            return
        self._running = (target, stage, task)

        stage_item = self._ensure_stage_item(target, stage, is_master=is_master)
        task_item = self._task_item(target, stage, task)
        if task_item is None:
            task_item = QTreeWidgetItem([f"    {title}", RunStatus.RUNNING.label])
            task_item.setData(0, _ROLE_KIND, _KIND_TASK)
            task_item.setData(0, _ROLE_NAME, task)
            self._apply_status(task_item, RunStatus.RUNNING)
            stage_item.addChild(task_item)
        task_item.setExpanded(True)

        log_item = self._log_item(target, stage, task)
        if log_item is None:
            log_item = QTreeWidgetItem(["      Log", ""])
            log_item.setData(0, _ROLE_KIND, _KIND_LOG)
            log_item.setForeground(0, QBrush(QColor(_DIM)))
            task_item.insertChild(0, log_item)
        log_item.setExpanded(True)
        self._scroll_to(task_item)

    def _on_task_finished(self, data: dict) -> None:
        """Close the finished task's ``Log`` node (a failure keeps it open)."""
        running = self._running
        self._running = None
        if running is None:
            return
        log_item = self._log_item(*running)
        if log_item is None:
            return
        log_item.setExpanded(data.get("success") is False)

    def _append_log_line(self, line: str, *, error: bool = False) -> None:
        """Append a streamed tool/log line under the running task's ``Log`` node."""
        if not line or self._running is None:
            return
        log_item = self._log_item(*self._running)
        if log_item is None:
            return

        item = QTreeWidgetItem([f"        {line}", ""])
        item.setForeground(0, QBrush(QColor("#f85149" if error else _DIM)))
        log_item.addChild(item)
        log_item.setExpanded(True)

        # Keep only the trailing lines so a chatty tool can't flood the tree.
        while log_item.childCount() > _LOG_LIMIT:
            oldest = log_item.child(0)
            if oldest is None:
                break
            log_item.removeChild(oldest)

        self._scroll_to(item)

    @staticmethod
    def _stage_label(stage: dict, status: RunStatus) -> str:
        """A display label for a stage row (glyph + name + deps + excluded)."""
        name = stage.get("name")
        if stage.get("excluded"):
            return f"{RunStatus.EXCLUDED.glyph} {name} (excluded)"
        label = f"{status.glyph} {name}"
        if stage.get("dependencies"):
            label += f"  ← {', '.join(stage['dependencies'])}"
        return label

    @staticmethod
    def _apply_status(item: QTreeWidgetItem, status: RunStatus) -> None:
        """Colour a row by its run status."""
        item.setForeground(0, QBrush(QColor(_STATUS_COLORS.get(status, "#c9d1d9"))))
