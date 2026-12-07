# Plan: Large `export.zip` uploads via GitHub Releases & hash-based upload skipping

**Status:** Approved / finalized 2026-12-07 (ready for implementation).
**Related:** `doc/plans/import.md` (I2 `export.zip` & `sb import --url`), `doc/publish/github.md`.

---

## 1. Problem

Publishing a fat target (`[export].fat = true`) bundles the target's `stacked*.fits`
files into `targets/<slug>/export.zip`, which is commonly **100–200 MB** (e.g. a
three-channel Ha/OIII/Sii duo stack is ~93 MB raw / ~70–150 MB zipped, and
larger cameras easily reach 200+ MB).

`sb publish github` currently uploads every file in the generated site via
`POST /repos/{owner}/{repo}/git/blobs` (`GitHubService.create_blob()`). When a
file approaches or exceeds GitHub's Git database limits, GitHub rejects it with:

```text
POST https://api.github.com/repos/<owner>/starbash-public/git/blobs status=422
body="{'message': 'Sorry, your input was too large to process. Consider creating
the blob in a local clone of the repository and then pushing it to GitHub.',
'documentation_url': 'https://docs.github.com/rest/git/blobs#create-a-blob',
'status': '422'}"
```

Specifically, three independent GitHub platform constraints collide here:

1. **Git Blobs REST API cap:** `POST /git/blobs` base64-encodes the entire file
   in JSON (4/3x inflation + JSON overhead) and caps around **100 MB** (and
   already warns/fails well before 200 MB).
2. **Git Repository hard file limit:** GitHub blocks *any* regular Git file over
   **100 MiB** even via `git push` (and warns at 50 MiB).
3. **GitHub Pages limits:** Published GitHub Pages sites have a **1 GB** total
   site limit and a **100 GB/month** soft bandwidth limit (`github-pages-limits`).
   A few 150 MB fat `export.zip` files committed to `gh-pages` would exceed the
   1 GB Pages limit after only ~5–6 targets.

---

## 2. Why **not** Git LFS? (and why **GitHub Releases** instead)

The user asked: *"should we use the git lfs api? in which case you'd need to turn
it on via the github api."*

After checking GitHub's official documentation, **Git LFS is the wrong fit for
two hard technical reasons**, whereas **GitHub Releases** solves every problem
natively with zero new permissions or client dependencies:

| Criterion | Git LFS (`git-lfs` Batch API) | GitHub Releases (`releases` + `uploads.github.com`) |
|---|---|---|
| **Does GitHub Pages serve the file?** | **No.** GitHub explicitly documents: *"Git LFS cannot be used with GitHub Pages sites."* Pages serves the ~130-byte LFS **pointer text** (`version https://git-lfs.github.com/spec/v1 ...`) at `/targets/<slug>/export.zip`, breaking browser downloads and `sb import --url`. | **Yes.** `browser_download_url` (`https://github.com/<owner>/starbash-public/releases/download/exports/<slug>-export.zip`) serves the real zip directly over GitHub's CDN with unauthenticated HTTP `GET` (redirects handled automatically). |
| **Free quota & billing risk** | **10 GiB storage + 10 GiB/month bandwidth** total on GitHub Free/Pro. A single popular 200 MB target downloaded 50 times exhausts the entire account's monthly LFS quota, after which Git LFS is **disabled for the rest of the month** (or billed). | **Unlimited total release storage and unlimited download bandwidth** on public repos (`about-large-files-on-github`: *"We don't limit the total size of the binary files in the release or the bandwidth used to deliver them."*). Per-asset limit is **2 GiB** on GitHub Free/Pro. |
| **Can it be turned on via REST API?** | No single "enable LFS" repo toggle exists; LFS requires pushing `.gitattributes` + `oid`/`size` pointer blobs into Git *and* authenticating against the LFS Batch API (`info/lfs/objects/batch`) + direct object PUTs. | **Yes, 100% REST API.** Creating/updating a Release and uploading assets uses the exact same GitHub App `Contents: write` permission `starbash-public` **already has**! No GitHub App permission upgrade or user re-install needed. |
| **Repo & GitHub Pages bloat** | Pointer files are tiny, *but* old LFS versions still count toward the 10 GiB storage quota until pruned. | Assets live outside the `gh-pages` Git tree completely, keeping `starbash-public` and GitHub Pages tiny (< a few MB for HTML/charts/JPEGs) and well under the 1 GB Pages cap. |

