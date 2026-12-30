"""Tests for local GitHub Pages site generation."""

import ast
from pathlib import Path
from types import SimpleNamespace

import tomlkit

from starbash.processed_target import ParameterOption, StageOption
from starbash.publish.github import (
    GitHubPublisher,
    _file_row,
    file_tree_html,
    stage_tree_html,
)


def _publisher(tmp_path: Path) -> GitHubPublisher:
    processed = tmp_path / "processed"
    processed.mkdir(exist_ok=True)
    repo = SimpleNamespace(get_path=lambda: processed)
    sb = SimpleNamespace(repo_manager=SimpleNamespace(get_repos_by_kind=lambda kind: [repo]))
    return GitHubPublisher(sb, tmp_path / "site")


def _publisher_for_user(tmp_path: Path, username: str) -> GitHubPublisher:
    processed = tmp_path / "processed"
    processed.mkdir(exist_ok=True)
    repo = SimpleNamespace(get_path=lambda: processed)
    sb = SimpleNamespace(repo_manager=SimpleNamespace(get_repos_by_kind=lambda kind: [repo]))
    return GitHubPublisher(sb, tmp_path / "site", github_username=username)


def test_publisher_reads_split_target_and_publishes_main_toml(tmp_path):
    """The publisher discovers split metadata and copies the workflow file."""
    processed = tmp_path / "processed"
    target = processed / "M 42!"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (metadata / "about.toml").write_text('[about]\nsummary = "A target"\n[target]\nid = "M 42!"\n')
    (metadata / "sessions.toml").write_text('[[sessions]]\ndate = "2026-08-31"\nframes = []\n')
    (target / "M 42.jpg").write_bytes(b"jpeg")

    publisher = _publisher(tmp_path)
    publisher.publish()

    asset = tmp_path / "site" / "assets" / "targets" / "m-42" / "main.toml"
    post = tmp_path / "site" / "targets" / "m-42.md"
    assert asset.read_text() == (metadata / "main.toml").read_text()
    assert "View processing workflow" in post.read_text()
    assert "../../assets/targets/m-42/main.toml" in post.read_text()
    assert 'image: "/assets/targets/m-42/M 42.jpg"' in post.read_text()
    assert "baseurl: /starbash-public" in (tmp_path / "site" / "_config.yml").read_text()
    assert (tmp_path / "site" / "favicon.ico").read_bytes() == (
        Path(__file__).parents[2] / "src" / "starbash" / "assets" / "favicon.ico"
    ).read_bytes()
    assert (
        "href=\"{{ '/favicon.ico' | relative_url }}\""
        in (tmp_path / "site" / "_layouts" / "default.html").read_text()
    )


def test_publisher_renders_github_username_in_target_title(tmp_path):
    """The publisher passes the authenticated GitHub username to Jinja."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (metadata / "about.toml").write_text('[target]\nid = "M 42"\n')

    _publisher_for_user(tmp_path, "geeksville").publish()

    post = (tmp_path / "site" / "targets" / "m-42.md").read_text()
    assert 'title: "M 42 by geeksville"' in post


def test_publisher_wipes_stale_site_files(tmp_path):
    """The publisher removes old generated files before rebuilding the site."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (metadata / "about.toml").write_text('[target]\nid = "M 42"\n')
    (target / "M 42.jpg").write_bytes(b"jpeg")

    site = tmp_path / "site"
    stale = site / "stale-file.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("should be removed")

    publisher = GitHubPublisher(_publisher(tmp_path).sb, site)
    publisher.publish()

    assert not stale.exists()
    assert (site / "index.md").exists()


