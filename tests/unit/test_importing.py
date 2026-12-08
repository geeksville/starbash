"""Tests for starbash.importing: channel detection, canonical renaming, sessions."""

from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from starbash.exception import UserHandledError
from starbash.importing import (
    ImportedChannel,
    canonicalize,
    channel_from_header,
    channel_from_name,
    default_metadata,
    detect_channels,
    has_imported_block,
    seed_rows,
    synthetic_sessions,
)


def write_fits(
    path: Path,
    *,
    filt: str | None = "H",
    obj: str = "NGC 281W",
    date: str = "2026-10-29T00:14:21.645",
    exptime: float = 300.0,
    overwrite: bool = False,
    **extra,
) -> Path:
    """Write a tiny real FITS file (readable by astropy) with the given header."""
    header = fits.Header()
    if filt is not None:
        header["FILTER"] = filt
    header["OBJECT"] = obj
    header["IMAGETYP"] = "Master Light"
    header["DATE-OBS"] = date
    header["EXPTIME"] = exptime
    header["TELESCOP"] = "EQMod Mount"
    header["INSTRUME"] = "ZWO ASI533MM Pro"
    for key, value in extra.items():
        header[key] = value
    fits.PrimaryHDU(data=np.zeros((8, 8), dtype=np.float32), header=header).writeto(
        path, overwrite=overwrite
    )
    return path


def trio(tmp_path: Path) -> list[Path]:
    """The three example channels (FILTER H/O/S), named like the example folder."""
    return [
        write_fits(tmp_path / "NGC 281 Ha.fit", filt="H"),
        write_fits(tmp_path / "NGC 281 Oiii.fit", filt="O"),
        write_fits(tmp_path / "NGC 281 Sii.fit", filt="S"),
    ]


class TestChannelFromHeader:
    @pytest.mark.parametrize(
        ("filter_value", "expected"),
        [
            ("H", "Ha"),
            ("Ha", "Ha"),
            ("h-alpha", "Ha"),
            ("H_ALPHA", "Ha"),
            ("O", "OIII"),
            ("OIII", "OIII"),
            ("O-III", "OIII"),
            ("S", "Sii"),
            ("SII", "Sii"),
            ("S2", "Sii"),
            (None, "broadband"),
            ("", "broadband"),
            ("L", "broadband"),
            ("R", "broadband"),
            ("None", "broadband"),
            ("Tri", "broadband"),
        ],
    )
    def test_maps_known_values(self, filter_value, expected):
        assert channel_from_header(filter_value) == expected

    def test_unknown_is_ambiguous(self):
        assert channel_from_header("WeirdFilter") is None
        assert channel_from_header("SHO") is None


class TestChannelFromName:
    def test_example_files(self):
        assert channel_from_name("NGC 281 Ha.fit") == "Ha"
        assert channel_from_name("NGC 281 Oiii.fit") == "OIII"
        assert channel_from_name("NGC 281 Sii.fit") == "Sii"

    def test_canonical_names(self):
        assert channel_from_name("stacked_Ha.fits") == "Ha"
        assert channel_from_name("stacked_OIII.fits") == "OIII"
        assert channel_from_name("stacked_Sii.fits") == "Sii"

    def test_case_and_separators(self):
        assert channel_from_name("M33-HA-2h.fits") == "Ha"
        assert channel_from_name("v2 o3.fit") == "OIII"

    def test_no_hint(self):
        assert channel_from_name("SHO.fits") is None
        assert channel_from_name("NGC 281.fit") is None