**Recommendation:** Use **GitHub Releases** (via `POST /repos/{owner}/{repo}/releases`
and `POST https://uploads.github.com/repos/{owner}/{repo}/releases/{release_id}/assets?name=...`)
for large/fat `export.zip` archives.

---

## 3. Architecture & Design

### 3.1 Where `export.zip` lives: Releases vs Pages (Decided: Option B)

- **All `fat = true` exports go to GitHub Releases** (`<slug>-export.zip` on the
  rolling `exports` release).
- **All `fat = false` exports stay inline in GitHub Pages** (`targets/<slug>/export.zip`,
  typically ~5–50 KB of `.starbash/*.toml`).

Rationale:
- Clean, predictable rule with zero threshold edge cases (a target never flips
  between Pages and Releases if its zip size fluctuates around a threshold).
- Guarantees no FITS archive ever enters `gh-pages` Git history or counts against
  the 1 GB GitHub Pages limit.
- `GitHubPublisher.publish()` knows `is_fat_export` from `about.toml` at render
  time and sets `export_url` in `target.md.jinja` accordingly:
  - `fat = false` (or offline `rewrite` without `github_username`):
    `export_url = "export.zip"` (relative link).
  - `fat = true` (with `github_username`):
    `export_url = "https://github.com/<owner>/starbash-public/releases/download/exports/<slug>-export.zip"`.

### 3.2 Release & Asset Naming Strategy

Use **one rolling release** in `starbash-public`, tag `exports` (name
`"Target Export Archives"`), created against `target_commitish = "main"` (which
`publish_site()` already ensures exists via `bootstrap_repository()`).

- Avoids cluttering the repo with N releases/tags.
- Deterministic download URL per target:
  ```text
  https://github.com/<owner>/starbash-public/releases/download/exports/<slug>-export.zip
  ```
- GitHub renames asset filenames containing special/non-alphanumeric characters
  or leading/trailing periods. Because `slug` is strictly `[a-z0-9-]+`,
  `<slug>-export.zip` only uses `[a-z0-9-.]` and is never renamed by GitHub.
- Uploading an asset whose `name` already exists on the release returns `422`,
  so existing assets with the same name must be skipped (if unchanged) or deleted
  before re-uploading.

### 3.3 Skipping unchanged uploads everywhere (Release assets *and* Git blobs)

We apply content-hash deduplication to **both** upload paths so re-publishing
after adding or editing one target avoids re-uploading unchanged JPEGs, Markdown
pages, SVGs, TOMLs, and 100–200 MB export zips (which also dramatically reduces
`POST /git/blobs` rate-limit pressure):

1. **Release assets (`sha256` digest check):**
   - GitHub's Release Asset API (`GET /repos/{owner}/{repo}/releases/tags/exports`
     and asset upload responses) returns `"digest": "sha256:<hex>"` and `"size"`.
   - Compute local SHA-256 while streaming/hashing `export.zip`.
   - If the `exports` release already holds an asset named `<slug>-export.zip` with
     `state == "uploaded"` and `digest == f"sha256:{local_sha256}"`, **skip the
     upload** and report `Skipped unchanged release asset <slug>-export.zip`.
   - If an older `<slug>-export.zip` exists with a different digest — or a broken
     `"state": "starter"` asset left by an aborted 502 upload — `DELETE` that asset
     first, then upload the new file.
   - **No pruning of old release assets:** Existing assets on the `exports`
     release for targets not in the current publish are left untouched (preserving
     previously shared export URLs).

