"""Spaces in the output folder must not move the outputs (issue #33).

Siril's script parser splits arguments on whitespace and only honours a quote that
*starts* a token, so any path handed to it must be a single quoted argument — measured
with siril 1.4.4 (see ``doc/plans/output-path-spaces.md``).  The core therefore rewrites
only the part of a path Starbash *generates*, and our recipes quote the rest.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from astropy.io import fits

from starbash.app import Starbash
from starbash.doit import FileInfo
from starbash.processing import Processing
from starbash.tool import tools

RECIPE_ROOT = Path(__file__).resolve().parents[2] / "starbash-recipes"

#: Placeholders whose value is a filesystem path (a sequence *name* is fine unquoted).
_PATH_PLACEHOLDERS = ("{process_dir}", "{output.base}", "{output.full", "{input[", "{[str(p)")

#: Siril commands that take a path argument; only those lines can break on a space.
_PATH_COMMANDS = frozenset(
    {"link", "cd", "stack", "calibrate", "save", "load", "convert", "seqsubsky", "seqapplyreg"}
)


class TestTheOutputFolderTheUserChose:
    """The repository root is the user's; only the generated part is rewritten."""

    @staticmethod
    def _output(repo_dir: Path, target: str = "m42") -> tuple[Path, Path]:
        repo_dir.mkdir(parents=True, exist_ok=True)
        plan: FileInfo | None = None
        with Starbash() as app:
            app.add_local_repo(str(repo_dir), repo_type="processed")
            with Processing(app) as proc:
                proc.context["target"] = target
                plan = proc._get_output_by_repo("processed")
        assert plan is not None
        assert plan.base is not None
        assert plan.full is not None
        return Path(plan.base), Path(plan.full)

    def test_a_space_in_the_chosen_folder_is_kept(self, setup_test_environment, mock_analytics):
        """Issue #33: outputs go into the folder the user picked, not a renamed one.

        The old rewrite turned ``…/Starbash Output/processed`` into
        ``…/Starbash_Output/processed``, so the user's own folder held only
        ``starbash.toml`` while the run wrote somewhere else.
        """
        tmp_path = setup_test_environment["tmp_path"]
        chosen = tmp_path / "Starbash Output" / "processed"

        base, full = self._output(chosen)

        assert base.is_relative_to(chosen)
        assert full.is_relative_to(chosen)
        # The renamed folder the old rewrite produced must not exist at all.
        assert not (tmp_path / "Starbash_Output").exists()

    def test_a_space_above_the_chosen_folder_is_not_rewritten(
        self, setup_test_environment, mock_analytics
    ):
        """A space in a *parent* must not become a folder the user cannot create.

        ``C:\\Users\\Jane Smith`` -> ``C:\\Users\\Jane_Smith`` is what the old rewrite
        asked for — a path a standard user cannot create, so the run could not start.
        """
        tmp_path = setup_test_environment["tmp_path"]
        chosen = tmp_path / "Jane Smith" / "processed"

        base, full = self._output(chosen)

        assert base.is_relative_to(chosen)
        assert full.is_relative_to(chosen)
        assert not (tmp_path / "Jane_Smith").exists()


class TestSirilPathsAreQuoted:
    """A static guard: every path our recipes hand Siril is a single quoted token."""

    def test_no_recipe_passes_an_unquoted_path_to_siril(self):
        unquoted: list[str] = []
        for recipe in sorted(RECIPE_ROOT.rglob("*.toml")):
            with recipe.open("rb") as handle:
                data: dict[str, Any] = tomllib.load(handle)
            for stage in data.get("stages", []):
                script = stage.get("script")
                if not isinstance(script, str):
                    continue
                for number, line in enumerate(script.splitlines(), start=1):
                    words = line.split()
                    if not words or words[0] not in _PATH_COMMANDS:
                        continue
                    for token in words:
                        if any(
                            part in token for part in _PATH_PLACEHOLDERS
                        ) and not token.startswith('"'):
                            unquoted.append(f"{recipe.name}:{number}: {line.strip()}")

        assert not unquoted, (
            "unquoted Siril path argument (Siril splits on whitespace):\n" + "\n".join(unquoted)
        )


class TestRealSirilWithSpaces:
    """The recipe Siril actually runs works with spaces in the paths it is given."""

    def test_the_bias_master_script_writes_into_the_chosen_folder(self, tmp_path: Path):
        """Run ``master/bias.toml``'s script with a space in *every* path.

        ``process_dir`` (``link -out=``/``cd``) and the master output
        (``stack -out=``) both contain a space, the shape the unquoted recipe used to
        fail on: Siril aborted with ``Unknown parameter``/nothing written.
        """
        with (RECIPE_ROOT / "master" / "bias.toml").open("rb") as recipe:
            stage = tomllib.load(recipe)["stages"][0]

        # Three tiny bias frames to link, in a working directory with a space.
        work = tmp_path / "session data"
        work.mkdir(parents=True)
        for index in (1, 2, 3):
            data = np.full((16, 16), index, dtype=np.uint16)
            fits.PrimaryHDU(data).writeto(work / f"frames{index}.fit")

        process_dir = tmp_path / "cache dir"
        process_dir.mkdir()
        master_base = tmp_path / "Starbash Output" / "master_bias"
        master_base.parent.mkdir()

        tools["siril"].run(
            stage["script"],
            context={"process_dir": str(process_dir), "output": FileInfo(base=str(master_base))},
            cwd=str(work),
        )

        written = sorted(master_base.parent.glob("master_bias*"))
        assert written, "Siril wrote nothing into the folder the user chose"
