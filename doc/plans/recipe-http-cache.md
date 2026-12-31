# A recipe fetched from a floating branch URL was cached forever

Status: **fixed 2026-12-30.** Found while verifying issue #31: the fix to the VeraLux recipe
was pushed, and the next run still used the old recipe.

## Symptom

After `siril-scripts` was pushed (the remote `main` toml *does* declare the new
`hms_starmask_*` output), `sb process auto` still failed in `merge_stars` exactly as before:
`veralux` reported `status = "ok"` but declared only `hms_starless_*`, so the new
`merge_stars` could not find the mask it blends and died at script expansion - with **no logs
at all**, because the failure happens before Siril runs.

## Root cause (measured)

`toml_repo`'s shared HTTP session is a `requests_cache.CachedSession`:

```python
http_session = CachedSession(stale_if_error=True, use_cache_dir=True)
```

with **`expire_after = -1`, i.e. never expire** (the library's default).  So every fetched
recipe file is pinned to whatever was downloaded first.  Proven directly:

```
through toml_repo's session: from_cache = True  | declares hms_starmask = False
direct to GitHub:                                declares hms_starmask = True
script through the session:  from_cache = True  | has soft_shoulder = False
```

That is harmless for the **version-tagged** URLs the standard recipes come from (a new
starbash release is a new URL, so it is never a cache hit), which is why this never bit
before.  It is not harmless for a **floating** URL, and `starbash-recipes/starbash.toml`
fetches VeraLux from exactly that:

```toml
url = "https://raw.githubusercontent.com/geeksville/siril-scripts/refs/heads/main/processing/VeraLux_HyperMetric_Stretch.toml"
```

So a recipe fix pushed to that repo's `main` could stay invisible indefinitely - and it also
means the "a push reaches users immediately" claim in `doc/plans/veralux-core-clipping.md`
needed correcting.

## Does the expiry break offline use?  No - measured

The cache exists so a previously downloaded repo keeps working with no network
(`stale_if_error=True`), so the obvious worry is that a short expiry throws that away.  It
does not: expiry only decides when a *fresh* response is wanted, and `stale_if_error` then
falls back to the stored copy when the attempt fails.  Verified by expiring an entry and
failing every request:

```
online fetch: from_cache=False status=200
control (uncached URL, offline): ConnectionError        # the network really is down
expired cached URL, offline: served=200 from_cache=True # ... and the cache answered
Request for URL ... failed; using cached response       # requests_cache's own log line
```

The traceback in that last line is the point: the session *did* try the network (so the entry
was treated as stale and revalidated) and then served the cached copy.  Offline use is
unaffected; online use picks up a pushed recipe within the expiry window.

## Fix

`starbash/toml.py` gains `configure_http_cache()`, called from `Starbash._init_repos()` before
any repo is loaded: it sets the session's `expire_after` to a short window (5 minutes).  The
cache still does its real job - `stale_if_error=True` keeps a previously downloaded repo
working offline - but a moving ref is revalidated instead of being frozen.

## Tests

`tests/unit/test_toml.py::TestTheRecipeHttpCache` asserts the *relationship* that was broken:
after `configure_http_cache()` the session's `expire_after` is not `None` and not `-1`, and is
a positive interval.  (It guards the setting; the evidence for the bug itself is the measured
`-1` and the stale fetch above.)

## Not done / follow-ups

- The durable fix is in `toml_repo` itself (its session should not default to never-expiring);
  that is a released PyPI dependency, so it needs its own release and a pin bump, exactly like
  the 0.1.9 config-write fix.  `configure_http_cache()` becomes redundant once that ships.
- A user with an already-stale entry needs it deleted (`http_session.cache.delete(urls=[...])`)
  or a cache clear; the expiry only applies from the next fetch.
- A stronger test would exercise the expiry against a fake transport rather than assert the
  setting; not worth the machinery for a one-line policy.