2. **GitHub Pages files (`git` blob `sha1` tree diff):**
   - Git computes every blob's SHA-1 deterministically as:
     ```python
     hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()
     ```
   - Before calling `upload_blobs()`, `publish_site()` makes one read-only call:
     `GET /repos/{owner}/{repo}/git/trees/gh-pages?recursive=1`
     (via `GitHubService.get_tree(owner, repo, "gh-pages", recursive=True)`).
     - Uses `"Contents: read"` (already granted by the App).
     - Returns `{path: sha}` for every existing `"blob"` entry on `gh-pages`
       (if `gh-pages` does not exist yet → `404` → empty `{}`; if `truncated`
       is `true` → fall back to empty `{}` for safety).
   - In `upload_blobs()`, for each site file:
     - Compute `local_sha = git_blob_sha1(content)`.
     - If `remote_blobs.get(relative_path) == local_sha`: **skip `POST /git/blobs`**
       and reuse `{"path": relative_path, "mode": "100644", "type": "blob", "sha": local_sha}`
       directly in the new tree!
     - Only new or modified files hit `POST /git/blobs`.
   - Furthermore, if the resulting `{path: sha}` map is **identical** to
     `remote_blobs` (exact same set of files and hashes — nothing added, modified,
     or deleted), `publish_site()` can skip `create_tree` / `create_commit` /
     `update_branch` / `configure_pages` (or skip empty commits) and report
     `"Site is already up to date"`.
   - *Note on `export.zip` determinism:* `zipfile.ZipFile.write(path, ...)` takes
     the source file's mtime, so unchanged `.starbash/{main,about,sessions}.toml`
     produce byte-identical `export.zip` archives across `publish` runs.

### 3.4 Streaming upload & timeouts

`GitHubService.create_blob()` reads the entire file into RAM and base64-encodes
it into JSON (~3x memory spike on 200 MB). Release asset uploads send **raw binary**
(`Content-Type: application/zip`, `Content-Length: <size>`) to `uploads.github.com`.

- Stream from an open file handle (`open(path, "rb")`) rather than `path.read_bytes()`.
  Python's `http.client.HTTPConnection._send_output` natively streams file-like
  objects (`hasattr(body, "read")`) in 8 KB chunks when `Content-Length` is set.
- Use a generous socket timeout for asset uploads (e.g. `timeout=600` seconds vs
  the short metadata timeout) and seek/re-open the file on transient retry
  (`500/502/503/504`, `TimeoutError`) or `401` token refresh.
- Keep the existing `GitHubRateLimiter` + `opener` injection pattern so unit
  tests remain offline and fast.

### 3.5 Seamless `sb import --url` resolution (`export.json` — Decided: Option A)

When a target's `export.zip` is hosted on GitHub Releases:
- Visitors still copy the **target webpage URL**:
  `https://<owner>.github.io/starbash-public/targets/<slug>/`
- Or they may copy the **direct `.zip` Release URL**:
  `https://github.com/<owner>/starbash-public/releases/download/exports/<slug>-export.zip`

To make **both** work cleanly without HTML scraping:
- For every Release-hosted (`fat = true`) target, `GitHubPublisher.publish()`
  also writes a tiny `targets/<slug>/export.json` file into the Pages tree:
  ```json
  {
    "url": "https://github.com/<owner>/starbash-public/releases/download/exports/<slug>-export.zip",
    "sha256": "<hex>",
    "size": 157286400
  }
  ```
- In `importing.py::download_export_zip(url, dest_zip)`:
  1. If `url` ends with `.zip`, download directly (existing behavior).
  2. Otherwise, first try `<url>/export.zip` (succeeds for inline/non-fat
     exports and custom static hosts).
  3. If `<url>/export.zip` returns **404**, fetch `<url>/export.json`, read
     `data["url"]` (validating `https://` / `http://`), stream-download that
     archive, and verify `sha256` if provided.
- `reprocess_url` in `target.md.jinja` stays the clean target webpage URL
  (`https://<owner>.github.io/starbash-public/targets/<slug>/`), while the
  `[Download Starbash export archive]({{ export_url }})` link points directly to
  the Release asset URL.

### 3.6 Site & Publisher Data Flow

