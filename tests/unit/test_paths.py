"""A user folder Starbash cannot create must explain itself (issue #36)."""

from __future__ import annotations

from pathlib import Path

import pytest

from starbash import paths
from starbash.exception import FilesystemUnavailableError


class TestAnUnreachableUserFolder:
    """A vanished drive or a broken path must not reach the user as a bare ``OSError``.

    Issue #36: ``get_user_cache_dir()`` raised ``OSError``/``FileExistsError`` straight
    out of a GUI click handler, so *Run auto pipeline* did nothing and said nothing.
    Each getter now names the folder it could not create and says what to check.
    """

    @pytest.mark.parametrize(
        ("override_kwarg", "getter"),
        [
            ("cache_dir_override", paths.get_user_cache_dir),
            ("data_dir_override", paths.get_user_data_dir),
            ("config_dir_override", paths.get_user_config_dir),
            ("documents_dir_override", paths.get_user_documents_dir),
        ],
    )
    def test_the_error_names_the_folder_and_says_what_to_check(
        self, setup_test_environment, tmp_path: Path, override_kwarg: str, getter
    ):
        # A *file* where a parent directory has to be, which makedirs cannot work
        # around - the same shape as a drive that is no longer mounted.
        (tmp_path / "blocked").write_text("not a directory")
        blocked = tmp_path / "blocked" / "sub"
        paths.set_test_directories(**{override_kwarg: blocked})

        with pytest.raises(FilesystemUnavailableError) as excinfo:
            getter()

        assert str(blocked) in str(excinfo.value)
        assert "drive is connected" in str(excinfo.value)
