"""Tests for the ``sb import`` command: run_import graph, unified processed repo, --dir/--url CLI."""

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
import tomlkit
from typer.testing import CliRunner

from starbash.citation import ATTRSESS_KEY, read_fits_citation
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
    src = tmp_path / "source_fits"
    src.mkdir()
    write_fits(src / "NGC 281 Ha.fit", filt="H")
    write_fits(src / "NGC 281 Oiii.fit", filt="O")
    write_fits(src / "NGC 281 Sii.fit", filt="S")
    return src


@pytest.fixture
def processed_repo(setup_test_environment, tmp_path):
    """Configure a local ``processed`` repository for import tests."""
    from starbash.app import Starbash

    proc_dir = tmp_path / "processed"
    proc_dir.mkdir()
    with Starbash() as sb:
        sb.add_local_repo(str(proc_dir), repo_type="processed")
    return proc_dir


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

            results = proc.run_import(import_folder, prompt_attribution=False)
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

        about_doc: Any = tomlkit.parse(
            (import_folder / ".starbash" / "about.toml").read_text(encoding="utf-8")
        )
        assert about_doc["about"]["imported"] is True
        assert about_doc["export"]["fat"] is True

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
            proc.run_import(import_folder, prompt_attribution=False)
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
            proc.run_import(import_folder, prompt_attribution=False)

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
                proc.run_import(import_folder, prompt_attribution=False)


