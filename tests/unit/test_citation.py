"""Tests for starbash.citation: CFF 1.2.0 building, FITS ATTRSESS/ATTRPROC, JPEG UserComment."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from astropy.io import fits
from PIL import Image

from starbash.citation import (
    ATTRPROC_KEY,
    ATTRSESS_KEY,
    build_citation,
    build_user_citation,
    citation_from_fits_header,
    default_github_target_url,
    read_fits_citation,
    read_jpeg_user_comment,
    write_fits_attribution,
    write_jpeg_user_comment,
)
from starbash.doit import _stamp_task_attribution
from starbash.processed_target import ProcessedTarget
from starbash.processing import Processing


def _write_fits(path: Path, **header_extra) -> Path:
    hdr = fits.Header()
    for k, v in header_extra.items():
        hdr[k] = v
    fits.PrimaryHDU(data=np.zeros((8, 8), dtype=np.float32), header=hdr).writeto(
        path, overwrite=True
    )
    return path


def test_build_user_citation_uses_website_or_github_fallback():
    class FakeRepo:
        def __init__(self, vals):
            self.vals = vals

        def get(self, key, default=None):
            return self.vals.get(key, default)

    cit = build_user_citation(
        FakeRepo(
            {
                "user.name": "Kevin Hester",
                "user.email": "kevinh@geeksville.com",
                "user.website": "https://astro.example.com",
                "user.license": "CC-BY-4.0",
            }
        ),
        target_name="IC 1318b",
        github_username="geeksville",
    )
    assert cit["cff-version"] == "1.2.0"
    assert cit["url"] == "https://astro.example.com"
    assert cit["license"] == "CC-BY-4.0"
    assert cit["contact"] == {"email": "kevinh@geeksville.com"}
    assert cit["authors"] == [{"family-names": "Hester", "given-names": "Kevin"}]

    cit_default = build_user_citation(
        FakeRepo({"user.name": "Kevin Hester"}),
        target_name="IC 1318b",
        github_username="geeksville",
    )
    assert cit_default["url"] == "https://geeksville.github.io/starbash-public/targets/ic-1318b/"


def test_default_github_target_url_reads_stored_credential(monkeypatch):
    fake_store = SimpleNamespace(load=lambda: SimpleNamespace(login="octocat"))
    monkeypatch.setattr("starbash.publish.credentials.GitHubCredentialStore", lambda: fake_store)
    assert (
        default_github_target_url("IC 1318b")
        == "https://octocat.github.io/starbash-public/targets/ic-1318b/"
    )


def test_fits_attribution_round_trip(tmp_path):
    fp = _write_fits(tmp_path / "stacked_Ha.fits")
    sess_cit = build_citation(
        name="Ada Lovelace",
        email="ada@example.com",
        website="https://ada.example.com",
        license_name="CC-BY-4.0",
        title="NGC 281",
    )
    proc_cit = build_citation(
        name="Kevin Hester",
        website="https://geeksville.github.io/starbash-public/targets/ngc-281/",
        title="NGC 281",
        app_version="0.3.9",
    )
    write_fits_attribution(fp, attrsess=sess_cit, attrproc=proc_cit)
    assert read_fits_citation(fp, ATTRSESS_KEY) == sess_cit
    assert read_fits_citation(fp, ATTRPROC_KEY) == proc_cit


def test_citation_from_fits_header_reads_attrsess_or_observer():
    cit = build_citation(name="Bob Observer", title="M42")
    assert citation_from_fits_header({"ATTRSESS": json.dumps(cit)}) == cit
    obs = citation_from_fits_header({"OBSERVER": "Jane Sky", "OBJECT": "M31"})
    assert obs["authors"] == [{"family-names": "Sky", "given-names": "Jane"}]
    assert obs["title"] == "M31"
    assert citation_from_fits_header({"OBJECT": "M31"}) == {}


def test_jpeg_user_comment_round_trip(tmp_path):
    jp = tmp_path / "SHO.jpg"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(jp, format="JPEG", quality=92)
    sess_cit = build_citation(name="Raw Collector")
    proc_cit = build_citation(name="Processor User", license_name="CC0-1.0")
    write_jpeg_user_comment(jp, attrsess=sess_cit, attrproc=proc_cit, app_version="0.3.9")

    comment = read_jpeg_user_comment(jp)
    assert comment["starbash"] == {"version": "0.3.9"}
    assert comment["attribution"]["session"] == sess_cit
    assert comment["attribution"]["processing"] == proc_cit


def test_terminal_output_stamping_preserves_intermediate_files(
    setup_test_environment, mock_analytics, tmp_path
):
    from starbash.app import Starbash

    out_dir = tmp_path / "processed" / "m42"
    out_dir.mkdir(parents=True)
    stacked = _write_fits(out_dir / "stacked.fits")
    crop = _write_fits(out_dir / "crop_stacked.fits")
    final_fits = _write_fits(out_dir / "merged_SHO.fits")
    thumb = out_dir / "merged_SHO.jpg"
    Image.new("RGB", (16, 16), (0, 0, 0)).save(thumb, format="JPEG")

    tasks = [
        {
            "name": "stack_osc_m42",
            "file_dep": [],
            "targets": [str(stacked)],
            "meta": {"stage": {"name": "stack_osc"}},
        },
        {
            "name": "crop_m42",
            "file_dep": [str(stacked)],
            "targets": [str(crop)],
            "meta": {"stage": {"name": "crop"}},
        },
        {
            "name": "merge_stars_m42",
            "file_dep": [str(crop)],
            "targets": [str(final_fits)],
            "meta": {"stage": {"name": "merge_stars"}},
        },
        {
            "name": "thumbnail_m42",
            "file_dep": [str(final_fits)],
            "targets": [str(thumb)],
            "meta": {"stage": {"name": "thumbnail"}},
        },
    ]
    Processing._mark_terminal_outputs(tasks)
    assert tasks[0]["meta"]["is_terminal_output"] is False
    assert tasks[1]["meta"]["is_terminal_output"] is False
    assert tasks[2]["meta"]["is_terminal_output"] is False
    assert tasks[3]["meta"]["is_terminal_output"] is True

    tasks[3]["file_dep"] = []
    Processing._mark_terminal_outputs(tasks)
    assert tasks[2]["meta"]["is_terminal_output"] is True

    with Starbash() as sb:
        sb.user_repo.set("user.name", "Ada Lovelace")
        sb.user_repo.set("user.license", "CC-BY-4.0")
        sb.user_repo.write_config()
        proc = Processing(sb)

        for t_dict in tasks:
            t_dict["meta"]["processing"] = proc
            t_dict["meta"]["context"] = {"target": "m42"}
            fake_task = SimpleNamespace(name=t_dict["name"], targets=t_dict["targets"])
            _stamp_task_attribution(fake_task, t_dict["meta"])  # type: ignore[arg-type]

        assert read_fits_citation(stacked, ATTRSESS_KEY)["authors"] == [
            {"family-names": "Lovelace", "given-names": "Ada"}
        ]
        assert read_fits_citation(stacked, ATTRPROC_KEY) == {}
        assert read_fits_citation(crop, ATTRPROC_KEY) == {}
        assert read_fits_citation(final_fits, ATTRPROC_KEY)["license"] == "CC-BY-4.0"
        jpg_comment = read_jpeg_user_comment(thumb)
        assert jpg_comment["attribution"]["processing"]["license"] == "CC-BY-4.0"
        assert jpg_comment["attribution"]["session"]["authors"] == [
            {"family-names": "Lovelace", "given-names": "Ada"}
        ]


def test_about_toml_receives_processing_citation_and_preserves_export_fat(
    setup_test_environment, mock_analytics, tmp_path
):
    from starbash.app import Starbash

    proc_dir = tmp_path / "processed"
    proc_dir.mkdir()
    with Starbash() as sb:
        sb.user_repo.set("user.name", "Kevin Hester")
        sb.user_repo.set("user.email", "kevinh@geeksville.com")
        sb.user_repo.set("user.license", "CC-BY-4.0")
        sb.user_repo.write_config()
        sb.add_local_repo(str(proc_dir), repo_type="processed")

        sess = {
            "id": 1,
            "start": "2026-08-10T00:00:00",
            "end": "2026-08-10T01:00:00",
            "num_images": 1,
            "exptime": 60.0,
            "filter": "HaOiii",
            "imagetyp": "light",
            "metadata": {"OBJECT": "M42", "DATE-OBS": "2026-08-10T00:00:00"},
        }
        with Processing(sb) as proc:
            proc.init_context()
            proc.sessions = [dict(sess)]
            with ProcessedTarget(proc, "m42") as pt:
                pt.config_valid = True

        opened = ProcessedTarget.open(proc_dir / "m42")
        about_doc: Any = opened.about
        sessions_doc: Any = opened.sessions
        assert "processing" not in opened.repo.config
        assert about_doc["processing"]["citation"]["license"] == "CC-BY-4.0"
        assert about_doc["about"]["imported"] is False
        assert about_doc["export"]["fat"] is False
        assert (
            sessions_doc["sessions"][0]["citation"]["contact"]["email"] == "kevinh@geeksville.com"
        )

        about_path = proc_dir / "m42" / ".starbash" / "about.toml"
        about_path.write_text(
            about_path.read_text(encoding="utf-8").replace("fat = false", "fat = true"),
            encoding="utf-8",
        )
        with Processing(sb) as proc:
            proc.init_context()
            proc.sessions = [dict(sess)]
            with ProcessedTarget(proc, "m42") as pt:
                pt.config_valid = True

        reopened = ProcessedTarget.open(proc_dir / "m42")
        reopened_about: Any = reopened.about
        assert reopened_about["export"]["fat"] is True