class TestDetectChannels:
    def test_headers_win(self, tmp_path):
        files = trio(tmp_path)
        channels = detect_channels(tmp_path)
        assert [c.channel for c in channels] == ["Ha", "OIII", "Sii"]
        assert all(c.filter_meta == "HaOiii" for c in channels)
        assert [c.source for c in channels] == files
        assert channels[0].header["OBJECT"] == "NGC 281W"

    def test_filename_fallback_when_header_missing(self, tmp_path):
        write_fits(tmp_path / "NGC 281 Sii.fit", filt=None)
        channels = detect_channels(tmp_path)
        assert [c.channel for c in channels] == ["Sii"]

    def test_broadband_single(self, tmp_path):
        write_fits(tmp_path / "m33_L.fit", filt="L", obj="M33")
        channels = detect_channels(tmp_path)
        assert [c.channel for c in channels] == ["broadband"]
        assert channels[0].filter_meta == "None"

    def test_mixed_narrowband_and_broadband_is_an_error(self, tmp_path):
        trio(tmp_path)
        write_fits(tmp_path / "plate_L.fit", filt="L")
        with pytest.raises(UserHandledError, match="broadband"):
            detect_channels(tmp_path)

    def test_duplicate_channel_is_an_error(self, tmp_path):
        trio(tmp_path)
        write_fits(tmp_path / "another_Ha.fit", filt="H")
        with pytest.raises(UserHandledError, match="'Ha' channel"):
            detect_channels(tmp_path)

    def test_mixed_objects_is_an_error(self, tmp_path):
        write_fits(tmp_path / "NGC 281 Ha.fit", filt="H")
        write_fits(tmp_path / "m33_sii.fit", filt="S", obj="M33")
        with pytest.raises(UserHandledError, match="different objects"):
            detect_channels(tmp_path)

    def test_no_files_is_an_error(self, tmp_path):
        with pytest.raises(UserHandledError, match="No FITS files"):
            detect_channels(tmp_path)

    def test_ask_is_called_for_an_unclassifiable_file(self, tmp_path):
        write_fits(tmp_path / "mystery.fit", filt="SHO")
        asked: list[tuple[Path, str | None]] = []
        channels = detect_channels(tmp_path, ask=lambda f, fv: asked.append((f, fv)) or "OIII")
        assert [c.channel for c in channels] == ["OIII"]
        assert asked and asked[0][1] == "SHO"

    def test_ask_skip_drops_the_file(self, tmp_path):
        write_fits(tmp_path / "mystery.fit", filt="SHO")
        trio(tmp_path)
        channels = detect_channels(tmp_path, ask=lambda f, fv: None)
        assert [c.channel for c in channels] == ["Ha", "OIII", "Sii"]

    def test_ask_none_fails_instead_of_prompting(self, tmp_path):
        write_fits(tmp_path / "mystery.fit", filt="SHO")
        with pytest.raises(UserHandledError, match="Could not tell what channel"):
            detect_channels(tmp_path, ask=None)


class TestCanonicalize:
    def test_renames_to_canonical_names(self, tmp_path):
        files = trio(tmp_path)
        paths, channel_map = canonicalize(tmp_path, detect_channels(tmp_path))
        assert channel_map == {
            "Ha": "stacked_Ha.fits",
            "OIII": "stacked_OIII.fits",
            "Sii": "stacked_Sii.fits",
        }
        for original, canonical in zip(files, paths, strict=True):
            assert not original.exists()
            assert canonical.exists()
        # The renamed files still read (the header travels with the rename).
        assert detect_channels(tmp_path)[0].channel == "Ha"

    def test_is_idempotent(self, tmp_path):
        trio(tmp_path)
        first = canonicalize(tmp_path, detect_channels(tmp_path))
        second = canonicalize(tmp_path, detect_channels(tmp_path))
        assert first == second

    def test_refuses_to_overwrite_a_different_file(self, tmp_path):
        src = write_fits(tmp_path / "NGC 281 Ha.fit", filt="H")
        (tmp_path / "stacked_Ha.fits").write_bytes(b"someone else's plate")
        channels = [ImportedChannel("Ha", src, {"OBJECT": "NGC 281W"}, "H", "HaOiii")]
        with pytest.raises(UserHandledError, match="already exists as a different"):
            canonicalize(tmp_path, channels)