class TestImportCommandCli:
    def test_import_without_args_is_a_clean_error(self):
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(app, ["import"])
        assert result.exit_code == 1
        assert "--dir" in result.output and "--url" in result.output
        assert "Traceback" not in result.output

    def test_import_rejects_both_dir_and_url(self, tmp_path):
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(
            app, ["import", "--dir", str(tmp_path), "--url", "https://example.com"]
        )
        assert result.exit_code == 1
        assert "exactly one" in result.output

    def test_import_rejects_positional_arg_and_list_flag(self, tmp_path):
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        assert runner.invoke(app, ["import", str(tmp_path)]).exit_code != 0
        assert runner.invoke(app, ["import", "--list"]).exit_code != 0

    def test_import_dir_copies_into_processed_repo_and_disambiguates(
        self,
        setup_test_environment,
        mock_analytics,
        fake_tools,
        import_folder,
        processed_repo,
        monkeypatch,
    ):
        from starbash.processing import Processing

        monkeypatch.setattr(Processing, "_run_all_tasks", lambda self, tasks, prune=True: [])
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})

        prompts = "Alice Observer\nalice@example.com\nhttps://alice.example\nCC-BY-4.0\n"
        result = runner.invoke(app, ["import", "--dir", str(import_folder)], input=prompts)
        assert result.exit_code == 0, result.output

        first = processed_repo / "ngc281w"
        assert (first / "stacked_Ha.fits").exists()
        assert (first / ".starbash" / "about.toml").exists()
        assert (import_folder / "NGC 281 Ha.fit").exists()
        assert read_fits_citation(first / "stacked_Ha.fits", ATTRSESS_KEY)["authors"] == [
            {"family-names": "Observer", "given-names": "Alice"}
        ]
        sessions_doc: Any = tomlkit.parse(
            (first / ".starbash" / "sessions.toml").read_text(encoding="utf-8")
        )
        assert sessions_doc["sessions"][0]["citation"]["license"] == "CC-BY-4.0"

        result2 = runner.invoke(app, ["import", "--dir", str(import_folder)], input="\n\n\n\n")
        assert result2.exit_code == 0, result2.output
        assert (processed_repo / "ngc281w_import1" / "stacked_Ha.fits").exists()

    def test_import_url_fetches_fat_export_and_processes(
        self,
        setup_test_environment,
        mock_analytics,
        fake_tools,
        processed_repo,
        tmp_path,
        monkeypatch,
    ):
        from starbash.processing import Processing

        src = tmp_path / "zip_src"
        src.mkdir()
        write_fits(src / "stacked_Ha.fits", filt="H", obj="NGC 281W")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                ".starbash/main.toml",
                '[repo]\nkind = "processed-target"\n[imported]\ntarget = "ngc281w"\n'
                '[imported.channels]\nHa = "NGC 281 Ha.fit"\n',
            )
            zf.writestr(
                ".starbash/about.toml",
                '[about]\nimported = true\n[target]\nid = "NGC 281W"\n[export]\nfat = true\n',
            )
            zf.writestr(
                ".starbash/sessions.toml",
                '[[sessions]]\nstart = "2026-10-29T00:14:21"\n[sessions.citation]\n'
                'cff-version = "1.2.0"\nmessage = "Cite me"\nlicense = "CC0-1.0"\n'
                '[[sessions.citation.authors]]\nname = "RemoteUser"\n',
            )
            zf.write(src / "stacked_Ha.fits", arcname="stacked_Ha.fits")
        zip_bytes = buf.getvalue()

        class FakeResp:
            def raise_for_status(self) -> None:
                pass

            def iter_content(self, chunk_size: int = 65536):
                yield zip_bytes

        seen_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            seen_urls.append(url)
            return FakeResp()

        monkeypatch.setattr("starbash.importing.requests.get", fake_get)
        monkeypatch.setattr(Processing, "_run_all_tasks", lambda self, tasks, prune=True: [])

        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(
            app,
            ["import", "--url", "https://example.github.io/starbash-public/targets/ngc281w/"],
        )
        assert result.exit_code == 0, result.output
        assert seen_urls == ["https://example.github.io/starbash-public/targets/ngc281w/export.zip"]

        dest = processed_repo / "ngc281w"
        assert (dest / "stacked_Ha.fits").exists()
        main_doc: Any = tomlkit.parse(
            (dest / ".starbash" / "main.toml").read_text(encoding="utf-8")
        )
        assert (
            main_doc["imported"]["source_url"]
            == "https://example.github.io/starbash-public/targets/ngc281w/"
        )
        sessions_doc: Any = tomlkit.parse(
            (dest / ".starbash" / "sessions.toml").read_text(encoding="utf-8")
        )
        assert sessions_doc["sessions"][0]["citation"]["authors"][0]["name"] == "RemoteUser"

    def test_import_url_falls_back_to_export_json_for_release_hosted_archive(
        self,
        setup_test_environment,
        mock_analytics,
        fake_tools,
        processed_repo,
        tmp_path,
        monkeypatch,
    ):
        import hashlib
        import json

        from starbash.processing import Processing

        src = tmp_path / "zip_src"
        src.mkdir()
        write_fits(src / "stacked_Ha.fits", filt="H", obj="NGC 281W")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                ".starbash/main.toml",
                '[repo]\nkind = "processed-target"\n[imported]\ntarget = "ngc281w"\n'
                '[imported.channels]\nHa = "NGC 281 Ha.fit"\n',
            )
            zf.writestr(
                ".starbash/about.toml",
                '[about]\nimported = true\n[target]\nid = "NGC 281W"\n[export]\nfat = true\n',
            )
            zf.write(src / "stacked_Ha.fits", arcname="stacked_Ha.fits")
        zip_bytes = buf.getvalue()
        zip_sha = hashlib.sha256(zip_bytes).hexdigest()
        release_url = "https://github.com/geeksville/starbash-public/releases/download/exports/ngc281w-export.zip"

        class FakeResp:
            def __init__(self, status_code: int, body: bytes) -> None:
                self.status_code = status_code
                self._body = body

            def close(self) -> None:
                pass

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    import requests

                    raise requests.HTTPError(f"{self.status_code}")

            def json(self) -> Any:
                return json.loads(self._body.decode("utf-8"))

            def iter_content(self, chunk_size: int = 65536):
                yield self._body

        seen_urls: list[str] = []

        def fake_get(url: str, **kwargs):
            seen_urls.append(url)
            if url.endswith("/export.zip"):
                return FakeResp(404, b"Not Found")
            if url.endswith("/export.json"):
                return FakeResp(
                    200,
                    json.dumps({"url": release_url, "sha256": zip_sha}).encode("utf-8"),
                )
            if url == release_url:
                return FakeResp(200, zip_bytes)
            raise AssertionError(f"Unexpected URL: {url}")

        monkeypatch.setattr("starbash.importing.requests.get", fake_get)
        monkeypatch.setattr(Processing, "_run_all_tasks", lambda self, tasks, prune=True: [])

        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(
            app,
            ["import", "--url", "https://geeksville.github.io/starbash-public/targets/ngc281w/"],
        )
        assert result.exit_code == 0, result.output
        assert seen_urls == [
            "https://geeksville.github.io/starbash-public/targets/ngc281w/export.zip",
            "https://geeksville.github.io/starbash-public/targets/ngc281w/export.json",
            release_url,
        ]
        assert (processed_repo / "ngc281w" / "stacked_Ha.fits").exists()

        # Corrupted checksum is rejected cleanly.
        def bad_sha_get(url: str, **kwargs):
            if url.endswith("/export.zip"):
                return FakeResp(404, b"Not Found")
            if url.endswith("/export.json"):
                return FakeResp(
                    200,
                    json.dumps({"url": release_url, "sha256": "0" * 64}).encode("utf-8"),
                )
            return FakeResp(200, zip_bytes)

        monkeypatch.setattr("starbash.importing.requests.get", bad_sha_get)
        bad_result = runner.invoke(
            app,
            ["import", "--url", "https://geeksville.github.io/starbash-public/targets/ngc281w/"],
        )
        assert bad_result.exit_code == 1

    def test_import_url_rejects_non_fat_export(
        self,
        setup_test_environment,
        mock_analytics,
        processed_repo,
        monkeypatch,
    ):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(".starbash/main.toml", '[repo]\nkind = "processed-target"\n')
            zf.writestr(
                ".starbash/about.toml", "[about]\nimported = false\n[export]\nfat = false\n"
            )
        zip_bytes = buf.getvalue()

        class FakeResp:
            def raise_for_status(self) -> None:
                pass

            def iter_content(self, chunk_size: int = 65536):
                yield zip_bytes

        monkeypatch.setattr("starbash.importing.requests.get", lambda url, **kwargs: FakeResp())

        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(
            app, ["import", "--url", "https://example.github.io/starbash-public/targets/m42"]
        )
        assert result.exit_code == 1
        assert "fat = false" in result.output

    def test_process_auto_discovers_and_selects_imported_targets(
        self,
        setup_test_environment,
        mock_analytics,
        fake_tools,
        import_folder,
        processed_repo,
        monkeypatch,
    ):
        from starbash.app import Starbash
        from starbash.processing import Processing

        monkeypatch.setattr(Processing, "_run_all_tasks", lambda self, tasks, prune=True: [])
        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        assert (
            runner.invoke(app, ["import", "--dir", str(import_folder)], input="\n\n\n\n").exit_code
            == 0
        )

        assert runner.invoke(app, ["select", "target", "ngc281w"]).exit_code == 0
        info_out = runner.invoke(app, ["info", "target"])
        assert info_out.exit_code == 0
        assert "ngc281w" in info_out.output

        called_dirs: list[Path] = []
        orig_run_import = Processing.run_import

        def spy_run_import(self, target_dir, **kwargs):
            called_dirs.append(Path(target_dir))
            return orig_run_import(self, target_dir, **kwargs)

        monkeypatch.setattr(Processing, "run_import", spy_run_import)
        with Starbash() as sb, Processing(sb) as proc:
            proc.run_all_stages()

        assert [p.name for p in called_dirs] == ["ngc281w"]

    def test_import_dir_reprocesses_a_finished_target_in_place(
        self,
        setup_test_environment,
        mock_analytics,
        fake_tools,
        processed_repo,
        monkeypatch,
    ):
        """``sb import --dir`` on an imported target reprocesses it; it never re-scans."""
        from starbash.processing import Processing

        target = processed_repo / "ngc281w"
        target.mkdir()
        write_fits(target / "stacked_Ha.fits", filt="H")
        write_fits(target / "stacked_OIII.fits", filt="O")
        write_fits(target / "stacked_Sii.fits", filt="S")
        # Outputs a finished folder carries: FILTER='mixed' / no channel hint, so a
        # rescan would prompt, and the duplicate `_Ha` files would collide.
        write_fits(target / "HOO.fits", filt="mixed")
        write_fits(target / "crop_stacked_Ha.fits", filt="H")
        (target / ".starbash").mkdir()
        (target / ".starbash" / "main.toml").write_text(
            tomlkit.dumps(
                {
                    "repo": {"kind": "processed-target"},
                    "imported": {
                        "source_dir": str(target),
                        "target": "ngc281w",
                        "channels": {
                            "Ha": "stacked_Ha.fits",
                            "OIII": "stacked_OIII.fits",
                            "Sii": "stacked_Sii.fits",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        (target / ".starbash" / "sessions.toml").write_text(
            '[[sessions]]\nstart = "2026-10-29T00:14:21"\n[sessions.citation]\n'
            'cff-version = "1.2.0"\nmessage = "Cite me"\nlicense = "CC0-1.0"\n'
            '[[sessions.citation.authors]]\nname = "RemoteUser"\n',
            encoding="utf-8",
        )

        def no_rescan(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a reprocess must not re-scan the target folder")

        monkeypatch.setattr("starbash.commands.imports.detect_channels", no_rescan)
        monkeypatch.setattr(Processing, "_run_all_tasks", lambda self, tasks, prune=True: [])

        runner = CliRunner(env={"NO_COLOR": "1", "TERM": "dumb"})
        result = runner.invoke(app, ["import", "--dir", str(target)])
        assert result.exit_code == 0, result.output
        assert "Reprocessing imported target" in result.output

        # Reprocessed in place: no duplicate target, and the recorded map survives.
        assert not (processed_repo / "ngc281w_import1").exists()
        main_doc: Any = tomlkit.parse(
            (target / ".starbash" / "main.toml").read_text(encoding="utf-8")
        )
        assert main_doc["imported"]["channels"]["Ha"] == "stacked_Ha.fits"
        assert Path(str(main_doc["imported"]["source_dir"])).resolve() == target.resolve()
        about_doc: Any = tomlkit.parse(
            (target / ".starbash" / "about.toml").read_text(encoding="utf-8")
        )
        assert about_doc["about"]["imported"] is True
        # The recorded dataset citation was reused rather than re-prompted.
        sessions_doc: Any = tomlkit.parse(
            (target / ".starbash" / "sessions.toml").read_text(encoding="utf-8")
        )
        assert sessions_doc["sessions"][0]["citation"]["authors"][0]["name"] == "RemoteUser"
