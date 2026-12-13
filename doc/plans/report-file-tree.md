# Report pages: a pretty file tree of each target's output

Goal: every per-target markdown page that `sb publish` / the GUI write to
`site/targets/<slug>.md` (and upload to GitHub Pages) ends with a **pretty HTML
tree of the files in that processed target's output directory**, so a visitor can
see exactly what a run produced (stacked/inverted FITS products, palette outputs,
JPEG previews, and the `.starbash/` metadata).

## Why

The page already shows the *stages* used (`stage_tree_html`) and links the
workflow `main.toml`, but nothing about the **files on disk**. A directory tree is
the natural summary of a processing run, and it gives the page a useful "what did
this produce" section without needing per-file prose.

## Approach

Mirror the existing stage-tree renderer: a function in
`src/starbash/publish/github.py` that returns a self-contained
`<div class="sb-files">` block (scoped `<style>` inside it, nested `<ul>`/`<li>`,
flush-left with no blank lines) so kramdown passes it through raw on the
`jekyll-theme-midnight` site.

- `file_tree_html(directory: Path) -> str` — the entry point. Walks `directory`
  recursively and renders:
  - directories **before** files at every level, both name-sorted
    case-insensitively (matching the `tree` command's presentation);
  - folder names bold with a trailing `/`;
  - each file with a compact human-readable size (`_human_size`);
  - a small legend line (`N folder(s) · M file(s)`).
- Helpers: `_iter_tree_children` (split a directory into dirs/files; a symlinked
  directory is **listed but not descended into**, so a link can never loop the
  walk), `_file_tree_rows` (recursive rows + counts), `_human_size`.
- Names are `html.escape`d. Returns `""` for a missing or empty directory, so the
  template simply omits the section.
- CSS (`_FILE_TREE_CSS`) is monospace and echoes `_STAGE_TREE_CSS`'s muted
  grey-blue palette (folder names a little brighter than the muted sizes).

`GitHubPublisher.publish()` calls `file_tree_html(directory)` alongside
`stage_tree_html(...)` and passes `file_tree` to `target.md.jinja`, whose new
**Files** section is appended after *Sessions*.

## Decisions & trade-offs

- **HTML tree, not a fenced code block.** Chosen for consistency with the existing
  "pretty HTML tree" (the stage tree) and to inherit the scoped-CSS pattern; a
  `<pre>` code-block tree would have been simpler but would not match the page's
  established look.
- **Everything is listed, including `.starbash/`.** The request was the filenames
  in *that processed target directory*; `.starbash/` is part of it and shows the
  provenance metadata. Only *names* are published (the log files' contents are
  never uploaded — `main.toml` is the only metadata copied to the site, and the
  export zip carries `main/about/sessions.toml`), so this is not a content leak.
  If it turns out to be noise, a blacklist is a one-line change in
  `_iter_tree_children`.
- **Sizes, not links.** The local FITS products are not uploaded to the Pages site,
  so files are listed as plain names + sizes rather than as download links (only
  the hero JPEGs and `main.toml` are published).

## Files

| File | Change |
| --- | --- |
| `src/starbash/publish/github.py` | `file_tree_html` + `_file_tree_rows` + `_iter_tree_children` + `_human_size` + `_FILE_TREE_CSS`; call it in `publish()` and pass `file_tree` to the template |
| `src/starbash/templates/report/target.md.jinja` | new trailing **Files** section |
| `tests/unit/test_publish_github.py` | 4 new cases (dir/file ordering + sizes, escaping, empty/missing, published page) |

## Testing strategy

- Unit: `file_tree_html` over a synthetic directory — directories before files,
  name-sorted, sizes (`2.0 KB`), `.starbash/` nesting, HTML escaping, and the
  empty/missing-directory `""`.
- Integration: `GitHubPublisher.publish()` writes a page whose **Files** section
  is the last section and names the produced files.

## Risks / open questions

- **Listing vs. content.** Only filenames/sizes are published, never file contents.
  If `.starbash/` (which holds `starbash.log` / `run-log.toml`) is unwanted on a
  public page, add it to a skip list in `_iter_tree_children`.
- **Large directories.** A processed output dir is normally tens of files; the
  symlink guard bounds the walk. If a future layout nests deeply, the flat `<ul>`
  still renders without JS.