1. **`GitHubPublisher.publish()`** (`src/starbash/publish/github.py`):
   - Always writes `targets/<slug>/export.zip` locally (with deterministic
     zip entry metadata/timestamps when inputs haven't changed) so
     `sb publish github rewrite` and local inspection (`just site-view`) continue
     to work.
   - When `is_fat_export` (`[export].fat = true`) and `github_username` is set:
     - Computes `sha256` + `size` of `export.zip`.
     - Writes `targets/<slug>/export.json` (`{"url", "sha256", "size"}`).
     - Records the asset in a local sidecar manifest `site/.starbash-release-assets.json`:
       `{"assets": [{"name": "<slug>-export.zip", "site_path": "targets/<slug>/export.zip", "local_path": ..., "sha256": ..., "size": ...}]}`.
     - Sets `export_url` to the Release `browser_download_url` and keeps
       `reprocess_url` as the target page URL.
2. **`collect_site_files()`** (`src/starbash/publish/github_publish.py`):
   - Excludes `.starbash-release-assets.json` (via `UPLOAD_PATH_BLACKLIST`) and
     any `export.zip` listed in the release-assets manifest so `upload_blobs()`
     never sends fat zips to `git/blobs`.
   - Adds a size safety guard (`> 95 MiB`) in `upload_blobs()` / `create_blob()`
     so any oversized file fails locally with a clear message before hitting a
     remote 422.
3. **`publish_site()`** (`src/starbash/publish/github_publish.py`):
   - After `bootstrap_repository()` ensures `main` exists:
     - **Pages blob diffing:** fetches `GET /repos/{owner}/{repo}/git/trees/gh-pages?recursive=1`
       (when `gh-pages` exists) to get `{path: sha1}` of current remote blobs.
       `upload_blobs()` computes `git_blob_sha1()` locally for each site file and
       reuses matching remote SHAs without calling `POST /git/blobs`, only
       uploading new or modified files (reporting `Skipped unchanged <path>` or
       `Uploaded <path>` so step counts stay exact).
     - **Release assets:** if release assets are present in the manifest, calls
       `ensure_release(owner, repository, tag="exports", target_commitish="main", name="Target Export Archives")`,
       then `upload_release_assets()` skips any asset whose remote `sha256` digest
       already matches and deletes+re-uploads changed or `"starter"` assets.
       Old assets for other targets on the release are preserved (never pruned).
     - **Tree/commit:** if the resulting `{path: sha}` set differs from the
       remote `gh-pages` tree (or `gh-pages` didn't exist), creates the tree,
       commit, and updates `gh-pages`; if every file & hash matches, skips the
       redundant commit/Pages reconfigure.
   - Accounts for release-asset steps in `StepReporter` (`completed` / `total`)
     so CLI `Progress` and GUI `PublishPage` progress bars stay exact.
4. **Dry-run (`sb publish github --dry-run`)**:
   - Displays both the Pages blob files and any Release assets (name + size +
     destination) so the user can inspect everything before uploading.

---

## 4. Exact GitHub REST API Endpoints & Permissions

All endpoints work with the **exact permissions** our GitHub App
(`geeksville-starbash`) already requests (`Contents: write` on `starbash-public`),
using the existing user access token (`Bearer <token>`):

1. **Get tree (for unchanged-blob deduplication):** `GET https://api.github.com/repos/{owner}/{repo}/git/trees/{tree_sha}?recursive=1`
   - Accepts `"gh-pages"` directly as `tree_sha`; returns `{"tree": [{"path", "mode", "type", "sha", "size"}], "truncated": bool}` (`404` if branch does not exist yet).
   - Uses `"Contents: read"` (already granted by the App).
2. **Get release by tag:** `GET https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}`
   - `200 OK` → `{id, upload_url, assets: [{id, name, state, size, digest, browser_download_url}, ...]}`
   - `404 Not Found` → release does not exist yet.
3. **Create release:** `POST https://api.github.com/repos/{owner}/{repo}/releases`
   - Body: `{"tag_name": "exports", "target_commitish": "main", "name": "Target Export Archives", "body": "Large Starbash target export archives.", "draft": false, "prerelease": false}`
   - Creates the `exports` tag at `main` automatically; `201 Created`.
4. **Delete existing / stale asset (same-name replacement only):** `DELETE https://api.github.com/repos/{owner}/{repo}/releases/assets/{asset_id}` → `204 No Content`.
5. **Upload release asset:** `POST https://uploads.github.com/repos/{owner}/{repo}/releases/{release_id}/assets?name={asset_name}`
   - Headers: `Accept: application/vnd.github+json`, `Authorization: Bearer <token>`, `X-GitHub-Api-Version: 2026-03-10`, `Content-Type: application/zip`, `Content-Length: <bytes>`.
   - Raw binary body; `201 Created`; up to **2 GiB** per asset on Free/Pro;
     unlimited total release size and unlimited public download bandwidth.
6. **Public download (`sb import --url`):** unauthenticated `GET` on
   `https://github.com/{owner}/{repo}/releases/download/exports/{slug}-export.zip`
   (302 redirect to `objects.githubusercontent.com`).

---

## 5. Edge Cases & Risks

1. **Interrupted upload leaves `"state": "starter"` asset (blocks re-upload with 422):**
   Always delete any existing asset matching `name` (including `"starter"`) before
   uploading, and delete any partial asset before retrying after a 502/timeout.
2. **Token expiry during a multi-minute 200 MB upload:**
   Run `refresh_if_needed()` beforehand (already done) and re-open/seek the file
   to offset 0 if a `401` triggers a token refresh mid-stream.
3. **Previous `export.zip` already on `gh-pages`:**
   Because `publish_site()` force-pushes a fresh root tree to `gh-pages`, dropping
   `export.zip` from `entries` automatically removes it from the live Pages tree.
4. **Offline `sb publish github rewrite` (`github_username is None`):**
   Keep relative `export_url = "export.zip"` and omit release manifest /
   `export.json` when no username is provided so local previews stay self-contained.
5. **Empty `starbash-public` repository:**
   `bootstrap_repository()` creates `main` before `ensure_release()` runs, so
   `target_commitish = "main"` always resolves.


6. **Determinism of generated site files (for effective blob hashing):**
   - `GitHubPublisher.publish()` regenerates `index.md`, `targets/<slug>.md`,
     SVG charts, and non-fat `export.zip` files on every run.
   - JPEGs (`shutil.copy2`), `main.toml` (`shutil.copy2`), SVG charts (deterministic
     from the same `sessions.toml` data), and Markdown pages (deterministic templates)
     produce identical bytes — and therefore identical Git blob SHA-1s — whenever a
     target hasn't been reprocessed.
   - Note on non-fat `export.zip`: `zipfile.ZipFile.write()` reads the source
     file's mtime, so unchanged `.starbash/{main,about,sessions}.toml` also
     produce identical zip bytes and skip re-upload!
   - If `GET /git/trees/gh-pages?recursive=1` returns `"truncated": true` (only
     for >100k files / 7 MB tree responses), fall back cleanly to uploading all
     blobs rather than risking missed entries.

---

## 6. File & Component Layout

| File | Change |
|---|---|
| `src/starbash/publish/github_service.py` | `get_tree()` (`GET /git/trees/{sha}?recursive=1`), `get_release_by_tag()`, `create_release()`, `ensure_release()`, `delete_release_asset()`, `upload_release_asset()` (streaming binary upload, `Content-Length`, generous timeout, retry + `"starter"` cleanup, rate-limiter integration). |
| `src/starbash/publish/github.py` | Route all `fat = true` `export.zip` archives to Releases: compute SHA-256, emit `targets/<slug>/export.json` + `.starbash-release-assets.json`, set `export_url` to Release URL while keeping `reprocess_url` as target page URL. |
| `src/starbash/publish/github_publish.py` | `collect_site_files()` ignores `.starbash-release-assets.json` & fat zips; `git_blob_sha1()` + remote-tree diff in `upload_blobs()` (skip unchanged blobs); `collect_release_assets()`, `upload_release_assets()` (with `sha256` skip-if-unchanged, no cross-target pruning); update `publish_site()` & `StepReporter` totals; add `create_blob` size guard. |
| `src/starbash/commands/publish.py` & `src/starbash/ui/qt/jobs.py` | Update `--dry-run` listing and `Progress` total calculation to include release assets. |
| `src/starbash/importing.py` | Update `download_export_zip()` to fall back to `<url>/export.json` on 404 and verify `sha256`. |
| `doc/publish/github.md` & `doc/plans/import.md` | Document Release-backed fat export hosting, hash-based upload skipping, and limits. |

---

## 7. Phased Implementation Sequence

1. **Phase 1 — GitHub REST client API (`github_service.py`):** `get_tree`,
   release get/create/ensure, asset delete, streaming binary upload, transient +
   401 rewind retries, unit tests.
2. **Phase 2 — Site generator & manifest (`publish/github.py`, `target.md.jinja`):**
   `fat = true` routing, SHA-256 calculation, `export.json`,
   `.starbash-release-assets.json`, external `export_url`, unit tests.
3. **Phase 3 — Publisher orchestration & hash skipping (`github_publish.py`,
   `commands/publish.py`, `ui/qt/jobs.py`):** `git_blob_sha1()` + `get_tree()`
   diff in `upload_blobs()` / `publish_site()`, `collect_release_assets`,
   `upload_release_assets` (digest skip, no pruning of other targets),
   `StepReporter` + `--dry-run` updates, unit tests.
4. **Phase 4 — `sb import --url` resolution (`importing.py`):** `export.json`
   fallback + SHA-256 verification, unit tests.
5. **Phase 5 — Docs & validation:** update `doc/publish/github.md`, run
   `just lint` + `poetry run pytest -q`, plus live `sb publish github` smoke test.

---

## 8. Testing Strategy

- **Unit tests:**
  - `tests/unit/test_publish_github_service.py`: `get_tree` (200, 404,
    truncated), `ensure_release` (existing vs 404 → create), streaming upload
    headers (`Content-Type: application/zip`, `Content-Length`), prior/`starter`
    asset deletion, retry on 502/timeout.
  - `tests/unit/test_github_publish.py`: `collect_site_files` excludes manifest
    and fat zips; `upload_blobs` skips blobs matching remote `git_blob_sha1` and
    uploads only changed/new ones; `publish_site` skips redundant commit when
    tree is identical; `upload_release_assets` skips matching `sha256`, replaces
    changed assets (while leaving other targets' assets untouched), and keeps
    `StepReporter` `completed == total`.
  - `tests/unit/test_publish_github.py`: `fat = false` (inline) vs `fat = true`
    (Release + `export.json` + manifest), Markdown links.
  - `tests/unit/test_import_command.py`: `sb import --url <page>` falls back to
    `export.json` on 404 and unpacks + verifies the Release zip.
- **Live check:** Run `sb publish github` on a real 100–200 MB fat target and
  `sb import --url https://<user>.github.io/starbash-public/targets/<slug>/`.

---

## 9. Resolved Decisions (2026-12-07)

1. **Which `export.zip` files go to GitHub Releases?** — **Option B:** All
   `fat = true` exports go to GitHub Releases; all `fat = false` stay inline in
   GitHub Pages.
2. **Hash-based upload skipping across the whole site?** — **Yes:** Skip both
   unchanged Release assets (via `sha256` digest on the `exports` release) **and**
   unchanged Pages blobs like JPEGs, Markdown, SVGs, TOMLs, and inline zips (via
   `GET /git/trees/gh-pages?recursive=1` + local `git_blob_sha1()`).
3. **Prune old `export.zip` assets from the `exports` release?** — **No:** Keep
   existing assets on the release untouched when not part of the current publish
   (only delete-and-replace on same-name update).
4. **How `sb import --url <target-page>` discovers the Release URL?** — **Option A:**
   Emit `targets/<slug>/export.json` (`{"url", "sha256", "size"}`) in Pages so
   `sb import --url <target_page_url>` works seamlessly alongside direct `.zip`
   URLs.

