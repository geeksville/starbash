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
- **The matrix takes ~10 minutes.** It is a three-OS run (ubuntu + macOS + Windows; the
  latter two are the slow ones) and `gh pr checks <pr> --watch` blocks for the whole
  time. Early on, a job that is `queued` with `runner_name: null` and `steps: 0` is
  normal — there is nothing to fix. Budget ~10 minutes before judging CI.

### When CI looks stuck

A job parked at *"Waiting for a runner to pick up this job…"* for more than ~10 minutes is
usually **GitHub's** problem, not ours. Check the status page before touching any workflow:

```bash
curl -s https://www.githubstatus.com/api/v2/summary.json \
  | python3 -c "import json,sys; d=json.load(sys.stdin); \
      print([c['status'] for c in d['components'] if c['name']=='Actions'], d['incidents'][:1])"
```

`degraded_performance` on the `Actions` component, or a live incident, means wait — do not
rewrite the YAML. Rule our side out first:

- `ci.yml` already has `pull_request:` (its `branches` filter matches the **base** branch,
  so `['**']` covers everything — the PR run exists as proof);
- the repo is **public** (so not an exhausted-minutes limit) and has **0 self-hosted
  runners** (the `labels: [ubuntu-latest]`-style entries are GitHub-hosted);
- the `ci` environment has **no protection rules**, so nothing is waiting for approval.

If the user grants a **one-time** exception to merge without checks, record why in the
merge commit body (`gh pr merge <pr> --merge --subject … --body …`) and still list the
local evidence (lint, full suite, tests that fail pre-fix).

## 10. Record it, then hand over

- Add the plan to the `## Existing plans` list in `.clinerules/plans.md`.
- Prepend a `## Current work focus — …` section to
  `.clinerules/memory-bank/activeContext.md`: symptom, root cause, fix, tests,
  **verified numbers**, and what is deliberately not done.
- Add any new convention to `AGENTS.md` / `systemPatterns.md`.
- Report the touched files, and propose the exact `git add … && git commit -m …` for
  anything you left uncommitted.

## 11. Clean up afterwards

```bash
git fetch origin main
git --no-pager log --oneline origin/main -3        # the merge commit and the work
gh pr view <pr> --json state,mergeCommit           # MERGED
gh issue view <n> --json state                     # CLOSED - "Fixes #<n>" did it
```

- **This skill overrides the "never touch `main`" clause: syncing `main` is allowed here.**
  `.clinerules/collaboration.md` normally reserves history moves to the human, but a
  fix→PR→merge flow is not finished while `main` is stale, so once the merge has landed:
  - `git switch main && git pull --ff-only origin main` — **fast-forward only**. Never
    `git merge`, `git rebase` or force-push onto `main`; a real merge commit is still the
    human's call (this repo merges PRs server-side with `gh pr merge --merge`, which is
    what produces the merge commit).
  - A `git switch` needs a clean tree, so commit or hand over the working changes first.
    If the sync is all you need, `git fetch origin main:main` fast-forwards the local
    `main` ref without leaving the working branch (it accepts fast-forwards only, so it
    cannot rewrite history).
  - Confirm it: `git --no-pager log --oneline -2 main`.
- **Never bundle unrelated tidy-ups into the fix PR.** A workflow tweak or doc fix is not
  part of the issue: give it its own commit and its own PR. Critically, if such a commit
  already sits on the fix branch, **do not pass `--delete-branch`** to `gh pr merge` — it
  deletes the local branch and takes the unpushed follow-up commit with it. Merge with
  `gh pr merge <pr> --merge` and keep the branch until that follow-up is delivered.
- **Tidy the run queue.** Under a GitHub outage (or simply several quick pushes) stale
  `queued` runs pile up; cancel the duplicates with `gh run cancel <run-id>`, and let
  `ci.yml`'s `concurrency` group cancel superseded runs (`push` is limited to `main`
  precisely so a PR is not validated twice for the same commit).
- **Uncommitted leftovers are fine to hand over** — list the touched files and propose the
  exact `git add … && git commit -m …` instead of committing them yourself.

## Checklist

- [ ] Issue read; its diagnosis verified in the code, not assumed
- [ ] Memory bank + `plans.md` read; no duplicate plan created
- [ ] `doc/plans/<topic>.md` written
- [ ] Smallest correct fix; shared helpers instead of duplicated logic
- [ ] New test fails before the fix and passes after
- [ ] `just lint` clean (0 basedpyright errors); full suite green
- [ ] PR body says `Fixes #<n>`; PR merged (CI given ~10 minutes, or the outage confirmed)
- [ ] Plan list + memory bank updated
- [ ] `main` fast-forwarded to the merge (this skill's one carve-out from
      `.clinerules/collaboration.md`: `git pull --ff-only`, or `git fetch origin main:main`)
- [ ] Any follow-up commit lives on its own branch/PR, not merged away with the fix branch
