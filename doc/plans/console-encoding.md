# A console that cannot encode our output must not kill the command (Sentry STARBASH-4G)

Goal: never let a terminal's *encoding* decide whether a Starbash command works.

## Symptom

Sentry **STARBASH-4G** (release 0.3.12, Windows, `op: repo.add`):

```text
UnicodeEncodeError: 'charmap' codec can't encode character '\U0001f680' in position 0
  rich\_win32_console.py:402  write_text       <- self.write(text)
  rich\_windows_renderer.py:19  legacy_windows_render
  rich\console.py:2091  _write_buffer
  ...
  starbash\app.py:427  add_local_repo   <- console.print(f"Adding repository: {p}")
```

The user ran `sb repo add "C:\Users\...\skyphotos"` on a console whose code page is
cp1252. It failed *before adding anything* — and then failed a second time while
trying to report the failure (`ReindexView.__exit__` → `finish()` → `_line` →
`console.print`), so the message the user finally saw was the encoding error.

## Root cause

Two independent facts that together are fatal:

1. **Our output is full of non-ASCII.** The startup banner's 🚀, `sb user setup`'s
   `✅`/`❌`, the run tree's `✓`/`⊘`/`✕`, and `…`/`→`/`—` throughout.
2. **A non-UTF-8 console gives Python a `strict` stream.** When `sys.stdout` is a
   `TextIOWrapper` over a cp1252/cp437 code page, *any* character it cannot
   represent raises `UnicodeEncodeError`. Rich's legacy-Windows renderer writes
   unstyled segments straight to that stream (`LegacyWindowsTerm.__init__` does
   `self.write = file.write`), so a single 🚀 in a buffered log line is enough.

The buffer in the traceback shows the banner's segments, flushed by the later
`console.print` — i.e. the failure surfaces *long after* the log line that caused it,
which is why it looked like `add_local_repo` was at fault.

Reproduced in this container with `PYTHONIOENCODING=cp1252:strict`:

```text
stream: cp1252 strict
CONTROL: raised as expected -> 'charmap' codec can't encode character '\U0001f680' ...
```

## Fix

1. **`src/starbash/os.py` — `make_output_encoding_safe()`.** For `sys.stdout` and
   `sys.stderr`, set the error handler to `replace` (via `reconfigure`, duck-typed
   with `getattr` so a test double or `None` under `pythonw` is skipped). The
   *encoding is untouched*, so a modern terminal is unaffected and nothing becomes
   mojibake; an unrepresentable character becomes `?`. Called from
   `Starbash.__init__` before anything is printed.
2. **`src/starbash/app.py` — `remap_expected_errors()`.** A `UnicodeEncodeError` is
   now a `NonSoftwareError`: it is not a starbash bug, so it is not filed as a crash,
   and the user gets a hint (`chcp 65001`). The message is built with `ascii()` so it
   is pure ASCII — it has to be printable on the very terminal that just failed.

Why not just make the output ASCII-only, or switch the console to UTF-8?

- ASCII-only is not viable: the run tree's status glyphs *are* the UI, and there are
  dozens of call sites.
- `SetConsoleOutputCP(65001)` changes global console state for the whole session
  (and for child processes such as Siril), and it only helps if the stream's
  encoding is changed in lockstep — otherwise it produces mojibake. `errors="replace"`
  is the narrow fix: it changes what happens *only* for characters that are currently
  fatal.
- Doing it on all platforms, not just Windows, also covers a POSIX shell under
  `LC_ALL=C`, where the same stream shape appears.

## Testing

- `tests/unit/test_os.py::TestMakeOutputEncodingSafe` — a cp1252/strict stream raises
  before and writes `b"? Starbash"` after; the encoding is kept (`cp1252` +
  `errors="replace"`); a stream with no `reconfigure` (a `StringIO`), `None`, and a
  closed stream are all left alone without raising.
- `tests/unit/test_app.py::TestRemapExpectedErrors` — a `UnicodeEncodeError` becomes a
  `NonSoftwareError` whose message is ASCII-only, names the encoding, escapes the
  offending character and suggests `chcp 65001`; an unrelated error still passes
  through.
- `tests/unit/test_app.py::TestStarbashLifecycle` — end to end through `__exit__`:
  `analytics_exception` is **not** called and the raised `UserFacingExit` message is
  ASCII.

## Risks / open questions

- The reconfigured streams are process-global. That is the point (every print path
  benefits), but it also means a *library* consumer of `starbash.os` gets the change
  applied to its own `sys.stdout`. `errors="replace"` only ever affects characters
  that would otherwise raise, so this is a strict improvement.
- A character we drop is silently shown as `?`. A user who needs the real glyph must
  switch their console to UTF-8; the error message (when it can be shown at all) says
  so.
- The GUI is unaffected: it renders through Qt, not the console.
