"""Tests for the shared user-preference helpers."""

from starbash.preferences import (
    DEFAULT_AUTO_REINDEX,
    DEFAULT_CONFIRM_ABOVE_SESSIONS,
    auto_reindex_enabled,
    confirm_above_sessions,
)


class _FakeRepo:
    """Minimal stand-in for the user preferences repo."""

    def __init__(self, values: dict[str, object] | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default: object = None) -> object:
        return self.values.get(key, default)


class TestAutoReindexPreference:
    """The canonical auto-reindex default is shared by every front end.

    It mirrors the comment in ``templates/userconfig.toml``: a processing run
    scans the image folders first, unless the user opts out.
    """

    def test_documented_default_value(self):
        assert DEFAULT_AUTO_REINDEX is True

    def test_unset_preference_reindexes(self):
        assert auto_reindex_enabled(_FakeRepo()) is True

    def test_explicit_preferences_win(self):
        assert auto_reindex_enabled(_FakeRepo({"reindex.auto": False})) is False
        assert auto_reindex_enabled(_FakeRepo({"reindex.auto": True})) is True

    def test_helper_coerces_to_bool(self):
        assert auto_reindex_enabled(_FakeRepo({"reindex.auto": 0})) is False
        assert auto_reindex_enabled(_FakeRepo({"reindex.auto": 1})) is True


class TestConfirmAboveSessionsPreference:
    """The large-run confirm's threshold is shared by every front end.

    A small run is quick, so interrupting it to ask is friction; a big one can take
    hours.  It mirrors the comment in ``templates/userconfig.toml``.
    """

    def test_documented_default_threshold(self):
        """The default the user asked for: confirm only above 50 sessions."""
        assert DEFAULT_CONFIRM_ABOVE_SESSIONS == 50

    def test_unset_preference_uses_the_default(self):
        assert confirm_above_sessions(_FakeRepo()) == DEFAULT_CONFIRM_ABOVE_SESSIONS

    def test_explicit_preference_wins(self):
        repo = _FakeRepo({"process.confirm_above_sessions": 5})
        assert confirm_above_sessions(repo) == 5

    def test_zero_means_never_ask(self):
        repo = _FakeRepo({"process.confirm_above_sessions": 0})
        assert confirm_above_sessions(repo) == 0

    def test_unreadable_value_falls_back_to_the_default(self):
        repo = _FakeRepo({"process.confirm_above_sessions": "not a number"})
        assert confirm_above_sessions(repo) == DEFAULT_CONFIRM_ABOVE_SESSIONS