def test_publisher_generates_distinct_pages_for_legacy_targets(tmp_path):
    """Legacy root-level target metadata does not collapse targets to one page."""
    processed = tmp_path / "processed"
    legacy = processed / "m31"
    legacy_metadata = legacy / ".starbash"
    legacy_metadata.mkdir(parents=True)
    (legacy_metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (legacy_metadata / "about.toml").write_text(
        'summary = "M 31 summary"\n'
        "[about]\n"
        'summary = "placeholder summary"\n'
        'target.id = "$target"\n'
        "[target]\n"
        'id = "M 31"\n'
    )

    modern = processed / "sh291"
    modern_metadata = modern / ".starbash"
    modern_metadata.mkdir(parents=True)
    (modern_metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (modern_metadata / "about.toml").write_text(
        '[about]\nsummary = "Sh2 91 summary"\ntarget.id = "Sh2 91"\n'
    )

    publisher = _publisher(tmp_path)
    publisher.publish()

    site = tmp_path / "site"
    index = (site / "index.md").read_text()
    m31_post = (site / "targets" / "m-31.md").read_text()
    assert "[M 31](targets/m-31)" in index
    assert "[Sh2 91](targets/sh2-91)" in index
    assert "M 31 summary" in m31_post
    assert "$target" not in m31_post
    assert (site / "assets" / "targets" / "m-31" / "main.toml").exists()
    assert (site / "assets" / "targets" / "sh2-91" / "main.toml").exists()


def test_stage_tree_html_shows_defaults_grey_and_overrides_bold():
    """Recipe defaults render in the grey class, overrides in the accent class."""
    tree = stage_tree_html(
        [
            StageOption(
                name="stack_osc",
                description="Basic OSC stacking",
                excluded=False,
                parameters=[
                    ParameterOption(
                        name="registration",
                        description="Registration options",
                        default="rej w 3 3",
                    ),
                    ParameterOption(name="framing", description=None, default="max", value="min"),
                ],
                recipe_url="https://github.com/geeksville/starbash-recipes",
                tool="siril",
            ),
            StageOption(
                name="starremoval",
                description=None,
                excluded=True,
                parameters=[],
            ),
        ]
    )

    assert (
        '<a class="sb-stage-name" href="https://github.com/geeksville/starbash-recipes">stack_osc</a>'
        in tree
    )
    assert '<span class="sb-tool">siril</span>' in tree
    assert "Basic OSC stacking" in tree
    # A stage without a browsable recipe URL stays plain (starremoval has none).
    assert '<span class="sb-stage-name">starremoval</span>' in tree
    # A plain default is shown in the grey styling.
    assert '<span class="sb-default">= &quot;rej w 3 3&quot;</span>' in tree
    # An override is bold/accent, with the grey default it replaced beside it.
    assert '<span class="sb-override">= &quot;min&quot;</span>' in tree
    assert '<span class="sb-default">(default &quot;max&quot;)</span>' in tree
    # Excluded stages stay visible but dimmed and marked skipped.
    assert 'class="sb-stage excluded"' in tree
    assert '<span class="sb-skip">skipped</span>' in tree
    # The legend explains the two colours.
    assert "recipe default" in tree
    assert "override" in tree


def test_stage_tree_html_escapes_recipe_and_target_text():
    """Stage names, descriptions and values are HTML-escaped."""
    tree = stage_tree_html(
        [
            StageOption(
                name='evil<script>"stage"',
                description="<&description>",
                excluded=False,
                parameters=[ParameterOption(name='p"name', description=None, default='"&<')],
            )
        ]
    )

    assert "<script>" not in tree
    assert "<&description>" not in tree
    assert "&amp;" in tree
    assert "&lt;" in tree


def test_stage_tree_html_is_empty_without_stages():
    """A target with no recorded stages renders no tree at all."""
    assert stage_tree_html([]) == ""


def test_file_tree_html_lists_directories_before_files_with_sizes(tmp_path):
    """Directories nest (listed first); files follow, each with its size."""
    root = tmp_path / "M 42"
    (root / ".starbash").mkdir(parents=True)
    (root / ".starbash" / "main.toml").write_text("x")
    (root / "stacked.fits").write_bytes(b"a" * 2048)
    (root / "M 42.jpg").write_bytes(b"jpeg")

    tree = file_tree_html(root)

    assert tree.startswith('<div class="sb-files">')
    assert "1 folder(s) · 3 file(s)" in tree
    # The directory nests its file, and is presented before the top-level files.
    assert '<span class="sb-dir-name">.starbash/</span>' in tree
    assert '<span class="sb-file-name">main.toml</span>' in tree
    dir_index = tree.index(".starbash/")
    assert dir_index < tree.index("M 42.jpg")
    assert dir_index < tree.index("stacked.fits")
    # Files carry a human-readable size, and are name-sorted case-insensitively.
    assert '<span class="sb-size">2.0 KB</span>' in tree
    assert tree.index("M 42.jpg") < tree.index("stacked.fits")


def test_file_tree_html_escapes_names(tmp_path):
    """File and directory names are HTML-escaped."""
    root = tmp_path / "M 42"
    sub = root / "sub&dir"
    sub.mkdir(parents=True)
    (sub / "inner&file.fits").write_bytes(b"x")

    tree = file_tree_html(root)

    # '&' is a legal filename character on every platform, so this exercises the
    # escaper end to end for both a directory name and a file name.
    assert "sub&amp;dir/" in tree
    assert "inner&amp;file.fits" in tree

    # '<' and '>' cannot be stored in a Windows filename (the filesystem reserves
    # them), so drive the exact row renderer with a lexical Path instead -- it is
    # never stat-ed against the filesystem and so works on every platform.
    row = _file_row(Path("a<b>&.fits"))
    assert "<b>" not in row
    assert "&lt;b&gt;" in row
    assert "&amp;" in row


def test_file_tree_html_is_empty_without_files(tmp_path):
    """A missing or empty directory renders no tree at all."""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert file_tree_html(empty) == ""
    assert file_tree_html(tmp_path / "missing") == ""


def test_publisher_renders_recipe_defaults_and_target_overrides(tmp_path):
    """The target page carries the stage tree, merging recipe declarations in."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text(
        "[repo]\n"
        'kind = "processed-target"\n'
        "[[stages]]\n"
        'name = "stack_osc"\n'
        "[[stages.overrides]]\n"
        'name = "registration"\n'
        'value = "rej w 4 4"\n'
        "[[stages]]\n"
        'name = "starremoval"\n'
        "excluded = true\n"
    )
    (metadata / "about.toml").write_text('[about]\nsummary = "A target"\n[target]\nid = "M 42"\n')

    recipe = SimpleNamespace(
        config=tomlkit.parse(
            "[[stages]]\n"
            'name = "stack_osc"\n'
            'description = "Basic OSC stacking"\n'
            'tool.name = "siril"\n'
            "[[stages.parameters]]\n"
            'name = "registration"\n'
            'default = "rej w 3 3"\n'
            'description = "Registration options for Siril stacking"\n'
            "[[stages.parameters]]\n"
            'name = "framing"\n'
            'default = "max"\n'
        )
    )
    repo = SimpleNamespace(get_path=lambda: processed)
    sb = SimpleNamespace(
        repo_manager=SimpleNamespace(get_repos_by_kind=lambda kind: [repo]),
        get_recipes=lambda: [recipe],
    )

    GitHubPublisher(sb, tmp_path / "site").publish()

    post = (tmp_path / "site" / "targets" / "m-42.md").read_text()
    assert '<div class="sb-stages">' in post
    assert "stack_osc" in post
    assert '<span class="sb-tool">siril</span>' in post
    assert "Basic OSC stacking" in post
    # Default in grey, override in the bold accent next to the default it replaced.
    assert '<span class="sb-default">= &quot;max&quot;</span>' in post
    assert '<span class="sb-override">= &quot;rej w 4 4&quot;</span>' in post
    assert '<span class="sb-default">(default &quot;rej w 3 3&quot;)</span>' in post
    # The excluded stage is visible but marked skipped.
    assert 'class="sb-stage excluded"' in post
    assert "starremoval" in post
    assert '<span class="sb-skip">skipped</span>' in post


def test_publisher_renders_stage_tree_without_recipe_repos(tmp_path):
    """Stages are still listed when the context has no recipe declarations."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text(
        '[repo]\nkind = "processed-target"\n'
        "[[stages]]\n"
        'name = "stack_osc"\n'
        "[[stages.overrides]]\n"
        'name = "registration"\n'
        'value = "rej w 4 4"\n'
    )
    (metadata / "about.toml").write_text('[about]\nsummary = "A target"\n[target]\nid = "M 42"\n')

    _publisher(tmp_path).publish()

    post = (tmp_path / "site" / "targets" / "m-42.md").read_text()
    assert '<div class="sb-stages">' in post
    assert "stack_osc" in post
    assert '<span class="sb-override">= &quot;rej w 4 4&quot;</span>' in post


def test_publisher_shows_target_coordinates(tmp_path):
    """The page includes RA/Dec when the target metadata carries them."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (metadata / "about.toml").write_text(
        "[about]\n"
        'summary = "A target"\n'
        "[target]\n"
        'id = "M 42"\n'
        'ra = "05 35 17.3"\n'
        'dec = "-05 23 28"\n'
    )

    _publisher(tmp_path).publish()

    post = (tmp_path / "site" / "targets" / "m-42.md").read_text()
    assert "**Coordinates:** RA 05 35 17.3 / Dec -05 23 28" in post


def test_publisher_generates_non_fat_and_fat_export_zip_with_attribution(tmp_path):
    """Non-fat exports contain only .starbash/*.toml; fat exports also include stacked*.fits."""
    import zipfile

    processed = tmp_path / "processed"
    # Target 1: non-fat local target (has logs and derived FITS that must be excluded)
    local_target = processed / "M 42"
    local_meta = local_target / ".starbash"
    local_meta.mkdir(parents=True)
    (local_meta / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (local_meta / "about.toml").write_text(
        "[about]\nimported = false\n"
        '[target]\nid = "M 42"\n'
        "[export]\nfat = false\n"
        '[processing.citation]\ncff-version = "1.2.0"\nmessage = "Cite"\n'
        'url = "https://example.com/m42"\nlicense = "CC-BY-4.0"\n'
        '[[processing.citation.authors]]\ngiven-names = "Kevin"\nfamily-names = "Hester"\n'
    )
    (local_meta / "sessions.toml").write_text(
        '[[sessions]]\ndate = "2026-08-31"\nframes = []\n'
        '[sessions.citation]\ncff-version = "1.2.0"\nmessage = "Cite data"\n'
        'url = "https://collector.example"\n'
        '[[sessions.citation.authors]]\nname = "Collector"\n'
    )
    (local_meta / "starbash.log").write_text("secret local log")
    (local_meta / "run-log.toml").write_text("[run]\n")
    (local_target / "stacked.fits").write_bytes(b"stacked")
    (local_target / "M 42.jpg").write_bytes(b"jpeg")

    # Target 2: fat imported target
    fat_target = processed / "ngc281"
    fat_meta = fat_target / ".starbash"
    fat_meta.mkdir(parents=True)
    (fat_meta / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (fat_meta / "about.toml").write_text(
        '[about]\nimported = true\n[target]\nid = "NGC 281"\n[export]\nfat = true\n'
    )
    (fat_meta / "sessions.toml").write_text("")
    (fat_target / "stacked_Ha.fits").write_bytes(b"ha")
    (fat_target / "crop_stacked_Ha.fits").write_bytes(b"derived-should-be-excluded")
    (fat_target / "SHO.fits").write_bytes(b"derived-sho-should-be-excluded")

    _publisher_for_user(tmp_path, "geeksville").publish()

    site = tmp_path / "site"
    non_fat_zip = site / "targets" / "m-42" / "export.zip"
    fat_zip = site / "targets" / "ngc-281" / "export.zip"
    assert non_fat_zip.exists()
    assert fat_zip.exists()

    with zipfile.ZipFile(non_fat_zip) as zf:
        assert sorted(zf.namelist()) == [
            ".starbash/about.toml",
            ".starbash/main.toml",
            ".starbash/sessions.toml",
        ]

    with zipfile.ZipFile(fat_zip) as zf:
        assert sorted(zf.namelist()) == [
            ".starbash/about.toml",
            ".starbash/main.toml",
            ".starbash/sessions.toml",
            "stacked_Ha.fits",
        ]

    m42_post = (site / "targets" / "m-42.md").read_text()
    assert "## Attribution & Export" in m42_post
    assert "[Kevin Hester](https://example.com/m42)" in m42_post
    assert "[Collector](https://collector.example)" in m42_post
    assert "License: CC-BY-4.0" in m42_post
    assert "(export.zip)" in m42_post
    assert not (site / "targets" / "m-42" / "export.json").exists()
    assert "starbash import --url" not in m42_post

    # Fat export (ngc-281) is routed to GitHub Releases + export.json + manifest
    import json

    release_url = (
        "https://github.com/geeksville/starbash-public/releases/download/exports/ngc-281-export.zip"
    )
    ngc_post = (site / "targets" / "ngc-281.md").read_text()
    assert f"({release_url})" in ngc_post
    assert (
        "starbash import --url https://geeksville.github.io/starbash-public/targets/ngc-281/"
        in ngc_post
    )
    export_json = json.loads((site / "targets" / "ngc-281" / "export.json").read_text())
    assert export_json["url"] == release_url
    assert len(export_json["sha256"]) == 64
    manifest = json.loads((site / ".starbash-release-assets.json").read_text())
    assert manifest["assets"] == [
        {
            "name": "ngc-281-export.zip",
            "site_path": "targets/ngc-281/export.zip",
            "sha256": export_json["sha256"],
            "size": fat_zip.stat().st_size,
        }
    ]


def test_publisher_renders_file_tree_of_the_output_directory(tmp_path):
    """The target page ends with a pretty tree of the processed directory's files."""
    processed = tmp_path / "processed"
    target = processed / "M 42"
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n')
    (metadata / "about.toml").write_text('[target]\nid = "M 42"\n')
    (target / "stacked_Ha.fits").write_bytes(b"a" * 2048)
    (target / "merged_SHO.jpg").write_bytes(b"jpeg")

    _publisher(tmp_path).publish()

    post = (tmp_path / "site" / "targets" / "m-42.md").read_text()
    assert "## Files" in post
    assert '<div class="sb-files">' in post
    assert '<span class="sb-dir-name">.starbash/</span>' in post
    assert '<span class="sb-file-name">stacked_Ha.fits</span>' in post
    assert '<span class="sb-file-name">merged_SHO.jpg</span>' in post
    assert '<span class="sb-size">2.0 KB</span>' in post
    # The Files section is the final section on the page.
    assert post.index("## Files") > post.index("## Sessions")


def _write_a_publishable_target(processed: Path, name: str = "M 42!") -> None:
    """Write the split metadata a publishable target needs."""
    target = processed / name
    metadata = target / ".starbash"
    metadata.mkdir(parents=True)
    (metadata / "main.toml").write_text('[repo]\nkind = "processed-target"\n', encoding="utf-8")
    (metadata / "about.toml").write_text(
        '[about]\nsummary = "A target"\n[target]\nid = "M 42!"\n', encoding="utf-8"
    )
    (metadata / "sessions.toml").write_text(
        '[[sessions]]\ndate = "2026-08-31"\nframes = []\n', encoding="utf-8"
    )
    (target / "M 42.jpg").write_bytes(b"jpeg")


def _system_default_is_cp1252(monkeypatch) -> None:
    """Make an *un-encoded* ``Path.write_text`` fall back to cp1252, as Windows does.

    ``write_text(data)`` without an encoding uses the platform default — cp1252 on Windows —
    and patching ``locale`` cannot drive it (CPython's ``open()`` reads the *C* module's
    ``_locale.getpreferredencoding``).  Intercepting the write reproduces issue #29
    deterministically; a write that asks for utf-8 is left untouched.
    """
    real = Path.write_text

    def write_text(self, data, encoding=None, errors=None, newline=None):  # noqa: ANN001, ANN202
        return real(self, data, encoding=encoding or "cp1252", errors=errors, newline=newline)

    monkeypatch.setattr(Path, "write_text", write_text)


class TestPublishedPagesAreUtf8:
    """Issue #29: a page written in the system code page is not valid UTF-8."""

    def test_every_published_text_file_decodes_as_utf8(self, tmp_path, monkeypatch):
        """cp1252 writes ``·``/``—`` as single bytes, which no UTF-8 decoder accepts."""
        processed = tmp_path / "processed"
        processed.mkdir()
        _write_a_publishable_target(processed)
        _system_default_is_cp1252(monkeypatch)

        _publisher(tmp_path).publish()

        site = tmp_path / "site"
        text_files = [
            path
            for path in sorted(site.rglob("*"))
            if path.is_file() and path.suffix in {".md", ".html", ".json", ".yml", ".toml"}
        ]
        assert text_files, "the fixture must publish something to test"
        for path in text_files:
            path.read_bytes().decode("utf-8")  # UnicodeDecodeError without the fix

        # The test would pass vacuously if nothing non-ASCII reached the pages.
        assert any(
            any(ord(char) > 127 for char in path.read_text(encoding="utf-8")) for path in text_files
        ), "a published file must contain a non-ASCII character for this test to mean anything"


class TestTextIoOnThePublishPath:
    """A missing ``encoding=`` is the platform default — the bug behind issue #29."""

    @staticmethod
    def _guarded_files() -> list[Path]:
        """The publish path, plus the template loader that feeds it."""
        source = Path(__file__).parents[2] / "src" / "starbash"
        return sorted(source.joinpath("publish").glob("*.py")) + [source / "toml.py"]

    @staticmethod
    def _is_text_mode(call) -> bool:
        """False for ``open()`` in a binary mode, where an encoding means nothing."""
        mode = ""
        if call.args and isinstance(call.args[0], ast.Constant):
            mode = str(call.args[0].value)
        for keyword in call.keywords:
            if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
                mode = str(keyword.value.value)
        return "b" not in mode

    @staticmethod
    def _is_file_open(call) -> bool:
        """True for a *file* ``open`` in text mode — not, say, ``ProcessedTarget.open()``.

        The builtin is a bare ``open(...)``; a method call on a lower-case receiver is a file
        object (``path.open("rb")``), while a capitalised receiver names a class.
        """
        func = call.func
        if isinstance(func, ast.Name):
            return True
        if isinstance(func, ast.Attribute):
            receiver = func.value
            return not (isinstance(receiver, ast.Name) and receiver.id[:1].isupper())
        return False

    def test_every_text_read_and_write_names_its_encoding(self):
        missing: list[str] = []
        for path in self._guarded_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else None
                if name not in {"read_text", "write_text", "open"}:
                    continue
                if name == "open" and not (self._is_file_open(node) and self._is_text_mode(node)):
                    continue
                if not any(keyword.arg == "encoding" for keyword in node.keywords):
                    missing.append(f"{path.name}:{node.lineno}: {name}() without encoding=")

        assert not missing, (
            "text I/O must name its encoding, or a Windows run writes the system code page "
            "(issue #29):\n" + "\n".join(missing)
        )
