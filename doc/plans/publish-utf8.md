# Published pages must be valid UTF-8 (issue #29)

Issue [#29](https://github.com/geeksville/starbash/issues/29) (0.3.14, Windows, Python 3.13):
`sb publish github` writes the target pages in the **Windows system encoding**, not UTF-8.
GitHub names non-UTF-8 files as a cause of failed Pages builds.

## Root cause

`Path.write_text()` without `encoding=` uses the platform default — **cp1252** on Windows — and
two calls in `publish/github.py` do exactly that:

- `(posts / page_name).write_text(post)` — the per-target page, and
- `(self.site_dir / "index.md").write_text(index)`.

The target page always contains `·` (the citation line in `templates/report/target.md.jinja`
joins its parts with `' · '`), and cp1252 encodes U+00B7 as the single byte `0xb7` — invalid
UTF-8. The reporter simulated it on Linux (forcing cp1252 as the `write_text` default) and
measured: **invalid UTF-8 at byte `0xb7`** without the fix, valid with it.

The same omission appears elsewhere on that path, each a smaller version of the same bug:

- `publish/github_service.py` reads `templates/report/README.md.jinja` (which contains `…`)
  without an encoding, so the bootstrapped repository's README is mojibake on Windows;
- `starbash/toml.py` reads the TOML templates without an encoding — *latent* today (no TOML
  template has non-ASCII yet) but wrong the moment one does;
- `publish/credentials.py` reads and writes its fallback file the same way (ASCII today).

Everything else on the publish path is already correct: the other site files
(`_config.yml`, `Gemfile`, `default.html`, `export.json`, the release manifest) pass
`encoding="utf-8"`, Jinja's `PackageLoader` decodes templates as UTF-8, and tomlkit's
`TOMLFile` always opens with `encoding="utf-8"` — so every asset *it* writes is fine.

## Fix

An explicit `encoding="utf-8"` on every text read/write the publish path performs, and a static
guard so it cannot regress. Two tests carry the weight:

1. **Behavioural** (`test_publish_github.py`): publish a target with `Path.write_text` patched so
   an *un-encoded* write falls back to cp1252 — the way Windows behaves — then require every text
   file in the site to decode as strict UTF-8 and the page to still contain `·`.
2. **Static** (`test_publish_github.py`, an `ast` walk): every `read_text`/`write_text`/text-mode
   `open()` in `src/starbash/publish/*.py` and `src/starbash/toml.py` must pass an `encoding`.

Rejected: the issue's workaround (`PYTHONUTF8=1`) is something every user would have to remember;
writing ASCII-only output would remove the `·`/`—` the report deliberately uses; and patching
`locale.getpreferredencoding` cannot drive the test (CPython's `open()` reads the *C* module's
`_locale.getpreferredencoding`, so a Python-level patch has no effect — hence the write-simulation).

## Known limitation

Only the publish path and `toml.py` are guarded. Other packages' text I/O is not audited here;
a repo-wide version of the guard would need the remaining sites fixed first.
