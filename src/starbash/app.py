import faulthandler
import logging
import sys
import types
from importlib.metadata import version
from pathlib import Path
from sqlite3 import OperationalError
from string import Template
from typing import Any

import rich.console
import typer
from rich.logging import RichHandler
from toml_repo import Repo, RepoManager, get_config_suffix

import starbash
from starbash import doit_types, events
from starbash.aliases import (
    Aliases,
    get_aliases,
    normalize_target_name,
    set_aliases,
)
from starbash.analytics import (
    NopAnalytics,
    analytics_enabled,
    analytics_exception,
    analytics_include_user,
    analytics_setup,
    analytics_shutdown,
    analytics_start_transaction,
)
from starbash.cancel import JobCancelled
from starbash.check_version import check_version
from starbash.database import (
    Database,
    ImageRow,
    RepoRemoval,
    SearchCondition,
    SessionRow,
    get_column_name,
    matches_session_target,
)
from starbash.dwarf3 import extend_dwarf3_headers
from starbash.exception import NonSoftwareError, UserHandledError, raise_missing_repo
from starbash.fits import is_processed_frame, read_fits_header
from starbash.linux import linux_init
from starbash.os import make_output_encoding_safe, symlink_or_copy
from starbash.paths import get_user_cache_dir, get_user_config_dir, get_user_config_path
from starbash.score import ScoredCandidate, score_candidates
from starbash.selection import Selection, build_search_conditions
from starbash.toml import configure_http_cache, toml_from_template
from starbash.tool import init_tools
from starbash.url import make_file_url
from starbash.windows import windows_init

critical_keys = [Database.DATE_OBS_KEY, Database.IMAGETYP_KEY]

force_local_recipes = False  # Set to True to always use local recipes for testing

#: Repo kinds that must never be scanned for image frames.
#:
#: Recipe checkouts (``recipe``/``std-recipe``) hold only TOML and scripts.  The
#: ``preferences`` repo is the user's *config* directory, and on Windows
#: platformdirs puts the cache *inside* it
#: (``%LOCALAPPDATA%\geeksville\starbash\Cache``), so scanning it indexed the
#: processing work copies as light frames -- every run then stacked its own
#: previous output (issue #26).
#:
#: ``master`` and ``processed`` are deliberately absent: they *are* scanned, just
#: into the images table / not at all (see :meth:`Starbash.reindex_repo`).
_NON_IMAGE_SCAN_KINDS = frozenset({"recipe", "std-recipe", "preferences"})


def setup_logging(console: rich.console.Console) -> None:
    """
    Configures basic logging.
    """
    from starbash import _is_test_env  # Lazy import to avoid circular dependency

    handlers = (
        [RichHandler(console=console, rich_tracebacks=True, markup=True)]
        if not _is_test_env
        else []
    )
    logging.basicConfig(
        level=starbash.log_filter_level,  # use the global log filter level
        format="%(message)s",
        datefmt="[%X]",
        handlers=handlers,  # if this is included it hangs while spinners/liveviews if doit capture is also enabled
    )


def create_user() -> Path:
    """Create user directories if they don't exist yet."""
    path = get_user_config_path()
    if not path.exists():
        toml_from_template("userconfig", path)
        logging.info(f"Created user config file: {path}")
    return get_user_config_dir()


def copy_images_to_dir(images: list[ImageRow], output_dir: Path) -> None:
    """Copy images to the specified output directory (using symbolic links if possible).

    This function requires that "abspath" already be populated in each ImageRow.  Normally
    the caller does this by calling Starbash._add_image_abspath() on the image.
    """
    from starbash import console  # Lazy import to avoid circular dependency

    # Export images
    console.print(f"[cyan]Exporting {len(images)} images to {output_dir}...[/cyan]")

    linked_count = 0
    error_count = 0

    for image in images:
        # Get the source path from the image metadata
        source_path = Path(image.get("abspath", ""))

        if not source_path.exists():
            console.print(f"[red]Warning: Source file not found: {source_path}[/red]")
            error_count += 1
            continue

        # Determine destination filename
        dest_path = output_dir / source_path.name
        if dest_path.exists():
            console.print(f"[yellow]Skipping existing file: {dest_path}[/yellow]")
            error_count += 1
            continue

        # Try to create a symbolic link first
        symlink_or_copy(str(source_path.resolve()), str(dest_path))
        linked_count += 1

    # Print summary
    console.print("[green]Export complete![/green]")
    if linked_count > 0:
        console.print(f"  Linked: {linked_count} files")
    if error_count > 0:
        console.print(f"  [red]Errors: {error_count} files[/red]")


def _plain_text(message: str) -> str:
    """Render a Rich-markup message as plain text (for non-terminal front ends)."""
    from rich.text import Text

    try:
        return Text.from_markup(message).plain
    except Exception:  # noqa: BLE001 - a display detail must never break error handling
        return message


