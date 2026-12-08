# Processed Target `.starbash/` Schema Reference

Every processed target directory (under `<processed_repo>/<target>/`) stores its Starbash-managed metadata in a hidden `.starbash/` directory:

```text
<processed_repo>/<target>/
├── stacked_Ha.fits              # Stacked channel(s) or stacked.fits
├── ...                          # Derived products (crop_*, bk_*, SHO.fits, *.jpg, ...)
└── .starbash/
    ├── main.toml                # Workflow configuration, stage exclusions/overrides, [imported]
    ├── about.toml               # Target summary, [export], [processing.citation]
    ├── sessions.toml            # Per-session equipment, frames, masters, [sessions.citation]
    ├── run-log.toml             # Last run tree snapshot & task status
    └── starbash.log             # Tool output log for the most recent run
```

---

## 1. `.starbash/main.toml`

Authoritative workflow configuration. User edits here survive every processing run.

| Key | Type | Purpose |
|---|---|---|
| `[repo].kind` | string | Always `"processed-target"`. |
| `[[stages]]` | array of tables | One entry per stage (`name`, optional `excluded = true`, nested `[[stages.overrides]]`). |
| `[[stages.overrides]]` | array of tables | Parameter overrides (`name`, `value` — unscaffolded defaults stay commented out). |
| `[imported]` | table (optional) | Present only when the target originated from `sb import --dir` or `sb import --url`. |
| `[imported].source_dir` | string (optional) | Original local source directory passed to `sb import --dir`. |
| `[imported].source_url` | string (optional) | Published target URL passed to `sb import --url`. |
| `[imported].target` | string | Normalized target key used for processing. |
| `[imported].channels` | table | Map from canonical channel (`Ha`, `OIII`, `Sii`, `broadband`) to original source filename. |

---

## 2. `.starbash/about.toml`

Target summary, export settings, and processing attribution. Regenerated at the end of each run while preserving `[about].imported` and `[export].fat`.

| Key | Type | Purpose |
|---|---|---|
| `[about].imported` | bool | `true` when created via `sb import`; `false` for locally stacked targets. |
| `[about].summary` | string | Markdown summary (session count, total exposure, filters, dates). The total-exposure line is omitted for imported targets, whose pre-stacked masters need not carry a usable exposure time. |
| `[about].generated_at` | string | UTC ISO-8601 timestamp of the last generation. |
| `[about].schema_version` | int | Schema version (currently `1`). |
| `[target].id` | string | Human-readable target identifier (FITS `OBJECT`). |
| `[target].ra` / `[target].dec` | string | Target coordinates (`OBJCTRA`/`RA`, `OBJCTDEC`/`DEC`, or `"N/A"`). |
| `[export].fat` | bool | When `true`, `export.zip` bundles base `stacked*.fits` files alongside `.starbash/*.toml`. Defaults to `true` for imported targets, `false` otherwise. |
| `[processing.citation]` | table | [Citation File Format (CFF 1.2.0)](https://github.com/citation-file-format/citation-file-format/blob/main/schema-guide.md) record of who processed the target (`cff-version`, `message`, `title`, `version`, `date-released`, `url`, `license`, `[processing.citation.contact]`, `[[processing.citation.authors]]`). |

---

## 3. `.starbash/sessions.toml`

Per-session metadata, equipment, calibration selections, and dataset attribution.

| Key | Type | Purpose |
|---|---|---|
| `[[sessions]]` | array of tables | Chronological sessions (`date`, `start`, `end`, `filter`, `imagetyp`, `object`, `telescop`). |
| `[sessions.equipment]` | table | Matched equipment catalog entries (`camera`, `telescope`, `filter`, `filterwheel`). |
| `[sessions.metadata]` | table | Approved session FITS metadata (`FOCALLEN`, `FOCRATIO`, `GAIN`, `XPIXSZ`, `YPIXSZ`, `IMAGE_SCALE_ARCSEC_PER_PIXEL`). |
| `[[sessions.frames]]` | array of tables | Per-frame reportable metrics (respecting `repo.metadata_blacklist`). |
| `[sessions.masters.<type>]` | table | Structured master selection (`selected`, `selected_by` = `"auto"`/`"user"`, `[[...candidates]]`). |
| `[sessions.citation]` | table | CFF 1.2.0 record of who captured the raw dataset (populated from user prefs on local stacks, or FITS `ATTRSESS`/`OBSERVER`/`AUTHOR` / interactive prompt on import). |

---

## 4. `.starbash/run-log.toml` & `starbash.log`

- `run-log.toml`: Plain TOML snapshot of the most recent `RunState` (`[run]`, `[[run.stage]]`, `[[run.stage.task]]`), used by the GUI and CLI summaries.
- `starbash.log`: Raw stdout/stderr log from tools run during the latest execution.

Both `run-log.toml` and `starbash.log` are local runtime artifacts and are excluded from published `export.zip` archives.
