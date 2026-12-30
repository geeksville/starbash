# A session must only hold its own target's frames (issue #35)

Issue [#35](https://github.com/geeksville/starbash/issues/35): indexing one night as
A×5, B×4, A×5 (same filter, telescope and gain) produced session A with 10 frames — but
`get_session_images()` handed **14** frames to processing, B's four included. Nothing
before registration filtered them out.

## Root cause

`Starbash.get_session_images()` (`src/starbash/app.py`) selects a session's frames by
`date_obs BETWEEN session.start AND session.end`, `imagetyp`, `filter` and `telescop`; the
target check is commented out, with the note that a frame "might not be set anyway".

The **time range** is what makes that wrong: `upsert_session()` extends a session's `end`
to the latest frame that joined it, so an A/B/A night gives A a range spanning B's frames
(10 of its own, but a range from A's first frame to A's last, with B's four inside it).
The session *row* is already correct (`num_images` = 10) because `Database.get_session()`
**does** compare `object` when the frame names one — only the frame selection over-reaches.

Every consumer inherits the bug: the pipeline (`Processing._resolve_input_session`), the
published report's per-frame statistics (`ProcessedTarget._collect_sessions_info`), the
GUI's session frames table (`ui/qt/services.py`), `sb select` and `sb process`.

## Fix

Give the rule one definition — `Database.matches_session_target(session, image)` — and use
it in both places that need it:

- a frame with **no** `OBJECT` is kept (it could have joined any matching session, which is
  why the check was disabled);
- a frame naming a **different** target was never in that session (`get_session()` compares
  `object` for such a frame), so it is dropped. Both sides are normalised the same way
  `get_session()` normalises them (`normalize_target_name`).

`get_session_images()` uses it, and `plan.py`'s private `_is_session_frame()` (added for
issue #37, and until now the only place the rule existed) becomes a call to the shared
predicate, so the disk estimate and the pipeline cannot drift apart.

Rejected: filtering by target in SQL — `OBJECT` lives in the metadata JSON rather than in a
column, so it is not queryable the way `filter`/`telescop` are. That is why the check was
done in Python to begin with.

## Tests

`tests/unit/test_app.py::TestGetSessionImages`:

- the issue's A/B/A night (14 frames in one repo): session A returns exactly its own 10
  frames — every one of B's excluded — and session B returns its 4 (this failed before the
  fix: A returned 14);
- the existing "valid session" and "no matching images" cases still hold.

`tests/unit/test_database.py`: `matches_session_target` directly — a matching target keeps
the frame (case/spacing normalised), a different target drops it, a frame with no `OBJECT`
is kept, and a frame that names a target never belongs to a session without one.

## Known limitation

A frame with no `OBJECT` is still accepted by every session whose filter/telescope/night
matches, so a target-less frame shot between two targets can land in either session. That
is deliberate: such frames really do join those sessions (`get_session()` adds no `object`
clause for them), so dropping them would lose frames from a legitimate session.
