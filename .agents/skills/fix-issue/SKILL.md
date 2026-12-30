---
name: fix-issue
description: Drive a GitHub issue from report to merged pull request — read the issue and the memory bank, diagnose the real cause in the code, write a plan in doc/plans/, implement the smallest correct fix with tests that fail before it, pass just lint and the full suite, open a PR whose body closes the issue, merge it, and record the result in the memory bank. Use when asked to "fix issue #N", "fix <issue URL>", or to work an issue end to end.
---

# Fix a GitHub issue, end to end

The reproducible recipe for turning a bug report into a merged pull request in this
repository. Steps are ordered so that each one either removes uncertainty or produces
evidence; do not skip the evidence.

## 1. Read the issue — and treat its diagnosis as a hypothesis

```bash
gh issue view <n> --repo geeksville/starbash     # title, body, comments
gh issue view <url>
```

Write down the **exact** symptom, the version/platform, and every number the reporter
measured — the measurements are the strongest evidence in the report (issue #37's
"44.7 GB needed, 41.9 GB free, cache drive had 156 GB" pinpointed the bug).
Non-programmer reports often carry an **AI-written** "likely cause / possible fixes"
section: verify each claim in the code before acting, and decide the scope yourself. The
issue rarely gets to choose the fix ("whether and how to fix it is your call").

## 2. Load the memory bank *first*

`.clinerules/memory-bank/*.md`, especially:

- `activeContext.md` — has this exact area been touched before? what was decided, and
  what was deliberately left undone?
- `systemPatterns.md` / `productContext.md` — the invariants the fix must not break.
- `.clinerules/plans.md` → *Existing plans* — is there already a plan for this topic?
  Update that file instead of adding a near-duplicate (rule: one plan per topic).

## 3. Find the code with `semble`, not grep

`semble__search(query="<behaviour or symbol>", repo="src")`, then read the exact
`file:line` it returns. `grep` is only for an exhaustive literal sweep or outlining one
known file. Never `uvx` / `pip install` — this project uses Poetry.

## 4. Runtime bug? Debug live before guessing

Invoke the **`debug-live` skill** first, then `start_debugging` (a
`.vscode/launch.json` `configurationName`, or `fileFullPath` + `testName`). Additive to
the normal loop: `just lint` + `poetry run pytest` remain the gate.

## 5. Write the plan *before* the code

Save `doc/plans/<topic>.md` (kebab-case). It is the build record, so include: goal,
symptom, **root cause(s)**, the fix (with the rejected alternatives worth noting), known
limitations, and the tests. Reference it from `activeContext.md` when it drives the work.

## 6. Implement the smallest correct fix

- Match existing conventions: typing hints and docstrings on code you change.
- **One shared predicate beats duplicated logic.** Issue #37 had the same
  raw-vs-processed frame test inline in `app.py`; it moved to
  `fits.is_processed_frame()` so the pipeline and the estimate cannot drift apart.
- Prefer plain data and a display-free core (the `cli-live-display.md` rule); let the
  front ends render.
- Watch the **blast radius**: touching a core path (e.g. `Starbash.get_session_images`)
  means running the whole suite, not just the module you edited.
- If the fix *changes* a behaviour an existing test encoded, update that test honestly
  and say why in its docstring — do not delete the coverage; move it to a unit test of
  the helper it was really about.
- Never assert a recipe/config **default value**; assert behaviour or a *relationship*.

## 7. Prove the new test catches the bug

The new test must fail *without* the fix. Confirm against the old code
(`git --no-pager show HEAD:<file>`), or by temporarily re-breaking the fix and watching
the assertion fail. A test that passes both ways proves nothing.

## 8. Gate: `just lint`, then the full suite

```bash
just lint              # format + ruff check + basedpyright — it REWRITES files!
poetry run pytest -q   # full suite (default -m 'not slow and not integration')
```

Re-run pytest if lint reformatted anything. "Clean apart from pre-existing errors" is not
clean: fix them or ask.

## 9. Open the PR, then merge it

Do this **only when the user asked for it** — see `.clinerules/collaboration.md`: never
commit or merge on your own initiative. `gh` is authenticated as `geeksville` here.

```bash
git switch -c fix/<topic>
git add <files> && git commit -m "fix(<scope>): <what> (#<n>)"
git push -u origin fix/<topic>
gh pr create --repo geeksville/starbash --base main \
  --title "fix(<scope>): <what>" \
  --body "Fixes #<n>
<what changed and why, plus the evidence the tests pass>"
gh pr checks <pr> --watch          # let CI finish before merging
gh pr merge <pr> --merge --delete-branch
```

- `Fixes #<n>` in the PR body is what **closes the issue** when the PR merges.
- This repo merges PRs with **merge commits** (`gh pr merge --merge`), matching its
  dependabot history.

## 10. Record it, then hand over

- Add the plan to the `## Existing plans` list in `.clinerules/plans.md`.
- Prepend a `## Current work focus — …` section to
  `.clinerules/memory-bank/activeContext.md`: symptom, root cause, fix, tests,
  **verified numbers**, and what is deliberately not done.
- Add any new convention to `AGENTS.md` / `systemPatterns.md`.
- Report the touched files, and propose the exact `git add … && git commit -m …` for
  anything you left uncommitted.

## Checklist

- [ ] Issue read; its diagnosis verified in the code, not assumed
- [ ] Memory bank + `plans.md` read; no duplicate plan created
- [ ] `doc/plans/<topic>.md` written
- [ ] Smallest correct fix; shared helpers instead of duplicated logic
- [ ] New test fails before the fix and passes after
- [ ] `just lint` clean (0 basedpyright errors); full suite green
- [ ] PR body says `Fixes #<n>`; PR merged
- [ ] Plan list + memory bank updated
