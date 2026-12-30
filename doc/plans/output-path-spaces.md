# A space in the chosen output folder must not move the outputs (issue #33)

Issue [#33](https://github.com/geeksville/starbash/issues/33): with the output folder set
to `…\Starbash Output\processed`, a run wrote into `…\Starbash_Output\processed` — a folder
the user never chose (their folder held only `starbash.toml`). With a space *higher* in the
path (`C:\Users\Jane Smith\…`) the same rewrite would try to create `C:\Users\Jane_Smith`,
which a standard user cannot create, so the run could not start at all.

## Root cause

Two layers, and the second one is why the first exists:

1. **`Processing._get_output_by_repo()`** (`src/starbash/processing.py`) did
   `Path(str(full_path).replace(" ", "_"))` on the **whole** resolved path — the repository
   root (the folder the user picked, or its parent) included. Only the *generated* part
   (`repo.relative.default`, e.g. `{target}/*`) is Starbash's to rewrite.
2. **Siril's script parser splits arguments on whitespace** and only honours a quote that
   **starts** the token, so the blanket rewrite was masking the real problem: several
   recipe commands hand it a path *unquoted*. Measured with siril **1.4.4**:

   | script line | result |
   |---|---|
   | `cd "/tmp/a b"` | ✅ |
   | `save "/tmp/a b/out2"` | ✅ wrote `out2.fits` |
   | `link light -out=/tmp/a b` | ❌ exit 1, nothing written |
   | `link light -out="/tmp/a b"` | ❌ `Unknown parameter b", aborting` |
   | `link light "-out=/tmp/a b"` | ✅ **3 links written** |

   So a space is fine — *if the whole argument is one quoted token*. And:
   `siril -d {temp_dir} …` (`tool/siril.py`) passed the cache directory to the **shell**
   unquoted too, so a space anywhere above the cache (e.g. a Windows username) broke every
   run before a script even ran.

   Which paths are affected? The **processed** repo writes only via quoted
   `save "{output.full_paths[0]}"`, so its folder could keep spaces today. The **master**
   recipes (`master/{bias,dark,flat}.toml`) and the OSC calibrate recipes
   (`osc/light_vs_*.toml`) used unquoted `-out={output.base}`, `-out={process_dir}`,
   `cd {process_dir}`, `-bias=`/`-dark=`/`-flat=`, and `palette/{sho,hoo}.toml` an unquoted
   `load {…}` expression.

## Fix

- **Core honours the user's folder.** `_get_output_by_repo()` strips spaces only from the
  *generated* relative path; the repository root is used exactly as configured. No more
  `Jane_Smith`, and the outputs land where they were asked to go.
- **Recipes quote every path argument** so Siril accepts spaces:
  `link frames "-out={process_dir}"`, `cd "{process_dir}"`,
  `stack … "-out={output.base}"`, `calibrate flat "-bias={input["bias"].full}"`,
  `load "{[…][0]}"`, … Seven files in the `starbash-recipes` submodule.
- **`tool/siril.py` quotes `-d {temp_dir}`** (`quote_executable`, i.e. platform-correct
  quoting for the shell `tool_run` uses), so a cache directory with a space no longer kills
  the invocation.

The recipe half is a **submodule** change: it must be committed and pushed in
`geeksville/starbash-recipes` before this branch's pointer bump is valid, and users receive
it with the next recipe **tag** (`raw.githubusercontent.com/.../v${version}`) — the local
submodule is the fallback.

## Tests

`tests/unit/test_output_path_spaces.py`:

- `_get_output_by_repo("processed")` with a spaced output root returns a `base` **inside the
  chosen folder** and creates it there (fails before the fix — it returned `Starbash_Output`);
- a space *above* the repository root (`…/Jane Smith/processed`) is left alone and no
  `Jane_Smith` directory is created;
- a static guard: every token of every recipe's Siril script that carries a path
  placeholder (`{process_dir}`, `{output.base}`, `{output.full…}`, `{input[…].…`) must start
  with `"` — the exact rule Siril's tokeniser follows, so a future recipe cannot silently
  regress it;
- a **real Siril** run of `master/bias.toml`'s script with a space in both `process_dir` and
  the master output directory, asserting the master file is written into the chosen folder
  (fails before the fix: Siril aborts on the unquoted argument).

## Known limitation

A third-party or user-authored recipe that hands a path to Siril unquoted is still broken by
spaces; the core cannot quote inside recipe author's text (a quoted `{…}` insertion would
double-quote the already-quoted `save "{…}"` uses). Our recipes are covered by the guard
test; a new one should follow the same rule.
