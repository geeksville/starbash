import os
from pathlib import Path

from platformdirs import PlatformDirs

from starbash.exception import FilesystemUnavailableError

app_name = "starbash"
app_author = "geeksville"
dirs = PlatformDirs(app_name, app_author)
config_dir = Path(dirs.user_config_dir)
data_dir = Path(dirs.user_data_dir)
cache_dir = Path(dirs.user_cache_dir)
state_dir = Path(dirs.user_state_dir)
documents_dir = Path(dirs.user_documents_dir) / "starbash"

# These can be overridden for testing
_override_config_dir: Path | None = None
_override_data_dir: Path | None = None
_override_cache_dir: Path | None = None
_override_state_dir: Path | None = None
_override_documents_dir: Path | None = None

__all__ = [
    "set_test_directories",
    "get_user_config_dir",
    "get_user_config_path",
    "get_user_data_dir",
    "get_user_data_base_dir",
    "get_user_cache_dir",
    "get_user_state_dir",
    "get_publish_site_dir",
    "get_user_documents_dir",
]


def set_test_directories(
    config_dir_override: Path | None = None,
    data_dir_override: Path | None = None,
    cache_dir_override: Path | None = None,
    documents_dir_override: Path | None = None,
    state_dir_override: Path | None = None,
) -> None:
    """Set override directories for testing. Used by test fixtures to isolate test data."""
    global \
        _override_config_dir, \
        _override_data_dir, \
        _override_cache_dir, \
        _override_documents_dir, \
        _override_state_dir
    _override_config_dir = config_dir_override
    _override_data_dir = data_dir_override
    _override_cache_dir = cache_dir_override
    _override_documents_dir = documents_dir_override
    _override_state_dir = state_dir_override


def _ensure_dir(path: Path, what: str) -> Path:
    """Create ``path``, explaining the failure when the filesystem will not take it.

    A vanished external drive, a dangling symlink, a parent that is a file or a
    permission problem must not reach the user as a bare ``OSError``/
    ``FileExistsError``: they need to know which folder Starbash could not reach and
    what to check (issue #36).  The caller gets a :class:`FilesystemUnavailableError`
    naming the folder instead.
    """
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise FilesystemUnavailableError(f"creating the {what} folder {path}", exc) from exc
    return path


def get_user_config_dir() -> Path:
    """Get the user config directory. Returns test override if set, otherwise the real user directory."""
    dir_to_use = _override_config_dir if _override_config_dir is not None else config_dir
    return _ensure_dir(dir_to_use, "config")


def get_user_config_path() -> Path:
    """Returns the path to the user config file (starbash.toml)."""
    from toml_repo import get_config_suffix  # Lazy import to avoid circular dependency

    config_dir = get_user_config_dir()
    return config_dir / get_config_suffix()


def get_user_data_dir() -> Path:
    """Get the user data directory. Returns test override if set, otherwise the real user directory."""
    dir_to_use = _override_data_dir if _override_data_dir is not None else data_dir
    return _ensure_dir(dir_to_use, "data")


def get_user_cache_dir() -> Path:
    """Get the user cache directory. Returns test override if set, otherwise checks STARBASH_CACHE_DIR env var, otherwise the real user directory."""
    if _override_cache_dir is not None:
        dir_to_use = _override_cache_dir
    elif env_cache_dir := os.getenv("STARBASH_CACHE_DIR"):
        dir_to_use = Path(env_cache_dir)
    else:
        dir_to_use = cache_dir
    return _ensure_dir(dir_to_use, "cache")


def get_user_documents_dir() -> Path:
    """Get the user documents directory. Returns test override if set, otherwise the real user directory."""
    dir_to_use = _override_documents_dir if _override_documents_dir is not None else documents_dir
    return _ensure_dir(dir_to_use, "documents")


def get_user_state_dir() -> Path:
    """Get the platform-specific Starbash state directory."""
    dir_to_use = _override_state_dir if _override_state_dir is not None else state_dir
    os.makedirs(dir_to_use, exist_ok=True)
    return dir_to_use


def get_user_data_base_dir() -> Path:
    """Get the shared XDG data directory that *contains* our app data directory.

    Desktop integration (a ``.desktop`` entry in ``applications/``, themed icons in
    ``icons/hicolor/``) must live beside ``~/.local/share/starbash`` rather than
    inside it, so launchers can find it.  Like the other path helpers this follows
    the test override, so tests stay isolated from the real user directories.
    """
    if _override_data_dir is not None:
        return _override_data_dir.parent
    return Path(dirs.user_data_dir).parent


def get_publish_site_dir() -> Path:
    """Get the generated local Jekyll site directory."""
    return get_user_state_dir() / "publish" / "site"
