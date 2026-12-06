"""Tests for the ``sb import`` command: run_import graph, registry, CLI."""

from typing import Any

import pytest
import tomlkit
from typer.testing import CliRunner

from starbash.aliases import normalize_target_name
from starbash.commands import imports as imports_cmd
from starbash.main import app
from tests.unit.test_importing import write_fits


class FakeTool:
    """A stand-in tool: available, and cheap to construct into a ToolAction."""

    is_available = True
    timeout = 60.0
    default_script_file = None

    def __init__(self, name: str) -> None:
        self.name = name

    def set_defaults(self) -> None:
        pass


@pytest.fixture
def fake_tools(monkeypatch):
    """Make every stage's tool look installed so the whole graph can be built."""
    monkeypatch.setattr(
        "starbash.processing.tools",
        {name: FakeTool(name) for name in ("siril", "python", "graxpert", "rc-astro", "starnet")},
    )


@pytest.fixture
def import_folder(tmp_path):
    """A tiny pre-stacked trio, named like the private/import example."""
    write_fits(tmp_path / "NGC 281 Ha.fit", filt="H")
    write_fits(tmp_path / "NGC 281 Oiii.fit", filt="O")
    write_fits(tmp_path / "NGC 281 Sii.fit", filt="S")
    return tmp_path


