"""Front-end-agnostic GitHub Pages publication.

Generating the site itself already lives in :mod:`starbash.publish.github`, but the
*sequence* that pushes it to GitHub - sign in, check the App installation, create the
``starbash-public`` repository, upload blobs, commit, publish - used to live inside the
``sb publish github`` command.  The desktop GUI needs exactly the same sequence, so it
lives here instead: this module imports no terminal, Rich or Qt code.  Callers pass a
small ``on_step`` callback for progress and decide for themselves how to talk to the
user (Rich panels + prompts in the CLI, a dialog in the GUI).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from starbash.publish.credentials import GitHubCredential, GitHubCredentialStore
from starbash.publish.github_service import DeviceCode, GitHubError, GitHubService

logger = logging.getLogger(__name__)

#: Tag name of the rolling GitHub Release holding large ``fat = true`` export zips.
EXPORTS_RELEASE_TAG = "exports"
#: Sidecar manifest written into the local site dir listing Release-hosted assets.
RELEASE_ASSETS_MANIFEST = ".starbash-release-assets.json"

__all__ = [
    "APP_INSTALLATION_URL",
    "APP_SLUG",
    "CLIENT_ID",
    "MAX_BLOB_UPLOADS",
    "PUBLISH_REPOSITORY",
    "UPLOAD_PATH_BLACKLIST",
    "GitHubAppNotInstalledError",
    "PublishResult",
    "ReleaseAssetSpec",
    "StepReporter",
    "collect_release_assets",
    "collect_site_files",
    "credential_service",
    "finish_device_login",
    "git_blob_sha1",
    "pages_url_for",
    "publish_site",
    "refresh_if_needed",
    "save_credential",
    "upload_blobs",
    "upload_release_assets",
]

#: Public OAuth client id of the Starbash GitHub App.
CLIENT_ID = "Iv23liewanBO4WT8No6v"
#: Slug of the Starbash GitHub App (used for installation checks and its install page).
APP_SLUG = "geeksville-starbash"
#: Where a user grants the App access to their repositories.
APP_INSTALLATION_URL = f"https://github.com/apps/{APP_SLUG}/installations/new"
#: The single repository Starbash publishes into.  It is always public because
#: GitHub Pages needs a public repository (or a paid plan) to serve a site.
PUBLISH_REPOSITORY = "starbash-public"
#: Path prefixes (relative to the site root) that must never be uploaded: the
#: ``Gemfile`` bundle serves Jekyll locally, a stray credential file is secret,
#: and the local release-assets manifest drives Release uploads.
UPLOAD_PATH_BLACKLIST = ("Gemfile", "github-auth.toml", RELEASE_ASSETS_MANIFEST)
#: How many blob uploads run at once (GitHub is happy with a handful, not hundreds).
MAX_BLOB_UPLOADS = 4
#: How many ``on_step`` calls :func:`publish_site` makes, excluding one per file.
_FIXED_STEPS = 10


@dataclass(frozen=True)
class ReleaseAssetSpec:
    """One export archive scheduled for upload to the rolling GitHub Release."""

    name: str
    site_path: str
    local_path: Path
    sha256: str
    size: int


class GitHubAppNotInstalledError(GitHubError):
    """The Starbash GitHub App is not installed for the signed-in account."""


@dataclass(frozen=True)
class PublishResult:
    """What a completed publication produced."""

    #: The account the site was published to.
    owner: str
    #: The public URL GitHub Pages will serve the site from.
    pages_url: str
    #: How many files were uploaded.
    file_count: int


#: Reports one completed publication step: ``(description, completed, total)``.
StepReporter = Callable[[str, int, int], None]


def pages_url_for(owner: str, repository: str = PUBLISH_REPOSITORY) -> str:
    """Return the GitHub Pages URL a repository is served from."""
    return f"https://{owner}.github.io/{repository}/"


def credential_service(
    credential: GitHubCredential,
    *,
    client_id: str = CLIENT_ID,
    store: GitHubCredentialStore | None = None,
) -> GitHubService:
    """Create an authenticated service that persists any rotated token."""

    def persist_rotated(value: dict[str, Any]) -> None:
        """Save a rotated token, keeping the account name it belongs to."""
        rotated = GitHubCredential.from_token_response(value)
        credential_store.save(replace(rotated, login=credential.login))

    credential_store = store or GitHubCredentialStore()
    return GitHubService(
        credential.access_token,
        refresh_token=credential.refresh_token,
        client_id=client_id,
        on_token_refresh=persist_rotated,
    )


def refresh_if_needed(
    service: GitHubService,
    credential: GitHubCredential,
    *,
    client_id: str = CLIENT_ID,
) -> GitHubCredential:
    """Rotate an expired access token in place, when a refresh token allows it.

    Returns the credential that is now in effect: the rotated one when a refresh
    happened (already persisted by the service's ``on_token_refresh``), otherwise
    ``credential`` unchanged.  Callers that want to store anything beside the token
    (the account name, say) must save what they get back, not the stale argument.

    A request made before this call may already have rotated the credential: the
    service auto-refreshes on a 401 and *consumes* the stored refresh token while
    doing so.  Reusing ``credential.refresh_token`` then would make GitHub reject
    the already-used token (``incorrect_client_credentials``), so when the service
    already holds a newer token this function returns the credential from that
    earlier rotation instead of refreshing again.
    """
    if credential.needs_refresh() and credential.refresh_token:
        if service.token == credential.access_token:
            value = service.refresh_access_token(client_id, credential.refresh_token)
            service.apply_token_response(value)
        else:
            value = service.last_token_response
            if value is None:
                return credential
        return replace(GitHubCredential.from_token_response(value), login=credential.login)
    return credential


def save_credential(
    credential: GitHubCredential, *, store: GitHubCredentialStore | None = None
) -> None:
    """Store the credential so later runs do not have to sign in again."""
    (store or GitHubCredentialStore()).save(credential)


def finish_device_login(
    service: GitHubService,
    device: DeviceCode,
    client_id: str = CLIENT_ID,
    *,
    sleeper: Callable[[float], None] = time.sleep,
) -> GitHubCredential:
    """Wait for the user to authorize the device code and return the credential.

    The credential is deliberately *not* stored here: a caller may want to check the
    App installation (or confirm something with the user) before committing it.
    ``sleeper`` is injectable so the GUI can poll in small slices and abort promptly
    when its dialog is closed.

    Raises:
        GitHubError: GitHub refused, the code expired, or the user denied access.
    """
    token = service.poll_device_token(device, client_id, sleeper)
    return GitHubCredential.from_token_response(token)


def git_blob_sha1(content: bytes) -> str:
    """Return the Git blob SHA-1 digest for ``content`` (``sha1(b"blob <len>\\0" + data)``)."""
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def collect_release_assets(site: Path) -> list[ReleaseAssetSpec]:
    """Read ``site/.starbash-release-assets.json`` and return the Release assets to publish."""
    manifest_path = site / RELEASE_ASSETS_MANIFEST
    if not manifest_path.is_file():
        return []
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring malformed release assets manifest %s: %s", manifest_path, exc)
        return []
    raw_assets = payload.get("assets") if isinstance(payload, dict) else None
    if not isinstance(raw_assets, list):
        return []

    specs: list[ReleaseAssetSpec] = []
    for item in raw_assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        site_path = str(item.get("site_path") or "").strip()
        sha256 = str(item.get("sha256") or "").strip().lower()
        size = int(item.get("size") or 0)
        if not name or not site_path:
            continue
        local_path = site / site_path
        if not local_path.is_file():
            continue
        specs.append(
            ReleaseAssetSpec(
                name=name,
                site_path=site_path,
                local_path=local_path,
                sha256=sha256,
                size=size or local_path.stat().st_size,
            )
        )
    return sorted(specs, key=lambda spec: spec.name)


def collect_site_files(
    site: Path, *, blacklist: tuple[str, ...] = UPLOAD_PATH_BLACKLIST
) -> list[Path]:
    """Return the uploadable Git-blob files of a generated site, in a stable order.

    Git metadata, the Jekyll cache, any intermediate ``_site`` tree, and any
    ``export.zip`` scheduled for GitHub Releases stay out of the Git tree;
    ``blacklist`` holds path prefixes (relative to ``site``) that must not be uploaded.
    """
    release_paths = {spec.site_path for spec in collect_release_assets(site)}
    files: list[Path] = []
    for path in site.rglob("*"):
        if not path.is_file():
            continue
        if ".git" in path.parts or ".jekyll-cache" in path.parts or "_site" in path.parts:
            continue
        rel = path.relative_to(site).as_posix()
        if rel.startswith(blacklist) or rel in release_paths:
            continue
        files.append(path)
    # Sort by the site-relative posix path, not by the Path objects themselves:
    # Path comparison is case-insensitive on Windows, so sorting the paths gave a
    # different order there ("images/m31.jpg" before "README.md").
    return sorted(files, key=lambda path: path.relative_to(site).as_posix())


def _remote_tree_blobs(
    service: GitHubService, owner: str, repository: str, branch: str = "gh-pages"
) -> dict[str, str]:
    """Return ``{site_relative_path: git_blob_sha1}`` on ``branch``, or ``{}`` if unavailable."""
    get_tree = getattr(service, "get_tree", None)
    if not callable(get_tree):
        return {}
    try:
        tree_doc = get_tree(owner, repository, branch, recursive=True)
    except GitHubError as exc:
        logger.debug("Could not fetch remote %s tree for blob diffing: %s", branch, exc)
        return {}
    if not isinstance(tree_doc, dict) or tree_doc.get("truncated"):
        return {}
    entries = tree_doc.get("tree")
    if not isinstance(entries, list):
        return {}
    remote: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "blob" and entry.get("path") and entry.get("sha"):
            remote[str(entry["path"])] = str(entry["sha"])
    return remote


def upload_blobs(
    service: GitHubService,
    owner: str,
    site: Path,
    files: list[Path],
    *,
    repository: str = PUBLISH_REPOSITORY,
    max_workers: int = MAX_BLOB_UPLOADS,
    remote_blobs: dict[str, str] | None = None,
    on_blob: Callable[[str], None] | None = None,
) -> list[dict[str, str]]:
    """Upload ``files`` as independent Git blobs, skipping any unchanged on remote.

    Blob uploads are independent HTTP calls, so they run concurrently; each entry is
    appended as its upload finishes (tree entries are order-insensitive).  When
    ``remote_blobs`` maps a file's site-relative path to the same Git blob SHA-1,
    the upload is skipped and the existing SHA is reused.  When ``on_blob`` is given
    it receives the site-relative path of each completed (uploaded or skipped) file.
    """
    existing = remote_blobs or {}

    def upload(path: Path) -> tuple[str, str]:
        relative_path = path.relative_to(site).as_posix()
        content = path.read_bytes()
        local_sha = git_blob_sha1(content)
        if existing.get(relative_path) == local_sha:
            return relative_path, local_sha
        blob = service.create_blob(owner, repository, content)
        return relative_path, blob

    entries: list[dict[str, str]] = []
    worker_count = min(max_workers, len(files)) or 1
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="github-blob") as executor:
        futures = {executor.submit(upload, path): path for path in files}
        for future in as_completed(futures):
            relative_path, blob = future.result()
            entries.append(
                {
                    "path": relative_path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob,
                }
            )
            if on_blob is not None:
                on_blob(relative_path)

    return entries


def _asset_matches_sha256(asset: dict[str, Any], expected_sha256: str) -> bool:
    """Return True when a GitHub Release asset is uploaded and matches ``expected_sha256``."""
    if asset.get("state") != "uploaded" or not expected_sha256:
        return False
    digest = str(asset.get("digest") or "").strip().lower()
    return digest == f"sha256:{expected_sha256.lower()}"


def upload_release_assets(
    service: GitHubService,
    owner: str,
    assets: list[ReleaseAssetSpec],
    *,
    repository: str = PUBLISH_REPOSITORY,
    tag: str = EXPORTS_RELEASE_TAG,
    on_asset: Callable[[str], None] | None = None,
) -> int:
    """Upload ``assets`` to the rolling GitHub Release, skipping unchanged archives.

    Existing assets for other targets on the release are preserved untouched.
    Same-name assets with a mismatched SHA-256 or broken ``starter`` state are
    deleted before re-uploading. Returns the number of assets actually uploaded.
    """
    if not assets:
        return 0
    release = service.ensure_release(
        owner,
        repository,
        tag,
        target_commitish="main",
        release_name="Target Export Archives",
        body="Large Starbash target export archives for reprocessing with 'sb import --url'.",
    )
    release_id = int(release["id"])
    raw_existing = release.get("assets")
    existing_by_name: dict[str, dict[str, Any]] = {}
    if isinstance(raw_existing, list):
        for item in raw_existing:
            if isinstance(item, dict) and item.get("name"):
                existing_by_name[str(item["name"])] = item

    uploaded_count = 0
    for spec in assets:
        prior = existing_by_name.get(spec.name)
        if prior is not None and _asset_matches_sha256(prior, spec.sha256):
            logger.info("Skipping unchanged release asset %s", spec.name)
            if on_asset is not None:
                on_asset(f"Skipped unchanged release asset {spec.name}")
            continue
        if prior is not None:
            prior_id = prior.get("id")
            if isinstance(prior_id, int):
                service.delete_release_asset(owner, repository, prior_id)
        service.upload_release_asset(owner, repository, release_id, spec.name, spec.local_path)
        uploaded_count += 1
        if on_asset is not None:
            on_asset(f"Uploaded release asset {spec.name}")

    return uploaded_count


def publish_site(
    service: GitHubService,
    owner: str,
    site: Path,
    files: list[Path],
    *,
    message: str,
    repository: str = PUBLISH_REPOSITORY,
    require_app: bool = True,
    on_step: StepReporter | None = None,
    release_assets: list[ReleaseAssetSpec] | None = None,
) -> PublishResult:
    """Upload a generated site and (re)configure GitHub Pages for it.

    Args:
        service: an authenticated service for ``owner``.
        owner: the account whose ``repository`` receives the site.
        site: the generated site's root directory (blob paths are relative to it).
        files: the files to upload, normally from :func:`collect_site_files`.
        message: the commit message.
        repository: the repository to publish into.
        require_app: check the App installation first.  A front end that has already
            guided the user through installation (the CLI does) passes ``False``.
        on_step: called after each step with ``(description, completed, total)``.
        release_assets: optional Release-hosted archives; defaults to reading
            ``site/.starbash-release-assets.json``.

    Raises:
        GitHubAppNotInstalledError: when ``require_app`` is set and the App is missing.
        GitHubError: when GitHub rejects any part of the publication.
    """
    assets = list(release_assets) if release_assets is not None else collect_release_assets(site)
    total = _FIXED_STEPS + len(files) + len(assets)
    completed = 0
    pages_url = pages_url_for(owner, repository)

    def step(description: str) -> None:
        nonlocal completed
        completed += 1
        if on_step is not None:
            on_step(description, completed, total)

    step(f"Authenticated as {owner}")
    if require_app and not service.app_is_installed(APP_SLUG):
        raise GitHubAppNotInstalledError(
            "The Starbash GitHub App is not installed for this account yet."
        )
    step("Checked the Starbash GitHub App")

    repository_info = service.repository(owner, repository)
    step(f"Checked the {repository} repository")
    if repository_info is None:
        service.create_repository(repository)
        step(f"Created the {repository} repository")
    else:
        step(f"Found the existing {repository} repository")

    if not service.branch_exists(owner, repository, "main"):
        service.bootstrap_repository(owner, repository, pages_url, owner)
        step("Initialized the repository")
    else:
        step("Repository is ready")

    if assets:
        upload_release_assets(
            service,
            owner,
            assets,
            repository=repository,
            on_asset=step,
        )

    remote_blobs = _remote_tree_blobs(service, owner, repository, "gh-pages")
    entries = upload_blobs(
        service,
        owner,
        site,
        files,
        repository=repository,
        remote_blobs=remote_blobs,
        on_blob=lambda relative_path: step(f"Uploaded {relative_path}"),
    )
    local_tree_map = {entry["path"]: entry["sha"] for entry in entries}
    if remote_blobs and local_tree_map == remote_blobs:
        step("Git tree unchanged")
        step("No new commit needed")
        step("gh-pages branch up to date")
    else:
        tree = service.create_tree(owner, repository, entries)
        step("Created the Git tree")
        commit = service.create_commit(owner, repository, message, tree)
        step("Created the publication commit")
        service.update_branch(owner, repository, commit)
        step("Updated the gh-pages branch")

    service.configure_pages(owner, repository)
    step("Configured GitHub Pages")
    step("GitHub Pages deployment complete")

    return PublishResult(owner=owner, pages_url=pages_url, file_count=len(files) + len(assets))