class UserFacingExit(typer.Exit):
    """A ``typer.Exit`` that still carries the message a non-terminal front end shows.

    Click reads only :attr:`exit_code` and prints nothing for an ``Exit``, so the CLI
    is unaffected.  The GUI runs jobs on worker threads and shows ``str(exc)`` in its
    error dialog, so a bare ``typer.Exit(1)`` used to reach the user as
    ``Failed: Exit`` -- the real message had been printed to a console it does not
    have (e.g. "the disk is full" after Sentry STARBASH-4K).
    """

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(code)
        self.message = message

    def __str__(self) -> str:
        return self.message


def remap_expected_errors(exc: BaseException | None) -> BaseException | None:
    """Remap certain expected exceptions to UserHandledError for consistent handling."""

    if exc is None:
        return None

    # Some OSErrors definitely don't indicate a code level bug...
    expected_errors = ["Read-only file system", "No space left on device"]
    # Update: I give up, keep seeing misc reports from field.  I think all OSErrors should be considered
    # 'not a bug' until proven otherwise.

    if isinstance(exc, UnicodeEncodeError):
        # A terminal (or a redirected stream) whose encoding cannot represent our
        # output -- the banner's rocket, "✅", the tree's "✓" -- is a terminal
        # problem, not our bug (Sentry STARBASH-4G).  The message is deliberately
        # ASCII-only (``ascii()`` escapes the offending character) so that printing
        # it cannot hit the very failure it is describing.
        character = exc.object[exc.start : exc.end]
        return NonSoftwareError(
            f"[red]Cannot encode our output[/red] as {exc.encoding}: {exc.reason} "
            f"(character {ascii(character)}). "
            "Use a UTF-8 terminal (on Windows run 'chcp 65001' first) and retry."
        )
    if isinstance(exc, OperationalError):
        return NonSoftwareError(f"[red]Database IO error:[/red] {exc}")
    elif isinstance(exc, OSError):  # Was FileNotFoundError
        return NonSoftwareError(f"[red]OS error:[/red] {exc}")
    elif isinstance(exc, OSError):
        exc_str = str(exc)
        if any(err in exc_str for err in expected_errors):
            return NonSoftwareError(f"[red]OS error:[/red] {exc}")
    # Add more remappings as needed

    return exc