class TestRunImportPipeline:
    """End-to-end graph build over the real recipe catalog (nothing executed)."""

    def test_import_builds_the_post_stack_graph(
        self, setup_test_environment, mock_analytics, fake_tools, import_folder, monkeypatch
    ):
        from starbash.app import Starbash
        from starbash.processing import Processing

        with Starbash() as sb, Processing(sb) as proc:
            captured: dict = {}

            def fake_run(tasks, prune=True):
                captured["tasks"] = tasks
                return []

            monkeypatch.setattr(proc, "_run_all_tasks", fake_run)

            results = proc.run_import(import_folder)
            assert results == []

            names = [t["name"] for t in captured["tasks"]]
            # The seed exists and never claims its own files as deps (doit sees
            # a self-dependency when the seed's file_dep == its targets).
            seed = next(t for t in captured["tasks"] if t["name"].startswith("stack_import_"))
            assert seed["file_dep"] == []
            # The seed exists and every post-stack stage resolved from it ...
            assert any(n.startswith("stack_import_") for n in names)
            assert any(n.startswith("crop_") for n in names)
            assert any(n.startswith("background") for n in names)
            assert any(n.startswith("palette_sho") for n in names)
            assert any(n.startswith("palette_hoo") for n in names)
            assert any(n.startswith("starnet_") for n in names)
            assert any(n.startswith("veralux") for n in names)
            assert any(n.startswith("merge_stars") for n in names)
            assert any(n.startswith("thumbnail") for n in names)
            # ... and nothing pre-stack was scheduled for a sessionless import.
            assert not any(
                n.startswith(
                    (
                        "light_",
                        "seqextract_",
                        "stack_dual_duo",
                        "stack_single_duo",
                        "stack_osc",
                        "report_",
                    )
                )
                for n in names
            ), names

            # The palette_sho stage really resolved its channel inputs: the
            # metadata gate ran against the seeded rows, and the 'ha' input's
            # files are this channel's denoise outputs.  Assert on the task
            # itself rather than a mock.
            sho = next(t for t in captured["tasks"] if t["name"].startswith("palette_sho"))
            ha = sho["meta"]["context"]["stage_input"]["ha"]
            assert any(str(p).endswith("_Ha.fits") for p in ha.full_paths)
            sii = sho["meta"]["context"]["stage_input"]["sii"]
            assert any(str(p).endswith("_Sii.fits") for p in sii.full_paths)

        # The folder was canonicalised in place and got its own .starbash config.
        assert (import_folder / "stacked_Ha.fits").exists()
        assert (import_folder / "stacked_OIII.fits").exists()
        assert (import_folder / "stacked_Sii.fits").exists()
        assert not (import_folder / "NGC 281 Ha.fit").exists()

        main_toml = import_folder / ".starbash" / "main.toml"
        assert main_toml.exists()
        doc: Any = tomlkit.parse(main_toml.read_text(encoding="utf-8"))
        assert doc["imported"]["source_dir"] == str(import_folder.resolve())
        # The recorded map keeps the ORIGINAL download names (provenance), even
        # though the files now carry their canonical names.
        assert doc["imported"]["channels"]["Ha"] == "NGC 281 Ha.fit"
        assert doc["repo"]["kind"] == "processed-target"

    def test_reprocess_is_idempotent(
        self, setup_test_environment, mock_analytics, fake_tools, import_folder, monkeypatch
    ):
        from starbash.app import Starbash
        from starbash.importing import canonicalize, detect_channels
        from starbash.processing import Processing

        # Pre-canonicalise + pre-mark, as a prior import would.
        canonicalize(import_folder, detect_channels(import_folder))
        (import_folder / ".starbash").mkdir()

        with Starbash() as sb, Processing(sb) as proc:
            captured: dict = {}

            def fake_run(tasks, prune=True):
                captured["tasks"] = tasks
                return []

            monkeypatch.setattr(proc, "_run_all_tasks", fake_run)
            proc.run_import(import_folder)
            names = [t["name"] for t in captured["tasks"]]
            assert any(n.startswith("crop_") for n in names)

        # No duplicate files: the canonical names are the files themselves.
        assert (import_folder / "stacked_Ha.fits").exists()

    def test_reprocess_uses_the_recorded_channels_not_a_rescan(
        self, setup_test_environment, mock_analytics, fake_tools, import_folder, monkeypatch
    ):
        """A reprocess must ignore generated outputs (SHO.fits, merged_*, ...)."""
        from starbash.app import Starbash
        from starbash.importing import canonicalize, detect_channels
        from starbash.processing import Processing

        # A completed import: canonical files + .starbash config with [imported].
        canonicalize(import_folder, detect_channels(import_folder))
        (import_folder / ".starbash").mkdir(parents=True)
        (import_folder / ".starbash" / "main.toml").write_text(
            tomlkit.dumps(
                {
                    "repo": {"kind": "processed-target"},
                    "imported": {
                        "source_dir": str(import_folder),
                        "target": "ngc281w",
                        "channels": {
                            "Ha": "NGC 281 Ha.fit",
                            "OIII": "NGC 281 Oiii.fit",
                            "Sii": "NGC 281 Sii.fit",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        # Decoys: outputs a real reprocess folder would contain.
        write_fits(import_folder / "SHO.fits", filt=None)
        write_fits(import_folder / "merged_HOO.fits", filt=None)

        with Starbash() as sb, Processing(sb) as proc:
            captured: dict = {}

            def fake_run(tasks, prune=True):
                captured["tasks"] = tasks
                return []

            monkeypatch.setattr(proc, "_run_all_tasks", fake_run)
            proc.run_import(import_folder)

            seed = next(t for t in captured["tasks"] if t["name"].startswith("stack_import_"))
            rows = seed["meta"]["context"]["output"].image_rows
            # Exactly the three recorded channels, never the decoys.
            assert sorted(r["path"] for r in rows) == [
                "stacked_Ha.fits",
                "stacked_OIII.fits",
                "stacked_Sii.fits",
            ]

    def test_reprocess_refuses_a_changed_channel_file(
        self, setup_test_environment, mock_analytics, fake_tools, import_folder
    ):
        from starbash.app import Starbash
        from starbash.exception import UserHandledError
        from starbash.importing import canonicalize, detect_channels
        from starbash.processing import Processing

        canonicalize(import_folder, detect_channels(import_folder))
        (import_folder / ".starbash").mkdir(parents=True)
        (import_folder / ".starbash" / "main.toml").write_text(
            tomlkit.dumps(
                {
                    "repo": {"kind": "processed-target"},
                    "imported": {
                        "source_dir": str(import_folder),
                        "target": "ngc281w",
                        "channels": {
                            "Ha": "NGC 281 Ha.fit",
                            "OIII": "NGC 281 Oiii.fit",
                            "Sii": "NGC 281 Sii.fit",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        # The Ha file was replaced by an OIII one.
        write_fits(import_folder / "stacked_Ha.fits", filt="O", obj="NGC 281W", overwrite=True)

        with Starbash() as sb, Processing(sb) as proc:
            with pytest.raises(UserHandledError, match="imported as"):
                proc.run_import(import_folder)


class TestRegistryAndResolve:
    def test_register_and_resolve_by_path_and_label(
        self, setup_test_environment, mock_analytics, import_folder
    ):
        from starbash.app import Starbash

        with Starbash() as sb:
            imports_cmd._register_import_dir(sb, import_folder)
            assert imports_cmd._registry_dirs(sb) == [str(import_folder.resolve())]

            # Deduplicated on a second registration.
            imports_cmd._register_import_dir(sb, import_folder)
            assert imports_cmd._registry_dirs(sb) == [str(import_folder.resolve())]

            assert imports_cmd._resolve_import_arg(sb, str(import_folder)) == import_folder
            assert imports_cmd._resolve_import_arg(sb, import_folder.name) == import_folder
            assert (
                imports_cmd._resolve_import_arg(sb, normalize_target_name(import_folder.name))
                == import_folder
            )

    def test_unknown_label_is_rejected(self, setup_test_environment, mock_analytics):
        from starbash.app import Starbash

        with Starbash() as sb:
            with pytest.raises(Exception, match="neither a folder nor a known import"):
                imports_cmd._resolve_import_arg(sb, "definitely-not-a-label")


class TestImportCommandCli:
    def test_import_without_args_is_a_clean_error(self):
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(app, ["import"])
        assert result.exit_code == 1
        assert "needs a folder or a label" in result.output
        assert "Traceback" not in result.output

    def test_import_list_shows_registered_folders(
        self, setup_test_environment, mock_analytics, import_folder
    ):
        from starbash.app import Starbash

        with Starbash() as sb:
            imports_cmd._register_import_dir(sb, import_folder)

        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(app, ["import", "--list"])
        assert result.exit_code == 0, result.output
        assert "Imported targets" in result.output
        assert import_folder.name in result.output

    def test_import_rejects_a_missing_folder(self, setup_test_environment, mock_analytics):
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(app, ["import", "/does/not/exist/anywhere"])
        assert result.exit_code == 1
        assert "neither a folder nor a known import label" in result.output