class TestSeedAndSessions:
    def _channel(self, name: Path, header: dict) -> ImportedChannel:
        return ImportedChannel("Ha", name, header, "H", "HaOiii")

    def test_default_metadata_carries_the_duo_filter(self, tmp_path):
        ha = self._channel(tmp_path / "stacked_Ha.fits", {"OBJECT": "NGC 281W", "EXPTIME": 300.0})
        meta = default_metadata([ha])
        assert meta["FILTER"] == "HaOiii"
        assert meta["IMAGETYP"] == "light"
        assert meta["OBJECT"] == "NGC 281W"

    def test_seed_rows_reference_canonical_files(self, tmp_path):
        rows = seed_rows([tmp_path / "stacked_Ha.fits"], {"FILTER": "HaOiii"})
        assert rows == [
            {
                "FILTER": "HaOiii",
                "abspath": str(tmp_path / "stacked_Ha.fits"),
                "path": "stacked_Ha.fits",
            }
        ]

    def test_synthetic_sessions_shape(self, tmp_path):
        channel = self._channel(
            tmp_path / "stacked_Ha.fits",
            {
                "OBJECT": "NGC 281W",
                "DATE-OBS": "2026-10-29T00:14:21.645",
                "EXPTIME": 300.0,
                "TELESCOP": "EQMod Mount",
            },
        )
        sessions = synthetic_sessions([channel])
        assert len(sessions) == 1
        session = sessions[0]
        assert session["imagetyp"] == "light"
        assert session["filter"] == "Ha"
        assert session["num_images"] == 1
        assert session["exptime"] == 300.0
        assert session["metadata"]["IMAGETYP"] == "light"
        assert session["metadata"]["FILTER"] == "Ha"

    def test_synthetic_sessions_report_the_imported_channel(self, tmp_path):
        """Report the captured channel, not the pipeline's synthetic duo gate."""
        trio(tmp_path)
        channels = detect_channels(tmp_path)
        sessions = synthetic_sessions(channels)
        assert [session["filter"] for session in sessions] == ["Ha", "OIII", "Sii"]
        assert [session["metadata"]["FILTER"] for session in sessions] == ["Ha", "OIII", "Sii"]
        # …while the seed the recipes gate on is unchanged (doc/plans/import.md §4 D4).
        assert default_metadata(channels)["FILTER"] == "HaOiii"

    def test_reported_filter_does_not_claim_a_vendor_product(self, tmp_path):
        """A reported import filter must not match a catalog entry (no Optolong link)."""
        import importlib.resources
        from typing import Any, cast

        import tomlkit

        from starbash.report import match_equipment

        document = tomlkit.parse(
            importlib.resources.files("starbash.defaults").joinpath("starbash.toml").read_text()
        )
        catalog = cast(Any, document["equipment"])

        trio(tmp_path)
        for session in synthetic_sessions(detect_channels(tmp_path)):
            matched = match_equipment(session["metadata"], catalog)
            assert "url" not in matched["filter"]
            assert matched["filter"]["fits"]["filter"] == session["filter"]

    def test_synthetic_sessions_broadband_reports_its_own_filter(self, tmp_path):
        write_fits(tmp_path / "m33_L.fit", filt="L", obj="M33")
        sessions = synthetic_sessions(detect_channels(tmp_path))
        assert sessions[0]["filter"] == "L"
        assert sessions[0]["metadata"]["FILTER"] == "L"

    def test_synthetic_sessions_broadband_without_filter_reports_none(self, tmp_path):
        write_fits(tmp_path / "plate.fit", filt=None)
        sessions = synthetic_sessions(detect_channels(tmp_path))
        assert sessions[0]["filter"] == "None"

    def test_synthetic_sessions_skip_undated_files(self, tmp_path):
        channel = self._channel(tmp_path / "stacked_Ha.fits", {})
        assert synthetic_sessions([channel]) == []


class TestHasImportedBlock:
    """``sb import --dir`` treats a finished target as a reprocess (plan §1)."""

    def _main_toml(self, root: Path, body: str) -> None:
        (root / ".starbash").mkdir(parents=True, exist_ok=True)
        (root / ".starbash" / "main.toml").write_text(body, encoding="utf-8")

    def test_true_for_a_recorded_import(self, tmp_path):
        self._main_toml(
            tmp_path,
            '[repo]\nkind = "processed-target"\n[imported]\nsource_dir = "/x"\n'
            'target = "ngc281w"\n[imported.channels]\nHa = "NGC 281 Ha.fit"\n',
        )
        assert has_imported_block(tmp_path) is True

    def test_false_without_a_config(self, tmp_path):
        assert has_imported_block(tmp_path) is False

    def test_false_for_a_plain_processed_target(self, tmp_path):
        # A normal target has .starbash/main.toml but no [imported] block.
        self._main_toml(tmp_path, '[repo]\nkind = "processed-target"\n[[stages]]\nname = "crop"\n')
        assert has_imported_block(tmp_path) is False

    def test_false_without_a_channel_map(self, tmp_path):
        # run_import() would fall back to a folder scan, so this is not a reprocess.
        self._main_toml(
            tmp_path, '[imported]\nsource_dir = "/x"\ntarget = "ngc281w"\n[imported.channels]\n'
        )
        assert has_imported_block(tmp_path) is False

    def test_false_for_an_unparseable_config(self, tmp_path):
        self._main_toml(tmp_path, "this is [[[ not toml\n")
        assert has_imported_block(tmp_path) is False
