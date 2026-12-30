"""Generate a local GitHub Pages-compatible Jekyll site."""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import warnings
import zipfile
from collections.abc import Sequence
from importlib import resources
from pathlib import Path
from typing import Any

import pygal
from jinja2 import Environment, PackageLoader
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from tomlkit.exceptions import ParseError

from starbash import console
from starbash.citation import build_user_citation, default_github_target_url
from starbash.paths import get_publish_site_dir
from starbash.processed_target import ProcessedTarget, StageOption, stage_declarations
from starbash.publish.github_publish import EXPORTS_RELEASE_TAG, RELEASE_ASSETS_MANIFEST


def release_asset_download_url(
    owner: str,
    asset_name: str,
    *,
    repository: str = "starbash-public",
    tag: str = EXPORTS_RELEASE_TAG,
) -> str:
    """Return the public download URL for an asset attached to the exports release."""
    return f"https://github.com/{owner}/{repository}/releases/download/{tag}/{asset_name}"


def _sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def slugify(value: str) -> str:
    """Return a stable, URL-safe target slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "target"


def plain(value: Any) -> Any:
    """Convert TOML containers into ordinary Python containers."""
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def equipment_rows(equipment: Any) -> list[dict[str, str | None]]:
    """Normalize current and legacy equipment records for the report table."""
    if not isinstance(equipment, dict):
        return []
    rows: list[dict[str, str | None]] = []
    for kind, record in equipment.items():
        if not isinstance(record, dict):
            continue
        model_value = record.get("model")
        if isinstance(model_value, dict):
            model = model_value.get("long") or model_value.get("short")
        else:
            model = model_value
        if not model:
            fits = record.get("fits", {})
            if isinstance(fits, dict):
                model = next((value for value in fits.values() if value), None)
        url = record.get("url", {})
        info_url = url.get("info") if isinstance(url, dict) else None
        rows.append(
            {
                "kind": str(kind),
                "model": str(model) if model else "Unknown",
                "url": str(info_url) if info_url else None,
            }
        )
    return rows


#: Stylesheet for :func:`stage_tree_html`, scoped to its wrapper so it cannot
#: fight the site theme.  Colours are tuned for the dark ``jekyll-theme-midnight``
#: look: defaults are a muted grey-blue, overrides a bold amber accent.
_STAGE_TREE_CSS = """\
.sb-stages{margin:1.25em 0;font-size:.92rem;line-height:1.5}
.sb-stages ul{list-style:none;margin:.25rem 0;padding:0}
.sb-stages .sb-stage{margin:.35rem 0;padding-left:1.1rem;border-left:2px solid rgba(128,150,180,.45)}
.sb-stages .sb-stage-name{font-weight:600}
.sb-stages a.sb-stage-name{color:inherit;text-decoration:underline dotted;text-underline-offset:.15em}
.sb-stages .sb-tool,.sb-stages .sb-role,.sb-stages .sb-skip{display:inline-block;margin-left:.45rem;padding:.05rem .45rem;border:1px solid rgba(128,150,180,.55);border-radius:.7rem;font-size:.7rem;letter-spacing:.05em;text-transform:uppercase;opacity:.85;vertical-align:.1em}
.sb-stages .sb-skip{border-style:dashed}
.sb-stages .sb-stage.excluded{opacity:.55}
.sb-stages .sb-stage.excluded .sb-stage-name{text-decoration:line-through}
.sb-stages .sb-recipe{margin-left:.45rem;font-size:.78rem;opacity:.9}
.sb-stages .sb-stage-desc{margin-left:.45rem;opacity:.7;font-size:.85rem}
.sb-stages .sb-params{padding-left:1.35rem;margin:.1rem 0}
.sb-stages .sb-param{margin:.05rem 0}
.sb-stages .sb-pname{opacity:.92}
.sb-stages .sb-default{color:#9fb0c3;font-weight:400}
.sb-stages .sb-override{color:#ffb454;font-weight:700}
.sb-stages .sb-legend{font-size:.8rem;opacity:.85;margin:.2rem 0 .6rem}"""


def _display_value(value: Any) -> str:
    """Render a parameter value the way its TOML line would be written."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)


def _esc(value: Any) -> str:
    """HTML-escape any value bound for the stage tree."""
    return html.escape(str(value), quote=True)


def _param_row(param: Any) -> str:
    """One parameter line: grey default, or a bold amber override beside it."""
    bits = ['<li class="sb-param"']
    if param.description:
        bits.append(f' title="{_esc(param.description)}"')
    bits.append(f'><span class="sb-pname">{_esc(param.name)}</span>')
    if param.is_overridden:
        bits.append(f' <span class="sb-override">= {_esc(_display_value(param.value))}</span>')
        if param.default is not None:
            bits.append(
                f' <span class="sb-default">(default {_esc(_display_value(param.default))})</span>'
            )
    elif param.default is not None:
        bits.append(f' <span class="sb-default">= {_esc(_display_value(param.default))}</span>')
    else:
        bits.append(' <span class="sb-default">(no default)</span>')
    bits.append("</li>")
    return "".join(bits)


def _stage_row(stage: StageOption) -> list[str]:
    """The ``<li>`` for one stage: header line plus its parameter lines."""
    css = "sb-stage excluded" if stage.excluded else "sb-stage"
    # The stage name links to the recipe its TOML came from, when that recipe
    # has a browsable (http(s)) URL; local/`pkg://` sources stay plain text.
    recipe_url = str(stage.recipe_url) if stage.recipe_url else ""
    if recipe_url.startswith("http"):
        name_html = f'<a class="sb-stage-name" href="{_esc(recipe_url)}">{_esc(stage.name)}</a>'
    else:
        name_html = f'<span class="sb-stage-name">{_esc(stage.name)}</span>'
    head = [name_html]
    if stage.tool:
        head.append(f'<span class="sb-tool">{_esc(stage.tool)}</span>')
    if stage.role:
        head.append(f'<span class="sb-role">{_esc(stage.role)}</span>')
    if stage.excluded:
        head.append('<span class="sb-skip">skipped</span>')
    if stage.description:
        head.append(f'<span class="sb-stage-desc">{_esc(stage.description)}</span>')

    lines = [f'<li class="{css}">', f'<div class="sb-stage-head">{" ".join(head)}</div>']
    if stage.parameters:
        lines.append('<ul class="sb-params">')
        lines.extend(_param_row(param) for param in stage.parameters)
        lines.append("</ul>")
    lines.append("</li>")
    return lines


def stage_tree_html(stages: Sequence[StageOption]) -> str:
    """Render a target's stages as an HTML tree for its report page.

    Every stage the target records is shown, in order, with the parameters its
    recipe declares: the recipe *defaults* render in muted grey, while values
    this target *overrides* render in a bolder amber accent right beside the
    default they replaced.  Excluded stages stay visible but dimmed and marked
    "skipped", so the tree shows exactly which stages were used.

    Returns ``""`` for a target with no recorded stages.
    """
    if not stages:
        return ""

    lines = [
        '<div class="sb-stages">',
        "<style>",
        _STAGE_TREE_CSS,
        "</style>",
        '<div class="sb-legend">Parameters: <span class="sb-default">grey = recipe default</span>'
        ' &middot; <span class="sb-override">amber = this target&rsquo;s override</span></div>',
        '<ul class="sb-stage-list">',
    ]
    for stage in stages:
        lines.extend(_stage_row(stage))
    lines.extend(["</ul>", "</div>"])
    return "\n".join(lines)


#: Stylesheet for :func:`file_tree_html`, scoped to its wrapper so it cannot fight
#: the site theme.  Monospace, so the nested list reads like a directory tree;
#: colours echo :data:`_STAGE_TREE_CSS` (muted grey-blue for the chrome, folder
#: names a touch brighter than the muted file sizes).
_FILE_TREE_CSS = """\
.sb-files{margin:1.25em 0;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:.85rem;line-height:1.55}
.sb-files .sb-file-legend{opacity:.8;margin:.2rem 0 .6rem}
.sb-files ul{list-style:none;margin:0;padding:0}
.sb-files ul.sb-file-list{padding-left:1.05rem;border-left:1px solid rgba(128,150,180,.35)}
.sb-files>ul.sb-file-list{padding-left:0;border-left:0}
.sb-files li{margin:.08rem 0;white-space:nowrap}
.sb-files .sb-dir-name{font-weight:600;color:#cfd8e3}
.sb-files .sb-file-name{color:#e6ebf1}
.sb-files .sb-size{color:#8fa0b4;margin-left:.6rem;font-size:.78rem}"""

#: Byte-size units, smallest first, for :func:`_human_size`.
_SIZE_UNITS = ("B", "KB", "MB", "GB", "TB")


def _human_size(size: int) -> str:
    """Format a byte count compactly, e.g. ``3 B`` or ``1.2 MB``."""
    value = float(max(size, 0))
    for unit in _SIZE_UNITS[:-1]:
        if value < 1024:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} {_SIZE_UNITS[-1]}"


def _iter_tree_children(directory: Path) -> tuple[list[Path], list[Path]]:
    """Split a directory into ``(sub-directories, files)``, each name-sorted.

    A symlinked directory is listed but never descended into, so a link can never
    send the report into an endless walk.  Directories sort before files (both
    case-insensitively), matching how the ``tree`` command presents a directory.
    """
    subdirs: list[Path] = []
    files: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return subdirs, files
    for entry in entries:
        try:
            if entry.is_symlink() or entry.is_file():
                files.append(entry)
            elif entry.is_dir():
                subdirs.append(entry)
        except OSError:
            continue
    subdirs.sort(key=lambda path: path.name.lower())
    files.sort(key=lambda path: path.name.lower())
    return subdirs, files


def _file_row(path: Path) -> str:
    """The ``<li>`` for one file: its HTML-escaped name plus a compact size."""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (
        f'<li class="sb-file"><span class="sb-file-name">{_esc(path.name)}</span>'
        f'<span class="sb-size">{_esc(_human_size(size))}</span></li>'
    )


def _file_tree_rows(directory: Path) -> tuple[list[str], int, int]:
    """Return ``(rows, file_count, dir_count)`` for ``directory``'s contents."""
    subdirs, files = _iter_tree_children(directory)
    rows: list[str] = []
    file_count = len(files)
    dir_count = len(subdirs)
    for sub in subdirs:
        child_rows, child_files, child_dirs = _file_tree_rows(sub)
        file_count += child_files
        dir_count += child_dirs
        rows.append(f'<li class="sb-dir"><span class="sb-dir-name">{_esc(sub.name)}/</span>')
        if child_rows:
            rows.append('<ul class="sb-file-list">')
            rows.extend(child_rows)
            rows.append("</ul>")
        rows.append("</li>")
    for path in files:
        rows.append(_file_row(path))
    return rows, file_count, dir_count


def file_tree_html(directory: Path) -> str:
    """Render a processed target's files as a pretty HTML tree for its page.

    Directories are listed before files at every level (both name-sorted) and each
    file shows its size, under a small folder/file count.  Names are HTML-escaped
    and the whole block is flush-left so kramdown passes it through raw.

    Returns ``""`` for a missing or empty directory, so a target with nothing to
    show simply omits the *Files* section.
    """
    if not directory.is_dir():
        return ""
    rows, file_count, dir_count = _file_tree_rows(directory)
    if not rows:
        return ""
    legend = f"{dir_count} folder(s) · {file_count} file(s)"
    lines = [
        '<div class="sb-files">',
        "<style>",
        _FILE_TREE_CSS,
        "</style>",
        f'<div class="sb-file-legend">{_esc(legend)}</div>',
        '<ul class="sb-file-list">',
        *rows,
        "</ul>",
        "</div>",
    ]
    return "\n".join(lines)


def _citation_author_text(citation: dict[str, Any]) -> str | None:
    """Format CFF ``authors`` entries into a readable display string."""
    authors = citation.get("authors")
    if not isinstance(authors, list) or not authors:
        return None
    parts: list[str] = []
    for author in authors:
        if not isinstance(author, dict):
            continue
        if author.get("name"):
            parts.append(str(author["name"]))
        else:
            given = str(author.get("given-names") or "").strip()
            family = str(author.get("family-names") or "").strip()
            combined = " ".join(p for p in (given, family) if p)
            if combined:
                parts.append(combined)
    return ", ".join(parts) if parts else None


def _citation_view(citation: Any) -> dict[str, Any] | None:
    """Normalize a CFF citation dict for template rendering."""
    if not isinstance(citation, dict) or not citation:
        return None
    author = _citation_author_text(citation)
    contact = citation.get("contact")
    email = str(contact.get("email") or "").strip() if isinstance(contact, dict) else ""
    url = str(citation.get("url") or "").strip()
    license_name = str(citation.get("license") or "").strip()
    version = str(citation.get("version") or "").strip()
    if not any((author, email, url, license_name)):
        return None
    return {
        "author": author,
        "email": email or None,
        "url": url or None,
        "license": license_name or None,
        "version": version or None,
        "date_released": citation.get("date-released"),
    }


def _reprocessable_fits(directory: Path) -> list[Path]:
    """Return base stacked FITS files in ``directory`` needed for reprocessing."""
    return sorted(
        (
            path
            for path in directory.iterdir()
            if path.is_file()
            and path.suffix.lower() in {".fit", ".fits"}
            and path.name.lower().startswith("stacked")
        ),
        key=lambda path: path.name.lower(),
    )


def _write_export_zip(target_dir: Path, dest_zip: Path, *, fat: bool) -> Path:
    """Create ``export.zip`` containing ``.starbash/*.toml`` and optional stacked FITS."""
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    metadata_dir = target_dir / ".starbash"
    toml_files = (
        sorted(
            (
                p
                for p in metadata_dir.iterdir()
                if p.is_file() and p.name in ("main.toml", "about.toml", "sessions.toml")
            ),
            key=lambda p: p.name,
        )
        if metadata_dir.is_dir()
        else []
    )
    fits_files = _reprocessable_fits(target_dir) if fat else []
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in toml_files:
            zf.write(path, arcname=f".starbash/{path.name}")
        for path in fits_files:
            zf.write(path, arcname=path.name)
    return dest_zip


class GitHubPublisher:
    """Generate a complete local Jekyll site from one processed repository."""

    def __init__(
        self,
        sb: Any,
        site_dir: Path | None = None,
        github_username: str | None = None,
    ) -> None:
        self.sb = sb
        self.site_dir = site_dir or get_publish_site_dir()
        self.github_username = github_username
        self.environment = Environment(loader=PackageLoader("starbash", "templates/report"))

    def _processed_root(self) -> Path:
        """Return the sole local processed repository root."""
        repos = self.sb.repo_manager.get_repos_by_kind("processed")
        if len(repos) != 1:
            raise RuntimeError(
                f"publish requires exactly one processed repository, found {len(repos)}"
            )
        root = repos[0].get_path()
        if root is None:
            raise RuntimeError("publish requires a local processed repository")
        return root

    @staticmethod
    def _images(directory: Path) -> list[Path]:
        """Select hero images, or all JPEGs when no heroes are present."""
        images = sorted(
            (
                path
                for path in directory.iterdir()
                if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg"}
            ),
            key=lambda path: path.name.lower(),
        )
        heroes = [path for path in images if path.name.lower().startswith("hero")]
        return heroes or images

    def _stage_declarations(self) -> dict[str, dict[str, Any]]:
        """Map stage name -> declared description/parameters from the recipe repos.

        Best effort: contexts without ``get_recipes`` (bare front ends, tests)
        get an empty map, and the report then simply omits recipe-declared
        defaults while still showing the target's recorded stages.
        """
        get_recipes = getattr(self.sb, "get_recipes", None)
        if not callable(get_recipes):
            return {}
        try:
            return stage_declarations(get_recipes())
        except Exception:  # noqa: BLE001 - a broken recipe repo must not kill the report
            warnings.warn(
                "Could not read recipe declarations; the report omits defaults", stacklevel=2
            )
            return {}

    def _targets(self, root: Path) -> list[tuple[Path, dict[str, Any], ProcessedTarget]]:
        targets: list[tuple[Path, dict[str, Any], ProcessedTarget]] = []
        for directory in sorted(
            (path for path in root.iterdir() if path.is_dir()),
            key=lambda path: path.name.lower(),
        ):
            metadata_dir = directory / ".starbash"
            main_config = metadata_dir / "main.toml"
            about_config = metadata_dir / "about.toml"
            if not main_config.exists() or not about_config.exists():
                warnings.warn(
                    f"Skipping incomplete processed target {directory}; "
                    "expected .starbash/main.toml and .starbash/about.toml",
                    stacklevel=2,
                )
                continue
            try:
                target = ProcessedTarget.open(directory)
                document: dict[str, Any] = {}
                document.update(plain(target.repo.config))
                document.update(plain(target.about))
                document.update(plain(target.sessions))
                document["_main_config"] = main_config
                targets.append((directory, document, target))
            except (OSError, ParseError) as exc:
                warnings.warn(f"Skipping malformed target {metadata_dir}: {exc}", stacklevel=2)
        return targets

    def publish(self) -> Path:
        """Regenerate the complete site and return its root directory."""
        root = self._processed_root()
        targets = self._targets(root)
        declarations = self._stage_declarations()

        # Wipe any previously generated site so stale files don't persist.
        if self.site_dir.exists():
            shutil.rmtree(self.site_dir)
        self.site_dir.mkdir(parents=True, exist_ok=True)

        posts = self.site_dir / "targets"
        assets_root = self.site_dir / "assets" / "targets"
        posts.mkdir(parents=True, exist_ok=True)
        assets_root.mkdir(parents=True, exist_ok=True)

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            TimeElapsedColumn(),
            console=console,
        ) as progress:
            task = progress.add_task("Generating site", total=2 + len(targets))

            config = resources.files("starbash.templates.report").joinpath("_config.yml")
            (self.site_dir / "_config.yml").write_text(
                config.read_text(encoding="utf-8"), encoding="utf-8"
            )
            gemfile = resources.files("starbash.templates.report").joinpath("Gemfile")
            (self.site_dir / "Gemfile").write_text(
                gemfile.read_text(encoding="utf-8"), encoding="utf-8"
            )
            layouts = self.site_dir / "_layouts"
            layouts.mkdir(exist_ok=True)
            default_layout = resources.files("starbash.templates.report").joinpath("default.html")
            (layouts / "default.html").write_text(
                default_layout.read_text(encoding="utf-8"), encoding="utf-8"
            )
            favicon = resources.files("starbash.assets").joinpath("favicon.ico")
            with (
                favicon.open("rb") as source,
                (self.site_dir / "favicon.ico").open("wb") as destination,
            ):
                shutil.copyfileobj(source, destination)
            progress.update(task, description="Copied static assets", advance=1)
            index_targets: list[dict[str, Any]] = []
            release_assets: list[dict[str, Any]] = []
            for directory, document, processed in targets:
                about = document.get("about", {})
                if not isinstance(about, dict):
                    about = {}
                target = document.get("target")
                if not isinstance(target, dict):
                    target = about.get("target", {})
                if not isinstance(target, dict):
                    target = {}
                summary = document.get("summary")
                if isinstance(summary, str):
                    about = {**about, "summary": summary}
                name = str(target.get("id") or directory.name)
                description = about.get("description")
                if not isinstance(description, str) or not description.strip():
                    description = about.get("summary")
                if not isinstance(description, str) or not description.strip():
                    description = f"Processed Starbash target: {name}."
                slug = slugify(name)
                asset_dir = assets_root / slug
                asset_dir.mkdir(parents=True, exist_ok=True)
                main_config = document.pop("_main_config")
                shutil.copy2(main_config, asset_dir / "main.toml")
                image_urls: list[str] = []
                for image in self._images(directory):
                    shutil.copy2(image, asset_dir / image.name)
                    image_urls.append(f"assets/targets/{slug}/{image.name}")
                sessions: list[dict[str, Any]] = []
                for number, session in enumerate(document.get("sessions", []), start=1):
                    frames = session.get("frames", [])
                    chart = pygal.Line(
                        title=f"Session {session.get('date', number)}",
                        height=300,
                        show_x_labels=False,
                    )
                    chart.add(
                        "Wind gust",
                        [frame.get("metadata", {}).get("WINDGUST", 0) for frame in frames],
                    )
                    fwhm_values = [frame.get("metadata", {}).get("FWHM") for frame in frames]
                    if any(value is not None for value in fwhm_values):
                        chart.add("FWHM", fwhm_values)
                    chart_name = f"session-{number}.svg"
                    chart.render_to_file(str(asset_dir / chart_name))
                    sessions.append(
                        {
                            **session,
                            "equipment_rows": equipment_rows(session.get("equipment", {})),
                            "chart": f"../../assets/targets/{slug}/{chart_name}",
                        }
                    )
                page_images = [f"../../{url}" for url in image_urls]
                seo_image = f"/{image_urls[0]}" if image_urls else None
                stage_tree = stage_tree_html(processed.stage_options(declarations))
                file_tree = file_tree_html(directory)

                # Export zip (always includes .starbash/*.toml; stacked*.fits when fat = true)
                export_cfg = document.get("export", {})
                is_fat_export = (
                    bool(export_cfg.get("fat", False)) if isinstance(export_cfg, dict) else False
                )
                export_zip_path = posts / slug / "export.zip"
                _write_export_zip(directory, export_zip_path, fat=is_fat_export)

                export_url = "export.zip"
                if is_fat_export and self.github_username:
                    asset_name = f"{slug}-export.zip"
                    download_url = release_asset_download_url(self.github_username, asset_name)
                    zip_sha256 = _sha256_file(export_zip_path)
                    zip_size = export_zip_path.stat().st_size
                    (posts / slug / "export.json").write_text(
                        json.dumps(
                            {
                                "url": download_url,
                                "sha256": zip_sha256,
                                "size": zip_size,
                            },
                            indent=2,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    release_assets.append(
                        {
                            "name": asset_name,
                            "site_path": f"targets/{slug}/export.zip",
                            "sha256": zip_sha256,
                            "size": zip_size,
                        }
                    )
                    export_url = download_url

                # Attribution metadata (from about.toml / sessions.toml, falling back to user prefs)
                processing_block = document.get("processing", {})
                raw_proc_cit = (
                    processing_block.get("citation") if isinstance(processing_block, dict) else None
                )
                if not isinstance(raw_proc_cit, dict) or not raw_proc_cit:
                    user_repo = getattr(self.sb, "user_repo", None)
                    if user_repo is not None:
                        raw_proc_cit = build_user_citation(
                            user_repo,
                            target_name=name,
                            title=name,
                            github_username=self.github_username,
                        )
                processing_citation = _citation_view(raw_proc_cit)

                session_citations: list[dict[str, Any]] = []
                seen_citations: set[str] = set()
                for sess in document.get("sessions", []):
                    cit_view = _citation_view(
                        sess.get("citation") if isinstance(sess, dict) else None
                    )
                    if cit_view is None:
                        continue
                    dedupe_key = repr(sorted(cit_view.items()))
                    if dedupe_key not in seen_citations:
                        seen_citations.add(dedupe_key)
                        session_citations.append(cit_view)

                target_page_url = default_github_target_url(
                    name, github_username=self.github_username
                )
                reprocess_url = target_page_url or (
                    f"https://{self.github_username}.github.io/starbash-public/targets/{slug}/"
                    if self.github_username
                    else None
                )

                page_name = f"{slug}.md"
                post = self.environment.get_template("target.md.jinja").render(
                    target={**target, "name": name},
                    about=about,
                    description=description,
                    github_username=self.github_username,
                    images=page_images,
                    image=seo_image,
                    sessions=sessions,
                    stage_tree=stage_tree,
                    file_tree=file_tree,
                    workflow_url=f"../../assets/targets/{slug}/main.toml",
                    export_url=export_url,
                    is_fat_export=is_fat_export,
                    reprocess_url=reprocess_url,
                    processing_citation=processing_citation,
                    session_citations=session_citations,
                )
                (posts / page_name).write_text(post, encoding="utf-8")
                index_targets.append(
                    {
                        "name": name,
                        "url": f"targets/{slug}",
                        "image": image_urls[0] if image_urls else None,
                    }
                )
                progress.update(task, description=f"Generated {name}", advance=1)

            index = self.environment.get_template("index.md.jinja").render(targets=index_targets)
            (self.site_dir / "index.md").write_text(index, encoding="utf-8")
            if release_assets:
                (self.site_dir / RELEASE_ASSETS_MANIFEST).write_text(
                    json.dumps({"assets": release_assets}, indent=2) + "\n",
                    encoding="utf-8",
                )
            progress.update(task, description="Wrote index", advance=1)

        return self.site_dir