class Starbash:
    """The main Starbash application class."""

    def __init__(self, cmd: str = "unspecified", stderr_logging: bool = False):
        """
        Initializes the Starbash application by loading configurations
        and setting up the repository manager.

        Args:
            cmd (str): The command name or identifier for the current Starbash session.
            stderr_logging (bool): Whether to enable logging to stderr.
            no_progress (bool): Whether to disable the (asynchronous) progress display (because it breaks typer.ask)
        """
        from starbash import _is_test_env  # Lazy import to avoid circular dependency

        # It is important to disable fancy colors and line wrapping if running under test - because
        # those tests will be string parsing our output.
        console = rich.console.Console(
            force_terminal=False if _is_test_env else None,
            width=999999 if _is_test_env else None,  # Disable line wrapping in tests
            stderr=stderr_logging,
        )

        starbash.console = console  # Update the global console to use the progress version

        # A console whose code page cannot represent our output must not kill the
        # command before it starts (Sentry STARBASH-4G): do this before anything is
        # printed -- the banner below, and every log line before it.
        make_output_encoding_safe()

        # Must be **after** _init_analytics otherwise we can get mutex locks later while emitting logs
        setup_logging(starbash.console)

        windows_init()
        linux_init()

        try:
            faulthandler.enable(sys.stderr)  # catch native stack traces if we crash
        except Exception:
            pass  # ignore failures - it isn't supported on all architectures or in pytest

        # Load app defaults and initialize the repository manager
        self._init_repos()
        doit_types.configure_max_contexts(
            self.user_repo.get("config.max_contexts", doit_types.DEFAULT_MAX_CONTEXTS)
        )
        self._init_analytics(cmd)  # after init repos so we have user prefs

        app_version = version("starbash")
        logging.info(f"🚀 Starbash {app_version} starting!")

        check_version()
        self._init_aliases()

        logging.info(f"Repo manager initialized with {len(self.repo_manager.repos)} repos.")
        # self.repo_manager.dump()

        self._db = None  # Lazy initialization - only create when accessed

        # Initialize selection state (stored in user config repo)
        self.selection = Selection(self.user_repo)
        tool_prefs: dict[str, Any] = self.user_repo.get("tool", {})
        init_tools(tool_prefs)  # Preflight check all known tools to see if they are available

    def _install_local_recipes(self) -> bool:
        """Use our local github submodule for recipes during development.

        Returns True if local recipes were installed."""

        submodule_path = Path(__file__).parent.parent.parent / "starbash-recipes"
        if submodule_path.exists():
            logging.info(f"Using local recipes from {submodule_path}")
            self.repo_manager.add_repo(make_file_url(submodule_path))
            return True
        return False

    def _init_repos(self) -> None:
        """Initialize all repositories managed by the RepoManager."""
        # A recipe fetched from a floating branch URL must not be cached forever, or a
        # pushed recipe fix can never reach this user (see configure_http_cache).
        configure_http_cache()
        self.repo_manager = RepoManager()
        self.repo_manager.add_repo("pkg://defaults")

        # Add user prefs as a repo
        self.user_repo = self.repo_manager.add_repo(make_file_url(create_user()))

        # We always need at least one set of recipes.  If the user hasn't specified one use the default.
        if self.repo_manager.get_repo_by_kind("std-recipe") is None:
            if force_local_recipes:
                if self._install_local_recipes():
                    return  # We were able to use a local submodule version

            default_recipes_url = self.repo_manager.get("repo.recipe_default")
            assert default_recipes_url, (
                "Bug, repo.recipe_default not found."
            )  # Should be guaranteed
            # Substitute version in URL template (e.g., ${version} -> 0.1.30)
            app_version = version("starbash")
            default_recipes_url = Template(default_recipes_url).safe_substitute(version=app_version)
            # Try to add the versioned repo; fall back to local submodule if it fails
            try:
                self.repo_manager.add_repo(default_recipes_url)
            except ValueError as e:
                # Fallback to local submodule if remote version doesn't exist yet
                logging.warning(f"Could not load recipes from {default_recipes_url}: {e}")
                if not self._install_local_recipes():
                    raise

    def _init_analytics(self, cmd: str) -> None:
        self.analytics = NopAnalytics()
        if analytics_enabled(self.user_repo):
            include_user = analytics_include_user(self.user_repo)
            user_email = self.user_repo.get("user.email", None) if include_user else None
            if user_email is not None:
                user_email = str(user_email)
            analytics_setup(allowed=True, user_email=user_email)
            # this is intended for use with "with" so we manually do enter/exit
            self.analytics = analytics_start_transaction(name="App session", op=cmd)
            self.analytics.__enter__()

    def _init_aliases(self) -> None:
        alias_dict = self.repo_manager.get("aliases", {})
        assert isinstance(alias_dict, dict), "Aliases config must be a dictionary"
        a = Aliases(alias_dict)
        set_aliases(a)  # set global singleton instance

    @property
    def db(self) -> Database:
        """Lazy initialization of database - only created as needed."""
        if self._db is None:
            self._db = Database()
            # Ensure all repos are registered in the database
            self.repo_db_update()
        return self._db

    def repo_db_update(self) -> None:
        """Update the database with all managed repositories.

        Iterates over all repos in the RepoManager and ensures each one
        has a record in the repos table. This is called during lazy database
        initialization to prepare repo_id values for image insertion.
        """
        if self._db is None:
            return

        for repo in self.repo_manager.repos:
            self._db.upsert_repo(repo.url)
            logging.debug(f"Registered repo in database: {repo.url}")

    # --- Lifecycle ---
    def close(self) -> None:
        self.analytics.__exit__(None, None, None)

        analytics_shutdown()
        if self._db is not None:
            self._db.close()

    # Context manager support
    def __enter__(self) -> "Starbash":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> bool:
        from starbash import _is_test_env
        from starbash.exception import UserHandledError

        exc = remap_expected_errors(exc)

        # A user's *Cancel* is not a failure.  It must reach the front end as itself, so the
        # GUI's worker reports "Cancelled." instead of filing a crash report and showing
        # "doit processing failed with exit code 3" (issue #28).
        if isinstance(exc, JobCancelled):
            self.close()
            return False

        handled = False
        # Don't suppress typer.Exit - it's used for controlled exit codes
        if exc and not isinstance(exc, typer.Exit) and not isinstance(exc, KeyboardInterrupt):
            # For errors we expect, just print error message and exit cleanly
            if isinstance(exc, NonSoftwareError):
                # For UserHandledError, call ask_user_handled() and don't suppress
                if isinstance(exc, UserHandledError):
                    exc.ask_user_handled()
                else:
                    starbash.console.print(exc)
                self.close()
                # Raise typer.Exit to ensure proper exit code.  It carries the
                # message so a front end without this console (the GUI's job
                # dialogs) still shows *why* -- see UserFacingExit.
                raise UserFacingExit(code=1, message=_plain_text(str(exc)))
            else:
                handled = analytics_exception(exc)
                self.close()
                if not handled:
                    # Show the full exception for developers
                    starbash.console.print_exception(show_locals=False)  # Locals are too verbose

                # In test environments, let exceptions propagate naturally for better
                # test diagnostics.  Return False *explicitly*: ``analytics_exception``
                # is usually mocked in tests, and a mock returns a truthy value which
                # would otherwise be returned from ``__exit__`` and silently suppress
                # the exception (hiding real failures).
                if _is_test_env:
                    return False

                # But in any case, make our app exit with an error code (carrying the
                # message for the GUI, which has no console to print it to).
                raise UserFacingExit(code=1, message=_plain_text(str(exc)))
        else:
            self.close()

        return handled

    def _add_session(self, header: dict) -> None:
        """We just added a new image, create or update its session entry as needed."""
        image_doc_id: int = header[Database.ID_KEY]  # this key is requirjust ed to exist
        image_type = header.get(Database.IMAGETYP_KEY)
        date = header.get(Database.DATE_OBS_KEY)
        if not date or not image_type:
            logging.warning(
                "Image '%s' missing either DATE-OBS or IMAGETYP FITS header, skipping...",
                header.get("path", "unspecified"),
            )
        else:
            exptime = header.get(Database.EXPTIME_KEY, 0)

            new = {
                get_column_name(Database.START_KEY): date,
                get_column_name(
                    Database.END_KEY
                ): date,  # FIXME not quite correct, should be longer by exptime
                get_column_name(Database.IMAGE_DOC_KEY): image_doc_id,
                get_column_name(Database.IMAGETYP_KEY): image_type,
                get_column_name(Database.NUM_IMAGES_KEY): 1,
                get_column_name(Database.EXPTIME_TOTAL_KEY): exptime,
                get_column_name(Database.EXPTIME_KEY): exptime,
            }

            filter = header.get(Database.FILTER_KEY)
            if filter:
                new[get_column_name(Database.FILTER_KEY)] = filter

            # The sessions table declares `telescop` NOT NULL, but a frame without a
            # TELESCOP header is legitimate - `_extend_image_header` even falls back
            # to CREATOR for such files.  Store "" ("unknown") rather than omitting
            # the key: omitting it made upsert_session insert NULL and abort the whole
            # repo scan with an IntegrityError.  `get_session` treats an empty
            # telescope as "match any", so these frames still join the same rig's
            # existing session when there is one.
            new[get_column_name(Database.TELESCOP_KEY)] = header.get(Database.TELESCOP_KEY) or ""

            obj = header.get(Database.OBJECT_KEY)
            if obj:
                new[get_column_name(Database.OBJECT_KEY)] = obj

            session = self.db.get_session(new)
            self.db.upsert_session(new, existing=session)

    def add_local_repo(self, path: str, repo_type: str | None = None) -> None:
        """Add a local repository located at the specified path.  If necessary toml config files
        will be created at the root of the repository."""

        p = Path(path)
        console = starbash.console

        repo_toml = p / get_config_suffix()  # the starbash.toml file at the root of the repo
        if repo_toml.exists():
            logging.debug("Using existing repository config file: %s", repo_toml)
        else:
            if repo_type:
                console.print(f"Creating {repo_type} repository: {p}")
                toml_from_template(
                    f"repo/{repo_type}",
                    p / get_config_suffix(),
                    overrides={
                        "REPO_TYPE": repo_type,
                        "REPO_PATH": str(p),
                    },
                )
            else:
                # No type specified, therefore (for now) assume we are just using this as an input
                # repo (and it must exist)
                if not p.exists():
                    console.print(f"[red]Error: Repo path does not exist: {p}[/red]")
                    raise typer.Exit(code=1)

        console.print(f"Adding repository: {p}")

        repo = self.user_repo.add_repo_ref(self.repo_manager, p)
        if repo:
            self.reindex_repo(repo)

            # we don't yet always write default config files at roots of repos, but it would be easy to add here
            # r.write_config()
            self.user_repo.write_config()

    def guess_sessions(self, ref_session: SessionRow, want_type: str) -> list[ScoredCandidate]:
        """Given a particular session type (i.e. FLAT or BIAS etc...) and an
        existing session (which is assumed to generally be a LIGHT frame based session):

        Return a list of possible sessions which would be acceptable.  The more desirable
        matches are first in the list.  Possibly in the future I might have a 'score' and reason
        given for each ranking.

        The following critera MUST match to be acceptable:
        * matches requested imagetyp.
        * same filter as reference session (in the case want_type==FLAT only)
        * same telescope as reference session

        Quality is determined by (most important first):
        * GAIN setting is as close as possible to the reference session (very high penalty for mismatch)
        * smaller DATE-OBS delta to the reference session (within same week beats 5°C temp difference)
        * temperature of CCD-TEMP is closer to the reference session

        Eventually the code will check the following for 'nice to have' (but not now):
        * TBD

        Possibly eventually this code could be moved into recipes.

        """
        # Get reference image to access CCD-TEMP and DATE-OBS

        # Build search conditions - MUST match criteria
        conditions = {
            Database.IMAGETYP_KEY: want_type,
            Database.TELESCOP_KEY: ref_session[get_column_name(Database.TELESCOP_KEY)],
        }

        # For FLAT frames, filter must match the reference session
        if want_type.lower() == "flat":
            conditions[Database.FILTER_KEY] = ref_session[get_column_name(Database.FILTER_KEY)]

        # Search for candidate sessions
        candidates = self.db.search_session(build_search_conditions(conditions))

        return score_candidates(candidates, ref_session)

    def search_session(self, conditions: list[SearchCondition] | None = None) -> list[SessionRow]:
        """Search for sessions, optionally filtered by the current selection."""
        # Get query conditions from selection
        if conditions is None:
            conditions = self.selection.get_query_conditions()

        self.add_filter_not_masters(conditions)  # we never return processed masters as sessions
        return self.db.search_session(conditions)

    def _add_image_abspath(self, image: ImageRow) -> ImageRow:
        """Reconstruct absolute path from image row containing repo_url and relative path.

        Args:
            image: Image record with 'repo_url' and 'path' (relative) fields

        Returns:
            Modified image record with 'abspath' as absolute path
        """
        # Some nodes might have an abspath but not yet have repo set.  Fix that here!
        repo_url = image.get(Database.REPO_URL_KEY)
        repo = None
        if repo_url:
            repo = self.repo_manager.get_repo_by_url(repo_url)
            if repo:
                image["repo"] = repo  # cache the repo object as well

        if not image.get("abspath"):
            relative_path = image.get("path")

            if repo and relative_path:
                absolute_path = repo.resolve_path(relative_path)
                image["abspath"] = str(absolute_path)
            else:
                raise UserHandledError(f"Repo not found for URL: {repo_url}, session skipped.")

        return image

    def get_session_image(self, session: SessionRow) -> ImageRow:
        """
        Get the reference ImageRow for a session with absolute path.
        """
        from starbash.database import SearchCondition

        images = self.db.search_image(
            [SearchCondition("i.id", "=", session[get_column_name(Database.IMAGE_DOC_KEY)])]
        )
        assert len(images) == 1, f"Expected exactly one reference for session, found {len(images)}"
        return self._add_image_abspath(images[0])

    def get_master_images(
        self, imagetyp: str | None = None, reference_session: SessionRow | None = None
    ) -> list[ImageRow]:
        """Return a list of the specified master imagetyp (bias, flat etc...)
        (or any type if not specified).

        The first image will be the 'best' remaining entries progressively worse matches.

        (the following is not yet implemented)
        If reference_session is provided it will be used to refine the search as follows:
        * The telescope must match
        * The image resolutions and binnings must match
        * The filter must match (for FLAT frames only)
        * Preferably the master date_obs would be either before or slightly after (<24 hrs) the reference session start time
        * Preferably the master date_obs should be the closest in date to the reference session start time
        * The camera temperature should be as close as possible to the reference session camera temperature
        """
        master_repo = self.repo_manager.get_repo_by_kind("master")

        if master_repo is None:
            raise_missing_repo("master")

        # Search for images in the master repo only
        from starbash.database import SearchCondition

        search_conditions = [SearchCondition("r.url", "=", master_repo.url)]
        if imagetyp:
            search_conditions.append(SearchCondition("i.imagetyp", "=", imagetyp))

        images = self.db.search_image(search_conditions)

        # WE NO LONGER block mismatched filters here, instead we let our scoring function just heavily derank them
        # For flat frames, filter images based on matching reference_session filter
        # if reference_session and imagetyp and self.aliases.normalize(imagetyp) == "flat":
        #     ref_filter = self.aliases.normalize(
        #         reference_session.get(get_column_name(Database.FILTER_KEY), "None")
        #     )
        #     if ref_filter:
        #         # Filter images to only those with matching filter in metadata
        #         filtered_images = []
        #         for img in images:
        #             img_filter = img.get(Database.FILTER_KEY, "None")
        #             if img_filter == ref_filter:
        #                 filtered_images.append(img)
        #         images = filtered_images

        # Reconstruct absolute paths, exactly like get_session_images() does.  Master
        # rows only carry a repo-relative ``path``, so without this callers (e.g. the
        # GUI's master preview) have no way to open the file.
        return [self._add_image_abspath(image) for image in images]

    def add_filter_not_masters(self, conditions: list[SearchCondition]) -> None:
        """Add conditions to filter out master and processed repos from image searches."""
        master_repo = self.repo_manager.get_repo_by_kind("master")
        if master_repo is not None:
            conditions.append(SearchCondition("r.url", "<>", master_repo.url))
        processed_repo = self.repo_manager.get_repo_by_kind("processed")
        if processed_repo is not None:
            conditions.append(SearchCondition("r.url", "<>", processed_repo.url))

    def session_frame_counts(self, session: SessionRow) -> tuple[int, int]:
        """Count a session's frames as ``(raw, finished)``.

        The stored ``num_images`` is an index-time aggregate: it counts every indexed light frame
        of that target, *including* the stacks an earlier run wrote back into the output folder.
        The pipeline never consumes those (``processed_ok=False``), so a page reporting the raw
        aggregate disagreed with what a run would actually stack - "340 frames" for a 318-frame
        night, with no way to check the selection (issue #38).  Counting through the same query
        and the same predicate the pipeline uses keeps the two in step.
        """
        finished = len(self.get_session_images(session, processed_ok=True))
        raw = len(self.get_session_images(session))
        return raw, finished - raw

    def get_session_images(self, session: SessionRow, processed_ok: bool = False) -> list[ImageRow]:
        """
        Get all images belonging to a specific session.

        Sessions are defined by a unique combination of filter, imagetyp (image type),
        object (target name), telescope, and date range. This method queries the images
        table for all images matching the session's criteria in a single database query.

        Args:
            session_id: The database ID of the session

            processed_ok: If True, include images which were processed by apps (i.e. stacked or other procesing)
            Normally image pipelines don't want to accidentially consume those files.

        Returns:
            List of image records (dictionaries with path, metadata, etc.)
            Returns empty list if session not found or has no images.

        Raises:
            ValueError: If session_id is not found in the database
        """
        from starbash.database import SearchCondition

        # Query images that match ALL session criteria including date range
        # Note: We need to search JSON metadata for FILTER, IMAGETYP, OBJECT, TELESCOP
        # since they're not indexed columns in the images table
        conditions = [
            SearchCondition("i.date_obs", ">=", session[get_column_name(Database.START_KEY)]),
            SearchCondition("i.date_obs", "<=", session[get_column_name(Database.END_KEY)]),
            SearchCondition("i.imagetyp", "=", session[get_column_name(Database.IMAGETYP_KEY)]),
        ]

        # Note: not needed here, because we filter this earlier - when building the
        # list of candidate sessions.
        # we never want to return 'master' or 'processed' images as part of the session image paths
        # (because we will be passing these tool siril or whatever to generate masters or
        # some other downstream image)
        # self.add_filter_not_masters(conditions)

        # Single query with indexed date conditions
        images = self.db.search_image(conditions)

        # A frame that names a *different* target never joined this session, so it is not
        # its work: on an A/B/A night A's time range spans B's frames, and without this
        # check every consumer - the pipeline, the report's per-frame stats and the GUI's
        # frames table - saw B's frames in A's stack (issue #35).  A frame with no OBJECT
        # at all is still kept: get_session() applies no `object` clause for one, so it may
        # legitimately have joined any matching session.
        filtered_images = []
        for img in images:
            if (
                img.get(Database.FILTER_KEY) == session[get_column_name(Database.FILTER_KEY)]
                and img.get(Database.TELESCOP_KEY)
                == session[get_column_name(Database.TELESCOP_KEY)]
                and matches_session_target(session, img)
                # "HISTORY" cards and STACKCNT are added by processing tools (Siril
                # etc...), and a cube (NAXIS > 2) is how some tooling records time as
                # a third axis; we never want to accidentally read any of those back
                # in as light frames.  One shared predicate - the disk estimate uses
                # it too (issue #37).
                and (processed_ok or not is_processed_frame(img))
            ):
                filtered_images.append(img)

        # Reconstruct absolute paths for all images
        return [self._add_image_abspath(img) for img in filtered_images]

    def _find_user_repo_ref(self, url: str) -> dict | None:
        """
        Find the user configuration ``[[repo-ref]]`` entry matching a repository.

        Args:
            url: The repository URL or directory to look for.  Both are accepted,
                because the CLI passes whatever the user typed on the command line
                (a number, a path or a URL) and the GUI passes the URL from its
                repository table.  (e.g., 'file:///path/to/repo')

        Returns:
            The matching repo-ref entry, or None if the URL is not user configured.
        """
        for ref in self.user_repo.config.get("repo-ref", []):
            ref_dir = ref.get("dir", "")
            if not ref_dir:
                continue
            # ``dir`` is always recorded as a plain filesystem path
            # (Repo.add_repo_ref writes str(path)), so compare paths directly and
            # fall back to the canonical URL -- that is the spelling Starbash
            # stores elsewhere, and on Windows it differs far more than the
            # "file://" prefix (file:///C:/data vs file://C:\data).
            if ref_dir == url or make_file_url(ref_dir) == url:
                return ref
        return None

    def is_repo_removable(self, url: str) -> bool:
        """
        Whether remove_repo_ref() would be able to remove a repository.

        Only repositories the user added are recorded in the user configuration;
        the ones Starbash manages itself (``pkg://defaults``, the recipes checkout
        and the preferences repo) have no entry there and therefore cannot be
        removed individually.

        Args:
            url: The repository URL to check (e.g., 'file:///path/to/repo')

        Returns:
            True if the repository is recorded in the user configuration.
        """
        return self._find_user_repo_ref(url) is not None

    def remove_repo_ref(self, url: str) -> RepoRemoval:
        """
        Remove a repository reference from the user configuration.

        Also drops everything the repository contributed to the index: its image
        rows, and the sessions those images built.  A session never spans
        repositories, so all of its frames go with the repo and there is nothing
        left for it to describe.

        Args:
            url: The repository URL to remove (e.g., 'file:///path/to/repo')

        Returns:
            A :class:`~starbash.database.RepoRemoval` describing what was dropped.

        Raises:
            UserHandledError: If the repository URL is not found in user configuration
        """
        ref = self._find_user_repo_ref(url)
        if ref is None:
            # Check before touching the database: for a repository we refuse to
            # remove (the recipes checkout, pkg://defaults, ...) dropping its
            # indexed rows would only force a pointless re-index later.
            raise UserHandledError(f"Repository '{url}' not found in user configuration.")

        removal = self.db.remove_repo(url)
        self.user_repo.config.get("repo-ref", []).remove(ref)

        # Drop it from the in-memory manager too: everything that lists repos
        # (``sb repo list``, the GUI's Repositories page) reads it, so without
        # this the removed repository keeps showing until the app is restarted.
        repo = self.repo_manager.get_repo_by_url(url)
        if repo is not None:
            self.repo_manager.repos.remove(repo)

        # Write the updated config
        self.user_repo.write_config()

        return removal

    def _extend_image_header(self, headers: dict[str, Any], full_image_path: Path) -> bool:
        """Given a FITS header dictionary, possibly extend it with additional computed fields.
        Returns True if the header is invalid and should be skipped."""

        def has_critical_keys() -> bool:
            return all(key in headers for key in critical_keys)

        # Some device software (old Asiair versions) fails to populate TELESCOP, in that case fall back to
        # CREATOR (see doc/fits/malformedasimaster.txt for an example)
        if Database.TELESCOP_KEY not in headers:
            creator = headers.get("CREATOR")
            if creator:
                headers[Database.TELESCOP_KEY] = creator

        if not has_critical_keys():
            # See if possibly from a Dwarf3 camera which needs special handling
            extend_dwarf3_headers(headers, full_image_path)

            # Perhaps it saved us
            if not has_critical_keys():
                logging.debug(f"Headers {headers}")
                logging.warning(
                    "Image '%s' missing a required FITS header , skipping...",
                    headers["path"],
                )
                return False

        return True

    def imported_target_names(self) -> list[str]:
        """Return normalized target names for imported targets in the ``processed`` repo."""
        processed_repo = self.repo_manager.get_repo_by_kind("processed")
        if processed_repo is None:
            return []
        root = processed_repo.get_path()
        if root is None or not root.is_dir():
            return []

        import tomlkit

        names: list[str] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            main_toml = child / ".starbash" / "main.toml"
            if not main_toml.exists():
                continue
            is_imported = False
            about_toml = child / ".starbash" / "about.toml"
            if about_toml.exists():
                try:
                    about_doc = tomlkit.parse(about_toml.read_text(encoding="utf-8"))
                    about_sec = about_doc.get("about")
                    if isinstance(about_sec, dict) and about_sec.get("imported"):
                        is_imported = True
                except Exception:
                    pass
            if not is_imported:
                try:
                    main_doc = tomlkit.parse(main_toml.read_text(encoding="utf-8"))
                    if isinstance(main_doc.get("imported"), dict) and main_doc.get("imported"):
                        is_imported = True
                except Exception:
                    pass
            if is_imported:
                names.append(normalize_target_name(child.name) or child.name)
        return names

    def add_image(
        self, repo: Repo, f: Path, force: bool = False, extra_metadata: dict[str, Any] = {}
    ) -> dict[str, Any] | None:
        """Read FITS header from file and add/update image entry in the database."""

        path = repo.get_path()
        if not path:
            raise ValueError(f"Repo path not found for {repo}")

        whitelist = None
        config = self.repo_manager.merged.get("config")
        if config:
            whitelist = config.get("fits-whitelist", None)

        # Convert absolute path to relative path within repo
        relative_path = f.relative_to(path)
        # Use POSIX-style forward slashes for consistency across platforms
        relative_path_str = relative_path.as_posix()

        found = self.db.get_image(repo.url, relative_path_str)

        # for debugging sometimes we want to limit scanning to a single directory or file
        # debug_target = "masters-raw/2025-09-09/DARK"
        debug_target = None
        if debug_target:
            if relative_path_str.startswith(debug_target):
                logging.error("Debugging %s...", f)
                found = False
            else:
                found = True  # skip processing
                force = False

        if not found or force:
            # Read and log the primary header (HDU 0)
            headers = read_fits_header(f)
            if not whitelist:
                headers = dict(headers)
            else:
                headers = {key: value for key, value in headers.items() if key in whitelist}

            # Add any extra metadata if it was missing in the existing headers
            for key, value in extra_metadata.items():
                headers.setdefault(key, value)

            # Store relative path in database (use POSIX-style forward slashes for consistency)
            headers["path"] = relative_path_str
            if self._extend_image_header(headers, f):
                image_doc_id = self.db.upsert_image(headers, repo.url)
                headers[Database.ID_KEY] = image_doc_id

                if not found:  # allow a session to also be created
                    return headers

        return None

    def add_image_and_session(self, repo: Repo, f: Path, force: bool = False) -> None:
        """Read FITS header from file and add/update image entry in the database."""
        headers = self.add_image(repo, f, force=force)

        if headers:
            # if "dark_exp_" in headers.get("path", ""):
            #    logging.debug("Debugging dark_exp image")

            # Update the session infos, but ONLY on first file scan
            # (otherwise invariants will get messed up)
            self._add_session(headers)

    def reindex_repo(
        self, repo: Repo, subdir: str | None = None, clean: bool = False
    ) -> RepoRemoval:
        """Scan one repo's files into the database.

        Progress is *reported*, never drawn: the scan publishes
        ``reindex.progress`` / ``reindex.finished`` per repo (see
        :mod:`starbash.events`) and the front ends render those -- the CLI's
        :class:`~starbash.ui.cli.ReindexView`, a processing run's own live view,
        or the GUI's Repositories page.  A ``rich`` bar drawn from here would be a
        *second* display racing the run's live view on the terminal, which is the
        problem ``doc/plans/cli-live-display.md`` already removed from
        ``starbash.tool``.

        Args:
            repo: the repo to scan.
            subdir: scan only this subdirectory of the repo (for debugging).
            clean: drop the repo's indexed images and sessions before scanning, so
                every frame counts as a first scan and its session is (re)built.

        Returns:
            What ``clean`` dropped from the index -- empty when not cleaning.

        Repo kinds that never hold raw images are skipped entirely (see
        :data:`_NON_IMAGE_SCAN_KINDS`), and so is Starbash's own cache directory
        wherever it happens to sit.
        """

        # make sure this new repo is listed in the repos table
        self.repo_db_update()  # not really ideal, a more optimal version would just add the new repo

        dropped = RepoRemoval()
        path = repo.get_path()

        repo_kind = repo.kind()
        if path and repo.is_scheme("file") and repo_kind not in _NON_IMAGE_SCAN_KINDS:
            logging.debug("Reindexing %s...", repo.url)

            if clean:
                # Wiping the repo's rows first is what makes the scan below a
                # *full* re-read: it skips any frame already indexed, and only
                # builds a session for one it meets for the first time.
                dropped = self.db.reset_repo(repo.url)
                logging.debug("Cleared the index for %s: %s", repo.url, dropped.summary())

            if subdir:
                path = path / subdir
                # used to debug

            # Find all FITS files under this repo path
            all_files = list(path.rglob("*.fit")) + list(path.rglob("*.fits"))

            # Never index Starbash's own working files: the cache directory holds
            # the processing work copies, and it can sit inside a scanned repo.
            # On Windows it lives inside the *preferences* repo's config dir
            # (issue #26, already skipped above) and a user may also point
            # STARBASH_CACHE_DIR at an image folder, so drop it here too.
            cache_dir = get_user_cache_dir().resolve()
            if cache_dir.is_relative_to(path.resolve()):
                all_files = [f for f in all_files if not f.resolve().is_relative_to(cache_dir)]

            total_files = len(all_files)
            events.publish(
                events.EVENT_REINDEX_PROGRESS,
                {"repo": repo.url, "done": 0, "total": total_files},
            )
            for index, f in enumerate(all_files, start=1):
                # Throttle progress events: a repo can hold tens of thousands of
                # frames and we don't want to flood the event bus / GUI.
                if index % 25 == 0 or index == total_files:
                    events.publish(
                        events.EVENT_REINDEX_PROGRESS,
                        {"repo": repo.url, "done": index, "total": total_files, "file": str(f)},
                    )
                if ".sbignore" in str(f):
                    logging.warning('Skipping "%s": path contains ".sbignore".', f)
                    continue

                try:
                    # progress.console.print(f"Indexing {f}...")
                    if repo_kind == "master":
                        # for master repos we only add to the image table
                        self.add_image(repo, f, force=True)
                    elif repo_kind == "processed":
                        pass  # we never add processed images to our db
                    else:
                        self.add_image_and_session(repo, f, force=starbash.force_regen)
                except OSError as e:
                    logging.error(f'Skipping "{f}" due to: [red]{e}[/red]')

            events.publish(
                events.EVENT_REINDEX_FINISHED,
                {"repo": repo.url, "indexed": total_files},
            )

        return dropped

    def reindex_repos(self, clean: bool = False) -> RepoRemoval:
        """Reindex all repositories managed by the RepoManager.

        Reports progress through the event bus only -- see :meth:`reindex_repo`.

        Args:
            clean: drop each repo's indexed images and sessions before scanning it.

        Returns:
            What ``clean`` dropped from the index across all repos.
        """
        logging.debug("Reindexing all repositories...")

        dropped = RepoRemoval()
        for repo in self.repo_manager.repos:
            dropped += self.reindex_repo(repo, clean=clean)
        return dropped

    def get_recipes(self) -> list[Repo]:
        """Get all recipe repos available, sorted by priority (lower number first).

        Recipes without a priority are placed at the end of the list.
        """
        recipes = [r for r in self.repo_manager.repos if r.kind() == "recipe"]

        # Sort recipes by priority (lower number first). If no priority specified,
        # use float('inf') to push those to the end of the list.
        def priority_key(r: Repo) -> float:
            priority = r.get("recipe.priority")
            return float(priority) if priority is not None else float("inf")

        recipes.sort(key=priority_key)

        return recipes

    def filter_by_imagetyp(
        self, sessions: list[ImageRow] | list[SessionRow], imagetyp: str
    ) -> list[ImageRow] | list[SessionRow]:
        """Filter sessions to only those that contain light frames."""
        filtered_sessions: list[ImageRow] = []
        for s in sessions:
            imagetyp_val = s.get(Database.IMAGETYP_KEY) or s.get(
                get_column_name(Database.IMAGETYP_KEY)
            )
            if imagetyp_val is None:
                continue
            if get_aliases().normalize(str(imagetyp_val)) == imagetyp:
                filtered_sessions.append(s)
        return filtered_sessions

    def filter_sessions_by_target(
        self, sessions: list[SessionRow], target: str
    ) -> list[SessionRow]:
        """Filter sessions to only those that match the given target name."""
        filtered_sessions: list[SessionRow] = []
        for s in sessions:
            obj_val = s.get(get_column_name(Database.OBJECT_KEY))
            if obj_val is None:
                continue
            if normalize_target_name(str(obj_val)) == target:
                filtered_sessions.append(s)
        return filtered_sessions
