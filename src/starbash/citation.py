"""Citation File Format (CFF 1.2.0) attribution helpers and FITS/JPEG metadata stamping."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from astropy.io import fits
from PIL import ExifTags, Image

__all__ = [
    "ATTRPROC_KEY",
    "ATTRSESS_KEY",
    "CFF_VERSION",
    "build_citation",
    "build_user_citation",
    "citation_from_fits_header",
    "default_github_target_url",
    "pack_citation",
    "read_fits_citation",
    "read_jpeg_user_comment",
    "slugify_target",
    "write_fits_attribution",
    "write_jpeg_user_comment",
]

CFF_VERSION = "1.2.0"
ATTRSESS_KEY = "ATTRSESS"
ATTRPROC_KEY = "ATTRPROC"

_EXIF_ASCII_PREFIX = b"ASCII\x00\x00\x00"
_EXIF_UNICODE_PREFIX = b"UNICODE\x00"


def _starbash_version() -> str:
    """Return the installed Starbash version string."""
    try:
        return version("starbash")
    except PackageNotFoundError:
        return "0.0.0"


def slugify_target(value: str) -> str:
    """Return a URL-safe target slug matching :func:`starbash.publish.github.slugify`."""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "target"


def default_github_target_url(
    target_name: str, *, github_username: str | None = None
) -> str | None:
    """Build the default GitHub Pages URL for ``target_name`` when a login is known."""
    login = (github_username or "").strip()
    if not login:
        try:
            from starbash.publish.credentials import GitHubCredentialStore

            credential = GitHubCredentialStore().load()
            login = (credential.login if credential is not None else "").strip()
        except Exception:  # noqa: BLE001 - credential store errors must not block citation
            login = ""
    if not login:
        return None
    from starbash.publish.github_publish import pages_url_for

    base = pages_url_for(login).rstrip("/")
    return f"{base}/targets/{slugify_target(target_name)}/"


def _author_from_name(name: str) -> dict[str, str]:
    """Convert a display name into a CFF 1.2.0 author entry."""
    cleaned = " ".join(name.split())
    parts = cleaned.split(" ")
    if len(parts) == 2:
        return {"family-names": parts[1], "given-names": parts[0]}
    if len(parts) > 2:
        return {"family-names": parts[-1], "given-names": " ".join(parts[:-1])}
    return {"name": cleaned}


def build_citation(
    *,
    name: str | None = None,
    email: str | None = None,
    website: str | None = None,
    license_name: str | None = None,
    title: str | None = None,
    message: str | None = None,
    app_version: str | None = None,
    date_released: str | None = None,
) -> dict[str, Any]:
    """Build a CFF 1.2.0-compatible citation dictionary, omitting unset fields.

    Returns ``{}`` when none of ``name``, ``email``, ``website``, or ``license_name``
    is provided so empty citations are not written out as boilerplate.
    """
    clean_name = (name or "").strip()
    clean_email = (email or "").strip()
    clean_website = (website or "").strip()
    clean_license = (license_name or "").strip()
    if not any((clean_name, clean_email, clean_website, clean_license)):
        return {}

    citation: dict[str, Any] = {
        "cff-version": CFF_VERSION,
        "message": message or "If you use this image, please cite it using these metadata.",
    }
    if title and title.strip():
        citation["title"] = title.strip()
    if app_version and app_version.strip():
        citation["version"] = app_version.strip()
    citation["date-released"] = date_released or datetime.now(UTC).date().isoformat()
    if clean_website:
        citation["url"] = clean_website
    if clean_license:
        citation["license"] = clean_license
    if clean_email:
        citation["contact"] = {"email": clean_email}
    if clean_name:
        citation["authors"] = [_author_from_name(clean_name)]
    return citation


def build_user_citation(
    user_repo: Any,
    *,
    target_name: str | None = None,
    title: str | None = None,
    message: str | None = None,
    github_username: str | None = None,
    include_version: bool = True,
) -> dict[str, Any]:
    """Build a CFF 1.2.0 citation dictionary from ``user.*`` preferences.

    When ``user.website`` is unset and ``target_name`` is provided, falls back to
    the configured GitHub Pages target URL (if a GitHub login is stored).
    """
    name = str(user_repo.get("user.name", "") or "").strip()
    email = str(user_repo.get("user.email", "") or "").strip()
    website = str(user_repo.get("user.website", "") or "").strip()
    license_name = str(user_repo.get("user.license", "") or "").strip()
    if not website and target_name:
        website = default_github_target_url(target_name, github_username=github_username) or ""

    return build_citation(
        name=name,
        email=email,
        website=website,
        license_name=license_name,
        title=title or target_name,
        message=message,
        app_version=_starbash_version() if include_version else None,
    )


def pack_citation(citation: dict[str, Any]) -> str:
    """Serialize a citation mapping as compact ASCII-safe JSON."""
    return json.dumps(citation, separators=(",", ":"), ensure_ascii=True, sort_keys=False)


def _unpack_json_dict(raw: Any) -> dict[str, Any]:
    """Parse a JSON string into a dict, returning ``{}`` if invalid."""
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return {str(k): v for k, v in parsed.items()} if isinstance(parsed, dict) else {}


def citation_from_fits_header(
    header: dict[str, Any], *, target_name: str | None = None
) -> dict[str, Any]:
    """Extract dataset citation metadata from a FITS header dict.

    Checks ``ATTRSESS`` (packed JSON CFF) first, then falls back to standard
    FITS ``OBSERVER`` / ``AUTHOR`` cards. Returns ``{}`` when nothing is found.
    """
    attrsess = _unpack_json_dict(header.get(ATTRSESS_KEY))
    if attrsess:
        return attrsess

    author = str(header.get("OBSERVER") or header.get("AUTHOR") or "").strip()
    if not author:
        return {}
    return build_citation(
        name=author,
        title=target_name or str(header.get("OBJECT") or "").strip() or None,
        message="If you use this dataset, please cite it using these metadata.",
    )


def read_fits_citation(file_path: str | Path, key: str) -> dict[str, Any]:
    """Read and parse ``ATTRSESS`` or ``ATTRPROC`` from a FITS primary header."""
    with fits.open(str(file_path), memmap=False) as hdul:
        header: Any = hdul[0].header  # type: ignore[union-attr]
        return _unpack_json_dict(header.get(key))


def write_fits_attribution(
    file_path: str | Path,
    *,
    attrsess: dict[str, Any] | None = None,
    attrproc: dict[str, Any] | None = None,
) -> None:
    """Write ``ATTRSESS`` and/or ``ATTRPROC`` packed JSON cards into a FITS file."""
    if not attrsess and not attrproc:
        return
    with fits.open(str(file_path), mode="update", memmap=False) as hdul:
        header: Any = hdul[0].header  # type: ignore[union-attr]
        if attrsess:
            header[ATTRSESS_KEY] = pack_citation(attrsess)
        if attrproc:
            header[ATTRPROC_KEY] = pack_citation(attrproc)
        hdul.flush()


def write_jpeg_user_comment(
    file_path: str | Path,
    *,
    attrsess: dict[str, Any] | None = None,
    attrproc: dict[str, Any] | None = None,
    app_version: str | None = None,
) -> None:
    """Write Starbash version + attribution JSON into a JPEG's EXIF ``UserComment``."""
    path = Path(file_path)
    attribution: dict[str, Any] = {}
    if attrsess:
        attribution["session"] = attrsess
    if attrproc:
        attribution["processing"] = attrproc
    payload = {
        "starbash": {"version": app_version or _starbash_version()},
        "attribution": attribution,
    }
    encoded_json = pack_citation(payload)
    try:
        raw_comment = _EXIF_ASCII_PREFIX + encoded_json.encode("ascii")
    except UnicodeEncodeError:
        raw_comment = _EXIF_UNICODE_PREFIX + json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-16-be")

    tmp_path = path.with_suffix(".attr.tmp.jpg")
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            exif_ifd[ExifTags.Base.UserComment] = raw_comment
            save_kwargs: dict[str, Any] = {"format": "JPEG", "exif": exif.tobytes()}
            try:
                img.save(tmp_path, quality="keep", **save_kwargs)
            except ValueError:
                img.save(tmp_path, quality=95, **save_kwargs)
        tmp_path.replace(path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def read_jpeg_user_comment(file_path: str | Path) -> dict[str, Any]:
    """Read and parse the JSON payload stored in a JPEG's EXIF ``UserComment``."""
    with Image.open(Path(file_path)) as img:
        exif = img.getexif()
        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
        raw = exif_ifd.get(ExifTags.Base.UserComment)
    if not raw:
        return {}
    if isinstance(raw, bytes):
        if raw.startswith(_EXIF_ASCII_PREFIX):
            text = raw[len(_EXIF_ASCII_PREFIX) :].decode("ascii", errors="replace")
        elif raw.startswith(_EXIF_UNICODE_PREFIX):
            text = raw[len(_EXIF_UNICODE_PREFIX) :].decode("utf-16-be", errors="replace")
        else:
            text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    return _unpack_json_dict(text.rstrip("\x00"))
